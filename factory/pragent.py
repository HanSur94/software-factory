"""The PR agent: reviews every open pull request of a project and merges it once the rules and the CI allow.

Two halves, like the orchestrator:

- review(): one fresh read-only agent on the pull request's head commit (stations/pr-reviewer.md), with the
  project's rules from the base branch. Its verdict is posted as a GitHub review and kept on the state branch
  under prs/N/. Started by the project's factory.yml (review-pr.yml) or by the sweep.
- sweep(): runs inside the orchestrator. Starts a review for every open pull request whose head was not reviewed
  yet, and merges every reviewed one that passes gate(). The gate is fixed rules, no model: the merge decision
  never rests on what an agent says about itself.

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
from .context import Ctx, new_status

BOTS = re.compile(r"\[bot\]$|^(dependabot|renovate|github-actions)", re.I)
REVIEW_TIMEOUT_MIN = 45   # a requested review that has not reported by then is requested again
LOG_KEEP = 50             # entries of the agent's log kept per pull request (pr.json "log")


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
    conf.setdefault("rules", ".factory/review.md")
    conf.setdefault("rules_dir", ".factory/review")
    conf.setdefault("hold_label", "do-not-merge")
    merge = {"method": "squash", "max_changed_lines": 800, "min_age_minutes": 5, "required_checks": [],
             "never_paths": [".github/", ".factory/"], "require_threads_resolved": True}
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

def static_blockers(conf: dict, pr: dict, files: list[str], review: dict | None) -> list[str]:
    """What keeps the pull request from an automatic merge whatever the CI says: known as soon as it is reviewed."""
    rules, reasons = conf["merge"], []
    if conf["mode"] != "merge":
        reasons.append("der PR-Agent prüft hier nur (pr_agent.mode: review)")
    if review is not None and review.get("verdict") != "approve":
        reasons.append("das Review hat blockierende Befunde")
    if review is not None and review.get("needs_human"):
        reasons.append(f"{len(review['needs_human'])} Punkt(e) muss ein Mensch entscheiden")
    limit = rules.get("max_changed_lines")
    lines = int(pr.get("additions") or 0) + int(pr.get("deletions") or 0)
    if limit and lines > limit:
        reasons.append(f"die Änderung umfasst {lines} Zeilen, automatisch gemergt wird bis {limit}")
    touched = sorted({p for f in files for p in rules.get("never_paths") or [] if f.startswith(p)})
    if touched:
        reasons.append("die Änderung berührt " + ", ".join(touched) + ", das merged nur ein Mensch")
    return reasons


def gate(conf: dict, pr: dict, record: dict, files: list[str], checks: dict[str, str], open_threads: int,
         now: float) -> list[str]:
    """Why this pull request must not be merged now. Empty means: merge it.

    pr is GitHub's pull request, record what the agent keeps about it (prs/N/pr.json), checks the state of each
    check on the head commit by name (green, pending, red), open_threads the unresolved review threads."""
    rules = conf["merge"]
    head = (pr.get("head") or {}).get("sha")
    review = record.get("review")
    reasons = []
    if pr.get("state", "open") != "open":
        return ["der Pull Request ist nicht mehr offen"]
    if pr.get("draft"):
        reasons.append("Entwurf")
    if conf["hold_label"] in {lb.get("name") for lb in pr.get("labels") or []}:
        reasons.append(f"Label {conf['hold_label']}")
    if not review or record.get("reviewed_head") != head:
        reasons.append("der neueste Stand ist noch nicht geprüft")
    else:
        reasons += static_blockers(conf, pr, files, review)
    required = list(rules.get("required_checks") or [])
    if required:
        missing = [c for c in required if c not in checks]
        red = [c for c in required if checks.get(c) == "red"]
        pending = [c for c in required if checks.get(c) == "pending"]
    else:
        missing = [] if checks else ["(keiner)"]
        red = sorted(c for c, s in checks.items() if s == "red")
        pending = sorted(c for c, s in checks.items() if s == "pending")
    if red:
        reasons.append("rote Checks: " + ", ".join(red))
    if pending or missing:
        reasons.append("Checks laufen noch oder fehlen: " + ", ".join(pending + missing))
    if rules.get("require_threads_resolved", True) and open_threads:
        reasons.append(f"{open_threads} offene Review-Diskussion(en)")
    wait = float(rules.get("min_age_minutes") or 0)
    if review and record.get("reviewed_head") == head and now - _ts(record.get("reviewed_at")) < wait * 60:
        reasons.append(f"wartet nach dem Review noch bis {wait:g} Minuten um sind")
    if pr.get("mergeable_state") == "dirty":
        reasons.append("Merge-Konflikt mit der Basis")
    return reasons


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
    shows. action is requested, reviewed, merged, would_merge, held or budget. Returns the record."""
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
    body = prreview.payload(found, summary, patches or {}, pr["head"]["sha"], round_no,
                            title="Review des PR-Agenten", approve=not found.get("needs_human"))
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


def run(ctx: Ctx, number: int) -> str:
    """Review one pull request now (pr-review), and merge it if it already passes. Returns what happened."""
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
        return "merged" if merged == "merged" else outcome
    return outcome


def try_merge(ctx: Ctx, pctx: Ctx, number: int, now: float | None = None) -> str:
    """Merge the pull request if the gate passes. Returns merged, would_merge (dry run) or held: <why>."""
    conf, host = settings(ctx.cfg), ctx.host
    pr = host.pull(number) or {}
    record = load(pctx.run_dir)
    files = host.pr_files(number)
    head = (pr.get("head") or {}).get("sha")
    if head and record.get("merged_head") == head:
        return "already merged"
    checks = host.check_states(head) if head else {}
    threads = host.open_threads(number) if conf["merge"].get("require_threads_resolved", True) else 0
    reasons = gate(conf, pr, record, files, checks, threads, now if now is not None else _now())
    if reasons:
        why = "; ".join(reasons)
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


# ---- the sweep ----------------------------------------------------------------------------

def sweep(ctx: Ctx, decisions: list, review_now=None) -> dict:
    """One look at every open pull request: request reviews for new heads, merge what passes.

    review_now(number) reviews inline when the project's factory.yml cannot start a review run (no `pr` input yet).
    done["open"] lists every pull request the agent looks after as a card for the board.
    """
    conf, host = settings(ctx.cfg), ctx.host
    done = {"reviews": [], "merged": [], "held": [], "open": []}
    if conf["mode"] == "off":
        return done
    prefix = ctx.cfg["delivery"]["branch_prefix"]
    tickets_dir = Path(ctx.store.tickets_dir())
    known = records(ctx.store)
    budget = int(conf["max_reviews_per_sweep"])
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
        outcome = try_merge(ctx, make_ctx(ctx, number), number)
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
            done["open"].append(card(pr, record, kind, "nicht gemergt: " + outcome[6:]))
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
