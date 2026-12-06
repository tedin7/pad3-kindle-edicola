#!/usr/bin/env python3
"""Tablet reverse SSH tunnel. Discover only trusted Kindle host key.

Battery-optimized discovery:
1. Probe last-known Kindle IP from ssh-kindle.conf first (1 TCP connect).
2. Probe active ARP/NDP neighbors on wlan0 next (typically 3-10 hosts).
3. Run a full /24 LAN sweep only once per FULL_SCAN_INTERVAL (default 600s)
   instead of every 30s (eliminates ~713,000 redundant TCP SYNs/day over Wi-Fi).
4. Adaptive offline sleep backoff (60s -> 120s -> 180s) & 60s SSH keepalive.
"""
import atexit
import concurrent.futures
import ipaddress
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import time

ACTIVE_TUNNEL = None


def cleanup():
    global ACTIVE_TUNNEL
    if ACTIVE_TUNNEL is not None and ACTIVE_TUNNEL.poll() is None:
        ACTIVE_TUNNEL.terminate()
        try:
            ACTIVE_TUNNEL.wait(timeout=5)
        except subprocess.TimeoutExpired:
            ACTIVE_TUNNEL.kill()
            ACTIVE_TUNNEL.wait()
    ACTIVE_TUNNEL = None


atexit.register(cleanup)


def stop(signum, frame):
    raise SystemExit(0)


signal.signal(signal.SIGTERM, stop)

BASE = Path(__file__).resolve().parent
KNOWN = BASE / "kindle_known_hosts"
SSH = "/data/data/com.termux/files/usr/bin/ssh"
KEYSCAN = "/data/data/com.termux/files/usr/bin/ssh-keyscan"
KEYGEN = "/data/data/com.termux/files/usr/bin/ssh-keygen"
CONFIG = "/data/data/com.termux/files/home/.ssh/config"
HOSTKEY = os.environ.get("KINDLE_HOSTKEY", "SHA256:REPLACE_WITH_YOUR_KINDLE_SSH_HOSTKEY")

OFFLINE_MIN_SLEEP = int(os.environ.get("KINDLE_RELAY_MIN_SLEEP", "20"))
OFFLINE_MAX_SLEEP = int(os.environ.get("KINDLE_RELAY_MAX_SLEEP", "60"))
FULL_SCAN_INTERVAL = int(os.environ.get("KINDLE_RELAY_FULL_SCAN_SEC", "600"))
CONNECTED_CHECK_SEC = int(os.environ.get("KINDLE_RELAY_CONNECTED_CHECK_SEC", "45"))
SSH_ALIVE_INTERVAL = os.environ.get("KINDLE_RELAY_SSH_ALIVE", "60")


def candidate(address, connect_timeout=0.45):
    try:
        with socket.create_connection((str(address), 2222), timeout=connect_timeout):
            pass
        result = subprocess.run(
            [KEYSCAN, "-T", "2", "-p", "2222", "-t", "ed25519", str(address)],
            capture_output=True,
            text=True,
            timeout=5,
        )
        for line in result.stdout.splitlines():
            parts = line.split()
            if len(parts) != 3 or parts[1] != "ssh-ed25519":
                continue
            fingerprint = subprocess.run(
                [KEYGEN, "-lf", "-"], input=line + "\n", capture_output=True, text=True
            )
            if HOSTKEY in fingerprint.stdout:
                return str(address)
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def _last_known_ip():
    conf = BASE / "ssh-kindle.conf"
    if not conf.is_file():
        return None
    try:
        m = re.search(r"^\s*HostName\s+(\d+\.\d+\.\d+\.\d+)\s*$", conf.read_text(), re.M)
        return m.group(1) if m else None
    except OSError:
        return None


def _wlan0_neighbors(local_ip):
    ips = []
    try:
        out = subprocess.run(
            ["/system/bin/ip", "neigh", "show", "dev", "wlan0"],
            capture_output=True,
            text=True,
            timeout=3,
        ).stdout
        for line in out.splitlines():
            parts = line.split()
            if not parts:
                continue
            ip = parts[0]
            if ip == local_ip or ":" in ip:
                continue
            if "FAILED" in line or "INCOMPLETE" in line:
                continue
            ips.append(ip)
    except (OSError, subprocess.TimeoutExpired):
        pass
    return ips


def discover(allow_full_scan=False):
    try:
        route = subprocess.run(
            ["/system/bin/ip", "route"], capture_output=True, text=True, timeout=3
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = re.search(r"^(\d+\.\d+\.\d+\.\d+/\d+) dev wlan0.*src (\S+)", route, re.M)
    if not match:
        return None
    net = ipaddress.ip_network(match[1], strict=False)
    local_ip = match[2]

    # 1. Fast path: probe last-known Kindle IP if inside current subnet (1 packet)
    tried = {local_ip}
    last_ip = _last_known_ip()
    if last_ip and last_ip not in tried:
        try:
            if ipaddress.ip_address(last_ip) in net:
                tried.add(last_ip)
                found = candidate(last_ip, connect_timeout=2.5)
                if found:
                    return found
        except ValueError:
            pass

    # 2. Targeted path: probe active wlan0 ARP neighbors only
    neigh = [ip for ip in _wlan0_neighbors(local_ip) if ip not in tried]
    if neigh:
        tried.update(neigh)
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(neigh))) as pool:
            for found in pool.map(candidate, neigh):
                if found:
                    return found

    # 3. Full /24 sweep only when scheduled (avoid 254-IP scan storm every 30s)
    if not allow_full_scan or net.num_addresses > 256:
        return None
    remaining = [str(i) for i in net.hosts() if str(i) not in tried]
    if not remaining:
        return None
    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        for found in pool.map(candidate, remaining):
            if found:
                return found
    return None


def main():
    global ACTIVE_TUNNEL
    last_full_scan = 0.0
    offline_streak = 0
    while True:
        now = time.monotonic()
        do_full = (now - last_full_scan) >= FULL_SCAN_INTERVAL
        host = discover(allow_full_scan=do_full)
        if do_full:
            last_full_scan = time.monotonic()
        if not host:
            offline_streak += 1
            delay = min(OFFLINE_MAX_SLEEP, OFFLINE_MIN_SLEEP * min(offline_streak, 3))
            print(f"Kindle SSH offline; retry in {delay}s", flush=True)
            time.sleep(delay)
            continue
        offline_streak = 0
        # Only our dedicated Include is updated; other SSH hosts are preserved.
        (BASE / "ssh-kindle.conf").write_text(
            "Host kindle\n"
            "  HostName " + host + "\n"
            "  Port 2222\n"
            "  User root\n"
            "  IdentityFile /data/data/com.termux/files/home/.ssh/kindle_ed25519\n"
            "  IdentitiesOnly yes\n"
            "  BatchMode yes\n"
            "  StrictHostKeyChecking yes\n"
            "  HostKeyAlias kindle-kt6\n"
            "  UserKnownHostsFile " + str(KNOWN) + "\n"
            "  ConnectTimeout 8\n"
        )
        route = subprocess.run(["/system/bin/ip", "route"], capture_output=True, text=True).stdout
        local_match = re.search(r"^\S+ dev wlan0.*src (\S+)", route, re.M)
        if not local_match:
            time.sleep(30)
            continue
        tablet_ip = local_match[1]
        try:
            result = subprocess.run(
                [
                    SSH, "-F", CONFIG, "kindle",
                    "cat > /mnt/us/koreader/settings/kindle-catalog-url.txt && "
                    "printf 'http://" + tablet_ip + ":18085\\n' > /mnt/us/koreader/settings/kindle-companion-url.txt",
                ],
                input=("http://" + tablet_ip + ":18080/opds\n").encode(),
                timeout=15,
            )
            if result.returncode:
                time.sleep(30)
                continue
        except (OSError, subprocess.TimeoutExpired):
            print("Catalog URL update unavailable; retry in 30s", flush=True)
            time.sleep(30)
            continue
        print("Trusted Kindle found:", host, "OPDS relay:", tablet_ip + ":18080", flush=True)
        command = [
            SSH, "-F", CONFIG, "-N", "-T",
            "-o", "BatchMode=yes",
            "-o", "ExitOnForwardFailure=yes",
            "-o", f"ServerAliveInterval={SSH_ALIVE_INTERVAL}",
            "-o", "ServerAliveCountMax=3",
            "-o", "ConnectTimeout=10",
            "-R", "127.0.0.1:42222:" + host + ":2222",
            "-L", tablet_ip + ":18080:127.0.0.1:18080",
            "-L", tablet_ip + ":18085:127.0.0.1:18085",
            "proxmox",
        ]
        tunnel = subprocess.Popen(command)
        ACTIVE_TUNNEL = tunnel
        miss_count = 0
        while tunnel.poll() is None:
            time.sleep(CONNECTED_CHECK_SEC)
            if candidate(host, connect_timeout=2.5):
                miss_count = 0
            else:
                miss_count += 1
                if miss_count >= 3:
                    tunnel.terminate()
                    try:
                        tunnel.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        tunnel.kill()
                        tunnel.wait()
                    break
        print("Tunnel ended; retry in 15s", flush=True)
        time.sleep(15)


if __name__ == "__main__":
    main()
