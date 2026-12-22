import unittest

import claude_sessions as cs
import i18n


class UpdateNotesTests(unittest.TestCase):
    def setUp(self):
        self._lang = i18n.current()

    def tearDown(self):
        i18n.set_lang(self._lang)

    def test_german_note_when_present(self):
        i18n.set_lang("de")
        self.assertEqual(cs._update_notes({"notes": "Fixes", "notes_de": "Korrekturen"}),
                         "Korrekturen")

    def test_english_interface_keeps_english_note(self):
        i18n.set_lang("en")
        self.assertEqual(cs._update_notes({"notes": "Fixes", "notes_de": "Korrekturen"}),
                         "Fixes")

    def test_without_german_note_falls_back(self):
        i18n.set_lang("de")
        self.assertEqual(cs._update_notes({"notes": "Fixes"}), "Fixes")
        self.assertEqual(cs._update_notes({}), "")

    def test_catalogue_texts_follow_the_language(self):
        entry = {"name": "Drives", "name_de": "Laufwerke"}
        i18n.set_lang("de")
        self.assertEqual(cs._lokal(entry, "name"), "Laufwerke")
        i18n.set_lang("en")
        self.assertEqual(cs._lokal(entry, "name"), "Drives")
        self.assertIsNone(cs._lokal({}, "description"))


if __name__ == "__main__":
    unittest.main()
