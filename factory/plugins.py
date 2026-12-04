"""Skill packs: fetched once, pinned to a commit, loaded only by stations that name them.

A pack is a git repository (plugins.<name>.repo at plugins.<name>.ref). Most keep their plugin at the top; one that
lives in a folder of a larger repository names it with `path` (frontend-design sits in
anthropics/claude-plugins-official under plugins/frontend-design). A pack whose skills call their own scripts names
those under `commands`, with {dir} for the plugin folder: a run that loads the pack and may write may start them,
and no others. A pack that cannot be fetched is left out, and the run goes on without its skills.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path


def plugin_root(workdir: Path) -> Path:
    return workdir / "plugins"


def plugin_dir(cfg: dict, workdir: Path, name: str) -> Path:
    """The folder to load: the clone, or the folder in it that `path` names."""
    spec = (cfg.get("plugins") or {}).get(name) or {}
    sub = str(spec.get("path") or "").strip("/")
    return plugin_root(workdir) / name / sub if sub else plugin_root(workdir) / name


def fetch(cfg: dict, workdir: Path) -> list[str]:
    done = []
    root = plugin_root(workdir)
    root.mkdir(parents=True, exist_ok=True)
    for name, spec in (cfg.get("plugins") or {}).items():
        if not spec.get("enabled"):
            continue
        dest = root / name
        try:
            _fetch_one(spec, dest)
        except (subprocess.CalledProcessError, OSError) as exc:
            # A pack at another commit than the pinned one must not be loaded: without its folder it counts as
            # missing (available), its skills are not offered, and the ticket runs without them.
            shutil.rmtree(dest, ignore_errors=True)
            print(f"[factory] plugin {name} not fetched, stations run without it: {exc}", flush=True)
            continue
        done.append(name)
    return done


def source(spec: dict) -> str:
    """Where a pack is cloned from: `owner/name` on GitHub."""
    return f"https://github.com/{spec['repo']}.git"


def _fetch_one(spec: dict, dest: Path) -> None:
    """Clone one pack and check out its pinned commit. With `path`, only that folder of the repository is written
    to disk (a pack in a collection of many does not bring the others along)."""
    sub = str(spec.get("path") or "").strip("/")
    if not (dest / ".git").exists():
        shutil.rmtree(dest, ignore_errors=True)   # what an interrupted clone left
        subprocess.run(["git", "clone", "--quiet", "--filter=blob:none", *(["--no-checkout"] if sub else []),
                        source(spec), str(dest)], check=True)
        if sub:
            subprocess.run(["git", "sparse-checkout", "set", sub], cwd=dest, check=True)
    current = subprocess.run(["git", "rev-parse", "HEAD"], cwd=dest, text=True, capture_output=True).stdout.strip()
    if current != spec["ref"] or (sub and not (dest / sub).is_dir()):
        subprocess.run(["git", "fetch", "--quiet", "origin", spec["ref"]], cwd=dest, check=False)
        subprocess.run(["git", "checkout", "--quiet", "--detach", spec["ref"]], cwd=dest, check=True)
    if sub and not (dest / sub).is_dir():
        raise OSError(f"no folder {sub} at {spec['ref'][:7]}")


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


def needed_by(rc: dict) -> list[str]:
    """Plugin names a role refers to, through 'plugin:skill' entries or a '/plugin:command' entry."""
    names = [s.split(":", 1)[0] for s in (rc.get("skills") or []) + (rc.get("sensitive_skills") or []) if ":" in s]
    entry = rc.get("entry") or ""
    if entry.startswith("/") and ":" in entry:
        names.append(entry[1:].split(":", 1)[0])
    return sorted(set(names))
