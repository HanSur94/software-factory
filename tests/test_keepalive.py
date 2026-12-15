"""The board starts the orchestrator when GitHub drops its schedule (factory/keepalive.py)."""
import subprocess

import pytest

from conftest import own_sleep
from factory import board, keepalive

NOW = 1_795_000_000.0


def _tick(state, last_run_minutes_ago, answer="ok"):
    started = []
    found = keepalive.tick(["o/game"], state, NOW, 40, last=lambda repo: NOW - last_run_minutes_ago * 60,
                           start=lambda repo: started.append(repo) or answer)
    return found, started


def test_a_recent_scheduled_run_needs_no_help():
    assert _tick({}, 10) == ([], [])


def test_a_dropped_schedule_is_replaced_once():
    state = {}
    assert _tick(state, 300) == (["o/game"], ["o/game"])
    assert _tick(state, 300) == ([], [])          # started here a moment ago


def test_a_workflow_without_the_input_is_left_alone():
    state = {}
    assert _tick(state, 300, answer="unsupported") == ([], ["o/game"])
    assert _tick(state, 300) == ([], [])          # not asked again


# ---- the map after a merge -------------------------------------------------------------------------------------

def _map_tick(state, status, answer="ok"):
    started = []
    found = keepalive.map_tick(["o/game"], state, NOW, lambda repo: status, start=lambda repo: started.append(repo) or answer)
    return found, started


def test_a_merge_past_the_map_starts_the_orchestrator_once():
    state = {}
    moved = {"enabled": True, "head": "a" * 40, "tried": "a" * 40, "base_head": "b" * 40}
    assert _map_tick(state, moved) == (["o/game"], ["o/game"])
    assert state["o/game"]["kicked"] == NOW          # counts as a run for the schedule's stand-in too
    assert _map_tick(state, moved) == ([], [])       # the same commit is not asked for twice
    assert _map_tick(state, {**moved, "base_head": "c" * 40}) == (["o/game"], ["o/game"])   # the next merge is


def test_a_project_without_a_map_yet_gets_its_first_one():
    assert _map_tick({}, {"enabled": True, "head": "", "tried": "", "base_head": "b" * 40}) == (["o/game"], ["o/game"])


def test_a_current_map_a_failed_try_and_a_switched_off_map_start_nothing():
    head = "b" * 40
    assert _map_tick({}, {"enabled": True, "head": head, "base_head": head}) == ([], [])
    assert _map_tick({}, {"enabled": True, "head": "a" * 40, "tried": head, "base_head": head}) == ([], [])   # the sweep retries itself
    assert _map_tick({}, {"enabled": False, "head": "a" * 40, "base_head": head}) == ([], [])
    assert _map_tick({}, {"enabled": True, "head": "a" * 40, "base_head": ""}) == ([], [])   # GitHub did not answer
    assert _map_tick({"o/game": {"kicked": 0.0, "paused": True}}, {"enabled": True, "head": "", "base_head": head}) == ([], [])


# ---- GitHub's hiccups ------------------------------------------------------------------------------------------
# netloom, Dec 2026: "could not create workflow dispatch event: HTTP 500" and "error connecting to api.github.com"
# left a project without its orchestrator until the next loop.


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


DISPATCH_500 = (1, "", "could not create workflow dispatch event: HTTP 500 (https://api.github.com/repos/o/game/"
                       "actions/workflows/1/dispatches)")
NO_DNS = (1, "", "error connecting to api.github.com\ncheck your internet connection or https://githubstatus.com")
OK = (0, "", "")


@pytest.mark.parametrize("refused", [DISPATCH_500, NO_DNS])
def test_a_start_github_did_not_take_is_sent_again_with_a_growing_wait(monkeypatch, refused):
    gh = Gh(monkeypatch, refused, refused, OK)
    assert keepalive.kick("o/game", waits=keepalive.LOOP_WAITS) == "ok"
    assert len(gh.calls) == 3 and gh.waits == list(keepalive.LOOP_WAITS[:2])


def test_a_start_that_keeps_failing_gives_up_with_the_error(monkeypatch):
    gh = Gh(monkeypatch, DISPATCH_500)
    assert "HTTP 500" in keepalive.kick("o/game", waits=keepalive.LOOP_WAITS)
    assert len(gh.calls) == len(keepalive.LOOP_WAITS) + 1


@pytest.mark.parametrize("answer", ["timeout", (1, "", "read tcp: connection reset by peer")])
def test_a_start_github_may_have_taken_is_not_sent_twice(monkeypatch, answer):
    """No answer in time, or a connection lost after the request went out: the orchestrator may be running."""
    gh = Gh(monkeypatch, answer, OK)
    assert keepalive.kick("o/game", waits=keepalive.LOOP_WAITS) != "ok"
    assert len(gh.calls) == 1 and gh.waits == []


def test_an_old_workflow_is_not_asked_again(monkeypatch):
    gh = Gh(monkeypatch, (1, "", "could not create workflow dispatch event: HTTP 422: Unexpected inputs provided"))
    assert keepalive.kick("o/game", waits=keepalive.LOOP_WAITS) == "unsupported"
    assert len(gh.calls) == 1


def test_the_last_run_is_read_again_after_a_hiccup(monkeypatch):
    gh = Gh(monkeypatch, NO_DNS, (0, '{"workflow_runs": [{"created_at": "2026-12-14T10:00:00Z"}]}', ""))
    assert keepalive.last_orchestration("o/game", waits=keepalive.LOOP_WAITS) == 1797242400.0
    assert len(gh.calls) == 2 and gh.waits == [keepalive.LOOP_WAITS[0]]


def test_the_loop_waits_longer_than_a_page(monkeypatch):
    """The loop's look and start use LOOP_WAITS; the board's own button (kick without waits) keeps GH_WAITS."""
    gh = Gh(monkeypatch, (0, '{"workflow_runs": []}', ""), DISPATCH_500, OK)
    assert keepalive.tick(["o/game"], {}, NOW, 40) == ["o/game"]
    assert gh.waits == [keepalive.LOOP_WAITS[0]]
    gh = Gh(monkeypatch, DISPATCH_500, OK)
    assert keepalive.kick("o/game") == "ok" and gh.waits == [board.GH_WAITS[0]]
