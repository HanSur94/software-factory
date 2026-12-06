"""The reviewer's verdict as a GitHub review on the pull request: blocking findings as comments on their lines.

The reviewer runs before the pull request exists (pipeline._checks_and_review). Without this its findings reached
the pull request only as text in the description, where neither the "Files changed" tab nor a person reading the
code saw them.
"""
from __future__ import annotations

import re

from . import contracts
from .context import Ctx

_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def diff_lines(patch: str | None) -> set[int]:
    """The lines of the new file a review comment can point at: the added and context lines of the patch's hunks."""
    lines, line = set(), None
    for text in (patch or "").splitlines():
        hunk = _HUNK.match(text)
        if hunk:
            line = int(hunk.group(1))
        elif line is None or text.startswith("\\"):   # before the first hunk, or "\ No newline at end of file"
            continue
        elif text.startswith("-"):
            continue
        else:
            lines.add(line)
            line += 1
    return lines


def _where(f: dict) -> str:
    if not f.get("file"):
        return ""
    return f"`{f['file']}`" + (f":{f['line']}" if f.get("line") else "") + " "


def payload(review: dict, summary: str, patches: dict[str, str | None], sha: str, round_no: int, *,
            title: str = "Review der Factory", approve: bool = False) -> dict:
    """The body of POST /pulls/{n}/reviews. A blocking finding goes on its line when that line is part of the diff;
    GitHub refuses a comment anywhere else, so the rest goes into the review's text. approve: a review without
    blocking findings is posted as an approval (the PR agent), not as a comment (the factory's own pull requests)."""
    lines = {path: diff_lines(patch) for path, patch in patches.items()}
    comments, elsewhere = [], []
    for f in review["blocking"]:
        path = (f.get("file") or "").removeprefix("./")
        if path and f.get("line") in lines.get(path, ()):
            comments.append({"path": path, "line": f["line"], "side": "RIGHT", "body": f"**Blockierend:** {f['text']}"})
        else:
            elsewhere.append(f"- {_where(f)}{f['text']}")
    changes = review["verdict"] == "changes"
    parts = [f"**{title}** (Runde {round_no}): "
             + ("Änderungen nötig." if changes else "freigegeben.")]
    if summary.strip():
        parts += ["", summary.strip()]
    if elsewhere:
        parts += ["", "**Blockierend, außerhalb des Diffs**", *elsewhere]
    if review.get("needs_human"):
        parts += ["", "**Entscheidest du**", *[f"- {_where(f)}{f['text']}" for f in review["needs_human"]]]
    if review["minor"]:
        parts += ["", "**Unkritisch**", *[f"- {_where(f)}{f['text']}" for f in review["minor"]]]
    return {"commit_id": sha, "event": "REQUEST_CHANGES" if changes else "APPROVE" if approve else "COMMENT",
            "body": "\n".join(parts), "comments": comments}


def post(ctx: Ctx, url: str) -> str:
    """Post the review of this round on the pull request at url. Once per head commit: a delivery that runs again on
    the same commit (a restart) does not post it twice. Returns what happened, for the event log."""
    st, host = ctx.status, ctx.host
    path = ctx.run_dir / "review.md"
    if not ctx.cfg["delivery"].get("review_on_pr", True) or not path.exists():
        return "off"
    patches = host.pr_diff(url)
    head = (host.pull_request(url) or {}).get("head")
    if patches is None or not head:
        return "no pull request"
    if st.get("review_posted") == head:
        return "already posted"
    review, summary = contracts.read_frontmatter(path, "review")
    body = payload(review, summary, patches, head, st.get("round", 1))
    event = host.post_review(url, body)
    st["review_posted"] = head
    ctx.emit("pipeline", "pipeline", outcome="review_posted",   # not station review: that is the reviewer's verdict
             detail=f"{len(body['comments'])} an Zeilen, {event}")
    return "posted"
