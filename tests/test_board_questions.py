"""A waiting ticket's questions on the board, each with the asker's proposal, and answering them from the board."""
import json

from factory import board, contracts, pipeline, stations


def _waiting(reason, **files):
    status = {"phase": "plan", "waiting": {"reason": reason, "since": "2026-11-22T10:00:00Z"}}
    return {"status.json": json.dumps(status), **files}


def test_the_card_carries_the_planners_questions_with_their_proposals():
    plan = "---\nschema: plan/1\nquestions: [\"Wait for 255?\", \"Which curve?\"]\nproposals: [\"Yes, wait.\"]\n---\n# Plan\n"
    card = board.card("me/game", 302, _waiting("plan_questions", **{"plan.md": plan}), None, None)
    assert card["column"] == "waiting"
    assert card["questions"] == ["Wait for 255?", "Which curve?"]
    assert card["proposals"] == ["Yes, wait.", ""]                 # one per question, "" where the planner gave none


def test_intake_questions_come_from_the_ticket():
    ticket = {"questions": ["Which colour?"], "proposals": ["Blue."]}
    card = board.card("me/game", 7, _waiting("intake_questions", **{"ticket.json": json.dumps(ticket)}), None, None)
    assert card["questions"] == ["Which colour?"] and card["proposals"] == ["Blue."]


def test_a_blank_question_takes_its_proposal_with_it():
    ticket = {"questions": ["", "Which colour?"], "proposals": ["Nothing.", "Blue."]}
    card = board.card("me/game", 7, _waiting("intake_questions", **{"ticket.json": json.dumps(ticket)}), None, None)
    assert card["questions"] == ["Which colour?"] and card["proposals"] == ["Blue."]


def test_a_ticket_that_does_not_wait_has_no_questions():
    plan = "---\nquestions: [Old question?]\nproposals: [Old answer.]\n---\n"
    card = board.card("me/game", 8, {"status.json": json.dumps({"phase": "implement"}), "plan.md": plan}, None, None)
    assert card["questions"] == [] and card["proposals"] == []


def test_answering_posts_the_text_as_an_issue_comment(monkeypatch):
    calls = []

    class Done:
        returncode, stdout, stderr = 0, "", ""

    monkeypatch.setattr(board.subprocess, "run", lambda argv, **kw: calls.append((argv, kw.get("input"))) or Done())
    assert board.answer("me/game", 302, "  Vorschläge übernommen  ")["ok"]
    assert calls == [(["gh", "issue", "comment", "302", "--repo", "me/game", "--body-file", "-"], "Vorschläge übernommen")]
    assert board.answer("me/game", 302, "   ")["error"] and len(calls) == 1
    assert board.answer("me/game", 302, "x" * 20_001)["error"] and len(calls) == 1


def test_an_answer_github_refuses_is_an_error(monkeypatch):
    class Refused:
        returncode, stdout, stderr = 1, "", "GraphQL: Could not resolve to an issue"

    monkeypatch.setattr(board.subprocess, "run", lambda argv, **kw: Refused())
    try:
        board.answer("me/game", 302, "Yes.")
    except RuntimeError as exc:
        assert "Could not resolve" in str(exc)
    else:
        raise AssertionError("a refused comment must not report success")


def test_the_issue_comment_shows_each_proposal_under_its_question():
    text = pipeline._questions(["Wait?", "Curve?"], "Der Planer braucht eine Entscheidung:", ["Yes."])
    assert "1. Wait?\n   *Vorschlag:* Yes.\n2. Curve?\n" in text
    assert pipeline._questions(["Wait?"], "Intro") == pipeline._questions(["Wait?"], "Intro", [])


def test_the_intake_and_the_planner_are_asked_for_proposals():
    for rules in (stations.NEEDS_INFO, stations.QUESTIONS):
        assert all("`proposals`" in rule for rule in rules.values())


def test_proposals_fit_the_contracts(tmp_path):
    plan = tmp_path / "plan.md"
    plan.write_text("---\nschema: plan/1\nticket: 3\nsummary: s\ntasks:\n  - id: T1\n    title: t\n    goal: g\n"
                    "    acceptance: [a]\nquestions: [\"Which?\"]\nproposals: [\"This one.\"]\n---\n\n# Plan\n")
    assert contracts.read_frontmatter(plan, "plan")[0]["proposals"] == ["This one."]
    contracts.validate({"schema": "ticket/1", "id": 1, "title": "t", "status": "needs_info", "mandate": "", "acceptance": [],
                        "size": "S", "sensitive": False, "questions": ["Which?"], "proposals": ["This one."]}, "ticket")
