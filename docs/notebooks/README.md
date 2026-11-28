# Notebooks

These notebooks run locally (Jupyter, JupyterLab, VS Code), on Google Colab, and in the
browser with JupyterLite, which is the "Try it now" site.  Locally, install Swift first
with `pip install swift-sim`, and Jupyter or the VS Code Jupyter extension.  What works in
each, and why, is in the documentation: *Swift in notebooks*.

## How the environment is set up

Google Colab fetches only the single `.ipynb` it is opened from, so each notebook
carries its own copy of the code that installs Swift.  That copy is the cell whose
first line starts with `# SWIFT_BOOTSTRAP_CELL`.  It can be anywhere in a notebook (it is
found by that line, not by its position) and is folded by default.

* `_swift_nb_bootstrap.py` is the single source of truth for that cell, and is also the
  template to copy into a notebook of your own.
* `python sync_bootstrap.py` regenerates the cell in every notebook; with `--check` it
  only reports and exits 1 if any notebook is out of date.  **Never edit the cell in a
  notebook**, edit `_swift_nb_bootstrap.py` and run the script.
* What a notebook needs is in its metadata, under `swift_bootstrap`: `extras` (other
  packages, for example `roboticstoolbox-python`), `assets` (files from
  `examples/assets` to download) and `jupyterlite: false` (it cannot run in the browser, so
  it is left out of the JupyterLite site; `collision` needs `coal`).
* In the browser the cell installs `spatialmath-python` without its dependencies first,
  because release 1.1.18 lists `pre-commit` as a runtime dependency, which conflicts with
  the `packaging` built into Pyodide (rai-opensource/spatialmath-python#250).  In
  JupyterLite it installs through `piplite`, which looks in the site's own package index
  first, so Swift is the wheel built with the site and not the last release from PyPI.

## The first cell

The first cell of a notebook is ordinary markdown, written by hand: the title, a
description, and the *Open in Colab* and *Open in JupyterLite* badges.  The second cell is
the generated bootstrap cell.  Mesh and image files come from `examples/assets` on GitHub, by
the bootstrap, so a notebook needs no files next to it.

## Editing a notebook

Edit it as you like, in VS Code or anywhere, and commit it.  That is all.

Install the commit hook once, in any clone or worktree:

    python docs/notebooks/pre_commit.py --install

and every commit that includes a notebook first tidies it: no outputs or execution
counts, a cell id on every cell, the same kernel and language in the metadata (an editor
writes the name and version of your Python environment, which is noise in every diff),
and the file written as Jupyter writes it, so that opening and saving a notebook never
shows up as a change.  It refuses the commit, with a message, if a notebook still has
merge conflict markers.

Without the hook, run `python docs/notebooks/clear_outputs.py` before committing, and
`python docs/notebooks/sync_bootstrap.py` after changing `_swift_nb_bootstrap.py` or a
notebook's `swift_bootstrap` metadata.  The Docs workflow runs both with `--check`, so CI tells you
if you forgot, and `tests/test_notebook_bootstrap.py` tests the scripts.

## The JupyterLite site

`python docs/lite/build_site.py` builds it (the Docs workflow does the same): a pure-Python wheel
of this checkout, the notebooks staged for the Pyodide kernel, and `jupyter lite build`.  It needs
`jupyterlite-core`, `jupyterlite-pyodide-kernel==0.6.1`, `jupyter-server` and `anywidget` (see the
script, and *Swift in notebooks* for why each).  `python docs/lite/browser_check/check_lite_in_browser.py
docs/build/html/lite` then runs every notebook of the site in a headless browser.
