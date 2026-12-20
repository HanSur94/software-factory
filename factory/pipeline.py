"""The controller. Deliberately not an agent: a plain script that runs the stations
in a fixed order, counts loops and budget, and stops at a limit."""
from __future__ import annotations

import os
import re
import time
import traceback
import unicodedata
from pathlib import Path

from . import checks, contracts, design, events, evidence, floormap, gitops, orchestrator, split, stations, warm, workers
from . import distributed, i18n, tester
from .context import Ctx
from .deliver import JUDGE_STOPS
from .stations import BudgetExceeded, StationError
from . import quality


class Park(Exception):
    """The ticket waits for the human."""

    def __init__(self, reason: str, since: str):
        self.reason, self.since = reason, since


class Stop(Exception):
    """The ticket cannot continue without the human."""


class ReviewOpen(Exception):
    """The review keeps asking for changes and the rework gets nowhere: the human decides on the pull request."""


class Aborted(Exception):
    """The owner aborted the ticket on the board (label factory:aborted)."""


def _check_abort(ctx: Ctx) -> None:
    """Between two phases: an aborted ticket goes no further, whichever run carries it."""
    labels = getattr(ctx.host, "current_labels", None)
    if labels and ctx.label("aborted") in labels():
        raise Aborted()


def _abort(ctx: Ctx) -> str:
    st = ctx.status
    st["stopped"], st["current"], st["queued"] = "Von Hand abgebrochen", None, None
    ctx.emit("human", "human", outcome="aborted", detail=f"in Phase {st['phase']}")
    try:
        ctx.host.labels(remove=[ctx.label("running"), ctx.label("queued")])
        ctx.save("aborted by the owner")
    except Exception as exc:   # the run ends either way
        print(f"[factory] could not record the abort: {exc}", flush=True)
    return "aborted"


class HandOver(Exception):
    """This run has worked long enough: a new run of the workflow continues the ticket."""


def _time_check(ctx: Ctx) -> None:
    """Called before new work starts. A run that goes on until the job's time limit is cut off in the middle of a
    task (one ticket after 3 hours, in its eighth task); stopping between tasks loses nothing."""
    limit = float(ctx.cfg["pipeline"].get("max_run_minutes") or 0)
    if limit and (time.time() - ctx.started) / 60 >= limit:
        raise HandOver()


def _slug(text: str) -> str:
    text = text.lower().translate(str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"}))
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")[:40].strip("-") or "ticket"


def ensure_worktree(ctx: Ctx, title: str) -> Path:
    """Every ticket works in its own worktree on its own branch."""
    st = ctx.status
    wt = ctx.workdir / f"wt-{ctx.ticket}"
    branch = st.get("branch") or f"{ctx.cfg['delivery']['branch_prefix']}{ctx.ticket}-{_slug(title)}"
    if not (wt / ".git").exists():
        gitops.git(ctx.repo, "worktree", "prune")
        if ctx.host.remote and gitops.remote_has_branch(ctx.repo, branch):
            gitops.git_net(ctx.repo, "fetch", "--quiet", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}")
            gitops.git(ctx.repo, "worktree", "add", "--quiet", "-B", branch, str(wt), f"origin/{branch}")
        elif gitops.git_ok(ctx.repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"):
            gitops.git(ctx.repo, "worktree", "add", "--quiet", str(wt), branch)
        else:
            gitops.git(ctx.repo, "worktree", "add", "--quiet", "-b", branch, str(wt), ctx.base_ref)
            _lost_work(ctx, branch)
        warm.seed(ctx.profile, ctx.repo, wt)
    st["branch"], st["worktree"] = branch, str(wt)
    st["base_branch"] = st.get("base_branch") or ctx.base_branch
    st["base_sha"] = base_point(ctx, wt) or st.get("base_sha") or gitops.git(ctx.repo, "rev-parse", ctx.base_ref)
    return wt


def base_point(ctx: Ctx, wt: Path) -> str:
    """The newest commit of the base branch that the ticket branch contains. Everything after it is the
    ticket's own work: what the protected-path guard, the size limit and the reviewer look at. The base
    the ticket first started from is not enough: a branch made anew after it was lost, or one that has
    taken in the moved base branch, contains newer base commits, and those are not the ticket's changes."""
    base = gitops.git(ctx.repo, "rev-parse", ctx.base_ref, check=False)   # in the repository: "HEAD" there is the base
    return gitops.git(wt, "merge-base", "HEAD", base, check=False) if base else ""


AFTER_IMPLEMENT = ("checks", "rework_judge", "rework_ci", "rework_human", "rework_pr", "rework_base", "judge")


def _lost_work(ctx: Ctx, branch: str) -> None:
    """The ticket branch had to be created anew, but the state says work was done on it: that work is gone
    (before every commit was pushed, a ticket that stopped on a throwaway runner lost its commits). Carrying on
    would review an empty branch against a finished plan, so the implementation starts again."""
    st = ctx.status
    if not st.get("done_tasks") and st.get("phase") not in AFTER_IMPLEMENT:
        return
    lost = ", ".join(st.get("done_tasks") or []) or "-"
    st["done_tasks"], st["rework_rounds"] = [], 0
    if st.get("phase") in AFTER_IMPLEMENT:
        st["phase"] = "implement"
    ctx.emit("pipeline", "guard", outcome="work_lost", detail=f"{branch} missing; tasks done before: {lost}")
    ctx.note(ctx.t("gh.work_lost", branch=branch, tasks=lost))


def _take_in_base(ctx: Ctx, wt: Path) -> None:
    """Every run starts on the newest base branch. A ticket can run for hours or be restarted days later; in the
    meantime the base gets new tools, new CI and fixes the ticket's checks and agents should use. Merging it in
    at the start, not only right before a merge, keeps the ticket working against today's project. On a conflict
    the branch stays as it was and the run goes on; the merge before the pull request is merged tries again."""
    base = gitops.git(ctx.repo, "rev-parse", ctx.base_ref, check=False)   # in the repository: "HEAD" there is the base
    if not base or gitops.git_ok(wt, "merge-base", "--is-ancestor", base, "HEAD"):
        return
    if ctx.status.get("phase") in ("rework_base", "rework_pr"):
        return   # the phase itself merges, and resolves what conflicts (_resolve_base)
    if gitops.merge(wt, base, ctx.cfg["delivery"]["author"]):
        ctx.status["base_sha"] = base_point(ctx, wt) or ctx.status["base_sha"]
        ctx.emit("pipeline", "pipeline", outcome="base_merged", detail=ctx.base_ref)
        _keep_work(ctx, wt)
        if ctx.status.get("phase") == "judge":
            # A ticket that stopped right before the judge and starts again on a newer base: checks and review
            # saw the branch without that base, so they look at the merged state before the judge does.
            ctx.status["phase"] = "checks"
    else:
        ctx.note(ctx.t("gh.base.conflict_at_start", base=ctx.base_branch))


def _keep_work(ctx: Ctx, wt: Path) -> None:
    """Push the ticket branch after every commit. A runner can be thrown away at any point (a GitHub-hosted one
    always is); work that only lives on it is lost when the ticket stops before its pull request."""
    try:
        ctx.host.push(wt, ctx.status["branch"])
    except gitops.GitError as exc:   # the next commit tries again; the ticket must not stop over this
        print(f"[factory] could not push {ctx.status['branch']}: {exc}", flush=True)


def _questions(items: list[str], intro: str, proposals: list[str] | None = None, lang: str = i18n.DEFAULT) -> str:
    """The comment that asks: each question numbered, the asker's recommended answer under it."""
    proposals = proposals or []
    proposal = i18n.t(lang, "gh.questions.proposal")
    numbered = "\n".join(f"{i}. {q}" + (f"\n   {proposal} {proposals[i - 1]}" if i <= len(proposals) and proposals[i - 1] else "")
                         for i, q in enumerate(items, 1))
    return i18n.t(lang, "gh.questions", intro=intro, numbered=numbered)


def _commit(ctx: Ctx, wt: Path, message: str, restore: bool = False) -> None:
    checks.protect_paths(ctx, wt, restore=restore)
    if gitops.commit_all(wt, f"{message}\n\nTicket: #{ctx.ticket}", ctx.cfg["delivery"]["author"]):
        _keep_work(ctx, wt)


def _resume(ctx: Ctx, issue: dict) -> bool:
    """Returns False while the ticket still waits for an answer."""
    st = ctx.status
    waiting = st.get("waiting")
    if waiting:
        answers = [c["body"] for c in issue["comments"] if c["by_owner"] and c["created_at"] >= waiting["since"]]
        if not answers:
            return False
        st["waiting"] = None
        ctx.feedback = "\n\n".join(answers)
        ctx.emit("human", "human", outcome="answered", detail=waiting["reason"])
        if waiting["reason"] == "plan_approval":
            if "/approve" in ctx.feedback:
                st["plan_approved"], st["phase"], ctx.feedback = True, "design", None
            else:
                st["phase"] = "plan"
        elif waiting["reason"] == "design_approval":
            if "/approve" in ctx.feedback:
                st["design_approved"], st["phase"], ctx.feedback = True, "implement", None
            else:
                st["phase"] = "design"   # the answer goes to the designer as a change request
        elif waiting["reason"] == "intake_questions":
            st["phase"] = "intake"
        else:
            st["phase"] = "plan"
    if st.get("stopped"):
        # The owner started the ticket again after a stop: fresh budget, fresh loop counters. What the
        # owner wrote since the stop goes to the implementer as guidance.
        guidance = _guidance(ctx, issue)
        if guidance:
            ctx.feedback = "\n\n".join(guidance)
        if st["phase"] == "reverted":
            # Its merge turned the base red and was taken back (factory/aftermerge.py). Starting it again is the
            # owner's word that automatic merges may go on; with its branch back, the CI log goes to the implementer.
            if (st.get("reverted") or {}).get("restored"):
                st["phase"] = "rework_ci"   # otherwise it stops again in _run_phases: nothing left to work on
            if "reverted" in ctx.cfg["human"]["labels"]:
                ctx.host.labels(remove=[ctx.label("reverted")])
        if _after_judge(ctx):
            # stopped because the judge stayed unsatisfied: one more round of rework
            st["phase"], st["round"] = "rework_judge", st["round"] + 1
        # Any other stop in phase judge (the state could not be saved, the judge job died, a gate without a
        # verdict) left nothing to rework: the ticket stays there and goes to the judge again.
        st["stopped"], st["budget_base"], st["rework_rounds"], st["ci_rounds"] = None, st["spent_usd"], 0, 0
        st["human_rounds"] = 0
        st.pop("open_findings", None)
        st.pop("review_stalled", None)
    return True


def _guidance(ctx: Ctx, issue: dict) -> list[str]:
    """What the owner wrote on the ticket since it stopped."""
    log = events.read(ctx.run_dir)
    since = ctx.status.get("stopped_at") or (log[-1]["ts"] if log else "")   # tickets stopped before stopped_at existed
    return [c["body"] for c in issue["comments"] if c["by_owner"] and since and c["created_at"] >= since]


def _after_judge(ctx: Ctx) -> bool:
    """The ticket stopped because the judge stayed unsatisfied (or repeated itself), with its findings on file."""
    st = ctx.status
    return st["phase"] == "judge" and st.get("stopped") in JUDGE_STOPS and _judge_findings(ctx) is not None


def _blind_restart(ctx: Ctx, issue: dict) -> bool:
    """A restart after the judge stayed unsatisfied, without a word from the owner since the stop. Another round would
    give the implementer the same findings as the round that just failed, and end the same way: tickets went to
    round 10 like this, with the same score every round. The ticket stops again at once, before any agent runs, and
    asks for a comment; a restart after one goes on as before. pipeline.judge_restart_needs_comment: false lets
    such a restart run a round as it did before."""
    st, L = ctx.status, ctx.label
    if not ctx.cfg["pipeline"].get("judge_restart_needs_comment", True) or st.get("waiting") or not _after_judge(ctx):
        return False
    if _guidance(ctx, issue):
        return False
    st["current"], st["queued"] = None, None
    ctx.emit("pipeline", "guard", outcome="needs_guidance", detail=f"Neustart nach dem Richter ohne Kommentar, Runde {st['round']}")
    st["stopped_at"] = ctx.host.comment(ctx.t("gh.judge.needs_guidance", round=st["round"], go=L("go")))
    ctx.host.labels(add=[L("needs_human")], remove=[L("running"), L("go"), L("queued")])
    ctx.save("restart after the judge without a comment: stopped again")
    print("[factory] restart after the judge without a comment from the owner: stopped again, asking for one", flush=True)
    return True


def _judge_findings(ctx: Ctx) -> str | None:
    """What the judge found wrong, as the implementer gets it. None when there is no verdict that failed:
    the judge never ran for this ticket, or its verdict could not be saved."""
    verdict_file = ctx.run_dir / "verdict.json"
    if not verdict_file.exists():
        return None
    try:
        verdict = contracts.read_json(verdict_file, "verdict")
    except contracts.ContractError:
        return None
    if verdict.get("passed") is not False:
        return None
    return "\n".join(f"- {f['symptom']}" for f in verdict["failures"])


def owner_rework(ctx: Ctx) -> bool:
    """The owner asked for another round on a delivered ticket whose judge was not satisfied: the label `rework`
    (the board's button "Nachbessern" sets it). The ticket goes back to the implementer with the judge's findings
    and whatever the owner wrote since the pull request; the pull request is updated afterwards."""
    st, host, L = ctx.status, ctx.host, ctx.label
    if "rework" not in ctx.cfg["human"]["labels"]:
        return False
    issue = host.issue()
    if L("rework") not in issue["labels"]:
        return False
    verdict_file = ctx.run_dir / "verdict.json"
    verdict = contracts.read_json(verdict_file, "verdict") if verdict_file.exists() else None
    if not verdict or verdict.get("passed") is not False:
        host.labels(remove=[L("rework")])
        host.comment(ctx.t("gh.rework.no_verdict", go=L("go")))
        ctx.save("rework asked without a failed verdict")
        return False
    log = events.read(ctx.run_dir)
    since = next((e["ts"] for e in reversed(log) if e.get("outcome") == "delivered"), "")
    guidance = [c["body"] for c in issue["comments"] if c["by_owner"] and since and c["created_at"] >= since
                and not c["body"].startswith("**")]
    if guidance:
        ctx.feedback = "\n\n".join(guidance)
    st["round"] += 1
    st["phase"], st["rework_rounds"], st["budget_base"] = "rework_judge", 0, st["spent_usd"]
    host.labels(remove=[L("rework"), L("review")])
    host.comment(ctx.t("gh.rework.started", passed=verdict["scenarios_passed"], total=verdict["scenarios_total"],
                       hints=ctx.t("gh.rework.hints") if guidance else "", round=st["round"],
                       pr=st.get("pr") or ctx.t("gh.pr.the")))
    ctx.emit("pipeline", "pipeline", outcome="auto_restart", detail="Nachbessern nach dem Richter, vom Besitzer angestoßen")
    ctx.save("owner asked for rework after the judge")
    return True


def _split_parent(ctx: Ctx) -> str:
    """A ticket split into parts is built by its parts: a run of the ticket itself (from the queue, a restart on the
    board, a stray label) has nothing to do. It leaves the ticket as split, not stopped, and frees its slot."""
    st, L = ctx.status, ctx.label
    st["stopped"] = None   # whatever stopped it (an older run, a save that failed right after the split) is over
    ctx.host.labels(add=[L("split")], remove=[L("running"), L("queued"), L("go"), L("needs_human")])
    st["queued"] = None
    ctx.save("split ticket: its parts do the work")
    print("[factory] ticket is split into parts; the parts do the work", flush=True)
    return "split"


def work(ctx: Ctx) -> str:
    """Run a ticket from wherever it stands up to the judge. Returns the outcome:
    ready_for_judge, waiting_human, queued, rejected, failed or done."""
    st, host, L = ctx.status, ctx.host, ctx.label
    if st["phase"] == "merged" or (st["phase"] == "delivered" and not owner_rework(ctx)):
        return "done"
    if st["phase"] == "split":
        return _split_parent(ctx)
    issue = host.issue()
    if ctx.label("aborted") in issue["labels"]:
        print("[factory] ticket was aborted by hand; the board's restart takes the label away", flush=True)
        return _abort(ctx)
    if _blind_restart(ctx, issue):
        return "failed"
    if not _resume(ctx, issue):
        print("[factory] ticket still waits for an answer from the owner", flush=True)
        return "waiting_human"
    reason = orchestrator.slot_reason(ctx)
    if reason:   # no free slot or no money left today: the ticket waits, and a run that ends starts it
        return orchestrator.queue(ctx, reason)
    st["queued"] = None
    if os.environ.get("FACTORY_DRY_RUN") == "1":   # a dry run is never merged (deliver.merge_blockers)
        st["dry_run"] = True
    host.labels(add=[L("running")], remove=[L("go"), L("waiting"), L("needs_human"), L("queued")])
    if os.environ.get("GITHUB_RUN_ID"):
        url = (f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/"
               f"{os.environ.get('GITHUB_REPOSITORY', '')}/actions/runs/{os.environ['GITHUB_RUN_ID']}")
        if url not in st.setdefault("run_urls", []):
            st["run_urls"].append(url)
    ctx.emit("pipeline", "pipeline", outcome="started", detail=st["phase"])
    try:
        wt = ensure_worktree(ctx, issue["title"])
        _take_in_base(ctx, wt)
        outcome = _run_phases(ctx, wt, issue)
        st["current"] = None
        ctx.save(f"work finished: {outcome}")
        return outcome
    except Aborted:
        return _abort(ctx)
    except distributed.Wave:   # the workflow starts one job per task; the job after them starts the run that goes on
        st["current"] = "implementer"
        ctx.save("wave handed out to worker jobs")
        return "wave"
    except HandOver:
        st["current"] = None
        ctx.emit("pipeline", "pipeline", outcome="handover",
                 detail=f"nach {round((time.time() - ctx.started) / 60)} Minuten übernimmt ein neuer Lauf")
        ctx.save("handed over to a new run")
        ctx.host.dispatch()
        return "continued"
    except Park as park:
        st["waiting"], st["current"] = {"reason": park.reason, "since": park.since}, None
        host.labels(add=[L("waiting")], remove=[L("running")])
        ctx.emit("human", "human", outcome="asked", detail=park.reason)
        ctx.save(f"waiting for the owner ({park.reason})")
        return "waiting_human"
    except (Stop, StationError, BudgetExceeded, contracts.ContractError, gitops.GitError, checks.DiskFull) as exc:
        reason = ctx.t("gh.stop.budget") if isinstance(exc, BudgetExceeded) else str(exc)
        return _stop(ctx, reason)
    except Exception:
        _stop(ctx, ctx.t("gh.stop.crash", trace=traceback.format_exc()[-1500:]))
        raise


def combine(ctx: Ctx) -> str:
    """The job after the worker jobs of a wave: put their commits on the ticket branch, then start the run that
    goes on with the ticket. Returns continued, failed, or nothing when no wave is out."""
    if not (ctx.status.get("wave") or {}).get("tasks"):
        return "nothing"
    try:
        wt = ensure_worktree(ctx, ctx.host.issue()["title"])
        distributed.collect(ctx, wt)
        ctx.save("wave collected")
    except (Stop, StationError, BudgetExceeded, contracts.ContractError, gitops.GitError) as exc:
        return _stop(ctx, str(exc))
    ctx.host.dispatch(dry_run=bool(ctx.status.get("dry_run")))
    return "continued"


def _stop(ctx: Ctx, reason: str) -> str:
    L = ctx.label
    ctx.status["stopped"], ctx.status["current"] = reason[:500], None
    ctx.emit("pipeline", "pipeline", outcome="stopped", detail=reason[:200])
    try:
        ctx.status["stopped_at"] = ctx.host.comment(ctx.t(
            "gh.stop.comment", phase=ctx.status["phase"], reason=reason, usd=f"{ctx.status['spent_usd']:.2f}", go=L("go")))
        ctx.host.labels(add=[L("needs_human")], remove=[L("running")])
        ctx.save("stopped")
    except Exception as exc:  # reporting must not hide the original problem
        print(f"[factory] could not report the stop: {exc}", flush=True)
    return "failed"


def _run_phases(ctx: Ctx, wt: Path, issue: dict) -> str:
    st, host, cfg = ctx.status, ctx.host, ctx.cfg["pipeline"]
    while True:
        _check_abort(ctx)
        phase = st["phase"]

        if phase == "intake":
            ticket = stations.intake(ctx, wt, issue)
            if ticket["status"] == "needs_info":
                since = host.comment(_questions(ticket["questions"], ctx.t("gh.questions.intake"), ticket.get("proposals"), ctx.lang))
                raise Park("intake_questions", since)
            if ticket.get("assumptions"):
                host.comment(ctx.t("gh.intake.assumptions", list="\n".join(f"- {a}" for a in ticket["assumptions"])))
            if ticket["status"] == "rejected":
                host.comment(ctx.t("gh.intake.rejected", reason=ticket["reason"]))
                host.labels(add=[ctx.label("rejected")], remove=[ctx.label("running")])
                st["phase"] = "rejected"
                return "rejected"
            st["phase"] = "plan"

        elif phase == "plan":
            feedback, ctx.feedback, st["plan_feedback"] = ctx.feedback or st.get("plan_feedback"), None, None
            plan = stations.plan(ctx, wt, feedback)
            st["plan_rounds"] += 1
            st["plan_approved"] = False
            st["design_approved"] = False   # a new plan gets a new design (pipeline.modes.design)
            if plan.get("questions"):
                since = host.comment(_questions(plan["questions"], ctx.t("gh.questions.plan"), plan.get("proposals"), ctx.lang))
                raise Park("plan_questions", since)
            st["phase"] = "plan_check"

        elif phase == "plan_check":
            plan = stations.load_plan(ctx)
            mode = ctx.mode("plan_check")
            if mode != "off":
                ticket = contracts.read_json(ctx.run_dir / "ticket.json", "ticket")
                result = stations.plan_check(ctx, wt, ticket)
                blocking = [f["text"] for f in result["findings"] if f["severity"] == "blocking"]
                ctx.emit("plan_check", "verdict", outcome=result["verdict"], detail=f"{len(blocking)} blocking")
                if result["verdict"] == "revise" and mode == "gate" and st["plan_rounds"] < cfg["max_plan_rounds"]:
                    st["plan_feedback"] = "\n".join(f"- {t}" for t in blocking) or "The plan check asked for a revision."
                    st["phase"] = "plan"
                    continue
            big = len(plan["tasks"]) > cfg["human_plan_approval_above"]["tasks"]
            if big and not st["plan_approved"] and stations.policy(ctx) == "assume":
                ctx.note(ctx.t("gh.plan.unapproved", n=len(plan["tasks"])))
            elif big and not st["plan_approved"]:
                tasks = "\n".join(f"- **{t['id']}** {t['title']}" for t in plan["tasks"])
                since = host.comment(ctx.t("gh.plan.approval", n=len(plan["tasks"]), summary=plan["summary"], tasks=tasks))
                raise Park("plan_approval", since)
            if not st.get("dry_run") and split.wanted(ctx, plan, issue):
                split.split(ctx, plan, issue)
                st["phase"] = "split"
                return "split"
            st["phase"] = "design"

        elif phase == "design":
            _design(ctx, wt)   # nothing to do unless pipeline.modes.design is on and a task changes the interface
            st["phase"] = "implement"

        elif phase == "implement":
            tasks = stations.load_plan(ctx)["tasks"]
            if st.get("wave"):   # a wave that ran on other runners (factory/distributed.py)
                distributed.finish(ctx, wt)
            workers.clean_up(ctx, tasks)   # folders of a run that was cut off
            while True:
                # Tasks that do not depend on each other and touch different files form a wave. Only as many run at
                # once as the budget left pays a full implementer run for: split thinner, every one of them runs
                # into its cap and the money is spent for nothing.
                per_run = float(ctx.cfg["roles"]["implementer"].get("budget_usd", 2.0))
                limit = max(1, min(int(cfg.get("parallel_tasks", 1)), int(ctx.budget_left() // per_run)))
                wave = workers.next_wave(tasks, st["done_tasks"], limit)
                if not wave:
                    break
                _time_check(ctx)
                checks.wait_for_disk(ctx, wt)
                if ctx.budget_left() < per_run / 2:
                    open_tasks = [t["id"] for t in tasks if t["id"] not in st["done_tasks"]]
                    raise Stop(ctx.t("gh.stop.budget_tasks", left=f"{ctx.budget_left():.2f}", tasks=", ".join(open_tasks),
                                     per_run=f"{per_run:.2f}", go=ctx.label("go")))
                if len(wave) == 1:
                    task = wave[0]
                    stations.implement(ctx, wt, task)
                    _commit(ctx, wt, f"{task['id']}: {task['title']}")
                    st["done_tasks"].append(task["id"])
                else:
                    if distributed.wanted(ctx):
                        distributed.hand_out(ctx, wt, wave)   # ends this run
                    workers.run_wave(ctx, wt, wave)
                    _keep_work(ctx, wt)
            st["phase"] = "checks"

        elif phase == "rework_judge":
            findings = _judge_findings(ctx)
            if findings is None:
                # No failed verdict to rework: a ticket that an earlier restart sent here by mistake (it had
                # stopped in phase judge for another reason than the judge). That restart counted a round the
                # judge never asked for. The run may have merged a newer base, so the checks look again first.
                st["round"] = max(1, st["round"] - 1)
                ctx.emit("pipeline", "guard", outcome="no_verdict", detail="rework_judge without a failed verdict")
                ctx.note(ctx.t("gh.rework.verdict_gone"))
            else:
                _rework(ctx, wt, "judge", findings)
            st["phase"] = "checks"

        elif phase == "rework_ci":
            # The project's CI was red on the pull request (deliver.ci_result): fix it, then the same way as before.
            _rework(ctx, wt, "ci", st.get("ci_findings") or "The project's CI failed on the pull request.")
            st["ci_findings"] = None
            st["phase"] = "checks"

        elif phase == "rework_human":
            # The owner requested changes on the pull request (deliver.human_review): their points go to the
            # implementer, then checks and review run again and the pull request is updated.
            from . import deliver
            findings = st.get("human_findings")
            if findings:
                _rework(ctx, wt, "human", deliver.human_findings_text(findings))
                st["human_reworked"] = True   # deliver answers under the owner's comments once the push is out
            st["phase"] = "checks"

        elif phase == "rework_pr":
            # The PR agent holds the delivered pull request for something an agent can repair
            # (deliver.pr_agent_rework): a conflict with the base first, then its other points.
            _resolve_base(ctx, wt)
            findings = st.get("pr_findings")
            if findings:
                _rework(ctx, wt, "pr_agent", findings)
                st["pr_findings"] = None
            st["phase"] = "checks"

        elif phase == "rework_base":
            # GitHub reported the pull request as conflicting with its base (deliver.base_conflict).
            _resolve_base(ctx, wt)
            st["phase"] = "checks"

        elif phase == "checks":
            # Whatever reached the branch, protected paths go to the review and the pull request as the base has
            # them: a commit made before the guard knew the right base must not slip through.
            _commit(ctx, wt, "restore protected paths", restore=True)
            _checks_and_review(ctx, wt)
            checks.size_limit(ctx, wt)
            host.push(wt, st["branch"])
            st["phase"] = "judge"
            return "ready_for_judge"

        elif phase == "judge":
            return "ready_for_judge"

        elif phase == "reverted":
            raise Stop(ctx.t("gh.stop.reverted"))

        else:
            raise Stop(ctx.t("gh.stop.phase", phase=phase))


def _design(ctx: Ctx, wt: Path) -> None:
    """The designer, for a plan with interface tasks (factory/design.py). Raises Park when the owner is to approve the
    design; whatever goes wrong here is a note, never a reason for the ticket to stop."""
    st, host = ctx.status, ctx.host
    mode = design.mode(ctx, "design")
    if mode == "off" or st.get("design_approved"):
        return
    tasks = design.ui_tasks(ctx, stations.load_plan(ctx))
    if not tasks:
        ctx.emit("designer", "pipeline", outcome="skipped", detail="no interface task")
        return
    feedback, ctx.feedback = ctx.feedback, None
    _time_check(ctx)
    kept = design.keep(ctx)   # before pen_file, which makes the folder and an empty document in it
    pen = design.pen_file(ctx, wt)
    new_file = pen.stat().st_size == 0
    opened = design.open_in_app(ctx, pen)
    try:
        made, servers = stations.design(ctx, wt, tasks, feedback, opened)
    except StationError as exc:
        design.guard(ctx, wt)
        gitops.discard_changes(wt)   # half a design helps nobody; the tasks are built without one
        design.restore(ctx, kept)
        st["design_approved"] = True
        ctx.emit("designer", "pipeline", outcome="failed", detail=str(exc)[:200])
        ctx.note(ctx.t("gh.design.failed", error=str(exc)[:300]))
        return
    design.forget(kept)
    undone = design.guard(ctx, wt)
    if undone:
        ctx.emit("designer", "guard", outcome="reverted", detail="outside the design folder: " + ", ".join(undone)[:300])
    if new_file and pen.exists() and pen.stat().st_size == 0:
        pen.unlink()   # Pencil never saved it: no empty document on the branch
    screens = design.name_pictures(ctx, made.get("screens") or [])
    why = "" if screens else (servers.get("missing", {}).get("pencil") or opened
                              or ("" if "pencil" in (servers.get("offered") or []) else ctx.t("gh.design.no_pencil")))
    st["design_rounds"] = st.get("design_rounds", 0) + 1
    # The paths are relative to the ticket's folder on the state branch: each runner checks it out elsewhere.
    record = {"round": st["design_rounds"], "summary": made["summary"], "store": design.STORE, "folder": design.FOLDER,
              "spec": f"{design.FOLDER}/{design.SPEC}", "screens": design.publish(ctx, screens),
              "tasks": made.get("tasks") or [], "ui_tasks": [t["id"] for t in tasks], "pencil": bool(screens),
              "why": why[:300], "reference": made.get("reference"), "design_system": made.get("design_system")}
    st["design"] = record
    _commit(ctx, wt, f"design, round {st['design_rounds']}")   # only DESIGN.md or the project's own .pen file
    ctx.save(f"design, round {st['design_rounds']}")
    ctx.emit("designer", "pipeline", outcome="designed", detail=f"{len(screens)} pictures, round {st['design_rounds']}")
    gate = mode == "gate"
    if gate and stations.policy(ctx) == "assume":
        ctx.note(ctx.t("gh.design.unapproved"))
        gate = False
    last = st["design_rounds"] >= int(ctx.cfg["pipeline"].get("max_design_rounds") or 2)
    how = ("last" if last else "approve") if gate else "go"
    since = host.comment(design.comment(ctx, record, how))
    if how == "approve":
        raise Park("design_approval", since)
    st["design_approved"] = True


def _design_check(ctx: Ctx, wt: Path) -> bool:
    """The design check after green checks (factory/design.py). False when it sent the change back for rework."""
    st = ctx.status
    mode = design.mode(ctx, "design_check")
    if mode == "off" or not st.get("design"):
        return True
    designed, built = design.pictures(ctx)
    if not built:
        st["design_check"] = {"verdict": "skipped", "why": ctx.t("gh.design.check_no_pictures")}
        ctx.emit("design_check", "verdict", outcome="skipped", detail="no pictures of the build")
        return True
    try:
        result = stations.design_check(ctx, wt, designed, built)
    except StationError as exc:
        st["design_check"] = {"verdict": "skipped", "why": str(exc)[:300]}
        ctx.emit("design_check", "verdict", outcome="skipped", detail=str(exc)[:200])
        return True
    st["design_check"] = {k: result.get(k) or [] for k in ("blocking", "minor", "pairs")} | {"verdict": result["verdict"]}
    ctx.emit("design_check", "verdict", outcome=result["verdict"], detail=f"{len(result['blocking'])} blocking")
    if result["verdict"] != "changes" or mode != "gate":
        return True
    if st["rework_rounds"] >= ctx.cfg["pipeline"]["max_rework_rounds"]:
        # The checks are green; more rounds about the look would stop the ticket. The owner sees the pairs in the PR.
        ctx.note(ctx.t("gh.design.check_open", points=len(result["blocking"])))
        return True
    findings = "\n".join(f"- {f['screen']}: {f['text']}" for f in result["blocking"]) or "The design check asked for changes."
    _rework(ctx, wt, "design", findings)
    return False


def _resolve_base(ctx: Ctx, wt: Path) -> None:
    """Merge the newest base into the ticket branch and let the implementer resolve the conflict, as one more round
    of rework. Checks, review and judge then look at the merged result like at any other round. A conflict the
    implementer leaves unresolved stops the ticket, with the branch as it was."""
    base = gitops.git(ctx.repo, "rev-parse", ctx.base_ref, check=False)
    if not base or gitops.git_ok(wt, "merge-base", "--is-ancestor", base, "HEAD"):
        return
    author, before = ctx.cfg["delivery"]["author"], gitops.git(wt, "rev-parse", "HEAD")
    files = gitops.merge_open(wt, base, author)
    if files is None:   # merges cleanly here: GitHub's view was older than the base this run sees
        _base_taken_in(ctx, wt, base, [])
        return
    listed = "\n".join(f"- `{f}`" for f in files)
    findings = (f"The base branch `{ctx.base_branch}` changed the same lines as this ticket, so its pull request can "
                f"no longer be merged. The newest `{ctx.base_branch}` ({base[:7]}) is being merged into this branch "
                "right now (the merge is open: do not commit, do not abort it), and these files hold conflict "
                f"markers:\n\n{listed}")
    if ctx.feedback:
        findings += "\n\nGuidance from the owner of the repository:\n" + ctx.feedback
        ctx.feedback = None

    def back() -> None:
        if gitops.merging(wt):
            gitops.abort_merge(wt)
        gitops.git(wt, "reset", "--quiet", "--hard", before)

    try:
        stations.rework(ctx, wt, "base", findings, escalate=False)
    except BaseException:
        back()
        raise
    ctx.status["rework_rounds"] += 1
    left = gitops.conflict_markers(wt, files)
    if left:
        back()
        raise Stop(ctx.t("gh.stop.conflict_left", base=ctx.base_branch, files=", ".join(left)))
    _base_taken_in(ctx, wt, base, files)


def _base_taken_in(ctx: Ctx, wt: Path, base: str, files: list[str]) -> None:
    """The base is merged: commit the merge, move the ticket's base point, say so, and push."""
    if gitops.merging(wt):
        # No path guard here: the merge brings the base's own changes to protected paths. The checks phase restores
        # protected paths against the new base point, which catches what the implementer may have touched.
        gitops.finish_merge(wt, f"merge {ctx.base_branch} into the ticket branch\n\nTicket: #{ctx.ticket}",
                            ctx.cfg["delivery"]["author"])
    if not gitops.git_ok(wt, "merge-base", "--is-ancestor", base, "HEAD"):
        raise Stop(ctx.t("gh.stop.base_missing", base=ctx.base_branch, sha=base[:7]))
    ctx.status["base_sha"] = base_point(ctx, wt) or ctx.status["base_sha"]
    solved = f", Konflikt gelöst in {', '.join(files)}" if files else ""
    ctx.emit("pipeline", "pipeline", outcome="base_merged", detail=f"{ctx.base_ref} {base[:7]}{solved}"[:300])
    ctx.note(ctx.t("gh.base.taken_in", base=ctx.base_branch, sha=base[:7],
                   solved=ctx.t("gh.base.taken_in.solved", files=", ".join(files)) if files else ""))
    _keep_work(ctx, wt)


def _rework(ctx: Ctx, wt: Path, source: str, findings: str, open_findings: int | None = None) -> None:
    """One more round for the implementer. The round limit counts rounds that got nowhere: a review that names
    fewer blocking points than the round before shows the work converging (one ticket went 5, 2, 1 and
    was stopped at 1), so that round is free, up to twice the limit."""
    st, cfg = ctx.status, ctx.cfg["pipeline"]
    limit = cfg["max_rework_rounds"]
    converging = open_findings is not None and open_findings < st.get("open_findings", open_findings + 1) \
        and "open_findings" in st
    if open_findings is not None:
        st["review_stalled"] = 0 if converging or "open_findings" not in st else st.get("review_stalled", 0) + 1
        st["open_findings"] = open_findings
    exhausted = st["rework_rounds"] >= 2 * limit or (st["rework_rounds"] >= limit and not converging)
    if source == "review" and (exhausted or st.get("review_stalled", 0) >= 2):
        # Checks still gate: the change is green. More rounds of the same open points cost money and leave the work
        # unseen (two tickets stopped after six rejections each); the owner decides on the PR.
        raise ReviewOpen(ctx.t("gh.review.still_open", rounds=st["rework_rounds"], points=open_findings))
    if exhausted:
        raise Stop(ctx.t("gh.stop.rework_exhausted", rounds=st["rework_rounds"], source=source, findings=findings[:1500]))
    if st["rework_rounds"] >= limit:
        ctx.note(ctx.t("gh.rework.over_limit", round=st["rework_rounds"] + 1, limit=limit, source=source, points=open_findings))
    if ctx.feedback:
        findings += ("\n\nGuidance from the owner of the repository, written after the factory stopped. "
                     "Where it differs from the ticket, the guidance wins:\n" + ctx.feedback)
        ctx.feedback = None
    stations.rework(ctx, wt, source, findings, escalate=st["rework_rounds"] >= cfg["escalate_after"])
    st["rework_rounds"] += 1
    _commit(ctx, wt, f"rework after {source}, round {st['rework_rounds']}")


def _checks_and_review(ctx: Ctx, wt: Path) -> None:
    """Checks always gate. The review gates only in gate mode; in advisory mode it is recorded."""
    ticket = contracts.read_json(ctx.run_dir / "ticket.json", "ticket")
    while True:
        ctx.checkpoint("checks")
        _time_check(ctx)
        checks.wait_for_disk(ctx, wt)
        results = checks.run_all(ctx, wt)
        failed = [r for r in results if not r.ok]
        ctx.emit("checks", "verdict", outcome="fail" if failed else "pass",
                 detail=", ".join(r.name for r in failed) or None)
        if not failed:
            warm.keep(ctx.profile, ctx.repo, wt)   # the next ticket on this runner starts from this state
        if failed:
            _rework(ctx, wt, "checks", stations.triage(ctx, wt, failed))
            continue
        # Before the review, so the reviewer sees this round's pictures. An interface change without any gets the
        # photographer once per ticket; what is still missing then is said on the board and in the pull request.
        evidence.ensure(ctx, wt, evidence.gather(ctx, wt), lambda files: stations.photograph(ctx, wt, files))
        floormap.overlay(ctx, wt)  # where on the project's floor plan this change lies (never stops the ticket)
        if not _design_check(ctx, wt):
            continue   # sent back for the look: checks again first
        mode = ctx.mode("review")
        if mode == "off":
            if not _browser_test(ctx, wt):
                continue
            return
        try:   # the reviewer's model may depend on it (roles.reviewer.by_size)
            checks.count_lines(ctx, wt)
        except gitops.GitError:
            pass
        result = stations.review(ctx, wt, ticket)
        ctx.emit("review", "verdict", outcome=result["verdict"], detail=f"{len(result['blocking'])} blocking",
                 categories=quality.categories(result["blocking"]) or None,
                 changed_lines=ctx.status.get("changed_lines"))   # to compare models chosen by size by outcome
        if result["verdict"] == "changes" and mode == "gate":
            findings = "\n".join(
                f"- {f.get('file', '')}{':' + str(f['line']) if f.get('line') else ''} {f['text']}".replace("-  ", "- ")
                for f in result["blocking"]) or "The reviewer asked for changes without listing blocking points."
            try:
                _rework(ctx, wt, "review", findings, open_findings=len(result["blocking"]))
            except ReviewOpen as open_review:
                ctx.emit("review", "pipeline", outcome="escalated", detail=f"{len(result['blocking'])} blocking")
                ctx.note(str(open_review))
                return
            continue
        if not _browser_test(ctx, wt):
            continue   # sent back: checks and review again first
        return


def _browser_test(ctx: Ctx, wt: Path) -> bool:
    """The tester after the review (factory/tester.py): the running app in a real browser, against the acceptance
    criteria. False when it sent the change back for rework (gate mode)."""
    found = tester.run(ctx, wt, lambda url, files: stations.browser_test(ctx, wt, url, files))
    if not found:
        return True
    if ctx.status["rework_rounds"] >= ctx.cfg["pipeline"]["max_rework_rounds"]:
        # The checks and the review are content; more rounds about what the browser shows would stop the ticket.
        # The owner sees the result with its screenshots in the pull request.
        ctx.note(ctx.t("gh.tester.open", points=len(tester.failures(ctx.status["tester"])) or 1))
        return True
    _rework(ctx, wt, "tester", found)
    return False
