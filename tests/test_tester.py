"""The tester (factory/tester.py): the running app in a real browser after the review. End to end with canned
station outputs (no model, no browser), plus the pieces: starting and stopping the app, the browser server's run
settings, what is kept of a report."""
import json
import sys
from pathlib import Path

import pytest

from conftest import sh
from factory import cli, config, fake, mcp, tester
from factory.config import deep_merge, load_config, problems

real_fake = fake.run
GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
TESTER = """tester:
  start: "python3 -m http.server {port}"
  url: "http://127.0.0.1:{port}/"
  notes: "The sample project opens on its own."
"""


def switch(product, mode, profile=TESTER):
    path = product.repo / ".factory" / "profile.yaml"
    path.write_text(path.read_text() + profile + f"overrides:\n  pipeline:\n    modes: {{ tester: {mode} }}\n")
    sh(product.repo, *GIT, "commit", "-qam", "tester on")


def stations_run(product):
    return [e["station"] for e in product.events() if e["kind"] == "agent"]


@pytest.fixture
def ui_change(monkeypatch):
    """The implementer also changes a style sheet, so the change is one users see; every station's values are kept."""
    seen = {}

    def run(role, values, cwd, out):
        seen.setdefault(role, []).append(dict(values))
        real_fake(role, values, cwd, out)
        if role == "implementer":
            (Path(cwd) / "web").mkdir(exist_ok=True)
            (Path(cwd) / "web" / "app.css").write_text(f"body {{ margin: {len(seen['implementer'])}px }}\n")
    monkeypatch.setattr(fake, "run", run)
    return seen


def test_the_tester_is_off_unless_a_project_switches_it_on(product, ui_change):
    assert load_config()["pipeline"]["modes"]["tester"] == "off"
    assert cli.main(product.args) == 0
    st = product.status()
    assert st["phase"] == "delivered" and "tester" not in st and "tester" not in stations_run(product)


def test_advisory_tests_the_interface_change_and_shows_it_in_the_pull_request(product, ui_change):
    switch(product, "advisory")
    assert cli.main(product.args) == 0
    st = product.status()
    assert st["phase"] == "delivered" and st["tester"]["verdict"] == "pass"
    order = [(e["station"], e["kind"]) for e in product.events()]
    assert order.index(("reviewer", "agent")) < order.index(("tester", "agent")) < order.index(("judge", "verdict"))
    values = ui_change["tester"][0]
    assert values["url"].startswith("http://127.0.0.1:") and "{port}" not in values["url"]   # a port of this run
    assert "`web/app.css`" in values["files"] and "opens on its own" in values["notes"] and values["earlier"] == ""
    kept = st["tester"]["criteria"][0]["pictures"]
    assert kept == [{"file": "01-Dry-run-page.png", "caption": "Dry run page"}]
    assert (product.run_dir / "tester" / "01-Dry-run-page.png").is_file()   # on the state branch, not in the product
    verdicts = [e for e in product.events() if e["station"] == "tester" and e["kind"] == "verdict"]
    assert [v["outcome"] for v in verdicts] == ["pass"]
    body = (product.run_dir / "pr.md").read_text()
    assert "**Browser-Test** (berät nur)" in body and "✅ The pipeline runs from intake to delivery." in body
    assert "Dry run page" in body


def test_gate_sends_failed_criteria_back_and_tests_again(product, ui_change, monkeypatch):
    switch(product, "gate")
    inner = fake.run
    verdicts = iter(["fail", "pass"])

    def run(role, values, cwd, out):
        if role == "tester":
            ui_change.setdefault(role, []).append(dict(values))
            verdict = next(verdicts)
            out.write_text(json.dumps({
                "schema": "test-report/1", "verdict": verdict, "summary": "Clicked through the list.",
                "criteria": [{"criterion": "The list shows the new thing", "result": verdict,
                              "steps": "Opened the list.", "observed": "The list stays empty." if verdict == "fail" else "It is there.",
                              "pictures": [{"file": "missing.png", "caption": "Empty list"}]}],
                "console_errors": ["TypeError: x is undefined"] if verdict == "fail" else []}))
            return
        inner(role, values, cwd, out)
    monkeypatch.setattr(fake, "run", run)
    assert cli.main(product.args) == 0
    st = product.status()
    assert st["phase"] == "delivered" and st["rework_rounds"] == 1 and st["tester"]["verdict"] == "pass"
    runs = stations_run(product)
    assert runs.count("tester") == 2 and runs.index("rework") > runs.index("tester")
    assert runs.count("reviewer") == 2   # the reworked change goes through checks and review again first
    rework = ui_change["implementer"][-1]
    assert rework["source"] == "tester" and "The list stays empty." in rework["findings"]
    assert "TypeError: x is undefined" in rework["findings"] and "real browser" in rework["source_hint"]
    assert "The list stays empty." in ui_change["tester"][1]["earlier"]   # the second test checks the failure first
    assert st["tester"]["criteria"][0]["pictures"] == []                    # a picture that is not there is dropped
    assert st["tester"]["dropped_pictures"] == 1


def test_a_change_nobody_sees_is_not_tested(product, monkeypatch):
    switch(product, "gate")
    assert cli.main(product.args) == 0
    st = product.status()
    assert st["phase"] == "delivered" and "tester" not in st and "tester" not in stations_run(product)


def test_without_the_apps_address_the_test_is_skipped_and_says_why(product, ui_change):
    switch(product, "gate", profile="")
    assert cli.main(product.args) == 0
    st = product.status()
    assert st["phase"] == "delivered" and st["tester"]["verdict"] == "skipped" and "tester.url" in st["tester"]["why"]
    assert "tester" not in stations_run(product)
    assert "Browser-Test ausgelassen" in (product.run_dir / "pr.md").read_text()


def test_a_tester_that_fails_never_stops_the_ticket(product, ui_change, monkeypatch):
    switch(product, "gate")
    inner = fake.run

    def run(role, values, cwd, out):
        if role == "tester":
            out.write_text("not json")
            return
        inner(role, values, cwd, out)
    monkeypatch.setattr(fake, "run", run)
    assert cli.main(product.args) == 0
    st = product.status()
    assert st["phase"] == "delivered" and st["tester"]["verdict"] == "skipped" and "test-report" in st["tester"]["why"]


# ---- the app ------------------------------------------------------------------------------------------------------

class Ctx:
    def __init__(self, tmp_path, profile=None, cfg=None):
        self.profile, self.ticket, self.status = profile or {}, 7, {"round": 1, "rework_rounds": 0}
        self.cfg = cfg or config.load_config()
        self.run_dir, self.workdir, self.log_dir = tmp_path / "run", tmp_path / "work", None
        self.run_dir.mkdir()
        self.events = []

    def emit(self, station, kind, **fields):
        self.events.append({"station": station, "kind": kind, **fields})


def test_the_app_starts_on_its_own_port_answers_and_is_stopped(tmp_path):
    ctx = Ctx(tmp_path)
    port = tester.free_port()
    url = f"http://127.0.0.1:{port}/"
    (tmp_path / "index.html").write_text("<h1>hello</h1>")
    proc, why = tester.start(ctx, tmp_path, f"{sys.executable} -m http.server $PORT --bind 127.0.0.1", url, port,
                             tmp_path / "app.log")
    try:
        assert why == "" and proc is not None and tester.answers(url)
        again, why = tester.start(ctx, tmp_path, "true", url, port, tmp_path / "app2.log")
        assert again is None and "antwortet schon" in why   # never test an address someone else already serves
    finally:
        tester.stop(proc)
    assert proc.poll() is not None and not tester.answers(url)


def test_an_app_that_ends_or_never_answers_is_reported_with_its_log(tmp_path):
    ctx = Ctx(tmp_path, cfg=deep_merge(config.load_config(), {"tester": {"ready_seconds": 2}}))
    port = tester.free_port()
    url = f"http://127.0.0.1:{port}/"
    proc, why = tester.start(ctx, tmp_path, "echo build failed; exit 3", url, port, tmp_path / "a.log")
    assert proc is None and "Code 3" in why and "build failed" in why
    proc, why = tester.start(ctx, tmp_path, "echo waiting; sleep 30", url, port, tmp_path / "b.log")
    assert proc is None and "antwortet nach 2 s nicht" in why and "waiting" in why
    assert tester.start(ctx, tmp_path, "", url, port, tmp_path / "c.log")[1].startswith("das Profil nennt keinen")


# ---- the browser server -------------------------------------------------------------------------------------------

def test_the_browser_server_comes_with_the_tester_and_gets_the_folders_of_its_run(tmp_path):
    cfg = load_config()
    assert cfg["mcp"]["playwright"]["enabled"] is False and mcp.servers(cfg, "tester") == {}
    on = deep_merge(cfg, {"pipeline": {"modes": {"tester": "advisory"}}})
    assert problems(on) == [] and list(mcp.servers(on, "tester")) == ["playwright"]
    assert mcp.servers(on, "implementer") == {} and mcp.servers(on, "reviewer") == {}
    ctx = Ctx(tmp_path, cfg=on)
    run_env = tester.env(ctx, "http://localhost:4321/app")
    spec = mcp.expand(on["mcp"]["playwright"], run_env)
    args = spec["args"]
    assert args[args.index("--output-dir") + 1] == str(tester.shots(ctx))
    assert args[args.index("--allowed-origins") + 1] == "http://localhost:4321"
    assert "--headless" in args and "--isolated" in args
    assert spec["env"]["PLAYWRIGHT_BROWSERS_PATH"] == str(tester.browsers(on))
    assert on["mcp"]["playwright"]["args"][args.index("--output-dir") + 1] == "${FACTORY_TESTER_OUT}"   # unchanged
    assert mcp.expand({"command": "x", "args": ["${NOPE}", "a${FACTORY_TESTER_URL}"]}, run_env)["args"] == \
        ["", "ahttp://localhost:4321/app"]


def test_a_run_gets_its_own_folders_in_the_server_configuration(tmp_path):
    server = tmp_path / "server"
    from test_mcp import SERVER
    server.write_text(SERVER)
    server.chmod(0o755)
    cfg = {"pipeline": {"modes": {"tester": "gate"}},
           "mcp": {"browser": {"enabled": False, "switched_by": "tester", "command": str(server),
                               "args": ["--out", "${FACTORY_TESTER_OUT}"], "tools": "write"}},
           "roles": {"tester": {"tools": "run", "mcp": ["browser"]}}}
    mcp.forget()
    loaded = mcp.prepare(cfg, "tester", env={"FACTORY_TESTER_OUT": "/tmp/run-1"}, folder=tmp_path / "cfg")
    assert loaded.offered == ["browser"] and len(loaded.allowed) == 3   # a role that runs may click and type
    assert json.loads(loaded.config.read_text())["mcpServers"]["browser"]["args"] == ["--out", "/tmp/run-1"]
    other = mcp.prepare(cfg, "tester", env={"FACTORY_TESTER_OUT": "/tmp/run-2"}, folder=tmp_path / "cfg")
    assert json.loads(other.config.read_text())["mcpServers"]["browser"]["args"] == ["--out", "/tmp/run-2"]
    cfg["mcp"]["browser"]["deny_tools"] = ["edit_design"]   # a tool no role gets, though the role may change things
    mcp.forget()
    denied = mcp.prepare(cfg, "tester", env={}, folder=tmp_path / "cfg")
    assert "mcp__browser__edit_design" not in denied.allowed and "mcp__browser__edit_design" in denied.denied
    mcp.forget()


def test_the_browser_never_runs_code_outside_the_sandbox_or_reads_local_files():
    spec = load_config()["mcp"]["playwright"]
    assert {"browser_run_code_unsafe", "browser_file_upload"} <= set(spec["deny_tools"])
    assert "--file-paths" in spec["args"] and "--allowed-origins" in spec["args"]


# ---- the report ---------------------------------------------------------------------------------------------------

def test_only_named_screenshots_are_kept_up_to_the_limit(tmp_path):
    ctx = Ctx(tmp_path, cfg=deep_merge(config.load_config(), {"tester": {"max_pictures": 2}}))
    tester.shots(ctx).mkdir(parents=True)
    for name in ("a.png", "b.png", "c.png", "unnamed.png"):
        (tester.shots(ctx) / name).write_bytes(fake.PNG)
    report = {"schema": "test-report/1", "verdict": "fail", "summary": "s", "criteria": [
        {"criterion": "One", "result": "pass", "steps": "", "observed": "ok",
         "pictures": [{"file": f"{tester.shots(ctx)}/a.png", "caption": "First view"}, {"file": "gone.png", "caption": "x"}]},
        {"criterion": "Two", "result": "fail", "steps": "Clicked Save.", "observed": "Nothing happens.",
         "pictures": [{"file": "b.png", "caption": "Second"}, {"file": "a.png", "caption": "Same view"},
                      {"file": "c.png", "caption": "Third"}]}],
        "console_errors": ["Error: boom"]}
    record = tester.keep(ctx, report)
    assert [p["file"] for c in record["criteria"] for p in c["pictures"]] == \
        ["01-First-view.png", "02-Second.png", "01-First-view.png"]   # the same screenshot is kept once
    assert record["dropped_pictures"] == 2 and sorted(p.name for p in tester.folder(ctx).iterdir()) == \
        ["01-First-view.png", "02-Second.png"]
    assert [c["criterion"] for c in tester.failures(record)] == ["Two"]
    text = tester.findings(record)
    assert "- Two: Nothing happens. (steps: Clicked Save.)" in text and "`Error: boom`" in text
    blocked = tester.findings({"verdict": "blocked", "summary": "The page stays white.", "criteria": []})
    assert "could not be used" in blocked and "stays white" in blocked
