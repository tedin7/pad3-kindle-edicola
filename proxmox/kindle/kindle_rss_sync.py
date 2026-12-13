#!/srv/kindle/venv/bin/python
"""Bidirectional Miniflux <-> Kindle (KOReader) EPUB sync engine (v3 — Full Edition).

Pillars integrated here:
- Enhanced full-text extraction (Miniflux scraper + trafilatura fallback, including
  external Hacker News links).
- Embedded images & charts: WebP/PNG/JPEG/GIF + external & inline SVG -> 300 ppi
  crisp grayscale PNG via CairoSVG + Pillow composited on pure white.
- Auto-generated 600x800 editorial magazine cover for EVERY EPUB.
- Automatic KOReader highlights & notes archiver (Obsidian-ready Markdown + JSONL
  in /srv/kindle/annotations/rss/) before any read EPUB is cleaned up.
- File-locked (flock) for safe concurrent calls from systemd timer + KOReader plugin.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import html
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont, ImageOps

try:
    import cairosvg
except Exception:
    cairosvg = None

try:
    import trafilatura
except Exception:
    trafilatura = None

EPUB_FORMAT_VERSION = 4

FONT_SERIF_BOLD = "/usr/share/fonts/truetype/liberation2/LiberationSerif-Bold.ttf"
FONT_SERIF_REG = "/usr/share/fonts/truetype/liberation2/LiberationSerif-Regular.ttf"
FONT_SANS_BOLD = "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf"
FONT_SANS_REG = "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf"

MAX_IMAGES_PER_ARTICLE = 18
MAX_IMAGE_DOWNLOAD_BYTES = 6 * 1024 * 1024
IMAGE_MAX_WIDTH = 1000
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"

TRACKER_URL_RE = re.compile(
    r"(doubleclick|googlesyndication|googletagmanager|google-analytics|facebook\.com/tr|"
    r"pixel\.wp\.com|stats\.wp\.com|feeds\.feedburner\.com/~r|scorecardresearch|quantserve|"
    r"gravatar\.com/avatar|s\.w\.org/images/core/emoji|twemoji|1x1|spacer\.gif|"
    r"favicon|apple-touch-icon|/avatar|/avatars/|/emoji|/smilies|/badges?/|"
    r"placeholder\.(png|jpg|webp|gif)|loading\.(gif|png|svg)|spinner\.|"
    r"social[-_]?icon|share[-_]?icon|/icons?/|sprite\.|"
    r"logo[-_]?(small|icon|mini|dark|light|white)?\.(png|svg|webp)|"
    r"wp-includes/images/|-[1-9][0-9]x[1-9][0-9]\.)",
    re.I,
)

ANNOTATIONS_DIR = Path("/srv/kindle/annotations/rss")
LOCK_FILE = Path("/srv/kindle/state/rss_sync.lock")


def load_env_file(path: str) -> dict[str, str]:
    env: dict[str, str] = {}
    p = Path(path)
    if not p.is_file():
        return env
    for raw in p.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def load_config() -> dict[str, Any]:
    cfg = load_env_file("/srv/kindle/rss-sync.env")
    cred_file = cfg.get("MINIFLUX_CRED_FILE", "/srv/miniflux/credentials.env")
    creds = load_env_file(cred_file)
    api_key = os.environ.get("MINIFLUX_API_KEY") or creds.get("MINIFLUX_API_KEY", "")
    if not api_key:
        raise RuntimeError(f"MINIFLUX_API_KEY not found in {cred_file}")
    return {
        "miniflux_url": cfg.get("MINIFLUX_URL", "http://127.0.0.1:8085").rstrip("/"),
        "api_key": api_key,
        "ssh_config": cfg.get("KINDLE_SSH_CONFIG", "/srv/kindle/ssh/config"),
        "ssh_host": cfg.get("KINDLE_SSH_HOST", "kindle"),
        "kindle_rss_dir": cfg.get("KINDLE_RSS_DIR", "/mnt/us/RSS").rstrip("/"),
        "state_db": cfg.get("STATE_DB", "/srv/kindle/state/rss_sync.sqlite3"),
        "max_articles": int(cfg.get("MAX_ARTICLES", "50")),
        "read_threshold": float(cfg.get("READ_THRESHOLD", "0.85")),
        "mark_read_on_delete": cfg.get("MARK_READ_ON_DELETE", "1") == "1",
        "clean_read_from_kindle": cfg.get("CLEAN_READ_FROM_KINDLE", "1") == "1",
        "fetch_full_content": cfg.get("FETCH_FULL_CONTENT", "1") == "1",
    }


class MinifluxClient:
    def __init__(self, base_url: str, api_key: str) -> None:
        self.base_url = base_url
        self.api_key = api_key

    def _req(self, method: str, path: str, payload: Any = None, timeout: int = 20) -> Any:
        url = f"{self.base_url}{path}"
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"X-Auth-Token": self.api_key, "Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            if not raw:
                return None
            return json.loads(raw.decode("utf-8", errors="replace"))

    def get_entry(self, entry_id: int) -> dict[str, Any]:
        return self._req("GET", f"/v1/entries/{entry_id}")

    def get_unread_entries(self, limit: int = 0) -> list[dict[str, Any]]:
        by_id: dict[int, dict[str, Any]] = {}
        page_size = 500
        unlimited = (limit is None or limit <= 0)

        def _fetch_paginated(extra_query: str) -> None:
            offset = 0
            while True:
                if not unlimited and len(by_id) >= limit:
                    break
                req_limit = page_size if unlimited else min(page_size, limit - len(by_id))
                if req_limit <= 0:
                    break
                res = self._req(
                    "GET",
                    f"/v1/entries?status=unread{extra_query}&order=published_at&direction=desc&limit={req_limit}&offset={offset}",
                )
                entries = (res or {}).get("entries") or []
                if not entries:
                    break
                for e in entries:
                    eid = int(e["id"])
                    if eid not in by_id:
                        by_id[eid] = e
                        if not unlimited and len(by_id) >= limit:
                            return
                if len(entries) < req_limit:
                    break
                offset += len(entries)

        _fetch_paginated("&starred=true")
        _fetch_paginated("")
        return list(by_id.values())

    def fetch_full_content(self, entry_id: int) -> str | None:
        try:
            res = self._req("GET", f"/v1/entries/{entry_id}/fetch-content", timeout=18)
            return (res or {}).get("content")
        except Exception:
            return None

    def mark_read(self, entry_ids: list[int]) -> None:
        if not entry_ids:
            return
        for i in range(0, len(entry_ids), 500):
            self._req("PUT", "/v1/entries", {"entry_ids": entry_ids[i:i+500], "status": "read"})

    def toggle_bookmark(self, entry_id: int) -> dict[str, Any]:
        self._req("PUT", f"/v1/entries/{entry_id}/bookmark")
        return self.get_entry(entry_id)


def _plain_text_len(raw_html: str) -> int:
    return len(re.sub(r"<[^>]+>", " ", raw_html or "").strip())


def extract_with_trafilatura(url: str) -> tuple[str | None, dict[str, str]]:
    """Fetch and extract full clean HTML + metadata from any URL using trafilatura."""
    meta: dict[str, str] = {}
    if not trafilatura or not url or not url.startswith(("http://", "https://")):
        return None, meta
    try:
        downloaded = trafilatura.fetch_url(url)
        if not downloaded:
            return None, meta
        bm = trafilatura.extract_metadata(downloaded)
        if bm:
            if bm.title:
                meta["title"] = bm.title
            if bm.author:
                meta["author"] = bm.author
            if bm.date:
                meta["date"] = bm.date
            if bm.sitename:
                meta["sitename"] = bm.sitename
            if bm.image:
                meta["image"] = bm.image
        extracted = trafilatura.extract(
            downloaded,
            output_format="html",
            include_images=True,
            include_tables=True,
            include_formatting=True,
            include_links=True,
            favor_precision=False,
        )
        return extracted, meta
    except Exception:
        return None, meta


def enrich_entry_content(mf: MinifluxClient, entry: dict[str, Any], fetch_full: bool = True) -> tuple[str, str | None]:
    """Return best (content_html, extra_hero_url) for a Miniflux entry."""
    eid = int(entry["id"])
    content = entry.get("content") or ""
    url = entry.get("url") or ""
    extra_hero: str | None = None
    if not fetch_full:
        return content, extra_hero

    plain_len = _plain_text_len(content)
    has_img = ("<img" in content.lower()) or ("<svg" in content.lower())
    feed_title = ((entry.get("feed") or {}).get("title") or "").lower()
    is_hn = "hacker news" in feed_title
    if "dossier" in feed_title or "/dossier/" in url:
        return content, extra_hero

    # 1. Try Miniflux built-in scraper first if short or missing media
    if plain_len < 1500 or not has_img or is_hn:
        fetched = mf.fetch_full_content(eid)
        if fetched:
            f_len = _plain_text_len(fetched)
            if f_len > plain_len + 120 or (fetched.lower().count("<img") > content.lower().count("<img") and f_len >= plain_len * 0.7):
                content = fetched
                plain_len = f_len
                has_img = ("<img" in content.lower()) or ("<svg" in content.lower())

    # 2. Fallback to trafilatura if still short (< 1200 chars) or HN link-only
    if url and (plain_len < 1200 or (is_hn and plain_len < 1800)):
        t_html, t_meta = extract_with_trafilatura(url)
        if t_meta.get("image"):
            extra_hero = t_meta["image"]
        if t_html:
            t_len = _plain_text_len(t_html)
            if t_len > plain_len + 180 or (t_html.lower().count("<img") > content.lower().count("<img") and t_len >= plain_len * 0.8):
                content = t_html
    return content, extra_hero


def _svg_intrinsic_size(svg_head: str) -> tuple[float | None, float | None]:
    wm = re.search(r'\bwidth=["\']?([0-9]+(?:\.[0-9]+)?)(?:px)?["\']?', svg_head, re.I)
    hm = re.search(r'\bheight=["\']?([0-9]+(?:\.[0-9]+)?)(?:px)?["\']?', svg_head, re.I)
    if wm and hm:
        try:
            return float(wm.group(1)), float(hm.group(1))
        except ValueError:
            pass
    vb = re.search(r'\bviewBox=["\']?\s*[-0-9.]+[,\s]+[-0-9.]+[,\s]+([0-9.]+)[,\s]+([0-9.]+)', svg_head, re.I)
    if vb:
        try:
            return float(vb.group(1)), float(vb.group(2))
        except ValueError:
            pass
    return None, None


def rasterize_svg_to_png(svg_bytes: bytes) -> tuple[bytes, str, str, int, int, Image.Image] | None:
    """Render an SVG (chart/diagram) to a crisp 300 ppi grayscale PNG on pure white. Rejects UI icons."""
    if not cairosvg or not svg_bytes or len(svg_bytes) < 260:
        return None
    try:
        head = svg_bytes[:600].decode("utf-8", errors="ignore")
        sw, sh = _svg_intrinsic_size(head)
        if sw is not None and sh is not None:
            if sw <= 140 or sh <= 100:
                return None
            if sw < 180 and sh < 180:
                return None
        target_w = IMAGE_MAX_WIDTH
        if sw is not None and sw < IMAGE_MAX_WIDTH:
            target_w = max(240, min(IMAGE_MAX_WIDTH, int(sw * 1.5)))
        png_bytes = cairosvg.svg2png(
            bytestring=svg_bytes,
            output_width=target_w,
            background_color="white",
        )
        im = Image.open(io.BytesIO(png_bytes))
        im.load()
        if im.width < 180 or im.height < 110:
            return None
        if im.mode in ("RGBA", "LA"):
            rgba = im.convert("RGBA")
            white = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            im = Image.alpha_composite(white, rgba).convert("RGB")
        gray = ImageOps.autocontrast(ImageOps.grayscale(im), cutoff=0.3)
        out = io.BytesIO()
        gray.save(out, format="PNG", optimize=True)
        return out.getvalue(), "png", "image/png", gray.width, gray.height, gray
    except Exception:
        return None


def _pick_src_from_attrs(attrs: dict[str, str | None], base_url: str) -> str | None:
    candidates = [
        attrs.get("data-src"),
        attrs.get("data-lazy-src"),
        attrs.get("data-original"),
        attrs.get("src"),
    ]
    srcset = attrs.get("srcset") or attrs.get("data-srcset") or ""
    if srcset:
        best_url = None
        best_w = -1
        for part in srcset.split(","):
            tokens = part.strip().split()
            if not tokens:
                continue
            u = tokens[0]
            w = 0
            if len(tokens) > 1 and tokens[1].endswith("w"):
                try:
                    w = int(tokens[1][:-1])
                except ValueError:
                    w = 0
            if w <= 1400 and w > best_w:
                best_w = w
                best_url = u
        if best_url:
            candidates.insert(0, best_url)

    for c in candidates:
        if not c:
            continue
        c = c.strip()
        if not c:
            continue
        if c.startswith("inline-svg://"):
            return c
        if c.startswith("data:"):
            continue
        full = urllib.parse.urljoin(base_url, c)
        if full.startswith(("http://", "https://")) and not TRACKER_URL_RE.search(full):
            return full
    return None


def download_and_optimize_image(
    url: str, referer: str = ""
) -> tuple[bytes, str, str, int, int, Image.Image] | None:
    if not url or TRACKER_URL_RE.search(url):
        return None
    headers = {"User-Agent": USER_AGENT, "Accept": "image/svg+xml,image/avif,image/webp,image/png,image/jpeg,*/*;q=0.8"}
    if referer:
        headers["Referer"] = referer
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=8) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            raw = resp.read(MAX_IMAGE_DOWNLOAD_BYTES + 1)
            if len(raw) > MAX_IMAGE_DOWNLOAD_BYTES or len(raw) < 128:
                return None
    except Exception:
        return None

    # Handle external SVG charts cleanly via CairoSVG!
    if "svg" in ctype or url.lower().split("?")[0].endswith(".svg") or raw.lstrip()[:64].startswith((b"<svg", b"<?xml")):
        if b"<svg" in raw[:512].lower():
            return rasterize_svg_to_png(raw)
        return None

    try:
        im = Image.open(io.BytesIO(raw))
        im.load()
    except Exception:
        return None

    w, h = im.size
    if w < 200 or h < 130:
        return None
    if (w / max(1, h)) > 6.0 or (h / max(1, w)) > 4.5:
        return None

    orig_fmt = (im.format or "").upper()
    has_alpha = im.mode in ("RGBA", "LA") or ("transparency" in im.info)

    if has_alpha:
        rgba = im.convert("RGBA")
        white = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        im = Image.alpha_composite(white, rgba).convert("RGB")
    elif im.mode != "RGB":
        im = im.convert("RGB")

    gray = ImageOps.grayscale(im)
    gray = ImageOps.autocontrast(gray, cutoff=0.5)

    if gray.width > IMAGE_MAX_WIDTH:
        new_h = max(1, int(round(gray.height * (IMAGE_MAX_WIDTH / gray.width))))
        gray = gray.resize((IMAGE_MAX_WIDTH, new_h), Image.Resampling.LANCZOS)

    is_chart_like = (orig_fmt in ("PNG", "GIF")) or (gray.width * gray.height <= 450_000 and has_alpha)
    out = io.BytesIO()
    if is_chart_like:
        gray.save(out, format="PNG", optimize=True)
        if out.tell() > 450_000:
            out = io.BytesIO()
            gray.save(out, format="JPEG", quality=86, optimize=True)
            return out.getvalue(), "jpg", "image/jpeg", gray.width, gray.height, gray
        return out.getvalue(), "png", "image/png", gray.width, gray.height, gray
    else:
        gray.save(out, format="JPEG", quality=85, optimize=True)
        return out.getvalue(), "jpg", "image/jpeg", gray.width, gray.height, gray


def _load_font(path: str, size: int) -> Any:
    try:
        return ImageFont.truetype(path, size)
    except Exception:
        return ImageFont.load_default()


def _wrap_text(draw: ImageDraw.ImageDraw, text: str, font: Any, max_width: int, max_lines: int) -> list[str]:
    words = text.split()
    lines: list[str] = []
    cur = ""
    for w in words:
        test = f"{cur} {w}".strip()
        bbox = draw.textbbox((0, 0), test, font=font)
        if (bbox[2] - bbox[0]) <= max_width or not cur:
            cur = test
        else:
            lines.append(cur)
            cur = w
            if len(lines) >= max_lines - 1:
                break
    if cur:
        lines.append(cur)
    if len(lines) == max_lines and len(" ".join(lines).split()) < len(words):
        last = lines[-1]
        while last:
            bbox = draw.textbbox((0, 0), last + "…", font=font)
            if (bbox[2] - bbox[0]) <= max_width:
                lines[-1] = last + "…"
                break
            last = last[:-1].rstrip()
    return lines[:max_lines]


def build_cover_image(
    title: str,
    feed_title: str,
    category: str,
    pub_date: str,
    reading_time: int,
    starred: bool,
    hero_im: Image.Image | None,
) -> bytes:
    W, H = 600, 800
    canvas = Image.new("L", (W, H), 255)
    draw = ImageDraw.Draw(canvas)

    f_kicker = _load_font(FONT_SANS_BOLD, 22)
    f_meta = _load_font(FONT_SANS_REG, 20)
    f_feed = _load_font(FONT_SANS_BOLD, 24)

    draw.rectangle([0, 0, W, 68], fill=20)
    kicker = f"{'★ ' if starred else ''}{category.upper()}"
    draw.text((34, 21), kicker[:36], fill=255, font=f_kicker)
    if pub_date:
        db = draw.textbbox((0, 0), pub_date, font=f_meta)
        draw.text((W - 34 - (db[2] - db[0]), 23), pub_date, fill=215, font=f_meta)

    if hero_im is not None:
        img_box_w, img_box_h = W - 68, 360
        img_top = 92
        aspect = hero_im.width / max(1, hero_im.height)
        if 0.65 <= aspect <= 2.2:
            fitted = ImageOps.fit(hero_im, (img_box_w, img_box_h), method=Image.Resampling.LANCZOS)
            canvas.paste(fitted, (34, img_top))
        else:
            contained = ImageOps.contain(hero_im, (img_box_w, img_box_h), method=Image.Resampling.LANCZOS)
            px = 34 + (img_box_w - contained.width) // 2
            py = img_top + (img_box_h - contained.height) // 2
            canvas.paste(contained, (px, py))
        draw.rectangle([34, img_top, 34 + img_box_w, img_top + img_box_h], outline=120, width=2)

        title_top = img_top + img_box_h + 30
        f_title = _load_font(FONT_SERIF_BOLD, 34 if len(title) < 70 else 29)
        lines = _wrap_text(draw, title, f_title, W - 68, max_lines=5)
        y = title_top
        for line in lines:
            draw.text((34, y), line, fill=10, font=f_title)
            y += 42 if len(title) < 70 else 36
    else:
        draw.rectangle([22, 90, W - 22, H - 22], outline=30, width=3)
        draw.rectangle([30, 98, W - 30, H - 30], outline=140, width=1)

        f_title = _load_font(FONT_SERIF_BOLD, 44 if len(title) < 55 else 36)
        lines = _wrap_text(draw, title, f_title, W - 108, max_lines=7)
        line_h = 54 if len(title) < 55 else 44
        block_h = len(lines) * line_h
        y = max(165, (H - 120 - block_h) // 2)
        draw.line([(54, y - 28), (190, y - 28)], fill=20, width=5)
        for line in lines:
            draw.text((54, y), line, fill=10, font=f_title)
            y += line_h
        draw.line([(54, y + 22), (W - 54, y + 22)], fill=150, width=1)

    draw.line([(34, H - 96), (W - 34, H - 96)], fill=160, width=1)
    draw.text((34, H - 78), feed_title[:34], fill=25, font=f_feed)
    if reading_time:
        rt = f"~{reading_time} min"
        rb = draw.textbbox((0, 0), rt, font=f_meta)
        draw.text((W - 34 - (rb[2] - rb[0]), H - 75), rt, fill=80, font=f_meta)

    buf = io.BytesIO()
    canvas.save(buf, format="JPEG", quality=86, optimize=True)
    return buf.getvalue()


ALLOWED_TAGS = {
    "p", "br", "hr", "h1", "h2", "h3", "h4", "h5", "h6",
    "ul", "ol", "li", "dl", "dt", "dd",
    "blockquote", "pre", "code", "em", "i", "strong", "b", "u", "s", "sub", "sup",
    "a", "span", "figure", "figcaption",
    "table", "thead", "tbody", "tr", "th", "td",
}
VOID_TAGS = {"br", "hr"}
SKIP_CONTENT_TAGS = {"script", "style", "noscript", "iframe", "form", "button", "input", "nav", "aside", "footer"}

INLINE_SVG_RE = re.compile(r"<svg\b[^>]*>.*?</svg>", re.I | re.S)


def preprocess_inline_svgs(raw_html: str) -> tuple[str, dict[str, bytes]]:
    """Extract substantial inline <svg> charts into placeholders so CairoSVG renders them."""
    svgs: dict[str, bytes] = {}
    if not raw_html or "<svg" not in raw_html.lower():
        return raw_html, svgs

    def repl(m: re.Match) -> str:
        block = m.group(0)
        # Skip UI icons (< 350 bytes or small intrinsic width/height/viewBox)
        if len(block) < 260:
            return ""
        sw, sh = _svg_intrinsic_size(block[:400])
        if sw is not None and sh is not None and (sw <= 140 or sh <= 100):
            return ""
        # Ensure xmlns exists for CairoSVG
        if "xmlns=" not in block[:200]:
            block = re.sub(r"<svg\b", '<svg xmlns="http://www.w3.org/2000/svg"', block, count=1, flags=re.I)
        key = f"inline-svg://{len(svgs) + 1}"
        svgs[key] = block.encode("utf-8", errors="ignore")
        return f'<img src="{key}" alt="Grafico SVG"/>'

    return INLINE_SVG_RE.sub(repl, raw_html), svgs



BOILERPLATE_CLASS_RE = re.compile(
    r"(^|[-_\s])(related|recommend|newsletter|subscribe|subscription|comments?|share|social|"
    r"promo|author-bio|sidebar|widget|advert|ad-slot|ad-container|voronoi|outbrain|taboola|"
    r"read-more|leggi-anche|correlat|post-nav|prev-next|tag-list|argomenti|syndicate|donation|membership)([-_\s]|$)",
    re.I,
)

ICON_ALT_RE = re.compile(
    r"^(loading|icon|logo|avatar|share|twitter|facebook|linkedin|whatsapp|telegram|email|print|badge|sponsor|advertisement)$",
    re.I,
)

TAIL_CUTOFF_RE = re.compile(
    r"("
    r"^related\s+(topics|articles|stories|posts|reading|content)\b|"
    r"^more\s+(from|on|stories)\b|"
    r"^recommended\s+for\s+you\b|"
    r"^leggi\s+anche\b|"
    r"^articoli\s+correlati\b|"
    r"^potrebbe\s+interessarti\b|"
    r"^ti\s+potrebbe\s+interessare\b|"
    r"^i\s+commenti\s+dei\s+lettori\b|"
    r"^argomenti\b|"
    r"^precedente\s+|"
    r"^l['’]articolo\s+.+\s+proviene\s+da\b|"
    r"learn\s+more\s+on\s+the\s+voronoi\s+app|"
    r"if\s+this\s+labor\s+makes\s+your\s+own\s+life\s+more\s+livable|"
    r"has\s+a\s+free\s+weekly\s+newsletter|"
    r"enjoying\s+nautilus\?|"
    r"subscribe\s+to\s+our\s+free\s+newsletter|"
    r"subscribe\s+to\s+skip\s+ads|"
    r"prefer\s+aeon\s+on\s+google|"
    r"syndicate\s+this\s+essay|"
    r"save\s*share|"
    r"save\s+article\s*read\s+later|"
    r"to\s+comment\s+or\s+fave,\s+you\s+need\s+to\s+be|"
    r"il\s+tuo\s+indirizzo\s+email\s+iscriviti|"
    r"passiamo\s+l['’]indirizzo\s+a\s+substack|"
    r"all\s+of\s+our\s+charts\s+can\s+be\s+embedded\s+in\s+any\s+site|"
    r"this\s+story\s+originally\s+appeared\s+on\b|"
    r"sign\s+up\s+for\s+our\s+newsletter\b|"
    r"iscriviti\s+alla\s+(nostra\s+)?newsletter\b|"
    r"seguici\s+su\s+(facebook|instagram|twitter|telegram|whatsapp)\b|"
    r"follow\s+us\s+on\s+(twitter|x|facebook|instagram)\b|"
    r"^donating\s*=\s*loving|"
    r"created\s+with\s+sketch|"
    r"^i\s+più\s+letti\s+del\s+mese|"
    r"comment\s+save\s+article\s*read\s+later|"
    r"^related\s+podcasts?\b|"
    r"riservato\s+alle\s+persone\s+iscritte\s+alla\s+newsletter|"
    r"^la\s+newsletter\s+di\s+|"
    r"the\s+joy\s+of\s+why"
    r")",
    re.I,
)

TOP_BLOCK_RE = re.compile(
    r"(<(?:p|h[1-6]|ul|ol|blockquote|pre|table|figure|div|section)\b[^>]*>.*?</(?:p|h[1-6]|ul|ol|blockquote|pre|table|figure|div|section)>|<hr\s*/?>)",
    re.I | re.S,
)


def clean_trailing_junk(xhtml: str) -> str:
    """Trim unrelated boilerplate tails (related links, newsletter/donation boxes, social footers)."""
    if not xhtml or len(xhtml) < 300:
        return xhtml

    xhtml = re.sub(
        r"<p[^>]*>\s*L(?:&#39;|['’])articolo\s+[^<]{1,260}?proviene\s+da\s+[^<]{1,80}\.?\s*</p>\s*$",
        "",
        xhtml,
        flags=re.I | re.S,
    )

    blocks = TOP_BLOCK_RE.findall(xhtml)
    if len(blocks) < 4:
        return xhtml

    def _txt(b: str) -> str:
        return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", b))).strip()

    texts = [_txt(b) for b in blocks]
    total_chars = sum(len(t) for t in texts)
    if total_chars < 400:
        return xhtml

    cum = 0
    cut_idx = len(blocks)
    for i, t in enumerate(texts):
        if cum >= total_chars * 0.55 and t:
            if TAIL_CUTOFF_RE.search(t):
                cut_idx = i
                break
        cum += len(t)

    kept = blocks[:cut_idx]

    while len(kept) > 2:
        last_b = kept[-1]
        last_t = _txt(last_b)
        if not last_t:
            kept.pop()
            continue
        if re.match(r"^(advertisement|pubblicità|comment|comments|share|save|read later|published\s+\d+\s+(hour|minute|day)s?\s+ago)$", last_t, re.I):
            kept.pop()
            continue
        if re.match(r"^<(?:ul|ol)\b", last_b, re.I):
            a_texts = re.findall(r"<a\b[^>]*>(.*?)</a>", last_b, re.I | re.S)
            a_len = sum(len(_txt(a)) for a in a_texts)
            if len(last_t) > 0 and (a_len / len(last_t)) >= 0.80:
                kept.pop()
                continue
        break

    new_total = sum(len(_txt(b)) for b in kept)
    if new_total < total_chars * 0.35:
        return xhtml
    # Check if there was bare unwrapped trailing text after the last matched block
    last_end = 0
    for m in TOP_BLOCK_RE.finditer(xhtml):
        last_end = m.end()
    trailing_bare = xhtml[last_end:].strip()
    if trailing_bare and TAIL_CUTOFF_RE.search(_txt(trailing_bare)):
        return "\n".join(kept).strip()
    if len(kept) == len(blocks):
        return xhtml
    return "\n".join(kept).strip()


class RichXHTMLBuilder(HTMLParser):
    def __init__(self, base_url: str, inline_svgs: dict[str, bytes] | None = None, img_prefix: str = "img") -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.inline_svgs = inline_svgs or {}
        self.img_prefix = img_prefix
        self.out: list[str] = []
        self.stack: list[str] = []
        self.skip_tags: list[str] = []
        self.images: list[dict[str, Any]] = []
        self._url_to_href: dict[str, str] = {}
        self._picture_src: str | None = None

    def _embed_img(self, url: str, alt: str) -> None:
        if url in self._url_to_href:
            self._emit_figure(self._url_to_href[url], alt)
            return
        if len(self.images) >= MAX_IMAGES_PER_ARTICLE:
            if alt:
                self.out.append(f'<p class="img-alt">[{html.escape(alt)}]</p>')
            return
        if url.startswith("inline-svg://"):
            res = rasterize_svg_to_png(self.inline_svgs.get(url, b""))
        else:
            res = download_and_optimize_image(url, referer=self.base_url)
        if not res:
            return
        data, ext, mime, w, h, pil_gray = res
        idx = len(self.images) + 1
        item_id = f"{self.img_prefix}{idx:03d}"
        href = f"images/{item_id}.{ext}"
        self._url_to_href[url] = href
        self.images.append({
            "id": item_id,
            "href": href,
            "media_type": mime,
            "bytes": data,
            "width": w,
            "height": h,
            "pil": pil_gray,
            "url": url,
        })
        self._emit_figure(href, alt)

    def _emit_figure(self, href: str, alt: str) -> None:
        in_p = "p" in self.stack
        show_alt = alt if (alt and len(alt) > 4 and alt != "Grafico SVG") else ""
        if in_p:
            cap = f'<span class="fig-cap">{html.escape(show_alt)}</span>' if show_alt else ""
            self.out.append(f'<br/><img class="art-img" src="{href}" alt="{html.escape(alt, quote=True)}"/>{cap}<br/>')
        else:
            cap_blk = f'<figcaption>{html.escape(show_alt)}</figcaption>' if show_alt else ""
            self.out.append(
                f'<figure class="art-fig"><img class="art-img" src="{href}" alt="{html.escape(alt, quote=True)}"/>{cap_blk}</figure>'
            )

    @staticmethod
    def _is_small_or_icon_img(adict: dict[str, str | None], alt: str) -> bool:
        cls_id = f"{adict.get('class') or ''} {adict.get('id') or ''}"
        if re.search(r"\b(icon|logo|avatar|emoji|smilie|badge|share|social|spinner|loading|placeholder)\b", cls_id, re.I):
            return True
        if alt and ICON_ALT_RE.match(alt):
            return True
        for k, limit in (("width", 140), ("height", 100)):
            val = adict.get(k)
            if val:
                m = re.match(r"^\s*(\d+)", str(val))
                if m and 0 < int(m.group(1)) < limit:
                    return True
        return False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if self.skip_tags:
            if t not in VOID_TAGS and t not in ("img", "source", "meta", "link", "input", "hr", "br"):
                self.skip_tags.append(t)
            return
        adict = {k.lower(): v for k, v in attrs}
        cls_id = f"{adict.get('class') or ''} {adict.get('id') or ''}".strip()
        if t in SKIP_CONTENT_TAGS or (t in ("div", "section", "ul", "aside", "nav", "footer") and cls_id and BOILERPLATE_CLASS_RE.search(cls_id)):
            self.skip_tags.append(t)
            return
        if t == "picture":
            self._picture_src = None
            return
        if t == "source" and self._picture_src is None:
            self._picture_src = _pick_src_from_attrs(adict, self.base_url)
            return
        if t == "img":
            src = _pick_src_from_attrs(adict, self.base_url) or self._picture_src
            self._picture_src = None
            alt = (adict.get("alt") or adict.get("title") or "").strip()
            if src and not self._is_small_or_icon_img(adict, alt):
                self._embed_img(src, alt)
            return
        if t not in ALLOWED_TAGS:
            return
        if t in VOID_TAGS:
            self.out.append(f"<{t}/>")
            return
        attr_str = ""
        if t == "a":
            href = (adict.get("href") or "").strip()
            if href.startswith(("http://", "https://")):
                attr_str = f' href="{html.escape(href, quote=True)}"'
        self.out.append(f"<{t}{attr_str}>")
        self.stack.append(t)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if self.skip_tags:
            return
        adict = {k.lower(): v for k, v in attrs}
        if t == "source" and self._picture_src is None:
            self._picture_src = _pick_src_from_attrs(adict, self.base_url)
        elif t in VOID_TAGS:
            self.out.append(f"<{t}/>")
        elif t == "img":
            src = _pick_src_from_attrs(adict, self.base_url) or self._picture_src
            self._picture_src = None
            alt = (adict.get("alt") or adict.get("title") or "").strip()
            if src and not self._is_small_or_icon_img(adict, alt):
                self._embed_img(src, alt)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self.skip_tags:
            if t in self.skip_tags:
                while self.skip_tags:
                    if self.skip_tags.pop() == t:
                        break
            return
        if t == "picture":
            self._picture_src = None
            return
        if t not in ALLOWED_TAGS or t in VOID_TAGS:
            return
        if t in self.stack:
            while self.stack:
                top = self.stack.pop()
                self.out.append(f"</{top}>")
                if top == t:
                    break

    def handle_data(self, data: str) -> None:
        if self.skip_tags:
            return
        self.out.append(html.escape(data))

    def get_xhtml(self) -> str:
        while self.stack:
            self.out.append(f"</{self.stack.pop()}>")
        body = clean_trailing_junk("".join(self.out).strip())
        return body if body else "<p>(Articolo senza testo estraibile)</p>"


EDITORIAL_CSS = """body {
  font-family: serif;
  line-height: 1.52;
  margin: 0.6em 0.7em;
  color: #000;
}
header.art-hdr {
  border-top: 3px solid #000;
  border-bottom: 1px solid #444;
  padding: 0.65em 0 0.7em 0;
  margin-bottom: 1.15em;
}
header.art-hdr .kicker {
  font-family: sans-serif;
  font-size: 0.72em;
  font-weight: bold;
  letter-spacing: 0.08em;
  color: #222;
  margin: 0 0 0.45em 0;
}
header.art-hdr h1 {
  font-size: 1.42em;
  line-height: 1.22;
  font-weight: bold;
  margin: 0 0 0.4em 0;
}
header.art-hdr .meta {
  font-family: sans-serif;
  font-size: 0.78em;
  color: #333;
  margin: 0;
}
article p { margin: 0.68em 0; text-indent: 0; }
article h2 {
  font-size: 1.18em; margin: 1.2em 0 0.45em 0;
  border-bottom: 1px solid #aaa; padding-bottom: 0.15em; page-break-after: avoid;
}
article h3, article h4 { font-size: 1.05em; margin: 1em 0 0.35em 0; page-break-after: avoid; }
figure.art-fig { margin: 0.9em 0; padding: 0; text-align: center; page-break-inside: avoid; }
img.art-img { max-width: 100%; max-height: 68vh; width: auto; height: auto; display: block; margin: 0 auto; }
figcaption, .fig-cap {
  display: block; font-family: sans-serif; font-size: 0.76em;
  font-style: italic; color: #333; margin-top: 0.35em; text-align: center;
}
blockquote {
  border-left: 3px solid #222; margin: 0.9em 0.2em;
  padding: 0.2em 0 0.2em 0.85em; font-style: italic; color: #111;
}
pre {
  font-family: monospace; font-size: 0.82em; line-height: 1.38;
  background-color: #efefef; border: 1px solid #bbb; border-left: 3px solid #333;
  padding: 0.55em 0.7em; white-space: pre-wrap; word-break: break-word; margin: 0.85em 0;
}
code { font-family: monospace; font-size: 0.88em; }
ul, ol { margin: 0.65em 0; padding-left: 1.35em; }
li { margin: 0.3em 0; }
table { border-collapse: collapse; width: 100%; margin: 0.85em 0; font-size: 0.86em; }
th, td { border: 1px solid #666; padding: 0.35em 0.45em; text-align: left; }
th { background-color: #e6e6e6; font-weight: bold; }
.img-alt { font-family: sans-serif; font-size: 0.78em; color: #444; font-style: italic; }
footer.art-end {
  margin-top: 1.8em; padding-top: 0.7em; border-top: 1px solid #666;
  font-family: sans-serif; font-size: 0.72em; color: #444;
}
footer.art-end .src { word-break: break-all; margin: 0.25em 0 0 0; }
.digest-sec { font-family: sans-serif; font-size: 0.82em; text-transform: uppercase; letter-spacing: 0.08em; border-bottom: 2px solid #000; padding-bottom: 0.2em; margin-top: 1.2em; }
.digest-list { list-style: none; padding-left: 0; }
.digest-list li { margin: 0.45em 0; padding-bottom: 0.35em; border-bottom: 1px dotted #aaa; }
.digest-list .dmeta { display: block; font-family: sans-serif; font-size: 0.74em; color: #444; }
"""


def slug_safe(text: str, max_len: int = 64) -> str:
    s = html.unescape(text or "").strip()
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", s)
    s = re.sub(r"\s+", " ", s).strip(" ._-")
    if len(s) > max_len:
        s = s[:max_len].rstrip(" ._-")
    return s or "Senza titolo"


def prepare_article_body(
    entry: dict[str, Any], content_html: str, extra_hero_url: str | None = None, img_prefix: str = "img"
) -> tuple[str, str, list[dict[str, Any]], Image.Image | None]:
    """Build sanitized XHTML body + lead figure + embedded images + best hero PIL image."""
    title = html.unescape(entry.get("title") or "Articolo").strip()
    url = entry.get("url") or ""

    pre_html, inline_svgs = preprocess_inline_svgs(content_html or "")
    builder = RichXHTMLBuilder(base_url=url or "https://example.com/", inline_svgs=inline_svgs, img_prefix=img_prefix)
    builder.feed(pre_html)
    builder.close()
    clean_body = builder.get_xhtml()
    embedded_images = builder.images

    lead_fig_html = ""
    encl_hero_pil: Image.Image | None = None
    seen_urls = {img["url"] for img in embedded_images}
    hero_candidates: list[str] = []
    for enc in (entry.get("enclosures") or []):
        e_url = (enc.get("url") or "").strip()
        e_mime = (enc.get("mime_type") or "").lower()
        if e_url and (("image" in e_mime) or re.search(r"\.(jpe?g|png|webp|gif|svg)(\?|$)", e_url, re.I)):
            hero_candidates.append(e_url)
    if extra_hero_url:
        hero_candidates.append(extra_hero_url)

    for h_url in hero_candidates:
        if h_url in seen_urls:
            continue
        res = download_and_optimize_image(h_url, referer=url)
        if res:
            data, ext, mime, w, h, pil_gray = res
            idx = len(embedded_images) + 1
            item_id = f"{img_prefix}{idx:03d}"
            href = f"images/{item_id}.{ext}"
            embedded_images.append({
                "id": item_id,
                "href": href,
                "media_type": mime,
                "bytes": data,
                "width": w,
                "height": h,
                "pil": pil_gray,
                "url": h_url,
            })
            encl_hero_pil = pil_gray
            lead_fig_html = f'<figure class="art-fig lead-fig"><img class="art-img" src="{href}" alt="{html.escape(title, quote=True)}"/></figure>'
            break

    hero_pil = encl_hero_pil
    if hero_pil is None and embedded_images:
        best = max(embedded_images, key=lambda x: x["width"] * x["height"])
        hero_pil = best["pil"]
    return clean_body, lead_fig_html, embedded_images, hero_pil


def build_epub(entry: dict[str, Any], content_html: str, extra_hero_url: str | None = None) -> tuple[bytes, int]:
    eid = int(entry["id"])
    title = html.unescape(entry.get("title") or f"Articolo {eid}").strip()
    feed = entry.get("feed") or {}
    feed_title = html.unescape(feed.get("title") or "RSS").strip()
    cat_title = html.unescape((feed.get("category") or {}).get("title") or "Generale").strip()
    author = html.unescape(entry.get("author") or feed_title).strip() or feed_title
    pub = (entry.get("published_at") or "")[:10]
    url = entry.get("url") or ""
    reading_time = int(entry.get("reading_time") or 0)
    starred = bool(entry.get("starred"))
    book_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"miniflux-entry-v3-{eid}"))

    clean_body, lead_fig_html, embedded_images, hero_pil = prepare_article_body(entry, content_html, extra_hero_url)
    cover_bytes = build_cover_image(
        title=title,
        feed_title=feed_title,
        category=cat_title,
        pub_date=pub,
        reading_time=reading_time,
        starred=starred,
        hero_im=hero_pil,
    )

    kicker_text = f"{cat_title.upper()}  ·  {feed_title}"
    meta_parts = [p for p in [author if author != feed_title else "", pub, f"~{reading_time} min" if reading_time else ""] if p]
    meta_line = "  ·  ".join(meta_parts)

    chapter_xhtml = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="it">
<head>
  <meta charset="UTF-8"/>
  <title>{html.escape(title)}</title>
  <link rel="stylesheet" type="text/css" href="style.css"/>
</head>
<body>
  <header class="art-hdr">
    <p class="kicker">{html.escape(kicker_text)}</p>
    <h1>{html.escape(title)}</h1>
    {f'<p class="meta">{html.escape(meta_line)}</p>' if meta_line else ''}
  </header>
  {lead_fig_html}
  <article>
    {clean_body}
  </article>
  <footer class="art-end">
    <p>■ Fine articolo — {html.escape(feed_title)}</p>
    {f'<p class="src">{html.escape(url)}</p>' if url else ''}
  </footer>
</body>
</html>
"""

    nav_xhtml = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">
<head><meta charset="UTF-8"/><title>Indice</title></head>
<body>
  <nav epub:type="toc" id="toc">
    <h1>Indice</h1>
    <ol><li><a href="article.xhtml">{html.escape(title)}</a></li></ol>
  </nav>
</body>
</html>
"""

    img_manifest_lines = [
        '    <item id="cover-img" href="images/cover.jpg" media-type="image/jpeg" properties="cover-image"/>'
    ]
    for img in embedded_images:
        img_manifest_lines.append(
            f'    <item id="{img["id"]}" href="{img["href"]}" media-type="{img["media_type"]}"/>'
        )
    img_manifest_str = "\n".join(img_manifest_lines)

    content_opf = f"""<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="uid">urn:uuid:{book_uuid}</dc:identifier>
    <dc:title>{html.escape(title)}</dc:title>
    <dc:creator>{html.escape(author)}</dc:creator>
    <dc:subject>{html.escape(cat_title)}</dc:subject>
    <dc:publisher>{html.escape(feed_title)}</dc:publisher>
    <dc:language>it</dc:language>
    <meta name="cover" content="cover-img"/>
    <meta property="dcterms:modified">{time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}</meta>
  </metadata>
  <manifest>
    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
    <item id="style" href="style.css" media-type="text/css"/>
    <item id="art" href="article.xhtml" media-type="application/xhtml+xml"/>
{img_manifest_str}
  </manifest>
  <spine>
    <itemref idref="art"/>
  </spine>
</package>
"""

    container_xml = """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>
"""

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", container_xml, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/content.opf", content_opf, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/nav.xhtml", nav_xhtml, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/style.css", EDITORIAL_CSS, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/article.xhtml", chapter_xhtml, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/images/cover.jpg", cover_bytes, compress_type=zipfile.ZIP_STORED)
        for img in embedded_images:
            zf.writestr(f"OEBPS/{img['href']}", img["bytes"], compress_type=zipfile.ZIP_STORED)
    return buf.getvalue(), len(embedded_images)


# --- Pillar 2: KOReader Highlight & Note Archiver ---
def _unescape_lua_str(s: str) -> str:
    return (
        s.replace("\\n", "\n")
        .replace("\\r", "")
        .replace("\\t", "\t")
        .replace('\\"', '"')
        .replace("\\\\", "\\")
    )


def parse_koreader_annotations(lua_text: str) -> list[dict[str, str]]:
    """Extract highlights/notes/bookmarks from KOReader metadata.epub.lua."""
    items: list[dict[str, str]] = []
    if not lua_text:
        return items
    # Look for ["annotations"] = { ... } block
    m = re.search(r'\["annotations"\]\s*=\s*\{', lua_text)
    if not m:
        return items
    start = m.end()
    depth = 1
    pos = start
    while pos < len(lua_text) and depth > 0:
        ch = lua_text[pos]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        pos += 1
    block = lua_text[start : pos - 1]

    # Split top-level [N] = { ... } entries inside annotations
    for em in re.finditer(r'\[\d+\]\s*=\s*\{([^{}]*(?:\{[^{}]*\}[^{}]*)*)\}', block):
        body = em.group(1)
        def field(name: str) -> str:
            fm = re.search(rf'\["{name}"\]\s*=\s*"((?:[^"\\]|\\.)*)"', body)
            return _unescape_lua_str(fm.group(1)).strip() if fm else ""
        text = field("text")
        note = field("note")
        chapter = field("chapter")
        dt = field("datetime")
        if text or note:
            items.append({"text": text, "note": note, "chapter": chapter, "datetime": dt})
    return items


def archive_highlights_for_entry(
    cfg: dict[str, Any], mf: MinifluxClient, entry_id: int, rel_path: str
) -> int:
    """Fetch .sdr/metadata.epub.lua from Kindle and archive highlights to Markdown + JSONL."""
    sdr_path = f"{cfg['kindle_rss_dir']}/{rel_path[:-5]}.sdr/metadata.epub.lua"
    res = ssh_run(cfg, f"cat {sh_quote(sdr_path)} 2>/dev/null || true", timeout=10)
    if res.returncode != 0 or not res.stdout:
        return 0
    lua_txt = res.stdout.decode("utf-8", errors="replace")
    annots = parse_koreader_annotations(lua_txt)
    if not annots:
        return 0

    ANNOTATIONS_DIR.mkdir(parents=True, exist_ok=True)
    try:
        entry = mf.get_entry(entry_id)
    except Exception:
        entry = {"id": entry_id, "title": Path(rel_path).stem, "url": "", "published_at": "", "feed": {"title": "RSS", "category": {"title": "Generale"}}}

    title = html.unescape(entry.get("title") or f"Articolo {entry_id}").strip()
    feed = entry.get("feed") or {}
    feed_title = html.unescape(feed.get("title") or "RSS").strip()
    cat = html.unescape((feed.get("category") or {}).get("title") or "Generale").strip()
    url = entry.get("url") or ""
    today = time.strftime("%Y-%m-%d")

    md_name = f"{today} - {slug_safe(feed_title, 24)} - {slug_safe(title, 56)} [mf{entry_id}].md"
    md_path = ANNOTATIONS_DIR / md_name

    lines = [
        "---",
        f'title: "{title.replace(chr(34), chr(39))}"',
        f'feed: "{feed_title.replace(chr(34), chr(39))}"',
        f'category: "{cat}"',
        f'source_url: "{url}"',
        f"miniflux_id: {entry_id}",
        f"archived_at: {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}",
        f"tags: [rss, kindle, {slug_safe(cat, 24).lower().replace(' ', '-')}]",
        "---",
        "",
        f"# {title}",
        "",
        f"**Fonte:** {feed_title} ({cat})  ",
        f"**Link:** {url}" if url else "",
        "",
        "## Evidenziazioni e Note",
        "",
    ]
    for a in annots:
        if a["text"]:
            for qline in a["text"].splitlines():
                lines.append(f"> {qline}")
        if a["note"]:
            lines.append("")
            lines.append(f"**Nota:** {a['note']}")
        if a["datetime"]:
            lines.append(f"*{a['datetime']}*")
        lines.append("")

    md_text = "\n".join(lines)
    # Only rewrite if changed
    if not md_path.exists() or md_path.read_text(encoding="utf-8", errors="replace") != md_text:
        md_path.write_text(md_text, encoding="utf-8")
        with (ANNOTATIONS_DIR / "highlights.jsonl").open("a", encoding="utf-8") as jf:
            jf.write(json.dumps({
                "entry_id": entry_id,
                "title": title,
                "feed": feed_title,
                "category": cat,
                "url": url,
                "archived_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "annotations": annots,
            }, ensure_ascii=False) + "\n")
        # Rebuild INDEX.md
        md_files = sorted([p.name for p in ANNOTATIONS_DIR.glob("*.md") if p.name != "INDEX.md"], reverse=True)
        idx_lines = ["# Archivio Evidenziazioni RSS (Kindle)", ""] + [f"- [[{n[:-3]}]] (`{n}`)" for n in md_files]
        (ANNOTATIONS_DIR / "INDEX.md").write_text("\n".join(idx_lines) + "\n", encoding="utf-8")
    return len(annots)


def init_db(db_path: str) -> sqlite3.Connection:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS synced_entries (
            entry_id INTEGER PRIMARY KEY,
            category TEXT NOT NULL,
            rel_path TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            state TEXT NOT NULL,
            updated_at INTEGER NOT NULL,
            fmt_ver INTEGER NOT NULL DEFAULT 1
        )
        """
    )
    cols = {r[1] for r in conn.execute("PRAGMA table_info(synced_entries)")}
    if "fmt_ver" not in cols:
        conn.execute("ALTER TABLE synced_entries ADD COLUMN fmt_ver INTEGER NOT NULL DEFAULT 1")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS delivered_digests (
            filename TEXT PRIMARY KEY,
            delivered_at INTEGER NOT NULL
        )
        """
    )
    conn.commit()
    return conn


class KindleDisconnected(RuntimeError):
    """The Kindle went away (sleep / WiFi off / tunnel drop) while we were talking to it."""


def _drop_ssh_master(cfg: dict[str, Any]) -> None:
    # A half-dead ControlMaster would make the next runs hang too: close it.
    try:
        subprocess.run(
            ["ssh", "-F", cfg["ssh_config"], "-O", "exit", cfg["ssh_host"]],
            capture_output=True, timeout=5,
        )
    except Exception:
        pass


def ssh_run(cfg: dict[str, Any], remote_cmd: str, stdin_bytes: bytes | None = None, timeout: int = 25) -> subprocess.CompletedProcess:
    cmd = ["ssh", "-F", cfg["ssh_config"], "-o", "ConnectTimeout=5", cfg["ssh_host"], remote_cmd]
    try:
        return subprocess.run(cmd, input=stdin_bytes, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        _drop_ssh_master(cfg)
        raise KindleDisconnected(f"Kindle stopped responding (ssh timeout after {timeout}s)") from exc



DIGESTS_DIR = Path("/srv/kindle/digests")


def scan_kindle_digests(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Read percent_finished, status, and DocFragment index for Daily Digest EPUBs."""
    base = f"{cfg['kindle_rss_dir']}/_Edizione Quotidiana"
    script = f'''
find "{base}" -maxdepth 1 -type f -name "Rassegna*.epub" 2>/dev/null | while IFS= read -r f; do
  name=$(basename "$f")
  sdr="${{f%.epub}}.sdr/metadata.epub.lua"
  pct="0"; st=""; frag="0"
  if [ -f "$sdr" ]; then
    pct=$(grep -m1 '\["percent_finished"\]' "$sdr" 2>/dev/null | sed 's/.*= *//; s/,.*//; s/ //g')
    st=$(grep -m1 '\["status"\]' "$sdr" 2>/dev/null | sed 's/.*= *"//; s/".*//')
    frag=$(grep -m1 'last_xpointer' "$sdr" 2>/dev/null | tr -d '\r\n')
  fi
  printf "%s\t%s\t%s\t%s\n" "$name" "${{pct:-0}}" "$st" "${{frag:-0}}"
done
'''
    res = ssh_run(cfg, script, timeout=15)
    out = []
    if res.returncode != 0:
        return out
    for line in res.stdout.decode("utf-8", errors="replace").splitlines():
        parts = line.split("\t")
        if not parts or not parts[0]:
            continue
        try:
            pct = float(parts[1]) if len(parts) > 1 and parts[1] else 0.0
        except ValueError:
            pct = 0.0
        st = parts[2].strip() if len(parts) > 2 else ""
        fm = re.search(r"DocFragment\[(\d+)\]", parts[3]) if len(parts) > 3 else None
        frag = int(fm.group(1)) if fm else 0
        out.append({"name": parts[0], "percent": pct, "complete": (st == "complete"), "frag": frag})
    return out


KOREADER_STATS_REMOTE = "/mnt/us/koreader/settings/statistics.sqlite3"


def sync_koreader_statistics(cfg: dict[str, Any], dry_run: bool = False) -> dict[str, Any]:
    """Pull KOReader's statistics.sqlite3 from Kindle only when mtime/size changed, validating SQLite integrity."""
    dest = Path(cfg["state_db"]).parent / "koreader_statistics.sqlite3"
    probe = ssh_run(
        cfg,
        f"stat -c '%Y %s' {sh_quote(KOREADER_STATS_REMOTE)} 2>/dev/null || true",
        timeout=10,
    )
    if probe.returncode != 0:
        return {"updated": False, "reason": "ssh_error"}
    meta = probe.stdout.decode("utf-8", errors="replace").strip().split()
    if len(meta) != 2 or not meta[0].isdigit() or not meta[1].isdigit():
        return {"updated": False, "reason": "missing_remote"}
    remote_mtime, remote_size = int(meta[0]), int(meta[1])
    if remote_size < 100:
        return {"updated": False, "reason": "empty_remote"}

    if dest.is_file():
        st = dest.stat()
        if int(st.st_mtime) == remote_mtime and st.st_size == remote_size:
            return {"updated": False, "reason": "unchanged", "bytes": remote_size}

    if dry_run:
        return {"updated": True, "reason": "dry_run", "bytes": remote_size}

    fetch = ssh_run(cfg, f"cat {sh_quote(KOREADER_STATS_REMOTE)}", timeout=20)
    if fetch.returncode != 0 or not fetch.stdout:
        return {"updated": False, "reason": "fetch_failed"}

    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".sqlite3.tmp")
    try:
        tmp.write_bytes(fetch.stdout)
        vconn = sqlite3.connect(str(tmp))
        try:
            chk = vconn.execute("PRAGMA integrity_check").fetchone()
            has_book = vconn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='book'"
            ).fetchone()
        finally:
            vconn.close()
        if not chk or chk[0] != "ok" or not has_book:
            tmp.unlink(missing_ok=True)
            return {"updated": False, "reason": "corrupt_sqlite"}
        os.replace(tmp, dest)
        os.utime(dest, (remote_mtime, remote_mtime))
        return {"updated": True, "reason": "synced", "bytes": len(fetch.stdout)}
    except Exception:
        tmp.unlink(missing_ok=True)
        return {"updated": False, "reason": "validation_error"}


def sync_pending_digests(cfg: dict[str, Any], conn: sqlite3.Connection, dry_run: bool = False) -> list[str]:
    """Deliver the latest locally generated Daily Digest EPUB when Kindle comes online.

    Tracks delivered filenames in SQLite so a digest deleted manually by the user
    on the Kindle is never re-uploaded.
    """
    if not DIGESTS_DIR.is_dir():
        return []
    local_epubs = sorted(DIGESTS_DIR.glob("Rassegna - *.epub"), key=lambda p: p.name, reverse=True)
    if not local_epubs:
        return []
    latest = local_epubs[0]
    existing_names = {dg["name"] for dg in scan_kindle_digests(cfg)}
    now = int(time.time())
    if existing_names and not dry_run:
        for name in existing_names:
            conn.execute(
                "INSERT OR IGNORE INTO delivered_digests(filename, delivered_at) VALUES (?, ?)",
                (name, now),
            )
        conn.commit()
    delivered_rows = {r[0] for r in conn.execute("SELECT filename FROM delivered_digests")}
    if latest.name in existing_names or latest.name in delivered_rows:
        return []
    rel_path = f"_Edizione Quotidiana/{latest.name}"
    epub_bytes = latest.read_bytes()
    ed_dir = cfg["kindle_rss_dir"] + "/_Edizione Quotidiana"
    print(f"[Digest->Kindle] Delivering pending {latest.name} ({len(epub_bytes)//1024} KB)", flush=True)
    if not dry_run:
        upload_epub(cfg, rel_path, epub_bytes)
        sdr_path = f"{ed_dir}/{latest.stem}.sdr"
        ssh_run(cfg, f"rm -rf {sh_quote(sdr_path)}", timeout=10)
        prune_cmd = (
            f"ls -1t {sh_quote(ed_dir)}/Rassegna*.epub 2>/dev/null | tail -n +4 | "
            'while IFS= read -r old; do rm -rf "$old" "${old%.epub}.sdr"; done'
        )
        ssh_run(cfg, prune_cmd, timeout=15)
        conn.execute(
            "INSERT OR IGNORE INTO delivered_digests(filename, delivered_at) VALUES (?, ?)",
            (latest.name, now),
        )
        conn.commit()
    return [latest.name]


def scan_kindle_rss(cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    base = cfg["kindle_rss_dir"]
    script = f"""
mkdir -p "{base}"
find "{base}" -type f -name '*.epub' 2>/dev/null | while IFS= read -r f; do
  rel="${{f#{base}/}}"
  case "$rel" in _Edizione*|Salvati/*) continue ;; esac
  sdr="${{f%.epub}}.sdr/metadata.epub.lua"
  pct="0"
  st=""
  ann="0"
  if [ -f "$sdr" ]; then
    pct=$(grep -m1 '\\["percent_finished"\\]' "$sdr" 2>/dev/null | sed 's/.*= *//; s/,.*//; s/ //g')
    st=$(grep -m1 '\\["status"\\]' "$sdr" 2>/dev/null | sed 's/.*= *"//; s/".*//')
    grep -q '\\["annotations"\\]' "$sdr" 2>/dev/null && ann="1"
  fi
  printf '%s\t%s\t%s\t%s\n' "$rel" "${{pct:-0}}" "$st" "$ann"
done
"""
    res = ssh_run(cfg, script, timeout=45)
    if res.returncode != 0:
        raise RuntimeError(f"Kindle scan failed: {res.stderr.decode(errors='replace').strip()}")
    found: dict[str, dict[str, Any]] = {}
    for line in res.stdout.decode("utf-8", errors="replace").splitlines():
        parts = line.split("\t")
        if not parts or not parts[0]:
            continue
        rel = parts[0]
        try:
            pct = float(parts[1]) if len(parts) > 1 and parts[1] else 0.0
        except ValueError:
            pct = 0.0
        st = parts[2].strip() if len(parts) > 2 else ""
        ann = (parts[3].strip() == "1") if len(parts) > 3 else False
        found[rel] = {"percent": pct, "complete": (st == "complete"), "has_annots": ann}
    return found


def sh_quote(s: str) -> str:
    return "'" + s.replace("'", "'\"'\"'") + "'"


def upload_epub(cfg: dict[str, Any], rel_path: str, epub_bytes: bytes) -> str:
    base = cfg["kindle_rss_dir"]
    full = f"{base}/{rel_path}"
    parent = os.path.dirname(full)
    tmp = f"{full}.tmp"
    local_sha = hashlib.sha256(epub_bytes).hexdigest()
    cmd = (
        f"mkdir -p {sh_quote(parent)} && "
        f"cat > {sh_quote(tmp)} && "
        f"mv -f {sh_quote(tmp)} {sh_quote(full)} && "
        f"sha256sum {sh_quote(full)}"
    )
    res = ssh_run(cfg, cmd, stdin_bytes=epub_bytes, timeout=35)
    if res.returncode == 255:
        _drop_ssh_master(cfg)
        raise KindleDisconnected(f"Kindle connection lost while uploading {rel_path}: {res.stderr.decode(errors='replace').strip()}")
    if res.returncode != 0:
        raise RuntimeError(f"Upload failed for {rel_path}: {res.stderr.decode(errors='replace')}")
    remote_sha = res.stdout.decode("utf-8", errors="replace").strip().split()[0]
    if remote_sha != local_sha:
        raise RuntimeError(f"SHA mismatch for {rel_path}: local={local_sha} remote={remote_sha}")
    return local_sha


def delete_from_kindle(cfg: dict[str, Any], rel_paths: list[str]) -> None:
    if not rel_paths:
        return
    base = cfg["kindle_rss_dir"].rstrip("/")
    payload = "\n".join(rel_paths).encode("utf-8") + b"\n"
    script = (
        f"BASE={sh_quote(base)}\n"
        'while IFS= read -r rel; do '
        '[ -z "$rel" ] && continue; '
        'full="$BASE/$rel"; '
        'rm -rf "$full"; '
        'case "$full" in *.epub) rm -rf "${full%.epub}.sdr" ;; esac; '
        'done; '
        'find "$BASE" -mindepth 1 -type d -empty -delete 2>/dev/null || true; '
        'sync'
    )
    res = ssh_run(cfg, script, stdin_bytes=payload, timeout=45)
    if res.returncode != 0:
        print(f"[Delete WARN] rc={res.returncode} stderr={res.stderr.decode(errors=chr(114)+chr(101)+chr(112)+chr(108)+chr(97)+chr(99)+chr(101))[:200]}", flush=True)


def make_rel_path(entry: dict[str, Any]) -> tuple[str, str]:
    eid = int(entry["id"])
    feed = entry.get("feed") or {}
    cat = slug_safe((feed.get("category") or {}).get("title") or "Generale", max_len=32)
    feed_name = slug_safe(feed.get("title") or "RSS", max_len=24)
    title = slug_safe(entry.get("title") or f"Articolo {eid}", max_len=56)
    pub = (entry.get("published_at") or "")[:10]
    star = "★ " if entry.get("starred") else ""
    fname = f"{star}{pub + ' - ' if pub else ''}{feed_name} - {title} [mf{eid}].epub"
    return cat, f"{cat}/{fname}"



def migrate_legacy_rss_dir(cfg: dict[str, Any]) -> bool:
    """One-time instant move from /mnt/us/Books/RSS -> /mnt/us/RSS so Books/ stays purely books."""
    target = cfg["kindle_rss_dir"].rstrip("/")
    legacy = "/mnt/us/Books/RSS"
    if target == legacy:
        return False
    cmd = (
        f'if [ -d {sh_quote(legacy)} ]; then '
        f'if [ ! -d {sh_quote(target)} ]; then mv {sh_quote(legacy)} {sh_quote(target)}; '
        f'else mkdir -p {sh_quote(target)} && cp -a {sh_quote(legacy)}/. {sh_quote(target)}/ && rm -rf {sh_quote(legacy)}; fi; '
        f'sync; echo MIGRATED; fi'
    )
    res = ssh_run(cfg, cmd, timeout=30)
    if res.returncode == 0 and b"MIGRATED" in res.stdout:
        print(f"[Migration] Moved {legacy} -> {target}", flush=True)
        return True
    return False


def write_rss_catalog(
    cfg: dict[str, Any],
    unread_by_id: dict[int, dict[str, Any]],
    tracked: dict[int, dict[str, Any]],
    kindle_files: dict[str, dict[str, Any]],
    uploaded_rels: set[str],
    deleted_rels: set[str],
) -> int:
    """Build and upload fast _catalog.json for the native KOReader Edicola RSS App."""
    base = cfg["kindle_rss_dir"].rstrip("/")
    digests_out: list[dict[str, Any]] = []
    for dg in scan_kindle_digests(cfg):
        name = dg["name"]
        meta_path = DIGESTS_DIR / (name[:-5] + ".json")
        n_art = 0
        mins = 0
        date_str = name.replace("Rassegna - ", "").replace(".epub", "")
        if meta_path.is_file():
            try:
                m = json.loads(meta_path.read_text(encoding="utf-8"))
                n_art = int(m.get("articles") or len(m.get("entry_ids") or []))
                mins = int(m.get("total_mins") or 0)
                date_str = str(m.get("date") or date_str)
            except Exception:
                pass
        digests_out.append({
            "date": date_str,
            "title": name[:-5],
            "articles": n_art,
            "total_mins": mins,
            "percent": round(float(dg.get("percent") or 0.0), 3),
            "complete": bool(dg.get("complete")),
            "path": f"{base}/_Edizione Quotidiana/{name}",
        })
    digests_out.sort(key=lambda d: d["date"], reverse=True)

    articles_out: list[dict[str, Any]] = []
    seen_rels: set[str] = set()
    for eid, info in tracked.items():
        if info.get("state") != "on_kindle":
            continue
        rel = info["rel_path"]
        if rel in deleted_rels:
            continue
        if rel not in kindle_files and rel not in uploaded_rels:
            continue
        seen_rels.add(rel)
        entry = unread_by_id.get(eid) or {}
        feed = entry.get("feed") or {}
        cat = html.unescape((feed.get("category") or {}).get("title") or info.get("category") or "Generale").strip()
        feed_title = html.unescape(feed.get("title") or "RSS").strip()
        raw_title = html.unescape(entry.get("title") or Path(rel).stem).strip()
        pub_full = str(entry.get("published_at") or "")
        pub_date = pub_full[:10]
        rt = int(entry.get("reading_time") or 0)
        starred = bool(entry.get("starred"))
        kf = kindle_files.get(rel) or {}
        articles_out.append({
            "id": int(eid),
            "title": raw_title,
            "feed": feed_title,
            "category": cat,
            "published": pub_date,
            "published_ts": pub_full,
            "reading_time": rt,
            "starred": starred,
            "percent": round(float(kf.get("percent") or 0.0), 3),
            "rel_path": rel,
            "path": f"{base}/{rel}",
        })

    # Also include Read-it-Later / Salvati EPUBs not tracked by Miniflux ID
    for rel, kf in kindle_files.items():
        if rel in seen_rels or rel in deleted_rels:
            continue
        if rel.startswith("_Edizione Quotidiana/") or re.search(r"\[mf\d+\]\.epub$", rel):
            continue
        parts = rel.split("/", 1)
        cat = parts[0] if len(parts) > 1 else "Salvati"
        stem = Path(rel).stem
        articles_out.append({
            "id": None,
            "title": stem,
            "feed": cat,
            "category": cat,
            "published": stem[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", stem) else "",
            "published_ts": stem[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", stem) else "",
            "reading_time": 0,
            "starred": False,
            "percent": round(float(kf.get("percent") or 0.0), 3),
            "rel_path": rel,
            "path": f"{base}/{rel}",
        })

    articles_out.sort(key=lambda a: (a.get("published_ts") or "", a.get("id") or 0), reverse=True)
    payload = {
        "version": 1,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "rss_dir": base,
        "digests": digests_out,
        "articles": articles_out,
    }
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    Path("/srv/kindle/state/catalog.json").write_bytes(raw)
    cat_path = f"{base}/_catalog.json"
    tmp_path = f"{base}/_catalog.json.tmp"
    cmd = f"mkdir -p {sh_quote(base)} && cat > {sh_quote(tmp_path)} && mv -f {sh_quote(tmp_path)} {sh_quote(cat_path)}"
    ssh_run(cfg, cmd, stdin_bytes=raw, timeout=20)
    return len(articles_out)


def sync_once(dry_run: bool = False, upgrade_existing: bool = False, max_upload_batch: int | None = None) -> dict[str, Any]:
    try:
        return _sync_once(dry_run=dry_run, upgrade_existing=upgrade_existing, max_upload_batch=max_upload_batch)
    except KindleDisconnected as exc:
        # Progress already committed per file; the next run picks up the rest.
        print(f"[Kindle] Disconnected mid-sync, will resume next run: {exc}", flush=True)
        return {"ok": False, "offline": True, "interrupted": True, "message": str(exc)}


def _sync_once(dry_run: bool = False, upgrade_existing: bool = False, max_upload_batch: int | None = None) -> dict[str, Any]:
    cfg = load_config()
    mf = MinifluxClient(cfg["miniflux_url"], cfg["api_key"])
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LOCK_FILE.open("w") as lf:
        try:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"ok": True, "skipped": "sync_already_running"}

        conn = init_db(cfg["state_db"])
        probe = ssh_run(cfg, "echo OK", timeout=8)
        if probe.returncode != 0 or b"OK" not in probe.stdout:
            return {"ok": False, "offline": True, "message": "Kindle offline/unreachable"}

        if not dry_run:
            migrate_legacy_rss_dir(cfg)
        kindle_files = scan_kindle_rss(cfg)
        tracked = {
            row[0]: {"category": row[1], "rel_path": row[2], "sha256": row[3], "state": row[4], "fmt_ver": row[5]}
            for row in conn.execute("SELECT entry_id, category, rel_path, sha256, state, fmt_ver FROM synced_entries")
        }

        to_mark_read: list[int] = []
        to_delete_kindle: list[str] = []
        archived_highlights = 0
        now = int(time.time())

        # Phase A: Kindle -> Miniflux + Highlight Archiving
        for eid, info in list(tracked.items()):
            if info["state"] != "on_kindle":
                continue
            rel = info["rel_path"]
            kf = kindle_files.get(rel)
            if kf is None:
                if cfg["mark_read_on_delete"]:
                    print(f"[Kindle->MF] Deleted on Kindle -> mark read: mf{eid} ({rel})", flush=True)
                    to_mark_read.append(eid)
            else:
                # Always archive highlights if present before any potential cleanup
                if kf["has_annots"] and not dry_run:
                    n_hl = archive_highlights_for_entry(cfg, mf, eid, rel)
                    if n_hl:
                        archived_highlights += n_hl
                        print(f"[Highlights] Archived {n_hl} highlight(s) from mf{eid}", flush=True)
                if kf["complete"] or kf["percent"] >= cfg["read_threshold"]:
                    print(f"[Kindle->MF] Finished on Kindle ({kf['percent']:.0%}) -> mark read: mf{eid} ({rel})", flush=True)
                    to_mark_read.append(eid)
                    if cfg["clean_read_from_kindle"]:
                        to_delete_kindle.append(rel)

        # Phase A2: Daily Digest progress -> mark read chapters in Miniflux & clean individual EPUBs
        for dg in scan_kindle_digests(cfg):
            mf_json = DIGESTS_DIR / (dg["name"][:-5] + ".json")
            if not mf_json.is_file():
                continue
            try:
                eids = json.loads(mf_json.read_text(encoding="utf-8")).get("entry_ids", [])
            except Exception:
                continue
            if not eids:
                continue
            # DocFragment[1]=briefing, DocFragment[2]=ch_001 (idx 0), ..., DocFragment[N+1]=ch_N (idx N-1)
            if dg["complete"] or dg["percent"] >= 0.90:
                finished_eids = list(eids)
            elif dg["frag"] >= 3:
                # All chapters strictly before current DocFragment are finished
                finished_eids = list(eids[: max(0, dg["frag"] - 2)])
            else:
                finished_eids = []
            for deid in finished_eids:
                info = tracked.get(deid)
                if info and info["state"] == "read":
                    continue
                if deid not in to_mark_read:
                    print(f"[Digest->MF] Read in {dg['name']} (pct={dg['percent']:.0%}, frag={dg['frag']}) -> mark read: mf{deid}", flush=True)
                    to_mark_read.append(deid)
                if info and info["state"] == "on_kindle" and cfg["clean_read_from_kindle"]:
                    to_delete_kindle.append(info["rel_path"])

        if to_mark_read and not dry_run:
            mf.mark_read(to_mark_read)
            for eid in to_mark_read:
                conn.execute("UPDATE synced_entries SET state='read', updated_at=? WHERE entry_id=?", (now, eid))
            conn.commit()

        # Phase B: Miniflux -> Kindle
        unread_entries = mf.get_unread_entries(cfg["max_articles"])
        unread_by_id = {int(e["id"]): e for e in unread_entries}

        for eid, info in list(tracked.items()):
            if info["state"] == "on_kindle" and eid not in unread_by_id and eid not in to_mark_read:
                rel = info["rel_path"]
                kf = kindle_files.get(rel)
                if kf and kf["has_annots"] and not dry_run:
                    archived_highlights += archive_highlights_for_entry(cfg, mf, eid, rel)
                print(f"[MF->Kindle] Read on phone/server -> remove from Kindle: mf{eid} ({rel})", flush=True)
                if cfg["clean_read_from_kindle"] and rel in kindle_files:
                    to_delete_kindle.append(rel)
                if not dry_run:
                    conn.execute("UPDATE synced_entries SET state='read', updated_at=? WHERE entry_id=?", (now, eid))
        if not dry_run:
            conn.commit()

        # Also purge orphaned Miniflux EPUBs on Kindle (e.g. from deleted feeds or stale state)
        if cfg["clean_read_from_kindle"]:
            for rel in list(kindle_files.keys()):
                m_mf = re.search(r"\[mf(\d+)\]\.epub$", rel)
                if m_mf:
                    oeid = int(m_mf.group(1))
                    if oeid not in unread_by_id:
                        print(f"[Orphan->Kindle] Deleted feed/read entry -> remove from Kindle: mf{oeid} ({rel})", flush=True)
                        to_delete_kindle.append(rel)
                        if not dry_run and oeid in tracked:
                            conn.execute("UPDATE synced_entries SET state='read', updated_at=? WHERE entry_id=?", (now, oeid))
            if not dry_run:
                conn.commit()

        if to_delete_kindle and not dry_run:
            delete_from_kindle(cfg, sorted(set(to_delete_kindle)))

        pending_items = []
        for eid, entry in unread_by_id.items():
            info = tracked.get(eid)
            needs_upgrade = bool(upgrade_existing and info and info["fmt_ver"] < EPUB_FORMAT_VERSION)
            if info and info["state"] == "on_kindle" and info["rel_path"] in kindle_files and not needs_upgrade:
                continue
            if eid in to_mark_read:
                continue
            pending_items.append((eid, entry))

        remaining_backlog = 0
        if max_upload_batch is not None and len(pending_items) > max_upload_batch:
            remaining_backlog = len(pending_items) - max_upload_batch
            pending_items = pending_items[:max_upload_batch]

        def _build_one(item):
            eid, entry = item
            cat, rel_path = make_rel_path(entry)
            content, extra_hero = enrich_entry_content(mf, entry, fetch_full=cfg["fetch_full_content"])
            epub, n_imgs = build_epub(entry, content, extra_hero_url=extra_hero)
            return eid, cat, rel_path, epub, n_imgs

        uploaded = 0
        uploaded_rels: set[str] = set()
        total_imgs = 0
        if pending_items:
            pool = ThreadPoolExecutor(max_workers=6)
            try:
                for eid, cat, rel_path, epub, n_imgs in pool.map(_build_one, pending_items):
                    total_imgs += n_imgs
                    print(f"[MF->Kindle] Upload v3 mf{eid} ({len(epub)//1024} KB, {n_imgs} imgs) -> {rel_path}", flush=True)
                    if not dry_run:
                        sha = upload_epub(cfg, rel_path, epub)
                        conn.execute(
                            """
                            INSERT INTO synced_entries(entry_id, category, rel_path, sha256, state, updated_at, fmt_ver)
                            VALUES (?, ?, ?, ?, 'on_kindle', ?, ?)
                            ON CONFLICT(entry_id) DO UPDATE SET
                                category=excluded.category,
                                rel_path=excluded.rel_path,
                                sha256=excluded.sha256,
                                state='on_kindle',
                                updated_at=excluded.updated_at,
                                fmt_ver=excluded.fmt_ver
                            """,
                            (eid, cat, rel_path, sha, now, EPUB_FORMAT_VERSION),
                        )
                        conn.commit()
                        uploaded_rels.add(rel_path)
                        tracked[eid] = {"category": cat, "rel_path": rel_path, "sha256": sha, "state": "on_kindle", "fmt_ver": EPUB_FORMAT_VERSION}
                        uploaded += 1
            finally:
                pool.shutdown(wait=True, cancel_futures=True)

        delivered_digests = sync_pending_digests(cfg, conn, dry_run=dry_run)
        stats_sync = {"updated": False, "reason": "skipped"}
        try:
            stats_sync = sync_koreader_statistics(cfg, dry_run=dry_run)
        except Exception as exc:
            stats_sync = {"updated": False, "reason": f"error: {exc}"}

        catalog_count = 0
        if not dry_run:
            for eid in to_mark_read:
                if eid in tracked:
                    tracked[eid]["state"] = "read"
            catalog_count = write_rss_catalog(
                cfg, unread_by_id, tracked, kindle_files, uploaded_rels, set(to_delete_kindle)
            )
            ssh_run(cfg, "sync", timeout=10)

        summary = {
            "ok": True,
            "marked_read": len(to_mark_read),
            "removed": len(set(to_delete_kindle)),
            "uploaded": uploaded,
            "remaining_backlog": remaining_backlog,
            "embedded_imgs": total_imgs,
            "archived_highlights": archived_highlights,
            "total_unread_tracked": len(unread_by_id),
            "delivered_digests": delivered_digests,
            "stats_sync": stats_sync,
            "catalog_count": catalog_count,
        }
        print("SYNC v3 DONE:", json.dumps(summary), flush=True)
        return summary


def main() -> int:
    ap = argparse.ArgumentParser(description="2-way Miniflux <-> Kindle EPUB sync (v3)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--upgrade-existing", action="store_true")
    ap.add_argument("--test-svg", action="store_true", help="Self-test inline SVG + trafilatura + highlight parser")
    args = ap.parse_args()

    if args.test_svg:
        sample = {
            "id": 999998,
            "title": "Test SVG Chart & Highlights",
            "author": "Data Lab",
            "published_at": "2026-12-05T16:00:00Z",
            "url": "https://example.com/chart",
            "reading_time": 4,
            "feed": {"title": "Info Data", "category": {"title": "Dati"}},
        }
        svg_html = '<p>Ecco un grafico SVG inline:</p><svg width="300" height="180" viewBox="0 0 300 180"><rect width="300" height="180" fill="white"/><rect x="20" y="100" width="40" height="60" fill="#222"/><rect x="80" y="60" width="40" height="100" fill="#555"/><rect x="140" y="30" width="40" height="130" fill="#111"/><text x="20" y="25" font-size="16" fill="black">Vendite 2026</text></svg>'
        epub, n_imgs = build_epub(sample, svg_html)
        assert n_imgs == 1, f"expected 1 rasterized SVG image, got {n_imgs}"
        lua_sample = '["annotations"] = { [1] = { ["text"] = "Frase chiave evidenziata", ["note"] = "Ottimo spunto", ["datetime"] = "2026-12-05 16:00:00" }, }'
        ann = parse_koreader_annotations(lua_sample)
        assert len(ann) == 1 and ann[0]["note"] == "Ottimo spunto", ann
        print(f"SELF-TEST v3 OK: epub={len(epub)}B, svg_imgs={n_imgs}, parsed_annots={ann}")
        return 0

    res = sync_once(dry_run=args.dry_run, upgrade_existing=args.upgrade_existing)
    return 0 if res.get("ok") or res.get("offline") else 1


if __name__ == "__main__":
    raise SystemExit(main())
