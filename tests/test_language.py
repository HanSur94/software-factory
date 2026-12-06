"""ui.language: what the factory writes on issues and pull requests, in German (as before) or in English."""
import re
from types import SimpleNamespace

import pytest

from conftest import sh
from factory import cli, deliver, hosts, i18n, judge, prreview, split
from factory.config import load_config, problems

# Words no English text of the factory has. Names stay: Software Factory, Orchestrator, Review, Plan, Checks.
GERMAN = re.compile(r"[äöüÄÖÜß]|\b(der|das|und|nicht|ist|wird|wurde|von|mit|auf|Richter|Auftrag|Runde|Kosten|Verbraucht|"
                    r"bestanden|Tor|Szenarien|lokaler|Beschreibung|Hinweise|Annahmen|weil|Factory angehalten)\b")


def speak(product, lang: str | None, more: str = "") -> None:
    profile = product.repo / ".factory" / "profile.yaml"
    said = f"  ui:\n    language: {lang}\n" if lang else ""
    profile.write_text(profile.read_text() + "overrides:\n" + said + more)
    sh(product.repo, "git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qam", "language")


def written(product) -> str:
    """Everything a local ticket wrote for people: the pull request's text and its comments."""
    return "\n".join(p.read_text() for p in (product.run_dir / "pr.md", product.run_dir / "comments.md") if p.exists())


def test_a_ticket_in_english_writes_its_pull_request_and_comments_in_english(product):
    speak(product, "en", "  delivery:\n    auto_merge: true\n")
    assert cli.main(product.args) == 0 and product.status()["phase"] == "delivered"
    text = written(product)
    for said in ("**Request:** ", "**Acceptance criteria**", "**Plan** (1 tasks): ", "| Check | Mode | Result |",
                 "| Checks | gate | passed |", "2 of 2 scenarios, threshold ", "Cost: $0.00 in 5 agent runs, round 1.",
                 "Created by the Software Factory. Please check and merge by hand.",
                 "**Ready for review:** local branch factory/1-add-a-thing (description: ",
                 "Not merged automatically, because:", "- the judge had only 2 scenarios, at least 3 are required", "Spent: $0.00."):
        assert said in text, said
    assert "Closes #1" in text                       # GitHub's own word, the same in every language
    assert not GERMAN.search(text), GERMAN.search(text)
    held = [e["detail"] for e in product.events() if e.get("outcome") == "merge_held"]
    assert held == ["this run has no code host to merge on; the judge had only 2 scenarios, at least 3 are required"]


def test_without_the_setting_and_with_de_a_ticket_writes_what_it_always_wrote(product):
    assert i18n.lang_of(load_config()) == "de"       # the default: no project changes its language by an update
    speak(product, "de")
    assert cli.main(product.args) == 0
    text = written(product)
    for said in ("**Auftrag:** ", "**Abnahmekriterien**", "**Plan** (1 Tasks): ", "| Prüfung | Modus | Ergebnis |",
                 "| Checks | Tor | bestanden |", "2 von 2 Szenarien, Schwelle ", "Kosten: 0.00 $ in 5 Agent-Läufen, Runde 1.",
                 "Erstellt von der Software Factory. Bitte prüfen und von Hand mergen.",
                 "**Bereit zur Prüfung:** lokaler Branch factory/1-add-a-thing (Beschreibung: ", "Verbraucht: 0.00 $."):
        assert said in text, said


def test_a_stop_and_a_plan_that_waits_for_approval_speak_english(product, monkeypatch):
    speak(product, "en", "  pipeline:\n    questions: ask\n    human_plan_approval_above: { tasks: 0 }\n")
    cli.main(product.args)
    asked = written(product)
    assert "**Plan for approval** (1 tasks)" in asked and "Reply with `/approve` to approve the plan." in asked
    assert not GERMAN.search(asked), GERMAN.search(asked)
    ctx = cli.make_ctx(SimpleNamespace(repo=str(product.repo), issue=1, issue_file=str(product.issue), budget=None), local=True)
    assert ctx.lang == "en" and ctx.host.lang == "en"
    from factory import pipeline
    pipeline._stop(ctx, ctx.t("gh.stop.budget"))
    stopped = written(product)
    assert "**Factory stopped** in phase `" in stopped and "The ticket's budget is used up" in stopped
    assert "Spent so far: $0.00. The label `factory:go` starts the ticket again at this point" in stopped
    assert ctx.status["stopped"] == "The ticket's budget is used up"
    assert not GERMAN.search(stopped), GERMAN.search(stopped)


def test_only_german_and_english_can_be_set():
    cfg = load_config()
    assert not problems({**cfg, "ui": {"language": "en"}})
    assert any("language" in line for line in problems({**cfg, "ui": {"language": "fr"}}))


def test_every_text_for_github_keeps_its_shape_in_both_languages():
    de, en = i18n.catalog("de"), i18n.catalog("en")
    posted = [key for key in de if key.startswith("gh.")]
    assert len(posted) > 150
    for key in posted:
        # A comment of the factory starts bold: that is how an owner's own comment is told from it (pipeline.owner_rework).
        assert de[key].startswith("**") == en[key].startswith("**"), key
        assert de[key].count("\n") == en[key].count("\n"), key
        assert de[key].count("`") == en[key].count("`"), key
        assert not GERMAN.search(en[key]), (key, GERMAN.search(en[key]))


def test_a_text_the_factory_reads_again_is_known_in_both_languages():
    # A ticket keeps the language it was written in; a later run may be set to the other one.
    assert set(deliver.JUDGE_UNSATISFIED) == {"Richter nach der letzten Runde nicht zufrieden", "The judge is not satisfied after the last round"}
    for body, parent, needs in (("Teil von #7\n\n**Ziel:** x\n\nHängt ab von: #8, #9\n", "7", "#8, #9"),
                                ("Part of #7\n\n**Goal:** x\n\nDepends on: #8, #9\n", "7", "#8, #9")):
        assert split.PARENT.search(body).group(1) == parent and split.NEEDS.search(body).group(1) == needs
    assert hosts.BLOCKING == ("**Blockierend:** ", "**Blocking:** ")
    english = hosts.comment_only("x", "en")
    assert english.endswith("its review counts._") and hosts.comment_only(english, "de") == english   # said once
    assert hosts.comment_only("x").endswith(hosts.COMMENT_ONLY)


def test_the_review_on_the_pull_request_and_the_judges_words_follow_the_language():
    review = {"verdict": "changes", "blocking": [{"file": "a.py", "line": 2, "text": "wrong"}, {"text": "elsewhere"}],
              "minor": [{"text": "small"}], "needs_human": [{"text": "choose"}]}
    posted = prreview.payload(review, "Summary.", {"a.py": "@@ -1,2 +1,2 @@\n a\n-b\n+c\n"}, "abc", 2, lang="en")
    assert posted["comments"][0]["body"] == "**Blocking:** wrong"
    assert posted["body"].startswith("**The factory's review** (round 2): changes needed.")
    assert "**Blocking, outside the diff**" in posted["body"] and "**Your decision**" in posted["body"] and "**Minor**" in posted["body"]
    german = prreview.payload(review, "Summary.", {"a.py": "@@ -1,2 +1,2 @@\n a\n-b\n+c\n"}, "abc", 2)
    assert german["comments"][0]["body"] == "**Blockierend:** wrong"
    assert german["body"].startswith("**Review der Factory** (Runde 2): Änderungen nötig.")
    scenario = "A user removes entry five from a list of two and expects an error message and exit code two."
    leaked = "user removes entry five from a list of two and expects an error"
    assert judge.safe_symptom(leaked, scenario, lang="en") == "Failure withheld: it contained text from the scenario."
    assert judge.safe_symptom(leaked, scenario) == judge.WITHHELD and judge.safe_symptom("", scenario, lang="en") == "no description"
