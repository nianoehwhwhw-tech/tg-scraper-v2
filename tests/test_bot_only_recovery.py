import sqlite3
import unittest

from main import init_db, recover_interrupted_posts, set_step


class BotOnlyRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        init_db(self.conn)
        self.conn.execute(
            "INSERT INTO posts(site, post_id, title, status) VALUES('site', 1, 'No send started', 'sending')"
        )
        self.conn.execute(
            "INSERT INTO posts(site, post_id, title, status) VALUES('site', 2, 'Ambiguous send', 'sending')"
        )
        self.conn.execute(
            "INSERT INTO posts(site, post_id, title, status) VALUES('site', 3, 'Completed step; resume remaining', 'sending')"
        )
        set_step(self.conn, "site", 2, "title", "uncertain")
        set_step(self.conn, "site", 3, "title", "sent", [123])
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def test_pre_send_claim_returns_to_pending(self):
        recover_interrupted_posts(self.conn)
        status = self.conn.execute("SELECT status FROM posts WHERE post_id=1").fetchone()[0]
        self.assertEqual(status, "pending")

    def test_ambiguous_send_is_quarantined(self):
        recover_interrupted_posts(self.conn)
        status = self.conn.execute("SELECT status FROM posts WHERE post_id=2").fetchone()[0]
        self.assertEqual(status, "uncertain")

    def test_sent_steps_resume_without_resending_completed_step(self):
        recover_interrupted_posts(self.conn)
        status = self.conn.execute("SELECT status FROM posts WHERE post_id=3").fetchone()[0]
        self.assertEqual(status, "pending")
        step = self.conn.execute(
            "SELECT status, message_ids FROM post_steps WHERE site='site' AND post_id=3 AND step_key='title'"
        ).fetchone()
        self.assertEqual(step, ("sent", "123"))


if __name__ == "__main__":
    unittest.main()
