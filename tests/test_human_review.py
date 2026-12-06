"""The owner's review on a factory pull request: "Request changes" starts a rework round (deliver.human_review)."""
import json
from types import SimpleNamespace

import pytest
import yaml

from conftest import sh
from factory import cli, deliver, fake, hosts, report
from factory.config import ROOT

real_fake = fake.run
REVIEW_URL = "https://github.com/me/tiny/pull/5#pullrequestreview-900"


def review(state="changes_requested", author="local", id=900, body="Please keep the old name.", comments=None):
    if comments is None:
        comments = [{"id": 11, "file": "README.md", "line": 3, "text": "Say what a thing is."},
                    {"id": 12, "file": "app.py", "line": None, "text": "Why not reuse `load()`?"},
                    {"id": 13, "file": "app.py", "line": 7, "text": "   "}]            # an empty comment is no point
    return {"id": id, "state": state, "body": body, "author": author, "commit": "a" * 40, "url": REVIEW_URL,
            "comments": comments}


def _ctx(product):
    return cli.make_ctx(SimpleNamespace(repo=str(product.repo), issue=1, issue_file=str(product.issue), budget=None), local=True)


@pytest.fixture
def delivered(product, monkeypatch):
    """A delivered ticket, a host that answers with the reviews put into `reviews`, and what was dispatched."""
    assert cli.main(product.args) == 0 and product.status()["phase"] == "delivered"
    product.reviews, product.dispatched = {900: review()}, []
    monkeypatch.setattr(hosts.LocalHost, "review", lambda self, url, review_id: product.reviews.get(int(review_id)))
    monkeypatch.setattr(hosts.LocalHost, "dispatch", lambda self: product.dispatched.append(True))
    return product


def _human(product):
    return [e for e in product.events() if e["kind"] == "human"]


def test_request_changes_from_the_owner_sends_the_ticket_back_with_the_comments(delivered):
    product = delivered
    assert deliver.human_review(_ctx(product), 900) == "rework"
    st = product.status()
    assert st["phase"] == "rework_human" and st["human_rounds"] == 1 and st["rework_rounds"] == 0 and product.dispatched
    found = st["human_findings"]
    assert found["review"] == 900 and found["body"] == "Please keep the old name." and found["url"] == REVIEW_URL
    assert found["comments"] == [{"file": "README.md", "line": 3, "text": "Say what a thing is.", "comment": 11},
                                 {"file": "app.py", "line": None, "text": "Why not reuse `load()`?", "comment": 12}]
    said = (product.run_dir / "comments.md").read_text()
    assert "Dein Review verlangt Änderungen" in said and "mit 3 Punkten" in said and "Runde 1 von 3" in said
    event = _human(product)[-1]
    # the factory's own review had approved: the owner saw it differently
    assert event["outcome"] == "changes" and event["review"] == 900 and event["agrees"] is False
    assert "anders als das Review der Factory" in event["detail"]


def test_the_round_takes_the_points_to_the_implementer_and_answers_under_each_comment(delivered, monkeypatch):
    product, seen = delivered, []
    assert deliver.human_review(_ctx(product), 900) == "rework"

    def run(role, values, cwd, out):
        real_fake(role, values, cwd, out)
        if role == "implementer":
            seen.append((values.get("source"), str(values.get("findings", "")), str(values.get("source_hint", ""))))
    monkeypatch.setattr(fake, "run", run)
    assert cli.main(product.args) == 0                 # the dispatched round: rework, checks, review, judge, deliver
    st = product.status()
    assert st["phase"] == "delivered" and st["human_findings"] is None and st["human_answered"] == 900
    source, findings, hint = seen[0]
    assert source == "human" and "owner's review" in hint
    assert "Please keep the old name." in findings and "- `README.md`:3: Say what a thing is." in findings
    assert "- `app.py`: Why not reuse `load()`?" in findings and REVIEW_URL in findings
    replies = [json.loads(line) for line in (product.run_dir / "review-replies.jsonl").read_text().splitlines()]
    assert [r["comment"] for r in replies] == [11, 12] and all("In der Nacharbeit aufgenommen" in r["body"] for r in replies)
    assert [e["detail"] for e in product.events() if e.get("outcome") == "review_answered"] == ["2 Antworten unter deinen Kommentaren"]

    (product.run_dir / "review-replies.jsonl").unlink()
    deliver._answer_human_review(_ctx(product), st["pr"])            # a delivery that runs again answers nothing twice
    assert not (product.run_dir / "review-replies.jsonl").exists()


def test_an_approval_is_recorded_and_starts_nothing(delivered):
    product = delivered
    product.reviews[901] = review("approved", id=901, body="", comments=[])
    assert deliver.human_review(_ctx(product), 901) == "approve"
    st = product.status()
    assert st["phase"] == "delivered" and not product.dispatched and "human_findings" not in st
    event = _human(product)[-1]
    assert event["outcome"] == "approve" and event["agrees"] is True and "wie das Review der Factory" in event["detail"]


@pytest.mark.parametrize("answer, why", [
    (review(author="someone-else"), "another person"),
    (review("commented"), "a comment"),
    (review("dismissed"), "dismissed"),
    (None, "unreadable"),
])
def test_reviews_of_others_and_plain_comments_start_nothing(delivered, answer, why):
    product = delivered
    product.reviews[900] = answer
    assert deliver.human_review(_ctx(product), 900) == "ignored", why
    assert product.status()["phase"] == "delivered" and not product.dispatched and not _human(product)


def test_the_same_review_is_handled_once(delivered):
    product = delivered
    assert deliver.human_review(_ctx(product), 900) == "rework"
    assert deliver.human_review(_ctx(product), 900) == "ignored"
    assert product.status()["human_rounds"] == 1 and len(product.dispatched) == 1 and len(_human(product)) == 1


def test_a_review_on_a_ticket_that_is_at_work_is_only_written_down(delivered):
    product = delivered
    ctx = _ctx(product)
    ctx.status["phase"] = "checks"
    assert deliver.human_review(ctx, 900) == "recorded"
    assert product.status()["phase"] == "checks" and not product.dispatched
    assert _human(product)[-1]["outcome"] == "changes"


def test_reviews_that_keep_asking_stop_the_ticket_for_the_owner(delivered):
    product = delivered
    ctx = _ctx(product)
    ctx.status["human_rounds"] = 3                                   # max_rework_rounds
    assert deliver.human_review(ctx, 900) == "stopped"
    st = product.status()
    assert st["phase"] == "rework_human" and "Dein Review" in st["stopped"] and not product.dispatched
    assert "Factory angehalten" in (product.run_dir / "comments.md").read_text()
    assert cli.main(product.args) == 0                               # the owner starts it again: the points are taken up
    st = product.status()
    assert st["phase"] == "delivered" and st["human_rounds"] == 0 and st["stopped"] is None


def test_the_report_counts_how_often_the_owner_and_the_factory_agreed(delivered):
    product = delivered
    product.reviews[901] = review("approved", id=901, body="", comments=[])
    deliver.human_review(_ctx(product), 901)                         # agrees with the factory's approval
    deliver.human_review(_ctx(product), 900)                         # does not
    summary = report.summarize(_ctx(product).cfg, report.collect(product.run_dir.parent))
    assert summary["owner_reviews"] == {"agree": 1, "total": 2, "agreement": 0.5}
    assert "Deine Reviews auf Pull Requests: 2, davon 1" in report.render(summary)


# ---- GitHub and the workflows --------------------------------------------------------

def test_a_review_is_read_from_github_with_its_line_comments(monkeypatch):
    host = hosts.GitHubHost.__new__(hosts.GitHubHost)
    host.repo, host.owner = "me/tiny", "me"
    asked, sent = [], []

    def api(self, method, path, body=None, check=True, token=None):
        asked.append((method, path))
        if method == "POST":
            sent.append((path, body))
            return {}
        if path.endswith("/comments?per_page=100"):
            return [{"id": 11, "path": "README.md", "line": 3, "body": "Say what a thing is."},
                    {"id": 12, "path": "app.py", "line": None, "original_line": 9, "body": "Outdated line."}]
        if path == "pulls/5/reviews/900":
            return {"id": 900, "state": "CHANGES_REQUESTED", "body": "Please.", "user": {"login": "me"},
                    "commit_id": "a" * 40, "html_url": REVIEW_URL}
        return {"message": "Not Found"}

    monkeypatch.setattr(hosts.GitHubHost, "_api", api)
    got = host.review("https://github.com/me/tiny/pull/5", 900)
    assert got["state"] == "changes_requested" and got["author"] == "me" and got["url"] == REVIEW_URL
    assert got["comments"] == [{"id": 11, "file": "README.md", "line": 3, "text": "Say what a thing is."},
                               {"id": 12, "file": "app.py", "line": 9, "text": "Outdated line."}]
    assert host.review("https://github.com/me/tiny/pull/5", 404) is None
    host.reply_review_comment("https://github.com/me/tiny/pull/5", 11, "Erledigt.")
    assert sent[0][0] == "pulls/5/comments/11/replies" and sent[0][1]["body"].startswith("Erledigt.")
    assert hosts.MARK in sent[0][1]["body"]                           # the factory's own words, not the owner's


def test_the_project_workflow_starts_it_only_for_the_owners_submitted_review():
    caller = yaml.safe_load((ROOT / "templates" / "product" / ".github" / "workflows" / "factory.yml").read_text())
    assert caller[True]["pull_request_review"] == {"types": ["submitted"]}
    job = caller["jobs"]["human_review"]
    condition = " ".join(job["if"].split())
    for needed in ("github.event_name == 'pull_request_review'",
                   "startsWith(github.event.pull_request.head.ref, 'factory/')",
                   "github.event.pull_request.head.repo.full_name == github.repository",
                   "github.event.sender.login == github.repository_owner",
                   "github.event.review.state == 'changes_requested'"):
        assert needed in condition, needed
    assert "'commented'" not in condition                             # single comments start nothing
    assert job["uses"].endswith("/.github/workflows/human-review.yml@main")
    assert job["with"]["branch"] == "${{ github.event.pull_request.head.ref }}"
    called = yaml.safe_load((ROOT / ".github" / "workflows" / "human-review.yml").read_text())
    assert set(called[True]["workflow_call"]["inputs"]) == {"runner", "branch", "review", "base"}
    record = called["jobs"]["record"]
    assert record["permissions"] == {"contents": "write", "issues": "write", "actions": "write", "pull-requests": "read"}
    step = record["steps"][-1]
    assert step["with"]["command"] == "human-review --repo ."
    # the branch name is chosen by whoever pushed it: it travels as a variable, never through a shell line
    assert step["env"]["FACTORY_HUMAN_REVIEW_BRANCH"] == "${{ inputs.branch }}"
    assert step["env"]["FACTORY_HUMAN_REVIEW_ID"] == "${{ inputs.review }}"


def test_a_review_on_another_branch_is_none_of_the_factorys_business(product, capsys):
    assert cli.main(["human-review", "--repo", str(product.repo), "--branch", "feature/mine", "--review", "900"]) == 0
    assert "is not a factory branch" in capsys.readouterr().out
