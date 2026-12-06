"""The state branch, written by two tickets at once on runners without a git identity."""
import threading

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


def _lose_the_race(monkeypatch, times, rescue=True):
    """The next pushes to the state branch are rejected the way GitHub rejects one that another ticket's push
    overtook. rescue=False: the ticket's rescue branch cannot be pushed either (the network is gone)."""
    real, pushes, pauses = state.git_net_try, [], []

    def net(cwd, *args):
        if args[0] == "push" and args[-1] == "HEAD:refs/heads/factory-state":
            pushes.append(args)
            if len(pushes) <= times:
                return False, "! [remote rejected] HEAD -> factory-state (cannot lock ref 'refs/heads/factory-state')"
        elif args[0] == "push" and not rescue and "--delete" not in args:
            return False, "fatal: unable to access the remote"
        return real(cwd, *args)
    monkeypatch.setattr(state, "git_net_try", net)
    # state.time is the one `time` of the whole process. A thread an earlier test left behind sleeps through it
    # too, so only this thread's waits count; the others sleep as before.
    me, sleep = threading.get_ident(), state.time.sleep
    monkeypatch.setattr(state.time, "sleep", lambda s: pauses.append(s) if threading.get_ident() == me else sleep(s))
    return pushes, pauses


def _files(remote, branch="factory-state"):
    return sh(remote, "git", "ls-tree", "-r", "--name-only", branch).splitlines()


def _branches(remote):
    return sh(remote, "git", "for-each-ref", "--format=%(refname:short)", "refs/heads").splitlines()


def test_a_save_that_loses_the_race_many_times_in_a_row_still_lands(tmp_path, monkeypatch):
    # A dozen tickets publish their progress at once. Five lost pushes in a row stopped finished tickets right
    # before the judge.
    remote, store, folder = _one_runner(tmp_path)
    pushes, pauses = _lose_the_race(monkeypatch, 8)
    (folder / "events.jsonl").write_text("a\n")
    store.save("work finished: ready_for_judge")
    assert len(pushes) == 9 and len(pauses) == 8
    assert "tickets/1/events.jsonl" in _files(remote) and _branches(remote) == ["factory-state", "main"]


def test_the_waits_grow_stay_random_and_stay_under_the_limit(tmp_path, monkeypatch):
    # Tickets that lost the same race must not meet again: each waits a random time below a cap that doubles.
    remote, store, folder = _one_runner(tmp_path)
    caps = []
    monkeypatch.setattr(state.random, "uniform", lambda low, high: caps.append(high) or high)   # the longest wait
    pushes, pauses = _lose_the_race(monkeypatch, 10 ** 6)
    (folder / "events.jsonl").write_text("a\n")
    store.save("work finished: ready_for_judge")       # no error: the state went to the rescue branch
    assert caps[:7] == [0.5, 1.0, 2.0, 4.0, 8.0, 15.0, 15.0]
    assert sum(pauses) <= BranchState.SAVE_SECONDS < sum(pauses) + 15.0
    monkeypatch.undo()
    assert len({store._wait(4) for _ in range(20)}) > 1 and all(0 <= store._wait(4) <= 4.0 for _ in range(50))


def test_a_progress_save_gives_up_early_and_says_why(tmp_path, monkeypatch):
    remote, store, folder = _one_runner(tmp_path)
    pushes, pauses = _lose_the_race(monkeypatch, 10 ** 6)
    (folder / "activity.jsonl").write_text("a\n")
    with pytest.raises(GitError, match="could not push state to factory-state: .*cannot lock ref"):
        store.save("progress: implementer", progress=True)
    assert len(pushes) == BranchState.PROGRESS_TRIES and sum(pauses) <= BranchState.PROGRESS_SECONDS
    assert _branches(remote) == ["factory-state", "main"]            # progress is not worth a rescue branch


def test_a_save_that_loses_every_try_keeps_the_result_and_the_next_run_takes_it_in(tmp_path, monkeypatch):
    remote, store, folder = _one_runner(tmp_path)
    _lose_the_race(monkeypatch, 10 ** 6)
    (folder / "status.json").write_text('{"phase": "judge"}\n')
    store.save("work finished: ready_for_judge")                      # the run goes on
    assert store.unsaved and store.rescued and store.settle() == "rescued"
    assert "factory-state-unsaved/1" in _branches(remote) and store.unsaved_tickets() == [1]
    assert sh(remote, "git", "show", "factory-state:tickets/1/status.json") == "{}"
    monkeypatch.undo()

    repo = tmp_path / "next-runner"                                   # the deliver job, or the orchestrator's restart
    sh(tmp_path, "git", "clone", "-q", str(remote), str(repo))
    later = BranchState(repo, "factory-state", tmp_path / "work-next", AUTHOR)
    assert (later.open(1) / "status.json").read_text() == '{"phase": "judge"}\n'
    assert sh(remote, "git", "show", "factory-state:tickets/1/status.json") == '{"phase": "judge"}'
    assert _branches(remote) == ["factory-state", "main"] and later.unsaved_tickets() == []


def test_a_later_save_of_the_same_run_that_lands_makes_the_rescue_needless(tmp_path, monkeypatch):
    remote, store, folder = _one_runner(tmp_path)
    _lose_the_race(monkeypatch, 10 ** 6)
    (folder / "events.jsonl").write_text("a\n")
    store.save("judge sent the ticket back")
    assert "factory-state-unsaved/1" in _branches(remote)
    monkeypatch.undo()
    (folder / "events.jsonl").write_text("a\nb\n")
    store.save("delivered")
    assert not store.unsaved and _branches(remote) == ["factory-state", "main"]
    assert sh(remote, "git", "show", "factory-state:tickets/1/events.jsonl") == "a\nb"


def test_a_rescue_older_than_the_state_branch_is_not_taken(tmp_path, monkeypatch):
    # The rescue branch could not be deleted after a later save landed: it must not put the old state back.
    remote, store, folder = _one_runner(tmp_path)
    (folder / "status.json").write_text('{"phase": "implement"}\n')
    sh(store.wt, "git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qam", "old")
    sh(store.wt, "git", "push", "-q", "origin", "HEAD:refs/heads/factory-state-unsaved/1")
    (folder / "status.json").write_text('{"phase": "delivered"}\n')
    env = {"GIT_COMMITTER_DATE": "2099-01-01T00:00:00Z"}
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    store.save("delivered")
    monkeypatch.undo()
    repo = tmp_path / "next-runner"
    sh(tmp_path, "git", "clone", "-q", str(remote), str(repo))
    later = BranchState(repo, "factory-state", tmp_path / "work-next", AUTHOR)
    assert (later.open(1) / "status.json").read_text() == '{"phase": "delivered"}\n'
    assert _branches(remote) == ["factory-state", "main"]


def test_the_end_of_the_job_tries_once_more(tmp_path, monkeypatch):
    remote, store, folder = _one_runner(tmp_path)
    _lose_the_race(monkeypatch, 10 ** 6)
    (folder / "events.jsonl").write_text("a\n")
    store.save("delivered")
    assert store.unsaved
    monkeypatch.undo()                                               # the race is over by now
    assert store.settle() == "saved" and not store.unsaved
    assert "tickets/1/events.jsonl" in _files(remote) and _branches(remote) == ["factory-state", "main"]


def test_a_save_fails_only_when_the_rescue_fails_too(tmp_path, monkeypatch):
    remote, store, folder = _one_runner(tmp_path)
    _lose_the_race(monkeypatch, 10 ** 6, rescue=False)
    (folder / "events.jsonl").write_text("a\n")
    with pytest.raises(GitError, match="could not push state to factory-state: .*cannot lock ref"):
        store.save("work finished: ready_for_judge")
    assert store.settle() == "lost"
    assert sh(store.wt, "git", "show", "HEAD:tickets/1/events.jsonl") == "a"   # still committed in the checkout
