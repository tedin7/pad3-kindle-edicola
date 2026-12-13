#!/usr/bin/env python3
"""SQLite store, Markdown->HTML renderer, and RFC 4287 Atom feed builder for Option A Dossiers."""
from __future__ import annotations

import html
import os
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from xml.sax.saxutils import escape as xml_escape

DOSSIERS_DB = Path("/srv/kindle/state/dossiers.sqlite3")
FEED_TITLE = "Dossier Raggruppati"
FEED_SUBTITLE = "Rassegne tematiche Option A — sintesi multi-fonte (Capy Reader + Kindle)"
FEED_ID = "urn:proxmox-kindle:dossiers:v1"
PUBLIC_BASE_URL = os.environ.get("KINDLE_PUBLIC_BASE_URL", "http://127.0.0.1:18085").rstrip("/")
FEED_SELF_URL = os.environ.get("DOSSIER_FEED_SELF_URL", "http://192.168.112.1:18086/feeds/dossiers.atom")

_TRACKING_PARAM_EXACT = {
    "fbclid", "gclid", "dclid", "msclkid", "mc_cid", "mc_eid",
    "ref", "ref_src", "ref_url", "guccounter", "guce_referrer",
    "guce_referrer_sig", "ocid", "cmp", "ito", "taid", "via",
    "unlocked_article_code", "icid", "ncid", "cmpid",
}
_TRACKING_PARAM_PREFIXES = ("utm_", "at_", "ns_", "fb_", "ga_", "pk_")
_HOST_ALIASES = {
    "bbc.co.uk": "bbc.com",
    "m.bbc.co.uk": "bbc.com",
    "m.bbc.com": "bbc.com",
    "amp.theguardian.com": "theguardian.com",
}


def canonical_url(url: str) -> str:
    """Normalize an article URL for exact-article deduplication across feeds and RSS revisions."""
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
    except Exception:
        return raw.lower()
    scheme = (parts.scheme or "https").lower()
    if scheme == "http":
        scheme = "https"
    host = (parts.netloc or "").lower().strip()
    if host.endswith(":80"):
        host = host[:-3]
    elif host.endswith(":443"):
        host = host[:-4]
    if host.startswith("www."):
        host = host[4:]
    host = _HOST_ALIASES.get(host, host)
    path = re.sub(r"/+", "/", parts.path or "").rstrip("/")
    kept_q = []
    for k, v in parse_qsl(parts.query, keep_blank_values=False):
        kl = k.lower()
        if kl in _TRACKING_PARAM_EXACT or kl.startswith(_TRACKING_PARAM_PREFIXES):
            continue
        kept_q.append((k, v))
    kept_q.sort()
    query = urlencode(kept_q, doseq=True)
    return urlunsplit((scheme, host, path, query, ""))


def iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def init_db(db_path: Path = DOSSIERS_DB) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS entry_embeddings (
            entry_id INTEGER PRIMARY KEY,
            feed_id INTEGER NOT NULL,
            feed_title TEXT NOT NULL,
            title TEXT NOT NULL,
            published_at TEXT NOT NULL,
            text_hash TEXT NOT NULL,
            dim INTEGER NOT NULL,
            vec BLOB NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS clusters (
            cluster_id TEXT PRIMARY KEY,
            status TEXT NOT NULL DEFAULT "pending",
            version INTEGER NOT NULL DEFAULT 1,
            dossier_guid TEXT NOT NULL,
            miniflux_entry_id INTEGER,
            title TEXT NOT NULL,
            subtitle TEXT NOT NULL DEFAULT "",
            summary_md TEXT NOT NULL DEFAULT "",
            summary_html TEXT NOT NULL DEFAULT "",
            factsheet_json TEXT NOT NULL DEFAULT "",
            source_ids_json TEXT NOT NULL,
            source_meta_json TEXT NOT NULL,
            centroid BLOB,
            first_seen_at TEXT NOT NULL,
            last_article_at TEXT NOT NULL,
            synthesized_at TEXT,
            published_at TEXT,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS cluster_sources (
            entry_id INTEGER PRIMARY KEY,
            cluster_id TEXT NOT NULL,
            feed_title TEXT NOT NULL,
            title TEXT NOT NULL,
            url TEXT NOT NULL,
            published_at TEXT NOT NULL,
            marked_read_at TEXT,
            restored_at TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_clusters_status ON clusters(status);
        CREATE INDEX IF NOT EXISTS idx_cluster_sources_cid ON cluster_sources(cluster_id);
        """
    )
    conn.commit()
    return conn


def _inline_md(text: str) -> str:
    """Convert inline Markdown (**bold**, *italic*, [label](url), inline citation [1]) to clean HTML."""
    s = html.escape(text, quote=True)
    s = re.sub(
        r"\[([^\]]+)\]\((https?://[^)\s]+)\)",
        lambda m: f"<a href=\"{m.group(2)}\">{m.group(1)}</a>",
        s,
    )
    s = re.sub(r"\*\*([^*]+?)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"(?<!\*)\*([^*]+?)\*(?!\*)", r"<em>\1</em>", s)
    s = re.sub(r"\[(\d+(?:\s*,\s*\d+)*)\]", r"<sup>[\1]</sup>", s)
    return s




_BAD_IMG_RE = re.compile(
    r"(tracking|pixel|spacer|beacon|doubleclick|googlesyndication|adserver|gravatar|avatar|"
    r"emoji|smiley|icon[-_.]|logo[-_.]|favicon|badge|button|share[-_]|subscribe|newsletter|widget-|/themes/|/sample/|pocast|podcast|"
    r"1x1|blank\.(gif|png)|npr-rss-pixel|feedburner|scorecardresearch|quantserve)",
    re.I,
)
_VISUAL_FEED_RE = re.compile(
    r"(flowingdata|propublica|nautilus|ars technica|kottke|info data|infodata|valigia blu|il bo live|nature|quanta)",
    re.I,
)


_BBC_THUMB_RE = re.compile(
    r"(https?://ichef\.bbci\.co\.uk/(?:ace/standard|news)/)(?:144|208|240|320|400|480)(/)",
    re.I,
)


def upgrade_image_url(url: str) -> str:
    """Upgrade known low-res RSS thumbnail URLs (e.g. BBC 240px -> 976px) without touching signed URLs."""
    u = (url or "").strip()
    if not u:
        return u
    return _BBC_THUMB_RE.sub(r"\g<1>976\g<2>", u)


def extract_cluster_media(ordered_sources: list[dict[str, Any]], max_media: int = 5) -> list[dict[str, Any]]:
    """
    Deterministically extract up to max_media clean, high-res editorial images or inline SVG charts
    from raw/enriched source entries (preferring extra_hero og:image over low-res RSS thumbnails).
    """
    candidates: list[dict[str, Any]] = []
    seen_norm: set[str] = set()

    def norm_url(u: str) -> str:
        u2 = u.split("#", 1)[0].strip()
        base = u2.split("?", 1)[0].rstrip("/").lower()
        return base

    def is_tiny_thumb(u: str) -> bool:
        ul = u.lower()
        return bool(re.search(r"(/240/|/144/|[?&](?:w|width)=(?:140|150|180|200|240)\b)", ul))

    for idx, src in enumerate(ordered_sources, 1):
        raw_entry = src.get("entry") or {}
        content_html = src.get("raw_html") or raw_entry.get("content") or ""
        feed = (src.get("feed_title") or src.get("feed") or "RSS").strip()
        is_visual_feed = bool(_VISUAL_FEED_RE.search(feed))
        per_src_cap = 3 if is_visual_feed else 1
        taken_here = 0

        for m in re.finditer(r"<svg\b[^>]*>.*?</svg>", content_html, re.I | re.S):
            if taken_here >= per_src_cap:
                break
            svg = m.group(0)
            if len(svg) < 400:
                continue
            key = f"svg:{len(svg)}:{svg[:80]}"
            if key in seen_norm:
                continue
            seen_norm.add(key)
            candidates.append({
                "kind": "svg",
                "svg": svg,
                "caption": f"Grafico da {feed}",
                "feed": feed,
                "source_idx": idx,
                "priority": 100,
            })
            taken_here += 1

        extra_hero = upgrade_image_url((src.get("extra_hero") or "").strip())
        if extra_hero and taken_here < per_src_cap and not _BAD_IMG_RE.search(extra_hero):
            nu = norm_url(extra_hero)
            if nu not in seen_norm:
                seen_norm.add(nu)
                prio = 90 if is_visual_feed else 78
                if is_tiny_thumb(extra_hero):
                    prio -= 40
                candidates.append({
                    "kind": "img",
                    "url": extra_hero,
                    "alt": "",
                    "caption": "",
                    "feed": feed,
                    "source_idx": idx,
                    "priority": prio,
                })
                taken_here += 1

        if taken_here < per_src_cap:
            for m in re.finditer(r"<img\b[^>]*>", content_html, re.I):
                if taken_here >= per_src_cap:
                    break
                tag = m.group(0)
                sm = re.search(r"\bsrc=['\"](https?://[^'\"]+)['\"]", tag, re.I)
                if not sm:
                    continue
                url = upgrade_image_url(html.unescape(sm.group(1)).strip())
                if _BAD_IMG_RE.search(url):
                    continue
                wm = re.search(r"\bwidth=['\"]?(\d+)", tag, re.I)
                hm = re.search(r"\bheight=['\"]?(\d+)", tag, re.I)
                if (wm and int(wm.group(1)) < 180) or (hm and int(hm.group(1)) < 120):
                    continue
                nu = norm_url(url)
                if nu in seen_norm:
                    continue
                seen_norm.add(nu)
                am = re.search(r"\balt=['\"]([^'\"]*)['\"]", tag, re.I)
                alt = html.unescape(am.group(1)).strip() if am else ""
                if re.search(r"(front page of the guardian|podcast|subscribe|newsletter)", alt, re.I):
                    continue
                prio = 60
                if is_visual_feed:
                    prio += 20
                if alt and len(alt) >= 15:
                    prio += 15
                if is_tiny_thumb(url):
                    prio -= 40
                candidates.append({
                    "kind": "img",
                    "url": url,
                    "alt": alt[:180],
                    "caption": alt[:180],
                    "feed": feed,
                    "source_idx": idx,
                    "priority": prio,
                })
                taken_here += 1

        if taken_here == 0:
            for enc in (raw_entry.get("enclosures") or []):
                eurl = upgrade_image_url((enc.get("url") or "").strip())
                emime = (enc.get("mime_type") or "").lower()
                if not eurl or not ("image" in emime or re.search(r"\.(jpe?g|png|webp)(\?|$)", eurl, re.I)):
                    continue
                if _BAD_IMG_RE.search(eurl):
                    continue
                nu = norm_url(eurl)
                if nu in seen_norm:
                    continue
                seen_norm.add(nu)
                prio = 55 if is_visual_feed else 45
                if is_tiny_thumb(eurl):
                    prio -= 40
                candidates.append({
                    "kind": "img",
                    "url": eurl,
                    "alt": "",
                    "caption": "",
                    "feed": feed,
                    "source_idx": idx,
                    "priority": prio,
                })
                taken_here += 1
                break

    candidates.sort(key=lambda c: (c["priority"], -c["source_idx"]), reverse=True)
    chosen: list[dict[str, Any]] = []
    used_feeds: dict[str, int] = {}
    for c in candidates:
        if len(chosen) >= max_media:
            break
        ft = c["feed"]
        if used_feeds.get(ft, 0) >= (3 if _VISUAL_FEED_RE.search(ft) else 1):
            continue
        chosen.append(c)
        used_feeds[ft] = used_feeds.get(ft, 0) + 1
    return chosen


def _render_figure(item: dict[str, Any], is_en: bool = False) -> str:
    feed = html.escape(item.get("feed") or "RSS")
    sidx = int(item.get("source_idx") or 1)
    cap_txt = (item.get("caption") or "").strip()
    src_label = f"Source: {feed} [{sidx}]" if is_en else f"Fonte: {feed} [{sidx}]"
    full_cap = f"{html.escape(cap_txt)} — <em>{src_label}</em>" if cap_txt else f"<em>{src_label}</em>"
    if item.get("kind") == "svg":
        svg_raw = item["svg"]
        return f"<figure>{svg_raw}<figcaption>{full_cap}</figcaption></figure>"
    url = html.escape(item["url"], quote=True)
    alt = html.escape(cap_txt or feed, quote=True)
    return f"<figure><img src=\"{url}\" alt=\"{alt}\"/><figcaption>{full_cap}</figcaption></figure>"


def markdown_to_dossier_html(
    md_text: str,
    sources: list[dict[str, Any]],
    version: int = 1,
    pipeline_label: str = "Qwen3.5-4B + Gemma-4-E4B",
    lang: str = "it",
    media: list[dict[str, Any]] | None = None,
) -> tuple[str, str, str]:
    """
    Parse Option A Markdown into (title, subtitle, rich_html) and deterministically
    append the exact Fonti raggruppate section with clickable original URLs.
    """
    lines = [l.rstrip() for l in md_text.strip().splitlines()]
    title = ""
    subtitle = ""
    body_lines: list[str] = []

    cut_idx = len(lines)
    for idx, line in enumerate(lines):
        if re.match(r"^#{1,3}\s+(fonti\s+raggruppate|grouped\s+sources|sources)\b", line.strip(), re.I):
            cut_idx = idx
            break
    lines = lines[:cut_idx]

    for line in lines:
        st = line.strip()
        if not title and st.startswith("# ") and not st.startswith("## "):
            title = st[2:].strip().strip("*").strip()
            continue
        if title and not subtitle and not body_lines:
            if not st:
                continue
            if st.startswith("**") and st.endswith("**") and len(st) > 6:
                subtitle = st[2:-2].strip()
                continue
            if st.startswith(">"):
                subtitle = st.lstrip("> ").strip().strip("*")
                continue
        body_lines.append(line)

    if not title:
        title = sources[0].get("title", "Dossier") if sources else "Dossier"

    feeds = []
    for s in sources:
        ft = (s.get("feed_title") or s.get("feed") or "").strip()
        if ft and ft not in feeds:
            feeds.append(ft)
    n_arts = len(sources)
    n_feeds = len(feeds) or 1
    is_en = (lang or "it").lower().startswith("en")
    if is_en:
        ver_tag = f" · Updated v{version}" if version > 1 else ""
        outlet_word = "outlet" if n_feeds == 1 else "outlets"
        badge_text = f"DOSSIER · {n_arts} articles from {n_feeds} {outlet_word}{ver_tag}"
    else:
        ver_tag = f" · Aggiornamento v{version}" if version > 1 else ""
        outlet_word = "testata" if n_feeds == 1 else "testate"
        badge_text = f"DOSSIER · {n_arts} articoli da {n_feeds} {outlet_word}{ver_tag}"

    out: list[str] = []
    out.append(f"<p><strong>{html.escape(badge_text)}</strong></p>")
    if subtitle:
        out.append(f"<blockquote><p><strong>{_inline_md(subtitle)}</strong></p></blockquote>")
    media_list = list(media or [])
    if media_list:
        out.append(_render_figure(media_list[0], is_en=is_en))

    in_ul = False
    para_buf: list[str] = []

    def flush_para() -> None:
        nonlocal para_buf
        if para_buf:
            joined = " ".join(para_buf)
            out.append(f"<p>{_inline_md(joined)}</p>")
            para_buf = []

    def close_ul() -> None:
        nonlocal in_ul
        if in_ul:
            out.append("</ul>")
            in_ul = False

    for raw in body_lines:
        st = raw.strip()
        if not st:
            flush_para()
            continue
        if st.startswith("### "):
            flush_para()
            close_ul()
            out.append(f"<h3>{_inline_md(st[4:].strip())}</h3>")
            continue
        if st.startswith("## "):
            flush_para()
            close_ul()
            out.append(f"<h2>{_inline_md(st[3:].strip())}</h2>")
            continue
        if st.startswith("# "):
            flush_para()
            close_ul()
            out.append(f"<h2>{_inline_md(st[2:].strip())}</h2>")
            continue
        if re.match(r"^[-*•]\s+", st):
            flush_para()
            if not in_ul:
                out.append("<ul>")
                in_ul = True
            item = re.sub(r"^[-*•]\s+", "", st)
            out.append(f"<li>{_inline_md(item)}</li>")
            continue
        if st.startswith(">"):
            flush_para()
            close_ul()
            qtext = st.lstrip("> ")
            out.append(f"<blockquote><p>{_inline_md(qtext)}</p></blockquote>")
            continue
        close_ul()
        para_buf.append(st)

    flush_para()
    close_ul()

    if len(media_list) > 1:
        vis_hdr = "Charts &amp; Visuals from Sources" if is_en else "Immagini e grafici dalle fonti"
        out.append(f"<h2>{vis_hdr}</h2>")
        for m_item in media_list[1:]:
            out.append(_render_figure(m_item, is_en=is_en))

    out.append("<hr/>")
    src_hdr = f"Grouped Sources ({n_arts})" if is_en else f"Fonti raggruppate ({n_arts})"
    out.append(f"<h2>{src_hdr}</h2>")
    out.append("<ol>")
    for s in sources:
        ft = html.escape((s.get("feed_title") or s.get("feed") or "RSS").strip())
        stitle = html.escape((s.get("title") or "").strip())
        surl = html.escape((s.get("url") or "").strip(), quote=True)
        dt = (s.get("published_at") or "")[:16].replace("T", " ")
        dt_part = f" <em>({html.escape(dt)})</em>" if dt else ""
        if surl:
            out.append(f"<li><strong>{ft}</strong> — <a href=\"{surl}\">{stitle}</a>{dt_part}</li>")
        else:
            out.append(f"<li><strong>{ft}</strong> — {stitle}{dt_part}</li>")
    out.append("</ol>")
    if is_en:
        foot_txt = (
            f"Local synthesis ({html.escape(pipeline_label)}) · "
            "Original source articles were marked read in Miniflux."
        )
    else:
        foot_txt = (
            f"Sintesi locale ({html.escape(pipeline_label)}) · "
            "Gli articoli originali sono stati marcati come letti in Miniflux."
        )
    out.append(f"<p><small>{foot_txt}</small></p>")

    return title, subtitle, "\n".join(out)


def build_atom_feed(limit: int = 100, db_path: Path = DOSSIERS_DB) -> str:
    conn = init_db(db_path)
    rows = conn.execute(
        """
        SELECT cluster_id, version, dossier_guid, title, subtitle, summary_html,
               source_meta_json, published_at, updated_at
        FROM clusters
        WHERE status IN ("published", "ready") AND summary_html != ""
        ORDER BY MAX(COALESCE(updated_at, ""), COALESCE(published_at, "")) DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    conn.close()

    feed_updated = max((rows[0]["updated_at"] or ""), (rows[0]["published_at"] or "")) if rows else iso_now()
    parts = [
        "<?xml version=\"1.0\" encoding=\"utf-8\"?>",
        "<feed xmlns=\"http://www.w3.org/2005/Atom\">",
        f"  <id>{xml_escape(FEED_ID)}</id>",
        f"  <title>{xml_escape(FEED_TITLE)}</title>",
        f"  <subtitle>{xml_escape(FEED_SUBTITLE)}</subtitle>",
        f"  <updated>{xml_escape(feed_updated)}</updated>",
        f"  <link rel=\"self\" href=\"{xml_escape(FEED_SELF_URL)}\"/>",
        f"  <link rel=\"alternate\" href=\"{xml_escape(PUBLIC_BASE_URL)}/\"/>",
    ]
    for r in rows:
        cid = r["cluster_id"]
        guid = r["dossier_guid"]
        upd = r["updated_at"] or r["published_at"] or iso_now()
        pub = max(r["published_at"] or "", upd)
        title = r["title"]
        ver = int(r["version"] or 1)
        shtml = r["summary_html"]
        try:
            srcs = json.loads(r["source_meta_json"] or "[]")
        except Exception:
            srcs = []
        n_srcs = len(srcs)
        feeds = []
        for s in srcs:
            ft = (s.get("feed_title") or s.get("feed") or "").strip()
            if ft and ft not in feeds:
                feeds.append(ft)
        author_name = ", ".join(feeds[:4]) + (f" (+{len(feeds)-4})" if len(feeds) > 4 else "")
        if not author_name:
            author_name = "Dossier Raggruppati"
        disp_title = title
        # Keep clean editorial headline without (vN) noise
        link = f"{PUBLIC_BASE_URL}/dossier/{cid}?v={ver}"
        parts.extend([
            "  <entry>",
            f"    <id>{xml_escape(guid)}</id>",
            f"    <title>{xml_escape(disp_title)}</title>",
            f"    <link rel=\"alternate\" type=\"text/html\" href=\"{xml_escape(link)}\"/>",
            f"    <published>{xml_escape(pub)}</published>",
            f"    <updated>{xml_escape(upd)}</updated>",
            f"    <author><name>{xml_escape(author_name)}</name></author>",
            "    <category term=\"Dossier\"/>",
            f"    <content type=\"html\">{xml_escape(shtml)}</content>",
            "  </entry>",
        ])
    parts.append("</feed>")
    return "\n".join(parts) + "\n"


def render_dossier_page(cluster_id: str, db_path: Path = DOSSIERS_DB) -> tuple[int, str]:
    conn = init_db(db_path)
    row = conn.execute(
        "SELECT cluster_id, version, title, subtitle, summary_html, published_at FROM clusters WHERE cluster_id=?",
        (cluster_id,),
    ).fetchone()
    conn.close()
    if not row:
        return 404, "<h1>Dossier non trovato</h1>"
    title = html.escape(row["title"])
    body = row["summary_html"]
    pub = html.escape((row["published_at"] or "")[:16].replace("T", " "))
    page = f"""<!doctype html>
<html lang="it"><head><meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>{title}</title>
<style>
body{{font-family:Georgia,serif;max-width:740px;margin:28px auto;padding:0 18px;line-height:1.62;color:#1b1b1b;background:#faf9f5;}}
h1{{font-size:1.75rem;line-height:1.22;margin-bottom:.4rem;}}
h2{{font-size:1.2rem;margin-top:1.5rem;border-bottom:1px solid #ddd;padding-bottom:.25rem;}}
blockquote{{border-left:3px solid #222;margin:1rem 0;padding:.2rem 1rem;background:#f1efe8;}}
sup{{font-size:.75em;color:#555;}}
a{{color:#1a4b8c;}}
.meta{{font-family:system-ui,sans-serif;font-size:.85rem;color:#666;margin-bottom:1.2rem;}}
</style></head><body>
<div class="meta">Dossier Raggruppati · {pub} · ID: {html.escape(cluster_id)}</div>
<h1>{title}</h1>
{body}
</body></html>"""
    return 200, page


def build_status_payload(db_path: Path | None = None) -> dict[str, Any]:
    import subprocess
    from datetime import timedelta

    conn = init_db(db_path or DOSSIERS_DB)
    now_dt = datetime.now(timezone.utc)
    cut_24h = (now_dt - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
    cut_7d = (now_dt - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")

    emb_count = int(conn.execute("SELECT COUNT(*) FROM entry_embeddings").fetchone()[0])
    pub_rows = conn.execute(
        """
        SELECT cluster_id, version, miniflux_entry_id, title, source_ids_json,
               source_meta_json, published_at, updated_at
        FROM clusters
        WHERE status = ?
        ORDER BY COALESCE(published_at, updated_at) DESC
        """,
        ("published",),
    ).fetchall()
    conn.close()

    total_pub = len(pub_rows)
    pub_24h = 0
    pub_7d = 0
    sources_merged = 0
    dups_removed = 0
    recent = []
    for r in pub_rows:
        ts = r["published_at"] or r["updated_at"] or ""
        if ts >= cut_24h:
            pub_24h += 1
        if ts >= cut_7d:
            pub_7d += 1
        try:
            sids = json.loads(r["source_ids_json"] or "[]")
        except Exception:
            sids = []
        n_src = len(sids)
        sources_merged += n_src
        dups_removed += max(0, n_src - 1)
        if len(recent) < 15:
            try:
                smeta = json.loads(r["source_meta_json"] or "[]")
            except Exception:
                smeta = []
            feeds = []
            for m in smeta:
                ft = (m.get("feed_title") or "").strip()
                if ft and ft not in feeds:
                    feeds.append(ft)
            recent.append({
                "cluster_id": r["cluster_id"],
                "miniflux_entry_id": r["miniflux_entry_id"],
                "version": int(r["version"] or 1),
                "title": r["title"],
                "sources_count": n_src,
                "feeds": feeds[:5],
                "published_at": ts,
            })

    models_spec = [
        ("embeddinggemma-300M", Path("/srv/kindle/models/embeddinggemma-300M-Q8_0.gguf"), "Clustering IT<->EN"),
        ("Qwen3.5-4B-Q4_K_M", Path("/srv/kindle/models/Qwen3.5-4B-Q4_K_M.gguf"), "Stadio 1 · Fact-Sheet"),
        ("gemma-4-E4B-it-IQ4_XS", Path("/srv/kindle/models/gemma-4-E4B-it-IQ4_XS.gguf"), "Stadio 2 · Editor & Fact-Check"),
    ]
    models_info = []
    total_mb = 0.0
    all_present = True
    for name, mp, role in models_spec:
        ex = mp.is_file()
        sz_mb = round(mp.stat().st_size / (1024 * 1024), 1) if ex else 0.0
        total_mb += sz_mb
        if not ex:
            all_present = False
        models_info.append({"nome": name, "ruolo": role, "presente": ex, "dimensione_mb": sz_mb})

    try:
        timer_state = subprocess.run(
            ["systemctl", "is-enabled", "kindle-clusters.timer"], text=True, capture_output=True
        ).stdout.strip() or "disabled"
    except Exception:
        timer_state = "unknown"
    llama_bin = Path("/srv/kindle/llama/current/llama-server").is_file()

    return {
        "ok": True,
        "updated_at": iso_now(),
        "host": "proxmox",
        "cpu": "AMD Ryzen 5 PRO 5650U + Radeon Vega 7 iGPU (Vulkan RADV RENOIR, 8 GiB UMA)",
        "runtime": "llama.cpp b13171 Vulkan iGPU · systemd oneshot (Nice=19, MemoryMax=6G)",
        "llama_bin_presente": llama_bin,
        "modelli_presenti": all_present,
        "modelli": models_info,
        "dimensione_totale_mb": round(total_mb, 1),
        "timer_stato": timer_state,
        "stato": "attivo" if (llama_bin and all_present) else "degradato",
        "embeddings_cached": emb_count,
        "clusters_published": total_pub,
        "clusters_24h": pub_24h,
        "clusters_7d": pub_7d,
        "sources_merged": sources_merged,
        "duplicates_removed": dups_removed,
        "last_published_at": recent[0]["published_at"] if recent else None,
        "recent": recent,
    }
