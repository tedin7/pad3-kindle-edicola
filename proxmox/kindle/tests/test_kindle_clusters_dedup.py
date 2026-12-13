import array
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import dossier_store as ds
import kindle_clusters as kc


def _unit_vec(seed: float = 1.0, dim: int = 8) -> array.array:
    return kc.norm_vec([seed if i == 0 else 0.1 for i in range(dim)])


def _make_entry(
    eid: int,
    feed_id: int,
    feed_title: str,
    title: str,
    url: str,
    published_at: str = "2026-12-11T15:11:21Z",
    content: str = "The children found the jewellery hidden inside a glass jar wrapped in two plastic bags in May.",
    starred: bool = False,
    status: str = "unread",
) -> dict:
    return {
        "id": eid,
        "feed_id": feed_id,
        "status": status,
        "starred": starred,
        "title": title,
        "url": url,
        "published_at": published_at,
        "content": content,
        "feed": {"id": feed_id, "title": feed_title},
    }


class FakeMiniflux:
    def __init__(self, entries_by_id: dict[int, dict]):
        self.entries = {int(k): dict(v) for k, v in entries_by_id.items()}
        self.marked_read: list[int] = []
        self.marked_unread: list[int] = []

    def _req(self, method: str, path: str, payload=None, timeout: int = 20):
        if method == "GET" and path.startswith("/v1/entries/"):
            eid = int(path.rsplit("/", 1)[-1])
            return self.entries[eid]
        if method == "PUT" and path == "/v1/entries":
            ids = [int(x) for x in (payload or {}).get("entry_ids", [])]
            st = (payload or {}).get("status")
            for eid in ids:
                if eid in self.entries:
                    self.entries[eid]["status"] = st
                if st == "unread":
                    self.marked_unread.append(eid)
                elif st == "read":
                    self.marked_read.append(eid)
            return {}
        raise AssertionError(f"Unexpected request: {method} {path}")

    def mark_read(self, entry_ids: list[int]) -> None:
        for eid in entry_ids:
            eid = int(eid)
            self.marked_read.append(eid)
            if eid in self.entries:
                self.entries[eid]["status"] = "read"


class TestCanonicalUrlAndDedup(unittest.TestCase):
    def test_canonical_url_normalizes_bbc_variants_and_tracking_params(self):
        u1 = "https://www.bbc.co.uk/news/articles/c6z745dg4q7go?at_medium=RSS&at_campaign=rss"
        u2 = "https://www.bbc.com/news/articles/c6z745dg4q7go"
        u3 = "http://bbc.co.uk/news/articles/c6z745dg4q7go/#1"
        self.assertEqual(ds.canonical_url(u1), ds.canonical_url(u2))
        self.assertEqual(ds.canonical_url(u1), ds.canonical_url(u3))

        a1 = "https://arstechnica.com/tech/2026/12/story/?utm_source=rss&utm_medium=feed&fbclid=xyz"
        a2 = "https://www.arstechnica.com/tech/2026/12/story"
        self.assertEqual(ds.canonical_url(a1), ds.canonical_url(a2))

        self.assertNotEqual(
            ds.canonical_url("https://news.ycombinator.com/item?id=50762542"),
            ds.canonical_url("https://news.ycombinator.com/item?id=50762999"),
        )
        self.assertNotEqual(
            ds.canonical_url("https://www.youtube.com/watch?v=aaa&utm_source=rss"),
            ds.canonical_url("https://www.youtube.com/watch?v=bbb"),
        )
        self.assertEqual(ds.canonical_url(""), "")
        self.assertEqual(ds.canonical_url("   "), "")

    def test_dedup_unread_entries_keeps_latest_bbc_revision_and_marks_older_dup(self):
        e_old = _make_entry(
            2852,
            35,
            "BBC News",
            "Children allowed to keep gold jewellery worth €28,000 found in German woods",
            "https://www.bbc.co.uk/news/articles/c6z745dg4q7go?at_medium=RSS&at_campaign=rss",
            published_at="2026-12-11T15:11:21Z",
        )
        e_new = _make_entry(
            2984,
            35,
            "BBC News",
            "Children allowed to keep gold jewellery worth €28,000 found in German woods",
            "https://www.bbc.co.uk/news/articles/c6z745dg4q7go?at_medium=RSS&at_campaign=rss",
            published_at="2026-12-11T15:11:21Z",
        )
        kept, dup_ids = kc.dedup_unread_entries([e_old, e_new])
        self.assertEqual([e["id"] for e in kept], [2984])
        self.assertEqual(dup_ids, [2852])

    def test_dedup_unread_entries_prefers_original_publisher_over_hacker_news(self):
        quanta = _make_entry(
            741,
            38,
            "Quanta Magazine",
            "‘They Should Be Dead’: How Snow Insects Survive Freezing Temps",
            "https://www.quantamagazine.org/they-should-be-dead-how-snow-insects-survive-freezing-temps-20261204/",
            published_at="2026-12-04T15:16:26Z",
            content="<p>" + ("Snow insects survive subzero temperatures. " * 20) + "</p>",
        )
        hn = _make_entry(
            1132,
            26,
            "Hacker News",
            "They should be dead: how snow insects survive freezing temps",
            "https://www.quantamagazine.org/they-should-be-dead-how-snow-insects-survive-freezing-temps-20261204/",
            published_at="2026-12-04T15:57:15Z",
            content='<a href="https://news.ycombinator.com/item?id=50762542">Comments</a>',
        )
        kept, dup_ids = kc.dedup_unread_entries([hn, quanta])
        self.assertEqual([e["id"] for e in kept], [741])
        self.assertEqual(dup_ids, [1132])

        bbc = _make_entry(
            2220,
            35,
            "BBC News",
            "Anthropic tries to block Claude AI from being used to crack security",
            "https://www.bbc.co.uk/news/articles/cmg46px4gee7o?at_medium=RSS&at_campaign=rss",
            published_at="2026-12-09T13:08:04Z",
            content="BBC article summary text that is over eighty characters long for body verification checks.",
        )
        hn_bbc = _make_entry(
            2184,
            26,
            "Hacker News",
            "Anthropic tries to block Claude AI from being used to crack security",
            "https://www.bbc.com/news/articles/cmg46px4gee7o",
            published_at="2026-12-09T17:06:21Z",
            content='<a href="https://news.ycombinator.com/item?id=50777777">Comments</a>',
        )
        kept2, dup_ids2 = kc.dedup_unread_entries([hn_bbc, bbc])
        self.assertEqual([e["id"] for e in kept2], [2220])
        self.assertEqual(dup_ids2, [2184])

    def test_dedup_unread_entries_preserves_starred_and_never_marks_starred_read(self):
        e_old_starred = _make_entry(
            2852,
            35,
            "BBC News",
            "Gold jewellery found",
            "https://www.bbc.co.uk/news/articles/c6z745dg4q7go?at_medium=RSS&at_campaign=rss",
            starred=True,
        )
        e_new = _make_entry(
            2984,
            35,
            "BBC News",
            "Gold jewellery found",
            "https://www.bbc.co.uk/news/articles/c6z745dg4q7go?at_medium=RSS&at_campaign=rss",
            starred=False,
        )
        kept, dup_ids = kc.dedup_unread_entries([e_old_starred, e_new])
        self.assertEqual([e["id"] for e in kept], [2852])
        self.assertEqual(dup_ids, [2984])

        e_new_starred = dict(e_new, starred=True)
        kept2, dup_ids2 = kc.dedup_unread_entries([e_old_starred, e_new_starred])
        self.assertEqual(len(kept2), 1)
        self.assertEqual(dup_ids2, [])

    def test_dedup_unread_entries_does_not_collapse_empty_urls(self):
        e1 = _make_entry(1, 35, "BBC News", "Story A", "")
        e2 = _make_entry(2, 35, "BBC News", "Story B", "")
        kept, dup_ids = kc.dedup_unread_entries([e1, e2])
        self.assertEqual(len(kept), 2)
        self.assertEqual(dup_ids, [])

    def test_detect_clusters_rejects_pure_duplicate_bbc_pair(self):
        e1 = _make_entry(
            2852,
            35,
            "BBC News",
            "Children allowed to keep gold jewellery worth €28,000 found in German woods",
            "https://www.bbc.co.uk/news/articles/c6z745dg4q7go?at_medium=RSS&at_campaign=rss",
        )
        e2 = _make_entry(
            2984,
            35,
            "BBC News",
            "Children allowed to keep gold jewellery worth €28,000 found in German woods",
            "https://www.bbc.co.uk/news/articles/c6z745dg4q7go?at_medium=RSS&at_campaign=rss",
        )
        v = _unit_vec(1.0)
        clusters = kc.detect_clusters([e1, e2], {2852: v, 2984: v})
        self.assertEqual(clusters, [])

    def test_detect_clusters_rejects_hn_plus_publisher_same_url(self):
        quanta = _make_entry(
            741,
            38,
            "Quanta Magazine",
            "‘They Should Be Dead’: How Snow Insects Survive Freezing Temps",
            "https://www.quantamagazine.org/they-should-be-dead-how-snow-insects-survive-freezing-temps-20261204/",
            content="Snow insects survive subzero temperatures by borrowing freeze-tolerance genes from fish.",
        )
        hn = _make_entry(
            1132,
            26,
            "Hacker News",
            "They should be dead: how snow insects survive freezing temps",
            "https://www.quantamagazine.org/they-should-be-dead-how-snow-insects-survive-freezing-temps-20261204/",
            content='<a href="https://news.ycombinator.com/item?id=50762542">Comments</a>',
        )
        v = _unit_vec(1.0)
        clusters = kc.detect_clusters([hn, quanta], {741: v, 1132: v})
        self.assertEqual(clusters, [])

    def test_detect_clusters_dedups_bbc_inside_multi_article_cluster(self):
        bbc_old = _make_entry(
            1169,
            35,
            "BBC News",
            "Chicago Med star Marlyne Barrett dies aged 48",
            "https://www.bbc.co.uk/news/articles/c6vg2j2x92dno?at_medium=RSS&at_campaign=rss",
            published_at="2026-12-06T12:09:52Z",
        )
        bbc_new = _make_entry(
            1243,
            35,
            "BBC News",
            "Chicago Med star Marlyne Barrett dies aged 48",
            "https://www.bbc.co.uk/news/articles/c6vg2j2x92dno?at_medium=RSS&at_campaign=rss",
            published_at="2026-12-06T12:09:52Z",
        )
        guardian = _make_entry(
            1128,
            34,
            "World news | The Guardian",
            "Marlyne Barrett, Chicago Med actor, dies aged 48",
            "https://www.theguardian.com/tv-and-radio/2026/dec/06/marlyne-barrett-chicago-med-actor-dies-aged-48",
            published_at="2026-12-06T07:28:54Z",
            content="Marlyne Barrett, who played nurse Maggie Lockwood on Chicago Med, has died at 48.",
        )
        v = _unit_vec(1.0)
        clusters = kc.detect_clusters([bbc_old, bbc_new, guardian], {1169: v, 1243: v, 1128: v})
        self.assertEqual(len(clusters), 1)
        ids = sorted(it["id"] for it in clusters[0]["items"])
        self.assertEqual(ids, [1128, 1243])

    def test_detect_clusters_keeps_distinct_articles_from_same_feed(self):
        a1 = _make_entry(
            3050,
            17,
            "Il Post",
            "Esplosione fabbrica munizioni vicino Belgrado",
            "https://www.ilpost.it/2026/12/12/esplosione-fabbrica-munizioni-belgrado-serbia/",
            published_at="2026-12-12T08:37:49Z",
            content="Una forte esplosione ha colpito la fabbrica Prva Iskra vicino a Belgrado causando vittime.",
        )
        a2 = _make_entry(
            3269,
            17,
            "Il Post",
            "La storia della fabbrica di munizioni esplosa a Belgrado",
            "https://www.ilpost.it/2026/12/12/fabbrica-esplosione-belgrado-storia/",
            published_at="2026-12-12T19:42:19Z",
            content="La fabbrica Prva Iskra di Belgrado ha una lunga storia industriale nella produzione di esplosivi.",
        )
        v = _unit_vec(1.0)
        clusters = kc.detect_clusters([a1, a2], {3050: v, 3269: v})
        self.assertEqual(len(clusters), 1)
        self.assertEqual(len(clusters[0]["items"]), 2)

    def test_handle_late_arrivals_silently_drops_duplicate_url_already_in_cluster(self):
        with tempfile.TemporaryDirectory() as td:
            conn = ds.init_db(Path(td) / "dossiers.sqlite3")
            v = _unit_vec(1.0)
            now = ds.iso_now()
            conn.execute(
                """
                INSERT INTO clusters(
                    cluster_id, status, version, dossier_guid, miniflux_entry_id, title,
                    source_ids_json, source_meta_json, centroid,
                    first_seen_at, last_article_at, updated_at
                ) VALUES (?, 'published', 1, 'urn:test:1', 5000, 'Existing Dossier', ?, ?, ?, ?, ?, ?)
                """,
                (
                    "cls-test-1",
                    json.dumps([1169, 1128]),
                    json.dumps([
                        {"id": 1169, "feed_title": "BBC News", "title": "BBC", "url": "https://www.bbc.co.uk/news/articles/c6vg2j2x92dno?at_medium=RSS&at_campaign=rss", "published_at": now},
                        {"id": 1128, "feed_title": "The Guardian", "title": "Guardian", "url": "https://www.theguardian.com/tv-and-radio/2026/dec/06/marlyne-barrett", "published_at": now},
                    ]),
                    v.tobytes(),
                    now,
                    now,
                    now,
                ),
            )
            conn.execute(
                "INSERT INTO cluster_sources(entry_id, cluster_id, feed_title, title, url, published_at, marked_read_at, restored_at) VALUES (?,?,?,?,?,?,?,NULL)",
                (1169, "cls-test-1", "BBC News", "BBC", "https://www.bbc.co.uk/news/articles/c6vg2j2x92dno?at_medium=RSS&at_campaign=rss", now, now),
            )
            conn.execute(
                "INSERT INTO cluster_sources(entry_id, cluster_id, feed_title, title, url, published_at, marked_read_at, restored_at) VALUES (?,?,?,?,?,?,?,NULL)",
                (1128, "cls-test-1", "The Guardian", "Guardian", "https://www.theguardian.com/tv-and-radio/2026/dec/06/marlyne-barrett", now, now),
            )
            conn.commit()

            late_dup = _make_entry(
                1243,
                35,
                "BBC News",
                "Chicago Med star Marlyne Barrett dies aged 48",
                "https://www.bbc.com/news/articles/c6vg2j2x92dno",
                published_at=now,
                content="X" * 1200,  # >= 500 chars to ensure URL dedup catches it regardless of length!
            )
            mf = FakeMiniflux({
                5000: _make_entry(5000, 50, "Dossier Raggruppati", "Existing Dossier", "https://ex/dossier/cls-test-1", status="unread"),
                1169: _make_entry(1169, 35, "BBC News", "BBC", "https://www.bbc.co.uk/news/articles/c6vg2j2x92dno?at_medium=RSS&at_campaign=rss", status="read"),
                1128: _make_entry(1128, 34, "The Guardian", "Guardian", "https://www.theguardian.com/tv-and-radio/2026/dec/06/marlyne-barrett", status="read"),
                1243: late_dup,
            })

            remaining, update_jobs, silent_dups = kc.handle_late_arrivals(conn, mf, [late_dup], {1243: v})
            conn.close()

            self.assertEqual(remaining, [])
            self.assertEqual(update_jobs, [])
            self.assertEqual(silent_dups, [1243])
            self.assertIn(1243, mf.marked_read)

    def test_handle_late_arrivals_dry_run_does_not_mutate_miniflux_or_db(self):
        with tempfile.TemporaryDirectory() as td:
            conn = ds.init_db(Path(td) / "dossiers.sqlite3")
            v = _unit_vec(1.0)
            now = ds.iso_now()
            conn.execute(
                """
                INSERT INTO clusters(
                    cluster_id, status, version, dossier_guid, miniflux_entry_id, title,
                    source_ids_json, source_meta_json, centroid,
                    first_seen_at, last_article_at, updated_at
                ) VALUES (?, 'published', 1, 'urn:test:dry', 5002, 'Dry Dossier', ?, ?, ?, ?, ?, ?)
                """,
                (
                    "cls-test-dry",
                    json.dumps([1169, 1128]),
                    json.dumps([
                        {"id": 1169, "feed_title": "BBC News", "title": "BBC", "url": "https://www.bbc.co.uk/news/articles/c6vg2j2x92dno?at_medium=RSS&at_campaign=rss", "published_at": now},
                        {"id": 1128, "feed_title": "The Guardian", "title": "Guardian", "url": "https://www.theguardian.com/tv-and-radio/2026/dec/06/marlyne-barrett", "published_at": now},
                    ]),
                    v.tobytes(),
                    now,
                    now,
                    now,
                ),
            )
            conn.execute(
                "INSERT INTO cluster_sources(entry_id, cluster_id, feed_title, title, url, published_at, marked_read_at, restored_at) VALUES (?,?,?,?,?,?,?,NULL)",
                (1169, "cls-test-dry", "BBC News", "BBC", "https://www.bbc.co.uk/news/articles/c6vg2j2x92dno?at_medium=RSS&at_campaign=rss", now, now),
            )
            conn.commit()

            late_dup = _make_entry(
                1243,
                35,
                "BBC News",
                "Chicago Med star Marlyne Barrett dies aged 48",
                "https://www.bbc.com/news/articles/c6vg2j2x92dno",
                published_at=now,
            )
            mf = FakeMiniflux({1243: late_dup})
            remaining, update_jobs, silent_dups = kc.handle_late_arrivals(conn, mf, [late_dup], {1243: v}, dry_run=True)
            row_count = conn.execute("SELECT COUNT(*) FROM cluster_sources WHERE entry_id=1243").fetchone()[0]
            conn.close()

            self.assertEqual(remaining, [])
            self.assertEqual(update_jobs, [])
            self.assertEqual(silent_dups, [1243])
            self.assertEqual(mf.marked_read, [])
            self.assertEqual(row_count, 0)

    def test_handle_late_arrivals_does_not_auto_read_same_entry_id_manually_marked_unread(self):
        with tempfile.TemporaryDirectory() as td:
            conn = ds.init_db(Path(td) / "dossiers.sqlite3")
            v = _unit_vec(1.0)
            now = ds.iso_now()
            conn.execute(
                """
                INSERT INTO clusters(
                    cluster_id, status, version, dossier_guid, miniflux_entry_id, title,
                    source_ids_json, source_meta_json, centroid,
                    first_seen_at, last_article_at, updated_at
                ) VALUES (?, 'published', 1, 'urn:test:man', 5003, 'Manual Dossier', ?, ?, ?, ?, ?, ?)
                """,
                (
                    "cls-test-man",
                    json.dumps([1169, 1128]),
                    json.dumps([
                        {"id": 1169, "feed_title": "BBC News", "title": "BBC", "url": "https://www.bbc.co.uk/news/articles/c6vg2j2x92dno?at_medium=RSS&at_campaign=rss", "published_at": now},
                        {"id": 1128, "feed_title": "The Guardian", "title": "Guardian", "url": "https://www.theguardian.com/tv-and-radio/2026/dec/06/marlyne-barrett", "published_at": now},
                    ]),
                    v.tobytes(),
                    now,
                    now,
                    now,
                ),
            )
            conn.execute(
                "INSERT INTO cluster_sources(entry_id, cluster_id, feed_title, title, url, published_at, marked_read_at, restored_at) VALUES (?,?,?,?,?,?,?,NULL)",
                (1169, "cls-test-man", "BBC News", "BBC", "https://www.bbc.co.uk/news/articles/c6vg2j2x92dno?at_medium=RSS&at_campaign=rss", now, now),
            )
            conn.commit()

            reopened = _make_entry(
                1169,
                35,
                "BBC News",
                "BBC",
                "https://www.bbc.co.uk/news/articles/c6vg2j2x92dno?at_medium=RSS&at_campaign=rss",
                published_at=now,
                status="unread",
            )
            mf = FakeMiniflux({1169: reopened})
            remaining, update_jobs, silent_dups = kc.handle_late_arrivals(conn, mf, [reopened], {1169: v})
            conn.close()

            self.assertEqual([e["id"] for e in remaining], [1169])
            self.assertEqual(update_jobs, [])
            self.assertEqual(silent_dups, [])
            self.assertEqual(mf.marked_read, [])

    def test_handle_late_arrivals_dedups_combined_v2_sources(self):
        with tempfile.TemporaryDirectory() as td:
            conn = ds.init_db(Path(td) / "dossiers.sqlite3")
            v = _unit_vec(1.0)
            now = ds.iso_now()
            conn.execute(
                """
                INSERT INTO clusters(
                    cluster_id, status, version, dossier_guid, miniflux_entry_id, title,
                    source_ids_json, source_meta_json, centroid,
                    first_seen_at, last_article_at, updated_at
                ) VALUES (?, 'published', 1, 'urn:test:2', 5001, 'Existing Dossier 2', ?, ?, ?, ?, ?, ?)
                """,
                (
                    "cls-test-2",
                    json.dumps([1169, 1170, 1128]),
                    json.dumps([
                        {"id": 1169, "feed_title": "BBC News", "title": "BBC", "url": "https://www.bbc.co.uk/news/articles/c6vg2j2x92dno?at_medium=RSS&at_campaign=rss", "published_at": now},
                        {"id": 1170, "feed_title": "BBC News", "title": "BBC", "url": "https://www.bbc.co.uk/news/articles/c6vg2j2x92dno?at_medium=RSS&at_campaign=rss", "published_at": now},
                        {"id": 1128, "feed_title": "The Guardian", "title": "Guardian", "url": "https://www.theguardian.com/tv-and-radio/2026/dec/06/marlyne-barrett", "published_at": now},
                    ]),
                    v.tobytes(),
                    now,
                    now,
                    now,
                ),
            )
            for eid, ft, u in [
                (1169, "BBC News", "https://www.bbc.co.uk/news/articles/c6vg2j2x92dno?at_medium=RSS&at_campaign=rss"),
                (1170, "BBC News", "https://www.bbc.co.uk/news/articles/c6vg2j2x92dno?at_medium=RSS&at_campaign=rss"),
                (1128, "The Guardian", "https://www.theguardian.com/tv-and-radio/2026/dec/06/marlyne-barrett"),
            ]:
                conn.execute(
                    "INSERT INTO cluster_sources(entry_id, cluster_id, feed_title, title, url, published_at, marked_read_at, restored_at) VALUES (?,?,?,?,?,?,?,NULL)",
                    (eid, "cls-test-2", ft, ft, u, now, now),
                )
            conn.commit()

            npr_new = _make_entry(
                1300,
                36,
                "NPR Topics: News",
                "Chicago Med actress Marlyne Barrett remembered by co-stars",
                "https://www.npr.org/2026/12/06/marlyne-barrett-obit",
                published_at=now,
            )
            mf = FakeMiniflux({
                5001: _make_entry(5001, 50, "Dossier Raggruppati", "Existing Dossier 2", "https://ex/dossier/cls-test-2", status="unread"),
                1169: _make_entry(1169, 35, "BBC News", "BBC", "https://www.bbc.co.uk/news/articles/c6vg2j2x92dno?at_medium=RSS&at_campaign=rss", published_at=now, status="read"),
                1170: _make_entry(1170, 35, "BBC News", "BBC", "https://www.bbc.co.uk/news/articles/c6vg2j2x92dno?at_medium=RSS&at_campaign=rss", published_at=now, status="read"),
                1128: _make_entry(1128, 34, "The Guardian", "Guardian", "https://www.theguardian.com/tv-and-radio/2026/dec/06/marlyne-barrett", published_at=now, status="read"),
                1300: npr_new,
            })

            remaining, update_jobs, silent_dups = kc.handle_late_arrivals(conn, mf, [npr_new], {1300: v})
            conn.close()

            self.assertEqual(len(update_jobs), 1)
            item_ids = sorted(x["id"] for x in update_jobs[0]["items"])
            self.assertEqual(item_ids, [1128, 1170, 1300])

    def test_select_prompt_sources_dedups_by_canonical_url(self):
        items = [
            {"id": 2852, "feed": "BBC News", "chars": 94, "ts": 100.0, "url": "https://www.bbc.co.uk/news/articles/c6z745dg4q7go?at_medium=RSS&at_campaign=rss", "entry": {}},
            {"id": 2984, "feed": "BBC News", "chars": 94, "ts": 100.0, "url": "https://www.bbc.com/news/articles/c6z745dg4q7go", "entry": {}},
            {"id": 3000, "feed": "The Guardian", "chars": 500, "ts": 105.0, "url": "https://www.theguardian.com/world/german-gold", "entry": {}},
        ]
        chosen = kc.select_prompt_sources(items, max_sources=8)
        self.assertEqual(sorted(x["id"] for x in chosen), [2984, 3000])

    def test_select_canonical_restore_ids_for_undo_dedups_duplicate_sources(self):
        src_rows = [
            {"entry_id": 2852, "feed_title": "BBC News", "url": "https://www.bbc.co.uk/news/articles/c6z745dg4q7go?at_medium=RSS&at_campaign=rss", "published_at": "2026-12-11T15:11:21Z"},
            {"entry_id": 2984, "feed_title": "BBC News", "url": "https://www.bbc.co.uk/news/articles/c6z745dg4q7go?at_medium=RSS&at_campaign=rss", "published_at": "2026-12-11T15:11:21Z"},
        ]
        self.assertEqual(kc.select_canonical_restore_ids(src_rows), [2984])

        src_rows_hn = [
            {"entry_id": 1132, "feed_title": "Hacker News", "url": "https://www.quantamagazine.org/snow-insects/", "published_at": "2026-12-04T15:57:15Z"},
            {"entry_id": 741, "feed_title": "Quanta Magazine", "url": "https://www.quantamagazine.org/snow-insects/", "published_at": "2026-12-04T15:16:26Z"},
        ]
        self.assertEqual(kc.select_canonical_restore_ids(src_rows_hn), [741])

    def test_markdown_to_dossier_html_singular_plural_outlets(self):
        md = "# Titolo\n**Sottotitolo**\n\n## In breve\n- Punto [1]\n"
        srcs_one = [
            {"feed_title": "Il Post", "title": "A", "url": "https://www.ilpost.it/a", "published_at": "2026-12-12T10:00:00Z"},
            {"feed_title": "Il Post", "title": "B", "url": "https://www.ilpost.it/b", "published_at": "2026-12-12T11:00:00Z"},
        ]
        _, _, html_it = ds.markdown_to_dossier_html(md, srcs_one, lang="it")
        self.assertIn("DOSSIER · 2 articoli da 1 testata", html_it)
        _, _, html_en = ds.markdown_to_dossier_html(md, srcs_one, lang="en")
        self.assertIn("DOSSIER · 2 articles from 1 outlet", html_en)

        srcs_two = [
            srcs_one[0],
            {"feed_title": "Linkiesta.it", "title": "C", "url": "https://www.linkiesta.it/c", "published_at": "2026-12-12T11:00:00Z"},
        ]
        _, _, html_it2 = ds.markdown_to_dossier_html(md, srcs_two, lang="it")
        self.assertIn("DOSSIER · 2 articoli da 2 testate", html_it2)
        _, _, html_en2 = ds.markdown_to_dossier_html(md, srcs_two, lang="en")
        self.assertIn("DOSSIER · 2 articles from 2 outlets", html_en2)


def _pair_vecs_with_sim(target_sim: float, dim: int = 8) -> tuple[array.array, array.array]:
    import math
    v1 = array.array("f", [1.0] + [0.0] * (dim - 1))
    s = max(-1.0, min(1.0, target_sim))
    orth = math.sqrt(max(0.0, 1.0 - s * s))
    v2 = array.array("f", [s, orth] + [0.0] * (dim - 2))
    return v1, v2


class TestImprovedClusteringAndConsolidation(unittest.TestCase):
    def test_detect_clusters_matches_cross_lingual_it_en_with_zero_shared_entities(self):
        e_it = _make_entry(
            2369, 17, "Il Post",
            "Qui abbiamo macellato un elefante 2,6 milioni di anni fa",
            "https://www.ilpost.it/2026/12/10/elefante-macellato-etiopia/",
            published_at="2026-12-10T10:00:00Z",
            content="Scoperti in Etiopia i resti di un elefante macellato 2,6 milioni di anni fa.",
        )
        e_en = _make_entry(
            2139, 34, "World news | The Guardian",
            "Oldest known case of elephant butchery 2.6m years ago discovered in Ethiopia",
            "https://www.theguardian.com/science/2026/dec/09/elephant-butchery-ethiopia",
            published_at="2026-12-09T16:00:00Z",
            content="Archaeologists in Ethiopia uncovered ancient cut marks on elephant bones.",
        )
        v1, v2 = _pair_vecs_with_sim(0.70)
        clusters = kc.detect_clusters([e_it, e_en], {2369: v1, 2139: v2})
        self.assertEqual(len(clusters), 1)
        self.assertEqual(sorted(x["id"] for x in clusters[0]["items"]), [2139, 2369])

    def test_detect_clusters_matches_cross_lingual_it_en_with_rare_entity(self):
        e_it = _make_entry(
            1980, 17, "Il Post",
            "Vevo, noto servizio di distribuzione di video musicali, ha annunciato che chiuderà",
            "https://www.ilpost.it/2026/12/09/vevo-chiude/",
            published_at="2026-12-09T10:00:00Z",
            content="Il servizio di distribuzione di video musicali Vevo termina le operazioni.",
        )
        e_en = _make_entry(
            2361, 26, "Hacker News",
            "Vevo Is Ending Operations, but the Music Videos Will Remain",
            "https://www.billboard.com/business/vevo-ending-operations/",
            published_at="2026-12-09T12:00:00Z",
            content='<a href="https://news.ycombinator.com/item?id=999">Comments</a>',
        )
        v1, v2 = _pair_vecs_with_sim(0.63)
        clusters = kc.detect_clusters([e_it, e_en], {1980: v1, 2361: v2})
        self.assertEqual(len(clusters), 1)
        self.assertEqual(sorted(x["id"] for x in clusters[0]["items"]), [1980, 2361])

    def test_detect_clusters_matches_multi_outlet_rare_entities_below_065(self):
        e1 = _make_entry(
            2181, 24, "Ars Technica",
            "Kodak revives microfilm production as analog backup with 500-year shelf life",
            "https://arstechnica.com/gadgets/2026/12/kodak-revives-microfilm/",
            published_at="2026-12-09T10:00:00Z",
            content="Kodak is bringing back microfilm manufacturing for archival storage.",
        )
        e2 = _make_entry(
            2015, 26, "Hacker News",
            "Kodak Revives Microfilm for Long-Term Records Preservation",
            "https://petapixel.com/2026/12/09/kodak-microfilm/",
            published_at="2026-12-09T09:00:00Z",
            content='<a href="https://news.ycombinator.com/item?id=888">Comments</a>',
        )
        v1, v2 = _pair_vecs_with_sim(0.61)
        clusters = kc.detect_clusters([e1, e2], {2181: v1, 2015: v2})
        self.assertEqual(len(clusters), 1)
        self.assertEqual(sorted(x["id"] for x in clusters[0]["items"]), [2015, 2181])

    def test_detect_clusters_matches_same_hn_with_rare_entities(self):
        e1 = _make_entry(
            1822, 26, "Hacker News",
            "LibreOffice Breaks Download and Donation Records as Users Flee US-Based Tech",
            "https://site1.example/libreoffice-records",
            published_at="2026-12-08T10:00:00Z",
            content='<a href="https://news.ycombinator.com/item?id=1">Comments</a>',
        )
        e2 = _make_entry(
            1855, 26, "Hacker News",
            "Record number of downloads and donations for LibreOffice",
            "https://site2.example/libreoffice-surge",
            published_at="2026-12-08T12:00:00Z",
            content='<a href="https://news.ycombinator.com/item?id=2">Comments</a>',
        )
        v1, v2 = _pair_vecs_with_sim(0.695)
        clusters = kc.detect_clusters([e1, e2], {1822: v1, 1855: v2})
        self.assertEqual(len(clusters), 1)
        self.assertEqual(sorted(x["id"] for x in clusters[0]["items"]), [1822, 1855])

        c1 = _make_entry(
            2653, 26, "Hacker News",
            "An Anthropic AI tried to hide its thinking in a made-up language",
            "https://site3.example/claude-lang",
            published_at="2026-12-10T10:00:00Z",
            content='<a href="https://news.ycombinator.com/item?id=3">Comments</a>',
        )
        c2 = _make_entry(
            2694, 26, "Hacker News",
            "Claude tried to hide its thinking in a made-up language. A linguist decodes it",
            "https://site4.example/claude-decode",
            published_at="2026-12-10T11:00:00Z",
            content='<a href="https://news.ycombinator.com/item?id=4">Comments</a>',
        )
        vc1, vc2 = _pair_vecs_with_sim(0.671)
        clusters2 = kc.detect_clusters([c1, c2], {2653: vc1, 2694: vc2})
        self.assertEqual(len(clusters2), 1)
        self.assertEqual(sorted(x["id"] for x in clusters2[0]["items"]), [2653, 2694])

    def test_detect_clusters_filters_podcasts_hiring_download_and_regalo_natale(self):
        v = _unit_vec(1.0)
        pad = " Questo è un testo di esempio abbastanza lungo per superare la soglia dei 150 caratteri totali nel cluster di test."
        pairs = [
            (
                _make_entry(1, 17, "Il Post", "Ep. 1343 – Gli occhi di un uomo", "https://ilpost.it/ep1343", content="Podcast giornaliero del Post su attualità e cronaca." + pad),
                _make_entry(2, 17, "Il Post", "Ep. 1344 – In Germania un altro muro", "https://ilpost.it/ep1344", content="Podcast giornaliero del Post su attualità e cronaca." + pad),
            ),
            (
                _make_entry(3, 26, "Hacker News", "Zeit AI (YC S24) is hiring a product engineer", "https://yc.com/jobs/1", content="Hiring a full stack product engineer in London for AI startup." + pad),
                _make_entry(4, 26, "Hacker News", "Converge (YC S23) is hiring a product engineer", "https://yc.com/jobs/2", content="Hiring a full stack product engineer in London for AI startup." + pad),
            ),
            (
                _make_entry(5, 17, "Il Post", "Un regalo di Natale al giorno -16", "https://ilpost.it/regalo16", content="Consiglio regalo di Natale numero 16 della redazione." + pad),
                _make_entry(6, 17, "Il Post", "Un regalo di Natale al giorno -17", "https://ilpost.it/regalo17", content="Consiglio regalo di Natale numero 17 della redazione." + pad),
            ),
            (
                _make_entry(7, 28, "MIT Tech Review", "The Download: Air-breathing satellites and AI drugs", "https://mit.example/dl1", content="Daily newsletter roundup about satellites and AI." + pad),
                _make_entry(8, 28, "MIT Tech Review", "Air-breathing engines race for lowest orbits", "https://mit.example/art1", content="Detailed story about air-breathing engines for satellites." + pad),
            ),
        ]
        for a, b in pairs:
            clusters = kc.detect_clusters([a, b], {a["id"]: v, b["id"]: v})
            self.assertEqual(clusters, [], f"Expected noise filtered for {a['title']} / {b['title']}")

    def test_detect_clusters_rejects_generic_words_like_happened_weeks(self):
        e1 = _make_entry(
            789, 11, "Statistical Modeling",
            "If the stock market crash had happened three weeks ago . . .",
            "https://statmodeling.example/crash",
            published_at="2026-12-05T10:00:00Z",
            content="A short reflection on timing and stock market news coverage over three weeks.",
        )
        e2 = _make_entry(
            779, 11, "Statistical Modeling",
            "If the air traffic control scandal had happened two weeks ago . . .",
            "https://statmodeling.example/atc",
            published_at="2026-12-04T10:00:00Z",
            content="A short reflection on timing and air traffic control controversies over two weeks.",
        )
        v1, v2 = _pair_vecs_with_sim(0.662)
        clusters = kc.detect_clusters([e1, e2], {789: v1, 779: v2})
        self.assertEqual(clusters, [])

    def test_handle_late_arrivals_matches_orphan_via_source_meta_entities(self):
        with tempfile.TemporaryDirectory() as td:
            conn = ds.init_db(Path(td) / "dossiers.sqlite3")
            v_cent, v_new = _pair_vecs_with_sim(0.73)
            now = ds.iso_now()
            conn.execute(
                """
                INSERT INTO clusters(
                    cluster_id, status, version, dossier_guid, miniflux_entry_id, title,
                    source_ids_json, source_meta_json, centroid,
                    first_seen_at, last_article_at, updated_at
                ) VALUES (?, 'published', 1, 'urn:test:eisenkot', 6000, 'La fine di un era', ?, ?, ?, ?, ?, ?)
                """,
                (
                    "cls-eisenkot",
                    json.dumps([2591, 2586]),
                    json.dumps([
                        {"id": 2591, "feed_title": "Il Post", "title": "Gadi Eisenkot è il nuovo primo ministro di Israele", "url": "https://ilpost.it/eisenkot", "published_at": now},
                        {"id": 2586, "feed_title": "The Guardian", "title": "Gadi Eisenkot sworn in as Israel PM ousting Netanyahu", "url": "https://theguardian.com/eisenkot", "published_at": now},
                    ]),
                    v_cent.tobytes(),
                    now,
                    now,
                    now,
                ),
            )
            conn.commit()

            bbc_orphan = _make_entry(
                1441, 35, "BBC News",
                "Eisenkot in talks to broaden coalition ahead of Knesset vote",
                "https://www.bbc.co.uk/news/articles/eisenkot-talks",
                published_at=now,
                content="Israeli politician Gadi Eisenkot is in talks to broaden his coalition.",
            )
            mf = FakeMiniflux({
                6000: _make_entry(6000, 50, "Dossier Raggruppati", "La fine di un era", "https://ex/dossier/cls-eisenkot", status="unread"),
                2591: _make_entry(2591, 17, "Il Post", "Gadi Eisenkot è il nuovo primo ministro", "https://ilpost.it/eisenkot", published_at=now, status="read"),
                2586: _make_entry(2586, 34, "The Guardian", "Gadi Eisenkot sworn in", "https://theguardian.com/eisenkot", published_at=now, status="read"),
                1441: bbc_orphan,
            })

            remaining, update_jobs, silent_dups = kc.handle_late_arrivals(conn, mf, [bbc_orphan], {1441: v_new})
            conn.close()
            self.assertEqual(remaining, [])
            self.assertEqual(len(update_jobs), 1)
            self.assertEqual(update_jobs[0]["cluster_id"], "cls-eisenkot")
            self.assertIn(1441, [x["id"] for x in update_jobs[0]["items"]])

    def test_handle_late_arrivals_rejects_stale_or_roundup_entries(self):
        with tempfile.TemporaryDirectory() as td:
            conn = ds.init_db(Path(td) / "dossiers.sqlite3")
            v_cent, v_near = _pair_vecs_with_sim(0.85)
            now = ds.iso_now()
            conn.execute(
                """
                INSERT INTO clusters(
                    cluster_id, status, version, dossier_guid, miniflux_entry_id, title,
                    source_ids_json, source_meta_json, centroid,
                    first_seen_at, last_article_at, updated_at
                ) VALUES (?, 'published', 1, 'urn:test:q', 6001, 'Quantum Verification', ?, ?, ?, ?, ?, ?)
                """,
                (
                    "cls-quantum",
                    json.dumps([10, 11]),
                    json.dumps([
                        {"id": 10, "feed_title": "Quanta", "title": "Quantum verification breakthrough", "url": "https://quanta.example/q1", "published_at": now},
                        {"id": 11, "feed_title": "Nature", "title": "New quantum check", "url": "https://nature.example/q2", "published_at": now},
                    ]),
                    v_cent.tobytes(),
                    now,
                    now,
                    now,
                ),
            )
            conn.commit()

            stale = _make_entry(
                74, 4, "ScienceDaily",
                "New quantum algorithm solves materials problem",
                "https://sciencedaily.example/old",
                published_at="2026-06-01T10:00:00Z",
            )
            roundup = _make_entry(
                2079, 36, "NPR Topics: News",
                "SCOTUS weighs case. And, quantum verification shifts tech",
                "https://npr.example/upfirst",
                published_at=now,
            )
            mf = FakeMiniflux({
                6001: _make_entry(6001, 50, "Dossier Raggruppati", "Quantum Verification", "https://ex/dossier/cls-quantum", status="unread"),
                74: stale,
                2079: roundup,
            })
            remaining, update_jobs, silent_dups = kc.handle_late_arrivals(conn, mf, [stale, roundup], {74: v_near, 2079: v_near})
            conn.close()
            self.assertEqual(update_jobs, [])
            self.assertEqual(sorted(e["id"] for e in remaining), [74, 2079])

    def test_find_fragmented_dossiers_groups_overlapping_unread_and_skips_protected(self):
        with tempfile.TemporaryDirectory() as td:
            conn = ds.init_db(Path(td) / "dossiers.sqlite3")
            v1, v2 = _pair_vecs_with_sim(0.80)
            v_other = array.array("f", [0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0])
            now = ds.iso_now()
            rows_data = [
                ("cls-a", 7001, "AfD Saxony-Anhalt Big", [1, 2, 3, 4], v1),
                ("cls-b", 7002, "AfD Saxony-Anhalt Small", [5, 6], v2),
                ("cls-c", 7003, "AfD Saxony-Anhalt In Digest", [7, 8], v2),
                ("cls-d", 7004, "Unrelated Space Story", [9, 10], v_other),
            ]
            for cid, mid, title, sids, vec in rows_data:
                smeta = [{"id": x, "feed_title": "BBC News", "title": f"{title} {x}", "url": f"https://ex/{x}", "published_at": now} for x in sids]
                conn.execute(
                    """
                    INSERT INTO clusters(
                        cluster_id, status, version, dossier_guid, miniflux_entry_id, title,
                        source_ids_json, source_meta_json, centroid,
                        first_seen_at, last_article_at, updated_at
                    ) VALUES (?, 'published', 1, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (cid, f"urn:test:{cid}", mid, title, json.dumps(sids), json.dumps(smeta), vec.tobytes(), now, now, now),
                )
            conn.commit()
            mf = FakeMiniflux({
                7001: _make_entry(7001, 50, "Dossier Raggruppati", "A", "https://ex/a", status="unread"),
                7002: _make_entry(7002, 50, "Dossier Raggruppati", "B", "https://ex/b", status="unread"),
                7003: _make_entry(7003, 50, "Dossier Raggruppati", "C", "https://ex/c", status="unread"),
                7004: _make_entry(7004, 50, "Dossier Raggruppati", "D", "https://ex/d", status="unread"),
            })
            groups = kc.find_fragmented_dossiers(conn, mf, min_sim=0.72, protected_mf_ids={7003})
            conn.close()
            self.assertEqual(len(groups), 1)
            self.assertEqual(groups[0]["primary"]["cluster_id"], "cls-a")
            self.assertEqual([r["cluster_id"] for r in groups[0]["secondaries"]], ["cls-b"])

    def test_finalize_consolidated_secondaries_marks_merged_and_repoints_sources(self):
        with tempfile.TemporaryDirectory() as td:
            conn = ds.init_db(Path(td) / "dossiers.sqlite3")
            now = ds.iso_now()
            v = _unit_vec(1.0)
            for cid, mid in [("cls-prim", 8001), ("cls-sec", 8002)]:
                conn.execute(
                    """
                    INSERT INTO clusters(
                        cluster_id, status, version, dossier_guid, miniflux_entry_id, title,
                        source_ids_json, source_meta_json, centroid,
                        first_seen_at, last_article_at, updated_at
                    ) VALUES (?, 'published', 1, ?, ?, ?, '[]', '[]', ?, ?, ?, ?)
                    """,
                    (cid, f"urn:test:{cid}", mid, cid, v.tobytes(), now, now, now),
                )
            conn.execute(
                "INSERT INTO cluster_sources(entry_id, cluster_id, feed_title, title, url, published_at, marked_read_at, restored_at) VALUES (?,?,?,?,?,?,?,NULL)",
                (55, "cls-sec", "BBC News", "Art", "https://ex/55", now, now),
            )
            conn.commit()
            mf = FakeMiniflux({
                8001: _make_entry(8001, 50, "Dossier Raggruppati", "P", "https://ex/p", status="unread"),
                8002: _make_entry(8002, 50, "Dossier Raggruppati", "S", "https://ex/s", status="unread"),
            })
            kc.finalize_consolidated_secondaries(conn, mf, "cls-prim", [{"cluster_id": "cls-sec", "miniflux_entry_id": 8002}])
            sec_status = conn.execute("SELECT status FROM clusters WHERE cluster_id='cls-sec'").fetchone()[0]
            src_cid = conn.execute("SELECT cluster_id FROM cluster_sources WHERE entry_id=55").fetchone()[0]
            conn.close()
            self.assertEqual(sec_status, "merged")
            self.assertEqual(src_cid, "cls-prim")
            self.assertIn(8002, mf.marked_read)

    def test_build_atom_feed_surfaces_updated_v2_dossier_above_older_entries(self):
        with tempfile.TemporaryDirectory() as td:
            dbp = Path(td) / "dossiers.sqlite3"
            conn = ds.init_db(dbp)
            for idx in range(5):
                ts = f"2026-12-13T10:0{idx}:00Z"
                conn.execute(
                    """
                    INSERT INTO clusters(
                        cluster_id, status, version, dossier_guid, title, summary_html,
                        source_ids_json, source_meta_json, first_seen_at, last_article_at,
                        published_at, updated_at
                    ) VALUES (?, 'published', 1, ?, ?, '<p>ok</p>', '[]', '[]', ?, ?, ?, ?)
                    """,
                    (f"cls-new-{idx}", f"urn:test:new:{idx}", f"New {idx}", ts, ts, ts, ts),
                )
            # Older dossier upgraded to v2 with fresh updated_at
            conn.execute(
                """
                INSERT INTO clusters(
                    cluster_id, status, version, dossier_guid, title, summary_html,
                    source_ids_json, source_meta_json, first_seen_at, last_article_at,
                    published_at, updated_at
                ) VALUES ('cls-old-upgraded', 'ready', 2, 'urn:test:old:v2', 'Upgraded Dossier', '<p>v2</p>',
                          '[]', '[]', '2026-12-12T01:00:00Z', '2026-12-13T18:00:00Z',
                          '2026-12-12T01:00:00Z', '2026-12-13T19:00:00Z')
                """
            )
            conn.commit()
            conn.close()

            atom = ds.build_atom_feed(limit=2, db_path=dbp)
            self.assertIn("urn:test:old:v2", atom)
            self.assertIn("<published>2026-12-13T19:00:00Z</published>", atom)


if __name__ == "__main__":
    unittest.main()
