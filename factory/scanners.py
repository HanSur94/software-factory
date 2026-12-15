"""The security station's scanners (factory/security.py): programs that find problems without a model.

Only the scanners present on the runner run. A missing one is skipped with a note, never a failure, and so is one that
breaks or prints what cannot be read. Their output is cut down to what the station needs, one finding each:

    {"tool", "rule", "severity" (low, medium, high, critical), "kind" (code, dependency, secret), "file", "line",
     "message", "package", "fixed_in", "fingerprint"}

A secret scanner's match is never kept: only its rule, file and line, so no secret travels into a prompt, a log, a pull
request or the state branch. The fingerprint names a finding across runs (without the line, which moves with every
edit above it), so a finding that already has a pull request or an issue is not fixed again.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

KNOWN = ("semgrep", "bandit", "pip-audit", "npm-audit", "gitleaks")
PROGRAM = {"semgrep": "semgrep", "bandit": "bandit", "pip-audit": "pip-audit", "npm-audit": "npm", "gitleaks": "gitleaks"}
DEPENDENCY = ("pip-audit", "npm-audit")   # these look at manifests: after a merge only when it changed one
MANIFESTS = ("requirements", "pyproject.toml", "setup.py", "setup.cfg", "Pipfile", "poetry.lock", "uv.lock",
             "package.json", "package-lock.json")
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", ".factory", ".github"}
SEVERITY = {"info": "low", "low": "low", "warning": "medium", "moderate": "medium", "medium": "medium",
            "error": "high", "high": "high", "critical": "critical"}


def severity(text) -> str:
    return SEVERITY.get(str(text or "").lower(), "medium")


def fingerprint(f: dict) -> str:
    key = "|".join(str(f.get(k) or "") for k in ("kind", "tool", "rule", "file", "package"))
    return hashlib.sha1(key.encode()).hexdigest()[:12]


def finding(tool: str, rule: str, kind: str, file: str = "", line=None, message: str = "", sev="medium",
            package: str = "", fixed_in: str = "") -> dict:
    f = {"tool": tool, "rule": str(rule or "")[:120], "severity": severity(sev), "kind": kind,
         "file": relpath(file),
         "line": int(line) if str(line or "").isdigit() else None, "message": " ".join(str(message or "").split())[:300],
         "package": str(package or ""), "fixed_in": str(fixed_in or "")}
    f["fingerprint"] = fingerprint(f)
    return f


def relpath(path) -> str:
    """A path as the scanners print it, as git names it: without a leading "./"."""
    text = str(path or "")
    while text.startswith("./"):
        text = text[2:]
    return text


def manifest(path: str) -> bool:
    name = Path(path).name
    return any(name.startswith(m) if m == "requirements" else name == m for m in MANIFESTS)


def _files(root: Path, pattern: str, depth: int = 3) -> list[Path]:
    """Files of this name below root, at most `depth` folders deep, outside vendored and generated folders."""
    out = []
    for path in sorted(Path(root).rglob(pattern)):
        rel = path.relative_to(root)
        if len(rel.parts) - 1 > depth or any(p in SKIP_DIRS for p in rel.parts[:-1]):
            continue
        out.append(path)
    return out


def _run(cmd: list[str], cwd: Path, timeout: float) -> tuple[int, str, str]:
    # The scanners start with the job's environment minus every token: none of them needs one.
    env = {k: v for k, v in os.environ.items() if not any(s in k for s in ("TOKEN", "KEY", "SECRET", "PASSWORD"))}
    proc = subprocess.run(cmd, cwd=str(cwd), text=True, capture_output=True, timeout=timeout, env=env)
    return proc.returncode, proc.stdout, proc.stderr


# ---- one function per scanner: (findings, note or "") ---------------------------------------------------------------

def semgrep(root: Path, files: list[str] | None, timeout: float, config: str = "p/default") -> list[dict]:
    targets = files if files is not None else ["."]
    if not targets:
        return []
    _, out, _ = _run(["semgrep", "scan", "--json", "--quiet", "--metrics=off", f"--config={config}", *targets], root, timeout)
    data = json.loads(out)
    return [finding("semgrep", r.get("check_id"), "code", r.get("path"), (r.get("start") or {}).get("line"),
                    (r.get("extra") or {}).get("message"), (r.get("extra") or {}).get("severity"))
            for r in data.get("results") or []]


def bandit(root: Path, files: list[str] | None, timeout: float) -> list[dict]:
    targets = [f for f in files if f.endswith(".py")] if files is not None else ["-r", "."]
    if not targets:
        return []
    _, out, _ = _run(["bandit", "-f", "json", "-q", *targets], root, timeout)
    data = json.loads(out)
    return [finding("bandit", r.get("test_id"), "code", r.get("filename"), r.get("line_number"), r.get("issue_text"),
                    r.get("issue_severity")) for r in data.get("results") or []]


def pip_audit(root: Path, files: list[str] | None, timeout: float) -> list[dict]:
    found = []
    for req in _files(root, "requirements*.txt"):
        _, out, _ = _run(["pip-audit", "-r", str(req), "--format", "json", "--progress-spinner", "off"], root, timeout)
        data = json.loads(out)
        deps = data.get("dependencies") if isinstance(data, dict) else data
        for dep in deps or []:
            for v in dep.get("vulns") or []:
                found.append(finding("pip-audit", v.get("id"), "dependency", str(req.relative_to(root)), None,
                                     f"{dep.get('name')} {dep.get('version')}: {v.get('description') or v.get('id')}",
                                     "high", dep.get("name"), ", ".join(v.get("fix_versions") or [])))
    return found


def npm_audit(root: Path, files: list[str] | None, timeout: float) -> list[dict]:
    found = []
    for lock in _files(root, "package-lock.json"):
        _, out, _ = _run(["npm", "audit", "--json", "--package-lock-only"], lock.parent, timeout)
        data = json.loads(out)
        for name, v in (data.get("vulnerabilities") or {}).items():
            via = [x for x in v.get("via") or [] if isinstance(x, dict)]
            title = via[0].get("title") if via else "vulnerable through " + ", ".join(str(x) for x in v.get("via") or [])
            rule = (via[0].get("url") or "").rsplit("/", 1)[-1] if via else ""
            fix = v.get("fixAvailable")
            found.append(finding("npm-audit", rule or name, "dependency", str(lock.relative_to(root)), None,
                                 f"{name} {v.get('range') or ''}: {title}", v.get("severity"), name,
                                 fix.get("version", "") if isinstance(fix, dict) else ("yes" if fix else "")))
    return found


def gitleaks(root: Path, files: list[str] | None, timeout: float) -> list[dict]:
    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp) / "report.json"
        _run(["gitleaks", "detect", "--no-git", "--source", ".", "--redact", "--no-banner", "--report-format", "json",
              "--report-path", str(report)], root, timeout)
        data = json.loads(report.read_text()) if report.exists() and report.read_text().strip() else []
    wanted = set(files) if files is not None else None
    out = []
    for r in data or []:
        path = str(r.get("File") or "")
        if wanted is not None and relpath(path) not in wanted:
            continue
        # Only the rule, the place and the rule's own description: never "Secret" or "Match".
        out.append(finding("gitleaks", r.get("RuleID"), "secret", path, r.get("StartLine"),
                           r.get("Description") or "a secret in the code", "high"))
    return out


RUNNERS = {"semgrep": semgrep, "bandit": bandit, "pip-audit": pip_audit, "npm-audit": npm_audit, "gitleaks": gitleaks}


def available(name: str) -> bool:
    return bool(shutil.which(PROGRAM.get(name, name)))


def run_all(names, root: Path, files: list[str] | None = None, timeout: float = 600,
            semgrep_config: str = "p/default") -> tuple[list[dict], list[str], list[str]]:
    """Run every named scanner that is installed. files: the changed files of one pull request, or None for the whole
    repository. Returns (findings, the scanners that ran, notes on the ones that did not)."""
    findings, ran, notes = [], [], []
    for name in names or []:
        if name not in RUNNERS:
            notes.append(f"{name}: unknown scanner, skipped (known: {', '.join(KNOWN)})")
            continue
        if not available(name):
            notes.append(f"{name}: not installed on this runner, skipped")
            continue
        if name in DEPENDENCY and files is not None and not any(manifest(f) for f in files):
            notes.append(f"{name}: the change touches no dependency file, skipped")
            continue
        try:
            if name == "semgrep":
                got = semgrep(root, files, timeout, semgrep_config)
            else:
                got = RUNNERS[name](root, files, timeout)
        except subprocess.TimeoutExpired:
            notes.append(f"{name}: did not finish within {timeout:.0f} s, skipped")
            continue
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            notes.append(f"{name}: its output could not be read ({type(exc).__name__}), skipped")
            continue
        ran.append(name)
        findings += got
    seen, unique = set(), []
    for f in findings:   # one scanner may report the same rule twice on one file: one finding
        key = (f["fingerprint"], f["line"])
        if key not in seen:
            seen.add(key)
            unique.append(f)
    return unique, ran, notes
