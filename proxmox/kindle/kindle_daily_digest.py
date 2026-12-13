#!/srv/kindle/venv/bin/python
"""Daily Newspaper Edition EPUB generator (The Economist / Il Post style).

Builds one multi-chapter EPUB grouped by category with a custom front-page
newspaper cover, interactive briefing TOC, embedded charts/SVG/photos, and
uploads it to /mnt/us/RSS/_Edizione Quotidiana/Rassegna - YYYY-MM-DD.epub.
"""
from __future__ import annotations

import argparse
import datetime
import html
import io
import json
import sys
import time
import uuid
import zipfile
from collections import defaultdict
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageOps

sys.path.insert(0, "/srv/kindle")
import kindle_rss_sync as krs

DAYS_IT = ["LUNEDÌ", "MARTEDÌ", "MERCOLEDÌ", "GIOVEDÌ", "VENERDÌ", "SABATO", "DOMENICA"]
MONTHS_IT = [
    "", "GENNAIO", "FEBBRAIO", "MARZO", "APRILE", "MAGGIO", "GIUGNO",
    "LUGLIO", "AGOSTO", "SETTEMBRE", "OTTOBRE", "NOVEMBRE", "DICEMBRE",
]
DIGEST_DIR = Path("/srv/kindle/digests")


def build_newspaper_cover(
    date_it: str,
    n_articles: int,
    total_mins: int,
    top_headlines: list[str],
    hero_im: Image.Image | None,
) -> bytes:
    W, H = 600, 800
    canvas = Image.new("L", (W, H), 255)
    draw = ImageDraw.Draw(canvas)

    f_mast = krs._load_font(krs.FONT_SERIF_BOLD, 42)
    f_sub = krs._load_font(krs.FONT_SANS_BOLD, 18)
    f_sec = krs._load_font(krs.FONT_SANS_BOLD, 17)
    f_hl = krs._load_font(krs.FONT_SERIF_BOLD, 21)

    # Top masthead
    draw.rectangle([28, 24, W - 28, 30], fill=15)
    mb = draw.textbbox((0, 0), "RASSEGNA QUOTIDIANA", font=f_mast)
    draw.text(((W - (mb[2] - mb[0])) // 2, 42), "RASSEGNA QUOTIDIANA", fill=10, font=f_mast)
    draw.line([(28, 98), (W - 28, 98)], fill=30, width=2)
    sub = f"{date_it}   ·   {n_articles} ARTICOLI   ·   ~{total_mins} MIN"
    sb = draw.textbbox((0, 0), sub, font=f_sub)
    draw.text(((W - (sb[2] - sb[0])) // 2, 108), sub, fill=40, font=f_sub)
    draw.line([(28, 136), (W - 28, 136)], fill=15, width=3)

    # Hero photo/chart in center
    y = 156
    if hero_im is not None:
        bw, bh = W - 64, 310
        fitted = ImageOps.fit(hero_im, (bw, bh), method=Image.Resampling.LANCZOS)
        canvas.paste(fitted, (32, y))
        draw.rectangle([32, y, 32 + bw, y + bh], outline=60, width=2)
        y += bh + 22
    else:
        y += 20

    # Front-page headlines box
    draw.rectangle([28, y, W - 28, y + 30], fill=20)
    draw.text((40, y + 6), "IN PRIMA PAGINA", fill=255, font=f_sec)
    y += 44
    for idx, hl in enumerate(top_headlines[:3], 1):
        lines = krs._wrap_text(draw, f"{idx}. {hl}", f_hl, W - 72, max_lines=2)
        for line in lines:
            if y > H - 48:
                break
            draw.text((36, y), line, fill=15, font=f_hl)
            y += 27
        y += 10
        if idx < min(3, len(top_headlines)) and y < H - 55:
            draw.line([(36, y - 5), (W - 36, y - 5)], fill=180, width=1)

    draw.line([(28, H - 30), (W - 28, H - 30)], fill=20, width=3)
    buf = io.BytesIO()
    canvas.save(buf, format="JPEG", quality=87, optimize=True)
    return buf.getvalue()


def select_balanced_entries(
    entries: list[dict[str, Any]], max_items: int = 24, max_dossiers: int = 6
) -> list[dict[str, Any]]:
    """Pick up to max_items: starred first, then up to max_dossiers Prima Pagina dossiers, then round-robin unique articles."""
    by_cat: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for e in entries:
        cat = ((e.get("feed") or {}).get("category") or {}).get("title") or "Generale"
        by_cat[cat].append(e)

    selected: list[dict[str, Any]] = []
    seen: set[int] = set()
    # 1. Starred first
    for e in entries:
        if e.get("starred") and int(e["id"]) not in seen and len(selected) < max_items:
            selected.append(e)
            seen.add(int(e["id"]))

    # 2. Opening Prima Pagina: up to max_dossiers unread multi-source Dossiers
    dossier_cat = "00 - Dossier"
    d_taken = sum(
        1 for e in selected
        if (((e.get("feed") or {}).get("category") or {}).get("title") or "") == dossier_cat
    )
    for e in by_cat.get(dossier_cat, []):
        if d_taken >= max_dossiers or len(selected) >= max_items:
            break
        eid = int(e["id"])
        if eid not in seen:
            selected.append(e)
            seen.add(eid)
            d_taken += 1

    # 3. Round-robin across non-dossier categories for balanced unique articles
    cats = sorted(c for c in by_cat.keys() if c != dossier_cat)
    idx = 0
    while len(selected) < max_items:
        progressed = False
        for c in cats:
            lst = by_cat[c]
            if idx < len(lst):
                e = lst[idx]
                eid = int(e["id"])
                if eid not in seen:
                    selected.append(e)
                    seen.add(eid)
                    progressed = True
                    if len(selected) >= max_items:
                        break
        if not progressed:
            break
        idx += 1
    return selected


DIGEST_CATEGORY_ORDER = ["00 - Dossier", "Italy", "World News", "Economia", "Dati", "Science", "Technology", "Culture"]


def order_digest_categories(categories: Any) -> list[str]:
    present = list(categories)
    return [c for c in DIGEST_CATEGORY_ORDER if c in present] + sorted(c for c in present if c not in DIGEST_CATEGORY_ORDER)


def digest_section_label(cat: str) -> str:
    if cat == "00 - Dossier":
        return "Prima Pagina · Dossier"
    return cat


def generate_daily_digest(max_items: int = 24, upload: bool = True) -> dict[str, Any]:
    cfg = krs.load_config()
    mf = krs.MinifluxClient(cfg["miniflux_url"], cfg["api_key"])
    now_dt = datetime.datetime.now()
    iso_date = now_dt.strftime("%Y-%m-%d")
    date_it = f"{DAYS_IT[now_dt.weekday()]} {now_dt.day} {MONTHS_IT[now_dt.month]} {now_dt.year}"

    raw_unread = mf.get_unread_entries(max(60, max_items * 3))
    chosen = select_balanced_entries(raw_unread, max_items=max_items)
    if not chosen:
        return {"ok": False, "message": "Nessun articolo non letto disponibile per la rassegna."}

    # Group chosen articles by category in stable reading order (Dossiers first as Prima Pagina)
    by_cat: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for e in chosen:
        cat = ((e.get("feed") or {}).get("category") or {}).get("title") or "Generale"
        by_cat[cat].append(e)
    ordered_cats = order_digest_categories(by_cat.keys())

    chapters: list[dict[str, Any]] = []
    all_images: list[dict[str, Any]] = []
    cover_hero: Image.Image | None = None
    total_mins = 0
    chap_idx = 0

    for cat in ordered_cats:
        for entry in by_cat[cat]:
            chap_idx += 1
            eid = int(entry["id"])
            title = html.unescape(entry.get("title") or f"Articolo {eid}").strip()
            feed = entry.get("feed") or {}
            feed_title = html.unescape(feed.get("title") or "RSS").strip()
            author = html.unescape(entry.get("author") or feed_title).strip() or feed_title
            pub = (entry.get("published_at") or "")[:10]
            url = entry.get("url") or ""
            rt = max(1, int(entry.get("reading_time") or 2))
            total_mins += rt

            content, extra_hero = krs.enrich_entry_content(mf, entry, fetch_full=cfg["fetch_full_content"])
            clean_body, lead_fig, imgs, hero_pil = krs.prepare_article_body(
                entry, content, extra_hero_url=extra_hero, img_prefix=f"c{chap_idx:02d}_"
            )
            all_images.extend(imgs)
            if cover_hero is None and hero_pil is not None:
                cover_hero = hero_pil

            fname = f"ch_{chap_idx:03d}.xhtml"
            kicker = f"{digest_section_label(cat).upper()}  ·  {feed_title}"
            meta_line = "  ·  ".join(p for p in [author if author != feed_title else "", pub, f"~{rt} min"] if p)
            xhtml = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="it">
<head>
  <meta charset="UTF-8"/>
  <title>{html.escape(title)}</title>
  <link rel="stylesheet" type="text/css" href="style.css"/>
</head>
<body>
  <header class="art-hdr">
    <p class="kicker">{html.escape(kicker)}</p>
    <h1>{html.escape(title)}</h1>
    <p class="meta">{html.escape(meta_line)}</p>
  </header>
  {lead_fig}
  <article>
    {clean_body}
  </article>
  <footer class="art-end">
    <p>■ Fine articolo ({chap_idx}/{len(chosen)}) — {html.escape(feed_title)}</p>
    {f'<p class="src">{html.escape(url)}</p>' if url else ''}
  </footer>
</body>
</html>
"""
            chapters.append({
                "id": f"ch{chap_idx:03d}",
                "entry_id": eid,
                "href": fname,
                "cat": cat,
                "feed": feed_title,
                "title": title,
                "rt": rt,
                "xhtml": xhtml,
            })

    # Front-page briefing chapter
    briefing_parts = [
        f'<header class="art-hdr"><p class="kicker">EDIZIONE QUOTIDIANA  ·  {html.escape(date_it)}</p>'
        f'<h1>Rassegna del {iso_date}</h1>'
        f'<p class="meta">{len(chapters)} articoli selezionati  ·  Tempo totale ~{total_mins} min</p></header>'
    ]
    nav_sections = ['<li><a href="briefing.xhtml">Prima Pagina &amp; Sommario</a></li>']
    for cat in ordered_cats:
        cat_chaps = [c for c in chapters if c["cat"] == cat]
        if not cat_chaps:
            continue
        sec_label = digest_section_label(cat)
        briefing_parts.append(f'<h2 class="digest-sec">{html.escape(sec_label)} ({len(cat_chaps)})</h2><ul class="digest-list">')
        sub_nav = []
        for c in cat_chaps:
            briefing_parts.append(
                f'<li><a href="{c["href"]}"><strong>{html.escape(c["title"])}</strong></a>'
                f'<span class="dmeta">{html.escape(c["feed"])} · ~{c["rt"]} min</span></li>'
            )
            sub_nav.append(f'<li><a href="{c["href"]}">{html.escape(c["feed"])}: {html.escape(c["title"])}</a></li>')
        briefing_parts.append("</ul>")
        nav_sections.append(
            f'<li><a href="{cat_chaps[0]["href"]}">{html.escape(sec_label)}</a><ol>{"".join(sub_nav)}</ol></li>'
        )

    briefing_xhtml = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="it">
<head><meta charset="UTF-8"/><title>Rassegna del {iso_date}</title><link rel="stylesheet" type="text/css" href="style.css"/></head>
<body>{"".join(briefing_parts)}</body>
</html>
"""
    nav_xhtml = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">
<head><meta charset="UTF-8"/><title>Indice</title></head>
<body><nav epub:type="toc" id="toc"><h1>Sommario</h1><ol>{"".join(nav_sections)}</ol></nav></body>
</html>
"""

    cover_bytes = build_newspaper_cover(
        date_it=date_it,
        n_articles=len(chapters),
        total_mins=total_mins,
        top_headlines=[c["title"] for c in chapters[:3]],
        hero_im=cover_hero,
    )

    book_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"rassegna-quotidiana-{iso_date}"))
    manifest_items = [
        '    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
        '    <item id="style" href="style.css" media-type="text/css"/>',
        '    <item id="briefing" href="briefing.xhtml" media-type="application/xhtml+xml"/>',
        '    <item id="cover-img" href="images/cover.jpg" media-type="image/jpeg" properties="cover-image"/>',
    ]
    spine_items = ['    <itemref idref="briefing"/>']
    for c in chapters:
        manifest_items.append(f'    <item id="{c["id"]}" href="{c["href"]}" media-type="application/xhtml+xml"/>')
        spine_items.append(f'    <itemref idref="{c["id"]}"/>')
    for img in all_images:
        manifest_items.append(f'    <item id="{img["id"]}" href="{img["href"]}" media-type="{img["media_type"]}"/>')

    content_opf = f"""<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="uid">urn:uuid:{book_uuid}</dc:identifier>
    <dc:title>Rassegna Quotidiana — {iso_date}</dc:title>
    <dc:creator>Miniflux Edicola</dc:creator>
    <dc:subject>Rassegna Stampa</dc:subject>
    <dc:language>it</dc:language>
    <meta name="cover" content="cover-img"/>
    <meta property="dcterms:modified">{time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}</meta>
  </metadata>
  <manifest>
{chr(10).join(manifest_items)}
  </manifest>
  <spine>
{chr(10).join(spine_items)}
  </spine>
</package>
"""
    container_xml = """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>
"""

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", container_xml, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/content.opf", content_opf, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/nav.xhtml", nav_xhtml, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/style.css", krs.EDITORIAL_CSS, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/briefing.xhtml", briefing_xhtml, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/images/cover.jpg", cover_bytes, compress_type=zipfile.ZIP_STORED)
        for c in chapters:
            zf.writestr(f"OEBPS/{c['href']}", c["xhtml"], compress_type=zipfile.ZIP_DEFLATED)
        for img in all_images:
            zf.writestr(f"OEBPS/{img['href']}", img["bytes"], compress_type=zipfile.ZIP_STORED)

    epub_bytes = buf.getvalue()
    DIGEST_DIR.mkdir(parents=True, exist_ok=True)
    local_out = DIGEST_DIR / f"Rassegna - {iso_date}.epub"
    local_out.write_bytes(epub_bytes)
    manifest_out = DIGEST_DIR / f"Rassegna - {iso_date}.json"
    manifest_out.write_text(json.dumps({
        "date": iso_date,
        "epub_name": f"Rassegna - {iso_date}.epub",
        "articles": len(chapters),
        "total_mins": total_mins,
        "entry_ids": [c["entry_id"] for c in chapters],
    }, indent=2), encoding="utf-8")

    uploaded_rel = None
    if upload:
        probe = krs.ssh_run(cfg, "echo OK", timeout=8)
        if probe.returncode == 0 and b"OK" in probe.stdout:
            krs.migrate_legacy_rss_dir(cfg)
            rel_path = f"_Edizione Quotidiana/Rassegna - {iso_date}.epub"
            krs.upload_epub(cfg, rel_path, epub_bytes)
            krs.ssh_run(cfg, f"rm -rf {krs.sh_quote(cfg['kindle_rss_dir'] + '/_Edizione Quotidiana/Rassegna - ' + iso_date + '.sdr')}", timeout=10)
            # Prune older daily editions beyond last 3
            krs.ssh_run(
                cfg,
                f'ls -1t "{cfg["kindle_rss_dir"]}/_Edizione Quotidiana"/Rassegna*.epub 2>/dev/null | tail -n +4 | while IFS= read -r old; do rm -rf "$old" "${{old%.epub}}.sdr"; done; sync',
                timeout=15,
            )
            uploaded_rel = rel_path

    res = {
        "ok": True,
        "date": iso_date,
        "articles": len(chapters),
        "images": len(all_images),
        "total_mins": total_mins,
        "size_kb": len(epub_bytes) // 1024,
        "local_path": str(local_out),
        "kindle_path": uploaded_rel,
    }
    print("DAILY DIGEST DONE:", json.dumps(res), flush=True)
    return res


def main() -> int:
    ap = argparse.ArgumentParser(description="Generate daily newspaper EPUB digest")
    ap.add_argument("--max-items", type=int, default=24)
    ap.add_argument("--no-upload", action="store_true")
    args = ap.parse_args()
    res = generate_daily_digest(max_items=args.max_items, upload=not args.no_upload)
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
