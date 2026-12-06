"""A wave on several runners: one job per task (pipeline.distributed_workers).

Parallel workers (factory/workers.py) run in one job on one machine, which limits how wide a wave can be: CPU,
memory, a Unity licence. With the switch on, the work job does not run a wave itself. It hands it out:

1. hand_out: the ticket branch is pushed, the status names the wave (tasks, the commit they start from, the
   budget of each), and the run ends with the outcome "wave". The workflow starts one job per task.
2. work: each job checks out that commit in a worktree of its own, runs the implementer for its task, and pushes
   the result to a branch of its own (`<ticket branch>--<task>`). Everything it writes about the run (events,
   logs, the session) goes into its own folder on the state branch, `tickets/<n>/workers/<task>/`: jobs that
   run at the same time never write the same file.
3. collect: a last job puts the commits on the ticket branch in plan order, as a local wave does, takes the
   workers' events and logs into the ticket's own, and starts the run that goes on from there.

A task whose commit does not fit on the others, or whose job never reported, runs again in the ticket's own
folder in the next run, where it sees what the others built. A task whose worker failed stops the ticket; what
the others finished is kept. That is what a local wave does, too.
"""
from __future__ import annotations

import copy
import dataclasses
import json
import os
import shutil
import threading
from pathlib import Path

from . import checks, contracts, events, gitops, stations, warm, workers
from .agent import runtime_info
from .context import Ctx

OWN = {"status.json", "events.jsonl", "activity.jsonl", "dispatched.jsonl"}   # the ticket's own; a worker gets no copy


class Wave(Exception):
    """The wave was handed out to worker jobs; this run ends here."""


class WorkerFailed(stations.StationError):
    """A worker job reported a failure. Stops the ticket like a station that failed in the work job."""

    def __init__(self, text: str):
        RuntimeError.__init__(self, text)
        self.station, self.detail = "implementer", text


def runners_for(ctx: Ctx) -> int:
    """How many runners can take a worker job of this project."""
    capability = (ctx.profile.get("runtime") or {}).get("work") or ctx.cfg["runtime"]["jobs"]["work"]
    target = ctx.cfg["runtime"]["capabilities"][capability]
    if target["provider"] == "github-hosted":
        return 99   # GitHub starts a machine per job
    wanted_labels = {str(label).lower() for label in target["runs_on"]}
    try:
        online = [r for r in ctx.host.runners() if r.get("status") == "online"]
        return sum(1 for r in online if wanted_labels <= {str(label).lower() for label in r.get("labels") or []})
    except Exception as exc:
        # The list of runners needs a token with administration rights; the job's own token has none.
        # Then the project says how many it has.
        stated = int(ctx.cfg["pipeline"].get("worker_runners") or 0)
        print(f"[factory] runners not readable ({str(exc)[:120]}); pipeline.worker_runners says {stated}", flush=True)
        return stated


def wanted(ctx: Ctx) -> bool:
    """Whether this run hands a wave out instead of running it here. FACTORY_WAVE_JOBS is set by a workflow that
    has the worker jobs; a local run and an older workflow run the wave themselves."""
    if not ctx.cfg["pipeline"].get("distributed_workers") or os.environ.get("FACTORY_WAVE_JOBS") != "1":
        return False
    return bool(getattr(ctx.host, "remote", False)) and runners_for(ctx) >= 2


def _branch(ctx: Ctx, task: dict) -> str:
    return workers._folder(ctx, task)[1]


def hand_out(ctx: Ctx, wt: Path, wave: list[dict]) -> None:
    """Name the wave in the status and end this run: the workflow starts one job per task."""
    st = ctx.status
    ctx.host.push(wt, st["branch"])   # the jobs start from this commit, so it must be on the remote
    st["wave"] = {"tasks": [t["id"] for t in wave], "base": gitops.head(wt), "since": events.now(),
                  "share": round(ctx.budget_left() / len(wave), 4)}   # together they may spend what the ticket has left
    st["workers"] = [{"task": t["id"], "title": t["title"], "worktree": "eigener Runner", "branch": _branch(ctx, t)}
                     for t in wave]
    names = ", ".join(t["id"] for t in wave)
    ctx.emit("pipeline", "pipeline", outcome="parallel", detail=f"{names} gleichzeitig, jeder auf einem eigenen Runner")
    raise Wave()


# ---- one worker job --------------------------------------------------------------------

def _own_ctx(ctx: Ctx, task: dict) -> Ctx:
    """The worker's view of the ticket: the contract files to read, and a folder of its own to write to."""
    folder = ctx.run_dir / "workers" / task["id"]
    shutil.rmtree(folder, ignore_errors=True)   # what an earlier try of this task left
    folder.mkdir(parents=True)
    for path in ctx.run_dir.iterdir():
        if path.is_file() and path.name not in OWN:
            shutil.copy2(path, folder / path.name)
    return dataclasses.replace(ctx, run_dir=folder, status=copy.deepcopy(ctx.status), log_dir=None, seq=0,
                               lock=threading.RLock())


def work(ctx: Ctx, task_id: str) -> dict:
    """Run one task of the wave that is out, on this runner. Returns what it reports (also written as result.json)."""
    st = ctx.status
    wave = st.get("wave") or {}
    task = next((t for t in stations.load_plan(ctx)["tasks"] if t["id"] == task_id), None)
    if task is None or task_id not in (wave.get("tasks") or []):
        print(f"[factory] task {task_id} is not part of a wave that is out; nothing to do", flush=True)
        return {}
    path, branch = workers._folder(ctx, task)
    workers._remove(ctx, path, branch)
    if not gitops.git_ok(ctx.repo, "cat-file", "-e", wave["base"] + "^{commit}"):
        gitops.git_net(ctx.repo, "fetch", "--quiet", "origin", st["branch"])
    gitops.git(ctx.repo, "worktree", "add", "--quiet", "-b", branch, str(path), wave["base"])
    warm.seed(ctx.profile, ctx.repo, path)

    own = _own_ctx(ctx, task)
    where = runtime_info()
    result = {"task": task_id, "sha": None, "error": None, "spent_usd": 0.0, "runner": where.get("runner") or "",
              "host": where.get("host") or ""}
    # For the board while the job runs: which runner has this task. The result is written only at the end, and
    # the live view of the run follows in this folder as the agent works (Ctx.publish).
    (own.run_dir / "worker.json").write_text(json.dumps(
        {"task": task_id, "runner": result["runner"], "host": result["host"], "started": events.now()}) + "\n")
    own.save(f"worker {task_id} started", progress=True)
    try:
        stations.implement(own, path, task, budget_cap=float(wave.get("share") or 0) or None)
        checks.protect_paths(own, path)
        if gitops.commit_all(path, f"{task['id']}: {task['title']}\n\nTicket: #{ctx.ticket}", ctx.cfg["delivery"]["author"]):
            result["sha"] = gitops.head(path)
            ctx.host.push(path, branch)
    except (stations.StationError, stations.BudgetExceeded, contracts.ContractError, gitops.GitError, checks.DiskFull) as exc:
        result["error"] = "Budget des Tickets aufgebraucht" if isinstance(exc, stations.BudgetExceeded) else str(exc)[:500]
    finally:
        # The folder goes, the branch stays: on this machine until the wave is collected, and on the remote.
        gitops.git(ctx.repo, "worktree", "remove", "--force", str(path), check=False)
        gitops.git(ctx.repo, "worktree", "prune", check=False)
    result["spent_usd"] = round(own.status.get("spent_usd", 0.0) - st.get("spent_usd", 0.0), 4)
    (own.run_dir / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n")
    own.status["current"] = None
    own.save(f"worker {task_id} finished")
    return result


# ---- after the worker jobs -----------------------------------------------------------------

def _have(ctx: Ctx, sha: str, branch: str) -> bool:
    """Whether the worker's commit is here; fetched from its branch when not."""
    if not gitops.git_ok(ctx.repo, "cat-file", "-e", sha + "^{commit}") and getattr(ctx.host, "remote", False):
        gitops.git_net_try(ctx.repo, "fetch", "--quiet", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}")
    return gitops.git_ok(ctx.repo, "cat-file", "-e", sha + "^{commit}")


def _drop_branch(ctx: Ctx, branch: str) -> None:
    gitops.git(ctx.repo, "branch", "-D", branch, check=False)
    gitops.git(ctx.repo, "update-ref", "-d", f"refs/remotes/origin/{branch}", check=False)
    if getattr(ctx.host, "remote", False):
        gitops.git_net_try(ctx.repo, "push", "--quiet", "origin", f":refs/heads/{branch}")


def _move(src: Path, dst: Path, old: int, new: int) -> None:
    """A worker's log or session file of run `old` becomes the ticket's file of run `new`."""
    if not src.is_dir():
        return
    dst.mkdir(parents=True, exist_ok=True)
    for path in sorted(src.glob(f"{old:02d}-*")):
        shutil.move(str(path), str(dst / f"{new:02d}-{path.name.split('-', 1)[1]}"))


def _take_in(ctx: Ctx, tasks: list[str], results: dict) -> None:
    """Make the workers' records the ticket's own: events in the order they happened, logs and sessions under
    the ticket's run numbers, the live activity, each task's notes, and what the runs cost."""
    folders = [ctx.run_dir / "workers" / tid for tid in tasks if (ctx.run_dir / "workers" / tid).is_dir()]
    seen = sorted(((event, folder) for folder in folders for event in events.read(folder)), key=lambda pair: pair[0].get("ts", ""))
    with ctx.lock, open(ctx.run_dir / "events.jsonl", "a") as log:
        for event, folder in seen:
            if event.get("kind") == "agent" and event.get("seq"):
                new = ctx.next_seq(len(list(stations._log_dir(ctx).glob("*.md"))))
                _move(folder / "logs", stations._log_dir(ctx), int(event["seq"]), new)
                _move(folder / "sessions", ctx.run_dir / "sessions", int(event["seq"]), new)
                event["seq"] = new
            log.write(json.dumps(event, ensure_ascii=False) + "\n")
    for folder in folders:
        if (folder / "activity.jsonl").exists():
            with open(ctx.run_dir / "activity.jsonl", "a") as fh:
                fh.write((folder / "activity.jsonl").read_text())
        notes = folder / f"notes-{folder.name}.md"
        if notes.exists():
            shutil.copy2(notes, ctx.run_dir / notes.name)
        ctx.spend(float((results.get(folder.name) or {}).get("spent_usd") or 0.0))
        shutil.rmtree(folder, ignore_errors=True)
    shutil.rmtree(ctx.run_dir / "workers", ignore_errors=True)


def collect(ctx: Ctx, wt: Path) -> list[dict]:
    """Put the commits of the wave's workers on the ticket branch, in plan order. Returns the tasks that have
    to run again in the ticket's own folder. Raises when a worker failed, after everything else is kept."""
    st, author = ctx.status, ctx.cfg["delivery"]["author"]
    wave = st.get("wave") or {}
    ids = list(wave.get("tasks") or [])
    plan = {t["id"]: t for t in stations.load_plan(ctx)["tasks"]}
    results = {}
    for tid in ids:
        try:
            results[tid] = json.loads((ctx.run_dir / "workers" / tid / "result.json").read_text())
        except (OSError, ValueError):
            results[tid] = None   # the job was cut off, or never started
    _take_in(ctx, ids, results)

    merged, again, failed = [], [], []
    for tid in ids:
        task, result = plan.get(tid), results[tid]
        if task is None or tid in st["done_tasks"]:
            continue
        where = f" (Runner {result['runner']})" if result and result.get("runner") else ""
        if result is None:
            again.append(task)
            ctx.emit("pipeline", "pipeline", outcome="parallel_conflict",
                     detail=f"{tid} kam von seinem Runner nicht zurück und läuft noch einmal nacheinander")
        elif result.get("error"):
            failed.append(f"Arbeiter {tid}{where}: {result['error']}")
        elif not result.get("sha"):
            merged.append(task)   # the task changed nothing
        elif _have(ctx, result["sha"], _branch(ctx, task)) and gitops.cherry_pick(wt, result["sha"], author):
            merged.append(task)
        else:
            again.append(task)
            ctx.emit("pipeline", "pipeline", outcome="parallel_conflict",
                     detail=f"{tid} passte nicht auf die anderen Änderungen und läuft noch einmal nacheinander")
    for tid in ids:
        if tid in plan:
            _drop_branch(ctx, _branch(ctx, plan[tid]))
    if merged:   # which runner built what, for the board
        names = ", ".join(t["id"] + (f" (Runner {results[t['id']]['runner']})" if results[t["id"]].get("runner") else "")
                          for t in merged)
        ctx.emit("pipeline", "pipeline", outcome="parallel", detail=f"{names} eingesammelt")
    st["done_tasks"] += [t["id"] for t in merged]
    st["workers"] = []
    st["wave"] = {"again": [t["id"] for t in again]} if again else None
    if merged:
        ctx.host.push(wt, st["branch"])
    if failed:
        raise WorkerFailed("\n".join(failed))
    return again


def finish(ctx: Ctx, wt: Path) -> None:
    """At the start of the implement phase: what is left of a wave that ran on other runners. Collects it when
    no job did (the collecting job broke off), then runs the tasks that have to run again, one after the other."""
    wave = ctx.status.get("wave")
    if not wave:
        return
    if wave.get("tasks"):
        again = collect(ctx, wt)
    else:
        plan = {t["id"]: t for t in stations.load_plan(ctx)["tasks"]}
        again = [plan[tid] for tid in wave.get("again") or [] if tid in plan and tid not in ctx.status["done_tasks"]]
    for task in again:
        stations.implement(ctx, wt, task)
        checks.protect_paths(ctx, wt)
        if gitops.commit_all(wt, f"{task['id']}: {task['title']}\n\nTicket: #{ctx.ticket}", ctx.cfg["delivery"]["author"]):
            ctx.host.push(wt, ctx.status["branch"])
        ctx.status["done_tasks"].append(task["id"])
    ctx.status["wave"] = None
