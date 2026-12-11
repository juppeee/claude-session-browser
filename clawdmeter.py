"""
Clawdmeter link for the Claude Session Browser.

Replaces the separate Clawdmeter daemon: the Session Browser sends the usage
to the device over BLE. The numbers come from Claude Code itself, through its
status line (csb_statusline.py stores them in ~/.claude/csb/usage.json). The
app reads no credentials and never calls the API itself.

Protocol (from the Clawdmeter firmware):
  Service  4c41555a-4465-7669-6365-000000000001
    ...0002  write     -> JSON payload with the usage numbers
    ...0003  read/notify (ack, with the power state on newer firmware)
    ...0004  notify    -> the device asks for fresh data

The device has to be paired once in Windows' Bluetooth settings (it is also
a BLE HID keyboard). After that this module finds its address on its own.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

from i18n import t

DEVICE_NAME = "Clawdmeter"
SERVICE_UUID = "4c41555a-4465-7669-6365-000000000001"
RX_CHAR_UUID = "4c41555a-4465-7669-6365-000000000002"
# The board's reply to each payload. Since firmware v0.1.0-test.4 it carries
# the power state: {"ack":true,"chg":<charging>,"usb":<cable in>}.
TX_CHAR_UUID = "4c41555a-4465-7669-6365-000000000003"
REQ_CHAR_UUID = "4c41555a-4465-7669-6365-000000000004"
# Standard battery service. The firmware adds it through NimBLE's HID device
# (ble_set_battery_level -> hid_dev->setBatteryLevel), so nothing of its own -
# any tool can read the level.
BATTERY_CHAR_UUID = "00002a19-0000-1000-8000-00805f9b34fb"

POLL_INTERVAL = 60      # seconds between two updates to the device
RETRY_INTERVAL = 15     # upper bound of the wait after a failure
# Short first attempt: a BLE device that really is in reach answers within a
# few seconds. Waiting 20 s into a failed attempt and then pausing 15 s means
# more than 30 seconds before the second one - although the device may have
# been back after five. So knock briefly and follow up quickly.
CONNECT_TIMEOUT_FIRST = 8
CONNECT_TIMEOUT = 20    # give up when the device doesn't answer
RETRY_BACKOFF = (2, 4, 8, 15)   # wait after the 1st, 2nd, 3rd, nth failure


# --------------------------------------------------------------------------
# Log file
# --------------------------------------------------------------------------
# Without a log there is no telling why the device doesn't follow: every
# error used to land only in the status line and was overwritten by the next
# attempt. Rotating, so the file doesn't grow.
LOG_FILE = Path.home() / ".claude" / "csb_clawdmeter.log"
_LOG_MAX_BYTES = 512 * 1024
_logger = None
_logger_lock = threading.Lock()


def _get_logger():
    global _logger
    with _logger_lock:
        if _logger is not None:
            return _logger
        import logging
        import logging.handlers
        lg = logging.getLogger("csb.clawdmeter")
        lg.setLevel(logging.INFO)
        lg.propagate = False
        if not lg.handlers:
            try:
                LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
                h = logging.handlers.RotatingFileHandler(
                    LOG_FILE, maxBytes=_LOG_MAX_BYTES, backupCount=2,
                    encoding="utf-8")
                h.setFormatter(logging.Formatter(
                    "%(asctime)s [%(threadName)s] %(message)s"))
                lg.addHandler(h)
            except OSError:
                lg.addHandler(logging.NullHandler())
        _logger = lg
        return lg


def file_log(msg: str) -> None:
    """One line into the Clawdmeter log. Must never raise."""
    try:
        _get_logger().info(msg)
    except Exception:
        pass


# --------------------------------------------------------------------------
# Usage from Claude Code's status line
# --------------------------------------------------------------------------

# Written by csb_statusline.py, which Claude Code runs as its status line.
USAGE_FILE = Path.home() / ".claude" / "csb" / "usage.json"


def _minutes_until(ts: float, now: float) -> int:
    mins = (ts - now) / 60.0
    return int(round(mins)) if mins > 0 else 0


def usage_windows(has_5h: bool, has_7d: bool) -> str:
    """Which limit windows the account has: "sw", "w" or "s".

    Anthropic dropped the 5-hour window for some plans; those accounts only
    report the 7-day window. The code goes to the device as "lim" and to the
    limit watch as "windows" - both shape their display by it instead of
    showing a window that doesn't exist."""
    return ("s" if has_5h else "") + ("w" if has_7d else "")


def usage_from_statusline(now: float | None = None,
                          path: Path | None = None) -> tuple[dict | None, dict]:
    """The last usage Claude Code reported, as (BLE payload, meta).

    Same shape the device and the limit watch have always received. Payload
    is None while Claude Code has not reported anything yet (status line not
    set up, or no response in any session since).

    meta["at"] is when Claude Code last reported - the numbers only move
    while Claude Code is in use, so consumers judge freshness by it.
    """
    now = time.time() if now is None else now
    try:
        with open(path or USAGE_FILE, encoding="utf-8") as fh:
            stored = json.load(fh)
    except (OSError, ValueError, TypeError):
        return None, {}
    windows = stored.get("windows") if isinstance(stored, dict) else None
    if not isinstance(windows, dict):
        return None, {}

    def window(key):
        w = windows.get(key)
        if not isinstance(w, dict):
            return None
        try:
            pct = float(w.get("used_percentage") or 0)
            reset = float(w.get("resets_at") or 0)
        except (TypeError, ValueError):
            return None
        if reset and now >= reset:
            return 0, 0.0             # window has reset since: empty, time unknown
        return int(round(pct)), reset

    five = window("five_hour")
    week = window("seven_day")
    if five is None and week is None:
        return None, {}
    windows_code = usage_windows(five is not None, week is not None)
    limiting = five if five is not None else week
    status = "rejected" if limiting[0] >= 100 else "allowed"
    payload = {
        "s": five[0] if five else 0,
        # -1 = "no such window", not "resetting right now"
        "sr": _minutes_until(five[1], now) if five else -1,
        "w": week[0] if week else 0,
        "wr": _minutes_until(week[1], now) if week else -1,
        "st": status,
        "acct": "pro",
        "ok": True,
    }
    # Only sent when a window is missing: the usual payload stays unchanged,
    # and older firmware ignores the field anyway.
    if windows_code != "sw":
        payload["lim"] = windows_code
    # The same in the original firmware's spelling (upstream Clawdmeter):
    # acct "week" = no 5-hour limit.
    if windows_code == "w":
        payload["acct"] = "week"
    # Clock for the display (local wall-clock time as epoch)
    payload["t"] = int(now) + time.localtime(now).tm_gmtoff
    payload["tf"] = 24
    try:
        at = float(stored.get("at") or 0)
    except (TypeError, ValueError):
        at = 0.0
    meta = {
        "session_reset_at": five[1] if five else 0.0,
        "weekly_reset_at": week[1] if week else 0.0,
        "windows": windows_code,
        "session_pct": payload["s"],
        "weekly_pct": payload["w"],
        "status": status,
        "at": at,
    }
    return payload, meta


# --------------------------------------------------------------------------
# Device address
# --------------------------------------------------------------------------

def _mac_from_instance_id(instance_id: str) -> str | None:
    # Case varies: PnP gives "DEV_", the registry "Dev_".
    m = re.search(r"DEV_([0-9A-Fa-f]{12})(?![0-9A-Fa-f])", instance_id,
                  re.IGNORECASE)
    if not m:
        return None
    h = m.group(1).upper()
    return ":".join(h[i:i + 2] for i in range(0, 12, 2))


# Cache briefly -- the list practically never changes.
_devices_cache: dict = {"at": 0.0, "value": []}
_DEVICES_TTL = 30.0

# Where Windows keeps every paired BLE device with its name and address.
_BTHLE_KEY = r"SYSTEM\CurrentControlSet\Enum\BTHLE"


def list_paired_devices(force: bool = False) -> list[dict]:
    """All BLE devices paired in Windows: [{name, address}, ...].

    Reads the registry directly. This used to go through PowerShell -- which
    flashed a console window every time, whatever flags were set. Reading the
    registry starts no process and is instant.

    A paired AND connected device no longer advertises, so a normal BLE scan
    doesn't find it -- but Windows knows it."""
    if sys.platform != "win32":
        return []
    now = time.time()
    if not force and now - _devices_cache["at"] < _DEVICES_TTL:
        return list(_devices_cache["value"])

    import winreg
    out, seen = [], set()
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _BTHLE_KEY) as root:
            for i in range(4096):
                try:
                    dev = winreg.EnumKey(root, i)     # z.B. "Dev_98a316a5d60e"
                except OSError:
                    break
                mac = _mac_from_instance_id(dev)
                if not mac or mac in seen:
                    continue

                # The display name sits one level deeper, on the instance.
                name = ""
                try:
                    with winreg.OpenKey(root, dev) as devkey:
                        for j in range(64):
                            try:
                                inst = winreg.EnumKey(devkey, j)
                            except OSError:
                                break
                            try:
                                with winreg.OpenKey(devkey, inst) as ik:
                                    name = winreg.QueryValueEx(
                                        ik, "FriendlyName")[0]
                                if name:
                                    break
                            except OSError:
                                continue
                except OSError:
                    pass

                seen.add(mac)
                out.append({"name": (name or "").strip() or mac,
                            "address": mac})
    except OSError:
        return list(_devices_cache["value"])

    _devices_cache["at"] = now
    _devices_cache["value"] = out
    return list(out)


def _looks_like_clawdmeter(name: str) -> bool:
    return "clawd" in (name or "").lower()


def discover_candidates(preferred: str | None = None) -> list[str]:
    """All BLE addresses worth trying, in order.

    1. the device chosen in the settings - then only that one
    2. CLAWDMETER_BLE_ADDRESS from the environment - then only that one
    3. every paired device whose name looks like a Clawdmeter
    4. if exactly ONE BLE device is paired: that one

    With several matching devices the link tries them in turn, so a board
    that is switched off cannot keep a reachable one from being used.
    """
    if preferred and preferred.strip():
        return [preferred.strip().upper()]
    if override := os.environ.get("CLAWDMETER_BLE_ADDRESS"):
        return [override.strip().upper()]

    devices = list_paired_devices()
    matches = [d["address"] for d in devices
               if _looks_like_clawdmeter(d["name"])]
    if matches:
        return matches
    if len(devices) == 1:
        return [devices[0]["address"]]
    return []


def discover_address(preferred: str | None = None) -> str | None:
    """The first address from discover_candidates(), or None."""
    cands = discover_candidates(preferred)
    return cands[0] if cands else None


# API error bodies carry a request id ("req_011C..."), different on every
# call. Left in, an expired token would log one "new" line per poll.
_REQUEST_ID = re.compile(r"req_[A-Za-z0-9]+")


def _worth_logging(attempt: int) -> bool:
    """With the device away the link retries every half minute, all day.
    Logging each attempt filled the 1.5 MB of log within a day and pushed
    everything else out. The first attempts are logged, then every 20th."""
    return attempt <= 3 or attempt % 20 == 0


def _log_compare_text(msg: str) -> str:
    """What _log_change compares: the message without request ids."""
    return _REQUEST_ID.sub("req_*", msg)


# Functions, so t() translates when the message is shown - in the language
# set by then, not the one at program start.
_BT_NICHT_VERFUEGBAR = {
    "POWERED_OFF": lambda: t("Bluetooth ist ausgeschaltet"),
    "NO_BLUETOOTH": lambda: t("Kein Bluetooth-Adapter gefunden"),
    "NO_BLE_CENTRAL_ROLE":
        lambda: t("Der Bluetooth-Adapter unterstützt kein Bluetooth LE"),
    "DENIED_BY_USER": lambda: t("Bluetooth-Zugriff wurde verweigert"),
    "DENIED_BY_SYSTEM": lambda: t("Bluetooth-Zugriff ist vom System gesperrt"),
    "DENIED_BY_UNKNOWN": lambda: t("Bluetooth-Zugriff wurde verweigert"),
}


def _fehlertext(e: Exception) -> str:
    """A readable reason for the status line.

    Without Bluetooth, bleak puts message and reason together into the
    exception. str(e) then shows the raw tuple:
    ('Bluetooth radio is not powered on. ...', <...Reason.POWERED_OFF: 3>)
    """
    grund = getattr(getattr(e, "reason", None), "name", None)
    if grund in _BT_NICHT_VERFUEGBAR:
        return _BT_NICHT_VERFUEGBAR[grund]()
    if len(e.args) > 1 and isinstance(e.args[0], str):
        return e.args[0]
    return str(e) or type(e).__name__


def _ble_target(address: str):
    """What BleakClient gets to connect to.

    Given a bare address, bleak on Windows first looks for the device with a
    scan. A paired Clawdmeter is already attached to Windows as a HID
    keyboard, though - and a connected BLE device stops advertising. The scan
    then never found it ("Device ... was not found") while the connection was
    up. Windows can reach a paired device by its address directly; for that
    bleak gets a BLEDevice with the address as a number and skips the scan.
    Where that isn't available (other system, other bleak version), it stays
    with the address and so with the scan.
    """
    if sys.platform != "win32":
        return address
    try:
        from types import SimpleNamespace
        from bleak.backends.device import BLEDevice
        from bleak.backends.winrt.scanner import RawAdvData
        nummer = int(address.replace(":", ""), 16)
        return BLEDevice(address, DEVICE_NAME, RawAdvData(
            adv=SimpleNamespace(bluetooth_address=nummer), scan=None))
    except Exception:
        return address


# --------------------------------------------------------------------------
# Background link
# --------------------------------------------------------------------------

class ClawdmeterLink:
    """Keeps the BLE connection to the Clawdmeter and sends updates regularly.

    Runs in its own thread with its own asyncio loop, so the pywebview GUI
    is not affected by it."""

    def __init__(self, log=None, address_provider=None, on_usage=None,
                 anim_provider=None, on_battery=None):
        """address_provider: function returning the chosen device address
        (empty/None = find it automatically). Asked again on every attempt,
        so a change in the settings takes effect at once.

        on_usage: called with the meta dict each time the usage is read
        (see usage_from_statusline).

        anim_provider: returns the name of the animation the device should
        show (= what the desktop buddy shows right now), or "" to let the
        device decide. Asked often, so it has to be cheap."""
        self._log = log or file_log
        self._log_last = {}          # key -> last message (de-duplication)
        self._address_provider = address_provider or (lambda: None)
        self._on_usage = on_usage
        self._anim_provider = anim_provider or (lambda: "")
        # Called only on a change, not on every read - otherwise every poll
        # would drag an evaluation along.
        self._on_battery = on_battery
        self._last_payload = None    # last usage payload, for animation updates
        self._last_anim = ""         # "" = nothing chosen, as on the device
        # The next connection reads the services from the device instead of
        # Windows' cache (see _session).
        self._fresh_services = False
        self._thread = None
        self._stop = threading.Event()
        self._status = {"connected": False, "last_send": None,
                        "last_error": None, "address": None,
                        "battery": None,   # level in %, None = unknown
                        "charging": None,  # charging? None = firmware doesn't say
                        "usb": None,       # cable in? None = unknown
                        "attempt": 0}      # current connection attempt
        self._lock = threading.Lock()
        # Cuts a running wait short ("Connect now").
        self._wake = threading.Event()

    # -- public API --------------------------------------------------------

    def reconnect(self) -> bool:
        """Start a new connection attempt right away.

        If the thread is running, only the wait is cut short - a restart
        would be pointless and throw away a connection that may just have
        come up. If it isn't running, it is started.
        """
        if self._thread and self._thread.is_alive() and not self._stop.is_set():
            self._wake.set()
            return True
        return self.start()

    def start(self) -> bool:
        old = self._thread
        if old and old.is_alive():
            if not self._stop.is_set():
                return True          # already running
            # A stop() is still in progress: wait for it briefly, so two
            # threads don't talk to the same device at once.
            old.join(timeout=CONNECT_TIMEOUT + 5)
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="clawdmeter")
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()

    def is_running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def status(self) -> dict:
        with self._lock:
            return dict(self._status)

    # -- intern ------------------------------------------------------------

    def _set(self, **kw) -> None:
        with self._lock:
            self._status.update(kw)

    def _log_change(self, key: str, msg: str) -> None:
        """Log only when the message for this key changes - otherwise a loop
        writes the same line every few seconds."""
        same = _log_compare_text(msg)
        if self._log_last.get(key) == same:
            return
        self._log_last[key] = same
        self._log(msg)

    async def _sleep(self, seconds: float) -> None:
        """Waits, but stops at once on stop() or reconnect()."""
        import asyncio
        waited = 0.0
        while waited < seconds and not self._stop.is_set():
            if self._wake.is_set():
                self._wake.clear()
                return
            await asyncio.sleep(0.5)
            waited += 0.5

    def _run(self) -> None:
        try:
            import asyncio
            asyncio.run(self._loop())
        except Exception as e:
            self._log(f"Clawdmeter-Thread beendet: {e}")
            self._set(connected=False, last_error=_fehlertext(e))

    async def _loop(self) -> None:
        import asyncio
        fails = 0
        pick = 0    # which of several matching devices to try next
        while not self._stop.is_set():
            try:
                preferred = self._address_provider()
            except Exception:
                preferred = None
            cands = discover_candidates(preferred)
            address = cands[pick % len(cands)] if cands else None
            if not address:
                self._log_change("discover", "Kein Geraet gefunden "
                                 f"(bevorzugt={preferred!r}, gekoppelt="
                                 f"{list_paired_devices()!r})")
                self._set(connected=False,
                          last_error=t("Kein Gerät ausgewählt"))
                await self._sleep(RETRY_INTERVAL)
                continue
            self._log_change("discover", f"Geraet: {address}")
            self._set(address=address, attempt=fails + 1)
            try:
                await self._session(address)
                fails = 0
                # Session ended cleanly (device gone / switched off):
                # wait briefly so it doesn't turn into a reconnect carousel.
                await self._sleep(3)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                fails += 1
                # Several boards that look like a Clawdmeter: try the next
                # one instead of retrying one that may be switched off.
                if len(cands) > 1:
                    pick += 1
                self._set(connected=False, last_error=_fehlertext(e))
                wait = RETRY_BACKOFF[min(fails - 1, len(RETRY_BACKOFF) - 1)]
                if _worth_logging(fails):
                    self._log(f"Clawdmeter-Verbindung verloren "
                              f"(Fehlschlag {fails}, naechster Versuch in {wait}s): "
                              f"{type(e).__name__}: {e!r}")
                await self._sleep(wait)

    async def _session(self, address: str) -> None:
        import asyncio
        from bleak import BleakClient

        refresh = asyncio.Event()

        def on_refresh(_char, _data) -> None:
            refresh.set()

        # Knock briefly on the first attempt, be more patient after that.
        with self._lock:
            erster = int(self._status.get("attempt") or 1) <= 1
        timeout = CONNECT_TIMEOUT_FIRST if erster else CONNECT_TIMEOUT
        # Windows remembers the services of a paired device. When the device
        # comes back after a restart, that list sometimes doesn't have the
        # Clawdmeter service (yet). So the firmware tells Windows "services
        # changed" after every boot; it takes a few seconds until Windows has
        # re-read them. After a list without the service, the link therefore
        # reconnects once right away and reads from the device directly,
        # instead of sitting out the full wait. (Reading fresh alone doesn't
        # fix a stuck Windows list - with old firmware it stays incomplete.)
        frisch = self._fresh_services
        with self._lock:
            versuch = int(self._status.get("attempt") or 1)
        if _worth_logging(versuch):
            self._log(f"Verbinde mit {address} (timeout {timeout}s"
                      f"{', Dienste frisch lesen' if frisch else ''})")
        async with BleakClient(
                _ble_target(address), timeout=timeout,
                winrt={"use_cached_services": False} if frisch else {},
        ) as client:
            # A missing service can have several reasons: Windows returned a
            # stale list (see above), the wrong device was chosen -- or the
            # device is already attached to another program. None of that is
            # a reason to give up, but writing to it would be pointless.
            if not any(s.uuid.lower() == SERVICE_UUID
                       for s in client.services):
                if not frisch:
                    self._fresh_services = True
                    self._log(f"{address}: kein Clawdmeter-Dienst in der "
                              f"gemerkten Liste "
                              f"{[s.uuid for s in client.services]}, "
                              "lese die Dienste frisch vom Geraet")
                    return
                self._set(connected=False, last_error=t(
                    "Gerät meldet keinen Clawdmeter-Dienst — falsches Gerät, "
                    "oder es ist von einem anderen Programm belegt"))
                self._log(f"{address}: kein Clawdmeter-Dienst gefunden, "
                          f"Dienste: {[s.uuid for s in client.services]}")
                await self._sleep(RETRY_INTERVAL)
                return

            self._fresh_services = False
            self._set(connected=True, last_error=None)
            self._log(f"Clawdmeter verbunden ({address})")
            try:
                await client.start_notify(REQ_CHAR_UUID, on_refresh)
            except Exception as e:
                # The refresh channel is optional, the poll loop suffices
                self._log(f"Refresh-Abo fehlgeschlagen (optional): {e!r}")

            def on_battery(_char, data) -> None:
                if data:
                    self._battery(int(data[0]))

            # The ack tells whether the board is charging (newer firmware).
            def on_ack(_char, data) -> None:
                self._ack(bytes(data))

            try:
                await client.start_notify(TX_CHAR_UUID, on_ack)
            except Exception as e:
                self._log(f"Ack-Abo fehlgeschlagen (optional): {e!r}")

            # Battery: read once, then listen for notifications. The
            # subscription isn't guaranteed (older firmware, or Windows doesn't
            # release the service), so the poll loop reads it as well.
            await self._read_battery(client)
            try:
                await client.start_notify(BATTERY_CHAR_UUID, on_battery)
            except Exception:
                pass

            self._last_payload = None    # fresh session, nothing carried over
            self._last_anim = ""
            while not self._stop.is_set() and client.is_connected:
                await self._send_once(client)
                await self._read_battery(client)
                # Wait for the next poll -- or less, when the device asks for
                # data itself. Wait in small slices, so stop() takes effect
                # at once and a buddy change gets through quickly.
                refresh.clear()
                waited = 0.0
                while (waited < POLL_INTERVAL and not self._stop.is_set()
                       and not refresh.is_set()):
                    try:
                        await asyncio.wait_for(refresh.wait(), 1.0)
                    except asyncio.TimeoutError:
                        waited += 1.0
                        # The buddy changes far more often than the usage
                        # numbers. Such changes go out with the last usage,
                        # without reading it again.
                        if self._anim_changed():
                            await self._send_once(client, poll=False)
                        elif self._last_payload is None:
                            # This is where mirroring waits: without usage
                            # numbers no animation change goes out either.
                            self._log_change(
                                "anim_blocked",
                                f"Anim '{self._current_anim()}' wartet - "
                                "noch keine Usage-Daten zum Mitschicken")
            self._log(f"Sitzung beendet (stop={self._stop.is_set()}, "
                      f"is_connected={client.is_connected})")
        # Without a connection the battery level is unknown, not "as last
        # time" - a stale value would be worse than none.
        self._set(connected=False, battery=None, charging=None, usb=None)

    async def _read_battery(self, client) -> None:
        """Read the battery level. Without the service the value stays None -
        not an error, older firmware simply doesn't report it."""
        try:
            data = await client.read_gatt_char(BATTERY_CHAR_UUID)
        except Exception:
            return
        if data:
            self._battery(int(data[0]))

    def _ack(self, data: bytes) -> None:
        """Power state from the board's ack. Older firmware sends no such
        fields; then charging stays unknown and only the percentage shows."""
        try:
            d = json.loads(data.decode("utf-8", "replace"))
        except ValueError:
            return
        if not isinstance(d, dict) or "chg" not in d:
            return
        self._set(charging=bool(d.get("chg")), usb=bool(d.get("usb")))

    def _battery(self, pct: int) -> None:
        """Take a new battery level and pass it on only when it changed."""
        pct = max(0, min(100, int(pct)))
        with self._lock:
            if self._status.get("battery") == pct:
                return
            self._status["battery"] = pct
        if self._on_battery:
            try:
                self._on_battery(pct)
            except Exception:
                pass

    def _anim_changed(self) -> bool:
        if self._last_payload is None:
            return False            # no numbers yet -> nothing to add to
        try:
            return self._current_anim() != self._last_anim
        except Exception:
            return False

    def _current_anim(self) -> str:
        try:
            return str(self._anim_provider() or "")
        except Exception:
            return ""

    async def _send_once(self, client, poll: bool = True) -> None:
        import asyncio
        if poll or self._last_payload is None:
            payload, meta = await asyncio.to_thread(usage_from_statusline)
            if not payload:
                self._log_change("poll", "Noch keine Auslastung von Claude Code "
                                 f"({USAGE_FILE})")
                self._set(last_error=t("Noch keine Auslastung von Claude Code"))
                return
            self._log_change("poll", "Auslastung gelesen")
            self._last_payload = payload
            # Feed the limit watch.
            if self._on_usage and meta:
                try:
                    self._on_usage(meta)
                except Exception:
                    pass

        payload = dict(self._last_payload)
        anim = self._current_anim()
        payload["a"] = anim          # "" = the device decides itself
        prev_anim = self._last_anim
        self._last_anim = anim

        data = json.dumps(payload, separators=(",", ":")).encode()
        try:
            await client.write_gatt_char(RX_CHAR_UUID, data, response=False)
        except Exception as e:
            self._log(f"BLE-Write fehlgeschlagen ({len(data)} Bytes, "
                      f"a={anim!r}): {type(e).__name__}: {e!r}")
            raise
        self._set(last_send=time.time(), last_error=None)
        self._log_last.pop("anim_blocked", None)
        if poll:
            lim = payload.get("lim", "sw")
            werte = " / ".join(
                ([f"5h {payload['s']}%"] if "s" in lim else [])
                + ([f"Woche {payload['w']}%"] if "w" in lim else []))
            self._log(f"Gesendet (Poll, {len(data)} Bytes): "
                      f"{werte} a={anim!r}")
        else:
            self._log(f"Gesendet (Anim): {prev_anim!r} -> {anim!r}")


class UsageWatcher:
    """Feeds the limit watch from what Claude Code reported, with or without
    Clawdmeter hardware. Reading a small local file, so it can look often;
    it passes the numbers on when Claude Code reported something new, and
    every few minutes anyway so reset times are re-evaluated."""

    INTERVAL = 20.0         # seconds between two looks at the file
    RESEND = 300.0          # pass unchanged numbers on at least this often

    def __init__(self, on_usage, log=None, is_covered=None):
        self._on_usage = on_usage
        self._log = log or (lambda msg: None)
        # Kept for callers that still pass it; reading the file is cheap, so
        # running alongside the Clawdmeter link costs nothing.
        self._is_covered = is_covered or (lambda: False)
        self._thread = None
        self._stop = threading.Event()

    def start(self) -> bool:
        if self._thread and self._thread.is_alive():
            return True
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="usage-watcher")
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()

    def is_running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def _loop(self) -> None:
        last_at, last_sent = None, 0.0
        while not self._stop.is_set():
            try:
                _payload, meta = usage_from_statusline()
            except Exception:
                meta = {}
            now = time.time()
            if meta and (meta.get("at") != last_at or now - last_sent >= self.RESEND):
                last_at, last_sent = meta.get("at"), now
                try:
                    self._on_usage(meta)
                except Exception as exc:
                    self._log(f"UsageWatcher: {exc}")
            self._stop.wait(self.INTERVAL)


# --------------------------------------------------------------------------
# Standalone-Test:  python clawdmeter.py
# --------------------------------------------------------------------------

if __name__ == "__main__":
    def _p(msg):
        print(f"[{time.strftime('%H:%M:%S')}] {msg}")

    _p("Adresse suchen...")
    addr = discover_address()
    _p(f"Adresse: {addr}")
    _pl, _mt = usage_from_statusline()
    _p(f"Payload: {_pl}")
    _p(f"Meta:    {_mt}")

    link = ClawdmeterLink(log=_p)
    link.start()
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        link.stop()
