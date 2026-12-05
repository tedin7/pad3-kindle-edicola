# Optimization Contract — OnePlus Pad 3 (OPD2415) Battery Autoresearch

Following `/root/.gemini/config/skills/autonomous-codebase-optimization/SKILL.md` (Two-Loop + DuoDiscover + Autoresearch discipline).

## 1. True Objective Metric
- **Command:** `python3 /root/projects/battery-autoresearch/eval_immutable_true.py --json`
- **Window:** `32.0` seconds (exceeds all 3s / 15s / 30s periodic daemon timers so every periodic burst is captured deterministically).
- **Primary Scalar (`power_index`, `lower_is_better`):**
  ```
  power_index = 15.0 * bg_cpu_pct + 0.10 * bg_cs_per_sec + 0.02 * bg_syscalls_per_sec
  ```
  where:
  - `bg_cpu_pct`: total CPU% (self `utime+stime` + reaped children `cutime+cstime`) across all Termux/PRoot background processes, strictly excluding the active `agy` CLI session subtree and the evaluator itself.
  - `bg_cs_per_sec`: total voluntary + non-voluntary thread context switches/sec across all background processes (prevents Snapdragon SoC C-state power collapse).
  - `bg_syscalls_per_sec`: total `syscr + syscw` per second across all background processes (including reaped children via kernel `ioac`).
- **Practical Threshold:** `5.0` `power_index` units (approx 5 mW-equivalent).
- **Noise Floor Rule:** `min_detectable_delta = max(2 * MAD_scaled, 5.0)`. No candidate is promoted unless its true improvement clears `min_detectable_delta`.

## 2. Fast Yardstick (`eval_immutable_yardstick.py`)
- **Command:** `python3 /root/projects/battery-autoresearch/eval_immutable_yardstick.py --json`
- **Window:** `4.0` seconds (8× faster than the 32s true benchmark) + runs `check_invariants.py` immediately so broken edits fail fast.
- **Anti-Goodhart Gate:** Validated periodically via `/root/.gemini/config/skills/autonomous-codebase-optimization/scripts/fidelity_check.py` (`rho >= 0.70`, zero true regressions).

## 3. Hard Correctness Invariants (`check_invariants.py`, MUST NEVER REGRESS)
1. **Antigravity Desktop GUI (`pad3-antigravity`):** `pad3-antigravity doctor` exits `0` (`launcher_files`, `app_binary`, `proot`, `x_display`, `window` visible fullscreen on `:1`, `watcher` active).
2. **Android Browser Bridge:** `http://127.0.0.1:8766/health` returns HTTP 200 with `{"ok": true, ...}` AND reverse SSH tunnel to `remote-dev-host:18767` is alive.
3. **Kindle OPDS/SSH Relay:** `kindle-relay` tmux session (`~/.kindle-relay.sock`) and `relay.py` are running and pass syntax/unit check for Kindle discovery.
4. **Tmux Workstation & Persistence:** `main` tmux session is intact; `tmux-autosave-loop` flock singleton is running; valid resurrect snapshot exists.
5. **Atomic Reversibility:** Original copies preserved in `/root/projects/battery-autoresearch/backups/*.orig` with one-command `rollback_all.sh`.

## 4. Scope & Forbidden Shortcuts
- **Editable Surface:** Termux/PRoot background scripts & configurations:
  - `/data/data/com.termux/files/home/pad3-lab/pad3-antigravity-watch`
  - `/data/data/com.termux/files/home/pad3-lab/pad3-antigravity-run`
  - `/data/data/com.termux/files/usr/bin/pad3-antigravity`
  - `/data/data/com.termux/files/home/projects/kindle-workflow/relay.py`
  - `/data/data/com.termux/files/home/.local/bin/browser-bridge-keepalive`
  - `/data/data/com.termux/files/home/.local/bin/tmux-autosave-loop`
  - `/data/data/com.termux/files/home/.tmux.conf`
  - `/data/data/com.termux/files/home/.termux/boot/*` (only if invariants preserved)
- **Forbidden Shortcuts:**
  - Never kill or permanently disable a required service (`pad3-antigravity`, `browser-bridge`, `kindle-relay`, `tmux`) to fake lower CPU.
  - Never modify immutable evaluator scripts (`eval_immutable_*.py`) during Phase 3.
  - Never leave unverified edits deployed; rollback immediately on invariant failure or noise-floor failure.
