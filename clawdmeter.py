"""
Clawdmeter-Anbindung fuer den Claude Session Browser.

Ersetzt den separaten Clawdmeter-Daemon: der Session Browser pollt selbst
die Anthropic-API nach den Ratelimit-Headern und schickt die Werte per BLE
an das Geraet.

Protokoll (aus der Clawdmeter-Firmware):
  Service  4c41555a-4465-7669-6365-000000000001
    ...0002  write     -> JSON-Payload mit den Usage-Werten
    ...0003  read/notify
    ...0004  notify    -> Geraet bittet um frische Daten

Das Geraet muss einmalig ueber die Windows-Bluetooth-Einstellungen gekoppelt
werden (es ist zugleich eine BLE-HID-Tastatur). Danach findet dieses Modul
die Adresse selbst ueber die PnP-Tabelle.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

from i18n import t

DEVICE_NAME = "Clawdmeter"
SERVICE_UUID = "4c41555a-4465-7669-6365-000000000001"
RX_CHAR_UUID = "4c41555a-4465-7669-6365-000000000002"
# The board's reply to each payload. Since firmware v0.1.0-test.4 it carries
# the power state: {"ack":true,"chg":<charging>,"usb":<cable in>}.
TX_CHAR_UUID = "4c41555a-4465-7669-6365-000000000003"
REQ_CHAR_UUID = "4c41555a-4465-7669-6365-000000000004"
# Standard-Batteriedienst. Die Firmware haengt ihn ueber NimBLEs HID-Geraet
# mit an (ble_set_battery_level -> hid_dev->setBatteryLevel), also nichts
# Eigenes - jedes Werkzeug kann den Ladestand lesen.
BATTERY_CHAR_UUID = "00002a19-0000-1000-8000-00805f9b34fb"

API_URL = "https://api.anthropic.com/v1/messages"
API_HEADERS = {
    "anthropic-version": "2023-06-01",
    "anthropic-beta": "oauth-2025-04-20",
    "Content-Type": "application/json",
    "User-Agent": "claude-code/2.1.5",
}
API_BODY = {
    "model": "claude-haiku-4-5-20251001",
    "max_tokens": 1,
    "messages": [{"role": "user", "content": "hi"}],
}

POLL_INTERVAL = 60      # Sekunden zwischen zwei API-Abfragen
RETRY_INTERVAL = 15     # Obergrenze der Wartezeit nach einem Fehlschlag
# Erster Versuch kurz: ein BLE-Geraet, das gerade wirklich erreichbar ist,
# antwortet in wenigen Sekunden. Wartet man stattdessen 20 s in einen
# Fehlversuch hinein und legt danach 15 s Pause ein, vergehen bis zum
# zweiten Versuch mehr als 30 Sekunden - obwohl das Geraet vielleicht schon
# nach fuenf wieder da war. Deshalb kurz anklopfen und zuegig nachfassen.
CONNECT_TIMEOUT_FIRST = 8
CONNECT_TIMEOUT = 20    # Abbruch wenn das Geraet nicht antwortet
RETRY_BACKOFF = (2, 4, 8, 15)   # Wartezeit nach dem 1., 2., 3., n-ten Fehlschlag


# --------------------------------------------------------------------------
# Log-Datei
# --------------------------------------------------------------------------
# Ohne Protokoll sieht man nicht, warum das Geraet nicht mitzieht: jeder
# Fehler landete bisher nur in der Statuszeile und war beim naechsten Versuch
# ueberschrieben. Rotierend, damit die Datei nicht waechst.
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
    """Eine Zeile ins Clawdmeter-Log. Darf nie werfen."""
    try:
        _get_logger().info(msg)
    except Exception:
        pass


# Warum die letzte API-Abfrage nichts lieferte (fuers Log). Modulweit statt
# im Rueckgabewert, damit poll_usage_meta seine Signatur behaelt.
last_poll_error = ""


# --------------------------------------------------------------------------
# Token
# --------------------------------------------------------------------------

def _credential_candidates() -> list[Path]:
    if override := os.environ.get("CLAUDE_CREDENTIALS_PATH"):
        return [Path(override)]
    if config_dir := os.environ.get("CLAUDE_CONFIG_DIR"):
        return [Path(config_dir) / ".credentials.json"]
    home = Path.home()
    local = Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local"))
    roaming = Path(os.environ.get("APPDATA", home / "AppData" / "Roaming"))
    return [
        home / ".claude" / ".credentials.json",
        local / "Claude" / ".credentials.json",
        roaming / "Claude" / ".credentials.json",
    ]


def _extract_token(blob: str) -> str | None:
    blob = blob.strip()
    if not blob:
        return None
    try:
        data = json.loads(blob)
    except json.JSONDecodeError:
        data = None
    if isinstance(data, dict):
        tok = data.get("accessToken")
        if isinstance(tok, str) and tok.strip():
            return tok
        for v in data.values():
            if isinstance(v, dict):
                tok = v.get("accessToken")
                if isinstance(tok, str) and tok.strip():
                    return tok
    m = re.search(r'"accessToken"\s*:\s*"([^"]+)"', blob)
    if m:
        return m.group(1)
    return None


def read_token() -> str | None:
    """Liest den Claude-OAuth-Token aus der ersten gefundenen Credentials-Datei."""
    for path in _credential_candidates():
        try:
            tok = _extract_token(path.read_text(encoding="utf-8"))
        except OSError:
            continue
        if tok:
            return tok
    return None


# --------------------------------------------------------------------------
# API-Abfrage
# --------------------------------------------------------------------------

def _pct(value: str) -> int:
    try:
        return int(round(float(value) * 100))
    except (TypeError, ValueError):
        return 0


def _reset_epoch(reset_ts: str) -> float:
    """Reset-Header (Epoch-Sekunden) -> float. 0.0 wenn unlesbar."""
    try:
        return float(reset_ts)
    except (TypeError, ValueError):
        return 0.0


def _reset_minutes(reset_ts: str, now: float) -> int:
    """Reset-Header (Epoch-Sekunden) -> verbleibende Minuten."""
    ts = _reset_epoch(reset_ts)
    mins = (ts - now) / 60.0
    return int(round(mins)) if mins > 0 else 0


def usage_windows(has_5h: bool, has_7d: bool) -> str:
    """Welche Limit-Fenster das Konto hat: "sw", "w" oder "s".

    Anthropic hat das 5-Stunden-Fenster fuer manche Tarife gestrichen; solche
    Konten liefern nur noch 7d-Header. Das Kuerzel geht als "lim" ans Geraet
    und als "windows" an die Limit-Ueberwachung - beide richten ihre Anzeige
    danach, statt ein Fenster zu zeigen, das es nicht gibt."""
    return ("s" if has_5h else "") + ("w" if has_7d else "")


def poll_usage(token: str) -> dict | None:
    """Wie poll_usage_meta, aber nur der BLE-Payload."""
    payload, _meta = poll_usage_meta(token)
    return payload


def poll_usage_meta(token: str) -> tuple[dict | None, dict]:
    """Fragt die Ratelimit-Header bei der Anthropic-API ab.

    Schickt eine Mini-Anfrage (1 Token) -- die Antwort interessiert nicht,
    nur die Header. Gibt (BLE-Payload, Meta) zurueck; Payload ist None wenn
    die Abfrage fehlschlug.

    Meta traegt die rohen Reset-Zeitpunkte als Epoch. Der Payload kann die
    nicht liefern: der schickt dem Geraet nur noch verbleibende MINUTEN, und
    aus einer gerundeten Minutenzahl laesst sich kein stabiler Zeitpunkt
    zurueckrechnen -- fuer den Reset-Timer brauchen wir aber genau den."""
    global last_poll_error
    last_poll_error = ""
    headers = dict(API_HEADERS)
    headers["Authorization"] = f"Bearer {token}"
    body = json.dumps(API_BODY).encode()
    req = urllib.request.Request(API_URL, data=body, headers=headers,
                                 method="POST")
    http_status = 200
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            hdrs = resp.headers
    except urllib.error.HTTPError as e:
        # 429 & Co. liefern die Header trotzdem mit
        hdrs = e.headers
        http_status = e.code
        detail = ""
        try:
            detail = e.read(300).decode("utf-8", "replace").strip()
        except Exception:
            pass
        last_poll_error = f"HTTP {e.code}: {detail}"
        if e.code in (401, 403):
            return None, {}
    except Exception as e:
        last_poll_error = f"{type(e).__name__}: {e}"
        return None, {}

    def hdr(name: str, default: str = "") -> str:
        return hdrs.get(name) or default

    now = time.time()
    meta = {}
    has_5h = bool(hdr("anthropic-ratelimit-unified-5h-utilization"))
    has_7d = bool(hdr("anthropic-ratelimit-unified-7d-utilization"))
    if has_5h or has_7d:
        windows = usage_windows(has_5h, has_7d)
        # Ohne 5h-Fenster gibt es auch keinen 5h-Status; dann zaehlt der
        # Gesamtstatus (bzw. der des Wochenfensters).
        status = (hdr("anthropic-ratelimit-unified-5h-status", "unknown")
                  if has_5h else
                  hdr("anthropic-ratelimit-unified-status")
                  or hdr("anthropic-ratelimit-unified-7d-status", "unknown"))
        meta = {
            # 0.0 = dieses Fenster gibt es nicht
            "session_reset_at": _reset_epoch(
                hdr("anthropic-ratelimit-unified-5h-reset")) if has_5h else 0.0,
            "weekly_reset_at": _reset_epoch(
                hdr("anthropic-ratelimit-unified-7d-reset")) if has_7d else 0.0,
            "windows": windows,
        }
        payload = {
            "s": _pct(hdr("anthropic-ratelimit-unified-5h-utilization")),
            # -1 = "Fenster fehlt", nicht "laeuft gerade ab"
            "sr": (_reset_minutes(hdr("anthropic-ratelimit-unified-5h-reset"), now)
                   if has_5h else -1),
            "w": _pct(hdr("anthropic-ratelimit-unified-7d-utilization")),
            "wr": (_reset_minutes(hdr("anthropic-ratelimit-unified-7d-reset"), now)
                   if has_7d else -1),
            "st": status,
            "acct": "pro",
            "ok": True,
        }
        # Nur mitschicken, wenn ein Fenster fehlt: der uebliche Payload bleibt
        # unveraendert, und aeltere Firmware ignoriert das Feld ohnehin.
        if windows != "sw":
            payload["lim"] = windows
        # Dasselbe in der Schreibweise der Original-Firmware (Upstream
        # Clawdmeter): acct "week" = kein 5-Stunden-Limit. So versteht jede
        # der beiden Firmwares das Konto.
        if windows == "w":
            payload["acct"] = "week"
    elif hdr("anthropic-ratelimit-unified-overage-utilization"):
        meta = {
            "session_reset_at": _reset_epoch(
                hdr("anthropic-ratelimit-unified-overage-reset")),
            "weekly_reset_at": 0.0,
            "windows": "s",
        }
        payload = {
            "s": _pct(hdr("anthropic-ratelimit-unified-overage-utilization")),
            "sr": _reset_minutes(hdr("anthropic-ratelimit-unified-overage-reset"), now),
            "w": 0,
            "wr": 0,
            "st": hdr("anthropic-ratelimit-unified-status", "unknown"),
            "acct": "ent",
            "ok": True,
        }
    else:
        if not last_poll_error:
            last_poll_error = (f"HTTP {http_status}: keine "
                               "anthropic-ratelimit-unified-* Header")
        else:
            last_poll_error += " (keine Ratelimit-Header)"
        return None, {}

    # Uhrzeit fuers Display (lokale Wall-Clock als Epoch)
    payload["t"] = int(time.time()) + time.localtime().tm_gmtoff
    payload["tf"] = 24
    meta["session_pct"] = payload["s"]
    meta["weekly_pct"] = payload["w"]
    meta["status"] = payload["st"]
    meta["at"] = now
    return payload, meta


# --------------------------------------------------------------------------
# Geraeteadresse
# --------------------------------------------------------------------------

def _mac_from_instance_id(instance_id: str) -> str | None:
    # Gross-/Kleinschreibung variiert: PnP liefert "DEV_", die Registry "Dev_".
    m = re.search(r"DEV_([0-9A-Fa-f]{12})(?![0-9A-Fa-f])", instance_id,
                  re.IGNORECASE)
    if not m:
        return None
    h = m.group(1).upper()
    return ":".join(h[i:i + 2] for i in range(0, 12, 2))


# Kurz zwischenspeichern -- die Liste aendert sich praktisch nie.
_devices_cache: dict = {"at": 0.0, "value": []}
_DEVICES_TTL = 30.0

# Hier fuehrt Windows jedes gekoppelte BLE-Geraet mit Namen und Adresse.
_BTHLE_KEY = r"SYSTEM\CurrentControlSet\Enum\BTHLE"


def list_paired_devices(force: bool = False) -> list[dict]:
    """Alle in Windows gekoppelten BLE-Geraete: [{name, address}, ...].

    Liest die Registry direkt. Frueher lief das ueber PowerShell -- das
    riss aber jedes Mal ein Konsolenfenster auf, egal welche Flags gesetzt
    waren. Die Registry-Variante startet keinen Prozess und ist sofort da.

    Ein gekoppeltes UND verbundenes Geraet sendet keine Advertisements mehr,
    ein normaler BLE-Scan findet es also nicht -- Windows kennt es aber."""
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

                # Der Anzeigename haengt eine Ebene tiefer an der Instanz.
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


def _log_compare_text(msg: str) -> str:
    """What _log_change compares: the message without request ids."""
    return _REQUEST_ID.sub("req_*", msg)


# Als Funktionen, damit t() erst beim Melden uebersetzt - in der Sprache, die
# dann eingestellt ist, nicht in der vom Programmstart.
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
    """Lesbarer Grund fuer die Statuszeile.

    bleak legt bei fehlendem Bluetooth Meldung und Grund zusammen in die
    Exception. str(e) zeigt dann das rohe Tupel:
    ('Bluetooth radio is not powered on. ...', <...Reason.POWERED_OFF: 3>)
    """
    grund = getattr(getattr(e, "reason", None), "name", None)
    if grund in _BT_NICHT_VERFUEGBAR:
        return _BT_NICHT_VERFUEGBAR[grund]()
    if len(e.args) > 1 and isinstance(e.args[0], str):
        return e.args[0]
    return str(e) or type(e).__name__


def _ble_target(address: str):
    """Was BleakClient zum Verbinden bekommt.

    Mit einer blossen Adresse sucht bleak unter Windows das Geraet erst per
    Scan. Ein gekoppelter Clawdmeter haengt aber als HID-Tastatur schon an
    Windows - und ein verbundenes BLE-Geraet wirbt nicht mehr. Der Scan fand
    es dann nie ("Device ... was not found"), obwohl die Verbindung stand.
    Windows kann ein gekoppeltes Geraet auch direkt ueber die Adresse
    ansprechen; dafuer bekommt bleak ein BLEDevice mit der Adresse als Zahl
    und laesst den Scan weg. Faellt das weg (anderes System, andere bleak-
    Version), bleibt es bei der Adresse und damit beim Scan.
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
# Hintergrund-Link
# --------------------------------------------------------------------------

class ClawdmeterLink:
    """Haelt die BLE-Verbindung zum Clawdmeter und schickt zyklisch Updates.

    Laeuft in einem eigenen Thread mit eigener asyncio-Loop, damit die
    pywebview-GUI davon nichts mitbekommt."""

    def __init__(self, log=None, address_provider=None, on_usage=None,
                 anim_provider=None, on_battery=None):
        """address_provider: Funktion die die gewuenschte Geraeteadresse liefert
        (leer/None = automatisch suchen). Wird bei jedem Versuch neu gefragt,
        damit eine Aenderung in den Einstellungen sofort greift.

        on_usage: wird nach jeder erfolgreichen API-Abfrage mit dem Meta-Dict
        gerufen (siehe poll_usage_meta).

        anim_provider: liefert den Namen der Animation die das Geraet zeigen
        soll (= was der Desktop-Buddy gerade zeigt), oder "" wenn das Geraet
        selbst entscheiden soll. Wird oft gefragt, muss also billig sein."""
        self._log = log or file_log
        self._log_last = {}          # Schluessel -> letzte Meldung (Entprellung)
        self._address_provider = address_provider or (lambda: None)
        self._on_usage = on_usage
        self._anim_provider = anim_provider or (lambda: "")
        # Wird nur bei einer Aenderung gerufen, nicht bei jedem Nachlesen -
        # sonst haengt an jedem Poll eine Auswertung.
        self._on_battery = on_battery
        self._last_payload = None    # letzte API-Antwort, fuer Anim-Updates
        self._last_anim = ""         # "" = nichts vorgegeben, wie beim Geraet
        # Naechster Verbindungsaufbau liest die Dienste vom Geraet statt aus
        # dem Windows-Zwischenspeicher (siehe _session).
        self._fresh_services = False
        self._thread = None
        self._stop = threading.Event()
        self._status = {"connected": False, "last_send": None,
                        "last_error": None, "address": None,
                        "battery": None,   # Ladestand in %, None = unbekannt
                        "charging": None,  # laedt gerade? None = Firmware sagt es nicht
                        "usb": None,       # Kabel steckt? None = unbekannt
                        "attempt": 0}      # laufender Verbindungsversuch
        self._lock = threading.Lock()
        # Bricht eine laufende Wartezeit ab ("Jetzt verbinden").
        self._wake = threading.Event()

    # -- oeffentliche API --------------------------------------------------

    def reconnect(self) -> bool:
        """Sofort einen neuen Verbindungsversuch anstossen.

        Laeuft der Thread schon, wird nur die Wartezeit abgekuerzt - ein
        Neustart waere unnoetig und wuerde eine gerade aufgebaute Verbindung
        wegwerfen. Laeuft er nicht, wird er gestartet.
        """
        if self._thread and self._thread.is_alive() and not self._stop.is_set():
            self._wake.set()
            return True
        return self.start()

    def start(self) -> bool:
        old = self._thread
        if old and old.is_alive():
            if not self._stop.is_set():
                return True          # laeuft schon
            # Ein stop() ist noch im Gange: kurz auf das Ende warten, damit
            # nicht zwei Threads parallel auf dasselbe Geraet zugreifen.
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
        """Nur loggen, wenn sich die Meldung fuer diesen Schluessel aendert -
        sonst schreibt eine Schleife alle paar Sekunden dieselbe Zeile."""
        same = _log_compare_text(msg)
        if self._log_last.get(key) == same:
            return
        self._log_last[key] = same
        self._log(msg)

    async def _sleep(self, seconds: float) -> None:
        """Wartet, bricht aber sofort ab wenn stop() oder reconnect() kam."""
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
                # Sauber beendete Sitzung (Geraet weg / abgeschaltet):
                # kurz warten, damit kein Reconnect-Karussell entsteht.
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

        # Beim ersten Anlauf kurz anklopfen, danach laenger Geduld haben.
        with self._lock:
            erster = int(self._status.get("attempt") or 1) <= 1
        timeout = CONNECT_TIMEOUT_FIRST if erster else CONNECT_TIMEOUT
        # Windows merkt sich die Dienste eines gekoppelten Geraets. Kommt das
        # Geraet nach einem Neustart wieder, steht in dieser Liste mitunter
        # der Clawdmeter-Dienst (noch) nicht. Die Firmware meldet Windows
        # deshalb nach jedem Start "Dienste geaendert"; bis Windows neu
        # gelesen hat, vergehen ein paar Sekunden. Nach einer Liste ohne den
        # Dienst wird darum einmal gleich wieder verbunden und dabei direkt
        # am Geraet gelesen, statt die volle Wartezeit abzusitzen. (Das
        # frische Lesen allein behebt eine haengende Windows-Liste nicht -
        # mit alter Firmware bleibt sie unvollstaendig.)
        frisch = self._fresh_services
        self._log(f"Verbinde mit {address} (timeout {timeout}s"
                  f"{', Dienste frisch lesen' if frisch else ''})")
        async with BleakClient(
                _ble_target(address), timeout=timeout,
                winrt={"use_cached_services": False} if frisch else {},
        ) as client:
            # Fehlt der Service, hat das mehrere moegliche Gruende: Windows
            # hat eine veraltete Liste geliefert (siehe oben), falsches Geraet
            # gewaehlt -- oder das Geraet haengt schon an einem anderen
            # Programm. Nichts davon ist ein Grund aufzugeben, aber ein
            # Schreibversuch waere zwecklos.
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
                # Refresh-Kanal ist optional, der Poll-Loop reicht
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

            # Ladestand: einmal lesen, danach auf Meldungen horchen. Das
            # Abonnement ist nicht garantiert (aeltere Firmware, oder Windows
            # gibt den Dienst nicht frei), deshalb wird im Poll-Loop zusaetzlich
            # nachgelesen.
            await self._read_battery(client)
            try:
                await client.start_notify(BATTERY_CHAR_UUID, on_battery)
            except Exception:
                pass

            self._last_payload = None    # frische Sitzung, nichts zwischenlagern
            self._last_anim = ""
            while not self._stop.is_set() and client.is_connected:
                await self._send_once(client)
                await self._read_battery(client)
                # Auf den naechsten Poll warten -- oder frueher, wenn das
                # Geraet selbst um Daten bittet.
                # In kleinen Scheiben warten, damit stop() sofort greift und
                # damit ein Buddy-Wechsel schnell durchkommt.
                refresh.clear()
                waited = 0.0
                while (waited < POLL_INTERVAL and not self._stop.is_set()
                       and not refresh.is_set()):
                    try:
                        await asyncio.wait_for(refresh.wait(), 1.0)
                    except asyncio.TimeoutError:
                        waited += 1.0
                        # Der Buddy wechselt viel haeufiger als die Nutzungs-
                        # zahlen. Solche Wechsel gehen ohne neue API-Abfrage
                        # raus -- sonst wuerde jedes Blinzeln einen echten
                        # Request kosten.
                        if self._anim_changed():
                            await self._send_once(client, poll=False)
                        elif self._last_payload is None:
                            # Genau hier haengt das Spiegeln: ohne eine
                            # geglueckte API-Abfrage geht auch kein
                            # Animationswechsel raus.
                            self._log_change(
                                "anim_blocked",
                                f"Anim '{self._current_anim()}' wartet - "
                                "noch keine Usage-Daten zum Mitschicken")
            self._log(f"Sitzung beendet (stop={self._stop.is_set()}, "
                      f"is_connected={client.is_connected})")
        # Ohne Verbindung ist der Ladestand unbekannt, nicht "wie zuletzt" -
        # ein stehengebliebener Wert waere schlimmer als gar keiner.
        self._set(connected=False, battery=None, charging=None, usb=None)

    async def _read_battery(self, client) -> None:
        """Ladestand lesen. Fehlt der Dienst, bleibt der Wert None - das ist
        kein Fehlerfall, aeltere Firmware meldet ihn schlicht nicht."""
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
        """Neuen Ladestand uebernehmen und nur bei Aenderung weitermelden."""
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
            return False            # noch keine Zahlen -> nichts zu ergaenzen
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
            token = read_token()
            if not token:
                self._log_change("poll", "Kein Claude-Token gefunden in "
                                 f"{[str(p) for p in _credential_candidates()]}")
                self._set(last_error=t("Kein Claude-Token gefunden"))
                return
            payload, meta = await asyncio.to_thread(poll_usage_meta, token)
            if not payload:
                self._log_change("poll", "API-Abfrage fehlgeschlagen: "
                                 f"{last_poll_error or 'unbekannt'}")
                self._set(last_error=t("API-Abfrage fehlgeschlagen"))
                return
            self._log_change("poll", "API-Abfrage ok")
            self._last_payload = payload
            # Die Limit-Ueberwachung mitfuettern, damit sie nicht dieselben
            # Header ein zweites Mal abfragen muss.
            if self._on_usage and meta:
                try:
                    self._on_usage(meta)
                except Exception:
                    pass

        payload = dict(self._last_payload)
        anim = self._current_anim()
        payload["a"] = anim          # "" = Geraet entscheidet selbst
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
    """Haelt die Ratelimit-Werte aktuell, auch ohne Clawdmeter-Hardware.

    Der ClawdmeterLink fragt die Header nur ab solange eine BLE-Verbindung
    steht. Fuer die Limit-Benachrichtigungen brauchen wir die Werte aber
    unabhaengig davon, also pollt dieser Thread selbst -- allerdings nur
    wenn `is_covered()` False meldet, sonst wuerden zwei Poller dieselben
    Header holen und jeder Aufruf kostet echte Requests.

    Bewusst traege getaktet: den genauen Reset-Zeitpunkt liefert die API als
    Zeitstempel mit, den Rest erledigt ein Timer. Haeufiges Pollen wuerde
    daran nichts verbessern.
    """

    INTERVAL = 300.0        # 5 Minuten
    RETRY_INTERVAL = 60.0   # nach Fehlschlag frueher nochmal

    def __init__(self, on_usage, log=None, is_covered=None):
        self._on_usage = on_usage
        self._log = log or (lambda msg: None)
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
        while not self._stop.is_set():
            delay = self.INTERVAL
            if not self._is_covered():
                token = read_token()
                if token:
                    try:
                        _payload, meta = poll_usage_meta(token)
                    except Exception:
                        meta = {}
                    if meta:
                        try:
                            self._on_usage(meta)
                        except Exception as exc:
                            self._log(f"UsageWatcher: {exc}")
                    else:
                        delay = self.RETRY_INTERVAL
                else:
                    delay = self.RETRY_INTERVAL
            # In Scheiben warten, damit stop() sofort greift.
            waited = 0.0
            while waited < delay and not self._stop.is_set():
                self._stop.wait(1.0)
                waited += 1.0


# --------------------------------------------------------------------------
# Standalone-Test:  python clawdmeter.py
# --------------------------------------------------------------------------

if __name__ == "__main__":
    def _p(msg):
        print(f"[{time.strftime('%H:%M:%S')}] {msg}")

    _p("Adresse suchen...")
    addr = discover_address()
    _p(f"Adresse: {addr}")
    _p("Token lesen...")
    tok = read_token()
    _p("Token: " + ("gefunden" if tok else "NICHT gefunden"))
    if tok:
        _p("API abfragen...")
        _pl, _mt = poll_usage_meta(tok)
        _p(f"Payload: {_pl}")
        _p(f"Meta:    {_mt}")

    link = ClawdmeterLink(log=_p)
    link.start()
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        link.stop()
