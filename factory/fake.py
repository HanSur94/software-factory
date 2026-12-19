"""Dry run: canned station outputs instead of model calls.

Exercises the whole pipeline, including GitHub plumbing, without spending
tokens. Switched on with FACTORY_FAKE_AGENT=1. Says nothing about whether the
prompts work.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

# A dry run of a wave: an issue whose title says "wave of 3" gets a plan of three tasks that do not depend on each
# other, so the worker jobs of pipeline.distributed_workers can be tried on real runners without a model call.
WAVE = re.compile(r"\bwave of ([2-6])\b", re.I)
PART = "FACTORY_DRYRUN_{}.md"
# The smallest PNG there is (1×1 pixel): the designer's picture in a dry run.
PNG = bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f"
                    "15c4890000000b49444154789c63f80f040009fb03fdfb5e6b2b0000000049454e44ae426082")


def _wave(values: dict) -> int:
    try:
        title = json.loads(Path(values["ticket_path"]).read_text()).get("title") or ""
    except (KeyError, OSError, ValueError):
        return 0
    found = WAVE.search(title)
    return int(found.group(1)) if found else 0


def run(role: str, values: dict, cwd: Path, out: Path | None) -> None:
    if role == "intake":
        out.write_text(json.dumps({
            "schema": "ticket/1", "id": int(values["issue_number"]), "title": str(values["issue_title"]),
            "status": "ready", "mandate": "Dry run: no model was asked.",
            "acceptance": ["The pipeline runs from intake to delivery."], "size": "S", "sensitive": False,
        }, indent=2))
    elif role == "planner" and _wave(values):
        tasks = "".join(
            f"  - id: T{n}\n    title: Leave dry run marker {n}\n    goal: Prove that a wave of worker jobs lands on the ticket branch.\n"
            f"    acceptance: [\"{PART.format('T' + str(n))} exists\"]\n    files: [{PART.format('T' + str(n))}]\n    depends_on: []\n"
            for n in range(1, _wave(values) + 1))
        out.write_text(f"---\nschema: plan/1\nticket: {values['ticket']}\nsummary: Dry run plan of a wave.\ntasks:\n{tasks}---\n\nDry run.\n")
    elif role == "planner":
        out.write_text(
            f"---\nschema: plan/1\nticket: {values['ticket']}\nsummary: Dry run plan.\n"
            "tasks:\n  - id: T1\n    title: Leave a dry run marker\n    goal: Prove that a change travels through the pipeline.\n"
            "    acceptance: [\"FACTORY_DRYRUN.md exists\"]\n    files: [FACTORY_DRYRUN.md]\n---\n\nDry run.\n")
    elif role == "backlog":
        out.write_text(json.dumps({"schema": "backlog/1", "proposals": []}))
    elif role == "plan_check":
        out.write_text(json.dumps({"schema": "plan-review/1", "verdict": "pass", "findings": []}))
    elif role == "implementer":
        part = PART.format(values.get("task_id"))   # a task of a dry-run wave leaves a file of its own
        marker = Path(cwd) / (part if part in str(values.get("task_files") or "") else "FACTORY_DRYRUN.md")
        previous = marker.read_text() if marker.exists() else "# Dry run\n"
        marker.write_text(previous + f"\n- pass {previous.count(chr(10) + '- pass') + 1}\n")
    elif role == "photographer":
        out.write_text("Dry run: no pictures taken.\n")
    elif role == "checks":
        out.write_text("Dry run: no triage.\n")
    elif role == "pr_fixer":
        # Resolve an open merge by keeping both sides, and leave a marker so that the round has something to push.
        import subprocess
        open_files = subprocess.run(["git", "diff", "--name-only", "--diff-filter=U"], cwd=cwd, capture_output=True, text=True).stdout.split()
        for name in open_files:
            path = Path(cwd) / name
            path.write_text("".join(line for line in path.read_text().splitlines(keepends=True)
                                    if not line.startswith(("<<<<<<< ", "=======", ">>>>>>> "))))
        if not open_files:
            marker = Path(cwd) / "FACTORY_FIX.md"
            marker.write_text((marker.read_text() if marker.exists() else "# Dry run fix\n") + "\n- fixed\n")
        out.write_text("Dry run: no model was asked.\n")
    elif role == "designer":
        # A spec, one picture as Pencil would export it (named after its frame) and the record of the round.
        folder = Path(values["folder"])
        folder.mkdir(parents=True, exist_ok=True)
        Path(values["spec"]).write_text("# Dry run design\n\n## T1 – Leave a dry run marker\n\n- The marker is there.\n")
        (folder / "dryRun1.png").write_bytes(PNG)
        out.write_text("---\nschema: design/1\nsummary: Dry run design.\npencil: true\ndesign_system: null\n"
                       "reference: null\nscreens:\n  - name: Dry run screen\n    node: dryRun1\n    tasks: [T1]\n"
                       "tasks:\n  - id: T1\n    section: \"T1 – Leave a dry run marker\"\n---\n\nDry run.\n")
    elif role == "design_check":
        out.write_text(json.dumps({"schema": "design-check/1", "verdict": "pass", "blocking": [], "minor": []}))
    elif role == "tester":
        # One screenshot, as the browser would save it, named in the report.
        Path(values["shots"]).mkdir(parents=True, exist_ok=True)
        (Path(values["shots"]) / "page-dry-run.png").write_bytes(PNG)
        out.write_text(json.dumps({"schema": "test-report/1", "verdict": "pass", "summary": "Dry run: no browser.",
                                   "criteria": [{"criterion": "The pipeline runs from intake to delivery.", "result": "pass",
                                                 "steps": "Opened the page.", "observed": "It is there.",
                                                 "pictures": [{"file": "page-dry-run.png", "caption": "Dry run page"}]}],
                                   "console_errors": [], "findings": []}))
    elif role in ("reviewer", "pr_reviewer"):
        out.write_text("---\nschema: review/1\nverdict: approve\nblocking: []\nminor: []\n---\n\nDry run.\n")
    elif role == "scenario_writer":
        out.write_text(json.dumps({"schema": "scenarios/1", "scenarios": [
            {"title": "Dry run", "user": "The owner wants to see the pipeline work.",
             "steps": ["Open the change"], "satisfied_when": ["It is there"]}]}))
    elif role == "judge":
        manifest = json.loads(Path(values["manifest_path"]).read_text())
        out.write_text(json.dumps({"schema": "judge-result/1",
                                   "results": [{"id": m["id"], "satisfied": True, "symptom": ""} for m in manifest]}))
    elif role == "security_triage":
        # Every scanner finding is taken as real and fixed, the dependencies in a group of their own.
        scan = json.loads(Path(values["scan_path"]).read_text())
        out.write_text(json.dumps({"schema": "security-triage/1", "summary": "Dry run: no model was asked.", "findings": [
            {"key": f"{f['tool']}:{f['rule']}:{f['file']}", "title": f"{f['rule']} in {f['file'] or f['package']}",
             "severity": f["severity"], "kind": f["kind"], "verdict": "fix", "reason": f["message"] or "dry run",
             "files": [f["file"]] if f["file"] else [], "fingerprints": [f["fingerprint"]],
             "group": "dependencies" if f["kind"] == "dependency" else "dry-run"} for f in scan["findings"]]}))
    elif role == "security":
        marker = Path(cwd) / "FACTORY_SECURITY_FIX.md"
        marker.write_text((marker.read_text() if marker.exists() else "# Dry run security fix\n") + "\n- fixed\n")
        out.write_text("---\nschema: security-fix/1\ntitle: Dry run fix\nrisk: Dry run.\nproof: Dry run.\n"
                       "change: A marker file.\nbehaviour_change: null\n---\n\nDry run: no model was asked.\n")
    elif role == "docs_triage":
        # One page needs a change: a dry-run page in the documentation folder.
        out.write_text(json.dumps({"schema": "docs-triage/1", "needed": True, "summary": "Dry run: no model was asked.",
                                   "pages": [{"path": "docs/factory-dry-run.md", "why": "Dry run."}]}))
    elif role == "docs_writer":
        page = Path(cwd) / "docs" / "factory-dry-run.md"
        page.parent.mkdir(parents=True, exist_ok=True)
        page.write_text((page.read_text() if page.exists() else "# Dry run documentation\n") + "\n- updated\n")
        out.write_text("---\nschema: docs-write/1\ntitle: Dry run documentation\nsummary: A dry-run page.\n"
                       "pages: [docs/factory-dry-run.md]\n---\n\nDry run: no model was asked.\n")
    else:
        raise ValueError(f"no dry run output for role {role}")
