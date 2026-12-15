"""Ticket system and code host. Two interchangeable adapters: GitHub and local files."""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path
from urllib.parse import quote

from . import events, gitops, i18n

MARK = "<!-- software-factory -->"  # tells factory comments from the owner's


# The name of the secret with a second identity's token (a GitHub App installation or a bot account). GitHub lets
# nobody approve or request changes on a pull request they opened, and the factory opens its pull requests with the
# job token. A review posted with this token counts: "Changes requested" blocks, "Approved" meets a branch protection.
REVIEW_TOKEN = "FACTORY_REVIEW_TOKEN"
COMMENT_ONLY = i18n.t(i18n.DEFAULT, "gh.review.comment_only")
BLOCKING = tuple(text.split("{text}")[0] for text in i18n.every("gh.review.blocking"))   # how the factory's own findings start


def comment_only(body: str, lang: str = i18n.DEFAULT) -> str:
    """The review's text with the note that it is only a comment, once."""
    if any(note in body for note in i18n.every("gh.review.comment_only")):
        return body
    return f"{body}\n\n{i18n.t(lang, 'gh.review.comment_only')}"


def review_identity() -> bool:
    """True when reviews are posted with a second identity."""
    return bool(os.environ.get(REVIEW_TOKEN))


class HostError(RuntimeError):
    pass


def as_list(found, what: str) -> list:
    """A listing GitHub answered, or HostError. A call that failed (rate limit, a 5xx, no network) answers with an
    error object or nothing at all instead of a list; read as an empty list it would tell a caller that nothing is
    running or waiting, and iterating the object breaks with a TypeError that names nothing."""
    if isinstance(found, list):
        return found
    reason = (found.get("message") or found.get("status")) if isinstance(found, dict) else None
    raise HostError(f"GitHub gave no list of {what}: {str(reason or 'no answer')[:300]}")


class GitHubHost:
    remote = True
    lang = i18n.DEFAULT   # set by the run that uses the host (cli.make_ctx)

    def __init__(self, repo_dir: Path, ticket: int):
        self.ticket = ticket
        self.repo = os.environ.get("GITHUB_REPOSITORY") or self._gh("repo", "view", "--json", "nameWithOwner",
                                                                     "--jq", ".nameWithOwner", cwd=repo_dir)
        self.owner = self.repo.split("/")[0]

    def _gh(self, *args: str, stdin: str | None = None, cwd: Path | None = None, check: bool = True,
            token: str | None = None) -> str:
        env = dict(os.environ)
        if env.get("FACTORY_GH_TOKEN"):
            env["GH_TOKEN"] = env["FACTORY_GH_TOKEN"]
        if token:
            env["GH_TOKEN"] = token
        proc = subprocess.run(["gh", *args], input=stdin, text=True, capture_output=True, env=env,
                              cwd=str(cwd) if cwd else None, timeout=120)
        if check and proc.returncode != 0:
            raise HostError(f"gh {' '.join(args[:3])} failed: {proc.stderr.strip()[-400:]}")
        return proc.stdout.strip()

    def _api(self, method: str, path: str, body: dict | None = None, check: bool = True, token: str | None = None):
        args = ["api", "-X", method, f"repos/{self.repo}/{path}"]
        out = self._gh(*args, "--input", "-", stdin=json.dumps(body), check=check, token=token) if body is not None \
            else self._gh(*args, check=check, token=token)
        return json.loads(out) if out.startswith(("{", "[")) else None

    def default_branch(self) -> str:
        return self._gh("api", f"repos/{self.repo}", "--jq", ".default_branch")

    def issue(self) -> dict:
        raw = self._api("GET", f"issues/{self.ticket}")
        comments = self._api("GET", f"issues/{self.ticket}/comments?per_page=100") or []
        return {
            "number": self.ticket, "title": raw["title"], "body": raw.get("body") or "",
            "labels": [label["name"] for label in raw.get("labels", [])],
            "comments": [{
                "body": c.get("body") or "", "created_at": c["created_at"],
                "by_owner": c["user"]["login"] == self.owner and MARK not in (c.get("body") or ""),
            } for c in comments],
        }

    def current_labels(self) -> list[str]:
        """The issue's labels right now: the owner may have aborted the ticket while this run works."""
        raw = self._api("GET", f"issues/{self.ticket}", check=False) or {}
        return [label["name"] for label in raw.get("labels", [])]

    def comment(self, body: str) -> str:
        created = self._api("POST", f"issues/{self.ticket}/comments", {"body": f"{body}\n\n{MARK}"})
        return created["created_at"]

    def labels(self, add: list[str] = (), remove: list[str] = ()) -> None:
        self.labels_on(self.ticket, add, remove)

    def labels_on(self, number: int, add: list[str] = (), remove: list[str] = ()) -> None:
        for name in remove:
            self._api("DELETE", f"issues/{number}/labels/{quote(name, safe='')}", check=False)
        if add:
            self._api("POST", f"issues/{number}/labels", {"labels": list(add)})

    def create_issue(self, title: str, body: str, labels: list[str]) -> int:
        return int(self._api("POST", "issues", {"title": title, "body": f"{body}\n\n{MARK}", "labels": list(labels)})["number"])

    def issue_info(self, number: int) -> dict:
        raw = self._api("GET", f"issues/{number}")
        return {"number": number, "state": raw["state"], "body": raw.get("body") or "",
                "labels": [label["name"] for label in raw.get("labels", [])]}

    def close_issue_number(self, number: int) -> None:
        self._api("PATCH", f"issues/{number}", {"state": "closed", "state_reason": "completed"}, check=False)

    def push(self, worktree: Path, branch: str) -> None:
        gitops.push_branch(worktree, branch)

    def open_pr(self, branch: str, base: str, title: str, body: str) -> str:
        existing = self._gh("pr", "list", "--repo", self.repo, "--head", branch, "--state", "open",
                            "--json", "number,url")
        found = json.loads(existing or "[]")
        if found:
            self._api("PATCH", f"pulls/{found[0]['number']}", {"title": title, "body": body})
            return found[0]["url"]
        new = {"title": title, "head": branch, "base": base, "body": body}
        token = os.environ.get(gitops.PUSH_TOKEN)
        if token:   # opened with the push token, the pull request's workflows start without waiting for an approval
            try:
                return self._api("POST", "pulls", new, token=token)["html_url"]
            except HostError as exc:
                print(f"[factory] pull request with {gitops.PUSH_TOKEN} refused, trying the job token: {str(exc)[:200]}", flush=True)
        return self._api("POST", "pulls", new)["html_url"]

    def pr_diff(self, url: str) -> dict[str, str | None]:
        """Each changed file of the pull request with its patch (None for a file too big or binary to show one)."""
        number = url.rstrip("/").rsplit("/", 1)[-1]
        out = self._gh("api", "--paginate", f"repos/{self.repo}/pulls/{number}/files",
                       "--jq", ".[] | {filename, patch}")
        return {f["filename"]: f.get("patch") for f in map(json.loads, out.splitlines()) if f}

    def post_review(self, url: str, review: dict) -> str:
        """Post a review on the pull request. Returns the event it was posted as.

        GitHub refuses "Request changes" (and "Approve") from the pull request's author, and the factory opens its pull
        requests with the same token it reviews with: then the review is posted as a comment, its text says the
        verdict."""
        number = url.rstrip("/").rsplit("/", 1)[-1]
        token = os.environ.get(REVIEW_TOKEN)
        if token and review["event"] != "COMMENT":   # a second identity: its approval and its request for changes count
            try:
                self._api("POST", f"pulls/{number}/reviews", review, token=token)
                return review["event"]
            except HostError as exc:
                print(f"[factory] review with {REVIEW_TOKEN} refused, trying the job token: {str(exc)[:200]}", flush=True)
        try:
            self._api("POST", f"pulls/{number}/reviews", review)
            return review["event"]
        except HostError:
            if review["event"] == "COMMENT":
                raise
        # The verdict stays in the text; the note says why GitHub shows it as a plain comment.
        self._api("POST", f"pulls/{number}/reviews", {**review, "event": "COMMENT", "body": comment_only(review["body"], self.lang)})
        return "COMMENT"

    can_merge = True

    def merge_pr(self, url: str, branch: str, method: str) -> str | None:
        """Merge the pull request. Returns None on success, otherwise GitHub's reason."""
        number = url.rstrip("/").rsplit("/", 1)[-1]
        env = dict(os.environ)
        if env.get("FACTORY_GH_TOKEN"):
            env["GH_TOKEN"] = env["FACTORY_GH_TOKEN"]
        error = ""
        for _ in range(4):  # right after a push GitHub may still be computing mergeability
            proc = subprocess.run(["gh", "api", "-X", "PUT", f"repos/{self.repo}/pulls/{number}/merge",
                                   "-f", f"merge_method={method}"], text=True, capture_output=True, env=env, timeout=120)
            if proc.returncode == 0:
                if branch:
                    self._api("DELETE", f"git/refs/heads/{branch}", check=False)
                return None
            error = (proc.stdout + proc.stderr).strip()[-300:]
            time.sleep(5)
        return error

    def close_issue(self) -> None:
        self._api("PATCH", f"issues/{self.ticket}", {"state": "closed", "state_reason": "completed"}, check=False)

    @staticmethod
    def caller_workflow() -> str:
        ref = os.environ.get("FACTORY_CALLER_WORKFLOW", "")  # owner/repo/.github/workflows/x.yml@refs/heads/main
        return ref.split("@")[0].rsplit("/", 1)[-1] or "factory.yml"

    def dispatch(self, issue: int | None = None, dry_run: bool = False) -> None:
        """Start the next round. workflow_dispatch is the one event the job token may trigger."""
        self._gh("workflow", "run", self.caller_workflow(), "--repo", self.repo, "--ref", self.default_branch(),
                 "-f", f"issue={issue or self.ticket}", *(["-f", "dry_run=true"] if dry_run else []))

    def open_issues(self, label: str) -> list[dict]:
        """Open issues with this label, oldest first: number, creation time and when the issue last changed
        (a label set or taken away counts as a change)."""
        found = as_list(self._api("GET", f"issues?state=open&per_page=100&sort=created&direction=asc&labels="
                                         f"{quote(label, safe='')}", check=False), f"issues labelled {label}")
        return [{"number": i["number"], "created_at": i["created_at"], "updated_at": i.get("updated_at") or i["created_at"]}
                for i in found if isinstance(i, dict) and "pull_request" not in i]

    def active_runs(self) -> list[dict]:
        """Runs of the factory workflow that are not finished: id, creation time and the event that started it. The run asking is left out:
        a sweep is itself a run of that workflow, newer than every ticket's last event, and counted as one that
        might belong to a ticket it made the orchestrator wait on every ticket that broke off."""
        out = self._gh("run", "list", "--repo", self.repo, "--workflow", self.caller_workflow(), "--limit", "100",
                       "--json", "databaseId,status,createdAt,event", check=False)
        own = os.environ.get("GITHUB_RUN_ID", "")
        return [{"id": str(r["databaseId"]), "created_at": r["createdAt"], "event": r.get("event")}
                for r in json.loads(out or "[]")
                if r["status"] not in ("completed",) and str(r["databaseId"]) != own]

    def runners(self) -> list[dict]:
        """The repository's own runners: name, status and labels. Needs a token that may administer the
        repository; with the job's own token this raises, and the caller falls back to what the project says."""
        found = self._api("GET", "actions/runners?per_page=100") or {}
        return [{"name": r.get("name"), "status": r.get("status"), "labels": [x.get("name") for x in r.get("labels") or []]}
                for r in found.get("runners") or []]

    def pr_info(self, url: str) -> dict:
        """Size and merge commit of a pull request, for the closing report."""
        pr = self._api("GET", f"pulls/{url.rstrip('/').rsplit('/', 1)[-1]}", check=False) or {}
        return {k: pr.get(k) for k in ("merge_commit_sha", "changed_files", "additions", "deletions") if pr.get(k) is not None}

    def pull_request(self, url: str) -> dict | None:
        """The head commit of an open pull request and whether GitHub sees a merge conflict with its base, in one
        call. None when the pull request is no longer open."""
        number = url.rstrip("/").rsplit("/", 1)[-1]
        for attempt in range(3):
            pr = self._api("GET", f"pulls/{number}", check=False) or {}
            if pr.get("state") != "open":
                return None
            if pr.get("mergeable") is not None or attempt == 2:
                break
            time.sleep(3)   # GitHub computes mergeability only when asked, and answers null until it has
        # mergeable_state: clean, behind (the base moved on and the branch protection wants it current), dirty (a
        # conflict), blocked (required checks or reviews missing), unstable (other checks red), unknown (computing).
        state = pr.get("mergeable_state") or "unknown"
        return {"head": (pr.get("head") or {}).get("sha"), "conflict": state == "dirty", "merge_state": state}

    def update_branch(self, url: str, head: str) -> str | None:
        """Let GitHub merge the base into the pull request's branch. None on success, otherwise GitHub's reason."""
        number = url.rstrip("/").rsplit("/", 1)[-1]
        try:
            self._api("PUT", f"pulls/{number}/update-branch", {"expected_head_sha": head})
        except HostError as exc:
            return str(exc)[-300:]
        return None

    # ---- one merge at a time, and what happens after it (deliver, aftermerge) ----

    def behind_base(self, url: str) -> int:
        """How many commits of its base branch the pull request's branch does not contain."""
        pr = self._api("GET", f"pulls/{url.rstrip('/').rsplit('/', 1)[-1]}", check=False) or {}
        base, head = (pr.get("base") or {}).get("ref"), (pr.get("head") or {}).get("sha")
        if not base or not head:
            return 0
        found = self._api("GET", f"compare/{quote(base, safe='')}...{head}", check=False) or {}
        return int(found.get("behind_by") or 0)

    def _graphql(self, query: str, **fields) -> dict:
        args = [x for key, value in fields.items()
                for x in (("-F", f"{key}={value}") if isinstance(value, int) else ("-f", f"{key}={value}"))]
        out = self._gh("api", "graphql", "-f", f"query={query}", *args, check=False)
        try:
            return json.loads(out) or {}
        except ValueError:
            return {}

    def merge_queue(self, base: str) -> bool:
        """Whether the base branch has a merge queue (a branch rule of the repository)."""
        owner, name = self.repo.split("/")
        query = "query($o:String!,$n:String!,$b:String!){repository(owner:$o,name:$n){mergeQueue(branch:$b){id}}}"
        found = self._graphql(query, o=owner, n=name, b=base)
        return bool((((found.get("data") or {}).get("repository") or {}).get("mergeQueue") or {}).get("id"))

    def enqueue_pr(self, url: str) -> str | None:
        """Put the pull request into the merge queue of its base. None on success, otherwise GitHub's reason."""
        pr = self._api("GET", f"pulls/{url.rstrip('/').rsplit('/', 1)[-1]}", check=False) or {}
        if not pr.get("node_id"):
            return i18n.t(self.lang, "gh.hold.pr_unreadable")
        mutation = "mutation($id:ID!){enqueuePullRequest(input:{pullRequestId:$id}){mergeQueueEntry{id}}}"
        found = self._graphql(mutation, id=pr["node_id"])
        if (((found.get("data") or {}).get("enqueuePullRequest") or {}).get("mergeQueueEntry") or {}).get("id"):
            return None
        errors = "; ".join(str(e.get("message") or "") for e in found.get("errors") or [])
        return (errors or i18n.t(self.lang, "gh.hold.no_answer"))[:300]

    def pr_state(self, url: str) -> dict | None:
        """Whether a pull request is merged, and whether it waits in the merge queue. None when GitHub says nothing."""
        owner, name = self.repo.split("/")
        query = ("query($o:String!,$n:String!,$p:Int!){repository(owner:$o,name:$n){pullRequest(number:$p){"
                 "state merged isInMergeQueue}}}")
        found = self._graphql(query, o=owner, n=name, p=int(url.rstrip("/").rsplit("/", 1)[-1]))
        pr = ((found.get("data") or {}).get("repository") or {}).get("pullRequest")
        if not pr:
            return None
        return {"open": pr.get("state") == "OPEN", "merged": bool(pr.get("merged")), "queued": bool(pr.get("isInMergeQueue"))}

    def commit_parents(self, sha: str) -> list[str]:
        """The commits right before this one; the first is the one on the same branch."""
        found = self._api("GET", f"commits/{sha}", check=False) or {}
        return [p["sha"] for p in found.get("parents") or [] if p.get("sha")]

    def reopen_issue(self) -> None:
        self._api("PATCH", f"issues/{self.ticket}", {"state": "open"}, check=False)

    def failed_check(self, sha: str) -> tuple[str, str] | None:
        """(check name, workflow run id) of a red check on this commit that no run of the same name made up for."""
        runs = (self._api("GET", f"commits/{sha}/check-runs?per_page=100", check=False) or {}).get("check_runs") or []
        green = {r["name"] for r in runs if r.get("conclusion") in ("success", "neutral", "skipped")}
        for r in runs:
            match = re.search(r"/actions/runs/(\d+)", r.get("details_url") or "")
            if r.get("conclusion") in ("failure", "timed_out") and r["name"] not in green and match:
                return r["name"], match.group(1)
        return None

    def run_workflow(self, workflow: str, ref: str, inputs: dict | None = None) -> None:
        """Start one of the project's own workflows on a branch (it needs a workflow_dispatch trigger)."""
        fields = [x for key, value in (inputs or {}).items() for x in ("-f", f"{key}={value}")]
        self._gh("workflow", "run", workflow, "--repo", self.repo, "--ref", ref, *fields)

    def approve_waiting_runs(self, branch: str, sha: str, wait_s: int = 45, settle_s: int = 20) -> list[str]:
        """Release the project's own workflows that GitHub holds on a pull request the factory opened.

        A pull request opened with the job token gets its pull_request workflows only as runs that wait for an
        approval (action_required). Until someone approves them the checks the branch protection requires
        never report on the pull request, and it stays blocked. Waits a little for the runs to appear, and after
        the first one a little longer: GitHub lists the held runs of one push one after another, and a workflow
        that shows up a moment later must not be left waiting. Returns the names of the workflows it released."""
        deadline, released, done = time.time() + wait_s, [], set()
        while True:
            out = self._gh("run", "list", "--repo", self.repo, "--branch", branch, "--limit", "30", "--json",
                           "databaseId,conclusion,event,headSha,workflowName", check=False)
            waiting = [r for r in json.loads(out or "[]") if r.get("conclusion") == "action_required"
                       and r.get("headSha") == sha and r.get("event") == "pull_request" and r["databaseId"] not in done]
            for run in waiting:
                if self._api("POST", f"actions/runs/{run['databaseId']}/approve", {}, check=False) is not None:
                    released.append(run["workflowName"])
                    done.add(run["databaseId"])
            if waiting and released and wait_s:
                deadline = max(deadline, time.time() + settle_s)   # more may follow the ones just found
            if time.time() >= deadline:
                return released
            time.sleep(min(10, max(1, settle_s // 2)) if released else 10)

    def branch_head(self, branch: str) -> str | None:
        ref = self._api("GET", f"git/ref/heads/{quote(branch, safe='/')}", check=False)
        return ((ref or {}).get("object") or {}).get("sha")

    def failed_log(self, run_id: str, limit: int = 12000, wait_s: int = 300) -> str:
        """The log of the failed steps of a workflow run, newest part kept. A result reported by the run's own
        last job (report-ci.yml) arrives before the run has ended, and GitHub gives no log until it has."""
        deadline = time.time() + wait_s
        while time.time() < deadline and self._gh("run", "view", str(run_id), "--repo", self.repo, "--json", "status",
                                                  "--jq", ".status", check=False) not in ("completed", ""):
            time.sleep(10)
        text = self._gh("run", "view", str(run_id), "--repo", self.repo, "--log-failed", check=False)
        return text[-limit:]

    def run_url(self, run_id: str) -> str:
        return f"https://github.com/{self.repo}/actions/runs/{run_id}"

    def pr_ci(self, ref: str | None) -> list[str] | None:
        """What tests a pull request of this project: the workflow files on `ref` that run on pull requests, and
        the checks its branch protection requires. Empty: the project has no CI on pull requests. None: unknown."""
        from . import projectci

        at = f"?ref={quote(ref, safe='')}" if ref else ""
        listing = self._api("GET", f"contents/.github/workflows{at}", check=False)
        if isinstance(listing, dict) and str(listing.get("status")) == "404":
            listing = []   # a repository without a workflow folder
        if not isinstance(listing, list):
            return None   # no answer, or an error that says nothing about the project (rate limit, 502)
        files = {}
        try:
            for entry in listing:
                if entry.get("type") == "file" and entry["name"].endswith((".yml", ".yaml")):
                    files[entry["name"]] = self._gh("api", "-H", "Accept: application/vnd.github.raw",
                                                    f"repos/{self.repo}/contents/{entry['path']}{at}")
        except HostError:
            return None   # a file that could not be read may be the one that tests pull requests
        found = projectci.workflows(files)
        if ref:   # a required check may come from outside GitHub Actions (another CI service reporting a status)
            rules = self._api("GET", f"branches/{quote(ref, safe='')}/protection/required_status_checks", check=False)
            found += [f"Branch-Schutz: {c}" for c in (rules.get("contexts") or [] if isinstance(rules, dict) else [])]
        return found

    def waiting_workflows(self, sha: str) -> list[str]:
        """The workflows whose only runs on this commit wait for an approval (action_required). Such a run has no
        jobs yet, so it shows as no check at all: the commit looks tested by whatever else reported on it."""
        found = self._api("GET", f"actions/runs?head_sha={sha}&per_page=100", check=False)
        by_name: dict[str, set] = {}
        for r in (found.get("workflow_runs") or [] if isinstance(found, dict) else []):
            by_name.setdefault(r.get("name") or r.get("path") or "?", set()).add(r.get("conclusion") == "action_required")
        return sorted(name for name, held in by_name.items() if held == {True})

    def check_states(self, sha: str | None) -> dict[str, str]:
        """Each check on a commit by name: green, pending or red. A check counts once, by name: a run of it that
        passed is enough, so a duplicate that was cancelled or waits for approval does not hold the merge back.
        Commit statuses (the older API) count under their context. A workflow that only waits for an approval on
        this commit counts as pending under its own name: none of its checks exist yet, and without this a commit
        would be green on the jobs of another workflow alone (the factory's own, which are skipped)."""
        if not sha:
            return {}
        runs = (self._api("GET", f"commits/{sha}/check-runs?per_page=100", check=False) or {}).get("check_runs") or []
        by_name: dict[str, set] = {}
        for r in runs:
            state = "green" if r.get("conclusion") in ("success", "neutral", "skipped") else \
                "pending" if r.get("status") != "completed" else "red"
            by_name.setdefault(r.get("name") or "?", set()).add(state)
        status = (self._api("GET", f"commits/{sha}/status", check=False) or {})
        for s in status.get("statuses") or []:
            state = {"success": "green", "pending": "pending"}.get(s.get("state"), "red")
            by_name.setdefault(s.get("context") or "status", set()).add(state)
        states = {name: "green" if "green" in s else "pending" if "pending" in s else "red" for name, s in by_name.items()}
        for workflow in self.waiting_workflows(sha):
            states[f"{workflow} (wartet auf Freigabe)"] = "pending"
        return states

    def checks_state(self, sha: str | None) -> str:
        """green, pending or red for all checks on a commit together. No check at all is pending, never green."""
        states = list(self.check_states(sha).values())
        if not states:
            return "pending"
        return "red" if "red" in states else "pending" if "pending" in states else "green"

    # ---- for the PR agent (factory/pragent.py) ----

    def open_pulls(self) -> list[dict]:
        """Every open pull request, as GitHub lists them."""
        out = self._gh("api", "--paginate", f"repos/{self.repo}/pulls?state=open&per_page=100", "--jq", ".[]", check=False)
        return [json.loads(line) for line in (out or "").splitlines() if line.strip()]

    def pull(self, number: int) -> dict | None:
        """One pull request with its size and mergeability."""
        return self._api("GET", f"pulls/{number}", check=False)

    def pr_files(self, number: int) -> list[str]:
        out = self._gh("api", "--paginate", f"repos/{self.repo}/pulls/{number}/files?per_page=100", "--jq", ".[].filename",
                       check=False)
        return [f for f in (out or "").splitlines() if f]

    def review(self, url: str, review_id: int | str) -> dict | None:
        """One submitted review on a pull request, with the comments it left on lines. None when it cannot be read."""
        number = url.rstrip("/").rsplit("/", 1)[-1]
        raw = self._api("GET", f"pulls/{number}/reviews/{review_id}", check=False)
        if not isinstance(raw, dict) or not raw.get("id"):
            return None
        comments = self._api("GET", f"pulls/{number}/reviews/{review_id}/comments?per_page=100", check=False)
        return {"id": raw["id"], "state": str(raw.get("state") or "").lower(), "body": raw.get("body") or "",
                "author": (raw.get("user") or {}).get("login") or "", "commit": raw.get("commit_id"),
                "url": raw.get("html_url") or url,
                "comments": [{"id": c["id"], "file": c.get("path") or "", "line": c.get("line") or c.get("original_line"),
                              "text": c.get("body") or ""} for c in (comments if isinstance(comments, list) else [])]}

    def reply_review_comment(self, url: str, comment_id: int, body: str) -> None:
        """Answer under a comment a review left on a line."""
        number = url.rstrip("/").rsplit("/", 1)[-1]
        self._api("POST", f"pulls/{number}/comments/{comment_id}/replies", {"body": body + "\n\n" + MARK})

    def _threads(self, number: int) -> list[dict]:
        owner, name = self.repo.split("/")
        query = ("query($o:String!,$n:String!,$p:Int!){repository(owner:$o,name:$n){pullRequest(number:$p){"
                 "reviewThreads(first:100){nodes{id isResolved comments(first:1){nodes{body path line databaseId}}}}}}}")
        out = self._gh("api", "graphql", "-f", f"query={query}", "-f", f"o={owner}", "-f", f"n={name}", "-F", f"p={number}",
                       check=False)
        try:
            return json.loads(out)["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"] or []
        except (ValueError, KeyError, TypeError):
            return []

    def open_threads(self, number: int) -> int:
        """How many review discussions on the pull request are not resolved."""
        return sum(1 for t in self._threads(number) if not t.get("isResolved"))

    def thread_points(self, number: int) -> list[dict]:
        """The unresolved review discussions as points for a fix round: thread id, file, line, the first comment's
        text and its id (for a reply under it)."""
        out = []
        for t in self._threads(number):
            first = ((t.get("comments") or {}).get("nodes") or [{}])[0]
            if not t.get("isResolved") and (first.get("body") or "").strip():
                out.append({"id": t["id"], "file": first.get("path") or "", "line": first.get("line"),
                            "text": first["body"].replace(MARK, "").strip()[:2000], "comment": first.get("databaseId")})
        return out

    def resolve_thread(self, thread_id: str) -> bool:
        mutation = "mutation($id:ID!){resolveReviewThread(input:{threadId:$id}){thread{isResolved}}}"
        return bool(self._gh("api", "graphql", "-f", f"query={mutation}", "-f", f"id={thread_id}", check=False))

    def red_logs(self, sha: str, limit: int = 6000) -> dict[str, str]:
        """The end of the log of the failed steps of each workflow run that failed on this commit, by workflow name.
        A check that is not a GitHub Actions run (another CI service's status) has no log here."""
        out = self._gh("run", "list", "--repo", self.repo, "--commit", sha, "--limit", "50", "--json",
                       "databaseId,conclusion,workflowName", check=False)
        logs = {}
        for run in json.loads(out or "[]"):
            if run.get("conclusion") in ("failure", "timed_out", "startup_failure") and run.get("workflowName") not in logs:
                logs[run["workflowName"]] = self.failed_log(str(run["databaseId"]), limit=limit, wait_s=0)
            if len(logs) >= 3:
                break
        return logs

    def resolve_own_threads(self, number: int) -> int:
        """Resolve the factory's own blocking comments once a later review approved: they are settled. Discussions
        a person started stay for that person."""
        done = 0
        for t in self._threads(number):
            first = ((t.get("comments") or {}).get("nodes") or [{}])[0].get("body") or ""
            if not t.get("isResolved") and first.startswith(BLOCKING):
                mutation = "mutation($id:ID!){resolveReviewThread(input:{threadId:$id}){thread{isResolved}}}"
                if self._gh("api", "graphql", "-f", f"query={mutation}", "-f", f"id={t['id']}", check=False):
                    done += 1
        return done

    def comment_on(self, number: int, body: str) -> None:
        self._api("POST", f"issues/{number}/comments", {"body": f"{body}\n\n{MARK}"}, check=False)

    # ---- for the maintenance stations (factory/maintenance.py, factory/security.py) ----

    def merged_pulls(self, base: str, limit: int = 100) -> list[dict]:
        """The pull requests merged into `base` most recently, newest first (GitHub sorts closed ones by update)."""
        out = self._gh("api", f"repos/{self.repo}/pulls?state=closed&base={quote(base, safe='')}&sort=updated"
                       f"&direction=desc&per_page={max(1, min(int(limit), 100))}", "--jq", ".[]", check=False)
        pulls = [json.loads(line) for line in (out or "").splitlines() if line.strip()]
        return [p for p in pulls if p.get("merged_at")]

    def private(self) -> bool:
        """Whether the repository is private. Unknown counts as public: then nothing is published that should not be."""
        return self._gh("api", f"repos/{self.repo}", "--jq", ".private", check=False) == "true"

    def create_advisory(self, summary: str, description: str, severity: str) -> str:
        """A draft security advisory: only the repository's admins and the people they add see it. GitHub's job token
        cannot write advisories; the push token can when it has the right "Repository security advisories: write"."""
        body = {"summary": summary[:1000], "description": description, "severity": severity,
                "vulnerabilities": [{"package": {"ecosystem": "other", "name": self.repo.split("/", 1)[-1]}}]}
        raw = self._api("POST", "security-advisories", body, token=os.environ.get(gitops.PUSH_TOKEN) or None)
        return raw["html_url"]


class LocalHost:
    """No ticket system: the issue is a Markdown file, comments go to the run folder."""

    remote = False
    can_merge = False
    owner = "local"
    lang = i18n.DEFAULT   # set by the run that uses the host (cli.make_ctx)

    def __init__(self, issue_file: Path, ticket: int, run_dir: Path):
        self.ticket, self.run_dir = ticket, Path(run_dir)
        text = Path(issue_file).read_text()
        first, _, rest = text.partition("\n")
        self._issue = {"number": ticket, "title": first.lstrip("# ").strip(), "body": rest.strip(), "labels": []}

    def _human(self) -> Path:
        return self.run_dir / "human-comments.jsonl"

    def answer(self, body: str) -> None:
        with open(self._human(), "a") as fh:
            fh.write(json.dumps({"body": body, "created_at": events.now(), "by_owner": True}) + "\n")

    def default_branch(self) -> str:
        return "main"

    def issue(self) -> dict:
        comments = []
        if self._human().exists():
            comments = [json.loads(line) for line in self._human().read_text().splitlines() if line.strip()]
        return {**self._issue, "comments": comments}

    def comment(self, body: str) -> str:
        with open(self.run_dir / "comments.md", "a") as fh:
            fh.write(f"\n---\n{events.now()}\n\n{body}\n")
        print(f"[factory] Kommentar am Ticket:\n{body}\n", flush=True)
        return events.now()

    def labels(self, add: list[str] = (), remove: list[str] = ()) -> None:
        pass

    def labels_on(self, number: int, add: list[str] = (), remove: list[str] = ()) -> None:
        pass

    def create_issue(self, title: str, body: str, labels: list[str]) -> int:
        """A local run has no ticket system: the parts are written down, numbered after this ticket."""
        path = self.run_dir / "created-issues.jsonl"
        number = self.ticket * 100 + 1 + (len(path.read_text().splitlines()) if path.exists() else 0)
        with open(path, "a") as fh:
            fh.write(json.dumps({"number": number, "title": title, "body": body, "labels": list(labels)}) + "\n")
        return number

    def issue_info(self, number: int) -> dict:
        return {"number": number, "state": "open", "body": "", "labels": []}

    def close_issue_number(self, number: int) -> None:
        pass

    def push(self, worktree: Path, branch: str) -> None:
        pass

    def behind_base(self, url: str) -> int:
        return 0

    def reopen_issue(self) -> None:
        pass

    def open_pr(self, branch: str, base: str, title: str, body: str) -> str:
        (self.run_dir / "pr.md").write_text(f"# {title}\n\n{body}\n")
        return i18n.t(self.lang, "gh.local.pr", branch=branch, path=self.run_dir / "pr.md")

    def close_issue(self) -> None:
        pass

    def dispatch(self, issue: int | None = None, dry_run: bool = False) -> None:
        with open(self.run_dir / "dispatched.jsonl", "a") as fh:
            fh.write(json.dumps({"issue": issue or self.ticket, **({"dry_run": True} if dry_run else {})}) + "\n")

    def open_issues(self, label: str) -> list[dict]:
        return []

    def active_runs(self) -> list[dict]:
        return []

    def branch_head(self, branch: str) -> str | None:
        return None

    def pull_request(self, url: str) -> dict | None:
        return None   # a local run has a branch, not a pull request

    def review(self, url: str, review_id: int | str) -> dict | None:
        return None   # and nobody reviews it on GitHub

    def reply_review_comment(self, url: str, comment_id: int, body: str) -> None:
        with open(self.run_dir / "review-replies.jsonl", "a") as fh:
            fh.write(json.dumps({"comment": comment_id, "body": body}, ensure_ascii=False) + "\n")

    def update_branch(self, url: str, head: str) -> str | None:
        with open(self.run_dir / "updated-branches.jsonl", "a") as fh:
            fh.write(json.dumps({"pr": url, "head": head}) + "\n")
        return None

    @staticmethod
    def caller_workflow() -> str:
        return "factory.yml"

    def pr_diff(self, url: str) -> dict[str, str | None] | None:
        return None   # nothing to review on

    def post_review(self, url: str, review: dict) -> str:
        (self.run_dir / "pr-review.json").write_text(json.dumps(review, indent=2, ensure_ascii=False))
        return review["event"]

    def approve_waiting_runs(self, branch: str, sha: str, wait_s: int = 45, settle_s: int = 20) -> list[str]:
        return []

    def waiting_workflows(self, sha: str) -> list[str]:
        return []

    def failed_log(self, run_id: str, limit: int = 12000, wait_s: int = 300) -> str:
        return ""

    def run_url(self, run_id: str) -> str:
        return f"run {run_id}"

    def checks_state(self, sha: str | None) -> str:
        return "green"

    def check_states(self, sha: str | None) -> dict[str, str]:
        return {}

    def pr_ci(self, ref: str | None) -> list[str] | None:
        return None   # a local run has no pull requests

    def run_workflow(self, workflow: str, ref: str, inputs: dict | None = None) -> None:
        with open(self.run_dir / "workflows.jsonl", "a") as fh:
            fh.write(json.dumps({"workflow": workflow, "ref": ref, "inputs": inputs or {}}) + "\n")

    def merged_pulls(self, base: str, limit: int = 100) -> list[dict]:
        return []   # a local run has no pull requests

    def private(self) -> bool:
        return True   # nothing of a local run is published

    def create_advisory(self, summary: str, description: str, severity: str) -> str:
        path = self.run_dir / "advisories.jsonl"
        with open(path, "a") as fh:
            fh.write(json.dumps({"summary": summary, "description": description, "severity": severity},
                                ensure_ascii=False) + "\n")
        return f"advisory (local): {path}"
