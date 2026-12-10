"""Finding the session in use among many.

Run with the others: python -m unittest discover -s tests
"""

import os
import tempfile
import unittest

import claude_sessions as app


def touch(path, mtime):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("{}\n")
    os.utime(path, (mtime, mtime))


class NewestSessionTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        app._NEWEST.update(dir=None, path=None, mtime=0.0, scanned=0.0)

    def test_newest_is_found_among_more_than_two_hundred(self):
        # The old scan stopped after 200 files; with sessions kept, the one
        # in use could be beyond that.
        for p in range(5):
            d = os.path.join(self.root, f"proj{p}")
            os.mkdir(d)
            for i in range(60):
                touch(os.path.join(d, f"s{i:03}.jsonl"), 1_000_000 + p * 100 + i)
        newest = os.path.join(self.root, "proj4", "s059.jsonl")
        touch(newest, 2_000_000)
        path, mtime = app._newest_jsonl(self.root, now=10.0)
        self.assertEqual((path, mtime), (newest, 2_000_000))

    def test_an_ongoing_session_is_followed_between_scans(self):
        d = os.path.join(self.root, "p")
        os.mkdir(d)
        f = os.path.join(d, "a.jsonl")
        touch(f, 100)
        self.assertEqual(app._newest_jsonl(self.root, now=10.0), (f, 100))
        os.utime(f, (200, 200))
        self.assertEqual(app._newest_jsonl(self.root, now=11.0), (f, 200))

    def test_a_new_session_shows_up_after_the_next_scan(self):
        d = os.path.join(self.root, "p")
        os.mkdir(d)
        a, b = os.path.join(d, "a.jsonl"), os.path.join(d, "b.jsonl")
        touch(a, 100)
        app._newest_jsonl(self.root, now=10.0)
        touch(b, 300)
        later = 10.0 + app.NEWEST_FULL_SCAN_S + 0.1
        self.assertEqual(app._newest_jsonl(self.root, now=later), (b, 300))

    def test_empty_or_missing(self):
        self.assertEqual(app._newest_jsonl(self.root, now=1.0), (None, 0.0))
        self.assertEqual(app._newest_jsonl(os.path.join(self.root, "nope")),
                         (None, 0.0))


if __name__ == "__main__":
    unittest.main()
