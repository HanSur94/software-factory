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

    assert _sweep(product)["ci"] == [] and merged == []                     # not before its pause is over
    _time_passes(product)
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
    _time_passes(product)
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


# ---- a refused merge is tried again with a growing pause, then held (#90) ------------------

def _minutes_until(ts):
    from datetime import datetime, timezone
    when = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return round((when - datetime.now(timezone.utc)).total_seconds() / 60)


def _time_passes(product):
    """The pause before the next try is over."""
    t = ticket_ctx(product)
    t.status["merge_retry"]["next"] = "2020-01-01T00:00:00Z"
    t.save("time passes")


REFUSAL = "Base branch was modified. Review and try the merge again."


def test_a_refused_merge_is_tried_again_with_a_growing_pause_and_then_held(product, monkeypatch):
    from factory import pragent
    ctx = _delivered(product)
    refusals = [REFUSAL] * 20
    merged = _github(monkeypatch, refusals)
    _base_at(monkeypatch)
    assert deliver.ci_result(ctx, "suite", "success", "9", "") == "pass"      # refusal 1
    st = product.status()
    assert st["merge_retry"]["counts"] == {f"der Merge wurde abgelehnt: {REFUSAL}": 1}
    assert _minutes_until(st["merge_retry"]["next"]) == 15
    for _ in range(3):
        _sweep(product)                                                       # the pause is not over: not asked
    assert len(refusals) == 19

    for left, pause in ((18, 30), (17, 60), (16, 120)):                       # refusals 2, 3 and 4
        _time_passes(product)
        _sweep(product)
        assert len(refusals) == left and _minutes_until(product.status()["merge_retry"]["next"]) == pause
    waiting = _outcomes(product, "merge_waiting")
    assert len([w for w in waiting if REFUSAL in w["detail"]]) == 1           # the same refusal is written once

    _time_passes(product)
    done = _sweep(product)                                                    # refusal 5: held for a person
    held = _outcomes(product, "merge_held")[-1]
    assert "5-mal aus demselben Grund" in held["detail"] and REFUSAL in held["detail"] and len(refusals) == 15
    assert pragent.left_for_human(ctx.cfg, product.run_dir.parent, 1)        # the PR agent's now, or yours
    _time_passes(product)
    _sweep(product)
    assert len(refusals) == 15 and merged == [] and done["ci"] == []         # no more tries


def test_a_new_base_is_tried_at_once_and_counts_afresh(product, monkeypatch):
    ctx = _delivered(product)
    refusals = [REFUSAL, REFUSAL]
    merged = _github(monkeypatch, refusals)
    _base_at(monkeypatch)
    assert deliver.ci_result(ctx, "suite", "success", "9", "") == "pass"
    _sweep(product)
    assert len(refusals) == 1                                                 # waits for its pause
    _base_at(monkeypatch, "c" * 40)                                           # another change landed on the base
    _sweep(product)
    st = product.status()
    assert refusals == [] and st["merge_retry"]["base"] == "c" * 40
    assert list(st["merge_retry"]["counts"].values()) == [1]
    _time_passes(product)
    assert _sweep(product)["ci"] == [(1, "merged")] and merged == [PR] and product.status()["merge_retry"] is None


def test_the_factorys_own_wait_is_not_paused_or_held(product, monkeypatch):
    from factory import aftermerge
    ctx = _delivered(product)
    merged = _github(monkeypatch, [])
    _base_at(monkeypatch)
    pause = ["Auto-Merge ist pausiert: der Merge von #9 hat den Basis-Branch rot gemacht"]
    monkeypatch.setattr(aftermerge, "paused", lambda c: pause[0] if pause else None)
    for _ in range(7):
        deliver.ci_result(ticket_ctx(product), "suite", "success", "9", "")
    st = product.status()
    assert not (st.get("merge_retry") or {}).get("next") and not [e for e in _outcomes(product, "merge_held")
                                                                   if "pausiert" in e["detail"]]
    pause.clear()                                                             # the pause is over: merged at the next sweep
    assert _sweep(product)["ci"] == [(1, "merged")] and merged == [PR]


def test_the_retry_settings_have_defaults_and_can_be_switched_off(product):
    from factory import config
    cfg = cli.load_config()
    assert deliver.retry_settings(cfg) == {"backoff": [15.0, 30.0, 60.0, 120.0], "hold_after": 5}
    off = config.deep_merge(cfg, {"delivery": {"merge_retry": {"backoff_minutes": [], "hold_after": 0}}})
    config.check(off, "test")
    assert deliver.retry_settings(off) == {"backoff": [], "hold_after": 0}
    assert deliver.retry_due({}) and deliver.retry_due({"merge_retry": {"next": None}})
    assert not deliver.retry_due({"merge_retry": {"next": "2999-01-01T00:00:00Z", "base": "b"}}, "b")
    assert deliver.retry_due({"merge_retry": {"next": "2999-01-01T00:00:00Z", "base": "b"}}, "c")
