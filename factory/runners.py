"""How many self-hosted runners a project has on this machine, and changing that number.

GitHub gives a runner one job at a time, so a project with three runners works on at most three tickets at once;
the rest wait with their job queued. The settings page sets the number per project and this module adds or
removes runners on the machine the board runs on.

A runner lives in a folder in the home directory (~/actions-runner-<name>-<n>) and runs as a LaunchAgent. A new
one is a copy of a runner of the same project that is already here (its program files, not its registration),
registered with a short-lived token from GitHub under the next free number and with that runner's labels, so the
jobs that ask for those labels can use it. The first runner of a project is set up by hand (README); without one
there is nothing to copy from.

Removing takes the highest numbers first and only runners that are idle on GitHub: a busy one is left and the
answer says so. Its LaunchAgent is uninstalled, the runner unregistered and its folder deleted.

On macOS Spotlight indexes every new file, and a runner's work folder is nothing but new files: checkouts and build
output, again for every job. With many runners its indexer (mds_stores) took a quarter of a CPU. A
`.metadata_never_index` file in each runner's `_work` folder keeps Spotlight out, needs no administrator, and is
written for every runner this module adds and for every runner here when the board starts.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

MAX_RUNNERS = 12              # per project and machine; more is a typo rather than a plan
SKIP = {"_work", "_diag"}                                    # the work and the logs
# The registration: .runner, .credentials, .credentials_rsaparams and .service, plus what newer runners write next to
# them (.runner_migrated, .credentials_migrated) and the .old copies a self-update leaves. config.sh refuses a folder
# that still holds any of them ("already configured").
REGISTRATION = re.compile(r"^\.(runner|credentials|service)([._].*)?$")
RUNNER_ENV = (".path", ".env")                               # the PATH and variables the runner gives its jobs
NUMBERED = re.compile(r"^(.*?)-?(\d+)$")
NEVER_INDEX = ".metadata_never_index"                       # Spotlight leaves a folder with this file alone
MACOS = sys.platform == "darwin"


def _run(args: list[str], cwd: Path | None = None, timeout: int = 300) -> subprocess.CompletedProcess:
    return subprocess.run(args, cwd=cwd, text=True, capture_output=True, timeout=timeout)


def _gh(*args: str, run=_run) -> str:
    proc = run(["gh", "api", *args], timeout=60)
    if proc.returncode:
        raise RuntimeError((proc.stderr or proc.stdout).strip()[:300] or "gh api schlug fehl")
    return proc.stdout


def local(repo: str, home: Path | None = None) -> list[dict]:
    """The runner folders of this repo here: name, folder and number, sorted by number."""
    out = []
    for folder in sorted((home or Path.home()).glob("actions-runner*")):
        try:
            info = json.loads((folder / ".runner").read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if str(info.get("gitHubUrl") or "").rstrip("/").lower().endswith("/" + repo.lower()):
            m = NUMBERED.match(str(info.get("agentName") or ""))
            out.append({"name": info.get("agentName") or folder.name, "folder": folder, "number": int(m.group(2)) if m else 0})
    return sorted(out, key=lambda r: (r["number"], r["name"]))


def keep_out_of_spotlight(folder: Path) -> bool:
    """Put the marker that keeps Spotlight out into the runner's work folder (macOS only). True when it was written
    now, False when it was there already or this is not a Mac."""
    if not MACOS:
        return False
    marker = folder / "_work" / NEVER_INDEX
    if marker.exists():
        return False
    marker.parent.mkdir(exist_ok=True)   # the runner makes _work at its first job; it keeps a folder that is there
    marker.touch()
    return True


def spotlight_off_everywhere(home: Path | None = None) -> list[str]:
    """Keep Spotlight out of the work folder of every registered runner here, of every project, including the
    first runner of a project that was set up by hand. Returns the folders that got the marker now."""
    done = []
    for folder in sorted((home or Path.home()).glob("actions-runner*")):
        if (folder / ".runner").is_file():
            try:
                if keep_out_of_spotlight(folder):
                    done.append(folder.name)
            except OSError:
                pass   # a folder that cannot be written is the runner's business, not a reason to stop
    return done


def on_github(repo: str, run=_run) -> dict[str, dict]:
    """The repo's runners as GitHub sees them: name -> status, busy and custom labels."""
    data = json.loads(_gh(f"repos/{repo}/actions/runners?per_page=100", run=run) or "{}")
    return {r["name"]: {"id": r.get("id"), "status": r.get("status"), "busy": bool(r.get("busy")),
                        "labels": [x["name"] for x in r.get("labels") or [] if x.get("type") == "custom"]}
            for r in data.get("runners") or []}


def state(repo: str, home: Path | None = None, run=_run) -> dict:
    here = local(repo, home)
    try:
        remote, error = on_github(repo, run), ""
    except (RuntimeError, ValueError, subprocess.SubprocessError, OSError) as exc:
        remote, error = {}, str(exc)
    elsewhere = sorted(n for n in remote if n not in {r["name"] for r in here})
    return {"repo": repo, "count": len(here), "max": MAX_RUNNERS, "error": error,
            "runners": [{"name": r["name"], "folder": str(r["folder"]), **{k: v for k, v in (remote.get(r["name"]) or
                         {"status": "unbekannt", "busy": False}).items() if k in ("status", "busy")}} for r in here],
            "elsewhere": [{"name": n, "status": remote[n]["status"], "busy": remote[n]["busy"]} for n in elsewhere]}


def _next(here: list[dict]) -> tuple[str, Path, int]:
    """Name and folder of the next runner, numbered after the highest one here and named like it."""
    last = here[-1]
    n = max(r["number"] for r in here) + 1
    name_m, folder_m = NUMBERED.match(last["name"]), NUMBERED.match(last["folder"].name)
    name = f"{name_m.group(1)}-{n}" if name_m else f"{last['name']}-{n}"
    folder = last["folder"].with_name(f"{folder_m.group(1)}-{n}" if folder_m else f"{last['folder'].name}-{n}")
    return name, folder, n


def add(repo: str, home: Path | None = None, run=_run) -> str:
    here = local(repo, home)
    if not here:
        raise RuntimeError(f"Auf diesem Rechner gibt es noch keinen Runner von {repo}, von dem ein neuer kopiert werden kann; "
                           "den ersten richtest du von Hand ein (README, eigener Runner).")
    name, folder, _ = _next(here)
    if folder.exists():
        raise RuntimeError(f"{folder} gibt es schon; räum den Ordner auf oder lösche ihn, dann noch einmal.")
    labels = []
    try:
        labels = (on_github(repo, run).get(here[-1]["name"]) or {}).get("labels") or []
    except (RuntimeError, ValueError):
        pass
    folder.mkdir()
    try:
        for entry in here[-1]["folder"].iterdir():   # program files only; on APFS cp -c clones without extra space
            if entry.name not in SKIP and not REGISTRATION.match(entry.name):
                proc = run(["cp", "-cR", str(entry), str(folder / entry.name)], timeout=600)
                if proc.returncode:
                    proc = run(["cp", "-R", str(entry), str(folder / entry.name)], timeout=600)
                if proc.returncode:
                    raise RuntimeError(f"Kopieren schlug fehl: {(proc.stderr or '').strip()[:200]}")
        try:
            keep_out_of_spotlight(folder)
        except OSError:
            pass   # Spotlight only costs time; the runner works without the marker
        token = json.loads(_gh("-X", "POST", f"repos/{repo}/actions/runners/registration-token", run=run))["token"]
        args = ["./config.sh", "--unattended", "--url", f"https://github.com/{repo}", "--token", token, "--name", name,
                "--work", "_work"]
        if labels:
            args += ["--labels", ",".join(labels)]
        # config.sh writes .path and .env anew from the environment it runs in. Started from the board, that is the
        # board service's bare PATH, and the new runner would not find claude, node or the factory's Python: the runner
        # copied from knows the PATH its jobs need, so its files are put back before the service starts.
        keep = {n: (here[-1]["folder"] / n).read_bytes() for n in RUNNER_ENV if (here[-1]["folder"] / n).is_file()}
        for step in (args, ["./svc.sh", "install"], ["./svc.sh", "start"]):
            proc = run(step, cwd=folder, timeout=300)
            if proc.returncode:
                raise RuntimeError(f"{step[0]} {step[1] if step[0] == './svc.sh' else ''}".strip()
                                   + f" schlug fehl: {(proc.stderr or proc.stdout).strip()[-300:]}")
            if step is args:
                for n, data in keep.items():
                    (folder / n).write_bytes(data)
    except BaseException:
        if not (folder / ".runner").exists():   # nothing registered yet: leave no half folder behind
            shutil.rmtree(folder, ignore_errors=True)
        raise
    return name


def remove(repo: str, home: Path | None = None, run=_run) -> str | None:
    """Removes the highest-numbered idle runner; None when every runner here is busy."""
    here = local(repo, home)
    remote = on_github(repo, run)
    idle = [r for r in here if not (remote.get(r["name"]) or {}).get("busy")]
    if not idle:
        return None
    runner = idle[-1]
    folder = runner["folder"]
    for step in (["./svc.sh", "stop"], ["./svc.sh", "uninstall"]):
        run(step, cwd=folder, timeout=120)   # a service that is already gone is fine
    token = json.loads(_gh("-X", "POST", f"repos/{repo}/actions/runners/remove-token", run=run))["token"]
    proc = run(["./config.sh", "remove", "--token", token], cwd=folder, timeout=300)
    if proc.returncode:
        raise RuntimeError(f"Abmelden von {runner['name']} schlug fehl: {(proc.stderr or proc.stdout).strip()[-300:]}")
    shutil.rmtree(folder, ignore_errors=True)
    return runner["name"]


def scale(repo: str, count: int, home: Path | None = None, run=_run, say=lambda text: None) -> dict:
    """Adds or removes runners one by one until the repo has `count` here, or a busy runner is in the way."""
    if not 0 <= count <= MAX_RUNNERS:
        raise ValueError(f"Zwischen 0 und {MAX_RUNNERS} Runner.")
    added, removed, note = [], [], ""
    while True:
        have = len(local(repo, home))
        if have < count:
            say(f"richte Runner {have + 1} von {count} ein …")
            added.append(add(repo, home, run))
        elif have > count:
            say(f"nehme Runner {have} weg …")
            name = remove(repo, home, run)
            if name is None:
                note = f"{have - count} weitere laufen gerade einen Job; die nimmst du weg, wenn sie fertig sind."
                break
            removed.append(name)
        else:
            break
    parts = ([f"eingerichtet: {', '.join(added)}"] if added else []) + ([f"entfernt: {', '.join(removed)}"] if removed else [])
    message = (f"{repo} hat jetzt {len(local(repo, home))} Runner auf diesem Rechner"
               + (f" ({'; '.join(parts)})" if parts else "") + "." + (" " + note if note else ""))
    return {"ok": True, "added": added, "removed": removed, "message": message}


class Scaler:
    """One change at a time per machine, in the background; the page asks for the status until it is done."""

    def __init__(self, home: Path | None = None, run=_run):
        self.home, self.run = home, run
        self.lock = threading.Lock()
        self.jobs: dict[str, dict] = {}

    def start(self, repo: str, count: int) -> dict:
        if not 0 <= int(count) <= MAX_RUNNERS:
            return {"error": f"Zwischen 0 und {MAX_RUNNERS} Runner."}
        if not self.lock.acquire(blocking=False):
            return {"error": "Es ändert sich schon die Zahl der Runner; warte, bis das fertig ist."}
        job = self.jobs[repo] = {"running": True, "step": "beginnt …", "started": time.time()}

        def work():
            try:
                job.update(scale(repo, int(count), self.home, self.run, say=lambda text: job.update(step=text)))
            except Exception as exc:
                job.update(error=str(exc)[:600])
            finally:
                job.update(running=False, step="")
                self.lock.release()
        threading.Thread(target=work, daemon=True, name=f"runners-{repo}").start()
        return {"ok": True, "status": self.status(repo)}

    def status(self, repo: str) -> dict:
        return dict(self.jobs.get(repo) or {"running": False})
