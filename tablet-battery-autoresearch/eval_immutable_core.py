#!/usr/bin/env python3
"""Immutable core profiler for OnePlus Pad 3 Termux/PRoot background power proxy.

Measures CPU% (self + reaped children), thread context switches/sec, and I/O
syscalls/sec across all visible background processes, strictly excluding the
active `agy` CLI session subtree and the evaluator itself.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from typing import Any


def _read_proc_table() -> dict[int, dict[str, Any]]:
    procs: dict[int, dict[str, Any]] = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        pid = int(entry)
        try:
            with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as f:
                raw = f.read()
            rp = raw.rfind(")")
            lp = raw.find("(")
            if lp < 0 or rp < 0:
                continue
            comm = raw[lp + 1 : rp]
            fields = raw[rp + 2 :].split()
            ppid = int(fields[1])
            utime = int(fields[11])
            stime = int(fields[12])
            cutime = int(fields[13])
            cstime = int(fields[14])

            vcs = nvcs = 0
            task_dir = f"/proc/{pid}/task"
            try:
                tids = os.listdir(task_dir)
            except OSError:
                tids = []
            for tid in tids:
                try:
                    with open(f"{task_dir}/{tid}/status", "r", encoding="utf-8", errors="replace") as tf:
                        for line in tf:
                            if line.startswith("voluntary_ctxt_switches:"):
                                vcs += int(line.split()[1])
                            elif line.startswith("nonvoluntary_ctxt_switches:"):
                                nvcs += int(line.split()[1])
                except OSError:
                    pass

            rchar = wchar = syscr = syscw = 0
            try:
                with open(f"/proc/{pid}/io", "r", encoding="utf-8", errors="replace") as iof:
                    for line in iof:
                        if line.startswith("rchar:"):
                            rchar = int(line.split(":")[1])
                        elif line.startswith("wchar:"):
                            wchar = int(line.split(":")[1])
                        elif line.startswith("syscr:"):
                            syscr = int(line.split(":")[1])
                        elif line.startswith("syscw:"):
                            syscw = int(line.split(":")[1])
            except OSError:
                pass

            try:
                with open(f"/proc/{pid}/cmdline", "rb") as cf:
                    cmd = cf.read().replace(b"\x00", b" ").decode("utf-8", "replace").strip()[:120]
            except OSError:
                cmd = comm

            procs[pid] = {
                "pid": pid,
                "ppid": ppid,
                "comm": comm,
                "cmd": cmd,
                "self_ticks": utime + stime,
                "child_ticks": cutime + cstime,
                "vcs": vcs,
                "nvcs": nvcs,
                "rchar": rchar,
                "wchar": wchar,
                "syscr": syscr,
                "syscw": syscw,
            }
        except OSError:
            continue
    return procs


def _find_excluded_pids(procs: dict[int, dict[str, Any]]) -> set[int]:
    """Exclude our own evaluator and the active `agy` CLI proot/session subtree."""
    me = os.getpid()
    ancestors: list[int] = []
    cur = me
    seen = set()
    while cur in procs and cur not in seen:
        seen.add(cur)
        ancestors.append(cur)
        cur = procs[cur]["ppid"]

    # Find the root of the active agy CLI subtree: the highest ancestor below
    # tmux: server / init (PID 1), which is the PRoot container hosting this agy CLI.
    exclude_root = me
    for pid in ancestors:
        ppid = procs[pid]["ppid"]
        if ppid <= 1 or ppid not in procs:
            break
        p_comm = procs[ppid]["comm"]
        if p_comm.startswith("tmux"):
            exclude_root = pid
            break
        exclude_root = pid

    # Build children adjacency map and exclude entire subtree under exclude_root
    children: dict[int, list[int]] = {}
    for pid, info in procs.items():
        children.setdefault(info["ppid"], []).append(pid)

    excluded = {me}
    stack = [exclude_root]
    while stack:
        node = stack.pop()
        if node in excluded:
            continue
        excluded.add(node)
        stack.extend(children.get(node, []))

    # Also exclude any codex app-server-daemon that is part of the interactive CLI pane
    for pid, info in procs.items():
        if "eval_immutable_" in info["cmd"] or "agy --" in info["cmd"]:
            excluded.add(pid)
    return excluded


def read_battery() -> dict[str, Any] | None:
    try:
        out = subprocess.check_output(
            ["/data/data/com.termux/files/usr/bin/termux-battery-status"],
            timeout=3,
            text=True,
            stderr=subprocess.DEVNULL,
        )
        return json.loads(out)
    except Exception:
        return None


def measure(duration_sec: float) -> dict[str, Any]:
    clk = os.sysconf(os.sysconf_names["SC_CLK_TCK"])
    t0 = time.monotonic()
    s0 = _read_proc_table()
    time.sleep(duration_sec)
    t1 = time.monotonic()
    s1 = _read_proc_table()
    dt = max(t1 - t0, 0.001)

    excl0 = _find_excluded_pids(s0)
    excl1 = _find_excluded_pids(s1)
    excluded = excl0 | excl1

    tot_self_cpu = 0.0
    tot_child_cpu = 0.0
    tot_cs = 0.0
    tot_syscalls = 0.0
    tot_io_kb = 0.0
    breakdown = []

    for pid, p1 in s1.items():
        if pid in excluded:
            continue
        if pid in s0:
            p0 = s0[pid]
            d_self = max(0, p1["self_ticks"] - p0["self_ticks"]) / clk / dt * 100.0
            d_child = max(0, p1["child_ticks"] - p0["child_ticks"]) / clk / dt * 100.0
            d_cs = max(0, (p1["vcs"] + p1["nvcs"]) - (p0["vcs"] + p0["nvcs"])) / dt
            d_sys = max(0, (p1["syscr"] + p1["syscw"]) - (p0["syscr"] + p0["syscw"])) / dt
            d_io_kb = max(0, (p1["rchar"] + p1["wchar"]) - (p0["rchar"] + p0["wchar"])) / 1024.0 / dt
        else:
            # Newly spawned background process during the window
            d_self = p1["self_ticks"] / clk / dt * 100.0
            d_child = p1["child_ticks"] / clk / dt * 100.0
            d_cs = (p1["vcs"] + p1["nvcs"]) / dt
            d_sys = (p1["syscr"] + p1["syscw"]) / dt
            d_io_kb = (p1["rchar"] + p1["wchar"]) / 1024.0 / dt

        d_cpu = d_self + d_child
        tot_self_cpu += d_self
        tot_child_cpu += d_child
        tot_cs += d_cs
        tot_syscalls += d_sys
        tot_io_kb += d_io_kb

        score = 15.0 * d_cpu + 0.10 * d_cs + 0.02 * d_sys
        if score >= 0.5 or d_cpu >= 0.05:
            breakdown.append(
                {
                    "pid": pid,
                    "comm": p1["comm"],
                    "cmd": p1["cmd"][:90],
                    "self_cpu_pct": round(d_self, 3),
                    "child_cpu_pct": round(d_child, 3),
                    "total_cpu_pct": round(d_cpu, 3),
                    "cs_per_sec": round(d_cs, 2),
                    "syscalls_per_sec": round(d_sys, 2),
                    "io_kb_per_sec": round(d_io_kb, 1),
                    "power_index": round(score, 2),
                }
            )

    breakdown.sort(key=lambda r: r["power_index"], reverse=True)
    bg_cpu_pct = tot_self_cpu + tot_child_cpu
    power_index = 15.0 * bg_cpu_pct + 0.10 * tot_cs + 0.02 * tot_syscalls

    return {
        "duration_sec": round(dt, 3),
        "power_index": round(power_index, 3),
        "bg_cpu_pct": round(bg_cpu_pct, 3),
        "bg_self_cpu_pct": round(tot_self_cpu, 3),
        "bg_child_cpu_pct": round(tot_child_cpu, 3),
        "bg_cs_per_sec": round(tot_cs, 2),
        "bg_syscalls_per_sec": round(tot_syscalls, 2),
        "bg_io_kb_per_sec": round(tot_io_kb, 1),
        "excluded_pids_count": len(excluded),
        "top_consumers": breakdown[:15],
        "battery": read_battery(),
    }
