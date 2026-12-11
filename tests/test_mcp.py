"""MCP servers for single roles (factory/mcp.py): opt-in, limited to the role's tools, never needed for a run."""
import json
import sys

import pytest

from factory import mcp
from factory.config import ROOT, deep_merge, load_config, problems
from factory.harness import Request, get

# A stand-in for an MCP server over stdio: three tools, one marked read-only, one read-only by its nature but unmarked.
SERVER = r'''#!/usr/bin/env python3
import json, sys, time
mode = sys.argv[1] if len(sys.argv) > 1 else ""
if mode == "die":
    sys.exit(2)
if mode == "silent":
    time.sleep(30)
print("server starting, this is a log line", flush=True)
TOOLS = [{"name": "read_design", "annotations": {"readOnlyHint": True}}, {"name": "list_files"},
         {"name": "edit_design", "annotations": {"readOnlyHint": False}}]
for line in sys.stdin:
    m = json.loads(line)
    if "id" not in m:
        continue
    if m["method"] == "initialize":
        result = {"protocolVersion": m["params"]["protocolVersion"], "capabilities": {"tools": {}},
                  "serverInfo": {"name": "stand-in", "version": "1"}}
    elif m["method"] == "tools/list" and mode == "pages":
        cursor = m["params"].get("cursor")
        result = {"tools": TOOLS[:1], "nextCursor": "more"} if not cursor else {"tools": TOOLS[1:]}
    elif m["method"] == "tools/list":
        result = {"tools": [] if mode == "empty" else TOOLS}
    else:
        print(json.dumps({"jsonrpc": "2.0", "id": m["id"], "error": {"code": -32601, "message": "unknown"}}), flush=True)
        continue
    print(json.dumps({"jsonrpc": "2.0", "method": "notifications/message", "params": {}}), flush=True)
    print(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": result}), flush=True)
'''

# A stand-in for the claude command: writes down how it was called and calls one MCP tool.
CLI = r'''#!/usr/bin/env python3
import json, sys
from pathlib import Path
prompt = sys.stdin.read()
Path(__file__).with_name("called.json").write_text(json.dumps({"argv": sys.argv[1:], "prompt": prompt}))
def say(**m): print(json.dumps(m), flush=True)
say(type="system", subtype="init")
if "--mcp-config" in sys.argv:
    say(type="assistant", message={"content": [{"type": "tool_use", "name": "mcp__design__read_design", "input": {}}]})
    say(type="assistant", message={"content": [{"type": "tool_use", "name": "mcp__design__read_design", "input": {}}]})
say(type="assistant", message={"content": [{"type": "tool_use", "name": "Read", "input": {"file_path": "a.py"}}]})
say(type="result", subtype="success", is_error=False, num_turns=2, total_cost_usd=0.1, result="done")
'''


@pytest.fixture(autouse=True)
def fresh_probes():
    mcp.forget()
    yield
    mcp.forget()


@pytest.fixture
def server(tmp_path):
    path = tmp_path / "design-server"
    path.write_text(SERVER)
    path.chmod(0o755)
    return path


def make_cfg(server, tmp_path, *modes, **spec):
    cli = tmp_path / "claude-stub"
    cli.write_text(CLI)
    cli.chmod(0o755)
    return {"agent": {"command": str(cli)},
            "mcp": {"design": {"enabled": True, "command": str(server), "args": list(modes), "tools": "write",
                               "note": "Build to the design the ticket names.", **spec},
                    "other": {"enabled": True, "command": str(server), "args": list(modes)},
                    "off": {"enabled": False, "command": str(server)}},
            "roles": {"implementer": {"tools": "write", "mcp": ["design", "off"], "timeout_minutes": 1},
                      "reviewer": {"tools": "read", "mcp": ["design"], "timeout_minutes": 1},
                      "planner": {"tools": "read", "timeout_minutes": 1}}}


def called(tmp_path):
    return json.loads((tmp_path / "called.json").read_text())


def run(cfg, role, tmp_path):
    from factory.agent import run_agent
    return run_agent(cfg, {}, role, "do it", tmp_path, model="m", effort="low", budget_usd=1.0, dirs=[tmp_path],
                     plugin_dirs=[])


# ---- off by default ----------------------------------------------------------------------------------------------

def test_without_a_server_the_command_line_is_as_before(tmp_path, monkeypatch):
    monkeypatch.delenv("FACTORY_SANDBOXED", raising=False)
    cfg = load_config()
    assert all(not spec["enabled"] for spec in cfg["mcp"].values())           # shipped switched off
    assert mcp.servers(cfg, "implementer") == {} and mcp.prepare(cfg, "implementer") == mcp.Loaded()
    req = Request(prompt="p", cwd=tmp_path, model="m", tools="write", agent_commands=["npm test"])
    cmd = get("claude").argv(req)
    assert "--mcp-config" not in cmd and "--disallowedTools" not in cmd and "--strict-mcp-config" in cmd
    assert not [a for a in cmd if a.startswith("mcp__")]

    plain = make_cfg(tmp_path / "none", tmp_path)
    del plain["mcp"]                                                           # roles name servers, nothing is configured
    result = run(plain, "planner", tmp_path)
    assert result.ok and result.mcp == {} and "--mcp-config" not in called(tmp_path)["argv"]
    assert called(tmp_path)["prompt"] == "do it"


def test_a_project_switches_a_server_on_in_its_overrides():
    cfg = deep_merge(load_config(), {"mcp": {"pencil": {"enabled": True}}})
    assert problems(cfg) == []
    assert list(mcp.servers(cfg, "designer")) == ["pencil"]   # the designer is the only one that draws (issue #82)
    assert mcp.servers(cfg, "implementer") == {} and mcp.servers(cfg, "reviewer") == {}
    assert mcp.servers(cfg, "planner") == {} and mcp.servers(cfg, "judge") == {}
    spec = mcp.servers(cfg, "designer")["pencil"]
    assert spec["args"] == ["--app", "desktop", "--agent", "claudeCodeCLI"] and spec["note"]   # the rest stays as shipped
    assert spec["open"] == ["open", "-g", "-a", "Pen"]
    assert mcp.access(spec, "write") == "write" and mcp.access(spec, "read") == "read"
    assert mcp.access(deep_merge(spec, {"tools": "read"}), "write") == "read"                 # a project may narrow it
    assert problems(deep_merge(load_config(), {"mcp": {"x": {"enabled": True}}}))            # no command
    assert problems(deep_merge(load_config(), {"mcp": {"x": {"command": "x", "tools": "all"}}}))
    assert problems(deep_merge(load_config(), {"mcp": {"bad name": {"command": "x"}}}))


# ---- the probe ---------------------------------------------------------------------------------------------------

def test_the_probe_asks_the_server_for_its_tools(server):
    tools = mcp.probe({"command": str(server)})
    assert tools == [{"name": "read_design", "read_only": True}, {"name": "list_files", "read_only": False},
                     {"name": "edit_design", "read_only": False}]
    assert mcp.probe({"command": str(server), "args": ["pages"]}) == tools     # a list in several pages


@pytest.mark.parametrize("spec, why", [
    ({"command": "no-such-program-of-the-factory"}, "gibt es auf diesem Runner nicht"),
    ({"command": "/nowhere/server"}, "gibt es auf diesem Runner nicht"),
    ({"command": "SERVER", "args": ["die"]}, "hat sich beendet"),
    ({"command": "SERVER", "args": ["silent"], "probe_seconds": 0.4}, "antwortet nicht"),
    ({"command": sys.executable, "args": ["-c", "print('hello')"]}, "hat sich beendet"),      # no MCP server at all
])
def test_a_server_that_is_missing_or_does_not_answer_is_unavailable(server, spec, why):
    spec = {**spec, "command": str(server) if spec["command"] == "SERVER" else spec["command"]}
    with pytest.raises(mcp.Unavailable) as said:
        mcp.probe(spec)
    assert why in str(said.value)


# ---- what a role gets --------------------------------------------------------------------------------------------

def test_a_role_gets_only_its_servers_and_only_the_tools_it_may_call(server, tmp_path):
    cfg = make_cfg(server, tmp_path)
    writer = mcp.prepare(cfg, "implementer", folder=tmp_path / "cfg")
    assert writer.offered == ["design"] and writer.missing == {}               # `off` is switched off, `other` not named
    assert json.loads(writer.config.read_text()) == {"mcpServers": {"design": {"command": str(server), "args": []}}}
    assert writer.allowed == ["mcp__design__read_design", "mcp__design__list_files", "mcp__design__edit_design"]
    assert writer.denied == [] and "`design` (you may change things with it): Build to the design" in writer.note

    reader = mcp.prepare(cfg, "reviewer", folder=tmp_path / "cfg")              # a role that only reads
    assert reader.allowed == ["mcp__design__read_design"]
    assert reader.denied == ["mcp__design__list_files", "mcp__design__edit_design"]
    assert "`design` (read only)" in reader.note and reader.config != writer.config

    cfg["mcp"]["design"].update(tools="read", read_tools=["list_files"])      # the server itself is read-only
    mcp.forget()
    limited = mcp.prepare(cfg, "implementer", folder=tmp_path / "cfg")
    assert limited.allowed == ["mcp__design__read_design", "mcp__design__list_files"]
    assert limited.denied == ["mcp__design__edit_design"]

    assert mcp.prepare(cfg, "planner", folder=tmp_path / "cfg") == mcp.Loaded()   # names no server: sees none


def test_the_command_line_carries_the_file_and_the_tool_names(tmp_path, monkeypatch):
    monkeypatch.delenv("FACTORY_SANDBOXED", raising=False)
    req = Request(prompt="p", cwd=tmp_path, model="m", tools="write", agent_commands=["npm test"],
                  mcp_config=tmp_path / "r.json", mcp_allowed=["mcp__design__read_design"],
                  mcp_denied=["mcp__design__edit_design"])
    cmd = get("claude").argv(req)
    assert cmd[cmd.index("--mcp-config") + 1] == str(tmp_path / "r.json") and "--strict-mcp-config" in cmd
    allowed = cmd[cmd.index("--allowedTools") + 1:cmd.index("--disallowedTools")]
    assert "mcp__design__read_design" in allowed and "Bash(npm test:*)" in allowed
    assert cmd[cmd.index("--disallowedTools") + 1:] == ["mcp__design__edit_design"]
    req.sandboxed = True                                                       # every tool is allowed there: forbid
    boxed = get("claude").argv(req)
    assert "--allowedTools" not in boxed and "mcp__design__read_design" not in boxed
    assert boxed[boxed.index("--disallowedTools") + 1:] == ["mcp__design__edit_design"]


def test_a_run_gets_its_servers_and_reports_what_it_called(server, tmp_path, monkeypatch):
    monkeypatch.delenv("FACTORY_SANDBOXED", raising=False)
    cfg = make_cfg(server, tmp_path)
    result = run(cfg, "reviewer", tmp_path)
    assert result.ok and result.mcp == {"offered": ["design"], "missing": {}, "used": ["design/read_design"]}
    was = called(tmp_path)
    file = was["argv"][was["argv"].index("--mcp-config") + 1]
    assert list(json.loads(open(file).read())["mcpServers"]) == ["design"]
    assert "mcp__design__read_design" in was["argv"] and "mcp__design__edit_design" in was["argv"][was["argv"].index("--disallowedTools"):]
    assert was["prompt"].startswith("do it") and "## MCP servers in this run" in was["prompt"]

    assert run(cfg, "planner", tmp_path).mcp == {}                              # another role of the same ticket
    assert "--mcp-config" not in called(tmp_path)["argv"] and "MCP servers" not in called(tmp_path)["prompt"]


@pytest.mark.parametrize("change, why", [
    ({"command": "no-such-program-of-the-factory"}, "gibt es auf diesem Runner nicht"),
    ({"args": ["die"]}, "hat sich beendet"),
    ({"args": ["silent"], "probe_seconds": 0.4}, "antwortet nicht"),
    ({"args": ["empty"]}, "bietet keine Werkzeuge an"),
])
def test_a_server_that_fails_never_stops_the_run(server, tmp_path, monkeypatch, change, why):
    monkeypatch.delenv("FACTORY_SANDBOXED", raising=False)
    cfg = make_cfg(server, tmp_path)
    cfg["mcp"]["design"].update(change)
    result = run(cfg, "implementer", tmp_path)
    assert result.ok and result.text == "done"
    assert result.mcp["offered"] == [] and why in result.mcp["missing"]["design"] and result.mcp["used"] == []
    was = called(tmp_path)
    assert "--mcp-config" not in was["argv"] and was["prompt"] == "do it"


def test_what_else_leaves_a_server_out(server, tmp_path):
    cfg = make_cfg(server, tmp_path)
    cfg["roles"]["implementer"]["mcp"] = ["design", "unknown"]
    cfg["mcp"]["design"]["tools"] = "read"
    cfg["mcp"]["design"]["args"] = []
    one = mcp.prepare(cfg, "implementer", folder=tmp_path / "cfg")
    assert one.offered == ["design"] and "nicht konfiguriert" in one.missing["unknown"]

    class Plain:                                                               # a harness that cannot load servers
        name, label, capabilities = "plain", "Plain CLI", frozenset({"tool_allowlist"})
    none = mcp.prepare(cfg, "implementer", Plain(), folder=tmp_path / "cfg")
    assert none.config is None and none.offered == [] and "Plain CLI lädt keine MCP-Server" in none.missing["design"]

    cfg["mcp"]["only-writes"] = {"enabled": True, "command": str(server), "args": ["pages"], "read_tools": []}
    cfg["roles"]["reviewer"]["mcp"] = ["only-writes"]
    monkey = mcp.tools_of
    try:
        mcp.tools_of = lambda spec, env=None: [{"name": "edit", "read_only": False}]
        assert "nur lesend" in mcp.prepare(cfg, "reviewer", folder=tmp_path / "cfg").missing["only-writes"]
    finally:
        mcp.tools_of = monkey


def test_a_probe_is_remembered_for_the_next_station(server, tmp_path, monkeypatch):
    cfg = make_cfg(server, tmp_path)
    asked = []
    real = mcp.probe
    monkeypatch.setattr(mcp, "probe", lambda spec, env=None, timeout=None: asked.append(1) or real(spec, env, timeout))
    for _ in range(3):
        assert mcp.prepare(cfg, "implementer", folder=tmp_path / "cfg").offered == ["design"]
    assert len(asked) == 1
    cfg["mcp"]["design"]["command"] = "no-such-program-of-the-factory"
    for _ in range(2):
        assert mcp.prepare(cfg, "implementer", folder=tmp_path / "cfg").offered == []
    assert len(asked) == 2                                                     # a failure is remembered as well


# ---- events, board and settings page ------------------------------------------------------------------------------

def test_the_event_and_the_pages_show_the_servers_of_a_run():
    schema = json.loads((ROOT / "contracts" / "event.schema.json").read_text())
    for key in ("mcp_offered", "mcp_missing", "mcp_used"):
        assert key in schema["properties"]
    assert "mcp" in get("claude").capabilities
    source = (ROOT / "factory" / "board.py").read_text() + (ROOT / "factory" / "stations.py").read_text()
    for key in ("mcp_offered", "mcp_missing", "mcp_used"):
        assert key in source
    page = (ROOT / "factory" / "board.html").read_text()
    for text in ("MCP benutzt: ", "MCP angeboten, nicht benutzt: ", "MCP übersprungen: "):
        assert text in page
    settings = (ROOT / "factory" / "settings.html").read_text()
    assert 'title: "MCP-Server"' in settings and '["mcp", name, "enabled"]' in settings and '["roles", name, "mcp"]' in settings
