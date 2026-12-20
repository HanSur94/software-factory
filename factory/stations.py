"""Agent stations. Each gets a fresh context, a prompt, and one contract file to write."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from . import contracts, design as designs, events, evidence, fake, gitops, plugins, quality, tools
from . import harness as harnesses
from .agent import AgentResult, redact, run_agent, runtime_info
from .config import ROOT, fake_agent
from .context import Ctx
from .contracts import ContractError


class StationError(RuntimeError):
    def __init__(self, station: str, detail: str):
        super().__init__(f"{station}: {detail}")
        self.station, self.detail = station, detail


class BudgetExceeded(RuntimeError):
    pass


_PLACEHOLDER = re.compile(r"\{\{(\w+)\}\}")


def _fill(text: str, values: dict) -> str:
    missing = sorted(set(_PLACEHOLDER.findall(text)) - set(values))
    if missing:
        raise KeyError(f"prompt needs values for: {', '.join(missing)}")
    # One pass, so that text taken from an issue is never scanned for placeholders.
    return _PLACEHOLDER.sub(lambda m: str(values[m.group(1)]), text)


def commands_note(ctx: Ctx, rc: dict, extra: list[str] = ()) -> str:
    """Without a sandbox the agent may start only some programs; everything else is refused. Agents that did not
    know concluded that a tool was broken ("the Unity editor could not be started") when it was only not allowed,
    and an available one (tools/ci/unity.sh) went unused."""
    if os.environ.get("FACTORY_SANDBOXED") == "1":
        return ""
    from .harness.claude import READ_ONLY_COMMANDS
    allowed = list(READ_ONLY_COMMANDS)
    if rc.get("tools", "read") in ("write", "run"):
        allowed += list(ctx.profile.get("agent_commands") or [])
    allowed += [c for c in extra if c]
    return ("\n## Programs you can start here\n\n"
            "This run has no sandbox. Besides reading and editing files, only these commands run; any other is "
            "refused. A refused command means not allowed, not broken: use one of these instead.\n\n"
            + "\n".join(f"- `{c}`" for c in allowed) + "\n")


def prompt_text(template: str, prompts: dict | None = None) -> str:
    """A station's prompt: the text set on the settings page (config `prompts`, keyed by the file), else the file."""
    own = (prompts or {}).get(template)
    return own if isinstance(own, str) and own.strip() else (ROOT / template).read_text()


def render(template: str, values: dict, prompts: dict | None = None) -> str:
    return _fill(prompt_text(template, prompts).rstrip() + "\n\n" + prompt_text(COMMON, prompts), values)


COMMON = "stations/_common.md"
CHECKLIST = "stations/_review-checklist.md"   # what the reviewer looks for; the implementer's self-review uses it too


def _bullets(items) -> str:
    return "\n".join(f"- {item}" for item in items) or "- (none)"


def _log_dir(ctx: Ctx) -> Path:
    log_dir = ctx.log_dir or ctx.run_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir


def _log(ctx: Ctx, station: str, result: AgentResult, n: int) -> None:
    log_dir = _log_dir(ctx)
    state = "ok" if result.ok else f"error: {result.error}"
    (log_dir / f"{n:02d}-{station}.md").write_text(
        f"model: {result.model}\ncost_usd: {result.cost_usd:.4f}\nduration_s: {result.duration_s:.0f}\n"
        f"state: {state}\n\n{redact(result.text[:6000])}\n")


def skills_note(rc: dict, usable: list[str], h) -> str:
    """The prompt's part about the station's skills. A skill with a condition (roles.<role>.skill_when) is
    loaded only when the run reaches it, since every skill read costs context; one without is always used."""
    if not usable:
        return ""
    when = {k: v for k, v in (rc.get("skill_when") or {}).items() if k in usable and v}
    return ("\n## Skills for this station\n\n"
            + "\n".join(f"- {s}: {when[s]}" if s in when else f"- {s}" for s in usable) + "\n\n"
            + h.skill_instruction(bool(when)))


def station_skills(ctx: Ctx, rc: dict, sensitive: bool = False) -> tuple[list[str], list[str], list[str]]:
    """What a role gets from the skill packs: the packs to load, the skills to offer, the pack scripts it may start.

    A pack that is switched off or was not fetched drops out, and with it its skills. A pack's scripts (a skill
    that searches its design data) go only to roles that may write: such a script can save files, and a read-only
    role works from the skill's texts."""
    loaded = [n for n in plugins.needed_by(rc)
              if plugins.available(ctx.cfg, ctx.workdir, n) and not plugins.is_reference(ctx.cfg, n)]
    skills = list(rc.get("skills") or []) + (list(rc.get("sensitive_skills") or []) if sensitive else [])
    usable = [s for s in skills if ":" not in s or s.split(":", 1)[0] in loaded]
    scripts = plugins.commands(ctx.cfg, ctx.workdir, loaded) if rc.get("tools", "read") in ("write", "run") else []
    return loaded, usable, scripts


def references_note(found: list[tuple[str, Path, str]]) -> str:
    """The prompt's part about the reference folders of a role (plugins with kind: reference)."""
    if not found:
        return ""
    return ("\n## Reference folders\n\n"
            "These folders are there to read, not to change:\n\n"
            + "\n".join(f"- `{folder}` ({name})" + (f": {note}" if note else "") for name, folder, note in found) + "\n")


def run_station(ctx: Ctx, role: str, template: str, values: dict, cwd: Path, out: Path | None, loader, *,
                readonly: bool, station: str | None = None, model: str | None = None,
                effort: str | None = None, extra_dirs: tuple = (), sensitive: bool = False,
                task: str | None = None, budget_cap: float | None = None, measures: list[str] | None = None,
                keep_fallback: bool = False, env: dict | None = None):
    """Run one station: fresh agent, then validate the contract file it left behind.

    A broken file gets one repair attempt; a refusal or failure moves on to the
    role's fallback model. Everything is recorded as an event. `measures` names the quality measures
    (factory/quality.py) this run worked under, so the report can compare tickets with and without them.
    A `model` given here replaces the role's and its fallback (the escalation), unless keep_fallback says the role's
    fallback still applies (a model chosen by the size of the change). `env` goes into the run's environment, where
    the role's MCP servers can take it up (`${NAME}` in their args, factory/mcp.py).
    """
    rc = ctx.cfg["roles"][role]
    name = station or role
    attempts = [(model or rc["model"], effort or rc.get("effort"))]
    if (not model or keep_fallback) and rc.get("fallback") and rc["fallback"] != attempts[0][0]:
        attempts.append((rc["fallback"], rc.get("effort")))

    loaded, usable, scripts = station_skills(ctx, rc, sensitive)
    # The factory's own helpers a run may start besides the project's commands: the scripts of the skill packs it
    # loads and, for the roles that take pictures, the screenshot helper.
    extra = scripts + evidence.commands(ctx, role)
    refs = plugins.references(ctx.cfg, ctx.workdir, rc)
    prompt = (render(template, values, ctx.cfg.get("prompts")) + commands_note(ctx, rc, extra) + evidence.note(ctx, role)
              + references_note(refs))
    h = harnesses.for_role(ctx.cfg, role)
    prompt += skills_note(rc, usable, h)
    entry = rc.get("entry") or ""
    if entry and entry[1:].split(":", 1)[0] in loaded:
        prompt = f"{h.entry(entry, _fill(rc.get('entry_args', ''), values))}\n\n{prompt}"

    if out is not None and out.exists():
        out.unlink()  # a file left over from an earlier round must not pass as this round's result
    ctx.checkpoint(name)
    where = runtime_info()

    sessions = ctx.run_dir / "sessions"
    sessions.mkdir(exist_ok=True)
    session = {"file": None}

    def on_tool(tool: str, text: str) -> None:
        # The live view of the board. For the judge this file stays inside the judge job.
        line = {"ts": events.now(), "station": name, "round": ctx.status.get("round", 1), "tool": tool, "text": text}
        if task:
            line["task"] = task
        with ctx.lock, open(ctx.run_dir / "activity.jsonl", "a") as fh:
            fh.write(redact(json.dumps(line, ensure_ascii=False)) + "\n")
        ctx.publish()

    def on_event(happened: dict) -> None:
        # The whole session of this run: what the agent was asked, said, called and got back.
        with open(session["file"], "a") as fh:
            fh.write(redact(json.dumps({"ts": events.now(), **happened}, ensure_ascii=False)) + "\n")
    error = "no attempt made"
    for attempt_model, attempt_effort in attempts:
        repair = ""
        for _ in range(2):
            # A run that the budget left cannot pay a quarter of is spent for nothing: one ticket's
            # reviewer started with 0.23 $ of its 2.50 $, ran into the cap and stopped with a technical error.
            floor = min(float(rc.get("budget_usd", 2.0)), budget_cap or float("inf")) / 4
            if ctx.budget_left() <= 0 or ctx.budget_left() < floor:
                raise BudgetExceeded()
            seq = ctx.next_seq(len(list(_log_dir(ctx).glob("*.md"))))
            session["file"] = sessions / f"{seq:02d}-{name}.jsonl"
            if fake_agent():
                fake.run(role, values, cwd, out)
                result = AgentResult(True, text="dry run", model="fake")
            else:
                on_event({"type": "prompt", "text": (prompt + repair)[:12000]})
                result = run_agent(
                    ctx.cfg, ctx.profile, role, prompt + repair, cwd, model=attempt_model, effort=attempt_effort,
                    budget_usd=min(float(rc.get("budget_usd", 2.0)), ctx.budget_left(), budget_cap or float("inf")),
                    dirs=[ctx.run_dir, *extra_dirs, *evidence.dirs(ctx, role), *(folder for _, folder, _ in refs)],
                    env_extra={**evidence.env(ctx, role), **(env or {})},
                    plugin_dirs=[plugins.plugin_dir(ctx.cfg, ctx.workdir, n) for n in loaded], on_tool=on_tool,
                    on_event=on_event, extra_commands=extra,
                )
            ctx.spend(result.cost_usd)
            ctx.emit(name, "agent", model=result.model or attempt_model, effort=attempt_effort, harness=result.harness or h.name,
                     cost_usd=round(result.cost_usd, 4), duration_s=round(result.duration_s, 1),
                     outcome="ok" if result.ok else "error", detail=None if result.ok else result.error[:200],
                     skills_offered=usable, skills_used=result.skills, turns=result.turns,
                     tool_calls=result.tool_calls, subagents=result.subagents, tools=result.tools, runtime=where,
                     sandbox=result.sandbox or None,
                     tokens=result.tokens or None, context_peak=result.context_peak or None,
                     context_window=result.context_window or None, subscription=result.subscription or None,
                     rtk=result.rtk or None, seq=seq, task=task, measures=measures or None,
                     mcp_offered=result.mcp.get("offered") or None, mcp_missing=result.mcp.get("missing") or None,
                     mcp_used=result.mcp.get("used") if result.mcp.get("offered") else None)
            _log(ctx, name, result, seq)
            if readonly and not gitops.is_clean(cwd):
                gitops.discard_changes(cwd)
                ctx.emit(name, "guard", outcome="reverted", detail="read-only station changed the working tree")
            if not result.ok:
                error = result.error
                break  # try the fallback model
            if out is None:
                return result, None
            try:
                return result, loader(out)
            except ContractError as exc:
                error = str(exc)
                repair = f"\n\n---\nYour previous attempt failed the check: {error}\nWrite the file again so that it fits.\n"
    raise StationError(name, error)


# ---- the stations -----------------------------------------------------------

# What intake and planner do with a point the ticket leaves open (pipeline.questions).
BLOCKERS = ("something only the owner can provide: a program or device that is not in the repository and cannot be "
            "installed from it (a game, a licence, hardware), an account or a secret, or a decision where a wrong "
            "guess would be expensive to undo (deleting or migrating existing data, a public interface others rely on)")
PROPOSE = (" For every question, write the answer you would recommend under `proposals`, in the same order and "
           "one sentence each, so the owner can approve it with one click.")
NEEDS_INFO = {
    "ask": ("- `needs_info`: something is missing that changes what gets built. Ask at most three questions, each "
            "answerable in a sentence. Do not ask about things a planner can decide from the code." + PROPOSE),
    "assume": ("- `needs_info`: only when the work cannot start without " + BLOCKERS + ". Ask at most three questions. "
               "Everything else you decide yourself: take the most reasonable reading of the issue, set `ready`, and "
               "write each such choice under `assumptions`. The owner prefers a pull request with a stated assumption "
               "to a ticket that waits." + PROPOSE),
}
QUESTIONS = {
    "ask": ("If the ticket leaves a decision open that changes what gets built and that you cannot settle from the "
            "code, put it under `questions` (at most three) instead of guessing. The ticket then waits for the owner." + PROPOSE),
    "assume": ("If the ticket leaves a decision open that you cannot settle from the code, decide it yourself, the way "
               "that is easiest to change later, and write the decision under `assumptions`. Use `questions` (at most "
               "three) only for " + BLOCKERS + ". The ticket then waits for the owner." + PROPOSE),
}


# Measures against rework rounds (pipeline.measures, factory/quality.py). Each one is a piece of a prompt that is
# there or not, so one can be switched on alone and its effect counted.
SELF_REVIEW = ("- Last, review your change the way the reviewer will. The reviewer sees only the diff, the ticket and "
               "the plan, and sends the change back for each of these points. Go through `git diff` once for every "
               "point, name to yourself a concrete input or situation in which it would show, and fix what you find "
               "before you finish:\n{checklist}\n"
               "  A point you cannot fix inside your task goes into your notes, with the reason.")
CRITERIA_RULE = (" Write each criterion as behaviour that can be observed from outside the code: what a user, a caller "
                 "or a command does, and what they then see (an output, a file, an exit code, a state on screen). "
                 "\"Function X exists\" or \"the module handles Y\" names work, not behaviour. After the implementation "
                 "a judge tries the built product from the outside against the ticket, without reading the code; "
                 "what a criterion does not let anyone observe, no task is held to.")
CRITERIA_LENS = (" Is every acceptance criterion behaviour that can be observed from outside the code (a command and "
                 "its output, a file, a state a user sees), not only a named function or file? A criterion that only "
                 "names work is blocking when the ticket's own criterion behind it is observable.")


def _on(ctx: Ctx, measure: str) -> bool:
    return measure in quality.measures(ctx.cfg)


def _self_review(ctx: Ctx) -> str:
    if not _on(ctx, "self_review"):
        return ""
    points = prompt_text(CHECKLIST, ctx.cfg.get("prompts")).strip().splitlines()
    return SELF_REVIEW.format(checklist="\n".join("  " + p for p in points if p.strip()))


def _docs_rule(ctx: Ctx) -> str:
    """The implementer's line about documentation pages, when the docs station writes them (factory/docs.py)."""
    from . import docs
    return docs.implementer_rule(ctx)


def _used(ctx: Ctx, *names: str) -> list[str]:
    return [n for n in names if _on(ctx, n)]


def policy(ctx: Ctx) -> str:
    return ctx.cfg["pipeline"].get("questions") or "ask"


def intake(ctx: Ctx, cwd: Path, issue: dict) -> dict:
    out = ctx.run_dir / "ticket.json"
    answers = [c["body"] for c in issue["comments"] if c["by_owner"]]
    values = {
        "issue_number": ctx.ticket, "issue_title": issue["title"], "issue_body": issue["body"] or "(empty)",
        "owner_comments": "\n\n".join(answers) or "(none)", "out": out, "needs_info_rule": NEEDS_INFO[policy(ctx)],
    }
    _, ticket = run_station(ctx, "intake", ctx.cfg["roles"]["intake"]["prompt"], values, cwd, out,
                            lambda p: contracts.read_json(p, "ticket"), readonly=True)
    ticket["id"] = ctx.ticket
    contracts.write_json(out, ticket, "ticket")
    return ticket


def plan(ctx: Ctx, cwd: Path, feedback: str | None) -> dict:
    out = ctx.run_dir / "plan.md"
    block = "This is the first plan for this ticket."
    if feedback:
        if out.exists():
            out.replace(ctx.run_dir / "plan.prev.md")
        block = (f"A previous plan exists at {ctx.run_dir / 'plan.prev.md'} and was sent back. "
                 f"Revise it; keep what was not criticised.\n\nFeedback:\n{feedback}")
    values = {"ticket_path": ctx.run_dir / "ticket.json", "out": out, "feedback_block": block, "ticket": ctx.ticket,
              "questions_rule": QUESTIONS[policy(ctx)],
              "criteria_rule": CRITERIA_RULE if _on(ctx, "observable_criteria") else ""}
    _, loaded = run_station(ctx, "planner", ctx.cfg["roles"]["planner"]["prompt"], values, cwd, out,
                            lambda p: contracts.read_frontmatter(p, "plan"), readonly=True,
                            measures=_used(ctx, "observable_criteria"))
    return loaded[0]


def load_plan(ctx: Ctx) -> dict:
    return contracts.read_frontmatter(ctx.run_dir / "plan.md", "plan")[0]


def plan_check(ctx: Ctx, cwd: Path, ticket: dict) -> dict:
    out = ctx.run_dir / "plan-review.json"
    values = {"ticket_path": ctx.run_dir / "ticket.json", "plan_path": ctx.run_dir / "plan.md",
              "size": ticket["size"], "out": out,
              "criteria_lens": CRITERIA_LENS if _on(ctx, "observable_criteria") else ""}
    _, review = run_station(ctx, "plan_check", ctx.cfg["roles"]["plan_check"]["prompt"], values, cwd, out,
                            lambda p: contracts.read_json(p, "plan-review"), readonly=True,
                            measures=_used(ctx, "observable_criteria"))
    return review


def _check_commands(ctx: Ctx) -> str:
    return _bullets(f"`{c['run']}`" for c in ctx.profile["checks"])


def implement(ctx: Ctx, cwd: Path, task: dict, budget_cap: float | None = None) -> None:
    values = {
        "ticket_path": ctx.run_dir / "ticket.json", "plan_path": ctx.run_dir / "plan.md",
        "task_id": task["id"], "task_title": task["title"], "task_goal": task["goal"],
        "task_acceptance": _bullets(task["acceptance"]), "task_files": _bullets(task.get("files") or []),
        "checks": _check_commands(ctx), "notes_path": ctx.run_dir / f"notes-{task['id']}.md",
        "self_review": _self_review(ctx), "design_block": designs.implementer_block(ctx, task),
        "docs_rule": _docs_rule(ctx),
    }
    if designs.ui_tasks(ctx, {"tasks": [task]}):
        tools.ensure_screenshots(ctx)   # the screenshot helper's Playwright, installed by the factory itself
    run_station(ctx, "implementer", ctx.cfg["roles"]["implementer"]["prompt"], values, cwd, None, None,
                readonly=False, task=task["id"], budget_cap=budget_cap, measures=_used(ctx, "self_review"))


def rework(ctx: Ctx, cwd: Path, source: str, findings: str, escalate: bool) -> None:
    hint = ""
    if source == "judge":
        hint = ("These findings come from acceptance scenarios you cannot see; you get the observed symptom only. "
                "Reproduce each symptom yourself first, find its cause, and fix the cause. A fix that only "
                "special-cases the symptom will fail the next scenario. Where a symptom shows […], words were cut "
                "out because they repeated the hidden scenario; work with what is left.")
    elif source == "base":
        hint = ("A merge of the newest base branch into this branch is open and stopped at conflicts. Resolve every "
                "conflict so that both sides keep working: the base's change and this ticket's change. Read what the "
                "base changed (`git log -p HEAD..MERGE_HEAD -- <file>`) before you choose; never just take one side "
                "wholesale. Remove every conflict marker, leave the result uncommitted and do not abort the merge.")
    elif source == "human":
        hint = ("These findings are the owner's review of the pull request. Take up every point. Where a point is a "
                "question, answer it in your notes; where you decide against a point, say why in your notes instead of "
                "ignoring it. Do not change anything the review did not ask for.")
    elif source == "pr_agent":
        hint = ("These findings are what keeps the pull request from being merged: points of the review that looked at "
                "it after delivery, checks that are red on it, or discussions on it that nobody resolved. Take up "
                "every point and fix its cause. Where you decide against a point, say why in your notes instead of "
                "ignoring it. Do not change anything the findings did not ask for.")
    elif source == "design":
        hint = ("These findings come from the design check: it compared pictures of what you built with the designer's "
                "pictures of the same screens. Build to the design where it differs; where the design cannot be built "
                "as drawn, say why in your notes. Take new screenshots of the screens you changed.")
    elif source == "tester":
        hint = ("These findings come from the tester: it started the app, used it in a real browser and checked the "
                "acceptance criteria. Each finding says what it did and what the page did. Reproduce it in the running "
                "app first (start it and look with the screenshot helper), find the cause and fix it. A console error "
                "it names is part of the finding. Take new screenshots of the views you changed.")
    elif source == "ci":
        hint = ("These findings come from the project's own CI on the pull request: workflows that need a machine "
                "you do not have here (a licensed engine, a GPU). You cannot run them. Read the log for the first real error, "
                "fix its cause in the code, and say in your notes what you could not verify yourself.")
    values = {
        "ticket_path": ctx.run_dir / "ticket.json", "plan_path": ctx.run_dir / "plan.md", "source": source,
        "findings": findings, "source_hint": hint, "checks": _check_commands(ctx),
        "notes_path": ctx.run_dir / f"notes-rework-{ctx.status['rework_rounds'] + 1}.md",
        "self_review": _self_review(ctx), "design_block": designs.implementer_block(ctx, None),
        "docs_rule": _docs_rule(ctx),
    }
    try:
        ui = bool(designs.ui_tasks(ctx, load_plan(ctx)))
    except ContractError:   # a rework without a plan of this ticket (one the owner started on a pull request)
        ui = False
    if ui:
        tools.ensure_screenshots(ctx)
    esc = ctx.cfg["roles"].get("escalation") or {}
    run_station(ctx, "implementer", ctx.cfg["roles"]["implementer"]["rework_prompt"], values, cwd, None, None,
                readonly=False, station="rework", measures=_used(ctx, "self_review"),
                model=esc.get("model") if escalate else None, effort=esc.get("effort") if escalate else None)


def triage(ctx: Ctx, cwd: Path, failed: list) -> str:
    out = ctx.run_dir / "triage.md"
    # A check cut off at its time limit, twice: say so, or the triage looks for a failing test that is not there.
    cut = ", it ended at its time limit twice: no test failed, look for a hang or say the suite is too slow"
    values = {"failed": _bullets(f"{r.name} (exit code {r.code}{cut if getattr(r, 'timed_out', False) else ''}): "
                                 f"log at {r.log}" for r in failed), "out": out}
    _, text = run_station(ctx, "checks", ctx.cfg["roles"]["checks"]["prompt"], values, cwd, out,
                          contracts.read_text, readonly=True, station="triage")
    return text


def _earlier_review(out: Path) -> str:
    """The blocking points of the review before this one, if the change went back for them. Each review is a fresh
    agent: without the earlier points it checked none of them on purpose and found new ones instead, so a ticket
    could go 1, 3, 2 open points without either side knowing what was settled (seen on a real ticket)."""
    if not out.exists():
        return ""
    try:
        review = contracts.read_frontmatter(out, "review")[0]
    except contracts.ContractError:
        return ""
    if review.get("verdict") != "changes" or not review.get("blocking"):
        return ""
    points = "\n".join(f"- {f.get('file') or ''}{':' + str(f['line']) if f.get('line') else ''} {f['text']}".replace("-  ", "- ")
                       for f in review["blocking"])
    return ("## The previous review round\n\n"
            "The change went back to the implementer for these blocking points:\n\n" + points + "\n\n"
            "Check each of them first, yourself, in the current change: resolved or still open. A point still open "
            "stays blocking. Then review the rest as usual; a new blocking point needs the same concrete case as any "
            "other, and say in its text that it is new.\n")


def _evidence_note(ctx: Ctx) -> str:
    """What the implementer can produce. Reviews asked for screenshots and Unity runs on runners that had no Unity,
    and the ticket went round until it stopped (seen on two real tickets): a demand nobody can meet is no finding."""
    if os.environ.get("FACTORY_SANDBOXED") == "1":
        return ""
    from .harness.claude import READ_ONLY_COMMANDS
    allowed = list(READ_ONLY_COMMANDS) + list(ctx.profile.get("agent_commands") or [])
    return ("## What the implementer can produce\n\n"
            "The implementer can edit files and start only these programs:\n\n"
            + "\n".join(f"- `{c}`" for c in allowed) + "\n\n"
            "Evidence that none of them can produce (a screenshot of a running game, a manual playtest, a tool that "
            "is not listed) is never blocking: list it under `minor` as \"needs a human: ...\". Blocking evidence "
            "names the command that produces it.\n")


def photograph(ctx: Ctx, cwd: Path, files: list[str]) -> str:
    """Pictures of an interface change that came without any: start the app, take screenshots into the evidence
    inbox. Returns why it could not, or "" when it saved some (evidence.ensure collects them)."""
    if "photographer" not in ctx.cfg["roles"]:
        return "keine Rolle photographer konfiguriert"
    tools.ensure_screenshots(ctx)   # without it the helper cannot click open a dialog or a panel
    out = ctx.run_dir / "photographer.md"
    values = {"ticket_path": ctx.run_dir / "ticket.json", "plan_path": ctx.run_dir / "plan.md",
              "base": ctx.status["base_sha"], "files": _bullets(f"`{f}`" for f in files), "out": out,
              "inbox": evidence.inbox(ctx), "shot": evidence.shot_command(), "design_hint": designs.photographer_hint(ctx),
              "view_hint": evidence.view_hint(ctx) or "(the profile says nothing; find it in the repository)"}
    _, report = run_station(ctx, "photographer", ctx.cfg["roles"]["photographer"]["prompt"], values, cwd, out,
                            contracts.read_text, readonly=True)
    if any(evidence.inbox(ctx).iterdir()):
        return ""
    return " ".join(str(report or "").split())[:400] or "keine Bilder gespeichert"


def by_size(ctx: Ctx, role: str) -> tuple[str | None, str | None]:
    """The model (and effort) for a role by the size of the change: roles.<role>.by_size, a list of
    {max_lines, model, effort?}; the first entry the change's lines fit into wins. (None, None): the role's own model,
    also when the lines were not counted. A small diff rarely needs the strongest model: in one project the reviewer
    on Opus was a quarter of all cost and approved three of four changes."""
    lines = ctx.status.get("changed_lines")
    if lines is None:
        return None, None
    for entry in ctx.cfg["roles"][role].get("by_size") or []:
        if lines <= int(entry["max_lines"]):
            return entry["model"], entry.get("effort")
    return None, None


def review(ctx: Ctx, cwd: Path, ticket: dict) -> dict:
    out = ctx.run_dir / "review.md"
    sensitive = bool(ticket.get("sensitive"))
    values = {
        "earlier_review": _earlier_review(out),
        "ticket_path": ctx.run_dir / "ticket.json", "plan_path": ctx.run_dir / "plan.md",
        "base": ctx.status["base_sha"], "out": out,
        "evidence_note": _evidence_note(ctx), "design_note": designs.reviewer_note(ctx),
        "review_checklist": prompt_text(CHECKLIST, ctx.cfg.get("prompts")).strip(),
        "sensitive_block": ("The ticket is marked sensitive: also review for security problems "
                            "(input handling, secrets, access checks, data loss)." if sensitive else ""),
    }
    model, effort = by_size(ctx, "reviewer")
    _, loaded = run_station(ctx, "reviewer", ctx.cfg["roles"]["reviewer"]["prompt"], values, cwd, out,
                            lambda p: contracts.read_frontmatter(p, "review"), readonly=True, sensitive=sensitive,
                            model=model, effort=effort, keep_fallback=True)
    return loaded[0]


SYSTEM = {
    "project": ("The project has a design system of its own: `{path}`. It is the source of truth: take its tokens "
                "(colours, type, radii, spacing) into the document's variables and follow it. Do not choose another."),
    "reference": ("The project has no design system yet; its profile names `{name}` from the reference folder. Read "
                  "that one DESIGN.md, adapt it to this product and write the result as `{root}/DESIGN.md`, so later "
                  "tickets follow the same system."),
    "choose": ("The project has no design system yet. First look at what the product already looks like (its styles, "
               "components and running screens): an existing look wins over any reference. If there is no look to "
               "speak of, read only the `description:` lines of the DESIGN.md files in the reference folder, read at "
               "most three whole files that fit this product, pick one and say why in spec.md. Adapt it to this "
               "product and write it as `{root}/DESIGN.md`, so later tickets follow the same system."),
}


def design(ctx: Ctx, cwd: Path, tasks: list[dict], feedback: str | None, opened: str) -> tuple[dict, dict]:
    """The designer, for the interface tasks of the plan. Returns its record (design/1) and the run's MCP servers
    (offered, missing), so the owner learns why a design came without pictures."""
    out = ctx.run_dir / "design.md"
    pen = designs.pen_file(ctx, cwd)
    base = designs.folder(ctx)   # on the state branch, beside plan.md: never in the product repository
    base.mkdir(parents=True, exist_ok=True)
    found = designs.system(ctx, cwd)
    block = "This is the first design round for this ticket."
    if feedback:
        block = ("The owner looked at the previous design round and asked for changes. Revise the design in place, "
                 "keep what was not criticised, and export the pictures again.\n\nThe owner's answer:\n" + feedback)
    values = {
        "ticket_path": ctx.run_dir / "ticket.json", "plan_path": ctx.run_dir / "plan.md",
        "ui_tasks": _bullets(f"{t['id']} – {t['title']}: {t['goal']}" for t in tasks),
        "folder": base, "folder_rel": designs.state_path(ctx), "pen_file": pen, "pen_uri": pen.resolve().as_uri(),
        "html": base / designs.HTML, "spec": base / designs.SPEC, "root": designs.root(ctx),
        "system_block": SYSTEM[found["kind"]].format(root=designs.root(ctx), **{k: v for k, v in found.items() if k != "kind"}),
        "opened": (f"Opening the document in the app did not work ({opened}): call get_app_state; if the document is "
                   "not listed, work without Pencil." if opened else "The document is open in the app."),
        "feedback_block": block, "out": out,
    }

    def load(path: Path) -> dict:
        record = contracts.read_frontmatter(path, "design")[0]
        if not (base / designs.SPEC).is_file():
            raise ContractError(f"{designs.state_path(ctx)}/{designs.SPEC} was not written")
        return record

    result, record = run_station(ctx, "designer", ctx.cfg["roles"]["designer"]["prompt"], values, cwd, out, load,
                                 readonly=False)
    return record, dict(result.mcp or {})


def design_check(ctx: Ctx, cwd: Path, designed: list[dict], built: list[dict]) -> dict:
    """Compare the pictures of the build with the design's. Read-only."""
    out = ctx.run_dir / "design-check.json"
    record = ctx.status["design"]
    folder = ctx.run_dir / "evidence"
    values = {
        "ticket_path": ctx.run_dir / "ticket.json", "spec": designs.base(ctx, cwd, record) / record["spec"],
        "base": ctx.status["base_sha"],
        "designed": _bullets(f"`{folder / i['file']}` ({i['file']}): {i['title']}" for i in designed)
        if designed else "- (none: the design has no pictures; compare with spec.md)",
        "built": _bullets(f"`{folder / i['file']}` ({i['file']}): {evidence.describe(i)}" for i in built),
        "out": out,
    }
    _, result = run_station(ctx, "design_check", ctx.cfg["roles"]["design_check"]["prompt"], values, cwd, out,
                            lambda p: contracts.read_json(p, "design-check"), readonly=True)
    return result


def browser_test(ctx: Ctx, cwd: Path, url: str, files: list[str]) -> dict:
    """The tester (factory/tester.py): uses the running app in a browser and checks the acceptance criteria."""
    from . import tester
    out = ctx.run_dir / "test-report.json"
    earlier = (ctx.status.get("tester") or {})
    failed = tester.failures(earlier) if earlier.get("verdict") in ("fail", "blocked") else []
    values = {
        "ticket_path": ctx.run_dir / "ticket.json", "plan_path": ctx.run_dir / "plan.md", "base": ctx.status["base_sha"],
        "url": url, "shots": tester.shots(ctx), "out": out, "files": _bullets(f"`{f}`" for f in files),
        "notes": " ".join(str(tester.project(ctx).get("notes") or "").split()) or "(none)",
        "earlier": ("\nThe last round of testing found these failures; the implementer has worked on them since. Check "
                    "each of them again first:\n" + _bullets(f"{c['criterion']}: {c['observed']}" for c in failed) + "\n")
        if failed else "",
    }
    _, report = run_station(ctx, "tester", ctx.cfg["roles"]["tester"]["prompt"], values, cwd, out,
                            lambda p: contracts.read_json(p, "test-report"), readonly=True, env=tester.env(ctx, url),
                            extra_dirs=(tester.shots(ctx),))   # the browser saves screenshots and page snapshots there
    return report


def judge(ctx: Ctx, cwd: Path, manifest: Path, out: Path, scenarios_dir: Path) -> dict:
    values = {"manifest_path": manifest, "out": out,
              "judge_notes": (ctx.profile.get("judge") or {}).get("notes") or "(none)",
              # The judge only runs once the work job's checks passed on the commit it gets (pipeline: checks, push,
              # then ready_for_judge). One judge spent 11 of its 12 minutes running that suite a second time.
              "checks_passed": _bullets(f"`{c['run']}` ({c['name']})" for c in ctx.profile.get("checks") or [])}
    _, result = run_station(ctx, "judge", ctx.cfg["roles"]["judge"]["prompt"], values, cwd, out,
                            lambda p: contracts.read_json(p, "judge-result"), readonly=False,
                            extra_dirs=(scenarios_dir,))
    return result
