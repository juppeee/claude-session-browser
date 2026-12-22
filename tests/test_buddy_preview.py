"""Trying an animation with the buddy off does not switch it on for good."""
import os
import sys
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import claude_sessions as cs  # noqa: E402


class BuddyPreview(unittest.TestCase):
    def fake(self, alive):
        played = []
        buddy = types.SimpleNamespace(is_alive=lambda: alive,
                                      preview_anim=lambda n, s: played.append(n),
                                      start=lambda: played.append("START"))
        return types.SimpleNamespace(buddy=buddy, settings={"buddy": {"enabled": False}}), played

    def test_off_buddy_stays_off(self):
        api, played = self.fake(alive=False)
        r = cs.Api.buddy_preview_anim(api, "think")
        self.assertFalse(r["ok"])
        self.assertEqual(played, [])
        self.assertFalse(api.settings["buddy"]["enabled"])

    def test_running_buddy_plays_it(self):
        api, played = self.fake(alive=True)
        self.assertTrue(cs.Api.buddy_preview_anim(api, "think")["ok"])
        self.assertEqual(played, ["think"])


if __name__ == "__main__":
    unittest.main()
