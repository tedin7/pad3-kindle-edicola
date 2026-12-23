# Kindle KOReader Edicola OS & Battery Autoresearch

Self-hosted, bidirectional **RSS Knowledge OS** for **Kindle (KOReader)** + **Miniflux** + **Android/Linux relay**, paired with a minimalist e-ink **Home Launcher (`Libri` / `Edicola RSS`)** and a two-loop battery optimization harness for Termux/Android tablets.

> **Open-source & compliance note:** This repository contains **only** original Lua plugins/patches, Python sync/API scripts, and shell tooling. It contains no proprietary Amazon/Kindle firmware or binaries, no DRM circumvention tools, and no personal credentials, keys, or hostnames.

**Related:** [koreader-server-dashboard](https://github.com/tedin7/koreader-server-dashboard), a KOReader plugin that shows the live status of a Linux server on the same Kindle.

---

## Highlights

### 1. Native KOReader Home Launcher & Edicola RSS App (`kindle-koreader/`)
Turns KOReader from a raw folder browser into a minimalist two-app e-ink OS:
- **Home Launcher (`LA MIA EDICOLA`)**: full-screen e-ink launcher (`edicola_ui.lua`) with 4 uniform touch cards:
  - **Continua a leggere** (resumes last opened book or RSS article)
  - **I miei Libri** (`/mnt/us/Books` — purely books, zero RSS clutter)
  - **Edicola RSS** (native full-screen RSS reader app backed by a fast `/mnt/us/RSS/_catalog.json` index)
  - **Rassegna del Giorno** (1-tap daily newspaper edition)
- **Native Edicola RSS App**: browse by *All / Category / Source / ★ Starred / ☀ Daily Digests*, 1-tap Sync, long-press any article to **Star** or **Mark Read & Archive** on Miniflux. Closing an RSS article returns straight to Edicola RSS; closing a book returns to Books; tapping **🏠** returns to Home.
- **Minimalist KOReader Menu (`patches/2-minimal-koreader-menu.lua`)**: disables 28 rarely used built-in plugins (reversible anytime via *Plugin management*) and declutters top menus while putting *Edicola & Home* first in *Tools*.
- **AI Reading Assistant**: highlight any passage in KOReader for `AI: Spiega`, `AI: Traduci`, or `AI: Chiedi…` via Gemini or OpenAI-compatible APIs.

### 2. Bidirectional Miniflux ↔ Kindle Sync (`proxmox/kindle/`)
- **`kindle_rss_sync.py`**:
  - Full-text article enrichment (Miniflux scraper + `trafilatura` fallback).
  - Embedded grayscale e-ink images, external & inline **SVG → 300 ppi PNG** chart rasterization, and generated editorial magazine covers.
  - 6-thread parallel EPUB builder + SSH `ControlMaster` multiplexing + fast `_catalog.json` index generation.
  - **2-way read sync** for both individual articles and **per-chapter Daily Digest progress**.
  - Automatic KOReader highlight & note archiver to Obsidian-friendly Markdown + JSONL.
- **`kindle_daily_digest.py`**: generates a multi-chapter daily newspaper EPUB (`Rassegna - YYYY-MM-DD.epub`) at 07:00 via systemd timer.
- **`kindle_api.py`**: lightweight Companion HTTP API (`:18085`) powering 1-tap KOReader Sync, Daily Digest generation, Bidirectional Star, Mark-Read, AI Assistant, and a mobile **Read-it-Later** web UI (`GET /save`).


### 2b. Local 3-Model Option A Dossier Pipeline (`proxmox/kindle/kindle_clusters.py`)
Deduplicates overlapping multilingual (IT+EN) RSS stories directly at the **Miniflux** layer so **both Capy Reader (Android) and Kindle (KOReader)** receive a single unified magazine dossier instead of 5–19 redundant wires:
- **Stage 0 — Cross-Lingual Semantic Clustering (`embeddinggemma-300M`, Q8_0, 318 MB)**: embeds & caches unread Miniflux articles in SQLite (`dossiers.sqlite3`), merges multi-outlet IT↔EN coverage with entity & centroid guards, excludes boilerplate/comic series, and applies a 25-minute debounce window (plus automatic `v2` refresh when late articles arrive while `v1` is still unread).
- **Stage 1 — Fact-Sheet Extraction (`Qwen3.5-4B`, Q4_K_M, 2.6 GB)**: extracts dense, strictly source-grounded facts, numbers, dates, and editorial angles, then unloads cleanly (`0 MB` RAM).
- **Stage 2 — Editorial Synthesis & Fact-Check (`gemma-4-E4B-it`, IQ4_XS, 4.4 GB)**: writes the Italian Option A Magazine Dossier while verifying every claim against the raw sources, then unloads cleanly (`0 MB` RAM).
- **Atomic Anti-Loss Publish & Undo**: serves `/feeds/dossiers.atom` (read-only `:18086` scoped to Miniflux subnet) + `GET /clusters/status`, triggers Miniflux feed refresh, verifies the new Dossier is `unread`, and **only then** marks the `N` clustered source articles as `read` (with full SQLite audit trail and `POST /clusters/undo` / `kindle_clusters.py undo <id>` restore).
- **Vulkan iGPU & Safe 24/7 Scheduling (`proxmox/systemd/kindle-clusters.*`, `proxmox/kindle/drain_backlog.sh`)**: runs on AMD Radeon iGPU via `llama.cpp` Vulkan (`-ngl 99 -fa on -ctk q8_0 -ctv q8_0`, ~0% CPU load), auto IT/EN language selection, woven outlet perspectives with inline citations, up to 5 source images/charts, Clean L3 clustering (21d window, `cos >= 0.65` + entity guard), Daily Digest Prima Pagina integration (`06:35` pre-digest), and `Type=oneshot`: `Type=oneshot` with `Nice=19`, `IOSchedulingClass=idle`, `CPUQuota=400%`, `MemoryMax=7G` — zero resident RAM between runs.

### 3. Tablet Battery Autoresearch (`tablet-battery-autoresearch/`)
Reproducible two-loop autonomous optimization harness (immutable true/yardstick evaluators, invariants check, ledger, rollback script) that reduced Termux/PRoot background power index by **-37.9%** (non-GUI daemons **-98.8%**, syscalls/s **-87.0%**) and Wi-Fi Kindle discovery scans by **-97.5%**.

---

## Repository Structure

```text
kindle-koreader/
  plugins/minifluxsync.koplugin/   # Home Launcher, native Edicola RSS App, Sync, Star, AI Assistant
  patches/                         # Minimalist menu, Smart Home button, e-ink polish patches
proxmox/
  kindle/                          # kindle_rss_sync.py, kindle_daily_digest.py, kindle_api.py, *.env.example
  miniflux/                        # docker-compose.yml.example, credentials.env.example
  systemd/                         # Services and timers (3-min RSS sync, 07:00 daily digest, Companion API)
tablet-battery-autoresearch/       # Evaluators, invariants, optimized scripts (incl. relay.py), ledger
```

---

## Quick Setup

1. **Miniflux & Companion Server (`proxmox/`)**
   - Copy `*.env.example` and `docker-compose.yml.example` to your server, fill in your own passwords/API keys (`chmod 600`), and start Miniflux.
   - Install Python deps in a venv (`trafilatura`, `Pillow`, `CairoSVG`) and enable the systemd units in `proxmox/systemd/`.
   - Expose Miniflux (`:8085`) and the Companion API (`:18085`) privately (e.g., via `tailscale serve`).
2. **Kindle Relay (`tablet-battery-autoresearch/managed/relay.py`)**
   - Set `KINDLE_HOSTKEY` to your Kindle's SSH `ssh-ed25519` fingerprint and configure your SSH key in `~/.ssh/config`.
3. **KOReader (`kindle-koreader/`)**
   - Copy `plugins/minifluxsync.koplugin/` into `/mnt/us/koreader/plugins/`.
   - Copy desired patches from `patches/` into `/mnt/us/koreader/patches/`.
   - Restart KOReader.

---

## License

Licensed under the **GNU Affero General Public License v3.0 (AGPL-3.0)** — see [LICENSE](LICENSE) for details (chosen for full compatibility with KOReader's AGPL-3.0 license).
