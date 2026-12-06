"""Comparison runs: one ticket built twice, each time with every station in another agent CLI.

`python3 -m factory local --harness codex` runs the whole ticket in that harness, next to the ordinary local run.
It has a workdir of its own (<workdir>/compare/<harness>: state, worktree, plugin cache) and its own branch, so both
results stay and can be looked at. The board, given both state folders, puts the runs of the same ticket side by
side (pairs below): cost, time, tokens, rework rounds and verdicts per run, and cost and time per station.
"""
from __future__ import annotations

import copy
from pathlib import Path

from . import harness as harnesses

FOLDER = "compare"


def in_harness(cfg: dict, name: str) -> dict:
    """The configuration with every role in this harness. A role whose model belongs to another harness gets the
    model `agent.compare.<harness>` names for it (`default` for a role without a line), and loses a fallback model
    of the other harness."""
    known = harnesses.all_harnesses()
    if name not in known:
        raise SystemExit(f"--harness {name}: not one of the harnesses ({', '.join(known)})")
    h = known[name]
    cfg = copy.deepcopy(cfg)
    table = ((cfg.get("agent") or {}).get("compare") or {}).get(name) or {}
    missing = []
    for role, rc in cfg["roles"].items():
        rc["harness"] = name
        if rc.get("model") not in h.models:
            rc["model"] = table.get(role) or table.get("default")
            if not rc["model"]:
                missing.append(role)
        if rc.get("fallback") and rc["fallback"] not in h.models:
            rc["fallback"] = None
    if missing:
        raise SystemExit(f"--harness {name}: no model for {', '.join(missing)}: set agent.compare.{name}.default "
                         f"(models of {h.label}: {', '.join(h.models)})")
    agent = cfg.setdefault("agent", {})
    if agent.get("harness", harnesses.DEFAULT) != name:
        agent["harness"], agent["command"] = name, h.command
    # Its own branch: the ordinary run of the same ticket keeps the plain name.
    cfg["delivery"]["branch_prefix"] = f"{cfg['delivery']['branch_prefix']}{name}/"
    return cfg


def place(workdir: Path, name: str) -> Path:
    """The workdir of a comparison run."""
    d = Path(workdir) / FOLDER / name
    d.mkdir(parents=True, exist_ok=True)
    return d


def home(state_dir: Path) -> Path:
    """The workdir a local state folder belongs to: a comparison run's folders lie inside the ordinary run's."""
    wd = Path(state_dir).expanduser().parent
    return wd.parent.parent if wd.parent.name == FOLDER else wd


def _run(card: dict) -> dict:
    flow = card["workflow"]
    runs = [r for st in flow["stations"] for r in st["runs"]]
    tokens = flow["totals"]["tokens"] or {}
    labels = harnesses.all_harnesses()
    used = list(dict.fromkeys(r["harness"] for r in runs if r.get("harness")))
    verdict = {st["id"]: st["summary"] for st in flow["stations"] if st["id"] in ("review", "judge") and st["summary"]}
    return {"source": card["source"], "harness": ", ".join(labels[u].label if u in labels else u for u in used),
            "models": list(dict.fromkeys(r["model"] for r in runs if r.get("model"))),
            "column": card["column"], "step": card["step"], "cost": flow["totals"]["cost"],
            "work_seconds": flow["totals"]["work_seconds"], "wall_seconds": flow["totals"]["wall_seconds"],
            "tokens_in": sum(tokens.get(k, 0) for k in ("input", "cache_read", "cache_write")),
            "tokens_out": tokens.get("output", 0), "tool_calls": sum(flow["totals"]["tools"].values()),
            "reworks": flow["quality"]["reworks"], "review": verdict.get("review", ""), "judge": verdict.get("judge", ""),
            "stations": {st["id"]: {"cost": st["cost"], "seconds": st["seconds"], "runs": len(st["runs"])}
                         for st in flow["stations"] if st["runs"]}}


def pairs(cards: list[dict], local: list[str]) -> list[dict]:
    """Tickets that ran more than once on this machine: the same number in several local state folders of one
    project. Each entry has one column per run, and the stations any of the runs went through."""
    homes = {f"local:{i}": str(home(Path(p))) for i, p in enumerate(local)}
    found: dict = {}
    for c in cards:
        if c["source"] in homes:
            found.setdefault((homes[c["source"]], c["number"]), []).append(c)
    out = []
    for (_, number), same in sorted(found.items(), key=lambda kv: kv[0]):
        if len(same) < 2:
            continue
        same.sort(key=lambda c: c["source"])
        stations = [{"id": st["id"], "title": st["title"]} for st in same[0]["workflow"]["stations"]
                    if any(st["id"] in _run(c)["stations"] for c in same)]
        out.append({"number": number, "title": same[0]["title"], "stations": stations, "runs": [_run(c) for c in same]})
    return out
