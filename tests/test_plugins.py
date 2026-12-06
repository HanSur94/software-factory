"""Skill packs are cloned at the start of a run. A short network error there must not end the run."""
import subprocess

import pytest

from conftest import own_sleep, sh
from factory import cli, plugins

pytestmark = pytest.mark.packs   # these tests fetch, from a repository of their own


@pytest.fixture
def pack(tmp_path, monkeypatch):
    """A skill pack with two commits, reachable as https://github.com/acme/pack.git through git's own URL rewrite."""
    origin = tmp_path / "github" / "acme" / "pack.git"
    origin.mkdir(parents=True)
    sh(origin, "git", "init", "-q", "-b", "main")
    refs = []
    for text in ("one", "two"):
        (origin / "SKILL.md").write_text(text + "\n")
        sh(origin, "git", "add", "-A")
        sh(origin, "git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", text)
        refs.append(sh(origin, "git", "rev-parse", "HEAD"))
    (tmp_path / "gitconfig").write_text(f'[url "{tmp_path}/github/"]\n\tinsteadOf = https://github.com/\n'
                                        "[uploadpack]\n\tallowAnySHA1InWant = true\n\tallowFilter = true\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    waits = []
    own_sleep(monkeypatch, plugins, waits.append)

    class Pack:
        pass
    p = Pack()
    p.work, p.refs, p.waits, p.dest = tmp_path / "work", refs, waits, tmp_path / "work" / "plugins" / "pack"
    p.origin = origin
    p.cfg = lambda ref=refs[1], **more: {"plugins": {"pack": {"repo": "acme/pack", "ref": ref, "enabled": True, **more}}}
    return p


def failing(monkeypatch, times, command="clone"):
    """The first `times` calls of `git <command>` fail the way a network error does ("a+b": of each of them);
    returns the calls made."""
    real, calls = plugins.subprocess.run, []

    def run(argv, **kw):
        calls.append(argv[1])
        if argv[1] in command.split("+") and calls.count(argv[1]) <= times:
            if argv[1] == "clone":   # a clone that breaks off leaves half a folder behind
                (plugins.Path(argv[-1]) / ".git").mkdir(parents=True)
            return subprocess.CompletedProcess(argv, 128, "", "fatal: unable to access 'https://github.com/acme/pack.git/': "
                                               "Could not resolve host: github.com")
        return real(argv, **kw)
    monkeypatch.setattr(plugins.subprocess, "run", run)
    return calls


def test_a_pack_is_checked_out_at_its_pinned_commit(pack):
    assert plugins.fetch(pack.cfg(), pack.work) == ["pack"]
    assert (pack.dest / "SKILL.md").read_text() == "two\n" and pack.waits == []
    assert plugins.fetch(pack.cfg(pack.refs[0]), pack.work) == ["pack"]      # the pin moved: same clone, other commit
    assert (pack.dest / "SKILL.md").read_text() == "one\n"


def test_a_clone_that_fails_once_does_not_stop_the_run(pack, monkeypatch):
    calls = failing(monkeypatch, 1)
    assert plugins.fetch(pack.cfg(), pack.work) == ["pack"]
    assert calls.count("clone") == 2 and pack.waits == [2.0]
    assert (pack.dest / "SKILL.md").read_text() == "two\n"                   # the half-done clone did not get in the way


def test_a_fetch_that_fails_once_does_not_stop_the_run(pack, monkeypatch):
    plugins.fetch(pack.cfg(), pack.work)
    (pack.origin / "SKILL.md").write_text("three\n")                           # the pin moves to a commit made since
    sh(pack.origin, "git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qam", "three")
    # A partial clone gets a commit it lacks during the checkout; with the network gone both that and the fetch fail.
    calls = failing(monkeypatch, 1, "checkout+fetch")
    assert plugins.fetch(pack.cfg(sh(pack.origin, "git", "rev-parse", "HEAD")), pack.work) == ["pack"]
    assert calls.count("fetch") == 1 and calls.count("checkout") == 2 and calls.count("clone") == 0
    assert pack.waits == [2.0] and (pack.dest / "SKILL.md").read_text() == "three\n"


def test_a_clone_that_keeps_failing_leaves_the_pack_out_and_names_pack_repo_and_commit(pack, monkeypatch, capsys):
    calls = failing(monkeypatch, 10 ** 6)
    assert plugins.fetch(pack.cfg(), pack.work) == []       # integration of #36 and #38: tried again, then left out
    message = capsys.readouterr().out.strip().splitlines()[-1]
    assert "plugin pack not fetched" in message and "acme/pack" in message and pack.refs[1][:12] in message
    assert "Could not resolve host" in message and "3 tries" in message
    assert calls.count("clone") == 3 and pack.waits == [2.0, 6.0] and not pack.dest.exists()


def test_a_pack_that_is_already_there_costs_no_network_call(pack, monkeypatch):
    plugins.fetch(pack.cfg(), pack.work)
    calls = failing(monkeypatch, 0)
    assert plugins.fetch(pack.cfg(), pack.work) == ["pack"]
    assert set(calls) == {"rev-parse"}


def test_a_pack_that_is_switched_off_is_not_fetched(pack):
    assert plugins.fetch(pack.cfg(enabled=False), pack.work) == [] and not pack.dest.exists()


def test_the_command_says_what_broke_and_goes_on(pack, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(cli, "load_config", lambda: pack.cfg())
    monkeypatch.setattr(cli, "workdir", lambda repo: pack.work)
    failing(monkeypatch, 10 ** 6)
    assert cli.main(["fetch-plugins", "--repo", str(tmp_path)]) == 0
    said = capsys.readouterr().out
    assert "plugin pack not fetched" in said and "acme/pack @ " in said and "[factory] plugins: none" in said
