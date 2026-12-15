"""Bringing in the base before the merge (deliver._freshen): the checks run again only when they can tell something,
and then with the faster command a check names for that run (checks[].after_base)."""
import json

from conftest import sh
from test_merge_order import AUTO, OFF, commit, merging, outcomes
from test_autonomy import comments

from factory import checks, cli, deliver, events, hosts
from factory.config import load_config, problems


def profile(product, extra_overrides="", after_base=False):
    """The tiny product's profile, with a check that notes which of its commands ran."""
    log = product.work.parent / "check-runs.txt"
    quick = f'\n    after_base: "echo quick >> {log}; test -f README.md"' if after_base else ""
    (product.repo / ".factory" / "profile.yaml").write_text(
        "schema: profile/1\nname: tiny\nchecks:\n"
        f'  - name: readme\n    run: "echo full >> {log}; test -f README.md"{quick}\n'
        "agent_commands: [python3]\n"
        "overrides:\n" + AUTO + extra_overrides + OFF)   # extra_overrides: more lines under delivery
    sh(product.repo, "git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qam", "profile")
    return log


def base_moves(product, monkeypatch, name="elsewhere.md", text="x\n", green=None):
    """Another ticket changes the base while this one waits for its merge. green: what the state says about the
    last check run when the merge starts. Returns the number of check runs seen before the base was brought in."""
    real, seen = deliver._freshen, []

    def moved_first(ctx, title, verdict=None):
        if not seen:
            commit(product.repo, name, text, "another ticket")
            seen.append(len([e for e in events.read(ctx.run_dir) if e["kind"] == "check"]))
            if green is not None:
                ctx.status["checks_green"] = green
        return real(ctx, title, verdict)
    monkeypatch.setattr(deliver, "_freshen", moved_first)
    return seen


def with_ci(monkeypatch):
    """The project has CI on its pull requests: the safety argument of the skip leans on it."""
    monkeypatch.setattr(hosts.LocalHost, "pr_ci", lambda self, base: True, raising=False)


def check_runs(product):
    return len([e for e in product.events() if e["kind"] == "check"])


def test_skipping_is_on_by_default_and_documented():
    cfg = load_config()
    assert cfg["delivery"]["skip_unrelated_base_checks"] is True and problems(cfg) == []
    source = open(deliver.__file__).read()
    assert "safe only when" in source and "project's own CI on the pull request" in source


def test_a_base_that_touched_none_of_the_tickets_files_does_not_run_the_checks_again(product, monkeypatch):
    with_ci(monkeypatch)
    log = profile(product)
    merged = merging(monkeypatch)
    seen = base_moves(product, monkeypatch)
    assert cli.main(product.args) == 0
    st = product.status()
    assert st["phase"] == "merged" and len(merged) == 1
    assert check_runs(product) == seen[0]                                   # not one check after the base came in
    skipped = outcomes(product, "checks_skipped")
    assert len(skipped) == 1 and "1 Dateien der Basis" in skipped[0]["detail"]
    assert "Die Checks liefen nicht noch einmal" in "\n".join(st["notes"]) + comments(product)
    assert sh(product.repo, "git", "log", "-1", "--format=%s", st["branch"]).startswith("Merge")   # the base is in
    assert log.read_text().count("full") == seen[0]


def test_switched_off_the_checks_run_again_after_every_base(product, monkeypatch):
    with_ci(monkeypatch)
    profile(product, "    skip_unrelated_base_checks: false\n")
    merged = merging(monkeypatch)
    seen = base_moves(product, monkeypatch)
    assert cli.main(product.args) == 0
    assert product.status()["phase"] == "merged" and len(merged) == 1
    assert check_runs(product) == seen[0] + 1 and not outcomes(product, "checks_skipped")


def test_a_base_that_changed_the_tickets_own_file_runs_the_faster_command(product, monkeypatch):
    with_ci(monkeypatch)
    log = profile(product, after_base=True)
    merging(monkeypatch)
    commit(product.repo, "FACTORY_DRYRUN.md", "# Dry run\n\n" + "".join(f"line {i}\n" for i in range(12)))
    seen = base_moves(product, monkeypatch, "FACTORY_DRYRUN.md",
                      "# Dry run, edited\n\n" + "".join(f"line {i}\n" for i in range(12)))
    assert cli.main(product.args) == 0
    assert not outcomes(product, "checks_skipped") and check_runs(product) == seen[0] + 1
    runs = log.read_text().split()
    assert runs[-1] == "quick" and set(runs[:-1]) == {"full"}               # the full command everywhere else
    last = [e for e in product.events() if e["kind"] == "check"][-1]
    assert last["after_base"] is True and last["outcome"] == "pass"
    state = json.loads((product.run_dir / "checks" / "state.json").read_text())
    assert "quick" in state["checks"][-1]["run"]


def test_without_a_green_run_on_this_very_commit_the_checks_run_again(product, monkeypatch):
    with_ci(monkeypatch)
    profile(product)
    merging(monkeypatch)
    seen = base_moves(product, monkeypatch, green="0" * 40)                # last green on another commit
    assert cli.main(product.args) == 0
    assert not outcomes(product, "checks_skipped") and check_runs(product) == seen[0] + 1


def test_without_ci_on_the_pull_request_the_checks_run_again(product, monkeypatch):
    profile(product)                                                       # a local run: nobody knows of a CI
    merged = merging(monkeypatch)
    seen = base_moves(product, monkeypatch)
    assert cli.main(product.args) == 0
    assert product.status()["phase"] == "merged" and len(merged) == 1
    assert check_runs(product) == seen[0] + 1 and not outcomes(product, "checks_skipped")


def test_a_red_run_clears_the_green_commit_and_a_green_one_records_it(tmp_path):
    from test_evidence import git, make_ctx
    ctx, repo = make_ctx(tmp_path, profile={"checks": [{"name": "t", "run": "test -f ok"}]})
    ctx.cfg["verify"] = {}
    ctx.status["checks_green"] = "stale"
    checks.run_all(ctx, repo)
    assert ctx.status["checks_green"] is None
    (repo / "ok").write_text("")
    checks.run_all(ctx, repo)
    assert ctx.status["checks_green"] == git(repo, "rev-parse", "HEAD")


def test_the_after_base_command_is_used_only_after_the_base():
    check = {"name": "tests", "run": "pytest -q", "after_base": "pytest -q -n auto"}
    assert checks.command(check) == "pytest -q" and checks.command(check, after_base=True) == "pytest -q -n auto"
    assert checks.command({"name": "x", "run": "make"}, after_base=True) == "make"
