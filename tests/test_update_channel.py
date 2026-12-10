"""Version ordering and the opt-in test channel of the updater.

Run with the others: python -m unittest discover -s tests
"""

import unittest
from unittest import mock

import claude_sessions as app

SHA = "a" * 64
DL = app.BETA_DOWNLOAD_PREFIX + "v1.9.0-beta.2/ClaudeSessionBrowser-Setup.exe"


def manifest(version, url=None, sha=SHA):
    return {"version": version, "notes": "n", "url": "u",
            "installer_url": url or DL, "installer_sha256": sha}


class VersionOrderTests(unittest.TestCase):
    def test_test_builds_come_before_their_release(self):
        order = ["1.8.0", "1.9.0-beta.1", "1.9.0-beta.2", "1.9.0-beta.10",
                 "1.9.0", "1.9.1-beta.1", "1.9.1", "1.10.0"]
        self.assertEqual(sorted(reversed(order), key=app._vtuple), order)

    def test_plain_versions_behave_as_before(self):
        self.assertGreater(app._vtuple("1.8.0"), app._vtuple("1.7.1"))
        self.assertGreater(app._vtuple("v2.0"), app._vtuple("1.99.99"))
        self.assertEqual(app._vtuple("1.8"), app._vtuple("1.8.0"))
        self.assertEqual(app._vtuple("garbage"), app._vtuple("0.0.0"))


class BetaManifestTests(unittest.TestCase):
    def test_accepts_own_release_with_checksum(self):
        self.assertTrue(app._beta_manifest_ok(manifest("1.9.0-beta.2")))

    def test_rejects_foreign_download(self):
        self.assertFalse(app._beta_manifest_ok(manifest(
            "1.9.0-beta.2", url="https://example.com/Setup.exe")))
        self.assertFalse(app._beta_manifest_ok(manifest(
            "1.9.0-beta.2",
            url="https://github.com/someone/else/releases/download/x/Setup.exe")))

    def test_rejects_missing_checksum_or_odd_version(self):
        self.assertFalse(app._beta_manifest_ok(manifest("1.9.0-beta.2", sha="")))
        self.assertFalse(app._beta_manifest_ok(manifest("1.9.0 beta")))
        self.assertFalse(app._beta_manifest_ok(None))


class ChannelTests(unittest.TestCase):
    def check(self, current, stable, beta, channel):
        api = app.Api.__new__(app.Api)
        api.settings = {"update_channel": channel}

        def remote(timeout=4, url=app.UPDATE_URL):
            if url == app.UPDATE_URL:
                return stable
            if beta is None:
                raise OSError("no beta.json")
            return beta

        with mock.patch.object(app, "VERSION", current), \
                mock.patch.object(api, "_remote_info", side_effect=remote):
            return api.check_update(), api

    def test_stable_channel_never_reads_the_test_file(self):
        r, api = self.check("1.8.0", manifest("1.8.0"), manifest("1.9.0-beta.2"),
                            "stable")
        self.assertFalse(r["available"])
        self.assertFalse(r["test"])

    def test_opted_in_gets_the_test_build(self):
        r, api = self.check("1.8.0", manifest("1.8.0"), manifest("1.9.0-beta.2"),
                            "beta")
        self.assertTrue(r["available"])
        self.assertTrue(r["test"])
        self.assertEqual(r["latest"], "1.9.0-beta.2")
        self.assertEqual(api._update_info["installer_url"], DL)

    def test_next_test_build_is_offered_to_a_test_build(self):
        r, _ = self.check("1.9.0-beta.1", manifest("1.8.0"),
                          manifest("1.9.0-beta.2"), "beta")
        self.assertTrue(r["available"])
        self.assertEqual(r["latest"], "1.9.0-beta.2")

    def test_release_replaces_the_test_build(self):
        # beta.json still names the last test build; the release is newer.
        r, _ = self.check("1.9.0-beta.2", manifest("1.9.0"),
                          manifest("1.9.0-beta.2"), "beta")
        self.assertTrue(r["available"])
        self.assertFalse(r["test"])
        self.assertEqual(r["latest"], "1.9.0")

    def test_turned_off_on_a_test_build_offers_the_way_back(self):
        r, api = self.check("1.9.0-beta.2", manifest("1.8.0"),
                            manifest("1.9.0-beta.2"), "stable")
        self.assertTrue(r["available"])
        self.assertTrue(r["back"])
        self.assertEqual(r["latest"], "1.8.0")
        self.assertEqual(api._update_info["version"], "1.8.0")
        # Once the release is out it is a normal update, not a way back.
        r, _ = self.check("1.9.0-beta.2", manifest("1.9.0"),
                          manifest("1.9.0-beta.2"), "stable")
        self.assertTrue(r["available"])
        self.assertFalse(r["back"])

    def test_no_way_back_offered_on_a_release_or_while_testing(self):
        r, _ = self.check("1.8.0", manifest("1.8.0"), manifest("1.9.0-beta.2"),
                          "stable")
        self.assertFalse(r["available"])
        self.assertFalse(r["back"])
        r, _ = self.check("1.9.0-beta.2", manifest("1.8.0"),
                          manifest("1.9.0-beta.2"), "beta")
        self.assertFalse(r["available"])
        self.assertFalse(r["back"])

    def test_missing_or_bad_test_file_falls_back_to_stable(self):
        r, _ = self.check("1.8.0", manifest("1.8.0"), None, "beta")
        self.assertFalse(r["available"])
        self.assertEqual(r["error"], "")
        r, _ = self.check("1.8.0", manifest("1.8.0"), manifest(
            "1.9.0-beta.2", url="https://example.com/x.exe"), "beta")
        self.assertFalse(r["available"])


if __name__ == "__main__":
    unittest.main()
