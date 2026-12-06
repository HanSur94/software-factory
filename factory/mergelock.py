"""One merge at a time per base branch.

Before an automatic merge the factory brings the base branch into the ticket branch and runs the checks again
(deliver._freshen). Two tickets that finish at about the same time could still both do that against the same base
and then merge one after the other: each was green alone, together they break the base. So everything between
"bring in the base" and "merged" happens while the ticket holds the lock of its base branch, and the second
ticket takes in the base only after the first one is merged.

The lock is a ref on the remote: `refs/factory/merge-lock/<base>`. It points at a commit without files whose
message says who holds it and since when. A ref can be created only once (the push is refused when it exists),
so taking the lock is one atomic step on the server and needs no database. A ref outside refs/heads starts no
workflow and shows on no page. A run without a remote (local runs, tests) uses a file next to the tickets.

A lock nobody released (the run died) is broken after delivery.merge_lock.stale_minutes. When the remote refuses
such refs altogether, the factory merges without a lock, as it did before, and says so.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import events, i18n
from .gitops import _run, git, git_net, git_net_try

PREFIX = "refs/factory/merge-lock/"
POLL_SECONDS = 15.0


@dataclass
class Lock:
    base: str
    ref: str | None = None      # on the remote; None: a file, or no lock at all
    sha: str | None = None      # the lock's own commit
    path: Path | None = None    # the file of a run without a remote
    held: bool = True           # False: there was no way to lock, the merge goes on without one


def settings(cfg: dict) -> dict:
    raw = (cfg.get("delivery") or {}).get("merge_lock")
    raw = {} if raw is None else ({"enabled": bool(raw)} if isinstance(raw, bool) else dict(raw))
    return {"enabled": raw.get("enabled", True), "wait_minutes": float(raw.get("wait_minutes", 20)),
            "stale_minutes": float(raw.get("stale_minutes", 90))}


def slug(base: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", base or "base").strip("-.") or "base"


def _age_minutes(ts: str | None) -> float:
    try:
        when = datetime.strptime(ts or "", "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return float("inf")   # a lock that does not say since when is not kept for ever
    return (datetime.now(timezone.utc) - when).total_seconds() / 60


def _info(ctx) -> dict:
    # The nonce makes every lock its own commit: pushing a commit the ref already points at is no refusal.
    return {"ticket": ctx.ticket, "at": events.now(), "run": os.environ.get("GITHUB_RUN_ID", ""),
            "nonce": secrets.token_hex(4)}


# ---- on the remote -------------------------------------------------------------------

def _remote_sha(repo: Path, ref: str) -> str | None:
    out = git_net(repo, "ls-remote", "origin", ref, check=False)
    return out.split()[0] if out else None


def _holder(repo: Path, ref: str, sha: str) -> dict:
    """What the lock's commit says. Empty when it cannot be read (then only its age decides, and that is unknown)."""
    if not git_net_try(repo, "fetch", "--quiet", "origin", sha)[0]:
        git_net_try(repo, "fetch", "--quiet", "origin", ref)   # a server that does not give single commits
    text = git(repo, "log", "-1", "--format=%B", sha, check=False)
    try:
        found = json.loads(text)
        return found if isinstance(found, dict) else {}
    except ValueError:
        return {}


def _commit(repo: Path, info: dict, author: dict) -> str:
    tree = git(repo, "hash-object", "-t", "tree", "-w", os.devnull)   # the empty tree: a commit without files
    env = dict(os.environ)
    env.update(GIT_AUTHOR_NAME=author["name"], GIT_AUTHOR_EMAIL=author["email"],
               GIT_COMMITTER_NAME=author["name"], GIT_COMMITTER_EMAIL=author["email"])
    return _run(["git", "commit-tree", tree, "-m", json.dumps(info)], repo, "commit-tree", True, env).stdout.strip()


def _take_remote(ctx, base: str, stale: float) -> tuple[Lock | None, dict]:
    """(the lock, {}) when taken; (None, who holds it) when someone else has it; (a lock that is not held, {})
    when the remote takes no such ref."""
    repo, ref = ctx.repo, PREFIX + slug(base)
    sha = _commit(repo, _info(ctx), ctx.cfg["delivery"]["author"])
    for _ in range(3):
        ok, error = git_net_try(repo, "push", "--quiet", f"--force-with-lease={ref}:", "origin", f"{sha}:{ref}")
        if ok:
            return Lock(base, ref=ref, sha=sha), {}
        there = _remote_sha(repo, ref)
        if not there:
            print(f"[factory] no merge lock on this remote, merging without one: {error[:200]}", flush=True)
            return Lock(base, held=False), {}
        holder = _holder(repo, ref, there)
        if _age_minutes(holder.get("at")) < stale:
            return None, holder or {"ticket": "?"}
        # Whoever held it is gone. Delete exactly that lock: if another ticket broke it first and holds a new
        # one, the lease fails and the loop finds the new holder.
        print(f"[factory] breaking a merge lock nobody released ({holder or there[:7]})", flush=True)
        git_net_try(repo, "push", "--quiet", f"--force-with-lease={ref}:{there}", "origin", f":{ref}")
    return None, {"ticket": "?"}


# ---- without a remote ----------------------------------------------------------------

def _file(ctx, base: str) -> Path:
    folder = Path(ctx.store.tickets_dir()).parent / "locks"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"merge-{slug(base)}.json"


def _take_file(ctx, base: str, stale: float) -> tuple[Lock | None, dict]:
    path = _file(ctx, base)
    for _ in range(3):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                holder = json.loads(path.read_text() or "{}")
            except (OSError, ValueError):
                holder = {}
            if _age_minutes(holder.get("at")) < stale:
                return None, holder or {"ticket": "?"}
            path.unlink(missing_ok=True)
            continue
        with os.fdopen(fd, "w") as fh:
            fh.write(json.dumps(_info(ctx)))
        return Lock(base, path=path), {}
    return None, {"ticket": "?"}


# ---- for deliver ---------------------------------------------------------------------

def acquire(ctx, base: str, wait_minutes: float | None = None) -> tuple[Lock | None, str]:
    """Take the merge lock of a base branch. Waits up to wait_minutes (the configuration's when None) while another
    ticket holds it. Returns (lock, "") or (None, why not) in the words of the board."""
    conf = settings(ctx.cfg)
    if not conf["enabled"]:
        return Lock(base, held=False), ""
    wait = conf["wait_minutes"] if wait_minutes is None else wait_minutes
    take = _take_remote if getattr(ctx.host, "remote", False) else _take_file
    deadline, said = time.time() + wait * 60, False
    while True:
        try:
            lock, holder = take(ctx, base, conf["stale_minutes"])
        except Exception as exc:   # git missing, no network: the merge is not held back by its own safeguard
            print(f"[factory] merge lock not available, merging without one: {str(exc)[:200]}", flush=True)
            return Lock(base, held=False), ""
        if lock is not None:
            return lock, ""
        if time.time() >= deadline:
            return None, i18n.t(i18n.lang_of(ctx.cfg), "gh.hold.lock", ticket=holder.get("ticket", "?"), base=base)
        if not said:
            said = True
            print(f"[factory] waiting for the merge lock of {base}, held by ticket #{holder.get('ticket', '?')}", flush=True)
        time.sleep(min(POLL_SECONDS, max(0.0, deadline - time.time())))


def release(ctx, lock: Lock | None) -> None:
    """Give the lock back. Only its own: a lock that went stale and was taken by someone else stays."""
    if lock is None or not lock.held:
        return
    try:
        if lock.path is not None:
            lock.path.unlink(missing_ok=True)
        elif lock.ref and lock.sha:
            git_net_try(ctx.repo, "push", "--quiet", f"--force-with-lease={lock.ref}:{lock.sha}", "origin", f":{lock.ref}")
    except Exception as exc:   # the lock goes stale by itself
        print(f"[factory] merge lock not released: {str(exc)[:200]}", flush=True)
    lock.held = False
