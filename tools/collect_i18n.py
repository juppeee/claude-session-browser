#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Collects the German sentences that need translating.

    python tools/collect_i18n.py > worklist.txt

Three sources, the same the app draws from at runtime:

1. t("…") in the Python part
2. fixed markup (texts, placeholder, title)
3. raw text in the JavaScript templates - everything between > and < that
   isn't inside ${…}. Exactly what translateDom() later finds in the
   finished tree and looks up.

Only what is still missing from the English table is printed.
"""

import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import i18n            # noqa: E402
import check_i18n as pruef  # noqa: E402

# A sentence counts as German if it has a letter and isn't only digits, symbols
# or a single word in capitals.
HAT_BUCHSTABE = re.compile(r"[A-Za-zÄÖÜäöüß]")

# Text between the tags, without values filled in
ZWISCHEN_TAGS = re.compile(r">([^<>{}`]+)<")

# Obviously technical fragments that never reach the screen
UNINTERESSANT = re.compile(
    r"^(?:[\d\s.,:;%/–—·✓✕▲▼…]+|[A-Za-z_]+\s*=|https?://\S+)$")


# The raw-text search lives in check_i18n - both tools have to find the same,
# otherwise one reports what the other considers done.
js_rohtexte = pruef.js_rohtexte


def main():
    with open(pruef.QUELLE, encoding="utf-8") as fh:
        quelltext = fh.read()

    import ast
    baum = ast.parse(quelltext)
    aus_py = pruef.python_keys(baum)
    aus_markup, fehler = pruef.js_keys(quelltext)
    if fehler:
        print("FEHLER: %s" % fehler, file=sys.stderr)
        return 1
    aus_js = js_rohtexte(quelltext)

    tabelle = i18n.TRANSLATIONS.get("en") or {}
    alle = aus_py | aus_markup | aus_js
    offen = sorted(k for k in alle if k not in tabelle)

    print("# %d Saetze insgesamt, %d davon noch ohne englische Fassung"
          % (len(alle), len(offen)))
    print("# Python %d, Markup %d, JavaScript %d"
          % (len(aus_py), len(aus_markup), len(aus_js)))
    print()
    for k in offen:
        print(k)
    return 0


if __name__ == "__main__":
    sys.exit(main())
