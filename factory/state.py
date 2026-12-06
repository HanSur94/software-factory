"""Where ticket state lives between runs. Two interchangeable stores."""
from __future__ import annotations

import random
import shutil
import time
from pathlib import Path

from .gitops import GitError, commit_all, git, git_net, git_net_try, git_ok, remote_has_branch


class StatePushError(GitError):
    """The state is committed in the state checkout, but the push did not land."""


class LocalState:
    """A plain directory. Used for local runs."""

    def __init__(self, root: Path):
        self.root = Path(root)

    def open(self, ticket: int) -> Path:
        d = self.root / "tickets" / str(ticket)
        d.mkdir(parents=True, exist_ok=True)
        return d

    def tickets_dir(self) -> Path:
        return self.root / "tickets"

    def open_pr(self, number: int) -> Path:
        """The PR agent's folder for one pull request (factory/pragent.py)."""
        d = self.root / "prs" / str(number)
        d.mkdir(parents=True, exist_ok=True)
        return d

    def save(self, message: str, progress: bool = False) -> None:
        pass

    def settle(self) -> str:
        return "saved"

    def unsaved_tickets(self) -> list[int]:
        return []


class BranchState:
    """Files on an orphan branch of the product repository (storage.state: repo-files).

    Survives runners, gives an audit trail, needs no database. Parallel tickets
    write to different folders, so a rejected push is fixed by rebasing.
    """

    # A dozen running tickets move the branch every few seconds, about as long as one fetch, rebase and push takes,
    # so a push loses that race often. Tickets that lost it together must not come back together: after a lost push
    # a save waits a random time below a cap that doubles (0.5 s, 1 s, 2 s ... 15 s).
    WAIT_FIRST, WAIT_CAP = 0.5, 15.0
    SAVE_SECONDS = 120.0     # an important save (a result, a stop, a verdict) may wait this long in all
    SETTLE_SECONDS = 45.0    # the last try at the end of the job
    PROGRESS_TRIES, PROGRESS_SECONDS = 3, 4.0   # a progress save is repeated by the next one: it gives up early
    MAX_TRIES = 40           # a bound for a remote that answers at once, whatever the waits add up to

    def __init__(self, repo: Path, branch: str, workdir: Path, author: dict):
        self.repo, self.branch, self.author = Path(repo), branch, author
        self.wt = Path(workdir) / "state"
        self.ticket: int | None = None   # the ticket this run works on: its folder is what a rescue carries
        self.unsaved: str | None = None  # the save whose push did not land yet
        self.rescued = False             # the unsaved state lies on the ticket's rescue branch

    def _checkout(self) -> None:
        if (self.wt / ".git").exists():
            return
        git(self.repo, "worktree", "prune")
        if remote_has_branch(self.repo, self.branch):
            git_net(self.repo, "fetch", "--quiet", "origin", f"+refs/heads/{self.branch}:refs/remotes/origin/{self.branch}")
            git(self.repo, "worktree", "add", "--quiet", "-B", self.branch, str(self.wt), f"origin/{self.branch}")
        else:
            git(self.repo, "worktree", "add", "--quiet", "--detach", str(self.wt))
            git(self.wt, "checkout", "--quiet", "--orphan", self.branch)
            git(self.wt, "rm", "-rf", "--quiet", ".", check=False)
            (self.wt / "README.md").write_text(
                "Zustand der Software Factory: ein Ordner je Ticket mit Vertragsdateien und Ereignissen.\n"
                "Dieser Branch wird von der Factory geschrieben.\n")

    def open(self, ticket: int) -> Path:
        self._checkout()
        self.ticket = ticket
        self._take_rescue(ticket)
        d = self.wt / "tickets" / str(ticket)
        d.mkdir(parents=True, exist_ok=True)
        return d

    def tickets_dir(self) -> Path:
        self._checkout()
        return self.wt / "tickets"

    def open_pr(self, number: int) -> Path:
        """The PR agent's folder for one pull request (factory/pragent.py)."""
        self._checkout()
        d = self.wt / "prs" / str(number)
        d.mkdir(parents=True, exist_ok=True)
        return d

    # ---- a save that lost every try: the ticket's rescue branch -------------------------------------------
    # Nobody else writes that branch, so its push cannot lose a race. The next run of the ticket (or the
    # orchestrator's sweep) takes the ticket's folder from it into the state branch and deletes it.

    def rescue_branch(self, ticket: int) -> str:
        return f"{self.branch}-unsaved/{ticket}"

    def unsaved_tickets(self) -> list[int]:
        """Tickets whose newest state lies on a rescue branch, not on the state branch."""
        out = git_net(self.repo, "ls-remote", "--heads", "origin", f"{self.branch}-unsaved/*", check=False)
        return sorted({int(name) for line in out.splitlines() if (name := line.rsplit("/", 1)[-1]).isdigit()})

    def _rescue(self) -> bool:
        if self.ticket is None:
            return False
        ok, _ = git_net_try(self.wt, "push", "--quiet", "--force", "origin",
                            f"HEAD:refs/heads/{self.rescue_branch(self.ticket)}")
        return ok

    def _drop_rescue(self, ticket: int) -> None:
        git_net_try(self.repo, "push", "--quiet", "origin", "--delete", f"refs/heads/{self.rescue_branch(ticket)}")

    def _take_rescue(self, ticket: int) -> None:
        """Take in what an earlier run of this ticket could not push to the state branch."""
        name = self.rescue_branch(ticket)
        if not git_net(self.repo, "ls-remote", "--heads", "origin", name, check=False):
            return
        ok, _ = git_net_try(self.wt, "fetch", "--quiet", "origin", f"+refs/heads/{name}:refs/remotes/origin/{name}")
        if not ok:
            return   # still there for the next run
        folder = f"tickets/{ticket}"

        def written(ref: str) -> int:
            return int(git(self.wt, "log", "-1", "--format=%ct", ref, "--", folder, check=False) or 0)
        # A later save of the same run may have landed after the rescue (its commits are on the state branch then,
        # rebased or not), or a newer run has written the folder since: then the state branch is the newer one.
        ahead = any(line.startswith("+") for line in git(self.wt, "cherry", "HEAD", f"origin/{name}", check=False).splitlines())
        if ahead and written(f"origin/{name}") >= written("HEAD") and git_ok(self.wt, "cat-file", "-e", f"origin/{name}:{folder}"):
            shutil.rmtree(self.wt / folder, ignore_errors=True)
            git(self.wt, "checkout", "--quiet", f"origin/{name}", "--", folder)
            self.save(f"#{ticket}: taken over from a run that could not save")
            if self.unsaved:
                return   # lost the race again: the rescue branch now holds this checkout
            print(f"[factory] #{ticket}: took over the state an earlier run could not save", flush=True)
        self._drop_rescue(ticket)

    def _abort_rebase(self) -> None:
        """A rebase cut off earlier (a failed save) blocks every later one."""
        if not (self.wt / ".git").exists():
            return
        for name in ("rebase-merge", "rebase-apply"):
            path = Path(git(self.wt, "rev-parse", "--git-path", name, check=False) or name)
            if (path if path.is_absolute() else self.wt / path).exists():
                git(self.wt, "rebase", "--abort", check=False)
                return

    def _wait(self, lost: int) -> float:
        """Seconds to wait after the lost push number `lost` (1, 2, ...): random, below a cap that doubles."""
        return random.uniform(0.0, min(self.WAIT_FIRST * 2 ** (lost - 1), self.WAIT_CAP))

    def _push(self, seconds: float, tries: int) -> str:
        """Push the state checkout until it lands, the waits add up to `seconds`, or `tries` are used up.
        Returns "" when it landed, otherwise what the last try said."""
        # Rebasing rewrites commits, so git wants a committer. A GitHub-hosted runner has none configured.
        who = ["-c", f"user.name={self.author['name']}", "-c", f"user.email={self.author['email']}"]
        error, waited = "", 0.0
        for lost in range(1, tries + 1):
            ok, error = git_net_try(self.wt, "push", "--quiet", "origin", f"HEAD:refs/heads/{self.branch}")
            if ok:
                return ""
            if not remote_has_branch(self.repo, self.branch):
                break  # not a race with another ticket: retrying will not help
            fetched, fetch_error = git_net_try(self.wt, "fetch", "--quiet", "origin",
                                               f"+refs/heads/{self.branch}:refs/remotes/origin/{self.branch}")
            if not fetched:
                error = fetch_error or error
            elif not git_ok(self.wt, *who, "rebase", "--quiet", f"origin/{self.branch}"):
                git(self.wt, "rebase", "--abort", check=False)
                error = f"rebase onto origin/{self.branch} failed"
            pause = self._wait(lost)
            if lost == tries or waited + pause > seconds:
                break
            time.sleep(pause)
            waited += pause
        return error or "push rejected"

    def save(self, message: str, progress: bool = False) -> None:
        """Commit the state checkout and push it. A progress save gives up early and raises; an important save
        waits much longer, and when it still loses, the commit stays in the checkout and goes to the ticket's
        rescue branch, so the run can go on. It raises only when that failed as well."""
        self._abort_rebase()
        if not commit_all(self.wt, f"state {message}", self.author) and not self.unsaved:
            return
        error = self._push(self.PROGRESS_SECONDS if progress else self.SAVE_SECONDS, self.PROGRESS_TRIES if progress else self.MAX_TRIES)
        if not error:
            self._landed()
            return
        if progress:
            raise StatePushError(f"could not push state to {self.branch}: {error}")
        self.unsaved = message
        self.rescued = self._rescue()
        if not self.rescued:
            raise StatePushError(f"could not push state to {self.branch}: {error}")
        print(f"[factory] state not pushed to {self.branch} ({error[-200:]}); kept on {self.rescue_branch(self.ticket)}",
              flush=True)

    def _landed(self) -> None:
        if self.rescued and self.ticket is not None:
            self._drop_rescue(self.ticket)
        self.unsaved, self.rescued = None, False

    def settle(self) -> str:
        """The end of the job: one more try for a save that did not land. "saved", "rescued" (the state lies on
        the ticket's rescue branch and the next run takes it in) or "lost"."""
        if not self.unsaved:
            return "saved"
        self._abort_rebase()
        if not self._push(self.SETTLE_SECONDS, self.MAX_TRIES):
            self._landed()
            return "saved"
        self.rescued = self.rescued or self._rescue()
        return "rescued" if self.rescued else "lost"
