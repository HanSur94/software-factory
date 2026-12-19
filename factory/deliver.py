"""Delivery: act on the verdict. Opens the pull request or sends the ticket back."""
from __future__ import annotations

import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import contracts, design, events, evidence, floormap, projectci, prreview, split, summary, tester
from .context import Ctx
from . import aftermerge, gitops, i18n, mergelock

MODES = {"advisory": "beratend", "gate": "Tor", "off": "aus"}


def _plan(ctx: Ctx) -> dict | None:
    path = ctx.run_dir / "plan.md"
    return contracts.read_frontmatter(path, "plan")[0] if path.exists() else None


def assumptions(ticket: dict, plan: dict | None) -> list[str]:
    """What intake and planner decided themselves instead of asking (pipeline.questions: assume)."""
    return list(dict.fromkeys([*(ticket.get("assumptions") or []), *((plan or {}).get("assumptions") or [])]))


def _pr_body(ctx: Ctx, verdict: dict | None) -> str:
    run = ctx.run_dir
    ticket = contracts.read_json(run / "ticket.json", "ticket")
    plan = contracts.read_frontmatter(run / "plan.md", "plan")[0]
    evs = events.read(run)

    review = contracts.read_frontmatter(run / "review.md", "review")[0] if (run / "review.md").exists() else None
    rows = summary.proof_rows(ctx, verdict, review, evs)

    parts = [
        f"Closes #{ctx.ticket}", "", ctx.t("gh.pr.mandate", text=ticket["mandate"]), "", ctx.t("gh.pr.acceptance"),
        *[f"- {a}" for a in ticket["acceptance"]], "",
        ctx.t("gh.pr.plan", n=len(plan["tasks"]), summary=plan["summary"]),
        *[f"- {t['id']} {t['title']}" for t in plan["tasks"]], "", ctx.t("gh.pr.checks"), "", *rows,
    ]

    def findings(title: str, items: list[str]) -> None:
        if items:
            parts.extend(["", f"**{title}**", *[f"- {i}" for i in items]])

    findings(ctx.t("gh.pr.assumptions"), assumptions(ticket, plan))

    if review:
        findings(ctx.t("gh.pr.review.blocking"), [
            f"`{f['file']}`{':' + str(f['line']) if f.get('line') else ''} {f['text']}" if f.get("file") else f["text"]
            for f in review["blocking"]])
        findings(ctx.t("gh.pr.review.minor"), [f["text"] for f in review["minor"]])
    if verdict:
        findings(ctx.t("gh.pr.judge.failures"), [f["symptom"] for f in verdict["failures"]])
    findings(ctx.t("gh.pr.notes"), ctx.status["notes"])

    parts += design.pr_section(ctx, evidence.image(ctx))
    parts += evidence.pr_section(ctx)
    parts += tester.pr_section(ctx)
    plan_of_floor = floormap.section(ctx.run_dir, lang=ctx.lang)
    if plan_of_floor:
        parts += [""] + plan_of_floor
    runs = [e for e in evs if e["kind"] == "agent"]
    parts += ["", ctx.t("gh.pr.cost", usd=f"{ctx.status['spent_usd']:.2f}", runs=len(runs), round=ctx.status["round"]),
              "", ctx.t("gh.pr.footer")]
    return "\n".join(parts)


# Why a ticket stops when a judge in gate mode is still unsatisfied after the last round, or gave the same result
# twice in a row (repeating). A restart reads them (pipeline._resume): only these stops mean "one more round of
# rework with the judge's findings", and only with a comment of the owner (pipeline._blind_restart).
JUDGE_UNSATISFIED = i18n.every("gh.stop.judge_unsatisfied")   # in every language: a ticket keeps the one it stopped in
JUDGE_STOPS = JUDGE_UNSATISFIED + i18n.every("gh.stop.judge_repeating")


def _result(verdict: dict) -> dict:
    """What two verdicts are compared by: the score and which scenarios failed."""
    return {"passed": verdict["scenarios_passed"], "total": verdict["scenarios_total"],
            "failing": sorted({f["id"] for f in verdict["failures"]})}


def repeating(ctx: Ctx, verdict: dict, before: dict | None) -> bool:
    """A failed verdict that says exactly what the one of an earlier round said: the same score and the same failing
    scenarios. The rework in between changed nothing the judge can see, and another round without new information
    would most likely end the same way (tickets went to round 10 with the same score every round). before: the
    verdict on file before this one, for tickets whose status does not yet remember the last result.

    A verdict of the same round (the judge looked again after a stop of the machinery, without rework in between)
    is not a repetition."""
    st = ctx.status
    last = st.get("judge_last")
    if last is None and before is not None and before.get("passed") is not None:
        last = {"round": None, **_result(before)}
    st["judge_last"] = {"round": st["round"], **_result(verdict)}
    if verdict["passed"] is not False or not last or last.get("round") == st["round"]:
        return False
    if not ctx.cfg["pipeline"].get("stop_repeating_judge", True):
        return False
    return {k: last.get(k) for k in ("passed", "total", "failing")} == _result(verdict)


def deliver(ctx: Ctx, verdict: dict | None) -> str:
    st, host, L = ctx.status, ctx.host, ctx.label
    if st["phase"] != "judge":
        print(f"[factory] nothing to deliver: ticket is in phase {st['phase']}", flush=True)
        return "skipped"
    repeated = False
    if verdict is not None:
        repeated = verdict["passed"] is not None and repeating(ctx, verdict, _verdict_on_file(ctx))
        contracts.write_json(ctx.run_dir / "verdict.json", verdict, "verdict")
        ctx.spend(float(verdict.get("cost_usd") or 0.0))
        outcome = "none" if verdict["passed"] is None else ("pass" if verdict["passed"] else "fail")
        ctx.emit("judge", "verdict", outcome=outcome, model=verdict.get("model"),
                 cost_usd=verdict.get("cost_usd"), detail=f"{verdict['scenarios_passed']}/{verdict['scenarios_total']}",
                 duration_s=verdict.get("duration_s"), turns=verdict.get("turns"),
                 skills_offered=verdict.get("skills_offered"), skills_used=verdict.get("skills_used"),
                 tools=verdict.get("tools"), runtime=verdict.get("runtime"), tokens=verdict.get("tokens"),
                 context_peak=verdict.get("context_peak"), context_window=verdict.get("context_window"),
                 subscription=verdict.get("subscription"))

    gate = ctx.mode("judge") == "gate"
    untested = verdict is not None and verdict["passed"] is None and not verdict.get("scenarios_total")
    if gate and untested and not (ctx.cfg["delivery"].get("auto_merge_rules") or {}).get("require_judge", True):
        # The judge ran and found no scenario to test, and the owner does not require its verdict
        # (auto_merge_rules.require_judge: false): the gate has nothing to hold back. A judge that did not run at
        # all, or one that failed, still stops the ticket below.
        ctx.emit("judge", "guard", outcome="nothing_to_test", detail="gate without scenarios, require_judge is off")
        gate = False
    if gate and (verdict is None or verdict["passed"] is None):
        # A gate that did not judge must not wave the change through.
        st["stopped"] = ctx.t("gh.stop.no_verdict")
        host.comment(ctx.t("gh.judge.no_verdict", why=(verdict or {}).get("notes") or ctx.t("gh.judge.no_run")))
        host.labels(add=[L("needs_human")], remove=[L("running")])
        ctx.save("stopped: no verdict")
        return "failed"
    failed = verdict is not None and verdict["passed"] is False
    if failed and gate:
        symptoms = "\n".join(f"- {f['symptom']}" for f in verdict["failures"])
        if repeated:
            # Whatever the round count: the owner gives the next round something new to go on, or ends it.
            ctx.emit("judge", "guard", outcome="repeating", detail=f"{verdict['scenarios_passed']}/{verdict['scenarios_total']}")
            st["stopped"] = ctx.t("gh.stop.judge_repeating")
            st["stopped_at"] = host.comment(ctx.t("gh.judge.repeating", round=st["round"], passed=verdict["scenarios_passed"],
                                                  total=verdict["scenarios_total"], symptoms=symptoms, go=L("go")))
            host.labels(add=[L("needs_human")], remove=[L("running")])
            ctx.save("stopped: the judge repeats itself")
            return "failed"
        if st["round"] < ctx.cfg["pipeline"]["max_judge_rounds"]:
            st["round"] += 1
            st["phase"], st["rework_rounds"] = "rework_judge", 0
            host.comment(ctx.t("gh.judge.sent_back", passed=verdict["scenarios_passed"], total=verdict["scenarios_total"],
                               round=st["round"], symptoms=symptoms))
            ctx.save("judge sent the ticket back")
            host.dispatch()
            return "rework"
        st["stopped"] = ctx.t("gh.stop.judge_unsatisfied")
        st["stopped_at"] = host.comment(ctx.t("gh.judge.unsatisfied", round=st["round"], symptoms=symptoms, go=L("go")))
        host.labels(add=[L("needs_human")], remove=[L("running")])
        ctx.save("stopped after the judge")
        return "failed"
    auto = int(ctx.cfg["pipeline"].get("advisory_judge_rounds") or 0)
    if failed and not gate and repeated and st.get("judge_auto_rounds", 0) < auto:
        # The rounds of an advisory judge end early: the pull request comes as it stands, with this note in it.
        ctx.emit("judge", "guard", outcome="repeating", detail=f"{verdict['scenarios_passed']}/{verdict['scenarios_total']}")
        ctx.note(ctx.t("gh.judge.repeating_advisory", passed=verdict["scenarios_passed"], total=verdict["scenarios_total"]))
        st["judge_auto_rounds"] = auto
    if failed and not gate and st.get("judge_auto_rounds", 0) < auto:
        # An advisory judge does not hold the change back, but what it found is still worth one more try before
        # the owner sees the pull request: up to advisory_judge_rounds rounds, then it is delivered as it stands.
        st["judge_auto_rounds"] = st.get("judge_auto_rounds", 0) + 1
        st["round"] += 1
        st["phase"], st["rework_rounds"] = "rework_judge", 0
        symptoms = "\n".join(f"- {f['symptom']}" for f in verdict["failures"])
        host.comment(ctx.t("gh.judge.advisory", passed=verdict["scenarios_passed"], total=verdict["scenarios_total"],
                           round=st["judge_auto_rounds"], rounds=auto, symptoms=symptoms))
        ctx.save("advisory judge sent the ticket back")
        host.dispatch()
        return "rework"

    ticket = contracts.read_json(ctx.run_dir / "ticket.json", "ticket")
    ci = projectci.known(ctx)   # said in the pull request, on the board and by the merge rules
    st["project_ci"] = None if ci is None else ("present" if ci else "none")
    url = host.open_pr(st["branch"], st["base_branch"] or host.default_branch(), ticket["title"], _pr_body(ctx, verdict))
    st["phase"], st["pr"], st["merge_retry"] = "delivered", url, None   # a new head: refusals are counted afresh
    _start_project_checks(ctx)
    _post_review(ctx, url)
    _answer_human_review(ctx, url)

    held = ""
    if ctx.cfg["delivery"].get("auto_merge"):
        waiting = False
        reasons = merge_blockers(ctx, verdict, ticket)
        if not reasons:
            outcome, reasons = _merge_now(ctx, url, verdict, ticket)
            if outcome in ("merged", "rework", "rejudge"):
                return outcome
            # waiting: GitHub refused for now (checks still running, mergeability unknown), another ticket is
            # merging into the same base, the merge queue has it, or automatic merges are paused
            waiting = outcome == "waiting"
        _hold(ctx, reasons, waiting)
        held = ctx.t("gh.ready.held", reasons="\n".join(f"- {r}" for r in reasons))
        if waiting:
            held += ctx.t("gh.ready.waiting")

    host.comment(ctx.t("gh.ready", url=url, held=held, usd=f"{st['spent_usd']:.2f}"))
    host.labels(add=[L("review")], remove=[L("running")])
    ctx.emit("pipeline", "pipeline", outcome="delivered", detail=url)
    ctx.save("delivered")
    return "delivered"


def _verdict_on_file(ctx: Ctx) -> dict | None:
    """The verdict of the judge's last round, before this round's replaces it."""
    path = ctx.run_dir / "verdict.json"
    try:
        return contracts.read_json(path, "verdict") if path.exists() else None
    except contracts.ContractError:
        return None


class BaseConflict(Exception):
    """The base branch cannot be merged into the ticket branch without a conflict."""

    def __init__(self, base: str):
        super().__init__(base)
        self.base = base


class Refused(str):
    """A reason GitHub gave for not merging now: it refused the merge, the update of the branch or the merge queue.
    Unlike the factory's own waits (the merge lock, the pause after a revert, the queue at work), a refusal is tried
    again with a growing pause between the tries, and after delivery.merge_retry.hold_after refusals for the same
    reason on the same base it is held for a person (_refusal)."""


def retry_settings(cfg: dict) -> dict:
    """delivery.merge_retry with its defaults: the pauses between tries (minutes; the last one repeats) and after how
    many refusals for the same reason on the same base the pull request is held for a person (0: never)."""
    raw = (cfg.get("delivery") or {}).get("merge_retry") or {}
    backoff = raw.get("backoff_minutes", [15, 30, 60, 120])
    return {"backoff": [float(m) for m in (backoff or [])], "hold_after": int(raw.get("hold_after", 5) or 0)}


def _later(minutes: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _refusal(ctx: Ctx, refused: list[str]) -> tuple[str, int, str] | None:
    """Count GitHub's refusals per reason on the newest commit of the base (status merge_retry), and set when the
    sweep may try again. Returns (reason, how often, base branch) once one reason reached hold_after, else None."""
    st, host = ctx.status, ctx.host
    conf = retry_settings(ctx.cfg)
    branch = st.get("base_branch") or host.default_branch()
    try:
        base = host.branch_head(branch)
    except Exception:   # GitHub did not answer: counted as the same base
        base = (st.get("merge_retry") or {}).get("base")
    retry = dict(st.get("merge_retry") or {})
    if retry.get("base") != base:   # a new base is a new situation: the count starts again
        retry = {"base": base, "counts": {}}
    counts, worst = dict(retry.get("counts") or {}), ""
    for reason in refused:
        key = str(reason)[:300]
        counts[key] = counts.get(key, 0) + 1
        if not worst or counts[key] > counts[worst]:
            worst = key
    counts = dict(list(counts.items())[-10:])   # a few reasons are enough to tell them apart
    n, backoff = counts[worst], conf["backoff"]
    minutes = backoff[min(n, len(backoff)) - 1] if backoff else 0
    retry.update(counts=counts, last=worst, next=_later(minutes) if minutes else None)
    st["merge_retry"] = retry
    if conf["hold_after"] and n >= conf["hold_after"]:
        return worst, n, branch
    return None


def retry_due(status: dict, base: str | None = None) -> bool:
    """Whether the sweep may try a refused merge of this ticket again now (merge_retry.next). A base that moved since
    the last refusal is worth a try at once."""
    retry = status.get("merge_retry") or {}
    if not retry.get("next"):
        return True
    if base and retry.get("base") and base != retry["base"]:
        return True
    return events.now() >= retry["next"]


def _hold(ctx: Ctx, reasons: list[str], waiting: bool) -> None:
    """Say why the pull request was not merged. merge_held: a rule holds it, and it stays for the owner.
    merge_waiting: GitHub refused for now, and the sweep tries again; a refusal of GitHub (Refused) with a growing
    pause, and once it came hold_after times for the same reason on the same base it becomes merge_held, so the PR
    agent (pragent.left_for_human) or the owner takes it. The same refusal is written down once per state of the
    branch, however often it comes and in whatever order with others."""
    st = ctx.status
    if waiting:
        refused = [r for r in reasons if isinstance(r, Refused)]
        if refused:
            often = _refusal(ctx, refused)
            if often:
                reason, n, base = often
                reasons, waiting = [ctx.t("gh.hold.refused_often", n=n, base=base, reason=reason)], False
        elif st.get("merge_retry"):   # the factory's own wait: tried again at the next sweep
            st["merge_retry"] = {**st["merge_retry"], "next": None}
    outcome, detail = ("merge_waiting" if waiting else "merge_held"), "; ".join(reasons)[:300]
    evs = events.read(ctx.run_dir)
    said = holds_since(evs) if waiting else [last_hold(evs)]
    if (outcome, detail) not in said:
        ctx.emit("pipeline", "pipeline", outcome=outcome, detail=detail)


SINCE = ("delivered", "merged", "base_updated")   # events after which the word on the merge starts afresh


def holds_since(evs: list[dict]) -> list[tuple[str, str]]:
    """Every word on the merge since the pull request was last delivered, merged or brought up to date."""
    out = []
    for e in reversed(evs):
        if e.get("outcome") in ("merge_held", "merge_waiting"):
            out.append((e["outcome"], e.get("detail")))
        elif e.get("outcome") in SINCE:
            break
    return out


def last_hold(evs: list[dict]) -> tuple[str, str] | None:
    """The newest word on the merge since the pull request was last delivered: (merge_held or merge_waiting, why)."""
    said = holds_since(evs)
    return said[0] if said else None


def _post_review(ctx: Ctx, url: str) -> None:
    """The reviewer's findings as a review on the pull request. The pull request is open whether or not GitHub takes
    the review, so a refusal is noted, not a reason to stop."""
    from .hosts import HostError

    try:
        prreview.post(ctx, url)
    except HostError as exc:
        ctx.emit("pipeline", "pipeline", outcome="review_post_failed", detail=str(exc)[:300])


def _merge(ctx: Ctx, url: str, verdict: dict | None) -> list[str]:
    """Merge the pull request. Returns why it did not happen; empty means it is merged."""
    st, host, L = ctx.status, ctx.host, ctx.label
    method = (ctx.cfg["delivery"].get("auto_merge_rules") or {}).get("method", "squash")
    error = host.merge_pr(url, st["branch"], method)
    if error is not None:
        return [Refused(ctx.t("gh.hold.merge_refused", error=error))]
    st["phase"], st["merge_retry"] = "merged", None
    judged = (ctx.t("gh.merged.judge", passed=verdict["scenarios_passed"], total=verdict["scenarios_total"])
              if verdict and verdict.get("passed") else ctx.t("gh.merged.ci"))
    if not summary.post(ctx, "factory"):   # the closing report says it all; without it, the short line
        host.comment(ctx.t("gh.merged", url=url, judged=judged, usd=f"{st['spent_usd']:.2f}"))
    host.labels(add=[L("done")], remove=[L("running"), L("review")])
    host.close_issue()  # the closing keyword in the pull request is not honoured for a merge by the job token
    split.release(ctx, host.issue()["body"])
    ctx.emit("pipeline", "pipeline", outcome="merged", detail=url)
    aftermerge.note_merge(ctx, url)   # the sweep watches the base branch's CI on this merge
    ctx.save("merged automatically")
    _wake_orchestrator(ctx)
    return []


def merged_by_pr_agent(ctx: Ctx) -> None:
    """The PR agent (factory/pragent.py) merged this ticket's pull request after deliver had left it for a person.
    A merge by the job token starts no workflow, so record-outcome never hears of it: the ticket ends here, the
    same way as after a merge by deliver."""
    st, host, L = ctx.status, ctx.host, ctx.label
    if st.get("phase") == "merged":
        return
    st["phase"] = "merged"
    ctx.emit("pipeline", "pipeline", outcome="merged", detail=f"vom PR-Agenten: {st.get('pr')}")
    aftermerge.note_merge(ctx, st.get("pr"))
    summary.post(ctx, "factory")
    host.labels(add=[L("done")], remove=[L("running"), L("review")])
    host.close_issue()
    split.release(ctx, host.issue()["body"])
    ctx.save("merged by the PR agent")


def _wake_orchestrator(ctx: Ctx) -> None:
    """The base moved on: other delivered pull requests may now be behind it or in conflict with it. Start the
    orchestrator now, so they are brought up to date within minutes instead of at the next hourly sweep."""
    host = ctx.host
    try:
        host.run_workflow(host.caller_workflow(), host.default_branch(), {"orchestrate": "true"})
    except Exception as exc:   # the merge happened; the hourly sweep is still there
        print(f"[factory] could not start the orchestrator after the merge: {str(exc)[:200]}", flush=True)


class Rejudge(Exception):
    """The base that was brought in changed files this ticket touched: the judge looks at the merged state."""


def _merge_now(ctx: Ctx, url: str, verdict: dict | None, ticket: dict) -> tuple[str, list[str]]:
    """The automatic merge at the end of a ticket's run. Returns (merged, rework, rejudge, waiting or held; why it
    is not merged).

    One merge at a time per base branch (factory/mergelock.py): bringing in the base, running the checks on the
    result and merging happen while this ticket holds the lock. A second ticket that finishes at the same time
    waits, then takes in a base that already has the first one's change, and is tested on it."""
    st = ctx.status
    pause = aftermerge.paused(ctx)
    if pause:
        return "waiting", [pause]
    queued = _enqueue(ctx, url)
    if queued is not None:
        return "waiting", [queued]
    base = st["base_branch"] or ctx.host.default_branch()
    lock, busy = mergelock.acquire(ctx, base)
    if lock is None:
        return "waiting", [busy]
    try:
        try:
            reasons = _freshen(ctx, ticket["title"], verdict)
        except BaseConflict as conflict:
            # The base changed the same lines while this ticket was built: resolve it now, not when the hourly sweep
            # finds the pull request in conflict.
            if base_conflict(ctx, conflict.base) == "rework":
                return "rework", []
            return "held", [ctx.t("gh.hold.base_conflict")]
        except Rejudge as again:
            return "rejudge", [_rejudge(ctx, str(again))]
        if reasons:
            return "held", reasons
        reasons = _merge(ctx, url, verdict)
        return ("waiting", reasons) if reasons else ("merged", [])
    finally:
        mergelock.release(ctx, lock)


def _merge_in_turn(ctx: Ctx, url: str, verdict: dict | None) -> list[str]:
    """The merge of a delivered pull request whose checks are green (the CI reported, or the sweep tries again).
    Returns why it is not merged yet; empty means merged.

    Here nothing waits for the lock: when another ticket is merging into the same base, this one is tried again at
    the next sweep. A branch that does not contain the newest base is brought up to date first; its checks then
    run again, so it is merged only after it was tested on what the others merged."""
    st, host = ctx.status, ctx.host
    pause = aftermerge.paused(ctx)
    if pause:
        return [pause]
    if st.get("merge_queued"):
        return [ctx.t("gh.hold.queued")]
    queued = _enqueue(ctx, url)
    if queued is not None:
        return [queued]
    base = st.get("base_branch") or host.default_branch()
    lock, busy = mergelock.acquire(ctx, base, wait_minutes=0)
    if lock is None:
        return [busy]
    try:
        if lock.held and getattr(host, "behind_base", lambda u: 0)(url):
            pr = host.pull_request(url) or {}
            updated = update_base(ctx, pr["head"]) if pr.get("head") else "tried"
            if updated == "refused":
                return [Refused(ctx.t("gh.hold.behind_refused", base=base))]
            if updated == "conflict":   # the orchestrator's sweep takes it from here (a rework round, or held)
                return [ctx.t("gh.hold.update_conflict", base=base)]
            return [ctx.t("gh.hold.behind_updating", base=base)]
        return _merge(ctx, url, verdict)
    finally:
        mergelock.release(ctx, lock)




def _enqueue(ctx: Ctx, url: str) -> str | None:
    """Where the base branch has a merge queue, the pull request goes into it instead of being merged directly:
    the queue is GitHub's own "one at a time, each tested on the others". None: there is no queue. Otherwise why
    the pull request is not merged yet."""
    st, host = ctx.status, ctx.host
    if ctx.cfg["delivery"].get("merge_queue", "auto") in ("off", False) or not hasattr(host, "merge_queue"):
        return None
    base = st.get("base_branch") or host.default_branch()
    try:
        if not host.merge_queue(base):
            return None
        error = host.enqueue_pr(url)
    except Exception as exc:   # GitHub did not answer: merged the usual way, under the lock
        print(f"[factory] merge queue not asked: {str(exc)[:200]}", flush=True)
        return None
    if error:
        return Refused(ctx.t("gh.hold.queue_refused", base=base, error=error))
    st["merge_queued"] = events.now()
    ctx.emit("pipeline", "pipeline", outcome="merge_queued", detail=url)
    return ctx.t("gh.hold.queued")


def queue_merged(ctx: Ctx) -> None:
    """GitHub's merge queue merged this ticket's pull request (aftermerge._queued, or the closed pull request
    reported it): the ticket ends the same way as after a merge by deliver."""
    st, host, L = ctx.status, ctx.host, ctx.label
    if st.get("phase") == "merged":
        return
    st["phase"], st["merge_queued"] = "merged", None
    ctx.emit("pipeline", "pipeline", outcome="merged", detail=f"über die Merge-Queue: {st.get('pr')}")
    aftermerge.note_merge(ctx, st.get("pr"))
    summary.post(ctx, "factory")
    host.labels(add=[L("done")], remove=[L("running"), L("review")])
    host.close_issue()
    split.release(ctx, host.issue()["body"])
    ctx.save("merged by the merge queue")


def _rejudge(ctx: Ctx, files: str) -> str:
    """Send a delivered ticket to the judge once more: its verdict was about the branch without the newest base."""
    st, host = ctx.status, ctx.host
    st["rejudge_rounds"] = st.get("rejudge_rounds", 0) + 1
    st["phase"] = "judge"
    why = ctx.t("gh.rejudge.why", files=files)
    host.comment(ctx.t("gh.rejudge", base=st.get("base_branch"), why=why))
    ctx.emit("pipeline", "pipeline", outcome="rejudge", detail=why[:300])
    ctx.save("judge again after the base was brought in")
    host.dispatch()
    return why


def merge_blockers(ctx: Ctx, verdict: dict | None, ticket: dict) -> list[str]:
    """Why this change must not be merged without a human. Empty means: every rule is met.

    The rules look at outcomes, not at modes: a station that only advises still
    has to have said yes.
    """
    rules = ctx.cfg["delivery"].get("auto_merge_rules") or {}
    reasons = []
    if not getattr(ctx.host, "can_merge", False):
        reasons.append(ctx.t("gh.hold.no_host"))
    if ctx.status.get("dry_run"):
        reasons.append(ctx.t("gh.hold.dry_run"))
    if verdict is not None and verdict["passed"] is False:
        reasons.append(ctx.t("gh.hold.judge_failed"))
    elif (verdict is None or verdict["passed"] is None) and rules.get("require_judge", True):
        reasons.append(ctx.t("gh.hold.judge_silent"))
    elif verdict is not None and verdict["passed"] and verdict["scenarios_total"] < rules.get("min_scenarios", 1):
        reasons.append(ctx.t("gh.hold.few_scenarios", total=verdict["scenarios_total"], min=rules.get("min_scenarios", 1)))
    review_file = ctx.run_dir / "review.md"
    review = contracts.read_frontmatter(review_file, "review")[0] if review_file.exists() else None
    if review is None or review["verdict"] != "approve":
        reasons.append(ctx.t("gh.hold.review"))
    if assumptions(ticket, _plan(ctx)) and not rules.get("allow_assumptions", False):
        reasons.append(ctx.t("gh.hold.assumptions"))
    if ctx.status.get("project_ci") == "none" and not rules.get("allow_without_ci", False):
        reasons.append(ctx.t("gh.hold.no_ci"))
    if ticket.get("sensitive") and not rules.get("allow_sensitive", False):
        reasons.append(ctx.t("gh.hold.sensitive"))
    limit, lines = rules.get("max_changed_lines"), ctx.status.get("changed_lines")
    if limit and (lines is None or lines > limit):
        reasons.append(ctx.t("gh.hold.size", lines=lines if lines is not None else ctx.t("gh.hold.size.unknown"), limit=limit))
    if any(e["kind"] == "guard" and str(e.get("detail", "")).startswith("protected paths") for e in events.read(ctx.run_dir)):
        reasons.append(ctx.t("gh.hold.protected"))
    return reasons


def _freshen(ctx: Ctx, title: str, verdict: dict | None = None) -> list[str]:
    """Make sure the branch contains the current base branch and is still green.

    Another ticket may have been merged since this one started. Without a merge
    queue, this is what keeps two changes that are each fine from breaking the
    base branch together.
    """
    from . import checks, gitops, pipeline

    st = ctx.status
    wt = pipeline.ensure_worktree(ctx, title)
    base = st["base_branch"]  # a local run compares against the local base branch
    if ctx.host.remote:
        gitops.git_net(ctx.repo, "fetch", "--quiet", "origin",
                       f"+refs/heads/{st['base_branch']}:refs/remotes/origin/{st['base_branch']}")
        base = f"origin/{st['base_branch']}"
    if gitops.git_ok(wt, "merge-base", "--is-ancestor", base, "HEAD"):
        return []
    head = gitops.git(wt, "rev-parse", "HEAD", check=False)
    before = gitops.git(wt, "merge-base", "HEAD", base, check=False)
    mine = set(gitops.changed_files(wt, before)) if before else set()
    if not gitops.merge(wt, base, ctx.cfg["delivery"]["author"]):
        raise BaseConflict(gitops.git(wt, "rev-parse", base))
    theirs = set(gitops.git(wt, "diff", "--name-only", before, base, check=False).splitlines()) if before else set()
    st["base_sha"] = gitops.git(wt, "merge-base", "HEAD", base, check=False) or st["base_sha"]
    shared = sorted(mine & theirs)
    # Skipping the run is safe only when all of this holds: git merged without a conflict (above), the base's changes
    # and the ticket's are disjoint sets of files, and the last check run passed on exactly the commit this merge
    # started from. Then the merged tree is the green tree with files the ticket never touched replaced by the
    # base's, which the base's own CI has seen. What is left (a change in one file breaking a caller in another, a
    # check over the whole tree) is what the project's own CI on the pull request still catches before the merge, so
    # a project without such CI (or where it is not known) always runs the checks again. A project that wants the run
    # anyway sets delivery.skip_unrelated_base_checks: false. In one project this run took 13 minutes, 915 times a week.
    if before and not shared and head and st.get("checks_green") == head and st.get("project_ci") == "present" \
            and ctx.cfg["delivery"].get("skip_unrelated_base_checks", True):
        st["checks_green"] = gitops.git(wt, "rev-parse", "HEAD", check=False) or None   # the argument carries over
        ctx.emit("checks", "pipeline", outcome="checks_skipped",
                 detail=f"{len(theirs)} Dateien der Basis, keine davon im Ticket; zuletzt grün auf {head[:7]}")
        ctx.host.push(wt, st["branch"])
        ctx.note(ctx.t("gh.base.before_merge_skipped", files=len(theirs)))
        return []
    failed = [r.name for r in checks.run_all(ctx, wt, after_base=True) if not r.ok]
    if failed:
        return [ctx.t("gh.hold.checks_after_base", checks=", ".join(failed))]
    ctx.host.push(wt, st["branch"])
    if shared and verdict and verdict.get("passed") and ctx.cfg["delivery"].get("rejudge_after_base", True) \
            and st.get("rejudge_rounds", 0) < REJUDGE_ROUNDS:
        # The judge's scenarios passed on code the base has since changed: one more verdict before the merge.
        raise Rejudge(", ".join(shared[:5]) + (ctx.t("gh.rejudge.more", n=len(shared) - 5) if len(shared) > 5 else ""))
    ctx.note(ctx.t("gh.base.before_merge"))
    return []


REJUDGE_ROUNDS = 2   # per ticket: a base that keeps moving does not send it to the judge for ever


def ci_result(ctx: Ctx, workflow: str, conclusion: str, run_id: str, sha: str) -> str:
    """The project's CI finished on the pull request of a delivered ticket.

    Red sends the ticket back to the implementer, the same way a red check inside the ticket does; the
    workflow of the ticket then runs again on its own runners. This is how work that needs a machine the
    agents do not have (the Unity licence on a self-hosted Mac) stays a gate without the agents waiting
    for that machine: only the pull request waits for it.
    """
    from .agent import redact

    st, host, L = ctx.status, ctx.host, ctx.label
    if st.get("phase") != "delivered":
        print(f"[factory] CI result ignored: ticket is in phase {st.get('phase')}", flush=True)
        return "ignored"
    head = host.branch_head(st["branch"]) if st.get("branch") else None
    if sha and head and sha != head:   # the branch moved on since this run started: its CI will report again
        print(f"[factory] CI result ignored: {sha[:7]} is not the head of {st['branch']} ({head[:7]})", flush=True)
        return "stale"
    url = host.run_url(run_id)
    if conclusion == "success":
        ctx.emit("ci", "verdict", outcome="pass", detail=f"{workflow} {url}")
        ctx.save(f"CI {workflow} passed")
        if ctx.cfg["delivery"].get("auto_merge") and st.get("pr") and host.checks_state(sha or head) == "green":
            return "merged" if _merge_after_ci(ctx) else "pass"
        return "pass"
    if conclusion not in ("failure", "timed_out", "startup_failure"):   # cancelled, skipped, neutral: nothing to fix
        return "ignored"
    ctx.emit("ci", "verdict", outcome="fail", detail=f"{workflow} {url}")
    log = redact(host.failed_log(run_id))
    st["ci_findings"] = (f"The project's CI workflow `{workflow}` failed on the pull request ({url}). "
                         f"The end of the log of its failed steps:\n\n```\n{log or '(no log available)'}\n```")
    st["ci_rounds"] = st.get("ci_rounds", 0) + 1
    st["phase"], st["rework_rounds"] = "rework_ci", 0
    limit = ctx.cfg["pipeline"].get("max_ci_rounds", 3)
    if st["ci_rounds"] > limit:
        st["stopped"] = ctx.t("gh.stop.ci_red", limit=limit, workflow=workflow)
        st["stopped_at"] = host.comment(ctx.t("gh.ci.stopped", workflow=workflow, limit=limit, url=url, go=L("go")))
        host.labels(add=[L("needs_human")], remove=[L("review"), L("running")])
        ctx.save("stopped: CI stays red")
        return "stopped"
    host.comment(ctx.t("gh.ci.red", workflow=workflow, url=url, round=st["ci_rounds"], limit=limit))
    host.labels(add=[L("running")], remove=[L("review")])
    ctx.save("CI sent the ticket back")
    host.dispatch()
    return "rework"


def base_conflict(ctx: Ctx, base_sha: str) -> str:
    """GitHub reports the pull request of a delivered ticket as conflicting with its base: another change on the base
    touched the same lines. The orchestrator's sweep sends the ticket back, the same way a red CI does: its next run
    merges the base in, the implementer resolves the conflict (pipeline phase rework_base), and checks, review and
    judge look at the result again before the pull request is updated.

    Once per commit of the base: a conflict that is still there on the same base stays for the owner, so the
    factory does not spend money in a loop on a conflict it cannot resolve."""
    st, host, L = ctx.status, ctx.host, ctx.label
    if st.get("phase") != "delivered":
        return "ignored"
    if st.get("conflict_base") == base_sha:
        return "tried"
    base = st.get("base_branch") or "der Basis"
    limit = int(ctx.cfg["delivery"].get("max_conflict_rounds", 3))
    if st.get("conflict_rounds", 0) >= limit:
        st["conflict_base"] = base_sha
        if not st.get("conflict_given_up"):   # said once; a base that moves on again does not repeat it
            st["conflict_given_up"] = True
            host.comment(ctx.t("gh.conflict.given_up", base=base, limit=limit))
            _hold(ctx, [ctx.t("gh.hold.conflict_limit", base=base, limit=limit)], waiting=False)
        ctx.save("merge conflict left for the owner")
        return "limit"
    st["conflict_base"], st["conflict_rounds"] = base_sha, st.get("conflict_rounds", 0) + 1
    st["phase"], st["rework_rounds"] = "rework_base", 0
    why = f"Merge-Konflikt mit {base} ({base_sha[:7]}): die Factory arbeitet den neuen Stand ein"
    host.comment(ctx.t("gh.conflict.taking_in", pr=st.get("pr") or "", base=base, sha=base_sha[:7]))
    host.labels(add=[L("running")], remove=[L("review")])
    ctx.emit("pipeline", "pipeline", outcome="auto_restart", detail=why)   # the orchestrator's restart, as on the board
    ctx.save("merge conflict sent the ticket back")
    host.dispatch()
    return "rework"


def conflict_stays(ctx: Ctx, base_sha: str) -> str:
    """A delivered pull request still conflicts with a base the factory already took in once (base_conflict tried
    this base commit, or its rounds are used up). Retrying the merge cannot help, and the orchestrator sends it back
    only once per base commit: it is handed on as merge_held with the conflict as the reason, so the PR agent's fix
    round takes it (pragent.left_for_human) or the owner sees it. Said once. Returns held, or already when the merge
    is held for a person anyway."""
    st = ctx.status
    if st.get("phase") != "delivered":
        return "ignored"
    hold = last_hold(events.read(ctx.run_dir))
    if hold and hold[0] == "merge_held":
        return "already"
    base = st.get("base_branch") or ctx.host.default_branch()
    _hold(ctx, [ctx.t("gh.hold.conflict_stays", base=base, sha=base_sha[:7])], waiting=False)
    st["merge_retry"] = None
    ctx.save("merge conflict handed on")
    return "held"


CONFLICT = re.compile(r"conflict", re.I)   # how GitHub says that update-branch failed on a merge conflict


def update_base(ctx: Ctx, head: str) -> str:
    """GitHub reports the pull request as behind its base: the branch protection wants it on the newest base before
    it may be merged. GitHub merges the base in itself (no conflict, or it would say dirty); the project's checks then
    run again on the new head, and the sweep merges once they are green. Once per head commit.

    A refusal because of a merge conflict is not asked again for this head: the head is marked (update_conflict), and
    the orchestrator treats the pull request as conflicting (a rework round, or conflict_stays)."""
    st, host = ctx.status, ctx.host
    if st.get("phase") != "delivered" or not st.get("pr"):
        return "ignored"
    if st.get("updated_from") == head:
        return "conflict" if st.get("update_conflict") == head else "tried"   # GitHub has not moved the branch yet
    error = host.update_branch(st["pr"], head)
    if error and CONFLICT.search(error):
        st["updated_from"] = st["update_conflict"] = head
        _hold(ctx, [ctx.t("gh.hold.update_refused", error=error)], waiting=True)
        ctx.save("branch update refused: merge conflict")
        return "conflict"
    if error:   # tried again, with a growing pause (retry_due)
        _hold(ctx, [Refused(ctx.t("gh.hold.update_refused", error=error))], waiting=True)
        ctx.save("branch update refused")
        return "refused"
    st["updated_from"] = head
    for _ in range(10):   # GitHub answers before the merge commit is on the branch
        new = host.branch_head(st["branch"])
        if not new or new != head:
            break
        time.sleep(3)
    ctx.emit("pipeline", "pipeline", outcome="base_updated", detail=f"{st.get('base_branch') or ''} {head[:7]}".strip())
    _start_project_checks(ctx)
    ctx.save("branch brought up to date with its base")
    return "updated"


def retry_merge(ctx: Ctx) -> str:
    """The sweep tries a merge GitHub refused for now (merge_waiting) again, without counting the CI once more."""
    if ctx.status.get("phase") != "delivered" or not ctx.status.get("pr"):
        return "ignored"
    return "merged" if _merge_after_ci(ctx) else "waiting"


def _merge_after_ci(ctx: Ctx) -> bool:
    """Every check on the pull request is green: merge it if the rules allow, as deliver would have."""
    verdict_file = ctx.run_dir / "verdict.json"
    verdict = contracts.read_json(verdict_file, "verdict") if verdict_file.exists() else None
    ticket = contracts.read_json(ctx.run_dir / "ticket.json", "ticket")
    reasons, waiting = merge_blockers(ctx, verdict, ticket), False
    if not reasons:
        reasons = _merge_in_turn(ctx, ctx.status["pr"], verdict)
        waiting = bool(reasons)
    if reasons:
        _hold(ctx, reasons, waiting)
        ctx.save("merge waits for GitHub" if waiting else "merge held after CI")
    return not reasons


HUMAN_REVIEW = {"changes_requested": "changes", "approved": "approve"}


def human_review(ctx: Ctx, review_id: int | str) -> str:
    """The owner submitted a review on the pull request of a delivered ticket.

    "Request changes" sends the ticket back to the implementer with the review's text and its comments on lines as
    findings, the same way a red CI does. An approval is only written down. Either way the review becomes an event
    that says whether the factory's own review had come to the same verdict: the measure for promoting the review
    station from advising to gating (pipeline.promote_after).

    Reviews of other people, plain comments and a review that was handled before start nothing.
    """
    st, host, L = ctx.status, ctx.host, ctx.label
    review = host.review(st["pr"], review_id) if st.get("pr") else None
    if not review:
        print(f"[factory] review {review_id} could not be read", flush=True)
        return "ignored"
    outcome = HUMAN_REVIEW.get(review["state"])
    if outcome is None:   # a comment, or a review that was dismissed: the owner can comment freely
        print(f"[factory] review {review_id} ignored: state {review['state']}", flush=True)
        return "ignored"
    if review["author"].lower() != str(getattr(host, "owner", "")).lower():
        print(f"[factory] review {review_id} ignored: {review['author']} is not the owner of the repository", flush=True)
        return "ignored"
    evs = events.read(ctx.run_dir)
    if any(e.get("kind") == "human" and str(e.get("review")) == str(review["id"]) for e in evs):
        print(f"[factory] review {review_id} was handled before", flush=True)
        return "ignored"

    own = [e["outcome"] for e in evs if e.get("station") == "review" and e.get("kind") == "verdict"]
    agrees = own[-1] == outcome if own and own[-1] in ("approve", "changes") else None
    comments = [c for c in review["comments"] if c["text"].strip()]
    said = {True: "wie das Review der Factory", False: f"anders als das Review der Factory ({own[-1] if own else '-'})",
            None: "ohne Review der Factory zum Vergleich"}[agrees]
    ctx.emit("human", "human", outcome=outcome, review=review["id"], agrees=agrees,
             detail=f"{len(comments)} an Zeilen, {said}: {review['url']}"[:300])
    if st.get("phase") != "delivered":   # written down, nothing more: the ticket is at work or done
        ctx.save(f"review of the owner recorded in phase {st.get('phase')}")
        return "recorded"
    if outcome == "approve":
        ctx.save("the owner approved the pull request")
        return "approve"

    st["human_findings"] = {"review": review["id"], "url": review["url"], "body": review["body"].strip(),
                            "comments": [{"file": c["file"], "line": c["line"], "text": c["text"].strip(), "comment": c["id"]}
                                         for c in comments]}
    st["human_rounds"] = st.get("human_rounds", 0) + 1
    limit = ctx.cfg["pipeline"]["max_rework_rounds"]
    points = len(comments) + (1 if review["body"].strip() else 0)
    if st["human_rounds"] > limit:
        st["stopped"] = ctx.t("gh.stop.human_review", limit=limit)
        st["stopped_at"] = host.comment(ctx.t("gh.human.stopped", limit=limit, url=review["url"], go=L("go")))
        st["phase"] = "rework_human"   # a restart takes the review's points up from here
        host.labels(add=[L("needs_human")], remove=[L("review"), L("running")])
        ctx.save("stopped: the owner's review keeps asking for changes")
        return "stopped"
    st["phase"], st["rework_rounds"] = "rework_human", 0
    host.comment(ctx.tn("gh.human.rework", points, url=review["url"], round=st["human_rounds"], limit=limit))
    host.labels(add=[L("running")], remove=[L("review")])
    ctx.save("the owner's review sent the ticket back")
    host.dispatch()
    return "rework"


def pr_agent_rework(ctx: Ctx, findings: str, round_no: int, limit: int) -> str:
    """The PR agent holds the pull request of a delivered ticket for something an agent can repair (pragent.fix):
    the ticket goes back to the implementer with what holds it. Checks, review and judge run again and the pull
    request is updated, as after any rework; the PR agent then looks at the new head. The rounds are the PR agent's
    to count (pr_agent.max_fix_rounds)."""
    st, host, L = ctx.status, ctx.host, ctx.label
    if st.get("phase") != "delivered":
        print(f"[factory] the PR agent's findings are ignored: ticket is in phase {st.get('phase')}", flush=True)
        return "ignored"
    st["pr_findings"] = findings
    # A fresh budget, as when the owner asks for rework: the ticket was delivered within its own.
    st["phase"], st["rework_rounds"], st["budget_base"] = "rework_pr", 0, st["spent_usd"]
    rounds = ctx.t("gh.pr_agent.round", round=round_no, limit=limit) if limit else ctx.t("gh.pr_agent.round.open", round=round_no)
    host.comment(ctx.t("gh.pr_agent.rework", rounds=rounds, pr=st.get("pr") or ctx.t("gh.pr.the")))
    host.labels(add=[L("running")], remove=[L("review")])
    ctx.emit("pr_agent", "pipeline", outcome="rework", detail=rounds)
    ctx.save("the PR agent sent the ticket back")
    host.dispatch()
    return "rework"


def human_findings_text(findings: dict) -> str:
    """The owner's review as findings for the implementer."""
    parts = [f"The owner of the repository reviewed the pull request and requested changes ({findings.get('url', '')})."]
    if findings.get("body"):
        parts += ["", "The review says:", "", findings["body"]]
    if findings.get("comments"):
        parts += ["", "Comments on lines of the change:"]
        for c in findings["comments"]:
            where = f"`{c['file']}`" + (f":{c['line']}" if c.get("line") else "") if c.get("file") else "(no file)"
            parts.append(f"- {where}: {c['text']}")
    return "\n".join(parts)


def _answer_human_review(ctx: Ctx, url: str) -> None:
    """After the rework is pushed: say under each of the owner's comments which commit took it up. A reply GitHub
    refuses is noted, not a reason to stop: the pull request is updated either way."""
    from .hosts import HostError

    st = ctx.status
    findings = st.get("human_findings")
    if not findings or st.get("human_answered") == findings.get("review") or not st.get("human_reworked"):
        return
    head = ctx.host.branch_head(st["branch"]) or ""
    text = ctx.t("gh.human.taken_up.at", sha=head[:7]) if head else ctx.t("gh.human.taken_up")
    done = 0
    for c in findings.get("comments") or []:
        try:
            ctx.host.reply_review_comment(url, c["comment"], text)
            done += 1
        except HostError as exc:
            print(f"[factory] no reply under comment {c.get('comment')}: {str(exc)[:200]}", flush=True)
    st["human_answered"], st["human_findings"], st["human_reworked"] = findings.get("review"), None, None
    ctx.emit("pipeline", "pipeline", outcome="review_answered", detail=f"{done} Antworten unter deinen Kommentaren")


def human_outcome(ctx: Ctx, merged: bool) -> None:
    """What the human did with the pull request: the yardstick for advisory stations."""
    if merged and ctx.status.get("merge_queued") and ctx.status.get("phase") == "delivered":
        return queue_merged(ctx)   # the merge queue merged it, not a person
    ctx.emit("human", "human", outcome="merged" if merged else "closed")
    if merged:
        # The pull request targets the base branch, not the default branch, so GitHub does not
        # honour its closing keyword: without this the issue stays open under "review".
        ctx.host.labels(add=[ctx.label("done")], remove=[ctx.label("running"), ctx.label("review")])
        summary.post(ctx, "human")
        ctx.host.close_issue()
        split.release(ctx, ctx.host.issue()["body"])
    ctx.save("pull request " + ("merged" if merged else "closed"))


def _start_project_checks(ctx: Ctx, branch: str | None = None) -> None:
    """Make the checks a branch protection requires run on the pull request.

    GitHub either holds the pull request's own workflows for an approval (a pull request opened with the job
    token), or starts none at all. Held runs are released: only they report on the pull request, so only they
    unblock it. Where nothing was held, the factory starts the workflows named in delivery.trigger_workflows on
    the ticket branch itself."""
    branch = branch or ctx.status["branch"]
    sha = ctx.host.branch_head(branch)
    own = gitops.push_identity()   # then the push itself started the workflows: nothing to wait for, nothing to start
    released = ctx.host.approve_waiting_runs(branch, sha, **({"wait_s": 0} if own else {})) if sha else []
    if released:
        ctx.emit("pipeline", "pipeline", outcome="checks_released", detail=", ".join(sorted(set(released))))
    if released or own:
        return
    for entry in ctx.cfg["delivery"].get("trigger_workflows") or []:
        workflow, inputs = (entry, {}) if isinstance(entry, str) else (entry["file"], entry.get("inputs") or {})
        try:
            ctx.host.run_workflow(workflow, branch, inputs)
            ctx.emit("pipeline", "pipeline", outcome="checks_requested", detail=workflow)
        except Exception as exc:   # the pull request exists; a check that did not start is said, not fatal
            ctx.note(ctx.t("gh.workflow.not_started", workflow=workflow, error=str(exc)[:200]))
