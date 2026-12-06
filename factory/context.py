"""What one run of the factory knows about its ticket."""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import contracts, events, i18n

# How often a running ticket pushes its progress. Every push moves the state branch for all tickets, and with a
# dozen of them a push every 15 seconds each made saves lose their race (factory/state.py).
PROGRESS_EVERY = 30.0    # the ticket's place changed: station, round, task, workers, cost
ACTIVITY_EVERY = 90.0    # only the live view has new lines


def new_status(ticket: int) -> dict:
    return {
        "schema": "status/1", "ticket": ticket, "phase": "intake", "round": 1,
        "branch": None, "base_branch": None, "base_sha": None, "waiting": None, "stopped": None,
        "spent_usd": 0.0, "budget_base": 0.0, "plan_rounds": 0, "rework_rounds": 0,
        "plan_approved": False, "plan_feedback": None, "done_tasks": [], "notes": [], "pr": None,
        "current": None, "run_urls": [], "workers": [],
    }


@dataclass
class Ctx:
    cfg: dict
    profile: dict
    repo: Path          # the product checkout
    workdir: Path       # scratch space: worktrees, state checkout, plugin cache
    ticket: int
    run_dir: Path       # this ticket's contract files
    status: dict
    host: Any = None    # ticket system and code host (GitHub or local files)
    store: Any = None   # where run_dir is persisted
    base_ref: str = "HEAD"
    base_branch: str | None = None
    log_dir: Path | None = None
    feedback: str | None = None
    published: float = 0.0   # when progress was last published
    shown: tuple = ()        # the ticket's place as it was published last (see _place)
    # Workers of one ticket run at the same time and share the status, the event log and the state checkout.
    lock: threading.RLock = field(default_factory=threading.RLock, repr=False, compare=False)
    seq: int = 0             # number of the last agent run, for its log and session file
    started: float = field(default_factory=time.time)   # when this run began: see pipeline.max_run_minutes

    @property
    def lang(self) -> str:
        """The language of what the factory writes for people on issues and pull requests (ui.language)."""
        return i18n.lang_of(self.cfg)

    def t(self, key: str, **values) -> str:
        return i18n.t(self.lang, key, **values)

    def tn(self, key: str, n: int, **values) -> str:
        return i18n.tn(self.lang, key, n, **values)

    def mode(self, station: str) -> str:
        return self.cfg["pipeline"]["modes"].get(station, "gate")

    def label(self, key: str) -> str:
        return self.cfg["human"]["labels"][key]

    def spend(self, usd: float) -> None:
        with self.lock:
            self.status["spent_usd"] = round(self.status.get("spent_usd", 0.0) + usd, 4)

    def next_seq(self, taken: int) -> int:
        """Number for the next agent run. `taken` is how many runs already left a log behind."""
        with self.lock:
            self.seq = max(self.seq, taken) + 1
            return self.seq

    def budget_left(self) -> float:
        limit = float(self.cfg["limits"]["budget_usd_per_ticket"])
        used = self.status.get("spent_usd", 0.0) - self.status.get("budget_base", 0.0)
        return max(0.0, round(limit - used, 4))

    def emit(self, station: str, kind: str, **fields) -> None:
        with self.lock:
            events.emit(self.run_dir, self.ticket, station, kind, round=self.status.get("round", 1), **fields)

    def note(self, text: str) -> None:
        with self.lock:
            if text not in self.status["notes"]:
                self.status["notes"].append(text)

    def _place(self) -> tuple:
        """What the board shows as the ticket's place: a change of it is worth a push sooner than new lines of
        the live view. The cost counts in steps of ten cents."""
        st = self.status
        log = self.run_dir / "events.jsonl"
        return (st.get("phase"), st.get("current"), st.get("round"), len(st.get("done_tasks") or []),
                tuple((w.get("task"), w.get("station")) for w in st.get("workers") or []),
                round(float(st.get("spent_usd") or 0.0), 1), log.stat().st_size if log.exists() else 0)

    def checkpoint(self, station: str | None) -> None:
        """Publish where the ticket is right now, so the board can show the running station.
        Progress reporting must never stop the work, so a failed save is only logged."""
        with self.lock:
            self.status["current"] = station
            self.published, self.shown = time.time(), self._place()
            try:
                self.save(f"progress: {station or 'idle'}", progress=True)
            except Exception as exc:
                print(f"[factory] could not publish progress: {exc}", flush=True)

    def publish(self, every: float | None = None) -> None:
        """Publish progress while a station runs: when the ticket's place changed, at most every PROGRESS_EVERY
        seconds; when only the live view grew, every ACTIVITY_EVERY. `every` sets the pause itself (0: now)."""
        with self.lock:
            if every is None:
                every = PROGRESS_EVERY if self._place() != self.shown else ACTIVITY_EVERY
            if time.time() - self.published >= every:
                self.checkpoint(self.status.get("current"))

    def save(self, message: str, progress: bool = False) -> None:
        """Write the status and push the state. A save that is not progress is one the ticket depends on: the
        store keeps trying far longer and, when the push still does not land, keeps the state on the ticket's
        rescue branch instead of failing the run (BranchState.save)."""
        with self.lock:
            contracts.write_json(self.run_dir / "status.json", self.status, "status")
            if self.store is not None:
                self.store.save(f"#{self.ticket}: {message}", **({"progress": True} if progress else {}))
