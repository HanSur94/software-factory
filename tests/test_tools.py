"""The factory installs the screenshot helper's Playwright and Chromium itself (factory/tools.py)."""
import subprocess
import sys

import pytest

from conftest import speaking
from factory import config, evidence, tools


class Ctx:
    def __init__(self, cfg):
        self.cfg, self.emitted, self.notes = cfg, [], []
        speaking(self)

    def emit(self, station, kind, **kw):
        self.emitted.append((station, kind, kw))

    def note(self, text):
        self.notes.append(text)


@pytest.fixture
def calls(monkeypatch, tmp_path):
    """Every command the module would run. `answer(args) -> (code, output)` decides; the default: all goes well and
    the package is there once pip ran."""
    seen = []
    state = {"installed": "", "answer": None}
    monkeypatch.delenv("FACTORY_FAKE_AGENT", raising=False)
    monkeypatch.setattr(tools, "BROWSERS", tmp_path / "browsers")
    monkeypatch.setattr(tools, "_ready", {})

    def default(args):
        if "version('playwright')" in " ".join(args):
            return 0, state["installed"]
        if "pip" in args:
            state["installed"] = "1.64.0"
        return 0, ""

    def run(args, timeout, env=None):
        seen.append((args, env))
        code, out = (state["answer"] or default)(args)
        return subprocess.CompletedProcess(args, code, out if code == 0 else "", "" if code == 0 else out)
    monkeypatch.setattr(tools, "_run", run)
    return seen, state, default


def test_it_installs_the_pinned_package_and_its_chromium_into_the_factorys_folder(calls):
    seen, _, _ = calls
    ctx = Ctx(config.load_config())
    assert tools.wanted(ctx.cfg) == "1.64.0"
    assert tools.ensure_screenshots(ctx) == ""
    commands = [" ".join(a) for a, _ in seen]
    assert any(f"{sys.executable} -m pip install" in c and "playwright==1.64.0" in c for c in commands)
    browser = next(env for a, env in seen if a[-2:] == ["install", "chromium"])
    assert browser["PLAYWRIGHT_BROWSERS_PATH"] == str(tools.BROWSERS)   # never Playwright's shared cache
    assert ctx.emitted[-1][2]["outcome"] == "ready" and not ctx.notes
    seen.clear()
    assert tools.ensure_screenshots(ctx) == "" and seen == []          # once per run


def test_a_package_that_is_there_is_not_installed_again(calls):
    seen, state, _ = calls
    state["installed"] = "1.64.0"
    assert tools.ensure_screenshots(Ctx(config.load_config())) == ""
    assert not any("pip" in a for a, _ in seen)


def test_a_python_the_system_manages_gets_it_into_the_users_site_packages(calls):
    seen, state, default = calls

    def answer(args):
        if "pip" in args and "--user" not in args:
            return 1, "error: externally-managed-environment"
        return default(args)
    state["answer"] = answer
    assert tools.ensure_screenshots(Ctx(config.load_config())) == ""
    pips = [a for a, _ in seen if "pip" in a]
    assert len(pips) == 2 and "--user" not in pips[0] and "--user" in pips[1]


def test_a_failed_install_is_a_note_and_never_stops_the_ticket(calls):
    seen, state, default = calls
    state["answer"] = lambda args: ((1, "ERROR: No matching distribution found for playwright==1.64.0")
                                    if "pip" in args else default(args))
    ctx = Ctx(config.load_config())
    why = tools.ensure_screenshots(ctx)
    assert "No matching distribution" in why and not any("chromium" in a for a, _ in seen)
    assert ctx.emitted[-1][2]["outcome"] == "missing" and "Playwright 1.64.0" in ctx.notes[0]


def test_nothing_is_installed_without_evidence_a_version_or_in_a_dry_run(calls, monkeypatch):
    seen, _, _ = calls
    cfg = config.load_config()
    assert tools.ensure_screenshots(Ctx(config.deep_merge(cfg, {"evidence": {"enabled": False}}))) == ""
    assert tools.ensure_screenshots(Ctx(config.deep_merge(cfg, {"evidence": {"playwright": ""}}))) == ""
    monkeypatch.setenv("FACTORY_FAKE_AGENT", "1")
    assert tools.ensure_screenshots(Ctx(cfg)) == ""
    assert seen == []


def test_the_helper_runs_with_the_factorys_python_and_finds_its_browsers(tmp_path, monkeypatch):
    assert evidence.shot_command().startswith(sys.executable) and evidence.shot_command().endswith("shot.py")
    from factory import shot
    folder = tmp_path / "pw"
    folder.mkdir()
    monkeypatch.setattr(shot, "FACTORY_BROWSERS", folder)
    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH", raising=False)
    import argparse
    shot.with_playwright(argparse.Namespace(), tmp_path / "x.png")   # fails later on purpose (no URL)
    import os
    assert os.environ["PLAYWRIGHT_BROWSERS_PATH"] == str(folder)
    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH")
