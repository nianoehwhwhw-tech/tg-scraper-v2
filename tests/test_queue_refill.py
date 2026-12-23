import os
import sqlite3
import unittest
from unittest.mock import patch

from main import claim_next, init_db


class QueueRefillTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        init_db(self.conn)
        self.conn.executemany(
            "INSERT INTO posts(site, post_id, url, title, date, status, queue_type) "
            "VALUES(?, ?, ?, ?, ?, 'pending', ?)",
            [
                ("site", 10721, "https://example.test/10721", "Duplicate one", "2026-12-24", "new"),
                ("site", 10715, "https://example.test/10715", "Duplicate two", "2026-12-23", "new"),
                ("site", 10001, "https://example.test/10001", "Backlog candidate", "2026-11-01", "backfill"),
            ],
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def test_claims_extra_candidates_after_new_posts_for_duplicate_refill(self):
        with patch.dict(os.environ, {"ONLY_SITES": ""}):
            rows = claim_next(self.conn, {"run": {"max_posts_per_run": 2}})

        self.assertEqual([row[1] for row in rows], [10721, 10715, 10001])
        statuses = {
            row[0]: row[1]
            for row in self.conn.execute(
                "SELECT post_id, status FROM posts"
            ).fetchall()
        }
        self.assertEqual(statuses, {10721: "sending", 10715: "sending", 10001: "sending"})

    def test_candidate_scan_is_bounded(self):
        with patch.dict(os.environ, {"ONLY_SITES": ""}):
            rows = claim_next(self.conn, {"run": {"max_posts_per_run": 1000}})
        self.assertLessEqual(len(rows), 250)


if __name__ == "__main__":
    unittest.main()
