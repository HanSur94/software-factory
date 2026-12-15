"""A project without CI on its pull requests says so and is not waited for (factory/projectci.py)."""
import base64
import json
from types import SimpleNamespace

import pytest

from conftest import sh  # noqa: F401 - the product fixture
from test_autonomy import comments, overrides, ticket_ctx
from test_connect import FakeGitHub

from factory import board, cli, config, connect, contracts, deliver, hosts, orchestrator, projectci, summary

PR = "https://github.com/me/tiny/pull/5"
AUTO = ("  delivery:\n    auto_merge: true\n    auto_merge_rules: { require_judge: false%s }\n"
        "  verify:\n    generated_scenarios: { enabled: false }\n")
TESTS = "name: tests\non:\n  pull_request:\njobs: {}\n"
OLD_CALLER = "name: factory\non:\n  issues:\n    types: [labeled]\n  pull_request:\n    types: [closed]\njobs: {}\n"
# The caller workflow of a connected project: it starts on pull requests for the PR agent, and tests nothing itself.
FACTORY = (config.ROOT / "templates" / "product" / ".github" / "workflows" / "factory.yml").read_text()
MIXED = FACTORY + "  unit:\n    runs-on: ubuntu-latest\n    steps:\n      - run: make test\n"


# ---- which workflow tests a pull request --------------------------------------------

@pytest.mark.parametrize("text, expected", [
    (TESTS, True),
    ("on: pull_request\n", True),
    ("on: [push, pull_request]\n", True),
    ("on:\n  pull_request_target:\n    types: [opened, labeled]\n", True),
    ("on:\n  pull_request:\n    types: synchronize\n", True),
    ("on:\n  pull_request:\n    branches: [main]\n", True),
    (OLD_CALLER, False),                               # hears of a merge, tests nothing
    (FACTORY, False),                                  # every job calls the factory: no test of the project
    (MIXED, True),                                     # a job of its own next to the factory's
    ("on: pull_request\njobs:\n  t:\n    uses: ./.github/workflows/run-ticket.yml\n", True),          # its own file
    ("on: pull_request\njobs:\n  t:\n    uses: acme/ci/.github/workflows/build.yml@v1\n", True),     # someone else's
    ("on: push\n", False),
    ("on:\n  workflow_dispatch:\n  schedule:\n    - cron: '0 * * * *'\n", False),
    ("on:\n  pull_request:\n    types: [labeled]\n", False),
    ("jobs: {}\n", False),
    ("not: [valid\n", False),
    ("", False),
])
def test_a_workflow_counts_when_it_starts_for_a_new_or_updated_pull_request(text, expected):
    assert projectci.runs_on_pull_requests(text) is expected


def test_the_workflows_that_test_pull_requests_are_named():
    assert projectci.workflows({"factory.yml": FACTORY, "tests.yml": TESTS, "lint.yaml": "on: pull_request\n"}) == \
        ["lint.yaml", "tests.yml"]
    assert projectci.workflows({"factory.yml": FACTORY}) == []


def _ctx(found, trigger=()):
    host = SimpleNamespace(pr_ci=found if callable(found) else (lambda ref: found))
    return SimpleNamespace(cfg={"delivery": {"trigger_workflows": list(trigger)}}, host=host,
                           status={"base_branch": "develop"}, base_branch="main")


def test_what_is_known_about_a_project():
    assert projectci.known(_ctx(["tests.yml"])) is True
    assert projectci.known(_ctx([])) is False
    assert projectci.known(_ctx(None)) is None                       # could not be found out: nothing changes
    assert projectci.known(_ctx([], trigger=["tests.yml"])) is True  # the factory starts the CI itself
    asked = []
    assert projectci.known(_ctx(lambda ref: asked.append(ref) or [])) is False and asked == ["develop"]

    def broken(ref):
        raise hosts.HostError("gh api failed: HTTP 502")

    assert projectci.known(_ctx(broken)) is None                     # asking never stops a delivery


class _Repo(hosts.GitHubHost):
    """GitHubHost over a fake gh: files of the workflow folder, and the checks the branch protection requires."""

    def __init__(self, files=None, required=(), listing=None, unreadable=()):
        self.repo, self.ticket = "me/tiny", 1
        self.files, self.required, self.listing, self.unreadable = files or {}, list(required), listing, set(unreadable)
        self.asked = []

    def _gh(self, *args, stdin=None, cwd=None, check=True, token=None):
        path = args[-1]
        self.asked.append(path)
        if "/protection/" in path:
            return json.dumps({"contexts": self.required}) if self.required else \
                json.dumps({"message": "Branch not protected", "status": "404"})
        if path.split("?")[0].endswith("contents/.github/workflows"):
            if self.listing is not None:
                return self.listing
            if not self.files:
                return json.dumps({"message": "Not Found", "status": "404"})
            return json.dumps([{"type": "file", "name": n, "path": f".github/workflows/{n}"} for n in self.files])
        name = path.split("?")[0].rsplit("/", 1)[-1]
        if name in self.unreadable:
            raise hosts.HostError("gh api failed: HTTP 502")
        return self.files[name]


def test_github_is_asked_for_workflows_and_required_checks():
    assert _Repo({"factory.yml": FACTORY}).pr_ci("main") == []                      # like netloom: only the caller
    assert _Repo().pr_ci("main") == []                                              # no workflow folder at all
    assert _Repo({"factory.yml": FACTORY, "tests.yml": TESTS}).pr_ci("main") == ["tests.yml"]
    assert _Repo({"factory.yml": FACTORY}, required=["ci/circle"]).pr_ci("main") == ["Branch-Schutz: ci/circle"]
    repo = _Repo({"tests.yml": TESTS, "notes.md": "x"})
    assert repo.pr_ci("release/1.0") == ["tests.yml"]
    assert "repos/me/tiny/contents/.github/workflows?ref=release%2F1.0" in repo.asked
    assert not [a for a in repo.asked if a.split("?")[0].endswith("notes.md")]     # only workflow files are read


def test_an_error_from_github_says_nothing_about_the_project():
    assert _Repo(listing="").pr_ci("main") is None                                             # no answer
    assert _Repo(listing=json.dumps({"message": "API rate limit exceeded"})).pr_ci("main") is None
    assert _Repo({"factory.yml": FACTORY, "tests.yml": TESTS}, unreadable={"tests.yml"}).pr_ci("main") is None


# ---- delivery ---------------------------------------------------------------------

def _github(monkeypatch, ci, refusals=(), states=None):
    """A code host that can merge. ci: what pr_ci answers. states: the checks on the head commit by name."""
    refusals, merged = list(refusals), []

    def merge_pr(self, url, branch, method):
        if refusals:
            return refusals.pop(0)
        merged.append(url)
        return None

    def checks_state(self, sha):
        found = set((states or {}).values())
        return "pending" if not found or "pending" in found else "red" if "red" in found else "green"

    monkeypatch.setattr(hosts.LocalHost, "can_merge", True, raising=False)
    monkeypatch.setattr(hosts.LocalHost, "merge_pr", merge_pr, raising=False)
    monkeypatch.setattr(hosts.LocalHost, "pr_ci", lambda self, ref: ci)
    monkeypatch.setattr(hosts.LocalHost, "open_pr", lambda self, branch, base, title, body:
                        (self.run_dir / "pr.md").write_text(body) and PR)
    monkeypatch.setattr(hosts.LocalHost, "checks_state", checks_state)
    monkeypatch.setattr(hosts.LocalHost, "check_states", lambda self, sha: dict(states or {}))
    monkeypatch.setattr(hosts.LocalHost, "pull_request",
                        lambda self, url: {"head": "a" * 40, "conflict": False, "merge_state": "clean"})
    return merged


def _run(product, rules=""):
    overrides(product, AUTO % rules)
    assert cli.main(product.args[:-2]) == 0     # no scenarios: the judge gives no verdict
    return product.status()


def _sweep(product):
    return orchestrator.sweep(ticket_ctx(product), lambda n: ticket_ctx(product, n))


def _held(product):
    return [e["detail"] for e in product.events() if e.get("outcome") == "merge_held"]


def test_without_ci_the_pull_request_is_held_and_says_why(product, monkeypatch):
    merged = _github(monkeypatch, ci=[])
    st = _run(product)
    assert st["phase"] == "delivered" and st["project_ci"] == "none" and merged == []
    assert len(_held(product)) == 1 and "keine CI auf Pull Requests" in _held(product)[0]
    assert "das Projekt hat keine CI auf Pull Requests" in comments(product)
    assert "allow_without_ci" in comments(product)                                   # how to change it
    assert f"| CI des Projekts | – | {projectci.NONE} |" in (product.run_dir / "pr.md").read_text()

    done = _sweep(product)                       # held by a rule: it stays with the owner, nothing is tried again
    assert done["ci"] == [] and merged == [] and len(_held(product)) == 1


def test_without_ci_it_is_merged_when_the_rules_allow_it(product, monkeypatch):
    merged = _github(monkeypatch, ci=[])
    st = _run(product, ", allow_without_ci: true")
    assert st["phase"] == "merged" and st["project_ci"] == "none" and merged == [PR]
    assert f"| CI des Projekts | – | {projectci.NONE} |" in (product.run_dir / "pr.md").read_text()
    assert "keine CI auf Pull Requests" in comments(product)                         # the closing report says it too


def test_the_sweep_does_not_wait_for_checks_that_never_come(product, monkeypatch):
    merged = _github(monkeypatch, ci=[], refusals=["Pull Request is not mergeable"])
    st = _run(product, ", allow_without_ci: true")
    assert st["phase"] == "delivered" and merged == []       # GitHub refused for now; no check will ever turn green
    assert _sweep(product)["ci"] == [] and merged == []     # tried again after a pause (delivery.merge_retry)
    t = ticket_ctx(product)
    t.status["merge_retry"]["next"] = "2020-01-01T00:00:00Z"   # the pause is over
    t.save("time passes")
    done = _sweep(product)
    assert done["ci"] == [(1, "merged")] and merged == [PR] and product.status()["phase"] == "merged"
    assert "ohne CI des Projekts" in done["decisions"][-1]["why"]


def test_a_check_that_reports_after_all_is_waited_for(product, monkeypatch):
    states = {}
    merged = _github(monkeypatch, ci=[], refusals=["Pull Request is not mergeable"], states=states)
    _run(product, ", allow_without_ci: true")
    states["deploy-preview"] = "pending"                     # something does report on the commit
    assert _sweep(product)["ci"] == [] and merged == []
    states["deploy-preview"] = "green"
    assert _sweep(product)["ci"] == [(1, "merged")] and merged == [PR]


def test_a_project_with_ci_behaves_as_before(product, monkeypatch):
    states = {}
    merged = _github(monkeypatch, ci=["tests.yml"], refusals=['Required status check "tests" is expected.'], states=states)
    st = _run(product)
    assert st["phase"] == "delivered" and st["project_ci"] == "present" and merged == []
    assert not _held(product)                                # waiting for GitHub, not held by a rule
    assert "keine CI" not in (product.run_dir / "pr.md").read_text() and "keine CI" not in comments(product)
    assert _sweep(product)["ci"] == [] and merged == []     # its checks have not started yet: pending, as before
    states["tests"] = "green"
    assert _sweep(product)["ci"] == [(1, "merged")] and merged == [PR]


def test_a_project_that_could_not_be_asked_behaves_as_before(product, monkeypatch):
    merged = _github(monkeypatch, ci=None, refusals=["Pull Request is not mergeable"])
    st = _run(product)
    assert st["phase"] == "delivered" and st["project_ci"] is None and not _held(product)
    assert "keine CI" not in (product.run_dir / "pr.md").read_text()
    assert _sweep(product)["ci"] == [] and merged == []


def test_workflows_the_factory_starts_itself_count_as_ci(product, monkeypatch):
    _github(monkeypatch, ci=[])
    overrides(product, (AUTO % "").replace("  delivery:\n", "  delivery:\n    trigger_workflows: [tests.yml]\n"))
    assert cli.main(product.args[:-2]) == 0
    assert product.status()["project_ci"] == "present"


def test_the_setting_is_part_of_the_config_and_off_by_default():
    cfg = config.load_defaults()
    assert cfg["delivery"]["auto_merge_rules"]["allow_without_ci"] is False
    cfg["delivery"]["auto_merge_rules"]["allow_without_ci"] = True
    assert not config.problems(cfg)
    cfg["delivery"]["auto_merge_rules"]["allow_without_ci"] = "yes"
    assert config.problems(cfg)


# ---- board, report, connect ---------------------------------------------------------

def test_the_board_says_it_on_the_card_and_on_the_project():
    files = {"status.json": json.dumps({"phase": "delivered", "pr": PR, "project_ci": "none"})}
    card = board.card("me/tiny", 1, files, None, None)
    assert card["no_ci"] is True
    assert board.card("me/tiny", 1, {"status.json": json.dumps({"phase": "delivered", "pr": PR})}, None, None)["no_ci"] is False
    station = board.ci_station({"pr_url": PR, "no_ci": True}, {"state": None, "checks": [], "commit": ""})
    assert station["state"] == "skipped" and station["summary"] == projectci.NONE
    plain = board.ci_station({"pr_url": PR}, {"state": None, "checks": [], "commit": ""})
    assert plain["summary"] == "keine CI-Läufe auf diesem Pull Request"

    assert board.without_ci([{"ci": False}, {"ci": True}]) is True            # newest first
    assert board.without_ci([{"decisions": []}, {"ci": True}, {"ci": False}]) is False
    assert board.without_ci([{"decisions": []}]) is False and board.without_ci([]) is False
    page = (config.ROOT / "factory" / "board.html").read_text()
    assert "Keine CI auf Pull Requests" in page and "no_ci" in page


def test_the_sweep_record_carries_what_was_found(product, monkeypatch):
    _github(monkeypatch, ci=[])
    _run(product)
    ctx = ticket_ctx(product)
    folder = ctx.store.tickets_dir().parent / "orchestrator" / "sweeps"
    orchestrator.record(ctx, "Zeitplan", [], ci=projectci.known(ctx))
    orchestrator.record(ctx, "Zeitplan", [])                          # unknown: the key is left out
    records = [json.loads(p.read_text()) for p in sorted(folder.glob("*.json"))]
    assert sorted("ci" in r for r in records) == [False, True]
    assert [r["ci"] for r in records if "ci" in r] == [False]


def test_the_closing_report_names_the_missing_ci(product, monkeypatch):
    _github(monkeypatch, ci=[])
    _run(product)
    ctx = ticket_ctx(product)
    rows = summary.proof_rows(ctx, None, None, product.events())
    assert f"| CI des Projekts | – | {projectci.NONE} |" in rows
    assert projectci.NONE in summary.closing(ctx, "human", {})
    ctx.status["project_ci"] = "present"
    assert not [r for r in summary.proof_rows(ctx, None, None, product.events()) if "CI des Projekts" in r]


class _Connect(FakeGitHub):
    """The fake of the connect tests, plus the workflow folder of the repository."""

    def __init__(self, files=None, broken=False, **kw):
        super().__init__(**kw)
        self.files, self.broken = files, broken

    def gh(self, *args, stdin=None):
        path = args[3] if len(args) > 3 and args[0] == "api" else ""
        if "/contents/.github/workflows/" in path:
            name = path.split("?")[0].rsplit("/", 1)[-1]
            return json.dumps({"content": base64.b64encode(self.files[name].encode()).decode()})
        if "/contents/.github/workflows" in path:
            if self.broken:
                raise connect.SettingsError("gh: Bad Gateway (HTTP 502)")
            if self.files is None:
                raise connect.SettingsError("gh: Not Found (HTTP 404)")
            return json.dumps([{"type": "file", "name": n, "path": f".github/workflows/{n}"} for n in self.files])
        return super().gh(*args, stdin=stdin)


@pytest.mark.parametrize("files, broken, expected", [
    ({"factory.yml": FACTORY}, False, []),
    (None, False, []),
    ({"factory.yml": FACTORY, "tests.yml": TESTS}, False, ["tests.yml"]),
    ({"tests.yml": TESTS}, True, None),
])
def test_connecting_a_project_says_whether_it_has_ci(monkeypatch, tmp_path, files, broken, expected):
    fake = _Connect(files=files, broken=broken)
    monkeypatch.setattr(connect, "_gh", fake.gh)
    monkeypatch.setenv("FACTORY_SETTINGS", str(tmp_path / "settings.yaml"))
    assert connect.inspect("me/shop")["ci"] == expected
    page = (config.ROOT / "factory" / "settings.html").read_text()
    assert "info.ci" in page and "keine CI auf Pull Requests" in page
