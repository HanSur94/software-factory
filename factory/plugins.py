"""Skill packs: fetched once, pinned to a commit, loaded only by stations that name them."""
from __future__ import annotations

import shutil
import subprocess
import time
from pathlib import Path

WAITS = (2.0, 6.0)   # seconds before the second and the third try of a clone or fetch


class PluginError(RuntimeError):
    """A skill pack could not be fetched. The message names the pack, its repository and the commit."""


def plugin_root(workdir: Path) -> Path:
    return workdir / "plugins"


def _git(*args: str, cwd: Path | None = None) -> tuple[bool, str]:
    try:
        proc = subprocess.run(["git", *args], cwd=str(cwd) if cwd else None, text=True, capture_output=True, timeout=300)
    except subprocess.TimeoutExpired:
        return False, "timed out"
    return proc.returncode == 0, (proc.stdout if proc.returncode == 0 else proc.stderr).strip()[-300:]


def _head(dest: Path) -> str:
    """The commit a clone stands on; empty when there is no usable clone."""
    if not (dest / ".git").exists():
        return ""
    ok, out = _git("rev-parse", "--verify", "--quiet", "HEAD", cwd=dest)
    return out if ok else ""


def _get(dest: Path, repo: str, ref: str) -> str:
    """One try to have `ref` of `repo` checked out in dest. Empty when it worked, otherwise what git said."""
    if not _head(dest):
        shutil.rmtree(dest, ignore_errors=True)   # nothing there, or what a clone that broke off left behind
        ok, error = _git("clone", "--quiet", "--filter=blob:none", f"https://github.com/{repo}.git", str(dest))
        if not ok:
            shutil.rmtree(dest, ignore_errors=True)
            return f"git clone: {error}"
    if _git("checkout", "--quiet", "--detach", ref, cwd=dest)[0]:   # the clone has the commit already
        return ""
    ok, error = _git("fetch", "--quiet", "origin", ref, cwd=dest)
    if not ok:
        return f"git fetch: {error}"
    ok, error = _git("checkout", "--quiet", "--detach", ref, cwd=dest)
    return "" if ok else f"git checkout: {error}"


def fetch(cfg: dict, workdir: Path) -> list[str]:
    """Have every enabled skill pack checked out at its pinned commit. A pack that is there already costs no
    network call. A clone or fetch that fails is tried again: a short network error at the start of a run must
    not end the run. After the last try it raises PluginError."""
    done = []
    root = plugin_root(workdir)
    root.mkdir(parents=True, exist_ok=True)
    for name, spec in (cfg.get("plugins") or {}).items():
        if not spec.get("enabled"):
            continue
        dest = root / name
        if _head(dest) != spec["ref"]:
            error = ""
            for wait in (0.0, *WAITS):
                if wait:
                    print(f"[factory] plugin {name}: {error}; next try in {wait:.0f} s", flush=True)
                    time.sleep(wait)
                error = _get(dest, spec["repo"], spec["ref"])
                if not error:
                    break
            else:
                raise PluginError(f"Plugin {name} ({spec['repo']} @ {spec['ref'][:12]}) ließ sich nach "
                                  f"{len(WAITS) + 1} Versuchen nicht laden: {error}")
        done.append(name)
    return done


def available(cfg: dict, workdir: Path, name: str) -> bool:
    spec = (cfg.get("plugins") or {}).get(name) or {}
    return bool(spec.get("enabled")) and (plugin_root(workdir) / name).is_dir()


def needed_by(rc: dict) -> list[str]:
    """Plugin names a role refers to, through 'plugin:skill' entries or a '/plugin:command' entry."""
    names = [s.split(":", 1)[0] for s in (rc.get("skills") or []) + (rc.get("sensitive_skills") or []) if ":" in s]
    entry = rc.get("entry") or ""
    if entry.startswith("/") and ":" in entry:
        names.append(entry[1:].split(":", 1)[0])
    return sorted(set(names))
