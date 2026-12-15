"""The orchestrator: looks after every ticket of a project, so the owner does not have to.

Two halves. The gate (slot_reason, start_queued) runs inside every ticket run: a ticket
starts only while there is a free slot (limits.max_parallel_tickets) and money left for
the day (limits.daily_budget_usd); otherwise it waits with the label factory:queued, and
every run that ends hands its slot to the oldest waiting ticket. The sweep (sweep) runs on
a schedule in the project's caller workflow and repairs what no event reports:

- a ticket whose run broke off (a runner that died, a cancelled run) is started again;
- a ticket stopped by a fault of the machinery rather than of the work is started again;
- a ticket whose issue carries a factory label but whose run died before it saved anything (no
  status.json on the state branch) is started again, too;
- a delivered ticket whose CI result never arrived is handled as if it had (a branch
  older than the CI relay, a lost dispatch);
- a delivered ticket whose pull request GitHub reports as conflicting with its base goes back
  for one round: the base is merged in, the conflict resolved, checks and judge run again
  (once per commit of the base, at most delivery.max_conflict_rounds times, and only while a
  slot and money for the day are free); a conflict that is still there on a base it already took
  in, or that GitHub's update-branch refused, is handed on as merge_held for the PR agent's fix
  round or the owner, and its merge is not tried again;
- a delivered pull request that is only behind its base is brought up to date by GitHub, and a
  merge GitHub refused for now (merge_waiting) is tried again, with a growing pause between the
  tries (delivery.merge_retry); after hold_after refusals for the same reason on the same base it
  is held for the PR agent or the owner. A deliver that merges starts a sweep at once, so the
  others need not wait for the schedule;
- waiting tickets get the slots that are free.

Restarts are counted per ticket (orchestrator.max_auto_restarts); after that a ticket
stays stopped for the owner. A stop because the state could not be pushed is the factory's own
contention, not the ticket's: it has a count of its own (STATE_RESTARTS). A ticket whose last run
left its state on a rescue branch (BranchState.save) gets that state taken in first.
"""
from __future__ import annotations

import json
import os
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path

from . import events

# A stop with one of these in its reason was the machinery, not the work: worth one more try.
INFRASTRUCTURE = ("unerwarteter Fehler im Steuerskript", "could not push state", "GitError", "HostError",
                  "timed out", "Connection reset", "rate limit", "502", "503", "zu wenig freier Speicher")
STATE_PUSH = "could not push state"   # BranchState.save: the race for the state branch, lost every time
STATE_RESTARTS = 5                    # restarts after such a stop; they do not use up max_auto_restarts
ACTIVE_PHASES = ("intake", "plan", "plan_check", "implement", "checks", "rework_judge", "rework_ci", "rework_human", "rework_pr",
                 "rework_base", "judge")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _age_minutes(ts: str | None) -> float:
    if not ts:
        return float("inf")
    return (_now() - datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)).total_seconds() / 60


def _work_dirs(tickets_dir: Path):
    """Every folder on the state branch that holds events of paid work: the tickets, the pull requests the PR
    agent reviewed (prs/N next to tickets/) and the runs of the maintenance stations (maint/<station>/runs/<run>,
    factory/maintenance.py). All draw on the same daily budget."""
    root = Path(tickets_dir)
    yield from (d for d in root.glob("*") if d.is_dir())
    yield from (d for d in (root.parent / "prs").glob("*") if d.is_dir())
    yield from (d for d in (root.parent / "maint").glob("*/runs/*") if d.is_dir())


def spent_today(tickets_dir: Path) -> float:
    """What the project spent today (UTC) on tickets and on reviews of pull requests, from the events on the state
    branch."""
    today, total = _now().strftime("%Y-%m-%d"), 0.0
    for d in _work_dirs(tickets_dir):
        for e in events.read(d):
            if str(e.get("ts", "")).startswith(today):
                total += float(e.get("cost_usd") or 0.0)
    return round(total, 4)


def tokens_today(tickets_dir: Path) -> int:
    """Every token the project's agents used today (UTC): with a subscription, the measure that counts."""
    today, total = _now().strftime("%Y-%m-%d"), 0
    for d in _work_dirs(tickets_dir):
        for e in events.read(d):
            if str(e.get("ts", "")).startswith(today):
                total += sum(int(v or 0) for v in (e.get("tokens") or {}).values())
    return total


def slot_reason(ctx) -> str | None:
    """Why this ticket may not start now; None when it may."""
    limits = ctx.cfg["limits"]
    daily, wip = float(limits.get("daily_budget_usd") or 0), int(limits.get("max_parallel_tickets") or 0)
    if daily:
        spent = spent_today(ctx.store.tickets_dir())
        if spent >= daily:
            return ctx.t("gh.queue.daily", daily=f"{daily:.2f}", spent=f"{spent:.2f}")
    if wip:
        running = [i for i in ctx.host.open_issues(ctx.label("running")) if i["number"] != ctx.ticket]
        if len(running) >= wip:
            return ctx.t("gh.queue.full", n=wip)
    return None


def queue(ctx, reason: str) -> str:
    st, host, L = ctx.status, ctx.host, ctx.label
    first = not st.get("queued")
    st["queued"] = reason
    host.labels(add=[L("queued")], remove=[L("go"), L("running")])
    if first:
        host.comment(ctx.t("gh.queue.comment", reason=reason))
    ctx.emit("pipeline", "pipeline", outcome="queued", detail=reason[:200])
    ctx.save("queued")
    return "queued"


def start_queued(ctx, decisions: list | None = None) -> list[int]:
    """Hand free slots to the oldest waiting tickets. Called when a run ends and by the sweep.

    decisions, when given, gets one entry per ticket started, with why it could start."""
    limits, host, L = ctx.cfg["limits"], ctx.host, ctx.label
    waiting = [i["number"] for i in host.open_issues(L("queued"))]
    if not waiting:
        return []
    daily, wip = float(limits.get("daily_budget_usd") or 0), int(limits.get("max_parallel_tickets") or 0)
    if daily and spent_today(ctx.store.tickets_dir()) >= daily:
        return []
    free = len(waiting)
    if wip:
        free = max(0, wip - len(host.open_issues(L("running"))))
    started = waiting[:free]
    taken = len(host.open_issues(L("running"))) if wip else 0
    for i, number in enumerate(started):
        host.dispatch(number)
        print(f"[factory] #{number} gets a free slot", flush=True)
        if decisions is not None:
            decisions.append({"ticket": number, "action": "started",
                              "why": f"Platz frei ({taken + i + 1} von {wip})" if wip else "kein Platzlimit"})
    return started


def _run_ids(status: dict) -> set:
    """The ids of the workflow runs a ticket names as its own."""
    return {u.rstrip("/").rsplit("/", 1)[-1] for u in status.get("run_urls") or []}


def _claimed_runs(ctx) -> set:
    """Every run id some ticket names as its own."""
    out: set = set()
    for d in Path(ctx.store.tickets_dir()).glob("*"):
        try:
            if d.is_dir() and d.name.isdigit():
                out |= _run_ids(json.loads((d / "status.json").read_text()))
        except (OSError, ValueError):
            continue
    return out


NOT_A_TICKET = {"pull_request", "pull_request_target", "schedule", "workflow_run"}   # events that never start a ticket


def _stuck(status: dict, last_ts: str | None, labels: set, active: list[dict], stale: int, running_label: str,
           claimed: frozenset | set = frozenset()) -> bool:
    """Its run broke off: it says it is at work, but no run of the workflow is."""
    if status.get("stopped") or status.get("waiting") or status.get("queued"):
        return False
    if status.get("phase") not in ACTIVE_PHASES or running_label not in labels:
        return False
    if _age_minutes(last_ts) < stale:
        return False
    mine = _run_ids(status)
    if any(r["id"] in mine for r in active):
        return False
    # A run that has not written its URL yet could be this ticket's: decide next time. That holds only for a run
    # that can be a ticket's at all: not one another ticket names as its own (`claimed`), not one an event started
    # that never starts a ticket (a pull request, the schedule), and not one that has been going for `stale`
    # minutes without naming this ticket. Without these limits a busy repository always had some newer run, and
    # a ticket that broke off was never restarted.
    return not any(r["id"] not in claimed and r.get("event") not in NOT_A_TICKET
                   and (r["created_at"] or "") >= (last_ts or "") and _age_minutes(r["created_at"]) < stale
                   for r in active)


def _infrastructure(status: dict) -> bool:
    reason = str(status.get("stopped") or "")
    return bool(reason) and any(mark in reason for mark in INFRASTRUCTURE)


def _slots(ctx) -> int:
    return int(ctx.cfg["limits"].get("max_parallel_tickets") or 0)


def _room(ctx, running: int) -> list:
    """[why nothing may start now or None, how many tickets may still start or None for no limit]: the same rules
    as slot_reason, counted once for the whole sweep."""
    daily = float(ctx.cfg["limits"].get("daily_budget_usd") or 0)
    if daily:
        spent = spent_today(ctx.store.tickets_dir())
        if spent >= daily:
            return [f"das Tagesbudget von {daily:.2f} $ ist verbraucht ({spent:.2f} $)", 0]
    wip = _slots(ctx)
    if not wip:
        return [None, None]
    free = wip - running
    return [None if free > 0 else f"alle {wip} Plätze sind belegt", max(0, free)]


def _rework_conflict(ctx, ticket_ctx, number: int, status: dict, room: list, done: dict, decisions: list) -> bool:
    """A delivered pull request GitHub cannot merge because its base changed the same lines: send it back for one
    round (deliver.base_conflict). Once per commit of the base; a conflict that is still there on the same base is
    handed on as merge_held (deliver.conflict_stays), so the PR agent's fix round or the owner takes it instead of
    the merge being tried again and again. True when the sweep is done with the pull request for now."""
    from . import deliver

    branch = status.get("base_branch")
    base = ctx.host.branch_head(branch) if branch else None
    if not base:
        return False
    if base == status.get("conflict_base"):
        if deliver.conflict_stays(ticket_ctx(number), base) == "held":
            done["left"].append(number)
            decisions.append({"ticket": number, "action": "left",
                              "why": f"Merge-Konflikt mit {branch} besteht nach einer Runde auf {base[:7]} weiter: "
                                     "bleibt für den PR-Agenten oder dich, kein weiterer Merge-Versuch"})
        return True
    if room[0] is not None:
        decisions.append({"ticket": number, "action": "left", "why": f"Merge-Konflikt mit {branch}, aber {room[0]}"})
        return False
    if deliver.base_conflict(ticket_ctx(number), base) != "rework":
        return False
    if room[1] is not None:
        room[1] -= 1
        if room[1] <= 0:
            room[0] = f"alle {_slots(ctx)} Plätze sind belegt"
    done["conflicts"].append(number)
    decisions.append({"ticket": number, "action": "restarted",
                      "why": f"Merge-Konflikt mit {branch}: arbeitet {base[:7]} ein, danach prüfen Checks und Richter neu"})
    return True


NEVER_SAVED = "kein Status: Lauf starb vor dem ersten Speichern"
STARTS = ("go", "running", "waiting", "rework")   # labels that say a ticket is the factory's to work on
RUN_STARTS_WITHIN = 10                              # minutes after its issue changed in which a run may be the ticket's


def _never_ran(evs: list[dict]) -> bool:
    """No run of the ticket has written an event: there are none, or only the orchestrator's restarts."""
    return not any(e.get("outcome") != "auto_restart" for e in evs)


def _unstarted(ctx, ticket_ctx, aborted: set, active: list[dict], stale: int, limit: int, done: dict,
               decisions: list) -> int:
    """Tickets the loop over the state branch cannot see: the issue carries a factory label, but no run ever
    saved a status (the run died first), or only the orchestrator has written about it. After the grace period,
    and when no run is at work that could be the ticket's, it is started again, as often as the restart limit
    allows; after that it is stopped with the reason, for the owner. Returns how many it looked at."""
    host, L = ctx.host, ctx.label
    tickets = Path(ctx.store.tickets_dir())
    labelled: dict[int, dict] = {}
    for key in STARTS:
        if key in ctx.cfg["human"]["labels"]:
            for issue in host.open_issues(L(key)):
                labelled.setdefault(issue["number"], issue)
    looked = 0
    for number, issue in sorted(labelled.items()):
        if number in aborted or number in done["restarted"] or number in done["left"]:
            continue
        folder = tickets / str(number)
        evs = events.read(folder) if folder.is_dir() else []
        saved = (folder / "status.json").exists()
        if saved and not _never_ran(evs):
            continue   # a run of the ticket has written state: the loop over the state branch looks after it
        if saved and json.loads((folder / "status.json").read_text()).get("stopped"):
            continue   # left for the owner already
        looked += 1
        changed = issue.get("updated_at") or issue.get("created_at")
        last = max(filter(None, [changed, evs[-1]["ts"] if evs else None]), default=None)
        if _age_minutes(last) < stale:
            continue   # a run that was just asked for needs a while before it saves
        if any(-1 <= _age_minutes(changed) - _age_minutes(r["created_at"]) <= RUN_STARTS_WITHIN for r in active):
            continue   # a run started right after the issue changed and is not finished: it may be this ticket's
        t = ticket_ctx(number)
        if t.status.get("auto_restarts", 0) >= limit:
            t.status["stopped"], t.status["current"] = t.t("gh.orch.never_saved"), None
            t.host.comment(t.t("gh.orch.never_saved.stopped", limit=limit, why=t.t("gh.orch.never_saved"), go=L("go")))
            t.host.labels(add=[L("needs_human")], remove=[L("running"), L("go")])
            t.emit("pipeline", "pipeline", outcome="stopped", detail=NEVER_SAVED)
            t.save("stopped: no run ever saved a status")
            done["left"].append(number)
            decisions.append({"ticket": number, "action": "left",
                              "why": f"{NEVER_SAVED}; hatte schon {limit} automatische Neustarts: bleibt für dich"})
            continue
        t.status["auto_restarts"] = t.status.get("auto_restarts", 0) + 1
        nth = f"Neustart {t.status['auto_restarts']} von {limit}"
        t.host.comment(t.t("gh.orch.never_saved.restart", why=t.t("gh.orch.never_saved"), n=t.status["auto_restarts"], limit=limit))
        t.emit("pipeline", "pipeline", outcome="auto_restart", detail=NEVER_SAVED)
        t.save("restarted by the orchestrator: no status yet")
        t.host.dispatch(number)
        done["restarted"].append(number)
        decisions.append({"ticket": number, "action": "restarted", "why": f"{NEVER_SAVED} ({nth})"})
    return looked


def sweep(ctx, ticket_ctx) -> dict:
    """One look at every ticket. ticket_ctx(number) gives the context of one ticket to act on it."""
    from . import deliver

    cfg, host, L = ctx.cfg, ctx.host, ctx.label
    limit = int((cfg.get("orchestrator") or {}).get("max_auto_restarts", 2))
    stale = int((cfg.get("orchestrator") or {}).get("stale_minutes", 20))
    active = host.active_runs()
    claimed = _claimed_runs(ctx)
    running = {i["number"] for i in host.open_issues(L("running"))}
    aborted = {i["number"] for i in host.open_issues(L("aborted"))} if "aborted" in cfg["human"]["labels"] else set()
    done: dict[str, list] = {"restarted": [], "ci": [], "conflicts": [], "started": [], "left": []}
    decisions: list[dict] = []   # what the sweep did, and why: shown on the board
    from . import aftermerge
    aftermerge.sweep(ctx, ticket_ctx, done, decisions)   # a merge that turned the base red; the merge queue
    room = _room(ctx, len(running))   # slots a conflicted pull request may take in this sweep
    heads: dict[str, str | None] = {}   # the newest commit of each base branch, asked once per sweep

    def due(status: dict) -> bool:
        """Whether a merge GitHub refused may be tried again now (deliver.retry_due: a growing pause)."""
        if not (status.get("merge_retry") or {}).get("next"):
            return True
        branch = status.get("base_branch") or host.default_branch()
        if branch not in heads:
            heads[branch] = host.branch_head(branch)
        return deliver.retry_due(status, heads[branch])

    checked = 0
    taken_over = set()
    for number in ctx.store.unsaved_tickets():
        # A run could not push its last state and left it on the ticket's rescue branch. Opening the ticket takes
        # it in; this sweep's own checkout still shows the older state, so the ticket is judged by the next one.
        try:
            ticket_ctx(number)
        except Exception as exc:
            print(f"[factory] #{number}: could not take over its unsaved state: {exc}", flush=True)
            continue
        taken_over.add(number)
        decisions.append({"ticket": number, "action": "saved",
                          "why": "Stand eines Laufs nachgetragen, der ihn nicht speichern konnte"})
    for d in sorted(Path(ctx.store.tickets_dir()).glob("*")):
        if not (d.is_dir() and d.name.isdigit() and (d / "status.json").exists()):
            continue
        number, status = int(d.name), json.loads((d / "status.json").read_text())
        if number in aborted or number in taken_over:
            continue   # aborted by hand: no restart, no CI follow-up, no merge
        if status.get("phase") == "split" and status.get("stopped"):
            # A split ticket is built by its parts. A stop it still carries (a save that failed right after the
            # split) only keeps it among the stopped tickets: clear it, there is nothing to start again.
            t = ticket_ctx(number)
            t.status["stopped"] = None
            t.host.labels(add=[L("split")], remove=[L("running"), L("needs_human")])
            t.save("split ticket: stop cleared, its parts do the work")
            checked += 1
            decisions.append({"ticket": number, "action": "saved",
                              "why": "aufgeteiltes Ticket: der Halt war überholt, die Teil-Tickets arbeiten"})
            continue
        evs = events.read(d)
        last_ts = evs[-1]["ts"] if evs else None
        if _never_ran(evs) and not status.get("stopped"):
            continue   # only the orchestrator has written about it so far: _unstarted looks after it
        checked += 1
        labels = {L("running")} if number in running else set()

        just_restarted = bool(evs) and evs[-1].get("outcome") == "auto_restart" and _age_minutes(last_ts) < stale
        if not just_restarted and (_stuck(status, last_ts, labels, active, stale, L("running"),
                                          claimed - _run_ids(status)) or
                                   (status.get("stopped") and _infrastructure(status))):
            t = ticket_ctx(number)
            # The factory's own contention is not the ticket's fault: it does not use up the ticket's restarts.
            own = STATE_PUSH in str(t.status.get("stopped") or "")
            count, most = ("state_restarts", STATE_RESTARTS) if own else ("auto_restarts", limit)
            if t.status.get(count, 0) >= most:
                done["left"].append(number)
                decisions.append({"ticket": number, "action": "left",
                                  "why": f"hängt, hatte aber schon {most} automatische Neustarts: bleibt für dich"})
                continue
            t.status[count] = t.status.get(count, 0) + 1
            why = t.t("gh.orch.was.unsaved") if own else t.t("gh.orch.was.machinery") if t.status.get("stopped") else \
                t.t("gh.orch.was.idle", minutes=int(_age_minutes(last_ts)))
            nth = f"Neustart {t.status[count]} von {most}" + (", zählt nicht zu den automatischen Neustarts" if own else "")
            t.host.comment(t.t("gh.orch.restart.own" if own else "gh.orch.restart", why=why, n=t.status[count], most=most))
            t.emit("pipeline", "pipeline", outcome="auto_restart", detail=why)
            t.save("restarted by the orchestrator")
            t.host.dispatch(number)
            done["restarted"].append(number)
            decisions.append({"ticket": number, "action": "restarted", "why": f"{why} ({nth})"})

        elif status.get("phase") == "delivered" and str(status.get("pr") or "").startswith("http"):
            pr = host.pull_request(status["pr"]) or {}
            sha = pr.get("head")
            if not sha:
                continue
            # GitHub reports a conflict, or refused to bring this head up to date because of one (deliver.update_base)
            conflicted = pr.get("conflict") or status.get("update_conflict") == sha
            if conflicted and _rework_conflict(ctx, ticket_ctx, number, status, room, done, decisions):
                continue   # sent back (a CI result of the old head no longer counts), or handed on: no merge retry
            hold = deliver.last_hold(evs)
            # unknown: GitHub has not worked out yet whether it can merge; the next sweep asks again
            may_merge = cfg["delivery"].get("auto_merge") and (hold or ("",))[0] != "merge_held" \
                and pr.get("merge_state") != "unknown"
            seen = " ".join(str(e.get("detail", "")) for e in evs if e.get("station") == "ci")
            state = host.checks_state(sha)
            # Pending with nothing reporting on the commit at all: in a project with CI its checks have not started
            # yet. In a project without CI none ever will, so there is nothing to wait for.
            # Without allow_without_ci the delivery has already held the pull request and said why.
            no_ci = state == "pending" and status.get("project_ci") == "none" \
                and (cfg["delivery"].get("auto_merge_rules") or {}).get("allow_without_ci") and not host.check_states(sha)
            if may_merge and pr.get("merge_state") == "behind" and state != "red":
                # The branch protection wants the newest base before a merge: no need to wait for checks that would
                # have to run again on the updated branch anyway.
                updated = deliver.update_base(ticket_ctx(number), sha) if due(status) else "later"
                if updated == "updated":
                    done["ci"].append((number, "updated"))
                    decisions.append({"ticket": number, "action": "ci", "why": f"Branch hinter {status.get('base_branch')}: "
                                      "GitHub arbeitet den neuen Stand ein, die Checks laufen neu"})
                elif updated == "conflict" and not conflicted:   # not asked again: resolved, or handed on
                    _rework_conflict(ctx, ticket_ctx, number, status, room, done, decisions)
            elif state == "pending" and status.get("branch") and getattr(host, "waiting_workflows", lambda s: [])(sha):
                # A push of the factory left the project's workflows waiting for an approval and nobody released
                # them (GitHub listed them late, or the push came from a step that releases nothing).
                released = host.approve_waiting_runs(status["branch"], sha, wait_s=0)
                if released:
                    t = ticket_ctx(number)
                    t.emit("pipeline", "pipeline", outcome="checks_released", detail=", ".join(sorted(set(released))))
                    t.save("held checks released by the orchestrator")
                    done["ci"].append((number, "released"))
                    decisions.append({"ticket": number, "action": "ci", "why": "Checks warteten auf Freigabe: freigegeben ("
                                      + ", ".join(sorted(set(released))) + ")"})
            elif state == "red":
                failed = host.failed_check(sha)
                if failed and host.run_url(failed[1]) not in seen:   # each red run is acted on once
                    outcome = deliver.ci_result(ticket_ctx(number), failed[0], "failure", failed[1], sha)
                    done["ci"].append((number, outcome))
                    decisions.append({"ticket": number, "action": "ci",
                                      "why": f"CI-Ergebnis nachgeholt: {failed[0]} rot, {outcome}"})
            elif no_ci and may_merge:   # GitHub refused at delivery (branch behind, mergeability unknown): try again
                if due(status) and deliver.retry_merge(ticket_ctx(number)) == "merged":
                    done["ci"].append((number, "merged"))
                    decisions.append({"ticket": number, "action": "ci",
                                      "why": "gemergt ohne CI des Projekts: nur die Prüfungen der Factory (allow_without_ci)"})
            elif state == "green" and may_merge and hold:   # GitHub refused for now: try again, with a growing pause
                if due(status) and deliver.retry_merge(ticket_ctx(number)) == "merged":
                    done["ci"].append((number, "merged"))
                    decisions.append({"ticket": number, "action": "ci", "why": f"gemergt, nachdem GitHub warten ließ ({hold[1]})"[:300]})
            elif state == "green" and may_merge:
                outcome = deliver.ci_result(ticket_ctx(number), "CI", "success", "", sha)
                if outcome == "merged":
                    done["ci"].append((number, outcome))
                    decisions.append({"ticket": number, "action": "ci", "why": "CI-Ergebnis nachgeholt: grün, gemergt"})

    checked += _unstarted(ctx, ticket_ctx, aborted, active, stale, limit, done, decisions)
    done["started"] = start_queued(ctx, decisions)
    done["decisions"], done["checked"] = decisions, checked
    return done


# ---- what the orchestrator did, for the board --------------------------------------

KEEP = 100   # records kept on the state branch


def capacity(ctx) -> dict:
    """How full the project is: slots, waiting tickets and what today used."""
    limits, host, L = ctx.cfg["limits"], ctx.host, ctx.label
    tickets = ctx.store.tickets_dir()
    return {"running": len(host.open_issues(L("running"))), "slots": int(limits.get("max_parallel_tickets") or 0),
            "queued": [{"ticket": i["number"], "since": i["created_at"]} for i in host.open_issues(L("queued"))],
            "tokens_today": tokens_today(tickets), "spent_today": spent_today(tickets),
            "daily_budget": float(limits.get("daily_budget_usd") or 0)}


def trigger() -> str:
    """What started this run, in the words of the board."""
    event = os.environ.get("GITHUB_EVENT_NAME", "")
    return {"schedule": "Zeitplan von GitHub", "workflow_dispatch": "angestoßen"}.get(event, event or "von Hand")


def record(ctx, trigger_text: str, decisions: list, checked: int = 0, started_at: float | None = None,
           helpers: dict | None = None, prune: bool = False, ci: bool | None = None) -> None:
    """One file per run on the state branch, so parallel writers never touch the same file."""
    folder = Path(ctx.store.tickets_dir()).parent / "orchestrator" / "sweeps"
    folder.mkdir(parents=True, exist_ok=True)
    now = _now()
    helpers = dict(helpers or {})
    prs = helpers.pop("prs", None)   # the open pull requests the PR agent looks after, as cards for the board
    pr_mode = helpers.pop("pr_mode", None)   # merge, review or off: how the PR agent is set for this project
    server, repo, run = (os.environ.get(k, "") for k in ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID"))
    entry = {"schema": "sweep/1", "ts": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "trigger": trigger_text, "prs": prs,
             "seconds": round(time.time() - started_at, 1) if started_at else None,
             "run_url": f"{server}/{repo}/actions/runs/{run}" if server and repo and run else None,
             "decisions": decisions, "checked": checked, "capacity": capacity(ctx), "helpers": helpers or {}}
    if pr_mode is not None:
        entry["pr_mode"] = pr_mode
    if ci is not None:   # whether pull requests of the project get CI at all: the board says so (factory/projectci.py)
        entry["ci"] = ci
    name = now.strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(3) + ".json"
    (folder / name).write_text(json.dumps(entry, ensure_ascii=False, indent=1) + "\n")
    if prune:   # only the orchestrator deletes, so a ticket run adding a file never conflicts with it
        for old in sorted(folder.glob("*.json"))[:-KEEP]:
            old.unlink()
    ctx.store.save("orchestrator: " + (", ".join(f"#{d['ticket']} {d['action']}" for d in decisions) or "nothing to do"))
