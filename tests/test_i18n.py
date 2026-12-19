"""The texts of the pages in two languages: the same keys in both files, every key a page uses has a text,
a translated page has no text of its own, and the switch in theme.js keeps the choice."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from factory import board, i18n, machine

FACTORY = Path(i18n.__file__).parent
TRANSLATED = ["machine.html"]                       # pages with <html data-i18n>: they show no text of their own
READERS = ["machine.html", "theme.js", "machine.py", "board.html",   # every file that names a key
           # what the factory writes on issues and pull requests (area `gh`), in the project's language (ui.language)
           "pipeline.py", "deliver.py", "summary.py", "split.py", "orchestrator.py", "aftermerge.py", "judge.py",
           "prreview.py", "hosts.py", "backlog.py", "checks.py", "evidence.py", "floormap.py", "cli.py",
           "distributed.py", "mergelock.py", "design.py", "tools.py", "maintenance.py", "security.py", "docs.py", "tester.py"]
KEY = re.compile(r"""["'`]((?:%s)\.[\w.-]*)["'`]""" % "|".join(sorted({k.split(".")[0] for k in i18n.catalog("de")})))


def named() -> set[str]:
    found = set()
    for name in READERS:
        text = (FACTORY / name).read_text()
        found |= set(KEY.findall(text))
        if name.endswith(".html"):
            found |= set(re.findall(r'data-i18n="([^"]+)"', text))
            for pairs in re.findall(r'data-i18n-attr="([^"]+)"', text):
                found |= {pair.split(":")[1].strip() for pair in pairs.split(";") if ":" in pair}
    return found


def texts_of(key: str, keys) -> list[str]:
    """The catalog keys a name in the code stands for: itself, its two counting forms, or everything under a prefix."""
    if key in keys:
        return [key]
    if key.endswith("."):
        return [k for k in keys if k.startswith(key)]
    return [k for k in (f"{key}.one", f"{key}.other") if k in keys]


def test_both_languages_have_the_same_keys_and_take_the_same_values():
    de, en = i18n.catalog("de"), i18n.catalog("en")
    assert sorted(de) == sorted(en), sorted(set(de) ^ set(en))
    for key in de:
        assert de[key].strip() and en[key].strip(), key
        assert sorted(i18n.FIELD.findall(de[key])) == sorted(i18n.FIELD.findall(en[key])), key
    counting = {k.rsplit(".", 1)[0] for k in de if k.endswith((".one", ".other"))}
    assert all(f"{k}.one" in de and f"{k}.other" in de for k in counting)


def test_every_key_a_page_names_has_a_text_and_every_text_is_named():
    keys = set(i18n.catalog("de"))
    used = set()
    for key in named():
        found = texts_of(key, keys)
        assert found, f"no text for {key}"
        used |= set(found)
    assert not keys - used, f"texts nobody reads: {sorted(keys - used)}"


@pytest.mark.parametrize("name", TRANSLATED)
def test_a_translated_page_has_no_text_of_its_own(name):
    html = (FACTORY / name).read_text()
    assert re.search(r"<html[^>]*\bdata-i18n\b", html)
    assert not re.search(r"[äöüÄÖÜß]", html), "German text in the page instead of in factory/i18n"
    markup = re.sub(r"<(script|style)\b.*?</\1>", "", html[html.index("<body"):], flags=re.S)
    words = re.findall(r"[A-Za-z_]{2,}", re.sub(r"<[^>]+>", " ", markup))
    assert set(words) <= {"SF", "SOFTWARE_FACTORY"}, words   # the brand is the same in every language
    for attr in ("title", "aria-label", "placeholder", "alt"):
        assert not re.search(rf'<[^>]*\s{attr}="[^"]', markup), f"{attr} with a text of its own"


def test_the_server_writes_a_text_in_either_language():
    assert i18n.t("de", "machine.alert.swap", gb=6).startswith("Arbeitsspeicher voll: 6,0 GB")
    assert i18n.t("en", "machine.alert.swap", gb=6).startswith("Memory full: 6.0 GB")
    assert i18n.tn("en", "machine.alert.orphans", 1) == "1 orphaned process without a job"
    assert i18n.tn("en", "machine.alert.orphans", 2) == "2 orphaned processes without a job"
    assert i18n.t("en", "machine.of") == "of {total}"            # a value nobody gave stays visible
    assert i18n.t("en", "machine.no.such.key") == "machine.no.such.key"
    assert i18n.t("fr", "nav.settings") == "Einstellungen"       # a language the factory does not speak: the default


def test_an_alert_names_its_key_so_the_page_can_say_it_in_its_language(tmp_path):
    cfg = {"machine": {}, "limits": {"min_free_disk_gb": 8}, "board": {"min_free_disk_gb": 15}}
    sample = {"cores": 8, "load": [30.0], "cpu_used": 300, "mem": {"swap": 6 * 2**30}, "disk": {"free": 5e9},
              "orphans": [{"pid": 1}, {"pid": 2}]}
    got = machine.alerts(sample, cfg)
    assert [a["key"] for a in got] == ["machine.alert.stalled", "machine.alert.swap", "machine.alert.disk.wait",
                                       "machine.alert.orphans.other"]
    for a in got:
        assert a["text"] == i18n.t("de", a["key"], **a["values"])
        assert "{" not in i18n.t("en", a["key"], **a["values"])     # every value the text takes is there
    assert i18n.t("en", got[2]["key"], **got[2]["values"]) == "Only 5 GB free: tickets wait until 8 GB are free"
    busy = machine.alerts({**sample, "cpu_used": 790, "mem": {"swap": 0}, "disk": {"free": 12e9}, "orphans": []},
                          {**cfg, "limits": {}})
    assert [a["text"] for a in busy] == ["Rechner überlastet: CPU-Last 99 %, 30 Prozesse wollen gleichzeitig rechnen",
                                         "Nur 12 GB frei auf der Platte"]


def test_the_board_sends_the_texts_in_front_of_theme_js():
    sent = board.static("/theme.js").decode()
    assert sent.startswith("window.SF_I18N = {")
    first = sent.splitlines()[0]
    sent_texts = json.loads(first[len("window.SF_I18N = "):-1])
    assert sent_texts == {lang: {k: v for k, v in i18n.catalog(lang).items() if not k.startswith("gh.")} for lang in i18n.LANGS}
    assert "nav.board" in sent_texts["en"] and len(sent_texts["de"]) < len(i18n.catalog("de"))   # a page gets its own texts only
    assert sent.endswith((FACTORY / "theme.js").read_text())
    assert board.static("/theme.css") == (FACTORY / "theme.css").read_bytes()


# ---- theme.js itself, run by node with the little of a browser it needs -------------------------------------

BROWSER = """
const store = __STORE__;
globalThis.localStorage = { getItem: k => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = String(v); } };
Object.defineProperty(globalThis, "navigator", { value: { language: __BROWSER__ } });   // node has a navigator of its own
const html = { dataset: {}, lang: "", attrs: __ATTRS__, hasAttribute(a) { return this.attrs.includes(a); } };
const events = [];
globalThis.document = { documentElement: html, readyState: "loading", head: { append() {} }, addEventListener() {},
  createElement: () => ({}), getElementById: () => null, querySelector: () => null, querySelectorAll: () => [] };
globalThis.addEventListener = () => {};
globalThis.dispatchEvent = e => { events.push(e.type); };
globalThis.CustomEvent = class { constructor(type) { this.type = type; } };
globalThis.window = globalThis;
"""


def run(tmp_path, body: str, browser: str = "en-GB", store: dict | None = None, translated: bool = True):
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    setup = (BROWSER.replace("__STORE__", json.dumps(store or {})).replace("__BROWSER__", json.dumps(browser))
             .replace("__ATTRS__", json.dumps(["data-i18n"] if translated else [])))
    script = tmp_path / "run.js"
    script.write_text(setup + board.static("/theme.js").decode() + "\nconst I = window.sfI18n;\n"
                      + body + "\nconsole.log(JSON.stringify(out));\n")
    done = subprocess.run(["node", str(script)], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_the_browser_language_decides_until_someone_chooses(tmp_path):
    body = 'const out = { lang: I.lang(), text: I.t("nav.settings"), html: html.lang, locale: I.locale() };'
    assert run(tmp_path, body, "en-GB") == {"lang": "en", "text": "Settings", "html": "", "locale": "en-GB"}
    assert run(tmp_path, body, "de-AT")["text"] == "Einstellungen"
    assert run(tmp_path, body, "fr-FR") == {"lang": "en", "text": "Settings", "html": "", "locale": "en-US"}
    assert run(tmp_path, body, "en-US", store={"sf-lang": "de"})["lang"] == "de"
    assert run(tmp_path, body, "de-DE", store={"sf-lang": "xx"})["lang"] == "de"   # a choice nobody offers counts for nothing


def test_the_switch_keeps_the_language_and_leaves_light_and_dark_alone(tmp_path):
    got = run(tmp_path, """
        const before = I.t("machine.h1");
        I.set("de");
        const out = { before, after: I.t("machine.h1"), store, events, html: html.lang, theme: html.dataset.theme };
        """, "en-US", store={"sf-theme": "dark", "sf-style": "night"})
    assert got["before"] == "Machine" and got["after"] == "Rechner" and got["html"] == "de"
    assert got["store"] == {"sf-theme": "dark", "sf-style": "night", "sf-lang": "de"}
    assert got["events"] == ["sf-lang"] and got["theme"] == "dark"   # the page is told once; the look stays


def test_texts_take_values_and_count_as_the_language_does(tmp_path):
    body = """const out = [I.t("machine.alert.swap", { gb: 6 }).slice(0, 26), I.tn("machine.procs", 1), I.tn("machine.procs", 4),
                           I.t("machine.of"), I.t("machine.no.such.key"), I.has("machine.kind.work"), I.has("machine.kind.nope")];"""
    assert run(tmp_path, body, "en-US") == ["Memory full: 6.0 GB are on", "1 process", "4 processes", "of {total}",
                                            "machine.no.such.key", True, False]
    assert run(tmp_path, body, "de-DE")[:3] == ["Arbeitsspeicher voll: 6,0 ", "1 Prozess", "4 Prozesse"]


def test_a_page_that_is_not_translated_yet_stays_german(tmp_path):
    got = run(tmp_path, 'const out = { lang: I.lang(), text: I.t("theme.light") };', "en-US",
              store={"sf-lang": "en"}, translated=False)
    assert got == {"lang": "de", "text": "Hell"}
