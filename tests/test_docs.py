"""The docs station (factory/docs.py): after merges, in batches, one pull request that brings the documentation up to
date; only documentation paths, generated reference pages from facts, every relative link and image checked."""
import json
from datetime import timedelta
from pathlib import Path

from test_maintenance import TODAY, Host, make_ctx
from test_security import commit, merged

from factory import cli, docs, fake, keepalive, maintenance, stations

LAYOUT = {"paths": ["docs/", "README.md"], "reference": "docs/reference",
          "facts": {"commands": [{"name": "tiny --help", "run": "echo 'usage: tiny [--quick]'", "page": "cli.md"}]}}


def on(product, host=None, layout=None, **conf):
    ctx = make_ctx(product, host, maintenance={"docs": {"enabled": True, **conf}}, pr_agent={"mode": "merge"})
    if layout is not None:
        ctx.profile["docs"] = layout
    return ctx


def merge(product, host, number, name, text="x\n", ref="feature"):
    sha = commit(product, name, text)
    host.merged.append(merged(host, number, [name], ref=ref, sha=sha))
    return sha


def stand_in(monkeypatch, triage=None, write=None):
    """Replace the docs agents of the fake: triage returns this list, write(cwd, round) changes the tree."""
    real, seen = fake.run, {"triage": 0, "writer": 0, "values": []}

    def run(role, values, cwd, out):
        if role == "docs_triage" and triage is not None:
            seen["triage"] += 1
            out.write_text(json.dumps({"schema": "docs-triage/1", "summary": "s", **triage}))
            return
        if role == "docs_writer":
            seen["writer"] += 1
            seen["values"].append(values)
            if write is not None:
                write(Path(cwd), seen["writer"], values)
                out.write_text("---\nschema: docs-write/1\ntitle: Explain --quick\nsummary: The README names --quick.\n---\n\nNotes.\n")
                return
        real(role, values, cwd, out)
    monkeypatch.setattr(fake, "run", run)
    return seen


# ---- settings, layout, the implementer's rule ----------------------------------------------------------------------

def test_the_station_is_off_by_default_and_the_layout_has_defaults():
    from factory.config import load_config
    conf = docs.settings(load_config())
    assert conf["enabled"] is False and conf["mode"] == "review" and conf["language"] == "English"
    lay = docs.layout({})
    assert lay["paths"] == ["docs/", "README.md", "CHANGELOG.md"] and lay["reference"] == "docs/reference/"
    assert docs.layout({"docs": LAYOUT})["reference"] == "docs/reference/"


def test_the_implementer_leaves_the_pages_to_the_station_only_when_it_is_on(product):
    assert stations._docs_rule(make_ctx(product)) == ""
    rule = stations._docs_rule(on(product, layout=LAYOUT))
    assert "`docs/`, `README.md`" in rule and "do not edit" in rule and "help that lives in the code" in rule
    for name in ("stations/implementer.md", "stations/rework.md"):
        assert "{{docs_rule}}" in Path(stations.ROOT / name).read_text()


# ---- the facts ------------------------------------------------------------------------------------------------------

def test_reference_pages_are_written_from_the_profiles_facts(product, tmp_path):
    ctx = on(product, layout={"reference": "docs/ref/", "facts": {
        "commands": [{"name": "tiny --help", "run": "echo 'usage: tiny [--quick]'", "about": "All options."},
                     {"name": "broken", "run": "echo half; exit 3", "page": "broken.md"}],
        "files": ["config.example.yaml", {"path": "../outside.txt"}, "missing.yaml"]}})
    (product.repo / "config.example.yaml").write_text("mode: quick\n")
    pages = docs.write_facts(ctx, product.repo)
    assert pages == ["docs/ref/tiny-help.md", "docs/ref/broken.md", "docs/ref/config-example-yaml.md"]
    page = (product.repo / "docs/ref/tiny-help.md").read_text()
    assert page.startswith(docs.GENERATED) and "usage: tiny [--quick]" in page and "All options." in page
    assert "exit code 3" in (product.repo / "docs/ref/broken.md").read_text()
    assert "mode: quick" in (product.repo / "docs/ref/config-example-yaml.md").read_text()


def test_a_facts_command_sees_no_token(product, monkeypatch):
    monkeypatch.setenv("FACTORY_PUSH_TOKEN", "ghp_" + "Z" * 36)
    ctx = on(product, layout={"facts": {"commands": [{"name": "env", "run": "env"}]}})
    docs.write_facts(ctx, product.repo)
    assert "ghp_" not in (product.repo / "docs/reference/env.md").read_text()


# ---- the link check -------------------------------------------------------------------------------------------------

def test_the_link_check_finds_links_and_images_that_point_to_nothing(tmp_path):
    (tmp_path / "docs" / "img").mkdir(parents=True)
    (tmp_path / "docs" / "img" / "a.png").write_text("png")
    (tmp_path / "docs" / "guide.md").write_text("# Guide\n")
    (tmp_path / "README.md").write_text(
        "See [the guide](docs/guide.md#start) and [web](https://example.com) and [mail](mailto:a@b.c) and [top](#top).\n"
        "![ok](docs/img/a.png) ![gone](docs/img/b.png)\n"
        "[missing](docs/nothing.md) and `[code](not/checked.md)`\n"
        "```\n[fenced](not/checked/either.md)\n```\n"
        '<img src="docs/img/c.png"> [out](../../etc/passwd) [root](/docs/guide.md)\n')
    problems = docs.broken_links(tmp_path, ["README.md", "src/app.py", "docs/guide.md"])
    assert problems == ["README.md:2: `docs/img/b.png` does not exist",
                        "README.md:3: `docs/nothing.md` does not exist",
                        "README.md:7: `docs/img/c.png` does not exist",
                        "README.md:7: `../../etc/passwd` points outside the repository"]


# ---- a batch run ----------------------------------------------------------------------------------------------------

def test_a_batch_documents_every_merge_since_the_marker_in_one_pull_request(product):
    host = Host()
    ctx = on(product, host)
    start = docs.tick(ctx, [])
    assert start.startswith("Marke gesetzt")
    merge(product, host, 41, "src/a.py")
    merge(product, host, 42, "src/b.py")
    head = merge(product, host, 43, "src/c.py", ref=f"factory/maint-security-{TODAY}")   # the security station's own
    said = docs.run_batch(ctx, "merges")
    assert said.startswith("opened")
    pr = host.prs[0]
    assert pr["branch"] == f"factory/maint-docs-{TODAY}" and pr["title"] == "docs: Dry run documentation"
    assert "the 2 pull request(s) merged" in pr["body"] and "- #41 Change 41" in pr["body"] and "#43" not in pr["body"]
    assert "`docs/factory-dry-run.md`: Dry run." in pr["body"] and "Every relative link" in pr["body"]
    assert host.labels == [(101, ["do-not-merge"])]                          # mode: review
    assert host.pushed[0][2] == "docs/factory-dry-run.md"
    assert docs.marker(ctx)["documented"] == head
    run = maintenance.runs(ctx.store, "docs")[0]
    assert run["outcome"] == "opened" and run["scope"]["prs"] == [41, 42] and run["plan"]["pages"] == ["docs/factory-dry-run.md"]


def test_in_merge_mode_the_pr_agent_merges_it(product):
    host = Host()
    ctx = on(product, host, mode="merge")
    docs.tick(ctx, [])
    merge(product, host, 41, "src/a.py")
    docs.run_batch(ctx, "merges")
    assert host.labels == [] and "the PR agent merges this pull request" in host.prs[0]["body"]


def test_the_writer_may_change_documentation_only(product, monkeypatch):
    def write(wt, n, values):
        (wt / "README.md").write_text("# tiny\n\nUse `--quick`.\n")
        (wt / "src").mkdir(exist_ok=True)
        (wt / "src" / "app.py").write_text("changed\n")
        (wt / ".github").mkdir(exist_ok=True)
        (wt / ".github" / "x.yml").write_text("on: push\n")
    stand_in(monkeypatch, write=write)
    host = Host()
    ctx = on(product, host, layout={"paths": ["docs/", "README.md"]})
    docs.tick(ctx, [])
    merge(product, host, 41, "src/a.py")
    docs.run_batch(ctx, "merges")
    assert host.pushed[0][2] == "README.md" and host.prs[0]["title"] == "docs: Explain --quick"


def test_a_broken_link_goes_back_to_the_writer_and_one_that_stays_is_not_pushed(product, monkeypatch):
    def heals(wt, n, values):
        target = "docs/guide.md" if n > 1 else "docs/missing.md"
        (wt / "README.md").write_text(f"# tiny\n\nSee [the guide]({target}).\n")
        (wt / "docs").mkdir(exist_ok=True)
        (wt / "docs" / "guide.md").write_text("# Guide\n")
    seen = stand_in(monkeypatch, write=heals)
    host = Host()
    ctx = on(product, host)
    docs.tick(ctx, [])
    merge(product, host, 41, "src/a.py")
    assert docs.run_batch(ctx, "merges").startswith("opened")
    assert "`docs/missing.md` does not exist" in seen["values"][1]["feedback"]

    def stays(wt, n, values):
        (wt / "README.md").write_text("# tiny\n\n![shot](docs/shot.png)\n")
    stand_in(monkeypatch, write=stays)
    head = merge(product, host, 42, "src/b.py")
    said = docs.run_batch(on(product, host, check_rounds=1), "merges")
    assert said.startswith("failed") and "docs/shot.png" in said and len(host.prs) == 1
    mark = docs.marker(ctx)
    assert mark["documented"] != head and mark["failed_head"] == head


def test_when_no_page_needs_a_change_the_marker_moves_on_without_the_writer(product, monkeypatch):
    seen = stand_in(monkeypatch, triage={"needed": False, "pages": []})
    host = Host()
    ctx = on(product, host, layout={"paths": ["docs/"]})
    docs.tick(ctx, [])
    head = merge(product, host, 41, "tests/test_a.py")
    assert docs.run_batch(ctx, "merges").startswith("nothing")
    assert seen == {"triage": 1, "writer": 0, "values": []} and host.prs == []
    assert docs.marker(ctx)["documented"] == head


def test_generated_pages_follow_the_code_without_the_writer_and_the_writer_cannot_change_them(product, monkeypatch):
    seen = stand_in(monkeypatch, triage={"needed": False, "pages": []})
    host = Host()
    ctx = on(product, host, layout=LAYOUT)
    docs.tick(ctx, [])
    merge(product, host, 41, "src/a.py")
    assert docs.run_batch(ctx, "merges").startswith("opened")
    assert seen["writer"] == 0 and host.pushed[0][2] == "docs/reference/cli.md"
    assert "**Generated reference pages**" in host.prs[0]["body"] and "Every relative link" not in host.prs[0]["body"]
    run = maintenance.runs(ctx.store, "docs")[0]
    assert run["changes"][0]["slug"] == "reference"

    def edits_generated(wt, n, values):
        (wt / "docs" / "reference").mkdir(parents=True, exist_ok=True)
        (wt / "docs" / "reference" / "cli.md").write_text("hand-written\n")
        (wt / "README.md").write_text("# tiny\n\nSee [the options](docs/reference/cli.md).\n")
    stand_in(monkeypatch, triage={"needed": True, "pages": [{"path": "README.md", "why": "Link the options."}]},
             write=edits_generated)
    merge(product, host, 42, "src/b.py")
    host.open = []
    docs.run_batch(on(product, host, layout=LAYOUT), "merges")
    assert host.pushed[1][2].split() == ["README.md", "docs/reference/cli.md"]
    # the page on the pushed branch is the generated one, not the writer's
    shown = docs.gitops.git(product.repo, "show", f"factory/maint-docs-{TODAY}-2:docs/reference/cli.md")
    assert shown.startswith(docs.GENERATED) and "hand-written" not in shown


def test_a_station_that_is_off_does_nothing(product):
    ctx = make_ctx(product)
    assert docs.run_batch(ctx, "x") == "off" and docs.run_cleanup(ctx, "x") == "off" and docs.tick(ctx, []) == "off"


def test_the_cleanup_goes_through_the_whole_documentation_and_leaves_the_marker(product):
    host = Host()
    ctx = on(product, host)
    docs.tick(ctx, [])
    mark = docs.marker(ctx)["documented"]
    assert docs.run_cleanup(ctx, "by hand").startswith("opened")
    assert "went through the whole documentation" in host.prs[0]["body"]
    run = maintenance.runs(ctx.store, "docs")[0]
    assert run["budget_usd"] == 5.0 and run["scope"]["kind"] == "cleanup"
    assert docs.marker(ctx)["documented"] == mark and docs.marker(ctx)["cleanup_outcome"] == "opened"


# ---- the sweep ------------------------------------------------------------------------------------------------------

def test_the_sweep_starts_one_run_when_the_base_is_past_the_marker(product):
    host = Host()
    ctx = on(product, host)
    decisions = []
    assert docs.tick(ctx, decisions).startswith("Marke gesetzt") and docs.tick(ctx, []).startswith("aktuell")
    merge(product, host, 41, "src/a.py")
    merge(product, host, 42, "src/b.py")
    assert docs.tick(ctx, decisions) == "Lauf gestartet für 2 PRs (dispatched)"
    assert host.dispatched == [{"maintenance": "docs:batch"}] and "#41, #42" in decisions[0]["why"]
    assert docs.tick(ctx, []) == "ein Doku-Lauf ist unterwegs" and len(host.dispatched) == 1


def test_an_open_docs_pull_request_holds_the_next_run(product):
    host = Host()
    ctx = on(product, host)
    docs.tick(ctx, [])
    merge(product, host, 41, "src/a.py")
    host.open = [{"number": 77, "head": {"ref": f"factory/maint-docs-{TODAY}"}}]
    assert docs.tick(ctx, []) == "wartet auf den offenen Doku-PR #77" and host.dispatched == []


def test_merges_of_the_stations_own_move_the_marker_without_a_run(product):
    host = Host()
    ctx = on(product, host)
    docs.tick(ctx, [])
    head = merge(product, host, 41, "docs/a.md", ref=f"factory/maint-docs-{TODAY}")
    assert docs.tick(ctx, []).startswith("nichts Neues") and docs.marker(ctx)["documented"] == head
    assert host.dispatched == []


def test_a_failed_run_is_tried_again_after_a_while_not_every_sweep(product, monkeypatch):
    host = Host()
    ctx = on(product, host)
    docs.tick(ctx, [])
    head = merge(product, host, 41, "src/a.py")
    docs.set_marker(ctx, failed_at=docs._iso(), failed_head=head)
    assert docs.tick(ctx, []).startswith("letzter Lauf gescheitert") and host.dispatched == []
    docs.set_marker(ctx, failed_at=docs._iso(docs._now() - timedelta(hours=docs.RETRY_HOURS + 1)))
    docs.tick(ctx, [])
    assert host.dispatched == [{"maintenance": "docs:batch"}]


def test_the_sweep_waits_for_the_days_money(product, monkeypatch):
    from factory import pragent
    monkeypatch.setattr(pragent, "budget_reason", lambda ctx: "das Tagesbudget ist verbraucht")
    host = Host()
    ctx = on(product, host)
    docs.tick(ctx, [])
    merge(product, host, 41, "src/a.py")
    assert "Tagesbudget" in docs.tick(ctx, []) and host.dispatched == []


def test_without_the_maintenance_input_the_sweep_runs_the_batch_itself(product):
    host = Host()
    host.dispatch_error = "Unexpected inputs provided: maintenance"
    ctx = on(product, host)
    docs.tick(ctx, [])
    head = merge(product, host, 41, "src/a.py")
    decisions = []
    docs.tick(ctx, decisions, run_now=lambda task: cli.run_inline(ctx, task, decisions))
    assert len(host.prs) == 1 and docs.marker(ctx)["documented"] == head
    assert any("Doku: Pull Request geöffnet" in d["why"] for d in decisions)


# ---- the command line, the workflow and the board ---------------------------------------------------------------------

def test_the_tasks_reach_the_station(product, monkeypatch):
    seen = []
    monkeypatch.setattr(docs, "run_batch", lambda ctx, trigger: seen.append(("batch", trigger)) or "done")
    monkeypatch.setattr(docs, "run_cleanup", lambda ctx, trigger: seen.append(("cleanup", trigger)) or "done")
    ctx = on(product)
    assert cli.run_task(ctx, "docs:batch") == "docs done"
    assert cli.run_task(ctx, "docs:cleanup") == "docs done"
    assert seen == [("batch", "gemergte Pull Requests"), ("cleanup", "Aufräumen von Hand")]


def test_route_runs_the_maintenance_job_for_docs_but_not_after_each_merge(product, monkeypatch, tmp_path):
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    profile = product.repo / ".factory" / "profile.yaml"
    profile.write_text(profile.read_text() + "overrides:\n  maintenance:\n    docs:\n      enabled: true\n")
    cli.main(["route", "--repo", str(product.repo)])
    text = out.read_text()
    assert "maintenance=1" in text and "after_merge=0" in text
    workflow = (Path(stations.ROOT) / ".github" / "workflows" / "maintenance.yml").read_text()
    assert "!startsWith(inputs.task, 'after-merge:') || needs.route.outputs.after_merge == '1'" in workflow


def test_the_board_starts_only_known_maintenance_tasks(monkeypatch):
    calls = []

    class Done:
        returncode, stderr = 0, ""
    monkeypatch.setattr(keepalive, "_gh", lambda *args, **kw: calls.append(args) or Done())
    assert keepalive.start_maintenance("me/tiny", "docs:cleanup") == "ok"
    assert calls == [("workflow", "run", "factory.yml", "--repo", "me/tiny", "-f", "maintenance=docs:cleanup")]
    assert keepalive.start_maintenance("me/tiny", "rm -rf").startswith("unknown task") and len(calls) == 1

    class Old:
        returncode, stderr = 1, "HTTP 422: Unexpected inputs provided: [\"maintenance\"]"
    monkeypatch.setattr(keepalive, "_gh", lambda *args, **kw: Old())
    assert keepalive.start_maintenance("me/tiny", "docs:cleanup") == "unsupported"
