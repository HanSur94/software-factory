"""The second harness: Codex CLI (factory/harness/codex.py).

The streams here are written in the format of the CLI's own event types (sdk/typescript/src/events.ts and
items.ts in openai/codex). They are not taken from a real run.
"""
import json
import os
from pathlib import Path

import pytest
import yaml

from factory import config, contracts, harness, prices, settings
from factory.agent import run_agent
from factory.config import ROOT, load_config
from factory.harness import Request, get
from factory.harness.codex import Events, shell_command


def line(**message):
    return json.dumps(message)


def item(kind, **fields):
    return line(type=kind, item=fields)


def stream(cwd="/work/wt-1"):
    return [
        line(type="thread.started", thread_id="0199-abc"),
        line(type="turn.started"),
        item("item.completed", id="item_0", type="reasoning", text="**Reading the diff**"),
        item("item.started", id="item_1", type="command_execution", command="/bin/zsh -lc 'git diff --stat\nsecond line'",
             aggregated_output="", status="in_progress"),
        item("item.completed", id="item_1", type="command_execution", command="/bin/zsh -lc 'git diff --stat\nsecond line'",
             aggregated_output=" src/a.py | 2 +-\n", exit_code=0, status="completed"),
        item("item.started", id="item_2", type="command_execution", command="bash -lc \"python3 -m pytest -q\"",
             aggregated_output="", status="in_progress"),
        item("item.completed", id="item_2", type="command_execution", command="bash -lc \"python3 -m pytest -q\"",
             aggregated_output="1 failed", exit_code=1, status="failed"),
        item("item.completed", id="item_3", type="file_change", status="completed",
             changes=[{"path": cwd + "/src/a.py", "kind": "update"}, {"path": cwd + "/tests/test_a.py", "kind": "add"}]),
        item("item.started", id="item_4", type="mcp_tool_call", server="docs", tool="search", arguments={"q": "x"}, status="in_progress"),
        item("item.completed", id="item_4", type="mcp_tool_call", server="docs", tool="search", arguments={"q": "x"},
             result={"content": [{"type": "text", "text": "found"}], "structured_content": None}, status="completed"),
        item("item.completed", id="item_5", type="web_search", query="pytest exit codes"),
        item("item.started", id="item_6", type="todo_list", items=[{"text": "fix", "completed": False}]),
        item("item.updated", id="item_6", type="todo_list", items=[{"text": "fix", "completed": True}]),
        item("item.completed", id="item_6", type="todo_list", items=[{"text": "fix", "completed": True}]),
        item("item.completed", id="item_7", type="agent_message", text="Looking at the tests."),
        item("item.completed", id="item_8", type="agent_message", text="Done: one finding."),
        line(type="turn.completed", usage={"input_tokens": 24763, "cached_input_tokens": 24448, "cache_write_input_tokens": 0,
                                           "output_tokens": 122, "reasoning_output_tokens": 64}),
    ]


def read(lines, cwd="/work/wt-1"):
    reader, happened = Events(cwd), []
    for text in lines:
        happened += reader.feed(text)
    return reader, happened


def test_the_reader_turns_codex_events_into_the_factorys():
    reader, happened = read(stream())
    assert [(h["type"], h.get("tool", "")) for h in happened] == [
        ("tool", "Bash"), ("result", ""), ("tool", "Bash"), ("result", ""), ("tool", "Edit"),
        ("tool", "mcp__docs__search"), ("result", ""), ("tool", "WebSearch"), ("tool", "TodoWrite"),
        ("text", ""), ("text", "")]
    assert happened[0]["text"] == "git diff --stat" and json.loads(happened[0]["input"])["command"].endswith("second line")
    assert happened[1] == {"type": "result", "text": " src/a.py | 2 +-\n", "error": False}
    assert happened[3]["error"] is True                                      # the command failed
    assert happened[4]["text"] == "src/a.py, tests/test_a.py"                 # paths as seen from the worktree
    assert happened[6]["text"] == '[{"type": "text", "text": "found"}]' and happened[7]["text"] == "pytest exit codes"
    assert reader.tools == {"Bash": 2, "Edit": 1, "mcp__docs__search": 1, "WebSearch": 1, "TodoWrite": 1}
    end = reader.final("gpt-6.2-sol")
    assert end.done and not end.error and end.text == "Done: one finding." and end.turns == 1
    # the cached part is inside input_tokens, as in the API: the factory keeps fresh and cached apart
    assert end.tokens == {"input": 315, "output": 122, "cache_read": 24448, "cache_write": 0}
    assert end.cost_usd == 0.0 and reader.spent() == end.tokens              # Codex names no price


def test_a_failed_turn_an_error_notice_and_a_dead_process():
    reader, happened = read([line(type="turn.started"), line(type="error", message="stream disconnected, retrying"),
                             item("item.completed", id="e1", type="error", message="command rejected"),
                             line(type="turn.failed", error={"message": "model overloaded"})])
    end = reader.final("m")
    assert happened == [{"type": "result", "text": "command rejected", "error": True}]
    assert end.done and end.error and end.kind == "turn.failed" and end.text == "model overloaded | stream disconnected, retrying"
    # a notice alone fails nothing
    reader, _ = read([line(type="error", message="reconnecting"), item("item.completed", id="m", type="agent_message", text="ok"),
                      line(type="turn.completed", usage={})])
    assert reader.final("m").done and not reader.final("m").error and reader.final("m").text == "ok"
    # the process died: what it printed last is what there is to say
    reader, _ = read(["error: unexpected argument '--frob' found", "", "[1, 2]", line(type="thread.started", thread_id="t")])
    end = reader.final("m")
    assert not end.done and reader.noise == ["error: unexpected argument '--frob' found"] and end.tokens == {}


def test_the_shell_wrapper_is_taken_off_a_command():
    assert shell_command("/bin/zsh -lc 'npm test'") == "npm test"
    assert shell_command('bash -lc "cat a | wc -l"') == "cat a | wc -l"
    assert shell_command("sh -c 'ls'") == "ls" and shell_command("npm test") == "npm test"


def test_reading_a_skill_file_counts_as_using_the_skill(tmp_path):
    pack = tmp_path / "plugins" / "superpowers"
    (pack / "skills" / "test-driven-development").mkdir(parents=True)
    read_it = f"/bin/zsh -lc 'cat {pack}/skills/test-driven-development/SKILL.md'"
    reader, _ = read([item("item.started", id="1", type="command_execution", command=read_it, status="in_progress"),
                      item("item.completed", id="1", type="command_execution", command=read_it, exit_code=0, status="completed"),
                      item("item.completed", id="2", type="command_execution", command="bash -lc 'ls skills'", exit_code=0, status="completed")])
    assert reader.skills == ["superpowers:test-driven-development"] and reader.tools == {"Bash": 2}
    codex = get("codex")
    req = Request(prompt="Do the work.\n", cwd=tmp_path, model="m", plugin_dirs=[pack, tmp_path / "missing"])
    sent = codex.prompt(req)
    assert sent.startswith("Do the work.\n\n## Where the skills are") and f"- superpowers: {pack}" in sent and "missing" not in sent
    assert codex.prompt(Request(prompt="Do the work.\n", cwd=tmp_path, model="m")) == "Do the work.\n"
    assert "Skill tool" not in codex.skill_instruction(True) and "only when this run reaches" in codex.skill_instruction(True)
    assert get("claude").prompt(req) == "Do the work.\n"                     # other harnesses send the prompt as it is


def test_a_run_is_started_in_codex_own_sandbox_and_without_one_on_a_throwaway_runner(tmp_path):
    codex = get("codex")
    req = Request(prompt="p", cwd=tmp_path, model="gpt-6.2-sol", effort="high", dirs=[tmp_path / "ticket"],
                  tools="read", agent_commands=["npm test"], fallback="gpt-6-luna", budget_usd=2.0, settings={})
    argv = codex.argv(req)
    assert argv[:3] == ["codex", "exec", "--json"] and argv[-1] == "-"       # the prompt comes on standard input
    assert argv[argv.index("--model") + 1] == "gpt-6.2-sol" and "--ephemeral" in argv and "--skip-git-repo-check" in argv
    given = [argv[i + 1] for i, a in enumerate(argv) if a == "-c"]
    assert given == ['approval_policy="never"', 'model_reasoning_effort="high"',
                     f'sandbox_workspace_write.writable_roots=["{tmp_path / "ticket"}"]',
                     "sandbox_workspace_write.network_access=false"]
    assert argv[argv.index("--sandbox") + 1] == "workspace-write"
    assert "--dangerously-bypass-approvals-and-sandbox" not in argv and "npm test" not in " ".join(argv)
    req.settings = {"codex": {"network": True}}
    assert "sandbox_workspace_write.network_access=true" in codex.argv(req)
    req.sandboxed, req.effort, req.command = True, None, "/opt/codex"
    argv = codex.argv(req)
    assert argv[0] == "/opt/codex" and "--dangerously-bypass-approvals-and-sandbox" in argv and "--sandbox" not in argv
    assert not any(a.startswith("model_reasoning_effort") for a in argv)


# ---- the real runner against a stand-in for the codex command ----------------------------

STUB = r'''#!/usr/bin/env python3
import json, os, sys
prompt = sys.stdin.read()
open(sys.argv[0] + ".seen", "w").write(json.dumps({"argv": sys.argv[1:], "prompt": prompt, "env": sorted(os.environ)}))
def say(**m): print(json.dumps(m), flush=True)
say(type="thread.started", thread_id="t1")
say(type="turn.started")
print("warning: something on stderr", file=sys.stderr, flush=True)
say(type="item.started", item={"id": "i1", "type": "command_execution", "command": "/bin/sh -lc 'git diff'", "status": "in_progress"})
say(type="item.completed", item={"id": "i1", "type": "command_execution", "command": "/bin/sh -lc 'git diff'", "aggregated_output": "", "exit_code": 0, "status": "completed"})
say(type="item.completed", item={"id": "i2", "type": "file_change", "changes": [{"path": os.getcwd() + "/review.json", "kind": "add"}], "status": "completed"})
if "FAIL" in prompt:
    say(type="turn.failed", error={"message": "quota exceeded"}); sys.exit(1)
say(type="item.completed", item={"id": "i3", "type": "agent_message", "text": "reviewed: " + prompt[:5]})
say(type="turn.completed", usage={"input_tokens": 1200000, "cached_input_tokens": 200000, "output_tokens": 100000, "reasoning_output_tokens": 50000})
'''


def codex_run(tmp_path, monkeypatch, prompt="hello", sandboxed=False, **agent):
    stub = tmp_path / "bin" / "codex"
    stub.parent.mkdir(exist_ok=True)
    stub.write_text(STUB)
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{stub.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("CODEX_API_KEY", "sk-codex-secret-0001")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "claude-secret-0001")
    monkeypatch.setenv("GH_TOKEN", "gh-secret-0001")
    if sandboxed:
        monkeypatch.setenv("FACTORY_SANDBOXED", "1")
    else:
        monkeypatch.delenv("FACTORY_SANDBOXED", raising=False)
    cfg = load_config()
    cfg["agent"].update(agent)
    cfg["roles"]["reviewer"].update(harness="codex", model="gpt-6.2-sol", fallback=None, timeout_minutes=1)
    assert config.problems(cfg) == []
    work = tmp_path / "wt-1"
    work.mkdir(exist_ok=True)
    result = run_agent(cfg, {"agent_commands": ["npm test"]}, "reviewer", prompt, work, model="gpt-6.2-sol", effort="medium",
                       budget_usd=1.0, dirs=[tmp_path / "ticket"], plugin_dirs=[])
    return result, json.loads((stub.parent / "codex.seen").read_text())


def test_a_role_runs_in_codex_and_reports_tokens_cost_and_tools(tmp_path, monkeypatch):
    result, seen = codex_run(tmp_path, monkeypatch)
    assert result.ok and result.text == "reviewed: hello" and result.harness == "codex" and result.model == "gpt-6.2-sol"
    assert result.tools == {"Bash": 1, "Edit": 1} and result.tool_calls == 2 and result.turns == 1
    assert result.tokens == {"input": 1000000, "output": 100000, "cache_read": 200000, "cache_write": 0}
    # 1.0 M fresh input at 2.00 $, 0.2 M cached at 0.10 $, 0.1 M output at 10.00 $
    assert result.cost_usd == pytest.approx(2.00 + 0.02 + 1.00)
    assert seen["prompt"] == "hello" and seen["argv"][0] == "exec" and "workspace-write" in seen["argv"]
    # Codex's own key reaches the run; another harness's key and the GitHub token do not
    assert "CODEX_API_KEY" in seen["env"] and "CLAUDE_CODE_OAUTH_TOKEN" not in seen["env"] and "GH_TOKEN" not in seen["env"]


def test_on_a_throwaway_runner_codex_runs_without_its_sandbox(tmp_path, monkeypatch):
    result, seen = codex_run(tmp_path, monkeypatch, sandboxed=True)
    assert result.ok and "--dangerously-bypass-approvals-and-sandbox" in seen["argv"] and "--sandbox" not in seen["argv"]


def test_a_failed_codex_run_says_why(tmp_path, monkeypatch):
    result, _ = codex_run(tmp_path, monkeypatch, prompt="FAIL please")
    assert not result.ok and result.error == "turn.failed: quota exceeded" and result.tools == {"Bash": 1, "Edit": 1}


def test_a_missing_codex_cli_is_said_plainly(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    cfg = load_config()
    cfg["roles"]["reviewer"].update(harness="codex", model="gpt-6.2-sol", fallback=None)
    result = run_agent(cfg, {}, "reviewer", "p", tmp_path, model="gpt-6.2-sol", effort=None, budget_usd=1.0, dirs=[], plugin_dirs=[])
    assert not result.ok and result.error == "agent command not found: codex"


# ---- prices ---------------------------------------------------------------------------------

def test_tokens_are_priced_with_the_table():
    cfg = {"agent": {"prices": {"m": {"input": 3.0, "output": 15.0}, "n": {"input": 2.0, "cached_input": 0.5, "cache_write": 2.5, "output": 8.0}}}}
    tokens = {"input": 1_000_000, "output": 200_000, "cache_read": 400_000, "cache_write": 100_000}
    assert prices.cost(cfg, "m", tokens) == pytest.approx(3.0 + 3.0 + 1.2 + 0.3)      # no cache price: the input price
    assert prices.cost(cfg, "n", tokens) == pytest.approx(2.0 + 1.6 + 0.2 + 0.25)
    assert prices.cost(cfg, "unknown", tokens) == 0.0 and prices.cost(cfg, "m", {}) == 0.0 and prices.cost({}, "m", tokens) == 0.0
    assert prices.known(cfg, "m") and not prices.known(cfg, "unknown")
    for model in get("codex").models:                                       # every model the page offers has a price
        assert prices.known(load_config(), model), model


def test_claude_keeps_the_cost_it_reports_itself(tmp_path):
    stub = tmp_path / "claude-stub"
    stub.write_text('#!/usr/bin/env python3\nimport json, sys\nsys.stdin.read()\n'
                    'print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "total_cost_usd": 0.25, '
                    '"result": "ok", "usage": {"input_tokens": 1000000, "output_tokens": 1000000}}))\n')
    stub.chmod(0o755)
    cfg = {"agent": {"command": str(stub), "rtk": False, "prices": {"m": {"input": 100.0, "output": 100.0}}},
           "roles": {"implementer": {"tools": "read", "timeout_minutes": 1}}}
    result = run_agent(cfg, {}, "implementer", "p", tmp_path, model="m", effort=None, budget_usd=1.0, dirs=[], plugin_dirs=[])
    assert result.ok and result.cost_usd == 0.25


# ---- configuration ----------------------------------------------------------------------------

def test_a_model_must_belong_to_the_roles_harness_and_have_a_price():
    cfg = load_config()
    assert harness.problems(cfg) == []
    cfg["roles"]["reviewer"]["harness"] = "codex"                            # still Claude's model
    found = harness.problems(cfg)
    assert len(found) == 1 and found[0].startswith("roles.reviewer.model: ") and "is a model of Claude Code" in found[0]
    cfg["roles"]["reviewer"].update(model="gpt-7-next", fallback="gpt-6-luna")
    found = harness.problems(cfg)
    assert len(found) == 1 and "'gpt-7-next' has no price in agent.prices" in found[0]
    cfg["agent"]["prices"]["gpt-7-next"] = {"input": 1.0, "output": 2.0}
    assert harness.problems(cfg) == [] and config.problems(cfg) == []
    contracts.validate(cfg, "config")
    cfg["roles"]["implementer"]["model"] = "gpt-6.2-sol"                     # a Codex model in Claude Code
    assert "is a model of Codex CLI, but the role runs in Claude Code" in harness.problems(cfg)[0]


def test_the_default_program_must_fit_the_default_harness():
    cfg = load_config()
    for role in cfg["roles"].values():
        role.update(model="gpt-6.2-sol", fallback=None)
    cfg["agent"]["harness"] = "codex"                                        # agent.command is still "claude"
    assert harness.problems(cfg) == ["agent.command: 'claude' is the program of Claude Code, but agent.harness is codex: "
                                     "set agent.command to 'codex'"]
    cfg["agent"]["command"] = "codex"
    assert harness.problems(cfg) == [] and harness.used(cfg) == ["codex"]
    assert harness.install(cfg, ["implementer"]) == ["@openai/codex@latest"]


def test_the_schema_takes_prices_and_the_codex_settings():
    cfg = load_config()
    cfg["agent"].update(codex={"network": True}, versions={"codex": "0.130.0"})
    contracts.validate(cfg, "config")
    for bad in ({"codex": {"sandbox": "off"}}, {"prices": {"m": {"input": 1.0}}}, {"prices": {"m": {"input": -1, "output": 1}}}):
        with pytest.raises(Exception):
            contracts.validate({**cfg, "agent": {**cfg["agent"], **bad}}, "config")


def test_the_runner_installs_codex_and_the_page_offers_it():
    cfg = load_config()
    cfg["roles"]["reviewer"].update(harness="codex", model="gpt-6.2-sol", fallback=None)
    assert harness.install(cfg, ["implementer", "reviewer"]) == ["@anthropic-ai/claude-code@latest", "@openai/codex@latest"]
    assert harness.install(cfg, ["reviewer"]) == ["@openai/codex@latest"]
    assert harness.used(cfg) == ["claude", "codex"]
    assert list(settings.secrets(cfg))[:2] == ["CLAUDE_CODE_OAUTH_TOKEN", "CODEX_API_KEY"]
    assert "CODEX_API_KEY" not in settings.secrets(load_config())            # a project without Codex needs no key for it
    assert {"gpt-6.2-sol", "claude-opus-5-5"} <= set(settings.models())
    assert ["codex", "Codex CLI"] in [[h.name, h.label] for h in harness.all_harnesses().values()]
    assert {"CODEX_API_KEY", "OPENAI_API_KEY"} <= harness.all_auth_env()


def test_the_workflows_hand_the_codex_key_to_every_job_that_runs_an_agent():
    for name in ("run-ticket.yml", "orchestrate.yml", "review-pr.yml", "maintenance.yml"):
        text = (ROOT / ".github" / "workflows" / name).read_text()
        flow = yaml.safe_load(text)
        declared = flow[True]["workflow_call"]["secrets"]                    # yaml reads the key `on` as True
        assert declared["CODEX_API_KEY"] == {"required": False}, name
        # wherever a job gets Claude's key, it gets Codex's too
        assert text.count("CODEX_API_KEY: ${{ secrets.CODEX_API_KEY }}") == text.count("CLAUDE_CODE_OAUTH_TOKEN: ${{ secrets.CLAUDE_CODE_OAUTH_TOKEN }}") > 0, name
    template = (ROOT / "templates" / "product" / ".github" / "workflows" / "factory.yml").read_text()
    assert template.count("CODEX_API_KEY: ${{ secrets.CODEX_API_KEY }}") == template.count("CLAUDE_CODE_OAUTH_TOKEN: ${{ secrets.CLAUDE_CODE_OAUTH_TOKEN }}") == 4
