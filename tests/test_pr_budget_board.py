"""Reviews of pull requests draw on the daily budget, and the board shows them as cards of their own kind
(factory/pragent.py, orchestrator.spent_today, board.open_prs)."""
import json
import time
from pathlib import Path

from test_pragent import APPROVED, Host, pr, reviewed, sweep_ctx

from factory import board, events, orchestrator, pragent
from factory.config import ROOT


def _spend(ctx, number, usd, tokens=1000):
    """A review of pull request `number` that cost `usd` today."""
    d = pragent.pr_dir(ctx.store, number)
    events.emit(d, number, "pr_reviewer", "agent", cost_usd=usd, tokens={"input": tokens})


def _record(ctx, number, record):
    pragent.store_record(pragent.pr_dir(ctx.store, number), record)


def test_what_a_review_costs_counts_towards_the_day(tmp_path):
    ctx = sweep_ctx(tmp_path, Host([]))
    ticket = ctx.store.tickets_dir() / "3"
    ticket.mkdir(parents=True)
    events.emit(ticket, 3, "implementer", "agent", cost_usd=1.25, tokens={"input": 500, "output": 100})
    assert orchestrator.spent_today(ctx.store.tickets_dir()) == 1.25
    _spend(ctx, 7, 2.5)
    assert orchestrator.spent_today(ctx.store.tickets_dir()) == 3.75          # ticket and review, one budget
    assert orchestrator.tokens_today(ctx.store.tickets_dir()) == 1600
    yesterday = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 2 * 86400))
    log = pragent.pr_dir(ctx.store, 8) / "events.jsonl"
    log.write_text(json.dumps({"schema": "event/1", "ts": yesterday, "ticket": 8, "station": "pr_reviewer", "kind": "agent",
                               "cost_usd": 9.0}) + "\n")
    assert orchestrator.spent_today(ctx.store.tickets_dir()) == 3.75          # another day's review does not count


def test_with_the_budget_used_up_the_sweep_starts_no_review_and_says_so_once(tmp_path):
    host = Host([pr(7), pr(8, sha="c" * 40)])
    ctx = sweep_ctx(tmp_path, host)
    ctx.cfg["limits"]["daily_budget_usd"] = 5.0
    _spend(ctx, 1, 5.0)
    decisions = []
    done = pragent.sweep(ctx, decisions)
    assert done["reviews"] == [] and host.dispatched == [] and done["held"] == [7]
    assert len(decisions) == 1 and decisions[0]["action"] == "pr_held" and "Tagesbudget von 5.00 $" in decisions[0]["why"]
    assert [c["text"] for c in done["open"]] == ["wartet auf das Tagesbudget"] * 2
    # nothing was marked as requested: the next sweep with budget asks for both
    ctx.cfg["limits"]["daily_budget_usd"] = 50.0
    assert pragent.sweep(ctx, [])["reviews"] == [7, 8]


def test_with_the_budget_used_up_a_review_run_does_not_review(tmp_path):
    host = Host([pr(7)])
    ctx = sweep_ctx(tmp_path, host)
    ctx.cfg["limits"]["daily_budget_usd"] = 5.0
    _spend(ctx, 1, 6.0)
    assert pragent.run(ctx, 7) == "budget"
    assert host.reviews == [] and "requested_head" not in pragent.load(pragent.pr_dir(ctx.store, 7))
    assert pragent.budget_reason(ctx).startswith("das Tagesbudget von 5.00 $ ist verbraucht (6.00 $)")
    ctx.cfg["limits"]["daily_budget_usd"] = 0                                  # no daily budget: no limit
    assert pragent.budget_reason(ctx) is None


def test_a_reviewed_pull_request_is_still_merged_without_budget(tmp_path):
    p = pr(7)
    host = Host([p])
    ctx = sweep_ctx(tmp_path, host)
    ctx.cfg["limits"]["daily_budget_usd"] = 1.0
    _spend(ctx, 1, 3.0)
    _record(ctx, 7, reviewed(p))
    assert pragent.sweep(ctx, [])["merged"] == [7] and host.merged     # merging costs nothing


def test_the_sweep_hands_the_board_one_card_per_open_pull_request(tmp_path):
    waiting, approved, changes, yours = pr(1), pr(2, sha="b" * 40), pr(3, sha="c" * 40, login="dependabot[bot]"), pr(4, sha="d" * 40)
    host = Host([waiting, approved, changes, yours, pr(5, sha="e" * 40, login="stranger", author_association="NONE")],
                checks={"ci": "pending"})
    ctx = sweep_ctx(tmp_path, host, max_reviews_per_sweep=1)
    _record(ctx, 2, {**reviewed(approved), "rounds": 2, "spent_usd": 1.2345})
    _record(ctx, 3, reviewed(changes, review={**APPROVED, "verdict": "changes", "blocking": [{"text": "a"}, {"text": "b"}]}))
    _record(ctx, 4, reviewed(yours, review={**APPROVED, "needs_human": [{"text": "A test was removed."}]}))
    cards = {c["number"]: c for c in pragent.sweep(ctx, [])["open"]}
    assert sorted(cards) == [1, 2, 3, 4]                                # the stranger's pull request is not the agent's
    assert cards[1]["state"] == "waiting" and cards[1]["text"] == "das Review ist angefordert" and cards[1]["reviewed_at"] is None
    assert cards[2]["state"] == "approved" and cards[2]["text"] == "freigegeben" and cards[2]["author"] == "owner"
    assert cards[2]["note"].startswith("nicht gemergt: ") and cards[2]["rounds"] == 2 and cards[2]["spent_usd"] == 1.23
    assert cards[2]["head"] == "b" * 7 and cards[2]["url"].endswith("/pull/2") and cards[2]["title"] == "A change"
    assert cards[3]["state"] == "changes" and cards[3]["text"] == "Änderungen nötig: 2 blockierend" and cards[3]["author"] == "bot"
    assert cards[4]["state"] == "yours" and cards[4]["text"] == "freigegeben, 1 Punkt entscheidest du"
    json.dumps(list(cards.values()))                                     # goes into the sweep record as it is


def test_the_sweep_record_carries_the_cards_and_the_board_takes_the_newest(tmp_path):
    host = Host([])
    host.open_issues = lambda label=None: []                             # the record also says how many slots are taken
    ctx = sweep_ctx(tmp_path, host)
    cards = [{"number": 7, "title": "A change", "state": "approved", "text": "freigegeben"}]
    orchestrator.record(ctx, "Zeitplan", [], helpers={"pr_agent": "nichts zu tun", "prs": cards})
    folder = ctx.store.tickets_dir().parent / "orchestrator" / "sweeps"
    entry = json.loads(next(folder.glob("*.json")).read_text())
    assert entry["prs"] == cards and entry["helpers"] == {"pr_agent": "nichts zu tun"}    # helpers stay lines of text
    older = {"ts": "2026-12-06T10:00:00Z", "prs": [{"number": 1}]}
    assert board.open_prs([{"ts": "2026-12-06T12:00:00Z"}, entry, older]) == [{**cards[0], "seen": entry["ts"]}]
    assert board.open_prs([{"ts": "x", "prs": None}]) == [] and board.open_prs([]) == []
    assert board.open_prs([{"ts": "x", "prs": []}, older]) == []         # the newest look found none open


def test_the_board_page_draws_them_without_stations():
    page = (ROOT / "factory" / "board.html").read_text()
    assert "function prCards(prs)" in page and "here.prs" in page and "Pull Requests beim PR-Agenten" in page
    section = page[page.index("function prCards(prs)"):page.index("// ---- the PR agent: a strip")]
    assert "·" not in section and "innerHTML" not in section


def test_the_pr_agent_has_a_strip_under_the_orchestrator_and_drawers_of_its_own():
    page = (ROOT / "factory" / "board.html").read_text()
    for name in ("function prAgentStrip(p)", "function prAgentPanel(p)", "function prPanel(p, n)", "function prDetail(p)"):
        assert name in page
    draw = page[page.index("function draw(columns)"):page.index("// The finished list.")]
    assert draw.index("orchStrip(here)") < draw.index("prAgentStrip(here)")      # under the orchestrator's strip
    assert "prCards(here.prs)" not in draw                                       # the cards are in its drawer now
    agent = page[page.index("// ---- the PR agent: a strip"):page.index("function orchHealth(o)")]
    assert "innerHTML" not in agent and "/api/pr?source=" in agent and "/api/pr-review" in agent
