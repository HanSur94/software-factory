"""What happens after an automatic merge: watch the base branch, and take the merge back when it turned red.

A ticket's checks, review and judge all ran on its branch. The first run of the project's CI on the base branch
with the merged change is the first time the change is tested where it lives. So an automatic merge writes down
its merge commit, and the orchestrator's sweep looks at the checks of that commit:

- no check at all: GitHub starts no workflow for a merge done with the job token, so the sweep starts the
  workflows of delivery.trigger_workflows on the base branch itself, once;
- still running: wait (and stop waiting after delivery.after_merge.wait_hours: no CI ran on the base);
- green: done;
- red, and the commit before it was not red: this merge broke the base. The factory opens a pull request that
  reverts it (and merges it under auto_merge when nothing else landed since, or once its own checks are green),
  reopens the issue with the label `reverted`, writes the end of the CI log into it, and automatic merges of the
  project pause until a person takes that label away;
- red, but the commit before it was red too: the base was already broken, nothing is reverted.

The same sweep finishes tickets whose pull request went into GitHub's merge queue (deliver._enqueue): GitHub
merges those, and tells nobody.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from . import events, gitops

OPEN = ("pending", "reverting")   # watch states the sweep still looks at


def settings(cfg: dict) -> dict:
    raw = dict((cfg.get("delivery") or {}).get("after_merge") or {})
    return {"watch": raw.get("watch", True), "revert": raw.get("revert", True),
            "pause": raw.get("pause", True), "wait_hours": float(raw.get("wait_hours", 6))}


def _age_hours(ts: str | None) -> float:
    try:
        when = datetime.strptime(ts or "", "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return float("inf")
    return (datetime.now(timezone.utc) - when).total_seconds() / 3600


def note_merge(ctx, url: str | None) -> None:
    """An automatic merge happened: remember its commit, so the sweep can watch the base branch."""
    if not settings(ctx.cfg)["watch"] or not str(url or "").startswith("http"):
        return
    try:
        info = getattr(ctx.host, "pr_info", None)
        sha = (info(url) or {}).get("merge_commit_sha") if info else None
    except Exception as exc:   # the merge stands; without its commit there is nothing to watch
        print(f"[factory] merge commit not read, the base is not watched: {str(exc)[:200]}", flush=True)
        return
    if sha:
        ctx.status["merge_sha"] = sha
        ctx.status["merge_watch"] = {"state": "pending", "since": events.now()}


def paused(ctx) -> str | None:
    """Why the project merges nothing by itself right now, or None. A reverted merge pauses it until a person
    takes the label `reverted` from that ticket (or closes it)."""
    label = (ctx.cfg["human"]["labels"] or {}).get("reverted")
    if not label or not settings(ctx.cfg)["pause"]:
        return None
    try:
        found = [i["number"] for i in ctx.host.open_issues(label)]
    except Exception:   # GitHub did not answer: asked again at the next merge
        return None
    if not found:
        return None
    which = ", ".join(f"#{n}" for n in found[:5])
    return (f"Auto-Merge ist pausiert: der Merge von {which} hat den Basis-Branch rot gemacht und wurde "
            f"zurückgenommen. Das Label `{label}` dort entfernen setzt Auto-Merge fort")


# ---- the sweep -----------------------------------------------------------------------

def sweep(ctx, ticket_ctx, done: dict, decisions: list) -> None:
    """Look at every automatic merge that is still watched, and at every pull request in a merge queue."""
    done.setdefault("reverted", [])
    for d in sorted(Path(ctx.store.tickets_dir()).glob("*")):
        if not (d.is_dir() and d.name.isdigit() and (d / "status.json").exists()):
            continue
        try:
            status = json.loads((d / "status.json").read_text())
        except ValueError:
            continue
        number = int(d.name)
        try:
            if status.get("phase") in ("merged", "reverted") and (status.get("merge_watch") or {}).get("state") in OPEN:
                _watch(ctx, ticket_ctx, number, status, done, decisions)
            elif status.get("phase") == "delivered" and status.get("merge_queued"):
                _queued(ticket_ctx, number, status, done, decisions)
        except Exception as exc:   # one ticket's trouble must not stop the sweep
            print(f"[factory] after-merge watch of #{number} failed: {str(exc)[:300]}", flush=True)


def _settle(t, state: str, **more) -> None:
    t.status["merge_watch"] = {**(t.status.get("merge_watch") or {}), "state": state, **more}


def _watch(ctx, ticket_ctx, number: int, status: dict, done: dict, decisions: list) -> None:
    watch, sha, host = status["merge_watch"], status.get("merge_sha"), ctx.host
    if watch["state"] == "reverting":
        return _follow_revert(ctx, ticket_ctx, number, status, decisions)
    if not sha:
        return
    state = host.checks_state(sha)
    if state == "pending":
        if _age_hours(watch.get("since")) > settings(ctx.cfg)["wait_hours"]:
            t = ticket_ctx(number)
            _settle(t, "unwatched")   # no CI reported on the base in all that time
            t.save("no CI on the base after the merge")
        elif not watch.get("requested") and getattr(host, "check_states", lambda s: None)(sha) == {}:
            t = ticket_ctx(number)
            started = _request_ci(t, t.status.get("base_branch") or host.default_branch())
            _settle(t, "pending", requested=started or ["-"])
            if started:
                t.emit("pipeline", "pipeline", outcome="checks_requested", detail="auf der Basis: " + ", ".join(started))
            t.save("CI on the base requested")
        return
    t = ticket_ctx(number)
    base = t.status.get("base_branch") or host.default_branch()
    if state == "green":
        _settle(t, "green")
        t.emit("pipeline", "pipeline", outcome="base_green", detail=f"{base} {sha[:7]}")
        t.save("base green after the merge")
        return
    parents = list(getattr(host, "commit_parents", lambda s: [])(sha) or [])
    if parents and host.checks_state(parents[0]) == "red":
        _settle(t, "base_was_red")
        t.emit("pipeline", "pipeline", outcome="base_red_before", detail=f"{base} {parents[0][:7]}")
        t.save("base was red before the merge")
        decisions.append({"ticket": number, "action": "left",
                          "why": f"{base} ist rot, war es aber schon vor diesem Merge: nichts zurückgenommen"})
        return
    outcome = took_back(t, sha, base, parents)
    done["reverted"].append(number)
    decisions.append({"ticket": number, "action": "reverted", "why": outcome})


def _request_ci(t, base: str) -> list[str]:
    """Start the project's workflows on the base branch (delivery.trigger_workflows, the same ones the factory
    starts on a ticket's pull request). Returns the ones that started."""
    started = []
    for entry in t.cfg["delivery"].get("trigger_workflows") or []:
        workflow, inputs = (entry, {}) if isinstance(entry, str) else (entry["file"], entry.get("inputs") or {})
        try:
            t.host.run_workflow(workflow, base, inputs)
            started.append(workflow)
        except Exception as exc:   # the merge stands; a CI that did not start is no reason to stop the sweep
            print(f"[factory] {workflow} not started on {base}: {str(exc)[:200]}", flush=True)
    return started


def took_back(t, sha: str, base: str, parents: list[str]) -> str:
    """The merge of ticket t turned the base red: revert it, tell the owner, pause automatic merges.
    Returns what happened, in the words of the board."""
    from . import deliver
    from .agent import redact

    st, host, L, cfg = t.status, t.host, t.label, t.cfg
    failed = getattr(host, "failed_check", lambda s: None)(sha)
    check, run = failed if failed else ("CI", "")
    run_url = host.run_url(run) if run else ""
    log = redact(host.failed_log(run)) if run else ""
    revert_pr, merged, problem = None, False, ""
    if settings(cfg)["revert"]:
        try:
            revert_pr, merged, problem = _revert(t, sha, base, parents, check, run_url)
        except Exception as exc:
            problem = str(exc)[:300]
    else:
        problem = "delivery.after_merge.revert ist aus"
    restored = _restore_branch(t) if len(parents) <= 1 else False

    label = L("reverted") if "reverted" in cfg["human"]["labels"] else None
    st["phase"] = "reverted"
    st["stopped"] = f"Der Merge hat {base} rot gemacht (`{check}`)" + (
        " und wurde zurückgenommen" if merged else ": der Revert wartet als Pull Request" if revert_pr
        else ", ließ sich aber nicht automatisch zurücknehmen")
    st["ci_findings"] = (f"This change was merged into `{base}`, and the project's CI check `{check}` failed there "
                         f"({run_url or 'no run known'}), so the merge was reverted. The end of the log of its failed "
                         f"steps:\n\n```\n{log or '(no log available)'}\n```")
    st["reverted"] = {"sha": sha, "pr": revert_pr, "check": check, "run": run_url, "restored": restored}
    _settle(t, "reverted" if merged or not revert_pr else "reverting", revert_pr=revert_pr)
    if hasattr(host, "reopen_issue"):
        host.reopen_issue()
    host.labels(add=[x for x in (label, L("needs_human")) if x], remove=[L("done"), L("review"), L("running")])
    how = (f"Der Revert ist gemergt: {revert_pr}" if merged else
           f"Der Revert wartet als Pull Request: {revert_pr}" if revert_pr else
           f"Der Merge ließ sich nicht automatisch zurücknehmen ({problem}). Bitte `{sha[:7]}` von Hand zurücknehmen.")
    again = (f"Das Label `{L('go')}` schickt das Ticket mit diesem Log zur Nacharbeit; der alte Branch ist wieder da."
             if restored else "Für einen neuen Versuch bitte ein neues Ticket anlegen oder den Stand von Hand nachbessern.")
    resume = (f"Solange dieses Issue das Label `{label}` trägt, merged die Factory in diesem Projekt nichts mehr "
              f"von selbst. Label entfernen (oder das Ticket neu starten) setzt Auto-Merge fort." if label else "")
    st["stopped_at"] = host.comment(
        f"**Merge zurückgenommen:** Nach dem automatischen Merge ({st.get('pr') or sha[:7]}) ist der Check `{check}` "
        f"auf `{base}` rot{': ' + run_url if run_url else ''}.\n\n{how}\n\n{resume}\n\n{again}"
        + (f"\n\nDas Ende des Logs:\n\n```\n{log[-6000:]}\n```" if log else ""))
    t.emit("ci", "verdict", outcome="fail", detail=f"{check} auf {base} {run_url}".strip())
    t.emit("pipeline", "pipeline", outcome="reverted", detail=(revert_pr or problem or sha[:7])[:300])
    t.save("merge reverted")
    if not merged:
        return f"{base} ist nach dem Merge rot ({check}): " + (
            f"Revert offen ({revert_pr}), Auto-Merge pausiert" if revert_pr else f"nicht zurückgenommen ({problem})")
    deliver._wake_orchestrator(t)   # the base moved again: other pull requests are behind it now
    return f"{base} war nach dem Merge rot ({check}): zurückgenommen, Auto-Merge pausiert"


def _revert(t, sha: str, base: str, parents: list[str], check: str, run_url: str) -> tuple[str | None, bool, str]:
    """Open the pull request that reverts the merge. Returns (its URL, whether it is merged, what went wrong)."""
    from . import deliver

    st, host, cfg, repo = t.status, t.host, t.cfg, t.repo
    author = cfg["delivery"]["author"]
    start = base
    if host.remote:
        gitops.git_net(repo, "fetch", "--quiet", "origin", f"+refs/heads/{base}:refs/remotes/origin/{base}")
        start = f"origin/{base}"
    branch = f"{cfg['delivery']['branch_prefix']}revert-{t.ticket}"
    wt = Path(t.workdir) / f"revert-{t.ticket}"
    gitops.git(repo, "worktree", "prune")
    if wt.exists():
        gitops.git(repo, "worktree", "remove", "--force", str(wt), check=False)
    gitops.git(repo, "worktree", "add", "--quiet", "-B", branch, str(wt), start)
    try:
        message = (f"Revert: {st.get('pr') or sha[:7]}\n\nThe check `{check}` failed on {base} after this merge"
                   f"{' (' + run_url + ')' if run_url else ''}.\n\nTicket: #{t.ticket}")
        if not gitops.revert(wt, sha, author, message, mainline=len(parents) > 1):
            return None, False, "der Revert hat einen Konflikt mit neueren Commits"
        untouched = gitops.git(wt, "rev-parse", "HEAD~1") == sha   # nothing landed on the base since the merge
        host.push(wt, branch)
    finally:
        gitops.git(repo, "worktree", "remove", "--force", str(wt), check=False)
    body = (f"Nimmt den automatischen Merge von #{t.ticket} zurück ({st.get('pr') or sha[:7]}).\n\n"
            f"Nach dem Merge ist der Check `{check}` auf `{base}` rot{': ' + run_url if run_url else ''}.\n\n"
            "Erstellt von der Software Factory.")
    url = host.open_pr(branch, base, f"Revert: Ticket #{t.ticket} hat {base} rot gemacht", body)
    if not (cfg["delivery"].get("auto_merge") and getattr(host, "can_merge", False)):
        return url, False, ""
    if untouched:
        # The revert gives back exactly the tree the base had before the merge: no need to wait for its checks.
        method = (cfg["delivery"].get("auto_merge_rules") or {}).get("method", "squash")
        if host.merge_pr(url, branch, method) is None:
            return url, True, ""
    deliver._start_project_checks(t, branch)   # GitHub wants checks first, or more landed: the sweep merges it
    return url, False, ""


def _restore_branch(t) -> bool:
    """The ticket's branch was deleted with the merge. A squash or rebase merge left its commits only under the
    pull request: bring the branch back, so a restart can rework the same change."""
    st, host = t.status, t.host
    number = str(st.get("pr") or "").rstrip("/").rsplit("/", 1)[-1]
    if not (host.remote and number.isdigit() and st.get("branch")):
        return False
    ok, _ = gitops.git_net_try(t.repo, "fetch", "--quiet", "origin", f"refs/pull/{number}/head")
    if not ok:
        return False
    head = gitops.git(t.repo, "rev-parse", "FETCH_HEAD", check=False)
    return bool(head) and gitops.git_net_try(t.repo, "push", "--quiet", "origin", f"{head}:refs/heads/{st['branch']}")[0]


def _follow_revert(ctx, ticket_ctx, number: int, status: dict, decisions: list) -> None:
    """A revert that could not be merged at once: merge it when its checks are green."""
    host, url = ctx.host, (status.get("merge_watch") or {}).get("revert_pr")
    if not str(url or "").startswith("http"):
        return
    pr = host.pull_request(url)
    if pr is None:   # merged or closed, by the factory or by a person: either way it is decided
        t = ticket_ctx(number)
        _settle(t, "reverted")
        t.save("revert decided")
        return
    if not (ctx.cfg["delivery"].get("auto_merge") and getattr(host, "can_merge", False)):
        return
    if pr.get("conflict") or host.checks_state(pr.get("head")) != "green":
        return
    t = ticket_ctx(number)
    method = (t.cfg["delivery"].get("auto_merge_rules") or {}).get("method", "squash")
    branch = f"{t.cfg['delivery']['branch_prefix']}revert-{number}"
    if host.merge_pr(url, branch, method) is None:
        _settle(t, "reverted")
        t.emit("pipeline", "pipeline", outcome="revert_merged", detail=url)
        t.save("revert merged")
        decisions.append({"ticket": number, "action": "reverted", "why": f"Revert gemergt, seine Checks sind grün ({url})"})


def _queued(ticket_ctx, number: int, status: dict, done: dict, decisions: list) -> None:
    """A pull request in GitHub's merge queue: GitHub merges it, or gives it back."""
    from . import deliver

    t = ticket_ctx(number)
    state = getattr(t.host, "pr_state", lambda url: None)(status["pr"])
    if not state:
        return
    if state.get("merged"):
        deliver.queue_merged(t)
        done["ci"].append((number, "merged"))
        decisions.append({"ticket": number, "action": "ci", "why": "von GitHubs Merge-Queue gemergt"})
    elif not state.get("queued"):
        # Out of the queue without a merge: its checks failed there, or someone took it out. Not put back in a
        # loop: it stays for the owner.
        t.status["merge_queued"] = None
        deliver._hold(t, ["die Merge-Queue hat den Pull Request ohne Merge zurückgegeben"], waiting=False)
        t.save("back from the merge queue")
        decisions.append({"ticket": number, "action": "left",
                          "why": "die Merge-Queue hat den Pull Request zurückgegeben: bleibt für dich"})
