"""A token of its own for pushes and pull requests: the project's CI starts at once (FACTORY_PUSH_TOKEN)."""
import base64
import json
from pathlib import Path
from types import SimpleNamespace

from factory import agent, deliver, gitops, hosts, settings

ROOT = Path(__file__).resolve().parents[1]


def _header(cmd):
    """Whose token a git command carries."""
    for arg in cmd:
        if "AUTHORIZATION: basic " in arg:
            return base64.b64decode(arg.rsplit(" ", 1)[1]).decode().split(":", 1)[1]
    return None


def _git(monkeypatch, refuse=()):
    calls = []

    def run(cmd, cwd, label, check, env=None):
        calls.append(_header(cmd))
        failed = calls[-1] in refuse
        if failed and check:
            raise gitops.GitError("refused")
        return SimpleNamespace(returncode=1 if failed else 0, stdout="", stderr="remote: Permission denied" if failed else "")
    monkeypatch.setattr(gitops, "_run", run)
    return calls


def test_the_ticket_branch_is_pushed_with_the_push_token(monkeypatch, tmp_path):
    monkeypatch.setenv("FACTORY_GH_TOKEN", "job-token-1234")
    monkeypatch.setenv("FACTORY_PUSH_TOKEN", "push-token-1234")
    calls = _git(monkeypatch)
    gitops.push_branch(tmp_path, "factory/1-x")
    assert calls == ["push-token-1234"]
    gitops.git_net(tmp_path, "fetch", "origin")                 # everything else stays with the job token
    assert calls[-1] == "job-token-1234"


def test_without_a_push_token_the_job_token_pushes(monkeypatch, tmp_path):
    monkeypatch.setenv("FACTORY_GH_TOKEN", "job-token-1234")
    monkeypatch.delenv("FACTORY_PUSH_TOKEN", raising=False)
    calls = _git(monkeypatch)
    gitops.push_branch(tmp_path, "factory/1-x")
    assert calls == ["job-token-1234"] and not gitops.push_identity()
    monkeypatch.setenv("FACTORY_PUSH_TOKEN", "")                # an unset secret arrives as ""
    assert not gitops.push_identity()


def test_a_refused_push_token_does_not_lose_the_work(monkeypatch, tmp_path):
    monkeypatch.setenv("FACTORY_GH_TOKEN", "job-token-1234")
    monkeypatch.setenv("FACTORY_PUSH_TOKEN", "expired-token-1234")
    calls = _git(monkeypatch, refuse={"expired-token-1234"})
    gitops.push_branch(tmp_path, "factory/1-x")
    assert calls == ["expired-token-1234", "job-token-1234"]


class _Host(hosts.GitHubHost):
    def __init__(self, refuse=()):
        self.repo, self.ticket, self.sent, self.refuse = "me/tiny", 1, [], set(refuse)

    def _gh(self, *args, stdin=None, cwd=None, check=True, token=None):
        if args[0] == "pr":
            return "[]"
        self.sent.append((args[2], args[3], token))
        if token in self.refuse:
            raise hosts.HostError("gh api failed: HTTP 403")
        return json.dumps({"html_url": "https://github.com/me/tiny/pull/7"})


def test_the_pull_request_is_opened_with_the_push_token(monkeypatch):
    monkeypatch.setenv("FACTORY_PUSH_TOKEN", "push-token-1234")
    host = _Host()
    assert host.open_pr("factory/1-x", "main", "t", "b").endswith("/pull/7")
    assert host.sent == [("POST", "repos/me/tiny/pulls", "push-token-1234")]
    refused = _Host(refuse={"push-token-1234"})
    assert refused.open_pr("factory/1-x", "main", "t", "b").endswith("/pull/7")
    assert [t for _, _, t in refused.sent] == ["push-token-1234", None]      # the job token opens it then
    monkeypatch.delenv("FACTORY_PUSH_TOKEN")
    plain = _Host()
    plain.open_pr("factory/1-x", "main", "t", "b")
    assert [t for _, _, t in plain.sent] == [None]


def _ctx(calls, released=()):
    host = SimpleNamespace(
        branch_head=lambda branch: "abc",
        approve_waiting_runs=lambda branch, sha, **kw: calls.append(("approve", kw)) or list(released),
        run_workflow=lambda workflow, ref, inputs=None: calls.append(("run", workflow)))
    return SimpleNamespace(host=host, status={"branch": "factory/1-x"}, cfg={"delivery": {"trigger_workflows": ["ci.yml"]}},
                           emit=lambda *a, **kw: calls.append(("emit", kw.get("outcome"))), note=lambda text: None)


def test_with_a_push_token_no_check_is_waited_for_or_started_twice(monkeypatch):
    monkeypatch.setenv("FACTORY_PUSH_TOKEN", "push-token-1234")
    calls = []
    deliver._start_project_checks(_ctx(calls))
    assert calls == [("approve", {"wait_s": 0})]                 # a run still held from an earlier push is released
    monkeypatch.delenv("FACTORY_PUSH_TOKEN")
    calls.clear()
    deliver._start_project_checks(_ctx(calls))
    assert calls == [("approve", {}), ("run", "ci.yml"), ("emit", "checks_requested")]


def test_the_push_token_is_never_written_down_or_handed_to_an_agent(monkeypatch):
    monkeypatch.setenv("FACTORY_PUSH_TOKEN", "push-token-123456")
    assert agent.redact("env: FACTORY_PUSH_TOKEN=push-token-123456") == "env: FACTORY_PUSH_TOKEN=[entfernt]"
    assert "FACTORY_PUSH_TOKEN" not in agent.clean_env({}, {})


def test_the_workflows_hand_the_push_token_to_the_jobs_that_push():
    assert "FACTORY_PUSH_TOKEN" in settings.OPTIONAL_SECRETS and "FACTORY_PUSH_TOKEN" not in settings.SECRETS
    for name, jobs in (("run-ticket.yml", 3), ("review-pr.yml", 1), ("orchestrate.yml", 1), ("maintenance.yml", 1)):
        text = (ROOT / ".github" / "workflows" / name).read_text()
        assert "      FACTORY_PUSH_TOKEN:\n        required: false" in text, name
        assert text.count("FACTORY_PUSH_TOKEN: ${{ secrets.FACTORY_PUSH_TOKEN }}") == jobs, name
    caller = (ROOT / "templates" / "product" / ".github" / "workflows" / "factory.yml").read_text()
    assert caller.count("FACTORY_PUSH_TOKEN: ${{ secrets.FACTORY_PUSH_TOKEN }}") == 4   # ticket, orchestrate, pr, maintenance
    # the judge runs the product's own code: it gets no token that can start workflows
    ticket = (ROOT / ".github" / "workflows" / "run-ticket.yml").read_text()
    judge = ticket.split("\n  judge:\n")[1].split("\n  deliver:\n")[0]
    assert "FACTORY_PUSH_TOKEN" not in judge
