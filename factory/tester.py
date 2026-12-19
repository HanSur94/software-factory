"""The tester: a station that uses the running app in a real browser and checks the ticket's acceptance criteria.

Reviewer and judge read the code and run commands; the photographer takes a few pictures. None of them uses the
interface the way a person does: open a view, click, type, wait for the answer and look at what came back. A change
can pass every check and still show an empty panel, a button that does nothing or a console full of errors. So after
the review, a change that touches interface files (evidence.ui_files) goes to the tester (pipeline.modes.tester):

- The factory starts the app itself, from the project's profile (`tester.start` and `tester.url`), on a free port of
  its own (`{port}`), so tickets that run side by side never test each other's app. It waits until the address
  answers and stops the app afterwards, whatever happened.
- The tester agent drives a headless Chromium through the Playwright MCP server (mcp.playwright): it reads the page's
  accessibility tree, clicks and types, takes screenshots and reads the console. The browser may open only the app's
  own address (`--allowed-origins`), keeps its profile in memory and has no logins. The factory installs that
  browser once per runner, outside the agent (conf `install`), into a folder of its own.
- Its report (contracts/test-report.schema.json) says per criterion what it did, what the page did and which
  screenshots show it. The screenshots it names are shrunk into the ticket's folder on the state branch
  (`tester/`), and the pull request shows the result with them.
- advisory (the start): the result is reported, nothing waits. gate: failed criteria go back to the implementer as
  rework, like the reviewer's findings, within the same round limit.

The tester never stops a ticket: an app that does not start, a browser that cannot be installed or a run that fails
is recorded as skipped, with the reason, on the board and in the pull request.
"""
from __future__ import annotations

import os
import re
import shutil
import signal
import socket
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from . import evidence
from .config import fake_agent
from .context import Ctx

DEFAULTS = {
    "ready_seconds": 180,       # how long the app may take until its address answers
    "max_pictures": 12,         # screenshots kept for the pull request
    "install": [],              # the command that installs the browser of the MCP server, once per runner
    "install_timeout": 900,
    "browsers": "~/.cache/software-factory/playwright-mcp",
}
PORT = "{port}"
_installed: dict[tuple, str] = {}   # once per process: install command -> "" (ready) or why not


def conf(cfg: dict) -> dict:
    return {**DEFAULTS, **(cfg.get("tester") or {})}


def project(ctx: Ctx) -> dict:
    return dict(ctx.profile.get("tester") or {})


def mode(ctx: Ctx) -> str:
    """off unless a project switches it on: the tester costs a run of its own on every interface change."""
    return str((ctx.cfg["pipeline"].get("modes") or {}).get("tester") or "off")


def folder(ctx: Ctx) -> Path:
    """The kept screenshots, in the ticket's folder on the state branch."""
    return ctx.run_dir / "tester"


def shots(ctx: Ctx) -> Path:
    """Where the browser saves its screenshots: outside the checkout, new for every run."""
    return Path(ctx.workdir) / "tester" / str(ctx.ticket)


def browsers(cfg: dict) -> Path:
    return Path(os.path.expanduser(str(conf(cfg)["browsers"])))


# ---- the app ------------------------------------------------------------------------------------------------------

def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def answers(url: str, timeout: float = 3.0) -> bool:
    """Whether something serves the address: any HTTP answer below 500 counts (a 404 of the root is still a server)."""
    try:
        with urllib.request.urlopen(url, timeout=timeout):   # noqa: S310 - a local address of the profile
            return True
    except urllib.error.HTTPError as exc:
        return exc.code < 500
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _tail(path: Path, lines: int = 6) -> str:
    try:
        text = path.read_text(errors="replace").strip().splitlines()
    except OSError:
        return ""
    return " | ".join(text[-lines:])[-400:]


def start(ctx: Ctx, wt: Path, command: str, url: str, port: int, log: Path) -> tuple[subprocess.Popen | None, str]:
    """Start the app in the background and wait until its address answers. (process, "") or (None, why not)."""
    if answers(url):
        # Something else already serves this address: testing it would test another run's app, or none of this one.
        return None, f"{url} antwortet schon, bevor die App gestartet ist"
    if not command:
        return None, "das Profil nennt keinen Startbefehl (tester.start)"
    log.parent.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "FACTORY_TESTER_PORT": str(port), "PORT": str(port)}
    with open(log, "w") as out:
        proc = subprocess.Popen(["/bin/sh", "-c", command], cwd=str(wt), stdout=out, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, env=env, start_new_session=True)
    deadline = time.time() + float(conf(ctx.cfg)["ready_seconds"])
    while time.time() < deadline:
        if answers(url):
            return proc, ""
        if proc.poll() is not None:
            return None, f"die App hat sich beendet (Code {proc.returncode}): {_tail(log)}"
        time.sleep(1)
    stop(proc)
    return None, f"{url} antwortet nach {conf(ctx.cfg)['ready_seconds']} s nicht: {_tail(log)}"


def stop(proc: subprocess.Popen | None) -> None:
    """Stop the app and everything it started (its own process group)."""
    if proc is None or proc.poll() is not None:
        return
    for sig, wait in ((signal.SIGTERM, 10), (signal.SIGKILL, 5)):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        try:
            proc.wait(timeout=wait)
            return
        except subprocess.TimeoutExpired:
            continue


# ---- the browser --------------------------------------------------------------------------------------------------

def ensure_browser(ctx: Ctx) -> str:
    """Install the browser of the MCP server once per runner, outside the agent. "" when ready, else why not."""
    c = conf(ctx.cfg)
    command = [str(a) for a in c.get("install") or []]
    if not command or fake_agent():
        return ""
    key = (tuple(command), str(browsers(ctx.cfg)))
    if key in _installed:
        return _installed[key]
    browsers(ctx.cfg).mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "PLAYWRIGHT_BROWSERS_PATH": str(browsers(ctx.cfg))}
    why = ""
    try:
        out = subprocess.run(command, capture_output=True, text=True, timeout=float(c["install_timeout"]), env=env)
        if out.returncode != 0:
            why = ((out.stderr or out.stdout).strip().splitlines()[-1:] or ["install failed"])[0]
    except (OSError, subprocess.SubprocessError) as exc:
        why = str(exc)
    _installed[key] = why[:300]
    ctx.emit("tools", "tools", outcome="missing" if why else "ready",
             detail="browser for the tester" + (f": {why[:200]}" if why else ""))
    return why[:300]


def browser_missing(ctx: Ctx, url: str) -> str:
    """Why the tester would have no browser on this runner, or "". Asked before the app is started: a tester without
    its browser can only guess, and that costs a run for nothing."""
    if fake_agent():
        return ""
    from . import harness as harnesses, mcp as mcps
    h = harnesses.for_role(ctx.cfg, "tester")
    if "mcp" not in h.capabilities:
        return f"{h.label or h.name} lädt keine MCP-Server, der Tester hätte keinen Browser"
    wanted = mcps.servers(ctx.cfg, "tester")
    if not wanted:
        return "kein Browser-Server für den Tester eingeschaltet (roles.tester.mcp, mcp.playwright)"
    for name, spec in wanted.items():
        if spec is None:
            return f"MCP-Server {name} ist nicht konfiguriert"
        try:
            mcps.tools_of(spec, {**os.environ, **env(ctx, url)})
        except mcps.Unavailable as exc:
            return f"MCP-Server {name}: {exc}"
    return ""


def env(ctx: Ctx, url: str) -> dict:
    """What the run's MCP server takes up (`${NAME}` in mcp.playwright): its screenshot folder, the one address the
    browser may open, and where its browser is installed."""
    return {"FACTORY_TESTER_OUT": str(shots(ctx)), "FACTORY_TESTER_ORIGIN": origin(url),
            "FACTORY_TESTER_URL": url, "FACTORY_TESTER_BROWSERS": str(browsers(ctx.cfg))}


# ---- the result ---------------------------------------------------------------------------------------------------

def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "-", text).strip("-")[:50] or "bild"


def keep(ctx: Ctx, report: dict) -> dict:
    """The report as the ticket keeps it: the screenshots it names shrunk into the state branch's folder, renamed
    in order; a named screenshot that is not there is dropped. Returns the record (status `tester`)."""
    out = folder(ctx)
    shutil.rmtree(out, ignore_errors=True)
    ev = evidence.conf(ctx.cfg)
    limit, kept, dropped = int(conf(ctx.cfg)["max_pictures"]), 0, 0
    criteria, done = [], {}   # one screenshot that shows two criteria is kept once
    for item in report.get("criteria") or []:
        pictures = []
        for pic in item.get("pictures") or []:
            src = shots(ctx) / Path(str(pic.get("file") or "")).name
            if src.name in done:
                pictures.append({"file": done[src.name], "caption": str(pic.get("caption") or "")[:200]})
                continue
            if kept >= limit or not src.is_file():
                dropped += 1
                continue
            out.mkdir(parents=True, exist_ok=True)
            dst = evidence.shrink(src, out / f"{kept + 1:02d}-{_slug(pic.get('caption') or src.stem)}",
                                  int(ev["max_px"]), int(ev["max_kb"]))
            if dst is None:
                dropped += 1
                continue
            kept += 1
            done[src.name] = dst.name
            pictures.append({"file": dst.name, "caption": str(pic.get("caption") or "")[:200]})
        criteria.append({"criterion": str(item["criterion"])[:400], "result": item["result"],
                         "steps": str(item.get("steps") or "")[:800], "observed": str(item.get("observed") or "")[:800],
                         "pictures": pictures})
    record = {"verdict": report["verdict"], "summary": str(report.get("summary") or "")[:800], "criteria": criteria,
              "console_errors": [str(e)[:300] for e in (report.get("console_errors") or [])][:20],
              "findings": [str(f)[:400] for f in (report.get("findings") or [])][:20],
              "round": ctx.status.get("round", 1), "rework_round": ctx.status.get("rework_rounds", 0)}
    if dropped:
        record["dropped_pictures"] = dropped
    return record


def failures(record: dict) -> list[dict]:
    return [c for c in record.get("criteria") or [] if c.get("result") == "fail"]


def findings(record: dict) -> str:
    """What goes back to the implementer in gate mode."""
    if record.get("verdict") == "blocked":
        lines = ["- The app could not be used in the browser: " + (record.get("summary") or "no details")]
    else:
        lines = [f"- {c['criterion']}: {c['observed']}" + (f" (steps: {c['steps']})" if c.get("steps") else "")
                 for c in failures(record)]
    if record.get("console_errors"):
        lines.append("- Errors in the page's console while testing: "
                     + "; ".join(f"`{e}`" for e in record["console_errors"][:6]))
    return "\n".join(lines) or "The tester reported a failure without details."


def pr_section(ctx: Ctx) -> list[str]:
    """The pull request's part about the browser test: the verdict, each criterion, console errors, screenshots."""
    record = (getattr(ctx, "status", None) or {}).get("tester")
    if not record:
        return []
    lines = ["", ctx.t("gh.pr.tester.title." + ("gate" if mode(ctx) == "gate" else "advisory"))]
    if record.get("verdict") == "skipped":
        return lines + [ctx.t("gh.pr.tester.skipped", why=record.get("why") or ""), ""]
    lines.append(ctx.t("gh.pr.tester.verdict." + record["verdict"]) + (f" {record['summary']}" if record.get("summary") else ""))
    lines.append("")
    mark = {"pass": "✅", "fail": "❌", "untestable": "➖"}
    img = image(ctx)
    for c in record.get("criteria") or []:
        text = f"- {mark.get(c['result'], '•')} {c['criterion']}"
        if c["result"] != "pass" and c.get("observed"):
            text += f": {c['observed']}"
        lines.append(text)
    for key, title in (("findings", "gh.pr.tester.findings"), ("console_errors", "gh.pr.tester.console")):
        if record.get(key):
            lines += ["", f"**{ctx.t(title)}**", *[f"- `{e}`" if key == "console_errors" else f"- {e}" for e in record[key]]]
    pictures = list({p["file"]: p for c in record.get("criteria") or [] for p in c.get("pictures") or []}.values())
    if pictures:
        lines += ["", "<details><summary>" + ctx.t("gh.pr.tester.pictures", n=len(pictures)) + "</summary>", ""]
        for p in pictures:
            lines += [f"*{p['caption']}*", "", img(p), ""]
        lines.append("</details>")
    return lines + [""]


def image(ctx: Ctx):
    """One kept screenshot as an image from the state branch."""
    repo = getattr(ctx.host, "repo", None)
    branch = ctx.cfg["storage"]["branch"]

    def img(p: dict) -> str:
        if not repo:
            return f"`{p['file']}`"
        url = f"https://github.com/{repo}/blob/{branch}/tickets/{ctx.ticket}/tester/{p['file']}?raw=true"
        return f'<img src="{url}" alt="{p["caption"]}" width="420">'
    return img


# ---- the step -----------------------------------------------------------------------------------------------------

def skip(ctx: Ctx, why: str) -> None:
    ctx.status["tester"] = {"verdict": "skipped", "why": why[:300], "round": ctx.status.get("round", 1)}
    ctx.emit("tester", "verdict", outcome="skipped", detail=why[:200])


def run(ctx: Ctx, wt: Path, station) -> str | None:
    """The browser test of this round. Returns the findings to send back (gate mode, failed), else None.
    `station(url, files)` runs the agent and returns its report (stations.browser_test)."""
    m = mode(ctx)
    if m == "off" or "tester" not in ctx.cfg["roles"]:
        return None
    files = evidence.ui_files(ctx, wt)
    if not files:
        return None   # nothing users see changed: nothing to test in a browser
    p = project(ctx)
    if not p.get("url"):
        skip(ctx, "das Profil nennt keine Adresse der App (tester.url)")
        return None
    why = ensure_browser(ctx)
    if why:
        skip(ctx, f"der Browser für den Tester fehlt: {why}")
        return None
    port = free_port()
    url = str(p["url"]).replace(PORT, str(port))
    why = browser_missing(ctx, url)
    if why:
        skip(ctx, why)
        return None
    shutil.rmtree(shots(ctx), ignore_errors=True)
    shots(ctx).mkdir(parents=True, exist_ok=True)
    proc = None
    if not fake_agent():   # a dry run starts nothing
        proc, why = start(ctx, wt, str(p.get("start") or "").replace(PORT, str(port)), url, port,
                          (ctx.log_dir or ctx.run_dir / "logs") / "tester-app.log")
        if why:
            skip(ctx, why)
            return None
    from .stations import StationError
    try:
        report = station(url, files)
    except StationError as exc:
        skip(ctx, str(exc))
        return None
    finally:
        stop(proc)
    record = keep(ctx, report)
    ctx.status["tester"] = record
    failed = failures(record)
    ctx.emit("tester", "verdict", outcome=record["verdict"],
             detail=f"{len(failed)} von {len(record['criteria'])} Kriterien nicht erfüllt"
             + (f", {len(record['console_errors'])} Konsolenfehler" if record["console_errors"] else ""))
    if record["verdict"] == "pass" or m != "gate":
        return None
    return findings(record)
