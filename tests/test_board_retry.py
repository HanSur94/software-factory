"""GitHub has hiccups (a 502 from its gateway, a timeout). The board tries again, and when a project still cannot
be loaded it keeps showing the cards it loaded last, with a quiet note, instead of an empty project."""
import subprocess
import time

import pytest

from conftest import own_sleep
from factory import board

REPO = "acme/widget"


class Gh:
    """Stands in for gh: answers each call with the next of `answers` (the last one from then on)."""

    def __init__(self, monkeypatch, *answers):
        self.answers, self.calls, self.waits = list(answers), [], []
        monkeypatch.setattr(board.subprocess, "run", self.run)
        own_sleep(monkeypatch, board, self.waits.append)

    def run(self, argv, **kw):
        self.calls.append(argv)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if answer == "timeout":
            raise subprocess.TimeoutExpired(argv, kw.get("timeout"))
        code, out, err = answer
        return subprocess.CompletedProcess(argv, code, out, err)


BAD_GATEWAY = (1, "", "gh: HTTP 502")
OK = (0, "{}", "")


def test_a_call_that_fails_once_with_502_is_tried_again(monkeypatch):
    gh = Gh(monkeypatch, BAD_GATEWAY, OK)
    assert board._gh_json("api", "repos/acme/widget") == {}
    assert len(gh.calls) == 2 and gh.waits == [1.0]


@pytest.mark.parametrize("error", ["gh: HTTP 500", "gh: HTTP 503", "gh: HTTP 504: Gateway Timeout",
                                   "read tcp 10.0.0.1: read: connection reset by peer",
                                   "You have exceeded a secondary rate limit", "timeout"])
def test_what_passes_is_tried_three_times_with_a_growing_wait(monkeypatch, error):
    gh = Gh(monkeypatch, "timeout" if error == "timeout" else (1, "", error))
    with pytest.raises(RuntimeError):
        board._gh_json("api", "repos/acme/widget")
    assert len(gh.calls) == 3 and gh.waits == [1.0, 3.0]


@pytest.mark.parametrize("error", ["gh: Not Found (HTTP 404)", "gh: Bad credentials (HTTP 401)", "gh: HTTP 403",
                                   "gh: Validation Failed (HTTP 422)", "GraphQL: Field 'x' doesn't exist on type 'Y'"])
def test_what_is_wrong_for_good_fails_at_once(monkeypatch, error):
    gh = Gh(monkeypatch, (1, "", error))
    with pytest.raises(RuntimeError, match="."):
        board._gh_json("api", "repos/acme/widget")
    assert len(gh.calls) == 1 and gh.waits == []


def test_a_file_read_as_bytes_is_tried_again_too(monkeypatch):
    gh = Gh(monkeypatch, (1, b"", b"gh: HTTP 502"), (0, b"\x89PNG", b""))
    assert board.evidence_bytes(REPO, "factory-state", 7, "a.png") == b"\x89PNG"
    assert len(gh.calls) == 2


def starts(calls):
    return [c for c in calls if c[1:3] == ["workflow", "run"]]


def test_a_workflow_is_not_started_twice_when_the_first_try_may_have_been_taken(monkeypatch):
    # No answer in time: GitHub may have started the run. Asking again would run the ticket twice.
    gh = Gh(monkeypatch, (0, "", ""), (0, "main\n", ""), "timeout")
    with pytest.raises(RuntimeError):
        board.restart(REPO, 7)
    assert len(starts(gh.calls)) == 1


def test_a_workflow_start_github_refused_with_a_5xx_is_sent_again(monkeypatch):
    gh = Gh(monkeypatch, (0, "", ""), (0, "main\n", ""), BAD_GATEWAY, (0, "", ""))
    assert board.restart(REPO, 7)["ok"]
    assert len(starts(gh.calls)) == 2


def test_an_answer_to_a_ticket_is_never_posted_twice(monkeypatch):
    gh = Gh(monkeypatch, BAD_GATEWAY)
    with pytest.raises(RuntimeError):
        board.answer(REPO, 7, "ja")
    assert len(gh.calls) == 1


# ---- a project that cannot be loaded right now ------------------------------------------------

def a_card(n, **more):
    return {"number": n, "last": {"ts": "2026-12-06T11:00:00Z"}, "running": False, "column": "build",
            "workflow": {"totals": {"subscription": {}}}, **more}


@pytest.fixture
def projects(monkeypatch):
    """Two projects whose loading the test decides: load[repo] is a list of cards or an error to raise."""
    load = {"acme/widget": [a_card(1), a_card(2)], "acme/other": [a_card(9)]}

    def cards(repo, branch, extra=None):
        if isinstance(load[repo], Exception):
            raise load[repo]
        if extra is not None:
            extra["orchestrator"] = {"sweeps": [{"repo": repo}], "backlog_runs": []}   # a sweep is a record, as in the state
        return [dict(c) for c in load[repo]]
    monkeypatch.setattr(board, "github_cards", cards)
    monkeypatch.setattr(board, "LAST_GOOD", {})
    monkeypatch.setattr(board, "project_paused", lambda repo: False)
    monkeypatch.setattr(board.usage, "live", lambda: None)
    monkeypatch.setattr(board.overview, "build", lambda cards, projects: {})
    return load


def look(load):
    return board.board(list(load), [], "factory-state")


def test_a_project_that_fails_for_now_keeps_its_last_cards_with_a_quiet_note(projects, monkeypatch):
    look(projects)
    loaded = time.mktime((2026, 12, 6, 11, 42, 0, 0, 0, -1))
    board.LAST_GOOD["acme/widget"]["at"] = loaded
    projects["acme/widget"] = RuntimeError("gh: HTTP 502")
    data = look(projects)
    mine = [c for c in data["cards"] if c["source"] == "gh:acme/widget"]
    assert sorted(c["number"] for c in mine) == [1, 2] and all(c["stale"] for c in mine)
    assert data["errors"] == []
    assert data["notes"] == ["acme/widget: GitHub antwortete 502 (vorübergehend); Stand 11:42"]
    widget = next(p for p in data["projects"] if p["repo"] == "acme/widget")
    assert widget["stale"] and widget["tickets"] == 2 and widget["orchestrator"]["sweeps"] == [{"repo": "acme/widget"}]
    other = [c for c in data["cards"] if c["source"] == "gh:acme/other"]
    assert [c["number"] for c in other] == [9] and "stale" not in other[0]       # the other project is not touched

    projects["acme/widget"] = [a_card(1), a_card(2), a_card(3)]                    # GitHub is back
    data = look(projects)
    assert data["notes"] == [] and not any(c.get("stale") for c in data["cards"])
    assert len([c for c in data["cards"] if c["source"] == "gh:acme/widget"]) == 3


def test_a_timeout_is_named_as_such(projects):
    look(projects)
    projects["acme/widget"] = RuntimeError("gh: timed out")
    assert look(projects)["notes"][0].startswith("acme/widget: GitHub war nicht erreichbar (vorübergehend); Stand ")


def test_the_first_load_failing_shows_the_error(projects):
    projects["acme/widget"] = RuntimeError("gh: HTTP 502")
    data = look(projects)
    assert data["errors"] == ["acme/widget: gh: HTTP 502"] and data["notes"] == []
    assert not [c for c in data["cards"] if c["source"] == "gh:acme/widget"]


def test_a_project_that_is_gone_shows_the_error_not_old_cards(projects):
    look(projects)
    projects["acme/widget"] = RuntimeError("gh: Not Found (HTTP 404)")
    data = look(projects)
    assert data["errors"] == ["acme/widget: gh: Not Found (HTTP 404)"] and data["notes"] == []
    assert not [c for c in data["cards"] if c["source"] == "gh:acme/widget"]


def test_what_the_board_marks_on_a_card_does_not_stick_to_the_remembered_one(projects):
    look(projects)
    started = {("gh:acme/widget", 1): time.time()}
    assert next(c for c in board.board(list(projects), [], "factory-state", started)["cards"] if c["number"] == 1)["restarting"]
    projects["acme/widget"] = RuntimeError("gh: HTTP 503")
    card = next(c for c in look(projects)["cards"] if c["number"] == 1)
    assert card["stale"] and "restarting" not in card
