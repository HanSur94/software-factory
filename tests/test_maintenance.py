"""Maintenance runs (factory/maintenance.py): a station without a ticket changes code on its own branch, under the
guard, with the project's checks and the reviewer, and opens a pull request that the PR agent takes."""
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml
from conftest import PROFILE, sh

from factory import fake, gitops, maintenance, orchestrator, pragent
from factory.config import deep_merge, load_config
from factory.context import Ctx, new_status
from factory.state import LocalState

TODAY = datetime.now(timezone.utc).strftime("%Y%m%d")


class Host:
    """The code host as a maintenance run sees it: pushes, pull requests, labels, issues, workflow runs."""
    remote, repo, owner, lang = False, "me/tiny", "me", "en"

    def __init__(self, private=True, refuse_advisory=False):
        self.pushed, self.prs, self.labels, self.issues, self.advisories, self.dispatched = [], [], [], [], [], []
        self.is_private, self.refuse_advisory = private, refuse_advisory
        self.pulls, self.files, self.merged, self.open = {}, {}, [], []
        self.dispatch_error = None

    def push(self, worktree, branch):
        self.pushed.append((branch, gitops.head(Path(worktree)), gitops.git(Path(worktree), "diff", "--name-only", "HEAD~1")))

    def open_pr(self, branch, base, title, body):
        self.prs.append({"branch": branch, "base": base, "title": title, "body": body})
        return f"https://github.com/me/tiny/pull/{100 + len(self.prs)}"

    def labels_on(self, number, add=(), remove=()):
        self.labels.append((number, list(add)))

    def create_issue(self, title, body, labels):
        self.issues.append({"title": title, "body": body, "labels": list(labels)})
        return 200 + len(self.issues)

    def create_advisory(self, summary, description, severity):
        if self.refuse_advisory:
            raise RuntimeError("HTTP 403: Resource not accessible by integration")
        self.advisories.append({"summary": summary, "description": description, "severity": severity})
        return f"https://github.com/me/tiny/security/advisories/GHSA-{len(self.advisories)}"

    def private(self):
        return self.is_private

    def pull(self, number):
        return self.pulls.get(number)

    def pr_files(self, number):
        return list(self.files.get(number, []))

    def merged_pulls(self, base, limit=100):
        return list(self.merged)

    def open_pulls(self):
        return list(self.open)

    def caller_workflow(self):
        return "factory.yml"

    def default_branch(self):
        return "main"

    def run_workflow(self, workflow, ref, inputs=None):
        if self.dispatch_error:
            raise RuntimeError(self.dispatch_error)
        self.dispatched.append(inputs)


def make_ctx(product, host=None, **over):
    cfg = deep_merge(deep_merge(load_config(), {"ui": {"language": "en"}}), over)
    store = LocalState(product.work / "state")
    store.tickets_dir().mkdir(parents=True, exist_ok=True)
    return Ctx(cfg=cfg, profile=yaml.safe_load(PROFILE), repo=product.repo, workdir=product.work, ticket=0,
               run_dir=product.work, status=new_status(0), host=host or Host(), store=store, base_ref="HEAD",
               base_branch="main")


def writes(name, text="x\n"):
    """A station's work: write one file, report what it did."""
    def work(ctx, wt, feedback):
        (wt / name).parent.mkdir(parents=True, exist_ok=True)
        (wt / name).write_text(text)
        return {"title": f"write {name}", "feedback": feedback}
    return work


def describe(result):
    return result["title"], "Body of the change."


def test_a_change_goes_from_its_own_branch_to_a_pull_request_that_waits_for_the_owner(product):
    host = Host()
    ctx = make_ctx(product, host, pr_agent={"mode": "merge"})
    run = maintenance.start(ctx, "test", 2.0, "a test")
    entry = maintenance.change(run, "one", writes("app.py"), describe, purpose="Write app.py.")
    assert entry["outcome"] == "opened" and entry["branch"] == f"factory/maint-test-{TODAY}"
    assert host.pushed[0][0] == entry["branch"] and host.pushed[0][2] == "app.py"
    pr = host.prs[0]
    assert pr["base"] == "main" and pr["title"] == "write app.py"
    assert "do-not-merge" in pr["body"] and "approved the change before it was pushed" in pr["body"]
    assert host.labels == [(101, ["do-not-merge"])]                        # review mode: the hold label
    record = maintenance.finish(run, "opened", "1 PR")
    saved = json.loads((run.state_dir / "run.json").read_text())
    assert saved["outcome"] == "opened" and saved["changes"][0]["pr"].endswith("/pull/101") and record["ended"]
    kinds = [(e["station"], e["kind"], e.get("outcome")) for e in json.loads("[" + ",".join(
        (run.state_dir / "events.jsonl").read_text().split("\n")[:-1]) + "]")]
    assert ("reviewer", "agent", "ok") in kinds and ("checks", "verdict", "pass") in kinds
    # the worktree is gone, the pushed branch stays for the pull request
    assert not any(p.name.startswith("maint-test") for p in product.work.iterdir() if p.is_dir())
    assert gitops.git_ok(product.repo, "rev-parse", "--verify", f"refs/heads/{entry['branch']}")


def test_in_auto_mode_there_is_no_hold_label_and_the_text_says_who_merges(product):
    host = Host()
    ctx = make_ctx(product, host, pr_agent={"mode": "merge"})
    run = maintenance.start(ctx, "test", 2.0, "a test")
    maintenance.change(run, "one", writes("app.py"), describe, merge="auto")
    assert host.labels == [] and "the PR agent merges this pull request" in host.prs[0]["body"]
    off = make_ctx(product, Host(), pr_agent={"mode": "review"})
    run = maintenance.start(off, "test", 2.0, "a test")
    maintenance.change(run, "two", writes("b.py"), describe, merge="auto")
    assert "pr_agent.mode: review" in off.host.prs[0]["body"]


def test_a_second_change_the_same_day_gets_the_next_branch_name(product):
    ctx = make_ctx(product)
    run = maintenance.start(ctx, "test", 4.0, "a test")
    first = maintenance.change(run, "one", writes("a.py"), describe)
    second = maintenance.change(run, "two", writes("b.py"), describe)
    assert first["branch"] == f"factory/maint-test-{TODAY}" and second["branch"] == f"factory/maint-test-{TODAY}-2"


def test_protected_paths_and_paths_outside_the_allowed_ones_are_thrown_away(product):
    host = Host()
    ctx = make_ctx(product, host)

    def work(ctx, wt, feedback):
        for name in (".github/workflows/x.yml", ".factory/profile.yaml", "src/app.py", "docs/guide.md"):
            (wt / name).parent.mkdir(parents=True, exist_ok=True)
            (wt / name).write_text("changed\n")
        return {"title": "t"}
    run = maintenance.start(ctx, "test", 2.0, "a test")
    entry = maintenance.change(run, "docs", work, describe, allowed=["docs/"])
    assert entry["outcome"] == "opened" and entry["files"] == ["docs/guide.md"]
    assert host.pushed[0][2] == "docs/guide.md"
    assert any("thrown away" in n for n in run.record["notes"])
    # only protected changes: nothing to push, the branch is deleted
    only = maintenance.change(run, "bad", writes(".github/workflows/y.yml"), describe)
    assert only["outcome"] == "nothing" and len(host.pushed) == 1
    assert not gitops.git_ok(product.repo, "rev-parse", "--verify", f"refs/heads/{only['branch']}")


def test_red_checks_go_back_to_the_station_and_a_change_that_stays_red_is_not_pushed(product):
    host = Host()
    ctx = make_ctx(product, host)
    seen = []

    def heals(ctx, wt, feedback):
        seen.append(feedback)
        (wt / "NOTES.md").write_text("fine\n" if feedback else "BROKEN\n")
        return {"title": "heals"}
    run = maintenance.start(ctx, "test", 2.0, "a test")
    assert maintenance.change(run, "heals", heals, describe)["outcome"] == "opened"
    assert seen[0] is None and "checks fail" in seen[1] and "marker" in seen[1]

    def stays(ctx, wt, feedback):
        (wt / "NOTES.md").write_text("BROKEN\n")
        return {"title": "stays"}
    entry = maintenance.change(run, "stays", stays, describe, check_rounds=1)
    assert entry["outcome"] == "failed" and "marker" in entry["detail"] and len(host.pushed) == 1


def test_blocking_review_points_go_back_to_the_station_once(product, monkeypatch):
    host = Host()
    ctx = make_ctx(product, host)
    real, reviews = fake.run, []

    def reviewer(role, values, cwd, out):
        if role == "reviewer":
            reviews.append(1)
            verdict = "changes" if len(reviews) == 1 else "approve"
            blocking = "\n  - text: \"the input is not checked\"" if verdict == "changes" else " []"
            out.write_text(f"---\nschema: review/1\nverdict: {verdict}\nblocking:{blocking}\nminor: []\n---\n\nReview.\n")
            return
        real(role, values, cwd, out)
    monkeypatch.setattr(fake, "run", reviewer)
    seen = []

    def work(ctx, wt, feedback):
        seen.append(feedback)
        (wt / "app.py").write_text(f"round {len(seen)}\n")
        return {"title": "t"}
    run = maintenance.start(ctx, "test", 4.0, "a test")
    entry = maintenance.change(run, "one", work, describe)
    assert entry["outcome"] == "opened" and len(reviews) == 1                  # one review, its points taken up once
    assert "the input is not checked" in seen[1] and "1 blocking point" in host.prs[0]["body"]


def test_a_change_to_a_file_other_work_is_on_waits(product):
    host = Host()
    ctx = make_ctx(product, host)
    run = maintenance.start(ctx, "test", 2.0, "a test")
    entry = maintenance.change(run, "one", writes("app.py"), describe, avoid=["app.py"])
    assert entry["outcome"] == "conflict" and "app.py" in entry["detail"] and host.pushed == []


def test_the_busy_files_are_those_of_open_pull_requests_and_running_tickets(product):
    host = Host()
    host.open = [{"number": 7}]
    host.files = {7: ["web/app.js"]}
    ctx = make_ctx(product, host)
    running = ctx.store.tickets_dir() / "3"
    running.mkdir(parents=True)
    (running / "status.json").write_text(json.dumps({"phase": "implement"}))
    (running / "plan.md").write_text("---\nschema: plan/1\nticket: 3\nsummary: s\ntasks:\n  - id: T1\n    title: t\n"
                                     "    goal: g\n    acceptance: [a]\n    files: [src/server.py]\n---\n")
    done = ctx.store.tickets_dir() / "4"
    done.mkdir(parents=True)
    (done / "status.json").write_text(json.dumps({"phase": "merged"}))
    assert maintenance.busy_files(ctx) == ["src/server.py", "web/app.js"]


def test_a_broken_station_or_a_spent_budget_is_recorded_not_raised(product):
    from factory import stations
    ctx = make_ctx(product)
    run = maintenance.start(ctx, "test", 2.0, "a test")

    def broken(ctx, wt, feedback):
        raise stations.StationError("security", "the agent gave up")

    def broke(ctx, wt, feedback):
        raise stations.BudgetExceeded()
    assert maintenance.change(run, "a", broken, describe)["outcome"] == "failed"
    assert maintenance.change(run, "b", broke, describe)["outcome"] == "budget"
    assert [c["outcome"] for c in run.record["changes"]] == ["failed", "budget"]


def test_the_runs_cost_counts_against_the_daily_budget(product):
    ctx = make_ctx(product)
    run = maintenance.start(ctx, "test", 2.0, "a test")
    run.ctx.emit("security", "agent", cost_usd=1.25)
    assert orchestrator.spent_today(ctx.store.tickets_dir()) == 1.25
    assert maintenance.runs(ctx.store, "test")[0]["run"] == run.id


def test_a_private_run_keeps_its_sessions_off_the_state_branch(product):
    ctx = make_ctx(product)
    run = maintenance.start(ctx, "test", 2.0, "a test", private=True)
    maintenance.change(run, "one", writes("app.py"), describe)
    maintenance.finish(run, "opened")
    assert sorted(p.name for p in run.state_dir.iterdir()) == ["events.jsonl", "run.json", "status.json"]
    assert (run.ctx.run_dir / "sessions").is_dir() and not str(run.ctx.run_dir).startswith(str(ctx.store.tickets_dir().parent))


def test_old_runs_are_pruned(product, monkeypatch):
    monkeypatch.setattr(maintenance, "KEEP_RUNS", 2)
    ctx = make_ctx(product)
    for _ in range(3):
        maintenance.finish(maintenance.start(ctx, "test", 1.0, "a test"), "nothing")
    assert len(maintenance.runs(ctx.store, "test")) == 2


def test_the_sweep_dispatches_a_run_and_runs_it_itself_when_factory_yml_cannot(product):
    host = Host()
    ctx = make_ctx(product, host)
    assert maintenance.dispatch(ctx, "security:full") == "dispatched" and host.dispatched == [{"maintenance": "security:full"}]
    host.dispatch_error = "Unexpected inputs provided: maintenance"
    seen = []
    assert maintenance.dispatch(ctx, "security:full", seen.append) == "inline" and seen == ["security:full"]
    assert maintenance.dispatch(ctx, "security:full").startswith("not started")


def test_the_pr_agent_takes_a_maintenance_pull_request_and_respects_the_hold_label(tmp_path):
    from test_pragent import Host as PrHost, pr, reviewed, sweep_ctx
    held = pr(7, ref=f"factory/maint-security-{TODAY}", labels=[{"name": "do-not-merge"}])
    free = pr(8, sha="b" * 40, ref=f"factory/maint-security-{TODAY}-2")
    prefix = load_config()["delivery"]["branch_prefix"]
    assert pragent.factory_ticket(held, prefix) is None and pragent.author_kind(held, "me", prefix) == "factory"
    host = PrHost([held, free])
    ctx = sweep_ctx(tmp_path, host)
    for p in (held, free):
        pragent.store_record(pragent.pr_dir(ctx.store, p["number"]), reviewed(p))
    done = pragent.sweep(ctx, [])
    assert done["merged"] == [8] and 7 in done["held"]
    assert "do-not-merge" in pragent.load(tmp_path / "state" / "prs" / "7").get("held", "")


def test_inside_knows_folders_files_and_patterns():
    allowed = ["docs/", "README.md", "*.rst"]
    assert maintenance.inside("docs/a/b.md", allowed) and maintenance.inside("README.md", allowed)
    assert maintenance.inside("guide.rst", allowed) and not maintenance.inside("src/README.md", ["README.md"])
    assert not maintenance.inside("docsx/a.md", allowed)
