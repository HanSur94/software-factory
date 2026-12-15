"""The security station (factory/security.py, factory/scanners.py): scanners first, the model sorts, a fix per finding
or small group on a branch of its own, unfixable findings to the owner, never a secret in what it writes."""
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

from conftest import sh
from test_maintenance import TODAY, Host, make_ctx

from factory import cli, fake, maintenance, scanners, security
from factory.config import load_config

SECRET = "ghp_" + "A1b2C3d4" * 5


def semgrep_json(*hits):
    return json.dumps({"results": [{"check_id": rule, "path": path, "start": {"line": line},
                                    "extra": {"message": msg, "severity": "ERROR"}} for rule, path, line, msg in hits]})


def scanner_stand_in(monkeypatch, installed=("semgrep",), outputs=None):
    """Only these scanners are installed; each prints what `outputs` gives it."""
    calls = []
    monkeypatch.setattr(scanners, "available", lambda name: name in installed)

    def run(cmd, cwd, timeout):
        calls.append(cmd)
        tool = cmd[0] if cmd[0] != "npm" else "npm-audit"
        out = (outputs or {}).get(tool, "{}")
        if tool == "gitleaks":
            report = Path(cmd[cmd.index("--report-path") + 1])
            report.write_text(out)
            return 1, "", ""
        return 1, out, ""
    monkeypatch.setattr(scanners, "_run", run)
    return calls


def merged(host, number, files, ref="feature", sha=None):
    pr = {"number": number, "title": f"Change {number}", "merged_at": "2026-12-15T10:00:00Z", "state": "closed",
          "merge_commit_sha": sha or "", "head": {"ref": ref}, "html_url": f"https://github.com/me/tiny/pull/{number}"}
    host.pulls[number], host.files[number] = pr, files
    return pr


def on(product, host=None, **sec):
    return make_ctx(product, host, maintenance={"security": {"enabled": True, **sec}}, pr_agent={"mode": "merge"})


def commit(product, name, text):
    (product.repo / name).parent.mkdir(parents=True, exist_ok=True)
    (product.repo / name).write_text(text)
    sh(product.repo, "git", "-c", "user.name=t", "-c", "user.email=t@example.com", "add", "-A")
    sh(product.repo, "git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", name)
    return sh(product.repo, "git", "rev-parse", "HEAD")


# ---- settings and what gets a run ------------------------------------------------------------------------------------

def test_the_station_is_off_by_default_and_the_documented_defaults_hold():
    conf = security.settings(load_config())
    assert conf["enabled"] is False and conf["merge"] == "review" and conf["merge_dependencies"] == "auto"
    assert conf["scanners"] == ["semgrep", "pip-audit", "npm-audit", "gitleaks"] and conf["budget_usd"] == 2.0
    assert security.every("7d") == timedelta(days=7) and security.every("12h") == timedelta(hours=12)
    assert security.every("off") is None and security.every(3) == timedelta(days=3)


def test_own_docs_only_and_codeless_pull_requests_are_skipped():
    conf = security.settings({"maintenance": {"security": {"enabled": True}}})
    skip = lambda ref, files: security.skip_reason(conf, {"head": {"ref": ref}}, files, "factory/")
    assert "own" in skip(f"factory/maint-security-{TODAY}", ["app.py"])
    assert "own" in skip(f"factory/maint-docs-{TODAY}", ["docs/a.md"])
    assert "documentation" in skip("feature", ["docs/guide.md", "README.md", "CHANGELOG.md"])
    assert "documentation" in skip("feature", ["notes/plan.md", "assets/logo.png"])
    assert skip("feature", []) == "no changed files"
    assert skip("factory/12-a-thing", ["README.md", "src/app.py"]) is None
    assert skip("feature", ["requirements.txt"]) is None                       # a dependency is code


# ---- the scanners ----------------------------------------------------------------------------------------------------

def test_a_missing_scanner_is_skipped_with_a_note_never_a_failure(monkeypatch, tmp_path):
    scanner_stand_in(monkeypatch, installed=())
    found, ran, notes = scanners.run_all(["semgrep", "gitleaks", "trivy"], tmp_path)
    assert found == [] and ran == []
    assert notes == ["semgrep: not installed on this runner, skipped", "gitleaks: not installed on this runner, skipped",
                     "trivy: unknown scanner, skipped (known: semgrep, bandit, pip-audit, npm-audit, gitleaks)"]


def test_scanner_output_is_cut_down_to_what_the_station_needs(monkeypatch, tmp_path):
    (tmp_path / "requirements.txt").write_text("requests==2.0\n")
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "package-lock.json").write_text("{}")
    outputs = {
        "semgrep": semgrep_json(("python.lang.security.audit.subprocess-shell-true", "./src/run.py", 12, "shell=True")),
        "bandit": json.dumps({"results": [{"test_id": "B602", "filename": "src/run.py", "line_number": 12,
                                           "issue_text": "subprocess call with shell=True", "issue_severity": "HIGH"}]}),
        "pip-audit": json.dumps({"dependencies": [{"name": "requests", "version": "2.0", "vulns": [
            {"id": "PYSEC-2023-74", "fix_versions": ["2.31.0"], "description": "leaks a header"}]}]}),
        "npm-audit": json.dumps({"vulnerabilities": {"lodash": {"severity": "critical", "range": "<4.17.21",
                                 "via": [{"title": "Prototype Pollution", "url": "https://github.com/advisories/GHSA-x"}],
                                 "fixAvailable": {"version": "4.17.21"}}}}),
        "gitleaks": json.dumps([{"RuleID": "github-pat", "File": "./.env", "StartLine": 3, "Secret": SECRET,
                                 "Match": f"TOKEN={SECRET}", "Description": "GitHub Personal Access Token"}]),
    }
    scanner_stand_in(monkeypatch, installed=scanners.KNOWN, outputs=outputs)
    found, ran, notes = scanners.run_all(list(scanners.KNOWN), tmp_path)
    assert ran == list(scanners.KNOWN) and notes == []
    by = {f["tool"]: f for f in found}
    assert by["semgrep"]["file"] == "src/run.py" and by["semgrep"]["severity"] == "high" and by["semgrep"]["line"] == 12
    assert by["bandit"]["rule"] == "B602" and by["pip-audit"]["fixed_in"] == "2.31.0"
    assert by["npm-audit"]["package"] == "lodash" and by["npm-audit"]["severity"] == "critical"
    assert by["npm-audit"]["file"] == "web/package-lock.json" and by["npm-audit"]["kind"] == "dependency"
    assert by["gitleaks"]["file"] == ".env" and by["gitleaks"]["kind"] == "secret"
    assert SECRET not in json.dumps(found)                                     # never the secret itself
    assert len({f["fingerprint"] for f in found}) == 5


def test_after_a_merge_the_scanners_look_at_its_files_and_at_dependencies_only_when_it_changed_them(monkeypatch, tmp_path):
    calls = scanner_stand_in(monkeypatch, installed=("semgrep", "pip-audit", "gitleaks"),
                             outputs={"semgrep": semgrep_json(), "gitleaks": json.dumps([
                                 {"RuleID": "r", "File": "other.py", "StartLine": 1, "Description": "d"}])})
    found, ran, notes = scanners.run_all(["semgrep", "pip-audit", "gitleaks"], tmp_path, files=["src/a.py"])
    assert ran == ["semgrep", "gitleaks"] and found == []                      # gitleaks' hit lies outside the change
    assert notes == ["pip-audit: the change touches no dependency file, skipped"]
    assert calls[0][-1] == "src/a.py"


def test_a_scanner_that_breaks_is_a_note(monkeypatch, tmp_path):
    scanner_stand_in(monkeypatch, outputs={"semgrep": "this is not json"})
    found, ran, notes = scanners.run_all(["semgrep"], tmp_path)
    assert (found, ran) == ([], []) and "could not be read" in notes[0]

    def slow(cmd, cwd, timeout):
        raise subprocess.TimeoutExpired(cmd, timeout)
    monkeypatch.setattr(scanners, "_run", slow)
    assert "did not finish" in scanners.run_all(["semgrep"], tmp_path, timeout=5)[2][0]


# ---- a run after a merge -------------------------------------------------------------------------------------------

def test_a_merged_pull_request_gets_a_run_that_fixes_on_its_own_branch_and_opens_a_pull_request(product, monkeypatch):
    sha = commit(product, "src/run.py", "import subprocess\nsubprocess.run(cmd, shell=True)\n")
    scanner_stand_in(monkeypatch, outputs={"semgrep": semgrep_json(("shell-true", "src/run.py", 2, "shell=True"))})
    host = Host()
    merged(host, 42, ["src/run.py"], sha=sha)
    ctx = on(product, host)
    said = security.run_after_merge(ctx, 42, "PR #42 merged")
    assert said.startswith("opened")
    pr = host.prs[0]
    assert pr["branch"] == f"factory/maint-security-{TODAY}" and pr["title"].startswith("security: ")
    for part in ("checked the change of #42", "**Risk**", "**How it was proven**", "**What changed**",
                 "<!-- factory-security: ", "do-not-merge"):
        assert part in pr["body"], part
    assert host.labels == [(101, ["do-not-merge"])]                          # merge: review
    assert host.pushed[0][2] == "FACTORY_SECURITY_FIX.md"
    rec = security.merge_record(ctx, 42)
    assert rec["state"] == "done" and rec["outcome"] == "opened" and rec["prs"] == [pr and "https://github.com/me/tiny/pull/101"]
    run = maintenance.runs(ctx.store, "security")[0]
    assert run["outcome"] == "opened" and run["scanners"] == ["semgrep"] and run["scope"]["pr"] == 42
    assert run["findings"][0]["state"] == "opened" and run["scope"]["parent"]
    assert security.run_after_merge(ctx, 42, "again") == "already done"     # one run per merge


def test_a_finding_with_an_open_pull_request_is_not_fixed_again(product, monkeypatch):
    commit(product, "src/run.py", "x = 1\n")
    scanner_stand_in(monkeypatch, outputs={"semgrep": semgrep_json(("shell-true", "src/run.py", 2, "shell=True"))})
    host = Host()
    merged(host, 42, ["src/run.py"])
    merged(host, 43, ["src/run.py"])
    ctx = on(product, host)
    security.run_after_merge(ctx, 42, "first")
    host.pulls[101] = {"number": 101, "state": "open"}                          # the station's own pull request
    assert security.run_after_merge(ctx, 43, "second").startswith("nothing")
    assert len(host.prs) == 1
    assert maintenance.runs(ctx.store, "security")[0]["already_handled"] == 1
    host.pulls[101] = {"number": 101, "state": "closed", "merged_at": "2026-12-15T11:00:00Z"}   # merged, still found
    merged(host, 44, ["src/run.py"])
    assert security.run_after_merge(ctx, 44, "third").startswith("opened")


def test_dependency_bumps_get_their_own_pull_request_and_their_own_merge_setting(product, monkeypatch):
    commit(product, "requirements.txt", "requests==2.0\n")
    commit(product, "src/run.py", "x = 1\n")
    scanner_stand_in(monkeypatch, installed=("semgrep", "pip-audit"), outputs={
        "semgrep": semgrep_json(("shell-true", "src/run.py", 1, "shell=True")),
        "pip-audit": json.dumps({"dependencies": [{"name": "requests", "version": "2.0",
                                                   "vulns": [{"id": "PYSEC-1", "fix_versions": ["2.31.0"]}]}]})})
    host = Host()
    merged(host, 42, ["requirements.txt", "src/run.py"])
    security.run_after_merge(on(product, host), 42, "merged")
    titles = sorted(p["title"].split(":")[0] for p in host.prs)
    assert titles == ["deps", "security"]
    deps = next(i for i, p in enumerate(host.prs) if p["title"].startswith("deps"))
    assert (101 + deps, ["do-not-merge"]) not in host.labels                  # merge_dependencies: auto
    assert "the PR agent merges this pull request" in host.prs[deps]["body"]


def test_at_most_max_prs_per_run_the_rest_waits(product, monkeypatch):
    commit(product, "src/a.py", "a\n")
    real = fake.run

    def three_groups(role, values, cwd, out):
        if role == "security_triage":
            out.write_text(json.dumps({"schema": "security-triage/1", "summary": "s", "findings": [
                {"key": f"k{n}", "title": f"finding {n}", "severity": sev, "kind": "code", "verdict": "fix",
                 "reason": "r", "files": ["src/a.py"], "group": f"g{n}"} for n, sev in enumerate(["low", "critical", "medium"])]}))
            return
        real(role, values, cwd, out)
    monkeypatch.setattr(fake, "run", three_groups)
    scanner_stand_in(monkeypatch, installed=())
    host = Host()
    merged(host, 42, ["src/a.py"])
    ctx = on(product, host, max_prs=2)
    security.run_after_merge(ctx, 42, "merged")
    assert [p["title"] for p in host.prs] == ["security: Dry run fix"] * 2
    run = maintenance.runs(ctx.store, "security")[0]
    assert [c["slug"] for c in run["changes"]] == ["g1", "g2"]                 # most severe first
    assert any("g0: waits for the next run" in n for n in run["notes"])
    assert any("not installed" in n for n in run["notes"])


def triaged(monkeypatch, verdict, title="Agent tool reads any file"):
    real = fake.run

    def stand_in(role, values, cwd, out):
        if role == "security_triage":
            out.write_text(json.dumps({"schema": "security-triage/1", "summary": "s", "findings": [
                {"key": "tool-reads-any-file", "title": title, "severity": "high", "kind": "code", "verdict": verdict,
                 "reason": "Needs a decision on which folders the tool may read.", "files": ["src/tool.py"]}]}))
            return
        real(role, values, cwd, out)
    monkeypatch.setattr(fake, "run", stand_in)
    scanner_stand_in(monkeypatch, installed=())


def test_an_unfixable_finding_becomes_an_issue_in_a_private_repository(product, monkeypatch):
    commit(product, "src/tool.py", "x\n")
    triaged(monkeypatch, "unfixable")
    host = Host(private=True)
    merged(host, 42, ["src/tool.py"])
    ctx = on(product, host)
    security.run_after_merge(ctx, 42, "merged")
    assert host.prs == [] and host.advisories == []
    issue = host.issues[0]
    assert issue["labels"] == ["security"] and "Agent tool reads any file" in issue["title"]
    assert "src/tool.py" in issue["body"] and "high" in issue["body"]
    merged(host, 43, ["src/tool.py"])
    security.run_after_merge(ctx, 43, "again")
    assert len(host.issues) == 1                                                # the issue covers it


def test_in_a_public_repository_it_is_a_draft_advisory_and_nothing_detailed_is_published(product, monkeypatch):
    commit(product, "src/tool.py", "x\n")
    triaged(monkeypatch, "unfixable")
    host = Host(private=False)
    merged(host, 42, ["src/tool.py"])
    ctx = on(product, host)
    security.run_after_merge(ctx, 42, "merged")
    assert host.issues == [] and host.advisories[0]["summary"] == "Agent tool reads any file"
    run_dir = maintenance.root(ctx.store) / "security" / "runs"
    published = "".join(p.read_text() for p in run_dir.rglob("*") if p.is_file())
    published += "".join(p.read_text() for p in (maintenance.root(ctx.store) / "security" / "findings").rglob("*.json"))
    assert "Agent tool reads any file" not in published and "decision on which folders" not in published
    assert {p.name for p in next(run_dir.iterdir()).iterdir()} == {"events.jsonl", "run.json", "status.json"}


def test_a_refused_advisory_becomes_an_issue_without_the_details(product, monkeypatch):
    commit(product, "src/tool.py", "x\n")
    triaged(monkeypatch, "unfixable")
    host = Host(private=False, refuse_advisory=True)
    merged(host, 42, ["src/tool.py"])
    security.run_after_merge(on(product, host), 42, "merged")
    issue = host.issues[0]
    assert "details withheld" in issue["title"] and "Agent tool" not in issue["title"] + issue["body"]
    assert "Repository security advisories" in issue["body"]


def test_a_false_positive_is_not_looked_at_again_for_a_while(product, monkeypatch):
    commit(product, "src/tool.py", "x\n")
    triaged(monkeypatch, "false_positive")
    host = Host()
    merged(host, 42, ["src/tool.py"])
    ctx = on(product, host)
    security.run_after_merge(ctx, 42, "merged")
    known = security.known_findings(ctx)
    assert [r["state"] for r in known.values()] == ["false_positive"]
    rec = next(iter(known.values()))
    path = maintenance.root(ctx.store) / "security" / "findings" / f"{rec['fingerprint']}.json"
    old = (datetime.now(timezone.utc) - timedelta(days=31)).strftime("%Y-%m-%dT%H:%M:%SZ")
    path.write_text(json.dumps({**rec, "ts": old}))
    assert security.known_findings(ctx) == {}


def test_no_token_reaches_the_pull_request_text(product, monkeypatch):
    commit(product, "src/run.py", "x\n")
    monkeypatch.setenv("FACTORY_GH_TOKEN", SECRET)
    real = fake.run

    def leaky(role, values, cwd, out):
        real(role, values, cwd, out)
        if role == "security":
            out.write_text(out.read_text().replace("Dry run: no model was asked.", f"I saw {SECRET} in the env."))
    monkeypatch.setattr(fake, "run", leaky)
    scanner_stand_in(monkeypatch, outputs={"semgrep": semgrep_json(("r", "src/run.py", 1, "m"))})
    host = Host()
    merged(host, 42, ["src/run.py"])
    security.run_after_merge(on(product, host), 42, "merged")
    assert SECRET not in host.prs[0]["body"] and "[entfernt]" in host.prs[0]["body"]


def test_skipped_merges_get_no_run_and_no_cost(product, monkeypatch):
    host = Host()
    merged(host, 42, ["docs/guide.md"])
    merged(host, 43, ["src/app.py"], ref=f"factory/maint-security-{TODAY}")
    ctx = on(product, host)
    assert security.run_after_merge(ctx, 42, "m").startswith("skipped: no code changes")
    assert security.run_after_merge(ctx, 43, "m").startswith("skipped: own pull request")
    assert maintenance.runs(ctx.store, "security") == [] and host.prs == []
    assert security.run_after_merge(on(product, host, after_each_merge=False), 44, "m") == "off"
    assert security.run_after_merge(make_ctx(product, host), 44, "m") == "off"   # off by default


# ---- the sweep: catch-up and the full scan -------------------------------------------------------------------------

def test_the_sweep_sets_its_marker_first_then_catches_up_on_merges_without_a_run(product):
    host = Host()
    ctx = on(product, host, every="off")
    decisions = []
    assert security.tick(ctx, decisions).startswith("Marke gesetzt")
    start = security.marker(ctx)["scanned"]
    a = commit(product, "src/a.py", "a\n")          # PR 1, its run is done
    b = commit(product, "src/b.py", "b\n")          # PR 2, no run yet
    c = commit(product, "docs/c.md", "c\n")         # PR 3, docs only
    d = commit(product, "src/d.py", "d\n")          # PR 4, no run yet
    for n, sha, files in ((1, a, ["src/a.py"]), (2, b, ["src/b.py"]), (3, c, ["docs/c.md"]), (4, d, ["src/d.py"])):
        host.merged.append(merged(host, n, files, sha=sha))
    security.set_merge(ctx, 1, state="done")
    said = security.tick(ctx, decisions)
    assert host.dispatched == [{"maintenance": "security:pr:2"}]                # max_runs_per_sweep: 1
    assert security.marker(ctx)["scanned"] == a and start != a                  # up to the last merge with a run
    assert security.merge_record(ctx, 2)["state"] == "requested" and security.merge_record(ctx, 3)["state"] == "skipped"
    assert [d["action"] for d in decisions] == ["maint", "maint"] and "1 Lauf gestartet" in said
    security.tick(ctx, [])                                       # 2 is on its way: the next sweep starts 4
    assert host.dispatched == [{"maintenance": "security:pr:2"}, {"maintenance": "security:pr:4"}]
    assert security.marker(ctx)["scanned"] == a                                 # the marker waits for 2
    security.set_merge(ctx, 2, state="done")
    security.tick(ctx, [])
    assert len(host.dispatched) == 2 and security.marker(ctx)["scanned"] == c
    security.set_merge(ctx, 4, state="failed")                                  # a run that failed had its run
    security.tick(ctx, [])
    assert len(host.dispatched) == 2 and security.marker(ctx)["scanned"] == d


def test_a_run_that_never_finished_is_started_again(product):
    host = Host()
    ctx = on(product, host, every="off")
    security.tick(ctx, [])
    a = commit(product, "src/a.py", "a\n")
    host.merged.append(merged(host, 1, ["src/a.py"], sha=a))
    old = (datetime.now(timezone.utc) - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    security.set_merge(ctx, 1, state="running")
    path = maintenance.root(ctx.store) / "security" / "merges" / "1.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "ts": old}))
    security.tick(ctx, [])
    assert host.dispatched == [{"maintenance": "security:pr:1"}]


def test_without_the_maintenance_input_the_sweep_runs_it_itself(product, monkeypatch):
    commit(product, "src/run.py", "x\n")
    host = Host()
    host.dispatch_error = "Unexpected inputs provided: maintenance"
    ctx = on(product, host, every="off")
    security.tick(ctx, [])
    sha = commit(product, "src/a.py", "a\n")
    host.merged.append(merged(host, 5, ["src/a.py"], sha=sha))
    scanner_stand_in(monkeypatch, outputs={"semgrep": semgrep_json(("r", "src/a.py", 1, "m"))})
    decisions = []
    security.tick(ctx, decisions, run_now=lambda task: cli.run_inline(ctx, task, decisions))
    assert security.merge_record(ctx, 5)["state"] == "done" and len(host.prs) == 1
    whys = [d["why"] for d in decisions]
    assert any("Pull Request geöffnet" in w for w in whys) and any("Lauf opened" in w for w in whys)
    assert any(d.get("url") == "https://github.com/me/tiny/pull/101" for d in decisions)


def test_a_run_shows_on_the_board_with_its_pull_requests_findings_and_cost():
    from factory import maintenance
    record = {"station": "security", "outcome": "opened", "spent_usd": 1.234, "findings": [
        {"state": "opened"}, {"state": "opened"}, {"state": "false_positive"}], "changes": [
        {"slug": "path-checks", "outcome": "opened", "number": 12, "pr": "https://github.com/me/tiny/pull/12", "spent_usd": 0.9},
        {"slug": "deps", "outcome": "conflict", "detail": "needs web/app.js"}]}
    rows = maintenance.decisions(record)
    assert rows[0] == {"ticket": 12, "action": "maint", "station": "security", "url": "https://github.com/me/tiny/pull/12",
                       "why": "Sicherheit: Pull Request geöffnet (path-checks, 0.90 $)"}
    assert "deps nicht gepusht (conflict: needs web/app.js)" in rows[1]["why"]
    assert rows[2]["why"] == "Sicherheit: Lauf opened (1 false_positive, 2 opened; 1.23 $)"


def test_the_full_scan_runs_once_per_period(product):
    host = Host()
    ctx = on(product, host, after_each_merge=False, every="7d")
    decisions = []
    assert "Vollscan gestartet" in security.tick(ctx, decisions)
    assert host.dispatched == [{"maintenance": "security:full"}] and decisions[0]["station"] == "security"
    security.tick(ctx, [])
    assert len(host.dispatched) == 1
    old = (datetime.now(timezone.utc) - timedelta(days=8)).strftime("%Y-%m-%dT%H:%M:%SZ")
    security.set_marker(ctx, full_at=old)
    security.tick(ctx, [])
    assert len(host.dispatched) == 2


def test_the_sweep_starts_nothing_when_the_days_money_is_spent(product, monkeypatch):
    from factory import pragent
    monkeypatch.setattr(pragent, "budget_reason", lambda ctx: "das Tagesbudget ist verbraucht")
    host = Host()
    ctx = on(product, host)
    security.tick(ctx, [])
    sha = commit(product, "src/a.py", "a\n")
    host.merged.append(merged(host, 1, ["src/a.py"], sha=sha))
    said = security.tick(ctx, [])
    assert host.dispatched == [] and "Tagesbudget" in said
    assert security.run_after_merge(ctx, 1, "m").startswith("budget")
    assert security.merge_record(ctx, 1) == {}                                  # the catch-up starts it later


def test_a_full_scan_looks_at_the_whole_repository(product, monkeypatch):
    commit(product, "src/run.py", "x\n")
    calls = scanner_stand_in(monkeypatch, outputs={"semgrep": semgrep_json(("r", "src/run.py", 1, "m"))})
    host = Host()
    ctx = on(product, host)
    assert security.run_full(ctx, "weekly").startswith("opened")
    assert calls[0][-1] == "." and "full scan" in host.prs[0]["body"]
    assert maintenance.runs(ctx.store, "security")[0]["budget_usd"] == 8.0


# ---- the command line -------------------------------------------------------------------------------------------------

def test_the_tasks_of_factory_yml_reach_the_station(product, monkeypatch):
    seen = []
    monkeypatch.setattr(security, "run_after_merge", lambda ctx, n, trigger: seen.append((n, trigger)) or "done")
    monkeypatch.setattr(security, "run_full", lambda ctx, trigger: seen.append(("full", trigger)) or "done")
    ctx = on(product)
    assert cli.run_task(ctx, "after-merge:42") == "security done"
    cli.run_task(ctx, "security:pr:43")
    cli.run_task(ctx, "security:full")
    assert seen == [(42, "PR #42 gemergt"), (43, "PR #43 nachgeholt"), ("full", "Vollscan")]
    import pytest
    with pytest.raises(SystemExit):
        cli.run_task(ctx, "security:everything")


def test_route_says_whether_the_maintenance_job_has_work(product, monkeypatch, tmp_path):
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    cli.main(["route", "--repo", str(product.repo)])
    assert "maintenance=0" in out.read_text()
    profile = product.repo / ".factory" / "profile.yaml"
    profile.write_text(profile.read_text() + "overrides:\n  maintenance:\n    security:\n      enabled: true\n")
    out.write_text("")
    cli.main(["route", "--repo", str(product.repo)])
    text = out.read_text()
    assert "maintenance=1" in text
