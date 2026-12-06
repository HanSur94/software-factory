"""A ticket whose run died before it saved anything has no status.json: the sweep over the state branch never saw
it, so it was never restarted and never shown as stuck."""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from factory import board, cli, hosts, orchestrator


def ago(minutes):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


def ticket_ctx(product, n=1):
    return cli.make_ctx(SimpleNamespace(repo=str(product.repo), issue=n, issue_file=str(product.issue), budget=None), local=True)


@pytest.fixture
def github(product, monkeypatch):
    """What GitHub knows: the open issues per label and the unfinished runs."""
    world = SimpleNamespace(issues={}, runs=[])
    monkeypatch.setattr(hosts.LocalHost, "open_issues", lambda self, label: world.issues.get(label, []))
    monkeypatch.setattr(hosts.LocalHost, "active_runs", lambda self: world.runs)
    world.sweep = lambda: orchestrator.sweep(ticket_ctx(product), lambda n: ticket_ctx(product, n))
    world.folder = lambda n: product.work / "state" / "tickets" / str(n)
    world.status = lambda n: json.loads((world.folder(n) / "status.json").read_text())
    world.dispatched = lambda n: [json.loads(line) for line in (world.folder(n) / "dispatched.jsonl").read_text().splitlines()] \
        if (world.folder(n) / "dispatched.jsonl").exists() else []
    return world


def labelled(number, minutes):
    return {"number": number, "created_at": ago(minutes + 60), "updated_at": ago(minutes)}


def test_a_labelled_ticket_that_never_saved_a_status_is_restarted_after_the_grace_period(product, github):
    github.issues = {"factory:go": [labelled(5, 45)]}
    done = github.sweep()
    assert done["restarted"] == [5] and github.dispatched(5) == [{"issue": 5}]
    assert done["decisions"] == [{"ticket": 5, "action": "restarted",
                                  "why": "kein Status: Lauf starb vor dem ersten Speichern (Neustart 1 von 2)"}]
    assert github.status(5)["auto_restarts"] == 1 and github.status(5)["phase"] == "intake"
    assert "keinen gespeicherten Stand" in (github.folder(5) / "comments.md").read_text()
    assert github.sweep()["restarted"] == []                 # its restart is fresh: give the new run its time


def test_it_is_restarted_at_most_as_often_as_the_limit_allows_then_shown_as_stopped(product, github, monkeypatch):
    github.issues = {"factory:running": [labelled(5, 45)]}
    monkeypatch.setattr(orchestrator, "_age_minutes", lambda ts: 999.0)      # every look is long after the last
    monkeypatch.setattr(orchestrator, "RUN_STARTS_WITHIN", -5)
    assert [github.sweep()["restarted"] for _ in range(2)] == [[5], [5]]
    done = github.sweep()
    assert done["restarted"] == [] and done["left"] == [5] and len(github.dispatched(5)) == 2
    assert github.status(5)["stopped"] == "kein Status: Lauf starb vor dem ersten Speichern"
    assert github.sweep()["decisions"] == []                  # said once: it is the owner's now
    files = {name: (github.folder(5) / name).read_text() for name in ("status.json", "events.jsonl")}
    card = board.card("me/product", 5, files, {"title": "Add a thing", "url": "", "labels": ["factory:needs-human"]}, None)
    assert card["column"] == "stopped" and card["detail"] == "kein Status: Lauf starb vor dem ersten Speichern"


def test_a_ticket_that_is_running_right_now_is_not_touched(product, github):
    github.issues = {"factory:go": [labelled(5, 45)]}
    github.runs = [{"id": "77", "created_at": ago(44)}]       # started right after the label: it may be this ticket's
    assert github.sweep()["decisions"] == [] and not github.folder(5).exists()
    github.runs = [{"id": "78", "created_at": ago(3)}]        # some other ticket's run, started much later
    assert github.sweep()["restarted"] == [5]


def test_a_ticket_that_was_only_just_labelled_gets_its_grace_period(product, github):
    github.issues = {"factory:go": [labelled(5, 4)]}
    assert github.sweep()["decisions"] == [] and not github.folder(5).exists()


def test_a_folder_without_a_status_and_without_a_labelled_issue_is_left_alone(product, github):
    github.folder(8).mkdir(parents=True)
    (github.folder(8) / "activity.jsonl").write_text("{}\n")
    done = github.sweep()
    assert done["decisions"] == [] and done["checked"] == 0 and not (github.folder(8) / "status.json").exists()


def test_a_ticket_whose_runs_saved_state_stays_with_the_usual_rules(product, github):
    assert cli.main(product.args) == 0                         # ticket 1 ran and was delivered
    github.issues = {"factory:go": [labelled(1, 45)]}          # a stray label on it
    before = github.status(1)
    assert github.sweep()["restarted"] == [] and github.status(1) == before


def test_an_aborted_ticket_is_never_started_again(product, github):
    github.issues = {"factory:go": [labelled(5, 45)], "factory:aborted": [labelled(5, 45)]}
    assert github.sweep()["decisions"] == []
