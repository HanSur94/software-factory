"""The security station (maintenance.security): checks every merged pull request, fixes what it finds and opens its
own pull requests.

When it runs:

- after every merged pull request, over that pull request's diff: the project's factory.yml starts
  `maintenance --task after-merge:<N>` when a pull request is closed as merged (run_after_merge);
- catch-up in the orchestrator's sweep (tick): a merge made with the job's token starts no workflow, and a run can
  fail. The station keeps a marker on the state branch ("scanned up to commit X", maint/security/marker.json, written
  only by the sweep) and starts a run for every merge after it that has none yet (maint/security/merges/<N>.json);
- a full scan of the whole repository and its dependencies every `every` (default 7d), for what one diff cannot show.

Skipped: the maintenance stations' own pull requests, pull requests that change only documentation (skip_paths) and
pull requests without code changes. This also keeps the station from scanning its own fixes in a loop.

How a run goes, the order decided here:

1. the scanners (factory/scanners.py) that are installed on the runner; a missing one is a note, never a failure;
2. the triage (role security_triage, read-only) sorts their findings: false positives out with a reason, findings the
   scanners missed in the changed code added, each one marked fix, unfixable or known, and fixes put into groups;
3. one maintenance change (factory/maintenance.py) per group, at most `max_prs` per run: the station (role security,
   write access) proves the finding with a failing test where it can, fixes the cause, the checks pass, the reviewer
   looks at it, and a pull request says what the risk was, how it was proven and what changed. Dependency bumps get a
   pull request of their own;
4. what cannot be fixed safely becomes an issue (label `security`) in a private repository, and a draft security
   advisory in a public one, so exploit details are not published.

Every finding has a fingerprint (maint/security/findings/<fp>.json): one with an open pull request or issue, or one the
triage called a false positive lately, is not taken up again. In a public repository the agents' sessions stay on the
runner (maintenance.start(private=True)): the state branch is as public as the code.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import contracts, gitops, maintenance, scanners, stations
from .agent import redact
from .context import Ctx

NAME = "security"
SEVERITIES = ("low", "medium", "high", "critical")
NOT_CODE = (".md", ".rst", ".adoc", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico")
FALSE_POSITIVE_DAYS = 30        # a finding the triage dismissed is not looked at again for so long
DISMISSED_DAYS = 90             # nor one whose pull request the owner closed without merging it
RUNNING_MINUTES = 120           # a run that said it started and never finished counts as not run after this
DONE = ("done", "skipped", "failed", "nothing")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(when: datetime | None = None) -> str:
    return (when or _now()).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ts(text: str | None) -> datetime | None:
    try:
        return datetime.strptime(str(text), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def settings(cfg: dict) -> dict:
    """maintenance.security with every default filled in. Off unless a project switches it on."""
    conf = dict(((cfg.get("maintenance") or {}).get(NAME)) or {})
    conf["enabled"] = bool(conf.get("enabled", False))
    conf.setdefault("after_each_merge", True)
    conf.setdefault("every", "7d")
    conf.setdefault("skip_paths", ["docs/", "README.md", "CHANGELOG.md"])
    conf["merge"] = "auto" if conf.get("merge") == "auto" else "review"
    conf["merge_dependencies"] = "review" if conf.get("merge_dependencies") == "review" else "auto"
    conf.setdefault("budget_usd", 2.0)
    conf.setdefault("budget_full_scan_usd", 8.0)
    conf.setdefault("scanners", ["semgrep", "pip-audit", "npm-audit", "gitleaks"])
    conf.setdefault("semgrep_config", "p/default")
    conf.setdefault("scanner_timeout_s", 600)
    conf.setdefault("max_prs", 3)
    conf.setdefault("check_rounds", 2)
    conf.setdefault("max_runs_per_sweep", 1)
    conf.setdefault("quiet_model", "claude-sonnet-5-5")
    return conf


def every(text) -> timedelta | None:
    """`7d`, `12h` or a number of days; None (or 0, off) means never."""
    if text in (None, False, 0, "0", "off", ""):
        return None
    if isinstance(text, (int, float)):
        return timedelta(days=float(text))
    found = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([dh]?)\s*", str(text))
    if not found:
        return None
    value = float(found.group(1))
    return timedelta(hours=value) if found.group(2) == "h" else timedelta(days=value)


# ---- what a merged pull request needs ------------------------------------------------------------------------------

def code_files(conf: dict, files: list[str]) -> list[str]:
    """The files of a change that are code: not under skip_paths, not a document or a picture."""
    return [f for f in files if not maintenance.inside(f, conf["skip_paths"])
            and (scanners.manifest(f) or not f.lower().endswith(NOT_CODE))]


def skip_reason(conf: dict, pr: dict, files: list[str], prefix: str) -> str | None:
    """Why a merged pull request gets no run; None when it gets one."""
    ref = ((pr.get("head") or {}).get("ref")) or ""
    if ref.startswith(f"{prefix}maint-"):
        return "own pull request of a maintenance station"
    if not files:
        return "no changed files"
    if not code_files(conf, files):
        return "no code changes (only documentation)"
    return None


# ---- the records on the state branch -------------------------------------------------------------------------------

def _dir(ctx: Ctx) -> Path:
    return maintenance.station_dir(ctx.store, NAME)


def merge_record(ctx: Ctx, number: int) -> dict:
    return maintenance.read_json(_dir(ctx) / "merges" / f"{int(number)}.json", {}) or {}


def set_merge(ctx: Ctx, number: int, **fields) -> dict:
    record = {**merge_record(ctx, number), "pr": int(number), **fields, "ts": _iso()}
    maintenance.write_json(_dir(ctx) / "merges" / f"{int(number)}.json", record)
    return record


def marker(ctx: Ctx) -> dict:
    return maintenance.read_json(_dir(ctx) / "marker.json", {}) or {}


def set_marker(ctx: Ctx, **fields) -> dict:
    record = {**marker(ctx), **fields}
    maintenance.write_json(_dir(ctx) / "marker.json", record)
    return record


def _finding_file(ctx: Ctx, fp: str) -> Path:
    return _dir(ctx) / "findings" / f"{fp}.json"


def remember(ctx: Ctx, fps: list[str], **fields) -> None:
    for fp in dict.fromkeys(f for f in fps if f):
        maintenance.write_json(_finding_file(ctx, fp), {"fingerprint": fp, **fields, "ts": _iso()})


def known_findings(ctx: Ctx) -> dict[str, dict]:
    """Fingerprints that are taken care of: an open pull request or issue, an advisory, a dismissal that still holds."""
    host, now, out = ctx.host, _now(), {}
    folder = _dir(ctx) / "findings"
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        rec = maintenance.read_json(path) or {}
        state, since = rec.get("state"), _ts(rec.get("ts")) or now
        if state == "false_positive":
            if now - since < timedelta(days=FALSE_POSITIVE_DAYS):
                out[path.stem] = rec
        elif state == "pr" and rec.get("number") and hasattr(host, "pull"):
            pr = host.pull(int(rec["number"])) or {}
            if pr.get("state", "open") == "open":
                out[path.stem] = rec
            elif not pr.get("merged_at") and now - since < timedelta(days=DISMISSED_DAYS):
                out[path.stem] = {**rec, "state": "dismissed"}   # the owner closed the fix: not again for a while
        elif state in ("issue", "withheld", "advisory", "pr"):
            out[path.stem] = rec   # an issue the owner closed is a decision too; an advisory is the owner's
    return out


# ---- the triage and the fix stations -------------------------------------------------------------------------------

def model_fingerprint(key: str) -> str:
    return hashlib.sha1(("model|" + " ".join(str(key).lower().split())).encode()).hexdigest()[:12]


def _scope_text(scope: dict) -> str:
    if scope["kind"] == "full":
        return ("The whole repository and its dependencies (the weekly full scan): look for what one diff cannot show, "
                "such as a new advisory for an existing dependency or a problem spread over several files.")
    files = "\n".join(f"- `{f}`" for f in scope.get("files") or []) or "- (none)"
    diff = f"`git diff {scope['parent']} {scope['sha']}`" if scope.get("parent") and scope.get("sha") else \
        "the files below as they are now"
    return (f"The change of pull request #{scope['pr']} ({scope.get('title') or ''}), merged as `{(scope.get('sha') or '')[:12]}`. "
            f"Its diff: {diff}. Look at the changed code and what it calls; the rest of the repository only as far as "
            f"it explains the change.\n\nChanged files:\n{files}")


def _known_text(known: dict[str, dict]) -> str:
    lines = [f"- `{fp}` {rec.get('title') or '(title kept private)'} ({rec.get('state')}"
             + (f", {rec['url']}" if rec.get("url") else "") + ")" for fp, rec in known.items()]
    return "\n".join(lines[:60]) or "- (none)"


def triage(run: maintenance.Run, conf: dict, scope: dict, scan_path: Path, known: dict, busy: list[str],
           quiet: bool) -> dict:
    ctx = run.ctx
    out = ctx.run_dir / "triage.json"
    values = {"scope": _scope_text(scope), "scan_path": scan_path, "known": _known_text(known),
              "busy": "\n".join(f"- `{f}`" for f in busy[:200]) or "- (none)", "out": out,
              "max_prs": int(conf["max_prs"])}
    # A run where the scanners found nothing new can use a cheaper model: it only reads the change.
    model = conf.get("quiet_model") if quiet else None
    _, result = stations.run_station(ctx, "security_triage", ctx.cfg["roles"]["security_triage"]["prompt"], values,
                                     Path(ctx.repo), out, lambda p: contracts.read_json(p, "security-triage"),
                                     readonly=True, sensitive=True, model=model or None)
    return result


def _group_text(group: list[dict]) -> str:
    parts = []
    for f in group:
        files = ", ".join(f"`{x}`" for x in f.get("files") or []) or "(no file named)"
        parts.append(f"- **{f['title']}** ({f['severity']}, {f['kind']}) in {files}\n  {f.get('reason') or ''}")
    return "\n".join(parts)


def fixer(conf: dict, scope: dict, scan_path: Path, group: list[dict], slug: str):
    """The work of one maintenance change: the security station on its branch."""
    def work(ctx: Ctx, wt: Path, feedback: str | None):
        out = ctx.run_dir / f"fix-{slug}.md"
        values = {"scope": _scope_text(scope), "scan_path": scan_path, "findings": _group_text(group),
                  "checks": stations._check_commands(ctx) if (ctx.profile or {}).get("checks") else "- (the project names no checks)",
                  "feedback": feedback or "", "out": out,
                  "dependencies": "yes" if all(f["kind"] == "dependency" for f in group) else "no"}
        _, loaded = stations.run_station(ctx, NAME, ctx.cfg["roles"][NAME]["prompt"], values, wt, out,
                                         lambda p: contracts.read_frontmatter(p, "security-fix"), readonly=False,
                                         sensitive=True, task=slug)
        return loaded
    return work


def describe(ctx: Ctx, group: list[dict], scope: dict):
    def build(loaded) -> tuple[str, str]:
        front, notes = loaded if loaded else ({}, "")
        deps = all(f["kind"] == "dependency" for f in group)
        title = (front.get("title") or group[0]["title"]).strip()
        lines = [ctx.t("gh.security.pr.intro_full" if scope["kind"] == "full" else "gh.security.pr.intro_merge",
                       pr=scope.get("pr") or ""), "",
                 ctx.t("gh.security.pr.findings"), *[f"- {f['title']} ({f['severity']})" for f in group], "",
                 ctx.t("gh.security.pr.risk"), front.get("risk") or "-", "",
                 ctx.t("gh.security.pr.proof"), front.get("proof") or "-", "",
                 ctx.t("gh.security.pr.change"), front.get("change") or "-"]
        if front.get("behaviour_change"):
            lines += ["", ctx.t("gh.security.pr.behaviour"), front["behaviour_change"]]
        if front.get("workflow_change"):
            lines += ["", ctx.t("gh.security.pr.workflow"), front["workflow_change"]]
        if str(notes or "").strip():
            lines += ["", "<details><summary>" + ctx.t("gh.security.pr.notes") + "</summary>", "",
                      str(notes).strip()[:4000], "", "</details>"]
        lines += ["", ctx.t("gh.security.pr.checks"),
                  "<!-- factory-security: " + ",".join(sorted({fp for f in group for fp in f["fingerprints"]})) + " -->"]
        prefix = "deps" if deps else "security"
        return f"{prefix}: {title}", "\n".join(lines)
    return build


# ---- what cannot be fixed safely -----------------------------------------------------------------------------------

def report_unfixable(run: maintenance.Run, f: dict, public: bool) -> dict:
    """An issue in a private repository, a draft advisory in a public one. Never a public issue with the details."""
    ctx, host = run.ctx, run.ctx.host
    files = ", ".join(f"`{x}`" for x in f.get("files") or []) or "-"
    details = ctx.t("gh.security.issue.body", severity=f["severity"], kind=f["kind"], files=files,
                    reason=redact(f.get("reason") or "-"))
    if not public:
        number = host.create_issue(redact(ctx.t("gh.security.issue.title", title=f["title"]))[:200], details, ["security"])
        url = f"https://github.com/{host.repo}/issues/{number}" if getattr(host, "remote", False) else None
        return {"state": "issue", "number": number, "url": url}
    try:
        url = host.create_advisory(redact(f["title"])[:200], details, f["severity"])
        return {"state": "advisory", "url": url}
    except Exception as exc:   # no right to write advisories: say so without the details
        number = host.create_issue(ctx.t("gh.security.withheld.title", severity=f["severity"]),
                                   ctx.t("gh.security.withheld.body", error=redact(str(exc))[:200]), ["security"])
        maintenance.note(run, f"advisory refused, details withheld: {str(exc)[:150]}")
        return {"state": "withheld", "number": number}


# ---- one run ---------------------------------------------------------------------------------------------------------

def _public(ctx: Ctx) -> bool:
    host = ctx.host
    try:
        return not host.private() if hasattr(host, "private") else False
    except Exception:
        return True


def _sorted_findings(conf: dict, result: dict, scan: list[dict], known: dict) -> dict:
    """The triage's verdicts as Python acts on them: groups to fix (dependencies apart), unfixable ones, dismissed ones."""
    by_fp = {f["fingerprint"]: f for f in scan}
    fix, unfixable, dismissed, skipped = {}, [], [], []
    for item in result.get("findings") or []:
        sev = item.get("severity") if item.get("severity") in SEVERITIES else "medium"
        fps = [fp for fp in item.get("fingerprints") or [] if fp in by_fp]
        own = model_fingerprint(item.get("key") or item.get("title") or "")
        f = {**item, "severity": sev, "fingerprints": [own, *fps], "title": " ".join(str(item.get("title") or "").split())[:160]
             or "security finding"}
        if any(fp in known for fp in f["fingerprints"]) or item.get("verdict") == "known":
            skipped.append(f)
        elif item.get("verdict") == "false_positive":
            dismissed.append(f)
        elif item.get("verdict") == "unfixable":
            unfixable.append(f)
        elif item.get("verdict") == "fix":
            group = "dependencies" if f.get("kind") == "dependency" else \
                re.sub(r"[^a-z0-9-]+", "-", str(item.get("group") or f["title"]).lower()).strip("-")[:40] or "fix"
            fix.setdefault(group, []).append(f)
    rank = {s: i for i, s in enumerate(SEVERITIES)}
    groups = sorted(fix.items(), key=lambda kv: -max(rank[f["severity"]] for f in kv[1]))
    return {"groups": groups, "unfixable": unfixable, "dismissed": dismissed, "known": skipped}


def run_scope(ctx: Ctx, scope: dict, trigger: str) -> dict:
    """One run of the station over a merged pull request (scope kind "pr") or the whole repository ("full")."""
    conf = settings(ctx.cfg)
    public = _public(ctx)
    budget = float(conf["budget_full_scan_usd"] if scope["kind"] == "full" else conf["budget_usd"])
    shown = {k: v for k, v in scope.items() if k != "files"}
    shown["files"] = len(scope.get("files") or [])
    run = maintenance.start(ctx, NAME, budget, trigger, private=public, scope=shown, public=public)
    try:
        return _work(run, conf, scope, public)
    except stations.BudgetExceeded:
        return maintenance.finish(run, "budget", "the run's budget is used up")
    except Exception as exc:   # the run is recorded as failed; the sweep does not start it again
        return maintenance.finish(run, "failed", f"{type(exc).__name__}: {exc}")


def _work(run: maintenance.Run, conf: dict, scope: dict, public: bool) -> dict:
    ctx = run.ctx
    repo = Path(ctx.repo)
    files = None if scope["kind"] == "full" else [f for f in scope.get("files") or [] if (repo / f).is_file()]
    found, ran, notes = scanners.run_all(conf["scanners"], repo, files, float(conf["scanner_timeout_s"]),
                                         conf.get("semgrep_config") or "p/default")
    for n in notes:
        maintenance.note(run, n)
    known = known_findings(ctx)
    fresh = [f for f in found if f["fingerprint"] not in known]
    scan_path = ctx.run_dir / "scan.json"
    scan_path.write_text(json.dumps({"scanners": ran, "notes": notes, "findings": fresh,
                                     "already_handled": len(found) - len(fresh)}, ensure_ascii=False, indent=1) + "\n")
    run.record.update(scanners=ran, scanner_findings=len(found), already_handled=len(found) - len(fresh))
    busy = maintenance.busy_files(ctx)
    result = triage(run, conf, scope, scan_path, known, busy, quiet=not fresh)
    sorted_ = _sorted_findings(conf, result, fresh, known)
    summary = []   # for the board: one line per finding, without details in a public repository

    for f in sorted_["dismissed"]:
        remember(ctx, f["fingerprints"], state="false_positive", title=None if public else f["title"],
                 reason=None if public else redact(f.get("reason") or "")[:300])
        summary.append({"title": None if public else f["title"], "severity": f["severity"], "state": "false_positive"})
    for f in sorted_["known"]:
        summary.append({"title": None if public else f["title"], "severity": f["severity"], "state": "known"})
    for f in sorted_["unfixable"]:
        filed = report_unfixable(run, f, public)
        remember(ctx, f["fingerprints"], title=None if public else f["title"], **filed)
        summary.append({"title": None if public else f["title"], "severity": f["severity"], **filed})

    opened, failed = [], []
    groups = sorted_["groups"]
    for slug, group in groups[: max(0, int(conf["max_prs"]))]:
        deps = slug == "dependencies"
        purpose = (f"Fix these security findings and nothing else, with a regression test where the project has tests "
                   f"for that code:\n\n{_group_text(group)}")
        entry = maintenance.change(
            run, slug, fixer(conf, scope, scan_path, group, slug), describe(ctx, group, scope),
            merge=conf["merge_dependencies"] if deps else conf["merge"], avoid=busy,
            check_rounds=int(conf["check_rounds"]), sensitive=True, purpose=purpose)
        state = entry["outcome"]
        if state == "opened":
            opened.append(entry)
            remember(ctx, [fp for f in group for fp in f["fingerprints"]], state="pr", number=entry["number"],
                     url=entry["pr"], title=group[0]["title"])
        elif state == "failed":
            failed.append(entry)
        for f in group:
            summary.append({"title": f["title"], "severity": f["severity"], "state": state, "url": entry.get("pr")})
    for slug, group in groups[max(0, int(conf["max_prs"])):]:
        maintenance.note(run, f"{slug}: waits for the next run (max_prs {conf['max_prs']})")

    outcome = "opened" if opened else "failed" if failed else "nothing"
    detail = f"{len(opened)} PR, {len(sorted_['unfixable'])} reported, {len(sorted_['dismissed'])} dismissed, " \
             f"{len(sorted_['known'])} known; scanners: {', '.join(ran) or 'none'}"
    return maintenance.finish(run, outcome, detail, findings=summary, summary=None if public else redact(str(result.get("summary") or ""))[:600])


# ---- the entry points ----------------------------------------------------------------------------------------------

def pr_scope(ctx: Ctx, pr: dict, files: list[str]) -> dict:
    sha = pr.get("merge_commit_sha") or ""
    parent = gitops.git(ctx.repo, "rev-parse", f"{sha}^1", check=False).strip() if sha else ""
    return {"kind": "pr", "pr": int(pr["number"]), "title": pr.get("title") or "", "sha": sha, "parent": parent,
            "files": files}


def run_after_merge(ctx: Ctx, number: int, trigger: str) -> str:
    """The run for one merged pull request: from the project's factory.yml, or started by the sweep. Returns what
    happened in a few words."""
    from . import pragent
    conf = settings(ctx.cfg)
    if not conf["enabled"] or not conf["after_each_merge"]:
        return "off"
    rec = merge_record(ctx, number)
    if rec.get("state") in DONE:
        return f"already {rec['state']}"
    pr = ctx.host.pull(number) if hasattr(ctx.host, "pull") else None
    if not pr or not pr.get("merged_at"):
        return "not merged"
    files = ctx.host.pr_files(number)
    why = skip_reason(conf, pr, files, ctx.cfg["delivery"]["branch_prefix"])
    if why:
        set_merge(ctx, number, state="skipped", why=why, sha=pr.get("merge_commit_sha"))
        ctx.store.save(f"maint security: PR #{number} skipped")
        return f"skipped: {why}"
    no_money = pragent.budget_reason(ctx)
    if no_money:   # nothing recorded: the sweep's catch-up starts it once there is money
        return f"budget: {no_money}"
    set_merge(ctx, number, state="running", sha=pr.get("merge_commit_sha"))
    record = run_scope(ctx, pr_scope(ctx, pr, files), trigger)
    set_merge(ctx, number, state="failed" if record["outcome"] == "failed" else "done", run=record["run"],
              outcome=record["outcome"], prs=[c["pr"] for c in record["changes"] if c.get("pr")])
    ctx.store.save(f"maint security: PR #{number} {record['outcome']}")
    return f"{record['outcome']}: {record.get('detail') or ''}, {float(record.get('spent_usd') or 0):.2f} $"


def run_full(ctx: Ctx, trigger: str) -> str:
    conf = settings(ctx.cfg)
    if not conf["enabled"]:
        return "off"
    record = run_scope(ctx, {"kind": "full", "files": []}, trigger)
    return f"{record['outcome']}: {record.get('detail') or ''}, {float(record.get('spent_usd') or 0):.2f} $"


def tick(ctx: Ctx, decisions: list, run_now=None) -> str:
    """The sweep's part: catch up on merges after the marker that have no run, and the full scan when it is due.
    Starts at most max_runs_per_sweep runs (each as a run of factory.yml, or inline with run_now)."""
    from . import pragent
    conf = settings(ctx.cfg)
    if not conf["enabled"]:
        return "off"
    said, started = [], 0
    limit = int(conf["max_runs_per_sweep"])
    head = gitops.git(ctx.repo, "rev-parse", ctx.base_ref, check=False).strip()
    mark = marker(ctx)
    no_money = pragent.budget_reason(ctx)
    if conf["after_each_merge"] and head:
        if not mark.get("scanned"):
            # The first look: the station starts from here. The history before it is the full scan's.
            mark = set_marker(ctx, scanned=head, since=_iso())
            said.append(f"Marke gesetzt auf {head[:8]}")
        elif mark["scanned"] != head:
            commits = gitops.git(ctx.repo, "rev-list", "--first-parent", "--reverse", f"{mark['scanned']}..{head}",
                                 check=False).split()[-200:]
            pulls = {p.get("merge_commit_sha"): p for p in ctx.host.merged_pulls(ctx.base_branch or "main")} \
                if commits and hasattr(ctx.host, "merged_pulls") else {}
            advance, blocked = mark["scanned"], False
            for sha in commits:
                pr = pulls.get(sha)
                if pr is None:   # a push without a pull request, or one older than GitHub's list: the full scan's
                    if not blocked:
                        advance = sha
                    continue
                number = int(pr["number"])
                rec = merge_record(ctx, number)
                if rec.get("state") in DONE:
                    if not blocked:
                        advance = sha
                    continue
                age = _now() - (_ts(rec.get("ts")) or _now())
                if rec.get("state") in ("running", "requested") and age < timedelta(minutes=RUNNING_MINUTES):
                    blocked = True   # its run is on its way
                    continue
                why = skip_reason(conf, pr, ctx.host.pr_files(number), ctx.cfg["delivery"]["branch_prefix"])
                if why:
                    set_merge(ctx, number, state="skipped", why=why, sha=sha)
                    if not blocked:
                        advance = sha
                    decisions.append({"ticket": number, "action": "maint", "station": NAME, "url": pr.get("html_url"),
                                      "why": f"Sicherheit: PR #{number} übersprungen ({why})"})
                    continue
                blocked = True
                if no_money or started >= limit:
                    continue
                set_merge(ctx, number, state="requested", sha=sha)
                how = maintenance.dispatch(ctx, f"{NAME}:pr:{number}", run_now)
                started += 1
                decisions.append({"ticket": number, "action": "maint", "station": NAME, "url": pr.get("html_url"),
                                  "why": f"Sicherheit: PR #{number} nachgeholt ({how})"})
            if advance != mark["scanned"]:
                mark = set_marker(ctx, scanned=advance)
            said.append(f"geprüft bis {advance[:8]}" + (f", {started} Lauf gestartet" if started else ""))
    period = every(conf["every"])
    last = _ts(mark.get("full_at"))
    if period and (last is None or _now() - last >= period):
        if no_money:
            said.append("Vollscan wartet auf das Tagesbudget")
        elif started < limit:
            mark = set_marker(ctx, full_at=_iso())
            how = maintenance.dispatch(ctx, f"{NAME}:full", run_now)
            started += 1
            decisions.append({"ticket": 0, "action": "maint", "station": NAME,
                              "why": f"Sicherheit: wöchentlicher Vollscan ({how})"})
            said.append("Vollscan gestartet")
    if no_money and started == 0:
        said.append(f"wartet: {no_money}")
    ctx.store.save("maint security: sweep")
    return ", ".join(said) or "nichts zu tun"
