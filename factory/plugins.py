"""Skill packs: fetched once, pinned to a commit, loaded only by stations that name them.

A pack is a git repository (plugins.<name>.repo at plugins.<name>.ref). Most keep their plugin at the top; one that
lives in a folder of a larger repository names it with `path` (frontend-design sits in
anthropics/claude-plugins-official under plugins/frontend-design). A pack whose skills call their own scripts names
those under `commands`, with {dir} for the plugin folder: a run that loads the pack and may write may start them,
and no others. A pack with `kind: reference` is no plugin but a folder of documents (awesome-design-md: design systems
of known products): a role that names it under `references` gets the folder to read, nothing is loaded. A clone or fetch that fails is tried again: a short network error at the start of a run must not
cost the run its skills. A pack that still cannot be fetched is left out, and the run goes on without its skills.
"""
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


def plugin_dir(cfg: dict, workdir: Path, name: str) -> Path:
    """The folder to load: the clone, or the folder in it that `path` names."""
    spec = (cfg.get("plugins") or {}).get(name) or {}
    sub = str(spec.get("path") or "").strip("/")
    return plugin_root(workdir) / name / sub if sub else plugin_root(workdir) / name


def source(spec: dict) -> str:
    """Where a pack is cloned from: `owner/name` on GitHub."""
    return f"https://github.com/{spec['repo']}.git"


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


def _there(spec: dict, dest: Path) -> bool:
    """True when the pack is checked out at its pinned commit, with the folder `path` names."""
    sub = str(spec.get("path") or "").strip("/")
    return _head(dest) == spec["ref"] and (not sub or (dest / sub).is_dir())


def _get(spec: dict, dest: Path) -> tuple[str, bool]:
    """One try to have the pack's pinned commit checked out in dest. With `path`, only that folder of the repository
    is written to disk (a pack in a collection of many does not bring the others along). Returns what went wrong
    (empty when it worked) and whether another try can help."""
    sub, ref = str(spec.get("path") or "").strip("/"), spec["ref"]
    if not _head(dest):
        shutil.rmtree(dest, ignore_errors=True)   # nothing there, or what a clone that broke off left behind
        ok, error = _git("clone", "--quiet", "--filter=blob:none", *(["--no-checkout"] if sub else []), source(spec), str(dest))
        if not ok:
            shutil.rmtree(dest, ignore_errors=True)
            return f"git clone: {error}", True
        if sub and not _git("sparse-checkout", "set", sub, cwd=dest)[0]:
            return "git sparse-checkout failed", False
    if not _git("checkout", "--quiet", "--detach", ref, cwd=dest)[0]:   # else the clone has the commit already
        ok, error = _git("fetch", "--quiet", "origin", ref, cwd=dest)
        if not ok:
            return f"git fetch: {error}", True
        ok, error = _git("checkout", "--quiet", "--detach", ref, cwd=dest)
        if not ok:
            return f"git checkout: {error}", False
    if sub and not (dest / sub).is_dir():
        return f"no folder {sub} at {ref[:7]}", False
    return "", False


def fetch(cfg: dict, workdir: Path) -> list[str]:
    """Have every enabled skill pack checked out at its pinned commit; returns the packs that are there. A pack
    that is there already costs no network call. A clone or fetch that fails is tried again."""
    done = []
    root = plugin_root(workdir)
    root.mkdir(parents=True, exist_ok=True)
    for name, spec in (cfg.get("plugins") or {}).items():
        if not spec.get("enabled") or (spec.get("kind") == "reference" and not read_by_a_running_role(cfg, name)):
            continue
        dest = root / name
        if not _there(spec, dest):
            error, tries = "", 0
            for wait in (0.0, *WAITS):
                if wait:
                    print(f"[factory] plugin {name}: {error}; next try in {wait:.0f} s", flush=True)
                    time.sleep(wait)
                tries += 1
                error, again = _get(spec, dest)
                if not error or not again:
                    break
            if error:
                # A pack at another commit than the pinned one must not be loaded: without its folder it counts as
                # missing (available), its skills are not offered, and the ticket runs without them.
                shutil.rmtree(dest, ignore_errors=True)
                print(f"[factory] plugin {name} not fetched, stations run without it: {spec['repo']} @ "
                      f"{spec['ref'][:12]}, {tries} {'tries' if tries > 1 else 'try'}: {error}", flush=True)
                continue
        done.append(name)
    return done


def available(cfg: dict, workdir: Path, name: str) -> bool:
    spec = (cfg.get("plugins") or {}).get(name) or {}
    return bool(spec.get("enabled")) and plugin_dir(cfg, workdir, name).is_dir()


def commands(cfg: dict, workdir: Path, names: list[str]) -> list[str]:
    """The scripts of the loaded packs that a run may start, with {dir} filled in."""
    out = []
    for name in names:
        spec = (cfg.get("plugins") or {}).get(name) or {}
        folder = str(plugin_dir(cfg, workdir, name))
        out += [c.replace("{dir}", folder) for c in spec.get("commands") or []]
    return out


# Roles that run only when a switch of the pipeline is on: a reference pack only they read is not fetched otherwise.
SWITCHED = {"designer": "design", "design_check": "design_check"}


def read_by_a_running_role(cfg: dict, name: str) -> bool:
    """Whether a role that runs reads the reference pack (roles.<role>.references)."""
    modes = (cfg.get("pipeline") or {}).get("modes") or {}
    return any(name in (rc.get("references") or []) and (role not in SWITCHED or (modes.get(SWITCHED[role]) or "off") != "off")
               for role, rc in (cfg.get("roles") or {}).items())


def is_reference(cfg: dict, name: str) -> bool:
    """A reference pack is a folder of documents (kind: reference), never a plugin to load."""
    return ((cfg.get("plugins") or {}).get(name) or {}).get("kind") == "reference"


def references(cfg: dict, workdir: Path, rc: dict) -> list[tuple[str, Path, str]]:
    """The reference packs a role reads (roles.<role>.references) that are there: name, folder, note for the prompt.
    One that is switched off or was not fetched drops out, like a skill pack."""
    out = []
    for name in rc.get("references") or []:
        if is_reference(cfg, name) and available(cfg, workdir, name):
            spec = (cfg.get("plugins") or {}).get(name) or {}
            out.append((name, plugin_dir(cfg, workdir, name), " ".join(str(spec.get("note") or "").split())))
    return out


def needed_by(rc: dict) -> list[str]:
    """Plugin names a role refers to, through 'plugin:skill' entries or a '/plugin:command' entry."""
    names = [s.split(":", 1)[0] for s in (rc.get("skills") or []) + (rc.get("sensitive_skills") or []) if ":" in s]
    entry = rc.get("entry") or ""
    if entry.startswith("/") and ":" in entry:
        names.append(entry[1:].split(":", 1)[0])
    return sorted(set(names))
