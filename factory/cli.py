"""Command line of the factory. Every stage is one command, so any scheduler can call it."""
from __future__ import annotations

import argparse
import json
import os
import re
import signal
import sys
import threading
import time
from pathlib import Path

import yaml

from . import backlog, contracts, deliver as delivery, floormap, gitops, harness, judge as judging, machine, orchestrator, pipeline, plugins, pragent, projectci, report
from .config import check, deep_merge, load_config, workdir
from .context import Ctx, new_status
from . import compare, docs, maintenance, quality, sandbox, security
from .hosts import GitHubHost, LocalHost
from .state import BranchState, LocalState

UNSAVED = orchestrator.STATE_PUSH   # the words the orchestrator knows a stop of the factory's own making by

PROFILE = ".factory/profile.yaml"


def load_profile(repo: Path, ref: str) -> dict:
    try:
        text = gitops.git(repo, "show", f"{ref}:{PROFILE}")
    except gitops.GitError as exc:
        raise SystemExit(f"{PROFILE} not found at {ref}. A project needs a profile before the factory can work on it.") from exc
    return contracts.validate(yaml.safe_load(text), "profile")


def _base(repo: Path, local: bool) -> tuple[str, str]:
    """(ref the ticket branch starts from, name of the branch a pull request targets)"""
    if local:
        return "HEAD", gitops.git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    branch = os.environ.get("FACTORY_BASE") or gitops.git(
        repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD").split("/", 1)[-1]
    return f"origin/{branch}", branch


def make_ctx(args, *, local: bool, with_state: bool = True) -> Ctx:
    repo = Path(args.repo).resolve()
    base_ref, base_branch = _base(repo, local)
    profile = load_profile(repo, base_ref)
    cfg = check(deep_merge(load_config(), profile.get("overrides")), f"{PROFILE} (overrides)")
    if getattr(args, "budget", None):
        cfg["limits"]["budget_usd_per_ticket"] = args.budget
    wd = workdir(repo)
    if local and getattr(args, "harness", None):   # a comparison run: every role in this harness, in a workdir of its own
        cfg = check(compare.in_harness(cfg, args.harness), f"--harness {args.harness}")
        wd = compare.place(wd, args.harness)
    ctx = Ctx(cfg=cfg, profile=profile, repo=repo, workdir=wd, ticket=args.issue, run_dir=wd,
              status=new_status(args.issue), base_ref=base_ref, base_branch=base_branch)
    if not with_state:
        return ctx
    ctx.store = LocalState(wd / "state") if local else BranchState(
        repo, cfg["storage"]["branch"], wd, cfg["delivery"]["author"])
    _STORES.append((ctx, ctx.store))
    ctx.run_dir = ctx.store.open(args.issue)
    if (ctx.run_dir / "status.json").exists():
        ctx.status = contracts.read_json(ctx.run_dir / "status.json", "status")
    ctx.host = LocalHost(Path(args.issue_file), args.issue, ctx.run_dir) if local else GitHubHost(repo, args.issue)
    ctx.host.lang = ctx.lang   # the few texts a host writes itself
    return ctx


_STORES: list = []   # the state stores this process opened: main() settles them when the command ends


def _settle() -> int:
    """A save that lost its race all the way gets one more try now. Returns the exit code that adds: 1 when a
    ticket's state is neither on the state branch nor on its rescue branch."""
    code = 0
    while _STORES:
        ctx, store = _STORES.pop()
        try:
            how = store.settle()
        except Exception as exc:
            how = "lost"
            print(f"[factory] state not settled: {exc}", flush=True)
        if how == "rescued":
            print(f"[factory] #{ctx.ticket}: the state is on its rescue branch; the next run of the ticket takes it in",
                  flush=True)
        elif how == "lost":
            code = 1
            print(f"[factory] #{ctx.ticket}: the work of this run is done, but its state could not be saved "
                  f"({UNSAVED}). The orchestrator starts the ticket again from the last saved phase.", flush=True)
            try:
                ctx.host.comment(ctx.t("gh.unsaved", branch=ctx.cfg["storage"]["branch"], why=UNSAVED))
            except Exception as exc:
                print(f"[factory] could not say so on the issue: {exc}", flush=True)
    return code


def _output(**values) -> None:
    for key, value in values.items():
        print(f"[factory] {key}={value}", flush=True)
    target = os.environ.get("GITHUB_OUTPUT")
    if target:
        with open(target, "a") as fh:
            fh.writelines(f"{k}={v}\n" for k, v in values.items())


def _measured(ctx, job: str, meter) -> None:
    """What the job used goes into the ticket's events: the board and the closing report show it."""
    try:
        res = meter.result()
        if res["minutes"] >= 1:
            ctx.emit("pipeline", "pipeline", outcome="resources", job=job, detail="Rechner: " + machine.describe(res), **res)
            ctx.publish(every=0)
    except Exception as exc:   # a measurement never decides a ticket
        print(f"[factory] could not record what the job used: {exc}", flush=True)


def cmd_work(args) -> int:
    ctx = make_ctx(args, local=False)
    with machine.Meter(ctx.cfg) as meter:
        outcome = pipeline.work(ctx)
    _measured(ctx, "work", meter)
    # wave: the tasks the workflow starts one job each for (pipeline.distributed_workers); always valid JSON
    wave = (ctx.status.get("wave") or {}).get("tasks") or [] if outcome == "wave" else []
    _output(status=outcome, branch=ctx.status.get("branch") or "", wave=json.dumps(wave))
    if outcome in ("waiting_human", "rejected", "failed", "done", "split", "aborted"):   # this ticket's slot is free again
        _hand_on(ctx)
    return 0


def cmd_worker(args) -> int:
    """One task of a wave that the work job handed out, on this runner (factory/distributed.py)."""
    from . import distributed
    ctx = make_ctx(args, local=False)
    result = distributed.work(ctx, args.task)
    _output(status="failed" if result.get("error") else "done" if result else "ignored")
    return 0


def cmd_combine(args) -> int:
    """After the worker jobs of a wave: their commits go onto the ticket branch, and a new run goes on."""
    ctx = make_ctx(args, local=False)
    outcome = pipeline.combine(ctx)
    _output(status=outcome)
    if outcome == "failed":
        _hand_on(ctx)
    return 0


def _hand_on(ctx) -> None:
    try:
        decisions: list = []
        if orchestrator.start_queued(ctx, decisions):
            orchestrator.record(ctx, f"Ticket #{ctx.ticket} gab seinen Platz frei", decisions)
    except Exception as exc:   # the ticket's own result stands; the sweep tries again later
        print(f"[factory] could not start a waiting ticket: {exc}", flush=True)


def cmd_judge(args) -> int:
    ctx = make_ctx(args, local=False, with_state=False)
    ctx.host = GitHubHost(ctx.repo, args.issue)   # the scenario writer reads the issue
    scenarios = Path(args.scenarios).resolve() if args.scenarios else None
    judging.run_judge(ctx, Path(args.repo).resolve(), scenarios, Path(args.out).resolve())
    return 0


def _read_verdict(path: str | None) -> dict | None:
    if path and Path(path).exists():
        return contracts.read_json(Path(path), "verdict")
    return None


def cmd_deliver(args) -> int:
    ctx = make_ctx(args, local=False)
    _output(status=delivery.deliver(ctx, _read_verdict(args.verdict)))
    _hand_on(ctx)
    return 0


def cmd_orchestrate(args) -> int:
    """Look after every ticket of the project: restart what broke off, catch up on CI, start what waits."""
    from types import SimpleNamespace
    args.issue = 0   # the sweep is about every ticket, not one
    ctx = make_ctx(args, local=False, with_state=False)
    ctx.store = BranchState(ctx.repo, ctx.cfg["storage"]["branch"], ctx.workdir, ctx.cfg["delivery"]["author"])
    ctx.host = GitHubHost(ctx.repo, 0)
    started_at = time.time()
    done = orchestrator.sweep(ctx, lambda n: make_ctx(SimpleNamespace(repo=args.repo, issue=n, budget=None), local=False))
    _output(**{k: ",".join(str(x) for x in done[k]) for k in ("restarted", "ci", "conflicts", "started", "left")})
    helpers = {"pr_mode": pragent.settings(ctx.cfg)["mode"]}   # the board shows the PR agent as on or off
    if pragent.settings(ctx.cfg)["mode"] != "off":
        try:   # every open pull request: a review for each new head, a merge for each that passes
            prs = pragent.sweep(ctx, done["decisions"], review_now=lambda n: pragent.run(ctx, n))
            helpers["prs"] = prs.pop("open", [])   # for the board: one review-only card per open pull request
            helpers["pr_agent"] = ", ".join(f"{k} {','.join(map(str, v))}" for k, v in prs.items() if v) or "nichts zu tun"
            _output(pr_agent=helpers["pr_agent"])
        except Exception as exc:   # the PR agent must not fail the sweep
            helpers["pr_agent"] = f"Fehler: {exc}"[:300]
            print(f"[factory] PR agent: {exc}", flush=True)
    if security.settings(ctx.cfg)["enabled"]:
        try:   # merges after the station's marker that had no run, and the full scan when it is due (factory/security.py)
            helpers["security"] = security.tick(ctx, done["decisions"],
                                                run_now=lambda task: run_inline(ctx, task, done["decisions"]))
            _output(security=helpers["security"])
        except Exception as exc:   # the security station must not fail the sweep
            helpers["security"] = f"Fehler: {exc}"[:300]
            print(f"[factory] security station: {exc}", flush=True)
    if docs.settings(ctx.cfg)["enabled"]:
        try:   # one docs run over the merges since the station's marker, when none is open (factory/docs.py)
            helpers["docs"] = docs.tick(ctx, done["decisions"], run_now=lambda task: run_inline(ctx, task, done["decisions"]))
            _output(docs=helpers["docs"])
        except Exception as exc:   # the docs station must not fail the sweep
            helpers["docs"] = f"Fehler: {exc}"[:300]
            print(f"[factory] docs station: {exc}", flush=True)
    if (ctx.cfg.get("backlog") or {}).get("enabled"):
        try:
            helpers["backlog"] = backlog.tick(ctx, ctx.host)
            _output(backlog=helpers["backlog"])
        except Exception as exc:   # a failed proposal round must not fail the sweep
            helpers["backlog"] = f"Fehler: {exc}"[:300]
            print(f"[factory] backlog planner: {exc}", flush=True)
    if (ctx.cfg.get("map") or {}).get("enabled"):
        try:   # last: the base branch's floor plan, drawn again once it moved (factory/floormap.py)
            helpers["map"] = floormap.tick(ctx)
            _output(map=helpers["map"])
        except Exception as exc:   # a map that could not be drawn must not fail the sweep
            helpers["map"] = f"Fehler: {exc}"[:300]
            print(f"[factory] floor plan: {exc}", flush=True)
    try:
        orchestrator.record(ctx, orchestrator.trigger(), done["decisions"], done["checked"], started_at, helpers, prune=True,
                            ci=projectci.known(ctx))
    except Exception as exc:   # the board misses one record; the sweep itself did its work
        print(f"[factory] could not record the sweep: {exc}", flush=True)
    return 0


def run_task(ctx, task: str) -> str:
    """One maintenance task (factory/maintenance.py), as the project's factory.yml names it in its input `maintenance`:

        after-merge:<N>    a pull request was merged: every station that runs after each merge (the security station)
        security:pr:<N>    the security station over merged pull request N (the sweep's catch-up)
        security:full      the security station over the whole repository
        docs:batch         the docs station over every pull request merged since its marker (the sweep starts it)
        docs:cleanup       the docs station's one-time cleanup of the whole documentation (by hand, or the board)
    """
    parts = task.strip().split(":")
    if len(parts) == 2 and parts[0] == "after-merge" and parts[1].isdigit():
        return "security " + security.run_after_merge(ctx, int(parts[1]), f"PR #{parts[1]} gemergt")
    if parts[:2] == ["security", "pr"] and len(parts) == 3 and parts[2].isdigit():
        return "security " + security.run_after_merge(ctx, int(parts[2]), f"PR #{parts[2]} nachgeholt")
    if parts == ["security", "full"]:
        return "security " + security.run_full(ctx, "Vollscan")
    if parts == ["docs", "batch"]:
        return "docs " + docs.run_batch(ctx, "gemergte Pull Requests")
    if parts == ["docs", "cleanup"]:
        return "docs " + docs.run_cleanup(ctx, "Aufräumen von Hand")
    raise SystemExit(f"[factory] unknown maintenance task: {task!r}")


def run_inline(ctx, task: str, decisions: list) -> str:
    """A maintenance task inside the orchestrator's own run (a factory.yml without the input `maintenance`): what it
    did goes into the sweep's decisions, as a run of its own would record it."""
    begun = orchestrator._now().strftime("%Y-%m-%dT%H:%M:%SZ")
    outcome = run_task(ctx, task)
    newest = (maintenance.runs(ctx.store, outcome.split(" ", 1)[0]) or [{}])[0]
    if str(newest.get("started") or "") >= begun:
        decisions.extend(maintenance.decisions(newest))
    return outcome


def cmd_maintenance(args) -> int:
    """A maintenance station's run: after a merge, or started by the sweep (factory/maintenance.py)."""
    args.issue = 0
    ctx = make_ctx(args, local=False, with_state=False)
    ctx.store = BranchState(ctx.repo, ctx.cfg["storage"]["branch"], ctx.workdir, ctx.cfg["delivery"]["author"])
    ctx.host = GitHubHost(ctx.repo, 0)
    ctx.host.lang = ctx.lang
    started_at = time.time()
    begun = orchestrator._now().strftime("%Y-%m-%dT%H:%M:%SZ")
    outcome = run_task(ctx, args.task)
    _output(status=outcome[:200])
    station, said = outcome.split(" ", 1)[0], outcome.split(" ", 1)[-1]
    if said != "off":
        # The board shows the run with the orchestrator's records: the pull requests it opened, its findings and cost.
        newest = (maintenance.runs(ctx.store, station) or [{}])[0]
        decisions = maintenance.decisions(newest) if str(newest.get("started") or "") >= begun else []
        try:
            orchestrator.record(ctx, f"Wartung: {args.task}", decisions, started_at=started_at,
                                helpers={station: said[:300]})
        except Exception as exc:
            print(f"[factory] could not record the maintenance run: {exc}", flush=True)
    return 0


def cmd_local(args) -> int:
    """The whole pipeline on this machine: no GitHub, state in a local folder."""
    ctx = make_ctx(args, local=True)
    if args.answer:
        ctx.host.answer(args.answer)
    plugins.fetch(ctx.cfg, ctx.workdir)
    outcome = pipeline.work(ctx)
    if outcome == "ready_for_judge":
        wt = ctx.workdir / f"wt-{ctx.ticket}"
        judge_ctx = make_ctx(args, local=True, with_state=False)
        judge_ctx.host = ctx.host   # the scenario writer reads the issue
        out = ctx.workdir / f"judge-{ctx.ticket}"
        verdict = judging.run_judge(judge_ctx, wt, Path(args.scenarios).resolve() if args.scenarios else None, out,
                                    evidence_from=ctx.run_dir)
        outcome = delivery.deliver(ctx, verdict)
    _output(status=outcome, branch=ctx.status.get("branch") or "", run_dir=ctx.run_dir,
            spent_usd=f"{ctx.status['spent_usd']:.2f}")
    return 0


def cmd_human_outcome(args) -> int:
    match = re.match(re.escape(load_config()["delivery"]["branch_prefix"]) + r"(\d+)-", args.branch)
    if not match:
        print(f"[factory] {args.branch} is not a factory branch", flush=True)
        return 0
    args.issue = int(match.group(1))
    ctx = make_ctx(args, local=False)
    delivery.human_outcome(ctx, args.merged == "true")
    return 0


def cmd_human_review(args) -> int:
    """The owner submitted a review on a pull request; on a factory branch it can send the ticket back."""
    match = re.match(re.escape(load_config()["delivery"]["branch_prefix"]) + r"(\d+)-", args.branch)
    if not match:
        print(f"[factory] {args.branch} is not a factory branch", flush=True)
        _output(status="ignored")
        return 0
    args.issue = int(match.group(1))
    ctx = make_ctx(args, local=False)
    _output(status=delivery.human_review(ctx, args.review))
    return 0


def cmd_ci_result(args) -> int:
    """A workflow of the project finished on a branch; on a factory branch that is the CI of its pull request.
    Green on the branch of a pull request the PR agent looks after: the agent tries its merge now (pragent.ci_green)."""
    match = re.match(re.escape(load_config()["delivery"]["branch_prefix"]) + r"(\d+)-", args.branch)
    if not match:
        print(f"[factory] {args.branch} is not a factory branch", flush=True)
        _output(status=(_pr_agent_ci(args) if args.conclusion == "success" else None) or "ignored")
        return 0
    args.issue = int(match.group(1))
    ctx = make_ctx(args, local=False)
    status = delivery.ci_result(ctx, args.workflow, args.conclusion, args.run_id, args.sha)
    if args.conclusion == "success" and status == "pass":   # deliver left it: maybe the PR agent's to merge now
        merged = _pr_agent_ci(args, ctx.store)
        status = "merged" if merged == "merged" else status
    _output(status=status)
    return 0


def _pr_agent_ci(args, store=None) -> str | None:
    """The CI turned green on args.branch: let the PR agent try the merge of its pull request now. Never fails the
    job: the sweep is still there. store: the state store this run already opened, if any."""
    from types import SimpleNamespace
    try:
        ctx = make_ctx(SimpleNamespace(**{**vars(args), "issue": 0}), local=False, with_state=False)
        if pragent.settings(ctx.cfg)["mode"] != "merge":
            return None
        ctx.store = store or BranchState(ctx.repo, ctx.cfg["storage"]["branch"], ctx.workdir, ctx.cfg["delivery"]["author"])
        ctx.host = GitHubHost(ctx.repo, 0)
        outcome = pragent.ci_green(ctx, args.branch, args.sha or None)
    except Exception as exc:
        print(f"[factory] PR agent after the CI: {str(exc)[:300]}", flush=True)
        return None
    print(f"[factory] PR agent after the CI on {args.branch}: {outcome}", flush=True)
    return outcome


def cmd_pr_review(args) -> int:
    """Review one pull request (the PR agent, factory/pragent.py) and merge it if it already passes."""
    args.issue = 0
    ctx = make_ctx(args, local=False, with_state=False)
    ctx.store = BranchState(ctx.repo, ctx.cfg["storage"]["branch"], ctx.workdir, ctx.cfg["delivery"]["author"])
    ctx.host = GitHubHost(ctx.repo, args.pr)
    _output(status=pragent.run(ctx, args.pr, wait=True))   # a run of its own: it may wait out min_age for the merge
    return 0


def cmd_route(args) -> int:
    """Which runner each job needs: the profile names a capability, the config says where it runs."""
    repo = Path(args.repo).resolve()
    profile = contracts.validate(yaml.safe_load((repo / PROFILE).read_text()), "profile")
    cfg = check(deep_merge(load_config(), profile.get("overrides")), f"{PROFILE} (overrides)")
    out = {}
    for job, default in cfg["runtime"]["jobs"].items():
        capability = (profile.get("runtime") or {}).get(job, default)
        target = cfg["runtime"]["capabilities"][capability]
        out[f"{job}_runner"] = json.dumps(target["runs_on"])
        out[f"{job}_sandboxed"] = "1" if target["provider"] == "github-hosted" else "0"
    judge = profile.get("judge") or {}
    out["scenarios_repo"] = judge.get("scenarios_repo", "")
    out["agent_version"] = cfg["agent"].get("version", "latest")
    # Every job installs the CLIs of the harnesses its roles run in: the judge job only the judge's.
    work_roles = [r for r in cfg["roles"] if r not in ("judge", "escalation")]
    out["work_install"] = " ".join(harness.install(cfg, work_roles))
    out["judge_install"] = " ".join(harness.install(cfg, ["judge"]))
    # The orchestrator's sweep runs agents too, where they are switched on: the cartographer, the backlog planner
    # and the PR agent, which reviews in the sweep when the project's factory.yml cannot start a review run.
    helpers = [role for role, key in (("cartographer", "map"), ("backlog", "backlog")) if (cfg.get(key) or {}).get("enabled")]
    helpers += ["pr_reviewer"] if pragent.settings(cfg)["mode"] != "off" else []
    helpers += ["pr_fixer"] if pragent.settings(cfg)["mode"] == "merge" and pragent.settings(cfg)["fix"] != "off" else []
    # A maintenance station runs inside the sweep when the project's factory.yml has no input `maintenance` yet.
    sec, doc = security.settings(cfg), docs.settings(cfg)
    helpers += ["security_triage", "security", "reviewer"] if sec["enabled"] else []
    helpers += ["docs_triage", "docs_writer", "reviewer"] if doc["enabled"] else []
    out["helper_install"] = " ".join(harness.install(cfg, list(dict.fromkeys(helpers))))
    out["maintenance"] = "1" if sec["enabled"] or doc["enabled"] else "0"   # maintenance.yml runs only then
    out["after_merge"] = "1" if sec["enabled"] and sec["after_each_merge"] else "0"   # and after a merge only then
    # agent.sandbox: native needs two programs on Linux that GitHub's runners do not bring (factory/sandbox.py).
    out["sandbox_install"] = " ".join(sandbox.LINUX_PACKAGES) if sandbox.mode(cfg) == "native" else ""
    _output(**out)
    return 0


def cmd_report(args) -> int:
    repo = Path(args.repo).resolve()
    cfg = load_config()
    wd = workdir(repo)
    store = LocalState(wd / "state") if args.local else BranchState(repo, cfg["storage"]["branch"], wd, cfg["delivery"]["author"])
    tickets = report.collect(store.tickets_dir())
    print(report.render(report.summarize(cfg, tickets)))
    print()
    print(quality.render(quality.collect(tickets)))
    return 0


def cmd_board(args) -> int:
    """Kanban board of all tickets, served on this machine."""
    from . import board, logstamp
    logstamp.install()   # the board's log is its output: every line gets the time it was written (UTC)
    cfg = load_config()
    conf = cfg.get("board") or {}
    repos = args.repos or conf.get("repos") or []
    local = args.local or conf.get("local") or []
    board.serve(repos, local, cfg["storage"]["branch"], args.port or conf.get("port", 8787), conf)
    return 0


def cmd_fetch_plugins(args) -> int:
    try:
        print("[factory] plugins:", ", ".join(plugins.fetch(load_config(), workdir(Path(args.repo).resolve()))) or "none")
    except plugins.PluginError as exc:   # the step fails with what broke, not with a traceback
        raise SystemExit(f"[factory] {exc}") from exc
    return 0


def cmd_validate(args) -> int:
    path = Path(args.file)
    try:
        if path.suffix == ".md":
            contracts.read_frontmatter(path, args.contract)
        elif path.suffix in (".yaml", ".yml"):
            contracts.validate(yaml.safe_load(path.read_text()), args.contract)
        else:
            contracts.read_json(path, args.contract)
    except contracts.ContractError as exc:
        print(f"{path}: {exc}")
        return 1
    print(f"{path}: fits {args.contract}/1")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="factory", description="Software Factory")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add(name, fn, *, issue=True):
        p = sub.add_parser(name)
        p.set_defaults(fn=fn)
        p.add_argument("--repo", default=".", help="product checkout")
        if issue:
            p.add_argument("--issue", type=int, required=True)
            p.add_argument("--budget", type=float, help="budget in USD for this ticket")
        return p

    add("work", cmd_work)
    add("worker", cmd_worker).add_argument("--task", required=True)
    add("combine", cmd_combine)
    p = add("judge", cmd_judge)
    p.add_argument("--scenarios")
    p.add_argument("--out", required=True)
    add("deliver", cmd_deliver).add_argument("--verdict")
    p = add("local", cmd_local)
    p.add_argument("--issue-file", required=True)
    p.add_argument("--scenarios")
    p.add_argument("--answer", help="answer of the owner to an open question")
    p.add_argument("--harness", help="comparison run: every station in this agent CLI (claude, codex), "
                                     "kept apart from the ordinary local run of the same ticket")
    p = add("human-outcome", cmd_human_outcome, issue=False)
    p.add_argument("--branch", required=True)
    p.add_argument("--merged", choices=["true", "false"], required=True)
    # The values come from the workflow_run event. On a runner they arrive as FACTORY_CI_* variables: a workflow
    # name has spaces and a branch name is chosen by whoever pushed it, so neither goes through a shell line.
    p = add("ci-result", cmd_ci_result, issue=False)
    for name in ("branch", "workflow", "conclusion", "run-id", "sha"):
        env = os.environ.get("FACTORY_CI_" + name.upper().replace("-", "_"))
        p.add_argument(f"--{name}", default=env or ("" if name == "sha" else None), required=env is None and name != "sha")
    # A branch name is chosen by whoever pushed it, so it arrives as a variable, not through a shell line.
    p = add("human-review", cmd_human_review, issue=False)
    for name, variable in (("branch", "FACTORY_HUMAN_REVIEW_BRANCH"), ("review", "FACTORY_HUMAN_REVIEW_ID")):
        env = os.environ.get(variable)
        p.add_argument(f"--{name}", default=env, required=env is None)
    add("orchestrate", cmd_orchestrate, issue=False)
    add("pr-review", cmd_pr_review, issue=False).add_argument("--pr", type=int, required=True)
    # The task comes from a workflow input; it arrives as a variable when set, never through a shell line.
    env = os.environ.get("FACTORY_MAINTENANCE_TASK")
    add("maintenance", cmd_maintenance, issue=False).add_argument("--task", default=env, required=env is None)
    add("route", cmd_route, issue=False)
    add("report", cmd_report, issue=False).add_argument("--local", action="store_true")
    add("fetch-plugins", cmd_fetch_plugins, issue=False)
    p = sub.add_parser("board")
    p.set_defaults(fn=cmd_board)
    p.add_argument("--repos", nargs="*", help="OWNER/REPO, default from factory.yaml")
    p.add_argument("--local", nargs="*", help="local state folders")
    p.add_argument("--port", type=int)
    p = sub.add_parser("validate")
    p.set_defaults(fn=cmd_validate)
    p.add_argument("contract")
    p.add_argument("file")

    args = ap.parse_args(argv)
    if args.cmd in ("work", "judge", "local", "deliver", "ci-result", "human-review") and threading.current_thread() is threading.main_thread():
        _end_with_the_run()
    try:
        code = args.fn(args)
        return _settle() or code
    finally:
        _settle()   # after an error too: the state this run committed must not stay behind
        if args.cmd in ("work", "judge", "deliver", "ci-result", "orchestrate", "maintenance") and os.environ.get("RUNNER_ENVIRONMENT") == "self-hosted":
            _tidy(args.repo)


def _tidy(repo: str) -> None:
    """A self-hosted runner keeps its checkout between jobs: repack its git store when it has grown (cleanup.tidy)."""
    from . import cleanup
    try:
        print(f"[factory] git store: {cleanup.tidy(Path(repo).resolve())}", flush=True)
    except Exception as exc:   # housekeeping must never fail the job
        print(f"[factory] git store not tidied: {exc}", flush=True)


def _end_with_the_run() -> None:
    """A cancelled run (the board's abort, a cancel on GitHub) sends SIGINT, then SIGTERM. A check started its
    commands in their own session; without this they would outlive the run and hold the runner."""
    from . import checks

    def stop(signum, frame):
        checks.kill_running()
        signal.signal(signum, signal.SIG_DFL)
        raise SystemExit(128 + signum)
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, stop)


if __name__ == "__main__":
    sys.exit(main())
