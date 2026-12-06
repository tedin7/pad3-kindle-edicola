#!/data/data/com.termux/files/usr/bin/python
"""Always-ready Kindle <-> Proxmox SSH relay (ultra low power on tablet).

Architecture:
- Keeps a single lightweight SSH tunnel to Proxmox ALWAYS alive whenever the tablet
  has Wi-Fi and a known Kindle IP (`-R 127.0.0.1:42222:<kindle_ip>:2222`,
  `-L <tablet_ip>:18080:127.0.0.1:18080`, `-L <tablet_ip>:18085:127.0.0.1:18085`).
- NEVER tears down the tunnel just because the Kindle went to sleep! Idle SSH
  port forwards use 0% CPU and 0 bytes/s, and ensure 1-tap Sync (`:18085`) and
  Proxmox sync (`:42222`) work INSTANTLY the exact millisecond the Kindle wakes up.
- Only restarts the tunnel if:
  1. The SSH tunnel process exits (e.g. tablet Wi-Fi dropped),
  2. The tablet's own wlan0 IP changes, or
  3. The Kindle is discovered at a DIFFERENT DHCP IP on the LAN.
"""
import atexit
import concurrent.futures
import fcntl
import ipaddress
import os
import re
import signal
import socket
import subprocess
import time
from pathlib import Path

LOCK = open("/data/data/com.termux/files/home/.kindle-relay.lock", "w")
try:
    fcntl.flock(LOCK, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    raise SystemExit(0)

ACTIVE_TUNNEL = None


def cleanup():
    global ACTIVE_TUNNEL
    if ACTIVE_TUNNEL is not None and ACTIVE_TUNNEL.poll() is None:
        ACTIVE_TUNNEL.terminate()
        try:
            ACTIVE_TUNNEL.wait(timeout=3)
        except subprocess.TimeoutExpired:
            ACTIVE_TUNNEL.kill()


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

POLL_CHECK_SEC = int(os.environ.get("KINDLE_RELAY_POLL_SEC", "60"))
FULL_SCAN_INTERVAL = int(os.environ.get("KINDLE_RELAY_FULL_SCAN_SEC", "600"))
SSH_ALIVE_INTERVAL = os.environ.get("KINDLE_RELAY_SSH_ALIVE", "60")


def candidate(address, connect_timeout=0.6):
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


def _tablet_wlan0():
    try:
        route = subprocess.run(
            ["/system/bin/ip", "route"], capture_output=True, text=True, timeout=3
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None, None
    match = re.search(r"^(\d+\.\d+\.\d+\.\d+/\d+) dev wlan0.*src (\S+)", route, re.M)
    if not match:
        return None, None
    return ipaddress.ip_network(match[1], strict=False), match[2]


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


def discover(net, local_ip, allow_full_scan=False):
    tried = {local_ip}
    last_ip = _last_known_ip()
    if last_ip and last_ip not in tried:
        try:
            if ipaddress.ip_address(last_ip) in net:
                tried.add(last_ip)
                found = candidate(last_ip, connect_timeout=2.0)
                if found:
                    return found
        except ValueError:
            pass

    neigh = [ip for ip in _wlan0_neighbors(local_ip) if ip not in tried]
    if neigh:
        tried.update(neigh)
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(neigh))) as pool:
            for found in pool.map(candidate, neigh):
                if found:
                    return found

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


def write_kindle_conf(host):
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


def push_urls_to_kindle(tablet_ip):
    try:
        res = subprocess.run(
            [
                SSH, "-F", CONFIG, "kindle",
                "cat > /mnt/us/koreader/settings/kindle-catalog-url.txt && "
                "printf 'http://" + tablet_ip + ":18085\\n' > /mnt/us/koreader/settings/kindle-companion-url.txt",
            ],
            input=("http://" + tablet_ip + ":18080/opds\n").encode(),
            timeout=12,
        )
        return res.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def main():
    global ACTIVE_TUNNEL
    last_full_scan = 0.0
    urls_synced_for = None  # (host, tablet_ip)

    while True:
        net, tablet_ip = _tablet_wlan0()
        if not net or not tablet_ip:
            print("Tablet wlan0 offline; retry in 15s", flush=True)
            time.sleep(15)
            continue

        # Use last known Kindle IP inside current subnet immediately so tunnel is ALWAYS ready!
        host = _last_known_ip()
        in_subnet = False
        if host:
            try:
                in_subnet = ipaddress.ip_address(host) in net
            except ValueError:
                in_subnet = False

        if not in_subnet:
            now = time.monotonic()
            do_full = (now - last_full_scan) >= FULL_SCAN_INTERVAL
            host = discover(net, tablet_ip, allow_full_scan=do_full)
            if do_full:
                last_full_scan = time.monotonic()
            if not host:
                print("No known Kindle IP yet; retry in 30s", flush=True)
                time.sleep(30)
                continue

        write_kindle_conf(host)
        if urls_synced_for != (host, tablet_ip):
            if push_urls_to_kindle(tablet_ip):
                urls_synced_for = (host, tablet_ip)

        print(f"Always-ready tunnel UP: Kindle={host} Relay={tablet_ip}:18085/:18080", flush=True)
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

        while tunnel.poll() is None:
            time.sleep(POLL_CHECK_SEC)
            cur_net, cur_tablet_ip = _tablet_wlan0()
            if not cur_tablet_ip or cur_tablet_ip != tablet_ip:
                print("Tablet IP changed; rebinding tunnel", flush=True)
                break

            # Keep tunnel UP even if Kindle is asleep! Only restart if Kindle moved to a DIFFERENT IP.
            if candidate(host, connect_timeout=1.5):
                if urls_synced_for != (host, tablet_ip):
                    if push_urls_to_kindle(tablet_ip):
                        urls_synced_for = (host, tablet_ip)
            else:
                now = time.monotonic()
                if (now - last_full_scan) >= FULL_SCAN_INTERVAL:
                    last_full_scan = now
                    new_host = discover(cur_net, cur_tablet_ip, allow_full_scan=True)
                    if new_host and new_host != host:
                        print(f"Kindle moved IP {host} -> {new_host}; rebinding tunnel", flush=True)
                        write_kindle_conf(new_host)
                        urls_synced_for = None
                        break

        if tunnel.poll() is None:
            tunnel.terminate()
            try:
                tunnel.wait(timeout=5)
            except subprocess.TimeoutExpired:
                tunnel.kill()
                tunnel.wait()
        print("Tunnel restarting in 10s", flush=True)
        time.sleep(10)


if __name__ == "__main__":
    main()
