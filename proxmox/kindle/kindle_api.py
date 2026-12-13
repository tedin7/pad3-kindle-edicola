#!/srv/kindle/venv/bin/python
"""Proxmox Kindle Companion API & Mobile Read-it-Later Web App (port 18085).

Endpoints:
- GET  /health         -> {"ok": true}
- GET  /save           -> Mobile web UI (Send any URL to Kindle, Sync, Daily Digest, AI Key config, Highlights)
- POST /sync           -> Run 2-way Miniflux <-> Kindle sync immediately
- POST /daily          -> Generate & upload today's Daily Newspaper Digest EPUB
- POST /star           -> Toggle star/bookmark on Miniflux entry (from KOReader plugin)
- POST /save-url       -> Extract any web URL via trafilatura -> rich EPUB -> /mnt/us/RSS/Salvati/
- POST /ai/ask         -> Contextual AI explanation / translation / Q&A for KOReader highlight popup
- POST /ai/config      -> Save Gemini/OpenAI API key into /srv/kindle/ai.env (chmod 600)
"""
from __future__ import annotations

import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

sys.path.insert(0, "/srv/kindle")
import kindle_rss_sync as krs
import dossier_store as ds
import threading
import kindle_daily_digest as kdd

TOKEN_FILE = Path("/srv/kindle/companion-token.txt")
AI_ENV_FILE = Path("/srv/kindle/ai.env")
SAVED_QUEUE_DIR = Path("/srv/kindle/saved")
API_TOKEN = TOKEN_FILE.read_text().strip() if TOKEN_FILE.is_file() else ""


def ask_llm(mode: str, text: str, question: str = "", title: str = "") -> tuple[bool, str]:
    ai = krs.load_env_file(str(AI_ENV_FILE))
    gemini_key = ai.get("GEMINI_API_KEY", "").strip()
    openai_key = ai.get("OPENAI_API_KEY", "").strip()

    ctx_tratto = (" tratto da \"" + title + "\"") if title else ""
    ctx_legge = (" mentre legge \"" + title + "\"") if title else ""
    if mode == "translate":
        prompt = (
            "Traduci in italiano naturale, scorrevole e fedele il seguente passaggio" + ctx_tratto + ". "
            "Rispondi solo con la traduzione (al massimo 1-2 righe di nota per modi di dire):\n\n" + text
        )
    elif mode == "ask" and question.strip():
        prompt = (
            "Stai assistendo un lettore sul suo Kindle" + ctx_legge + ".\n"
            "Passaggio evidenziato:\n---\n" + text + "\n---\n\n"
            "Domanda del lettore: " + question.strip() + "\n"
            "Rispondi in italiano, in modo chiaro, conciso e leggibile su e-ink (max ~180 parole)."
        )
    else:
        prompt = (
            "Spiega in modo chiaro, brillante e conciso (in italiano, max ~150 parole, formato pulito per e-ink) "
            "il significato, il contesto e le implicazioni di questo passaggio" + ctx_tratto + ":\n\n" + text
        )

    if gemini_key:
        model = ai.get("GEMINI_MODEL", "gemini-2.5-flash") or "gemini-2.5-flash"
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={gemini_key}"
        payload = {"contents": [{"parts": [{"text": prompt}]}]}
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=25) as r:
                d = json.loads(r.read().decode("utf-8", errors="replace"))
            parts = d["candidates"][0]["content"]["parts"]
            return True, "".join(p.get("text", "") for p in parts).strip()
        except Exception as exc:
            return False, f"Errore Gemini API: {exc}"

    if openai_key:
        base = (ai.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
        model = ai.get("OPENAI_MODEL") or "gpt-4o-mini"
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": 450,
        }
        req = urllib.request.Request(
            f"{base}/chat/completions", data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {openai_key}"}, method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=25) as r:
                d = json.loads(r.read().decode("utf-8", errors="replace"))
            return True, d["choices"][0]["message"]["content"].strip()
        except Exception as exc:
            return False, f"Errore OpenAI API: {exc}"

    return (
        False,
        "AI Assistant non ancora configurato.\n\n"
        f"Apri sul telefono:\n{os.environ.get('PUBLIC_SAVE_URL', 'https://your-server.tailnet.ts.net:8445/save')}\n"
        "e incolla la tua GEMINI_API_KEY (o OPENAI_API_KEY) nel riquadro 'AI Assistant' (salvata cifrata/locale su Proxmox).",
    )


def save_url_to_kindle(url: str, category: str = "Salvati") -> dict[str, Any]:
    url = (url or "").strip()
    if not url.startswith(("http://", "https://")):
        return {"ok": False, "error": "URL non valido (deve iniziare con http:// o https://)"}

    extracted_html, meta = krs.extract_with_trafilatura(url)
    if not extracted_html:
        return {"ok": False, "error": "Impossibile estrarre testo pulito da questo URL"}

    title = meta.get("title") or urllib.parse.urlparse(url).netloc
    site = meta.get("sitename") or urllib.parse.urlparse(url).netloc
    author = meta.get("author") or site
    pub = (meta.get("date") or time.strftime("%Y-%m-%d"))[:10]
    words = len(re.sub(r"<[^>]+>", " ", extracted_html).split())
    rt = max(1, round(words / 220))
    pseudo_id = int(time.time()) % 10000000

    entry = {
        "id": pseudo_id,
        "title": title,
        "author": author,
        "published_at": pub,
        "url": url,
        "reading_time": rt,
        "starred": True,
        "feed": {"title": site, "category": {"title": category}},
    }
    epub, n_imgs = krs.build_epub(entry, extracted_html, extra_hero_url=meta.get("image"))
    cat_slug = krs.slug_safe(category, 24)
    fname = f"★ {pub} - {krs.slug_safe(site, 20)} - {krs.slug_safe(title, 54)}.epub"
    rel_path = f"{cat_slug}/{fname}"

    SAVED_QUEUE_DIR.mkdir(parents=True, exist_ok=True)
    (SAVED_QUEUE_DIR / fname).write_bytes(epub)

    cfg = krs.load_config()
    delivered = False
    try:
        probe = krs.ssh_run(cfg, "echo OK", timeout=6)
        if probe.returncode == 0 and b"OK" in probe.stdout:
            krs.upload_epub(cfg, rel_path, epub)
            krs.ssh_run(cfg, "sync", timeout=8)
            delivered = True
    except krs.KindleDisconnected:
        delivered = False  # stays in the saved queue, kindle-queue delivers it later

    return {
        "ok": True,
        "title": title,
        "site": site,
        "images": n_imgs,
        "size_kb": len(epub) // 1024,
        "delivered_now": delivered,
        "kindle_path": f"{cfg['kindle_rss_dir']}/{rel_path}",
    }


def render_save_page() -> str:
    ai = krs.load_env_file(str(AI_ENV_FILE))
    ai_status = "Gemini attivo" if ai.get("GEMINI_API_KEY") else ("OpenAI attivo" if ai.get("OPENAI_API_KEY") else "Non configurato")
    hl_dir = krs.ANNOTATIONS_DIR
    hl_files = sorted([p.name for p in hl_dir.glob("*.md") if p.name != "INDEX.md"], reverse=True)[:10] if hl_dir.is_dir() else []
    hl_html = "".join(f"<li>{html.escape(n[:-3])}</li>" for n in hl_files) or "<li>Nessuna evidenziazione archiviata ancora.</li>"

    try:
        st = ds.build_status_payload()
    except Exception:
        st = {"clusters_published": 0, "clusters_24h": 0, "duplicates_removed": 0, "recent": []}
    dos_rows = []
    for d in (st.get("recent") or [])[:10]:
        cid = html.escape(str(d.get("cluster_id") or ""))
        dtitle = html.escape(str(d.get("title") or "Dossier"))
        nsrc = int(d.get("sources_count") or 0)
        feeds_s = html.escape(", ".join(d.get("feeds") or []))
        dos_rows.append(
            f'<li class="ditem"><div><a href="/dossier/{cid}" target="_blank">{dtitle}</a>'
            f'<div class="dsub">{nsrc} fonti · {feeds_s}</div></div>'
            f'<button class="mini" onclick="undoDossier(\'{cid}\')">Undo</button></li>'
        )
    dos_html = "".join(dos_rows) or "<li>Nessun dossier pubblicato ancora.</li>"
    dos_stats = f"{st.get('clusters_published', 0)} dossier · +{st.get('clusters_24h', 0)} ultime 24h · -{st.get('duplicates_removed', 0)} duplicati"

    return f"""<!DOCTYPE html>
<html lang="it">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>Kindle Edicola &amp; Read-it-Later</title>
<style>
  body {{ font-family: -apple-system, system-ui, sans-serif; max-width: 620px; margin: 1.2rem auto; padding: 0 1rem; background: #111318; color: #e8ecf2; }}
  h1 {{ font-size: 1.35rem; margin-bottom: 0.3rem; }}
  .card {{ background: #1b1f2a; border: 1px solid #2b3245; border-radius: 14px; padding: 1rem; margin: 1rem 0; }}
  label {{ display: block; font-size: 0.85rem; color: #9aa7bd; margin-bottom: 0.35rem; }}
  input, select {{ width: 100%; box-sizing: border-box; padding: 0.7rem; border-radius: 9px; border: 1px solid #384158; background: #10131a; color: #fff; font-size: 0.95rem; margin-bottom: 0.75rem; }}
  button {{ width: 100%; padding: 0.78rem; border: 0; border-radius: 10px; font-weight: 600; font-size: 0.95rem; cursor: pointer; background: #5a8dee; color: #fff; margin-top: 0.25rem; }}
  button.sec {{ background: #2c3549; }}
  button.mini {{ width: auto; padding: 0.35rem 0.65rem; font-size: 0.78rem; background: #3b2832; color: #ffb3c1; margin: 0; flex-shrink: 0; }}
  .row {{ display: flex; gap: 0.6rem; }}
  .row button {{ flex: 1; }}
  pre {{ background: #0d1016; border: 1px solid #2a3142; padding: 0.75rem; border-radius: 9px; white-space: pre-wrap; font-size: 0.82rem; color: #a9d1ff; min-height: 1.5rem; }}
  .pill {{ display: inline-block; padding: 0.18rem 0.55rem; border-radius: 99px; font-size: 0.75rem; background: #26324a; color: #9fc2ff; margin-right: 0.25rem; }}
  ul {{ padding-left: 1.2rem; font-size: 0.88rem; color: #c4cedf; }}
  ul.dlist {{ list-style: none; padding-left: 0; margin: 0.6rem 0 0; }}
  li.ditem {{ display: flex; align-items: center; justify-content: space-between; gap: 0.6rem; padding: 0.5rem 0; border-top: 1px solid #262d3f; }}
  li.ditem a {{ color: #d8e6ff; text-decoration: none; font-weight: 500; }}
  .dsub {{ font-size: 0.76rem; color: #8c9bb5; margin-top: 0.15rem; }}
</style>
</head>
<body>
  <h1>Kindle Edicola &amp; Knowledge OS</h1>
  <span class="pill">Proxmox · Tailscale Privato</span>
  <span class="pill">AI Assistant: {html.escape(ai_status)}</span>

  <div class="card">
    <label for="url">Invia qualsiasi articolo web al Kindle (Blog, Substack, Reddit, News...)</label>
    <input id="url" type="url" placeholder="https://..."/>
    <button onclick="sendUrl()">Estrai &amp; Invia al Kindle (RSS/Salvati)</button>
  </div>

  <div class="card">
    <label>Azioni rapide Kindle</label>
    <div class="row">
      <button class="sec" onclick="callApi('/sync', {{}})">Sync RSS ora</button>
      <button class="sec" onclick="callApi('/daily', {{}})">Genera Edizione Oggi</button>
    </div>
  </div>

  <div class="card">
    <label>Dossier AI · {html.escape(dos_stats)}</label>
    <div class="row">
      <button class="sec" onclick="callApi('/clusters/run', {{limit: 8}})">Cerca nuovi Dossier</button>
      <button class="sec" onclick="callApi('/clusters/consolidate', {{limit: 5}})">Consolida frammentati</button>
    </div>
    <ul class="dlist">{dos_html}</ul>
  </div>

  <div class="card">
    <label>Configura AI Assistant per KOReader (salvato solo su Proxmox)</label>
    <select id="prov">
      <option value="gemini">Google Gemini (gemini-2.5-flash)</option>
      <option value="openai">OpenAI / OpenRouter (gpt-4o-mini)</option>
    </select>
    <input id="aikey" type="password" placeholder="Incolla API Key..."/>
    <button class="sec" onclick="saveAiKey()">Salva API Key</button>
  </div>

  <pre id="out">Pronto.</pre>

  <div class="card">
    <label>Ultime evidenziazioni archiviate dal Kindle (/srv/kindle/annotations/rss)</label>
    <ul>{hl_html}</ul>
  </div>

<script>
const out = document.getElementById('out');
async function callApi(path, body) {{
  out.textContent = 'Esecuzione ' + path + '...';
  try {{
    const r = await fetch(path, {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json', 'X-Kindle-Token': '{API_TOKEN}'}},
      body: JSON.stringify(body)
    }});
    const txt = await r.text();
    out.textContent = txt;
  }} catch (e) {{ out.textContent = 'Errore: ' + e; }}
}}
function undoDossier(cid) {{
  if (!confirm('Ripristinare gli articoli originali del dossier ' + cid + '?')) return;
  callApi('/clusters/undo', {{cluster_id: cid}});
}}
function sendUrl() {{
  const url = document.getElementById('url').value.trim();
  if (!url) return;
  callApi('/save-url', {{url}});
}}
function saveAiKey() {{
  const provider = document.getElementById('prov').value;
  const key = document.getElementById('aikey').value.trim();
  if (!key) return;
  callApi('/ai/config', {{provider, key}});
  document.getElementById('aikey').value = '';
}}
</script>
</body>
</html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"[kindle-api] {self.address_string()} - {fmt % args}", flush=True)

    def _send_json(self, code: int, obj: Any) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _check_auth(self) -> bool:
        if not API_TOKEN:
            return True
        tok = self.headers.get("X-Kindle-Token") or ""
        if not tok:
            auth = self.headers.get("Authorization") or ""
            if auth.startswith("Bearer "):
                tok = auth[7:].strip()
        return tok == API_TOKEN

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(min(length, 256 * 1024)) if length > 0 else b"{}"
        try:
            return json.loads(raw.decode("utf-8", errors="replace"))
        except Exception:
            return {}

    def do_GET(self) -> None:
        if self.path == "/health":
            self._send_json(200, {"ok": True})
            return
        if self.path == "/clusters/status":
            self._send_json(200, ds.build_status_payload())
            return
        if self.path == "/feeds/dossiers.atom":
            xml_bytes = ds.build_atom_feed().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/atom+xml; charset=utf-8")
            self.send_header("Content-Length", str(len(xml_bytes)))
            self.end_headers()
            self.wfile.write(xml_bytes)
            return
        if self.path.startswith("/dossier/"):
            cid = self.path.split("/dossier/", 1)[1].split("?", 1)[0].strip("/")
            code, page_html = ds.render_dossier_page(cid)
            page_bytes = page_html.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page_bytes)))
            self.end_headers()
            self.wfile.write(page_bytes)
            return
        if self.path in ("/", "/save"):
            page = render_save_page().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)
            return
        self._send_json(404, {"ok": False, "error": "not_found"})

    def do_POST(self) -> None:
        if not self._check_auth():
            self._send_json(401, {"ok": False, "error": "unauthorized"})
            return
        body = self._read_json()

        try:
            if self.path == "/sync":
                batch = int(body.get("max_upload_batch", 12))
                res = krs.sync_once(dry_run=False, upgrade_existing=False, max_upload_batch=batch)
                if res.get("remaining_backlog", 0) > 0:
                    import subprocess
                    subprocess.Popen(["systemctl", "start", "--no-block", "kindle-rss-sync.service"])
                self._send_json(200, res)
            elif self.path == "/daily":
                res = kdd.generate_daily_digest(max_items=int(body.get("max_items", 24)), upload=True)
                self._send_json(200, res)
            elif self.path == "/clusters/run":
                import subprocess
                limit = int(body.get("limit", 10))
                cmd = ["/srv/kindle/venv/bin/python", "/srv/kindle/kindle_clusters.py", "run", "--limit", str(limit)]
                if body.get("force"):
                    cmd.append("--force")
                subprocess.Popen(cmd)
                self._send_json(202, {"ok": True, "started": True, "limit": limit})
            elif self.path == "/clusters/consolidate":
                import subprocess
                limit = int(body.get("limit", 5))
                cmd = ["/srv/kindle/venv/bin/python", "/srv/kindle/kindle_clusters.py", "consolidate", "--limit", str(limit)]
                subprocess.Popen(cmd)
                self._send_json(202, {"ok": True, "started": True, "limit": limit})
            elif self.path == "/clusters/undo":
                cid = str(body.get("cluster_id") or "").strip()
                if not cid:
                    self._send_json(400, {"ok": False, "error": "cluster_id mancante"})
                    return
                import kindle_clusters as kc
                res = kc.undo_cluster(cid)
                self._send_json(200 if res.get("ok") else 400, res)
            elif self.path == "/star":
                cfg = krs.load_config()
                mf = krs.MinifluxClient(cfg["miniflux_url"], cfg["api_key"])
                eid = body.get("entry_id")
                if not eid:
                    m = re.search(r"\[mf(\d+)\]", str(body.get("filename") or ""))
                    eid = int(m.group(1)) if m else None
                if not eid and body.get("chapter_title"):
                    chap = str(body.get("chapter_title")).strip()
                    # Daily digest chapter titles are formatted "Feed: Article Title"
                    q_title = chap.split(": ", 1)[1].strip() if ": " in chap else chap
                    q_enc = urllib.parse.quote(q_title[:60])
                    found = mf._req("GET", f"/v1/entries?search={q_enc}&limit=5")
                    entries = (found or {}).get("entries", [])
                    if entries:
                        eid = int(entries[0]["id"])
                if not eid:
                    self._send_json(400, {"ok": False, "error": "Articolo non trovato su Miniflux (sei sulla prima pagina/indice?)"})
                    return
                updated = mf.toggle_bookmark(int(eid))
                self._send_json(200, {
                    "ok": True,
                    "entry_id": int(eid),
                    "starred": bool(updated.get("starred")),
                    "title": updated.get("title", ""),
                })
            elif self.path == "/mark-read":
                cfg = krs.load_config()
                mf = krs.MinifluxClient(cfg["miniflux_url"], cfg["api_key"])
                eid = body.get("entry_id")
                if not eid:
                    m = re.search(r"\[mf(\d+)\]", str(body.get("filename") or ""))
                    eid = int(m.group(1)) if m else None
                if not eid:
                    self._send_json(400, {"ok": False, "error": "entry_id mancante"})
                    return
                eid = int(eid)
                mf.mark_read([eid])
                conn = krs.init_db(cfg["state_db"])
                row = conn.execute("SELECT rel_path FROM synced_entries WHERE entry_id=?", (eid,)).fetchone()
                conn.execute("UPDATE synced_entries SET state='read', updated_at=? WHERE entry_id=?", (int(time.time()), eid))
                conn.commit()
                if row and row[0] and not body.get("skip_kindle_delete"):
                    try:
                        krs.delete_from_kindle(cfg, [row[0]])
                    except Exception:
                        pass
                self._send_json(200, {"ok": True, "entry_id": eid, "status": "read"})
            elif self.path == "/mark-read-batch":
                cfg = krs.load_config()
                mf = krs.MinifluxClient(cfg["miniflux_url"], cfg["api_key"])
                raw_ids = body.get("entry_ids") or []
                eids = sorted({int(x) for x in raw_ids if str(x).isdigit()})
                if not eids:
                    self._send_json(200, {"ok": True, "marked": 0})
                    return
                mf.mark_read(eids)
                conn = krs.init_db(cfg["state_db"])
                now_ts = int(time.time())
                rels = []
                for eid in eids:
                    row = conn.execute("SELECT rel_path FROM synced_entries WHERE entry_id=?", (eid,)).fetchone()
                    if row and row[0]:
                        rels.append(row[0])
                    conn.execute("UPDATE synced_entries SET state='read', updated_at=? WHERE entry_id=?", (now_ts, eid))
                conn.commit()
                if rels and not body.get("skip_kindle_delete"):
                    try:
                        krs.delete_from_kindle(cfg, rels)
                    except Exception:
                        pass
                self._send_json(200, {"ok": True, "marked": len(eids)})
            elif self.path == "/save-url":
                res = save_url_to_kindle(str(body.get("url") or ""), str(body.get("category") or "Salvati"))
                self._send_json(200 if res.get("ok") else 400, res)
            elif self.path == "/ai/ask":
                ok, ans = ask_llm(
                    mode=str(body.get("mode") or "explain"),
                    text=str(body.get("text") or ""),
                    question=str(body.get("question") or ""),
                    title=str(body.get("title") or ""),
                )
                self._send_json(200, {"ok": ok, "answer": ans})
            elif self.path == "/ai/config":
                prov = str(body.get("provider") or "gemini")
                key = str(body.get("key") or "").strip()
                if not key:
                    self._send_json(400, {"ok": False, "error": "API key vuota"})
                    return
                cur = krs.load_env_file(str(AI_ENV_FILE))
                if prov == "gemini":
                    cur["GEMINI_API_KEY"] = key
                    cur.setdefault("GEMINI_MODEL", "gemini-2.5-flash")
                else:
                    cur["OPENAI_API_KEY"] = key
                    cur.setdefault("OPENAI_BASE_URL", "https://api.openai.com/v1")
                    cur.setdefault("OPENAI_MODEL", "gpt-4o-mini")
                AI_ENV_FILE.write_text("\n".join(f"{k}={v}" for k, v in cur.items()) + "\n", encoding="utf-8")
                os.chmod(AI_ENV_FILE, 0o600)
                self._send_json(200, {"ok": True, "provider": prov, "message": "API Key salvata su Proxmox!"})
            else:
                self._send_json(404, {"ok": False, "error": "unknown_endpoint"})
        except Exception as exc:
            self._send_json(500, {"ok": False, "error": str(exc)})


class ReadOnlyFeedHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        if self.path == "/health":
            data = json.dumps({"ok": True, "readonly": True}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path == "/feeds/dossiers.atom":
            xml_bytes = ds.build_atom_feed().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/atom+xml; charset=utf-8")
            self.send_header("Content-Length", str(len(xml_bytes)))
            self.end_headers()
            self.wfile.write(xml_bytes)
            return
        if self.path.startswith("/dossier/"):
            cid = self.path.split("/dossier/", 1)[1].split("?", 1)[0].strip("/")
            code, page_html = ds.render_dossier_page(cid)
            page_bytes = page_html.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page_bytes)))
            self.end_headers()
            self.wfile.write(page_bytes)
            return
        self.send_response(404)
        self.end_headers()


def main() -> int:
    ds.init_db().close()
    feed_srv = ThreadingHTTPServer(("0.0.0.0", 18086), ReadOnlyFeedHandler)
    t = threading.Thread(target=feed_srv.serve_forever, kwargs={"poll_interval": 10.0}, daemon=True)
    t.start()
    print("Read-only Dossier Atom feed listening on http://0.0.0.0:18086 (UFW scoped to Miniflux subnet)", flush=True)
    srv = ThreadingHTTPServer(("127.0.0.1", 18085), Handler)
    print("Kindle Companion API listening on http://127.0.0.1:18085", flush=True)
    srv.serve_forever(poll_interval=10.0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
