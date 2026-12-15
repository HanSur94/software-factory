"""One automatic merge at a time per base branch, GitHub's merge queue where there is one, the judge once more
after the base was brought in, and a merge that turned the base red is taken back (factory/mergelock.py,
factory/aftermerge.py, deliver)."""
import json
import subprocess
from types import SimpleNamespace

import pytest

from conftest import own_sleep, sh  # noqa: F401 - the product fixture
from test_autonomy import comments, overrides, ticket_ctx

from factory import aftermerge, board, cli, deliver, hosts, mergelock, orchestrator, pipeline

PR = "https://github.com/me/tiny/pull/5"
AUTO = ("  delivery:\n    auto_merge: true\n    auto_merge_rules: { require_judge: false, min_scenarios: 1 }\n")
OFF = "  verify:\n    generated_scenarios: { enabled: false }\n"
NO_JUDGE = AUTO + OFF
ME = ("-c", "user.name=t", "-c", "user.email=t@example.com")


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *ME, *args], text=True, capture_output=True, check=True).stdout.strip()


def commit(repo, name, text="x\n", message=None):
    (repo / name).write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message or f"add {name}")
    return git(repo, "rev-parse", "HEAD")


def outcomes(product, name):
    return [e for e in product.events() if e.get("outcome") == name]


def merging(monkeypatch, refusals=()):
    """A code host that merges: merged collects the pull requests, in order."""
    merged, refusals = [], list(refusals)

    def merge_pr(self, url, branch, method):
        if refusals:
            return refusals.pop(0)
        merged.append(url)
        return None

    monkeypatch.setattr(hosts.LocalHost, "can_merge", True, raising=False)
    monkeypatch.setattr(hosts.LocalHost, "merge_pr", merge_pr, raising=False)
    return merged


# ---- the lock ------------------------------------------------------------------------

def test_a_second_ticket_does_not_get_the_lock_of_the_same_base(product):
    first, second = ticket_ctx(product, 1), ticket_ctx(product, 2)
    lock, why = mergelock.acquire(first, "main")
    assert lock is not None and lock.held and why == ""
    refused, why = mergelock.acquire(second, "main", wait_minutes=0)
    assert refused is None and "Ticket #1 merged gerade in main" in why
    other, _ = mergelock.acquire(second, "release/1.x", wait_minutes=0)       # another base is another lock
    assert other is not None
    mergelock.release(first, lock)
    again, why = mergelock.acquire(second, "main", wait_minutes=0)
    assert again is not None and why == ""


def test_a_lock_nobody_released_is_broken_after_a_while(product):
    first, second = ticket_ctx(product, 1), ticket_ctx(product, 2)
    lock, _ = mergelock.acquire(first, "main")
    info = json.loads(lock.path.read_text())
    lock.path.write_text(json.dumps({**info, "at": "2020-01-01T00:00:00Z"}))   # its run died long ago
    taken, why = mergelock.acquire(second, "main", wait_minutes=0)
    assert taken is not None and json.loads(taken.path.read_text())["ticket"] == 2
    mergelock.release(second, taken)
    assert not taken.path.exists()


def test_the_lock_can_be_switched_off(product):
    ctx = ticket_ctx(product)
    ctx.cfg["delivery"]["merge_lock"] = False
    lock, why = mergelock.acquire(ctx, "main")
    assert lock is not None and lock.held is False and why == ""
    mergelock.release(ctx, lock)


@pytest.fixture
def remote(tmp_path):
    """A remote and two checkouts of it, as two runners have them."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    seed = tmp_path / "seed"
    seed.mkdir()
    git(seed, "init", "-q", "-b", "main")
    commit(seed, "a.txt")
    git(seed, "push", "-q", str(origin), "main")
    clones = []
    for name in ("one", "two"):
        subprocess.run(["git", "clone", "-q", str(origin), str(tmp_path / name)], check=True)
        clones.append(tmp_path / name)

    def ctx(n):
        cfg = {"delivery": {"author": {"name": "factory", "email": "f@example.com"}}}
        return SimpleNamespace(repo=clones[n - 1], ticket=n, cfg=cfg, host=SimpleNamespace(remote=True))
    return origin, ctx


def refs(origin):
    return git(origin, "for-each-ref", "--format=%(refname)", "refs/factory")


def test_on_a_remote_the_lock_is_a_ref_only_one_ticket_can_create(remote):
    origin, ctx = remote
    first, second = ctx(1), ctx(2)
    lock, why = mergelock.acquire(first, "main")
    assert lock.held and lock.ref == "refs/factory/merge-lock/main" and refs(origin) == lock.ref
    assert json.loads(git(origin, "log", "-1", "--format=%B", lock.sha))["ticket"] == 1
    refused, why = mergelock.acquire(second, "main", wait_minutes=0)
    assert refused is None and "Ticket #1 merged gerade in main" in why and refs(origin) == lock.ref
    mergelock.release(second, mergelock.Lock("main", ref=lock.ref, sha="0" * 40))   # not its lock: stays
    assert refs(origin) == lock.ref
    mergelock.release(first, lock)
    assert refs(origin) == ""
    taken, why = mergelock.acquire(second, "main", wait_minutes=0)
    assert taken is not None and taken.held and git(origin, "rev-parse", taken.ref) == taken.sha


def test_a_stale_lock_on_the_remote_is_broken(remote, monkeypatch):
    origin, ctx = remote
    monkeypatch.setattr(mergelock.events, "now", lambda: "2020-01-01T00:00:00Z")
    old, _ = mergelock.acquire(ctx(1), "main")
    monkeypatch.undo()
    taken, why = mergelock.acquire(ctx(2), "main", wait_minutes=0)
    assert taken is not None and git(origin, "rev-parse", taken.ref) == taken.sha != old.sha
    mergelock.release(ctx(1), old)                       # the old holder comes back late: the new lock stays
    assert git(origin, "rev-parse", taken.ref) == taken.sha


def test_a_remote_that_takes_no_such_ref_does_not_stop_the_merge(remote, monkeypatch):
    origin, ctx = remote
    hook = origin / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    lock, why = mergelock.acquire(ctx(1), "main")
    assert lock is not None and lock.held is False and why == ""


# ---- two tickets that finish at the same time -----------------------------------------

def test_a_ticket_waits_for_the_other_merge_and_is_tested_on_its_result(product, monkeypatch):
    overrides(product, NO_JUDGE)
    merged = merging(monkeypatch)
    other = ticket_ctx(product, 2)
    lock, _ = mergelock.acquire(other, "main")           # ticket 2 is between "bring in the base" and "merged"
    order = []

    def the_other_ticket_merges(seconds):
        if lock.held:
            commit(product.repo, "other.md", "from ticket 2\n", "ticket 2")
            order.append("ticket 2 merged")
            mergelock.release(other, lock)
    own_sleep(monkeypatch, mergelock, the_other_ticket_merges)
    real = hosts.LocalHost.merge_pr
    monkeypatch.setattr(hosts.LocalHost, "merge_pr", lambda self, *a: order.append("ticket 1 merged") or real(self, *a))

    assert cli.main(product.args[:-2]) == 0
    st = product.status()
    assert st["phase"] == "merged" and len(merged) == 1 and order == ["ticket 2 merged", "ticket 1 merged"]
    wt = product.work / "wt-1"
    assert (wt / "other.md").read_text() == "from ticket 2\n"            # ticket 1 took in what ticket 2 merged
    evs = product.events()
    took_in = max(i for i, e in enumerate(evs) if e.get("kind") == "check")
    first_pr = min(i for i, e in enumerate(evs) if e.get("outcome") == "merged")
    assert took_in < first_pr                                             # and its checks ran before its merge
    checks_after = [e for e in evs if e.get("kind") == "check"]
    assert len(checks_after) >= 4                                         # both checks twice: before and on the new base
    assert not list((product.work / "state" / "locks").glob("*.json"))    # the lock is given back


def test_a_ticket_that_waited_too_long_is_merged_by_the_sweep_on_the_new_base(product, monkeypatch):
    overrides(product, AUTO + "    merge_lock: { wait_minutes: 0 }\n" + OFF)
    merged = merging(monkeypatch)
    other = ticket_ctx(product, 2)
    lock, _ = mergelock.acquire(other, "main")
    assert cli.main(product.args[:-2]) == 0
    assert product.status()["phase"] == "delivered" and merged == []
    waiting = outcomes(product, "merge_waiting")
    assert len(waiting) == 1 and "Ticket #2 merged gerade in main" in waiting[0]["detail"]
    assert "Sobald GitHub den Merge zulässt" in comments(product)

    ctx = ticket_ctx(product)
    ctx.status["pr"] = PR
    ctx.save("pull request on GitHub")
    assert deliver.retry_merge(ticket_ctx(product)) == "waiting" and merged == []   # still the other's turn
    mergelock.release(other, lock)

    behind = [1]
    monkeypatch.setattr(hosts.LocalHost, "behind_base", lambda self, url: behind[0])
    monkeypatch.setattr(hosts.LocalHost, "pull_request", lambda self, url: {"head": "a" * 40, "conflict": False, "merge_state": "clean"})
    assert deliver.retry_merge(ticket_ctx(product)) == "waiting" and merged == []
    updates = [json.loads(u) for u in (product.run_dir / "updated-branches.jsonl").read_text().splitlines()]
    assert updates == [{"pr": PR, "head": "a" * 40}]                      # brought up to date instead of merged
    assert "lag hinter main" in outcomes(product, "merge_waiting")[-1]["detail"] or outcomes(product, "base_updated")
    behind[0] = 0                                                          # its checks ran on the new base
    assert deliver.retry_merge(ticket_ctx(product)) == "merged" and merged == [PR]
    assert product.status()["phase"] == "merged"


# ---- the judge once more --------------------------------------------------------------

def test_the_judge_looks_again_when_the_base_changed_the_tickets_files(product, monkeypatch):
    overrides(product, AUTO)
    lines = "".join(f"line {i}\n" for i in range(12))
    commit(product.repo, "FACTORY_DRYRUN.md", "# Dry run\n\n" + lines)        # the file the ticket will add to
    merged = merging(monkeypatch)
    real = deliver._freshen

    def base_moves_first(ctx, title, verdict=None):
        if not ctx.status.get("rejudge_rounds"):   # another ticket changed the top of the same file meanwhile
            commit(product.repo, "FACTORY_DRYRUN.md", "# Dry run, edited\n\n" + lines, "another ticket")
        return real(ctx, title, verdict)
    monkeypatch.setattr(deliver, "_freshen", base_moves_first)
    assert cli.main(product.args) == 0
    st = product.status()
    assert st["phase"] == "judge" and st["rejudge_rounds"] == 1 and merged == []
    again = outcomes(product, "rejudge")
    assert len(again) == 1 and "FACTORY_DRYRUN.md" in again[0]["detail"]
    assert "Der Richter prüft noch einmal" in comments(product)
    assert [json.loads(x) for x in (product.run_dir / "dispatched.jsonl").read_text().splitlines()][-1] == {"issue": 1}
    assert not list((product.work / "state" / "locks").glob("*.json"))    # the lock is free for others meanwhile

    assert cli.main(product.args) == 0                                     # the round the dispatch starts
    assert product.status()["phase"] == "merged" and len(merged) == 1


def test_a_base_that_touched_other_files_does_not_ask_the_judge_again(product, monkeypatch):
    overrides(product, AUTO)
    merged = merging(monkeypatch)
    real, moved = deliver._freshen, []

    def base_moves_first(ctx, title, verdict=None):
        if not moved:
            moved.append(commit(product.repo, "elsewhere.md", "x\n"))
        return real(ctx, title, verdict)
    monkeypatch.setattr(deliver, "_freshen", base_moves_first)
    assert cli.main(product.args) == 0
    assert product.status()["phase"] == "merged" and len(merged) == 1 and not outcomes(product, "rejudge")


# ---- GitHub's merge queue ---------------------------------------------------------------

def queue(monkeypatch, error=None):
    asked = []
    monkeypatch.setattr(hosts.LocalHost, "merge_queue", lambda self, base: asked.append(("queue?", base)) or True, raising=False)
    monkeypatch.setattr(hosts.LocalHost, "enqueue_pr", lambda self, url: asked.append(("enqueue", url)) or error, raising=False)
    return asked


def test_where_the_base_has_a_merge_queue_the_pull_request_goes_into_it(product, monkeypatch):
    overrides(product, NO_JUDGE)
    merged, asked = merging(monkeypatch), queue(monkeypatch)
    assert cli.main(product.args[:-2]) == 0
    st = product.status()
    assert st["phase"] == "delivered" and st["merge_queued"] and merged == []      # GitHub merges, not the factory
    assert [a[0] for a in asked] == ["queue?", "enqueue"] and asked[0][1] == "main"
    assert len(outcomes(product, "merge_queued")) == 1
    assert "Merge-Queue" in outcomes(product, "merge_waiting")[0]["detail"]
    assert not (product.work / "state" / "locks").exists() or not list((product.work / "state" / "locks").glob("*.json"))
    assert deliver.retry_merge(ticket_ctx(product)) in ("waiting", "ignored")
    assert [a[0] for a in asked].count("enqueue") == 1                             # not put in twice

    ctx = ticket_ctx(product)
    ctx.status["pr"] = PR
    ctx.save("pull request on GitHub")
    state = {"open": True, "merged": False, "queued": True}
    monkeypatch.setattr(hosts.LocalHost, "pr_state", lambda self, url: dict(state), raising=False)
    monkeypatch.setattr(hosts.LocalHost, "pr_info", lambda self, url: {"merge_commit_sha": "c" * 40}, raising=False)
    done, decisions = {"ci": []}, []
    aftermerge.sweep(ticket_ctx(product), lambda n: ticket_ctx(product, n), done, decisions)
    assert product.status()["phase"] == "delivered" and done["ci"] == []           # still in the queue
    state.update(open=False, merged=True, queued=False)
    aftermerge.sweep(ticket_ctx(product), lambda n: ticket_ctx(product, n), done, decisions)
    st = product.status()
    assert st["phase"] == "merged" and done["ci"] == [(1, "merged")] and st["merge_sha"] == "c" * 40
    assert "über die Merge-Queue" in outcomes(product, "merged")[0]["detail"] and merged == []
    assert "## Abschlussbericht" in comments(product)


def test_a_pull_request_the_queue_gives_back_stays_for_the_owner(product, monkeypatch):
    overrides(product, NO_JUDGE)
    merging(monkeypatch), queue(monkeypatch)
    assert cli.main(product.args[:-2]) == 0
    ctx = ticket_ctx(product)
    ctx.status["pr"] = PR
    ctx.save("pull request on GitHub")
    monkeypatch.setattr(hosts.LocalHost, "pr_state", lambda self, url: {"open": True, "merged": False, "queued": False}, raising=False)
    done, decisions = {"ci": []}, []
    aftermerge.sweep(ticket_ctx(product), lambda n: ticket_ctx(product, n), done, decisions)
    st = product.status()
    assert st["phase"] == "delivered" and not st["merge_queued"]
    assert "Merge-Queue" in outcomes(product, "merge_held")[-1]["detail"] and decisions[-1]["action"] == "left"


def test_a_merge_the_closed_pull_request_reports_from_the_queue_is_not_a_human_merge(product, monkeypatch):
    overrides(product, NO_JUDGE)
    merging(monkeypatch), queue(monkeypatch)
    assert cli.main(product.args[:-2]) == 0
    deliver.human_outcome(ticket_ctx(product), merged=True)
    evs = product.events()
    assert product.status()["phase"] == "merged" and not [e for e in evs if e.get("kind") == "human" and e.get("outcome") == "merged"]


def test_the_queue_can_be_switched_off_and_a_queue_that_refuses_is_said(product, monkeypatch):
    overrides(product, AUTO + "    merge_queue: 'off'\n" + OFF)
    merged, asked = merging(monkeypatch), queue(monkeypatch)
    assert cli.main(product.args[:-2]) == 0
    assert product.status()["phase"] == "merged" and asked == [] and len(merged) == 1


def test_a_queue_that_refuses_the_pull_request_is_said(product, monkeypatch):
    overrides(product, NO_JUDGE)
    merged, asked = merging(monkeypatch), queue(monkeypatch, error="Pull request is in draft")
    assert cli.main(product.args[:-2]) == 0
    st = product.status()
    assert st["phase"] == "delivered" and not st.get("merge_queued") and merged == []
    assert "nicht angenommen: Pull request is in draft" in outcomes(product, "merge_waiting")[0]["detail"]


# ---- after the merge --------------------------------------------------------------------

class Base:
    """The base branch of the product repository, as GitHub would report on it."""

    def __init__(self, product, monkeypatch, state="red", before="green"):
        self.product, self.labels, self.reopened, self.merged = product, [], [], []
        self.parent = git(product.repo, "rev-parse", "main")
        self.sha = commit(product.repo, "thing.md", "the ticket's change\n", "Add a thing (#5)")
        self.states = {self.sha: state, self.parent: before}
        for name, fn in {
            "can_merge": True,
            "pr_info": lambda host, url: {"merge_commit_sha": self.sha},
            "checks_state": lambda host, sha: self.states.get(sha, "green"),
            "commit_parents": lambda host, sha: git(product.repo, "rev-list", "--parents", "-n", "1", sha).split()[1:],
            "failed_check": lambda host, sha: ("suite", "77"),
            "failed_log": lambda host, run_id, limit=12000, wait_s=300: "AssertionError: thing is BROKEN",
            "labels": lambda host, add=(), remove=(): self.labels.append((host.ticket, list(add), list(remove))),
            "reopen_issue": lambda host: self.reopened.append(host.ticket),
            "merge_pr": lambda host, url, branch, method: self.merged.append((url, branch)) or None,
        }.items():
            monkeypatch.setattr(hosts.LocalHost, name, fn, raising=False)

    def sweep(self):
        done, decisions = {"ci": []}, []
        aftermerge.sweep(ticket_ctx(self.product), lambda n: ticket_ctx(self.product, n), done, decisions)
        return done, decisions


def merged_ticket(product, monkeypatch, extra="", **kw):
    overrides(product, AUTO + extra + OFF)
    assert cli.main(product.args[:-2]) == 0
    base = Base(product, monkeypatch, **kw)
    ctx = ticket_ctx(product)
    ctx.status["pr"] = PR
    assert deliver.ci_result(ctx, "suite", "success", "9", "") == "merged"
    st = product.status()
    assert st["merge_sha"] == base.sha and st["merge_watch"]["state"] == "pending"
    base.merged.clear()
    return base


LABEL_PAUSE = "    after_merge: { pause: label }\n"


def test_a_merge_that_turns_the_base_red_is_reverted_and_auto_merge_pauses(product, monkeypatch):
    base = merged_ticket(product, monkeypatch, LABEL_PAUSE)                         # the pause as it was: until you
    done, decisions = base.sweep()
    st = product.status()
    assert st["phase"] == "reverted" and st["merge_watch"]["state"] == "reverted" and done["reverted"] == [1]
    assert "main rot gemacht (`suite`) und wurde zurückgenommen" in st["stopped"]
    assert decisions[-1]["action"] == "reverted" and "Auto-Merge pausiert" in decisions[-1]["why"]

    repo = product.repo
    assert git(repo, "rev-parse", "factory/revert-1~1") == base.sha                 # the revert sits on the merge
    assert git(repo, "rev-parse", "factory/revert-1^{tree}") == git(repo, "rev-parse", f"{base.parent}^{{tree}}")
    assert "Revert:" in git(repo, "log", "-1", "--format=%s", "factory/revert-1")
    assert base.merged and base.merged[0][1] == "factory/revert-1"                   # merged at once: nothing landed since
    assert not (product.work / "revert-1").exists()

    text = comments(product)
    assert "**Merge zurückgenommen:**" in text and "AssertionError: thing is BROKEN" in text
    assert "merged die Factory in diesem Projekt nichts mehr" in text and "`factory:reverted`" in text
    assert base.reopened == [1]
    assert (1, ["factory:reverted", "factory:needs-human"], ["factory:done", "factory:review", "factory:running"]) in base.labels
    assert outcomes(product, "reverted") and st["ci_findings"] and "AssertionError" in st["ci_findings"]

    # automatic merges pause while the ticket carries the label
    holding = [{"number": 1, "created_at": "2026-12-06T10:00:00Z"}]
    monkeypatch.setattr(hosts.LocalHost, "open_issues", lambda self, label: holding if label == "factory:reverted" else [])
    other = ticket_ctx(product)
    assert "Auto-Merge ist pausiert" in aftermerge.paused(other) and "#1" in aftermerge.paused(other)
    assert "Auto-Merge ist pausiert" in deliver._merge_in_turn(other, PR, None)[0]
    assert deliver._merge_now(other, PR, None, {"title": "x"})[0] == "waiting"      # tried again once it is lifted
    assert base.merged == [base.merged[0]]
    holding.clear()                                                                   # a person took the label away
    assert aftermerge.paused(other) is None

    base.sweep()                                                                      # nothing is done twice
    assert len(outcomes(product, "reverted")) == 1


# ---- how long automatic merges pause (delivery.after_merge.pause) ----------------------------

def test_the_pause_setting_reads_old_and_new_values():
    assert aftermerge.pause_mode(None) == aftermerge.pause_mode(True) == "until_green"   # the default
    assert aftermerge.pause_mode(False) == aftermerge.pause_mode("off") == "off"
    assert aftermerge.pause_mode("label") == "label" and aftermerge.pause_mode("nonsense") == "until_green"
    assert aftermerge.settings(cli.load_config())["pause"] == "until_green"
    from factory import config
    for value in ("until_green", "label", "off", True, False):
        config.check(config.deep_merge(cli.load_config(), {"delivery": {"after_merge": {"pause": value}}}), "test")


def labelled(monkeypatch, numbers):
    """The open issues that carry the label reverted, as GitHub would list them."""
    holding = [{"number": n, "created_at": "2026-12-06T10:00:00Z"} for n in numbers]
    monkeypatch.setattr(hosts.LocalHost, "open_issues", lambda self, label: holding if label == "factory:reverted" else [])
    return holding


def test_a_revert_that_gives_back_the_green_base_pauses_nothing(product, monkeypatch):
    base = merged_ticket(product, monkeypatch)                                       # nothing landed since: merged at once
    done, decisions = base.sweep()
    st = product.status()
    assert st["phase"] == "reverted" and st["merge_watch"]["state"] == "reverted" and st["merge_watch"]["paused_at"]
    assert "Auto-Merge läuft weiter" in decisions[-1]["why"]
    text = comments(product)
    assert "wieder den grünen Stand von vor dem Merge" in text and "merged die Factory in diesem Projekt nichts mehr" not in text
    labelled(monkeypatch, [1])                                                        # the label only marks the ticket
    assert aftermerge.paused(ticket_ctx(product)) is None


def test_merges_pause_until_the_revert_is_merged_and_the_base_is_green_again(product, monkeypatch):
    base = merged_ticket(product, monkeypatch)
    later = commit(product.repo, "later.md")                                           # more landed: the revert waits
    base.sweep()
    assert product.status()["merge_watch"]["state"] == "reverting"
    assert "Bis der Revert gemergt und `main` wieder grün ist" in comments(product)
    labelled(monkeypatch, [1])
    other = ticket_ctx(product)
    why = aftermerge.paused(other)
    assert "Auto-Merge ist pausiert" in why and "#1" in why and "von selbst weiter" in why
    assert deliver._merge_now(other, PR, None, {"title": "x"}) == ("waiting", [why])

    # the revert is merged (by the sweep or by a person): its pull request is gone
    monkeypatch.setattr(hosts.LocalHost, "pull_request", lambda self, url: None)
    ctx = ticket_ctx(product)
    ctx.status["merge_watch"]["revert_pr"] = PR.replace("/5", "/6")
    ctx.save("revert pull request on GitHub")
    base.sweep()
    assert product.status()["merge_watch"]["state"] == "recovering" and aftermerge.paused(other)

    # the newest commit of the base: nothing reports on it yet, so its CI is started once
    overrides(product, "  delivery:\n    trigger_workflows: [ci.yml]\n")
    head = git(product.repo, "rev-parse", "main")
    base.states[head] = "pending"
    monkeypatch.setattr(hosts.LocalHost, "branch_head", lambda self, branch: git(product.repo, "rev-parse", branch))
    base.sweep()
    base.sweep()
    runs = [json.loads(x) for x in (product.run_dir / "workflows.jsonl").read_text().splitlines()]
    assert [r for r in runs if r["workflow"] == "ci.yml"] == [{"workflow": "ci.yml", "ref": "main", "inputs": {}}]
    assert product.status()["merge_watch"]["state"] == "recovering" and aftermerge.paused(other)

    base.states[head] = "red"                                                         # still broken: still paused
    base.sweep()
    assert aftermerge.paused(other)

    # a pull request waits for its merge meanwhile; the base turns green: merges go on by themselves
    waiting = product.work / "state" / "tickets" / "2"
    waiting.mkdir(parents=True)
    (waiting / "status.json").write_text(json.dumps({"phase": "delivered", "pr": PR}))
    (waiting / "events.jsonl").write_text(json.dumps({"outcome": "merge_waiting", "detail": why}) + "\n")
    base.states[head] = "green"
    done, decisions = base.sweep()
    st = product.status()
    assert st["merge_watch"]["state"] == "recovered" and outcomes(product, "merges_resumed")
    assert decisions[-1]["action"] == "resumed" and "wieder grün" in decisions[-1]["why"]
    text = comments(product)
    assert "**Auto-Merge läuft wieder:**" in text and "1 Pull Request wartete auf seinen Merge." in text
    assert aftermerge.paused(other) is None                                           # though the label is still there
    base.sweep()
    assert text.count("Auto-Merge läuft wieder") == comments(product).count("Auto-Merge läuft wieder")   # said once
    assert later


def test_a_revert_that_could_not_be_made_pauses_until_someone_makes_the_base_green(product, monkeypatch):
    base = merged_ticket(product, monkeypatch)
    commit(product.repo, "thing.md", "the ticket's change\nand more on top\n", "later work on the same file")
    base.sweep()
    assert product.status()["merge_watch"]["state"] == "recovering"
    labelled(monkeypatch, [1])
    other = ticket_ctx(product)
    monkeypatch.setattr(hosts.LocalHost, "branch_head", lambda self, branch: git(product.repo, "rev-parse", branch))
    base.states[git(product.repo, "rev-parse", "main")] = "red"
    base.sweep()
    assert aftermerge.paused(other)
    fixed = commit(product.repo, "thing.md", "fixed by hand\n", "fix the base")       # a person repairs the base
    base.states[fixed] = "green"
    base.sweep()
    assert product.status()["merge_watch"]["state"] == "recovered" and aftermerge.paused(other) is None


def test_a_base_without_any_ci_does_not_pause_merges_for_ever(product, monkeypatch):
    base = merged_ticket(product, monkeypatch)
    commit(product.repo, "thing.md", "the ticket's change\nand more on top\n", "later work on the same file")
    base.sweep()
    labelled(monkeypatch, [1])
    ctx = ticket_ctx(product)
    ctx.status["merge_watch"].update(since="2020-01-01T00:00:00Z", paused_at="2020-01-01T00:00:00Z")
    ctx.save("long ago")
    base.sweep()                                                                      # LocalHost: no head, nothing reports
    st = product.status()
    assert st["merge_watch"]["state"] == "recovered" and st["merge_watch"]["unwatched"]
    assert "keine CI berichtet" in comments(product) and aftermerge.paused(ticket_ctx(product)) is None


def test_the_pause_can_be_switched_off_and_a_ticket_without_status_still_holds(product, monkeypatch):
    base = merged_ticket(product, monkeypatch, "    after_merge: { pause: 'off' }\n")
    commit(product.repo, "later.md")
    done, decisions = base.sweep()
    assert "pausiert" not in decisions[-1]["why"] and "Label" not in comments(product).split("Revert wartet")[-1]
    labelled(monkeypatch, [1, 9])
    assert aftermerge.paused(ticket_ctx(product)) is None
    assert aftermerge.holds(None) and not aftermerge.holds({"phase": "rework_ci", "merge_watch": {"state": "recovering"}})


def test_a_base_that_stays_green_ends_the_watch(product, monkeypatch):
    base = merged_ticket(product, monkeypatch, state="pending")
    base.sweep()
    assert product.status()["merge_watch"]["state"] == "pending"                     # its CI still runs
    base.states[base.sha] = "green"
    base.sweep()
    st = product.status()
    assert st["phase"] == "merged" and st["merge_watch"]["state"] == "green" and base.reopened == []
    assert outcomes(product, "base_green")


def test_a_base_that_was_red_before_is_not_blamed_on_the_merge(product, monkeypatch):
    base = merged_ticket(product, monkeypatch, before="red")
    done, decisions = base.sweep()
    st = product.status()
    assert st["phase"] == "merged" and st["merge_watch"]["state"] == "base_was_red" and base.merged == []
    assert "schon vor diesem Merge" in decisions[-1]["why"] and done["reverted"] == []


def test_a_revert_that_conflicts_is_left_to_the_owner_and_still_pauses(product, monkeypatch):
    base = merged_ticket(product, monkeypatch)
    commit(product.repo, "thing.md", "the ticket's change\nand more on top\n", "later work on the same file")
    commit(product.repo, "thing.md", "rewritten\n", "and again")
    base.sweep()
    st = product.status()
    assert st["phase"] == "reverted" and st["reverted"]["pr"] is None and base.merged == []
    assert "ließ sich aber nicht automatisch zurücknehmen" in st["stopped"]
    assert "von Hand zurücknehmen" in comments(product)
    assert any("factory:reverted" in add for _, add, _ in base.labels)


def test_a_revert_waits_for_its_checks_when_more_landed_since(product, monkeypatch):
    base = merged_ticket(product, monkeypatch)
    commit(product.repo, "later.md")                                                  # another change after the merge
    done, decisions = base.sweep()
    st = product.status()
    assert st["phase"] == "reverted" and st["merge_watch"]["state"] == "reverting" and base.merged == []
    assert "Revert offen" in decisions[-1]["why"]
    assert not (product.repo / "thing.md").exists() or git(product.repo, "show", "factory/revert-1:later.md")
    url = st["merge_watch"]["revert_pr"]
    base.states[git(product.repo, "rev-parse", "factory/revert-1")] = "pending"
    ctx = ticket_ctx(product)
    ctx.status["merge_watch"]["revert_pr"] = PR.replace("/5", "/6")                   # as GitHub would name it
    ctx.save("revert pull request on GitHub")
    head = git(product.repo, "rev-parse", "factory/revert-1")
    monkeypatch.setattr(hosts.LocalHost, "pull_request", lambda self, u: {"head": head, "conflict": False, "merge_state": "clean"})
    base.sweep()
    assert base.merged == [] and url                                                  # its checks are not green yet
    base.states[head] = "green"
    base.sweep()
    assert base.merged == [(PR.replace("/5", "/6"), "factory/revert-1")]
    # merged: the pause now waits for the base to be green again (pause: until_green)
    assert product.status()["merge_watch"]["state"] == "recovering" and outcomes(product, "revert_merged")


def test_no_ci_on_the_base_ends_the_watch_after_a_while(product, monkeypatch):
    base = merged_ticket(product, monkeypatch, state="pending")
    ctx = ticket_ctx(product)
    ctx.status["merge_watch"]["since"] = "2020-01-01T00:00:00Z"
    ctx.save("long ago")
    base.sweep()
    assert product.status()["merge_watch"]["state"] == "unwatched"


def test_a_merge_no_workflow_ran_for_gets_the_projects_ci_started_on_the_base(product, monkeypatch):
    overrides(product, AUTO + "    trigger_workflows: [ci.yml]\n" + OFF)
    assert cli.main(product.args[:-2]) == 0
    base = Base(product, monkeypatch, state="pending")
    ctx = ticket_ctx(product)
    ctx.status["pr"] = PR
    assert deliver.ci_result(ctx, "suite", "success", "9", "") == "merged"
    seen = {}                                               # a merge by the job token starts no workflow
    monkeypatch.setattr(hosts.LocalHost, "check_states", lambda self, sha: dict(seen), raising=False)
    base.sweep()
    base.sweep()
    runs = [json.loads(x) for x in (product.run_dir / "workflows.jsonl").read_text().splitlines()]
    assert [r for r in runs if r["workflow"] == "ci.yml" and r["ref"] == "main"] == [{"workflow": "ci.yml", "ref": "main", "inputs": {}}]
    assert product.status()["merge_watch"]["requested"] == ["ci.yml"]


def test_the_watch_can_be_switched_off(product, monkeypatch):
    overrides(product, AUTO + "    after_merge: { watch: false }\n" + OFF)
    assert cli.main(product.args[:-2]) == 0
    Base(product, monkeypatch)
    ctx = ticket_ctx(product)
    ctx.status["pr"] = PR
    assert deliver.ci_result(ctx, "suite", "success", "9", "") == "merged"
    assert "merge_watch" not in product.status()


def test_the_orchestrators_sweep_runs_the_watch(product, monkeypatch):
    base = merged_ticket(product, monkeypatch)
    done = orchestrator.sweep(ticket_ctx(product), lambda n: ticket_ctx(product, n))
    assert done["reverted"] == [1] and any(d["action"] == "reverted" for d in done["decisions"])
    assert product.status()["phase"] == "reverted" and base.reopened == [1]


# ---- a reverted ticket afterwards -------------------------------------------------------

def test_starting_a_reverted_ticket_again_reworks_it_with_the_log_and_lifts_the_pause(product, monkeypatch):
    base = merged_ticket(product, monkeypatch)
    base.sweep()
    ctx = ticket_ctx(product)
    ctx.status["reverted"]["restored"] = True              # on GitHub the branch comes back from the pull request
    base.labels.clear()
    assert pipeline._resume(ctx, ctx.host.issue()) is True
    assert ctx.status["phase"] == "rework_ci" and ctx.status["stopped"] is None
    assert (1, [], ["factory:reverted"]) in base.labels

    lost = ticket_ctx(product)                             # without its branch there is nothing to rework
    lost.status["reverted"]["restored"] = False
    assert pipeline._resume(lost, lost.host.issue()) is True and lost.status["phase"] == "reverted"


def test_the_board_shows_a_reverted_ticket_in_its_own_state():
    status = {"phase": "reverted", "stopped": "Der Merge hat main rot gemacht (`suite`) und wurde zurückgenommen",
              "reverted": {"check": "suite", "pr": "https://github.com/o/game/pull/9"}, "pr": PR}
    card = board.card("o/game", 4, {"status.json": json.dumps(status)}, None, None)
    assert card["column"] == "stopped" and card["step"] == "Merge zurückgenommen" and card["reverted"] is True
    assert "rot gemacht" in card["detail"]
    deliver_station = next(s for s in card["workflow"]["stations"] if s["id"] == "deliver")
    assert "zurückgenommen" in json.dumps(deliver_station, ensure_ascii=False)
    merged = board.card("o/game", 5, {"status.json": json.dumps({"phase": "merged", "merge_watch": {"state": "pending"}})}, None, None)
    assert merged["reverted"] is False and merged["column"] == "done"
    page = (board.ROOT / "factory" / "board.html").read_text()
    assert "c.reverted" in page and "ACTION.reverted" in page
