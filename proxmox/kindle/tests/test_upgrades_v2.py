import array
import json
import math
import tempfile
import unittest
from pathlib import Path

import dossier_store as ds
import kindle_api as ka
import kindle_clusters as kc
import kindle_daily_digest as kdd


def _pair_vecs(sim: float, dim: int = 8) -> tuple[array.array, array.array]:
    v1 = array.array("f", [1.0] + [0.0] * (dim - 1))
    s = max(-1.0, min(1.0, sim))
    orth = math.sqrt(max(0.0, 1.0 - s * s))
    v2 = array.array("f", [s, orth] + [0.0] * (dim - 2))
    return v1, v2


def _entry(
    eid: int,
    feed_id: int,
    feed_title: str,
    title: str,
    url: str,
    published_at: str = "2026-12-11T12:00:00Z",
    content: str = "Detailed editorial article body text exceeding eighty characters for clustering.",
    status: str = "unread",
) -> dict:
    return {
        "id": eid,
        "feed_id": feed_id,
        "status": status,
        "starred": False,
        "title": title,
        "url": url,
        "published_at": published_at,
        "content": content,
        "feed": {"id": feed_id, "title": feed_title},
    }


class FakeMF:
    def __init__(self, entries: dict[int, dict]):
        self.entries = {int(k): dict(v) for k, v in entries.items()}
        self.marked_read: list[int] = []

    def _req(self, method: str, path: str, payload=None, timeout: int = 20):
        if method == "GET" and path.startswith("/v1/entries/"):
            return self.entries[int(path.rsplit("/", 1)[-1])]
        if method == "PUT" and path == "/v1/entries":
            for eid in (payload or {}).get("entry_ids", []):
                if (payload or {}).get("status") == "read":
                    self.marked_read.append(int(eid))
            return {}
        raise AssertionError(f"Unexpected {method} {path}")

    def mark_read(self, ids: list[int]) -> None:
        self.marked_read.extend(int(x) for x in ids)


class TestUpgradesV2(unittest.TestCase):
    # Item #1: Daily digest puts 00 - Dossier FIRST
    def test_daily_digest_places_dossiers_first_in_section_order(self):
        cats = ["Technology", "World News", "00 - Dossier", "Italy"]
        ordered = kdd.order_digest_categories(cats)
        self.assertEqual(ordered[0], "00 - Dossier")
        self.assertEqual(ordered, ["00 - Dossier", "Italy", "World News", "Technology"])
        self.assertIn("Dossier", kdd.digest_section_label("00 - Dossier"))

    # Item #2: High-res image upscaling & extra_hero priority
    def test_upgrade_image_url_upscales_bbc_and_preserves_signed_guardian(self):
        bbc_small = "https://ichef.bbci.co.uk/ace/standard/240/cpsprodpb/e8f6/live/img.png"
        self.assertEqual(
            ds.upgrade_image_url(bbc_small),
            "https://ichef.bbci.co.uk/ace/standard/976/cpsprodpb/e8f6/live/img.png",
        )
        bbc_news = "https://ichef.bbci.co.uk/news/240/cpsprodpb/abc/img.jpg"
        self.assertEqual(
            ds.upgrade_image_url(bbc_news),
            "https://ichef.bbci.co.uk/news/976/cpsprodpb/abc/img.jpg",
        )
        guard_signed = "https://i.guim.co.uk/img/media/abc/master/2000.jpg?width=140&quality=85&s=deadbeef"
        self.assertEqual(ds.upgrade_image_url(guard_signed), guard_signed)

    def test_extract_cluster_media_prefers_extra_hero_over_tiny_guardian_and_upscales_bbc(self):
        srcs = [
            {
                "feed_title": "World news | The Guardian",
                "extra_hero": "https://i.guim.co.uk/img/media/abc/master/2000.jpg?width=1200&quality=85&s=valid",
                "entry": {
                    "content": '<img src="https://i.guim.co.uk/img/media/abc/master/2000.jpg?width=140&quality=85&s=tiny" alt="Lead photo description here"/>'
                },
            },
            {
                "feed_title": "BBC News",
                "entry": {
                    "content": '<img src="https://ichef.bbci.co.uk/ace/standard/240/cpsprodpb/e8f6/live/photo.jpg" alt="BBC photo"/>'
                },
            },
        ]
        media = ds.extract_cluster_media(srcs, max_media=3)
        self.assertGreaterEqual(len(media), 2)
        self.assertIn("width=1200", media[0]["url"])
        bbc_urls = [m["url"] for m in media if m["feed"] == "BBC News"]
        self.assertTrue(any("/976/" in u for u in bbc_urls), f"Expected /976/ in {bbc_urls}")

    # Item #4: Shared outbound/primary source link graph
    def test_extract_outbound_urls_filters_generic_and_same_host(self):
        raw_html = (
            '<p>Read <a href="https://www.theguardian.com/tech/2026/dec/05/ai-warfare-mi6?utm_source=rss">Guardian</a> '
            'and <a href="https://valigiablu.it/internal-story/">self</a> '
            'and <a href="https://twitter.com/user/status/123456789012345">tweet</a> '
            'and <a href="https://normattiva.it/uri-res/N2Ls?urn=xyz">law</a>.</p>'
        )
        urls = kc.extract_outbound_urls(raw_html, "https://valigiablu.it/guerra-ibrida")
        self.assertEqual(urls, {"https://theguardian.com/tech/2026/dec/05/ai-warfare-mi6"})

    def test_detect_clusters_matches_shared_primary_source_and_direct_citation(self):
        # Case A: Valigia Blu directly links to Guardian article URL
        e_guard = _entry(
            656, 34, "World news | The Guardian",
            "MI6 chief warns of catastrophic risks of AI cognitive warfare",
            "https://www.theguardian.com/technology/2026/dec/05/ai-warfare-mi6-chief-warning",
            published_at="2026-12-05T10:00:00Z",
            content="<p>MI6 chief warned about Russian cognitive warfare and AI threats.</p>",
        )
        e_vb = _entry(
            1946, 47, "Valigia Blu",
            "Guerra ibrida russa: l'Europa smetta di contare i danni",
            "https://www.valigiablu.it/guerra-ibrida-russa-europa/",
            published_at="2026-12-09T10:00:00Z",
            content='<p>Come ha avvertito <a href="https://www.theguardian.com/technology/2026/dec/05/ai-warfare-mi6-chief-warning">il capo dell MI6</a>.</p>',
        )
        v1, v2 = _pair_vecs(0.52)
        clusters = kc.detect_clusters([e_guard, e_vb], {656: v1, 1946: v2})
        self.assertEqual(len(clusters), 1)
        self.assertEqual(sorted(x["id"] for x in clusters[0]["items"]), [656, 1946])

        # Case B: Two different outlets cite the same primary research preprint
        e_q = _entry(
            2862, 38, "Quanta Magazine",
            "The AI Avalanche Continues to Sweep Over Math",
            "https://www.quantamagazine.org/ai-avalanche-math-2026/",
            published_at="2026-12-11T10:00:00Z",
            content='<p>See the proof at <a href="https://math.ias.edu/~bhatt/resolutions/index.html">IAS</a>.</p>',
        )
        e_hn = _entry(
            1328, 26, "Hacker News",
            "Anonymous Lean proof of resolution of singularities",
            "https://math.ias.edu/~bhatt/resolutions/index.html",
            published_at="2026-12-07T10:00:00Z",
            content='<a href="https://news.ycombinator.com/item?id=123">Comments</a>',
        )
        clusters2 = kc.detect_clusters([e_q, e_hn], {2862: v1, 1328: v2})
        self.assertEqual(len(clusters2), 1)
        self.assertEqual(sorted(x["id"] for x in clusters2[0]["items"]), [1328, 2862])

    def test_handle_late_arrivals_matches_entry_citing_dossier_source_url(self):
        with tempfile.TemporaryDirectory() as td:
            conn = ds.init_db(Path(td) / "dossiers.sqlite3")
            v_cent, v_vb = _pair_vecs(0.55)
            now = ds.iso_now()
            conn.execute(
                """
                INSERT INTO clusters(
                    cluster_id, status, version, dossier_guid, miniflux_entry_id, title,
                    source_ids_json, source_meta_json, centroid,
                    first_seen_at, last_article_at, updated_at
                ) VALUES ('cls-nv', 'published', 1, 'urn:test:nv', 9001, 'Nvidia Hearings', ?, ?, ?, ?, ?, ?)
                """,
                (
                    json.dumps([100, 101]),
                    json.dumps([
                        {"id": 100, "feed_title": "The Guardian", "title": "Jensen Huang testifies", "url": "https://www.theguardian.com/technology/2026/dec/03/jensen-huang-testimony-nvidia-china", "published_at": now},
                        {"id": 101, "feed_title": "BBC News", "title": "Huang Senate grilling", "url": "https://www.bbc.co.uk/news/articles/huang123", "published_at": now},
                    ]),
                    v_cent.tobytes(), now, now, now,
                ),
            )
            conn.commit()
            vb = _entry(
                982, 47, "Valigia Blu",
                "Scandalo chip in Cina, cosa è successo al Senato USA",
                "https://www.valigiablu.it/scandalo-chip-cina/",
                published_at=now,
                content='<p>Come ricostruito dal <a href="https://www.theguardian.com/technology/2026/dec/03/jensen-huang-testimony-nvidia-china">Guardian</a>.</p>',
            )
            mf = FakeMF({
                9001: _entry(9001, 50, "Dossier Raggruppati", "Nvidia Hearings", "https://ex/cls-nv", status="unread"),
                100: _entry(100, 34, "The Guardian", "Jensen Huang testifies", "https://www.theguardian.com/technology/2026/dec/03/jensen-huang-testimony-nvidia-china", published_at=now, status="read"),
                101: _entry(101, 35, "BBC News", "Huang Senate grilling", "https://www.bbc.co.uk/news/articles/huang123", published_at=now, status="read"),
                982: vb,
            })
            rem, upd, _ = kc.handle_late_arrivals(conn, mf, [vb], {982: v_vb})
            conn.close()
            self.assertEqual(rem, [])
            self.assertEqual(len(upd), 1)
            self.assertIn(982, [x["id"] for x in upd[0]["items"]])

    # Item #5: Gray-Zone LLM Judge
    def test_gray_zone_judge_promotes_yes_and_rejects_no(self):
        e_yes1 = _entry(
            10, 35, "BBC News",
            "Snubs and surprises from this year's Golden Globe nominations",
            "https://bbc.com/news/golden-globes",
            published_at="2026-12-11T10:00:00Z",
        )
        e_yes2 = _entry(
            11, 17, "Il Post",
            "Tutte le nomination ai Golden Globe 2027",
            "https://ilpost.it/golden-globes-2027",
            published_at="2026-12-11T11:00:00Z",
        )
        e_no1 = _entry(
            20, 34, "The Guardian",
            "New Mars Rover discovery reveals ancient Martian lakebeds",
            "https://theguardian.com/mars-lake",
            published_at="2026-12-11T10:00:00Z",
        )
        e_no2 = _entry(
            21, 36, "NPR Topics: News",
            "NASA Mars Rover budget cut debate heats up in Congress",
            "https://npr.org/mars-budget",
            published_at="2026-12-11T11:00:00Z",
        )
        vy1, vy2 = _pair_vecs(0.555)
        vn1 = array.array("f", [0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0])
        vn2 = array.array("f", [0.0, 0.0, 0.56, math.sqrt(1 - 0.56**2), 0.0, 0.0, 0.0, 0.0])
        vecs = {10: vy1, 11: vy2, 20: vn1, 21: vn2}

        # Without judge: neither 0.555 pair clusters deterministically
        base = kc.detect_clusters([e_yes1, e_yes2, e_no1, e_no2], vecs)
        self.assertEqual(base, [])

        # With judge returning YES for Golden Globe and NO for Mars budget/lake
        def fake_judge(prompt: str) -> str:
            return "YES" if "Golden Globe" in prompt else "NO"

        with_judge = kc.detect_clusters([e_yes1, e_yes2, e_no1, e_no2], vecs, gray_zone_judge=fake_judge)
        self.assertEqual(len(with_judge), 1)
        self.assertEqual(sorted(x["id"] for x in with_judge[0]["items"]), [10, 11])

    # Item #6: IT -> EN geographic synonyms & AI stop-words
    def test_extract_entities_normalizes_it_en_synonyms_and_ignores_generic_ai(self):
        ents_it = kc.extract_entities("La Cina e la Germania discutono di Ucraina e intelligenza artificiale", "")
        self.assertIn("china", ents_it)
        self.assertIn("germany", ents_it)
        self.assertIn("ukraine", ents_it)
        self.assertNotIn("intelligenza", ents_it)
        self.assertNotIn("artificiale", ents_it)

    # Item #9: Guardian First Thing / Friday briefing noise filter + prune_old_embeddings
    def test_noise_title_re_filters_guardian_roundups(self):
        self.assertTrue(kc.NOISE_TITLE_RE.search("First Thing: Huang to face more Capitol scrutiny"))
        self.assertTrue(kc.NOISE_TITLE_RE.search("Friday briefing: Will Israel's new coalition deliver?"))

    def test_prune_old_embeddings_deletes_stale_unreferenced_only(self):
        with tempfile.TemporaryDirectory() as td:
            conn = ds.init_db(Path(td) / "dossiers.sqlite3")
            v = array.array("f", [1.0, 0.0]).tobytes()
            # 1: stale & unreferenced -> MUST delete
            conn.execute(
                "INSERT INTO entry_embeddings VALUES (1, 1, 'Feed', 'Old', '2026-01-01T00:00:00Z', 'h1', 2, ?, '2026-01-01T00:00:00Z')",
                (v,),
            )
            # 2: stale BUT referenced in active cluster_sources -> MUST keep
            conn.execute(
                "INSERT INTO entry_embeddings VALUES (2, 1, 'Feed', 'OldRef', '2026-01-01T00:00:00Z', 'h2', 2, ?, '2026-01-01T00:00:00Z')",
                (v,),
            )
            conn.execute(
                "INSERT INTO cluster_sources VALUES (2, 'cls-1', 'Feed', 'OldRef', 'https://ex/2', '2026-01-01T00:00:00Z', '2026-01-02T00:00:00Z', NULL)"
            )
            # 3: fresh -> MUST keep
            conn.execute(
                "INSERT INTO entry_embeddings VALUES (3, 1, 'Feed', 'Fresh', '2026-12-10T00:00:00Z', 'h3', 2, ?, ?)",
                (v, ds.iso_now()),
            )
            conn.commit()
            removed = kc.prune_old_embeddings(conn, keep_days=45)
            remaining_ids = [r[0] for r in conn.execute("SELECT entry_id FROM entry_embeddings ORDER BY entry_id")]
            conn.close()
            self.assertEqual(removed, 1)
            self.assertEqual(remaining_ids, [2, 3])

    # Item #8: Mobile Dossier Dashboard in /save web UI
    def test_render_save_page_includes_dossier_dashboard_and_undo_controls(self):
        with tempfile.TemporaryDirectory() as td:
            dbp = Path(td) / "dossiers.sqlite3"
            conn = ds.init_db(dbp)
            now = ds.iso_now()
            conn.execute(
                """
                INSERT INTO clusters(
                    cluster_id, status, version, dossier_guid, miniflux_entry_id, title,
                    source_ids_json, source_meta_json, first_seen_at, last_article_at, published_at, updated_at
                ) VALUES ('cls-ui-1', 'published', 1, 'urn:ui:1', 4242, 'Dossier di Test UI', '[1,2]', ?, ?, ?, ?, ?)
                """,
                (json.dumps([{"id": 1, "feed_title": "Il Post"}, {"id": 2, "feed_title": "BBC News"}]), now, now, now, now),
            )
            conn.commit()
            conn.close()
            orig_db = ds.DOSSIERS_DB
            try:
                ds.DOSSIERS_DB = dbp
                page = ka.render_save_page()
            finally:
                ds.DOSSIERS_DB = orig_db
            self.assertIn("Dossier di Test UI", page)
            self.assertIn("/clusters/undo", page)
            self.assertIn("/clusters/consolidate", page)
            self.assertIn("cls-ui-1", page)

    def test_sync_koreader_statistics_copies_valid_sqlite_and_skips_unchanged_or_corrupt(self):
        import sqlite3
        import kindle_rss_sync as krs

        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            src_db = tdp / "remote_statistics.sqlite3"
            c = sqlite3.connect(str(src_db))
            c.execute("CREATE TABLE book (id INTEGER PRIMARY KEY, title TEXT, total_read_time INTEGER)")
            c.execute("INSERT INTO book VALUES (1, 'Test Art', 95)")
            c.commit()
            c.close()
            raw_valid = src_db.read_bytes()

            state_db = tdp / "rss_sync.sqlite3"
            cfg = {"state_db": str(state_db), "ssh_config": "/dev/null", "ssh_host": "kindle"}
            calls = []

            class FakeProc:
                def __init__(self, rc, stdout):
                    self.returncode = rc
                    self.stdout = stdout
                    self.stderr = b""

            orig_ssh = krs.ssh_run
            try:
                # 1. Corrupt bytes -> must NOT overwrite / create destination
                def fake_ssh_corrupt(_cfg, cmd, **_kw):
                    calls.append(cmd)
                    if "stat " in cmd:
                        return FakeProc(0, f"1797150000 {len(raw_valid)}\n".encode())
                    return FakeProc(0, b"NOT_A_VALID_SQLITE_FILE")

                krs.ssh_run = fake_ssh_corrupt
                res_bad = krs.sync_koreader_statistics(cfg)
                self.assertFalse(res_bad["updated"])
                self.assertFalse((tdp / "koreader_statistics.sqlite3").exists())

                # 2. Valid SQLite -> downloads, validates integrity, writes atomically
                def fake_ssh_ok(_cfg, cmd, **_kw):
                    calls.append(cmd)
                    if "stat " in cmd:
                        return FakeProc(0, f"1797150000 {len(raw_valid)}\n".encode())
                    return FakeProc(0, raw_valid)

                krs.ssh_run = fake_ssh_ok
                res_ok = krs.sync_koreader_statistics(cfg)
                dest = tdp / "koreader_statistics.sqlite3"
                self.assertTrue(res_ok["updated"])
                self.assertTrue(dest.is_file())
                self.assertEqual(dest.stat().st_size, len(raw_valid))

                # 3. Same remote mtime+size -> skips download (0 cat calls)
                calls.clear()
                res_skip = krs.sync_koreader_statistics(cfg)
                self.assertFalse(res_skip["updated"])
                self.assertEqual(res_skip["reason"], "unchanged")
                self.assertFalse(any("cat " in c for c in calls))
            finally:
                krs.ssh_run = orig_ssh


if __name__ == "__main__":
    unittest.main()
