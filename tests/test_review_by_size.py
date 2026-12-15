"""The reviewer's model by the size of the change (roles.reviewer.by_size): off by default, first match wins."""
import copy

from conftest import sh
from test_autonomy import overrides

from factory import cli, stations
from factory.agent import AgentResult
from factory.config import load_config, problems

from test_evidence import make_ctx

SIZES = [{"max_lines": 50, "model": "claude-haiku-5-5", "effort": "low"},
         {"max_lines": 300, "model": "claude-sonnet-5-5"}]


def reviewer_ctx(tmp_path, by_size=None, lines=None):
    ctx, repo = make_ctx(tmp_path)
    ctx.cfg = load_config()
    if by_size is not None:
        ctx.cfg["roles"]["reviewer"]["by_size"] = by_size
    if lines is not None:
        ctx.status["changed_lines"] = lines
    return ctx, repo


def asked(monkeypatch):
    """The model and effort each station run is started with."""
    seen = []

    def run_station(ctx, role, template, values, cwd, out, loader, **more):
        seen.append((role, more.get("model"), more.get("effort")))
        return None, [{"verdict": "approve", "blocking": []}]
    monkeypatch.setattr(stations, "run_station", run_station)
    return seen


def test_it_is_off_by_default_so_the_roles_model_reviews(tmp_path, monkeypatch):
    assert "by_size" not in load_config()["roles"]["reviewer"]
    seen = asked(monkeypatch)
    ctx, repo = reviewer_ctx(tmp_path, lines=10)
    stations.review(ctx, repo, {"sensitive": False})
    assert seen == [("reviewer", None, None)]


def test_the_first_entry_the_change_fits_into_picks_the_model(tmp_path, monkeypatch):
    seen = asked(monkeypatch)
    for n, (lines, want) in enumerate([(10, ("claude-haiku-5-5", "low")), (50, ("claude-haiku-5-5", "low")),
                                       (51, ("claude-sonnet-5-5", None)), (300, ("claude-sonnet-5-5", None)),
                                       (301, (None, None)), (None, (None, None))]):
        (tmp_path / str(n)).mkdir()
        ctx, repo = reviewer_ctx(tmp_path / str(n), SIZES, lines)
        stations.review(ctx, repo, {"sensitive": False})
        assert seen[-1] == ("reviewer", *want), lines


def test_the_chosen_model_is_recorded_and_the_fallback_still_applies(tmp_path, monkeypatch):
    ctx, repo = reviewer_ctx(tmp_path, SIZES, 120)
    ctx.cfg["roles"]["reviewer"]["fallback"] = "claude-opus-5-5"
    started = []

    def run_agent(cfg, profile, role, prompt, cwd, model, effort, **more):
        started.append(model)
        if model == "claude-sonnet-5-5":
            return AgentResult(False, error="refused", model=model)
        (ctx.run_dir / "review.md").write_text("---\nschema: review/1\nverdict: approve\nblocking: []\nminor: []\n---\n")
        return AgentResult(True, text="ok", model=model)
    monkeypatch.setattr(stations, "run_agent", run_agent)
    monkeypatch.setattr(stations, "station_skills", lambda ctx, rc, sensitive: ([], [], []))
    assert stations.review(ctx, repo, {"sensitive": False})["verdict"] == "approve"
    assert started == ["claude-sonnet-5-5", "claude-opus-5-5"]
    runs = [e for e in __import__("factory.events", fromlist=["read"]).read(ctx.run_dir) if e["kind"] == "agent"]
    assert [e["model"] for e in runs] == ["claude-sonnet-5-5", "claude-opus-5-5"]


def test_the_setting_is_checked_like_any_model(tmp_path):
    cfg = load_config()
    good = copy.deepcopy(cfg)
    good["roles"]["reviewer"]["by_size"] = SIZES
    assert problems(good) == []
    wrong = copy.deepcopy(cfg)
    wrong["roles"]["reviewer"]["by_size"] = [{"max_lines": 100, "model": "gpt-6.2-sol"}]   # a model of codex
    assert any("roles.reviewer.by_size[0].model" in p for p in problems(wrong))
    broken = copy.deepcopy(cfg)
    broken["roles"]["reviewer"]["by_size"] = [{"model": "claude-sonnet-5-5"}]               # no max_lines
    assert problems(broken)


def test_in_a_ticket_the_lines_are_counted_before_the_review(product, monkeypatch):
    overrides(product, "  roles:\n    reviewer:\n      by_size: [{ max_lines: 100000, model: claude-sonnet-5-5 }]\n")
    real, seen = stations.run_station, []

    def run_station(ctx, role, template, values, cwd, out, loader, **more):
        if role == "reviewer":
            seen.append((more.get("model"), ctx.status.get("changed_lines")))
        return real(ctx, role, template, values, cwd, out, loader, **more)
    monkeypatch.setattr(stations, "run_station", run_station)
    assert cli.main(product.args) == 0
    assert seen and seen[0][0] == "claude-sonnet-5-5" and seen[0][1] > 0
    assert sh(product.repo, "git", "status", "--porcelain") == ""
