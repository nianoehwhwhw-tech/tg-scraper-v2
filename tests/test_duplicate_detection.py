import unittest

from main import recent_title_hashes, title_hash


class RecentTitleHashTests(unittest.TestCase):
    def test_extracts_title_from_first_line_only(self):
        title = "Sample New Post Title"
        hashes = recent_title_hashes([
            title + "\nTG: @example\n[invisible marker]"
        ])
        self.assertIn(title_hash(title), hashes)
        self.assertNotIn(title_hash("TG: @example"), hashes)

    def test_normalizes_case_and_punctuation(self):
        title = "Sample-New: Post Title!"
        hashes = recent_title_hashes(["sample new post title\nwatermark"])
        self.assertIn(title_hash(title), hashes)

    def test_ignores_short_generic_lines(self):
        self.assertEqual(recent_title_hashes(["OK\nwatermark"]), set())


if __name__ == "__main__":
    unittest.main()
