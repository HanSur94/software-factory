"""agent.sandbox: container: a station's whole agent CLI in a throwaway container (factory/sandbox.py)."""
import json
import os
import subprocess
from pathlib import Path

import pytest

from factory import board, contracts, sandbox
from factory.agent import run_agent
from factory.config import ROOT, load_config, problems

from test_codex import STUB as CODEX
from test_sandbox import STUB as CLAUDE

# A stand-in for `docker`: notes how it was called and which environment it got, then runs what comes after the
# image, here on this machine.
DOCKER = r'''#!/usr/bin/env python3
import json, os, subprocess, sys
args = sys.argv[1:]
open(sys.argv[0] + ".argv", "w").write(json.dumps(args))
open(sys.argv[0] + ".env", "w").write(json.dumps(sorted(os.environ)))
sys.exit(subprocess.run(args[args.index("ghcr.io/me/agent:1") + 1:], stdin=sys.stdin).returncode)
'''


def contained(**agent):
    cfg = load_config()
    cfg["agent"] = {**cfg["agent"], "sandbox": "container", "rtk": False,
                    "container": {**cfg["agent"]["container"], "image": "ghcr.io/me/agent:1"}, **agent}
    return cfg


@pytest.fixture
def linux(tmp_path, monkeypatch):
    """A Linux runner with `docker`, and the agent CLIs as the image would bring them: all stand-ins on the PATH."""
    monkeypatch.setattr(sandbox.sys, "platform", "linux")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, text in (("docker", DOCKER), ("claude", CLAUDE.replace('"NOTE"', '"ok"')), ("codex", CODEX)):
        (bin_dir / name).write_text(text)
        (bin_dir / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home" / ".npm").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "claude-secret-0001")
    monkeypatch.setenv("CODEX_API_KEY", "sk-codex-secret-0001")
    monkeypatch.setenv("GH_TOKEN", "gh-secret-0001")
    monkeypatch.delenv("FACTORY_SANDBOXED", raising=False)
    return lambda name: json.loads((bin_dir / name).read_text())


def run(tmp_path, cfg, role="implementer", model="m", plugin_dirs=()):
    work = tmp_path / "repo"
    if not work.exists():
        work.mkdir()
        subprocess.run(["git", "init", "-q", str(work)], check=True)
        (tmp_path / "ticket").mkdir()
    return work, run_agent(cfg, {"agent_commands": ["npm test"]}, role, "go", work, model=model, effort=None,
                           budget_usd=1.0, dirs=[tmp_path / "ticket"], plugin_dirs=list(plugin_dirs))


def mounts(argv):
    return [argv[i + 1] for i, a in enumerate(argv) if a == "-v"]


def test_a_station_runs_in_a_throwaway_container_that_sees_only_the_runs_folders(tmp_path, linux):
    pack = tmp_path / "plugins" / "superpowers"
    pack.mkdir(parents=True)
    work, result = run(tmp_path, contained(command="/opt/homebrew/bin/claude"), plugin_dirs=[pack])
    argv, home = linux("docker.argv"), str(tmp_path / "home")
    assert result.ok and result.sandbox == {"mode": "container", "image": "ghcr.io/me/agent:1", "network": "bridge"}
    assert argv[:4] == ["run", "--rm", "-i", "--init"] and argv[argv.index("--workdir") + 1] == str(work)
    assert argv[argv.index("--network") + 1] == "bridge" and argv[argv.index("--user") + 1] == f"{os.getuid()}:{os.getgid()}"
    seen = mounts(argv)
    # the worktree, the ticket's folder, the repository's git data and the one cache that exists: each at its own path
    for folder in (work, tmp_path / "ticket", work / ".git", Path(home) / ".npm"):
        assert f"{folder}:{folder}" in [m.replace("/private", "") for m in seen] or f"{folder}:{folder}" in seen
    assert f"{pack}:{pack}:ro" in seen                                    # a skill pack can be read, not changed
    assert seen[0].endswith(f":{home}") and not seen[0].startswith(home)  # the home folder is an empty one of this run
    assert not Path(seen[0].split(":")[0]).exists()                       # and it is gone when the run ends
    assert not any(m.split(":")[0] in (home, "/", str(tmp_path)) for m in seen)
    assert not any(".cargo" in m or "tmp:" in m for m in seen)            # a cache that is not there is not created
    after = argv[argv.index("ghcr.io/me/agent:1") + 1:]
    assert after[0] == "claude"                                           # the image's own CLI, not the runner's path
    assert "--allowedTools" in after                                      # which commands may run stays the factory's list


def test_secrets_reach_the_container_by_name_only_and_the_runners_own_settings_stay_out(tmp_path, linux):
    run(tmp_path, contained())
    argv = linux("docker.argv")
    names = [argv[i + 1] for i, a in enumerate(argv) if a == "-e"]
    assert "CLAUDE_CODE_OAUTH_TOKEN" in names and f"HOME={tmp_path / 'home'}" in names
    assert "claude-secret-0001" not in " ".join(argv)                      # never a value in a command line
    assert not {"PATH", "TMPDIR", "GH_TOKEN", "CODEX_API_KEY"} & set(names)
    assert "GH_TOKEN" not in linux("docker.env")                           # the engine itself gets the scrubbed environment


def test_codex_in_a_container_leaves_its_own_sandbox_off(tmp_path, linux):
    cfg = contained()
    cfg["roles"]["reviewer"].update(harness="codex", model="gpt-6.2-sol", fallback=None)
    assert problems(cfg) == []
    _, result = run(tmp_path, cfg, role="reviewer", model="gpt-6.2-sol")
    after = linux("docker.argv")
    after = after[after.index("ghcr.io/me/agent:1") + 1:]
    assert result.ok and result.sandbox["mode"] == "container" and result.harness == "codex"
    assert after[:2] == ["codex", "exec"] and "--dangerously-bypass-approvals-and-sandbox" in after and "--sandbox" not in after


def test_network_engine_and_further_arguments_are_the_projects(tmp_path, linux, monkeypatch):
    (tmp_path / "bin" / "podman").write_text(DOCKER)
    (tmp_path / "bin" / "podman").chmod(0o755)
    cfg = contained(container={"image": "ghcr.io/me/agent:1", "engine": "podman", "network": "none", "args": ["--cpus", "4"]})
    _, result = run(tmp_path, cfg)
    argv = linux("podman.argv")
    assert argv[argv.index("--network") + 1] == "none" and argv[argv.index("ghcr.io/me/agent:1") - 2:][:2] == ["--cpus", "4"]
    assert result.sandbox == {"mode": "container", "image": "ghcr.io/me/agent:1", "network": "none"}


def test_a_runner_that_cannot_build_the_container_runs_without_or_stops(tmp_path, linux, monkeypatch):
    no_image = contained(container={"image": ""})
    _, result = run(tmp_path, no_image)
    assert result.ok and result.sandbox == {"mode": "unavailable", "why": "agent.container.image fehlt"}
    assert not (tmp_path / "bin" / "docker.argv").exists()                 # started as before, not through docker
    _, strict = run(tmp_path, {**no_image, "agent": {**no_image["agent"], "sandbox_required": True}})
    assert not strict.ok and "no container on this runner (agent.container.image fehlt)" in strict.error
    assert strict.sandbox["mode"] == "unavailable"
    monkeypatch.setattr(sandbox.shutil, "which", lambda tool: None)
    assert sandbox.container_available(contained()) == (False, "docker fehlt")
    monkeypatch.setattr(sandbox.sys, "platform", "darwin")
    assert sandbox.container_available(contained()) == (False, "ein Container läuft nur auf Linux-Runnern")


def test_configuration_event_and_pages_know_the_mode():
    cfg = contained(container={"image": "ghcr.io/me/agent:1", "engine": "podman", "network": "factory-egress", "args": ["--cpus", "4"]})
    assert problems(cfg) == [] and sandbox.mode(cfg) == "container"
    assert sandbox.settings(cfg, "/w") is None and sandbox.record(cfg, ["x"]) == {}       # those are the native mode's
    assert load_config()["agent"]["container"] == {"image": "", "engine": "docker", "network": "bridge", "args": []}
    for bad in ({"engine": "lxc"}, {"network": "a b"}, {"picture": "x"}):
        assert problems({**cfg, "agent": {**cfg["agent"], "container": bad}})
    event = {"schema": "event/1", "ts": "2026-12-06T10:00:00Z", "ticket": 1, "round": 1, "station": "implementer",
             "kind": "agent", "outcome": "ok", "sandbox": sandbox.contained(cfg)}
    contracts.validate(event, "event")
    linux_runner = {"host": "self-hosted", "runner": "box", "os": "Linux", "job": "work"}
    assert board._where(linux_runner, event["sandbox"]).endswith("Job work, Station in einem Wegwerf-Container (ghcr.io/me/agent:1)")
    assert 's.mode === "container"' in (ROOT / "factory" / "board.html").read_text()
    page = (ROOT / "factory" / "settings.html").read_text()
    assert '["agent", "container", "image"]' in page and '["container", "Wegwerf-Container (nur Linux-Runner)"]' in page


def test_linux_runners_get_the_native_modes_two_programs_installed(product, capsys):
    from factory import cli
    assert cli.main(["route", "--repo", str(product.repo)]) == 0
    assert "sandbox_install=\n" in capsys.readouterr().out                 # off: nothing to install
    profile = product.repo / ".factory" / "profile.yaml"
    profile.write_text(profile.read_text() + "overrides:\n  agent:\n    sandbox: native\n")
    subprocess.run(["git", "-C", str(product.repo), "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qam", "native"], check=True)
    assert cli.main(["route", "--repo", str(product.repo)]) == 0
    assert "sandbox_install=bubblewrap socat\n" in capsys.readouterr().out
    for name, jobs in (("run-ticket.yml", 3), ("review-pr.yml", 1)):         # every job that runs an agent installs them
        text = (ROOT / ".github" / "workflows" / name).read_text()
        assert text.count("sudo apt-get install --yes --no-install-recommends $PACKAGES") == jobs
        assert text.count("sandbox_install != '' && runner.os == 'Linux'") == jobs
        assert "sandbox_install: ${{ steps.route.outputs.sandbox_install }}" in text
    assert "steps.run.outputs.sandbox_install" in (ROOT / "action.yml").read_text()
