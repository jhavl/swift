#!/usr/bin/env python
"""Run the example notebooks of a built JupyterLite site in a real browser.

For each notebook it runs every cell, as a visitor to the site would, and checks that
none raised an error and that the viewer started: Pyodide installed Swift from the
site's own wheel, the viewer page was built in the output frame, and the first
messages reached it.  Exits with 1 if any notebook fails.

Needs ``playwright`` and its Chromium (``playwright install chromium``).  The site is
copied first, with the one setting that lets this script drive it
(``exposeAppInBrowser``) added to the copy only.

Usage:
    python docs/lite/browser_check/check_lite_in_browser.py SITE_DIR [NOTEBOOK ...]

The notebooks default to all those in the site except ``index``, which has no code.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from playwright.sync_api import Page, sync_playwright

# software rendering, so that WebGL works without a GPU
CHROMIUM_ARGS = [
    "--use-angle=swiftshader",
    "--enable-unsafe-swiftshader",
    "--ignore-gpu-blocklist",
]
PORT = 8765
TIMEOUT = (
    900  # seconds for a notebook to finish: the first one installs Pyodide packages
)


def run_notebook(page: Page, name: str) -> list[str]:
    """Run all cells of one notebook; return what is wrong with it, if anything."""
    page.goto(f"http://localhost:{PORT}/lab/index.html?path={name}.ipynb")
    page.wait_for_function(
        "window.jupyterapp && document.querySelector('.jp-Notebook')", timeout=90_000
    )
    time.sleep(4)  # the kernel starts when the page is idle
    page.evaluate("window.jupyterapp.commands.execute('notebook:run-all-cells')")

    prompts = (
        "[...document.querySelectorAll('.jp-CodeCell .jp-InputPrompt')]"
        ".map(e => e.innerText)"
    )
    deadline = time.time() + TIMEOUT
    idle = 0
    while time.time() < deadline and idle < 3:
        time.sleep(2)
        state = page.evaluate(prompts)
        # a finished cell shows [n]; a running one [*]; one waiting its turn [ ]
        done = state and all(
            p.strip() not in ("[*]:", "[ ]:", "[*]", "[ ]") for p in state
        )
        idle = idle + 1 if done else 0
    if idle < 3:
        return [f"did not finish in {TIMEOUT} s"]

    problems = []
    outputs = page.evaluate(
        "[...document.querySelectorAll('.jp-OutputArea-output')].map(e => e.innerText)"
    )
    for text in outputs:
        if "Traceback" in text:
            problems.append("error: " + text.strip().splitlines()[-1])

    # the viewer is a page inside an iframe in the output
    canvas = [
        f
        for f in page.frames
        if f != page.main_frame
        and f.evaluate("() => !!document.querySelector('#canvas canvas')")
    ]
    if not canvas:
        problems.append("no viewer canvas in any output frame")
    ready = page.evaluate(
        "Object.values(window.__swiftViewers ?? {}).some(v => v.ready)"
    )
    if not ready:
        problems.append("the viewer never reported that it was ready")
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("site", type=Path)
    parser.add_argument("notebooks", nargs="*")
    parser.add_argument(
        "--screenshot-dir", type=Path, help="save a screenshot of each notebook here"
    )
    args = parser.parse_args()

    names = args.notebooks or sorted(
        p.stem for p in (args.site / "files").glob("*.ipynb") if p.stem != "index"
    )
    if not names:
        print(f"no notebooks found in {args.site}/files")
        return 1

    with tempfile.TemporaryDirectory() as tmp:
        site = Path(tmp) / "site"
        shutil.copytree(args.site, site)
        config = site / "jupyter-lite.json"
        data = json.loads(config.read_text())
        data["jupyter-config-data"]["exposeAppInBrowser"] = True
        config.write_text(json.dumps(data, indent=1))

        server = subprocess.Popen(
            [sys.executable, "-m", "http.server", str(PORT), "-d", str(site)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        time.sleep(1)
        failed = 0
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(args=CHROMIUM_ARGS)
                for name in names:
                    page = browser.new_page(viewport={"width": 1200, "height": 1000})
                    start = time.time()
                    problems = run_notebook(page, name)
                    status = "FAIL" if problems else "ok"
                    print(f"{status:4} {name} ({time.time() - start:.0f} s)")
                    for problem in problems:
                        print(f"       {problem}")
                    failed += bool(problems)
                    if args.screenshot_dir:
                        args.screenshot_dir.mkdir(parents=True, exist_ok=True)
                        page.screenshot(path=str(args.screenshot_dir / f"{name}.png"))
                    page.close()
                browser.close()
        finally:
            server.terminate()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
