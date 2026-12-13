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
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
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
    "happened", "weeks", "week", "month", "months", "people", "could", "would", "should",
    "their", "there", "which", "being", "first", "second", "third", "between", "other",
    "still", "using", "while", "before", "under", "against", "during", "without", "because",
    "through", "around", "every", "again", "going", "makes", "shows", "takes", "gives",
    "becomes", "found", "known", "might", "never", "since", "until", "those", "these",
    "three", "four", "five",
    "per", "con", "che", "come", "dopo", "cosa", "perché", "perche", "sono", "della",
    "delle", "degli", "nella", "nelle", "stato", "stati", "tutto", "tutti", "anche",
    "prima", "senza", "contro", "verso", "quando", "quello", "questa", "questo", "molto",
    "sempre", "ancora", "nuovo", "nuova", "nuovi", "nuove", "giorno", "giorni",
    "settimana", "settimane", "storia", "storie", "altre", "altro", "altri",
    "intelligenza", "artificiale",
    "bbc", "guardian", "post", "npr", "reuters", "associated", "press", "linkiesta",
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
    "january", "february", "march", "april", "june", "july", "august", "september",
    "october", "november", "december", "dicembre", "novembre", "gennaio",
}

CROSS_LINGUAL_SYNONYMS = {
    "ucraina": "ukraine", "ucraino": "ukraine", "ucraini": "ukraine", "ucraine": "ukraine",
    "cina": "china", "cinese": "china", "cinesi": "china",
    "israele": "israel", "israeliano": "israel", "israeliani": "israel", "israeliana": "israel",
    "germania": "germany", "tedesco": "germany", "tedesca": "germany", "tedeschi": "germany",
    "francia": "france", "francese": "france", "francesi": "france",
    "spagna": "spain", "spagnolo": "spain", "spagnola": "spain",
    "giappone": "japan", "giapponese": "japan", "giapponesi": "japan",
    "corea": "korea", "coreano": "korea", "coreani": "korea",
    "siria": "syria", "siriano": "syria", "siriani": "syria",
    "gange": "ganges", "avana": "havana", "elefante": "elephant", "elefanti": "elephant",
    "sassonia": "saxony", "belgrado": "belgrade", "londra": "london", "parigi": "paris",
    "mosca": "moscow", "pechino": "beijing", "gerusalemme": "jerusalem",
    "turchia": "turkey", "egitto": "egypt", "brasile": "brazil", "messico": "mexico",
    "svizzera": "switzerland", "belgio": "belgium", "olanda": "netherlands",
    "svezia": "sweden", "polonia": "poland", "ungheria": "hungary", "grecia": "greece",
    "sciopero": "strike", "terremoto": "earthquake", "esplosione": "explosion",
    "vaccini": "vaccines", "vaccino": "vaccine", "dazi": "tariffs",
    "satelliti": "satellites", "satellite": "satellite", "grattacielo": "skyscraper",
    "spada": "sword", "tigre": "tiger", "carcere": "prison", "scuola": "school",
}

NOISE_TITLE_RE = re.compile(
    r"\b(peanuts|vignetta|striscia|xkcd|oroscopo|horoscope|cruciverba|wordle|"
    r"le prime pagine di oggi|evening post|le canzoni|un regalo (?:di natale )?al giorno|"
    r"morning news brief|celebripost|is hiring)\b"
    r"|^\s*ep\.?\s*\d+\b"
    r"|^\s*(?:the download|first thing|friday briefing|afternoon update|morning mail)\s*:"
    r"|\.\s+and,\s+"
    r"|\b(?:lunedì|martedì|mercoledì|giovedì|venerdì|sabato|domenica)\s+\d{1,2}\s+"
    r"(?:gennaio|febbraio|marzo|aprile|maggio|giugno|luglio|agosto|settembre|ottobre|novembre|dicembre)\b",
    re.I,
)

_IGNORE_OUTBOUND_DOMAINS = (
    "news.ycombinator.com", "twitter.com", "x.com", "youtube.com", "youtu.be",
    "wikipedia.org", "creativecommons.org", "apple.com", "play.google.com",
    "instagram.com", "facebook.com", "linkedin.com", "reddit.com", "t.co",
    "bit.ly", "amzn.to", "amazon.com", "bookshop.org", "goodreads.com",
    "spotify.com", "podcasts.apple.com", "normattiva.it", "gazzettaufficiale.it",
)
_OUTBOUND_ASSET_RE = re.compile(r"\.(?:jpe?g|png|gif|webp|svg|css|js|mp3|mp4|ico|woff2?)$", re.I)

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
    for tok in re.findall(r"\b[a-zà-ý]{4,}\b", title.lower()):
        if tok not in STOP_ENTITIES and (len(tok) >= 5 or tok in CROSS_LINGUAL_SYNONYMS):
            ents.add(tok)
    for tok in list(ents):
        mapped = CROSS_LINGUAL_SYNONYMS.get(tok)
        if mapped:
            ents.add(mapped)
    return ents


def extract_outbound_urls(raw_html: str, own_canonical_url: str = "") -> set[str]:
    """Extract normalized specific external primary-source URLs referenced inside an article body."""
    if not raw_html:
        return set()
    own_host = ""
    if own_canonical_url:
        parts = own_canonical_url.split("/")
        own_host = parts[2] if len(parts) > 2 else ""
    out: set[str] = set()
    for href in re.findall(r'href=["\'](https?://[^"\']+)["\']', raw_html, re.I):
        cu = ds.canonical_url(html.unescape(href))
        if not cu or cu == own_canonical_url:
            continue
        parts = cu.split("/")
        host = parts[2] if len(parts) > 2 else ""
        path = "/".join(parts[3:]) if len(parts) > 3 else ""
        if not host or not path or len(path) < 12:
            continue
        if host == own_host or any(host == d or host.endswith("." + d) for d in _IGNORE_OUTBOUND_DOMAINS):
            continue
        if _OUTBOUND_ASSET_RE.search(path.split("?", 1)[0]):
            continue
        out.add(cu)
    return out


def prune_old_embeddings(conn, keep_days: int = 45) -> int:
    """Remove stale unreferenced entry_embeddings older than keep_days to keep SQLite compact."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=keep_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    cur = conn.execute(
        """
        DELETE FROM entry_embeddings
        WHERE updated_at < ?
          AND entry_id NOT IN (SELECT entry_id FROM cluster_sources WHERE restored_at IS NULL)
        """,
        (cutoff,),
    )
    conn.commit()
    return int(cur.rowcount or 0)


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


AGGREGATOR_FEEDS = {"hacker news", "lobsters", "reddit"}


def _entry_dedup_rank(obj: dict[str, Any]) -> tuple[int, int, int, float, int]:
    """Rank competing copies of the same canonical URL: starred > direct publisher > real body > newest > highest ID."""
    raw_entry = obj.get("entry") if isinstance(obj.get("entry"), dict) else obj
    is_starred = 1 if bool(raw_entry.get("starred")) else 0
    feed_val = obj.get("feed")
    if isinstance(feed_val, dict):
        feed_title = str(feed_val.get("title") or "")
    elif isinstance(feed_val, str) and feed_val:
        feed_title = feed_val
    else:
        raw_feed = raw_entry.get("feed")
        feed_title = str(
            obj.get("feed_title")
            or (raw_feed.get("title") if isinstance(raw_feed, dict) else "")
            or ""
        )
    feed_title = feed_title.strip().lower()
    is_direct = 0 if feed_title in AGGREGATOR_FEEDS else 1
    if "chars" in obj:
        chars = int(obj.get("chars") or 0)
    else:
        plain = strip_html(raw_entry.get("content") or "")
        chars = 0 if plain.lower() in ("comments", "commenti") else len(plain)
    has_body = 1 if chars >= 80 else 0
    ts = float(obj["ts"]) if "ts" in obj else parse_iso_ts(obj.get("published_at") or raw_entry.get("published_at") or "")
    eid = int(obj.get("id") or obj.get("entry_id") or raw_entry.get("id") or 0)
    return (is_starred, is_direct, has_body, ts, eid)


def dedup_unread_entries(entries: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[int]]:
    """
    Collapse exact same-canonical-URL unread entries (e.g. BBC RSS #0/#1 GUID revisions
    or Hacker News links to subscribed publishers) to one best canonical copy.
    Returns (kept_entries, non_starred_duplicate_ids_to_mark_read).
    """
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for e in entries:
        cu = ds.canonical_url(e.get("url") or "")
        if cu:
            grouped[cu].append(e)

    winner_id_by_cu: dict[str, int] = {}
    dup_ids_to_mark_read: list[int] = []
    for cu, group in grouped.items():
        if len(group) == 1:
            winner_id_by_cu[cu] = int(group[0]["id"])
            continue
        winner = max(group, key=_entry_dedup_rank)
        wid = int(winner["id"])
        winner_id_by_cu[cu] = wid
        for e in group:
            eid = int(e["id"])
            if eid != wid and not e.get("starred"):
                dup_ids_to_mark_read.append(eid)

    kept: list[dict[str, Any]] = []
    seen_cu: set[str] = set()
    for e in entries:
        cu = ds.canonical_url(e.get("url") or "")
        if not cu:
            kept.append(e)
            continue
        if cu not in seen_cu and int(e["id"]) == winner_id_by_cu[cu]:
            kept.append(e)
            seen_cu.add(cu)

    return kept, sorted(set(dup_ids_to_mark_read))


def dedup_items_by_url(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep only the single highest-ranked cluster item per non-empty canonical URL."""
    best_by_cu: dict[str, dict[str, Any]] = {}
    for it in items:
        cu = ds.canonical_url(it.get("url") or "")
        if not cu:
            continue
        prev = best_by_cu.get(cu)
        if prev is None or _entry_dedup_rank(it) > _entry_dedup_rank(prev):
            best_by_cu[cu] = it

    out: list[dict[str, Any]] = []
    seen_cu: set[str] = set()
    for it in items:
        cu = ds.canonical_url(it.get("url") or "")
        if not cu:
            out.append(it)
            continue
        if cu not in seen_cu and it is best_by_cu[cu]:
            out.append(it)
            seen_cu.add(cu)
    return out


def select_canonical_restore_ids(src_rows: list[Any]) -> list[int]:
    """Select at most one best entry_id per canonical URL when restoring an undone cluster."""
    by_cu: dict[str, list[dict[str, Any]]] = defaultdict(list)
    no_url_ids: list[int] = []
    for r in src_rows:
        row = dict(r)
        cu = ds.canonical_url(row.get("url") or "")
        if not cu:
            no_url_ids.append(int(row["entry_id"]))
        else:
            by_cu[cu].append(row)
    restored = list(no_url_ids)
    for group in by_cu.values():
        best = max(group, key=_entry_dedup_rank)
        restored.append(int(best["entry_id"]))
    return sorted(set(restored))


def _build_gray_zone_prompt(ai: dict[str, Any], aj: dict[str, Any]) -> str:
    da = (ai.get("published_at") or "")[:10]
    db = (aj.get("published_at") or "")[:10]
    sa = (ai.get("plain") or "")[:220]
    sb = (aj.get("plain") or "")[:220]
    return (
        "Do these two news articles cover the EXACT SAME specific news event, announcement, "
        "or research study (not merely the same broad topic)? Answer strictly YES or NO.\n\n"
        f"[A] ({ai['feed']}, {da}) {ai['title']}\n{sa}\n\n"
        f"[B] ({aj['feed']}, {db}) {aj['title']}\n{sb}"
    )


def detect_clusters(
    entries: list[dict[str, Any]],
    vecs: dict[int, array.array],
    max_days: float = 21.0,
    gray_zone_judge: Any = None,
    use_llm_gray_zone: bool = False,
) -> list[dict[str, Any]]:
    """Precision cross-lingual IT<->EN clustering with citation graph, rare-entity & gray-zone guards."""
    deduped_entries, _ = dedup_unread_entries(entries)
    items = []
    for e in deduped_entries:
        eid = int(e["id"])
        if eid not in vecs:
            continue
        title = html.unescape(e.get("title") or "").strip()
        if NOISE_TITLE_RE.search(title):
            continue
        raw_content = e.get("content") or ""
        plain = strip_html(raw_content)
        if plain.lower() in ("comments", "commenti"):
            plain = ""
        ts = parse_iso_ts(e.get("published_at") or "")
        url = (e.get("url") or "").strip()
        cu = ds.canonical_url(url)
        feed = html.unescape(((e.get("feed") or {}).get("title") or "RSS")).strip()
        item_lang = "it" if is_italian_article({"feed": feed, "url": url, "title": title, "plain": plain}) else "en"
        items.append({
            "entry": e,
            "id": eid,
            "feed": feed,
            "title": title,
            "plain": plain,
            "chars": len(plain),
            "url": url,
            "canonical_url": cu,
            "out_urls": extract_outbound_urls(raw_content, cu),
            "published_at": e.get("published_at") or "",
            "ts": ts,
            "vec": vecs[eid],
            "ents": extract_entities(title, plain),
            "ttoks": title_tokens(title),
            "lang": item_lang,
        })

    items.sort(key=lambda x: x["ts"], reverse=True)
    ent_df: Counter[str] = Counter()
    url_df: Counter[str] = Counter()
    for it in items:
        for ent in it["ents"]:
            ent_df[ent] += 1
        for ou in it["out_urls"]:
            url_df[ou] += 1

    max_gap_sec = max_days * 86400.0
    n = len(items)
    edges: list[tuple[float, int, int, bool]] = []
    gray_candidates: list[tuple[float, int, int]] = []

    for i in range(n):
        ai = items[i]
        vi = ai["vec"]
        tsi = ai["ts"]
        for j in range(i + 1, n):
            aj = items[j]
            if ai["canonical_url"] and ai["canonical_url"] == aj["canonical_url"]:
                continue
            if tsi and aj["ts"] and (tsi - aj["ts"]) > max_gap_sec:
                break
            sim = dot_vec(vi, aj["vec"])
            if sim < 0.48:
                continue
            gap_days = abs(tsi - aj["ts"]) / 86400.0 if (tsi and aj["ts"]) else 0.0
            diff_feed = (ai["feed"] != aj["feed"])

            # Shared primary source / direct citation graph match
            has_shared_ref = False
            if diff_feed and gap_days <= 14.0:
                if ai["canonical_url"] and ai["canonical_url"] in aj["out_urls"]:
                    has_shared_ref = True
                elif aj["canonical_url"] and aj["canonical_url"] in ai["out_urls"]:
                    has_shared_ref = True
                else:
                    common_out = ai["out_urls"] & aj["out_urls"]
                    if any(url_df[u] <= 4 for u in common_out):
                        has_shared_ref = True
            if has_shared_ref:
                edges.append((max(sim, 0.72), i, j, True))
                continue

            if sim < 0.54:
                continue
            shared_ents = ai["ents"] & aj["ents"]
            rare_sh = {ent for ent in shared_ents if ent_df[ent] <= 8 and len(ent) >= 4}
            t_union = ai["ttoks"] | aj["ttoks"]
            t_jacc = (len(ai["ttoks"] & aj["ttoks"]) / len(t_union)) if t_union else 0.0
            same_hn = (ai["feed"].lower() == "hacker news" and aj["feed"].lower() == "hacker news")
            is_xl = (ai["lang"] != aj["lang"])
            if same_hn:
                is_match = (
                    (sim >= 0.78)
                    or (sim >= 0.71 and len(shared_ents) >= 1)
                    or (sim >= 0.69 and len(rare_sh) >= 1 and gap_days <= 3.0)
                    or (sim >= 0.66 and len(rare_sh) >= 2 and gap_days <= 3.0)
                )
            elif is_xl:
                is_match = (
                    (sim >= 0.74)
                    or (sim >= 0.65 and gap_days <= 7.0)
                    or (sim >= 0.64 and gap_days <= 2.0)
                    or (sim >= 0.595 and len(rare_sh) >= 1 and gap_days <= 7.0)
                )
            else:
                is_match = (
                    (sim >= 0.74)
                    or (sim >= 0.65 and len(shared_ents) >= 1)
                    or (t_jacc >= 0.65 and sim >= 0.63)
                    or (sim >= 0.595 and len(rare_sh) >= 2 and diff_feed and gap_days <= 7.0)
                    or (sim >= 0.62 and len(rare_sh) >= 2 and not diff_feed and gap_days <= 5.0)
                )
            if is_match:
                edges.append((sim, i, j, False))
            elif diff_feed and 0.54 <= sim < 0.60 and len(rare_sh) >= 2 and gap_days <= 7.0:
                gray_candidates.append((sim, i, j))

    # Optional Gray-Zone LLM Judge for borderline high-signal multi-outlet pairs (0.54 <= sim < 0.60)
    if gray_candidates and (gray_zone_judge is not None or use_llm_gray_zone):
        gray_candidates.sort(key=lambda x: x[0], reverse=True)
        top_gray = gray_candidates[:25]
        if gray_zone_judge is not None:
            for sim, i, j in top_gray:
                ans = (gray_zone_judge(_build_gray_zone_prompt(items[i], items[j])) or "").strip().upper()
                if ans.startswith("YES"):
                    edges.append((max(sim, 0.66), i, j, True))
        else:
            print(f"[gray-zone] Judging {len(top_gray)} borderline multi-outlet pair(s) via Qwen3.5-4B ...", flush=True)
            accepted = 0
            try:
                with ManagedLlamaServer(
                    STAGE1_MODEL,
                    GEN_PORT,
                    ["-ngl", "99", "-fa", "on", "-ctk", "q8_0", "-ctv", "q8_0", "-c", "2048", "--parallel", "1", "--reasoning", "off"],
                    "gray_zone_judge",
                ) as j_srv:
                    sys_j = "You are a strict news deduplication classifier. Reply with a single word: YES or NO."
                    for sim, i, j in top_gray:
                        ans, _ = j_srv.chat(sys_j, _build_gray_zone_prompt(items[i], items[j]), max_tokens=6, temp=0.0)
                        if ans.strip().upper().startswith("YES"):
                            edges.append((max(sim, 0.66), i, j, True))
                            accepted += 1
                print(f"[gray-zone] Accepted {accepted}/{len(top_gray)} borderline pair(s) (server unloaded).", flush=True)
            except Exception as exc:
                print(f"[gray-zone] Judge skipped due to error: {exc}", flush=True)

    edges.sort(key=lambda x: x[0], reverse=True)
    cluster_of = [-1] * n
    clusters_idx: list[list[int]] = []
    centroids: list[array.array] = []

    for sim, i, j, verified in edges:
        ci, cj = cluster_of[i], cluster_of[j]
        if ci == -1 and cj == -1:
            cid = len(clusters_idx)
            clusters_idx.append([i, j])
            centroids.append(mean_vec([items[i]["vec"], items[j]["vec"]]))
            cluster_of[i] = cid
            cluster_of[j] = cid
        elif ci != -1 and cj == -1:
            c_ents = set().union(*(items[k]["ents"] for k in clusters_idx[ci]))
            rsh = {ent for ent in (items[j]["ents"] & c_ents) if ent_df[ent] <= 8 and len(ent) >= 4}
            thr = 0.48 if verified else (0.59 if rsh else 0.64)
            if len(clusters_idx[ci]) < 15 and dot_vec(items[j]["vec"], centroids[ci]) >= thr:
                clusters_idx[ci].append(j)
                centroids[ci] = mean_vec([items[k]["vec"] for k in clusters_idx[ci]])
                cluster_of[j] = ci
        elif ci == -1 and cj != -1:
            c_ents = set().union(*(items[k]["ents"] for k in clusters_idx[cj]))
            rsh = {ent for ent in (items[i]["ents"] & c_ents) if ent_df[ent] <= 8 and len(ent) >= 4}
            thr = 0.48 if verified else (0.59 if rsh else 0.64)
            if len(clusters_idx[cj]) < 15 and dot_vec(items[i]["vec"], centroids[cj]) >= thr:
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
                    floor = 0.60 if len(shared_c) >= 2 else 0.65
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
        m_items = dedup_items_by_url([items[k] for k in members])
        if len(m_items) < 2:
            continue
        tot_ch = sum(x["chars"] for x in m_items)
        fset = {x["feed"] for x in m_items}
        if tot_ch < 150 and len(fset) == 1 and not all(x["url"] for x in m_items):
            continue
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
            "total_chars": tot_ch,
        })

    out.sort(key=lambda c: (c["score"], c["newest_ts"]), reverse=True)
    return out


def select_prompt_sources(items: list[dict[str, Any]], max_sources: int = 8) -> list[dict[str, Any]]:
    items = dedup_items_by_url(items)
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


def _has_highres_img(raw_html: str) -> bool:
    if not raw_html:
        return False
    for m in re.finditer(r"<img\b[^>]*\bsrc=['\"](https?://[^'\"]+)['\"]", raw_html, re.I):
        u = m.group(1).lower()
        if ds._BAD_IMG_RE.search(u):
            continue
        if re.search(r"(/240/|/144/|[?&](?:w|width)=(?:140|150|180|200|240)\b)", u):
            continue
        return True
    return False


def ensure_full_text_for_cluster(mf: krs.MinifluxClient, cluster: dict[str, Any]) -> None:
    img_only_fetches = 0
    for it in cluster["items"]:
        if not it.get("url"):
            continue
        raw_html = it.get("raw_html") or (it.get("entry") or {}).get("content") or ""
        needs_text = it["chars"] < 700
        needs_img = (not needs_text) and (img_only_fetches < 4) and (not _has_highres_img(raw_html))
        if needs_text or needs_img:
            if needs_img:
                img_only_fetches += 1
            try:
                rich_html, extra_hero = krs.enrich_entry_content(mf, it["entry"], fetch_full=True)
                if extra_hero:
                    it["extra_hero"] = extra_hero
                plain = strip_html(rich_html)
                if len(plain) > it["chars"] + 150:
                    it["plain"] = plain
                    it["chars"] = len(plain)
                    it["raw_html"] = rich_html
                elif rich_html and not _has_highres_img(raw_html) and _has_highres_img(rich_html):
                    it["raw_html"] = rich_html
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
        res = mf._req("GET", f"/v1/feeds/{dossier_feed_id}/entries?limit=60&order=id&direction=desc")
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
    src_rows = conn.execute(
        "SELECT entry_id, feed_title, url, published_at FROM cluster_sources WHERE cluster_id=?",
        (cluster_id,),
    ).fetchall()
    src_ids = select_canonical_restore_ids(src_rows)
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
    return {
        "ok": True,
        "cluster_id": cluster_id,
        "restored_unread": len(src_ids),
        "restored_entry_ids": src_ids,
        "skipped_duplicate_sources": max(0, len(src_rows) - len(src_ids)),
        "marked_dossier_read": mf_eid,
    }


def today_digest_entry_ids() -> set[int]:
    try:
        today_iso = datetime.now().strftime("%Y-%m-%d")
        dm = Path(f"/srv/kindle/digests/Rassegna - {today_iso}.json")
        if dm.is_file():
            dids = json.loads(dm.read_text(encoding="utf-8")).get("entry_ids") or []
            return {int(x) for x in dids}
    except Exception:
        pass
    return set()


def _cluster_row_entities(row: Any) -> set[str]:
    title = row["title"] or ""
    try:
        smeta = json.loads(row["source_meta_json"] or "[]")
    except Exception:
        smeta = []
    src_titles = " ".join((m.get("title") or "") for m in smeta)
    return extract_entities(title, src_titles) | extract_entities(src_titles, "")


def handle_late_arrivals(
    conn,
    mf: krs.MinifluxClient,
    entries: list[dict[str, Any]],
    vecs: dict[int, array.array],
    max_days: float = 21.0,
    dry_run: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[int]]:
    pub_rows = conn.execute(
        "SELECT * FROM clusters WHERE status='published' AND centroid IS NOT NULL ORDER BY updated_at DESC LIMIT 200"
    ).fetchall()
    if not pub_rows:
        return entries, [], []

    now_ts = time.time()
    active_pub = []
    for r in pub_rows:
        lts = parse_iso_ts(r["last_article_at"] or r["updated_at"])
        if now_ts - lts <= max_days * 86400.0:
            try:
                smeta_r = json.loads(r["source_meta_json"] or "[]")
            except Exception:
                smeta_r = []
            c_urls = {ds.canonical_url(m.get("url") or "") for m in smeta_r if ds.canonical_url(m.get("url") or "")}
            active_pub.append((r, bytes_to_vec(r["centroid"]), _cluster_row_entities(r), lts, c_urls))
    if not active_pub:
        return entries, [], []

    matched_by_cid: dict[str, list[dict[str, Any]]] = defaultdict(list)
    remaining: list[dict[str, Any]] = []
    already_src = {int(r[0]) for r in conn.execute("SELECT entry_id FROM cluster_sources WHERE restored_at IS NULL")}
    already_src_urls: dict[str, str] = {}
    for sr in conn.execute(
        """
        SELECT cs.url, cs.cluster_id
        FROM cluster_sources cs
        JOIN clusters c ON c.cluster_id = cs.cluster_id
        WHERE cs.restored_at IS NULL AND c.status = 'published'
        """
    ):
        cu = ds.canonical_url(sr["url"] or "")
        if cu:
            already_src_urls[cu] = sr["cluster_id"]

    # Document frequency of entities across unread entries to distinguish rare story entities
    ent_df: Counter[str] = Counter()
    entry_ents: dict[int, set[str]] = {}
    for e in entries:
        eid = int(e["id"])
        et = html.unescape(e.get("title") or "").strip()
        epl = strip_html(e.get("content") or "")
        if epl.lower() in ("comments", "commenti"):
            epl = ""
        ents = extract_entities(et, epl)
        entry_ents[eid] = ents
        for ent in ents:
            ent_df[ent] += 1

    silent_dups: list[int] = []
    for e in entries:
        eid = int(e["id"])
        cu = ds.canonical_url(e.get("url") or "")
        if eid not in already_src and cu and cu in already_src_urls and not e.get("starred"):
            dup_cid = already_src_urls[cu]
            silent_dups.append(eid)
            if not dry_run:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO cluster_sources(entry_id, cluster_id, feed_title, title, url, published_at, marked_read_at, restored_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
                    """,
                    (
                        eid,
                        dup_cid,
                        html.unescape(((e.get("feed") or {}).get("title") or "RSS")).strip(),
                        html.unescape(e.get("title") or "").strip(),
                        (e.get("url") or "").strip(),
                        e.get("published_at") or "",
                        ds.iso_now(),
                    ),
                )
            continue
        title = html.unescape(e.get("title") or "").strip()
        if eid in already_src or eid not in vecs or NOISE_TITLE_RE.search(title):
            remaining.append(e)
            continue
        v = vecs[eid]
        e_ts = parse_iso_ts(e.get("published_at") or "")
        e_ents = entry_ents.get(eid, set())
        e_out_urls = extract_outbound_urls(e.get("content") or "", cu)
        best_sim = 0.0
        best_row = None
        for r, cent, c_ents, lts, c_urls in active_pub:
            gap_days = abs(e_ts - lts) / 86400.0 if (e_ts and lts) else 0.0
            if gap_days > 14.0:
                continue
            sim = dot_vec(v, cent)
            cites_cluster = bool(e_out_urls & c_urls)
            if cites_cluster and sim >= 0.50:
                if sim > best_sim:
                    best_sim = sim
                    best_row = r
                continue
            if sim < 0.67:
                continue
            rare_sh = {ent for ent in (e_ents & c_ents) if ent_df[ent] <= 10 and len(ent) >= 4}
            is_match = (
                (sim >= 0.75)
                or (sim >= 0.685 and len(rare_sh) >= 1)
                or (sim >= 0.67 and len(rare_sh) >= 2 and gap_days <= 5.0)
            )
            if is_match and sim > best_sim:
                best_sim = sim
                best_row = r
        if best_row is not None:
            matched_by_cid[best_row["cluster_id"]].append(e)
        else:
            remaining.append(e)

    digest_ids = today_digest_entry_ids()
    update_jobs: list[dict[str, Any]] = []
    for r, old_cent, _, _, _ in active_pub:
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
        in_today_digest = bool(mf_eid and int(mf_eid) in digest_ids)
        if dossier_unread and not in_today_digest:
            old_ids = json.loads(r["source_ids_json"] or "[]")
            old_entries = []
            for oid in old_ids:
                try:
                    old_entries.append(mf._req("GET", f"/v1/entries/{oid}"))
                except Exception:
                    pass
            old_curls = {ds.canonical_url(oe.get("url") or "") for oe in old_entries if ds.canonical_url(oe.get("url") or "")}
            truly_new = [
                ne for ne in new_es
                if not ds.canonical_url(ne.get("url") or "") or ds.canonical_url(ne.get("url") or "") not in old_curls
            ]
            if not truly_new:
                for ne in new_es:
                    if not ne.get("starred"):
                        silent_dups.append(int(ne["id"]))
                continue
            combined = old_entries + truly_new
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
            c_items = dedup_items_by_url(c_items)
            if len(c_items) < 2:
                continue
            c_items.sort(key=lambda x: (x["ts"], x["chars"]), reverse=True)
            item_vecs = [x["vec"] for x in c_items if x.get("vec") is not None]
            new_cent = mean_vec(item_vecs) if item_vecs else old_cent
            update_jobs.append({
                "cluster_id": cid,
                "version": int(r["version"] or 1) + 1,
                "old_dossier_mf_id": mf_eid,
                "items": c_items,
                "centroid": new_cent,
                "feeds": sorted({x["feed"] for x in c_items}),
            })
        else:
            for ne in new_es:
                plain = strip_html(ne.get("content") or "")
                if len(plain) < 500 and not ne.get("starred"):
                    silent_dups.append(int(ne["id"]))
                    if not dry_run:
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

    silent_dups = sorted(set(silent_dups))
    if silent_dups and not dry_run:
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
        unread, exact_url_dups = dedup_unread_entries(unread)
        if exact_url_dups:
            if not dry_run:
                mf.mark_read(exact_url_dups)
            print(
                f"[dedup] {'Would mark' if dry_run else 'Marked'} {len(exact_url_dups)} exact-URL duplicate unread entry/entries read.",
                flush=True,
            )
        print(f"[scan] Unread entries (excluding Dossier feed #{dossier_feed_id}): {len(unread)}", flush=True)

        vecs = compute_and_cache_embeddings(conn, unread)
        if not dry_run:
            pruned = prune_old_embeddings(conn, keep_days=45)
            if pruned:
                print(f"[maintenance] Pruned {pruned} stale unreferenced embedding(s) (>45d).", flush=True)
        remaining, update_jobs, silent_dups = handle_late_arrivals(conn, mf, unread, vecs, dry_run=dry_run)
        detected = detect_clusters(remaining, vecs, use_llm_gray_zone=not dry_run)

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
            f"eligible={len(eligible)}, debounced={debounced_count}, late_v2_updates={len(update_jobs)}, "
            f"silent_dups={len(silent_dups)}, exact_url_dups={len(exact_url_dups)}",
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
                "exact_url_dups": len(exact_url_dups),
                "silent_dups": len(silent_dups),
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

        valid_jobs: list[dict[str, Any]] = []
        for j in jobs:
            j["items"] = dedup_items_by_url(j["items"])
            if len(j["items"]) < 2:
                continue
            j["feeds"] = sorted({x["feed"] for x in j["items"]})
            ensure_full_text_for_cluster(mf, j)
            j["lang"] = detect_cluster_language(j["items"])
            j["prompt_items"] = select_prompt_sources(j["items"], max_sources=8)
            j["sources_block"] = build_sources_block(j["prompt_items"], lang=j["lang"])
            valid_jobs.append(j)
        jobs = valid_jobs
        if not jobs:
            conn.close()
            return {
                "ok": True,
                "processed": 0,
                "debounced": debounced_count,
                "silent_dups": len(silent_dups),
                "exact_url_dups": len(exact_url_dups),
            }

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
                    synthesized_at=excluded.synthesized_at, published_at=excluded.published_at, updated_at=excluded.updated_at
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
            "exact_url_dups": len(exact_url_dups),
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
            c_items = dedup_items_by_url(c_items)
            if len(c_items) < 2:
                print(f"[resynth] SKIP {cid}: fewer than 2 unique canonical sources after dedup ({len(c_items)})", flush=True)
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
            src_ids = [int(x["id"]) for x in ordered_all]
            conn.execute(
                """
                UPDATE clusters SET
                    status=?, version=?, dossier_guid=?, title=?, subtitle=?,
                    summary_md=?, summary_html=?, factsheet_json=?, source_ids_json=?, source_meta_json=?,
                    synthesized_at=?, published_at=?, updated_at=?
                WHERE cluster_id=?
                """,
                (
                    "ready",
                    ver,
                    guid,
                    title,
                    subtitle,
                    j["dossier_md"],
                    body_html,
                    j["factsheet"],
                    json.dumps(src_ids),
                    json.dumps(src_meta, ensure_ascii=False),
                    now,
                    now,
                    now,
                    cid,
                ),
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


def find_fragmented_dossiers(
    conn,
    mf: krs.MinifluxClient,
    min_sim: float = 0.72,
    max_days: float = 21.0,
    protected_mf_ids: set[int] | None = None,
) -> list[dict[str, Any]]:
    """Find connected groups of overlapping unread, unstarred published dossiers safe to consolidate."""
    prot = set(protected_mf_ids or set())
    pub_rows = conn.execute(
        "SELECT * FROM clusters WHERE status='published' AND centroid IS NOT NULL ORDER BY updated_at DESC"
    ).fetchall()
    now_ts = time.time()
    candidates = []
    for r in pub_rows:
        mid = r["miniflux_entry_id"]
        if not mid or int(mid) in prot:
            continue
        lts = parse_iso_ts(r["last_article_at"] or r["updated_at"])
        if lts and (now_ts - lts) > max_days * 86400.0:
            continue
        try:
            me = mf._req("GET", f"/v1/entries/{int(mid)}")
        except Exception:
            continue
        if not me or me.get("status") != "unread" or me.get("starred"):
            continue
        smeta = json.loads(r["source_meta_json"] or "[]")
        uniq_urls = {ds.canonical_url(m.get("url") or "") for m in smeta if ds.canonical_url(m.get("url") or "")}
        candidates.append({
            "row": dict(r),
            "vec": bytes_to_vec(r["centroid"]),
            "lts": lts,
            "uniq_count": len(uniq_urls) or len(smeta),
        })

    m = len(candidates)
    adj: dict[int, list[tuple[int, float]]] = defaultdict(list)
    for i in range(m):
        ci = candidates[i]
        for j in range(i + 1, m):
            cj = candidates[j]
            if ci["lts"] and cj["lts"] and abs(ci["lts"] - cj["lts"]) > max_days * 86400.0:
                continue
            sim = dot_vec(ci["vec"], cj["vec"])
            if sim >= min_sim:
                adj[i].append((j, sim))
                adj[j].append((i, sim))

    seen: set[int] = set()
    groups: list[dict[str, Any]] = []
    for i in range(m):
        if i in seen or not adj[i]:
            continue
        comp: list[int] = []
        stack = [i]
        seen.add(i)
        while stack:
            u = stack.pop()
            comp.append(u)
            for v, _ in adj[u]:
                if v not in seen:
                    seen.add(v)
                    stack.append(v)
        comp.sort(key=lambda idx: (candidates[idx]["uniq_count"], candidates[idx]["lts"]), reverse=True)
        edge_sims = [round(s, 3) for u in comp for v, s in adj[u] if u < v]
        groups.append({
            "primary": candidates[comp[0]]["row"],
            "secondaries": [candidates[idx]["row"] for idx in comp[1:]],
            "edge_sims": edge_sims,
        })

    groups.sort(key=lambda g: len(g["secondaries"]), reverse=True)
    return groups


def finalize_consolidated_secondaries(
    conn,
    mf: krs.MinifluxClient,
    primary_cid: str,
    secondaries: list[dict[str, Any]],
) -> list[int]:
    """After unified dossier is published, mark secondary dossier entries read, status='merged', and repoint sources."""
    now = ds.iso_now()
    sec_mf_ids: list[int] = []
    for sec in secondaries:
        scid = sec["cluster_id"]
        smid = sec.get("miniflux_entry_id")
        if smid:
            sec_mf_ids.append(int(smid))
        conn.execute("UPDATE clusters SET status='merged', updated_at=? WHERE cluster_id=?", (now, scid))
        conn.execute(
            "UPDATE cluster_sources SET cluster_id=? WHERE cluster_id=? AND restored_at IS NULL",
            (primary_cid, scid),
        )
    if sec_mf_ids:
        mf.mark_read(sorted(set(sec_mf_ids)))
    conn.commit()
    return sorted(set(sec_mf_ids))


def consolidate_dossiers(
    min_sim: float = 0.72,
    limit: int = 15,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Merge fragmented published unread dossiers on the same story into one unified v(N+1) dossier."""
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
        digest_ids = today_digest_entry_ids()
        groups = find_fragmented_dossiers(conn, mf, min_sim=min_sim, protected_mf_ids=digest_ids)

        if dry_run:
            preview = []
            for g in groups[:limit]:
                preview.append({
                    "primary": {"cluster_id": g["primary"]["cluster_id"], "mf_id": g["primary"]["miniflux_entry_id"], "title": g["primary"]["title"]},
                    "secondaries": [{"cluster_id": s["cluster_id"], "mf_id": s["miniflux_entry_id"], "title": s["title"]} for s in g["secondaries"]],
                    "edge_sims": g["edge_sims"],
                })
            conn.close()
            return {"ok": True, "dry_run": True, "groups_found": len(groups), "preview": preview}

        if not groups:
            conn.close()
            return {"ok": True, "consolidated": 0}

        # Load cached embeddings + unread pool so any matching orphan articles join the unified dossier in the same pass
        unread_raw = fetch_all_unread(mf, exclude_feed_id=dossier_feed_id)
        unread, exact_url_dups = dedup_unread_entries(unread_raw)
        if exact_url_dups:
            mf.mark_read(exact_url_dups)
        vecs = compute_and_cache_embeddings(conn, unread)
        all_vecs = dict(vecs)
        for er in conn.execute("SELECT entry_id, vec FROM entry_embeddings"):
            all_vecs.setdefault(int(er["entry_id"]), bytes_to_vec(er["vec"]))

        ent_df: Counter[str] = Counter()
        unread_meta = []
        for e in unread:
            eid = int(e["id"])
            if eid not in vecs:
                continue
            et = html.unescape(e.get("title") or "").strip()
            if NOISE_TITLE_RE.search(et):
                continue
            epl = strip_html(e.get("content") or "")
            if epl.lower() in ("comments", "commenti"):
                epl = ""
            ents = extract_entities(et, epl)
            for ent in ents:
                ent_df[ent] += 1
            unread_meta.append((e, vecs[eid], ents, parse_iso_ts(e.get("published_at") or "")))

        claimed_unread: set[int] = set()
        jobs = []
        for g in groups[:limit]:
            prim = g["primary"]
            secs = g["secondaries"]
            cid = prim["cluster_id"]
            all_rows = [prim] + secs
            all_sids: list[int] = []
            group_ents: set[str] = set()
            group_vecs: list[array.array] = []
            group_lts = 0.0
            for r in all_rows:
                group_ents |= _cluster_row_entities(r)
                if r.get("centroid"):
                    group_vecs.append(bytes_to_vec(r["centroid"]))
                group_lts = max(group_lts, parse_iso_ts(r.get("last_article_at") or r.get("updated_at") or ""))
                for sid in json.loads(r["source_ids_json"] or "[]"):
                    all_sids.append(int(sid))
            group_cent = mean_vec(group_vecs) if group_vecs else bytes_to_vec(prim["centroid"])

            # Sweep matching unread orphan articles into this consolidated group in the same pass
            swept_entries: list[dict[str, Any]] = []
            for e, ev, e_ents, e_ts in unread_meta:
                eid = int(e["id"])
                if eid in claimed_unread:
                    continue
                gap_d = abs(e_ts - group_lts) / 86400.0 if (e_ts and group_lts) else 0.0
                if gap_d > 14.0:
                    continue
                sim = dot_vec(ev, group_cent)
                if sim < 0.67:
                    continue
                rare_sh = {ent for ent in (e_ents & group_ents) if ent_df[ent] <= 10 and len(ent) >= 4}
                if (sim >= 0.75) or (sim >= 0.685 and len(rare_sh) >= 1) or (sim >= 0.67 and len(rare_sh) >= 2 and gap_d <= 5.0):
                    swept_entries.append(e)
                    claimed_unread.add(eid)

            fetched_entries: list[dict[str, Any]] = []
            for sid in sorted(set(all_sids)):
                try:
                    fetched_entries.append(mf._req("GET", f"/v1/entries/{sid}"))
                except Exception:
                    pass
            fetched_entries.extend(swept_entries)

            c_items = []
            for ce in fetched_entries:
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
                    "vec": all_vecs.get(int(ce["id"])),
                })
            c_items = dedup_items_by_url(c_items)
            if len(c_items) < 2:
                continue
            c_items.sort(key=lambda x: (x["ts"], x["chars"]), reverse=True)
            item_vecs = [x["vec"] for x in c_items if x.get("vec") is not None]
            unified_cent = mean_vec(item_vecs) if item_vecs else group_cent
            vnum = int(prim.get("version") or 1) + 1
            j = {
                "cluster_id": cid,
                "version": vnum,
                "old_dossier_mf_id": prim["miniflux_entry_id"],
                "secondaries": secs,
                "swept_count": len(swept_entries),
                "items": c_items,
                "centroid": unified_cent,
                "feeds": sorted({x["feed"] for x in c_items}),
            }
            ensure_full_text_for_cluster(mf, j)
            j["lang"] = detect_cluster_language(j["items"])
            j["prompt_items"] = select_prompt_sources(j["items"], max_sources=8)
            j["sources_block"] = build_sources_block(j["prompt_items"], lang=j["lang"])
            print(
                f"[consolidate] Queued {cid} v{vnum} (merging +{len(secs)} fragmented dossier(s), +{len(swept_entries)} orphan(s) -> {len(c_items)} unique sources, lang={j['lang']})",
                flush=True,
            )
            jobs.append(j)

        if not jobs:
            conn.close()
            return {"ok": True, "consolidated": 0}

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
                print(f"  [consolidate stage1 {idx}/{len(jobs)}] {j['cluster_id']} ({lang}): {m1['wall_sec']}s tg={m1['tg_tps']}", flush=True)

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
                print(f"  [consolidate stage2 {idx}/{len(jobs)}] {j['cluster_id']} ({lang}): {m2['wall_sec']}s tg={m2['tg_tps']}", flush=True)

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
            src_ids = [int(x["id"]) for x in ordered_all]
            last_art_iso = max((x["published_at"] for x in ordered_all if x["published_at"]), default=now)
            media_items = ds.extract_cluster_media(ordered_all, max_media=5)
            title, subtitle, body_html = ds.markdown_to_dossier_html(
                j["dossier_md"], src_meta, version=ver, pipeline_label="Qwen3.5-4B -> Gemma-4-E4B", lang=lcode, media=media_items
            )
            conn.execute(
                """
                UPDATE clusters SET
                    status='ready', version=?, dossier_guid=?, title=?, subtitle=?,
                    summary_md=?, summary_html=?, factsheet_json=?, source_ids_json=?, source_meta_json=?,
                    centroid=?, last_article_at=?, synthesized_at=?, published_at=?, updated_at=?
                WHERE cluster_id=?
                """,
                (
                    ver, guid, title, subtitle, j["dossier_md"], body_html, j["factsheet"],
                    json.dumps(src_ids), json.dumps(src_meta, ensure_ascii=False),
                    j["centroid"].tobytes() if j.get("centroid") is not None else None,
                    last_art_iso, now, now, now, cid,
                ),
            )
            conn.commit()
            pub_res = publish_and_mark_read(
                conn, mf, dossier_feed_id, cid, guid, title, ordered_all, old_dossier_mf_id=j["old_dossier_mf_id"]
            )
            sec_read_ids = finalize_consolidated_secondaries(conn, mf, cid, j["secondaries"])
            pub_res["title"] = title
            pub_res["version"] = ver
            pub_res["merged_secondaries"] = [s["cluster_id"] for s in j["secondaries"]]
            pub_res["secondary_mf_marked_read"] = sec_read_ids
            pub_res["swept_orphans"] = j["swept_count"]
            published.append(pub_res)
            print(
                f"[consolidate publish] OK {cid} v{ver} -> Miniflux #{pub_res['miniflux_entry_id']} "
                f"(merged {len(j['secondaries'])} secondary dossier(s), {len(ordered_all)} unique sources): {title}",
                flush=True,
            )

        conn.close()
        return {"ok": True, "consolidated": len(published), "published": published}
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

    p_cons = sub.add_parser("consolidate", help="Consolidate fragmented published unread dossiers on the same story")
    p_cons.add_argument("--min-sim", type=float, default=0.72)
    p_cons.add_argument("--limit", type=int, default=15)
    p_cons.add_argument("--dry-run", action="store_true")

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
    if args.cmd == "consolidate":
        res = consolidate_dossiers(min_sim=args.min_sim, limit=args.limit, dry_run=args.dry_run)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if (res.get("ok") or res.get("error") == "already_running") else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
