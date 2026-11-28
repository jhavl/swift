#!/usr/bin/env python
"""Build the JupyterLite site that runs Swift's example notebooks in the browser.

Used by the Docs workflow and by hand, so that both do the same thing:

1. build a pure-Python wheel of this checkout (no ``swift.phys`` extension, which a
   browser cannot load); the site installs Swift from it, not from PyPI
2. stage the notebooks in ``docs/lite/files`` and point them at the Pyodide kernel
3. run ``jupyter lite build``
4. add a banner for browsers without WebAssembly JSPI (``inject_jspi_check.py``)

The build environment needs ``jupyterlite-core``, ``jupyterlite-pyodide-kernel``,
``jupyter-server`` and ``anywidget``: the last so that the widget extension that
shows the viewer is bundled into the site (see ``docs/source/notebook.rst``).

Usage:
    python docs/lite/build_site.py [--output DIR] [--no-isolation]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

LITE = Path(__file__).resolve().parent
sys.path.insert(0, str(LITE))
import inject_jspi_check  # noqa: E402

ROOT = LITE.parent.parent
NOTEBOOKS = ROOT / "docs" / "notebooks"

KERNELSPEC = {
    "name": "python",
    "display_name": "Python (Pyodide)",
    "language": "python",
}


def build_wheel(isolated: bool) -> Path:
    """Build the pure-Python wheel into ``docs/lite/pypi``, for the site to install."""
    pypi = LITE / "pypi"
    shutil.rmtree(pypi, ignore_errors=True)
    command = [
        sys.executable,
        "-m",
        "build",
        "--wheel",
        "--outdir",
        str(pypi),
        str(ROOT),
    ]
    if not isolated:
        command.insert(-1, "--no-isolation")
    subprocess.run(command, check=True, env={**os.environ, "SWIFT_PURE_WHEEL": "1"})
    (wheel,) = pypi.glob("*-py3-none-any.whl")  # a platform wheel here would be a bug
    return wheel


def stage_notebooks() -> list[Path]:
    """Copy the notebooks to ``docs/lite/files``, set for the Pyodide kernel."""
    files = LITE / "files"
    shutil.rmtree(files, ignore_errors=True)
    files.mkdir()
    staged = []
    for source in sorted(NOTEBOOKS.glob("*.ipynb")):
        nb = json.loads(source.read_text(encoding="utf-8"))
        meta = nb.setdefault("metadata", {})
        if meta.get("swift_bootstrap", {}).get("jupyterlite") is False:
            continue  # needs something that does not run in a browser, e.g. coal
        meta["kernelspec"] = dict(KERNELSPEC)
        meta.setdefault("language_info", {})["name"] = "python"
        target = files / source.name
        target.write_text(
            json.dumps(nb, indent=1, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        staged.append(target)
    return staged


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", type=Path, default=ROOT / "docs" / "build" / "html" / "lite"
    )
    parser.add_argument(
        "--no-isolation",
        action="store_true",
        help="build the wheel in this environment",
    )
    args = parser.parse_args()

    wheel = build_wheel(isolated=not args.no_isolation)
    print(f"built {wheel.name}")
    staged = stage_notebooks()
    print(f"staged {len(staged)} notebooks")

    shutil.rmtree(args.output, ignore_errors=True)
    subprocess.run(
        # this interpreter's jupyterlite, not whichever "jupyter lite" is first on PATH,
        # which can be another environment's and bundles that one's extensions
        [
            sys.executable,
            "-m",
            "jupyterlite_core",
            "build",
            "--contents",
            "files",
            "--output-dir",
            str(args.output.resolve()),
        ],
        check=True,
        cwd=LITE,
    )
    for page in inject_jspi_check.inject(args.output):
        print(f"added the JSPI check to {page}")
    print(f"site is in {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
