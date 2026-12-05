#!/usr/bin/env python3
"""Immutable HARD CORRECTNESS INVARIANTS checker."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.request

TMUX = "/data/data/com.termux/files/usr/bin/tmux"
SOCK = "/data/data/com.termux/files/usr/var/run/tmux-10384/default"
KINDLE_SOCK = "/data/data/com.termux/files/home/.kindle-relay.sock"


def run_cmd(cmd: list[str], timeout: int = 10) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).strip()
    except Exception as exc:
        return 1, str(exc)


def check_all() -> dict:
    checks = {}

    # 1. pad3-antigravity doctor
    rc, out = run_cmd(["/data/data/com.termux/files/usr/bin/pad3-antigravity", "doctor"], timeout=15)
    ok_ag = (rc == 0) and ("[FAIL]" not in out) and ("[OK  ] window" in out) and ("[OK  ] watcher" in out)
    checks["pad3_antigravity_doctor"] = {"ok": ok_ag, "rc": rc, "detail": out.splitlines()[-4:]}

    # 2. browser-bridge health HTTP 200
    try:
        with urllib.request.urlopen("http://127.0.0.1:8766/health", timeout=4) as resp:
            body = resp.read().decode("utf-8", "replace")
            data = json.loads(body)
            ok_bb = resp.status == 200 and data.get("ok") is True
            checks["browser_bridge_health"] = {"ok": ok_bb, "detail": body[:120]}
    except Exception as exc:
        checks["browser_bridge_health"] = {"ok": False, "detail": str(exc)}

    # 3. browser-bridge SSH reverse tunnel alive
    rc_tun, out_tun = run_cmd(["pgrep", "-f", "127.0.0.1:18767:127.0.0.1:8766"])
    checks["browser_bridge_tunnel"] = {"ok": rc_tun == 0 and bool(out_tun.strip()), "detail": out_tun.splitlines()[:2]}

    # 4. kindle-relay tmux session + relay.py alive + syntax valid
    rc_ks, _ = run_cmd([TMUX, "-S", KINDLE_SOCK, "has-session", "-t", "kindle-relay"])
    rc_kp, out_kp = run_cmd(["pgrep", "-f", "kindle-workflow/relay.py"])
    rc_py, out_py = run_cmd(["/data/data/com.termux/files/usr/bin/python", "-m", "py_compile",
                             "/data/data/com.termux/files/home/projects/kindle-workflow/relay.py"])
    checks["kindle_relay"] = {
        "ok": rc_ks == 0 and rc_kp == 0 and rc_py == 0,
        "detail": f"session={rc_ks==0} pid={out_kp.strip()} compile={rc_py==0} {out_py}",
    }

    # 5. tmux main session + autosave flock singleton alive
    rc_tm, _ = run_cmd([TMUX, "-S", SOCK, "has-session", "-t", "=main"])
    rc_as, out_as = run_cmd(["pgrep", "-f", "tmux-autosave-loop"])
    n_as = len([x for x in out_as.splitlines() if x.strip()])
    checks["tmux_workstation"] = {
        "ok": rc_tm == 0 and n_as == 1,
        "detail": f"main={rc_tm==0} autosave_procs={n_as}",
    }

    all_ok = all(v["ok"] for v in checks.values())
    return {"all_ok": all_ok, "checks": checks}


def main() -> int:
    res = check_all()
    print(json.dumps(res, indent=2))
    return 0 if res["all_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
