"""Device discovery and log de-duplication of the Clawdmeter link.

Run with the others: python -m unittest discover -s tests
"""

import os
import unittest
from unittest import mock

import clawdmeter as cm

PAIRED = [
    {"name": "Headphones", "address": "AA:AA:AA:AA:AA:01"},
    {"name": "Clawdmeter", "address": "AA:AA:AA:AA:AA:02"},
    {"name": "Clawdmeter-Desk", "address": "AA:AA:AA:AA:AA:03"},
]


class DiscoverTests(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        os.environ.pop("CLAWDMETER_BLE_ADDRESS", None)
        self.addCleanup(env.stop)

    def _paired(self, devices):
        p = mock.patch.object(cm, "list_paired_devices", return_value=devices)
        p.start()
        self.addCleanup(p.stop)

    def test_every_matching_device_is_a_candidate(self):
        self._paired(PAIRED)
        self.assertEqual(cm.discover_candidates(None),
                         ["AA:AA:AA:AA:AA:02", "AA:AA:AA:AA:AA:03"])
        self.assertEqual(cm.discover_address(None), "AA:AA:AA:AA:AA:02")

    def test_chosen_device_is_the_only_candidate(self):
        self._paired(PAIRED)
        self.assertEqual(cm.discover_candidates(" aa:aa:aa:aa:aa:03 "),
                         ["AA:AA:AA:AA:AA:03"])

    def test_single_paired_device_is_used_whatever_its_name(self):
        self._paired(PAIRED[:1])
        self.assertEqual(cm.discover_candidates(None), ["AA:AA:AA:AA:AA:01"])

    def test_nothing_suitable(self):
        self._paired(PAIRED[:1] * 2)
        self.assertEqual(cm.discover_candidates(None), [])
        self.assertIsNone(cm.discover_address(None))


class RotationTests(unittest.TestCase):
    def test_failed_device_hands_over_to_the_next_one(self):
        import asyncio
        link = cm.ClawdmeterLink(log=lambda _m: None,
                                 address_provider=lambda: "")
        tried = []

        async def session(address):
            tried.append(address)
            if len(tried) >= 3:
                link._stop.set()
            raise OSError("not reachable")

        async def no_wait(_s):
            return None

        with mock.patch.object(cm, "discover_candidates",
                               return_value=["A", "B"]), \
                mock.patch.object(link, "_session", session), \
                mock.patch.object(link, "_sleep", no_wait):
            asyncio.run(link._loop())
        self.assertEqual(tried, ["A", "B", "A"])

    def test_one_device_is_retried(self):
        import asyncio
        link = cm.ClawdmeterLink(log=lambda _m: None,
                                 address_provider=lambda: "")
        tried = []

        async def session(address):
            tried.append(address)
            if len(tried) >= 2:
                link._stop.set()
            raise OSError("not reachable")

        async def no_wait(_s):
            return None

        with mock.patch.object(cm, "discover_candidates", return_value=["A"]), \
                mock.patch.object(link, "_session", session), \
                mock.patch.object(link, "_sleep", no_wait):
            asyncio.run(link._loop())
        self.assertEqual(tried, ["A", "A"])


class AckTests(unittest.TestCase):
    def link(self):
        return cm.ClawdmeterLink(log=lambda _m: None)

    def test_power_state_from_newer_firmware(self):
        link = self.link()
        link._ack(b'{"ack":true,"chg":true,"usb":true}')
        self.assertEqual((link.status()["charging"], link.status()["usb"]), (True, True))
        link._ack(b'{"ack":true,"chg":false,"usb":true}')   # full, still plugged in
        self.assertEqual((link.status()["charging"], link.status()["usb"]), (False, True))

    def test_older_firmware_leaves_it_unknown(self):
        link = self.link()
        for data in (b'{"ack":true}', b'{"err":true}', b'garbage', b''):
            link._ack(data)
        self.assertIsNone(link.status()["charging"])
        self.assertIsNone(link.status()["usb"])


class LogChangeTests(unittest.TestCase):
    def _link(self):
        lines = []
        link = cm.ClawdmeterLink(log=lines.append)
        return link, lines

    def test_request_id_alone_does_not_make_a_new_line(self):
        link, lines = self._link()
        for rid in ("req_011CAbc", "req_011CXyz", "req_011C123"):
            link._log_change("poll", "API-Abfrage fehlgeschlagen: HTTP 401: "
                             '{"type":"error","request_id":"%s"}' % rid)
        self.assertEqual(len([l for l in lines if "401" in l]), 1)

    def test_a_real_change_is_still_logged(self):
        link, lines = self._link()
        link._log_change("poll", "API-Abfrage fehlgeschlagen: HTTP 401: req_1")
        link._log_change("poll", "API-Abfrage ok")
        link._log_change("poll", "API-Abfrage fehlgeschlagen: HTTP 401: req_2")
        self.assertEqual(len([l for l in lines if "API" in l]), 3)


class QuietRetries(unittest.TestCase):
    def test_first_attempts_then_every_20th(self):
        import clawdmeter
        logged = [n for n in range(1, 101) if clawdmeter._worth_logging(n)]
        self.assertEqual(logged, [1, 2, 3, 20, 40, 60, 80, 100])


if __name__ == "__main__":
    unittest.main()
