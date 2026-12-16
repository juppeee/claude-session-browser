import unittest

import claude_sessions as cs
import i18n


class LimitTextTests(unittest.TestCase):
    def setUp(self):
        self._lang = i18n.current()
        i18n.set_lang("de")

    def tearDown(self):
        i18n.set_lang(self._lang)

    def test_durations_read_like_the_tiles(self):
        self.assertEqual(cs._dauer_text(40 * 60), "40 min")
        self.assertEqual(cs._dauer_text(2 * 3600 + 15 * 60), "2 h 15 min")
        self.assertEqual(cs._dauer_text(86400 + 2 * 3600), "1 Tag 2 h")
        self.assertEqual(cs._dauer_text(3 * 86400), "3 Tagen")

    def test_english(self):
        i18n.set_lang("en")
        self.assertEqual(cs._dauer_text(3 * 86400 + 3600), "3 days 1 h")
        text = cs.limit_near_text(91, 1000 + 2 * 3600, now=1000)
        self.assertIn("in 2 h 00 min", text)
        self.assertTrue(text.startswith("91% of your 5-hour limit used."))

    def test_weekly(self):
        text = cs.limit_near_text(90, 1000 + 4 * 86400, weekly=True, now=1000)
        self.assertEqual(text, "90\u00a0% deines Wochenlimits verbraucht. Zurückgesetzt in 4 Tagen.")


if __name__ == "__main__":
    unittest.main()
