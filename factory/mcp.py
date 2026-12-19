"""MCP servers for single roles: tools an agent reaches only through such a server.

Agents run without any MCP server (agent.strict_mcp). Some tools exist only as one: a design file that can be read
only through its app's server, a design workspace with its own. So a server can be named in the configuration (`mcp`),
switched on per project, and given to the roles that list it (`roles.<role>.mcp`). Everything here is voluntary:

- A server is off until a project switches it on.
- Before a run the server is started once for a moment and asked for its tools. A server whose command is missing,
  that does not start or does not answer is left out, and the run goes on without it. The agent event says which
  servers a run had (`mcp_offered`), which were left out and why (`mcp_missing`), and which tools it called
  (`mcp_used`).
- A run gets a configuration file with only its role's servers, and may call only the tools the role is allowed:
  all of them for `tools: write` on a role that may write, otherwise only those that are known to change nothing
  (the server marks them with readOnlyHint, or the configuration names them under `read_tools`). Tools under
  `deny_tools` no role gets at all.
- `${NAME}` in a server's args or env stands for the variable NAME of the run's environment (expand), so a station
  can hand its server a folder of this run: the tester gives the browser server the folder for its screenshots.
"""
from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

PROTOCOL = "2025-06-18"
PROBE_SECONDS = 15.0
PROBE_KEEP = 600.0      # a probe's answer is used this long; a ticket asks many times in a row
NAME = re.compile(r"[A-Za-z0-9_-]+")
VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
PAGES = 20              # tools/list pages read at most

_probed: dict[tuple, tuple[float, list | None, str]] = {}


class Unavailable(Exception):
    """Why a server cannot be used on this runner; the message goes into the agent event."""


@dataclass
class Loaded:
    """What one run gets."""
    config: Path | None = None                          # the file for the CLI; None: no server
    offered: list[str] = field(default_factory=list)    # servers in that file
    missing: dict[str, str] = field(default_factory=dict)   # server -> why it was left out
    allowed: list[str] = field(default_factory=list)    # tool names in the CLI's form: mcp__<server>__<tool>
    denied: list[str] = field(default_factory=list)     # tools of an offered server the role may not call
    note: str = ""                                      # the part of the prompt about these servers

    def used(self, tools: dict) -> list[str]:
        """The MCP tools a run called, as `server/tool`, from the run's tool counts."""
        out = []
        for name in tools or {}:
            for server in self.offered:
                prefix = f"mcp__{server}__"
                if name.startswith(prefix):
                    out.append(f"{server}/{name[len(prefix):]}")
        return sorted(out)

    def record(self, tools: dict) -> dict:
        """For the agent event; empty when the role has no server at all."""
        if not self.offered and not self.missing:
            return {}
        return {"offered": list(self.offered), "missing": dict(self.missing), "used": self.used(tools)}


def switched_on(cfg: dict, spec: dict) -> bool:
    """`enabled`, or `switched_by: <station>` with that station's pipeline mode not off: the tester's browser comes
    with the tester, so a project switches on one thing, not two."""
    if spec.get("enabled"):
        return True
    station = spec.get("switched_by")
    modes = (cfg.get("pipeline") or {}).get("modes") or {}
    return bool(station) and str(modes.get(station) or "off") != "off"


def servers(cfg: dict, role: str) -> dict[str, dict | None]:
    """The servers a role names that are switched on, in the role's order. None: named but not configured."""
    known = cfg.get("mcp") or {}
    out: dict[str, dict | None] = {}
    for name in (cfg.get("roles") or {}).get(role, {}).get("mcp") or []:
        spec = known.get(name)
        if spec is None:
            out[name] = None
        elif switched_on(cfg, spec):
            out[name] = spec
    return out


def access(spec: dict, role_tools: str) -> str:
    """`write` only when the server allows it and the role may change things; else `read`."""
    return "write" if spec.get("tools", "read") == "write" and role_tools in ("write", "run") else "read"


def expand(spec: dict, env: dict | None = None) -> dict:
    """The spec with `${NAME}` in its args and env replaced by the run's variables; an unknown one becomes ""."""
    values = env if env is not None else os.environ

    def sub(text) -> str:
        return VARIABLE.sub(lambda m: str(values.get(m.group(1), "")), str(text))
    out = dict(spec)
    if spec.get("args"):
        out["args"] = [sub(a) for a in spec["args"]]
    if spec.get("env"):
        out["env"] = {k: sub(v) for k, v in spec["env"].items()}
    return out


def resolve(command: str) -> str:
    """The program a server's command names, or "" when this runner does not have it."""
    command = os.path.expanduser(str(command or ""))
    if not command:
        return ""
    if os.sep in command:
        return command if os.path.isfile(command) and os.access(command, os.X_OK) else ""
    return shutil.which(command) or ""


def _ask(proc, lines: "queue.Queue", ident: int, method: str, params: dict, deadline: float) -> dict:
    proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": ident, "method": method, "params": params}) + "\n")
    proc.stdin.flush()
    while True:
        left = deadline - time.time()
        if left <= 0:
            raise Unavailable(f"antwortet nicht auf `{method}`")
        try:
            line = lines.get(timeout=left)
        except queue.Empty:
            raise Unavailable(f"antwortet nicht auf `{method}`") from None
        if line is None:
            raise Unavailable("hat sich beendet, bevor es geantwortet hat")
        try:
            message = json.loads(line)
        except ValueError:
            continue   # a log line on stdout
        if not isinstance(message, dict) or message.get("id") != ident:
            continue   # a notification, or a request of the server to us
        if message.get("error"):
            raise Unavailable(f"`{method}` abgelehnt: {str((message['error'] or {}).get('message') or '')[:200]}")
        return message.get("result") or {}


def probe(spec: dict, env: dict | None = None, timeout: float | None = None) -> list[dict]:
    """Start the server, ask for its tools, stop it. Returns [{"name", "read_only"}]; raises Unavailable."""
    command = resolve(spec.get("command"))
    if not command:
        raise Unavailable(f"`{spec.get('command')}` gibt es auf diesem Runner nicht")
    timeout = float(timeout if timeout is not None else spec.get("probe_seconds") or PROBE_SECONDS)
    run_env = {**(env if env is not None else os.environ), **{k: str(v) for k, v in (spec.get("env") or {}).items()}}
    try:
        proc = subprocess.Popen([command, *[str(a) for a in spec.get("args") or []]], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=run_env,
                                start_new_session=True)
    except OSError as exc:
        raise Unavailable(f"startet nicht: {exc}") from None
    lines: queue.Queue = queue.Queue()

    def read():
        try:
            for line in proc.stdout:
                lines.put(line)
        except (OSError, ValueError):
            pass
        lines.put(None)

    threading.Thread(target=read, daemon=True).start()
    deadline = time.time() + timeout
    try:
        _ask(proc, lines, 1, "initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                                            "clientInfo": {"name": "software-factory", "version": "1"}}, deadline)
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        proc.stdin.flush()
        found, cursor = [], None
        for page in range(PAGES):
            answer = _ask(proc, lines, 2 + page, "tools/list", {"cursor": cursor} if cursor else {}, deadline)
            for tool in answer.get("tools") or []:
                if isinstance(tool, dict) and isinstance(tool.get("name"), str):
                    found.append({"name": tool["name"],
                                  "read_only": (tool.get("annotations") or {}).get("readOnlyHint") is True})
            cursor = answer.get("nextCursor")
            if not cursor:
                break
        return found
    except (BrokenPipeError, OSError):
        raise Unavailable("hat sich beendet, bevor es geantwortet hat") from None
    finally:
        try:
            proc.kill()
            proc.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass


def tools_of(spec: dict, env: dict | None = None) -> list[dict]:
    """probe(), remembered for a while: the stations of one ticket ask one after the other. Remembered by the spec as
    configured, so a server that gets a folder of each run (`${NAME}`) is not started again for every run."""
    key = (str(spec.get("command")), tuple(str(a) for a in spec.get("args") or []),
           tuple(sorted((spec.get("env") or {}).items())))
    hit = _probed.get(key)
    if hit and time.time() - hit[0] < PROBE_KEEP:
        if hit[1] is None:
            raise Unavailable(hit[2])
        return hit[1]
    try:
        found = probe(expand(spec, env), env)
    except Unavailable as exc:
        _probed[key] = (time.time(), None, str(exc))
        raise
    _probed[key] = (time.time(), found, "")
    return found


def forget() -> None:
    """Drop what the probes found (tests, and a runner whose servers changed)."""
    _probed.clear()


def entry(spec: dict) -> dict:
    """One server in the CLI's configuration file."""
    out = {"command": resolve(spec["command"]) or str(spec["command"]), "args": [str(a) for a in spec.get("args") or []]}
    if spec.get("env"):
        out["env"] = {k: str(v) for k, v in spec["env"].items()}
    return out


def _note(lines: list[tuple[str, str, str]]) -> str:
    if not lines:
        return ""
    return ("\n## MCP servers in this run\n\n"
            + "\n".join(f"- `{name}` ({'you may change things with it' if how == 'write' else 'read only'})"
                        + (f": {text}" if text else "") for name, how, text in lines)
            + "\n\nThese tools are an extra. If one fails or a server is gone, say so in your report and finish the "
              "work without it.\n")


def prepare(cfg: dict, role: str, harness=None, env: dict | None = None, folder: Path | None = None) -> Loaded:
    """Everything one run of a role needs for its MCP servers. Never raises: what does not work is left out."""
    wanted = servers(cfg, role)
    out = Loaded()
    if not wanted:
        return out
    if harness is not None and "mcp" not in harness.capabilities:
        out.missing = {name: f"{harness.label or harness.name} lädt keine MCP-Server" for name in wanted}
        return out
    role_tools = (cfg.get("roles") or {}).get(role, {}).get("tools", "read")
    config, notes = {}, []
    for name, spec in wanted.items():
        if spec is None:
            out.missing[name] = "nicht konfiguriert (Abschnitt mcp)"
            continue
        if not NAME.fullmatch(name):
            out.missing[name] = "der Name darf nur Buchstaben, Ziffern, _ und - enthalten"
            continue
        try:
            found = tools_of(spec, env)
        except Unavailable as exc:
            out.missing[name] = str(exc)[:300]
            continue
        except Exception as exc:   # a server is never a reason for a ticket to stop
            out.missing[name] = f"Probe fehlgeschlagen: {exc}"[:300]
            continue
        how = access(spec, role_tools)
        named = set(spec.get("read_tools") or [])
        never = set(spec.get("deny_tools") or [])   # tools no role gets, whatever it may do (code outside the sandbox)
        may = [t["name"] for t in found
               if t["name"] not in never and (how == "write" or t["read_only"] or t["name"] in named)]
        if not may:
            out.missing[name] = ("bietet keine Werkzeuge an" if not found else
                                 "kein Werkzeug ist als nur lesend bekannt (mcp.<name>.read_tools)")
            continue
        config[name] = entry(expand(spec, env))
        out.offered.append(name)
        out.allowed += [f"mcp__{name}__{t}" for t in may]
        out.denied += [f"mcp__{name}__{t['name']}" for t in found if t["name"] not in may]
        notes.append((name, how, " ".join(str(spec.get("note") or "").split())))
    if config:
        text = json.dumps({"mcpServers": config}, indent=1, sort_keys=True) + "\n"
        base = Path(folder) if folder else Path(tempfile.gettempdir()) / "software-factory-mcp"
        base.mkdir(parents=True, exist_ok=True)
        out.config = base / f"{role}-{hashlib.sha256(text.encode()).hexdigest()[:12]}.json"
        out.config.write_text(text)
        out.note = _note(notes)
    return out
