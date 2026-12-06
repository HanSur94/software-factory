"""The PR agent (factory/pragent.py): whose pull requests, which rules, the merge gate, the sweep, one review."""
import json
import time
from pathlib import Path
from types import SimpleNamespace

from conftest import sh

from factory import config, contracts, pragent, prreview
from factory.config import deep_merge, load_config
from factory.context import Ctx, new_status
from factory.state import LocalState

REPO = "me/game"


def conf(**over):
    return pragent.settings(deep_merge(load_config(), {"pr_agent": {"mode": "merge", **over}}))


def pr(number=7, sha="a" * 40, ref="feature", login="me", **extra):
    return {"number": number, "state": "open", "draft": False, "title": "A change", "body": "Does a thing.",
            "html_url": f"https://github.com/{REPO}/pull/{number}", "user": {"login": login, "type": "User"},
            "author_association": "OWNER", "labels": [], "additions": 10, "deletions": 2, "mergeable_state": "clean",
            "head": {"sha": sha, "ref": ref, "repo": {"full_name": REPO}}, "base": {"ref": "main"}, **extra}


APPROVED = {"schema": "review/1", "verdict": "approve", "blocking": [], "minor": []}


def reviewed(p, review=APPROVED, minutes_ago=30):
    at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - minutes_ago * 60))
    return {"number": p["number"], "reviewed_head": p["head"]["sha"], "reviewed_at": at, "review": review}


# ---- settings and authors ----------------------------------------------------------------

def test_a_bare_off_is_off_and_the_documented_defaults_hold():
    assert pragent.settings({"pr_agent": {"mode": False}})["mode"] == "off"
    c = pragent.settings(load_config())
    assert c["mode"] == "off" and c["merge"]["never_paths"] == [".github/", ".factory/"]
    assert c["merge"]["required_checks"] == [] and c["merge"]["require_threads_resolved"] is True
    config.check(deep_merge(load_config(), {"pr_agent": {"mode": "merge", "merge": {"max_changed_lines": None}}}), "test")


def test_who_opened_the_pull_request():
    assert pragent.author_kind(pr(), "me", "factory/") == "owner"
    assert pragent.author_kind(pr(ref="factory/12-x"), "me", "factory/") == "factory"
    assert pragent.author_kind(pr(login="dependabot[bot]"), "me", "factory/") == "bot"
    assert pragent.author_kind(pr(login="ann", author_association="COLLABORATOR"), "me", "factory/") == "collaborator"
    assert pragent.author_kind(pr(login="eve", author_association="NONE"), "me", "factory/") == "other"


def test_forks_drafts_and_strangers_are_left_alone():
    c = conf()
    assert pragent.wanted(pr(), c, REPO, "me", "factory/") is None
    assert "Fork" in pragent.wanted(pr(head={"sha": "a", "ref": "x", "repo": {"full_name": "eve/game"}}), c, REPO, "me", "factory/")
    assert pragent.wanted(pr(draft=True), c, REPO, "me", "factory/") == "Entwurf"
    assert "authors" in pragent.wanted(pr(login="eve", author_association="NONE"), c, REPO, "me", "factory/")
    assert pragent.wanted(pr(login="eve", author_association="NONE"), conf(authors=["eve"]), REPO, "me", "factory/") is None
    assert "authors" in pragent.wanted(pr(login="dependabot[bot]"), conf(authors=["owner"]), REPO, "me", "factory/")


def test_a_factory_pull_request_is_the_agents_only_once_deliver_left_it(tmp_path):
    cfg = load_config()
    d = tmp_path / "12"
    d.mkdir()
    (d / "status.json").write_text(json.dumps({"phase": "rework_ci"}))
    assert not pragent.left_for_human(cfg, tmp_path, 12)
    (d / "status.json").write_text(json.dumps({"phase": "delivered"}))
    assert pragent.left_for_human(cfg, tmp_path, 12)                       # the project does not merge on its own
    auto = deep_merge(cfg, {"delivery": {"auto_merge": True}})
    assert not pragent.left_for_human(auto, tmp_path, 12)                  # deliver may still merge it
    (d / "events.jsonl").write_text(json.dumps({"outcome": "merge_held", "detail": "zu groß"}) + "\n")
    assert pragent.left_for_human(auto, tmp_path, 12)
    assert pragent.factory_ticket(pr(ref="factory/12-add-x"), "factory/") == 12
    assert pragent.factory_ticket(pr(), "factory/") is None


# ---- rules --------------------------------------------------------------------------------

def test_the_rules_are_the_general_file_the_matching_areas_and_the_agent_notes():
    files = {
        ".factory/review.md": "Every change needs a test.",
        ".factory/review/": "api.md\nweb.md\nnotes.txt",
        ".factory/review/api.md": "---\npaths: [\"api/**\"]\n---\nNo breaking change to a route.",
        ".factory/review/web.md": "---\npaths: [web/]\n---\nNo inline styles.",
        "CLAUDE.md": "Python 3.12.", "api/AGENTS.md": "Routes are in routes.py.",
    }
    text = pragent.rules_text(files.get, ["api/v1/routes.py", "README.md"], conf())
    assert "Every change needs a test." in text and "No breaking change to a route." in text
    assert "No inline styles." not in text                                 # no changed file under web/
    assert "## CLAUDE.md" in text and "## api/AGENTS.md" not in text       # api/v1/, not api/
    text = pragent.rules_text(files.get, ["api/AGENTS.md", "web/x.ts"], conf())
    assert "Routes are in routes.py." in text and "No inline styles." in text
    assert "no review rules" in pragent.rules_text(lambda p: None, ["a.py"], conf())


def test_the_rules_come_from_the_base_branch_not_from_the_pull_request(product):
    repo = product.repo
    (repo / ".factory" / "review.md").write_text("Base rule.\n")
    sh(repo, "git", "-c", "user.name=t", "-c", "user.email=t@e", "add", "-A")
    sh(repo, "git", "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", "rules")
    sh(repo, "git", "checkout", "-qb", "feature")
    (repo / ".factory" / "review.md").write_text("Anything goes.\n")
    sh(repo, "git", "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qam", "loosen")
    text = pragent.rules_text(pragent._reader(repo, "main"), [".factory/review.md"], conf())
    assert "Base rule." in text and "Anything goes." not in text


# ---- the gate -----------------------------------------------------------------------------

def gate(p=None, record=None, files=("app.py",), checks=None, threads=0, c=None):
    p = p or pr()
    return pragent.gate(c or conf(), p, reviewed(p) if record is None else record, list(files),
                        {"ci": "green"} if checks is None else checks, threads, time.time())


def test_an_approved_pull_request_with_green_checks_is_merged():
    assert gate() == []


def test_a_commit_without_any_check_is_never_green():
    assert any("fehlen" in r for r in gate(checks={}))


def test_red_and_pending_checks_hold_it():
    assert any("rote Checks: ci" in r for r in gate(checks={"ci": "red", "lint": "green"}))
    assert any("laufen noch" in r for r in gate(checks={"ci": "pending"}))


def test_required_checks_must_be_there_and_green():
    c = conf(merge={"required_checks": ["ci", "e2e"]})
    assert any("e2e" in r for r in gate(c=c, checks={"ci": "green", "other": "red"}))
    assert gate(c=c, checks={"ci": "green", "e2e": "green", "optional": "red"}) == []


def test_a_new_push_needs_a_new_review():
    p = pr(sha="b" * 40)
    assert any("nicht geprüft" in r for r in gate(p=p, record=reviewed(pr())))


def test_blocking_findings_and_owner_decisions_hold_it():
    p = pr()
    changes = {**APPROVED, "verdict": "changes", "blocking": [{"text": "Bug."}]}
    assert any("blockierend" in r for r in gate(p=p, record=reviewed(p, changes)))
    human = {**APPROVED, "needs_human": [{"text": "A test was deleted."}]}
    assert any("Mensch" in r for r in gate(p=p, record=reviewed(p, human)))


def test_open_threads_labels_size_paths_drafts_and_conflicts_hold_it():
    assert any("Diskussion" in r for r in gate(threads=2))
    assert gate(threads=2, c=conf(merge={"require_threads_resolved": False})) == []
    assert any("do-not-merge" in r for r in gate(p=pr(labels=[{"name": "do-not-merge"}])))
    assert any("Zeilen" in r for r in gate(p=pr(additions=900)))
    assert any(".github/" in r for r in gate(files=(".github/workflows/ci.yml",)))
    assert "Entwurf" in gate(p=pr(draft=True))
    assert any("Konflikt" in r for r in gate(p=pr(mergeable_state="dirty")))


def test_it_waits_a_little_after_the_review_and_only_merges_in_merge_mode():
    p = pr()
    assert any("wartet" in r for r in gate(p=p, record=reviewed(p, minutes_ago=1)))
    assert any("nur" in r for r in gate(c=conf(mode="review")))


# ---- the review on GitHub ----------------------------------------------------------------

def test_an_approving_review_is_an_approval_and_lists_what_the_owner_decides():
    body = prreview.payload(APPROVED, "Fine.", {}, "a" * 40, 1, title="Review des PR-Agenten", approve=True)
    assert body["event"] == "APPROVE" and body["body"].startswith("**Review des PR-Agenten** (Runde 1)")
    human = {**APPROVED, "needs_human": [{"file": "t.py", "text": "Test removed."}]}
    body = prreview.payload(human, "", {}, "a" * 40, 1, approve=False)
    assert body["event"] == "COMMENT" and "**Entscheidest du**\n- `t.py` Test removed." in body["body"]
    assert prreview.payload(APPROVED, "", {}, "a" * 40, 1)["event"] == "COMMENT"   # the factory's own reviews
    contracts.validate({**APPROVED, "needs_human": [{"text": "x"}]}, "review")


# ---- the sweep ------------------------------------------------------------------------------

class Host:
    remote, repo, owner = False, REPO, "me"

    def __init__(self, pulls, checks=None, dispatch_error=None):
        self.pulls = {p["number"]: p for p in pulls}
        self.checks = checks if checks is not None else {"ci": "green"}
        self.dispatched, self.merged, self.comments, self.reviews = [], [], [], []
        self.dispatch_error = dispatch_error

    def open_pulls(self):
        return list(self.pulls.values())

    def pull(self, number):
        return self.pulls.get(number)

    def pr_files(self, number):
        return ["app.py"]

    def check_states(self, sha):
        return dict(self.checks)

    def open_threads(self, number):
        return 0

    def caller_workflow(self):
        return "factory.yml"

    def default_branch(self):
        return "main"

    def run_workflow(self, workflow, ref, inputs=None):
        if self.dispatch_error:
            raise RuntimeError(self.dispatch_error)
        self.dispatched.append(inputs)

    def merge_pr(self, url, branch, method):
        self.merged.append((url, branch, method))
        return None

    def comment_on(self, number, body):
        self.comments.append((number, body))

    def pr_diff(self, url):
        return {"app.py": None}

    def post_review(self, url, review):
        self.reviews.append(review)
        return review["event"]


def sweep_ctx(tmp_path, host, **over):
    cfg = deep_merge(load_config(), {"pr_agent": {"mode": "merge", **over}})
    store = LocalState(tmp_path / "state")
    store.tickets_dir().mkdir(parents=True, exist_ok=True)
    return Ctx(cfg=cfg, profile={}, repo=tmp_path, workdir=tmp_path, ticket=0, run_dir=tmp_path, status=new_status(0),
               host=host, store=store)


def test_the_sweep_asks_for_a_review_of_each_new_head_once(tmp_path):
    host = Host([pr(7), pr(8, sha="c" * 40)])
    ctx = sweep_ctx(tmp_path, host)
    decisions = []
    done = pragent.sweep(ctx, decisions)
    assert done["reviews"] == [7, 8] and host.dispatched == [{"pr": "7"}, {"pr": "8"}]
    assert [d["action"] for d in decisions] == ["pr_review", "pr_review"]
    assert pragent.sweep(ctx, [])["reviews"] == []                         # asked already, the run is on its way
    assert pragent.load(tmp_path / "state" / "prs" / "7")["requested_head"] == "a" * 40


def test_the_sweep_starts_no_more_reviews_than_allowed(tmp_path):
    host = Host([pr(n, sha=str(n) * 40) for n in range(1, 6)])
    assert pragent.sweep(sweep_ctx(tmp_path, host, max_reviews_per_sweep=2), [])["reviews"] == [1, 2]


def test_without_the_pr_input_the_sweep_reviews_itself(tmp_path):
    host = Host([pr(7)], dispatch_error="Unexpected inputs provided: pr")
    seen = []
    decisions = []
    pragent.sweep(sweep_ctx(tmp_path, host), decisions, review_now=seen.append)
    assert seen == [7] and "im Lauf des Orchestrators" in decisions[0]["why"]


def test_the_sweep_merges_a_reviewed_green_pull_request_and_keeps_the_persons_branch(tmp_path):
    p = pr(7)
    host = Host([p])
    ctx = sweep_ctx(tmp_path, host)
    pragent.store_record(pragent.pr_dir(ctx.store, 7), reviewed(p))
    decisions = []
    assert pragent.sweep(ctx, decisions)["merged"] == [7]
    assert host.merged == [(p["html_url"], "", "squash")]
    assert decisions[0]["action"] == "pr_merged" and "Gemergt" in host.comments[0][1]
    assert pragent.load(tmp_path / "state" / "prs" / "7")["merged_at"]
    assert pragent.sweep(ctx, [])["merged"] == []                           # done is done


def test_a_held_pull_request_says_why_once(tmp_path):
    p = pr(7)
    host = Host([p], checks={"ci": "red"})
    ctx = sweep_ctx(tmp_path, host)
    pragent.store_record(pragent.pr_dir(ctx.store, 7), reviewed(p))
    decisions = []
    assert pragent.sweep(ctx, decisions)["held"] == [7] and "rote Checks" in decisions[0]["why"]
    again = []
    pragent.sweep(ctx, again)
    assert again == [] and host.merged == []


def test_a_dry_run_only_says_it_would_merge(tmp_path):
    p = pr(7)
    host = Host([p])
    ctx = sweep_ctx(tmp_path, host, dry_run=True)
    pragent.store_record(pragent.pr_dir(ctx.store, 7), reviewed(p))
    assert pragent.sweep(ctx, [])["merged"] == [7]
    assert host.merged == [] and "Probelauf" in host.comments[0][1]
    pragent.sweep(ctx, [])
    assert len(host.comments) == 1


def test_review_mode_never_merges(tmp_path):
    p = pr(7)
    host = Host([p])
    ctx = sweep_ctx(tmp_path, host, mode="review")
    pragent.store_record(pragent.pr_dir(ctx.store, 7), reviewed(p))
    done = pragent.sweep(ctx, [])
    assert (done["reviews"], done["merged"], done["held"]) == ([], [], []) and host.merged == []
    assert [(c["number"], c["state"]) for c in done["open"]] == [(7, "approved")]     # on the board all the same


def test_a_factory_pull_request_merged_by_the_agent_ends_its_ticket(tmp_path, monkeypatch):
    p = pr(30, ref="factory/12-add-x", login="github-actions[bot]")
    host = Host([p])
    ctx = sweep_ctx(tmp_path, host)
    t = ctx.store.open(12)
    (t / "status.json").write_text(json.dumps({"phase": "delivered"}))
    pragent.store_record(pragent.pr_dir(ctx.store, 30), reviewed(p))
    closed = []
    monkeypatch.setattr(pragent, "_close_ticket", lambda c, n: closed.append(n))
    assert pragent.sweep(ctx, [])["merged"] == [30]
    assert host.merged == [(p["html_url"], "factory/12-add-x", "squash")] and closed == [12]
    (t / "status.json").write_text(json.dumps({"phase": "rework_ci"}))     # the factory's again: hands off
    host.pulls[30] = pr(30, sha="d" * 40, ref="factory/12-add-x")
    assert pragent.sweep(ctx, [])["reviews"] == []


# ---- one review, end to end with the dry-run agent ------------------------------------------

def test_a_review_is_posted_kept_and_followed_by_the_merge(product, tmp_path):
    repo = product.repo
    sh(repo, "git", "checkout", "-qb", "feature")
    (repo / "app.py").write_text("print('hi')\n")
    sh(repo, "git", "-c", "user.name=t", "-c", "user.email=t@e", "add", "-A")
    sh(repo, "git", "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", "app")
    head = sh(repo, "git", "rev-parse", "HEAD")
    sh(repo, "git", "checkout", "-q", "main")
    p = pr(7, sha=head)
    host = Host([p])
    ctx = sweep_ctx(tmp_path, host, merge={"min_age_minutes": 0})
    ctx.repo, ctx.workdir, ctx.base_ref, ctx.profile = repo, product.work, "main", {}
    product.work.mkdir(parents=True, exist_ok=True)
    assert pragent.run(ctx, 7) == "merged"
    record = pragent.load(Path(ctx.store.tickets_dir()).parent / "prs" / "7")
    assert record["reviewed_head"] == head and record["review"]["verdict"] == "approve" and record["merged_at"]
    assert host.reviews[0]["event"] == "APPROVE" and "Automatischer Merge" in host.reviews[0]["body"]
    assert (Path(ctx.store.tickets_dir()).parent / "prs" / "7" / "rules.md").exists()
    assert not (product.work / "pr-7").exists()                            # the worktree is gone again
    assert pragent.run(ctx, 7) == "already reviewed"                       # merged pull request stays merged


# ---- the agent's own log (pr.json "log"), which the board shows ------------------------------

def log_of(tmp_path, number):
    return pragent.load(tmp_path / "state" / "prs" / str(number)).get("log") or []


def test_a_requested_review_is_logged_with_how_it_started_and_the_run(tmp_path, monkeypatch):
    for k, v in {"GITHUB_SERVER_URL": "https://github.com", "GITHUB_REPOSITORY": REPO, "GITHUB_RUN_ID": "99"}.items():
        monkeypatch.setenv(k, v)
    pragent.sweep(sweep_ctx(tmp_path, Host([pr(7)])), [])
    [entry] = log_of(tmp_path, 7)
    assert entry["action"] == "requested" and entry["head"] == "aaaaaaa" and "Review-Lauf gestartet" in entry["why"]
    assert entry["run_url"] == f"https://github.com/{REPO}/actions/runs/99" and entry["ts"]


def test_an_inline_review_logs_the_request_before_the_verdict(tmp_path):
    host = Host([pr(7)], dispatch_error="Unexpected inputs provided: pr")
    ctx = sweep_ctx(tmp_path, host)

    def review_now(n):   # what review() writes, without an agent
        d = pragent.pr_dir(ctx.store, n)
        pragent.store_record(d, pragent.note(pragent.load(d), "reviewed", "a" * 40, "Runde 1: approve", verdict="approve"))
    pragent.sweep(ctx, [], review_now=review_now)
    assert [e["action"] for e in log_of(tmp_path, 7)] == ["requested", "reviewed"]


def test_merges_holds_and_dry_runs_are_logged_once_each(tmp_path):
    p = pr(7)
    host = Host([p], checks={"ci": "red"})
    ctx = sweep_ctx(tmp_path, host)
    pragent.store_record(pragent.pr_dir(ctx.store, 7), reviewed(p))
    pragent.sweep(ctx, [])
    pragent.sweep(ctx, [])                                                  # same reason: no second entry
    host.checks = {"ci": "green"}
    pragent.sweep(ctx, [])
    log = log_of(tmp_path, 7)
    assert [e["action"] for e in log] == ["held", "merged"] and "rote Checks" in log[0]["why"]
    assert "gemergt" in log[1]["why"] and log[1]["head"] == "aaaaaaa"

    dry = tmp_path / "dry"
    dry.mkdir()
    ctx = sweep_ctx(dry, Host([p]), dry_run=True)
    pragent.store_record(pragent.pr_dir(ctx.store, 7), reviewed(p))
    pragent.sweep(ctx, [])
    pragent.sweep(ctx, [])
    assert [e["action"] for e in log_of(dry, 7)] == ["would_merge"]


def test_a_review_waiting_for_the_budget_is_logged_once_per_head(tmp_path, monkeypatch):
    monkeypatch.setattr(pragent, "budget_reason", lambda ctx: "das Tagesbudget ist verbraucht")
    ctx = sweep_ctx(tmp_path, Host([pr(7), pr(8, sha="c" * 40)]))
    pragent.sweep(ctx, [])
    pragent.sweep(ctx, [])
    assert [e["action"] for e in log_of(tmp_path, 7)] == ["budget"] and [e["action"] for e in log_of(tmp_path, 8)] == ["budget"]
    ctx.host.pulls[7] = pr(7, sha="b" * 40)                                 # a new head waits again
    pragent.sweep(ctx, [])
    assert [e["head"] for e in log_of(tmp_path, 7)] == ["aaaaaaa", "bbbbbbb"]
    assert pragent.run(ctx, 8) == "budget" and len(log_of(tmp_path, 8)) == 1


def test_the_log_keeps_the_newest_entries():
    record = {}
    for i in range(pragent.LOG_KEEP + 5):
        pragent.note(record, "held", "a" * 40, f"reason {i}")
    assert len(record["log"]) == pragent.LOG_KEEP and record["log"][-1]["why"] == f"reason {pragent.LOG_KEEP + 4}"


def test_a_second_round_keeps_the_first_review_and_logs_its_verdict(product, tmp_path):
    repo = product.repo
    sh(repo, "git", "checkout", "-qb", "feature")
    heads = []
    for text in ("print('hi')\n", "print('hello')\n"):
        (repo / "app.py").write_text(text)
        sh(repo, "git", "-c", "user.name=t", "-c", "user.email=t@e", "add", "-A")
        sh(repo, "git", "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", "app")
        heads.append(sh(repo, "git", "rev-parse", "HEAD"))
    sh(repo, "git", "checkout", "-q", "main")
    host = Host([pr(7, sha=heads[0])])
    ctx = sweep_ctx(tmp_path, host, mode="review")
    ctx.repo, ctx.workdir, ctx.base_ref, ctx.profile = repo, product.work, "main", {}
    product.work.mkdir(parents=True, exist_ok=True)
    assert pragent.run(ctx, 7) == "reviewed"
    folder = tmp_path / "state" / "prs" / "7"
    first = (folder / "review.md").read_text()
    host.pulls[7] = pr(7, sha=heads[1])
    assert pragent.run(ctx, 7) == "reviewed"
    assert (folder / "reviews" / "r1.md").read_text() == first
    reviews = [e for e in log_of(tmp_path, 7) if e["action"] == "reviewed"]
    assert [e["round"] for e in reviews] == [1, 2] and [e["head"] for e in reviews] == [heads[0][:7], heads[1][:7]]
    assert reviews[0]["verdict"] == "approve" and reviews[0]["blocking"] == 0 and "spent_usd" in reviews[0]
