#!/usr/bin/env python3
"""A screenshot of a page, for the ticket's evidence: `python3 <factory>/factory/shot.py URL OUT.png [options]`.

The implementer and the photographer start it to picture what a change looks like; the factory allows exactly this
script to them, nothing else of the factory. It runs on its own (no factory imports), with whatever the runner has:
Playwright for Python with its Chromium first (waits for the page to settle, can click before the shot), else a
Chrome or Chromium binary in headless mode (a fixed wait, no clicks). Exit 0 and one line naming the file, or exit
1 with what was missing.

  --width 1400 --height 900   the window
  --wait 1500                 milliseconds to wait after the page loaded
  --click "text=Open"         Playwright only: click these first (selector, repeatable), e.g. to open a panel
  --fill "#search" "LDO"      Playwright only: type text into a field (repeatable)
  --press Enter               Playwright only: press a key (repeatable); clicks, fills and keys run in the order given
  --selector "#chat"          Playwright only: picture only this element
  --full                      the whole page, not only the window
  --dark                      prefers-color-scheme: dark
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

CHROMES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
)
NAMES = ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable", "microsoft-edge")


class Step(argparse.Action):
    """--click, --fill and --press go into one list, in the order given: open a panel, type a search, press Enter."""

    def __call__(self, parser, namespace, values, option_string=None):
        steps = list(getattr(namespace, "steps", None) or [])
        steps.append((self.const, *(values if isinstance(values, list) else [values])))
        namespace.steps = steps
        if self.const == "click":
            namespace.click = [*(getattr(namespace, "click", None) or []), values]


def parse(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="shot.py", description="Screenshot a page for the ticket's evidence.")
    p.add_argument("url")
    p.add_argument("out")
    p.add_argument("--width", type=int, default=1400)
    p.add_argument("--height", type=int, default=900)
    p.add_argument("--wait", type=int, default=1500, help="milliseconds after load")
    p.add_argument("--click", action=Step, const="click", default=[], help="Playwright selector to click first (repeatable)")
    p.add_argument("--fill", action=Step, const="fill", nargs=2, metavar=("SELECTOR", "TEXT"),
                   help="Playwright: type TEXT into the field SELECTOR (repeatable)")
    p.add_argument("--press", action=Step, const="press", metavar="KEY", help="Playwright: press KEY, e.g. Enter (repeatable)")
    p.add_argument("--selector", default="", help="Playwright selector of the element to picture")
    p.add_argument("--full", action="store_true", help="the whole page")
    p.add_argument("--dark", action="store_true", help="prefers-color-scheme: dark")
    p.add_argument("--engine", choices=("auto", "playwright", "chrome"), default="auto")
    a = p.parse_args(argv)
    a.steps = list(getattr(a, "steps", None) or [])
    return a


def launch(pw):
    """Playwright's own Chromium, else an installed Chrome: the Python package and the browsers it downloaded are
    often of different versions on a runner (Node's Playwright fetched newer ones)."""
    try:
        return pw.chromium.launch()
    except Exception as first:
        exe = chrome_binary()
        if not exe:
            raise first
        return pw.chromium.launch(executable_path=exe)


# The factory installs its Chromium into a folder of its own (factory/tools.py BROWSERS), apart from the browsers of a
# project's own Playwright.
FACTORY_BROWSERS = Path(os.environ.get("FACTORY_PLAYWRIGHT_BROWSERS")
                        or Path.home() / ".cache" / "software-factory" / "playwright")


def with_playwright(a: argparse.Namespace, out: Path) -> str | None:
    """None when it worked, else why not."""
    if not os.environ.get("PLAYWRIGHT_BROWSERS_PATH") and FACTORY_BROWSERS.is_dir():
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(FACTORY_BROWSERS)
    try:
        from playwright.sync_api import sync_playwright   # noqa: PLC0415 - optional
    except ImportError:
        return "Playwright for Python is not installed"
    try:
        with sync_playwright() as pw:
            browser = launch(pw)
            page = browser.new_page(viewport={"width": a.width, "height": a.height},
                                    color_scheme="dark" if a.dark else "light")
            page.goto(a.url, wait_until="load", timeout=60_000)
            try:
                page.wait_for_load_state("networkidle", timeout=10_000)
            except Exception:   # a page that keeps a socket open never goes idle; the fixed wait covers it
                pass
            for kind, *args in a.steps:
                if kind == "click":
                    page.click(args[0], timeout=15_000)
                elif kind == "fill":
                    page.fill(args[0], args[1], timeout=15_000)
                else:
                    page.keyboard.press(args[0])
                page.wait_for_timeout(300)
            page.wait_for_timeout(a.wait)
            if a.selector:
                page.locator(a.selector).first.screenshot(path=str(out), timeout=15_000)
            else:
                page.screenshot(path=str(out), full_page=a.full)
            browser.close()
        return None
    except Exception as exc:   # no browser downloaded, page not reachable, selector not found
        return f"Playwright: {str(exc).splitlines()[0][:300]}"


def chrome_binary() -> str:
    for c in CHROMES:
        if Path(c).exists():
            return c
    for n in NAMES:
        found = shutil.which(n)
        if found:
            return found
    return ""


def with_chrome(a: argparse.Namespace, out: Path) -> str | None:
    if a.steps or a.selector:
        return "clicks and element shots need Playwright for Python"
    exe = chrome_binary()
    if not exe:
        return "no Chrome or Chromium found"
    with tempfile.TemporaryDirectory() as profile:
        args = [exe, "--headless=new", "--disable-gpu", "--hide-scrollbars", "--no-first-run",
                f"--user-data-dir={profile}", f"--window-size={a.width},{a.height}",
                f"--virtual-time-budget={max(a.wait, 500)}", f"--screenshot={out}", a.url]
        if a.dark:
            args.insert(1, "--force-dark-mode")
        try:
            proc = subprocess.run(args, capture_output=True, text=True, timeout=120)
        except subprocess.TimeoutExpired:
            return "Chrome took longer than 2 minutes"
    if not out.exists():
        return f"Chrome wrote no picture: {(proc.stderr or proc.stdout).strip()[-300:]}"
    return None


def main(argv: list[str] | None = None) -> int:
    a = parse(sys.argv[1:] if argv is None else argv)
    out = Path(a.out).expanduser()
    if out.suffix.lower() not in (".png", ".jpg", ".jpeg"):
        out = out.with_suffix(".png")
    if not out.is_absolute():
        out = Path(os.getcwd()) / out
    out.parent.mkdir(parents=True, exist_ok=True)
    errors = []
    for engine, fn in (("playwright", with_playwright), ("chrome", with_chrome)):
        if a.engine not in ("auto", engine):
            continue
        why = fn(a, out)
        if why is None:
            print(f"saved {out}")
            return 0
        errors.append(why)
    print("no screenshot: " + "; ".join(errors), file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
