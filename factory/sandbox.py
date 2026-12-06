"""A sandbox for the commands an agent runs: where they may write, and which hosts they may reach.

The list of allowed commands (`agent_commands`) says which programs an agent may start, not what those programs
do: a test runner runs any code. On a runner the factory does not throw away (a Mac mini, a Unity machine) that
code could write anywhere and talk to anyone. With `agent.sandbox: native` the agent CLI puts every shell command
and its children into the sandbox of the operating system (Seatbelt on macOS, bubblewrap on Linux):

- writing works only in the run's own folders: the worktree, the ticket's folder, the factory's work folder, the
  temporary folder, and the caches named in `agent.sandbox_write`;
- the network is reached through a proxy that lets through only the hosts on the list: a default list (package
  registries, GitHub, the model API) plus `agent.network.allow` of the project.

What the sandbox refused is in the command's output; the run's event carries it (`blocked`), and the board shows
it. A runner that cannot build the sandbox (bubblewrap or socat missing) fails the run with `agent.sandbox_required`
and otherwise runs it without one, and says so in the event.

The agent CLI itself, its file tools and MCP servers are not inside: those stay limited by the CLI's permission
rules, as before. The names of the settings are Claude Code's (https://code.claude.com/docs/en/sandboxing).

`agent.sandbox: container` is the other way, for Linux runners: the whole agent CLI of a station, with its file
tools and everything it starts, runs in a throwaway container (`docker run --rm`). The container sees only the
folders of the run, at the paths they have on the runner: the worktree, the ticket's folder, the repository's git
data, the caches of `agent.sandbox_write`, and the skill packs (read-only). The runner's home folder, other
tickets and its keys are not there at all. The image (`agent.container.image`) is the project's: it holds the agent
CLI and the tools the project's commands need. The network is the container network named in
`agent.container.network`; this mode has no host allowlist of its own. Not for macOS or a Unity machine.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

MODES = ("none", "native", "container")
ENGINES = ("docker", "podman")
LINUX_PACKAGES = ("bubblewrap", "socat")   # what the native mode needs on a Linux runner; macOS brings its own
# What a container does not take over from the runner's environment: these describe the runner, the image has its own.
HOST_ENV = {"PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "XDG_CONFIG_HOME", "RUNNER_TEMP", "SSL_CERT_FILE",
            "NODE_EXTRA_CA_CERTS"}

# Hosts an agent's commands may reach without a project naming them. Read access is what these are for; the
# agents hold no token (git and gh with a token run in the control script, outside the sandbox).
DEFAULT_ALLOW = [
    "api.anthropic.com",
    "github.com", "*.github.com", "*.githubusercontent.com", "ghcr.io",
    "registry.npmjs.org", "*.npmjs.org", "registry.yarnpkg.com", "nodejs.org",
    "pypi.org", "files.pythonhosted.org",
    "crates.io", "*.crates.io", "static.rust-lang.org",
    "proxy.golang.org", "sum.golang.org",
    "rubygems.org", "repo.maven.apache.org", "repo1.maven.org", "plugins.gradle.org", "services.gradle.org",
    "api.nuget.org",
    "packages.unity.com", "download.packages.unity.com",
]
# A host name, with an optional leading "*." and an optional port, as the CLI's allowlist takes it.
HOST = re.compile(r"^(\*\.)?[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)*(:\d{1,5})?$")
VIOLATIONS = re.compile(r"<sandbox_violations>(.*?)</sandbox_violations>", re.S)
DENIED = re.compile(r"^\s*deny\s+(\S+)\s+(.*?)\s*$")
KEEP = 20   # blocked requests kept per run


def mode(cfg: dict) -> str:
    """none, native or container. Anything else counts as none: a typing mistake must not look like protection that is not there."""
    value = str((cfg.get("agent") or {}).get("sandbox") or "none")
    return value if value in MODES else "none"


def available() -> tuple[bool, str]:
    """Whether this runner can build the sandbox, and if not, what is missing."""
    if sys.platform == "darwin":
        return (True, "") if shutil.which("sandbox-exec") else (False, "sandbox-exec fehlt")
    if sys.platform.startswith("linux"):
        missing = [tool for tool in ("bwrap", "socat") if not shutil.which(tool)]
        return (not missing, ", ".join(missing) + " fehlt" if missing else "")
    return False, f"auf {sys.platform} gibt es keine Sandbox"


def allowed_hosts(cfg: dict) -> list[str]:
    """The hosts a run may reach: the default list (unless agent.network.defaults is off) and the project's own."""
    net = (cfg.get("agent") or {}).get("network") or {}
    names = (list(DEFAULT_ALLOW) if net.get("defaults", True) else []) + [str(h).strip() for h in net.get("allow") or []]
    seen, out = set(), []
    for name in names:
        if name and HOST.fullmatch(name) and name.lower() not in seen:   # a URL or a bare "*" is not a host
            seen.add(name.lower())
            out.append(name)
    return out


def write_paths(cfg: dict, cwd: Path | str, dirs: list = (), workdir: Path | str | None = None) -> list[str]:
    """Where a run's commands may write. Relative entries of agent.sandbox_write are folders in the worktree."""
    cwd = Path(cwd)
    paths = [cwd, *[Path(d) for d in dirs], *([Path(workdir)] if workdir else []), Path(tempfile.gettempdir())]
    for entry in (cfg.get("agent") or {}).get("sandbox_write") or []:
        entry = os.path.expanduser(str(entry).strip())
        if entry:
            paths.append(Path(entry) if os.path.isabs(entry) else cwd / entry)
    seen, out = set(), []
    for path in paths:
        text = str(path)
        if text not in seen:
            seen.add(text)
            out.append(text)
    return out


def settings(cfg: dict, cwd: Path | str, dirs: list = (), workdir: Path | str | None = None) -> dict | None:
    """The CLI's `sandbox` settings for one run; None when the sandbox is off."""
    if mode(cfg) != "native":
        return None
    agent = cfg.get("agent") or {}
    net = agent.get("network") or {}
    return {
        "enabled": True,
        # Without this the CLI runs the command unsandboxed when the model asks for it.
        "allowUnsandboxedCommands": False,
        # Which commands may run stays the list of the factory; the sandbox limits what they do.
        "autoAllowBashIfSandboxed": False,
        "failIfUnavailable": bool(agent.get("sandbox_required", False)),
        "filesystem": {"allowWrite": write_paths(cfg, cwd, dirs, workdir)},
        "network": {
            "allowedDomains": allowed_hosts(cfg),
            # Deny instead of asking: nobody sits at a headless run, and a run without permission prompts
            # (a throwaway runner) would otherwise let every host through.
            "strictAllowlist": True,
            # Tests start servers and talk to them on this machine.
            "allowLocalBinding": bool(net.get("local", True)),
        },
    }


def container(cfg: dict) -> dict:
    """agent.container, with its defaults."""
    own = (cfg.get("agent") or {}).get("container") or {}
    engine = str(own.get("engine") or ENGINES[0])
    return {"image": str(own.get("image") or "").strip(), "engine": engine if engine in ENGINES else ENGINES[0],
            "network": str(own.get("network") or "bridge"), "args": [str(a) for a in own.get("args") or []]}


def container_available(cfg: dict) -> tuple[bool, str]:
    """Whether this runner can put a station into a container, and if not, why."""
    c = container(cfg)
    if not sys.platform.startswith("linux"):
        return False, "ein Container läuft nur auf Linux-Runnern"
    if not c["image"]:
        return False, "agent.container.image fehlt"
    if not shutil.which(c["engine"]):
        return False, f"{c['engine']} fehlt"
    return True, ""


def git_data(cwd: Path | str) -> str:
    """The git data of the repository a worktree belongs to. A worktree only points there, so git inside the
    container needs that folder at the same path. "" when the folder is no checkout."""
    try:
        proc = subprocess.run(["git", "-C", str(cwd), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                              text=True, capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def wrap(cfg: dict, cmd: list[str], cwd: Path | str, dirs: list = (), read_only: list = (), env: dict | None = None,
         home: Path | str = "") -> list[str]:
    """The command that runs `cmd` in a throwaway container. Every folder is mounted at the path it has on the
    runner, so the paths in a prompt and in the CLI's arguments stay true. `home` is an empty folder of this run:
    inside it is the home folder, with the caches of agent.sandbox_write mounted into it."""
    c = container(cfg)
    home_here = os.path.expanduser("~")
    out = [c["engine"], "run", "--rm", "-i", "--init", "--network", c["network"], "--workdir", str(cwd)]
    if hasattr(os, "getuid"):   # files the run leaves behind belong to the runner's user, not to root
        out += ["--user", f"{os.getuid()}:{os.getgid()}"]
    if home:
        out += ["-v", f"{home}:{home_here}", "-e", f"HOME={home_here}"]
    temp = str(Path(tempfile.gettempdir()))
    writable = [p for p in write_paths(cfg, cwd, dirs) if p != temp] + [git_data(cwd)]   # the container has its own /tmp
    for path in dict.fromkeys(p for p in writable if p):
        if path == str(cwd) or Path(path).exists():   # a cache that is not there yet is left out, not created as root
            out += ["-v", f"{path}:{path}"]
    for path in dict.fromkeys(str(p) for p in read_only if p):
        out += ["-v", f"{path}:{path}:ro"]
    for name in sorted(env or {}):   # by name only: the value never appears in a command line or a log
        if name not in HOST_ENV:
            out += ["-e", name]
    # agent.command may be a path on the runner; inside, the CLI is the image's own.
    return out + c["args"] + [c["image"], Path(cmd[0]).name, *cmd[1:]]


def contained(cfg: dict, why: str = "") -> dict:
    """For the agent event of a run with agent.sandbox: container: it ran in one, or why it could not."""
    if why:
        return {"mode": "unavailable", "why": why}
    c = container(cfg)
    return {"mode": "container", "image": c["image"], "network": c["network"]}


def blocked(text: str) -> list[str]:
    """What the sandbox refused in one command's output, as short lines: `example.com:443`, `write /etc/hosts`."""
    out = []
    for block in VIOLATIONS.findall(text or ""):
        for line in block.splitlines():
            found = DENIED.match(line)
            if not found:
                continue
            what, rest = found.group(1), found.group(2)
            target = rest.split(" (", 1)[0].strip()
            if what.startswith("network"):
                out.append(target)
            else:
                out.append(f"{what.replace('file-', '').rstrip('*')} {target}".strip())
    return out


def unsupported(cfg: dict, harness) -> dict:
    """For the agent event of a run whose agent CLI has no sandbox although the configuration asks for one."""
    if mode(cfg) != "native":
        return {}
    return {"mode": "unavailable", "why": f"{harness.label or harness.name} hat keine eigene Sandbox"}


def record(cfg: dict, seen: list[str]) -> dict:
    """For the agent event: which sandbox the run had, and what it refused. Empty when the sandbox is off."""
    if mode(cfg) != "native":
        return {}
    ok, why = available()
    out: dict = {"mode": "native" if ok else "unavailable"}
    if not ok:
        out["why"] = why
    unique = list(dict.fromkeys(seen))
    if unique:
        out["blocked"] = unique[:KEEP]
        if len(unique) > KEEP:
            out["more"] = len(unique) - KEEP
    return out
