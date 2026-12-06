"""A run whose state could not be pushed: fewer pushes, no lost work, and restarts that are not the ticket's fault."""
import json
from types import SimpleNamespace

from conftest import sh
from factory import cli, context, orchestrator
from factory.context import Ctx, new_status
from factory.state import StatePushError


def ticket_ctx(product, n=1):
    return cli.make_ctx(SimpleNamespace(repo=str(product.repo), issue=n, issue_file=str(product.issue), budget=None), local=True)


def comments(product):
    path = product.run_dir / "comments.md"
    return path.read_text() if path.exists() else ""


class Store:
    """Counts the saves a run asks for."""

    def __init__(self):
        self.saves = []

    def save(self, message, progress=False):
        self.saves.append((message.split(": ", 1)[1], progress))


def running(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(context.time, "time", lambda: clock.now)
    ctx = Ctx(cfg={}, profile={}, repo=tmp_path, workdir=tmp_path, ticket=7, run_dir=tmp_path, status=new_status(7),
              store=Store())
    ctx.checkpoint("implementer")
    return ctx, clock


def test_new_lines_of_the_live_view_alone_are_pushed_rarely(tmp_path, monkeypatch):
    ctx, clock = running(tmp_path, monkeypatch)
    for second in range(1, 181):                 # a tool call every second for three minutes
        clock.now = 1000.0 + second
        ctx.publish()
    assert [s for s in ctx.store.saves] == [("progress: implementer", True)] * 3    # the start, then every 90 s


def test_a_change_of_the_tickets_place_is_pushed_sooner_but_not_at_once(tmp_path, monkeypatch):
    ctx, clock = running(tmp_path, monkeypatch)
    ctx.spend(0.30)                               # the cost the board shows moved
    clock.now += 10
    ctx.publish()
    assert len(ctx.store.saves) == 1              # ten seconds after the last push: not yet
    clock.now += 25
    ctx.publish()
    assert len(ctx.store.saves) == 2
    clock.now += 40                               # nothing changed since: the longer pause counts again
    ctx.publish()
    assert len(ctx.store.saves) == 2
    ctx.status["round"] = 2
    ctx.publish()
    assert len(ctx.store.saves) == 3
    ctx.publish(every=0)                          # asked for now: an event the board should show at once
    assert len(ctx.store.saves) == 4


def test_a_failed_progress_save_never_stops_the_work(tmp_path, monkeypatch, capsys):
    ctx, clock = running(tmp_path, monkeypatch)

    def lost(message, progress=False):
        raise StatePushError("could not push state to factory-state: rejected")
    ctx.store.save = lost
    ctx.checkpoint("reviewer")
    assert "could not publish progress" in capsys.readouterr().out and ctx.status["current"] == "reviewer"


# ---- the orchestrator ------------------------------------------------------------------

def stopped(product, **fields):
    assert cli.main(product.args) == 0
    status = product.status()
    status.update(fields)
    (product.run_dir / "status.json").write_text(json.dumps(status))


def test_a_stop_because_the_state_was_not_pushed_does_not_use_up_the_tickets_restarts(product, monkeypatch):
    stopped(product, phase="implement", auto_restarts=2,      # the ticket's own restarts are used up already
            stopped="could not push state to factory-state: ! [rejected] HEAD -> factory-state (fetch first)")
    monkeypatch.setattr(orchestrator, "_age_minutes", lambda ts: 999.0)
    ctx = ticket_ctx(product)
    done = orchestrator.sweep(ctx, lambda n: ticket_ctx(product, n))
    assert done["restarted"] == [1] and product.status()["auto_restarts"] == 2 and product.status()["state_restarts"] == 1
    assert "zählt nicht zu den automatischen Neustarts" in comments(product)
    for _ in range(orchestrator.STATE_RESTARTS):               # ... but not without end
        done = orchestrator.sweep(ctx, lambda n: ticket_ctx(product, n))
    assert done["left"] == [1] and product.status()["state_restarts"] == orchestrator.STATE_RESTARTS


def test_a_split_ticket_that_still_carries_a_stop_is_cleared_not_restarted(product):
    # The split made the parts, then the save failed: the ticket stayed among the stopped ones for good.
    stopped(product, phase="split", auto_restarts=2, stopped="could not push state to factory-state: cannot lock ref")
    done = orchestrator.sweep(ticket_ctx(product), lambda n: ticket_ctx(product, n))
    assert product.status()["stopped"] is None and product.status()["phase"] == "split"
    assert done["restarted"] == [] and done["left"] == [] and not (product.run_dir / "dispatched.jsonl").exists()
    assert [d["action"] for d in done["decisions"]] == ["saved"]
    assert orchestrator.sweep(ticket_ctx(product), lambda n: ticket_ctx(product, n))["decisions"] == []


def test_the_sweep_takes_in_the_state_a_run_left_on_its_rescue_branch(product, monkeypatch):
    stopped(product, phase="implement", stopped="unerwarteter Fehler im Steuerskript:\nGitError")
    monkeypatch.setattr(orchestrator, "_age_minutes", lambda ts: 999.0)
    ctx, opened = ticket_ctx(product), []
    ctx.store.unsaved_tickets = lambda: [1]

    def open_ticket(n):
        opened.append(n)
        return ticket_ctx(product, n)
    done = orchestrator.sweep(ctx, open_ticket)
    # Opening the ticket takes the state in. This sweep still read the older one, so it decides nothing about it.
    assert opened == [1] and done["restarted"] == []
    assert [(d["ticket"], d["action"]) for d in done["decisions"]] == [(1, "saved")]


# ---- the end of the job -------------------------------------------------------------------

def test_the_job_fails_only_when_the_state_is_neither_saved_nor_rescued(product, capsys):
    ctx = ticket_ctx(product)
    cli._STORES.clear()
    for how, code in (("saved", 0), ("rescued", 0), ("lost", 1)):
        cli._STORES.append((ctx, SimpleNamespace(settle=lambda how=how: how)))
        assert cli._settle() == code
    assert "the work of this run is done, but its state could not be saved" in capsys.readouterr().out
    assert comments(product).count("**Stand nicht gespeichert:**") == 1 and "zählt" in comments(product)
