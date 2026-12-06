"""Codex CLI: `codex exec --json`.

Codex prints one JSON object per line: `thread.started`, `turn.started`, then `item.started` / `item.updated` /
`item.completed` for everything the agent does (a message, a shell command, a file change, an MCP call, a web
search, a todo list), and `turn.completed` with the tokens of the turn, or `turn.failed`. The names are those of
the CLI's own event types (sdk/typescript/src/events.ts and items.ts in openai/codex).

What Codex does differently from Claude Code, and how the factory deals with it:

- It cannot be limited to named commands. Instead every run is in Codex's own sandbox: writing only in the run's
  folders, no network unless `agent.codex.network` says so. So it runs on a runner that is not thrown away, too.
- It reports tokens, not money. agent.py prices them with the table `agent.prices` (factory/prices.py).
- It has no budget limit and no fallback model. The factory's time limit and the ticket's budget apply as always.
- It has no Skill tool. A skill is a file; the prompt says where the files are, and a run that reads one counts
  as having used that skill.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from . import Final, Harness, Reader, Request

# `/bin/zsh -lc 'npm test'`: Codex starts every command through a shell. The board shows the command itself.
SHELL = re.compile(r"""^(?:\S*/)?(?:ba|z|da)?sh\s+-l?c\s+(['"])(.*)\1\s*$""", re.S)
# A skill of a skill pack is <pack>/skills/<skill>/SKILL.md.
SKILL_FILE = re.compile(r"([A-Za-z0-9_.-]+)/skills/([A-Za-z0-9_.-]+)/SKILL\.md")
USAGE = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens", "reasoning_output_tokens")


def shell_command(command: str) -> str:
    found = SHELL.match(command.strip())
    return (found.group(2) if found else command).strip()


def toml(value) -> str:
    """A value for `-c key=value`. Strings, booleans and lists of strings are written alike in JSON and TOML."""
    return json.dumps(value, ensure_ascii=False)


class Events(Reader):
    """Reads `codex exec --json`."""

    def __init__(self, cwd: Path | str = ""):
        super().__init__(cwd)
        self.usage: dict[str, int] = {}   # summed over the turns of the run
        self.turns = 0
        self.done = False                 # a turn ended, well or badly
        self.failed = ""                  # why the last turn failed
        self.errors: list[str] = []       # `error` events: some are only notices (a reconnect), so they fail nothing alone
        self.last = ""                    # the agent's last message: the result of the run
        self._seen: set = set()           # items already reported as a tool call

    def feed(self, line: str) -> list[dict]:
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            if line.strip():
                self.noise = (self.noise + [line.strip()])[-20:]
            return []
        if not isinstance(message, dict):
            return []
        kind = message.get("type")
        if kind == "turn.completed":
            self.turns += 1
            self.done, self.failed = True, ""
            usage = message.get("usage") if isinstance(message.get("usage"), dict) else {}
            for key in USAGE:
                self.usage[key] = self.usage.get(key, 0) + int(usage.get(key) or 0)
        elif kind == "turn.failed":
            error = message.get("error") if isinstance(message.get("error"), dict) else {}
            self.done, self.failed = True, str(error.get("message") or "the turn failed")
        elif kind == "error":
            self.errors = (self.errors + [str(message.get("message") or "")])[-5:]
        elif kind in ("item.started", "item.updated", "item.completed") and isinstance(message.get("item"), dict):
            return self._item(message["item"], kind == "item.completed")
        return []

    def _tool(self, item: dict, name: str, text: str, args: dict) -> list[dict]:
        """One tool call, reported once: when the item starts, or when it completes without having started."""
        key = item.get("id")
        if key is not None and key in self._seen:
            return []
        self._seen.add(key)
        self.tools[name] = self.tools.get(name, 0) + 1
        return [{"type": "tool", "tool": name, "text": text[:160], "input": json.dumps(args, ensure_ascii=False)[:1500]}]

    def _item(self, item: dict, completed: bool) -> list[dict]:
        what = item.get("type")
        if what == "agent_message":
            text = str(item.get("text") or "")
            if not completed or not text.strip():
                return []
            self.last = text
            return [{"type": "text", "text": text[:4000]}]
        if what == "command_execution":
            command = shell_command(str(item.get("command") or ""))
            for pack, skill in SKILL_FILE.findall(command):   # reading a skill's file is using the skill
                if f"{pack}:{skill}" not in self.skills:
                    self.skills.append(f"{pack}:{skill}")
            out = self._tool(item, "Bash", command.splitlines()[0] if command else "", {"command": command})
            if completed:
                bad = item.get("status") == "failed" or item.get("exit_code") not in (0, None)
                out.append({"type": "result", "text": str(item.get("aggregated_output") or "")[:1500], "error": bad})
            return out
        if what == "file_change":
            paths = [str(c.get("path") or "") for c in item.get("changes") or [] if isinstance(c, dict)]
            short = [p[len(self.cwd) + 1:] if self.cwd and p.startswith(self.cwd + "/") else p for p in paths]
            out = self._tool(item, "Edit", ", ".join(short), {"changes": item.get("changes") or []})
            if completed and item.get("status") == "failed":
                out.append({"type": "result", "text": "the change was not applied", "error": True})
            return out
        if what == "mcp_tool_call":
            out = self._tool(item, f"mcp__{item.get('server') or '?'}__{item.get('tool') or '?'}", "",
                             item.get("arguments") if isinstance(item.get("arguments"), dict) else {})
            if completed:
                error = item.get("error") if isinstance(item.get("error"), dict) else {}
                body = error.get("message") or json.dumps((item.get("result") or {}).get("content"), ensure_ascii=False)
                out.append({"type": "result", "text": str(body or "")[:1500], "error": bool(error) or item.get("status") == "failed"})
            return out
        if what == "web_search":
            return self._tool(item, "WebSearch", str(item.get("query") or ""), {"query": item.get("query")})
        if what == "todo_list":
            todo = [t for t in item.get("items") or [] if isinstance(t, dict)]
            return self._tool(item, "TodoWrite", f"{sum(1 for t in todo if t.get('completed'))} von {len(todo)} erledigt",
                              {"items": todo})
        if what == "error" and completed:
            return [{"type": "result", "text": str(item.get("message") or "")[:1500], "error": True}]
        return []   # reasoning, and item types this reader does not know yet

    def spent(self) -> dict:
        """The tokens so far, in the factory's words. Codex counts the cached part inside input_tokens and the
        reasoning inside output_tokens, as the API does; the factory keeps fresh and cached input apart."""
        u = self.usage
        if not u:
            return {}
        cached = u.get("cached_input_tokens", 0)
        return {"input": max(0, u.get("input_tokens", 0) - cached), "output": u.get("output_tokens", 0),
                "cache_read": cached, "cache_write": u.get("cache_write_input_tokens", 0)}

    def final(self, model: str) -> Final:
        text = self.last
        if self.failed or not self.done:
            text = " | ".join(x for x in (self.failed, *self.errors) if x)
        return Final(done=self.done, error=bool(self.failed), kind="turn.failed" if self.failed else "",
                     text=text, turns=self.turns, tokens=self.spent())


class Codex(Harness):
    name = "codex"
    label = "Codex CLI"
    command = "codex"
    package = "@openai/codex"
    capabilities = frozenset({"effort", "own_sandbox"})
    auth_env = frozenset({"CODEX_API_KEY", "OPENAI_API_KEY", "OPENAI_BASE_URL"})
    env_keep = frozenset({"CODEX_HOME"})   # where a login with a ChatGPT plan is stored (auth.json)
    secrets = {"CODEX_API_KEY": "Zugang der Agents zu Codex (API-Schlüssel von OpenAI)"}
    models = ["gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.1-terra", "gpt-6-luna"]

    def argv(self, req: Request) -> list[str]:
        own = (req.settings.get("codex") or {})
        cmd = [req.command or self.command, "exec", "--json", "--skip-git-repo-check", "--ephemeral",
               "--color", "never", "--model", req.model, "-c", "approval_policy=" + toml("never")]
        if req.effort:
            cmd += ["-c", "model_reasoning_effort=" + toml(req.effort)]
        if req.sandboxed:   # a runner that is thrown away: the runner is the sandbox
            cmd += ["--dangerously-bypass-approvals-and-sandbox"]
        else:
            # Every station leaves a file behind, so read-only is not enough even for a station that only reads;
            # what such a station changes in the working tree is reset by the pipeline, as with every harness.
            cmd += ["--sandbox", "workspace-write",
                    "-c", "sandbox_workspace_write.writable_roots=" + toml([str(d) for d in req.dirs]),
                    "-c", "sandbox_workspace_write.network_access=" + toml(bool(own.get("network", False)))]
        return cmd + ["-"]   # the prompt comes on standard input

    def reader(self, cwd: Path | str = "") -> Events:
        return Events(cwd)

    def prompt(self, req: Request) -> str:
        packs = [Path(d) for d in req.plugin_dirs if (Path(d) / "skills").is_dir()]
        if not packs:
            return req.prompt
        return (req.prompt.rstrip() + "\n\n## Where the skills are\n\n"
                "A skill named `pack:skill` is the file `skills/<skill>/SKILL.md` in its pack's folder. Read it "
                "with `cat` before you follow it.\n"
                + "\n".join(f"- {d.name}: {d}" for d in packs) + "\n")

    def skill_instruction(self, chosen: bool = False) -> str:
        where = "Each skill is a file; where the files are is said at the end of this prompt. "
        if chosen:
            return (where + "Read a skill that has a condition only when this run reaches that condition, and skip "
                    "it otherwise: each skill read costs context. Read a skill without a condition at the point in "
                    "the work it is meant for, and follow it. The pipeline records which skill files a run read.\n")
        return (where + "These skills are how this station is meant to work. Read each one at the point in the work "
                "it is meant for, and follow it. The pipeline records which skill files a run read.\n")
