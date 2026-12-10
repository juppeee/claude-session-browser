#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Checks the translation table against the code.

    python tools/check_i18n.py

Reports three things:

1. Sentences the code wants translated that are missing from the English
   table
2. Table entries that no longer occur in the code (leftovers)
3. Placeholders that don't match on both sides - {pct} against {percent}
   would otherwise only show at runtime, to the user

Exit code 1 if something is missing or doesn't match.
"""

import ast
import os
import re
import sys
from html import unescape
from html.parser import HTMLParser

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import i18n  # noqa: E402

QUELLE = os.path.join(ROOT, "claude_sessions.py")
# Other modules with t() calls - Python only, no interface.
WEITERE = [os.path.join(ROOT, "clawdmeter.py")]


def python_keys(baum):
    """t("…") in the Python part.

    Through the syntax tree rather than a search pattern - so texts spread over
    several lines are joined automatically, the way Python does it at runtime.
    """
    out = set()
    for knoten in ast.walk(baum):
        if not isinstance(knoten, ast.Call):
            continue
        f = knoten.func
        name = getattr(f, "id", None) or getattr(f, "attr", None)
        if name != "t" or not knoten.args:
            continue
        erst = knoten.args[0]
        if isinstance(erst, ast.Constant) and isinstance(erst.value, str):
            out.add(erst.value)
    return out


# t('…') and t("…") in the JavaScript. Template literals with ${…} are left out
# on purpose: a key with a value filled in could never be found in the table.
# That is what the placeholder form t('… {x} …', {x: …}) is for.
JS_AUFRUF = re.compile(r"\bt\(\s*(['\"])((?:\\.|(?!\1).)*?)\1")


class MarkupTexte(HTMLParser):
    """Collects from the fixed markup the same as collectStaticT() at runtime: visible texts and placeholder and title attributes.
    """

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.texte = set()
        self._stumm = 0   # <script>/<style> hold no user texts

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._stumm += 1
        for name, wert in attrs:
            if name in ("placeholder", "title") and wert and wert.strip():
                self.texte.add(wert)

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._stumm:
            self._stumm -= 1

    def handle_data(self, data):
        if self._stumm:
            return
        kern = data.strip()
        if kern:
            self.texte.add(kern)


def js_keys(quelltext):
    beginn = quelltext.find("HTML_TEMPLATE = r\"\"\"")
    if beginn < 0:
        return set(), "HTML_TEMPLATE nicht gefunden"
    block = quelltext[beginn:]
    out = set()
    for _, text in JS_AUFRUF.findall(block):
        out.add(text.replace("\\'", "'").replace('\\"', '"'))

    # Fixed markup: from </style> to <script>. What comes after is built at
    # runtime and goes through t() anyway.
    von = block.find("</style>")
    bis = block.find("<script>")
    if von < 0 or bis < 0 or bis < von:
        return out, "Markup-Bereich nicht gefunden"
    p = MarkupTexte()
    p.feed(block[von:bis])
    out |= p.texte

    # Raw text in the JavaScript templates. It isn't in t(); translateDom()
    # looks it up at runtime in the finished tree - without it the check would
    # take every other entry for a dead one.
    out |= js_rohtexte(block)
    out |= js_attribute(block)
    return out, None


# Plain strings in the JavaScript. NOT to be read as "must be translated" -
# every CSS class name is among them. Only there to tell a dead entry from a
# text that goes through t(variable): if it occurs anywhere in the source, it
# is in use.
JS_LITERAL = re.compile(r"""(['"])((?:\\.|(?!\1).)*)\1""")


def js_literale(block):
    beginn = block.find("<script>")
    ende = block.rfind("</script>")
    if beginn < 0 or ende < 0:
        return set()
    out = set()
    for _, text in JS_LITERAL.findall(block[beginn:ende]):
        if text:
            out.add(text.replace("\\'", "'").replace('\\"', '"'))
    return out


# title= and placeholder= inside the templates. They end up in the finished
# tree and are translated there - so they need an entry.
JS_ATTR = re.compile(r'(?:title|placeholder)="([^"${}]+)"')


def js_attribute(block):
    beginn = block.find("<script>")
    ende = block.rfind("</script>")
    if beginn < 0 or ende < 0:
        return set()
    out = set()
    for lit in template_literale(block[beginn:ende]):
        for wert in JS_ATTR.findall(lit):
            kern = wert.strip()
            if kern and HAT_BUCHSTABE.search(kern):
                out.add(kern)
    return out


def template_literale(block):
    """All `…` strings, including nested ones.

    One pass instead of a search pattern: backticks span many lines and contain
    ${…}, which can hold another template string. The earlier scanner took the
    inner backtick for the end of the outer one and read everything after it as
    code - the texts in blocks like `${an ? `…` : ''}` were invisible to the
    check and stayed untranslated without anything showing here.

    Returned is the content of every literal, outer and inner; the ${…} in it
    stay and are replaced later.
    """
    out = []
    i, n = 0, len(block)
    while i < n:
        if block[i] != "`":
            i += 1
            continue
        inhalt, i = _literal_ab(block, i + 1, out)
        out.append(inhalt)
    return out


def _literal_ab(block, i, out):
    """Reads a template literal from position i (after the backtick).

    Returns (content, position after the closing backtick). Literals inside
    ${…} go straight into `out`.
    """
    teile = []
    n = len(block)
    while i < n:
        c = block[i]
        if c == "\\":
            teile.append(block[i:i + 2])
            i += 2
            continue
        if c == "`":
            return "".join(teile), i + 1
        if c == "$" and i + 1 < n and block[i + 1] == "{":
            tiefe, j = 1, i + 2
            while j < n and tiefe:
                if block[j] == "`":
                    inner, j = _literal_ab(block, j + 1, out)
                    out.append(inner)
                    continue
                if block[j] == "{":
                    tiefe += 1
                elif block[j] == "}":
                    tiefe -= 1
                j += 1
            # The value filled in stays as a placeholder, so js_rohtexte() can
            # leave it out as before.
            teile.append(block[i:j])
            i = j
            continue
        teile.append(c)
        i += 1
    return "".join(teile), i


HAT_BUCHSTABE = re.compile(r"[A-Za-zÄÖÜäöüß]")
ZWISCHEN_TAGS = re.compile(r">([^<>`]+)<")
# Values filled in, also with one level of braces inside - ${t('…', {n: x})}
# has to be recognised as a whole.
WERT = re.compile(r"\$\{(?:[^{}]|\{[^{}]*\})*\}")
UNINTERESSANT = re.compile(
    r"^(?:[\d\s.,:;%/–—·✓✕▲▼…]+|[A-Za-z_]+\s*=|https?://\S+)$")
# Signs of source code that happens to sit between two angle brackets - such as
# the replacement table in esc().
CODE = re.compile(r"['\"]\s*:\s*['\"]|=>|\bfunction\b|\breturn\b")


def template_escapes(text):
    """Resolves the escapes a JS template string resolves: a backslash before a character is dropped.

    HTML_TEMPLATE is a raw Python string, so the browser gets the backslashes
    unchanged - and the template string then eats them. A doubled backslash in
    the source becomes a single one on the page, and a single one disappears
    altogether (HKCU, backslash, Run turns into HKCURun). What has to be
    compared is what lands in the tree, otherwise the check reports a match
    that never appears in the window.
    """
    out = []
    i = 0
    while i < len(text):
        if text[i] == "\\" and i + 1 < len(text):
            out.append(text[i + 1])
            i += 2
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def js_rohtexte(block):
    beginn = block.find("<script>")
    ende = block.rfind("</script>")
    if beginn < 0 or ende < 0:
        return set()
    out = set()
    for lit in template_literale(block[beginn:ende]):
        ohne_werte = WERT.sub("\x00", lit)
        for treffer in ZWISCHEN_TAGS.findall(ohne_werte):
            kern = re.sub(r"\s+", " ", treffer).strip()
            # A value filled in at the edge is harmless: `<h2>${ic('x')}Title`
            # gives an icon and next to it the plain text "Title" in the tree -
            # exactly what translateDom() looks up. A value in the middle of a
            # sentence makes the text node and value one unit that is never in
            # the table; such places need a written-out t() with a placeholder
            # and are skipped here.
            kern = kern.strip("\x00").strip()
            if not kern or "\x00" in kern:
                continue
            if not HAT_BUCHSTABE.search(kern) or UNINTERESSANT.match(kern):
                continue
            # Units and code snippets aren't display text. "px" always follows
            # a number, so it is never alone in the tree.
            if len(kern) < 3 or CODE.search(kern):
                continue
            # The source has &amp;, the window shows & - the text is looked up
            # as it stands in the tree.
            out.add(unescape(template_escapes(kern)))
    return out


def main():
    with open(QUELLE, encoding="utf-8") as fh:
        quelltext = fh.read()

    baum = ast.parse(quelltext)
    aus_py = python_keys(baum)
    for pfad in WEITERE:
        with open(pfad, encoding="utf-8") as fh:
            aus_py |= python_keys(ast.parse(fh.read()))
    aus_js, fehler = js_keys(quelltext)
    if fehler:
        print("FEHLER:", fehler)
        return 1

    im_code = aus_py | aus_js
    tabelle = i18n.TRANSLATIONS.get("en") or {}

    fehlend = sorted(k for k in im_code if k not in tabelle)
    # For dead entries every occurrence in the source counts, even as a mere
    # list value - otherwise everything that goes through t(variable) would
    # count as a leftover.
    in_gebrauch = im_code | js_literale(quelltext)
    verwaist = sorted(k for k in tabelle if k not in in_gebrauch)

    schief = []
    for schluessel, wert in sorted(tabelle.items()):
        links = i18n.placeholders(schluessel)
        rechts = i18n.placeholders(wert)
        if links != rechts:
            schief.append((schluessel, sorted(links), sorted(rechts)))

    print("Schluessel im Code: %d  (Python %d, JavaScript %d)"
          % (len(im_code), len(aus_py), len(aus_js)))
    print("Eintraege in der englischen Tabelle: %d" % len(tabelle))
    print()

    if fehlend:
        print("Ohne englische Uebersetzung (%d):" % len(fehlend))
        for k in fehlend:
            print("   %s" % k)
        print()

    if verwaist:
        print("In der Tabelle, aber nicht mehr im Code (%d):" % len(verwaist))
        for k in verwaist:
            print("   %s" % k)
        print()

    if schief:
        print("Platzhalter passen nicht zusammen (%d):" % len(schief))
        for k, links, rechts in schief:
            print("   %s" % k)
            print("      deutsch:  %s" % (links or "-"))
            print("      englisch: %s" % (rechts or "-"))
        print()

    if not (fehlend or verwaist or schief):
        print("Alles vollstaendig.")
        return 0
    # Orphaned entries alone are no reason to fail - they bother nobody,
    # they're just unnecessary weight.
    return 1 if (fehlend or schief) else 0


if __name__ == "__main__":
    sys.exit(main())
