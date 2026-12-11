"""The designer and the design check: interface tasks get a design before they are built, and the build is compared
with it afterwards (pipeline.modes.design, pipeline.modes.design_check; issues #82 and #83).

The designer is a station between the plan check and the implementation. It runs for a ticket whose plan has a task
that changes what users see: the planner marks such a task `ui: true`; a plan without the field is read by the
task's files, as the evidence step reads a diff (evidence.is_ui). It works in Pencil (pen.dev) when the runner has
it, and it may write only in the ticket's design folder of the repository (design/<ticket>/, profile design.dir):

- spec.md: screens, states, tokens and visual acceptance criteria, one section per interface task;
- a PNG per exported screen, named after the screen (the factory renames Pencil's <node>.png);
- screens.html, Pencil's HTML export of the screens, as a reference for spacing and colours;
- the .pen file (plain JSON on disk, so its diff is readable), or a change to the project's own file (design.file);
- design/DESIGN.md, when the project had no design system and the designer adapted one from the reference pack.

Everything goes onto the ticket branch with one commit, so the pull request has it. The implementer needs no
Pencil: its prompt points at spec.md and the pictures of its task. Without Pencil (a GitHub runner, an app that is
not signed in) the designer writes spec.md only; nothing here ever stops a ticket.

The design check runs after green checks, before the review, for a ticket that has a design: it compares the
pictures of the build (the evidence step's) with the design and sends blocking differences back like the review.
"""
from __future__ import annotations

import re
import shutil
import subprocess
import time
from pathlib import Path, PurePosixPath

from . import evidence, gitops, i18n, mcp
from .config import fake_agent
from .context import Ctx

ROLE = "designer"
SPEC = "spec.md"
PEN = "design.pen"
HTML = "screens.html"
OPEN_WAIT = 3.0        # seconds for the app to open a document before the run asks for it
BUILD_SOURCES = ("agent", "capture", "repo")


# ---- settings ------------------------------------------------------------------------------------------------------

def conf(ctx: Ctx) -> dict:
    return dict(ctx.profile.get("design") or {})


def mode(ctx: Ctx, station: str) -> str:
    """off unless the configuration says otherwise: a missing mode of a new station must not mean gate."""
    return str((ctx.cfg["pipeline"].get("modes") or {}).get(station) or "off")


def root(ctx: Ctx) -> str:
    return str(conf(ctx).get("dir") or "design").strip("/")


def folder(ctx: Ctx) -> str:
    """The ticket's design folder, relative to the repository."""
    return f"{root(ctx)}/{ctx.ticket}"


def is_design_path(ctx: Ctx, path: str) -> bool:
    """Whether a path belongs to the designs: the design folder, or the project's own .pen file."""
    p = str(path).strip().lstrip("./")
    own = str(conf(ctx).get("file") or "")
    return p == root(ctx) or p.startswith(root(ctx) + "/") or (bool(own) and p == own)


# ---- which tasks get a design ------------------------------------------------------------------------------------

def _looks_ui(path: str, patterns: list[str]) -> bool:
    """A file users see (evidence.is_ui), or, without the project's own patterns, a folder of the interface."""
    if evidence.is_ui(path, patterns):
        return True
    p = PurePosixPath(path.rstrip("/"))
    return not patterns and not p.suffix and bool({x.lower() for x in p.parts} & evidence.UI_FOLDERS)


def ui_tasks(ctx: Ctx, plan: dict) -> list[dict]:
    """The tasks of a plan that change the interface. The planner's `ui` decides; a plan without it, by the files."""
    tasks = plan.get("tasks") or []
    if any("ui" in t for t in tasks):
        return [t for t in tasks if t.get("ui")]
    patterns = list((ctx.profile.get("evidence") or {}).get("ui_paths") or [])
    return [t for t in tasks if any(_looks_ui(str(f), patterns) for f in t.get("files") or [])]


# ---- before the run ----------------------------------------------------------------------------------------------

def system(ctx: Ctx, wt: Path) -> dict:
    """Where the look comes from: the project's DESIGN.md, a reference the profile names, or the designer's choice."""
    own = str(conf(ctx).get("system") or "")
    for candidate in ([own] if own else ["DESIGN.md"]) + [f"{root(ctx)}/DESIGN.md"]:
        if candidate and (wt / candidate).is_file():
            return {"kind": "project", "path": candidate}
    if conf(ctx).get("reference"):
        return {"kind": "reference", "name": str(conf(ctx)["reference"])}
    return {"kind": "choose"}


def pen_file(ctx: Ctx, wt: Path) -> Path:
    """The document the designer works in: the project's own (design.file) or a new one in the ticket's folder. A file
    that does not exist yet is created empty: Pencil opens an empty file as a new document."""
    own = conf(ctx).get("file")
    path = wt / (str(own) if own else f"{folder(ctx)}/{PEN}")
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text("")
    return path


def open_in_app(ctx: Ctx, path: Path) -> str:
    """Open the document in the app of each of the designer's servers that has an `open` command. Returns why it
    could not, or "". The run goes on either way: the designer then works without the app or opens it itself."""
    if fake_agent():
        return ""
    why = []
    for name, spec in mcp.servers(ctx.cfg, ROLE).items():
        if not spec or not spec.get("open"):
            continue
        cmd = [str(c) for c in spec["open"]]
        program = mcp.resolve(cmd[0])
        if not program:
            why.append(f"{name}: {cmd[0]} fehlt auf diesem Runner")
            continue
        try:
            subprocess.run([program, *cmd[1:], str(path)], capture_output=True, timeout=60, check=True)
        except (OSError, subprocess.SubprocessError) as exc:
            why.append(f"{name}: {exc}"[:200])
            continue
        time.sleep(OPEN_WAIT)
    return "; ".join(why)


# ---- after the run -------------------------------------------------------------------------------------------------

def guard(ctx: Ctx, wt: Path) -> list[str]:
    """Undo whatever the designer changed outside the designs. Returns the paths it undid."""
    out = gitops._run(["git", "status", "--porcelain", "-uall", "-z"], wt, "status", True).stdout
    entries, undone = out.split("\0"), []
    i = 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if len(entry) < 4:
            continue
        code, path = entry[:2], entry[3:]
        paths = [path]
        if "R" in code or "C" in code:   # a rename: the next entry is where it came from
            paths.append(entries[i])
            i += 1
        for p in paths:
            if is_design_path(ctx, p) or p in undone:
                continue
            undone.append(p)
            if gitops.git_ok(wt, "cat-file", "-e", f"HEAD:{p}"):
                gitops.git(wt, "checkout", "HEAD", "--", p)
            else:
                gitops.git(wt, "rm", "-rf", "--quiet", "--cached", "--ignore-unmatch", p, check=False)
                target = wt / p
                if target.is_dir():
                    shutil.rmtree(target, ignore_errors=True)
                elif target.exists():
                    target.unlink()
    return undone


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60] or "screen"


def name_pictures(ctx: Ctx, wt: Path, screens: list[dict]) -> list[dict]:
    """Pencil exports a frame as <node>.png; give each the name of its screen. A screen without its picture drops out."""
    base, out, taken = wt / folder(ctx), [], set()
    for screen in screens:
        src = base / f"{screen['node']}.png"
        slug = _slug(screen["name"])
        while slug in taken:
            slug += "-2"
        dst = base / f"{slug}.png"
        if src.is_file():
            if src != dst:
                src.replace(dst)
        elif not dst.is_file():
            continue
        taken.add(slug)
        out.append({"name": screen["name"], "file": f"{folder(ctx)}/{dst.name}", "tasks": list(screen.get("tasks") or [])})
    return out


def publish(ctx: Ctx, wt: Path, screens: list[dict]) -> list[dict]:
    """Small copies of the pictures in the ticket's folder on the state branch, for the issue and the board."""
    c = evidence.conf(ctx.cfg)
    out = ctx.run_dir / "design"
    shutil.rmtree(out, ignore_errors=True)
    shown = []
    for screen in screens:
        src = wt / screen["file"]
        if not src.is_file():
            continue
        out.mkdir(parents=True, exist_ok=True)
        dst = evidence.shrink(src, out / PurePosixPath(screen["file"]).stem, int(c["max_px"]), int(c["max_kb"]))
        if dst is not None:
            shown.append({**screen, "shown": dst.name})
    return shown


# ---- texts -------------------------------------------------------------------------------------------------------

def _img(ctx: Ctx, name: str, title: str) -> str:
    repo = getattr(ctx.host, "repo", None)
    if not repo:
        return f"`{name}`"
    url = f"https://github.com/{repo}/blob/{ctx.cfg['storage']['branch']}/tickets/{ctx.ticket}/design/{name}?raw=true"
    return f'<img src="{url}" alt="{title}" width="420">'


def comment(ctx: Ctx, record: dict, how: str) -> str:
    """The issue comment after a design round. how: approve (waits for /approve), last (no more rounds) or go."""
    lines = [ctx.t("gh.design.title", round=record["round"]), "", record["summary"], ""]
    if record.get("screens"):
        for s in record["screens"]:
            lines += [f"*{s['name']}*", "", _img(ctx, s["shown"], s["name"]) if s.get("shown") else f"`{s['file']}`", ""]
    else:
        lines += [ctx.t("gh.design.no_pictures", why=record.get("why") or ctx.t("gh.design.no_pencil")), ""]
    lines.append(ctx.t("gh.design.files", folder=record["folder"], spec=record["spec"]))
    if record.get("reference"):
        lines.append(ctx.t("gh.design.reference", name=record["reference"]))
    lines += ["", ctx.t({"approve": "gh.design.approve", "last": "gh.design.last", "go": "gh.design.go"}[how])]
    return "\n".join(lines)


def implementer_block(ctx: Ctx, task: dict | None) -> str:
    """The implementer's part of the design: for a task the design covers, or for a rework round (task None)."""
    record = ctx.status.get("design")
    if not record or (task is not None and task.get("id") not in record.get("ui_tasks", [])):
        return ""
    section = next((t["section"] for t in record.get("tasks") or [] if task and t["id"] == task.get("id")), "")
    screens = [s for s in record.get("screens") or []
               if task is None or not s.get("tasks") or task.get("id") in s["tasks"]]
    lines = ["## Design", "",
             f"A designer made the design for this ticket before you. It lies in the repository in `{record['folder']}/`.", "",
             f"- Read `{record['spec']}`" + (f", above all the section \"{section}\" for your task" if section else "")
             + ". Its visual acceptance criteria count like the acceptance criteria of your task."]
    if screens:
        lines.append("- Open each picture with the Read tool:")
        lines += [f"  - `{s['file']}`: {s['name']}" for s in screens]
        html = f"{record['folder']}/{HTML}"
        lines.append(f"- `{html}`, if it is there, is an HTML export of the screens: take exact spacing, sizes and colours "
                     "from it, but build with the project's own components, styles and tokens; never copy its markup.")
        lines.append("- When you save screenshots of your result, name each after the design picture of the same screen "
                     f"(`after-{PurePosixPath(screens[0]['file']).stem}.png`), so the two can be compared side by side.")
    else:
        lines.append("- There are no pictures: the design is described in spec.md only.")
    lines.append(f"- Do not change anything in `{root(ctx)}/`: the design is the designer's. Where the design cannot be "
                 "built as drawn, build the closest you can and say why in your notes.")
    return "\n".join(lines) + "\n"


def reviewer_note(ctx: Ctx) -> str:
    record = ctx.status.get("design")
    if not record:
        return ""
    return (f"The folder `{record['folder']}/` holds the designer's design for this ticket (spec.md, pictures, a .pen "
            "file, an HTML export). It is no code to review: check instead that the change follows spec.md where the "
            "ticket and the plan ask for it.")


def photographer_hint(ctx: Ctx) -> str:
    record = ctx.status.get("design")
    names = [PurePosixPath(s["file"]).stem for s in (record or {}).get("screens") or []]
    if not names:
        return ""
    return ("The ticket has a design with pictures of these screens. Picture the same screens and name each picture "
            "after its design picture, so they can be compared side by side: "
            + ", ".join(f"`after-{n}.png`" for n in names) + ".")


# ---- the design check --------------------------------------------------------------------------------------------

def pictures(ctx: Ctx) -> tuple[list[dict], list[dict]]:
    """This round's evidence, split: the design's pictures and the build's (never a picture of the state before)."""
    items = evidence.manifest(ctx.run_dir).get("items") or []
    designed = [i for i in items if i.get("source") == "design"]
    built = [i for i in items if i.get("source") in BUILD_SOURCES and i.get("side") != "before"]
    return designed, built


def pairs(ctx: Ctx) -> list[tuple[str, dict, dict]]:
    """Design and build pictures of the same screen: the design check's pairs, else those with the same name."""
    designed, built = pictures(ctx)
    by_file = {i["file"]: i for i in designed + built}
    found = []
    for p in (ctx.status.get("design_check") or {}).get("pairs") or []:
        d, b = by_file.get(p.get("design")), by_file.get(p.get("build"))
        if d and b and d.get("source") == "design" and b.get("source") != "design":
            found.append((p["screen"], d, b))
    if found:
        return found
    for d in designed:
        b = next((x for x in built if x["title"].lower() == d["title"].lower()), None)
        if b:
            found.append((d["title"], d, b))
    return found


def pr_section(ctx: Ctx, img) -> list[str]:
    """The pull request's part about the design: the check's findings and the pairs side by side."""
    record = ctx.status.get("design")
    if not record:
        return []
    lines = ["", ctx.t("gh.pr.design.title", folder=record["folder"])]
    check = ctx.status.get("design_check") or {}
    if check.get("verdict") == "skipped":
        lines.append(ctx.t("gh.pr.design.skipped", why=check.get("why") or ""))
    for key, title in (("blocking", "gh.pr.design.blocking"), ("minor", "gh.pr.design.minor")):
        if check.get(key):
            lines += ["", f"**{ctx.t(title)}**", *[f"- {f['screen']}: {f['text']}" for f in check[key]]]
    for screen, d, b in pairs(ctx):
        lines += ["", ctx.t("gh.pr.design.pair", title=screen), "|---|---|", f"| {img(d)} | {img(b)} |"]
    return lines + [""]


def describe_source(lang: str) -> str:
    return i18n.t(lang, "gh.evidence.source.design")
