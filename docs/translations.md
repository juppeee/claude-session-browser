# Translations

The app is German and English. It starts in German when the Windows display
language is German (any region) and in English otherwise; the language can be
changed in the settings (`language`: `auto`, `de` or `en`). The installer is
English only.

## The German sentence is the key

There are no message IDs. The code contains the German text, and
`i18n.TRANSLATIONS["en"]` maps it to English:

```python
t("Mit Windows starten")           # -> "Start with Windows"
t("Noch {pct}% Akku", pct=12)      # placeholders are part of the key
```

If an entry is missing, the German text is shown, so the UI never breaks.
Placeholders stay in the key, so the English sentence can put them anywhere.

Python and the web UI share the same table: `i18n.js_payload()` hands it to the
page at start-up, and switching the language sends it again.

## Three ways text gets translated

1. **`t()` in Python** - menus, tray, messages.
2. **`t()` in JavaScript** - text built at runtime, same signature
   (`t(text, {name: value})`).
3. **`translateDom()`** - after the settings and Buddy pages are built, it walks
   their text nodes and replaces every node whose trimmed text is exactly a key
   in the table. `title` and `placeholder` attributes are handled the same way.
   Fixed markup in the page skeleton is collected once at start-up
   (`collectStaticT()`).

Because `translateDom()` only matches whole text nodes, text that is put
together at runtime (a value in the middle of a sentence, a word chosen by a
condition, a label passed into a helper that wraps it in more text) is not
found. Wrap those in `t()` where they are built.

Anything inside an element with `data-raw` is never translated. Session titles,
paths and window titles go there, so a session called "Suche" stays "Suche".

## Adding or changing text

- Change the German text in the code and the key in `i18n.py` together.
- Run `python tools/check_i18n.py`. It lists German text without an English
  entry, entries that no longer occur in the code, and placeholders that do not
  match. It exits with 1 if anything is wrong; `build.bat` runs it first and
  stops there.
- `python tools/collect_i18n.py` prints every German sentence the app would
  look up, which helps when adding many at once.
