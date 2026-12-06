"""The board reads the ticket folders of a project a few per query, and each folder only when it changed.

One query for every file of every ticket took GitHub longer than a GraphQL call may take once a project had
well over a hundred tickets; the board then showed "gh: HTTP 502" or 504 instead of the project.
"""
import json
import re

import pytest

from factory import board

REPO = "acme/widget"


def oid(n: int, rev: int = 0) -> str:
    return f"{n:038x}{rev:02x}"


class Github:
    """Stands in for `gh api graphql`: answers a folder query from `self.files`, counts what was asked."""

    def __init__(self, monkeypatch):
        self.asked: list[list[int]] = []      # the tickets of each folder query, in order
        self.fail: set[int] = set()           # a query that asks for one of these fails
        self.files = lambda n: {"status.json": json.dumps({"ticket": n, "phase": "delivered"})}
        monkeypatch.setattr(board.subprocess, "run", self.run)
        monkeypatch.setattr(board, "_FOLDER_FILES", {})
        monkeypatch.setattr(board, "GH_WAITS", ())   # one try per query: what a failed query does is the subject here

    def run(self, argv, **kw):
        query = next(a for a in argv if a.startswith("query="))
        numbers = [int(n) for n in re.findall(r"\bt(\d+): object\(oid:", query)]
        self.asked.append(numbers)

        class Done:
            returncode, stderr = 0, ""
            stdout = json.dumps({"data": {"repository": {
                f"t{n}": {"entries": [{"name": k, "object": {"text": v}} for k, v in self.files(n).items()]}
                for n in numbers}}})

        class Failed:
            returncode, stdout, stderr = 1, "", "gh: HTTP 504"

        return Failed() if self.fail & set(numbers) else Done()


def test_folders_are_read_a_few_per_query(monkeypatch):
    gh = Github(monkeypatch)
    folders = {n: oid(n) for n in range(1, 2 * board.FOLDERS_PER_QUERY + 6)}
    files = board.ticket_folder_files(REPO, folders)
    assert sorted(files) == sorted(folders)
    assert json.loads(files[7]["status.json"])["ticket"] == 7
    assert len(gh.asked) == 3 and all(len(q) <= board.FOLDERS_PER_QUERY for q in gh.asked)
    assert sorted(n for q in gh.asked for n in q) == sorted(folders)   # every folder once


def test_an_unchanged_folder_is_not_read_again(monkeypatch):
    gh = Github(monkeypatch)
    folders = {n: oid(n) for n in range(1, 31)}
    board.ticket_folder_files(REPO, folders)
    gh.asked.clear()
    assert sorted(board.ticket_folder_files(REPO, folders)) == sorted(folders)
    assert gh.asked == []
    # ticket 12 saved again and ticket 31 is new: only these two are read
    gh.files = lambda n: {"status.json": json.dumps({"ticket": n, "phase": "judge"})}
    files = board.ticket_folder_files(REPO, {**folders, 12: oid(12, 1), 31: oid(31)})
    assert gh.asked == [[12, 31]]
    assert json.loads(files[12]["status.json"])["phase"] == "judge"
    assert json.loads(files[11]["status.json"])["phase"] == "delivered"


def test_the_folders_of_two_projects_are_kept_apart(monkeypatch):
    gh = Github(monkeypatch)
    board.ticket_folder_files(REPO, {1: oid(1)})
    gh.files = lambda n: {"status.json": json.dumps({"ticket": n, "phase": "plan"})}
    other = board.ticket_folder_files("acme/gadget", {1: oid(1)})
    assert json.loads(other[1]["status.json"])["phase"] == "plan"
    assert len(gh.asked) == 2


def test_a_failed_query_is_an_error_but_keeps_what_the_others_read(monkeypatch):
    gh = Github(monkeypatch)
    folders = {n: oid(n) for n in range(1, 2 * board.FOLDERS_PER_QUERY + 1)}
    gh.fail = {3}
    with pytest.raises(RuntimeError, match="HTTP 504"):
        board.ticket_folder_files(REPO, folders)
    gh.fail, gh.asked = set(), []
    assert sorted(board.ticket_folder_files(REPO, folders)) == sorted(folders)
    assert len(gh.asked) == 1 and 3 in gh.asked[0]    # only the query that failed is asked again


def test_a_folder_that_is_gone_is_forgotten(monkeypatch):
    gh = Github(monkeypatch)
    board.ticket_folder_files(REPO, {1: oid(1), 2: oid(2)})
    assert sorted(board.ticket_folder_files(REPO, {2: oid(2)})) == [2]
    assert (REPO, 1) not in board._FOLDER_FILES
    gh.asked.clear()
    board.ticket_folder_files(REPO, {1: oid(1), 2: oid(2)})
    assert gh.asked == [[1]]


def test_a_folder_without_a_git_id_is_left_out(monkeypatch):
    gh = Github(monkeypatch)
    assert board.ticket_folder_files(REPO, {1: oid(1), 2: 'x") { id } evil: object(oid: "', 3: None}) == {1: gh.files(1)}
    assert gh.asked == [[1]]


def test_the_project_query_asks_for_no_file_of_a_ticket():
    tickets = next(line for line in board.QUERY.splitlines() if "object(expression: $tree)" in line)
    assert "oid" in tickets and "text" not in tickets
