"""The PR agent: reviews every open pull request of a project and merges it once the rules and the CI allow.

Two halves, like the orchestrator:

- review(): one fresh read-only agent on the pull request's head commit (stations/pr-reviewer.md), with the
  project's rules from the base branch. Its verdict is posted as a GitHub review and kept on the state branch
  under prs/N/. Started by the project's factory.yml (review-pr.yml) or by the sweep.
- sweep(): runs inside the orchestrator. Starts a review for every open pull request whose head was not reviewed
  yet, and merges every reviewed one that passes gate(). The gate is fixed rules, no model: the merge decision
  never rests on what an agent says about itself.
- A pull request need not wait for the sweep to be merged: the review run tries the merge as soon as it has stored
  its verdict (and waits out pr_agent.merge.min_age_minutes for it), and the project's CI turning green on the
  branch tries it again (ci_green, from ci-result). The review run's own check (merge.own_checks) does not count
  as pending once its review is stored for the head.
- fix(): with pr_agent.fix on, a pull request held only by what an agent can repair (blocking findings of the
  review, red checks, a conflict with the base, open discussions) gets a fix round: a factory ticket goes back to
  its implementer, any other pull request gets the pr_fixer station on its branch. The push is a new head, so the
  review and the gate look again, until the pull request is merged or pr_agent.max_fix_rounds is used up.

The rules are read from the base branch, never from the pull request, so a pull request cannot loosen the rules
it is judged by. `.factory/` is a protected path besides, so no factory agent can change them either.
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path

from . import contracts, gitops, prreview, stations
from .agent import redact
from .context import Ctx, new_status

BOTS = re.compile(r"\[bot\]$|^(dependabot|renovate|github-actions)", re.I)
REVIEW_TIMEOUT_MIN = 45   # a requested review that has not reported by then is requested again
MIN_AGE_WAIT_S = 15 * 60  # a review run waits out min_age_minutes before its merge for at most this long
LOG_KEEP = 50             # entries of the agent's log kept per pull request (pr.json "log")
# What holds a pull request, by kind (blockers()). FIXABLE: a fix round can lift it. WAITING: time lifts it.
# Everything else is a person's to lift, and no fix round starts while one of those holds the pull request.
FIXABLE = ("review_blocking", "checks_red", "conflict", "threads_open")
WAITING = ("unreviewed", "checks_pending", "min_age")


def _now() -> float:
    return time.time()


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ts(text: str | None) -> float:
    if not text:
        return 0.0
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


def settings(cfg: dict) -> dict:
    """The pr_agent block with every default filled in. YAML reads a bare `off` as false."""
    conf = dict(cfg.get("pr_agent") or {})
    mode = conf.get("mode") or "off"
    conf["mode"] = "off" if mode is False else str(mode)
    conf.setdefault("dry_run", False)
    conf.setdefault("authors", ["owner", "collaborators", "bots", "factory"])
    conf.setdefault("budget_usd", 3.0)
    conf.setdefault("max_reviews_per_sweep", 2)
    if conf.get("max_fixes_per_sweep") is None:   # not set: as many as reviews, each counted on its own
        conf["max_fixes_per_sweep"] = conf["max_reviews_per_sweep"]
    conf.setdefault("rules", ".factory/review.md")
    conf.setdefault("rules_dir", ".factory/review")
    conf.setdefault("hold_label", "do-not-merge")
    fix = conf.get("fix") or "off"
    conf["fix"] = "off" if fix is False else str(fix)
    conf.setdefault("max_fix_rounds", 3)
    conf.setdefault("fix_budget_usd", 3.0)
    conf["needs_human"] = str(conf.get("needs_human") or "hold")
    merge = {"method": "squash", "max_changed_lines": 800, "min_age_minutes": 5, "required_checks": [],
             "never_paths": [".github/", ".factory/"], "require_threads_resolved": True, "own_checks": ["pr / review"]}
    merge.update(conf.get("merge") or {})
    conf["merge"] = merge
    return conf


# ---- whose pull requests ----------------------------------------------------------------

def author_kind(pr: dict, owner: str, prefix: str) -> str:
    """factory, owner, bot, collaborator or other: who opened the pull request, in the words of `authors`."""
    login = (pr.get("user") or {}).get("login") or ""
    if (pr.get("head") or {}).get("ref", "").startswith(prefix):
        return "factory"
    if login.lower() == owner.lower():
        return "owner"
    if (pr.get("user") or {}).get("type") == "Bot" or BOTS.search(login):
        return "bot"
    if pr.get("author_association") in ("OWNER", "MEMBER", "COLLABORATOR"):
        return "collaborator"
    return "other"


def wanted(pr: dict, conf: dict, repo: str, owner: str, prefix: str) -> str | None:
    """Why the agent leaves this pull request alone; None when it takes it."""
    head = pr.get("head") or {}
    if ((head.get("repo") or {}).get("full_name") or "") != repo:
        return "aus einem Fork: dessen Code checkt die Factory nicht aus"
    if pr.get("draft"):
        return "Entwurf"
    kind, login = author_kind(pr, owner, prefix), (pr.get("user") or {}).get("login") or ""
    names = {a.lower() for a in conf["authors"]}
    plural = {"owner": "owner", "bot": "bots", "collaborator": "collaborators", "factory": "factory"}.get(kind)
    if (plural and plural in names) or login.lower() in names:
        return None
    if kind == "owner" and "collaborators" in names:
        return None
    return f"Autor {login or '?'} ({kind}) steht nicht in pr_agent.authors"


def factory_ticket(pr: dict, prefix: str) -> int | None:
    match = re.match(re.escape(prefix) + r"(\d+)-", (pr.get("head") or {}).get("ref", ""))
    return int(match.group(1)) if match else None


def left_for_human(cfg: dict, tickets_dir: Path, ticket: int) -> bool:
    """A factory pull request is the PR agent's only once deliver is done with it: delivered, and either the project
    does not merge on its own or deliver held the merge for a person. A ticket in rework is the factory's."""
    from . import deliver, events
    d = Path(tickets_dir) / str(ticket)
    try:
        status = json.loads((d / "status.json").read_text())
    except (OSError, ValueError):
        return False
    if status.get("phase") != "delivered":
        return False
    if not cfg["delivery"].get("auto_merge"):
        return True
    hold = deliver.last_hold(events.read(d))
    return bool(hold) and hold[0] == "merge_held"


# ---- the rules ------------------------------------------------------------------------

def _front_matter(text: str) -> tuple[dict, str]:
    import yaml
    if text.startswith("---\n"):
        end = text.find("\n---", 4)
        if end > 0:
            try:
                meta = yaml.safe_load(text[4:end]) or {}
            except yaml.YAMLError:
                meta = {}
            return (meta if isinstance(meta, dict) else {}), text[end + 4:].lstrip("\n")
    return {}, text


def _matches(path: str, patterns) -> bool:
    """A changed file against `paths:` of a rules file: a glob (`*` also crosses folders) or a folder ending in /."""
    if isinstance(patterns, str):
        patterns = [patterns]
    for pattern in map(str, patterns or []):
        if pattern.endswith("/") and path.startswith(pattern):
            return True
        if fnmatch.fnmatch(path, pattern) or fnmatch.fnmatch(path, pattern.replace("**/", "")):
            return True
    return False


def rules_text(read, files: list[str], conf: dict) -> str:
    """The project's rules for this change. read(path) gives a file of the base branch or None.

    The general rules file, every per-area file whose `paths:` match a changed file, and the CLAUDE.md and
    AGENTS.md of the root and of every folder a changed file is in."""
    parts = []
    main = read(conf["rules"])
    if main:
        parts.append(f"## {conf['rules']}\n\n{main.strip()}")
    listing = read(conf["rules_dir"].rstrip("/") + "/") or ""
    for name in sorted(n for n in listing.splitlines() if n.endswith(".md")):
        path = f"{conf['rules_dir'].rstrip('/')}/{name}"
        meta, body = _front_matter(read(path) or "")
        hits = [f for f in files if _matches(f, meta.get("paths"))] if meta.get("paths") else files
        if hits and body.strip():
            parts.append(f"## {path} (for {', '.join(hits[:5])}{', …' if len(hits) > 5 else ''})\n\n{body.strip()}")
    folders = {""} | {str(Path(f).parent) + "/" for f in files if str(Path(f).parent) != "."}
    for folder in sorted(folders):
        for name in ("CLAUDE.md", "AGENTS.md"):
            text = read(folder + name)
            if text:
                parts.append(f"## {folder}{name}\n\n{text.strip()[:20000]}")
    if not parts:
        return "The project has no review rules of its own. Use the defaults of your instructions.\n"
    return "\n\n".join(parts) + "\n"


def _reader(repo: Path, ref: str):
    def read(path: str) -> str | None:
        if path.endswith("/"):   # a folder: its file names
            out = gitops.git(repo, "ls-tree", "--name-only", f"{ref}:{path.rstrip('/')}", check=False)
            return out or None
        try:
            return gitops.git(repo, "show", f"{ref}:{path}")
        except gitops.GitError:
            return None
    return read


# ---- the gate ---------------------------------------------------------------------------

def _blocker(kind: str, text: str, **more) -> dict:
    return {"kind": kind, "text": text, **more}


def static_found(conf: dict, pr: dict, files: list[str], review: dict | None, assumed: bool = False) -> list[dict]:
    """What keeps the pull request from an automatic merge whatever the CI says: known as soon as it is reviewed.
    assumed: the points the review left for a person were decided for this head (pr_agent.needs_human: assume)."""
    rules, found = conf["merge"], []
    if conf["mode"] != "merge":
        found.append(_blocker("mode", "der PR-Agent prüft hier nur (pr_agent.mode: review)"))
    if review is not None and review.get("verdict") != "approve":
        found.append(_blocker("review_blocking", "das Review hat blockierende Befunde"))
    if review is not None and review.get("needs_human") and not assumed:
        found.append(_blocker("needs_human", f"{len(review['needs_human'])} Punkt(e) muss ein Mensch entscheiden"))
    limit = rules.get("max_changed_lines")
    lines = int(pr.get("additions") or 0) + int(pr.get("deletions") or 0)
    if limit and lines > limit:
        found.append(_blocker("too_large", f"die Änderung umfasst {lines} Zeilen, automatisch gemergt wird bis {limit}"))
    touched = sorted({p for f in files for p in rules.get("never_paths") or [] if f.startswith(p)})
    if touched:
        found.append(_blocker("never_paths", "die Änderung berührt " + ", ".join(touched) + ", das merged nur ein Mensch"))
    return found


def static_blockers(conf: dict, pr: dict, files: list[str], review: dict | None) -> list[str]:
    return [b["text"] for b in static_found(conf, pr, files, review)]


def blockers(conf: dict, pr: dict, record: dict, files: list[str], checks: dict[str, str], open_threads: int,
             now: float) -> list[dict]:
    """Why this pull request must not be merged now, one entry per reason: its kind and the text for the owner.
    Empty means: merge it. The kind says who can lift it (FIXABLE, WAITING, or a person).

    pr is GitHub's pull request, record what the agent keeps about it (prs/N/pr.json), checks the state of each
    check on the head commit by name (green, pending, red), open_threads the unresolved review threads."""
    rules = conf["merge"]
    head = (pr.get("head") or {}).get("sha")
    review = record.get("review")
    found = []
    if pr.get("state", "open") != "open":
        return [_blocker("closed", "der Pull Request ist nicht mehr offen")]
    if pr.get("draft"):
        found.append(_blocker("draft", "Entwurf"))
    if conf["hold_label"] in {lb.get("name") for lb in pr.get("labels") or []}:
        found.append(_blocker("hold_label", f"Label {conf['hold_label']}"))
    if not review or record.get("reviewed_head") != head:
        found.append(_blocker("unreviewed", "der neueste Stand ist noch nicht geprüft"))
    else:
        found += static_found(conf, pr, files, review,
                              assumed=assumes(conf) and bool(head) and record.get("assumed_head") == head)
    # The review run's own check (the job of review-pr.yml) runs while the review is stored and the merge is tried:
    # once the review of this head is stored, its verdict is what counts, not whether that job has ended yet.
    own = set(rules.get("own_checks") or []) if review and record.get("reviewed_head") == head else set()
    counted = {c: s for c, s in checks.items() if c not in own}
    required = list(rules.get("required_checks") or [])
    if required:
        missing = [c for c in required if c not in checks]
        red = [c for c in required if counted.get(c) == "red"]
        pending = [c for c in required if counted.get(c) == "pending"]
    else:
        missing = [] if checks else ["(keiner)"]
        red = sorted(c for c, s in counted.items() if s == "red")
        pending = sorted(c for c, s in counted.items() if s == "pending")
    if red:
        found.append(_blocker("checks_red", "rote Checks: " + ", ".join(red), checks=red))
    if pending or missing:
        found.append(_blocker("checks_pending", "Checks laufen noch oder fehlen: " + ", ".join(pending + missing)))
    if rules.get("require_threads_resolved", True) and open_threads:
        found.append(_blocker("threads_open", f"{open_threads} offene Review-Diskussion(en)"))
    wait = float(rules.get("min_age_minutes") or 0)
    if review and record.get("reviewed_head") == head and now - _ts(record.get("reviewed_at")) < wait * 60:
        found.append(_blocker("min_age", f"wartet nach dem Review noch bis {wait:g} Minuten um sind"))
    if pr.get("mergeable_state") == "dirty":
        found.append(_blocker("conflict", "Merge-Konflikt mit der Basis"))
    return found


def gate(conf: dict, pr: dict, record: dict, files: list[str], checks: dict[str, str], open_threads: int,
         now: float) -> list[str]:
    """Why this pull request must not be merged now, as text. Empty means: merge it."""
    return [b["text"] for b in blockers(conf, pr, record, files, checks, open_threads, now)]


def assumes(conf: dict) -> bool:
    """The points a review leaves for a person are decided by a fix round instead (pr_agent.needs_human: assume).
    Only where fix rounds run at all: without one nobody would decide them, and the pull request would be merged
    with the points unread."""
    return conf.get("needs_human") == "assume" and conf["mode"] == "merge" and conf.get("fix") in ("factory", "all")


def fixable_kinds(conf: dict) -> tuple:
    """The kinds of blocker a fix round takes up in this project. With pr_agent.needs_human: assume the points a
    review leaves for a person are among them: the fixer decides them and writes down what it assumed."""
    return FIXABLE + (("needs_human",) if assumes(conf) else ())


def fix_plan(conf: dict, pr: dict, record: dict, found: list[dict], owner: str, prefix: str) -> tuple[str, list[dict]]:
    """What a fix round would do with a held pull request: ("fix", the blockers it takes up), ("gave_up", ...) when
    pr_agent.max_fix_rounds is used up, or ("no", []).

    A round starts only when every blocker is one an agent can lift or one that time lifts: with a blocker that is
    a person's, the round would cost money and the pull request would still not be merged. Once per head: the head a
    round was started for is not sent again, so a round that changed nothing does not repeat."""
    if conf["mode"] != "merge" or conf["fix"] not in ("factory", "all"):
        return "no", []
    kind = author_kind(pr, owner, prefix)
    if kind not in (("factory",) if conf["fix"] == "factory" else ("factory", "owner", "collaborator")):
        return "no", []
    can = fixable_kinds(conf)
    kinds = {b["kind"] for b in found}
    if "unreviewed" in kinds or any(k not in can and k not in WAITING for k in kinds):
        return "no", []
    take = [b for b in found if b["kind"] in can]
    head = (pr.get("head") or {}).get("sha")
    if not take or not head or record.get("fix_head") == head:
        return "no", []
    limit = int(conf.get("max_fix_rounds") or 0)
    if limit and int(record.get("fix_rounds") or 0) >= limit:
        return "gave_up", take
    return "fix", take


# ---- the state of one pull request ------------------------------------------------------

def pr_dir(store, number: int) -> Path:
    if hasattr(store, "open_pr"):
        return store.open_pr(number)
    d = Path(store.tickets_dir()).parent / "prs" / str(number)
    d.mkdir(parents=True, exist_ok=True)
    return d


def load(d: Path) -> dict:
    try:
        return json.loads((Path(d) / "pr.json").read_text())
    except (OSError, ValueError):
        return {}


def store_record(d: Path, record: dict) -> None:
    (Path(d) / "pr.json").write_text(json.dumps(record, ensure_ascii=False, indent=1) + "\n")


def run_url() -> str | None:
    """The GitHub run this process is part of, as the orchestrator's sweep records it."""
    server, repo, run = (os.environ.get(k, "") for k in ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID"))
    return f"{server}/{repo}/actions/runs/{run}" if server and repo and run else None


def note(record: dict, action: str, head: str | None, why: str, **more) -> dict:
    """Add one entry to the agent's own log of this pull request (record["log"], newest last), which the board
    shows. action is requested, reviewed, merged, would_merge, held or budget, and for the fix rounds
    fix_requested, fixed, fix_failed, fix_gave_up or would_fix. Returns the record."""
    entry = {"ts": _iso(_now()), "action": action, "head": (head or "")[:7], "why": str(why)[:300], "run_url": run_url()}
    entry.update({k: v for k, v in more.items() if v is not None})
    record["log"] = [*(record.get("log") or []), entry][-LOG_KEEP:]
    return record


def records(store) -> dict[int, dict]:
    root = Path(store.tickets_dir()).parent / "prs"
    out = {}
    for d in root.glob("*") if root.exists() else []:
        if d.is_dir() and d.name.isdigit():
            out[int(d.name)] = load(d)
    return out


# ---- review -------------------------------------------------------------------------------

def _earlier(record: dict) -> str:
    return "\n".join(filter(None, [_earlier_blocking(record), _earlier_assumed(record)]))


def _earlier_assumed(record: dict) -> str:
    """What a fix round decided in the owner's place (pr_agent.needs_human: assume), for the next review."""
    points = record.get("assumed") or []
    if not points:
        return ""
    return ("## Decisions already taken\n\nAn earlier review left these points for the owner. The owner has the factory "
            "decide such points itself, and it did; what it assumed is written on the pull request:\n\n" +
            "\n".join(_point(f) for f in points) +
            "\n\nDo not put these points under `needs_human` again. Judge only whether what was changed for them is "
            "correct; a defect in it is `blocking` like any other.\n")


def _earlier_blocking(record: dict) -> str:
    review = record.get("review") or {}
    points = review.get("blocking") or []
    if review.get("verdict") != "changes" or not points:
        return ""
    lines = "\n".join(f"- {f.get('file') or ''}{':' + str(f['line']) if f.get('line') else ''} {f['text']}".replace("-  ", "- ")
                      for f in points)
    return ("## The previous review\n\nThe last review of this pull request found these blocking points:\n\n" + lines +
            "\n\nCheck each of them first in the current change: resolved or still open. A point still open stays "
            "blocking. Then review the rest as usual.\n")


def _pr_file(path: Path, pr: dict, kind: str) -> None:
    body = pr.get("body") or "(no description)"
    path.write_text(f"# #{pr['number']}: {pr.get('title') or ''}\n\nAuthor: {(pr.get('user') or {}).get('login')} ({kind})\n"
                    f"Base branch: {(pr.get('base') or {}).get('ref')}\n\n## Description\n\n{body}\n")


def checkout(ctx: Ctx, number: int, head: str, base_branch: str) -> tuple[Path, str]:
    """A worktree at the pull request's head commit, and the merge base with its base branch."""
    repo = ctx.repo
    if ctx.host is not None and getattr(ctx.host, "remote", False):
        gitops.git_net(repo, "fetch", "--quiet", "origin", f"+refs/pull/{number}/head:refs/remotes/origin/pr/{number}",
                       f"+refs/heads/{base_branch}:refs/remotes/origin/{base_branch}")
        base_ref = f"origin/{base_branch}"
    else:
        base_ref = base_branch
    wt = ctx.workdir / f"pr-{number}"
    if wt.exists():
        gitops.git(repo, "worktree", "remove", "--force", str(wt), check=False)
    gitops.git(repo, "worktree", "prune")
    gitops.git(repo, "worktree", "add", "--quiet", "--detach", str(wt), head)
    return wt, gitops.git(wt, "merge-base", base_ref, "HEAD")


def review(ctx: Ctx, pr: dict, files: list[str]) -> dict:
    """Review the pull request's head commit, post the review, keep the result. Returns the record."""
    conf, host = settings(ctx.cfg), ctx.host
    number, head = pr["number"], pr["head"]["sha"]
    record = load(ctx.run_dir)
    prefix = ctx.cfg["delivery"]["branch_prefix"]
    kind = author_kind(pr, getattr(host, "owner", ""), prefix)
    earlier = ctx.run_dir / "review.md"
    if earlier.exists() and record.get("rounds"):   # each round's review stays readable: reviews/r1.md, r2.md, ...
        (ctx.run_dir / "reviews").mkdir(exist_ok=True)
        shutil.copyfile(earlier, ctx.run_dir / "reviews" / f"r{int(record['rounds'])}.md")
    wt, base = checkout(ctx, number, head, pr["base"]["ref"])
    try:
        pr_md, rules_md, out = ctx.run_dir / "pr.md", ctx.run_dir / "rules.md", ctx.run_dir / "review.md"
        _pr_file(pr_md, pr, kind)
        rules_md.write_text(rules_text(_reader(ctx.repo, ctx.base_ref), files, conf))
        values = {"pr_number": number, "pr_file": pr_md, "base": base, "head": head, "rules_path": rules_md,
                  "earlier_review": _earlier(record), "out": out}
        _, loaded = stations.run_station(ctx, "pr_reviewer", ctx.cfg["roles"]["pr_reviewer"]["prompt"], values, wt, out,
                                         lambda p: contracts.read_frontmatter(p, "review"), readonly=True)
    finally:
        gitops.git(ctx.repo, "worktree", "remove", "--force", str(wt), check=False)
    found, summary = loaded
    static = static_blockers(conf, pr, files, found)
    record.update({"number": number, "url": pr.get("html_url"), "title": pr.get("title"), "author": kind,
                   "reviewed_head": head, "reviewed_at": _iso(_now()), "review": found,
                   "rounds": int(record.get("rounds") or 0) + 1, "requested_head": None,
                   "spent_usd": round(ctx.status.get("spent_usd", 0.0), 4)})
    record["event"] = post(ctx, pr, found, summary, static, record["rounds"])
    if found["verdict"] == "approve":
        resolved = host.resolve_own_threads(number) if hasattr(host, "resolve_own_threads") else 0
        if resolved:
            record["resolved_threads"] = resolved
    ctx.emit("pr_reviewer", "verdict", outcome=found["verdict"], detail=f"{len(found['blocking'])} blockierend, "
             f"{len(found.get('needs_human') or [])} für dich, {record['event']}")
    round_usd = ctx.status.get("spent_usd", 0.0) - ctx.status.get("budget_base", 0.0)
    note(record, "reviewed", head, f"Runde {record['rounds']}: {found['verdict']}, {len(found['blocking'])} blockierend, "
         f"{len(found.get('needs_human') or [])} für dich ({record['event']})", verdict=found["verdict"],
         blocking=len(found["blocking"]), needs_human=len(found.get("needs_human") or []),
         minor=len(found.get("minor") or []), round=record["rounds"], spent_usd=round(max(round_usd, 0.0), 4))
    store_record(ctx.run_dir, record)
    ctx.save(f"PR #{number} reviewed: {found['verdict']}")
    return record


def post(ctx: Ctx, pr: dict, found: dict, summary: str, static: list[str], round_no: int) -> str:
    """The review on GitHub. Approves when nothing blocks and no point is the owner's; GitHub may refuse that (the
    token's own pull request, or approvals not allowed for Actions), then it is a comment that says the verdict."""
    patches = ctx.host.pr_diff(pr["html_url"])
    decides = assumes(settings(ctx.cfg)) and bool(found.get("needs_human"))
    body = prreview.payload(found, summary, patches or {}, pr["head"]["sha"], round_no,
                            title="Review des PR-Agenten", approve=not found.get("needs_human") or decides)
    if decides:
        body["body"] += ("\n\n**Die Punkte unter „Entscheidest du“** entscheidet in diesem Projekt die Factory selbst "
                         "(`pr_agent.needs_human: assume`) und schreibt ihre Annahmen in den Pull Request.")
        static = [text for text in static if "muss ein Mensch entscheiden" not in text]
    if static:
        body["body"] += "\n\n**Kein automatischer Merge:** " + "; ".join(static) + "."
    elif settings(ctx.cfg)["mode"] == "merge":
        body["body"] += "\n\n**Automatischer Merge**, sobald alle Checks grün sind."
    return ctx.host.post_review(pr["html_url"], body)


# ---- budget and the board ----------------------------------------------------------------

def budget_reason(ctx: Ctx) -> str | None:
    """Why no review may start now; None when one may. A review costs money like a ticket's stations do, and both
    draw on limits.daily_budget_usd."""
    from . import orchestrator
    daily = float(ctx.cfg["limits"].get("daily_budget_usd") or 0)
    if not daily:
        return None
    spent = orchestrator.spent_today(ctx.store.tickets_dir())
    if spent >= daily:
        return f"das Tagesbudget von {daily:.2f} $ ist verbraucht ({spent:.2f} $), weiter geht es morgen (UTC)"
    return None


def card(pr: dict, record: dict, kind: str, note: str | None = None) -> dict:
    """One open pull request as the board shows it: a card with the review only, no stations after it."""
    head = (pr.get("head") or {}).get("sha") or ""
    review = record.get("review") or {}
    current = bool(head) and record.get("reviewed_head") == head
    blocking, yours = len(review.get("blocking") or []), len(review.get("needs_human") or [])
    if head and record.get("assumed_head") == head:   # decided in the owner's place (pr_agent.needs_human: assume)
        yours = 0
    if not current:
        state, text = "waiting", note or "wartet auf das Review"
    elif review.get("verdict") == "changes":
        state, text = "changes", f"Änderungen nötig: {blocking} blockierend"
    elif yours:
        state, text = "yours", f"freigegeben, {yours} {'Punkt entscheidest' if yours == 1 else 'Punkte entscheidest'} du"
    else:
        state, text = "approved", "freigegeben"
    return {"number": pr.get("number"), "title": pr.get("title") or "", "url": pr.get("html_url") or record.get("url"),
            "author": kind, "login": (pr.get("user") or {}).get("login") or "", "head": head[:7], "state": state,
            "text": text, "note": note if current else None, "rounds": int(record.get("rounds") or 0),
            "reviewed_at": record.get("reviewed_at") if current else None,
            "spent_usd": round(float(record.get("spent_usd") or 0.0), 2)}


# ---- contexts ------------------------------------------------------------------------------

def make_ctx(base_ctx: Ctx, number: int) -> Ctx:
    """The context of one pull request: its folder prs/N on the state branch, its own budget."""
    import copy
    from .hosts import GitHubHost
    cfg = copy.deepcopy(base_ctx.cfg)
    cfg["limits"]["budget_usd_per_ticket"] = settings(cfg)["budget_usd"]
    run_dir = pr_dir(base_ctx.store, number)
    status = new_status(number)
    if (run_dir / "status.json").exists():
        status = contracts.read_json(run_dir / "status.json", "status")
    status["budget_base"] = status.get("spent_usd", 0.0)
    host = base_ctx.host if not getattr(base_ctx.host, "remote", False) else GitHubHost(base_ctx.repo, number)
    return Ctx(cfg=cfg, profile=base_ctx.profile, repo=base_ctx.repo, workdir=base_ctx.workdir, ticket=number,
               run_dir=run_dir, status=status, host=host, store=base_ctx.store, base_ref=base_ctx.base_ref,
               base_branch=base_ctx.base_branch)


def run(ctx: Ctx, number: int, wait: bool = False) -> str:
    """Review one pull request now (pr-review), and merge it if it already passes. Returns what happened.
    wait: this is a run of its own (review-pr.yml), so it may wait out min_age_minutes before the merge
    (_merge_after_min_age) instead of leaving the merge to the next sweep."""
    conf = settings(ctx.cfg)
    if conf["mode"] == "off":
        return "off"
    pr = ctx.host.pull(number)
    if not pr or pr.get("state") != "open":
        return "closed"
    prefix = ctx.cfg["delivery"]["branch_prefix"]
    why = wanted(pr, conf, ctx.host.repo, ctx.host.owner, prefix)
    if why:
        print(f"[factory] PR #{number} left alone: {why}", flush=True)
        return "ignored"
    ticket = factory_ticket(pr, prefix)
    if ticket is not None and not left_for_human(ctx.cfg, Path(ctx.store.tickets_dir()), ticket):
        return "factory"
    pctx = make_ctx(ctx, number)
    if load(pctx.run_dir).get("reviewed_head") == pr["head"]["sha"]:
        outcome = "already reviewed"
    elif budget_reason(ctx):   # nothing is marked as requested: the sweep asks again once there is budget
        print(f"[factory] PR #{number} not reviewed now: {budget_reason(ctx)}", flush=True)
        if note_budget(pctx.run_dir, pr["head"]["sha"], budget_reason(ctx)):
            pctx.save(f"PR #{number} waits for the budget")
        return "budget"
    else:
        # Said before the review starts, so a sweep meanwhile does not start a second one for the same head.
        store_record(pctx.run_dir, {**load(pctx.run_dir), "number": number, "requested_head": pr["head"]["sha"],
                                    "requested_at": _iso(_now())})
        review(pctx, pr, ctx.host.pr_files(number))
        outcome = "reviewed"
    if conf["mode"] == "merge":
        merged = try_merge(ctx, pctx, number)
        if wait:
            merged = _merge_after_min_age(ctx, pctx, number, merged)
        did = fix(ctx, pctx, number) if merged.startswith("held") else "no"
        if did == "assumed":   # the review's points were decided without a change: the same head, the gate again
            merged = try_merge(ctx, pctx, number)
        if did == "fixed":
            # The push is a new head. Its review need not wait for the next sweep: a push with the job's token
            # starts no workflow of the project, so nothing else would ask for it before then.
            outcome, pr = "fixed", ctx.host.pull(number)
            if pr and pr.get("state") == "open" and not budget_reason(ctx):
                _budget(pctx, conf["budget_usd"])
                store_record(pctx.run_dir, {**load(pctx.run_dir), "requested_head": pr["head"]["sha"], "requested_at": _iso(_now())})
                review(pctx, pr, ctx.host.pr_files(number))
                merged = try_merge(ctx, pctx, number)
                if wait:
                    merged = _merge_after_min_age(ctx, pctx, number, merged)
        return "merged" if merged == "merged" else outcome
    return outcome


def _merge_after_min_age(ctx: Ctx, pctx: Ctx, number: int, merged: str) -> str:
    """The gate holds the pull request only because its review is younger than min_age_minutes: wait the rest of it
    here (at most MIN_AGE_WAIT_S) and try the merge again, instead of leaving it to the next sweep, up to an hour
    later. Anything else that holds it is left as it is."""
    if not merged.startswith("held"):
        return merged
    _, record, _, _, found = look(ctx, pctx, number)
    if {b["kind"] for b in found} != {"min_age"}:
        return merged
    left = float(settings(ctx.cfg)["merge"].get("min_age_minutes") or 0) * 60 - (_now() - _ts(record.get("reviewed_at")))
    if left <= 0 or left > MIN_AGE_WAIT_S:
        return merged
    print(f"[factory] PR #{number}: waiting {left:.0f} s after the review, then merging", flush=True)
    time.sleep(left + 1)
    return try_merge(ctx, pctx, number)


def ci_green(ctx: Ctx, branch: str, sha: str | None = None) -> str:
    """The project's CI finished green on a branch (ci-result): if an open pull request of that branch is one the
    agent looks after and its head is reviewed, try the merge now instead of at the next sweep. Starts no review and
    no fix round; those stay with the review run and the sweep. Returns what happened."""
    conf, host = settings(ctx.cfg), ctx.host
    if conf["mode"] != "merge":
        return "off"
    pr = next((p for p in host.open_pulls() if (p.get("head") or {}).get("ref") == branch), None)
    if not pr:
        return "no pull request"
    number, head = pr["number"], (pr.get("head") or {}).get("sha")
    if sha and head and sha != head:
        return "stale"   # the branch moved on since this CI run started: its own CI reports again
    prefix = ctx.cfg["delivery"]["branch_prefix"]
    if wanted(pr, conf, host.repo, host.owner, prefix):
        return "ignored"
    ticket = factory_ticket(pr, prefix)
    if ticket is not None and not left_for_human(ctx.cfg, Path(ctx.store.tickets_dir()), ticket):
        return "factory"
    pctx = make_ctx(ctx, number)
    record = load(pctx.run_dir)
    if record.get("merged_at") or record.get("reviewed_head") != head:
        return "unreviewed"   # the review run of this head tries the merge itself once it has a verdict
    return try_merge(ctx, pctx, number)


def look(ctx: Ctx, pctx: Ctx, number: int, now: float | None = None) -> tuple[dict, dict, list[str], dict, list[dict]]:
    """One pull request as the gate sees it now: GitHub's pull request, the agent's record, the changed files, the
    checks on the head, and what holds it (blockers())."""
    conf, host = settings(ctx.cfg), ctx.host
    pr = host.pull(number) or {}
    record = load(pctx.run_dir)
    files = host.pr_files(number)
    head = (pr.get("head") or {}).get("sha")
    checks = host.check_states(head) if head else {}
    threads = host.open_threads(number) if conf["merge"].get("require_threads_resolved", True) else 0
    found = blockers(conf, pr, record, files, checks, threads, now if now is not None else _now())
    return pr, record, files, checks, found


def _release_held_checks(host, pr: dict, head: str, number: int) -> None:
    """Workflows that wait for an approval on the head never report: release them, so the gate has something to
    wait for. A push made with the job token leaves them like this. Never for a pull request from a fork: there
    the approval is the owner's say on whether a stranger's code may run."""
    head_of, base_of = pr.get("head") or {}, pr.get("base") or {}
    branch = head_of.get("ref")
    same_repo = (head_of.get("repo") or {}).get("full_name") == (base_of.get("repo") or {}).get("full_name")
    if not branch or not same_repo or not hasattr(host, "approve_waiting_runs"):
        return
    try:
        if getattr(host, "waiting_workflows", lambda sha: [])(head):
            released = host.approve_waiting_runs(branch, head, wait_s=0)
            if released:
                print(f"[factory] PR #{number}: held checks released: {', '.join(sorted(set(released)))}", flush=True)
    except Exception as exc:   # the gate still holds; the next sweep tries again
        print(f"[factory] PR #{number}: held checks could not be released: {exc}", flush=True)


def try_merge(ctx: Ctx, pctx: Ctx, number: int, now: float | None = None) -> str:
    """Merge the pull request if the gate passes. Returns merged, would_merge (dry run) or held: <why>."""
    conf, host = settings(ctx.cfg), ctx.host
    pr, record, files, checks, found = look(ctx, pctx, number, now)
    head = (pr.get("head") or {}).get("sha")
    if head and record.get("merged_head") == head:
        return "already merged"
    if found:
        if head and any(b["kind"] == "checks_pending" for b in found):
            _release_held_checks(host, pr, head, number)
        why = "; ".join(b["text"] for b in found)
        if record.get("held") != why:
            record["held"] = why
            note(record, "held", head, why)
            store_record(pctx.run_dir, record)
            pctx.save(f"PR #{number} held")
        return "held: " + why
    if conf["dry_run"]:
        if record.get("would_merge") != head:
            record["would_merge"] = head
            note(record, "would_merge", head, "würde jetzt mergen (Probelauf)")
            host.comment_on(number, "**PR-Agent (Probelauf):** Würde jetzt mergen. Review, Checks und Regeln sind erfüllt.")
            store_record(pctx.run_dir, record)
            pctx.save(f"PR #{number} would merge")
        return "would_merge"
    ref = (pr.get("head") or {}).get("ref") or ""
    # Only a factory branch is deleted after the merge; a person's branch is theirs.
    error = host.merge_pr(pr["html_url"], ref if ref.startswith(ctx.cfg["delivery"]["branch_prefix"]) else "",
                          conf["merge"]["method"])
    if error is not None:
        why = f"GitHub hat den Merge abgelehnt: {error}"
        record["held"] = why
        note(record, "held", head, why)
        store_record(pctx.run_dir, record)
        pctx.save(f"PR #{number} merge refused")
        return "held: " + why
    record.update({"merged_at": _iso(_now()), "merged_head": head, "held": None})
    note(record, "merged", head, f"gemergt ({conf['merge']['method']}), {len(checks)} Checks grün")
    store_record(pctx.run_dir, record)
    pctx.emit("pr_agent", "pipeline", outcome="merged", detail=pr.get("html_url"))
    pctx.save(f"PR #{number} merged by the PR agent")
    host.comment_on(number, f"**PR-Agent:** Gemergt. Review freigegeben, alle Checks grün ({len(checks)}), keine offenen "
                            f"Diskussionen.")
    ticket = factory_ticket(pr, ctx.cfg["delivery"]["branch_prefix"])
    if ticket is not None:
        _close_ticket(ctx, ticket)
    return "merged"


def _close_ticket(ctx: Ctx, ticket: int) -> None:
    """A factory pull request the PR agent merged: the ticket ends as if deliver had merged it."""
    from types import SimpleNamespace
    from . import cli, deliver
    try:
        tctx = cli.make_ctx(SimpleNamespace(repo=str(ctx.repo), issue=ticket, budget=None), local=False)
        deliver.merged_by_pr_agent(tctx)
    except Exception as exc:   # the merge happened; the ticket's bookkeeping is the sweep's to finish
        print(f"[factory] ticket #{ticket}: could not record the merge: {exc}", flush=True)


# ---- the fix round --------------------------------------------------------------------------

KIND_WORDS = {"review_blocking": "Befunde des Reviews", "checks_red": "rote Checks", "conflict": "Merge-Konflikt",
              "threads_open": "offene Diskussionen", "needs_human": "Punkte, die das Review dir überließ"}
CONFLICT_HINT = ("A merge of the newest base branch into this branch is open and stopped at conflicts. Resolve every "
                 "conflict so that both sides keep working: the base's change and this pull request's change. Read "
                 "what the base changed (`git log -p HEAD..MERGE_HEAD -- <file>`) before you choose; never just take "
                 "one side wholesale. Remove every conflict marker, leave the result uncommitted and do not abort the "
                 "merge. Change nothing else in this step.")


class FixFailed(RuntimeError):
    """A fix round that could not finish. The pull request's branch stays as it was."""


class PushRejected(FixFailed):
    """The fix could not be pushed: the branch moved on the remote and the fix does not go on top of it, or the push
    was refused twice. Not the fix's fault: the round is given back once per head (_fix_here)."""


def _push_fix(host, wt: Path, branch: str, author: dict) -> None:
    """Push the fix to the pull request's branch. The branch may have moved since the checkout (the factory brought
    it up to date with its base meanwhile, or a person pushed): what is new there is merged in first, and a refused
    push is tried once more the same way."""
    last = ""
    for _ in range(2):
        if getattr(host, "remote", False) and gitops.take_in_remote(wt, branch, author) is False:
            raise PushRejected(f"{branch} hat sich seit dem Checkout geändert, und die Reparatur lässt sich nicht "
                               "ohne Konflikt darauf setzen")
        try:
            host.push(wt, branch)
            return
        except gitops.GitError as exc:
            last = str(exc)
    raise PushRejected(f"der Push wurde zweimal abgelehnt: {last[:200]}")


def _rounds(n: int, limit: int) -> str:
    return f"Runde {n} von {limit}" if limit else f"Runde {n}"


def _budget(pctx: Ctx, usd: float) -> None:
    """A fresh budget for the next piece of work on this pull request (a review, a fix round)."""
    pctx.cfg["limits"]["budget_usd_per_ticket"] = float(usd)
    pctx.status["budget_base"] = pctx.status.get("spent_usd", 0.0)


def _point(f: dict) -> str:
    where = (f"`{f['file']}`" + (f":{f['line']}" if f.get("line") else "") + " ") if f.get("file") else ""
    return f"- {where}{f.get('text') or ''}"


def findings_text(pr: dict, record: dict, take: list[dict], logs: dict | None = None, threads: list[dict] | None = None) -> str:
    """The blockers of a held pull request as findings for whoever repairs them. English, like every prompt."""
    parts = []
    for b in take:
        if b["kind"] == "review_blocking":
            points = (record.get("review") or {}).get("blocking") or []
            parts.append("### The review of the pull request found blocking points\n\n" +
                         ("\n".join(_point(f) for f in points) or "- The review asked for changes without listing points."))
        elif b["kind"] == "needs_human":
            points = (record.get("review") or {}).get("needs_human") or []
            parts.append("### Points the review left for the owner to decide\n\nNobody will decide them: you do. For "
                         "each point take the reading that is easiest to change later, change the code only where the "
                         "point needs it, and write the point and what you assumed under a heading `## Assumptions` in "
                         "your notes.\n\n" + "\n".join(_point(f) for f in points))
        elif b["kind"] == "checks_red":
            text = "### Checks are red on the pull request\n\n" + "\n".join(f"- `{c}`" for c in b.get("checks") or [])
            for name, log in (logs or {}).items():
                text += f"\n\nThe end of the log of the failed steps of `{name}`:\n\n```\n{log}\n```"
            parts.append(text + "\n\nThese checks run on the project's CI; you may not be able to run them here. Read "
                         "the log for the first real error, fix its cause in the code, and say in your notes what you "
                         "could not verify yourself.")
        elif b["kind"] == "threads_open":
            listed = "\n".join(_point(t) for t in threads or []) or "- (their text could not be read; see the pull request)"
            parts.append("### Review discussions on the pull request are not resolved\n\nTake up every point. Where "
                         "you decide against one, say why in your notes.\n\n" + listed)
        elif b["kind"] == "conflict":
            parts.append(f"### Merge conflict with the base branch\n\nThe base branch `{(pr.get('base') or {}).get('ref')}` "
                         "changed the same lines as this pull request, so it can no longer be merged. The base is merged "
                         "in and the conflict resolved so that both changes keep working.")
    return "\n\n".join(parts)


def fix(ctx: Ctx, pctx: Ctx, number: int, here: bool = True, work_now=None) -> str:
    """One fix round for a held pull request, if pr_agent.fix wants one (fix_plan). Returns what happened:
    no, gave_up, would_fix (dry run), budget, sent_back (a factory ticket went back to its implementer), requested
    or running (a run of its own does the work), fixed, failed or push_rejected (the branch moved under the round:
    the round does not count, see _fix_here).

    here: this process may do the work (a review run). The sweep passes False and starts a run of the project's
    factory.yml instead; work_now(number) does it inline when that workflow has no `pr` input."""
    conf, host = settings(ctx.cfg), ctx.host
    if conf["mode"] != "merge" or conf["fix"] == "off":
        return "no"
    prefix = ctx.cfg["delivery"]["branch_prefix"]
    pr, record, files, checks, found = look(ctx, pctx, number)
    what, take = fix_plan(conf, pr, record, found, getattr(host, "owner", ""), prefix)
    if what == "no":
        return "no"
    head, limit = pr["head"]["sha"], int(conf.get("max_fix_rounds") or 0)
    words = ", ".join(KIND_WORDS[b["kind"]] for b in take)
    if what == "gave_up":
        if not record.get("fix_gave_up"):
            record["fix_gave_up"] = True
            note(record, "fix_gave_up", head, f"nach {limit} Reparatur-Runden nicht gemergt ({words}), bleibt für dich")
            host.comment_on(number, f"**PR-Agent:** Nach {limit} Reparatur-Runden ist dieser Pull Request noch nicht "
                                    f"mergebar ({words}). Er bleibt für dich; mehr Runden gibt `pr_agent.max_fix_rounds`.")
            store_record(pctx.run_dir, record)
            pctx.save(f"PR #{number}: fix rounds used up")
        return "gave_up"
    round_no = int(record.get("fix_rounds") or 0) + 1
    if conf["dry_run"]:
        if record.get("would_fix") != head:
            record["would_fix"] = head
            note(record, "would_fix", head, f"würde reparieren ({_rounds(round_no, limit)}): {words}")
            store_record(pctx.run_dir, record)
            pctx.save(f"PR #{number} would be fixed")
        return "would_fix"
    no_money = budget_reason(ctx)
    if no_money:
        if note_budget(pctx.run_dir, head, no_money):
            pctx.save(f"PR #{number}: the fix waits for the budget")
        return "budget"
    ticket = factory_ticket(pr, prefix)
    points = _open_points(record) if any(b["kind"] == "needs_human" for b in take) else []
    if ticket is not None and any(b["kind"] != "needs_human" for b in take):
        # The ticket's own rework repairs a factory pull request: checks, review and judge run as in any round.
        # Held only by points to decide, it gets the fixer below: nothing in the ticket's work is in question.
        try:
            sent = _send_ticket_back(ctx, ticket, findings_text(pr, record, take, _red_logs(host, head, take),
                                                                 _threads(host, number, take)), round_no, limit)
        except Exception as exc:   # the sweep goes on; the next one tries again
            print(f"[factory] PR #{number}: ticket #{ticket} could not be sent back: {exc}", flush=True)
            return "failed"
        if sent != "rework":
            return "no"
        record.update({"fix_head": head, "fix_rounds": round_no})
        note(record, "fix_requested", head, f"{_rounds(round_no, limit)}: Ticket #{ticket} geht zur Nacharbeit zurück ({words})",
             round=round_no)
        if points:
            _assumed(record, head, points, decided=False)
        store_record(pctx.run_dir, record)
        pctx.save(f"PR #{number}: ticket #{ticket} sent back")
        return "sent_back"
    if here:
        return _fix_here(ctx, pctx, pr, take, round_no)
    if record.get("fix_requested_head") == head and _now() - _ts(record.get("fix_requested_at")) < REVIEW_TIMEOUT_MIN * 60:
        return "running"
    record.update({"fix_requested_head": head, "fix_requested_at": _iso(_now())})
    store_record(pctx.run_dir, record)
    pctx.save(f"PR #{number} fix requested")
    try:
        host.run_workflow(host.caller_workflow(), host.default_branch(), {"pr": str(number)})
        how = "Reparatur-Lauf gestartet"
    except Exception as exc:
        if work_now is None:
            how = f"Reparatur-Lauf ließ sich nicht starten: {str(exc)[:150]}"
        else:
            try:
                work_now(number)
                how = "im Lauf des Orchestrators repariert (factory.yml kennt noch keine Eingabe pr)"
            except Exception as inner:   # one fix that failed must not stop the sweep
                how = f"Reparatur fehlgeschlagen: {str(inner)[:150]}"
    fresh = load(pctx.run_dir)
    note(fresh, "fix_requested", head, f"{_rounds(round_no, limit)}: {words}; {how}", round=round_no)
    store_record(pctx.run_dir, fresh)
    return "requested"


def _open_points(record: dict) -> list[dict]:
    return list((record.get("review") or {}).get("needs_human") or [])


def _assumed(record: dict, head: str, points: list[dict], decided: bool) -> dict:
    """Write down that a fix round takes the review's points for the owner (pr_agent.needs_human: assume). The next
    review reads them (record["assumed"], _earlier_assumed). decided: nothing had to change for them, so this very
    head counts as decided and the gate lets it pass."""
    known = record.get("assumed") or []
    record["assumed"] = known + [f for f in points if f not in known]
    if decided:
        record["assumed_head"] = head
    note(record, "assumed", head, f"{len(points)} Punkt(e) des Reviews selbst entschieden, statt auf dich zu warten",
         needs_human=len(points))
    return record


def _red_logs(host, head: str, take: list[dict]) -> dict:
    if not any(b["kind"] == "checks_red" for b in take) or not hasattr(host, "red_logs"):
        return {}
    try:
        return {name: redact(log) for name, log in host.red_logs(head).items() if log}
    except Exception as exc:   # the names of the red checks still go to the fixer
        print(f"[factory] logs of the red checks could not be read: {exc}", flush=True)
        return {}


def _threads(host, number: int, take: list[dict]) -> list[dict]:
    if not any(b["kind"] == "threads_open" for b in take) or not hasattr(host, "thread_points"):
        return []
    return host.thread_points(number)


def _send_ticket_back(ctx: Ctx, ticket: int, findings: str, round_no: int, limit: int) -> str:
    from types import SimpleNamespace
    from . import cli, deliver
    tctx = cli.make_ctx(SimpleNamespace(repo=str(ctx.repo), issue=ticket, budget=None), local=False)
    return deliver.pr_agent_rework(tctx, findings, round_no, limit)


def _fix_here(ctx: Ctx, pctx: Ctx, pr: dict, take: list[dict], round_no: int) -> str:
    """The fix round of a pull request that is not a factory ticket's: the pr_fixer station on its branch."""
    conf = settings(ctx.cfg)
    number, head, limit = pr["number"], pr["head"]["sha"], int(conf.get("max_fix_rounds") or 0)
    record = load(pctx.run_dir)
    before = record.get("fix_head")
    # Said before the work starts: a round that breaks off counts, and the same head is not sent again.
    record.update({"number": number, "fix_head": head, "fix_rounds": round_no, "fix_requested_head": None})
    store_record(pctx.run_dir, record)
    _budget(pctx, conf["fix_budget_usd"])
    spent = lambda: round(max(pctx.status.get("spent_usd", 0.0) - pctx.status.get("budget_base", 0.0), 0.0), 4)
    wt = None
    try:
        wt, base = checkout(pctx, number, head, pr["base"]["ref"])
        new, said, pushed = _repair(ctx, pctx, wt, base, pr, record, take, round_no)
    except PushRejected as exc:
        # The branch moved under the round (most often the factory brought it up to date with its base). That is
        # no verdict on the fix: the round is given back, and the head may be sent again. Once per head, so a
        # push that keeps failing does not cost a fixer run at every sweep.
        record = load(pctx.run_dir)
        again = record.get("push_rejected_head") != head
        record.update({"push_rejected_head": head, "spent_usd": round(pctx.status.get("spent_usd", 0.0), 4)})
        if again:
            record.update({"fix_rounds": round_no - 1, "fix_head": before})
        why = f"{_rounds(round_no, limit)}: {exc}" + ("; zählt nicht als Runde, die nächste versucht es erneut" if again else "")
        note(record, "fix_failed", head, why, round=round_no, spent_usd=spent(), push_rejected=True)
        store_record(pctx.run_dir, record)
        pctx.emit("pr_fixer", "pipeline", outcome="fix_push_rejected", detail=str(exc)[:300])
        pctx.save(f"PR #{number}: the fix could not be pushed")
        return "push_rejected"
    except (FixFailed, stations.StationError, stations.BudgetExceeded, contracts.ContractError, gitops.GitError) as exc:
        why = "das Budget der Runde ist verbraucht" if isinstance(exc, stations.BudgetExceeded) else str(exc)
        record = load(pctx.run_dir)
        record["spent_usd"] = round(pctx.status.get("spent_usd", 0.0), 4)
        note(record, "fix_failed", head, f"{_rounds(round_no, limit)}: {why}", round=round_no, spent_usd=spent())
        store_record(pctx.run_dir, record)
        pctx.emit("pr_fixer", "pipeline", outcome="fix_failed", detail=why[:300])
        pctx.save(f"PR #{number}: fix round failed")
        return "failed"
    finally:
        if wt is not None:
            gitops.git(ctx.repo, "worktree", "remove", "--force", str(wt), check=False)
    record = load(pctx.run_dir)
    record["spent_usd"] = round(pctx.status.get("spent_usd", 0.0), 4)
    if any(b["kind"] == "needs_human" for b in take):
        _assumed(record, head, _open_points(record), decided=not pushed)
    if not pushed:   # the points were decided and nothing had to change: the same head, no new review
        record["log"][-1].update(round=round_no, spent_usd=spent())
        store_record(pctx.run_dir, record)
        pctx.emit("pr_fixer", "pipeline", outcome="assumed", detail=said[:300])
        pctx.save(f"PR #{number}: the review's points decided")
        return "assumed"
    note(record, "fixed", new, f"{_rounds(round_no, limit)}: {said}", round=round_no, commit=new[:7], spent_usd=spent())
    store_record(pctx.run_dir, record)
    pctx.emit("pr_fixer", "pipeline", outcome="fixed", detail=f"{new[:7]} {said}"[:300])
    pctx.save(f"PR #{number} fixed in {new[:7]}")
    return "fixed"


def _restore_protected(ctx: Ctx, wt: Path, since: str, conf: dict) -> list[str]:
    """Undo what the fixer did to paths no agent may change: the factory's own (limits.protected_paths) and those a
    person merges (pr_agent.merge.never_paths). A change there would also keep the pull request from the merge."""
    protected = tuple(dict.fromkeys([*(ctx.cfg["limits"].get("protected_paths") or []), *(conf["merge"].get("never_paths") or [])]))
    if not protected:
        return []
    touched = [f for f in gitops.changed_files(wt, since) if f.startswith(protected)]
    for path in touched:
        if gitops.git_ok(wt, "cat-file", "-e", f"{since}:{path}"):
            gitops.git(wt, "checkout", since, "--", path)
        else:
            gitops.git(wt, "rm", "-rf", "--quiet", "--cached", "--ignore-unmatch", path, check=False)
            if (wt / path).is_file():
                (wt / path).unlink()
    return touched


def _failed_checks(pctx: Ctx, wt: Path) -> list:
    """The project's checks on the fixed tree, as a ticket runs them before its push. The project's CI is the gate;
    this only saves a round when it would be red. A runner that cannot run them is no reason to drop the fix."""
    from . import checks
    if not (pctx.profile or {}).get("checks"):
        return []
    try:
        return [r for r in checks.run_all(pctx, wt) if not r.ok]
    except Exception as exc:
        print(f"[factory] the project's checks could not run on the fix: {exc}", flush=True)
        return []


def _repair(ctx: Ctx, pctx: Ctx, wt: Path, base: str, pr: dict, record: dict, take: list[dict], round_no: int) -> tuple[str, str, bool]:
    """Do the work of one fix round in the worktree and push it. Returns the head afterwards, what was done in a
    few words for the log, and whether anything was pushed. Raises FixFailed when there is nothing to push; a round
    that only decided the review's points for the owner may leave the code as it is."""
    conf, host = settings(ctx.cfg), ctx.host
    number, head, branch, base_branch = pr["number"], pr["head"]["sha"], pr["head"]["ref"], pr["base"]["ref"]
    author = ctx.cfg["delivery"]["author"]
    base_ref = f"origin/{base_branch}" if getattr(host, "remote", False) else base_branch
    files = host.pr_files(number)
    pr_md, rules_md, out = pctx.run_dir / "pr.md", pctx.run_dir / "rules.md", pctx.run_dir / f"fix-r{round_no}.md"
    _pr_file(pr_md, pr, author_kind(pr, getattr(host, "owner", ""), ctx.cfg["delivery"]["branch_prefix"]))
    rules_md.write_text(rules_text(_reader(ctx.repo, pctx.base_ref), files, conf))
    commands = "\n".join(f"- `{c['run']}`" for c in (pctx.profile or {}).get("checks") or []) or "- (the project names no checks)"

    def station(findings: str, hint: str = "") -> str:
        values = {"pr_number": number, "pr_file": pr_md, "base": base, "head": head, "rules_path": rules_md,
                  "findings": findings, "source_hint": hint, "checks": commands, "out": out}
        _, text = stations.run_station(pctx, "pr_fixer", ctx.cfg["roles"]["pr_fixer"]["prompt"], values, wt, out,
                                       contracts.read_text, readonly=False)
        return text or ""

    def commit(message: str, since: str) -> None:
        _restore_protected(ctx, wt, since, conf)
        gitops.commit_all(wt, f"{message}\n\nPull request: #{number}", author)

    done = []
    if any(b["kind"] == "conflict" for b in take):
        open_files = gitops.merge_open(wt, base_ref, author)
        if open_files:
            listed = "\n".join(f"- `{f}`" for f in open_files)
            try:
                station(f"### Merge conflict with the base branch\n\nThe newest `{base_branch}` is being merged into "
                        f"this branch right now, and these files hold conflict markers:\n\n{listed}", CONFLICT_HINT)
            except BaseException:
                gitops.abort_merge(wt)
                raise
            left = gitops.conflict_markers(wt, open_files)
            if left:
                gitops.abort_merge(wt)
                raise FixFailed("der Konflikt blieb ungelöst in " + ", ".join(left))
            gitops.finish_merge(wt, f"merge {base_branch} into {branch}\n\nPull request: #{number}", author)
        done.append(f"{base_branch} eingearbeitet" + (f", Konflikt gelöst in {', '.join(open_files)}" if open_files else ""))
    rest = [b for b in take if b["kind"] != "conflict"]
    threads = _threads(host, number, rest)
    notes = ""
    if rest:
        since = gitops.head(wt)
        notes = station(findings_text(pr, record, rest, _red_logs(host, head, rest), threads))
        commit(f"fix: take up what holds the pull request, round {round_no}", since)
        done.append(", ".join(KIND_WORDS[b["kind"]] for b in rest) + " aufgenommen")
    decided = _open_points(record) if any(b["kind"] == "needs_human" for b in rest) else []
    pushed = gitops.head(wt) != head
    if not pushed and not decided:
        raise FixFailed("der Fixer hat nichts geändert")
    limit = int(conf.get("max_fix_rounds") or 0)
    new = head
    if pushed:
        failed = _failed_checks(pctx, wt)
        if failed:   # one more go with the logs, like a ticket's rework after its checks
            since = gitops.head(wt)
            station("### The project's checks fail on your fix\n\n" +
                    "\n".join(f"- {r.name} (exit code {r.code}): log at {r.log}" for r in failed))
            commit(f"fix: checks after the fix, round {round_no}", since)
            failed = _failed_checks(pctx, wt)
            if failed:
                done.append("Checks hier noch rot: " + ", ".join(r.name for r in failed))
        _push_fix(host, wt, branch, author)
        new = gitops.head(wt)
        if hasattr(host, "approve_waiting_runs"):
            from . import deliver
            try:
                deliver._start_project_checks(pctx, branch)   # a push with the job's token starts no workflow by itself
            except Exception as exc:
                print(f"[factory] PR #{number}: the project's checks could not be started: {exc}", flush=True)
        for t in threads:   # settled by the commit; the next review looks at the result
            try:
                if t.get("comment"):
                    host.reply_review_comment(pr["html_url"], t["comment"], f"**PR-Agent:** Aufgenommen in {new[:7]}.")
                host.resolve_thread(t["id"])
            except Exception as exc:
                print(f"[factory] PR #{number}: a discussion could not be closed: {exc}", flush=True)
        said = "; ".join(done)
        body = f"**PR-Agent:** Reparatur ({_rounds(round_no, limit)}) in {new[:7]}: {said}."
    else:
        said = "Punkte des Reviews entschieden, am Code war dafür nichts zu ändern"
        body = f"**PR-Agent:** {said} ({_rounds(round_no, limit)})."
    if decided:
        # The heading the factory uses wherever it decided something in the owner's place.
        body += ("\n\n**Annahmen, bitte prüfen**\n\nDas Review hatte diese Punkte dir überlassen. Die Factory hat sie "
                 "selbst entschieden (`pr_agent.needs_human: assume`); was sie angenommen hat, steht in den Notizen "
                 "darunter:\n\n" + "\n".join(_point(f) for f in decided))
    if notes.strip():
        body += "\n\n<details><summary>Notizen des Fixers</summary>\n\n" + notes.strip()[:6000] + "\n\n</details>"
    host.comment_on(number, body)
    return new, said, pushed


# ---- the sweep ----------------------------------------------------------------------------

def sweep(ctx: Ctx, decisions: list, review_now=None) -> dict:
    """One look at every open pull request: request reviews for new heads, merge what passes.

    review_now(number) reviews inline when the project's factory.yml cannot start a review run (no `pr` input yet).
    done["open"] lists every pull request the agent looks after as a card for the board.
    """
    conf, host = settings(ctx.cfg), ctx.host
    done = {"reviews": [], "merged": [], "held": [], "fixes": [], "open": []}
    if conf["mode"] == "off":
        return done
    prefix = ctx.cfg["delivery"]["branch_prefix"]
    tickets_dir = Path(ctx.store.tickets_dir())
    known = records(ctx.store)
    budget = int(conf["max_reviews_per_sweep"])
    fixes = int(conf["max_fixes_per_sweep"])     # an allowance of its own, so reviews do not crowd out fix rounds
    no_money, said = budget_reason(ctx), False   # reviews draw on the daily budget like tickets do
    for pr in host.open_pulls():
        number, head = pr["number"], (pr.get("head") or {}).get("sha")
        if wanted(pr, conf, host.repo, host.owner, prefix):
            continue
        ticket = factory_ticket(pr, prefix)
        if ticket is not None and not left_for_human(ctx.cfg, tickets_dir, ticket):
            continue
        record = known.get(number) or {}
        kind = author_kind(pr, host.owner, prefix)
        if record.get("reviewed_head") != head:
            asked = record.get("requested_head") == head and _now() - _ts(record.get("requested_at")) < REVIEW_TIMEOUT_MIN * 60
            if asked:
                done["open"].append(card(pr, record, kind, "das Review läuft"))
            elif no_money:
                done["open"].append(card(pr, record, kind, "wartet auf das Tagesbudget"))
                note_budget(pr_dir(ctx.store, number), head, no_money)   # saved with the sweep's record
                if not said:   # once per sweep, however many pull requests wait
                    said = True
                    done["held"].append(number)
                    decisions.append({"ticket": number, "action": "pr_held", "url": pr.get("html_url"),
                                      "why": f"PR #{number}: kein Review gestartet, {no_money}"[:300]})
            elif budget <= 0:
                done["open"].append(card(pr, record, kind, "wartet auf das Review (nächster Lauf des Orchestrators)"))
            else:
                budget -= 1
                how = request_review(ctx, number, head, record, review_now)
                done["reviews"].append(number)
                decisions.append({"ticket": number, "action": "pr_review", "url": pr.get("html_url"), "why": f"PR #{number}: neuer Stand {head[:7]}, {how}"})
                fresh = load(pr_dir(ctx.store, number))   # an inline review is done by now
                done["open"].append(card(pr, fresh, kind, "das Review ist angefordert"))
            continue
        if conf["mode"] != "merge" or record.get("merged_at"):
            if not record.get("merged_at"):
                done["open"].append(card(pr, record, kind))
            continue
        pctx = make_ctx(ctx, number)
        outcome = try_merge(ctx, pctx, number)
        if outcome in ("merged", "would_merge"):
            done["merged"].append(number)
            decisions.append({"ticket": number, "action": "pr_merged", "url": pr.get("html_url"),
                              "why": f"PR #{number}: " + ("gemergt" if outcome == "merged" else "würde mergen (Probelauf)")})
            if outcome == "would_merge":
                done["open"].append(card(pr, record, kind, "würde jetzt gemergt (Probelauf)"))
        elif outcome.startswith("held"):
            if record.get("held") != outcome[6:]:
                done["held"].append(number)
                decisions.append({"ticket": number, "action": "pr_held", "url": pr.get("html_url"), "why": f"PR #{number}: {outcome[6:]}"[:300]})
            # Fix rounds have an allowance per sweep of their own (max_fixes_per_sweep).
            did = fix(ctx, pctx, number, here=False, work_now=review_now) if fixes > 0 else "no"
            if did in ("requested", "sent_back"):
                fixes -= 1
                done["fixes"].append(number)
                last = (load(pctx.run_dir).get("log") or [{}])[-1].get("why") or ""
                decisions.append({"ticket": number, "action": "pr_fix", "url": pr.get("html_url"), "why": f"PR #{number}: {last}"[:300]})
            fixing = did in ("requested", "sent_back", "running")
            done["open"].append(card(pr, load(pctx.run_dir) if fixing else record, kind,
                                     "wird repariert: " + outcome[6:] if fixing else "nicht gemergt: " + outcome[6:]))
        else:
            done["open"].append(card(pr, record, kind))
    return done


def request_review(ctx: Ctx, number: int, head: str, record: dict, review_now=None) -> str:
    """Start a review run of the project's factory.yml for this pull request; inline when it has no `pr` input."""
    pctx = make_ctx(ctx, number)
    record = {**load(pctx.run_dir), "number": number, "requested_head": head, "requested_at": _iso(_now())}
    store_record(pctx.run_dir, record)
    pctx.save(f"PR #{number} review requested")
    how = _start_review(ctx, number, review_now)
    # Written after the start, so it says how; an inline review has logged its verdict by now, so the request
    # goes in before it.
    fresh = load(pctx.run_dir)
    note(fresh, "requested", head, f"neuer Stand {head[:7]}: {how}")
    log = fresh["log"]
    reviewed = next((i for i in range(len(log) - 2, -1, -1) if log[i]["action"] == "reviewed" and log[i]["head"] == head[:7]
                     and log[i]["ts"] >= record["requested_at"]), None)
    if reviewed is not None:
        log.insert(reviewed, log.pop())
    store_record(pctx.run_dir, fresh)
    return how


def _start_review(ctx: Ctx, number: int, review_now=None) -> str:
    try:
        ctx.host.run_workflow(ctx.host.caller_workflow(), ctx.host.default_branch(), {"pr": str(number)})
        return "Review-Lauf gestartet"
    except Exception as exc:
        if review_now is None:
            return f"Review-Lauf ließ sich nicht starten: {str(exc)[:150]}"
        try:
            review_now(number)
            return "im Lauf des Orchestrators geprüft (factory.yml kennt noch keine Eingabe pr)"
        except Exception as inner:   # one review that failed must not stop the sweep
            return f"Review fehlgeschlagen: {str(inner)[:150]}"


def note_budget(d: Path, head: str | None, why: str) -> bool:
    """Log that a review waits for the daily budget, once per head and reason. True when it wrote."""
    record = load(d)
    last = next((e for e in reversed(record.get("log") or []) if e.get("action") == "budget"), None)
    if last and last.get("head") == (head or "")[:7] and last.get("why") == why[:300]:
        return False
    store_record(d, note(record, "budget", head, why))
    return True
