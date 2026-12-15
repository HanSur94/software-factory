"""The size guard (verify.limits.max_changed_lines): it only says something, so by default it says nothing.
The changed lines are counted either way, for the merge rules and the reviewer's model choice."""

from factory import checks, events
from factory.config import load_config, problems

from test_evidence import git, make_ctx


def changed(tmp_path, lines: int, limit):
    ctx, repo = make_ctx(tmp_path)
    ctx.cfg["verify"] = {"limits": {"max_changed_lines": limit}}
    (repo / "a.txt").write_text("x\n" * lines)
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "change")
    return ctx, repo


def guards(ctx):
    return [e for e in events.read(ctx.run_dir) if e["kind"] == "guard"]


def test_the_size_guard_is_off_by_default_and_documented():
    cfg = load_config()
    assert cfg["verify"]["limits"]["max_changed_lines"] is None and problems(cfg) == []


def test_without_a_limit_the_lines_are_counted_but_nothing_is_said(tmp_path):
    ctx, repo = changed(tmp_path, 900, None)
    checks.size_limit(ctx, repo)
    assert ctx.status["changed_lines"] == 900
    assert guards(ctx) == [] and ctx.status["notes"] == []


def test_a_limit_that_is_set_still_writes_the_guard_and_the_note(tmp_path):
    ctx, repo = changed(tmp_path, 12, 10)
    checks.size_limit(ctx, repo)
    assert ctx.status["changed_lines"] == 12
    assert [g["outcome"] for g in guards(ctx)] == ["over_limit"]
    assert any("12" in n and "10" in n for n in ctx.status["notes"])


def test_counting_alone_says_nothing(tmp_path):
    ctx, repo = changed(tmp_path, 12, 10)
    assert checks.count_lines(ctx, repo) == 12 and ctx.status["changed_lines"] == 12
    assert guards(ctx) == []
