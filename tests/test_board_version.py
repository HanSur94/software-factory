"""The board knows its own commit, says when it is behind, and updates only a clean checkout of main
(factory/boardversion.py)."""
import subprocess
import sys

import pytest

from factory import board, boardversion
from factory.config import ROOT


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                          text=True, capture_output=True, check=True).stdout.strip()


def commit(repo, name, text="x\n"):
    (repo / name).write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", f"add {name}")
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repos(tmp_path):
    """upstream: where main lives. checkout: the clone the board runs from."""
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    git(upstream, "init", "-q", "-b", "main")
    commit(upstream, "a.txt")
    checkout = tmp_path / "checkout"
    subprocess.run(["git", "clone", "-q", str(upstream), str(checkout)], check=True, capture_output=True)
    return upstream, checkout


def version(checkout):
    restarts = []
    v = boardversion.Version(checkout, restart=lambda: restarts.append(git(checkout, "rev-parse", "HEAD")))
    return v, restarts


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr(boardversion, "RESTART_AFTER", 0)


def wait_for(restarts):
    import time
    for _ in range(200):
        if restarts:
            return
        time.sleep(0.01)


def test_a_board_on_the_newest_commit_says_nothing(repos):
    upstream, checkout = repos
    v, _ = version(checkout)
    assert v.fetch() is True
    state = v.state()
    assert state["behind"] == 0 and state["message"] == "" and not state["can_update"] and not state["can_restart"]
    assert state["running"] == git(checkout, "rev-parse", "HEAD")[:7] == state["latest"]
    assert state["branch"] == "main" and state["target"] == "main" and state["blocked"] == []


def test_behind_main_it_names_both_commits_and_how_many(repos):
    upstream, checkout = repos
    v, _ = version(checkout)
    old = git(checkout, "rev-parse", "HEAD")[:7]
    for name in ("b.txt", "c.txt", "d.txt"):
        new = commit(upstream, name)
    assert v.state()["behind"] == 0                     # not looked yet
    v.fetch()
    state = v.state()
    assert state["behind"] == 3 and state["running"] == old and state["latest"] == new[:7]
    assert state["message"] == f"Board läuft auf `{old}`, `main` ist 3 Commits weiter"
    assert state["can_update"] is True and state["blocked"] == []
    commit_one = boardversion._commits(1)
    assert commit_one == "1 Commit"


def test_update_fast_forwards_a_clean_main_and_restarts(repos):
    upstream, checkout = repos
    v, restarts = version(checkout)
    new = commit(upstream, "b.txt")
    result = v.update()                                  # looks at the remote itself
    wait_for(restarts)
    assert result["ok"] and result["restarting"] and result["to"] == new[:7]
    assert git(checkout, "rev-parse", "HEAD") == new and (checkout / "b.txt").exists()
    assert restarts == [new]                             # restarted after the files were new
    assert v.state(fresh=True)["restarting"] is True


def test_nothing_new_means_no_restart(repos):
    upstream, checkout = repos
    v, restarts = version(checkout)
    result = v.update()
    assert result["ok"] and result["restarting"] is False and restarts == []
    assert "neuesten Stand" in result["message"]


@pytest.mark.parametrize("case, reason", [
    ("dirty", "Änderungen, die nicht committet sind (1 Datei)"),
    ("branch", "steht auf dem Branch `fix/own-work`, nicht auf `main`"),
    ("ahead", "hat 1 Commit, die nicht auf `origin/main` liegen"),
    ("detached", "kein Branch ausgecheckt"),
])
def test_a_checkout_that_is_not_a_clean_main_is_left_alone_and_says_why(repos, case, reason):
    upstream, checkout = repos
    if case == "dirty":
        (checkout / "a.txt").write_text("my work\n")
    elif case == "branch":
        git(checkout, "checkout", "-q", "-b", "fix/own-work")
    elif case == "ahead":
        commit(checkout, "local.txt")
    elif case == "detached":
        git(checkout, "checkout", "-q", "--detach")
    v, restarts = version(checkout)
    commit(upstream, "b.txt")
    v.fetch()
    before = git(checkout, "rev-parse", "HEAD")
    state = v.state()
    assert state["behind"] == 1 and state["can_update"] is False and state["can_restart"] is False
    assert len(state["blocked"]) == 1 and reason in state["blocked"][0]
    with pytest.raises(boardversion.UpdateError) as refused:
        v.update()
    assert reason in str(refused.value)
    assert git(checkout, "rev-parse", "HEAD") == before and not (checkout / "b.txt").exists() and restarts == []
    if case == "dirty":
        assert (checkout / "a.txt").read_text() == "my work\n"


def test_untracked_files_do_not_count_as_changes(repos):
    upstream, checkout = repos
    (checkout / "notes.local").write_text("mine\n")
    v, restarts = version(checkout)
    commit(upstream, "b.txt")
    v.fetch()
    assert v.state()["can_update"] is True


def test_code_pulled_by_hand_only_needs_a_restart(repos):
    upstream, checkout = repos
    v, restarts = version(checkout)
    old = git(checkout, "rev-parse", "HEAD")[:7]
    new = commit(upstream, "b.txt")
    git(checkout, "pull", "-q")                          # the files are new, the process is not
    (checkout / "a.txt").write_text("my work\n")         # and nothing stands in the way of a restart
    v.fetch()
    state = v.state()
    assert state["behind"] == 1 and state["pending"] == 0 and state["blocked"] == []
    assert state["can_restart"] is True and state["can_update"] is False and state["newer_on_disk"] is True
    result = v.update()
    wait_for(restarts)
    assert result["restarting"] and restarts == [new] and (checkout / "a.txt").read_text() == "my work\n"
    assert old != new[:7]


def test_a_remote_that_does_not_answer_is_a_note_not_an_error(repos, tmp_path):
    upstream, checkout = repos
    v, restarts = version(checkout)
    commit(upstream, "b.txt")
    v.fetch()
    git(checkout, "remote", "set-url", "origin", str(tmp_path / "gone"))
    assert v.fetch() is False
    state = v.state()
    assert "nicht erreichbar" in state["error"] and state["behind"] == 1     # what was known stays known
    git(checkout, "reset", "-q", "--hard", "origin/main")                      # nothing left to merge
    idle, _ = version(checkout)
    with pytest.raises(boardversion.UpdateError) as unknown:
        idle.update()
    assert "nicht bekannt" in str(unknown.value)


def test_outside_a_git_checkout_nothing_is_offered(tmp_path):
    v, restarts = version(tmp_path)
    state = v.state()
    assert state["git"] is False and state["running"] is None and not state["can_update"]
    assert "nicht aus einem Git-Checkout" in state["message"]
    assert v.fetch() is False
    with pytest.raises(boardversion.UpdateError):
        v.update()


def test_the_main_branch_is_the_one_the_remote_names(tmp_path):
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    git(upstream, "init", "-q", "-b", "trunk")
    commit(upstream, "a.txt")
    checkout = tmp_path / "checkout"
    subprocess.run(["git", "clone", "-q", str(upstream), str(checkout)], check=True, capture_output=True)
    v, restarts = version(checkout)
    new = commit(upstream, "b.txt")
    assert v.target() == "trunk"
    v.fetch()
    assert "`trunk` ist 1 Commit weiter" in v.state()["message"]
    assert v.update()["to"] == new[:7] and git(checkout, "rev-parse", "HEAD") == new


# ---- restarting ----------------------------------------------------------------------

class _Proc:
    def __init__(self, code, out):
        self.returncode, self.stdout = code, out


def test_as_a_launchd_service_the_board_is_restarted_by_launchd(monkeypatch):
    started, replaced = [], []
    monkeypatch.setattr(boardversion.sys, "platform", "darwin")
    monkeypatch.setenv("XPC_SERVICE_NAME", "com.software-factory.board")
    monkeypatch.setattr(boardversion.os, "getpid", lambda: 4242)
    monkeypatch.setattr(boardversion.os, "getuid", lambda: 501, raising=False)
    monkeypatch.setattr(boardversion.subprocess, "run", lambda cmd, **kw: _Proc(0, "\tstate = running\n\tpid = 4242\n"))
    monkeypatch.setattr(boardversion.subprocess, "Popen", lambda cmd, **kw: started.append((cmd, kw.get("start_new_session"))))
    monkeypatch.setattr(boardversion.os, "execv", lambda *a: replaced.append(a))
    assert boardversion.launchd_service() == "gui/501/com.software-factory.board"
    boardversion.restart_board()
    assert started == [(["launchctl", "kickstart", "-k", "gui/501/com.software-factory.board"], True)] and replaced == []


@pytest.mark.parametrize("label, code, out", [
    ("0", 0, "pid = 4242\n"),                                  # a terminal
    ("", 0, "pid = 4242\n"),
    ("com.software-factory.board", 113, ""),                   # no such service
    ("com.software-factory.board", 0, "pid = 7\n"),            # the service is another process
    ("application.com.apple.Terminal.1", 0, "state = running\n"),
])
def test_started_by_hand_the_board_replaces_itself(monkeypatch, label, code, out):
    started, replaced = [], []
    monkeypatch.setattr(boardversion.sys, "platform", "darwin")
    monkeypatch.setenv("XPC_SERVICE_NAME", label)
    monkeypatch.setattr(boardversion.os, "getpid", lambda: 4242)
    monkeypatch.setattr(boardversion.subprocess, "run", lambda cmd, **kw: _Proc(code, out))
    monkeypatch.setattr(boardversion.subprocess, "Popen", lambda cmd, **kw: started.append(cmd))
    monkeypatch.setattr(boardversion.os, "execv", lambda path, args: replaced.append((path, args)))
    monkeypatch.setattr(boardversion.sys, "orig_argv", ["python3", "-m", "factory", "board", "--port", "8799"], raising=False)
    assert boardversion.launchd_service() is None
    boardversion.restart_board()
    assert started == [] and replaced == [(sys.executable, [sys.executable, "-m", "factory", "board", "--port", "8799"])]


# ---- the pages -----------------------------------------------------------------------

def test_every_page_loads_the_note_and_the_board_serves_it():
    assert "/version.js" in board.STATIC and (ROOT / "factory" / "version.js").is_file()
    for page in ("board.html", "settings.html", "machine.html"):
        assert '<script src="/version.js" defer' in (ROOT / "factory" / page).read_text(), page
    script = (ROOT / "factory" / "version.js").read_text()
    for needed in ("/api/version", "/api/update", "Aktualisieren und neu starten", "location.reload()"):
        assert needed in script
    assert "·" not in script and "innerHTML" not in script
    source = (ROOT / "factory" / "board.py").read_text()
    assert '"/api/version"' in source and '"/api/update"' in source
