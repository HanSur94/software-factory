"""The designer before the build and the design check after it (factory/design.py, issues #82 and #83), run end to
end with canned station outputs: no model and no Pencil."""
import json
import re
import subprocess
from pathlib import Path

import pytest

from conftest import sh
from factory import cli, config, design, fake, gitops, hosts, plugins, stations
from factory.stations import StationError

real_fake = fake.run
GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]


def switch(product, **modes):
    """Profile overrides: pipeline modes, plus anything else as `key: value` lines under pipeline."""
    profile = product.repo / ".factory" / "profile.yaml"
    lines = "".join(f"    {k}: {v}\n" for k, v in modes.items() if k not in ("design", "design_check", "questions"))
    mode_list = ", ".join(f"{k}: {v}" for k, v in modes.items() if k in ("design", "design_check"))
    text = f"overrides:\n  pipeline:\n    modes: {{ {mode_list} }}\n" + lines
    if "questions" in modes:
        text += f"    questions: {modes['questions']}\n"
    profile.write_text(profile.read_text() + text)
    sh(product.repo, *GIT, "commit", "-qam", "design on")


def stations_run(product):
    return [e["station"] for e in product.events() if e["kind"] == "agent"]


def branch_files(product):
    return sh(product.repo, "git", "ls-tree", "-r", "--name-only", product.status()["branch"]).splitlines()


@pytest.fixture
def ui_plan(monkeypatch):
    """The planner marks its task as one users see; every station's values are kept per role."""
    seen = {}

    def run(role, values, cwd, out):
        seen.setdefault(role, []).append(dict(values))
        real_fake(role, values, cwd, out)
        if role == "planner":
            out.write_text(out.read_text().replace("    files: [FACTORY_DRYRUN.md]\n",
                                                   "    files: [FACTORY_DRYRUN.md]\n    ui: true\n"))
    monkeypatch.setattr(fake, "run", run)
    return seen


def test_without_the_switch_there_is_no_designer(product, ui_plan):
    assert cli.main(product.args) == 0
    st = product.status()
    assert st["phase"] == "delivered" and "design" not in st and "designer" not in stations_run(product)
    assert not any(f.startswith("design/") for f in branch_files(product))
    assert "design_block" in ui_plan["implementer"][0] and ui_plan["implementer"][0]["design_block"] == ""
    assert not (product.work / "plugins" / "awesome-design-md").exists()   # the reference pack is not even fetched


def test_advisory_designs_hands_over_and_builds_without_waiting(product, ui_plan):
    switch(product, design="advisory")
    assert cli.main(product.args) == 0
    st = product.status()
    assert st["phase"] == "delivered" and st["design_rounds"] == 1 and st["design_approved"] is True
    assert stations_run(product)[:4] == ["intake", "planner", "plan_check", "designer"]
    files = branch_files(product)
    # Pencil's <node>.png is named after its screen; the empty .pen document that was never saved is not committed.
    assert {"design/1/spec.md", "design/1/dry-run-screen.png"} <= set(files) and "design/1/dryRun1.png" not in files
    assert "design/1/design.pen" not in files
    record = st["design"]
    assert record["screens"][0]["file"] == "design/1/dry-run-screen.png" and record["ui_tasks"] == ["T1"]
    assert (product.run_dir / "design" / record["screens"][0]["shown"]).is_file()   # a copy for the issue and board
    block = ui_plan["implementer"][0]["design_block"]
    assert "design/1/spec.md" in block and "T1 – Leave a dry run marker" in block and "design/1/dry-run-screen.png" in block
    assert "after-dry-run-screen.png" in block
    comments = (product.run_dir / "comments.md").read_text()
    assert "**Design für dieses Ticket** (Runde 1)" in comments and "Jetzt beginnt die Umsetzung" in comments
    assert "**Design** (`design/1/`)" in (product.run_dir / "pr.md").read_text()
    designer = ui_plan["designer"][0]
    assert designer["pen_file"].name == "design.pen" and "first design round" in designer["feedback_block"]
    assert "no design system yet" in designer["system_block"]


def test_a_plan_without_an_interface_task_gets_no_design(product, ui_plan, monkeypatch):
    switch(product, design="gate")
    monkeypatch.setattr(fake, "run", real_fake)   # the dry run's task is a Markdown file: nothing users see
    assert cli.main(product.args) == 0
    st = product.status()
    assert st["phase"] == "delivered" and not st.get("design") and "designer" not in stations_run(product)
    assert any(e["station"] == "designer" and e["outcome"] == "skipped" for e in product.events())


def answer(product, body):
    hosts.LocalHost.answer(type("H", (), {"_human": lambda s: product.run_dir / "human-comments.jsonl"})(), body)


def test_gate_waits_for_approve(product, ui_plan):
    switch(product, design="gate")
    cli.main(product.args)
    st = product.status()
    assert st["waiting"]["reason"] == "design_approval" and st["phase"] == "design"
    assert "implementer" not in stations_run(product)
    assert "Antworte mit `/approve`" in (product.run_dir / "comments.md").read_text()
    answer(product, "/approve")
    assert cli.main(product.args) == 0
    st = product.status()
    assert st["phase"] == "delivered" and st["design_approved"] is True and st["design_rounds"] == 1
    assert stations_run(product).count("designer") == 1


def test_an_answer_goes_back_to_the_designer_until_the_rounds_are_used_up(product, ui_plan):
    switch(product, design="gate", max_design_rounds=2)
    cli.main(product.args)
    answer(product, "Make the button bigger.")
    assert cli.main(product.args) == 0   # round 2 is the last: it does not wait again
    st = product.status()
    assert st["phase"] == "delivered" and st["design_rounds"] == 2 and not st.get("waiting")
    assert "Make the button bigger." in ui_plan["designer"][1]["feedback_block"]
    assert "letzte Design-Runde" in (product.run_dir / "comments.md").read_text()


def test_assume_does_not_wait_for_the_design(product, ui_plan):
    switch(product, design="gate", questions="assume")
    assert cli.main(product.args) == 0
    st = product.status()
    assert st["phase"] == "delivered" and not st.get("waiting") and st["design_approved"] is True
    assert "ohne Freigabe" in json.dumps(st["notes"], ensure_ascii=False)


def test_whatever_the_designer_changes_outside_the_design_folder_is_undone(product, ui_plan, monkeypatch):
    switch(product, design="advisory")
    inner = fake.run

    def run(role, values, cwd, out):
        inner(role, values, cwd, out)
        if role == "designer":
            (Path(cwd) / "README.md").write_text("# changed by the designer\n")
            (Path(cwd) / "src").mkdir(exist_ok=True)
            (Path(cwd) / "src" / "app.css").write_text("body { color: red }\n")
    monkeypatch.setattr(fake, "run", run)
    assert cli.main(product.args) == 0
    files = branch_files(product)
    assert "src/app.css" not in files and "design/1/spec.md" in files
    readme = sh(product.repo, "git", "show", f"{product.status()['branch']}:README.md")
    assert readme == "# tiny"
    assert any(e["station"] == "designer" and e["kind"] == "guard" for e in product.events())


def test_a_designer_that_fails_does_not_stop_the_ticket(product, ui_plan, monkeypatch):
    switch(product, design="gate")
    monkeypatch.setattr(stations, "design", lambda *a, **k: (_ for _ in ()).throw(StationError("designer", "Pencil did not answer")))
    assert cli.main(product.args) == 0
    st = product.status()
    assert st["phase"] == "delivered" and not st.get("design") and st["design_approved"] is True
    assert "Pencil did not answer" in json.dumps(st["notes"])
    assert not any(f.startswith("design/") for f in branch_files(product))


# ---- the design check ------------------------------------------------------------------------------------------

def build_picture(product, ui_plan, monkeypatch):
    """The implementer saves a screenshot of the built screen, named after the design picture."""
    inner = fake.run

    def run(role, values, cwd, out):
        inner(role, values, cwd, out)
        if role == "implementer":
            inbox = product.work / "evidence" / "1"
            inbox.mkdir(parents=True, exist_ok=True)
            (inbox / "after-dry-run-screen.png").write_bytes(fake.PNG)
    monkeypatch.setattr(fake, "run", run)


def test_the_design_check_sends_blocking_differences_back(product, ui_plan, monkeypatch):
    switch(product, design="advisory", design_check="gate")
    build_picture(product, ui_plan, monkeypatch)
    inner = fake.run
    verdicts = iter(["changes", "pass"])

    def run(role, values, cwd, out):
        if role == "design_check":
            ui_plan.setdefault(role, []).append(dict(values))
            verdict = next(verdicts)
            finding = [{"screen": "Dry run screen", "text": "The marker is missing."}] if verdict == "changes" else []
            out.write_text(json.dumps({"schema": "design-check/1", "verdict": verdict, "blocking": finding, "minor": [],
                                       "pairs": [{"screen": "Dry run screen", "design": "x.png", "build": "y.png"}]}))
            return
        inner(role, values, cwd, out)
    monkeypatch.setattr(fake, "run", run)
    assert cli.main(product.args) == 0
    st = product.status()
    assert st["phase"] == "delivered" and st["rework_rounds"] == 1 and st["design_check"]["verdict"] == "pass"
    runs = stations_run(product)
    assert runs.count("design_check") == 2 and runs.index("rework") > runs.index("design_check")
    rework = ui_plan["implementer"][-1]   # the rework runs as the implementer
    assert rework["source"] == "design" and "The marker is missing." in rework["findings"]
    assert "design check" in rework["source_hint"] and "design/1/spec.md" in rework["design_block"]
    check = ui_plan["design_check"][0]
    assert "dry-run-screen" in check["designed"] and "dry-run-screen" in check["built"]
    body = (product.run_dir / "pr.md").read_text()
    assert "Design | Bau" in body   # the pair side by side (the check named files that are not there: matched by name)


def test_an_advisory_design_check_only_reports(product, ui_plan, monkeypatch):
    switch(product, design="advisory", design_check="advisory")
    build_picture(product, ui_plan, monkeypatch)
    inner = fake.run

    def run(role, values, cwd, out):
        if role == "design_check":
            out.write_text(json.dumps({"schema": "design-check/1", "verdict": "changes", "minor": [],
                                       "blocking": [{"screen": "Dry run screen", "text": "Too small."}]}))
            return
        inner(role, values, cwd, out)
    monkeypatch.setattr(fake, "run", run)
    assert cli.main(product.args) == 0
    st = product.status()
    assert st["phase"] == "delivered" and st["rework_rounds"] == 0 and st["design_check"]["verdict"] == "changes"
    assert "Dry run screen: Too small." in (product.run_dir / "pr.md").read_text()


def test_without_pictures_of_the_build_the_check_is_skipped(product, ui_plan):
    switch(product, design="advisory", design_check="gate")
    assert cli.main(product.args) == 0
    st = product.status()
    assert st["phase"] == "delivered" and st["design_check"]["verdict"] == "skipped"
    assert "design_check" not in stations_run(product)
    assert "Design-Abgleich ausgelassen" in (product.run_dir / "pr.md").read_text()


# ---- pieces -------------------------------------------------------------------------------------------------------

class Ctx:
    def __init__(self, profile=None, cfg=None):
        self.profile, self.ticket, self.status = profile or {}, 7, {}
        self.cfg = cfg or config.load_config()


def test_interface_tasks_come_from_the_planner_and_else_from_the_files():
    ctx = Ctx()
    marked = {"tasks": [{"id": "T1", "ui": False, "files": ["src/App.tsx"]}, {"id": "T2", "ui": True, "files": ["api.py"]}]}
    assert [t["id"] for t in design.ui_tasks(ctx, marked)] == ["T2"]   # the planner's word wins over the files
    unmarked = {"tasks": [{"id": "T1", "files": ["server/api.py", "tests/test_api.py"]},
                          {"id": "T2", "files": ["web/src/Panel.tsx"]}, {"id": "T3", "files": ["src/components/"]}]}
    assert [t["id"] for t in design.ui_tasks(ctx, unmarked)] == ["T2", "T3"]
    own = Ctx(profile={"evidence": {"ui_paths": ["app/views/**"]}})
    assert [t["id"] for t in design.ui_tasks(own, {"tasks": [{"id": "T1", "files": ["app/views/x.erb"]},
                                                              {"id": "T2", "files": ["src/components/"]}]})] == ["T1"]


def test_the_design_folder_and_the_projects_own_document_count_as_design():
    ctx = Ctx(profile={"design": {"dir": "docs/design", "file": "ui/app.pen"}})
    assert design.folder(ctx) == "docs/design/7"
    assert design.is_design_path(ctx, "docs/design/7/spec.md") and design.is_design_path(ctx, "ui/app.pen")
    assert not design.is_design_path(ctx, "docs/designer.md") and not design.is_design_path(ctx, "ui/app.css")


def test_the_design_system_comes_from_the_project_first(tmp_path):
    ctx = Ctx()
    assert design.system(ctx, tmp_path) == {"kind": "choose"}
    assert design.system(Ctx(profile={"design": {"reference": "linear.app"}}), tmp_path) == {"kind": "reference", "name": "linear.app"}
    (tmp_path / "design").mkdir()
    (tmp_path / "design" / "DESIGN.md").write_text("# ours\n")
    assert design.system(Ctx(profile={"design": {"reference": "linear.app"}}), tmp_path) == {"kind": "project", "path": "design/DESIGN.md"}


def test_pictures_are_named_after_their_screens(tmp_path):
    ctx = Ctx()
    folder = tmp_path / "design" / "7"
    folder.mkdir(parents=True)
    (folder / "aB3.png").write_bytes(fake.PNG)
    (folder / "x9.png").write_bytes(fake.PNG)
    screens = design.name_pictures(ctx, tmp_path, [{"name": "Settings, empty", "node": "aB3", "tasks": ["T1"]},
                                                   {"name": "Settings, empty", "node": "x9"},
                                                   {"name": "Not exported", "node": "zz"}])
    assert [s["file"] for s in screens] == ["design/7/settings-empty.png", "design/7/settings-empty-2.png"]
    assert sorted(p.name for p in folder.iterdir()) == ["settings-empty-2.png", "settings-empty.png"]


def test_the_size_limit_does_not_count_the_design(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    sh(repo, "git", "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("a\n")
    sh(repo, *GIT, "add", "-A")
    sh(repo, *GIT, "commit", "-qm", "init")
    base = sh(repo, "git", "rev-parse", "HEAD")
    (repo / "a.txt").write_text("a\nb\nc\n")
    (repo / "design" / "7").mkdir(parents=True)
    (repo / "design" / "7" / "screens.html").write_text("<div></div>\n" * 500)
    sh(repo, *GIT, "add", "-A")
    sh(repo, *GIT, "commit", "-qm", "change")
    assert gitops.changed_lines(repo, base) == 502
    assert gitops.changed_lines(repo, base, exclude=("design",)) == 2


def test_a_reference_pack_is_a_folder_to_read_and_never_a_plugin(tmp_path):
    cfg = config.load_config()
    cfg["pipeline"]["modes"]["design"] = "advisory"
    folder = plugins.plugin_dir(cfg, tmp_path, "awesome-design-md")
    folder.mkdir(parents=True)
    rc = cfg["roles"]["designer"]
    found = plugins.references(cfg, tmp_path, rc)
    assert [(n, f) for n, f, _ in found] == [("awesome-design-md", folder)] and "DESIGN.md" in found[0][2]
    assert "## Reference folders" in stations.references_note(found) and str(folder) in stations.references_note(found)
    assert "awesome-design-md" not in plugins.needed_by(rc)
    assert plugins.references(cfg, tmp_path, cfg["roles"]["implementer"]) == []


def test_the_implementer_needs_no_pencil_and_only_the_designer_has_it():
    cfg = config.load_config()
    assert cfg["roles"]["designer"]["mcp"] == ["pencil"] and cfg["mcp"]["pencil"]["tools"] == "write"
    assert "pencil" not in (cfg["roles"]["implementer"].get("mcp") or [])
    assert "pencil" not in (cfg["roles"]["reviewer"].get("mcp") or [])
    assert cfg["pipeline"]["modes"]["design"] == "off" and cfg["pipeline"]["modes"]["design_check"] == "off"


def test_the_board_shows_the_design_step_only_for_a_ticket_with_a_design(product, ui_plan):
    from factory import board
    switch(product, design="gate")
    cli.main(product.args)
    files = {n: (product.run_dir / n).read_text() for n in ("plan.md",) if (product.run_dir / n).exists()}
    flow = board.workflow(product.status(), {}, None, product.events(), files, None)
    ids = [s["id"] for s in flow["stations"]]
    assert ids[:5] == ["intake", "planner", "plan_check", "design", "implementer"]
    step = flow["stations"][3]
    assert step["state"] == "waiting" and step["summary"] == "1 Bilder, Runde 1" and step["runs"]
    assert [c["column"] for c in board.local_cards(product.work / "state")] == ["waiting"]
    plain = board.workflow({"phase": "implement"}, {}, None, [], {}, None)
    assert "design" not in [s["id"] for s in plain["stations"]]
