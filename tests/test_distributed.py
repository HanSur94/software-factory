"""A wave on several runners: one job per task (factory/distributed.py, pipeline.distributed_workers).

The three kinds of job run here one after the other in the same repository: the work job that hands the wave out,
one worker per task, and the job that collects. What a job knows of the others is only what is in the ticket's
state and on the branches, as on real runners.
"""
import json
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from conftest import sh
from factory import cli, distributed, events, pipeline, stations
from factory.config import ROOT, load_config
from factory.gitops import git_net
from factory.hosts import LocalHost
from factory.state import BranchState
from test_workers import use


@pytest.fixture(autouse=True)
def not_on_a_runner(monkeypatch):
    """A test says itself where a job runs. On GitHub's own runner the real runner's name would get into the texts."""
    for name in ("GITHUB_ACTIONS", "RUNNER_NAME", "RUNNER_ENVIRONMENT", "GITHUB_JOB"):
        monkeypatch.delenv(name, raising=False)


def job(product):
    """A fresh job: nothing in memory, only the ticket's state."""
    return cli.make_ctx(Namespace(repo=str(product.repo), issue=1, issue_file=str(product.issue), budget=None), local=True)


def out(monkeypatch):
    monkeypatch.setattr(distributed, "wanted", lambda ctx: True)


def parts(tid, cwd):
    if tid == "T3":
        (cwd / "sum.md").write_text((cwd / "one.md").read_text() + (cwd / "two.md").read_text())
    else:
        (cwd / ("one.md" if tid == "T1" else "two.md")).write_text(f"# {tid}\n")


def test_a_wave_runs_as_one_job_per_task_and_lands_like_a_local_wave(product, monkeypatch):
    out(monkeypatch)
    folders = {}
    use(monkeypatch, lambda tid, cwd: (folders.setdefault(tid, cwd), parts(tid, cwd)))

    # the work job: plans, then hands the wave out instead of running it
    assert cli.main(product.args) == 0
    st = product.status()
    assert st["phase"] == "implement" and st["current"] == "implementer" and st["done_tasks"] == []
    assert st["wave"]["tasks"] == ["T1", "T2"] and st["wave"]["base"] == sh(product.repo, "git", "rev-parse", st["branch"])
    assert st["wave"]["share"] == pytest.approx((load_config()["limits"]["budget_usd_per_ticket"] - st["spent_usd"]) / 2)
    assert [w["task"] for w in st["workers"]] == ["T1", "T2"] and st["workers"][0]["branch"] == st["branch"] + "--T1"
    assert folders == {}                                                    # nothing was implemented in this job
    handed = [e for e in product.events() if e.get("outcome") == "parallel"]
    assert len(handed) == 1 and handed[0]["detail"] == "T1, T2 gleichzeitig, jeder auf einem eigenen Runner"

    # two worker jobs, each for one task
    first = distributed.work(job(product), "T1")
    second = distributed.work(job(product), "T2")
    assert first["sha"] and second["sha"] and not first["error"] and first["sha"] != second["sha"]
    assert folders["T1"].name == "wt-1-T1" and folders["T2"].name == "wt-1-T2" and not folders["T1"].exists()
    assert sh(product.repo, "git", "show", f"{st['branch']}--T1:one.md") == "# T1"
    assert sh(product.repo, "git", "ls-tree", "--name-only", f"{st['branch']}--T1") == ".factory\nREADME.md\none.md"   # T1 does not see T2
    # every worker writes into its own folder of the state; the ticket's own files are untouched
    own = product.run_dir / "workers" / "T1"
    assert json.loads((own / "result.json").read_text())["task"] == "T1" and (own / "plan.md").exists()
    assert [e["task"] for e in map(json.loads, (own / "events.jsonl").read_text().splitlines()) if e["kind"] == "agent"] == ["T1"]
    assert product.status() == st and not [e for e in product.events() if e.get("task") in ("T1", "T2")]
    assert distributed.work(job(product), "T3") == {}                       # not part of the wave: nothing happens

    # the job after them
    assert pipeline.combine(job(product)) == "continued"
    st = product.status()
    assert st["wave"] is None and st["workers"] == [] and st["done_tasks"] == ["T1", "T2"]
    assert not (product.run_dir / "workers").exists() and "--T" not in sh(product.repo, "git", "branch", "--list")
    assert json.loads((product.run_dir / "dispatched.jsonl").read_text().splitlines()[-1]) == {"issue": 1}   # the next run
    assert pipeline.combine(job(product)) == "nothing"                      # a second collecting job changes nothing

    # the run that goes on
    assert cli.main(product.args) == 0
    st = product.status()
    assert st["phase"] == "delivered" and st["done_tasks"] == ["T1", "T2", "T3"] and folders["T3"].name == "wt-1"
    assert sh(product.repo, "git", "show", f"{st['branch']}:sum.md") == "# T1\n# T2"
    subjects = sh(product.repo, "git", "log", "--format=%s", f"main..{st['branch']}").splitlines()
    assert subjects == ["T3: Put them together", "T2: Part two", "T1: Part one"]   # as a local wave leaves it
    # the workers' runs are the ticket's own now: each event once, every run with its own number, log and session
    runs = [e for e in product.events() if e["kind"] == "agent"]
    assert sorted(e["task"] for e in runs if e["station"] == "implementer") == ["T1", "T2", "T3"]
    assert len({e["seq"] for e in runs}) == len(runs)
    for run in runs:
        assert len(list((product.run_dir / "logs").glob(f"{run['seq']:02d}-*.md"))) == 1, run
    assert len(list((product.run_dir / "logs").glob("*-implementer.md"))) == 3
    assert [e["ts"] for e in product.events()] == sorted(e["ts"] for e in product.events())


def test_a_commit_that_does_not_fit_runs_again_in_the_next_run(product, monkeypatch):
    out(monkeypatch)
    calls = []

    def implement(tid, cwd):
        calls.append((tid, cwd.name))
        if tid == "T3":
            (cwd / "sum.md").write_text("sum\n")
            return
        shared = cwd / "shared.md"                                          # both write a file neither announced
        shared.write_text((shared.read_text() if shared.exists() else "") + f"{tid}\n")
    use(monkeypatch, implement)

    assert cli.main(product.args) == 0
    distributed.work(job(product), "T1")
    distributed.work(job(product), "T2")
    assert pipeline.combine(job(product)) == "continued"
    st = product.status()
    assert st["done_tasks"] == ["T1"] and st["wave"] == {"again": ["T2"]}
    conflict = [e for e in product.events() if e.get("outcome") == "parallel_conflict"]
    assert len(conflict) == 1 and conflict[0]["detail"].startswith("T2 passte nicht")

    assert cli.main(product.args) == 0
    st = product.status()
    assert st["phase"] == "delivered" and st["done_tasks"] == ["T1", "T2", "T3"] and st["wave"] is None
    assert calls == [("T1", "wt-1-T1"), ("T2", "wt-1-T2"), ("T2", "wt-1"), ("T3", "wt-1")]
    assert sh(product.repo, "git", "show", f"{st['branch']}:shared.md") == "T1\nT2"


def test_a_worker_job_that_never_reported_has_its_task_run_again(product, monkeypatch):
    out(monkeypatch)
    calls = []
    use(monkeypatch, lambda tid, cwd: (calls.append((tid, cwd.name)), parts(tid, cwd)))
    assert cli.main(product.args) == 0
    distributed.work(job(product), "T1")                                    # the job for T2 was cut off
    assert pipeline.combine(job(product)) == "continued"
    st = product.status()
    assert st["done_tasks"] == ["T1"] and st["wave"] == {"again": ["T2"]}
    assert "T2 kam von seinem Runner nicht zurück" in [e for e in product.events() if e.get("outcome") == "parallel_conflict"][0]["detail"]
    assert cli.main(product.args) == 0
    assert product.status()["phase"] == "delivered" and calls[-2:] == [("T2", "wt-1"), ("T3", "wt-1")]


def test_a_failed_worker_stops_the_ticket_and_keeps_what_the_others_finished(product, monkeypatch):
    out(monkeypatch)
    broken = {"T2": True}

    def implement(tid, cwd):
        if broken.get(tid):
            raise stations.StationError("implementer", "the model gave up")
        parts(tid, cwd)
    use(monkeypatch, implement)

    assert cli.main(product.args) == 0
    assert distributed.work(job(product), "T1")["error"] is None
    assert distributed.work(job(product), "T2")["error"] == "implementer: the model gave up"
    assert pipeline.combine(job(product)) == "failed"
    st = product.status()
    assert st["phase"] == "implement" and st["stopped"] == "Arbeiter T2: implementer: the model gave up"
    assert st["done_tasks"] == ["T1"] and st["wave"] is None and st["workers"] == []
    assert sh(product.repo, "git", "show", f"{st['branch']}:one.md") == "# T1"
    assert not (product.run_dir / "dispatched.jsonl").exists()              # no run goes on by itself

    broken.clear()                                                          # the owner starts it again
    monkeypatch.setattr(distributed, "wanted", lambda ctx: False)
    assert cli.main(product.args) == 0
    st = product.status()
    assert st["phase"] == "delivered" and st["done_tasks"] == ["T1", "T2", "T3"]


def test_the_next_run_collects_a_wave_no_job_collected(product, monkeypatch):
    out(monkeypatch)
    use(monkeypatch, parts)
    assert cli.main(product.args) == 0
    distributed.work(job(product), "T1")
    distributed.work(job(product), "T2")
    # the collecting job never ran: the next work job does it before anything else
    assert cli.main(product.args) == 0
    st = product.status()
    assert st["phase"] == "delivered" and st["done_tasks"] == ["T1", "T2", "T3"] and st["wave"] is None
    assert not (product.run_dir / "workers").exists()


def test_what_the_workers_spent_counts_for_the_ticket(product, monkeypatch):
    out(monkeypatch)
    use(monkeypatch, parts)
    assert cli.main(product.args) == 0
    before = product.status()["spent_usd"]
    for tid, usd in (("T1", 0.4), ("T2", 0.25)):
        ctx = job(product)
        real = stations.implement
        monkeypatch.setattr(stations, "implement", lambda own, path, task, budget_cap=None, usd=usd, real=real: (
            real(own, path, task, budget_cap=budget_cap), own.spend(usd)))
        assert distributed.work(ctx, tid)["spent_usd"] == pytest.approx(usd)
        monkeypatch.setattr(stations, "implement", real)
    assert pipeline.combine(job(product)) == "continued"
    assert product.status()["spent_usd"] == pytest.approx(before + 0.65)


# ---- on separate machines, with a real remote ----------------------------------------------

class Remote(LocalHost):
    """The issue is a file, but the code and the state go to a real remote, as on runners."""
    remote = True

    def push(self, worktree, branch):
        git_net(worktree, "push", "--quiet", "origin", f"HEAD:refs/heads/{branch}")


def runner(product, tmp_path, monkeypatch, name):
    """A runner of its own: its own clone, its own scratch space, the state from the remote."""
    repo = tmp_path / name / "product"
    repo.parent.mkdir()
    sh(tmp_path, "git", "clone", "-q", str(tmp_path / "origin.git"), str(repo))
    monkeypatch.setenv("FACTORY_WORKDIR", str(tmp_path / name / "work"))
    ctx = cli.make_ctx(Namespace(repo=str(repo), issue=1, issue_file=str(product.issue), budget=None), local=True,
                       with_state=False)
    ctx.store = BranchState(repo, "factory-state", ctx.workdir, ctx.cfg["delivery"]["author"])
    ctx.run_dir = ctx.store.open(1)
    if (ctx.run_dir / "status.json").exists():
        ctx.status = json.loads((ctx.run_dir / "status.json").read_text())
    ctx.host = Remote(product.issue, 1, ctx.run_dir)
    ctx.base_ref = "origin/main"
    return ctx


def test_three_runners_and_a_remote(product, tmp_path, monkeypatch):
    out(monkeypatch)
    use(monkeypatch, parts)
    origin = tmp_path / "origin.git"
    sh(tmp_path, "git", "clone", "-q", "--bare", str(product.repo), str(origin))

    assert pipeline.work(runner(product, tmp_path, monkeypatch, "work")) == "wave"
    branch = "factory/1-add-a-thing"
    assert sh(origin, "git", "branch", "--list", "factory/*").split() == [branch]          # pushed before the jobs start

    one = runner(product, tmp_path, monkeypatch, "worker-1")       # both jobs start from the same state ...
    two = runner(product, tmp_path, monkeypatch, "worker-2")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "self-hosted")
    monkeypatch.setenv("RUNNER_NAME", "mac-1")
    first = distributed.work(one, "T1")
    monkeypatch.setenv("RUNNER_NAME", "mac-2")
    second = distributed.work(two, "T2")
    assert first["sha"] and second["sha"]                                                  # ... and both publish theirs
    assert (first["runner"], second["runner"]) == ("mac-1", "mac-2")
    assert sorted(sh(origin, "git", "branch", "--list", "factory/*").split()) == [branch, branch + "--T1", branch + "--T2"]
    files = sh(origin, "git", "ls-tree", "-r", "--name-only", "factory-state").splitlines()
    assert {"tickets/1/workers/T1/result.json", "tickets/1/workers/T2/result.json", "tickets/1/status.json"} <= set(files)

    collector = runner(product, tmp_path, monkeypatch, "combine")
    assert pipeline.combine(collector) == "continued"
    assert sh(origin, "git", "branch", "--list", "factory/*").split() == [branch]          # the task branches are gone
    assert sh(origin, "git", "log", "--format=%s", f"main..{branch}").splitlines() == ["T2: Part two", "T1: Part one"]
    files = sh(origin, "git", "ls-tree", "-r", "--name-only", "factory-state").splitlines()
    assert not [f for f in files if "/workers/" in f] and len([f for f in files if f.endswith("-implementer.md")]) == 2

    last = runner(product, tmp_path, monkeypatch, "next-run")
    assert last.status["done_tasks"] == ["T1", "T2"] and last.status["wave"] is None
    said = [e.get("detail") for e in events.read(last.run_dir) if e.get("outcome") == "parallel"]
    assert said[-1] == "T1 (Runner mac-1), T2 (Runner mac-2) eingesammelt"                 # the board says who built what
    where = {e["task"]: e["runtime"]["runner"] for e in events.read(last.run_dir) if e["kind"] == "agent" and e.get("task")}
    assert where == {"T1": "mac-1", "T2": "mac-2"}                                         # and every run keeps its runner
    assert pipeline.work(last) == "ready_for_judge"
    assert sh(origin, "git", "show", f"{branch}:sum.md") == "# T1\n# T2"
    runs = [e for e in events.read(last.run_dir) if e["kind"] == "agent" and e["station"] == "implementer"]
    assert sorted(e["task"] for e in runs) == ["T1", "T2", "T3"] and len({e["seq"] for e in runs}) == 3


# ---- when a wave is handed out ------------------------------------------------------------

def ctx_for(provider, runs_on, *, switch=True, runners=None, stated=0, remote=True):
    cfg = load_config()
    cfg["pipeline"].update(distributed_workers=switch, worker_runners=stated)
    cfg["runtime"]["capabilities"]["here"] = {"provider": provider, "runs_on": runs_on}
    cfg["runtime"]["jobs"]["work"] = "here"

    def listing():
        if isinstance(runners, Exception):
            raise runners
        return runners
    return SimpleNamespace(cfg=cfg, profile={}, host=SimpleNamespace(remote=remote, runners=listing))


def test_a_wave_is_handed_out_only_with_the_switch_the_workflow_and_two_runners(monkeypatch):
    assert load_config()["pipeline"]["distributed_workers"] is False        # off unless a project switches it on
    monkeypatch.setenv("FACTORY_WAVE_JOBS", "1")
    hosted = ("github-hosted", ["ubuntu-latest"])
    assert distributed.wanted(ctx_for(*hosted)) is True
    assert distributed.wanted(ctx_for(*hosted, switch=False)) is False
    assert distributed.wanted(ctx_for(*hosted, remote=False)) is False      # a local run has no other runners
    monkeypatch.delenv("FACTORY_WAVE_JOBS")
    assert distributed.wanted(ctx_for(*hosted)) is False                    # a workflow without the worker jobs

    monkeypatch.setenv("FACTORY_WAVE_JOBS", "1")
    mac = ("self-hosted", ["self-hosted", "factory-mac"])
    one = {"name": "mini-1", "status": "online", "labels": ["self-hosted", "macOS", "ARM64", "factory-mac"]}
    two = {**one, "name": "mini-2"}
    assert distributed.wanted(ctx_for(*mac, runners=[one, two])) is True
    assert distributed.wanted(ctx_for(*mac, runners=[one])) is False        # one runner: the wave stays in the work job
    assert distributed.wanted(ctx_for(*mac, runners=[one, {**two, "status": "offline"}])) is False
    assert distributed.wanted(ctx_for(*mac, runners=[one, {**two, "labels": ["self-hosted", "unity"]}])) is False
    assert distributed.wanted(ctx_for(*mac, runners=[one, two], stated=0)) is True
    # the job's token may not read the list: what the project says counts
    denied = RuntimeError("HTTP 403: Resource not accessible by integration")
    assert distributed.wanted(ctx_for(*mac, runners=denied)) is False
    assert distributed.wanted(ctx_for(*mac, runners=denied, stated=3)) is True


def test_with_the_switch_off_a_wave_runs_in_the_work_job_as_before(product, monkeypatch):
    monkeypatch.setenv("FACTORY_WAVE_JOBS", "1")
    folders = {}
    use(monkeypatch, lambda tid, cwd: (folders.setdefault(tid, cwd.name), parts(tid, cwd)))
    assert cli.main(product.args) == 0
    st = product.status()
    assert st["phase"] == "delivered" and st.get("wave") is None and folders["T1"] == "wt-1-T1"
    assert [e["detail"] for e in product.events() if e.get("outcome") == "parallel"] == ["T1, T2 gleichzeitig, jeder in einem eigenen Ordner"]


# ---- the workflow ---------------------------------------------------------------------------

def test_the_workflow_starts_one_job_per_task_and_one_that_collects():
    flow = yaml.safe_load((ROOT / ".github" / "workflows" / "run-ticket.yml").read_text())
    jobs = flow["jobs"]
    assert jobs["work"]["outputs"]["wave"] == "${{ steps.work.outputs.wave }}"
    work = next(s for s in jobs["work"]["steps"] if s.get("id") == "work")
    assert work["env"]["FACTORY_WAVE_JOBS"] == "1"
    workers = jobs["workers"]
    assert workers["needs"] == ["route", "work"] and workers["if"] == "needs.work.outputs.status == 'wave'"
    assert workers["strategy"] == {"fail-fast": False, "matrix": {"task": "${{ fromJSON(needs.work.outputs.wave) }}"}}
    assert workers["runs-on"] == jobs["work"]["runs-on"]                    # the same kind of runner as the work job
    assert workers["steps"][-1]["with"]["command"] == "worker --repo . --issue ${{ inputs.issue }} --task ${{ matrix.task }}"
    # a worker gets the model access and no more rights than it needs to push its branch and its state
    assert workers["permissions"] == {"contents": "write"}
    assert workers["steps"][-1]["env"].keys() >= {"FACTORY_GH_TOKEN", "FACTORY_SANDBOXED", "CLAUDE_CODE_OAUTH_TOKEN"}
    combine = jobs["combine"]
    assert combine["needs"] == ["route", "work", "workers"] and "!cancelled()" in combine["if"]   # also after a failed worker
    assert combine["steps"][-1]["with"]["command"] == "combine --repo . --issue ${{ inputs.issue }}"
    assert combine["permissions"]["actions"] == "write"                     # it starts the run that goes on
    # the jobs after the work job still wait for the work job alone
    assert jobs["judge"]["needs"] == ["route", "work"] and jobs["deliver"]["needs"] == ["route", "work", "judge"]
    action = yaml.safe_load((ROOT / "action.yml").read_text())
    assert "steps.run.outputs.wave" in action["outputs"]["wave"]["value"]


def test_the_work_command_reports_the_wave_as_json(product, monkeypatch, tmp_path):
    target = tmp_path / "github-output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(target))
    ctx = SimpleNamespace(status={"branch": "factory/1-x", "wave": {"tasks": ["T1", "T2"]}}, cfg=load_config())
    monkeypatch.setattr(cli, "make_ctx", lambda args, local: ctx)
    monkeypatch.setattr(cli, "_measured", lambda *a: None)
    monkeypatch.setattr(cli, "_hand_on", lambda ctx: None)
    for outcome, wave in (("wave", '["T1", "T2"]'), ("ready_for_judge", "[]"), ("failed", "[]")):
        target.write_text("")
        monkeypatch.setattr(pipeline, "work", lambda ctx, outcome=outcome: outcome)
        assert cli.cmd_work(Namespace()) == 0
        assert target.read_text().splitlines() == [f"status={outcome}", "branch=factory/1-x", f"wave={wave}"]


# ---- what the board shows while a wave is out, and a dry run of a wave ----------------------------------------------

def test_the_board_shows_each_worker_job_while_the_wave_is_out(product, monkeypatch):
    from factory import board
    out(monkeypatch)
    use(monkeypatch, parts)
    assert cli.main(product.args) == 0                                     # hands T1 and T2 out
    state = product.work / "state"
    card = lambda: next(c for c in board.local_cards(state) if c["number"] == 1)
    waiting = card()
    assert waiting["wave_out"] and [(w["task"], w["state"], w["runner"]) for w in waiting["workers"]] == [
        ("T1", "waiting", ""), ("T2", "waiting", "")]
    assert "T1, T2 laufen gleichzeitig, jeder auf einem eigenen Runner" in next(
        s["summary"] for s in waiting["workflow"]["stations"] if s["id"] == "implementer")

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "self-hosted")
    monkeypatch.setenv("RUNNER_NAME", "mac-1")
    distributed.work(job(product), "T1")                                    # one job is through
    second = product.run_dir / "workers" / "T2"                             # the other has started and works
    second.mkdir(parents=True)
    (second / "worker.json").write_text(json.dumps({"task": "T2", "runner": "mac-2", "host": "self-hosted", "started": "2026-12-06T10:00:00Z"}))
    (second / "activity.jsonl").write_text(json.dumps({"ts": "2999-01-01T00:00:00Z", "station": "implementer", "round": 1,
                                                       "tool": "Bash", "text": "npm test", "task": "T2"}) + "\n")
    during = card()
    assert [(w["task"], w["state"], w["runner"], w["state_text"]) for w in during["workers"]] == [
        ("T1", "done", "mac-1", "fertig"), ("T2", "running", "mac-2", "läuft")]
    assert json.loads((product.run_dir / "workers" / "T1" / "worker.json").read_text())["runner"] == "mac-1"
    last = during["workflow"]["activity"][-1]                               # the live view shows a worker's tool calls
    assert (last["task"], last["text"]) == ("T2", "npm test")

    (second / "result.json").write_text(json.dumps({"task": "T2", "sha": None, "error": "Budget des Tickets aufgebraucht", "runner": "mac-2"}))
    failed = card()["workers"][1]
    assert (failed["state"], failed["error"]) == ("failed", "Budget des Tickets aufgebraucht")
    page = (ROOT / "factory" / "board.html").read_text()
    assert "wk.state_text" in page and '"Runner " + wk.runner' in page


def test_the_boards_extra_look_is_only_for_a_ticket_whose_wave_is_out(monkeypatch):
    from factory import board
    files = {"status.json": json.dumps({"phase": "implement", "wave": {"tasks": ["T1"]},
                                        "workers": [{"task": "T1", "title": "t", "worktree": "eigener Runner", "branch": "b--T1"}]})}
    card = board.card("o/r", 5, files, None, None)
    quiet = board.card("o/r", 6, {"status.json": json.dumps({"phase": "implement", "wave": {"again": ["T2"]}})}, None, None)
    assert card["wave_out"] and not quiet["wave_out"] and not board.card("o/r", 7, {}, None, None)["wave_out"]
    board.wave_out(card, {"T1": {"worker.json": json.dumps({"runner": "", "host": "github-hosted", "started": "x"})}})
    assert card["workers"][0]["state"] == "running" and card["workers"][0]["host"] == "github-hosted"
    board.wave_out(card, {})                                                # the folder could not be read: nothing is claimed
    assert card["workers"][0]["state"] == "waiting"


def test_a_dry_run_can_be_a_wave_so_the_worker_jobs_can_be_tried_without_a_model(product, monkeypatch):
    out(monkeypatch)
    product.issue.write_text("# Dry run: wave of 3\n\nTry the worker jobs.\n")
    assert cli.main(product.args) == 0
    st = product.status()
    assert st["wave"]["tasks"] == ["T1", "T2", "T3"]
    for tid in st["wave"]["tasks"]:
        assert distributed.work(job(product), tid)["sha"]
    assert pipeline.combine(job(product)) == "continued"
    assert cli.main(product.args) == 0
    st = product.status()
    assert st["phase"] == "delivered" and st["done_tasks"] == ["T1", "T2", "T3"]
    files = sh(product.repo, "git", "ls-tree", "--name-only", st["branch"]).split()
    assert {"FACTORY_DRYRUN_T1.md", "FACTORY_DRYRUN_T2.md", "FACTORY_DRYRUN_T3.md"} <= set(files) and "FACTORY_DRYRUN.md" not in files


def test_an_ordinary_dry_run_stays_one_task(product):
    assert cli.main(product.args) == 0
    assert product.status()["done_tasks"] == ["T1"] and "wave" not in (product.status().get("wave") or {})
    assert "FACTORY_DRYRUN.md" in sh(product.repo, "git", "ls-tree", "--name-only", product.status()["branch"]).split()
