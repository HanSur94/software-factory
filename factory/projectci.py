"""Does a project run CI on its pull requests?

A project without any waits for checks that never come, or is merged on the factory's own checks alone, and
nobody is told which. The factory finds out once per run and says so: in the pull request, in the closing
report, on the board, and as a rule of its own for the automatic merge (delivery.auto_merge_rules.allow_without_ci).
"""
from __future__ import annotations

import re

import yaml

from .config import ROOT

NONE = "keine CI auf Pull Requests: es gelten nur die Prüfungen der Factory"
# Events of a pull request on which a workflow tests it. `closed` alone (the factory's own caller workflow uses
# it to hear of a merge) tests nothing.
TESTING = {"opened", "synchronize", "reopened", "ready_for_review"}
# A job that calls one of the factory's own workflows from another repository: `uses: owner/repo/.github/workflows/x.yml@ref`.
CALL = re.compile(r"^(?!\.)[^@]*/\.github/workflows/([^/@]+)@")


def _own_workflows() -> set[str]:
    return {p.name for p in (ROOT / ".github" / "workflows").glob("*.y*ml")}


def _only_calls_the_factory(jobs) -> bool:
    """The project's caller workflow (templates/product) starts on pull requests too: for the PR agent and to hear
    of a merge. It tests nothing of the project, so it is no CI."""
    if not isinstance(jobs, dict) or not jobs:
        return False   # cannot tell: better to count a workflow too many than to call a project untested
    own = _own_workflows()
    for job in jobs.values():
        called = CALL.match(str(job.get("uses") or "")) if isinstance(job, dict) else None
        if not called or called.group(1) not in own:
            return False
    return True


def runs_on_pull_requests(text: str) -> bool:
    """True when GitHub starts this workflow file for a pull request that is opened or updated, and it does more
    than call the factory."""
    try:
        data = yaml.safe_load(text or "")
    except yaml.YAMLError:
        return False
    if not isinstance(data, dict):
        return False
    on = data.get("on", data.get(True))   # YAML reads the bare key `on` as the boolean true
    if isinstance(on, str):
        on = {on: None}
    elif isinstance(on, list):
        on = {name: None for name in on}
    if not isinstance(on, dict):
        return False
    for event in ("pull_request", "pull_request_target"):
        if event not in on:
            continue
        types = (on[event] or {}).get("types") if isinstance(on[event], dict) else None
        if types is None or TESTING & set([types] if isinstance(types, str) else types):
            return not _only_calls_the_factory(data.get("jobs"))
    return False


def workflows(files: dict[str, str]) -> list[str]:
    """The workflow files (name -> text) that test pull requests, by name."""
    return sorted(name for name, text in files.items() if runs_on_pull_requests(text))


def known(ctx) -> bool | None:
    """True: the project has CI on its pull requests; False: it has none; None: it could not be found out (then
    everything behaves as it did before the factory asked). Workflows the factory starts itself on the ticket
    branch (delivery.trigger_workflows) count as CI."""
    if ctx.cfg["delivery"].get("trigger_workflows"):
        return True
    look = getattr(ctx.host, "pr_ci", None)
    if look is None:
        return None
    try:
        found = look(ctx.status.get("base_branch") or ctx.base_branch)
    except Exception as exc:   # asking must never stop a delivery
        print(f"[factory] could not find out whether the project has CI: {str(exc)[:200]}", flush=True)
        return None
    return None if found is None else bool(found)
