"""Quality numbers from the tickets' events (factory/quality.py), and a check that ends at its time limit."""
import json

from factory import checks, events, overview, quality, report, stations
from factory.config import ROOT, load_config, problems

from test_evidence import make_ctx


def ev(station, kind, outcome=None, ts="2026-12-01T10:00:00Z", **more):
    return {"ts": ts, "station": station, "kind": kind, **({"outcome": outcome} if outcome else {}), **more}


DELIVERED = ev("pipeline", "pipeline", "delivered")
REWORK = ev("rework", "agent", "ok")


# ---- one ticket ----------------------------------------------------------------------------------------------------

def test_a_ticket_that_reaches_its_pull_request_untouched_is_a_first_pass():
    t = quality.ticket([ev("implementer", "agent", "ok"), ev("checks", "verdict", "pass"), ev("review", "verdict", "approve"),
                        DELIVERED, ev("judge", "verdict", "pass"), ev("human", "human", "merged")])
    assert t["delivered"] and t["first_pass"] and t["reworks"] == 0 and t["outcome"] == "merged"
    assert t["week"] == "2026-W49" and t["causes"] == {}
    assert quality.ticket([ev("intake", "agent", "ok")]) == {
        "week": "2026-W49", "delivered": False, "outcome": "open", "reworks": 0, "first_pass": False, "causes": {},
        "categories": {}, "check_fails": 0, "check_timeouts": 0, "measures": []}
    assert quality.ticket([])["week"] == "" and quality.week_of("nonsense") == ""


def test_each_rework_round_is_counted_for_the_station_that_sent_the_ticket_back():
    t = quality.ticket([
        ev("checks", "check", "fail", detail="tests", timed_out=True), ev("checks", "verdict", "fail"),
        ev("triage", "agent", "ok"), REWORK, REWORK,                       # one round that took two runs
        ev("checks", "check", "fail", detail="tests"), ev("checks", "verdict", "fail"), REWORK,
        ev("checks", "verdict", "pass"),
        ev("review", "verdict", "changes", categories={"correctness": 2, "tests": 1}), REWORK,
        ev("checks", "verdict", "pass"), ev("review", "verdict", "approve"), DELIVERED,
        ev("judge", "verdict", "fail"), REWORK, ev("ci", "verdict", "fail"), REWORK,
        ev("human", "human", "rework"), REWORK, ev("human", "human", "closed")])
    assert t["causes"] == {"checks": 2, "review": 1, "judge": 1, "ci": 1, "human": 1} and t["reworks"] == 6
    assert t["delivered"] and not t["first_pass"] and t["outcome"] == "closed"
    assert t["categories"] == {"correctness": 2, "tests": 1} and (t["check_fails"], t["check_timeouts"]) == (2, 1)


def test_a_verdict_that_no_rework_follows_sent_nobody_back():
    advisory = quality.ticket([ev("review", "verdict", "changes"), DELIVERED, ev("judge", "verdict", "pass"),
                               ev("pipeline", "pipeline", "merged")])     # an advisory review: recorded, not obeyed
    assert advisory["causes"] == {} and advisory["first_pass"] and advisory["outcome"] == "merged"
    later = quality.ticket([ev("checks", "verdict", "fail"), ev("checks", "verdict", "pass"), REWORK, DELIVERED])
    assert later["causes"] == {}                                          # the failure was settled before that run


def test_a_review_counts_its_findings_by_kind():
    found = [{"text": "a", "category": "correctness"}, {"text": "b", "category": "correctness"},
             {"text": "c", "category": "security"}, {"text": "d"}, {"text": "e", "category": "made up"}]
    assert quality.categories(found) == {"correctness": 2, "security": 1, "other": 2}
    assert quality.categories([]) == {}
    schema = json.loads((ROOT / "contracts" / "review.schema.json").read_text())
    assert schema["$defs"]["finding"]["properties"]["category"]["enum"] == list(quality.CATEGORIES)
    prompt = (ROOT / "stations" / "reviewer.md").read_text()
    assert "category: correctness" in prompt and all(f"`{c}`" in prompt for c in quality.CATEGORIES)
    assert "categories=quality.categories(" in (ROOT / "factory" / "pipeline.py").read_text()


# ---- all tickets -----------------------------------------------------------------------------------------------------

def tickets():
    first = [ev("checks", "verdict", "pass", ts="2026-11-24T08:00:00Z"), DELIVERED, ev("human", "human", "merged")]
    back = [ev("checks", "verdict", "fail", ts="2026-12-01T08:00:00Z"), REWORK, DELIVERED]
    closed = [ev("judge", "verdict", "pass", ts="2026-12-02T08:00:00Z"), DELIVERED, ev("human", "human", "closed")]
    early = [ev("intake", "agent", "ok", ts="2026-12-03T08:00:00Z")]
    return {"1": first, "2": back, "3": closed, "4": early}


def test_rates_are_of_the_tickets_that_reached_a_pull_request_and_per_week():
    q = quality.collect(tickets())
    assert (q["tickets"], q["delivered"], q["first_pass"], q["merged"], q["closed"], q["open"]) == (4, 3, 2, 1, 1, 1)
    assert q["first_pass_rate"] == 0.667 and q["merge_rate"] == 0.333 and q["causes"] == {"checks": 1}
    assert [(w["week"], w["delivered"], w["first_pass"], w["first_pass_rate"]) for w in q["weeks"]] == [
        ("2026-W48", 1, 1, 1.0), ("2026-W49", 2, 1, 0.5)]
    empty = quality.summarize([])
    assert empty["first_pass_rate"] is None and empty["merge_rate"] is None and empty["weeks"] == []


def test_the_report_prints_the_quality_section(tmp_path):
    text = quality.render(quality.collect(tickets()))
    assert "Ohne Nacharbeit bis zum Pull Request: 2 (67%)" in text and "Gemergt: 1 (33%), geschlossen ohne Merge: 1, offen: 1" in text
    assert "Checks              1" in text and "2026-W49" in text and "·" not in text
    slow = quality.render(quality.summarize([quality.ticket([ev("checks", "check", "fail", timed_out=True)])]))
    assert "davon am Zeitlimit beendet: 1" in slow and "Zeitlimit des Checks im Profil anheben" in slow
    for number, evs in tickets().items():                                  # the command itself, on a folder of tickets
        folder = tmp_path / "tickets" / number
        folder.mkdir(parents=True)
        (folder / "events.jsonl").write_text("".join(json.dumps({"schema": "event/1", "ticket": int(number), **e}) + "\n" for e in evs))
    assert quality.collect(report.collect(tmp_path / "tickets"))["delivered"] == 3
    assert "quality.render(quality.collect(tickets))" in (ROOT / "factory" / "cli.py").read_text()


def card(source, quality_of, column="doing", step="läuft", parts=None):
    return {"source": source, "column": column, "step": step, "parts": parts,
            "workflow": {"timeline": [], "stations": [], "quality": quality_of}, "started": None, "last": None}


def test_the_board_shows_quality_for_all_projects_and_for_each():
    done = quality.ticket([DELIVERED, ev("human", "human", "merged")])
    seen_on_github = quality.ticket([ev("intake", "agent", "ok")])        # merged, but its history never heard of it
    back = quality.ticket([ev("judge", "verdict", "fail"), REWORK, DELIVERED])
    cards = [card("o/a", done, "done", "gemergt"), card("o/a", seen_on_github, "done", "gemergt"),
             card("o/b", back), card("o/b", done, parts=[7, 8]), card("o/b", None)]
    projects = [{"source": "o/a"}, {"source": "o/b"}]
    got = overview.build(cards, projects)
    assert (got["quality"]["delivered"], got["quality"]["first_pass"], got["quality"]["merged"]) == (3, 2, 2)
    assert projects[0]["quality"]["first_pass_rate"] == 1.0 and projects[0]["quality"]["merged"] == 2
    assert projects[1]["quality"]["causes"] == {"judge": 1} and projects[1]["quality"]["tickets"] == 1   # the split one is left out
    page = (ROOT / "factory" / "board.html").read_text()
    assert "function qualityCard(" in page and "ohne Nacharbeit zum Pull Request" in page and "Zurückgeschickt von:" in page
    assert '"quality": quality.ticket(events)' in (ROOT / "factory" / "board.py").read_text()


# ---- a check that ends at its time limit -----------------------------------------------------------------------------

def checks_ctx(tmp_path, run, retries=None):
    ctx, repo = make_ctx(tmp_path, profile={"checks": [{"name": "tests", "run": run, "timeout_minutes": 0.02}]})
    ctx.cfg["verify"] = {} if retries is None else {"retry_timed_out_checks": retries}
    return ctx, repo


def recorded(ctx):
    return [(e["station"], e["kind"], e.get("outcome"), e.get("timed_out")) for e in events.read(ctx.run_dir)]


def test_a_check_cut_off_at_its_time_limit_gets_a_second_go(tmp_path, monkeypatch):
    monkeypatch.setattr(checks, "LIVE_EVERY", 0.05)
    ctx, repo = checks_ctx(tmp_path, "test -f seen || { touch seen; sleep 20; }")      # hangs once, then is fast
    results = checks.run_all(ctx, repo)
    assert [(r.name, r.ok, r.timed_out) for r in results] == [("tests", True, False)]
    assert recorded(ctx) == [("checks", "pipeline", "check_retry", None), ("checks", "check", "pass", None)]
    assert "Zeitlimit von 0.02 Minuten erreicht, zweiter Versuch" in events.read(ctx.run_dir)[0]["detail"]


def test_a_check_that_is_cut_off_again_fails_and_says_it_was_the_time_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(checks, "LIVE_EVERY", 0.05)
    ctx, repo = checks_ctx(tmp_path, "sleep 20")
    results = checks.run_all(ctx, repo)
    assert [(r.ok, r.code, r.timed_out) for r in results] == [(False, 124, True)]
    assert recorded(ctx) == [("checks", "pipeline", "check_retry", None), ("checks", "check", "fail", True)]
    assert quality.ticket(events.read(ctx.run_dir))["check_timeouts"] == 1
    assert "timed out after" in results[0].log.read_text()


def test_a_failing_test_is_not_run_again_and_the_retry_can_be_switched_off(tmp_path, monkeypatch):
    monkeypatch.setattr(checks, "LIVE_EVERY", 0.05)
    ctx, repo = checks_ctx(tmp_path, "echo one >> runs; exit 1")
    assert [(r.ok, r.timed_out) for r in checks.run_all(ctx, repo)] == [(False, False)]
    assert (repo / "runs").read_text() == "one\n" and recorded(ctx) == [("checks", "check", "fail", None)]
    (tmp_path / "off").mkdir()
    off, repo2 = checks_ctx(tmp_path / "off", "echo one >> runs; sleep 20", retries=0)
    assert [(r.ok, r.timed_out) for r in checks.run_all(off, repo2)] == [(False, True)]
    assert (repo2 / "runs").read_text() == "one\n" and recorded(off) == [("checks", "check", "fail", True)]


def test_the_retry_is_a_documented_default():
    cfg = load_config()
    assert cfg["verify"]["retry_timed_out_checks"] == 1 and problems(cfg) == []
    assert problems({**cfg, "verify": {**cfg["verify"], "retry_timed_out_checks": 9}})
    assert "it ended at its time limit twice" in (ROOT / "factory" / "stations.py").read_text()


# ---- measures against rework rounds ----------------------------------------------------------------------------------

def station_ctx(tmp_path, **switches):
    ctx, repo = make_ctx(tmp_path)
    ctx.cfg = load_config()
    ctx.cfg["pipeline"] = {**ctx.cfg["pipeline"], "measures": switches}
    return ctx, repo


def prompts(monkeypatch):
    """Every station run as (role, the prompt it would get, the measures it notes)."""
    seen = []

    def run_station(ctx, role, template, values, cwd, out, loader, **more):
        seen.append((more.get("station") or role, stations.render(template, values, ctx.cfg.get("prompts")), more.get("measures") or []))
        return None, [{}]
    monkeypatch.setattr(stations, "run_station", run_station)
    return seen


TASK = {"id": "T1", "title": "t", "goal": "g", "acceptance": ["a"], "files": ["x.py"]}
CHECKLIST = (ROOT / "stations" / "_review-checklist.md").read_text().strip().splitlines()


def test_the_implementer_reviews_its_diff_against_the_reviewers_own_list(tmp_path, monkeypatch):
    seen = prompts(monkeypatch)
    ctx, repo = station_ctx(tmp_path, self_review=True)
    ctx.status["rework_rounds"] = 0
    stations.implement(ctx, repo, TASK)
    stations.rework(ctx, repo, "review", "a finding", False)
    stations.review(ctx, repo, {"sensitive": False})
    (_, first, m1), (_, again, m2), (_, review, m3) = seen
    assert len(CHECKLIST) == 5
    for point in CHECKLIST:                                # one list, in the reviewer's prompt and in both of the implementer's
        assert point in review and "  " + point in first and "  " + point in again
    assert "review your change the way the reviewer will" in first and "{{" not in first + again + review
    assert m1 == m2 == ["self_review"] and m3 == []


def test_switched_off_the_prompts_are_as_before_and_no_run_notes_a_measure(tmp_path, monkeypatch):
    seen = prompts(monkeypatch)
    ctx, repo = station_ctx(tmp_path, self_review=False, observable_criteria=False)
    ctx.status["rework_rounds"] = 0
    stations.implement(ctx, repo, TASK)
    stations.rework(ctx, repo, "review", "a finding", False)
    stations.plan(ctx, repo, None)
    stations.plan_check(ctx, repo, {"size": "M"})
    assert all(m == [] for _, _, m in seen)
    assert not any("the way the reviewer will" in text or "observed from outside" in text for _, text, _ in seen)
    assert "nothing beyond it.\n4." in seen[2][1]         # the planner's step ends where it ended before


def test_the_planner_is_asked_for_behaviour_one_can_observe_and_the_plan_check_looks_for_it(tmp_path, monkeypatch):
    seen = prompts(monkeypatch)
    ctx, repo = station_ctx(tmp_path, observable_criteria=True)
    stations.plan(ctx, repo, None)
    stations.plan_check(ctx, repo, {"size": "M"})
    (_, plan, m1), (_, check, m2) = seen
    assert "behaviour that can be observed from outside the code" in plan and "names work, not behaviour" in plan
    assert "A criterion that only names work is blocking" in check
    assert m1 == m2 == ["observable_criteria"]


def test_a_changed_checklist_reaches_both_the_reviewer_and_the_implementer(tmp_path, monkeypatch):
    seen = prompts(monkeypatch)
    ctx, repo = station_ctx(tmp_path, self_review=True)
    ctx.cfg["prompts"] = {"stations/_review-checklist.md": "- Only this point.\n"}
    stations.implement(ctx, repo, TASK)
    stations.review(ctx, repo, {"sensitive": False})
    assert all("Only this point." in text and CHECKLIST[0] not in text for _, text, _ in seen)
    assert "stations/_review-checklist.md" in __import__("factory.config", fromlist=["x"]).prompt_files(ctx.cfg)


def test_one_measure_is_on_by_default_and_the_other_waits():
    cfg = load_config()
    assert cfg["pipeline"]["measures"] == {"self_review": True, "observable_criteria": False}
    assert quality.measures(cfg) == ["self_review"] and quality.measures({}) == [] and problems(cfg) == []
    assert problems({**cfg, "pipeline": {**cfg["pipeline"], "measures": {"more_luck": True}}})
    page = (ROOT / "factory" / "settings.html").read_text()
    assert '["pipeline", "measures", "self_review"]' in page and '["pipeline", "measures", "observable_criteria"]' in page


def test_tickets_with_a_measure_are_counted_next_to_those_without():
    def history(measures, reworked):
        evs = [ev("implementer", "agent", "ok", **({"measures": measures} if measures else {}))]
        if reworked:
            evs += [ev("checks", "verdict", "fail"), REWORK]
        return evs + [DELIVERED]
    q = quality.collect({"1": history(None, True), "2": history(None, True), "3": history(None, False),
                         "4": history(["self_review"], False), "5": history(["self_review", "unknown"], True),
                         "6": [ev("implementer", "agent", "ok", measures=["self_review"])]})    # no pull request yet
    assert quality.ticket(history(["self_review", "unknown"], False))["measures"] == ["self_review"]
    (m,) = q["measures"]                                   # nobody ran with observable_criteria: no line for it
    assert m["measure"] == "self_review"
    assert (m["with"]["delivered"], m["with"]["first_pass"], m["with"]["first_pass_rate"], m["with"]["reworks"]) == (2, 1, 0.5, 1)
    assert (m["without"]["delivered"], m["without"]["first_pass"], m["without"]["first_pass_rate"]) == (3, 1, 0.333)
    text = quality.render(q)
    assert "Maßnahmen: Tickets mit und ohne" in text and "Selbst-Review des Implementierers" in text and "·" not in text
    assert "Maßnahmen" not in quality.render(quality.collect({"1": history(None, True)}))
    board = (ROOT / "factory" / "board.html").read_text()
    assert "q.measures" in board and "QMEASURE" in board


def test_an_agent_run_notes_the_measures_it_worked_under(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_FAKE_AGENT", "1")
    ctx, repo = station_ctx(tmp_path, self_review=True)
    stations.implement(ctx, repo, TASK)
    run = [e for e in events.read(ctx.run_dir) if e["kind"] == "agent"][-1]
    assert run["station"] == "implementer" and run["measures"] == ["self_review"]
