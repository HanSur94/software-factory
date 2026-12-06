"""Comparison runs (factory/compare.py): a whole ticket in another agent CLI, and both runs side by side on the board."""
import json
import os

import pytest

from factory import board, cli, compare, plugins
from factory.config import ROOT, load_config, problems

from conftest import sh

# A stand-in for the `codex` program that does what each station is asked to leave behind (the outputs of the dry
# run, factory/fake.py) and reports in the CLI's own event format. It tells the station from the prompt alone.
STUB = r'''#!/usr/bin/env python3
import json, re, sys
sys.path.insert(0, %(root)r)
from pathlib import Path
from factory import fake
prompt = sys.stdin.read()
ROLE = {"Intake": "intake", "Planner": "planner", "Plan check": "plan_check", "Implementer": "implementer",
        "Implementer (rework)": "implementer", "Reviewer": "reviewer", "Judge": "judge",
        "Scenario writer": "scenario_writer", "Check triage": "checks", "Photographer": "photographer"}
role = ROLE[re.match(r"# Station: (.+)", prompt).group(1).strip()]
values = {}
for key, pattern in (("issue", r"Issue #(\d+): (.*)"), ("ticket", r"(?m)^ticket: (\d+)$"), ("manifest_path", r"- The scenarios: `([^`]+)`")):
    found = re.search(pattern, prompt)
    if found and key == "issue":
        values.update(issue_number=found.group(1), issue_title=found.group(2))
    elif found:
        values[key] = found.group(1)
out = re.search(r"Write `([^`]+)`", prompt)
with open(%(log)r, "a") as fh:
    fh.write(json.dumps({"role": role, "argv": sys.argv[1:], "cwd": str(Path.cwd())}) + "\n")
def say(**m): print(json.dumps(m), flush=True)
say(type="thread.started", thread_id="t1")
say(type="turn.started")
fake.run(role, values, Path.cwd(), Path(out.group(1)) if out else None)
say(type="item.completed", item={"id": "i1", "type": "command_execution", "command": "/bin/sh -lc 'git status'", "exit_code": 0, "status": "completed"})
say(type="item.completed", item={"id": "i2", "type": "agent_message", "text": "done: " + role})
say(type="turn.completed", usage={"input_tokens": 100000, "cached_input_tokens": 20000, "output_tokens": 10000})
'''


@pytest.fixture
def codex(tmp_path, monkeypatch):
    """A `codex` on the PATH; returns what it was called with, one entry per run."""
    log = tmp_path / "codex-calls.jsonl"
    stub = tmp_path / "bin" / "codex"
    stub.parent.mkdir()
    stub.write_text(STUB % {"root": str(ROOT), "log": str(log)})
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{stub.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("CODEX_API_KEY", "sk-codex-secret-0001")
    monkeypatch.setattr(plugins, "fetch", lambda cfg, workdir: [])   # no skill packs: nothing is cloned in a test
    return lambda: [json.loads(line) for line in log.read_text().splitlines()]


def events_of(folder):
    return [json.loads(line) for line in (folder / "events.jsonl").read_text().splitlines()]


def test_a_whole_ticket_runs_in_codex_next_to_the_ordinary_run(product, codex, monkeypatch):
    assert cli.main(product.args) == 0                                   # the ordinary run (a dry run, no CLI)
    monkeypatch.delenv("FACTORY_FAKE_AGENT")
    assert cli.main(product.args + ["--harness", "codex"]) == 0          # the same ticket again, every station in Codex

    place = product.work / "compare" / "codex"
    run_dir = place / "state" / "tickets" / "1"
    status = json.loads((run_dir / "status.json").read_text())
    agents = [e for e in events_of(run_dir) if e["kind"] == "agent"]
    judged = [e for e in events_of(run_dir) if e["station"] == "judge" and e["kind"] == "verdict"]
    assert status["phase"] == product.status()["phase"] == "delivered"
    assert {e["station"] for e in agents} >= {"intake", "planner", "plan_check", "implementer", "reviewer"}
    assert all(e["harness"] == "codex" and e["model"].startswith("gpt-") and e["outcome"] == "ok" for e in agents)
    assert all(e["cost_usd"] > 0 and e["tokens"] == {"input": 80000, "output": 10000, "cache_read": 20000, "cache_write": 0}
               for e in agents)
    assert judged and judged[-1]["outcome"] == "pass" and judged[-1]["model"].startswith("gpt-")
    assert status["spent_usd"] == pytest.approx(sum(e["cost_usd"] for e in agents) + sum(e.get("cost_usd", 0) for e in judged), abs=0.01)
    calls = codex()
    assert {c["role"] for c in calls} >= {"intake", "planner", "plan_check", "implementer", "reviewer", "judge"}
    assert all(c["argv"][0] == "exec" and "workspace-write" in c["argv"] for c in calls)   # not a throwaway runner: Codex's own sandbox

    # both results stay: two branches, two worktrees, two state folders
    assert status["branch"] == "factory/codex/1-add-a-thing" and product.status()["branch"] == "factory/1-add-a-thing"
    branches = sh(product.repo, "git", "branch", "--format=%(refname:short)").split()
    assert {"factory/1-add-a-thing", "factory/codex/1-add-a-thing"} <= set(branches)
    assert (place / "wt-1" / "FACTORY_DRYRUN.md").is_file() and (product.work / "wt-1" / "FACTORY_DRYRUN.md").is_file()


def test_the_board_puts_both_runs_of_a_ticket_side_by_side(product, codex, monkeypatch):
    cli.main(product.args)
    monkeypatch.delenv("FACTORY_FAKE_AGENT")
    cli.main(product.args + ["--harness", "codex"])
    folders = [str(product.work / "state"), str(product.work / "compare" / "codex" / "state")]

    data = board.board([], folders, "factory-state")

    (pair,) = data["comparisons"]
    first, second = pair["runs"]
    assert pair["number"] == 1 and pair["title"] == "Add a thing"
    assert (first["source"], second["source"]) == ("local:0", "local:1")
    assert first["harness"] == "Claude Code" and second["harness"] == "Codex CLI"
    assert second["cost"] > 0 and second["tokens_in"] >= 5 * 100000 and second["tokens_out"] >= 5 * 10000 and second["tool_calls"] >= 5
    assert second["reworks"] == 0 and "freigegeben" in second["review"] and second["models"][0].startswith("gpt-")
    ids = [st["id"] for st in pair["stations"]]
    assert ids[:3] == ["intake", "planner", "plan_check"] and "implementer" in ids
    assert second["stations"]["planner"]["cost"] > second["stations"]["intake"]["cost"] > 0   # the dearer model plans
    assert board.board([], folders[:1], "factory-state")["comparisons"] == []                # one run: nothing to compare
    page = (ROOT / "factory" / "board.html").read_text()
    assert "compareCards(data)" in page and "data.comparisons" in page


def test_runs_are_compared_only_within_one_project(tmp_path):
    def card(source, number):
        return {"source": source, "number": number, "title": "t", "column": "done", "step": "s",
                "workflow": {"stations": [], "totals": {"tokens": {}, "cost": 0, "work_seconds": 0, "wall_seconds": 0, "tools": {}},
                             "quality": {"reworks": 0}}}
    a, b = tmp_path / "a", tmp_path / "b"
    local = [str(a / "state"), str(a / "compare" / "codex" / "state"), str(b / "state"), str(a / "compare" / "claude" / "state")]
    assert compare.home(a / "compare" / "codex" / "state") == compare.home(a / "state") == a
    found = compare.pairs([card("local:0", 7), card("local:1", 7), card("local:2", 7), card("local:3", 7), card("local:1", 8),
                           card("gh:o/r", 7)], local)
    assert [(p["number"], [r["source"] for r in p["runs"]]) for p in found] == [(7, ["local:0", "local:1", "local:3"])]


def test_every_role_gets_a_model_of_the_other_harness():
    cfg = load_config()
    there = compare.in_harness(cfg, "codex")
    assert problems(there) == [] and cfg["roles"]["planner"]["model"].startswith("claude-")   # the original is untouched
    assert all(rc["harness"] == "codex" and rc["model"].startswith("gpt-") and not rc.get("fallback") for rc in there["roles"].values())
    assert there["roles"]["planner"]["model"] == cfg["agent"]["compare"]["codex"]["planner"]
    assert there["roles"]["implementer"]["model"] == cfg["agent"]["compare"]["codex"]["default"]
    assert there["agent"]["harness"] == "codex" and there["agent"]["command"] == "codex"
    assert there["delivery"]["branch_prefix"] == cfg["delivery"]["branch_prefix"] + "codex/"
    same = compare.in_harness(cfg, "claude")                                # already there: models and fallbacks stay
    assert same["roles"]["planner"] == {**cfg["roles"]["planner"], "harness": "claude"} and same["agent"]["command"] == "claude"
    with pytest.raises(SystemExit, match="not one of the harnesses"):
        compare.in_harness(cfg, "nonesuch")
    bare = {**cfg, "agent": {**cfg["agent"], "compare": {}}}
    with pytest.raises(SystemExit, match="agent.compare.codex.default"):
        compare.in_harness(bare, "codex")


def test_the_connect_page_asks_for_the_agents_access_not_for_one_providers():
    assert "Zugang zu Claude" not in (ROOT / "factory" / "connect.py").read_text() + (ROOT / "factory" / "settings.html").read_text()
