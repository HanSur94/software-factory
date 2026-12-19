"""Quality: how many tickets get through without being sent back, how many are merged, and what sends them back.

Everything is counted from the tickets' events, so it costs no model call and no call to GitHub:

- first pass: of the tickets that reached a pull request, those that never went back to the implementer;
- merged, closed without a merge, still open: of the same tickets;
- what sent tickets back: the station whose verdict came before each rework round (checks, review, judge, the
  project's CI, the owner's review), and for the review the kind of its blocking findings;
- checks that ended at their time limit, which is no failing test and needs another answer than a rework round.

`factory report` prints it per week; the board shows it per project (factory/overview.py).

Measures (pipeline.measures) are changes meant to lower the rework rounds. Each can be switched on alone, every
agent run notes the ones it worked under, and the numbers are shown for the tickets with and without each one.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone

# The kinds of a review finding (contracts/review.schema.json). A finding without one counts as "other".
CATEGORIES = ("correctness", "tests", "scope", "style", "security")
CATEGORY_WORDS = {"correctness": "Verhalten", "tests": "Tests", "scope": "Umfang", "style": "Stil",
                  "security": "Sicherheit", "other": "ohne Angabe"}
# A verdict that sends a ticket back to the implementer, when a rework round follows it.
SENDS_BACK = {("checks", "verdict", "fail"): "checks", ("review", "verdict", "changes"): "review",
              ("judge", "verdict", "fail"): "judge", ("ci", "verdict", "fail"): "ci",
              ("human", "human", "rework"): "human", ("design_check", "verdict", "changes"): "design",
              ("tester", "verdict", "fail"): "tester", ("tester", "verdict", "blocked"): "tester"}
CAUSE_WORDS = {"checks": "Checks", "review": "Review", "judge": "Richter", "ci": "CI des Projekts",
               "human": "dein Review", "design": "Design-Abgleich", "tester": "Browser-Test"}
WEEKS = 8
# What can be switched on against rework rounds, and the station whose runs carry it (factory/stations.py).
MEASURES = ("self_review", "observable_criteria")
MEASURE_WORDS = {"self_review": "Selbst-Review des Implementierers",
                 "observable_criteria": "Kriterien als beobachtbares Verhalten"}


def measures(cfg: dict) -> list[str]:
    """The measures switched on in this configuration."""
    on = (cfg.get("pipeline") or {}).get("measures") or {}
    return [m for m in MEASURES if on.get(m)]


def categories(findings: list[dict]) -> dict:
    """How many findings of each kind a review has; for the review's verdict event."""
    count = Counter((f.get("category") if f.get("category") in CATEGORIES else "other") for f in findings or [])
    return dict(count)


def week_of(ts: str | None) -> str:
    """The ISO week a timestamp lies in, as 2026-W49; "" when it cannot be read."""
    try:
        when = datetime.strptime(ts or "", "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return ""
    year, week, _ = when.isocalendar()
    return f"{year}-W{week:02d}"


def ticket(events: list[dict]) -> dict:
    """What one ticket's history says about quality."""
    causes: Counter = Counter()
    kinds: Counter = Counter()
    under: set = set()
    pending = None
    delivered, outcome, check_fails, timeouts = False, "open", 0, 0
    for e in events:
        key = (e.get("station"), e.get("kind"), e.get("outcome"))
        if key in SENDS_BACK:
            pending = SENDS_BACK[key]
        elif e.get("kind") == "verdict" and e.get("station") in ("checks", "review", "judge", "ci", "design_check", "tester"):
            pending = None   # a good verdict: a later rework round is not its doing
        elif e.get("station") == "rework" and e.get("kind") == "agent" and pending:
            causes[pending] += 1   # one round, however many runs it took (a repair, a fallback model)
            pending = None
        if key == ("pipeline", "pipeline", "delivered"):
            delivered = True
        elif key in (("human", "human", "merged"), ("pipeline", "pipeline", "merged")):
            outcome = "merged"
        elif key == ("human", "human", "closed") and outcome != "merged":
            outcome = "closed"
        if e.get("station") == "checks" and e.get("kind") == "check" and e.get("outcome") == "fail":
            check_fails += 1
            timeouts += bool(e.get("timed_out"))
        if key == ("review", "verdict", "changes"):
            kinds.update(e.get("categories") or {})
        if e.get("kind") == "agent":
            under.update(m for m in e.get("measures") or [] if m in MEASURES)
    reworks = sum(causes.values())
    return {"week": week_of(events[0].get("ts")) if events else "", "delivered": delivered,
            "outcome": outcome if delivered or outcome == "merged" else "open", "reworks": reworks,
            "first_pass": delivered and not reworks, "causes": dict(causes), "categories": dict(kinds),
            "check_fails": check_fails, "check_timeouts": timeouts, "measures": sorted(under)}


def _rate(part: int, whole: int) -> float | None:
    return round(part / whole, 3) if whole else None


def _sum(tickets: list[dict]) -> dict:
    reached = [t for t in tickets if t["delivered"]]
    causes, kinds = Counter(), Counter()
    for t in tickets:
        causes.update(t["causes"])
        kinds.update(t["categories"])
    merged = sum(t["outcome"] == "merged" for t in reached)
    closed = sum(t["outcome"] == "closed" for t in reached)
    first = sum(t["first_pass"] for t in reached)
    return {"tickets": len(tickets), "delivered": len(reached), "first_pass": first,
            "first_pass_rate": _rate(first, len(reached)), "merged": merged, "closed": closed,
            "open": len(reached) - merged - closed, "merge_rate": _rate(merged, len(reached)),
            "reworks": sum(causes.values()), "causes": dict(causes), "categories": dict(kinds),
            "check_fails": sum(t["check_fails"] for t in tickets),
            "check_timeouts": sum(t["check_timeouts"] for t in tickets)}


def summarize(tickets: list[dict], weeks: int = WEEKS) -> dict:
    """All tickets together, and the same numbers for each of the last weeks (by the week a ticket started)."""
    out = _sum(tickets)
    names = sorted({t["week"] for t in tickets if t["week"]})[-weeks:]
    out["weeks"] = [{"week": w, **{k: v for k, v in _sum([t for t in tickets if t["week"] == w]).items()
                                   if k not in ("causes", "categories")}} for w in names]
    out["measures"] = compare(tickets)
    return out


def compare(tickets: list[dict]) -> list[dict]:
    """For each measure some ticket ran under: the tickets with it next to those without. The tickets without are
    mostly the older ones, so this is a before and after, not an experiment."""
    short = ("delivered", "first_pass", "first_pass_rate", "merged", "merge_rate", "reworks")
    out = []
    for m in MEASURES:
        with_, without = ([t for t in tickets if (m in (t.get("measures") or [])) == yes] for yes in (True, False))
        if with_:
            out.append({"measure": m, "with": {k: _sum(with_)[k] for k in short},
                        "without": {k: _sum(without)[k] for k in short}})
    return out


def collect(tickets: dict) -> dict:
    """From report.collect()'s {ticket: events}."""
    return summarize([ticket(evs) for evs in tickets.values()])


def _pct(rate: float | None) -> str:
    return "-" if rate is None else f"{rate:.0%}"


def render(q: dict) -> str:
    """The quality section of `factory report`."""
    lines = ["Qualität",
             f"  Tickets mit Pull Request: {q['delivered']} von {q['tickets']}",
             f"  Ohne Nacharbeit bis zum Pull Request: {q['first_pass']} ({_pct(q['first_pass_rate'])})",
             f"  Gemergt: {q['merged']} ({_pct(q['merge_rate'])}), geschlossen ohne Merge: {q['closed']}, offen: {q['open']}"]
    if q["reworks"]:
        lines += ["", "  Was Tickets zurückgeschickt hat (Nacharbeits-Runden)"]
        for cause, n in sorted(q["causes"].items(), key=lambda x: -x[1]):
            lines.append(f"    {CAUSE_WORDS.get(cause, cause):<16} {n:>4}")
    if q["categories"]:
        lines += ["", "  Blockierende Befunde des Reviews nach Art"]
        for kind, n in sorted(q["categories"].items(), key=lambda x: -x[1]):
            lines.append(f"    {CATEGORY_WORDS.get(kind, kind):<16} {n:>4}")
    if q["check_fails"]:
        lines += ["", f"  Fehlgeschlagene Checks: {q['check_fails']}, davon am Zeitlimit beendet: {q['check_timeouts']}"]
        if q["check_timeouts"] * 2 >= q["check_fails"]:
            lines.append("    Die meisten endeten am Zeitlimit, nicht an einem Test: Zeitlimit des Checks im Profil "
                         "anheben oder die Suite schneller machen.")
    if q.get("measures"):
        lines += ["", "  Maßnahmen: Tickets mit und ohne (ohne sind meist die älteren)",
                  "    Maßnahme                                      mit PR  ohne Nacharbeit  Runden"]
        for m in q["measures"]:
            for label, part in ((MEASURE_WORDS.get(m["measure"], m["measure"]), m["with"]), ("  ohne", m["without"])):
                lines.append(f"    {label:<44} {part['delivered']:>6}  {part['first_pass']:>6} "
                             f"{_pct(part['first_pass_rate']):>6}  {part['reworks']:>6}")
    if q["weeks"]:
        lines += ["", "  Woche      mit PR  ohne Nacharbeit  gemergt  Runden"]
        for w in q["weeks"]:
            lines.append(f"  {w['week']:<9} {w['delivered']:>6}  {w['first_pass']:>6} {_pct(w['first_pass_rate']):>6}  "
                         f"{w['merged']:>3} {_pct(w['merge_rate']):>4}  {w['reworks']:>6}")
    return "\n".join(lines)
