#!/usr/bin/env python3
"""Immutable TRUE benchmark (32-second clean-room window)."""
from __future__ import annotations

import argparse
import json
import sys
from eval_immutable_core import measure


def main() -> int:
    p = argparse.ArgumentParser(description="True 32s background power-proxy benchmark.")
    p.add_argument("--json", action="store_true")
    args = p.parse_args()

    res = measure(32.0)
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(
            f"TRUE (32s) power_index={res['power_index']:.2f} | "
            f"CPU={res['bg_cpu_pct']:.2f}% (self={res['bg_self_cpu_pct']:.2f}%, child={res['bg_child_cpu_pct']:.2f}%) | "
            f"CS/s={res['bg_cs_per_sec']:.1f} | syscalls/s={res['bg_syscalls_per_sec']:.1f} | "
            f"IO={res['bg_io_kb_per_sec']:.1f} KB/s"
        )
        for c in res["top_consumers"][:8]:
            print(
                f"  PID={c['pid']:6d} idx={c['power_index']:6.1f} cpu={c['total_cpu_pct']:5.2f}% "
                f"(self={c['self_cpu_pct']:4.2f} ch={c['child_cpu_pct']:5.2f}) "
                f"cs/s={c['cs_per_sec']:6.1f} sys/s={c['syscalls_per_sec']:6.1f} {c['comm']}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
