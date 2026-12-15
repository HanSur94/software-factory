"""Keep the orchestrator going when GitHub drops its scheduled runs.

The orchestrator (orchestrate.yml) is started by a cron schedule in the product's factory.yml.
GitHub runs schedules on a best-effort basis and drops many of them: on one busy project,
a schedule of every 30 minutes ran three times in one day. Waiting tickets then waited for
hours with free slots.

The board runs on the owner's machine all day, so it steps in: when a connected project's
orchestrator has not run for longer than board.keepalive_minutes, the board starts it with
workflow_dispatch (input orchestrate=true). A product workflow without that input answers
"Unexpected inputs"; such a project is skipped, its other runs are not touched.

The same loop keeps a project's map (factory/floormap.py) fresh: the orchestrator's sweep redraws it once the
base branch has moved, but the sweep only comes with the schedule. So when the board sees that the base branch is
past the map (a pull request was merged), it starts the orchestrator right away, once per commit.
"""
from __future__ import annotations

import json
import subprocess
import threading
import time
from datetime import datetime

WORKFLOW = "factory.yml"
# Seconds before each further try in the background loop. GitHub's hiccups (a 500 on a dispatch, a name that did
# not resolve) pass within a minute; the loop itself only comes back after five, and nobody waits for it.
LOOP_WAITS = (5.0, 15.0, 45.0)


def _gh(*args: str, retry: str = "read", waits: tuple | None = None) -> subprocess.CompletedProcess:
    """gh through the board's helper, which tries again after a temporary error (board.gh). The board imports this
    module, so the import waits until a call: by then both are loaded."""
    from . import board
    return board.gh(*args, retry=retry, waits=waits)


def _epoch(ts: str) -> float:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()


def last_orchestration(repo: str, waits: tuple | None = None) -> float:
    """When the orchestrator last started: the latest scheduled run of the factory workflow."""
    proc = _gh("api", f"repos/{repo}/actions/workflows/{WORKFLOW}/runs?event=schedule&per_page=1", waits=waits)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip()[-200:])
    runs = json.loads(proc.stdout).get("workflow_runs") or []
    return _epoch(runs[0]["created_at"]) if runs else 0.0


def kick(repo: str, waits: tuple | None = None) -> str:
    """Start the orchestrator of this project. 'ok', 'unsupported' (old workflow) or the error. A start is tried
    again only when GitHub clearly did not take it (a 5xx, no connection): after a timeout it may have, and a
    second start would run the orchestrator twice."""
    proc = _gh("workflow", "run", WORKFLOW, "--repo", repo, "-f", "orchestrate=true", retry="unsent", waits=waits)
    if proc.returncode == 0:
        return "ok"
    return "unsupported" if "nexpected input" in proc.stderr else proc.stderr.strip()[-200:]


MAINTENANCE_TASKS = ("docs:cleanup", "security:full")   # what the board may start by hand


def start_maintenance(repo: str, task: str) -> str:
    """Start one maintenance task of this project (input `maintenance` of factory.yml). 'ok', 'unsupported' (a
    factory.yml without that input) or the error."""
    if task not in MAINTENANCE_TASKS:
        return f"unknown task {task!r}"
    proc = _gh("workflow", "run", WORKFLOW, "--repo", repo, "-f", f"maintenance={task}", retry="unsent")
    if proc.returncode == 0:
        return "ok"
    return "unsupported" if "nexpected input" in proc.stderr else proc.stderr.strip()[-200:]


def _loop_last(repo: str) -> float:
    return last_orchestration(repo, waits=LOOP_WAITS)


def _loop_kick(repo: str) -> str:
    return kick(repo, waits=LOOP_WAITS)


def tick(repos: list[str], state: dict, now: float, minutes: float, *, last=_loop_last, start=_loop_kick) -> list[str]:
    """Start the orchestrator of every project whose last run, scheduled or started here, is too old."""
    started = []
    for repo in repos:
        if state.get(repo, {}).get("unsupported") or state.get(repo, {}).get("paused"):
            continue   # an old workflow, or a project stopped on the board: nothing to start
        seen = state.setdefault(repo, {"kicked": 0.0})
        try:
            ran = max(last(repo), seen["kicked"])
        except Exception as exc:
            print(f"[factory] keepalive {repo}: {exc}", flush=True)
            continue
        if now - ran < minutes * 60:
            continue
        result = start(repo)
        if result == "ok":
            seen["kicked"] = now
            started.append(repo)
            print(f"[factory] {repo}: Orchestrator angestoßen (GitHub hat den Zeitplan ausgelassen)", flush=True)
        elif result == "unsupported":
            seen["unsupported"] = True
            print(f"[factory] {repo}: factory.yml kennt orchestrate=true nicht, kein Ersatz für den Zeitplan", flush=True)
        elif "disabled workflow" in result:
            seen["paused"] = True   # switched off on the board or on GitHub: wait until it is switched on again
            print(f"[factory] {repo}: Factory-Workflow ist ausgeschaltet, der Orchestrator wird nicht angestoßen", flush=True)
        else:
            print(f"[factory] keepalive {repo}: {result}", flush=True)
    return started


def map_tick(repos: list[str], state: dict, now: float, status, *, start=_loop_kick) -> list[str]:
    """Start the orchestrator of every project whose base branch has moved past its map, once per commit.

    status(repo) is the board's view of the map (board.Maps.status): enabled, head (the commit the map shows),
    tried (the commit the last attempt was for) and base_head (where the base branch stands now)."""
    started = []
    for repo in repos:
        seen = state.setdefault(repo, {"kicked": 0.0})
        if seen.get("unsupported") or seen.get("paused"):
            continue
        try:
            s = status(repo) or {}
        except Exception as exc:
            print(f"[factory] keepalive {repo}: map: {exc}", flush=True)
            continue
        head = s.get("base_head")
        # tried: a sweep was at this commit already and failed; it tries again on its own after map.every_minutes.
        if not s.get("enabled") or not head or head in (s.get("head"), s.get("tried"), seen.get("map_asked")):
            continue
        result = start(repo)
        if result == "ok":
            seen["kicked"], seen["map_asked"] = now, head
            started.append(repo)
            print(f"[factory] {repo}: Orchestrator angestoßen (Basis-Branch ist weiter als die Karte: {head[:8]})", flush=True)
        elif result == "unsupported":
            seen["unsupported"] = True
        elif "disabled workflow" in result:
            seen["paused"] = True
        else:
            print(f"[factory] keepalive {repo}: map: {result}", flush=True)
    return started


# What the board did per project: when it last started the orchestrator. The board page shows it.
STATE: dict = {}
MINUTES = 40.0   # board.keepalive_minutes, set when the board starts


def start(repos: list[str], conf: dict, map_status=None) -> None:
    """Check every few minutes for as long as the board runs. board.keepalive_minutes: 0 turns the stand-in for
    the schedule off; with map_status (board.Maps.status) the maps are still kept fresh after merges."""
    global MINUTES
    minutes = MINUTES = float(conf.get("keepalive_minutes", 40))
    if not repos or not (minutes or map_status):
        return
    def loop():
        turn = 0
        while True:
            try:
                if minutes and turn % 3 == 0:   # the schedule every five minutes, the maps every 100 seconds
                    tick(repos, STATE, time.time(), minutes)
                if map_status:
                    map_tick(repos, STATE, time.time(), map_status)
            except Exception as exc:   # a failed look must not end the loop
                print(f"[factory] keepalive: {exc}", flush=True)
            turn += 1
            time.sleep(100)

    threading.Thread(target=loop, name="factory-keepalive", daemon=True).start()
