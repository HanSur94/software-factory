"""Auto-merge waits until GitHub lets it merge, and resolves conflicts until it can (deliver, orchestrator.sweep)."""
import json

from conftest import sh  # noqa: F401 - the product fixture
from test_autonomy import comments, delivered_with_a_pr, dispatches, overrides, ticket_ctx

from factory import cli, deliver, hosts, orchestrator

PR = "https://github.com/me/tiny/pull/5"
AUTO = ("  delivery:\n    auto_merge: true\n    auto_merge_rules: { require_judge: false }\n"
        "  verify:\n    generated_scenarios: { enabled: false }\n")


def _github(monkeypatch, refusals, merge_state="clean", head="a" * 40):
    """GitHub refuses the merge as long as refusals has entries; merged collects what it merged."""
    merged = []

    def merge_pr(self, url, branch, method):
        if refusals:
            return refusals.pop(0)
        merged.append(url)
        return None

    monkeypatch.setattr(hosts.LocalHost, "can_merge", True, raising=False)
    monkeypatch.setattr(hosts.LocalHost, "merge_pr", merge_pr, raising=False)
    monkeypatch.setattr(hosts.LocalHost, "checks_state", lambda self, sha: "green")
    monkeypatch.setattr(hosts.LocalHost, "pull_request",
                        lambda self, url: {"head": head, "conflict": merge_state == "dirty", "merge_state": merge_state})
    return merged


def _delivered(product):
    overrides(product, AUTO)
    assert cli.main(product.args[:-2]) == 0     # no scenarios: the judge gives no verdict, the CI decides
    ctx = ticket_ctx(product)
    ctx.status["pr"] = PR
    ctx.save("pull request on GitHub")
    return ctx


def _sweep(product):
    return orchestrator.sweep(ticket_ctx(product), lambda n: ticket_ctx(product, n))


def _outcomes(product, name):
    return [e for e in product.events() if e.get("outcome") == name]


def _workflows(product):
    path = product.run_dir / "workflows.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_a_merge_github_refuses_for_now_is_tried_again_by_the_sweep(product, monkeypatch):
    ctx = _delivered(product)
    merged = _github(monkeypatch, ["Required status check \"suite\" is expected."] * 2)
    assert deliver.ci_result(ctx, "suite", "success", "9", "") == "pass"
    assert deliver.ci_result(ticket_ctx(product), "suite", "success", "9", "") == "pass"
    waiting = _outcomes(product, "merge_waiting")
    assert len(waiting) == 1 and "is expected" in waiting[0]["detail"]       # the same refusal is said once
    evs = product.events()
    after = evs[max(i for i, e in enumerate(evs) if e.get("outcome") == "delivered"):]
    assert not [e for e in after if e.get("outcome") == "merge_held"]       # waiting, not held for you

    done = _sweep(product)                                                    # GitHub lets it merge now
    assert done["ci"] == [(1, "merged")] and merged == [PR] and product.status()["phase"] == "merged"
    # the base moved on: the orchestrator looks at the other pull requests now, not within the hour
    assert _workflows(product)[-1] == {"workflow": "factory.yml", "ref": "main", "inputs": {"orchestrate": "true"}}


def test_a_merge_a_rule_holds_is_not_tried_again(product, monkeypatch):
    ctx = _delivered(product)
    merged = _github(monkeypatch, [])
    ctx.cfg["delivery"]["auto_merge_rules"]["max_changed_lines"] = 10      # too big for a merge without you
    ctx.status["changed_lines"] = 50
    assert deliver.ci_result(ctx, "suite", "success", "9", "") == "pass"
    assert _outcomes(product, "merge_held") and not _outcomes(product, "merge_waiting")
    assert _sweep(product)["ci"] == [] and merged == []


def test_a_branch_behind_its_base_is_brought_up_to_date_once_per_head(product, monkeypatch):
    _delivered(product)
    merged = _github(monkeypatch, [], merge_state="behind")
    done = _sweep(product)
    assert done["ci"] == [(1, "updated")] and merged == []
    updates = (product.run_dir / "updated-branches.jsonl").read_text().splitlines()
    assert [json.loads(u) for u in updates] == [{"pr": PR, "head": "a" * 40}]
    assert _outcomes(product, "base_updated")
    assert "GitHub arbeitet den neuen Stand ein" in done["decisions"][0]["why"]
    _sweep(product)                                                           # GitHub has not moved the head yet
    assert len((product.run_dir / "updated-branches.jsonl").read_text().splitlines()) == 1


def test_a_pull_request_github_is_still_working_out_is_left_for_the_next_sweep(product, monkeypatch):
    _delivered(product)
    merged = _github(monkeypatch, [], merge_state="unknown")
    assert _sweep(product)["ci"] == [] and merged == []
    assert not (product.run_dir / "updated-branches.jsonl").exists()


def test_a_conflict_found_at_delivery_is_resolved_right_away(product, monkeypatch):
    overrides(product, AUTO)
    monkeypatch.setattr(hosts.LocalHost, "can_merge", True, raising=False)

    def conflict(ctx, title, verdict=None):
        raise deliver.BaseConflict("c" * 40)

    monkeypatch.setattr(deliver, "_freshen", conflict)
    assert cli.main(product.args[:-2]) == 0
    st = product.status()
    assert st["phase"] == "rework_base" and st["conflict_base"] == "c" * 40 and st["conflict_rounds"] == 1
    assert dispatches(product) == [{"issue": 1}]
    assert "Merge-Konflikt" in comments(product) and "Bereit zur Prüfung" not in comments(product)


def test_after_max_conflict_rounds_the_conflict_stays_with_the_owner(product, monkeypatch):
    overrides(product, "  delivery:\n    max_conflict_rounds: 1\n")
    heads = delivered_with_a_pr(product, monkeypatch)
    assert _sweep(product)["conflicts"] == [1]                                # round 1 of 1
    st = product.status()
    st["phase"] = "delivered"                                                 # it delivered, and conflicts again
    (product.run_dir / "status.json").write_text(json.dumps(st))
    monkeypatch.setattr(orchestrator, "_age_minutes", lambda ts: 999.0)
    heads["base"] = "c" * 40
    assert _sweep(product)["conflicts"] == []
    st = product.status()
    assert st["conflict_given_up"] and st["phase"] == "delivered" and len(dispatches(product)) == 1
    assert comments(product).count("Er bleibt jetzt für dich") == 1
    assert _outcomes(product, "merge_held")[-1]["detail"] == "Merge-Konflikt mit main nach 1 Runden"
    heads["base"] = "d" * 40                                                  # the base moves on again: said once
    _sweep(product)
    assert comments(product).count("Er bleibt jetzt für dich") == 1 and len(dispatches(product)) == 1


def test_github_reports_the_merge_state_and_is_asked_again_while_it_computes(monkeypatch):
    host = hosts.GitHubHost.__new__(hosts.GitHubHost)
    host.repo = "me/tiny"
    answers = [{"state": "open", "mergeable": None, "mergeable_state": "unknown", "head": {"sha": "a" * 40}},
               {"state": "open", "mergeable": True, "mergeable_state": "behind", "head": {"sha": "a" * 40}}]
    monkeypatch.setattr(hosts.GitHubHost, "_api", lambda self, method, path, body=None, check=True: answers.pop(0))
    monkeypatch.setattr(hosts.time, "sleep", lambda s: None)
    assert host.pull_request(PR) == {"head": "a" * 40, "conflict": False, "merge_state": "behind"}

    sent = []
    monkeypatch.setattr(hosts.GitHubHost, "_api", lambda self, method, path, body=None, check=True:
                        sent.append((method, path, body)) or {})
    assert host.update_branch(PR, "a" * 40) is None
    assert sent == [("PUT", "pulls/5/update-branch", {"expected_head_sha": "a" * 40})]


def test_a_branch_update_github_refuses_is_tried_again(product, monkeypatch):
    _delivered(product)
    _github(monkeypatch, [], merge_state="behind")
    answers = ["Unprocessable Entity: expected head sha didn't match current head ref", None]
    monkeypatch.setattr(hosts.LocalHost, "update_branch", lambda self, url, head: answers.pop(0))
    assert _sweep(product)["ci"] == []
    assert "expected head sha" in _outcomes(product, "merge_waiting")[-1]["detail"]
    assert _sweep(product)["ci"] == [(1, "updated")] and answers == []


def test_a_red_ci_is_caught_up_while_github_still_works_out_the_merge(product, monkeypatch):
    _delivered(product)
    _github(monkeypatch, [], merge_state="unknown")
    monkeypatch.setattr(hosts.LocalHost, "checks_state", lambda self, sha: "red")
    monkeypatch.setattr(hosts.LocalHost, "failed_check", lambda self, sha: ("suite", "77"), raising=False)
    assert _sweep(product)["ci"] == [(1, "rework")]


# ---- a conflict that stays is handed on, not retried (#88) ----------------------------------

def _base_at(monkeypatch, sha="b" * 40):
    monkeypatch.setattr(hosts.LocalHost, "branch_head", lambda self, branch: sha)


def test_a_conflict_that_stays_on_the_same_base_is_handed_to_the_pr_agent(product, monkeypatch):
    from factory import pragent
    _delivered(product)
    merged = _github(monkeypatch, [], merge_state="dirty")
    _base_at(monkeypatch)
    done = _sweep(product)                                                    # one round on this base
    assert done["conflicts"] == [1] and product.status()["phase"] == "rework_base" and len(dispatches(product)) == 1

    t = ticket_ctx(product)                                                   # the round delivered again
    t.status["phase"] = "delivered"
    t.emit("pipeline", "pipeline", outcome="delivered", detail=PR)
    t.save("delivered again")
    tickets = product.run_dir.parent
    assert not pragent.left_for_human(t.cfg, tickets, 1)                      # deliver may still merge it
    done = _sweep(product)                                                    # GitHub still sees the conflict
    assert done["conflicts"] == [] and done["ci"] == [] and merged == [] and len(dispatches(product)) == 1
    held = [e for e in _outcomes(product, "merge_held") if "besteht weiter" in e["detail"]]
    assert len(held) == 1 and "bbbbbbb" in held[0]["detail"]
    assert done["decisions"][-1]["action"] == "left" and "PR-Agent" in done["decisions"][-1]["why"]
    assert pragent.left_for_human(t.cfg, tickets, 1)                          # the PR agent's fix round takes it now
    count = len(_outcomes(product, "merge_held"))
    _sweep(product)
    assert len(_outcomes(product, "merge_held")) == count and merged == []    # said once, nothing retried


def test_a_branch_update_refused_for_a_conflict_is_not_asked_again(product, monkeypatch):
    _delivered(product)
    merged = _github(monkeypatch, [], merge_state="behind")
    _base_at(monkeypatch)
    asked = []
    monkeypatch.setattr(hosts.LocalHost, "update_branch",
                        lambda self, url, head: asked.append(head) or "gh api -X PUT failed: merge conflict")
    done = _sweep(product)                                                    # refused: a conflict, so one rework round
    st = product.status()
    assert asked == ["a" * 40] and st["update_conflict"] == "a" * 40 and done["conflicts"] == [1]
    assert st["phase"] == "rework_base" and merged == []

    t = ticket_ctx(product)                                                   # delivered again on the same base and
    t.status["phase"] = "delivered"                                           # GitHub refuses the same head again
    t.status["updated_from"] = t.status["update_conflict"] = None
    t.emit("pipeline", "pipeline", outcome="delivered", detail=PR)
    t.save("delivered again")
    _sweep(product)
    assert len(asked) == 2 and "besteht weiter" in _outcomes(product, "merge_held")[-1]["detail"]
    for _ in range(3):
        _sweep(product)
    assert len(asked) == 2 and merged == []                                   # not asked again for this head
    assert deliver.update_base(ticket_ctx(product), "a" * 40) == "conflict"


def dispatches(product):
    path = product.run_dir / "dispatched.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
