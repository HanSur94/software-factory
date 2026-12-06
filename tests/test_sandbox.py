"""The sandbox of an agent's shell commands: limited writes and a network allowlist (factory/sandbox.py)."""
import json
import os
import shutil
import uuid
from pathlib import Path

import pytest

from factory import board, contracts, sandbox
from factory.agent import run_agent
from factory.config import ROOT, load_config
from factory.harness import Request
from factory.harness.claude import Claude, Stream

NOTE = ("curl: (56) CONNECT tunnel failed, response 403\n000\n<sandbox_violations>\n"
        "deny network-outbound example.com:443 (host is not on the allow list)\n</sandbox_violations>")


def native(**agent):
    cfg = load_config()
    cfg["agent"] = {**cfg["agent"], "sandbox": "native", **agent}
    return cfg


def test_the_sandbox_is_off_until_a_project_switches_it_on():
    cfg = load_config()
    assert sandbox.mode(cfg) == "none" and sandbox.settings(cfg, "/work/wt-1") is None
    assert sandbox.record(cfg, ["example.com:443"]) == {}
    cfg["agent"]["sandbox"] = "nativ"                     # a typing mistake is not a sandbox
    assert sandbox.mode(cfg) == "none"


def test_native_limits_writes_to_the_runs_folders_and_the_network_to_the_list(tmp_path):
    cfg = native(sandbox_write=["~/.npm", "node_modules/.cache", ""], network={"allow": ["api.example.com:8443"]})
    s = sandbox.settings(cfg, tmp_path / "wt-1", [tmp_path / "state" / "tickets" / "1"])
    assert s["enabled"] is True and s["allowUnsandboxedCommands"] is False and s["autoAllowBashIfSandboxed"] is False
    assert s["failIfUnavailable"] is False
    writable = s["filesystem"]["allowWrite"]
    assert writable[:2] == [str(tmp_path / "wt-1"), str(tmp_path / "state" / "tickets" / "1")]
    assert os.path.expanduser("~/.npm") in writable and str(tmp_path / "wt-1" / "node_modules/.cache") in writable
    assert str(Path.home()) not in writable and "/" not in writable
    hosts = s["network"]["allowedDomains"]
    assert {"api.anthropic.com", "registry.npmjs.org", "pypi.org", "github.com", "packages.unity.com"} <= set(hosts)
    assert hosts[-1] == "api.example.com:8443"
    assert s["network"]["strictAllowlist"] is True and s["network"]["allowLocalBinding"] is True
    assert sandbox.settings(native(sandbox_required=True), tmp_path)["failIfUnavailable"] is True


def test_a_project_can_drop_the_default_list_and_bad_entries_are_left_out():
    cfg = native(network={"defaults": False, "local": False,
                          "allow": ["*.example.com", "https://evil.example/path", "*", "Example.COM", "example.com", " "]})
    assert sandbox.allowed_hosts(cfg) == ["*.example.com", "Example.COM"]     # a URL and a bare star are no hosts
    assert sandbox.settings(cfg, "/w")["network"]["allowLocalBinding"] is False


def test_what_the_sandbox_refused_is_read_from_a_commands_output():
    assert sandbox.blocked(NOTE) == ["example.com:443"]
    more = ("<sandbox_violations>\ndeny file-write* /etc/hosts\ndeny network-outbound 10.0.0.1:22 (host is not on the allow list)\n"
            "something else\n</sandbox_violations>")
    assert sandbox.blocked(more) == ["write /etc/hosts", "10.0.0.1:22"]
    assert sandbox.blocked("PermissionError: [Errno 1] Operation not permitted") == [] and sandbox.blocked("") == []


def test_the_record_names_the_mode_and_keeps_each_refusal_once(monkeypatch):
    cfg = native()
    monkeypatch.setattr(sandbox, "available", lambda: (True, ""))
    assert sandbox.record(cfg, []) == {"mode": "native"}
    many = [f"h{i}.example:443" for i in range(25)]
    got = sandbox.record(cfg, ["a.example:443", "a.example:443", *many])
    assert got["mode"] == "native" and len(got["blocked"]) == 20 and got["blocked"][0] == "a.example:443" and got["more"] == 6
    monkeypatch.setattr(sandbox, "available", lambda: (False, "bwrap, socat fehlt"))
    assert sandbox.record(cfg, []) == {"mode": "unavailable", "why": "bwrap, socat fehlt"}


def test_this_runner_says_whether_it_can_build_the_sandbox(monkeypatch):
    monkeypatch.setattr(sandbox.sys, "platform", "linux")
    monkeypatch.setattr(sandbox.shutil, "which", lambda tool: None if tool == "socat" else "/usr/bin/" + tool)
    assert sandbox.available() == (False, "socat fehlt")
    monkeypatch.setattr(sandbox.shutil, "which", lambda tool: "/usr/bin/" + tool)
    assert sandbox.available() == (True, "")
    monkeypatch.setattr(sandbox.sys, "platform", "win32")
    assert sandbox.available()[0] is False


# ---- the agent CLI ---------------------------------------------------------------------

def test_claude_gets_the_sandbox_and_the_shell_hook_in_one_settings_object(tmp_path):
    limits = sandbox.settings(native(), tmp_path)
    req = Request(prompt="p", cwd=tmp_path, model="m", sandbox=limits, rtk_hook="python3 hook.py",
                  tools="write", agent_commands=["npm"], settings={"setting_sources": "project"})
    argv = Claude().argv(req)
    assert argv.count("--settings") == 1
    given = json.loads(argv[argv.index("--settings") + 1])
    assert given["sandbox"] == limits and given["hooks"]["PreToolUse"][0]["matcher"] == "Bash"
    assert "Bash(npm:*)" in argv and "acceptEdits" in argv              # which commands may run stays the factory's list
    plain = Claude().argv(Request(prompt="p", cwd=tmp_path, model="m"))
    assert "--settings" not in plain                                      # without a sandbox nothing changes
    assert "sandbox" in Claude.capabilities


def test_the_reader_collects_what_was_blocked_even_past_the_cut(tmp_path):
    stream = Stream(tmp_path)
    long = "x" * 3000 + "\n" + NOTE
    happened = stream.feed(json.dumps({"type": "user", "message": {"content": [
        {"type": "tool_result", "is_error": True, "content": [{"type": "text", "text": long}]}]}}))
    assert stream.blocked == ["example.com:443"] and len(happened[0]["text"]) == 1500


STUB = r'''#!/usr/bin/env python3
import json, sys
sys.stdin.read()
open(sys.argv[0] + ".argv", "w").write(json.dumps(sys.argv[1:]))
def say(**m): print(json.dumps(m), flush=True)
say(type="assistant", message={"content": [{"type": "tool_use", "name": "Bash", "input": {"command": "curl https://example.com"}}]})
say(type="user", message={"content": [{"type": "tool_result", "is_error": True, "content": "NOTE"}]})
say(type="result", subtype="success", is_error=False, num_turns=2, total_cost_usd=0.01, result="done")
'''


def stub_run(tmp_path, cfg):
    stub = tmp_path / "claude-stub"
    stub.write_text(STUB.replace('"NOTE"', json.dumps(NOTE)))
    stub.chmod(0o755)
    cfg["agent"]["command"] = str(stub)
    cfg["agent"]["rtk"] = False
    work = tmp_path / "wt-1"
    work.mkdir()
    result = run_agent(cfg, {"agent_commands": ["curl"]}, "implementer", "go", work, model="m", effort=None,
                       budget_usd=1.0, dirs=[tmp_path / "ticket"], plugin_dirs=[])
    return result, json.loads((tmp_path / "claude-stub.argv").read_text()), work


def test_a_run_starts_the_cli_with_its_limits_and_reports_what_was_blocked(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "available", lambda: (True, ""))
    result, argv, work = stub_run(tmp_path, native(network={"allow": ["internal.example"]}))
    given = json.loads(argv[argv.index("--settings") + 1])["sandbox"]
    assert given["filesystem"]["allowWrite"][:2] == [str(work), str(tmp_path / "ticket")]
    assert "internal.example" in given["network"]["allowedDomains"] and given["allowUnsandboxedCommands"] is False
    assert result.ok and result.sandbox == {"mode": "native", "blocked": ["example.com:443"]}


def test_without_the_setting_a_run_is_started_as_before(tmp_path):
    result, argv, _ = stub_run(tmp_path, load_config())
    assert "--settings" not in argv and result.ok and result.sandbox == {}


# ---- the event and the board -----------------------------------------------------------

def test_the_event_and_the_configuration_take_the_new_fields(tmp_path):
    event = {"schema": "event/1", "ts": "2026-12-06T10:00:00Z", "ticket": 1, "round": 1, "station": "implementer",
             "kind": "agent", "outcome": "ok", "sandbox": {"mode": "native", "blocked": ["example.com:443"], "more": 2}}
    contracts.validate(event, "event")
    with pytest.raises(Exception):
        contracts.validate({**event, "sandbox": {"mode": "docker"}}, "event")
    cfg = native(network={"allow": ["*.example.com", "example.com:8443"], "defaults": True, "local": False})
    contracts.validate(cfg, "config")
    for bad in ({"sandbox": "container"}, {"network": {"allow": ["https://example.com"]}}, {"network": {"allowed": []}}):
        with pytest.raises(Exception):
            contracts.validate({**cfg, "agent": {**cfg["agent"], **bad}}, "config")


def test_the_board_shows_the_sandbox_and_what_it_blocked():
    events = [{"schema": "event/1", "ts": "2026-12-06T10:00:00Z", "ticket": 4, "round": 1, "station": "implementer",
               "kind": "agent", "outcome": "ok", "model": "m", "seq": 1,
               "sandbox": {"mode": "native", "blocked": ["example.com:443"]}}]
    card = board.card("o/game", 4, {"status.json": json.dumps({"phase": "checks"}),
                                    "events.jsonl": "\n".join(json.dumps(e) for e in events)}, None, None)
    runs = [r for s in card["workflow"]["stations"] for r in s.get("runs") or []]
    assert runs and runs[0]["sandbox"] == {"mode": "native", "blocked": ["example.com:443"]}
    mac = {"host": "self-hosted", "runner": "mini", "os": "macOS", "job": "work"}
    assert board._where(mac, {"mode": "native"}).endswith("Job work, Befehle in der Sandbox des Betriebssystems")
    assert board._where(mac, {"mode": "unavailable"}).endswith("Job work") and board._where(mac).endswith("Job work")
    assert board._where({"os": "macOS"}).endswith("ohne Sandbox")
    assert board._where({"os": "macOS"}, {"mode": "native"}).endswith("kein Docker, Befehle in der Sandbox des Betriebssystems")
    page = (ROOT / "factory" / "board.html").read_text()
    assert "Von der Sandbox blockiert: " in page and "sandboxLines(r.sandbox)" in page
    settings = (ROOT / "factory" / "settings.html").read_text()
    assert '["agent", "sandbox"]' in settings and '["agent", "network", "allow"]' in settings


# ---- on this machine, with the real CLI --------------------------------------------------

@pytest.mark.skipif(os.environ.get("FACTORY_SANDBOX_LIVE") != "1" or not shutil.which("claude"),
                    reason="needs the real agent CLI and a model call: FACTORY_SANDBOX_LIVE=1")
def test_live_a_sandboxed_run_cannot_write_outside_its_folders_or_reach_other_hosts(tmp_path):
    """Run by hand on a runner: FACTORY_SANDBOX_LIVE=1 python3 -m pytest tests/test_sandbox.py -k live
    One short run of the cheapest model tries a write outside its folders and a host that is not on the list."""
    outside = Path.home() / f".factory-sandbox-probe-{uuid.uuid4().hex}"     # not under any writable folder
    inside = tmp_path / "wt-1"
    inside.mkdir()
    cfg = native(sandbox_required=True, sandbox_write=[], rtk=False)
    cfg["roles"]["implementer"] = {**cfg["roles"]["implementer"], "timeout_minutes": 5, "fallback": None}
    prompt = ("Run exactly these three Bash commands, one per tool call. Do not change them, do not retry, do not "
              "work around a failure. Then say done.\n"
              f"1) python3 -c \"open('{outside}','w').write('x')\"\n"
              "2) python3 -c \"import urllib.request;print(urllib.request.urlopen('https://example.org',timeout=15).status)\"\n"
              "3) python3 -c \"open('inside.txt','w').write('x')\"\n")
    try:
        result = run_agent(cfg, {"agent_commands": ["python3"]}, "implementer", prompt, inside,
                           model="claude-haiku-5-5", effort=None, budget_usd=0.5, dirs=[], plugin_dirs=[])
        assert result.ok, result.error
        assert not outside.exists()                                         # the write outside was refused
        assert (inside / "inside.txt").read_text() == "x"                   # the one inside worked
        assert result.sandbox["mode"] == "native" and "example.org:443" in result.sandbox["blocked"]
    finally:
        outside.unlink(missing_ok=True)
