"""The executing agent: one fresh, headless run per station, in the harness the role names.

What a CLI is called, which flags it takes and what it prints lives in factory/harness.
This file is the part every harness shares: the scrubbed environment, the timeout, the
live view of the session, and the AgentResult a station gets back.
"""
from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import harness as harnesses
from . import mcp as mcps
from . import prices
from . import rtk as rtks
from . import sandbox as sandboxes
from .config import sandboxed

# Agents and project checks get a scrubbed environment: no GitHub token, nothing
# of the runner beyond what a build needs.
ENV_KEEP = {
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TERM", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TZ",
    "CI", "RUNNER_OS", "RUNNER_TEMP", "SSL_CERT_FILE", "NODE_EXTRA_CA_CERTS", "XDG_CONFIG_HOME",
}


def clean_env(cfg: dict, profile: dict, harness: harnesses.Harness | None = None) -> dict:
    """The environment of an agent run (with its harness, which adds the model credentials) or of a project check."""
    keep = set(ENV_KEEP) | set(cfg.get("agent", {}).get("env_passthrough") or [])
    keep |= set(profile.get("env_passthrough") or [])
    if harness:
        keep |= harness.auth_env | harness.env_keep
    env = {k: v for k, v in os.environ.items() if k in keep and v != ""}  # an unset secret arrives as ""
    env.update({k: str(v) for k, v in (profile.get("env") or {}).items()})
    return env


@dataclass
class AgentResult:
    ok: bool
    text: str = ""
    error: str = ""
    cost_usd: float = 0.0
    duration_s: float = 0.0
    model: str = ""
    skills: list = field(default_factory=list)   # skills the agent actually invoked, in order
    turns: int = 0
    tool_calls: int = 0
    subagents: int = 0
    tools: dict = field(default_factory=dict)    # tool name -> number of calls
    tokens: dict = field(default_factory=dict)   # input, output, cache_read, cache_write
    context_peak: int = 0                        # most tokens in the context window at any point of the run
    context_window: int = 0                      # size of the model's context window
    sandbox: dict = field(default_factory=dict)  # the sandbox of the run's commands: mode, and what it refused
    subscription: dict = field(default_factory=dict)   # window -> {start, end, resets_at}: share of the plan's limit used
    rtk: dict = field(default_factory=dict)      # commands RTK shortened and tokens it saved (estimate), when it ran
    mcp: dict = field(default_factory=dict)      # MCP servers of the run: offered, missing (why), used (server/tool)
    harness: str = ""


def redact(text: str) -> str:
    """Take credentials out of anything that is written down. An agent that prints its
    environment must not put the model token into the ticket's history."""
    for key in (*sorted(harnesses.all_auth_env()), "FACTORY_GH_TOKEN", "FACTORY_REVIEW_TOKEN", "FACTORY_PUSH_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        value = os.environ.get(key) or ""
        if len(value) >= 8 and not value.startswith("http"):
            text = text.replace(value, "[entfernt]")
    return text


def runtime_info() -> dict:
    """Where this process runs: shown on the board for every station."""
    container = Path("/.dockerenv").exists() or Path("/run/.containerenv").exists()
    if os.environ.get("GITHUB_ACTIONS") == "true":
        hosted = os.environ.get("RUNNER_ENVIRONMENT", "") == "github-hosted"
        system = " ".join(x for x in (os.environ.get("RUNNER_OS"), os.environ.get("ImageOS"), os.environ.get("RUNNER_ARCH")) if x)
        return {"host": "github-hosted" if hosted else "self-hosted", "os": system, "container": container,
                "runner": os.environ.get("RUNNER_NAME", ""), "job": os.environ.get("GITHUB_JOB", ""),
                "sandboxed": sandboxed()}
    return {"host": "local", "os": f"{platform.system()} {platform.release()} {platform.machine()}",
            "container": container, "runner": "", "job": "", "sandboxed": sandboxed()}


def run_agent(
    cfg: dict, profile: dict, role: str, prompt: str, cwd: Path, *,
    model: str, effort: str | None, budget_usd: float, dirs: list[Path], plugin_dirs: list[Path],
    on_tool=None, on_event=None, env_extra: dict | None = None, extra_commands: list[str] = (),
) -> AgentResult:
    rc = cfg["roles"][role]
    ac = cfg.get("agent", {})
    h = harnesses.for_role(cfg, role)
    box = sandboxed()
    if not box and not h.capabilities & {"tool_allowlist", "own_sandbox"}:
        return AgentResult(False, error=f"{h.label} cannot be limited to named commands and has no sandbox of its "
                                        "own, so it only runs on a sandboxed runner", model=model, harness=h.name)
    default = harnesses.name_for({"agent": ac}, role) == h.name   # agent.command names the default harness's CLI
    req = harnesses.Request(
        prompt=prompt, cwd=cwd, model=model, effort=effort, budget_usd=budget_usd, fallback=rc.get("fallback"),
        dirs=list(dirs), plugin_dirs=list(plugin_dirs), tools=rc.get("tools", "read"),
        agent_commands=list(profile.get("agent_commands") or []), extra_commands=list(extra_commands), sandboxed=box,
        command=(ac.get("command") if default else "") or "", settings=ac)
    env = {**clean_env(cfg, profile, h), **(env_extra or {})}
    if "sandbox" in h.capabilities:   # agent.sandbox: native; a harness without one runs as before, and says so
        req.sandbox = sandboxes.settings(cfg, cwd, dirs)
    # agent.sandbox: container: the whole CLI of this run in a throwaway container, whatever the harness.
    contained, no_container = sandboxes.mode(cfg) == "container", ""
    if contained:
        contained, no_container = sandboxes.container_available(cfg)
        if not contained and ac.get("sandbox_required"):
            return AgentResult(False, error=f"sandbox: no container on this runner ({no_container}), and "
                                            "agent.sandbox_required is set", model=model, harness=h.name,
                               sandbox=sandboxes.contained(cfg, no_container))
    if contained and "own_sandbox" in h.capabilities:
        req.sandboxed = True   # the container is the sandbox; a sandbox inside one needs rights a container lacks
    # RTK's hook is a program of the runner; it is not in the container.
    rtk = rtks.find(cfg) if "shell_hook" in h.capabilities and not contained else ""
    if rtk:
        req.rtk_hook = rtks.hook_command()
        req.rtk_allowed = [] if box else rtks.allowed(rtk, h.shell_prefixes(req))
        env.update(FACTORY_RTK=rtk, FACTORY_RTK_ALLOW="*" if box else json.dumps(req.rtk_allowed))
        rtk_before = rtks.gain(rtk, cwd)
    # The role's MCP servers that answer on this runner (factory/mcp.py). One that does not is left out and noted.
    servers = mcps.prepare(cfg, role, h, env)
    req.mcp_config, req.mcp_allowed, req.mcp_denied = servers.config, servers.allowed, servers.denied
    prompt = req.prompt = prompt + servers.note
    cmd = h.argv(req)
    home = ""
    if contained:
        home = tempfile.mkdtemp(prefix="factory-home-")
        cmd = sandboxes.wrap(cfg, cmd, cwd, dirs, [*plugin_dirs, *([req.mcp_config] if req.mcp_config else [])], env, home)

    minutes = float(rc.get("timeout_minutes", 30))
    started = time.time()
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                cwd=str(cwd), env=env)
    except FileNotFoundError:
        if home:
            shutil.rmtree(home, ignore_errors=True)
        return AgentResult(False, error=f"agent command not found: {cmd[0]}", model=model, harness=h.name,
                           mcp=servers.record({}))

    timed_out = threading.Event()

    def kill():
        timed_out.set()
        proc.kill()

    def send_prompt():   # in a thread, so a long prompt cannot block while the agent already writes output
        try:
            proc.stdin.write(h.prompt(req))
            proc.stdin.close()
        except (BrokenPipeError, OSError):
            pass

    timer = threading.Timer(minutes * 60, kill)
    timer.start()
    threading.Thread(target=send_prompt, daemon=True).start()
    stream = h.reader(cwd)
    try:
        for line in proc.stdout:
            for happened in stream.feed(line):
                if on_tool and happened["type"] == "tool":
                    on_tool(happened["tool"], happened["text"])
                if on_event:
                    on_event(happened)
        code = proc.wait()
    finally:
        timer.cancel()
        if home:
            shutil.rmtree(home, ignore_errors=True)
    duration = time.time() - started

    end = stream.final(model)
    if "cost" not in h.capabilities:   # a CLI that reports tokens only: the price table says what they cost
        end.cost_usd = prices.cost(cfg, model, end.tokens)
    seen = dict(skills=stream.skills, turns=end.turns, tool_calls=sum(stream.tools.values()),
                sandbox=(sandboxes.contained(cfg, no_container) if sandboxes.mode(cfg) == "container" else
                         sandboxes.record(cfg, stream.blocked) if req.sandbox else sandboxes.unsupported(cfg, h)),
                subagents=stream.subagents, tools=stream.tools, tokens=end.tokens, context_peak=stream.context_peak,
                context_window=end.context_window, subscription=stream.subscription,
                cost_usd=end.cost_usd, duration_s=duration, model=model, harness=h.name,
                rtk=rtks.since(rtk_before, rtks.gain(rtk, cwd)) if rtk else {})
    seen["mcp"] = servers.record(stream.tools)
    if timed_out.is_set():
        return AgentResult(False, error=f"timed out after {minutes:g} minutes", **seen)
    if code != 0 or end.error or not end.done:
        detail = end.text or " | ".join(stream.noise[-4:])[-400:] or f"exit code {code}"
        return AgentResult(False, text=end.text, error=f"{end.kind or 'error'}: {detail}", **seen)
    return AgentResult(True, text=end.text, **seen)
