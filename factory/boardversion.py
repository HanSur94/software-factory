"""Which code the board runs, how far it is behind, and how it updates itself.

The board is a long-running process: it keeps serving the code it started with, however far the repository has
moved on. Tickets run from run-ticket.yml@main and are always current, so the two can disagree (a board without
a feature cannot show what the tickets already write). The board therefore knows its own commit, looks at the
remote's main branch now and then, says so in the app bar when it is behind, and can fast-forward its checkout
and restart itself. It changes nothing when the checkout is not a clean copy of main, and says why.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

from .config import ROOT

REMOTE = "origin"
FETCH_EVERY = 300.0     # seconds between two looks at the remote
LOCAL_EVERY = 5.0       # the checkout itself is read at most this often
RESTART_AFTER = 0.7     # the answer to the page goes out before the board restarts


class UpdateError(Exception):
    """Why the board did not update; the message is shown on the page."""


def _git(root: Path, *args: str, timeout: float = 60) -> str | None:
    """A git command in the checkout; None when it failed. Never asks for a password."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        proc = subprocess.run(["git", "-C", str(root), *args], text=True, capture_output=True, timeout=timeout, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


def _short(sha: str | None) -> str | None:
    return sha[:7] if sha else None


def _commits(n: int) -> str:
    return "1 Commit" if n == 1 else f"{n} Commits"


class Version:
    """The board's own version. `restart` is what brings the new code up (replaced in tests)."""

    def __init__(self, root: Path = ROOT, restart=None, fetch_every: float = FETCH_EVERY):
        self.root = Path(root)
        self.fetch_every = fetch_every
        self.started_at = time.time()
        self.running = _git(self.root, "rev-parse", "HEAD")     # the code this process serves
        self.restart = restart or restart_board
        self.fetched_at: float | None = None
        self.error: str | None = None
        self.restarting = False
        self._state: tuple[float, dict] | None = None
        self._lock = threading.Lock()

    # ---- looking -------------------------------------------------------------------

    def target(self) -> str:
        """The remote's main branch: what `origin/HEAD` points at, `main` when the clone does not say."""
        head = _git(self.root, "symbolic-ref", "--short", f"refs/remotes/{REMOTE}/HEAD")
        return head.split("/", 1)[1] if head and "/" in head else "main"

    def fetch(self) -> bool:
        """Ask the remote for its main branch. A failure (offline, no remote) is kept as a note, not raised."""
        if self.running is None:
            return False
        target = self.target()
        ok = _git(self.root, "fetch", "--quiet", REMOTE, f"+refs/heads/{target}:refs/remotes/{REMOTE}/{target}") is not None
        with self._lock:
            self.error = None if ok else f"`{REMOTE}/{target}` war nicht erreichbar"
            if ok:
                self.fetched_at = time.time()
            self._state = None
        return ok

    def start(self) -> "Version":
        """Look at the remote in the background, now and every few minutes."""
        def loop():
            while True:
                self.fetch()
                time.sleep(self.fetch_every)
        threading.Thread(target=loop, name="board-version", daemon=True).start()
        return self

    def state(self, fresh: bool = False) -> dict:
        """What the app bar shows. Read from the checkout, without the network."""
        with self._lock:
            if not fresh and self._state and time.time() - self._state[0] < LOCAL_EVERY:
                return self._state[1]
        state = self._read()
        with self._lock:
            self._state = (time.time(), state)
        return state

    def _read(self) -> dict:
        root, running = self.root, self.running
        base = {"running": _short(running), "started_at": self.started_at, "checked_at": self.fetched_at,
                "error": self.error, "restarting": self.restarting, "behind": 0, "pending": 0, "can_update": False,
                "can_restart": False, "blocked": [], "message": ""}
        if running is None:
            return {**base, "git": False,
                    "message": "Das Board läuft nicht aus einem Git-Checkout: Es kann seinen Stand nicht prüfen."}
        target = self.target()
        head = _git(root, "rev-parse", "HEAD")
        latest = _git(root, "rev-parse", "--verify", "--quiet", f"refs/remotes/{REMOTE}/{target}")
        branch = _git(root, "symbolic-ref", "--short", "-q", "HEAD")     # None: no branch checked out
        dirty = [line for line in (_git(root, "status", "--porcelain", "--untracked-files=no") or "").splitlines() if line]
        count = lambda spec: int(_git(root, "rev-list", "--count", spec) or 0)
        behind = count(f"{running}..{latest}") if latest else 0          # what the running code lacks
        todo = count(f"{head}..{latest}") if latest and head else 0       # what the checkout lacks
        ahead = count(f"{latest}..{head}") if latest and head else 0      # commits of its own
        newer = bool(head and head != running)                            # the files are newer than the process

        blocked = []
        if todo:
            if branch != target:
                blocked.append(f"Der Checkout steht auf dem Branch `{branch}`, nicht auf `{target}`." if branch else
                               f"Im Checkout ist kein Branch ausgecheckt, sondern ein einzelner Commit (`{_short(head)}`).")
            if dirty:
                blocked.append(f"Im Checkout liegen Änderungen, die nicht committet sind ({len(dirty)} "
                               f"{'Datei' if len(dirty) == 1 else 'Dateien'}).")
            if ahead and branch == target:
                blocked.append(f"Der Checkout hat {_commits(ahead)}, die nicht auf `{REMOTE}/{target}` liegen.")
        can_update = bool(todo) and not blocked
        if behind:
            message = f"Board läuft auf `{_short(running)}`, `{target}` ist {_commits(behind)} weiter"
        elif newer:
            message = f"Board läuft auf `{_short(running)}`, im Checkout liegt schon `{_short(head)}`"
        else:
            message = ""
        return {**base, "git": True, "target": target, "checkout": _short(head), "branch": branch,
                "latest": _short(latest), "behind": behind, "pending": todo, "ahead": ahead, "dirty": len(dirty),
                "newer_on_disk": newer, "can_update": can_update, "can_restart": newer and not can_update,
                "blocked": blocked, "message": message, "root": str(root)}

    # ---- acting --------------------------------------------------------------------

    def update(self) -> dict:
        """Fast-forward the checkout to the remote's main branch and restart the board on it.

        Only a clean checkout of main that can fast-forward is touched. A checkout that already holds newer code
        than the process (someone pulled by hand) is only restarted.
        """
        if self.running is None:
            raise UpdateError("Das Board läuft nicht aus einem Git-Checkout.")
        self.fetch()
        state = self.state(fresh=True)
        if state["pending"] and state["blocked"]:
            if not state["newer_on_disk"]:
                raise UpdateError("Aktualisieren geht nicht: " + " ".join(state["blocked"]))
        elif state["pending"]:
            target = state["target"]
            if _git(self.root, "merge", "--ff-only", "--quiet", f"refs/remotes/{REMOTE}/{target}") is None:
                raise UpdateError(f"`git merge --ff-only {REMOTE}/{target}` ist fehlgeschlagen; der Checkout ist unverändert.")
            state = self.state(fresh=True)
        if not state["newer_on_disk"]:
            if self.error:
                raise UpdateError(f"{self.error}: Ob es Neues gibt, ist nicht bekannt.")
            return {"ok": True, "restarting": False, "message": "Das Board ist auf dem neuesten Stand.", "version": state}
        self.restarting = True
        with self._lock:
            self._state = None
        threading.Timer(RESTART_AFTER, self.restart).start()
        return {"ok": True, "restarting": True, "to": state["checkout"],
                "message": f"Das Board startet mit `{state['checkout']}` neu.", "version": self.state(fresh=True)}


# ---- restarting ----------------------------------------------------------------------

def launchd_service() -> str | None:
    """The launchd service this process is, as `gui/<uid>/<label>` (setup/install-board-service.sh), else None."""
    label = os.environ.get("XPC_SERVICE_NAME") or ""
    if sys.platform != "darwin" or not re.fullmatch(r"[A-Za-z0-9_.-]+", label) or label == "0":
        return None
    service = f"gui/{os.getuid()}/{label}"
    try:
        out = subprocess.run(["launchctl", "print", service], text=True, capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    pid = re.search(r"^\s*pid = (\d+)\s*$", out.stdout, re.M)
    return service if out.returncode == 0 and pid and int(pid.group(1)) == os.getpid() else None


def restart_board() -> None:
    """Start the board again on the code that is in the checkout now.

    As a launchd service: launchd ends this process and starts a new one. Started by hand: this process replaces
    itself with a fresh one, in the same terminal and with the same arguments.
    """
    service = launchd_service()
    if service:
        print(f"[factory] Board startet neu ({service})", flush=True)
        subprocess.Popen(["launchctl", "kickstart", "-k", service], start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return
    print("[factory] Board startet neu", flush=True)
    args = getattr(sys, "orig_argv", None) or [sys.executable, "-m", "factory", *sys.argv[1:]]
    os.execv(sys.executable, [sys.executable, *args[1:]])
