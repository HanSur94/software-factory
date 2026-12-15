"""A listing GitHub did not give (rate limit, 5xx, no network) is an error with a reason, never an empty list
and never a TypeError (orchestrate sweep, 2026-12-14: `string indices must be integers` at i["number"])."""
from types import SimpleNamespace

import pytest

from factory import aftermerge, backlog, hosts

RATE_LIMIT = '{"message": "API rate limit exceeded for installation ID 1.", "documentation_url": "https://docs.github.com"}'


def _host(monkeypatch, answer: str):
    """A GitHubHost whose gh prints `answer`, as `gh api` does on stdout when GitHub refuses a call."""
    host = hosts.GitHubHost.__new__(hosts.GitHubHost)
    host.repo, host.owner, host.ticket = "me/tiny", "me", 0
    monkeypatch.setattr(hosts.GitHubHost, "_gh", lambda self, *args, **kw: answer)
    return host


def test_an_error_object_instead_of_issues_is_a_clear_host_error(monkeypatch):
    host = _host(monkeypatch, RATE_LIMIT)
    with pytest.raises(hosts.HostError, match="GitHub gave no list of issues labelled factory:running: API rate limit"):
        host.open_issues("factory:running")


def test_no_answer_at_all_is_a_host_error_too(monkeypatch):
    """Read as an empty list, a failed call would tell the orchestrator that no ticket runs, and it would start
    more tickets than the project allows."""
    host = _host(monkeypatch, "")
    with pytest.raises(hosts.HostError, match="no answer"):
        host.open_issues("factory:running")


def test_a_list_is_read_as_before(monkeypatch):
    host = _host(monkeypatch, '[{"number": 3, "created_at": "2026-12-14T10:00:00Z"},'
                              ' {"number": 4, "created_at": "2026-12-14T11:00:00Z", "pull_request": {}}]')
    assert host.open_issues("factory:queued") == [
        {"number": 3, "created_at": "2026-12-14T10:00:00Z", "updated_at": "2026-12-14T10:00:00Z"}]


def test_as_list_names_the_reason():
    assert hosts.as_list([1], "things") == [1]
    with pytest.raises(hosts.HostError, match="things: 502"):
        hosts.as_list({"status": "502"}, "things")
    with pytest.raises(hosts.HostError, match="no answer"):
        hosts.as_list(None, "things")


def test_the_merge_pause_check_survives_an_error_object(monkeypatch):
    """aftermerge.paused asks again at the next merge when GitHub did not answer."""
    host = _host(monkeypatch, RATE_LIMIT)
    ctx = SimpleNamespace(cfg={"human": {"labels": {"reverted": "factory:reverted"}}}, host=host)
    monkeypatch.setattr(aftermerge, "settings", lambda cfg: {"pause": True})
    assert aftermerge.paused(ctx) is None


def test_the_backlog_planner_does_not_read_an_error_object_as_issues(monkeypatch):
    host = _host(monkeypatch, RATE_LIMIT)
    with pytest.raises(hosts.HostError, match="open issues: API rate limit"):
        backlog._issues(host, "open")
