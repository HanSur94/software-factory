"""The closing report: once a ticket's pull request is merged, the issue says what was done and how it was proved.

Posted once (status summary_posted), on either way a ticket ends merged: the factory merged it itself
(deliver._merge) or the owner merged the pull request (deliver.human_outcome). Switched by
delivery.closing_summary. It never stops anything: a report that cannot be written is a line in the log.
"""
from __future__ import annotations

from datetime import datetime, timezone

from . import contracts, events, evidence, floormap, machine

LIMIT = 60000   # GitHub takes 65 536 characters in a comment


def _read(ctx):
    run = ctx.run_dir
    ticket = contracts.read_json(run / "ticket.json", "ticket") if (run / "ticket.json").exists() else {}
    plan = contracts.read_frontmatter(run / "plan.md", "plan")[0] if (run / "plan.md").exists() else {}
    review = contracts.read_frontmatter(run / "review.md", "review")[0] if (run / "review.md").exists() else None
    verdict = contracts.read_json(run / "verdict.json", "verdict") if (run / "verdict.json").exists() else None
    return ticket, plan, review, verdict, events.read(run)


def _mode(ctx, station: str) -> str:
    return ctx.t("gh.sum.mode." + ctx.mode(station))


def proof_rows(ctx, verdict: dict | None, review: dict | None, evs: list[dict], each_check: bool = False) -> list[str]:
    """The stations' results as a table. each_check: one row per check of the last round, with its time."""
    def last(station: str, kind: str = "verdict") -> dict | None:
        found = [e for e in evs if e["station"] == station and e["kind"] == kind]
        return found[-1] if found else None

    t, gate = ctx.t, ctx.t("gh.sum.mode.gate")
    passed = {True: t("gh.sum.passed"), False: t("gh.sum.failed")}
    rows = [t("gh.sum.table.head"), "|---|---|---|"]
    e = last("checks")
    checks = {}
    for c in (x for x in evs if x["station"] == "checks" and x["kind"] == "check"):
        checks[c.get("detail") or "?"] = c          # the last run of each check
    if each_check and checks:
        for name, c in checks.items():
            took = f" ({_dur(c.get('duration_s'))})" if c.get("duration_s") else ""
            rows.append(f"| Check `{name}` | {gate} | {passed[c['outcome'] == 'pass']}{took} |")
    else:
        rows.append(f"| Checks | {gate} | {passed[bool(e and e['outcome'] == 'pass')]} |")
    e = last("plan_check")
    if e:
        rows.append(f"| {t('gh.sum.label.plan_check')} | {_mode(ctx, 'plan_check')} | {e['outcome']} ({e.get('detail', '')}) |")
    if review:
        result = t("gh.sum.review.approved") if review["verdict"] == "approve" else t("gh.sum.review.changes")
        said = t("gh.sum.review", result=result, blocking=len(review["blocking"]), minor=len(review["minor"]))
        rows.append(f"| Review | {_mode(ctx, 'review')} | {said} |")
    if verdict is None or verdict.get("passed") is None:
        note = (verdict or {}).get("notes") or t("gh.sum.judge.not_run")
        rows.append(f"| {t('gh.sum.label.judge')} | {_mode(ctx, 'judge')} | {t('gh.sum.judge.none', note=note)} |")
    else:
        said = t("gh.sum.judge", passed=verdict["scenarios_passed"], total=verdict["scenarios_total"],
                 threshold=f"{verdict['threshold']:.2f}", result=passed[bool(verdict["passed"])])
        rows.append(f"| {t('gh.sum.label.judge')} | {_mode(ctx, 'judge')} | {said} |")
    e = last("ci")
    if e:
        colour = t("gh.sum.ci.green") if e["outcome"] == "pass" else t("gh.sum.ci.red")
        rows.append(f"| {t('gh.sum.label.ci')} | {gate} | {colour}: {e.get('detail', '')} |")
    elif ctx.status.get("project_ci") == "none":
        rows.append(f"| {t('gh.sum.label.ci')} | – | {t('gh.sum.ci.none')} |")   # in German the words of projectci.NONE
    return rows


def _dur(seconds) -> str:
    s = round(float(seconds or 0))
    if s < 90:
        return f"{s} s"
    m = round(s / 60)
    return f"{m} min" if m < 90 else f"{m // 60} h {m % 60} min"


def _tokens(ctx, n: int) -> str:
    if n >= 1e6:
        return ctx.t("gh.sum.tokens.million", n=n / 1e6)
    return ctx.t("gh.sum.tokens.thousand", n=round(n / 1e3)) if n >= 1e3 else str(n)


def _effort(ctx, evs: list[dict]) -> str:
    runs = [e for e in evs if e["kind"] == "agent"]
    tokens = sum(sum(int(v or 0) for v in (e.get("tokens") or {}).values()) for e in runs)
    for e in evs:   # the judge's runs stay in its job; its verdict event carries their tokens
        if e["station"] == "judge" and e["kind"] == "verdict":
            tokens += sum(int(v or 0) for v in (e.get("tokens") or {}).values())
    st = ctx.status
    t = ctx.t
    parts = [t("gh.sum.effort.tokens", n=_tokens(ctx, tokens)) if tokens else "", t("gh.sum.effort.runs", n=len(runs)),
             t("gh.sum.effort.rework", n=st.get("rework_rounds", 0)) if st.get("rework_rounds") else "",
             t("gh.sum.effort.round", n=st["round"]) if st.get("round", 1) > 1 else ""]
    if evs:
        try:
            start = datetime.fromisoformat(evs[0]["ts"].replace("Z", "+00:00"))
            parts.append(t("gh.sum.effort.took", time=_dur((datetime.now(timezone.utc) - start).total_seconds())))
        except (KeyError, ValueError):
            pass
    used = [e for e in evs if e["kind"] == "pipeline" and e.get("outcome") == "resources"]
    if used:   # each work job measured itself (factory/machine.py)
        parts.append(t("gh.sum.effort.machine", text=machine.describe({
            "cpu_min": round(sum(float(e.get("cpu_min") or 0) for e in used), 1),
            "peak_gb": max(float(e.get("peak_gb") or 0) for e in used),
            "heavy_peak": max(int(e.get("heavy_peak") or 0) for e in used)}, ctx.lang)))
    if (ctx.cfg.get("board") or {}).get("show_cost"):
        parts.append(t("gh.sum.effort.cost", usd=f"{st.get('spent_usd', 0.0):.2f}"))
    return t("gh.sum.effort.sep").join(p for p in parts if p)


def _notes(ctx) -> list[str]:
    """What the implementer wrote down about its work: what it did, what it could not check."""
    out = []
    for path in sorted(ctx.run_dir.glob("notes-*.md")):
        text = path.read_text(errors="replace").strip()
        if text:
            out += [f"**{path.stem.removeprefix('notes-')}**", "", text[:1500] + (" …" if len(text) > 1500 else ""), ""]
    if not out:
        return []
    return [f"<details><summary>{ctx.t('gh.sum.notes')}</summary>", "", *out, "</details>", ""]


def closing(ctx, how: str, pr: dict | None = None) -> str:
    """how: "factory" (merged itself) or "human" (the owner merged the pull request)."""
    from .deliver import assumptions

    ticket, plan, review, verdict, evs = _read(ctx)
    st, pr = ctx.status, pr or {}
    url = st.get("pr") or ""
    t = ctx.t
    who = t("gh.sum.who.factory") if how == "factory" else t("gh.sum.who.human")
    if url.startswith("http"):
        done = t("gh.sum.done.pr", number=url.rstrip("/").rsplit("/", 1)[-1], url=url, who=who)
    else:   # a local run has a branch, not a pull request
        done = t("gh.sum.done", who=who) + (f" ({url})" if url else "")
    head = [t("gh.sum.title"), "", done]
    if pr.get("merge_commit_sha"):
        head[-1] += t("gh.sum.commit", sha=pr["merge_commit_sha"][:7])
    if pr.get("changed_files") is not None:
        head += ["", t("gh.sum.size", files=pr["changed_files"], added=pr.get("additions", 0), deleted=pr.get("deletions", 0))]
    parts = head + [""]
    if ticket.get("mandate"):
        parts += [t("gh.pr.mandate", text=ticket["mandate"]), ""]
    if ticket.get("acceptance"):
        judged = verdict and verdict.get("passed")
        parts += [t("gh.sum.acceptance"), "", *[f"- {a}" for a in ticket["acceptance"]], ""]
        if judged:
            parts += [t("gh.sum.judged", passed=verdict["scenarios_passed"], total=verdict["scenarios_total"]), ""]
    if plan:
        done = set(st.get("done_tasks") or [])
        parts += [t("gh.sum.built"), "", plan.get("summary", ""), "",
                  *[f"- {'✓' if t['id'] in done else '○'} **{t['id']}** {t['title']}" for t in plan.get("tasks") or []], ""]
    parts += [t("gh.sum.proofs"), "", *proof_rows(ctx, verdict, review, evs, each_check=True), ""]
    pictures = evidence.pr_section(ctx)
    if pictures:
        parts += [t("gh.sum.pictures"), *pictures[2:]]   # without its own heading line
    parts += floormap.section(ctx.run_dir, t("gh.sum.map"), lang=ctx.lang)
    if st.get("notes"):
        parts += [f"**{t('gh.pr.notes')}**", *[f"- {i}" for i in st["notes"]], ""]
    folded = [(t("gh.sum.assumptions"), assumptions(ticket, plan)),
              (t("gh.pr.review.minor"), [f["text"] for f in (review or {}).get("minor") or []])]
    for title, items in folded:   # worth reading once, but they would bury the proofs
        if items:
            parts += [f"<details><summary>{title} ({len(items)})</summary>", "", *[f"- {i}" for i in items], "", "</details>", ""]
    parts += _notes(ctx)
    parts += [t("gh.sum.effort", text=_effort(ctx, evs))]
    repo = getattr(ctx.host, "repo", None)
    if repo:
        branch = ctx.cfg["storage"]["branch"]
        parts += ["", t("gh.sum.logs", link=f"[`{branch}/tickets/{ctx.ticket}`]"
                                               f"(https://github.com/{repo}/tree/{branch}/tickets/{ctx.ticket})")]
    text = "\n".join(parts)
    return text if len(text) <= LIMIT else text[:LIMIT] + "\n\n" + t("gh.sum.cut")


def post(ctx, how: str) -> bool:
    """Write the closing report on the issue, once."""
    try:
        st = ctx.status
        if not (ctx.cfg.get("delivery") or {}).get("closing_summary", True) or st.get("summary_posted"):
            return False
        info = getattr(ctx.host, "pr_info", None)
        pr = info(st["pr"]) if info and st.get("pr") else {}
        ctx.host.comment(closing(ctx, how, pr))
        st["summary_posted"] = events.now()
        return True
    except Exception as exc:   # the merge stands; the report is a help, not a step that may fail it
        print(f"[factory] closing report not written: {exc}", flush=True)
        return False
