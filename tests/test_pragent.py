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


def test_held_checks_on_the_head_are_released_but_never_for_a_fork():
    class Held:
        def __init__(self):
            self.asked = []

        def waiting_workflows(self, sha):
            return ["ci"]

        def approve_waiting_runs(self, branch, sha, wait_s=45, settle_s=20):
            self.asked.append((branch, sha, wait_s))
            return ["ci"]

    def a_pull(head_repo):
        return {"head": {"ref": "fix/x", "sha": "a" * 40, "repo": {"full_name": head_repo}}, "base": {"repo": {"full_name": "me/app"}}}

    host = Held()
    pragent._release_held_checks(host, a_pull("me/app"), "a" * 40, 7)
    assert host.asked == [("fix/x", "a" * 40, 0)]
    pragent._release_held_checks(host, a_pull("stranger/app"), "a" * 40, 8)
    assert len(host.asked) == 1                              # a fork's runs wait for the owner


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


# ---- fix rounds (pr_agent.fix): a held pull request's blockers go back until it is merged ----------------

CHANGES = {**APPROVED, "verdict": "changes", "blocking": [{"file": "app.py", "line": 1, "text": "Prints the wrong word."}]}


def kinds(**kw):
    p = kw.pop("p", None) or pr()
    record = kw.pop("record", None)
    c = kw.pop("c", None) or conf()
    found = pragent.blockers(c, p, reviewed(p) if record is None else record, list(kw.pop("files", ("app.py",))),
                             kw.pop("checks", {"ci": "green"}), kw.pop("threads", 0), time.time())
    return [b["kind"] for b in found]


def test_every_reason_of_the_gate_has_a_kind():
    p = pr()
    assert kinds() == []
    assert kinds(p=p, record=reviewed(p, CHANGES)) == ["review_blocking"]
    assert kinds(checks={"ci": "red"}) == ["checks_red"] and kinds(threads=1) == ["threads_open"]
    assert kinds(p=pr(mergeable_state="dirty")) == ["conflict"]
    assert kinds(checks={"ci": "pending"}) == ["checks_pending"] and kinds(checks={}) == ["checks_pending"]
    assert kinds(p=p, record=reviewed(p, minutes_ago=1)) == ["min_age"] and kinds(p=pr(sha="b" * 40), record=reviewed(p)) == ["unreviewed"]
    human = {**APPROVED, "needs_human": [{"text": "A test was deleted."}]}
    assert kinds(p=p, record=reviewed(p, human)) == ["needs_human"]
    assert kinds(files=(".github/x.yml",)) == ["never_paths"] and kinds(p=pr(additions=900)) == ["too_large"]
    assert kinds(p=pr(labels=[{"name": "do-not-merge"}])) == ["hold_label"] and kinds(p=pr(draft=True)) == ["draft"]
    assert kinds(c=conf(mode="review")) == ["mode"] and kinds(p=pr(state="closed")) == ["closed"]
    red = pragent.blockers(conf(), p, reviewed(p), ["app.py"], {"ci": "red", "lint": "red", "x": "green"}, 0, time.time())
    assert red[0]["checks"] == ["ci", "lint"]
    assert set(pragent.FIXABLE) & set(pragent.WAITING) == set()


def plan(c, p=None, record=None, found=("checks_red",)):
    p = p or pr()
    return pragent.fix_plan(c, p, reviewed(p) if record is None else record, [{"kind": k, "text": k} for k in found], "me", "factory/")[0]


def test_a_fix_round_is_off_by_default_and_follows_whose_pull_request_it_is():
    assert pragent.settings(load_config())["fix"] == "off" and pragent.settings({"pr_agent": {"fix": False}})["fix"] == "off"
    assert plan(conf()) == "no"
    assert plan(conf(fix="all")) == "fix" and plan(conf(fix="factory")) == "no"          # the owner's
    factory = pr(ref="factory/12-x", login="github-actions[bot]")
    assert plan(conf(fix="factory"), factory) == "fix" and plan(conf(fix="all"), factory) == "fix"
    assert plan(conf(fix="all"), pr(login="ann", author_association="COLLABORATOR")) == "fix"
    assert plan(conf(fix="all"), pr(login="dependabot[bot]")) == "no"                    # never a bot's
    assert plan(conf(fix="all", authors=["eve"]), pr(login="eve", author_association="NONE")) == "no"
    assert plan(conf(fix="all", mode="review")) == "no"
    config.check(deep_merge(load_config(), {"pr_agent": {"fix": "all", "max_fix_rounds": 0, "fix_budget_usd": 1.5}}), "test")


def test_a_round_starts_only_when_nothing_holds_the_pull_request_that_a_person_must_lift():
    c = conf(fix="all")
    for kind in pragent.FIXABLE:
        assert plan(c, found=(kind,)) == "fix"
    assert plan(c, found=("checks_red", "checks_pending", "min_age")) == "fix"             # waiting is no blocker
    assert plan(c, found=("checks_pending",)) == "no" and plan(c, found=()) == "no"        # nothing to repair
    for kind in ("needs_human", "never_paths", "too_large", "hold_label", "draft", "mode", "closed"):
        assert plan(c, found=("checks_red", kind)) == "no"                                # the round would not merge it
    assert plan(c, found=("checks_red", "unreviewed")) == "no"                             # the review comes first


def test_a_head_is_sent_once_and_the_rounds_have_a_limit():
    c, p = conf(fix="all"), pr()
    assert plan(c, p, {**reviewed(p), "fix_head": p["head"]["sha"], "fix_rounds": 1}) == "no"
    assert plan(c, p, {**reviewed(p), "fix_head": "b" * 40, "fix_rounds": 2}) == "fix"
    assert plan(c, p, {**reviewed(p), "fix_head": "b" * 40, "fix_rounds": 3}) == "gave_up"
    assert plan(conf(fix="all", max_fix_rounds=0), p, {**reviewed(p), "fix_head": "b" * 40, "fix_rounds": 9}) == "fix"


def test_the_findings_name_each_blocker_for_the_fixer():
    p = pr()
    take = [{"kind": "review_blocking", "text": ""}, {"kind": "checks_red", "text": "", "checks": ["ci"]},
            {"kind": "threads_open", "text": ""}, {"kind": "conflict", "text": ""}]
    text = pragent.findings_text(p, reviewed(p, CHANGES), take, {"CI": "E   assert 1 == 2"},
                                 [{"file": "app.py", "line": 3, "text": "Why not a constant?"}])
    assert "`app.py`:1 Prints the wrong word." in text and "- `ci`" in text and "E   assert 1 == 2" in text
    assert "`app.py`:3 Why not a constant?" in text and "`main`" in text


def test_the_sweep_starts_a_fix_run_once_per_head_and_logs_it(tmp_path):
    p = pr(7)
    host = Host([p], checks={"ci": "red"})
    ctx = sweep_ctx(tmp_path, host, fix="all")
    pragent.store_record(pragent.pr_dir(ctx.store, 7), reviewed(p))
    decisions = []
    done = pragent.sweep(ctx, decisions)
    assert done["fixes"] == [7] and host.dispatched == [{"pr": "7"}]
    assert [d["action"] for d in decisions] == ["pr_held", "pr_fix"] and "Runde 1 von 3" in decisions[1]["why"]
    assert [e["action"] for e in log_of(tmp_path, 7)] == ["held", "fix_requested"]
    assert "wird repariert" in done["open"][0]["note"]
    again = pragent.sweep(ctx, [])                                          # the run is on its way
    assert again["fixes"] == [] and host.dispatched == [{"pr": "7"}] and "wird repariert" in again["open"][0]["note"]


def test_no_fix_run_without_the_setting_in_a_dry_run_or_past_the_sweeps_allowance(tmp_path):
    p = pr(7)
    for name, over, action in (("off", {}, None), ("dry", {"fix": "all", "dry_run": True}, "would_fix"),
                               ("full", {"fix": "all", "max_reviews_per_sweep": 0}, None)):
        host = Host([p], checks={"ci": "red"})
        (tmp_path / name).mkdir()
        ctx = sweep_ctx(tmp_path / name, host, **over)
        pragent.store_record(pragent.pr_dir(ctx.store, 7), reviewed(p))
        pragent.sweep(ctx, [])
        pragent.sweep(ctx, [])
        assert host.dispatched == [] and host.merged == []
        assert [e["action"] for e in log_of(tmp_path / name, 7)] == ["held"] + ([action] if action else [])


def test_a_fix_waits_for_the_daily_budget(tmp_path, monkeypatch):
    p = pr(7)
    host = Host([p], checks={"ci": "red"})
    ctx = sweep_ctx(tmp_path, host, fix="all")
    pragent.store_record(pragent.pr_dir(ctx.store, 7), reviewed(p))
    monkeypatch.setattr(pragent, "budget_reason", lambda ctx: "das Tagesbudget ist verbraucht")
    pragent.sweep(ctx, [])
    assert host.dispatched == [] and [e["action"] for e in log_of(tmp_path, 7)] == ["held", "budget"]


def test_after_the_last_round_the_agent_gives_up_once_and_says_so(tmp_path):
    p = pr(7)
    host = Host([p], checks={"ci": "red"})
    ctx = sweep_ctx(tmp_path, host, fix="all", max_fix_rounds=2)
    pragent.store_record(pragent.pr_dir(ctx.store, 7), {**reviewed(p), "fix_head": "b" * 40, "fix_rounds": 2})
    pragent.sweep(ctx, [])
    pragent.sweep(ctx, [])
    assert host.dispatched == [] and len(host.comments) == 1 and "max_fix_rounds" in host.comments[0][1]
    assert [e["action"] for e in log_of(tmp_path, 7)] == ["held", "fix_gave_up"]


def test_a_factory_pull_request_goes_back_to_its_ticket(tmp_path, monkeypatch):
    p = pr(30, ref="factory/12-add-x", login="github-actions[bot]")
    host = Host([p])
    ctx = sweep_ctx(tmp_path, host, fix="factory")
    (ctx.store.open(12) / "status.json").write_text(json.dumps({"phase": "delivered"}))
    pragent.store_record(pragent.pr_dir(ctx.store, 30), reviewed(p, CHANGES))
    sent = []
    monkeypatch.setattr(pragent, "_send_ticket_back", lambda c, n, text, r, limit: sent.append((n, text, r, limit)) or "rework")
    decisions = []
    assert pragent.sweep(ctx, decisions)["fixes"] == [30] and host.dispatched == []
    [(ticket, text, round_no, limit)] = sent
    assert (ticket, round_no, limit) == (12, 1, 3) and "Prints the wrong word." in text
    record = pragent.load(tmp_path / "state" / "prs" / "30")
    assert record["fix_rounds"] == 1 and record["fix_head"] == "a" * 40 and "Ticket #12" in record["log"][-1]["why"]
    assert pragent.sweep(ctx, [])["fixes"] == [] and len(sent) == 1         # the same head is not sent again


class FixHost(Host):
    """A host whose pull request lives in a real repository: a push moves its head, as on GitHub."""

    def __init__(self, repo, pulls, **kw):
        super().__init__(pulls, **kw)
        self.git, self.pushed, self.resolved, self.replies = repo, [], [], []
        self.threads = []

    def push(self, worktree, branch):
        head = sh(worktree, "git", "rev-parse", "HEAD")
        sh(self.git, "git", "branch", "-f", branch, head)
        self.pushed.append((branch, head))
        for p in self.pulls.values():
            if p["head"]["ref"] == branch:
                p["head"]["sha"], p["mergeable_state"] = head, "clean"
        self.checks = {"ci": "green"}                                       # the fix is green

    def pr_files(self, number):
        return ["app.py"]

    def open_threads(self, number):
        return len(self.threads)

    def thread_points(self, number):
        return list(self.threads)

    def resolve_thread(self, thread_id):
        self.resolved.append(thread_id)
        self.threads = [t for t in self.threads if t["id"] != thread_id]

    def reply_review_comment(self, url, comment, body):
        self.replies.append((comment, body))


def feature(product, text="print('hi')\n"):
    repo = product.repo
    sh(repo, "git", "checkout", "-qb", "feature")
    (repo / "app.py").write_text(text)
    sh(repo, "git", "-c", "user.name=t", "-c", "user.email=t@e", "add", "-A")
    sh(repo, "git", "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", "app")
    head = sh(repo, "git", "rev-parse", "HEAD")
    sh(repo, "git", "checkout", "-q", "main")
    return head


def fix_ctx(product, tmp_path, host, **over):
    ctx = sweep_ctx(tmp_path, host, fix="all", merge={"min_age_minutes": 0}, **over)
    ctx.repo, ctx.workdir, ctx.base_ref, ctx.profile = product.repo, product.work, "main", {}
    product.work.mkdir(parents=True, exist_ok=True)
    return ctx


def test_a_red_check_is_fixed_on_the_branch_reviewed_again_and_merged(product, tmp_path):
    head = feature(product)
    p = pr(7, sha=head)
    host = FixHost(product.repo, [p], checks={"ci": "red"})
    ctx = fix_ctx(product, tmp_path, host)
    pragent.store_record(pragent.pr_dir(ctx.store, 7), reviewed(p))
    assert pragent.run(ctx, 7) == "merged"
    [(branch, new)] = host.pushed
    assert branch == "feature" and new != head
    assert "FACTORY_FIX.md" in sh(product.repo, "git", "show", "--name-only", "--format=", new)
    record = pragent.load(tmp_path / "state" / "prs" / "7")
    assert record["fix_rounds"] == 1 and record["fix_head"] == head and record["reviewed_head"] == new and record["merged_head"] == new
    assert [e["action"] for e in record["log"]] == ["held", "fixed", "reviewed", "merged"]
    assert record["log"][1]["commit"] == new[:7] and "rote Checks" in record["log"][1]["why"]
    assert any("Reparatur (Runde 1 von 3)" in body for _, body in host.comments)
    assert not (product.work / "pr-7").exists()


# ---- a branch that moved under the fix round (#87) --------------------------------------------

class RemoteHost(FixHost):
    """The pull request's branch lives on a remote (a bare repository): pushes go there, and are refused while
    `refusals` says so."""
    remote = True

    def __init__(self, repo, pulls, origin, **kw):
        super().__init__(repo, pulls, **kw)
        self.origin, self.refusals = origin, 0

    def push(self, worktree, branch):
        from factory import gitops
        if self.refusals:
            self.refusals -= 1
            raise gitops.GitError("git push --quiet origin failed (1): rejected, the remote has commits you do not have")
        gitops.push_branch(worktree, branch)
        head = sh(worktree, "git", "rev-parse", "HEAD")
        self.pushed.append((branch, head))
        for p in self.pulls.values():
            if p["head"]["ref"] == branch:
                p["head"]["sha"], p["mergeable_state"] = head, "clean"
                sh(self.origin, "git", "update-ref", f"refs/pull/{p['number']}/head", head)
        self.checks = {"ci": "green"}


def on_a_remote(product, tmp_path, monkeypatch, head):
    """The product repository with a bare `origin` that has the pull request #7 at `head`."""
    from factory import hosts
    for name in ("FACTORY_GH_TOKEN", "FACTORY_PUSH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    origin = tmp_path / "origin.git"
    sh(tmp_path, "git", "clone", "-q", "--bare", str(product.repo), str(origin))
    sh(product.repo, "git", "remote", "add", "origin", str(origin))
    sh(origin, "git", "update-ref", "refs/pull/7/head", head)
    host = RemoteHost(product.repo, [pr(7, sha=head)], origin, checks={"ci": "red"})
    monkeypatch.setattr(hosts, "GitHubHost", lambda repo, number: host)   # make_ctx: the same host for the PR
    return host, origin


def move_the_branch(tmp_path, origin, name="base.md"):
    """Someone else pushes to the pull request's branch: what the factory's update with the base does."""
    other = tmp_path / ("other-" + name)
    sh(tmp_path, "git", "clone", "-q", str(origin), str(other))
    sh(other, "git", "checkout", "-q", "feature")
    (other / name).write_text("from the base\n")
    sh(other, "git", "-c", "user.name=t", "-c", "user.email=t@e", "add", "-A")
    sh(other, "git", "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", "merge main into feature")
    sh(other, "git", "push", "-q", "origin", "feature")
    return sh(other, "git", "rev-parse", "HEAD")


def test_a_fix_is_put_on_top_of_a_branch_that_moved_meanwhile(product, tmp_path, monkeypatch):
    from factory import fake
    head = feature(product)
    host, origin = on_a_remote(product, tmp_path, monkeypatch, head)
    real, moved = fake.run, []

    def run(role, values, cwd, out):
        real(role, values, cwd, out)
        if role == "pr_fixer" and not moved:
            moved.append(move_the_branch(tmp_path, origin))
    monkeypatch.setattr(fake, "run", run)
    ctx = fix_ctx(product, tmp_path, host)
    pragent.store_record(pragent.pr_dir(ctx.store, 7), reviewed(pr(7, sha=head)))
    assert pragent.run(ctx, 7) == "merged"
    [(branch, new)] = host.pushed
    assert sh(origin, "git", "rev-parse", "refs/heads/feature") == new
    assert sh(product.repo, "git", "merge-base", "--is-ancestor", moved[0], new) == ""   # nothing of the other push lost
    files = sh(origin, "git", "ls-tree", "-r", "--name-only", new).split()
    assert "base.md" in files and "FACTORY_FIX.md" in files
    record = pragent.load(tmp_path / "state" / "prs" / "7")
    assert record["fix_rounds"] == 1 and [e["action"] for e in record["log"]] == ["held", "fixed", "reviewed", "merged"]


def test_a_refused_push_is_tried_once_more(product, tmp_path, monkeypatch):
    head = feature(product)
    host, origin = on_a_remote(product, tmp_path, monkeypatch, head)
    host.refusals = 1
    ctx = fix_ctx(product, tmp_path, host)
    pragent.store_record(pragent.pr_dir(ctx.store, 7), reviewed(pr(7, sha=head)))
    assert pragent.run(ctx, 7) == "merged" and len(host.pushed) == 1


def test_a_push_refused_twice_gives_the_round_back_once_per_head(product, tmp_path, monkeypatch):
    head = feature(product)
    host, origin = on_a_remote(product, tmp_path, monkeypatch, head)
    host.refusals = 2
    ctx = fix_ctx(product, tmp_path, host)
    pragent.store_record(pragent.pr_dir(ctx.store, 7), reviewed(pr(7, sha=head)))
    assert pragent.run(ctx, 7) == "already reviewed" and host.pushed == []
    record = pragent.load(tmp_path / "state" / "prs" / "7")
    assert record["fix_rounds"] == 0 and record.get("fix_head") is None and record["push_rejected_head"] == head
    last = record["log"][-1]
    assert last["action"] == "fix_failed" and last["push_rejected"] and "zählt nicht als Runde" in last["why"]
    _, _, _, _, found = pragent.look(ctx, pragent.make_ctx(ctx, 7), 7)
    assert pragent.fix_plan(pragent.settings(ctx.cfg), host.pulls[7], record, found, "me", "factory/")[0] == "fix"
    host.refusals = 2                                                        # the same head again: now it counts
    assert pragent.run(ctx, 7) == "already reviewed"
    record = pragent.load(tmp_path / "state" / "prs" / "7")
    assert record["fix_rounds"] == 1 and record["fix_head"] == head and "zählt nicht" not in record["log"][-1]["why"]


def test_a_fix_that_conflicts_with_the_moved_branch_is_not_pushed(product, tmp_path, monkeypatch):
    from factory import fake
    head = feature(product)
    host, origin = on_a_remote(product, tmp_path, monkeypatch, head)
    real = fake.run

    def run(role, values, cwd, out):
        real(role, values, cwd, out)
        if role == "pr_fixer":
            move_the_branch(tmp_path, origin, "FACTORY_FIX.md")              # the same file, other lines
    monkeypatch.setattr(fake, "run", run)
    ctx = fix_ctx(product, tmp_path, host)
    pragent.store_record(pragent.pr_dir(ctx.store, 7), reviewed(pr(7, sha=head)))
    assert pragent.run(ctx, 7) == "already reviewed" and host.pushed == []
    record = pragent.load(tmp_path / "state" / "prs" / "7")
    assert record["fix_rounds"] == 0 and "ohne Konflikt" in record["log"][-1]["why"]


def test_a_conflict_is_resolved_by_merging_the_base_in(product, tmp_path):
    repo = product.repo
    (repo / "app.py").write_text("print('base')\n")
    sh(repo, "git", "-c", "user.name=t", "-c", "user.email=t@e", "add", "-A")
    sh(repo, "git", "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", "base app")
    sh(repo, "git", "checkout", "-qb", "feature", "HEAD~1")
    (repo / "app.py").write_text("print('feature')\n")
    sh(repo, "git", "-c", "user.name=t", "-c", "user.email=t@e", "add", "-A")
    sh(repo, "git", "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", "feature app")
    head = sh(repo, "git", "rev-parse", "HEAD")
    sh(repo, "git", "checkout", "-q", "main")
    p = pr(7, sha=head, mergeable_state="dirty")
    host = FixHost(repo, [p])
    ctx = fix_ctx(product, tmp_path, host)
    pragent.store_record(pragent.pr_dir(ctx.store, 7), reviewed(p))
    assert pragent.run(ctx, 7) == "merged"
    new = host.pushed[0][1]
    merged = sh(repo, "git", "show", f"{new}:app.py")
    assert "base" in merged and "feature" in merged and "<<<<<<<" not in merged
    assert sh(repo, "git", "merge-base", "--is-ancestor", "main", new) == ""
    assert "Konflikt gelöst in app.py" in pragent.load(tmp_path / "state" / "prs" / "7")["log"][1]["why"]


def test_open_discussions_are_taken_up_answered_and_closed(product, tmp_path):
    head = feature(product)
    p = pr(7, sha=head)
    host = FixHost(product.repo, [p])
    host.threads = [{"id": "T1", "file": "app.py", "line": 1, "text": "Say hello instead.", "comment": 55}]
    ctx = fix_ctx(product, tmp_path, host)
    pragent.store_record(pragent.pr_dir(ctx.store, 7), reviewed(p))
    assert pragent.run(ctx, 7) == "merged"
    assert host.resolved == ["T1"] and host.replies[0][0] == 55 and "Aufgenommen in" in host.replies[0][1]


def test_the_fixer_cannot_change_paths_that_only_a_person_merges(product, tmp_path, monkeypatch):
    from factory import fake
    head = feature(product)
    real = fake.run

    def meddling(role, values, cwd, out):
        real(role, values, cwd, out)
        if role == "pr_fixer":
            (Path(cwd) / ".github").mkdir(exist_ok=True)
            (Path(cwd) / ".github" / "ci.yml").write_text("on: push\n")
            (Path(cwd) / ".factory" / "profile.yaml").write_text("name: other\n")
    monkeypatch.setattr(fake, "run", meddling)
    p = pr(7, sha=head)
    host = FixHost(product.repo, [p], checks={"ci": "red"})
    ctx = fix_ctx(product, tmp_path, host)
    pragent.store_record(pragent.pr_dir(ctx.store, 7), reviewed(p))
    pragent.run(ctx, 7)
    changed = sh(product.repo, "git", "show", "--name-only", "--format=", host.pushed[0][1]).split()
    assert changed == ["FACTORY_FIX.md"]


def test_a_round_that_changes_nothing_counts_and_is_not_repeated(product, tmp_path, monkeypatch):
    from factory import fake
    head = feature(product)
    monkeypatch.setattr(fake, "run", lambda role, values, cwd, out: out.write_text("Nothing to do.\n"))
    p = pr(7, sha=head)
    host = FixHost(product.repo, [p], checks={"ci": "red"})
    ctx = fix_ctx(product, tmp_path, host)
    pragent.store_record(pragent.pr_dir(ctx.store, 7), reviewed(p))
    assert pragent.run(ctx, 7) == "already reviewed" and host.pushed == []
    record = pragent.load(tmp_path / "state" / "prs" / "7")
    assert record["fix_rounds"] == 1 and record["log"][-1]["action"] == "fix_failed" and "nichts geändert" in record["log"][-1]["why"]
    assert pragent.run(ctx, 7) == "already reviewed"
    assert [e["action"] for e in pragent.load(tmp_path / "state" / "prs" / "7")["log"]].count("fix_failed") == 1


def test_a_pull_request_a_person_must_decide_starts_no_fix_round(product, tmp_path):
    head = feature(product)
    p = pr(7, sha=head)
    host = FixHost(product.repo, [p], checks={"ci": "red"})
    ctx = fix_ctx(product, tmp_path, host)
    human = {**APPROVED, "needs_human": [{"text": "A test was deleted."}]}
    pragent.store_record(pragent.pr_dir(ctx.store, 7), reviewed(p, human))
    assert pragent.run(ctx, 7) == "already reviewed" and host.pushed == [] and host.merged == []
    assert [e["action"] for e in pragent.load(tmp_path / "state" / "prs" / "7")["log"]] == ["held"]


def test_the_ticket_takes_the_agents_findings_to_its_implementer_and_delivers_again(product, monkeypatch):
    from factory import cli, deliver, fake, hosts
    assert cli.main(product.args) == 0 and product.status()["phase"] == "delivered"
    dispatched, seen, real = [], [], fake.run
    monkeypatch.setattr(hosts.LocalHost, "dispatch", lambda self: dispatched.append(True))
    tctx = cli.make_ctx(SimpleNamespace(repo=str(product.repo), issue=1, issue_file=str(product.issue), budget=None), local=True)
    assert deliver.pr_agent_rework(tctx, "### The review found blocking points\n\n- `app.py`:1 Wrong word.", 2, 3) == "rework"
    st = product.status()
    assert st["phase"] == "rework_pr" and st["rework_rounds"] == 0 and st["budget_base"] == st["spent_usd"] and dispatched
    assert "Runde 2 von 3" in (product.run_dir / "comments.md").read_text()
    assert deliver.pr_agent_rework(tctx, "again", 3, 3) == "ignored"        # the ticket is at work

    def run(role, values, cwd, out):
        real(role, values, cwd, out)
        if role == "implementer":
            seen.append((values.get("source"), str(values.get("findings", "")), str(values.get("source_hint", ""))))
    monkeypatch.setattr(fake, "run", run)
    assert cli.main(product.args) == 0                 # the dispatched round: rework, checks, review, judge, deliver
    st = product.status()
    assert st["phase"] == "delivered" and st["pr_findings"] is None
    assert seen[0][0] == "pr_agent" and "Wrong word." in seen[0][1] and "keeps the pull request from being merged" in seen[0][2]


# ---- points a review leaves for the owner, decided by the factory (pr_agent.needs_human: assume) ----------

HUMAN = {**APPROVED, "needs_human": [{"file": "tests/test_app.py", "text": "The timeout test was deleted."}]}


def test_points_for_the_owner_hold_by_default_and_go_to_a_fix_round_with_assume():
    assert pragent.settings(load_config())["needs_human"] == "hold"
    assert plan(conf(fix="all"), found=("needs_human",)) == "no"
    assert plan(conf(fix="all", needs_human="assume"), found=("needs_human",)) == "fix"
    assert plan(conf(fix="all", needs_human="assume"), found=("needs_human", "checks_red")) == "fix"
    assert plan(conf(fix="all", needs_human="assume"), found=("needs_human", "never_paths")) == "no"
    assert plan(conf(needs_human="assume"), found=("needs_human",)) == "no"            # no fix rounds: nobody would decide
    assert not pragent.assumes(conf(needs_human="assume")) and pragent.assumes(conf(fix="factory", needs_human="assume"))
    config.check(deep_merge(load_config(), {"pr_agent": {"needs_human": "assume"}}), "test")


def test_a_head_whose_points_were_decided_passes_the_gate_and_a_new_head_does_not():
    p, c = pr(), conf(fix="all", needs_human="assume")
    assert kinds(p=p, record=reviewed(p, HUMAN), c=c) == ["needs_human"]
    assert kinds(p=p, record={**reviewed(p, HUMAN), "assumed_head": p["head"]["sha"]}, c=c) == []
    assert kinds(p=p, record={**reviewed(p, HUMAN), "assumed_head": "b" * 40}, c=c) == ["needs_human"]
    assert kinds(p=p, record={**reviewed(p, HUMAN), "assumed_head": p["head"]["sha"]}, c=conf()) == ["needs_human"]   # hold


def test_the_next_review_is_told_what_was_decided():
    text = pragent._earlier({"assumed": HUMAN["needs_human"], "review": CHANGES})
    assert "Decisions already taken" in text and "`tests/test_app.py` The timeout test was deleted." in text
    assert "Do not put these points under `needs_human` again" in text and "The previous review" in text
    assert pragent._earlier({"review": APPROVED}) == ""


def test_decided_points_are_written_into_the_pull_request_and_it_is_merged(product, tmp_path):
    head = feature(product)
    p = pr(7, sha=head)
    host = FixHost(product.repo, [p])
    ctx = fix_ctx(product, tmp_path, host, needs_human="assume")
    pragent.store_record(pragent.pr_dir(ctx.store, 7), reviewed(p, HUMAN))
    assert pragent.run(ctx, 7) == "merged"                                  # the fixer changed the code: a new head
    record = pragent.load(tmp_path / "state" / "prs" / "7")
    assert [e["action"] for e in record["log"]] == ["held", "assumed", "fixed", "reviewed", "merged"]
    assert record["assumed"] == HUMAN["needs_human"] and record["log"][1]["needs_human"] == 1
    said = next(body for _, body in host.comments if "Annahmen, bitte prüfen" in body)
    assert "`tests/test_app.py` The timeout test was deleted." in said and "Notizen des Fixers" in said


def test_points_that_need_no_change_are_decided_on_the_same_head(product, tmp_path, monkeypatch):
    from factory import fake
    head = feature(product)
    monkeypatch.setattr(fake, "run", lambda role, values, cwd, out: out.write_text("## Assumptions\n\nThe test was obsolete.\n"))
    p = pr(7, sha=head)
    host = FixHost(product.repo, [p])
    ctx = fix_ctx(product, tmp_path, host, needs_human="assume")
    pragent.store_record(pragent.pr_dir(ctx.store, 7), reviewed(p, HUMAN))
    assert pragent.run(ctx, 7) == "merged" and host.pushed == []
    record = pragent.load(tmp_path / "state" / "prs" / "7")
    assert record["assumed_head"] == head and record["merged_head"] == head
    assert [e["action"] for e in record["log"]] == ["held", "assumed", "merged"]
    assert any("The test was obsolete." in body and "Annahmen, bitte prüfen" in body for _, body in host.comments)


def test_a_factory_pull_request_held_only_by_such_points_gets_the_fixer_not_a_ticket_round(tmp_path, monkeypatch):
    p = pr(30, ref="factory/12-add-x", login="github-actions[bot]")
    host = Host([p])
    ctx = sweep_ctx(tmp_path, host, fix="factory", needs_human="assume")
    (ctx.store.open(12) / "status.json").write_text(json.dumps({"phase": "delivered"}))
    pragent.store_record(pragent.pr_dir(ctx.store, 30), reviewed(p, HUMAN))
    sent = []
    monkeypatch.setattr(pragent, "_send_ticket_back", lambda *a: sent.append(a) or "rework")
    assert pragent.sweep(ctx, [])["fixes"] == [30] and sent == [] and host.dispatched == [{"pr": "30"}]
    both = tmp_path / "both"
    both.mkdir()
    ctx = sweep_ctx(both, Host([p]), fix="factory", needs_human="assume")
    (ctx.store.open(12) / "status.json").write_text(json.dumps({"phase": "delivered"}))
    pragent.store_record(pragent.pr_dir(ctx.store, 30), reviewed(p, {**CHANGES, "needs_human": HUMAN["needs_human"]}))
    assert pragent.sweep(ctx, [])["fixes"] == [30] and len(sent) == 1 and "left for the owner to decide" in sent[0][2]
    record = pragent.load(both / "state" / "prs" / "30")
    assert record["assumed"] == HUMAN["needs_human"] and "assumed_head" not in record   # the reworked head is reviewed


def test_with_assume_the_review_approves_and_says_who_decides(product, tmp_path, monkeypatch):
    from factory import fake
    head = feature(product)
    real = fake.run

    def run(role, values, cwd, out):
        real(role, values, cwd, out)
        if role == "pr_reviewer":
            out.write_text("---\nschema: review/1\nverdict: approve\nblocking: []\nminor: []\n"
                           "needs_human:\n  - text: \"A test was deleted.\"\n---\n\nFine.\n")
    monkeypatch.setattr(fake, "run", run)
    for name, over, event in (("hold", {}, "COMMENT"), ("assume", {"needs_human": "assume"}, "APPROVE")):
        host = FixHost(product.repo, [pr(7, sha=head)])
        (tmp_path / name).mkdir()
        ctx = fix_ctx(product, tmp_path / name, host, mode="merge", **over)
        ctx.cfg["pr_agent"]["fix"] = "all" if over else "off"
        pctx = pragent.make_ctx(ctx, 7)
        pragent.review(pctx, host.pulls[7], ["app.py"])
        assert host.reviews[0]["event"] == event
        assert ("entscheidet in diesem Projekt die Factory selbst" in host.reviews[0]["body"]) == bool(over)
        assert ("muss ein Mensch entscheiden" in host.reviews[0]["body"]) != bool(over)


# ---- merging as soon as a pull request is ready (#94) ---------------------------------------

def test_the_own_review_check_does_not_hold_a_reviewed_head():
    own = {"ci": "green", "pr / review": "pending"}
    assert gate(checks=own) == []                                           # its review is stored for this head
    assert gate(checks={"ci": "green", "pr / review": "red"}) == []
    p = pr(sha="b" * 40)
    held = gate(p=p, record=reviewed(pr()), checks=own)                     # a new head: the review is still to come
    assert any("pr / review" in r for r in held)
    assert any("ci" in r for r in gate(checks={"ci": "pending", "pr / review": "pending"}))   # the CI still counts
    assert any("pr / review" in r for r in gate(checks=own, c=conf(merge={"own_checks": []})))
    c = conf(merge={"required_checks": ["ci", "pr / review"]})
    assert gate(c=c, checks=own) == [] and any("fehlen" in r for r in gate(c=c, checks={"ci": "green"}))


def test_fix_rounds_have_an_allowance_of_their_own(tmp_path):
    assert pragent.settings(load_config())["max_fixes_per_sweep"] == 2      # not set: as many as reviews
    assert pragent.settings({"pr_agent": {"max_reviews_per_sweep": 4}})["max_fixes_per_sweep"] == 4
    assert pragent.settings({"pr_agent": {"max_fixes_per_sweep": 0}})["max_fixes_per_sweep"] == 0
    config.check(deep_merge(load_config(), {"pr_agent": {"max_fixes_per_sweep": 5, "merge": {"own_checks": ["x / y"]}}}), "test")
    pulls = [pr(1, sha="1" * 40), pr(2, sha="2" * 40), pr(3, sha="3" * 40), pr(4, sha="4" * 40)]
    host = Host(pulls, checks={"ci": "red"})
    ctx = sweep_ctx(tmp_path, host, fix="all", max_reviews_per_sweep=1, max_fixes_per_sweep=1)
    for p in pulls[2:]:
        pragent.store_record(pragent.pr_dir(ctx.store, p["number"]), reviewed(p))
    done = pragent.sweep(ctx, [])
    assert done["reviews"] == [1] and done["fixes"] == [3]                  # a review does not use up the fix round


def test_a_review_run_waits_out_the_minimum_age_and_merges(tmp_path, monkeypatch):
    from conftest import own_sleep
    p = pr(7)
    clock = {"now": time.time()}
    slept = []
    monkeypatch.setattr(pragent, "_now", lambda: clock["now"])

    def sleep(seconds):
        slept.append(seconds)
        clock["now"] += seconds
    own_sleep(monkeypatch, pragent, sleep)
    host = Host([p])
    ctx = sweep_ctx(tmp_path, host)
    pragent.store_record(pragent.pr_dir(ctx.store, 7), reviewed(p, minutes_ago=4))
    assert pragent.run(ctx, 7) == "already reviewed" and host.merged == [] and slept == []   # the sweep's way: no wait
    assert pragent.run(ctx, 7, wait=True) == "merged" and len(host.merged) == 1
    assert len(slept) == 1 and 55 <= slept[0] <= 65

    later = tmp_path / "later"
    later.mkdir()
    host = Host([p])
    ctx = sweep_ctx(later, host, merge={"min_age_minutes": 60})
    pragent.store_record(pragent.pr_dir(ctx.store, 7), reviewed(p, minutes_ago=4))
    assert pragent.run(ctx, 7, wait=True) == "already reviewed" and host.merged == [] and len(slept) == 1   # too long

    red = tmp_path / "red"
    red.mkdir()
    host = Host([p], checks={"ci": "red"})
    ctx = sweep_ctx(red, host)
    pragent.store_record(pragent.pr_dir(ctx.store, 7), reviewed(p, minutes_ago=4))
    assert pragent.run(ctx, 7, wait=True) == "already reviewed" and len(slept) == 1                    # not only the age


def test_a_green_ci_merges_a_reviewed_pull_request_at_once(tmp_path):
    p = pr(7, ref="feature")
    host = Host([p], checks={"ci": "green"})
    ctx = sweep_ctx(tmp_path, host)
    assert pragent.ci_green(ctx, "feature", p["head"]["sha"]) == "unreviewed" and host.merged == []
    pragent.store_record(pragent.pr_dir(ctx.store, 7), reviewed(p))
    assert pragent.ci_green(ctx, "other") == "no pull request"
    assert pragent.ci_green(ctx, "feature", "b" * 40) == "stale"             # an older commit's CI
    assert pragent.ci_green(sweep_ctx(tmp_path / "r", Host([p]), mode="review"), "feature") == "off"
    host.checks = {"ci": "green", "e2e": "pending"}
    assert pragent.ci_green(ctx, "feature").startswith("held") and host.merged == []
    host.checks = {"ci": "green", "e2e": "green"}
    assert pragent.ci_green(ctx, "feature", p["head"]["sha"]) == "merged" and len(host.merged) == 1
    assert pragent.ci_green(ctx, "feature") == "unreviewed" and len(host.merged) == 1   # merged is merged


def test_a_green_ci_leaves_a_factory_pull_request_to_deliver_until_it_is_held(tmp_path, monkeypatch):
    p = pr(30, ref="factory/12-add-x", login="github-actions[bot]")
    host = Host([p])
    ctx = sweep_ctx(tmp_path, host)
    ctx.cfg["delivery"]["auto_merge"] = True
    t = ctx.store.open(12)
    (t / "status.json").write_text(json.dumps({"phase": "delivered"}))
    pragent.store_record(pragent.pr_dir(ctx.store, 30), reviewed(p))
    assert pragent.ci_green(ctx, "factory/12-add-x") == "factory" and host.merged == []
    (t / "events.jsonl").write_text(json.dumps({"outcome": "merge_held", "detail": "zu groß"}) + "\n")
    closed = []
    monkeypatch.setattr(pragent, "_close_ticket", lambda c, n: closed.append(n))
    assert pragent.ci_green(ctx, "factory/12-add-x") == "merged" and closed == [12]


def test_the_ci_result_of_any_branch_reaches_the_pr_agent(product, monkeypatch, capsys):
    from factory import cli
    seen = []
    monkeypatch.setattr(cli, "_pr_agent_ci", lambda args, store=None: seen.append((args.branch, args.conclusion)) or "merged")
    base = ["ci-result", "--repo", str(product.repo), "--workflow", "ci", "--run-id", "1"]
    assert cli.main(base + ["--branch", "feature", "--conclusion", "success"]) == 0
    assert seen == [("feature", "success")] and "status=merged" in capsys.readouterr().out
    assert cli.main(base + ["--branch", "feature", "--conclusion", "failure"]) == 0
    assert len(seen) == 1 and "status=ignored" in capsys.readouterr().out
