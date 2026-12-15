"""Issue #89: failure pictures that keep what the implementer needs, and no judge rounds that repeat themselves.

- safe_symptom cuts the passages a symptom shares with the scenario and keeps the rest;
- two failed verdicts in a row with the same score and the same failing scenarios stop the ticket for the owner;
- a restart after the judge stopped the ticket needs a comment of the owner, or it stops again at once."""
import json
import random
from pathlib import Path

from conftest import sh
from factory import cli, deliver, fake, i18n, judge

real_fake = fake.run
SCENARIO_ONE = "A user adds a thing and sees it in the list afterwards."   # the product fixture's scenarios/one.md


def overrides(product, **pipeline):
    profile = product.repo / ".factory" / "profile.yaml"
    lines = "".join(f"    {k}: {v}\n" for k, v in pipeline.items())
    profile.write_text(profile.read_text() + "overrides:\n  pipeline:\n" + lines)
    sh(product.repo, "git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qam", "overrides")


def judging(results):
    """A judge that answers round n with results[n - 1] (the last one from then on): for each scenario of the
    manifest, None for satisfied or the symptom it writes."""
    seen = {"n": 0}

    def run(role, values, cwd, out):
        real_fake(role, values, cwd, out)
        if role == "judge":
            seen["n"] += 1
            answer = results[min(seen["n"], len(results)) - 1]
            manifest = json.loads(Path(values["manifest_path"]).read_text())
            out.write_text(json.dumps({"schema": "judge-result/1", "results": [
                {"id": m["id"], "satisfied": s is None, "symptom": s or ""} for m, s in zip(manifest, answer)]}))
    return run, seen


def agents(product):
    return [e["station"] for e in product.events() if e["kind"] == "agent"]


def comments(product):
    return (product.run_dir / "comments.md").read_text()


def answer(product, text):
    """The owner comments on the ticket (a local run keeps the comments in the run folder)."""
    with open(product.run_dir / "human-comments.jsonl", "a") as fh:
        from factory import events
        fh.write(json.dumps({"body": text, "created_at": events.now(), "by_owner": True}) + "\n")


# ---- the failure picture ----------------------------------------------------------------------------------------

SCENARIO = "A user removes entry five from a list of two and expects an error message and exit code two."


def leaks(text, scenario, window=40):
    hay = judge._fold(" ".join(scenario.split()))
    low = judge._fold(text)
    return [low[i:i + window] for i in range(len(low) - window + 1) if low[i:i + window] in hay]


def test_only_the_passage_from_the_scenario_is_cut_and_the_observation_stays():
    symptom = ("The user removes entry five from a list of two and expects an error message; instead "
               "`todo remove 5` exits with code 0 and prints nothing.")
    kept = judge.safe_symptom(symptom, SCENARIO)
    assert kept == "The […]; instead `todo remove 5` exits with code 0 and prints nothing."
    assert not leaks(kept, SCENARIO)


def test_the_cut_ignores_case_and_line_breaks_of_the_judge():
    symptom = ("`todo remove 5` exits with code 0 and prints nothing at all, though THE USER REMOVES ENTRY FIVE\n"
               "FROM A LIST OF TWO and expects an error message.")
    kept = judge.safe_symptom(symptom, SCENARIO)
    assert kept.startswith("`todo remove 5` exits with code 0 and prints nothing at all") and "[…]" in kept
    assert "REMOVES" not in kept and not leaks(kept, SCENARIO)


def test_a_picture_with_little_of_its_own_left_is_withheld_as_a_whole():
    assert judge.safe_symptom("It says: " + SCENARIO, SCENARIO) == judge.WITHHELD
    assert judge.safe_symptom("Fails: " + SCENARIO + " Wrong.", SCENARIO, lang="en") == \
        i18n.t("en", "gh.judge.withheld")
    # without a passage of the scenario, a short picture is fine as it is
    assert judge.safe_symptom("exit code 0", SCENARIO) == "exit code 0"


def test_no_passage_of_the_scenario_arises_across_a_cut():
    # The scenario happens to contain the kept text joined by the mark: the cut alone would leak it, so it is withheld.
    copied = "lorem ipsum dolor sit amet consectetur adipiscing"
    before, after = "own words here and here", "more own words to keep this long"
    scenario = f"{copied}. Elsewhere: {before} […] {after}."
    assert judge.safe_symptom(f"{before} {copied} {after}", scenario) == judge.WITHHELD


def test_whatever_the_judge_writes_no_40_characters_of_the_scenario_reach_the_implementer():
    rng = random.Random(89)
    words = ("user list entry remove add error exit code prints nothing empty the a of and two five shows "
             "window button saves file opens closes returns value wrong status").split()
    for _ in range(300):
        scenario = " ".join(rng.choice(words) for _ in range(rng.randint(20, 80)))
        pieces = []
        for _ in range(rng.randint(1, 6)):
            if rng.random() < 0.5:
                start = rng.randrange(len(scenario))
                piece = scenario[start:start + rng.randint(5, 120)]
                pieces.append(piece.upper() if rng.random() < 0.2 else piece)
            else:
                pieces.append(" ".join(rng.choice(words + ["`cmd`", "→", "0", "[…]"]) for _ in range(rng.randint(1, 15))))
        symptom = rng.choice([" ", "\n", ", "]).join(pieces)
        kept = judge.safe_symptom(symptom, scenario)
        assert kept == judge.safe_symptom(symptom, scenario)                      # deterministic
        assert kept in (judge.WITHHELD, "ohne Beschreibung") or not leaks(kept, scenario), (symptom, scenario, kept)


def test_the_judge_is_told_to_write_what_it_saw_not_what_the_scenario_asked():
    prompt = (Path(judge.__file__).parent.parent / "stations" / "judge.md").read_text()
    assert "write it as an observation" in prompt and "cuts every passage of a symptom" in prompt


def test_the_implementer_gets_the_observation_without_the_scenario_text(product, monkeypatch):
    overrides(product, modes="{ judge: gate }")
    restated = f"{SCENARIO_ONE} Instead the list is empty after `tiny add milk`, and `tiny list` prints nothing."
    run, _ = judging([[restated, None], [None, None]])
    monkeypatch.setattr(fake, "run", run)
    cli.main(product.args)
    verdict = json.loads((product.run_dir / "verdict.json").read_text())
    symptom = verdict["failures"][0]["symptom"]
    assert symptom.startswith("[…]") and "`tiny list` prints nothing" in symptom and "sees it in the list" not in symptom
    assert "`tiny list` prints nothing" in comments(product) and "sees it in the list" not in comments(product)


# ---- verdicts that repeat themselves ----------------------------------------------------------------------------

def test_the_same_verdict_twice_stops_the_ticket_whatever_the_round_limit(product, monkeypatch):
    overrides(product, modes="{ judge: gate }", max_judge_rounds=5)
    run, seen = judging([["the list stays empty after `tiny add milk`", None]])
    monkeypatch.setattr(fake, "run", run)
    cli.main(product.args)                                   # round 1: sent back
    assert product.status()["phase"] == "rework_judge"
    cli.main(product.args)                                   # round 2: the same result
    st = product.status()
    assert seen["n"] == 2 and st["phase"] == "judge" and st["round"] == 2
    assert st["stopped"] == i18n.t("de", "gh.stop.judge_repeating") and st["stopped"] in deliver.JUDGE_STOPS
    assert "zum selben Ergebnis wie in der Runde davor (1 von 2 Szenarien" in comments(product)
    assert any(e.get("outcome") == "repeating" for e in product.events())
    assert not (product.run_dir / "pr.md").exists()


def test_a_different_failing_scenario_with_the_same_score_is_not_a_repetition(product, monkeypatch):
    overrides(product, modes="{ judge: gate }", max_judge_rounds=5)
    run, seen = judging([["the list stays empty", None], [None, "the entry is still listed"], [None, None]])
    monkeypatch.setattr(fake, "run", run)
    for _ in range(3):
        cli.main(product.args)
    st = product.status()
    assert seen["n"] == 3 and st["phase"] == "delivered" and st["round"] == 3 and not st.get("stopped")


def test_guidance_after_a_repetition_starts_another_round(product, monkeypatch):
    overrides(product, modes="{ judge: gate }", max_judge_rounds=5)
    run, seen = judging([["the list stays empty", None], ["the list stays empty", None], [None, None]])
    monkeypatch.setattr(fake, "run", run)
    cli.main(product.args)
    cli.main(product.args)
    assert product.status()["stopped"] in deliver.JUDGE_STOPS
    cli.main(product.args + ["--answer", "the list is read from the wrong file"])
    st = product.status()
    assert st["phase"] == "delivered" and st["round"] == 3 and st["stopped"] is None and seen["n"] == 3


def test_a_second_verdict_of_the_same_round_is_not_a_repetition():
    # The judge looked again after a stop of the machinery, with no rework in between.
    ctx = type("Ctx", (), {})()
    ctx.status, ctx.cfg = {"round": 2}, {"pipeline": {}}
    verdict = {"scenarios_passed": 1, "scenarios_total": 2, "passed": False, "failures": [{"id": "Sa", "symptom": "x"}]}
    assert not deliver.repeating(ctx, verdict, None)
    assert not deliver.repeating(ctx, verdict, verdict)                     # same round: no rework in between
    ctx.status["round"] = 3
    assert deliver.repeating(ctx, verdict, verdict)
    ctx.cfg["pipeline"]["stop_repeating_judge"] = False                   # switched off
    ctx.status["round"] = 4
    assert not deliver.repeating(ctx, verdict, verdict)


def test_a_ticket_from_before_the_status_remembered_the_result_compares_with_the_verdict_on_file():
    ctx = type("Ctx", (), {})()
    ctx.status, ctx.cfg = {"round": 7}, {"pipeline": {}}
    old = {"scenarios_passed": 3, "scenarios_total": 5, "passed": False,
           "failures": [{"id": "Sb", "symptom": "y"}, {"id": "Sa", "symptom": "x"}]}
    new = {**old, "failures": list(reversed(old["failures"]))}             # the order does not matter
    assert deliver.repeating(ctx, new, old)
    assert ctx.status["judge_last"] == {"round": 7, "passed": 3, "total": 5, "failing": ["Sa", "Sb"]}
    ctx.status = {"round": 7}
    assert not deliver.repeating(ctx, {**new, "scenarios_passed": 2}, old)


def test_an_advisory_judge_that_repeats_itself_ends_its_automatic_rounds(product, monkeypatch):
    overrides(product, advisory_judge_rounds=3)
    run, seen = judging([["the list stays empty", None]])
    monkeypatch.setattr(fake, "run", run)
    cli.main(product.args)                                   # round 1: the advisory judge sends it back once
    assert product.status()["phase"] == "rework_judge"
    cli.main(product.args)                                   # round 2: the same result, delivered as it stands
    st = product.status()
    assert st["phase"] == "delivered" and seen["n"] == 2 and not st.get("stopped")
    assert any("zweimal nacheinander zum selben Ergebnis" in n for n in st["notes"])
    assert "zweimal nacheinander zum selben Ergebnis" in (product.run_dir / "pr.md").read_text()


# ---- restarting after the judge ---------------------------------------------------------------------------------

def _stopped_by_the_judge(product, monkeypatch, results):
    overrides(product, modes="{ judge: gate }")
    run, seen = judging(results)
    monkeypatch.setattr(fake, "run", run)
    cli.main(product.args)                                   # round 1: sent back
    cli.main(product.args)                                   # round 2: last round, stopped
    st = product.status()
    assert st["phase"] == "judge" and st["round"] == 2 and st["stopped"] in deliver.JUDGE_STOPS
    return seen


def test_a_restart_after_the_judge_without_a_comment_stops_again_at_once(product, monkeypatch):
    seen = _stopped_by_the_judge(product, monkeypatch, [["the list stays empty", None], ["nothing is listed", None],
                                                       [None, None]])
    before, stopped = agents(product), product.status()["stopped"]
    cli.main(product.args)                                   # the owner starts it again without a word
    st = product.status()
    assert agents(product) == before and seen["n"] == 2      # no agent ran, no judge either
    assert st["phase"] == "judge" and st["round"] == 2 and st["stopped"] == stopped
    assert "Factory wieder angehalten:** Der Richter war nach Runde 2 nicht zufrieden" in comments(product)
    assert any(e.get("outcome") == "needs_guidance" for e in product.events())
    answer(product, "the list is read from the wrong file")
    cli.main(product.args)                                   # with a comment it goes on as before
    st = product.status()
    assert st["phase"] == "delivered" and st["round"] == 3 and st["stopped"] is None
    assert agents(product)[len(before):] == ["rework", "reviewer"] and seen["n"] == 3


def test_the_comment_reaches_the_implementer_after_a_stop_without_one(product, monkeypatch):
    findings = []
    _stopped_by_the_judge(product, monkeypatch, [["the list stays empty", None], ["nothing is listed", None],
                                                 [None, None]])
    judge_run = fake.run

    def run(role, values, cwd, out):
        judge_run(role, values, cwd, out)
        if role == "implementer" and values.get("findings"):
            findings.append(str(values["findings"]))
    monkeypatch.setattr(fake, "run", run)
    cli.main(product.args)                                   # stopped again: asks for a comment
    cli.main(product.args + ["--answer", "read the list from tiny.json"])
    assert findings and "read the list from tiny.json" in findings[-1] and "nothing is listed" in findings[-1]


def test_without_the_rule_a_restart_after_the_judge_runs_a_round_as_before(product, monkeypatch):
    overrides(product, modes="{ judge: gate }", judge_restart_needs_comment="false")
    run, seen = judging([["the list stays empty", None], ["nothing is listed", None], [None, None]])
    monkeypatch.setattr(fake, "run", run)
    cli.main(product.args)
    cli.main(product.args)
    assert product.status()["stopped"] in deliver.JUDGE_STOPS
    cli.main(product.args)                                   # no comment, but the rule is off
    st = product.status()
    assert st["phase"] == "delivered" and st["round"] == 3 and seen["n"] == 3
