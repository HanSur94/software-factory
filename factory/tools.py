"""Tools the factory needs on a runner and installs itself, so that no runner has to be set up by hand for them.

The screenshot helper (factory/shot.py) needs Playwright for Python and a Chromium of its version to click before a
picture (a dialog, a panel). The factory installs both the first time a task that changes the interface is built or
photographed, in the job itself and outside the agent's sandbox: the agents never install anything.

- The package goes into the Python the factory runs with, and the helper is started with that Python
  (evidence.shot_command), at the version `evidence.playwright` pins.
- The browser goes into a folder of the factory's own (BROWSERS), never into Playwright's shared cache. An install
  there removes every browser that no installed Playwright of the same folder claims, so it could take a project's own
  test browser away (netloom's lost its Chromium that way). The helper looks in the factory's folder first.

What cannot be installed this way stays the runner owner's: Pencil (a desktop app that needs a sign-in) and the
project's own dependencies (the profile's `setup`). A tool that cannot be installed never stops a ticket: the pictures
are then missing, and the evidence step says why.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from .config import fake_agent
from .context import Ctx

# Where the factory keeps its browsers. factory/shot.py names the same folder (it imports nothing of the factory).
BROWSERS = Path(os.environ.get("FACTORY_PLAYWRIGHT_BROWSERS") or Path.home() / ".cache" / "software-factory" / "playwright")
PIP_TIMEOUT = 600
BROWSER_TIMEOUT = 900

_ready: dict[str, str] = {}   # once per process: version -> "" (ready) or why not


def wanted(cfg: dict) -> str:
    """The Playwright version the factory installs, or "" when it installs none (evidence off, or no version)."""
    ev = cfg.get("evidence") or {}
    return str(ev.get("playwright") or "") if ev.get("enabled") else ""


def _run(args: list[str], timeout: int, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=env)


def installed_version(python: str = sys.executable) -> str:
    """The version of Playwright for Python that this Python has, or ""."""
    try:
        out = _run([python, "-c", "from importlib.metadata import version; print(version('playwright'))"], 60)
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


def _pip(version: str, python: str) -> str:
    """Install the package; returns why it failed, or "". A Python the system manages (Debian, Homebrew) refuses a
    plain install: then into the user's site-packages, which the same Python reads."""
    base = [python, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", f"playwright=={version}"]
    why = ""
    for extra in ([], ["--user"], ["--user", "--break-system-packages"]):
        try:
            out = _run(base + extra, PIP_TIMEOUT)
        except (OSError, subprocess.SubprocessError) as exc:
            return f"pip: {exc}"[:300]
        if out.returncode == 0:
            return ""
        why = (out.stderr or out.stdout).strip().splitlines()[-1:] or ["pip failed"]
        why = why[0]
    return f"pip: {why}"[:300]


def ensure_screenshots(ctx: Ctx) -> str:
    """Have Playwright for Python and its Chromium ready for the screenshot helper. Returns "" when they are, else
    why not. Costs one quick check when everything is there."""
    version = wanted(ctx.cfg)
    if not version or fake_agent():   # a dry run installs nothing
        return ""
    if version in _ready:
        return _ready[version]
    why = ""
    if installed_version() != version:
        why = _pip(version, sys.executable)
        if not why and installed_version() != version:
            why = f"Playwright {version} is installed but this Python does not find it"
    if not why:
        BROWSERS.mkdir(parents=True, exist_ok=True)
        env = {**os.environ, "PLAYWRIGHT_BROWSERS_PATH": str(BROWSERS)}
        try:
            out = _run([sys.executable, "-m", "playwright", "install", "chromium"], BROWSER_TIMEOUT, env)
            if out.returncode != 0:
                why = "Chromium: " + ((out.stderr or out.stdout).strip().splitlines()[-1:] or ["install failed"])[0]
        except (OSError, subprocess.SubprocessError) as exc:
            why = f"Chromium: {exc}"
    _ready[version] = why[:300]
    ctx.emit("tools", "tools", outcome="ready" if not why else "missing",
             detail=f"Playwright {version} for screenshots" + (f": {why}" if why else ""))
    if why:
        ctx.note(ctx.t("gh.tools.missing", tool=f"Playwright {version}", why=why[:300]))
    return why[:300]
