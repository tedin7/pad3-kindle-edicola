#!/usr/bin/env python3
"""
Cross-lingual RSS clustering + 2-stage local LLM Option A Dossier pipeline for Miniflux (Capy Reader + Kindle).

Stage 0: embeddinggemma-300M (llama-server --embedding) -> IT<->EN semantic + entity clustering
Stage 1: Qwen3.5-4B-Q4_K_M -> dense grounded Italian fact-sheet extraction (unloaded immediately)
Stage 2: gemma-4-E4B-it-IQ4_XS -> editorial synthesis & fact-check against raw sources (unloaded immediately)
Publish: Atom feed /feeds/dossiers.atom -> Miniflux API refresh -> verify unread -> mark N sources read
"""
from __future__ import annotations

import argparse
import array
import fcntl
import hashlib
import html
import json
import math
import operator
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import dossier_store as ds
import kindle_rss_sync as krs

LLAMA_SERVER = "/srv/kindle/llama/current/llama-server"
EMBED_MODEL = "/srv/kindle/models/embeddinggemma-300M-Q8_0.gguf"
STAGE1_MODEL = "/srv/kindle/models/Qwen3.5-4B-Q4_K_M.gguf"
STAGE2_MODEL = "/srv/kindle/models/gemma-4-E4B-it-IQ4_XS.gguf"
LOCK_FILE = Path("/srv/kindle/state/kindle_clusters.lock")
LOG_DIR = Path("/srv/kindle/state/cluster_logs")

DOSSIER_CATEGORY_NAME = "00 - Dossier"
DOSSIER_FEED_URL = os.environ.get("DOSSIER_FEED_URL", "http://192.168.112.1:18086/feeds/dossiers.atom")
DOSSIER_FEED_TITLE = "Dossier Raggruppati"

EMBED_PORT = 18198
GEN_PORT = 18199

STOP_ENTITIES = {
    "the", "and", "for", "with", "from", "that", "this", "after", "over", "into", "about",
    "what", "when", "where", "why", "how", "who", "says", "said", "new", "news", "live",
    "breaking", "video", "watch", "update", "report", "world", "today", "year", "years",
    "per", "con", "che", "come", "dopo", "cosa", "perché", "perche", "sono", "della",
    "delle", "degli", "nella", "nelle", "stato", "stati", "tutto", "tutti", "anche",
    "bbc", "guardian", "post", "npr", "reuters", "associated", "press", "linkiesta",
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
    "january", "february", "march", "april", "june", "july", "august", "september",
    "october", "november", "december", "dicembre", "novembre", "gennaio",
}

STAGE1_SYSTEM_IT = """Sei un analista giornalistico specializzato in estrazione fattuale multi-fonte.
Ricevi più articoli RSS (in italiano e/o inglese) che coprono la stessa notizia.
Il tuo compito è estrarre una SCHEDA FATTUALE DENSA E RIGOROSA in italiano per un redattore capo.

Regole ASSOLUTE:
1. ZERO invenzioni: riporta SOLO fatti, date, cifre, nomi propri e citazioni letterali presenti nelle fonti [1..N].
2. NON fare ipotesi e NON completare da memoria: se una fonte è un lancio breve, segnalalo senza inventare dettagli.
3. Conserva TUTTI i dettagli concreti e distintivi: nomi di persone, cariche esatte, cifre, date esatte, luoghi, organizzazioni, citazioni chiave.
4. Per ogni analisi, interpretazione o retroscena specifico portato da una testata, indica chiaramente NOME DELLA TESTATA e numero [n] così il redattore possa intrecciarlo nella narrazione.

Mantieni la scheda ultra-compatta (massimo 400 parole, bullet telegrafici ma densi di nomi, cifre e date). Formato obbligatorio:
## Fatti chiave e cronologia
- ... [n]
## Dettagli concreti, nomi, cifre e citazioni
- ... [n]
## Analisi e retroscena per testata (da integrare nel testo)
- <Testata> [n]: <analisi, interpretazione o dettaglio esclusivo portato da questa fonte>
"""

STAGE1_SYSTEM_EN = """You are a senior news analyst specializing in multi-source factual extraction.
You receive multiple English RSS articles covering the same news story.
Your task is to extract a DENSE, STRICTLY GROUNDED FACT SHEET in English for a senior magazine editor.

ABSOLUTE rules:
1. ZERO fabrications: include ONLY facts, dates, numbers, proper names, and direct quotes explicitly present in sources [1..N].
2. Do NOT speculate or fill gaps from memory: if a source is a short wire blurb, treat it as such without inventing details.
3. Preserve ALL concrete specifics: people, exact titles/roles, figures, dates, locations, organizations, key quotes.
4. For every distinct angle, context, or analysis contributed by a specific outlet, clearly note the OUTLET NAME and [n] so the editor can weave it seamlessly into the narrative.

Keep the fact sheet ultra-compact (max 400 words, terse bullets packed with names, figures, and dates). Mandatory format:
## Key Facts & Timeline
- ... [n]
## Concrete Details, Names, Figures & Quotes
- ... [n]
## Outlet-Specific Analysis & Context (to weave into prose)
- <Outlet> [n]: <unique context, interpretation, or detail added by this source>
"""

STAGE2_SYSTEM_IT = """Sei il redattore capo di un settimanale italiano autorevole (stile The Economist / Il Post).
Ricevi:
(A) Le FONTI ORIGINALI numerate [1..N] (in italiano e/o inglese)
(B) Una SCHEDA FATTUALE preparata da un analista.

Il tuo compito è scrivere UN UNICO articolo-dossier in italiano pronto per Kindle e Capy Reader, eseguendo allo stesso tempo un FACT-CHECK rigoroso della scheda contro le fonti originali.

Regole FERREE:
1. FACT-CHECK: verifica ogni data, nome, carica e affermazione contro le FONTI ORIGINALI (A). Scarta qualsiasi dettaglio della scheda NON confermato dalle fonti originali.
2. ZERO ridondanza: fondi tutte le fonti in un racconto unico, scorrevole, denso e piacevole da leggere, senza ripetere la stessa notizia più volte.
3. PROSPETTIVE INTRECCIATE NELL ARTICOLO (NESSUNA SEZIONE SEPARATA PER TESTATA): integra i diversi punti di vista, le analisi e i retroscena delle singole testate DIRETTAMENTE nei paragrafi narrativi citando la testata e il numero (es. "Come osserva Linkiesta [1]...", "Secondo il Guardian [3]...", "Valigia Blu evidenzia invece [4]..."). NON creare mai una sezione finale tipo "Angoli e prospettive delle testate".
4. ITALIANO NATURALE E GIORNALISTICO: niente calchi dall inglese (es. scrivi "leader della minoranza al Senato", mai "Senatore Minoritario").
5. CONSERVA I DETTAGLI CONCRETI: mantieni nomi, cifre, date e citazioni reali presenti nelle fonti.
6. CITAZIONI INLINE: inserisci [1], [2], ecc. sui fatti chiave, sulle citazioni e sulle analisi.
7. NON scrivere la sezione "Fonti raggruppate" (verrà aggiunta automaticamente dal sistema con i link cliccabili).

Struttura Markdown OBBLIGATORIA (inizia direttamente con # Titolo, zero preamboli):
# <Titolo editoriale incisivo in italiano>
**<Occhiello di 1 frase che spiega la notizia e perché conta>**

## In breve
- 3–4 punti essenziali con fatti concreti e implicazioni [n]

## Il quadro completo
4–6 paragrafi scorrevoli da articolo di settimanale che fondono cronologia, cause, protagonisti, cifre e le analisi/prospettive delle diverse testate intrecciate con citazione della fonte [n].
"""

STAGE2_SYSTEM_EN = """You are the senior editor of an authoritative English-language magazine (The Economist / Ars Technica / Atlantic editorial caliber).
You receive:
(A) The numbered ORIGINAL SOURCES [1..N] (in English)
(B) A FACT SHEET prepared by an analyst.

Your task is to write ONE cohesive, magazine-grade English dossier ready for Kindle and Capy Reader, while strictly FACT-CHECKING the fact sheet against the original sources.

STRICT rules:
1. FACT-CHECK: verify every date, name, title, figure, and quote against the ORIGINAL SOURCES (A). Drop any claim from the fact sheet NOT explicitly supported by the original sources.
2. ZERO redundancy: merge all overlapping wires and reports into one crisp, flowing narrative without repeating the same event.
3. WEAVE OUTLET PERSPECTIVES DIRECTLY INTO THE ARTICLE (NO SEPARATE PERSPECTIVES LIST): integrate the unique reporting, framing, and analysis of each outlet naturally INSIDE the body paragraphs with explicit outlet attribution and citation (e.g. "As Ars Technica notes [3]...", "Nautilus emphasizes [2]...", "According to NPR [5]..."). NEVER add a separate section like "Media Perspectives" or "Outlet Angles".
4. KEEP CONCRETE SPECIFICS: preserve real numbers, dates, technical/political details, names, and direct quotes.
5. INLINE CITATIONS: include [1], [2], etc. on key facts, quotes, and outlet analyses.
6. DO NOT write a "Grouped Sources" / "Sources" section at the end (it is appended deterministically with clickable links).

Mandatory Markdown structure (start directly with # Title, zero preamble):
# <Sharp editorial headline in English>
**<1-sentence deck explaining what happened and why it matters>**

## At a Glance
- 3–4 crisp bullets with concrete facts and implications [n]

## The Full Story
4–6 flowing magazine paragraphs integrating timeline, specifics, figures, and distinct reporting/analysis from each outlet woven naturally with inline source citations [n].
"""


ITALIAN_FEED_MARKERS = (
    "il post", "linkiesta", "valigia blu", "il bo live", "info data", "infodata",
    "repubblica", "corriere", "ansa", "sole 24", "sole24", "internazionale",
    "wired italia", "agi", "adnkronos", "domani", "foglio", "stampa", "open",
    "fanpage", "tpi", "tgcom", "sky tg", "rainews", "euronews it", "ultimouomo",
)
ITALIAN_STOP_RE = re.compile(
    r"\b(che|della|delle|degli|nella|nelle|perché|perche|anche|dopo|come|sono|stato|stati|"
    r"questo|questa|questi|queste|senza|contro|verso|prima|nuovo|nuova|governo|italia|italiano|"
    r"morto|morta|eletto|eletta|annuncia|annunciato|candiderà|candidarsi)\b",
    re.I,
)


def is_italian_article(item: dict[str, Any]) -> bool:
    feed = (item.get("feed") or item.get("feed_title") or "").lower()
    if any(m in feed for m in ITALIAN_FEED_MARKERS):
        return True
    url = (item.get("url") or "").lower()
    if ".it/" in url or "/it/" in url:
        return True
    t = item.get("title") or ""
    pl = (item.get("plain") or "")[:500]
    sample = f"{t} {pl}"
    hits = ITALIAN_STOP_RE.findall(sample)
    if len(hits) >= 2:
        return True
    if len(hits) >= 1 and re.search(r"[àèéìòù]", sample):
        return True
    return False


def detect_cluster_language(items: list[dict[str, Any]]) -> str:
    """Return it if AT LEAST ONE article in the cluster is Italian, else en."""
    for it in items:
        if is_italian_article(it):
            return "it"
    return "en"


def strip_html(raw: str) -> str:
    txt = html.unescape(raw or "")
    txt = re.sub(r"<script[^>]*>.*?</script>", " ", txt, flags=re.I | re.S)
    txt = re.sub(r"<style[^>]*>.*?</style>", " ", txt, flags=re.I | re.S)
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = re.sub(r"\s+", " ", txt).strip()
    return txt


def parse_iso_ts(s: str) -> float:
    if not s:
        return 0.0
    try:
        s2 = s.replace("Z", "+00:00")
        return datetime.fromisoformat(s2).timestamp()
    except Exception:
        return 0.0


def extract_entities(title: str, snippet: str) -> set[str]:
    text = f"{title} {snippet[:260]}"
    ents: set[str] = set()
    for tok in re.findall(r"\b[A-Z]{2,}(?:-\d+)?\b|\b[A-Z]-\d+\b|\b20\d{2}\b", text):
        low = tok.lower()
        if low not in STOP_ENTITIES and len(low) >= 2:
            ents.add(low)
    for tok in re.findall(r"\b[A-ZÀ-Ý][a-zà-ý]{2,}(?:-[A-ZÀ-Ý]?[a-zà-ý]{2,})*\b", text):
        low = tok.lower()
        if low not in STOP_ENTITIES and len(low) >= 4:
            ents.add(low)
    for tok in re.findall(r"\b[a-zà-ý]{5,}\b", title.lower()):
        if tok not in STOP_ENTITIES:
            ents.add(tok)
    return ents


def title_tokens(title: str) -> set[str]:
    toks = set(re.findall(r"[a-z0-9à-ÿ]{3,}", (title or "").lower()))
    return toks - STOP_ENTITIES


def norm_vec(vals: list[float]) -> array.array:
    arr = array.array("f", vals)
    n = math.sqrt(sum(x * x for x in arr))
    if n > 0:
        inv = 1.0 / n
        for i in range(len(arr)):
            arr[i] *= inv
    return arr


def dot_vec(a: array.array, b: array.array) -> float:
    return float(sum(map(operator.mul, a, b)))


def mean_vec(vecs: list[array.array]) -> array.array:
    dim = len(vecs[0])
    acc = [0.0] * dim
    for v in vecs:
        for i in range(dim):
            acc[i] += v[i]
    return norm_vec(acc)


def bytes_to_vec(blob: bytes) -> array.array:
    a = array.array("f")
    a.frombytes(blob)
    return a


class ManagedLlamaServer:
    def __init__(self, model_path: str, port: int, extra_args: list[str], log_name: str):
        self.model_path = model_path
        self.port = port
        self.extra_args = extra_args
        self.log_name = log_name
        self.proc: subprocess.Popen | None = None
        self.log_fp = None

    def __enter__(self) -> "ManagedLlamaServer":
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        self.log_fp = open(LOG_DIR / f"{self.log_name}.log", "w", encoding="utf-8")
        cmd = [
            "nice", "-n", "19", "ionice", "-c", "3",
            LLAMA_SERVER,
            "-m", self.model_path,
            "--host", "127.0.0.1",
            "--port", str(self.port),
            "-t", "6",
            "-tb", "8",
            "--no-warmup",
            *self.extra_args,
        ]
        self.proc = subprocess.Popen(cmd, stdout=self.log_fp, stderr=subprocess.STDOUT)
        t0 = time.time()
        while time.time() - t0 < 120:
            if self.proc.poll() is not None:
                raise RuntimeError(f"llama-server ({self.log_name}) exited early rc={self.proc.returncode}")
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=2) as r:
                    if r.status == 200:
                        return self
            except Exception:
                pass
            time.sleep(0.4)
        self.__exit__(None, None, None)
        raise RuntimeError(f"llama-server ({self.log_name}) health timeout")

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.proc is not None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=12)
            except Exception:
                self.proc.kill()
                self.proc.wait(timeout=5)
            self.proc = None
        if self.log_fp is not None:
            self.log_fp.close()
            self.log_fp = None
        time.sleep(1.0)

    def embed_batch(self, texts: list[str]) -> list[array.array]:
        payload = json.dumps({"input": texts}).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/v1/embeddings",
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=120) as r:
            resp = json.loads(r.read().decode("utf-8"))
        items = sorted(resp["data"], key=lambda x: x["index"])
        return [norm_vec(it["embedding"]) for it in items]

    def chat(self, system_prompt: str, user_prompt: str, max_tokens: int = 1500, temp: float = 0.25) -> tuple[str, dict[str, Any]]:
        payload = json.dumps({
            "model": Path(self.model_path).name,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": temp,
            "top_p": 0.9,
            "max_tokens": max_tokens,
        }).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/v1/chat/completions",
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        t0 = time.time()
        with urllib.request.urlopen(req, timeout=480) as r:
            resp = json.loads(r.read().decode("utf-8"))
        wall = round(time.time() - t0, 2)
        content = (resp["choices"][0]["message"].get("content") or "").strip()
        timings = resp.get("timings", {})
        meta = {
            "wall_sec": wall,
            "pp_tps": round(timings.get("prompt_per_second", 0), 1),
            "tg_tps": round(timings.get("predicted_per_second", 0), 1),
            "ptok": (resp.get("usage") or {}).get("prompt_tokens"),
            "ctok": (resp.get("usage") or {}).get("completion_tokens"),
        }
        return content, meta


def mf_client() -> tuple[dict[str, Any], krs.MinifluxClient]:
    cfg = krs.load_config()
    return cfg, krs.MinifluxClient(cfg["miniflux_url"], cfg["api_key"])


def ensure_dossier_feed(mf: krs.MinifluxClient) -> int:
    cats = mf._req("GET", "/v1/categories") or []
    cat_id = None
    for c in cats:
        if (c.get("title") or "").strip() == DOSSIER_CATEGORY_NAME:
            cat_id = int(c["id"])
            break
    if cat_id is None:
        created = mf._req("POST", "/v1/categories", {"title": DOSSIER_CATEGORY_NAME})
        cat_id = int(created["id"])

    feeds = mf._req("GET", "/v1/feeds") or []
    for f in feeds:
        if (f.get("feed_url") or "").strip() == DOSSIER_FEED_URL:
            fid = int(f["id"])
            if (f.get("title") or "").strip() != DOSSIER_FEED_TITLE or int((f.get("category") or {}).get("id", 0)) != cat_id:
                mf._req("PUT", f"/v1/feeds/{fid}", {"title": DOSSIER_FEED_TITLE, "category_id": cat_id, "crawler": False})
            return fid

    created = mf._req("POST", "/v1/feeds", {
        "feed_url": DOSSIER_FEED_URL,
        "category_id": cat_id,
        "crawler": False,
    })
    fid = int(created["feed_id"])
    mf._req("PUT", f"/v1/feeds/{fid}", {"title": DOSSIER_FEED_TITLE, "category_id": cat_id, "crawler": False})
    return fid


def fetch_all_unread(mf: krs.MinifluxClient, exclude_feed_id: int | None = None) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    offset = 0
    limit = 250
    while True:
        res = mf._req("GET", f"/v1/entries?status=unread&limit={limit}&offset={offset}&order=published_at&direction=desc")
        batch = (res or {}).get("entries") or []
        if not batch:
            break
        for e in batch:
            fid = int((e.get("feed") or {}).get("id") or e.get("feed_id") or 0)
            ft = ((e.get("feed") or {}).get("title") or "").strip()
            if exclude_feed_id and fid == exclude_feed_id:
                continue
            if ft.lower() == DOSSIER_FEED_TITLE.lower():
                continue
            entries.append(e)
        if len(batch) < limit:
            break
        offset += limit
    return entries


def compute_and_cache_embeddings(conn, entries: list[dict[str, Any]]) -> dict[int, array.array]:
    existing: dict[int, tuple[str, bytes]] = {}
    for row in conn.execute("SELECT entry_id, text_hash, vec FROM entry_embeddings"):
        existing[int(row["entry_id"])] = (row["text_hash"], row["vec"])

    to_embed: list[tuple[dict[str, Any], str, str]] = []
    vecs: dict[int, array.array] = {}

    for e in entries:
        eid = int(e["id"])
        title = html.unescape(e.get("title") or "").strip()
        title_emb = re.sub(r"^(?:show|ask|tell|launch)\s+hn\s*[:\-–—]\s*", "", title, flags=re.I).strip() or title
        plain = strip_html(e.get("content") or "")
        body_clean = "" if (len(plain) < 40 or plain.lower() in ("comments", "commenti")) else plain[:420]
        doc = f"title: {title_emb} | text: {body_clean}" if body_clean else f"title: {title_emb}"
        th = hashlib.sha1(doc.encode("utf-8")).hexdigest()
        if eid in existing and existing[eid][0] == th:
            vecs[eid] = bytes_to_vec(existing[eid][1])
        else:
            to_embed.append((e, th, doc))

    if to_embed:
        print(f"[embed] Embedding {len(to_embed)} new/updated entries via embeddinggemma-300M ...", flush=True)
        t0 = time.time()
        with ManagedLlamaServer(
            EMBED_MODEL,
            EMBED_PORT,
            ["--embedding", "--pooling", "mean", "-ngl", "99", "-c", "2048", "-ub", "2048"],
            "embed",
        ) as srv:
            now = ds.iso_now()
            bs = 24
            for i in range(0, len(to_embed), bs):
                chunk = to_embed[i : i + bs]
                embs = srv.embed_batch([c[2] for c in chunk])
                for (e, th, _), vec in zip(chunk, embs):
                    eid = int(e["id"])
                    vecs[eid] = vec
                    feed = e.get("feed") or {}
                    conn.execute(
                        """
                        INSERT INTO entry_embeddings(entry_id, feed_id, feed_title, title, published_at, text_hash, dim, vec, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(entry_id) DO UPDATE SET
                            feed_id=excluded.feed_id, feed_title=excluded.feed_title, title=excluded.title,
                            published_at=excluded.published_at, text_hash=excluded.text_hash,
                            dim=excluded.dim, vec=excluded.vec, updated_at=excluded.updated_at
                        """,
                        (
                            eid,
                            int(feed.get("id") or e.get("feed_id") or 0),
                            html.unescape(feed.get("title") or "RSS").strip(),
                            html.unescape(e.get("title") or "").strip(),
                            e.get("published_at") or "",
                            th,
                            len(vec),
                            vec.tobytes(),
                            now,
                        ),
                    )
                conn.commit()
        dt = round(time.time() - t0, 2)
        print(f"[embed] Embedded {len(to_embed)} entries in {dt}s (server unloaded).", flush=True)

    return vecs


def detect_clusters(
    entries: list[dict[str, Any]],
    vecs: dict[int, array.array],
    max_days: float = 21.0,
) -> list[dict[str, Any]]:
    """Precision cross-lingual IT<->EN clustering with anti-chaining centroid guard."""
    items = []
    comic_re = re.compile(
        r"\b(peanuts|vignetta|striscia|xkcd|oroscopo|horoscope|cruciverba|wordle|"
        r"le prime pagine di oggi|evening post|le canzoni|un regalo al giorno)\b",
        re.I,
    )
    for e in entries:
        eid = int(e["id"])
        if eid not in vecs:
            continue
        title = html.unescape(e.get("title") or "").strip()
        if comic_re.search(title):
            continue
        plain = strip_html(e.get("content") or "")
        if plain.lower() in ("comments", "commenti"):
            plain = ""
        ts = parse_iso_ts(e.get("published_at") or "")
        items.append({
            "entry": e,
            "id": eid,
            "feed": html.unescape(((e.get("feed") or {}).get("title") or "RSS")).strip(),
            "title": title,
            "plain": plain,
            "chars": len(plain),
            "url": (e.get("url") or "").strip(),
            "published_at": e.get("published_at") or "",
            "ts": ts,
            "vec": vecs[eid],
            "ents": extract_entities(title, plain),
            "ttoks": title_tokens(title),
        })

    items.sort(key=lambda x: x["ts"], reverse=True)
    max_gap_sec = max_days * 86400.0
    n = len(items)
    edges: list[tuple[float, int, int]] = []

    for i in range(n):
        ai = items[i]
        vi = ai["vec"]
        tsi = ai["ts"]
        for j in range(i + 1, n):
            aj = items[j]
            if tsi and aj["ts"] and (tsi - aj["ts"]) > max_gap_sec:
                break
            sim = dot_vec(vi, aj["vec"])
            if sim < 0.63:
                continue
            shared_ents = ai["ents"] & aj["ents"]
            t_union = ai["ttoks"] | aj["ttoks"]
            t_jacc = (len(ai["ttoks"] & aj["ttoks"]) / len(t_union)) if t_union else 0.0
            same_hn = (ai["feed"].lower() == "hacker news" and aj["feed"].lower() == "hacker news")
            if same_hn:
                is_match = (sim >= 0.78) or (sim >= 0.71 and len(shared_ents) >= 1)
            else:
                is_match = (
                    (sim >= 0.74)
                    or (sim >= 0.65 and len(shared_ents) >= 1)
                    or (t_jacc >= 0.65 and sim >= 0.63)
                )
            if is_match:
                edges.append((sim, i, j))

    edges.sort(key=lambda x: x[0], reverse=True)
    cluster_of = [-1] * n
    clusters_idx: list[list[int]] = []
    centroids: list[array.array] = []

    for sim, i, j in edges:
        ci, cj = cluster_of[i], cluster_of[j]
        if ci == -1 and cj == -1:
            cid = len(clusters_idx)
            clusters_idx.append([i, j])
            centroids.append(mean_vec([items[i]["vec"], items[j]["vec"]]))
            cluster_of[i] = cid
            cluster_of[j] = cid
        elif ci != -1 and cj == -1:
            if len(clusters_idx[ci]) < 15 and dot_vec(items[j]["vec"], centroids[ci]) >= 0.64:
                clusters_idx[ci].append(j)
                centroids[ci] = mean_vec([items[k]["vec"] for k in clusters_idx[ci]])
                cluster_of[j] = ci
        elif ci == -1 and cj != -1:
            if len(clusters_idx[cj]) < 15 and dot_vec(items[i]["vec"], centroids[cj]) >= 0.64:
                clusters_idx[cj].append(i)
                centroids[cj] = mean_vec([items[k]["vec"] for k in clusters_idx[cj]])
                cluster_of[i] = cj
        elif ci != cj:
            csim = dot_vec(centroids[ci], centroids[cj])
            merged = clusters_idx[ci] + clusters_idx[cj]
            if len(merged) <= 20:
                ents_i = set().union(*(items[k]["ents"] for k in clusters_idx[ci]))
                ents_j = set().union(*(items[k]["ents"] for k in clusters_idx[cj]))
                shared_c = ents_i & ents_j
                can_merge = (csim >= 0.74) or (csim >= 0.65 and len(shared_c) >= 2)
                if can_merge:
                    mc = mean_vec([items[k]["vec"] for k in merged])
                    floor = 0.61 if len(shared_c) >= 2 else 0.65
                    if all(dot_vec(items[k]["vec"], mc) >= floor for k in merged):
                        clusters_idx[ci] = merged
                        centroids[ci] = mc
                        for k in clusters_idx[cj]:
                            cluster_of[k] = ci
                        clusters_idx[cj] = []

    out: list[dict[str, Any]] = []
    for members, cent in zip(clusters_idx, centroids):
        if len(members) < 2:
            continue
        tot_ch = sum(items[k]["chars"] for k in members)
        fset = {items[k]["feed"] for k in members}
        if tot_ch < 150 and len(fset) == 1:
            continue
        m_items = [items[k] for k in members]
        m_items.sort(key=lambda x: (x["ts"], x["chars"]), reverse=True)
        feeds = sorted({x["feed"] for x in m_items})
        newest_ts = max(x["ts"] for x in m_items)
        rich_count = sum(1 for x in m_items if x["chars"] >= 400)
        score = len(feeds) * 3.0 + len(m_items) * 1.2 + rich_count * 1.5
        out.append({
            "items": m_items,
            "feeds": feeds,
            "centroid": cent,
            "newest_ts": newest_ts,
            "score": score,
            "total_chars": sum(x["chars"] for x in m_items),
        })

    out.sort(key=lambda c: (c["score"], c["newest_ts"]), reverse=True)
    return out


def select_prompt_sources(items: list[dict[str, Any]], max_sources: int = 8) -> list[dict[str, Any]]:
    if len(items) <= max_sources:
        return items
    chosen: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    by_feed: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for it in items:
        by_feed[it["feed"]].append(it)
    for feed, arr in sorted(by_feed.items(), key=lambda kv: max(x["chars"] for x in kv[1]), reverse=True):
        best = max(arr, key=lambda x: (x["chars"], x["ts"]))
        chosen.append(best)
        seen_ids.add(best["id"])
        if len(chosen) >= max_sources:
            break
    for it in sorted(items, key=lambda x: (x["chars"], x["ts"]), reverse=True):
        if len(chosen) >= max_sources:
            break
        if it["id"] not in seen_ids:
            chosen.append(it)
            seen_ids.add(it["id"])
    chosen.sort(key=lambda x: x["ts"], reverse=True)
    return chosen


def build_sources_block(prompt_items: list[dict[str, Any]], max_total_chars: int = 12500, lang: str = "it") -> str:
    n = len(prompt_items)
    rem = max_total_chars
    short_cnt = sum(1 for x in prompt_items if x["chars"] <= 450)
    long_cnt = max(1, n - short_cnt)
    per_long = min(3200, max(1200, (rem - short_cnt * 450) // long_cnt))
    blocks = []
    for idx, it in enumerate(prompt_items, 1):
        dt = (it["published_at"] or "")[:16].replace("T", " ")
        lim = 450 if it["chars"] <= 450 else per_long
        body = it["plain"][:lim]
        if len(it["plain"]) > lim:
            body += " [...]"
        feed = it["feed"]
        title = it["title"]
        if lang == "en":
            blocks.append(f"[{idx}] Outlet: {feed} | Date: {dt} | Title: {title}\nText: {body}")
        else:
            blocks.append(f"[{idx}] Testata: {feed} | Data: {dt} | Titolo: {title}\nTesto: {body}")
    return "\n\n---\n\n".join(blocks)


def ensure_full_text_for_cluster(mf: krs.MinifluxClient, cluster: dict[str, Any]) -> None:
    for it in cluster["items"]:
        if it["chars"] < 700 and it["url"]:
            try:
                rich_html, _ = krs.enrich_entry_content(mf, it["entry"], fetch_full=True)
                plain = strip_html(rich_html)
                if len(plain) > it["chars"] + 150:
                    it["plain"] = plain
                    it["chars"] = len(plain)
            except Exception:
                pass


def make_cluster_id(items: list[dict[str, Any]]) -> str:
    ids_sorted = sorted(int(x["id"]) for x in items)
    base = ",".join(str(x) for x in ids_sorted)
    h = hashlib.sha1(base.encode("utf-8")).hexdigest()[:10]
    day = datetime.now(timezone.utc).strftime("%Y%m%d")
    return f"cls-{day}-{h}"


def publish_and_mark_read(
    conn,
    mf: krs.MinifluxClient,
    dossier_feed_id: int,
    cluster_id: str,
    dossier_guid: str,
    title: str,
    source_items: list[dict[str, Any]],
    old_dossier_mf_id: int | None = None,
) -> dict[str, Any]:
    mf._req("PUT", f"/v1/feeds/{dossier_feed_id}/refresh")
    expected_url = f"{ds.PUBLIC_BASE_URL}/dossier/{cluster_id}"
    found_entry = None
    for _ in range(18):
        time.sleep(0.8)
        res = mf._req("GET", f"/v1/feeds/{dossier_feed_id}/entries?limit=40&order=published_at&direction=desc")
        for e in (res or {}).get("entries") or []:
            e_url = (e.get("url") or "").strip()
            e_title = (e.get("title") or "").strip()
            if e_url.startswith(expected_url) or title in e_title:
                if old_dossier_mf_id and int(e["id"]) == old_dossier_mf_id:
                    continue
                found_entry = e
                break
        if found_entry:
            break

    if not found_entry:
        raise RuntimeError(f"Anti-loss guard: dossier {cluster_id} not visible in Miniflux after refresh; sources NOT marked read!")

    new_mf_id = int(found_entry["id"])
    if found_entry.get("status") != "unread":
        mf._req("PUT", "/v1/entries", {"entry_ids": [new_mf_id], "status": "unread"})

    to_mark_read = sorted({int(x["id"]) for x in source_items})
    if old_dossier_mf_id and old_dossier_mf_id != new_mf_id:
        to_mark_read.append(old_dossier_mf_id)

    mf.mark_read(to_mark_read)
    now = ds.iso_now()
    conn.execute(
        "UPDATE clusters SET status='published', miniflux_entry_id=?, published_at=?, updated_at=? WHERE cluster_id=?",
        (new_mf_id, now, now, cluster_id),
    )
    for x in source_items:
        conn.execute(
            """
            INSERT INTO cluster_sources(entry_id, cluster_id, feed_title, title, url, published_at, marked_read_at, restored_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
            ON CONFLICT(entry_id) DO UPDATE SET
                cluster_id=excluded.cluster_id, marked_read_at=excluded.marked_read_at, restored_at=NULL
            """,
            (int(x["id"]), cluster_id, x["feed"], x["title"], x["url"], x["published_at"], now),
        )
    conn.commit()
    return {"cluster_id": cluster_id, "miniflux_entry_id": new_mf_id, "marked_read_count": len(source_items)}


def undo_cluster(cluster_id: str) -> dict[str, Any]:
    conn = ds.init_db()
    row = conn.execute("SELECT * FROM clusters WHERE cluster_id=?", (cluster_id,)).fetchone()
    if not row:
        conn.close()
        return {"ok": False, "error": f"cluster {cluster_id} non trovato"}
    src_rows = conn.execute("SELECT entry_id FROM cluster_sources WHERE cluster_id=?", (cluster_id,)).fetchall()
    src_ids = [int(r["entry_id"]) for r in src_rows]
    _, mf = mf_client()
    if src_ids:
        mf._req("PUT", "/v1/entries", {"entry_ids": src_ids, "status": "unread"})
    mf_eid = row["miniflux_entry_id"]
    if mf_eid:
        mf.mark_read([int(mf_eid)])
    now = ds.iso_now()
    conn.execute("UPDATE clusters SET status='undone', updated_at=? WHERE cluster_id=?", (now, cluster_id))
    conn.execute("UPDATE cluster_sources SET restored_at=? WHERE cluster_id=?", (now, cluster_id))
    conn.commit()
    conn.close()
    return {"ok": True, "cluster_id": cluster_id, "restored_unread": len(src_ids), "marked_dossier_read": mf_eid}


def handle_late_arrivals(
    conn,
    mf: krs.MinifluxClient,
    entries: list[dict[str, Any]],
    vecs: dict[int, array.array],
    max_days: float = 21.0,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[int]]:
    pub_rows = conn.execute(
        "SELECT * FROM clusters WHERE status='published' AND centroid IS NOT NULL ORDER BY updated_at DESC LIMIT 120"
    ).fetchall()
    if not pub_rows:
        return entries, [], []

    now_ts = time.time()
    active_pub = []
    for r in pub_rows:
        lts = parse_iso_ts(r["last_article_at"] or r["updated_at"])
        if now_ts - lts <= max_days * 86400.0:
            active_pub.append((r, bytes_to_vec(r["centroid"])))
    if not active_pub:
        return entries, [], []

    matched_by_cid: dict[str, list[dict[str, Any]]] = defaultdict(list)
    remaining: list[dict[str, Any]] = []
    already_src = {int(r[0]) for r in conn.execute("SELECT entry_id FROM cluster_sources WHERE restored_at IS NULL")}

    for e in entries:
        eid = int(e["id"])
        if eid in already_src or eid not in vecs:
            remaining.append(e)
            continue
        v = vecs[eid]
        best_sim = 0.0
        best_row = None
        for r, cent in active_pub:
            sim = dot_vec(v, cent)
            if sim > best_sim:
                best_sim = sim
                best_row = r
        if best_row is not None and best_sim >= 0.80:
            matched_by_cid[best_row["cluster_id"]].append(e)
        else:
            remaining.append(e)

    update_jobs: list[dict[str, Any]] = []
    silent_dups: list[int] = []
    for r, _ in active_pub:
        cid = r["cluster_id"]
        new_es = matched_by_cid.get(cid)
        if not new_es:
            continue
        mf_eid = r["miniflux_entry_id"]
        dossier_unread = False
        if mf_eid:
            try:
                cur = mf._req("GET", f"/v1/entries/{mf_eid}")
                dossier_unread = (cur or {}).get("status") == "unread"
            except Exception:
                dossier_unread = False

        # Protect dossiers already included in todays Rassegna Quotidiana from mid-day v2 replacement
        in_today_digest = False
        if mf_eid:
            try:
                today_iso = datetime.now().strftime("%Y-%m-%d")
                dm = Path(f"/srv/kindle/digests/Rassegna - {today_iso}.json")
                if dm.is_file():
                    dids = json.loads(dm.read_text(encoding="utf-8")).get("entry_ids") or []
                    in_today_digest = int(mf_eid) in {int(x) for x in dids}
            except Exception:
                pass
        if dossier_unread and not in_today_digest:
            old_ids = json.loads(r["source_ids_json"] or "[]")
            old_entries = []
            for oid in old_ids:
                try:
                    old_entries.append(mf._req("GET", f"/v1/entries/{oid}"))
                except Exception:
                    pass
            combined = old_entries + new_es
            c_items = []
            for ce in combined:
                ctitle = html.unescape(ce.get("title") or "").strip()
                cplain = strip_html(ce.get("content") or "")
                c_items.append({
                    "entry": ce,
                    "id": int(ce["id"]),
                    "feed": html.unescape(((ce.get("feed") or {}).get("title") or "RSS")).strip(),
                    "title": ctitle,
                    "plain": cplain,
                    "chars": len(cplain),
                    "url": (ce.get("url") or "").strip(),
                    "published_at": ce.get("published_at") or "",
                    "ts": parse_iso_ts(ce.get("published_at") or ""),
                    "vec": vecs.get(int(ce["id"])),
                })
            c_items.sort(key=lambda x: (x["ts"], x["chars"]), reverse=True)
            update_jobs.append({
                "cluster_id": cid,
                "version": int(r["version"] or 1) + 1,
                "old_dossier_mf_id": mf_eid,
                "items": c_items,
                "centroid": bytes_to_vec(r["centroid"]),
                "feeds": sorted({x["feed"] for x in c_items}),
            })
        else:
            for ne in new_es:
                plain = strip_html(ne.get("content") or "")
                if len(plain) < 500:
                    silent_dups.append(int(ne["id"]))
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO cluster_sources(entry_id, cluster_id, feed_title, title, url, published_at, marked_read_at, restored_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
                        """,
                        (
                            int(ne["id"]),
                            cid,
                            html.unescape(((ne.get("feed") or {}).get("title") or "RSS")).strip(),
                            html.unescape(ne.get("title") or "").strip(),
                            (ne.get("url") or "").strip(),
                            ne.get("published_at") or "",
                            ds.iso_now(),
                        ),
                    )
                else:
                    remaining.append(ne)
            if silent_dups:
                mf.mark_read(silent_dups)
                conn.commit()

    return remaining, update_jobs, silent_dups


def run_pipeline(
    limit: int = 5,
    mode: str = "auto",
    force: bool = False,
    dry_run: bool = False,
    min_feeds: int = 1,
    cluster_indices: list[int] | None = None,
) -> dict[str, Any]:
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    lock_fp = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return {"ok": False, "error": "already_running"}

    try:
        conn = ds.init_db()
        _, mf = mf_client()
        dossier_feed_id = ensure_dossier_feed(mf)
        unread = fetch_all_unread(mf, exclude_feed_id=dossier_feed_id)
        print(f"[scan] Unread entries (excluding Dossier feed #{dossier_feed_id}): {len(unread)}", flush=True)

        vecs = compute_and_cache_embeddings(conn, unread)
        remaining, update_jobs, silent_dups = handle_late_arrivals(conn, mf, unread, vecs)
        detected = detect_clusters(remaining, vecs)

        now_ts = time.time()
        debounce_sec = 25 * 60
        eligible: list[dict[str, Any]] = []
        debounced_count = 0

        for c in detected:
            if len(c["feeds"]) < min_feeds:
                continue
            age = now_ts - c["newest_ts"] if c["newest_ts"] else 999999
            if not force and mode == "auto" and len(c["items"]) <= 3 and age < debounce_sec:
                debounced_count += 1
                continue
            eligible.append(c)

        total_cluster_articles = sum(len(c["items"]) for c in detected)
        total_dups_removed = sum(len(c["items"]) - 1 for c in detected)
        print(
            f"[scan] Detected {len(detected)} clusters ({total_cluster_articles} articles -> -{total_dups_removed} duplicates); "
            f"eligible={len(eligible)}, debounced={debounced_count}, late_v2_updates={len(update_jobs)}, silent_dups={len(silent_dups)}",
            flush=True,
        )

        if dry_run:
            preview = []
            for idx, c in enumerate(eligible[: max(limit, 25)], 1):
                tlist = []
                for x in c["items"][:5]:
                    xf, xt = x["feed"], x["title"][:85]
                    tlist.append(f"[{xf}] {xt}")
                preview.append({
                    "idx": idx,
                    "count": len(c["items"]),
                    "feeds": c["feeds"],
                    "chars": c["total_chars"],
                    "titles": tlist,
                })
            conn.close()
            return {
                "ok": True,
                "dry_run": True,
                "unread": len(unread),
                "clusters_total": len(detected),
                "articles_in_clusters": total_cluster_articles,
                "duplicates_removed": total_dups_removed,
                "eligible": len(eligible),
                "debounced": debounced_count,
                "preview": preview,
            }

        jobs: list[dict[str, Any]] = []
        for u in update_jobs:
            jobs.append(u)

        if cluster_indices:
            selected = [eligible[i - 1] for i in cluster_indices if 1 <= i <= len(eligible)]
        else:
            selected = eligible[: max(0, limit - len(jobs))]

        for c in selected:
            cid = make_cluster_id(c["items"])
            jobs.append({
                "cluster_id": cid,
                "version": 1,
                "old_dossier_mf_id": None,
                "items": c["items"],
                "centroid": c["centroid"],
                "feeds": c["feeds"],
            })

        if not jobs:
            conn.close()
            return {"ok": True, "processed": 0, "debounced": debounced_count, "silent_dups": len(silent_dups)}

        for j in jobs:
            ensure_full_text_for_cluster(mf, j)
            j["lang"] = detect_cluster_language(j["items"])
            j["prompt_items"] = select_prompt_sources(j["items"], max_sources=8)
            j["sources_block"] = build_sources_block(j["prompt_items"], lang=j["lang"])

        rich_jobs = [j for j in jobs if len(j["items"]) >= 4 or sum(x["chars"] for x in j["items"]) >= 6000]
        for j in jobs:
            j["factsheet"] = ""
            j["stage1_meta"] = {"skipped": True}
        if rich_jobs:
            print(f"[stage1] Loading Qwen3.5-4B (Vulkan iGPU) for {len(rich_jobs)}/{len(jobs)} rich cluster(s) ...", flush=True)
            with ManagedLlamaServer(
                STAGE1_MODEL,
                GEN_PORT,
                ["-ngl", "99", "-fa", "on", "-ctk", "q8_0", "-ctv", "q8_0", "-c", "8192", "--parallel", "1", "--reasoning", "off"],
                "stage1_qwen35",
            ) as s1:
                for idx, j in enumerate(rich_jobs, 1):
                    cid = j["cluster_id"]
                    lang = j["lang"]
                    if lang == "en":
                        sys1 = STAGE1_SYSTEM_EN
                        u_prompt = "Extract the strictly grounded English fact sheet from these numbered sources:\n\n" + j["sources_block"]
                    else:
                        sys1 = STAGE1_SYSTEM_IT
                        u_prompt = "Estrai la scheda fattuale rigorosa in italiano da queste fonti numerate:\n\n" + j["sources_block"]
                    fs_text, m1 = s1.chat(sys1, u_prompt, max_tokens=600, temp=0.2)
                    j["factsheet"] = fs_text
                    j["stage1_meta"] = m1
                    w1, pp1, tg1 = m1["wall_sec"], m1["pp_tps"], m1["tg_tps"]
                    print(f"  [stage1 {idx}/{len(rich_jobs)}] {cid} ({lang}): {w1}s (pp={pp1} tg={tg1}) out={len(fs_text)}ch", flush=True)
            print("[stage1] Qwen3.5-4B unloaded (0 MB RAM).", flush=True)

        print(f"[stage2] Loading gemma-4-E4B-it for {len(jobs)} cluster(s) ...", flush=True)
        with ManagedLlamaServer(
            STAGE2_MODEL,
            GEN_PORT,
            ["-ngl", "99", "-fa", "on", "-ctk", "q8_0", "-ctv", "q8_0", "-c", "8192", "--parallel", "1", "--reasoning", "off"],
            "stage2_gemma4",
        ) as s2:
            for idx, j in enumerate(jobs, 1):
                cid = j["cluster_id"]
                lang = j["lang"]
                has_fs = bool((j.get("factsheet") or "").strip())
                if lang == "en":
                    sys2 = STAGE2_SYSTEM_EN
                    if has_fs:
                        u_prompt = (
                            "=== (A) NUMBERED ORIGINAL SOURCES ===\n"
                            + j["sources_block"]
                            + "\n\n=== (B) FACT SHEET TO VERIFY ===\n"
                            + j["factsheet"]
                            + "\n\nWrite the magazine dossier in English now, fact-checking every claim against ORIGINAL SOURCES (A) and weaving outlet perspectives directly into the prose."
                        )
                    else:
                        u_prompt = (
                            "=== (A) NUMBERED ORIGINAL SOURCES ===\n"
                            + j["sources_block"]
                            + "\n\nWrite a crisp, strictly grounded magazine dossier in English now, weaving each outlet perspective directly into the prose with inline citations [n]."
                        )
                else:
                    sys2 = STAGE2_SYSTEM_IT
                    if has_fs:
                        u_prompt = (
                            "=== (A) FONTI ORIGINALI NUMERATE ===\n"
                            + j["sources_block"]
                            + "\n\n=== (B) SCHEDA FATTUALE DA VERIFICARE ===\n"
                            + j["factsheet"]
                            + "\n\nScrivi ora il dossier in italiano verificando ogni fatto sulle FONTI ORIGINALI (A) e intrecciando le prospettive delle singole testate direttamente nel testo con citazione [n]."
                        )
                    else:
                        u_prompt = (
                            "=== (A) FONTI ORIGINALI NUMERATE ===\n"
                            + j["sources_block"]
                            + "\n\nScrivi ora un dossier giornalistico rigoroso in italiano basato SOLO sulle fonti (A), intrecciando i punti di vista delle singole testate direttamente nel testo con citazione [n]."
                        )
                md_text, m2 = s2.chat(sys2, u_prompt, max_tokens=1200, temp=0.25)
                j["dossier_md"] = md_text
                j["stage2_meta"] = m2
                w2, pp2, tg2 = m2["wall_sec"], m2["pp_tps"], m2["tg_tps"]
                print(f"  [stage2 {idx}/{len(jobs)}] {cid}: {w2}s (pp={pp2} tg={tg2}) out={len(md_text)}ch", flush=True)
        print("[stage2] gemma-4-E4B-it unloaded (0 MB RAM).", flush=True)

        published = []
        now = ds.iso_now()
        for j in jobs:
            cid = j["cluster_id"]
            ver = int(j["version"])
            guid = f"urn:proxmox-kindle:dossier:{cid}:v{ver}"
            p_ids = {x["id"] for x in j["prompt_items"]}
            ordered_all = list(j["prompt_items"]) + [x for x in j["items"] if x["id"] not in p_ids]
            src_meta = [
                {
                    "id": int(x["id"]),
                    "feed_title": x["feed"],
                    "title": x["title"],
                    "url": x["url"],
                    "published_at": x["published_at"],
                }
                for x in ordered_all
            ]
            media_items = ds.extract_cluster_media(ordered_all, max_media=5)
            title, subtitle, body_html = ds.markdown_to_dossier_html(
                j["dossier_md"], src_meta, version=ver, pipeline_label="Qwen3.5-4B -> Gemma-4-E4B", lang=j["lang"], media=media_items
            )
            last_art_iso = max((x["published_at"] for x in ordered_all if x["published_at"]), default=now)
            src_ids = [int(x["id"]) for x in ordered_all]
            conn.execute(
                """
                INSERT INTO clusters(
                    cluster_id, status, version, dossier_guid, title, subtitle, summary_md, summary_html,
                    factsheet_json, source_ids_json, source_meta_json, centroid,
                    first_seen_at, last_article_at, synthesized_at, published_at, updated_at
                ) VALUES (?, 'ready', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cluster_id) DO UPDATE SET
                    status='ready', version=excluded.version, dossier_guid=excluded.dossier_guid,
                    title=excluded.title, subtitle=excluded.subtitle,
                    summary_md=excluded.summary_md, summary_html=excluded.summary_html,
                    factsheet_json=excluded.factsheet_json,
                    source_ids_json=excluded.source_ids_json, source_meta_json=excluded.source_meta_json,
                    centroid=excluded.centroid, last_article_at=excluded.last_article_at,
                    synthesized_at=excluded.synthesized_at, updated_at=excluded.updated_at
                """,
                (
                    cid,
                    ver,
                    guid,
                    title,
                    subtitle,
                    j["dossier_md"],
                    body_html,
                    j["factsheet"],
                    json.dumps(src_ids),
                    json.dumps(src_meta, ensure_ascii=False),
                    j["centroid"].tobytes() if j.get("centroid") is not None else None,
                    now,
                    last_art_iso,
                    now,
                    now,
                    now,
                ),
            )
            conn.commit()
            pub_res = publish_and_mark_read(
                conn,
                mf,
                dossier_feed_id,
                cid,
                guid,
                title,
                ordered_all,
                old_dossier_mf_id=j.get("old_dossier_mf_id"),
            )
            pub_res["title"] = title
            pub_res["version"] = ver
            pub_res["stage1"] = j["stage1_meta"]
            pub_res["stage2"] = j["stage2_meta"]
            published.append(pub_res)
            mid, mcnt = pub_res["miniflux_entry_id"], pub_res["marked_read_count"]
            print(f"[publish] OK {cid} (v{ver}) -> Miniflux entry #{mid} (marked {mcnt} sources read): {title}", flush=True)

        conn.close()
        return {
            "ok": True,
            "processed": len(published),
            "published": published,
            "debounced": debounced_count,
            "silent_dups": len(silent_dups),
        }
    finally:
        fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)
        lock_fp.close()




def resynth_clusters(cluster_ids: list[str]) -> dict[str, Any]:
    """Re-synthesize existing published clusters as v(N+1) with current prompts/language rules."""
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    lock_fp = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return {"ok": False, "error": "already_running"}

    try:
        conn = ds.init_db()
        _, mf = mf_client()
        dossier_feed_id = ensure_dossier_feed(mf)
        jobs = []
        for cid in cluster_ids:
            row = conn.execute("SELECT * FROM clusters WHERE cluster_id=?", (cid,)).fetchone()
            if not row:
                print(f"[resynth] SKIP unknown cluster_id {cid}", flush=True)
                continue
            sids = json.loads(row["source_ids_json"] or "[]")
            c_items = []
            for sid in sids:
                try:
                    ce = mf._req("GET", f"/v1/entries/{sid}")
                except Exception:
                    continue
                ctitle = html.unescape(ce.get("title") or "").strip()
                cplain = strip_html(ce.get("content") or "")
                c_items.append({
                    "entry": ce,
                    "id": int(ce["id"]),
                    "feed": html.unescape(((ce.get("feed") or {}).get("title") or "RSS")).strip(),
                    "title": ctitle,
                    "plain": cplain,
                    "chars": len(cplain),
                    "url": (ce.get("url") or "").strip(),
                    "published_at": ce.get("published_at") or "",
                    "ts": parse_iso_ts(ce.get("published_at") or ""),
                })
            if not c_items:
                continue
            c_items.sort(key=lambda x: (x["ts"], x["chars"]), reverse=True)
            vnum = int(row["version"] or 1) + 1
            j = {
                "cluster_id": cid,
                "version": vnum,
                "old_dossier_mf_id": row["miniflux_entry_id"],
                "items": c_items,
                "centroid": bytes_to_vec(row["centroid"]) if row["centroid"] else None,
                "feeds": sorted({x["feed"] for x in c_items}),
            }
            ensure_full_text_for_cluster(mf, j)
            lcode = detect_cluster_language(j["items"])
            j["lang"] = lcode
            j["prompt_items"] = select_prompt_sources(j["items"], max_sources=8)
            j["sources_block"] = build_sources_block(j["prompt_items"], lang=lcode)
            print(f"[resynth] Queued {cid} v{vnum} lang={lcode} ({len(c_items)} sources)", flush=True)
            jobs.append(j)

        if not jobs:
            conn.close()
            return {"ok": True, "processed": 0}

        with ManagedLlamaServer(STAGE1_MODEL, GEN_PORT, ["-ngl", "99", "-fa", "on", "-ctk", "q8_0", "-ctv", "q8_0", "-c", "8192", "--parallel", "1", "--reasoning", "off"], "stage1_qwen35") as s1:
            for idx, j in enumerate(jobs, 1):
                lang = j["lang"]
                sys1 = STAGE1_SYSTEM_EN if lang == "en" else STAGE1_SYSTEM_IT
                up1 = (
                    "Extract the strictly grounded English fact sheet from these numbered sources:\n\n"
                    if lang == "en"
                    else "Estrai la scheda fattuale rigorosa in italiano da queste fonti numerate:\n\n"
                ) + j["sources_block"]
                fs_text, m1 = s1.chat(sys1, up1, max_tokens=600, temp=0.2)
                j["factsheet"] = fs_text
                j["stage1_meta"] = m1
                cid, w1, tg1 = j["cluster_id"], m1["wall_sec"], m1["tg_tps"]
                print(f"  [stage1 {idx}/{len(jobs)}] {cid} ({lang}): {w1}s tg={tg1} out={len(fs_text)}ch", flush=True)

        with ManagedLlamaServer(STAGE2_MODEL, GEN_PORT, ["-ngl", "99", "-fa", "on", "-ctk", "q8_0", "-ctv", "q8_0", "-c", "8192", "--parallel", "1", "--reasoning", "off"], "stage2_gemma4") as s2:
            for idx, j in enumerate(jobs, 1):
                lang = j["lang"]
                sys2 = STAGE2_SYSTEM_EN if lang == "en" else STAGE2_SYSTEM_IT
                if lang == "en":
                    up2 = (
                        "=== (A) NUMBERED ORIGINAL SOURCES ===\n" + j["sources_block"]
                        + "\n\n=== (B) FACT SHEET TO VERIFY ===\n" + j["factsheet"]
                        + "\n\nWrite the magazine dossier in English now, fact-checking every claim against ORIGINAL SOURCES (A) and weaving outlet perspectives directly into the prose."
                    )
                else:
                    up2 = (
                        "=== (A) FONTI ORIGINALI NUMERATE ===\n" + j["sources_block"]
                        + "\n\n=== (B) SCHEDA FATTUALE DA VERIFICARE ===\n" + j["factsheet"]
                        + "\n\nScrivi ora il dossier in italiano verificando ogni fatto sulle FONTI ORIGINALI (A) e intrecciando le prospettive delle singole testate direttamente nel testo con citazione [n]."
                    )
                md_text, m2 = s2.chat(sys2, up2, max_tokens=1200, temp=0.25)
                j["dossier_md"] = md_text
                j["stage2_meta"] = m2
                cid, w2, tg2 = j["cluster_id"], m2["wall_sec"], m2["tg_tps"]
                print(f"  [stage2 {idx}/{len(jobs)}] {cid} ({lang}): {w2}s tg={tg2} out={len(md_text)}ch", flush=True)

        published = []
        now = ds.iso_now()
        for j in jobs:
            cid = j["cluster_id"]
            ver = int(j["version"])
            lcode = j["lang"]
            guid = f"urn:proxmox-kindle:dossier:{cid}:v{ver}"
            p_ids = {x["id"] for x in j["prompt_items"]}
            ordered_all = list(j["prompt_items"]) + [x for x in j["items"] if x["id"] not in p_ids]
            src_meta = [
                {"id": int(x["id"]), "feed_title": x["feed"], "title": x["title"], "url": x["url"], "published_at": x["published_at"]}
                for x in ordered_all
            ]
            media_items = ds.extract_cluster_media(ordered_all, max_media=5)
            title, subtitle, body_html = ds.markdown_to_dossier_html(
                j["dossier_md"], src_meta, version=ver, pipeline_label="Qwen3.5-4B -> Gemma-4-E4B", lang=lcode, media=media_items
            )
            conn.execute(
                """
                UPDATE clusters SET
                    status=?, version=?, dossier_guid=?, title=?, subtitle=?,
                    summary_md=?, summary_html=?, factsheet_json=?, source_meta_json=?,
                    synthesized_at=?, updated_at=?
                WHERE cluster_id=?
                """,
                ("ready", ver, guid, title, subtitle, j["dossier_md"], body_html, j["factsheet"], json.dumps(src_meta, ensure_ascii=False), now, now, cid),
            )
            conn.commit()
            pub_res = publish_and_mark_read(
                conn, mf, dossier_feed_id, cid, guid, title, ordered_all, old_dossier_mf_id=j["old_dossier_mf_id"]
            )
            pub_res["title"] = title
            pub_res["lang"] = lcode
            pub_res["version"] = ver
            published.append(pub_res)
            mid = pub_res["miniflux_entry_id"]
            print(f"[resynth publish] OK {cid} v{ver} ({lcode}) -> Miniflux #{mid}: {title}", flush=True)
        conn.close()
        return {"ok": True, "processed": len(published), "published": published}
    finally:
        fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)
        lock_fp.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="Option A RSS Dossier clustering + 2-stage LLM pipeline")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_scan = sub.add_parser("scan", help="Dry-run cluster detection across all unread Miniflux entries")
    p_scan.add_argument("--limit", type=int, default=25)
    p_scan.add_argument("--min-feeds", type=int, default=1)

    p_run = sub.add_parser("run", help="Synthesize and publish Option A dossiers")
    p_run.add_argument("--limit", type=int, default=5)
    p_run.add_argument("--mode", choices=["auto", "batch"], default="auto")
    p_run.add_argument("--force", action="store_true", help="Ignore 25-min debounce window")
    p_run.add_argument("--min-feeds", type=int, default=1)
    p_run.add_argument("--indices", type=str, default="", help="Comma-separated 1-based cluster indices from scan")

    p_undo = sub.add_parser("undo", help="Restore a cluster back to individual unread articles")
    p_undo.add_argument("cluster_id")

    p_res = sub.add_parser("resynth", help="Re-synthesize existing clusters as v(N+1)")
    p_res.add_argument("cluster_ids", nargs="+")

    args = ap.parse_args()
    if args.cmd == "scan":
        res = run_pipeline(limit=args.limit, force=True, dry_run=True, min_feeds=args.min_feeds)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "run":
        idxs = [int(x) for x in args.indices.split(",") if x.strip().isdigit()] if args.indices else None
        res = run_pipeline(
            limit=args.limit,
            mode=args.mode,
            force=args.force,
            dry_run=False,
            min_feeds=args.min_feeds,
            cluster_indices=idxs,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if (res.get("ok") or res.get("error") == "already_running") else 1
    if args.cmd == "undo":
        res = undo_cluster(args.cluster_id)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    if args.cmd == "resynth":
        res = resynth_clusters(args.cluster_ids)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
