"""The state branch, written by two tickets at once on runners without a git identity."""
import pytest

from conftest import sh
from factory import state
from factory.gitops import GitError
from factory.state import BranchState

AUTHOR = {"name": "software-factory", "email": "software-factory@users.noreply.github.com"}


def test_two_tickets_publish_at_once_without_a_git_identity(tmp_path, monkeypatch):
    # A GitHub-hosted runner: no user.name, no user.email anywhere.
    # useConfigOnly stops git from guessing one from the host name, as it cannot on a runner either.
    (tmp_path / "gitconfig").write_text("[user]\n\tuseConfigOnly = true\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for k in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "EMAIL"):
        monkeypatch.delenv(k, raising=False)
    remote = tmp_path / "remote.git"
    sh(tmp_path, "git", "init", "-q", "--bare", "-b", "main", str(remote))
    seed = tmp_path / "seed"
    sh(tmp_path, "git", "clone", "-q", str(remote), str(seed))
    (seed / "README.md").write_text("x\n")
    sh(seed, "git", "add", "-A")
    sh(seed, "git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "init")
    sh(seed, "git", "push", "-q", "origin", "HEAD:refs/heads/main")

    runners = []
    for n in (1, 2):
        repo = tmp_path / f"runner{n}"
        sh(tmp_path, "git", "clone", "-q", str(remote), str(repo))
        runners.append(BranchState(repo, "factory-state", tmp_path / f"work{n}", AUTHOR))

    first = runners[0].open(1)                    # creates the branch
    (first / "status.json").write_text("{}\n")
    runners[0].save("ticket 1 started")
    second = runners[1].open(2)                   # checks out the branch as it is now
    (first / "events.jsonl").write_text("a\n")
    runners[0].save("ticket 1 moved on")          # the branch moves under the second runner
    (second / "status.json").write_text("{}\n")
    runners[1].save("ticket 2 started")           # rejected push, rebase, push again

    files = sh(remote, "git", "ls-tree", "-r", "--name-only", "factory-state").splitlines()
    assert {"tickets/1/status.json", "tickets/1/events.jsonl", "tickets/2/status.json"} <= set(files)


def _one_runner(tmp_path):
    remote = tmp_path / "remote.git"
    sh(tmp_path, "git", "init", "-q", "--bare", "-b", "main", str(remote))
    seed = tmp_path / "seed"
    sh(tmp_path, "git", "clone", "-q", str(remote), str(seed))
    (seed / "README.md").write_text("x\n")
    sh(seed, "git", "add", "-A")
    sh(seed, "git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "init")
    sh(seed, "git", "push", "-q", "origin", "HEAD:refs/heads/main")
    repo = tmp_path / "runner"
    sh(tmp_path, "git", "clone", "-q", str(remote), str(repo))
    store = BranchState(repo, "factory-state", tmp_path / "work", AUTHOR)
    folder = store.open(1)
    (folder / "status.json").write_text("{}\n")
    store.save("ticket 1 started")                # creates the branch
    return remote, store, folder


def _lose_the_race(monkeypatch, times):
    """The next pushes are rejected the way GitHub rejects one that another ticket's push overtook."""
    real, pushes, pauses = state.git_net_try, [], []

    def push(cwd, *args):
        pushes.append(args)
        if len(pushes) <= times:
            return False, "! [remote rejected] HEAD -> factory-state (cannot lock ref 'refs/heads/factory-state')"
        return real(cwd, *args)
    monkeypatch.setattr(state, "git_net_try", push)
    monkeypatch.setattr(state.time, "sleep", pauses.append)
    return pushes, pauses


def test_a_save_that_loses_the_race_many_times_in_a_row_still_lands(tmp_path, monkeypatch):
    # A dozen tickets publish their progress every few seconds. Five lost pushes in a row stopped finished
    # tickets right before the judge.
    remote, store, folder = _one_runner(tmp_path)
    pushes, pauses = _lose_the_race(monkeypatch, 8)
    (folder / "events.jsonl").write_text("a\n")
    store.save("work finished: ready_for_judge")
    assert len(pushes) == 9 and len(pauses) == 8 and all(0 <= p <= 3 for p in pauses)
    assert "tickets/1/events.jsonl" in sh(remote, "git", "ls-tree", "-r", "--name-only", "factory-state").splitlines()


def test_a_save_gives_up_after_its_tries_and_says_why(tmp_path, monkeypatch):
    remote, store, folder = _one_runner(tmp_path)
    pushes, _ = _lose_the_race(monkeypatch, 10 ** 6)
    (folder / "events.jsonl").write_text("a\n")
    with pytest.raises(GitError, match="could not push state to factory-state: .*cannot lock ref"):
        store.save("work finished: ready_for_judge")
    assert len(pushes) == BranchState.ATTEMPTS
