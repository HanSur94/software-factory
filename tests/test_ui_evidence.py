"""UI work: the UI/UX skill packs, the screenshot helper, and the photographer for an interface change without pictures."""

import json
import subprocess
import sys

import pytest

from factory import board, evidence, plugins, stations
from factory.config import ROOT, load_config
from factory.harness.claude import allowed_tools

from test_evidence import git, make_ctx, png

pytestmark = pytest.mark.packs   # two of these tests fetch, from repositories of their own


def commit(repo, files: dict) -> None:
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "change")


# ---- skill packs -----------------------------------------------------------------------------------------------

def test_a_pack_in_a_folder_of_its_repository_loads_that_folder_and_its_scripts(tmp_path):
    cfg = {"plugins": {
        "ui": {"repo": "o/ui", "ref": "0" * 40, "enabled": True, "commands": ["python3 {dir}/scripts/search.py"]},
        "fd": {"repo": "o/all", "ref": "1" * 40, "enabled": True, "path": "plugins/fd/"},
        "off": {"repo": "o/off", "ref": "2" * 40, "enabled": False}}}
    (tmp_path / "plugins" / "ui").mkdir(parents=True)
    (tmp_path / "plugins" / "fd").mkdir(parents=True)          # cloned, but the folder it names is not there yet
    assert plugins.plugin_dir(cfg, tmp_path, "ui") == tmp_path / "plugins" / "ui"
    assert plugins.plugin_dir(cfg, tmp_path, "fd") == tmp_path / "plugins" / "fd" / "plugins" / "fd"
    assert plugins.available(cfg, tmp_path, "ui") and not plugins.available(cfg, tmp_path, "fd")
    (tmp_path / "plugins" / "fd" / "plugins" / "fd").mkdir(parents=True)
    assert plugins.available(cfg, tmp_path, "fd") and not plugins.available(cfg, tmp_path, "off")
    assert plugins.commands(cfg, tmp_path, ["ui", "fd"]) == [f"python3 {tmp_path}/plugins/ui/scripts/search.py"]


def upstream(tmp_path, name, files: dict) -> tuple:
    """A repository a pack is cloned from, and its commit."""
    repo = tmp_path / "upstream" / name
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    commit(repo, files)
    return repo, git(repo, "rev-parse", "HEAD")


def test_fetch_checks_out_the_pinned_commit_and_of_a_collection_only_the_packs_folder(tmp_path, monkeypatch):
    ui, ui_ref = upstream(tmp_path, "ui", {".claude-plugin/plugin.json": "{}", "scripts/search.py": "print(1)\n"})
    many, many_ref = upstream(tmp_path, "many", {"plugins/fd/skills/fd/SKILL.md": "# fd\n",
                                                 "plugins/other/skills/other/SKILL.md": "# other\n"})
    monkeypatch.setattr(plugins, "source", lambda spec: str(tmp_path / "upstream" / spec["repo"]))
    cfg = {"plugins": {"ui": {"repo": "ui", "ref": ui_ref, "enabled": True},
                       "fd": {"repo": "many", "ref": many_ref, "enabled": True, "path": "plugins/fd"},
                       "off": {"repo": "ui", "ref": ui_ref, "enabled": False}}}
    work = tmp_path / "work"
    assert plugins.fetch(cfg, work) == ["ui", "fd"]
    assert git(work / "plugins" / "ui", "rev-parse", "HEAD") == ui_ref
    assert git(work / "plugins" / "fd", "rev-parse", "HEAD") == many_ref
    assert (plugins.plugin_dir(cfg, work, "fd") / "skills" / "fd" / "SKILL.md").is_file()
    assert not (work / "plugins" / "fd" / "plugins" / "other").exists()       # the other packs stay out
    assert plugins.available(cfg, work, "ui") and plugins.available(cfg, work, "fd") and not (work / "plugins" / "off").exists()

    commit(ui, {"scripts/search.py": "print(2)\n"})                           # the pin moves: the clone follows
    cfg["plugins"]["ui"]["ref"] = git(ui, "rev-parse", "HEAD")
    assert plugins.fetch(cfg, work) == ["ui", "fd"]
    assert (work / "plugins" / "ui" / "scripts" / "search.py").read_text() == "print(2)\n"


def test_a_pack_that_cannot_be_fetched_is_left_out_and_the_others_still_come(tmp_path, monkeypatch, capsys):
    ui, ui_ref = upstream(tmp_path, "ui", {"skills/a/SKILL.md": "# a\n"})
    monkeypatch.setattr(plugins.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(plugins, "source", lambda spec: str(tmp_path / "upstream" / spec["repo"]))
    cfg = {"plugins": {"gone": {"repo": "nowhere", "ref": "0" * 40, "enabled": True},
                       "wrong-commit": {"repo": "ui", "ref": "1" * 40, "enabled": True},
                       "wrong-folder": {"repo": "ui", "ref": ui_ref, "enabled": True, "path": "plugins/none"},
                       "ui": {"repo": "ui", "ref": ui_ref, "enabled": True}}}
    work = tmp_path / "work"
    assert plugins.fetch(cfg, work) == ["ui"]
    said = capsys.readouterr().out
    for name in ("gone", "wrong-commit", "wrong-folder"):
        assert not plugins.available(cfg, work, name) and not (work / "plugins" / name).exists(), name
        assert f"plugin {name} not fetched" in said
    assert plugins.available(cfg, work, "ui")


def test_a_missing_pack_takes_its_skills_along_and_only_writing_roles_get_a_packs_scripts(tmp_path):
    ctx, _ = make_ctx(tmp_path)
    ctx.cfg["plugins"] = {
        "ui": {"repo": "o/ui", "ref": "0" * 40, "enabled": True, "commands": ["python3 {dir}/scripts/search.py"]},
        "fd": {"repo": "o/all", "ref": "1" * 40, "enabled": True, "path": "plugins/fd"},
        "off": {"repo": "o/off", "ref": "2" * 40, "enabled": False}}
    for name in ("ui", "off"):
        (ctx.workdir / "plugins" / name).mkdir(parents=True)              # fd was not fetched; off is switched off
    script = f"python3 {ctx.workdir}/plugins/ui/scripts/search.py"
    implementer = {"tools": "write", "skills": ["simplify", "ui:ui", "fd:fd", "off:x"]}
    assert stations.station_skills(ctx, implementer) == (["ui"], ["simplify", "ui:ui"], [script])
    reviewer = {"tools": "read", "skills": ["code-review", "ui:ui"], "sensitive_skills": ["security-review"]}
    assert stations.station_skills(ctx, reviewer) == (["ui"], ["code-review", "ui:ui"], [])     # reads, runs nothing
    assert stations.station_skills(ctx, reviewer, sensitive=True)[1] == ["code-review", "ui:ui", "security-review"]
    (ctx.workdir / "plugins" / "fd" / "plugins" / "fd").mkdir(parents=True)                      # now it is there
    assert stations.station_skills(ctx, implementer)[:2] == (["fd", "ui"], ["simplify", "ui:ui", "fd:fd"])


def test_the_factory_offers_ui_skills_to_implementer_and_reviewer_only_with_a_condition():
    cfg = load_config()
    for role in ("implementer", "reviewer"):
        rc = cfg["roles"][role]
        assert "ui-ux-pro-max:ui-ux-pro-max" in rc["skills"] and "ui-ux-pro-max" in plugins.needed_by(rc)
        assert "only when" in rc["skill_when"]["ui-ux-pro-max:ui-ux-pro-max"]
    assert "frontend-design:frontend-design" in cfg["roles"]["implementer"]["skill_when"]
    assert cfg["plugins"]["frontend-design"]["path"] == "plugins/frontend-design"
    assert "quick-reference.md" in cfg["roles"]["reviewer"]["skill_when"]["ui-ux-pro-max:ui-ux-pro-max"]
    assert cfg["plugins"]["ui-ux-pro-max"]["commands"] == ["python3 {dir}/.claude/skills/ui-ux-pro-max/scripts/search.py"]
    for name in ("ui-ux-pro-max", "frontend-design"):
        assert cfg["plugins"][name]["enabled"] and len(cfg["plugins"][name]["ref"]) == 40
    assert cfg["roles"]["photographer"]["tools"] == "run" and (ROOT / cfg["roles"]["photographer"]["prompt"]).is_file()


def test_helpers_are_allowed_even_to_a_role_that_runs_no_project_commands():
    tools = allowed_tools("read", ["npm"], [], ["python3 /f/shot.py"])
    assert "Bash(python3 /f/shot.py:*)" in tools and "Bash(npm:*)" not in tools
    assert "Bash(npm:*)" in allowed_tools("write", ["npm"], [], [])


def test_the_prompt_lists_the_helpers_among_the_programs(tmp_path, monkeypatch):
    monkeypatch.delenv("FACTORY_SANDBOXED", raising=False)
    ctx, _ = make_ctx(tmp_path, profile={"agent_commands": ["npm"]})
    note = stations.commands_note(ctx, {"tools": "write"}, evidence.commands(ctx, "implementer"))
    assert "`npm`" in note and f"`{evidence.shot_command()}`" in note
    assert evidence.commands(ctx, "reviewer") == [] and evidence.commands(ctx, "photographer") == [evidence.shot_command()]


# ---- which changes are interface changes -------------------------------------------------------------------------

def test_interface_files_by_kind_and_folder_and_never_tests():
    assert evidence.is_ui("web/src/chat.ts") and evidence.is_ui("app/styles/site.css") and evidence.is_ui("src/Card.tsx")
    assert evidence.is_ui("Assets/UI/Menu.uxml")
    assert not evidence.is_ui("factory/evidence.py") and not evidence.is_ui("src/server/api.ts")
    assert not evidence.is_ui("web/src/chat.test.ts") and not evidence.is_ui("web/tests/chat.ts")
    assert not evidence.is_ui("README.md")
    # A project that names its interface files decides alone.
    assert evidence.is_ui("netloom/view_sim.py", ["netloom/view_*.py"]) and not evidence.is_ui("web/a.css", ["src/**"])


# ---- the photographer -------------------------------------------------------------------------------------------

def test_an_interface_change_without_pictures_gets_the_photographer_once(tmp_path):
    ctx, repo = make_ctx(tmp_path)
    commit(repo, {"web/src/card.ts": "export const x = 1\n", "server.py": "x = 1\n"})
    asked = []

    def photograph(files):
        asked.append(files)
        png(evidence.inbox(ctx) / "after-card.png")
        return ""

    record = evidence.ensure(ctx, repo, evidence.gather(ctx, repo), photograph)
    assert asked == [["web/src/card.ts"]] and [i["title"] for i in record["items"]] == ["card"]
    assert evidence.ensure(ctx, repo, record, photograph) == record and len(asked) == 1


def test_no_photographer_for_a_change_nobody_sees_or_one_that_has_pictures(tmp_path):
    ctx, repo = make_ctx(tmp_path)
    commit(repo, {"server.py": "x = 1\n"})
    calls = []
    assert evidence.ensure(ctx, repo, {}, calls.append) == {} and calls == []
    commit(repo, {"web/a.css": "a {}\n"})
    png(evidence.inbox(ctx) / "after-a.png")
    record = evidence.gather(ctx, repo)
    assert evidence.ensure(ctx, repo, record, calls.append)["items"] and calls == []
    ctx.cfg["evidence"]["enabled"] = False
    assert evidence.ensure(ctx, repo, {}, calls.append) == {} and calls == []


def test_still_no_picture_is_said_on_the_board_in_the_pull_request_and_to_the_reviewer(tmp_path):
    ctx, repo = make_ctx(tmp_path)
    commit(repo, {"web/src/card.ts": "export const x = 1\n"})
    record = evidence.ensure(ctx, repo, {}, lambda files: "npm run dev is not an allowed command")
    assert record["missing"] == ["web/src/card.ts"] and record["why"] == "npm run dev is not an allowed command"
    assert json.loads((ctx.run_dir / "evidence.json").read_text())["missing"] == ["web/src/card.ts"]
    assert any(json.loads(line).get("kind") == "missing" for line in (ctx.run_dir / "events.jsonl").read_text().splitlines())
    pr = "\n".join(evidence.pr_section(ctx))
    assert "keine Bilder" in pr and "`web/src/card.ts`" in pr and "npm run dev" in pr
    seen = board.evidence_of((ctx.run_dir / "evidence.json").read_text())
    assert seen["items"] == [] and seen["missing"] == ["web/src/card.ts"] and "npm" in seen["why"]
    review = evidence.note(ctx, "reviewer")
    assert "needs a human" in review and "web/src/card.ts" in review and evidence.note(ctx, "judge") == ""
    # A later round asks nobody again, and says why from the first try.
    again = evidence.ensure(ctx, repo, {}, lambda files: (_ for _ in ()).throw(AssertionError("asked twice")))
    assert again["why"] == "npm run dev is not an allowed command"


def test_a_failing_photographer_never_stops_the_ticket(tmp_path):
    ctx, repo = make_ctx(tmp_path)
    commit(repo, {"web/a.css": "a {}\n"})

    def broken(files):
        raise RuntimeError("budget gone")

    record = evidence.ensure(ctx, repo, {}, broken)
    assert record["missing"] == ["web/a.css"] and "budget gone" in record["why"]


def test_the_implementer_learns_how_to_take_a_screenshot(tmp_path):
    ctx, _ = make_ctx(tmp_path, profile={"evidence": {"view": "npm --prefix web run dev, then http://localhost:5173"}})
    note = evidence.note(ctx, "implementer")
    assert evidence.shot_command() in note and "localhost:5173" in note and "--click" in note


# ---- the screenshot helper ---------------------------------------------------------------------------------------

def test_the_screenshot_helper_runs_on_its_own_and_says_what_is_missing(tmp_path):
    shot = ROOT / "factory" / "shot.py"
    help_text = subprocess.run([sys.executable, str(shot), "--help"], capture_output=True, text=True, cwd=tmp_path)
    assert help_text.returncode == 0 and "--click" in help_text.stdout
    sys.path.insert(0, str(shot.parent))
    try:
        import shot as helper   # noqa: PLC0415 - the helper is a script, not part of the package's imports
    finally:
        sys.path.pop(0)
    a = helper.parse(["http://x", str(tmp_path / "a.png"), "--click", "#open"])
    assert helper.with_chrome(a, tmp_path / "a.png") == "clicks and element shots need Playwright for Python"


# ---- pictures that a later job of the ticket lost, and the note that says what would help ------------------------

def missing_events(ctx):
    return [json.loads(line) for line in (ctx.run_dir / "events.jsonl").read_text().splitlines()
            if json.loads(line).get("kind") == "missing"]


def test_a_later_job_keeps_the_pictures_the_first_one_took(tmp_path):
    import shutil
    ctx, repo = make_ctx(tmp_path)
    commit(repo, {"web/src/card.ts": "export const x = 1\n"})

    def photograph(files):
        png(evidence.inbox(ctx) / "after-card.png")
        return ""
    first = evidence.ensure(ctx, repo, evidence.gather(ctx, repo), photograph)
    assert [i["title"] for i in first["items"]] == ["card"] and not first["items"][0].get("earlier")

    shutil.rmtree(ctx.workdir / "evidence")          # a new job: its scratch space has no inbox, no mark
    ctx.status["rework_rounds"] = 1
    commit(repo, {"web/src/card.ts": "export const x = 2\n"})
    never = lambda files: (_ for _ in ()).throw(AssertionError("the photographer is asked once per ticket"))
    again = evidence.ensure(ctx, repo, evidence.gather(ctx, repo), never)
    assert [(i["title"], i["source"], i.get("earlier")) for i in again["items"]] == [("card", "agent", True)]
    assert "missing" not in again and again["carried"] == 1 and missing_events(ctx) == []
    assert (ctx.run_dir / "evidence" / again["items"][0]["file"]).read_bytes()
    assert "aus einer früheren Runde" in "\n".join(evidence.pr_section(ctx))
    assert "earlier round" in evidence.note(ctx, "reviewer")
    assert board.evidence_of((ctx.run_dir / "evidence.json").read_text())["items"][0]["earlier"] is True


def test_in_the_same_job_an_emptied_inbox_is_not_filled_from_the_last_round(tmp_path):
    ctx, repo = make_ctx(tmp_path)
    commit(repo, {"web/a.css": "a {}\n"})
    png(evidence.inbox(ctx) / "after-a.png")
    assert evidence.gather(ctx, repo)["items"]
    for p in evidence.inbox(ctx).iterdir():          # the photographer deleted a wrong picture
        p.unlink()
    record = evidence.ensure(ctx, repo, evidence.gather(ctx, repo), lambda files: "the view needs a backend")
    assert record["items"] == [] and record["missing"] == ["web/a.css"]


def test_the_note_names_the_missing_profile_settings_and_the_warning_comes_once(tmp_path):
    ctx, repo = make_ctx(tmp_path)
    commit(repo, {"web/a.css": "a {}\n"})
    record = evidence.ensure(ctx, repo, {}, lambda files: "no start command found")
    assert record["unconfigured"] is True
    pr = "\n".join(evidence.pr_section(ctx))
    assert "`evidence.view`" in pr and "`evidence.capture`" in pr and ".factory/profile.yaml" in pr
    events_now = missing_events(ctx)
    assert len(events_now) == 1 and "evidence.view" in events_now[0]["detail"]
    evidence.ensure(ctx, repo, {}, lambda files: "")                       # the next round: same files, no new event
    assert len(missing_events(ctx)) == 1
    commit(repo, {"web/b.css": "b {}\n"})
    evidence.ensure(ctx, repo, {}, lambda files: "")                       # more files: said again
    assert len(missing_events(ctx)) == 2

    (tmp_path / "v").mkdir()
    told, repo2 = make_ctx(tmp_path / "v", profile={"evidence": {"view": "make serve, then http://localhost:8000"}})
    commit(repo2, {"web/a.css": "a {}\n"})
    record = evidence.ensure(told, repo2, {}, lambda files: "the view needs a login")
    assert "unconfigured" not in record and "evidence.view" not in "\n".join(evidence.pr_section(told))


def test_the_helper_types_and_presses_keys_in_the_order_given(tmp_path):
    shot = ROOT / "factory" / "shot.py"
    sys.path.insert(0, str(shot.parent))
    try:
        import shot as helper   # noqa: PLC0415 - the helper is a script, not part of the package's imports
    finally:
        sys.path.pop(0)
    a = helper.parse(["http://x", str(tmp_path / "a.png"), "--click", "#parts", "--fill", "#search", "LDO",
                      "--press", "Enter", "--click", "text=First hit"])
    assert a.steps == [("click", "#parts"), ("fill", "#search", "LDO"), ("press", "Enter"), ("click", "text=First hit")]
    assert a.click == ["#parts", "text=First hit"]
    typed = helper.parse(["http://x", str(tmp_path / "b.png"), "--fill", "#q", "x"])
    assert helper.with_chrome(typed, tmp_path / "b.png") == "clicks and element shots need Playwright for Python"
    assert helper.parse(["http://x", str(tmp_path / "c.png")]).steps == []
    assert "--fill" in (ROOT / "stations" / "photographer.md").read_text()
