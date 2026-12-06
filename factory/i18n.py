"""The factory's texts in every language it speaks: German and English.

`factory/i18n/<language>.json` holds one text per key, the same keys in every file. Keys are named by area
(`machine.alert.swap`); the area `gh` is everything the factory writes on issues and pull requests. A text takes values in braces: `{name}` is put in as it is, `{gb:1}` is a number with
that many decimal places, written as the language writes numbers (6,0 in German, 6.0 in English). A text that
counts something has two keys, `<key>.one` and `<key>.other`.

The pages translate in the browser: the board puts both files in front of `theme.js` (script()), and `t()`
there reads them. What the server writes itself (a comment on an issue) uses t() here, from the same files.
tests/test_i18n.py fails on a key that one file lacks, and on a key a page uses that no file has.
"""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

LANGS = ("de", "en")
DEFAULT = "de"   # what every project had before there was a choice
FIELD = re.compile(r"\{(\w+)(?::(\d))?\}")
DECIMAL = {"de": ","}
SERVER_ONLY = "gh."   # what the factory writes on issues and pull requests, in the project's language (ui.language)


@lru_cache(maxsize=None)
def catalog(lang: str) -> dict:
    return json.loads((Path(__file__).parent / "i18n" / f"{lang}.json").read_text())


def has(lang: str, key: str) -> bool:
    return key in catalog(lang)


def number(lang: str, value, digits: int) -> str:
    return f"{float(value):.{digits}f}".replace(".", DECIMAL.get(lang, "."))


def t(lang: str, key: str, **values) -> str:
    """The text of this key. A key without a text comes back as the key: wrong, but it says what is missing."""
    text = catalog(lang if lang in LANGS else DEFAULT).get(key)
    if text is None:
        return key

    def fill(found: re.Match) -> str:
        name, digits = found.group(1), found.group(2)
        if name not in values:
            return found.group(0)
        return str(values[name]) if digits is None else number(lang, values[name], int(digits))
    return FIELD.sub(fill, text)


def lang_of(cfg: dict | None) -> str:
    """The language a project gets its issue and pull request texts in (ui.language)."""
    return ((cfg or {}).get("ui") or {}).get("language") or DEFAULT


def every(key: str) -> tuple:
    """The text of this key in every language: for code that must know a text again that the factory wrote
    itself, whatever the language was at that time."""
    return tuple(catalog(lang)[key] for lang in LANGS)


def tn(lang: str, key: str, n: int, **values) -> str:
    """A text that counts: `<key>.one` for exactly one, `<key>.other` for every other number."""
    return t(lang, f"{key}.{'one' if n == 1 else 'other'}", n=n, **values)


def script() -> str:
    """Every language's texts as the start of theme.js, so a page has them before it paints. Without the texts
    for issues and pull requests (`gh.`): no page shows them."""
    texts = {lang: {key: text for key, text in catalog(lang).items() if not key.startswith(SERVER_ONLY)} for lang in LANGS}
    return "window.SF_I18N = " + json.dumps(texts, ensure_ascii=False).replace("</", "<\\/") + ";\n"
