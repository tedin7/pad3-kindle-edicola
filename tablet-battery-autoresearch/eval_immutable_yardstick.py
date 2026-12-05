#!/usr/bin/env python3
"""Immutable FAST YARDSTICK (4-second proxy + local correctness check)."""
from __future__ import annotations

import argparse
import json
import sys
from check_invariants import check_all
from eval_immutable_core import measure


def main() -> int:
    p = argparse.ArgumentParser(description="Fast 4s yardstick + correctness invariants.")
    p.add_argument("--json", action="store_true")
    p.add_argument("--skip-invariants", action="store_true")
    args = p.parse_args()

    inv = {"all_ok": True, "checks": {}} if args.skip_invariants else check_all()
    # Settle 1.5s after invariant checks (doctor runs xdotool!) before measuring
    if not args.skip_invariants:
        import time
        time.sleep(1.5)

    res = measure(4.0)
    res["correctness_ok"] = inv["all_ok"]
    res["invariants"] = inv["checks"]

    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(
            f"YARDSTICK (4s) ok={res['correctness_ok']} power_index={res['power_index']:.2f} | "
            f"CPU={res['bg_cpu_pct']:.2f}% (self={res['bg_self_cpu_pct']:.2f}%, child={res['bg_child_cpu_pct']:.2f}%) | "
            f"CS/s={res['bg_cs_per_sec']:.1f} | syscalls/s={res['bg_syscalls_per_sec']:.1f}"
        )
        for c in res["top_consumers"][:6]:
            print(
                f"  PID={c['pid']:6d} idx={c['power_index']:6.1f} cpu={c['total_cpu_pct']:5.2f}% "
                f"(self={c['self_cpu_pct']:4.2f} ch={c['child_cpu_pct']:5.2f}) "
                f"cs/s={c['cs_per_sec']:6.1f} sys/s={c['syscalls_per_sec']:6.1f} {c['comm']}"
            )
    return 0 if res["correctness_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
