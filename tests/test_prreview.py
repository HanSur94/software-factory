"""The reviewer's findings as a review on the pull request (factory/prreview.py)."""
import json
from types import SimpleNamespace

import pytest

from conftest import sh

from factory import cli, fake, hosts, prreview
from factory.config import ROOT

PATCH = """@@ -1,3 +1,4 @@
 line one
-old two
+new two
+added three
 line four
\\ No newline at end of file
@@ -20,2 +21,2 @@ def f():
-    return 1
+    return 2
     pass"""

REVIEW = {"schema": "review/1", "verdict": "changes",
          "blocking": [{"file": "./app.py", "line": 3, "text": "Off by one for an empty list."},
                       {"file": "app.py", "line": 10, "text": "Breaks the caller in main.py."},
                       {"text": "Acceptance criterion 2 is not tested."}],
          "minor": [{"file": "app.py", "text": "A clearer name."}]}


def test_the_lines_a_comment_can_point_at_are_the_added_and_context_lines():
    assert prreview.diff_lines(PATCH) == {1, 2, 3, 4, 21, 22}
    assert prreview.diff_lines(None) == set()


def test_a_blocking_finding_goes_on_its_line_when_the_line_is_in_the_diff():
    body = prreview.payload(REVIEW, "The change sorts the list.\n", {"app.py": PATCH}, "a" * 40, 2)
    assert body["commit_id"] == "a" * 40 and body["event"] == "REQUEST_CHANGES"
    assert body["comments"] == [{"path": "app.py", "line": 3, "side": "RIGHT",
                                 "body": "**Blockierend:** Off by one for an empty list."}]
    text = body["body"]
    assert text.startswith("**Review der Factory** (Runde 2): Änderungen nötig.")
    assert "The change sorts the list." in text
    # GitHub refuses a comment outside the diff: those findings go into the text
    assert "- `app.py`:10 Breaks the caller in main.py." in text
    assert "- Acceptance criterion 2 is not tested." in text
    assert "**Unkritisch**\n- `app.py` A clearer name." in text


def test_an_approving_review_is_a_comment():
    body = prreview.payload({**REVIEW, "verdict": "approve", "blocking": [], "minor": []}, "", {}, "a" * 40, 1)
    assert body["event"] == "COMMENT" and body["comments"] == []
    assert body["body"] == "**Review der Factory** (Runde 1): freigegeben."


def _github(monkeypatch, author_token="job"):
    """GitHubHost over a fake API: GitHub refuses anything but a comment from the token that opened the pull request."""
    host = hosts.GitHubHost.__new__(hosts.GitHubHost)
    host.repo = "me/tiny"
    sent = []

    def api(self, method, path, body=None, check=True, token=None):
        who = token or "job"
        sent.append((who, body["event"], body["body"]))
        if body["event"] != "COMMENT" and who == author_token:
            raise hosts.HostError("Review Can not request changes on your own pull request")
        return {}

    monkeypatch.setattr(hosts.GitHubHost, "_api", api)
    return host, sent


def test_github_refuses_request_changes_from_the_author_so_it_becomes_a_comment(monkeypatch):
    monkeypatch.delenv("FACTORY_REVIEW_TOKEN", raising=False)
    host, sent = _github(monkeypatch)
    review = {"commit_id": "a" * 40, "event": "REQUEST_CHANGES", "body": "x", "comments": []}
    assert host.post_review("https://github.com/me/tiny/pull/5", review) == "COMMENT"
    assert [(who, event) for who, event, _ in sent] == [("job", "REQUEST_CHANGES"), ("job", "COMMENT")]
    # the comment says why it is only a comment; the verdict stays in the text
    assert sent[1][2].startswith("x\n\n") and "Nur Kommentar" in sent[1][2] and "FACTORY_REVIEW_TOKEN" in sent[1][2]
    assert hosts.comment_only(sent[1][2]) == sent[1][2]              # the note is added once


@pytest.mark.parametrize("event", ["REQUEST_CHANGES", "APPROVE"])
def test_with_a_second_identity_the_review_counts(monkeypatch, event):
    monkeypatch.setenv("FACTORY_REVIEW_TOKEN", "bot-token-123")
    host, sent = _github(monkeypatch)
    review = {"commit_id": "a" * 40, "event": event, "body": "x", "comments": []}
    assert host.post_review("https://github.com/me/tiny/pull/5", review) == event
    assert sent == [("bot-token-123", event, "x")]                   # one call, with the second identity, no note


def test_a_second_identity_github_refuses_falls_back_to_the_comment(monkeypatch):
    monkeypatch.setenv("FACTORY_REVIEW_TOKEN", "bot-token-123")
    host, sent = _github(monkeypatch, author_token="job")

    def api(self, method, path, body=None, check=True, token=None):
        sent.append((token or "job", body["event"], body["body"]))
        if body["event"] != "COMMENT":
            raise hosts.HostError("Bad credentials" if token else "own pull request")
        return {}

    monkeypatch.setattr(hosts.GitHubHost, "_api", api)
    review = {"commit_id": "a" * 40, "event": "APPROVE", "body": "x", "comments": []}
    assert host.post_review("https://github.com/me/tiny/pull/5", review) == "COMMENT"
    assert [(who, event) for who, event, _ in sent] == [("bot-token-123", "APPROVE"), ("job", "APPROVE"), ("job", "COMMENT")]
    assert "Nur Kommentar" in sent[-1][2]


def test_the_token_never_reaches_what_is_written_down(monkeypatch):
    from factory import agent
    monkeypatch.setenv("FACTORY_REVIEW_TOKEN", "bot-token-123456")
    assert agent.redact("env: FACTORY_REVIEW_TOKEN=bot-token-123456") == "env: FACTORY_REVIEW_TOKEN=[entfernt]"
    assert "FACTORY_REVIEW_TOKEN" not in agent.clean_env({}, {})     # agents and project checks never get it


def test_the_files_of_a_pull_request_come_with_their_patches(monkeypatch):
    host = hosts.GitHubHost.__new__(hosts.GitHubHost)
    host.repo = "me/tiny"
    lines = [json.dumps({"filename": "app.py", "patch": PATCH}), json.dumps({"filename": "logo.png", "patch": None})]
    monkeypatch.setattr(hosts.GitHubHost, "_gh", lambda self, *a, **kw: "\n".join(lines))
    assert host.pr_diff("https://github.com/me/tiny/pull/5") == {"app.py": PATCH, "logo.png": None}


def _on_github(monkeypatch, head="a" * 40):
    """A local run whose host answers like a pull request on GitHub."""
    monkeypatch.setattr(hosts.LocalHost, "pr_diff", lambda self, url: {"README.md": "@@ -1 +1,2 @@\n # tiny\n+thing\n"})
    monkeypatch.setattr(hosts.LocalHost, "pull_request", lambda self, url: {"head": head, "conflict": False})


def _reviewer_finds(monkeypatch):
    real = fake.run

    def run(role, values, cwd, out):
        real(role, values, cwd, out)
        if role == "reviewer":
            out.write_text("---\nschema: review/1\nverdict: approve\nblocking: []\n"
                           "minor:\n  - file: README.md\n    text: Say what a thing is.\n---\n\nAdds a thing.\n")

    monkeypatch.setattr(fake, "run", run)


def _ctx(product):
    return cli.make_ctx(SimpleNamespace(repo=str(product.repo), issue=1, issue_file=str(product.issue), budget=None),
                        local=True)


def test_a_delivered_ticket_posts_its_review_on_the_pull_request_once_per_commit(product, monkeypatch):
    _on_github(monkeypatch)
    _reviewer_finds(monkeypatch)
    assert cli.main(product.args) == 0
    st = product.status()
    assert st["phase"] == "delivered" and st["review_posted"] == "a" * 40
    posted = json.loads((product.run_dir / "pr-review.json").read_text())
    assert posted["commit_id"] == "a" * 40 and posted["event"] == "COMMENT"
    assert "Adds a thing." in posted["body"] and "Say what a thing is." in posted["body"]
    assert posted["body"].endswith(hosts.COMMENT_ONLY)                  # an approval the author cannot give: said so
    detail = [e["detail"] for e in product.events() if e.get("outcome") == "review_posted"]
    assert len(detail) == 1 and detail[0].startswith("0 an Zeilen, nur als Kommentar")

    ctx = _ctx(product)
    (product.run_dir / "pr-review.json").unlink()
    assert prreview.post(ctx, "https://github.com/me/tiny/pull/5") == "already posted"   # a restart on the same commit
    assert not (product.run_dir / "pr-review.json").exists()
    _on_github(monkeypatch, head="b" * 40)                                                 # a rework round pushed again
    assert prreview.post(ctx, "https://github.com/me/tiny/pull/5") == "posted"
    assert ctx.status["review_posted"] == "b" * 40


def test_with_a_second_identity_the_tickets_review_is_an_approval(product, monkeypatch):
    monkeypatch.setenv("FACTORY_REVIEW_TOKEN", "bot-token-123")
    _on_github(monkeypatch)
    _reviewer_finds(monkeypatch)
    assert cli.main(product.args) == 0
    posted = json.loads((product.run_dir / "pr-review.json").read_text())
    assert posted["event"] == "APPROVE" and "Nur Kommentar" not in posted["body"]
    assert [e["detail"] for e in product.events() if e.get("outcome") == "review_posted"] == ["0 an Zeilen, als Freigabe"]


def test_the_optional_secret_is_shown_as_a_choice_not_as_a_gap(monkeypatch):
    from factory import connect, settings
    assert "FACTORY_REVIEW_TOKEN" in settings.OPTIONAL_SECRETS and "FACTORY_REVIEW_TOKEN" not in settings.SECRETS
    page = (ROOT / "factory" / "settings.html").read_text()
    assert "nicht gesetzt, freiwillig" in page and "x.optional" in page
    for name in ("run-ticket.yml", "review-pr.yml", "orchestrate.yml"):
        text = (ROOT / ".github" / "workflows" / name).read_text()
        assert "FACTORY_REVIEW_TOKEN:" in text and "secrets.FACTORY_REVIEW_TOKEN" in text, name
    caller = (ROOT / "templates" / "product" / ".github" / "workflows" / "factory.yml").read_text()
    assert caller.count("FACTORY_REVIEW_TOKEN: ${{ secrets.FACTORY_REVIEW_TOKEN }}") == 3      # ticket, orchestrate, pr
    # only the delivery job of a ticket gets the token, never the job that runs agents
    ticket = (ROOT / ".github" / "workflows" / "run-ticket.yml").read_text()
    work, deliver_job = ticket.split("\n  deliver:\n")[0], ticket.split("\n  deliver:\n")[1]
    assert "secrets.FACTORY_REVIEW_TOKEN" not in work and "secrets.FACTORY_REVIEW_TOKEN" in deliver_job


def test_with_the_setting_off_no_review_is_posted(product, monkeypatch):
    profile = product.repo / ".factory" / "profile.yaml"
    profile.write_text(profile.read_text() + "overrides:\n  delivery:\n    review_on_pr: false\n")
    sh(product.repo, "git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qam", "overrides")
    _on_github(monkeypatch)
    assert cli.main(product.args) == 0
    assert product.status()["phase"] == "delivered" and not (product.run_dir / "pr-review.json").exists()


def test_a_review_github_refuses_does_not_stop_the_delivery(product, monkeypatch):
    _on_github(monkeypatch)

    def refuse(self, url, review):
        raise hosts.HostError("gh api failed: Unprocessable Entity")

    monkeypatch.setattr(hosts.LocalHost, "post_review", refuse)
    assert cli.main(product.args) == 0
    assert product.status()["phase"] == "delivered"
    failed = [e for e in product.events() if e.get("outcome") == "review_post_failed"]
    assert failed and "Unprocessable" in failed[0]["detail"]


def test_a_local_run_has_no_pull_request_to_review(product):
    assert cli.main(product.args) == 0
    assert product.status()["phase"] == "delivered" and not (product.run_dir / "pr-review.json").exists()
