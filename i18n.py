# -*- coding: utf-8 -*-
"""German and English for the Claude Session Browser.

The German sentence is the key:

    t("Mit Windows starten")            -> "Start with Windows"
    t("Noch {pct}% Akku", pct=12)       -> "Battery at {pct}%" -> "Battery at 12%"

Where a translation is missing, the German sentence comes back, so the
interface always stays usable, also while the table is still growing.

Python and JavaScript share the table: `js_payload()` hands it to the interface
at start-up, `set_lang()` sends it again when the language is switched.
"""

import ctypes
import json
import re

# Languages there are. Everything else falls back to English.
LANGS = ("de", "en")

_lang = "de"

# Placeholders like {name} - for the check in tools/check_i18n.py
_PLACEHOLDER = re.compile(r"\{(\w+)\}")


# --------------------------------------------------------------------------- #
#  System language
# --------------------------------------------------------------------------- #
def detect_system_lang():
    """German if the Windows display language is German - English otherwise.

    GetUserDefaultUILanguage() returns a LANGID; its lower 10 bits are the
    primary language, 0x07 means German. That covers every variant (de-DE,
    de-AT, de-CH) without listing them.
    """
    try:
        langid = ctypes.windll.kernel32.GetUserDefaultUILanguage()
        return "de" if (langid & 0x3FF) == 0x07 else "en"
    except Exception:
        # Not Windows, or the API isn't available: English is the safer
        # assumption, German would be the special case.
        return "en"


def resolve(setting):
    """Setting value ('auto' | 'de' | 'en') -> the language actually used."""
    if setting in LANGS:
        return setting
    return detect_system_lang()


# --------------------------------------------------------------------------- #
#  Switching and translating
# --------------------------------------------------------------------------- #
def set_lang(setting):
    """Set the language. Also takes 'auto' and resolves it."""
    global _lang
    _lang = resolve(setting)
    return _lang


def current():
    return _lang


def table(lang=None):
    """The table of the active language. Empty for German - there the key already is the finished sentence.
    """
    return TRANSLATIONS.get(lang or _lang) or {}


def t(text, **vars):
    """Translates and fills in placeholders.

    The placeholders stay part of the key, so the English word order is free:
    "Frei in {mins} Minuten" can become "{mins} minutes to go" without the code
    noticing.
    """
    out = TRANSLATIONS.get(_lang, {}).get(text, text)
    if vars:
        try:
            return out.format(**vars)
        except (KeyError, IndexError, ValueError):
            # A broken translation must not take the app down. Better the
            # German sentence than an exception in the middle of the tray menu.
            try:
                return text.format(**vars)
            except Exception:
                return text
    return out


def js_payload(setting=None):
    """Language + table as JSON for the interface."""
    lang = resolve(setting) if setting is not None else _lang
    return json.dumps({"lang": lang, "table": TRANSLATIONS.get(lang) or {}},
                      ensure_ascii=False)


def placeholders(text):
    """The set of placeholder names in a sentence - for the check."""
    return set(_PLACEHOLDER.findall(text or ""))


# --------------------------------------------------------------------------- #
#  The table
# --------------------------------------------------------------------------- #
# German needs no entry: the key is the German sentence.
#
# Rules for new entries:
#   - natural English, not word for word
#   - terms as Claude Code uses them: a session stays a session
#   - placeholders must be the same on both sides ({pct} stays {pct})
#   - names stay: Clawd, Buddy, Clawdmeter, Claude Session Browser
TRANSLATIONS = {
    "en": {
        # ---- Dates and times ---------------------------------------------
        "heute {zeit}": "today {zeit}",
        "gestern {zeit}": "yesterday {zeit}",
        "vor {tage} Tagen": "{tage} days ago",
        # In English the month comes first. Without a locale set, %b gives the
        # English abbreviations (Jul, Aug …), exactly right here.
        "%d.%m.%Y": "%b %d, %Y",

        # ---- Monitors ----------------------------------------------------
        "Primär": "Primary",
        "Monitor {nr}": "Display {nr}",

        # ---- Starting a session ------------------------------------------
        "Ungültige Session-ID.": "Invalid session ID.",
        "Unsicherer claude_cmd-Wert.": "Unsafe value for claude_cmd.",
        "Windows Terminal (wt) nicht gefunden.":
            "Windows Terminal (wt) not found.",

        # ---- Tray and notifications ------------------------------------
        "Öffnen": "Open",
        "Beenden": "Quit",
        "Dein Claude-Limit ist zurück – weitermachen!":
            "Your Claude limit is back – carry on!",
        "Dein Claude-Limit ist zurückgesetzt": "Your Claude limit has reset",
        "Du kannst weitermachen": "You're good to go",
        "Clawdmeter hat nur noch {pct}% Akku":
            "Clawdmeter is down to {pct}% battery",
        "{pct}% deines Wochenlimits verbraucht. "
        "Zurückgesetzt in {dauer}.":
            "{pct}% of your weekly limit used. Resets in {dauer}.",
        "{pct}% deines 5-Stunden-Limits verbraucht. "
        "Zurückgesetzt um {when} – in {mins} Minuten.":
            "{pct}% of your 5-hour limit used. "
            "Resets at {when} – in {mins} minutes.",

        # ---- Update ------------------------------------------------------
        "Update läuft bereits.": "An update is already running.",
        "Installer-Download unvollständig.":
            "The installer download is incomplete.",
        "Heruntergeladener Installer ist keine gültige .exe.":
            "The downloaded installer is not a valid .exe.",
        "Heruntergeladene Datei ist keine gültige .exe.":
            "The downloaded file is not a valid .exe.",
        "Ungültiger SHA-256 im Server-Manifest.":
            "Invalid SHA-256 in the server manifest.",
        "Integritäts-Prüfung fehlgeschlagen "
        "(SHA-256). Update abgebrochen.":
            "Integrity check failed (SHA-256). Update canceled.",
        "Integritäts-Prüfung fehlgeschlagen "
        "(SHA-256 stimmt nicht). Update abgebrochen.":
            "Integrity check failed (SHA-256 mismatch). Update canceled.",
        "Kein Internet / Repo nicht erreichbar.":
            "No connection, or the repository is unreachable.",
        "Download unvollständig – bitte erneut versuchen.":
            "The download is incomplete – please try again.",

        # ---- Interface (translated in blocks) --------------------------
        "(erkennt Terminal +":
            "(detects terminal +",
        "(ohne Titel)":
            "(untitled)",
        "(unbekannt)":
            "(unknown)",
        ") laufen, verstecken. Standardmäßig aus – aktiviere es nur, wenn dich diese Sessions stören.":
            ") running, hide them. Off by default – only turn it on if these sessions bother you.",
        "+ Ordner der gewählten Session ausblenden":
            "+ hide the folder of the selected session",
        "0%":
            "0%",
        "Ab wie viel Prozent des Limits gewarnt wird.":
            "The percentage of the limit at which you get warned.",
        "Ab wie viel Restladung gewarnt wird.":
            "The remaining battery level at which you get warned.",
        "Abbrechen":
            "Cancel",
        "Akku-Warnung ab {v}%":
            "Battery warning below {v}%",
        "Aktivieren":
            "Enable",
        "Aktualisieren":
            "Refresh",
        "Aktuell bei":
            "Currently at",
        "Anbindung aktiv":
            "Connection active",
        "Anzahl ausgetauschter Nachrichten – gute Anhaltszahl für den Umfang.":
            "Number of messages exchanged – a good indicator of the session's size.",
        "App jetzt komplett beenden":
            "Quit the app completely now",
        "Aus offenen Fenstern wählen…":
            "Choose from open windows…",
        "Auslastung":
            "Usage",
        "Aussehen":
            "Appearance",
        "Auto":
            "Auto",
        "Automatisch erzeugte Kurzbeschreibung der Session – oder dein selbst vergebener Name.":
            "Automatically generated short description of the session – or the name you gave it yourself.",
        "Autostart an ✓":
            "Start with Windows on ✓",
        "Autostart aus":
            "Start with Windows off",
        "Autostart konnte nicht gesetzt werden":
            "Couldn't set startup",
        "Bei Limit-Reset benachrichtigen":
            "Notify on limit reset",
        "Buddy":
            "Buddy",
        "Buddy an ✓":
            "Buddy on ✓",
        "Buddy aus":
            "Buddy off",
        "Buddy platzieren…":
            "Place Buddy…",
        "Buddy zeigt: {name}":
            "Buddy is showing: {name}",
        "Buddy: Überraschung!":
            "Buddy: surprise!",
        "C:\\Users\\...":
            "C:\\Users\\...",
        "Cam-Name":
            "Camera name",
        "Claude":
            "Claude",
        "Claude Session Browser":
            "Claude Session Browser",
        "Claude-Befehl":
            "Claude command",
        "Claude-Buddy":
            "Claude Buddy",
        "Clawd-Buddy spiegeln":
            "Mirror Clawd Buddy",
        "Clawdmeter":
            "Clawdmeter",
        "Clawdmeter an ✓":
            "Clawdmeter on ✓",
        "Clawdmeter aus":
            "Clawdmeter off",
        "Das Arbeitsverzeichnis, in dem die Session gestartet wurde.":
            "The working directory the session was started in.",
        "Das Gerät und seine Firmware stammen von Hermann Björgvin. Für Verbrauch und Akku reicht seine Firmware — der Session Browser bringt nur die Anbindung für Windows mit.":
            "The device and its firmware come from Hermann Björgvin. For usage and battery his firmware is all you need — the Session Browser only adds the Windows connection.",
        "Clawdmeter-Firmware, Fork":
            "Clawdmeter firmware, fork",
        "Hermanns Firmware sucht sich die Animation nach Verbrauchsgeschwindigkeit aus. Damit das Gerät zeigt, was Claude gerade macht, muss dieser Fork darauf laufen — Branch csb-buddy-eigen.":
            "Hermann's firmware picks its animation from how fast your quota is burning. For the device to show what Claude is doing, it needs this fork on it — branch csb-buddy-eigen.",
        "Das Gerät zeigt dieselbe Animation wie dein Clawd-Buddy auf dem Desktop — statt selbst eine nach Auslastung zu wählen. Braucht einen eingeschalteten Buddy.":
            "The device shows the same animation as your Clawd Buddy on the desktop — instead of picking one based on usage itself. Needs Buddy to be turned on.",
        "Das siehst du für jede Session. Alle Spalten kannst du in den Einstellungen ein-/ausblenden und die Reihenfolge ändern.":
            "You'll see this for every session. You can show/hide any column and change the order in the settings.",
        "Deckkraft":
            "Opacity",
        "Dein":
            "Your",
        "Dein Browser für alle lokalen Claude-Code-Sessions – durchsuchen, einfärben und per Klick wieder einsteigen. Lass uns kurz einrichten – dauert nur eine Minute.":
            "Your browser for all your local Claude Code sessions – search, color-code, and jump back in with a click. Let's set things up – it only takes a minute.",
        "Deine Einstellungen, Farben und Titel bleiben dabei vollständig erhalten.":
            "Your settings, colors, and titles stay fully intact.",
        "Deine allererste Nachricht der Session (standardmäßig ausgeblendet).":
            "The very first message of the session (hidden by default).",
        "Der Buddy erscheint nur, wenn das gewählte Fenster gerade im Vordergrund ist.":
            "Buddy only shows up when the selected window is in the foreground.",
        "Der Buddy ist aus. Schalte ihn oben ein, dann kannst du festlegen, wann und wo er erscheint.":
            "Buddy is off. Turn him on above to choose when and where he shows up.",
        "Der Buddy kann immer da sein oder nur wenn ein bestimmtes Programm gerade im Vordergrund ist – z.B. nur wenn Claude Code im Terminal läuft.":
            "Buddy can always be around, or only show up when a specific program is in the foreground – for example, only while Claude Code is running in the terminal.",
        "Details ansehen":
            "View details",
        "Deutsch":
            "German",
        "Die Akzentfarbe der Oberfläche. Du kannst sie später jederzeit in den Einstellungen ändern.":
            "The accent color of the interface. You can change it anytime later in settings.",
        "wartet auf Claude": "waiting for Claude",
        "wartet auf Fenster": "waiting for window",
        "Das X beendet die App jetzt wirklich – Buddy, Clawdmeter und Benachrichtigungen laufen dann nicht mehr.":
            "The X really does close the app now — the buddy, the Clawdmeter and "
            "notifications all stop with it.",
        "Ohne Vorwarnung merkst du es erst bei 100 % – dann ist es zum Reagieren zu spät.":
            "With no early warning you only notice at 100%, and by then it is too "
            "late to do anything about it.",
        "Die App startet automatisch nach dem Anmelden – praktisch damit der Buddy und der Tray-Modus sofort verfügbar sind. Registry-Eintrag unter HKCU\\Run.":
            "The app starts automatically when you log in – handy so Buddy and tray mode are ready right away. Registry entry under HKCU\\Run.",
        "Die Spalten":
            "The columns",
        "Die wichtigsten Handgriffe – der Rest ergibt sich beim Ausprobieren.":
            "The essentials – you'll figure out the rest as you go.",
        "Diese App – Quelltext und Releases auf GitHub.":
            "This app – source code and releases on GitHub.",
        "Doppelklick":
            "Double-click",
        "Durchsuchen…":
            "Browse…",
        "Ecken/Kanten per Schnellwahl (auf jedem Monitor) oder „Buddy platzieren…\" für freies Ziehen mit Raster.":
            "Corners/edges via quick-select (on any monitor), or \"Place Buddy…\" for free dragging with grid snapping.",
        "Ein winziger animierter Clawd (20×20 Pixel) schwebt auf dem Desktop und zeigt, was gerade passiert – schreibt Claude gerade Code, denkt er nach, wurde ein Limit erreicht? Standardmäßig taucht er nur auf wenn Claude Code läuft, blendet sich weich rein und wieder aus.":
            "A tiny animated Clawd (20×20 pixels) floats on your desktop and shows what's happening right now – is Claude writing code, thinking, or did it hit a limit? By default it only shows up while Claude Code is running, fading smoothly in and out.",
        "Ein winziger animierter Clawd (20×20 Pixel) schwebt auf dem Desktop – frameless, immer im Vordergrund. Zieh ihn mit der Maus wohin du magst. Rechts- oder Doppelklick schickt ihn kurz weg – er kommt beim nächsten neuen Claude-Terminal von selbst zurück.":
            "A tiny animated Clawd (20×20 pixels) floats on your desktop – frameless, always on top. Drag it with your mouse wherever you like. Right-click or double-click sends it away for a bit – it comes back on its own with the next new Claude terminal.",
        "Eingabeaufforderung (cmd)":
            "Command Prompt (cmd)",
        "Einstellungen":
            "Settings",
        "English":
            "English",
        "Enter":
            "Enter",
        "Erst im Tab „Sessions\" eine Session auswählen.":
            "First select a session in the \"Sessions\" tab.",
        "Erste Frage":
            "First question",
        "F11":
            "F11",
        "F2":
            "F2",
        "Farbe":
            "Color",
        "Farbe der Session festlegen":
            "Set session color",
        "Farbe für Buttons, Auswahl und Hervorhebungen.":
            "Color for buttons, selections, and highlights.",
        "Farbe für diese Session":
            "Color for this session",
        "Fast geschafft":
            "Almost there",
        "Fenster auswählen":
            "Select window",
        "Filtert live nach Titel, Ordner, ID oder erster Frage – auch mit mehreren Wörtern.":
            "Filters live by title, folder, ID, or first question – works with multiple words too.",
        "Gerät":
            "Device",
        "Gerät gewählt ✓":
            "Device selected ✓",
        "Gerät spiegelt den Clawd-Buddy ✓":
            "Device mirrors the Clawd Buddy ✓",
        "Gerät wird automatisch gesucht":
            "Automatically searching for a device",
        "Gerät wählt wieder selbst":
            "Device picks automatically again",
        "Geräte neu suchen":
            "Search for devices again",
        "Grundton der Oberfläche – Flächen, Zeilen und Ränder werden daraus abgeleitet.":
            "Base tone of the interface – surfaces, rows, and borders are derived from it.",
        "Größe":
            "Size",
        "Größe 40–200 px, Deckkraft, optionaler Rahmen in deiner Wunschfarbe.":
            "Size 40–200 px, opacity, optional border in the color of your choice.",
        "Größe und Deckkraft ändern sich sofort. Für die Position wähle eine Ecke oder Kante – oder ziehe den Buddy per „Platzieren\" frei hin (Bewegung rastet aufs Raster und schnappt am Bildschirmrand).":
            "Size and opacity change instantly. For position, pick a corner or edge – or drag Buddy freely with \"Place\" (movement snaps to the grid and to the screen edge).",
        "Heimatordner ausblenden":
            "Hide home folder",
        "ID":
            "ID",
        "Im Hintergrund weiterlaufen":
            "Keep running in the background",
        "Immer sichtbar":
            "Always visible",
        "In Session einsteigen":
            "Jump into session",
        "Interne ID (standardmäßig ausgeblendet). Praktisch zum Suchen.":
            "Internal ID (hidden by default). Handy for searching.",
        "Jetzt installieren":
            "Install now",
        "Jetzt verbinden":
            "Connect now",
        "Kein Sessions-Ordner gefunden":
            "No sessions folder found",
        "Keine":
            "None",
        "Keine Fenster gefunden.":
            "No windows found.",
        "Keine Sessions":
            "No sessions",
        "Kurz „Überraschung\" zeigen":
            "Show \"surprise\" briefly",
        "Lege ihn unter „Einstellungen“ fest.":
            "Set it under \"Settings\".",
        "Limit-Benachrichtigung an ✓":
            "Limit notification on ✓",
        "Limit-Benachrichtigung aus":
            "Limit notification off",
        "Lädt herunter…":
            "Downloading…",
        "Meldet sich einmal pro Limit-Fenster, sobald die Auslastung die Schwelle erreicht – zusammen mit der Angabe, wann es wieder freigeht: Uhrzeit beim 5-Stunden-Limit, verbleibende Zeit beim Wochenlimit.":
            "Pings you once per limit window as soon as usage hits the threshold – along with when it frees up again: the time of day for the 5-hour limit, the time left for the weekly one.",
        "Meldet sich einmal, sobald der Akku des Geräts unter die Schwelle fällt. Erst nach dem Laden wieder.":
            "Pings you once when the device's battery drops below the threshold. Won't again until it's charged.",
        "Mit Windows starten":
            "Start with Windows",
        "Nach Updates suchen":
            "Check for updates",
        "Nachrichten":
            "Messages",
        "Neu: Dein Clawd-Buddy ✨":
            "New: Your Clawd Buddy ✨",
        "Neuer Titel":
            "New title",
        "Nichts gefunden.":
            "Nothing found.",
        "Normalerweise wählt der Buddy die Animation automatisch nach dem, was in deinen Sessions passiert. Klick eine Animation an, um sie kurz auf dem echten Buddy vorzuspielen.":
            "Normally Buddy picks the animation automatically based on what's happening in your sessions. Click an animation to preview it briefly on the real Buddy.",
        "Nur wenn Claude Code läuft":
            "Only while Claude Code is running",
        "Nur wenn dieses Fenster vorne ist:":
            "Only when this window is in front:",
        "Ordner":
            "Folder",
        "Party-Modus (nur Tanz)":
            "Party mode (dance only)",
        "Passt zu jedem Fenster, dessen Titel den eingegebenen Text enthält (Groß-/Kleinschreibung egal).":
            "Matches any window whose title contains the text you enter (case doesn't matter).",
        "Pfad/Name der Claude-CLI (Standard: claude).":
            "Path/name of the Claude CLI (default: claude).",
        "Platzieren":
            "Place",
        "Quelltext, Fehler melden, Änderungen nachlesen.":
            "Source code, report bugs, check out what's changed.",
        "Rahmen":
            "Frame",
        "Rechtsklick":
            "Right-click",
        "Rechtsklick oder Doppelklick auf den Buddy schickt ihn kurz weg – ausgeschaltet wird er dadurch nicht. Beim nächsten neuen Claude-Terminal ist er wieder da.":
            "Right-click or double-click on Buddy sends him away for a bit – that doesn't turn him off. He'll be back with the next new Claude terminal.",
        "Schickt deine Claude-Auslastung per Bluetooth an ein Clawdmeter-Gerät. Das Gerät muss einmalig in den Windows-Bluetooth-Einstellungen gekoppelt werden.":
            "Sends your Claude usage over Bluetooth to a Clawdmeter device. The device needs to be paired once in Windows Bluetooth settings.",
        "Schnellwahl":
            "Quick pick",
        "Schwelle für die Akku-Warnung":
            "Threshold for the battery warning",
        "Schwelle für die Vorwarnung":
            "Threshold for the early warning",
        "Session umbenennen – der Titel bleibt dauerhaft dein eigener.":
            "Rename session – the title stays yours for good.",
        "Session-ID":
            "Session ID",
        "Session-ID in die Zwischenablage kopieren":
            "Copy session ID to clipboard",
        "Session-ID kopiert ✓":
            "Session ID copied ✓",
        "Sessions":
            "Sessions",
        "Sessions in diesen Ordnern werden komplett ausgeblendet.":
            "Sessions in these folders are hidden completely.",
        "Sessions, die direkt in deinem Benutzerordner (":
            "Sessions located directly in your user folder (",
        "So geht's schnell":
            "Here's the fast way",
        "Speichern":
            "Save",
        "Später":
            "Later",
        "Standard-Titel":
            "Default title",
        "Standard-Titel wiederhergestellt":
            "Default title restored",
        "Suche":
            "Search",
        "Suche nach Titel, Ordner, Inhalt …":
            "Search by title, folder, content…",
        "Tab „Buddy\" → Toggle „An\". Beim ersten Mal steht er in der Bildschirmmitte.":
            "\"Buddy\" tab → toggle \"On\". The first time, he'll appear in the center of the screen.",
        "Titel":
            "Title",
        "Titel ändern":
            "Change title",
        "Titel ändern (F2)":
            "Change title (F2)",
        "Umbenennung rückgängig – zeigt wieder den automatisch erzeugten Titel":
            "Undo rename – shows the auto-generated title again",
        "Update fehlgeschlagen: {grund}":
            "Update failed: {grund}",
        "Update konnte nicht übernommen werden – bitte manuell installieren":
            "Update couldn't be applied – please install manually",
        "Update verfügbar":
            "Update available",
        "Verbindungen":
            "Connections",
        "Verhalten":
            "Behavior",
        "Verlauf":
            "History",
        "Vollbild an/aus.":
            "Toggle fullscreen.",
        "Vorwarnen bevor das Limit voll ist":
            "Give a heads-up before the limit is reached",
        "Vorwarnung an ✓":
            "Early warning on ✓",
        "Vorwarnung aus":
            "Early warning off",
        "Wann du zuletzt mit der Session gearbeitet hast (heute / gestern / Datum).":
            "When you last worked on the session (today / yesterday / date).",
        "Warnen wenn der Akku zur Neige geht":
            "Warn when the battery is running low",
        "Warnschwelle: {v}%":
            "Warning threshold: {v}%",
        "Weiter":
            "Next",
        "Welche Spalten in der Tabelle erscheinen und in welcher Reihenfolge.":
            "Which columns appear in the table and in what order.",
        "Welches gekoppelte Gerät benutzt wird.":
            "Which paired device is used.",
        "Wenn aktiv, versteckt der X-Button die App nur (Icon im System-Tray unten rechts, Klick öffnet sie wieder).":
            "When enabled, the X button just hides the app (icon in the system tray at the bottom right, click it to bring it back).",
        "Wie eine Session gestartet wird.":
            "How a session gets started.",
        "Wie viel von deinen Limits verbraucht ist. Aktualisiert sich von selbst.":
            "How much of your limits you've used up. Updates on its own.",
        "Willkommen 👋":
            "Welcome 👋",
        "Windows Terminal":
            "Windows Terminal",
        "Windows-Systembenachrichtigung wenn dein Claude-Limit sich zurückgesetzt hat und du wieder loslegen kannst. Braucht den System-Tray aktiv.":
            "Windows system notification when your Claude limit has reset and you can get going again. Needs the system tray enabled.",
        "Wird geladen…":
            "Loading…",
        "Wo Claude die Session-Dateien speichert. Wird automatisch gesucht, lässt sich aber überschreiben.":
            "Where Claude stores the session files. Found automatically, but you can override it.",
        "Womit öffnen?":
            "Open with?",
        "Wähle deine Farbe":
            "Choose your color",
        "Wähle eine Session aus, um Details zu sehen.":
            "Select a session to see its details.",
        "Zuletzt aktiv":
            "Last active",
        "Zurück":
            "Back",
        "aktuell":
            "current",
        "claude.exe":
            "claude.exe",
        "unbekannt":
            "unknown",
        "{du} von dir · {claude} von Claude":
            "{du} from you · {claude} from Claude",
        "{n} Sessions":
            "{n} sessions",
        "{n} Treffer":
            "{n} matches",
        "Öffnet das Menü mit Farbe, Umbenennen und Ordner ausblenden.":
            "Opens the menu with color, rename, and hide folder.",
        "Öffnet die Session direkt in Claude Code – der schnellste Weg zurück in ein Gespräch.":
            "Opens the session directly in Claude Code – the fastest way back into a conversation.",
        "Öffnet die aktuell markierte Session (wenn das Suchfeld nicht aktiv ist).":
            "Opens the currently selected session (when the search field isn't active).",
        "Übernehmen":
            "Apply",
        # ---- Status texts with values filled in -------------------------
        " ({nr}. Versuch)": " (attempt {nr})",
        "5 Stunden": "5 hours",
        "Aktuell ✓": "Up to date ✓",
        "Aus.": "Off.",
        "Bluetooth-Modul nicht verfügbar (bleak fehlt).":
            "Bluetooth module unavailable (bleak is missing).",
        "Fehler beim Laden: {grund}": "Couldn't load: {grund}",
        "Lädt erneut…": "Trying again…",
        "Nicht verbunden: {grund}": "Not connected: {grund}",
        "Die Auslastung kommt über die Statuszeile von Claude Code. Die ist noch nicht eingerichtet.":
            "Usage comes through Claude Code's status line, which isn't set up yet.",
        "Noch keine Auslastung – kommt mit der nächsten Antwort von Claude Code.":
            "No usage yet – it arrives with Claude Code's next response.",
        "Prüfe…": "Checking…",
        "Reset-Zeit noch unbekannt": "Reset time not known yet",
        "Testversion verfügbar: v{v}": "Test version available: v{v}",
        "Testversion v{neu} (aktuell v{alt})": "Test version v{neu} (current v{alt})",
        "Testversionen erhalten": "Get test versions",
        "Auslastung von Claude Code übernehmen": "Take usage from Claude Code",
        "Sessions dauerhaft aufbewahren": "Keep sessions",
        "Claude Code löscht Sessions sonst nach 30 Tagen, ohne Meldung – dann fehlen sie auch hier. Standardmäßig an.":
            "Otherwise Claude Code deletes sessions after 30 days without telling you – and then they're gone here too. On by default.",
        "Deine Sessions bleiben jetzt erhalten": "Your sessions are kept now",
        "Claude Code löscht Sessions normalerweise nach 30 Tagen, ohne Meldung – dann wären sie auch hier verschwunden. Der Session Browser hat das deshalb abgestellt.":
            "Claude Code normally deletes sessions after 30 days without telling you – they would be gone here too. So the Session Browser turned that off.",
        "Du kannst es jederzeit unter Einstellungen → Verbindungen ändern.": "You can change this any time under Settings → Connections.",
        "Nach 30 Tagen löschen": "Delete after 30 days",
        "Passt so": "Keep them",
        "Eingerichtet. Claude Code löscht keine alten Sessions mehr.": "Set up. Claude Code no longer deletes old sessions.",
        "In Claude Code ist gerade eingestellt: {tage} Tage.": "Claude Code is currently set to {tage} days.",
        "Einstellung von Claude Code konnte nicht geändert werden": "Could not change Claude Code's setting",
        "Sessions bleiben erhalten ✓": "Sessions are kept ✓",
        "Wieder Standard von Claude Code: 30 Tage": "Back to Claude Code's default: 30 days",
        "Für Clawdmeter und Limit-Warnungen. Claude Code reicht die Werte selbst an die App weiter.":
            "For the Clawdmeter and limit warnings. Claude Code passes the numbers to the app itself.",
        "Trägt in": "Adds a status line to",
        "eine Statuszeile ein. Claude Code übergibt ihr nach jeder Antwort die Auslastung von 5-Stunden- und Wochenlimit; sie legt die Zahlen für die App ab und zeigt sie unten im Terminal an. Die App liest dafür keine Zugangsdaten und schickt keine eigenen Anfragen. Die Werte bewegen sich nur, solange du Claude Code benutzt; was du in der Zwischenzeit woanders verbrauchst, kommt mit der nächsten Antwort an.":
            ". After each response Claude Code hands it the usage of the 5-hour and weekly limits; it stores the numbers for the app and shows them at the bottom of the terminal. The app reads no credentials and sends no requests of its own. The numbers only move while you use Claude Code; what you use elsewhere in the meantime arrives with the next response.",
        "Du hast schon eine eigene Statuszeile in Claude Code. Claude Code erlaubt nur eine – die App lässt deine stehen. Ohne eigene Statuszeile lässt sich das hier einschalten.":
            "You already have your own status line in Claude Code. Claude Code allows only one, and the app leaves yours in place. Without your own status line this can be turned on here.",
        "Eingerichtet. Die ersten Werte kommen mit der nächsten Antwort von Claude Code.":
            "Set up. The first numbers arrive with Claude Code's next response.",
        "Eingerichtet. Zuletzt gemeldet: gerade eben.": "Set up. Last reported: just now.",
        "Eingerichtet. Zuletzt gemeldet vor {min} min.": "Set up. Last reported {min} min ago.",
        "Es gibt schon eine eigene Statuszeile – sie bleibt, wie sie ist": "There is already a status line of your own – it stays as it is",
        "Statuszeile konnte nicht gesetzt werden": "Could not set up the status line",
        "Auslastung kommt jetzt von Claude Code ✓": "Usage now comes from Claude Code ✓",
        "Statuszeile entfernt": "Status line removed",
        "Noch keine Auslastung von Claude Code": "No usage from Claude Code yet",
        "Auslastung: neue Quelle": "Usage: a new source",
        "Auslastung anzeigen": "Show your usage",
        "Für Limit-Warnungen und den Clawdmeter braucht die App deine Auslastung. Claude Code reicht sie über eine kleine Statuszeile unten im Terminal weiter – sie bewegt sich, solange du Claude Code benutzt.":
            "Limit warnings and the Clawdmeter need your usage. Claude Code passes it on through a small status line at the bottom of the terminal – it moves while you use Claude Code.",
        "Bisher hat die App die Auslastung für Clawdmeter und Limit-Warnungen selbst bei Anthropic abgefragt, mit dem Anmelde-Token von Claude Code. Das erlauben die Nutzungsbedingungen von Claude Code Drittanbieter-Apps nicht – deshalb macht die App das nicht mehr.":
            "Until now the app asked Anthropic for the usage itself, for the Clawdmeter and the limit warnings, using Claude Code's sign-in token. Claude Code's terms don't allow third-party apps to do that, so the app no longer does.",
        "Stattdessen reicht Claude Code die Werte selbst weiter, über eine Statuszeile unten im Terminal. Sie sind genauso genau, bewegen sich aber nur, solange du Claude Code benutzt.":
            "Instead, Claude Code passes the numbers on itself, through a status line at the bottom of the terminal. They are just as accurate, but only move while you use Claude Code.",
        "Du hast bereits eine eigene Statuszeile. Claude Code erlaubt nur eine, und die App lässt deine stehen – Clawdmeter und Limit-Warnungen bekommen dann keine Auslastung mehr.":
            "You already have a status line of your own. Claude Code allows only one and the app leaves yours in place, so the Clawdmeter and the limit warnings get no usage.",
        "Nicht jetzt": "Not now",
        "Einrichten": "Set up",
        "Bietet zusätzlich Vorabversionen zum Ausprobieren an. Sie können Fehler enthalten. Ausschalten bietet dir die aktuelle reguläre Version an.":
            "Also offers pre-release versions to try out. They may contain bugs. Turning it off offers you the current regular version.",
        "Zurück zur regulären Version: v{v}": "Back to the regular version: v{v}",
        "Zurück zu v{neu} (aktuell Testversion v{alt})": "Back to v{neu} (now test version v{alt})",
        "Testversionen an ✓": "Test versions on ✓",
        "Testversionen aus": "Test versions off",
        "Update verfügbar: v{v}": "Update available: v{v}",
        "v{v} verfügbar": "v{v} available",
        "Verbinde…": "Connecting…",
        "Verbunden.": "Connected.",
        "Verbunden — zuletzt gesendet vor {sek}s.":
            "Connected — last sent {sek}s ago.",
        "voll": "full",
        "voll – zurückgesetzt in {dauer}": "full – resets in {dauer}",
        "zurückgesetzt in {dauer}": "resets in {dauer}",
        "{name} · {n} Frames · Klick zum Vorspielen":
            "{name} · {n} frames · click to play it",

        # ---- Settings: sections and cards -------------------------------
        "Datenquelle": "Data source",
        "Über": "About",
        "Clawdmeter-Akku": "Clawdmeter battery",
        "Gilt nur, wenn ein Clawdmeter verbunden ist.":
            "Only applies while a Clawdmeter is connected.",

        # ---- Plugins ------------------------------------------------------
        "Manifest nicht lesbar: {grund}": "Cannot read the manifest: {grund}",
        "Kennung im Manifest passt nicht zum Ordner":
            "The id in the manifest does not match the folder",
        "Unzulässige Kennung": "Invalid id",
        "Version im Manifest passt nicht zum Ordner":
            "The version in the manifest does not match the folder",
        "Gebaut für eine andere Plugin-Schnittstelle":
            "Built for a different plugin API",
        "Braucht mindestens Version {v} der App":
            "Needs at least version {v} of the app",
        "Unbekannte Berechtigung im Manifest":
            "Unknown permission in the manifest",
        "Unzulässiger Dateiname im Manifest":
            "Invalid file name in the manifest",
        "Die Datei {datei} fehlt": "The file {datei} is missing",
        "Python-Teil ohne die Berechtigung \"native\"":
            "Python part without the \"native\" permission",
        "Plugin nicht geladen": "Plugin is not loaded",
        "Steht nicht im Katalog": "Not in the catalog",
        "Keine passende Version für diese App":
            "No version that fits this app",
        "Prüfsumme passt nicht - nichts installiert":
            "Checksum does not match - nothing installed",
        "Store": "Store",
        "Mini-Werkzeuge für den Session Browser. Nur geprüfte Plugins aus unserem Katalog.":
            "Mini-tools for the Session Browser. Only reviewed plugins from our catalog.",
        "Katalog neu laden": "Reload the catalog",
        "Installieren": "Install",
        "Aktualisieren": "Update",
        "Neu laden": "Reload",
        "Entfernen": "Remove",
        "{n} installiert": "{n} installed",
        "Version {v} installiert": "Version {v} installed",
        "Version {v}": "Version {v}",
        "Auf {v} aktualisieren": "Update to {v}",
        "von {autor}": "by {autor}",
        "Ein/Aus": "On/off",
        "Darf: {rechte}": "Allowed to: {rechte}",
        "deine Auslastung lesen": "read your usage",
        "deine Sessionliste lesen": "read your session list",
        "ins Internet gehen": "go online",
        "eigenen Code auf deinem PC ausführen": "run its own code on your PC",
        "Von Hand abgelegt": "Dropped in by hand",
        "Nicht geladen: {grund}": "Not loaded: {grund}",
        "Der Katalog ist nicht erreichbar: {grund}":
            "The catalog cannot be reached: {grund}",
        "Noch keine Plugins im Katalog.": "No plugins in the catalog yet.",
        "Plugins sind aus: die App wurde mit gedrückter Shift-Taste gestartet.":
            "Plugins are off: the app was started with Shift held down.",
        "{name} installiert ✓": "{name} installed ✓",
        "{name} entfernt": "{name} removed",
        "Hat nicht geklappt: {grund}": "Did not work: {grund}",
        "Plugin „{name}“ abgeschaltet: {grund}":
            "Plugin “{name}” switched off: {grund}",
        "Plugin hat keinen Python-Teil": "This plugin has no Python part",

        # ---- Clawdmeter status (from clawdmeter.py) ---------------------
        "Bluetooth ist ausgeschaltet": "Bluetooth is turned off",
        "Kein Bluetooth-Adapter gefunden": "No Bluetooth adapter found",
        "Der Bluetooth-Adapter unterstützt kein Bluetooth LE":
            "The Bluetooth adapter does not support Bluetooth LE",
        "Bluetooth-Zugriff wurde verweigert": "Bluetooth access was denied",
        "Bluetooth-Zugriff ist vom System gesperrt":
            "Bluetooth access is blocked by the system",
        "Kein Gerät ausgewählt": "No device selected",
        "Gerät meldet keinen Clawdmeter-Dienst — falsches Gerät, "
        "oder es ist von einem anderen Programm belegt":
            "The device reports no Clawdmeter service — wrong device, "
            "or another program is using it",

        # ---- Translated in a roundabout way -----------------------------
        # These sentences aren't in the markup but values in a list that go
        # through t(variable). Neither the search in the markup nor the one for
        # t("…") finds them - hence by hand.
        #
        # Interface colour tones
        "Warm": "Warm",
        "Neutral": "Neutral",
        "Kühl": "Cool",
        "Ozean": "Ocean",
        "Violett": "Violet",
        "Wald": "Forest",
        "Schwarz": "Black",
        # Shortcut footer
        "einsteigen": "resume",
        "umbenennen": "rename",
        "Menü": "menu",
        "Vollbild": "full screen",
        "Buddy kurz wegschicken": "send the buddy away",
        "dasselbe": "same thing",
        "verschieben": "move him",
        "Dialog schließen": "close the dialog",

        # ---- Missed before: text as a function argument -----------------
        "Woche": "Week",
        "Buddy läuft": "Buddy is running",
        "Buddy läuft · {grund}": "Buddy is running · {grund}",
        "Ecke/Kante auf dem Monitor unter dem Buddy":
            "Corner or edge on whichever display the buddy is on",
        "(nicht gesetzt)": "(not set)",
        "Suche…": "Searching…",
        "Keine gekoppelten Bluetooth-Geräte":
            "No paired Bluetooth devices",
        "Update auf v{neu} (aktuell v{alt})":
            "Update to v{neu} (you have v{alt})",
        "Verbesserungen und Fehlerbehebungen.":
            "Improvements and bug fixes.",
        "Sessions-Ordner gefunden:": "Sessions folder found:",
        "Kein Sessions-Ordner gefunden – du kannst ihn später in den "
        "Einstellungen festlegen.":
            "No sessions folder found – you can set it later in the settings.",

        # ---- Card headings ---------------------------------------------
        # Each has an icon in front. The collector therefore took the text to be
        # tied to a value filled in and left it out - in the tree, icon and text
        # are separate.
        "Sessions-Ordner": "Sessions folder",
        "Anzeige": "Display",
        "Weitere ausgeblendete Ordner": "More hidden folders",
        "Spalten": "Columns",
        "Dein Limit": "Your limit",
        "Akzentfarbe": "Accent color",
        "Hintergrund": "Background",
        "Fenster schließen": "Closing the window",
        "Start und Desktop": "Startup and desktop",
        "Verknüpfung auf dem Desktop": "Desktop shortcut",
        "Legt die App als Symbol auf den Desktop oder nimmt es wieder weg. Im Startmenü bleibt sie so oder so.":
            "Puts the app on your desktop as an icon, or takes it off again. It stays in the Start menu either way.",
        "Verknüpfung auf dem Desktop ✓": "Desktop shortcut added ✓",
        "Verknüpfung entfernt": "Desktop shortcut removed",
        "Verknüpfung konnte nicht geändert werden": "Could not change the desktop shortcut",
        "Benachrichtigungen": "Notifications",
        "Terminal & Claude": "Terminal & Claude",
        "Updates": "Updates",
        "Projekt": "Project",
        "Dein kleiner Buddy auf dem Desktop": "Your little desktop buddy",
        "Wann sichtbar": "When to show him",
        "Aussehen & Position": "Looks & position",
        "Animationen ausprobieren": "Try the animations",
        "Aktuelle Version: v{v} — beim Start wird automatisch nach Updates "
        "gesucht (ohne Internet wird das übersprungen).":
            "You have v{v} — the app checks for updates on start, and skips "
            "the check when you're offline.",

        # Key names in the footer
        "Doppelklick": "Double-click",
        "Rechtsklick": "Right-click",

        # ---- Hidden in conditions ---------------------------------------
        # These sit as 'a' : 'b' in the middle of an expression. In the finished
        # tree they are plain text and get replaced there, but no search of the
        # source can tell they need translating.
        "An": "On",
        "Aus": "Off",
        "Gefunden": "Found",
        "Nicht gefunden": "Not found",
        "Startet…": "Starting…",
        "Fast fertig…": "Nearly there…",
        "Bereit! Programm startet neu…": "Ready – restarting…",
        "Zur Download-Seite": "Open the download page",
        "Automatisch (nichts gefunden)": "Automatic (nothing found)",
        "Automatisch ({geraet})": "Automatic ({geraet})",
        "Sessions direkt in {ordner} verstecken (Unterordner bleiben sichtbar).":
            "Hide sessions directly in {ordner} (subfolders stay visible).",
        "Sprite-Daten fehlen – bitte neu installieren.":
            "Sprite data is missing – please reinstall.",
        "Los geht's! 🎉": "Let's go! 🎉",
        "Cam": "Cam",
        "Ziehen": "Drag",
        "z.B. „claude": "e.g. \"claude",
        "Akku des Clawdmeter: {pct} %": "Clawdmeter battery: {pct}%",
        "Akku des Clawdmeter: {pct} % – {zustand}": "Clawdmeter battery: {pct}% – {zustand}",
        "lädt": "charging",
        "am Kabel": "on the cable",

        # Quick choice of corners and edges
        "Oben links": "Top left",
        "Oben Mitte": "Top center",
        "Oben rechts": "Top right",
        "Mitte links": "Middle left",
        "Mitte": "Center",
        "Mitte rechts": "Middle right",
        "Unten links": "Bottom left",
        "Unten Mitte": "Bottom center",
        "Unten rechts": "Bottom right",

        # ---- Permission-prompt detection through hooks ------------------
        "Rückfragen zuverlässig erkennen": "Spot permission prompts reliably",
        # The sentence is interrupted by a <code> in the markup, hence two
        # fragments - the order stays the same in English.
        "Claude Code meldet dem Buddy selbst, wenn es auf deine Antwort wartet.":
            "Claude Code tells the buddy itself when it's waiting on you.",
        "Was das genau tut": "What it actually does",
        "Ohne das muss die App raten – und rät falsch, sobald mehrere "
        "Terminals offen sind: eines arbeitet, das andere fragt. Trägt Hooks "
        "in":
            "Without it the app has to guess – and guesses wrong as soon as "
            "you have several terminals open: one is working, the other is "
            "asking. Adds hooks to",
        "ein, die Claude Code an diese App melden lassen; deine übrigen Hooks "
        "bleiben unangetastet. Gemeldet wird nur auf deinem eigenen Rechner, "
        "nichts verlässt ihn.":
            " that let Claude Code report to this app; your other hooks stay "
            "untouched. Reporting happens on your own machine; nothing leaves "
            "it.",
        "~/.claude/settings.json": "~/.claude/settings.json",
        "Eingerichtet. Claude Code meldet sich ab sofort, auch aus "
        "Sitzungen, die schon laufen.":
            "Set up. Claude Code reports in from now on, including from "
            "sessions that are already running.",
        "Hook eingerichtet ✓ – gilt sofort": "Hook added ✓ – effective now",
        "Hook entfernt": "Hook removed",
        "Hook konnte nicht gesetzt werden": "Couldn't set the hook",

        # ---- Tour after an update ---------------------------------------
        "Neu in dieser Version ✨": "New in this version ✨",
        "Neu:": "New:",
        "Kurzer Rundgang – deine Einstellungen bleiben unberührt.":
            "A quick tour – your settings stay untouched.",
        "Ein animierter Clawd-Buddy für deinen Desktop, der zeigt was Claude "
        "gerade macht. Neuer Tab „Buddy\" mit allen Einstellungen – Position, "
        "Größe, Rahmen, Sichtbarkeit nur wenn Claude Code läuft.":
            "An animated Clawd buddy for your desktop that shows what Claude "
            "is doing. A new \"Buddy\" tab holds every setting – position, "
            "size, frame, and showing up only while Claude Code is running.",

        # ---- Settings: language -----------------------------------------
        "Darstellung": "Appearance",
        "Sprache": "Language",
        "Sprache der Oberfläche": "Interface language",
        "Automatisch": "Automatic",
        "„Automatisch\" richtet sich nach Windows: deutsche Oberfläche auf "
        "deutschen Systemen, sonst Englisch.":
            "\"Automatic\" follows Windows: German on German systems, "
            "English everywhere else.",
    },
}
