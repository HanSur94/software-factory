"""Maintenance runs: stations that are not tied to a ticket and still change code and open pull requests (the
security station, factory/security.py).

A ticket has its issue, its plan and its pipeline. A maintenance run has none of these, so it gets a small run of its
own, built from what tickets and the PR fixer already use. One run (start/finish) may open several pull requests, one
per change (change()):

1. a worktree on `<prefix>maint-<name>-<YYYYMMDD>[-n]` from the current base, one branch per pull request;
2. the station works there with write access (stations.run_station, readonly=False);
3. the guard: protected paths (limits.protected_paths) are restored; a station limited to some paths gets everything
   else restored too; a change to a file that an open pull request or a running ticket works on is not pushed (it
   waits for the next run);
4. the project's checks (checks.run_all) must pass. On a failure the station gets the logs, up to `check_rounds`
   times; otherwise nothing is pushed and the change is recorded as failed;
5. the reviewer station reviews the diff. Blocking findings go back to the station once, and the checks run again;
6. host.push (with FACTORY_PUSH_TOKEN where it is set) and host.open_pr. In review mode the pull request gets the PR
   agent's hold label (pr_agent.hold_label): the PR agent reviews it like any other pull request but leaves the merge
   to the owner, who removes the label to let it go. In auto mode the PR agent merges it once its gate passes.

The branch carries no ticket number, so pragent.factory_ticket() is None and the PR agent's sweep takes the pull
request like a person's. Everything a run does is recorded under maint/<name>/<run>/ on the state branch: its events
(with the cost, so they count against limits.daily_budget_usd), run.json for the board, and the sessions of its
agents, unless the run keeps them off the branch (private=True: a security run on a public repository).

The order, the rounds and the budget are decided here, never by an agent.
"""
from __future__ import annotations

import copy
import fnmatch
import json
import secrets
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from . import checks, contracts, gitops, stations
from .agent import redact
from .context import Ctx, new_status

KEEP_RUNS = 30            # runs kept per station on the state branch
RECORD = "run.json"       # in a run's folder: what the board shows
PUBLIC = ("events.jsonl", "status.json", RECORD)   # what a private run copies to the state branch


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(when: datetime | None = None) -> str:
    return (when or _now()).strftime("%Y-%m-%dT%H:%M:%SZ")


def root(store) -> Path:
    """The maintenance folder on the state branch, next to tickets/ and prs/."""
    return Path(store.tickets_dir()).parent / "maint"


def station_dir(store, name: str) -> Path:
    d = root(store) / name
    d.mkdir(parents=True, exist_ok=True)
    return d


def read_json(path: Path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def write_json(path: Path, data) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n")


def runs(store, name: str) -> list[dict]:
    """The records of a station's runs, newest first."""
    d = root(store) / name / "runs"
    if not d.is_dir():
        return []
    found = [read_json(r / RECORD) for r in sorted(d.iterdir(), reverse=True) if r.is_dir()]
    return [r for r in found if isinstance(r, dict)]


def inside(path: str, allowed) -> bool:
    """Whether a path lies under one of the allowed entries: a folder ends with "/", anything else is a file name or a
    pattern (fnmatch)."""
    for entry in allowed or ():
        entry = str(entry)
        if entry.endswith("/") and path.startswith(entry):
            return True
        if path == entry or fnmatch.fnmatch(path, entry):
            return True
    return False


@dataclass
class Run:
    """One maintenance run: its context (budget, events, sessions) and its record."""
    ctx: Ctx
    name: str
    state_dir: Path          # maint/<name>/runs/<id> on the state branch
    private: bool = False    # the sessions stay on the runner, only PUBLIC goes to the state branch
    record: dict = field(default_factory=dict)

    @property
    def id(self) -> str:
        return self.record["run"]

    def spent(self) -> float:
        return round(max(float(self.ctx.status.get("spent_usd") or 0.0) - float(self.ctx.status.get("budget_base") or 0.0), 0.0), 4)


def start(base_ctx: Ctx, name: str, budget_usd: float, trigger: str, *, private: bool = False, **record) -> Run:
    """Open a run: its folder on the state branch, its own budget, and a record that says it is running."""
    run_id = _now().strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(2)
    state_dir = station_dir(base_ctx.store, name) / "runs" / run_id
    state_dir.mkdir(parents=True, exist_ok=True)
    run_dir = (Path(base_ctx.workdir) / "maint-private" / name / run_id) if private else state_dir
    run_dir.mkdir(parents=True, exist_ok=True)
    cfg = copy.deepcopy(base_ctx.cfg)
    cfg["limits"]["budget_usd_per_ticket"] = float(budget_usd)
    status = new_status(0)
    status["phase"] = "implement"
    ctx = Ctx(cfg=cfg, profile=base_ctx.profile, repo=base_ctx.repo, workdir=base_ctx.workdir, ticket=0,
              run_dir=run_dir, status=status, host=base_ctx.host, store=base_ctx.store, base_ref=base_ctx.base_ref,
              base_branch=base_ctx.base_branch)
    run = Run(ctx=ctx, name=name, state_dir=state_dir, private=private,
              record={"schema": "maint-run/1", "station": name, "run": run_id, "trigger": trigger, "started": _iso(),
                      "ended": None, "outcome": "running", "spent_usd": 0.0, "budget_usd": float(budget_usd),
                      "changes": [], "notes": [], **record})
    ctx.emit(name, "pipeline", outcome="started", detail=trigger[:300])
    _publish(run)
    _save(run, f"maint {name}: started ({trigger})"[:120])
    return run


def note(run: Run, text: str) -> None:
    """A line for the board and the run's record (a skipped scanner, a held finding)."""
    if text and text not in run.record["notes"]:
        run.record["notes"].append(redact(text)[:400])


def finish(run: Run, outcome: str, detail: str = "", **more) -> dict:
    """Close the run: its outcome and cost into run.json, old runs pruned, the state saved."""
    run.record.update(outcome=outcome, detail=redact(detail)[:600] if detail else None, ended=_iso(),
                      spent_usd=run.spent(), **more)
    run.ctx.emit(run.name, "pipeline", outcome=f"run_{outcome}", detail=(detail or None) and redact(detail)[:300])
    _publish(run)
    runs_dir = run.state_dir.parent
    for old in sorted(d for d in runs_dir.iterdir() if d.is_dir())[:-KEEP_RUNS]:
        shutil.rmtree(old, ignore_errors=True)
    _save(run, f"maint {run.name}: {outcome}")
    return run.record


def _publish(run: Run) -> None:
    """run.json on the state branch; a private run copies its events and status beside it."""
    run.record["spent_usd"] = run.spent()
    write_json(run.ctx.run_dir / RECORD, run.record)
    if run.private:
        for name in PUBLIC:
            src = run.ctx.run_dir / name
            if src.exists():
                shutil.copyfile(src, run.state_dir / name)


def _save(run: Run, message: str) -> None:
    try:
        run.ctx.save(message)
        if run.private:   # ctx.save wrote status.json into the private folder: the board needs the copy
            _publish(run)
            run.ctx.store.save(message)
    except Exception as exc:   # a run's record must never stop its work; the next save takes it along
        print(f"[factory] maintenance {run.name}: could not save the state: {exc}", flush=True)


# ---- one change: branch, station, guard, checks, review, pull request -------------------------------------------

def branch_name(ctx: Ctx, name: str, today: datetime | None = None) -> str:
    """factory/maint-<name>-<YYYYMMDD>, with -2, -3 ... when that branch exists already here or on the remote."""
    stem = f"{ctx.cfg['delivery']['branch_prefix']}maint-{name}-{(today or _now()):%Y%m%d}"
    for n in range(1, 100):
        candidate = stem if n == 1 else f"{stem}-{n}"
        if gitops.git_ok(ctx.repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{candidate}"):
            continue
        if getattr(ctx.host, "remote", False) and gitops.remote_has_branch(ctx.repo, candidate):
            continue
        return candidate
    raise gitops.GitError(f"no free branch name for {stem}")


def guard(ctx: Ctx, wt: Path, base: str, allowed=None) -> list[str]:
    """Undo what the station may not change: the protected paths, and with `allowed` everything outside it."""
    protected = tuple(ctx.cfg["limits"].get("protected_paths") or [])
    bad = [f for f in gitops.changed_files(wt, base)
           if (protected and f.startswith(protected)) or (allowed is not None and not inside(f, allowed))]
    for path in bad:
        if gitops.git_ok(wt, "cat-file", "-e", f"{base}:{path}"):
            gitops.git(wt, "checkout", base, "--", path)
        else:
            gitops.git(wt, "rm", "-rf", "--quiet", "--cached", "--ignore-unmatch", path, check=False)
            target = wt / path
            if target.is_file() or target.is_symlink():
                target.unlink()
    if bad:
        ctx.emit("guard", "guard", outcome="reverted", detail="not allowed here: " + ", ".join(bad)[:300])
    return bad


def failed_checks(ctx: Ctx, wt: Path) -> list:
    """The project's checks on the change; the failed ones. No checks in the profile: nothing fails."""
    if not (ctx.profile or {}).get("checks"):
        return []
    results = checks.run_all(ctx, wt)
    failed = [r for r in results if not r.ok]
    ctx.emit("checks", "verdict", outcome="fail" if failed else "pass", detail=", ".join(r.name for r in failed) or None)
    return failed


def _checks_feedback(failed: list, problems: list | None = None) -> str:
    text = ""
    if failed:
        text = ("### The project's checks fail on your change\n\nRead each log, find the first real error and fix its "
                "cause. Do not weaken, skip or delete a test or a check to get to green.\n\n"
                + "\n".join(f"- {r.name} (exit code {r.code}): log at {r.log}" for r in failed))
    if problems:
        text += ("\n\n" if text else "") + "### The factory's own check finds problems in your change\n\n" + \
            "\n".join(f"- {p}" for p in problems[:50])
    return text


def _review_feedback(review: dict) -> str:
    points = "\n".join(f"- {f.get('file') or ''}{':' + str(f['line']) if f.get('line') else ''} {f['text']}".replace("-  ", "- ")
                       for f in review.get("blocking") or []) or "- The reviewer asked for changes without naming them."
    return ("### The reviewer's blocking points on your change\n\nTake up every point and fix its cause. Where a point "
            "is wrong, leave the code and say why in your notes.\n\n" + points)


def _commit(ctx: Ctx, wt: Path, base: str, message: str, allowed) -> list[str]:
    reverted = guard(ctx, wt, base, allowed)
    gitops.commit_all(wt, message, ctx.cfg["delivery"]["author"])
    return reverted


def _number(url: str | None) -> int | None:
    tail = str(url or "").rstrip("/").rsplit("/", 1)[-1]
    return int(tail) if tail.isdigit() else None


def merge_note(ctx: Ctx, merge: str) -> str:
    """The pull request's line about who merges it."""
    from . import pragent
    conf = pragent.settings(ctx.cfg)
    if merge == "auto" and conf["mode"] == "merge":
        return ctx.t("gh.maint.merge.auto")
    if merge == "auto":
        return ctx.t("gh.maint.merge.auto_off", mode=conf["mode"])
    return ctx.t("gh.maint.merge.review", label=conf["hold_label"])


def change(run: Run, slug: str, work: Callable, describe: Callable, *, merge: str = "review", allowed=None,
           avoid=(), check_rounds: int = 2, review: bool = True, sensitive: bool = False, purpose: str = "",
           labels=(), extra: Callable | None = None) -> dict:
    """One change of a run, from branch to pull request. Returns its entry in the run's record.

    work(ctx, wt, feedback) runs the station in the worktree: feedback is None the first time, then the checks' logs
    or the reviewer's points. It returns what the station reported (anything describe() can read).
    describe(result) gives the pull request's title and body.
    extra(wt) is a check of the station's own besides the project's (the docs station's link check): the problems it
    returns go back to the station like red checks do.
    outcome: opened, nothing (the station changed nothing it may), conflict (it changed a file in `avoid`),
    failed (checks red after every round, or a station broke), budget (the run's money is used up)."""
    ctx = run.ctx
    entry = {"slug": slug, "branch": None, "outcome": None, "pr": None, "number": None, "files": [], "detail": None,
             "started": _iso(), "merge": merge}
    before = run.spent()
    wt = Path(ctx.workdir) / f"maint-{run.name}-{run.id}-{slug}"
    branch = None
    try:
        branch = branch_name(ctx, run.name)
        entry["branch"] = branch
        if wt.exists():
            gitops.git(ctx.repo, "worktree", "remove", "--force", str(wt), check=False)
            shutil.rmtree(wt, ignore_errors=True)
        gitops.git(ctx.repo, "worktree", "prune")
        gitops.git(ctx.repo, "worktree", "add", "--quiet", "-b", branch, str(wt), ctx.base_ref)
        base = gitops.head(wt)
        ctx.status.update(branch=branch, base_branch=ctx.base_branch, base_sha=base, worktree=str(wt), rework_rounds=0,
                          round=1)
        ctx.checkpoint(run.name)

        result = work(ctx, wt, None)
        reverted = _commit(ctx, wt, base, f"{run.name}: {slug}", allowed)
        if reverted:
            note(run, ctx.t("gh.maint.reverted", paths=", ".join(reverted)[:200]))
        files = gitops.changed_files(wt, base)
        entry["files"] = files
        if not files:
            entry.update(outcome="nothing", detail="the station changed nothing it may change")
            return entry
        busy = sorted(set(files) & set(avoid or ()))
        if busy:
            entry.update(outcome="conflict", detail="needs files an open pull request or a running ticket works on: "
                         + ", ".join(busy)[:300])
            return entry

        rounds = 0
        while True:
            failed = failed_checks(ctx, wt)
            problems = extra(wt) if extra else []
            if not failed and not problems:
                break
            if rounds >= check_rounds:
                entry.update(outcome="failed", detail="checks still red: " + ", ".join(
                    [r.name for r in failed] + ([f"{len(problems)} problem(s): {problems[0]}"] if problems else []))[:300])
                return entry
            rounds += 1
            ctx.status["rework_rounds"], ctx.status["round"] = rounds, rounds + 1
            result = work(ctx, wt, _checks_feedback(failed, problems)) or result
            _commit(ctx, wt, base, f"{run.name}: {slug}, checks round {rounds}", allowed)

        verdict = None
        if review and ctx.mode("review") != "off":
            verdict = _review(ctx, wt, run, slug, purpose, sensitive)
            if verdict.get("verdict") == "changes":
                ctx.status["round"] = ctx.status.get("round", 1) + 1
                result = work(ctx, wt, _review_feedback(verdict)) or result
                _commit(ctx, wt, base, f"{run.name}: {slug}, review points", allowed)
                failed = failed_checks(ctx, wt)
                problems = extra(wt) if extra else []
                if failed or problems:
                    entry.update(outcome="failed", detail=("checks red after the review's points: "
                                 + ", ".join([r.name for r in failed] + problems[:3]))[:300])
                    return entry
        files = gitops.changed_files(wt, base)
        entry["files"] = files
        if not files:
            entry.update(outcome="nothing", detail="nothing left after the review's points")
            return entry
        busy = sorted(set(files) & set(avoid or ()))
        if busy:
            entry.update(outcome="conflict", detail="needs files an open pull request or a running ticket works on: "
                         + ", ".join(busy)[:300])
            return entry

        title, body = describe(result)
        body = redact(body).rstrip() + "\n\n" + _review_line(ctx, verdict) + "\n\n" + merge_note(ctx, merge) + \
            "\n\n" + ctx.t("gh.maint.footer", station=run.name, run=run.id, usd=f"{run.spent():.2f}")
        ctx.host.push(wt, branch)
        url = ctx.host.open_pr(branch, ctx.base_branch, redact(title)[:200], body)
        number = _number(url)
        entry.update(outcome="opened", pr=url, number=number)
        add = list(labels or ())
        if merge != "auto":
            from . import pragent
            add.append(pragent.settings(ctx.cfg)["hold_label"])
        if number and add:
            try:
                ctx.host.labels_on(number, add=add)
            except Exception as exc:   # the pull request stands; without the label the owner still sees the note
                note(run, f"labels {', '.join(add)} not set on #{number}: {str(exc)[:150]}")
        if getattr(ctx.host, "remote", False) and hasattr(ctx.host, "approve_waiting_runs"):
            from . import deliver
            try:
                deliver._start_project_checks(ctx, branch)   # a push with the job token starts no workflow by itself
            except Exception as exc:
                print(f"[factory] {branch}: the project's checks could not be started: {exc}", flush=True)
        return entry
    except stations.BudgetExceeded:
        entry.update(outcome="budget", detail="the run's budget is used up")
        return entry
    except (stations.StationError, contracts.ContractError, gitops.GitError, RuntimeError, OSError) as exc:
        entry.update(outcome="failed", detail=redact(str(exc))[:300])
        return entry
    finally:
        entry["spent_usd"] = round(run.spent() - before, 4)
        entry["ended"] = _iso()
        if wt.exists():
            gitops.git(ctx.repo, "worktree", "remove", "--force", str(wt), check=False)
        if branch and entry.get("outcome") != "opened":
            gitops.git(ctx.repo, "branch", "-D", branch, check=False)
        run.record["changes"].append(entry)
        ctx.emit(run.name, "pipeline", outcome=f"change_{entry['outcome']}",
                 detail=f"{slug}: {entry.get('pr') or entry.get('detail') or ''}"[:300])
        _publish(run)
        _save(run, f"maint {run.name}: {slug} {entry['outcome']}")


def _review(ctx: Ctx, wt: Path, run: Run, slug: str, purpose: str, sensitive: bool) -> dict:
    """The reviewer station on the change. It reads a ticket and a plan: a maintenance run writes both from its
    purpose, so the reviewer judges the change by what the station was asked to do."""
    ticket = {"schema": "ticket/1", "id": 0, "title": f"{run.name}: {slug}", "status": "ready",
              "mandate": purpose or f"Maintenance run of the {run.name} station.",
              "acceptance": ["The project's checks pass.", "The change does what the mandate says and nothing else."],
              "size": "S", "sensitive": bool(sensitive)}
    (ctx.run_dir / "ticket.json").write_text(json.dumps(ticket, ensure_ascii=False, indent=1) + "\n")
    (ctx.run_dir / "plan.md").write_text(
        f"# Maintenance run: {run.name}\n\nNo planner ran: this change comes from the {run.name} station, which is not "
        f"tied to a ticket. What it was asked to do is the ticket's mandate.\n\n{purpose}\n")
    result = stations.review(ctx, wt, ticket)
    ctx.emit("review", "verdict", outcome=result["verdict"], detail=f"{len(result['blocking'])} blocking")
    return result


def _review_line(ctx: Ctx, verdict: dict | None) -> str:
    if verdict is None:
        return ctx.t("gh.maint.review.off")
    if verdict.get("verdict") == "changes":
        return ctx.t("gh.maint.review.taken_up", n=len(verdict.get("blocking") or []))
    return ctx.t("gh.maint.review.approved")


# ---- the board ------------------------------------------------------------------------------------------------------

LABEL = {"security": "Sicherheit", "docs": "Doku"}   # the board is German for now (CONTRIBUTING: the board is not translated yet)


def decisions(record: dict) -> list[dict]:
    """A run as the orchestrator's records show it on the board: each pull request it opened, each change it held
    back, and one line with the outcome, the findings and the cost."""
    name = record.get("station") or ""
    label = LABEL.get(name, name)
    out = []
    for c in record.get("changes") or []:
        if c.get("outcome") == "opened":
            out.append({"ticket": c.get("number") or 0, "action": "maint", "station": name, "url": c.get("pr"),
                        "why": f"{label}: Pull Request geöffnet ({c.get('slug')}, {float(c.get('spent_usd') or 0):.2f} $)"})
        elif c.get("outcome") in ("failed", "conflict", "budget"):
            out.append({"ticket": 0, "action": "maint", "station": name,
                        "why": f"{label}: {c.get('slug')} nicht gepusht ({c.get('outcome')}: {c.get('detail') or ''})"[:300]})
    found = record.get("findings") or []
    counts = {}
    for f in found:
        counts[f.get("state")] = counts.get(f.get("state"), 0) + 1
    seen = ", ".join(f"{n} {state}" for state, n in sorted(counts.items(), key=lambda kv: str(kv[0]))) or "keine Funde"
    out.append({"ticket": 0, "action": "maint", "station": name,
                "why": f"{label}: Lauf {record.get('outcome')} ({seen}; {float(record.get('spent_usd') or 0):.2f} $)"[:300]})
    return out


# ---- starting a run from the sweep ---------------------------------------------------------------------------------

def dispatch(ctx: Ctx, task: str, run_now: Callable | None = None) -> str:
    """Start a maintenance task as a run of the project's factory.yml (input `maintenance`), so the sweep does not
    wait for it. When factory.yml has no such input yet, run_now(task) does it inside the sweep."""
    try:
        ctx.host.run_workflow(ctx.host.caller_workflow(), ctx.host.default_branch(), {"maintenance": task})
        return "dispatched"
    except Exception as exc:
        if run_now is None:
            return f"not started: {str(exc)[:150]}"
        try:
            run_now(task)
            return "inline"
        except Exception as inner:   # one run that failed must not stop the sweep
            return f"failed: {str(inner)[:150]}"


def busy_files(ctx: Ctx) -> list[str]:
    """Files that open pull requests change and that running tickets plan to change: a maintenance run leaves them
    alone, so it does not conflict with work in flight."""
    from . import orchestrator
    found: set[str] = set()
    host = ctx.host
    try:
        for pr in host.open_pulls() if hasattr(host, "open_pulls") else []:
            found |= set(host.pr_files(pr["number"]))
    except Exception as exc:   # without the list the run may conflict, which the PR agent's fix rounds can repair
        print(f"[factory] maintenance: the files of open pull requests could not be read: {exc}", flush=True)
    for d in Path(ctx.store.tickets_dir()).glob("*"):
        status = read_json(d / "status.json") or {}
        if status.get("phase") not in orchestrator.ACTIVE_PHASES:
            continue
        try:
            plan = contracts.read_frontmatter(d / "plan.md", "plan")[0]
        except (contracts.ContractError, OSError):
            continue
        for task in plan.get("tasks") or []:
            found |= set(task.get("files") or [])
    return sorted(found)
