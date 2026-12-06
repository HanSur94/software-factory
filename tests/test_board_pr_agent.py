"""The PR agent on the board: its records under prs/N are read by git id, its log is merged over every pull
request, one pull request opens with every round's review and the reviewer's sessions, and a review can be
started from the board (factory/board.py: pr_json_ids, pr_records, pr_agent, pr_drawer, start_review)."""
import json
import subprocess
import time

import pytest

from factory import board

REPO = "acme/widget"
NOW = time.time()


def iso(minutes_ago=0.0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - minutes_ago * 60))


def entry(action, minutes_ago, **more):
    return {"ts": iso(minutes_ago), "action": action, "head": "abcdef1", "why": action, "run_url": None, **more}


class Gh:
    """Stands in for gh: answers by what the call asks for, and keeps every call."""

    def __init__(self, monkeypatch, answer):
        self.answer, self.calls = answer, []
        monkeypatch.setattr(board.subprocess, "run", self.run)
        monkeypatch.setattr(board.time, "sleep", lambda s: None)

    def run(self, argv, **kw):
        self.calls.append(argv)
        code, out, err = self.answer(argv)
        return subprocess.CompletedProcess(argv, code, out, err)


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(board, "_PR_JSON", {})
    monkeypatch.setattr(board, "_NO_PR_INPUT", set())


OID7, OID8 = "1" * 40, "2" * 40
RECORDS = {
    OID7: {"number": 7, "title": "Add a thing", "url": f"https://github.com/{REPO}/pull/7", "rounds": 1,
           "log": [entry("requested", 60), entry("reviewed", 50, verdict="approve", spent_usd=1.2, round=1),
                   entry("merged", 5)]},
    OID8: {"number": 8, "title": "Fix a bug", "url": f"https://github.com/{REPO}/pull/8",
           "log": [entry("held", 20), entry("held", 60 * 24 * 9)]},            # nine days old: out of the log
}
PRS_TREE = {"entries": [
    {"name": "7", "object": {"entries": [{"name": "pr.json", "oid": OID7}, {"name": "review.md", "oid": "9" * 40}]}},
    {"name": "8", "object": {"entries": [{"name": "events.jsonl", "oid": "8" * 40}, {"name": "pr.json", "oid": OID8}]}},
    {"name": "9", "object": {"entries": [{"name": "status.json", "oid": "7" * 40}]}},   # no record yet
    {"name": "notes", "object": None},
]}


def blobs(argv):
    """The answer to the query for pr.json blobs by git id."""
    query = next(a for a in argv if a.startswith("query="))
    data = {}
    for k, oid in enumerate(oid for oid in RECORDS if oid in query):
        data[f"p{k}"] = {"text": json.dumps(RECORDS[oid])}
    return 0, json.dumps({"data": {"repository": data}}), ""


def test_only_the_pr_json_of_each_folder_is_read_and_read_once(monkeypatch):
    ids = board.pr_json_ids(PRS_TREE)
    assert ids == {7: OID7, 8: OID8}
    gh = Gh(monkeypatch, blobs)
    records = board.pr_records(REPO, ids)
    assert records[7]["title"] == "Add a thing" and records[8]["title"] == "Fix a bug" and len(gh.calls) == 1
    assert board.pr_records(REPO, ids) == records and len(gh.calls) == 1        # unchanged: not asked again
    assert board.pr_json_ids(None) == {} and board.pr_records(REPO, {}) == {}


def test_the_log_is_merged_newest_first_with_todays_counts():
    sweeps = [{"ts": iso(1)}, {"ts": iso(30), "pr_mode": "merge"}, {"ts": iso(90), "pr_mode": "review"}]
    view = board.pr_agent({7: RECORDS[OID7], 8: RECORDS[OID8]}, sweeps, now=NOW)
    assert view["mode"] == "merge"                                             # the newest sweep that said it
    assert [(e["pr"], e["action"]) for e in view["log"]] == [(7, "merged"), (8, "held"), (7, "reviewed"), (7, "requested")]
    assert view["log"][0]["title"] == "Add a thing" and view["log"][0]["url"].endswith("/pull/7")
    assert view["last"] == view["log"][0]["ts"] and view["known"] == 2
    if all(e["ts"][:10] == iso()[:10] for e in view["log"]):                    # not just past midnight (UTC)
        assert view["today"] == {"reviews": 1, "merged": 1, "held": 1, "spent_usd": 1.2}
    empty = board.pr_agent({}, [], now=NOW)
    assert empty["mode"] is None and empty["log"] == [] and empty["last"] is None and empty["today"]["reviews"] == 0


def test_the_board_query_brings_the_records_into_the_project(monkeypatch):
    def answer(argv):
        if any(a.startswith("prs=") for a in argv):                           # the board's main query
            sweeps = {"entries": [{"name": "20261206T120000Z-a.json",
                                   "object": {"text": json.dumps({"ts": iso(2), "pr_mode": "merge", "decisions": []})}}]}
            return 0, json.dumps({"data": {"repository": {"object": None, "sweeps": sweeps, "backlog": None,
                                                          "prs": PRS_TREE, "issues": {"nodes": []}}}}), ""
        return blobs(argv)
    Gh(monkeypatch, answer)
    extra = {}
    assert board.github_cards(REPO, "factory-state", extra) == []
    view = extra["orchestrator"]["pr_agent"]
    assert view["mode"] == "merge" and view["can_review"] and [e["pr"] for e in view["log"]] == [7, 8, 7, 7]


def test_a_failing_records_query_leaves_the_project_on_the_board(monkeypatch):
    def answer(argv):
        if any(a.startswith("prs=") for a in argv):
            return 0, json.dumps({"data": {"repository": {"object": None, "sweeps": None, "backlog": None,
                                                          "prs": PRS_TREE, "issues": {"nodes": []}}}}), ""
        return 1, "", "gh: Bad credentials (HTTP 401)"
    Gh(monkeypatch, answer)
    extra = {}
    assert board.github_cards(REPO, "factory-state", extra) == []
    assert extra["orchestrator"]["pr_agent"]["log"] == []


REVIEW = """---
schema: review/1
verdict: {verdict}
blocking:{blocking}
needs_human: []
minor:
  - text: "A smaller point."
---

# Review

{summary}
"""


def test_one_pull_request_opens_with_every_round_and_the_reviewers_session():
    record = {"number": 7, "rounds": 2, "log": [entry("reviewed", 50, round=1, verdict="changes", spent_usd=0.8),
                                                entry("reviewed", 10, round=2, verdict="approve", spent_usd=0.5)]}
    files = {"pr.json": json.dumps(record),
             "review.md": REVIEW.format(verdict="approve", blocking=" []", summary="Fixed now."),
             "events.jsonl": json.dumps({"schema": "event/1", "ts": iso(10), "ticket": 7, "station": "pr_reviewer",
                                         "kind": "agent", "seq": 1, "cost_usd": 0.5}) + "\n"}
    dirs = {"reviews": {"r1.md": REVIEW.format(verdict="changes", blocking='\n  - file: app.py\n    line: 3\n    text: "Wrong."',
                                               summary="Breaks the parser.")},
            "logs": {"01-pr_reviewer.md": "model: claude-sonnet-5-5\ncost_usd: 0.5\n\nDone."},
            "sessions": {"01-pr_reviewer.jsonl": json.dumps({"type": "text", "text": "Reading the diff"}) + "\n"}}
    drawer = board.pr_drawer(files, dirs)
    assert drawer["record"]["number"] == 7
    assert [(r["round"], r["verdict"]) for r in drawer["rounds"]] == [(2, "approve"), (1, "changes")]
    assert drawer["rounds"][1]["blocking"] == [{"file": "app.py", "line": 3, "text": "Wrong."}]
    assert "Breaks the parser." in drawer["rounds"][1]["summary"] and drawer["rounds"][0]["minor"][0]["text"] == "A smaller point."
    assert drawer["rounds"][0]["spent_usd"] == 0.5 and drawer["rounds"][0]["head"] == "abcdef1"
    assert [r["station"] for r in drawer["runs"]] == ["pr_reviewer"] and drawer["runs"][0]["final"] == "Done."


def test_a_pull_request_without_reviews_or_sessions_opens_empty():
    assert board.pr_drawer({}, {}) == {"record": {}, "rounds": [], "runs": []}


def test_a_review_is_started_with_the_pr_input(monkeypatch):
    monkeypatch.setattr(board, "project_paused", lambda repo: False)
    gh = Gh(monkeypatch, lambda argv: (0, "", ""))
    assert board.start_review(REPO, 7, "a" * 40, {"reviewed_head": "b" * 40})["ok"]
    assert gh.calls[-1][1:] == ["workflow", "run", "factory.yml", "--repo", REPO, "-f", "pr=7"]


def test_a_review_is_refused_when_paused_already_reviewed_or_not_supported(monkeypatch):
    paused = {"on": True}
    monkeypatch.setattr(board, "project_paused", lambda repo: paused["on"])
    gh = Gh(monkeypatch, lambda argv: (1, "", "could not create workflow dispatch event: HTTP 422: Unexpected inputs provided: [\"pr\"]"))
    assert "angehalten" in board.start_review(REPO, 7, "a" * 40, {})["error"] and gh.calls == []
    paused["on"] = False
    assert "schon geprüft" in board.start_review(REPO, 7, "a" * 40, {"reviewed_head": "a" * 40})["error"] and gh.calls == []
    assert "schon angefordert" in board.start_review(REPO, 7, "a" * 40, {"requested_head": "a" * 40, "requested_at": iso(10)})["error"]
    assert gh.calls == []
    assert "Eingabe pr" in board.start_review(REPO, 7, "a" * 40, {})["error"] and len(gh.calls) == 1
    assert "Eingabe pr" in board.start_review(REPO, 7, "a" * 40, {})["error"] and len(gh.calls) == 1   # not tried again
    assert board.pr_agent({}, [])["mode"] is None


def test_a_record_from_before_the_log_still_shows_what_it_says():
    old = {"number": 5, "title": "Old one", "requested_at": iso(40), "requested_head": "c" * 40, "reviewed_at": iso(30),
           "reviewed_head": "c" * 40, "rounds": 1, "review": {"verdict": "changes", "blocking": [{"text": "x"}]}}
    view = board.pr_agent({5: old}, [], now=NOW)
    assert [(e["action"], e["head"]) for e in view["log"]] == [("reviewed", "ccccccc"), ("requested", "ccccccc")]
    assert "changes, 1 blockierend" in view["log"][0]["why"] and view["log"][0]["verdict"] == "changes"
    assert board.earlier_log({}) == []
