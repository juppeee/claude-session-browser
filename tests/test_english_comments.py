"""Comments and docstrings are written in English (issue #40).

German stays only where it is data: UI texts that are i18n keys, and
quoted examples of them inside a comment ("Suche", „Doppelklick").
"""
import io
import os
import re
import tokenize
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Published plugin versions: their source has to match the packaged zip
# that plugins.json points to, so it is left as it was released.
EXEMPT_DIRS = (os.path.join("plugins", "ssd-health"),)

# Common German words that are not also English words. One of them in a
# comment is enough to flag it.
GERMAN = set("""
    aber alle alles als auch auf aus beim bei bevor bis bleibt dann darf dass
    dem den denn der des dies diese dieser dieses doch durch eigene eigenen
    einen einem einer eines erst etwa fuer für gibt gleich haben hier immer
    ist jede jeder jetzt kann kein keine keinen kommt muss nach nicht nicht
    noch nur ob oder ohne schon sein seine sich sie sind sofort soll sonst
    statt steht ueber über und uns vom von vor wann warum weil wenn werden
    wie wieder wird wir wo zum zur zwischen
""".split())

QUOTED = re.compile(r'"[^"\n]*"|\'[^\'\n]*\'|„[^“"\n]*[“"]|`[^`\n]*`')
WORD = re.compile(r"[A-Za-zÄÖÜäöüß]+")


def german_words(text):
    text = QUOTED.sub(" ", text)
    return sorted({w for w in WORD.findall(text) if w.lower() in GERMAN})


def python_comments(src):
    """(line, text) of every comment and docstring-like string."""
    out = []
    toks = list(tokenize.generate_tokens(io.StringIO(src).readline))
    for i, tok in enumerate(toks):
        if tok.type == tokenize.COMMENT:
            out.append((tok.start[0], tok.string))
        elif tok.type == tokenize.STRING and tok.string.lstrip("rRbBuU")[:3] in ('"""', "'''"):
            prev = toks[i - 1].type if i else tokenize.NEWLINE
            if prev in (tokenize.INDENT, tokenize.NEWLINE, tokenize.NL, tokenize.DEDENT):
                body = tok.string
                if len(body) > 20000:      # the HTML template: checked below
                    continue
                out.append((tok.start[0], body))
    return out


def template_comments(src):
    m = re.search(r'HTML_TEMPLATE = r"""(.*?)</html>"""', src, re.S)
    if not m:
        return []
    tpl, base = m.group(1), src.count("\n", 0, m.start(1)) + 1
    out = []
    for pat in (r"/\*.*?\*/", r"<!--.*?-->", r"(?<![:\w\\'\"])//[^\n]*"):
        for c in re.finditer(pat, tpl, re.S):
            out.append((base + tpl.count("\n", 0, c.start()), c.group(0)))
    return out


def other_comments(path, src):
    out = []
    for n, line in enumerate(src.splitlines(), 1):
        s = line.strip()
        if path.endswith(".iss") and s.startswith(";"):
            out.append((n, s))
        elif path.endswith(".bat") and re.match(r"(?i)(rem\b|::)", s):
            out.append((n, s))
        elif path.endswith((".yml", ".spec")) and "#" in s:
            out.append((n, s[s.index("#"):]))
    return out


def files():
    for d, dirs, names in os.walk(ROOT):
        rel = os.path.relpath(d, ROOT)
        dirs[:] = [x for x in dirs if not x.startswith((".", "build", "dist", "__"))
                   or x == ".github"]
        if rel.startswith(EXEMPT_DIRS):
            continue
        for name in names:
            if name.endswith((".py", ".iss", ".bat", ".yml", ".spec")):
                yield os.path.join(d, name)


class EnglishComments(unittest.TestCase):
    def test_no_german_comments(self):
        found = []
        for path in files():
            with open(path, encoding="utf-8", errors="replace") as f:
                src = f.read()
            rel = os.path.relpath(path, ROOT)
            if path.endswith(".py"):
                items = python_comments(src) + template_comments(src)
            else:
                items = other_comments(path, src)
            for line, text in items:
                words = german_words(text)
                if words:
                    found.append(f"{rel}:{line}: {', '.join(words[:4])}")
        self.assertEqual(found, [], "German in comments:\n" + "\n".join(found))

    def test_detects_german(self):
        self.assertTrue(german_words("# Fenster nicht verstecken"))
        self.assertFalse(german_words("# keep the window, not the tray"))
        self.assertFalse(german_words('# the key "Nicht stoeren" stays German'))


if __name__ == "__main__":
    unittest.main()
