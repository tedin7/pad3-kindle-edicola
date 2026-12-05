#!/usr/bin/env bash
set -euo pipefail
B="/root/projects/battery-autoresearch/backups"
cp -p "$B/pad3-antigravity-watch.orig" /data/data/com.termux/files/home/pad3-lab/pad3-antigravity-watch
cp -p "$B/pad3-antigravity-run.orig" /data/data/com.termux/files/home/pad3-lab/pad3-antigravity-run
cp -p "$B/pad3-antigravity.orig" /data/data/com.termux/files/usr/bin/pad3-antigravity
cp -p "$B/browser-bridge-keepalive.orig" /data/data/com.termux/files/home/.local/bin/browser-bridge-keepalive
cp -p "$B/relay.py.orig" /data/data/com.termux/files/home/projects/kindle-workflow/relay.py
cp -p "$B/tmux-autosave-loop.orig" /data/data/com.termux/files/home/.local/bin/tmux-autosave-loop
cp -p "$B/.tmux.conf.orig" /data/data/com.termux/files/home/.tmux.conf
cp -p "$B/00-pad3-antigravity.orig" /data/data/com.termux/files/home/.termux/boot/00-pad3-antigravity
cp -p "$B/20-browser-bridge.orig" /data/data/com.termux/files/home/.termux/boot/20-browser-bridge
echo "All original files restored from $B."
