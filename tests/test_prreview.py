"""The reviewer's findings as a review on the pull request (factory/prreview.py)."""
import json
from types import SimpleNamespace

from conftest import sh

from factory import cli, fake, hosts, prreview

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


def test_github_refuses_request_changes_from_the_author_so_it_becomes_a_comment(monkeypatch):
    host = hosts.GitHubHost.__new__(hosts.GitHubHost)
    host.repo = "me/tiny"
    sent = []

    def api(self, method, path, body=None, check=True):
        sent.append((path, body["event"]))
        if body["event"] != "COMMENT":
            raise hosts.HostError("Review Can not request changes on your own pull request")
        return {}

    monkeypatch.setattr(hosts.GitHubHost, "_api", api)
    review = {"commit_id": "a" * 40, "event": "REQUEST_CHANGES", "body": "x", "comments": []}
    assert host.post_review("https://github.com/me/tiny/pull/5", review) == "COMMENT"
    assert sent == [("pulls/5/reviews", "REQUEST_CHANGES"), ("pulls/5/reviews", "COMMENT")]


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
    assert [e["detail"] for e in product.events() if e.get("outcome") == "review_posted"] == ["0 an Zeilen, COMMENT"]

    ctx = _ctx(product)
    (product.run_dir / "pr-review.json").unlink()
    assert prreview.post(ctx, "https://github.com/me/tiny/pull/5") == "already posted"   # a restart on the same commit
    assert not (product.run_dir / "pr-review.json").exists()
    _on_github(monkeypatch, head="b" * 40)                                                 # a rework round pushed again
    assert prreview.post(ctx, "https://github.com/me/tiny/pull/5") == "posted"
    assert ctx.status["review_posted"] == "b" * 40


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
