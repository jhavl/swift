"""
Tests for the example notebooks' machinery: the bootstrap cell generator and the
output-clearing script (docs/notebooks), the bootstrap itself in each environment it
runs in, and the JupyterLite site builder (docs/lite).

Environments are faked (no real pip, piplite or network), so these check what the
bootstrap asks for and in what order, not that an install really works in Colab or
in the browser.  That is what docs/lite/browser_check/ (JupyterLite, run by the Docs
workflow) and a run in Colab are for.
"""

import ast
import asyncio
import importlib.util
import json
import re
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
NOTEBOOKS_DIR = ROOT / "docs" / "notebooks"
LITE_DIR = ROOT / "docs" / "lite"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


sync_bootstrap = _load_module("_sync_bootstrap", NOTEBOOKS_DIR / "sync_bootstrap.py")
clear_outputs = _load_module("_clear_outputs", NOTEBOOKS_DIR / "clear_outputs.py")
pre_commit = _load_module("_pre_commit", NOTEBOOKS_DIR / "pre_commit.py")
build_site = _load_module("_build_site", LITE_DIR / "build_site.py")

TEMPLATE = (NOTEBOOKS_DIR / "_swift_nb_bootstrap.py").read_text(encoding="utf-8")


def notebook(cells: list[dict], metadata: dict | None = None) -> dict:
    return {
        "cells": cells,
        "metadata": metadata or {},
        "nbformat": 4,
        "nbformat_minor": 5,
    }


def code(source: str, **extra) -> dict:
    cell = {
        "cell_type": "code",
        "metadata": {},
        "execution_count": None,
        "outputs": [],
        "source": source,
    }
    cell.update(extra)
    return cell


def bootstrap_cell() -> dict:
    return code(sync_bootstrap.MARKER)


# --- the generated cell ---------------------------------------------------------------


def test_the_generated_cell_calls_the_bootstrap_with_what_the_notebook_asks_for():
    source = "".join(
        sync_bootstrap.generated_source(
            TEMPLATE, ["roboticstoolbox-python"], ["robot.glb"]
        )
    )

    assert source.startswith(sync_bootstrap.MARKER)
    assert (
        "ENV = await ensure_installed(extras=['roboticstoolbox-python'], "
        "assets=['robot.glb'])" in source
    )


def test_the_generated_cell_without_settings_has_a_plain_call():
    source = "".join(sync_bootstrap.generated_source(TEMPLATE))

    assert "ENV = await ensure_installed()" in source


def test_the_generated_cell_is_code_that_parses():
    compile(
        "".join(sync_bootstrap.generated_source(TEMPLATE, ["x"], ["y"])),
        "<cell>",
        "exec",
        flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT,
    )


def test_the_settings_come_from_the_notebook_metadata():
    nb = notebook([], {"swift_bootstrap": {"extras": ["a"], "assets": ["b.glb"]}})

    assert sync_bootstrap.notebook_setting(nb, "extras") == ["a"]
    assert sync_bootstrap.notebook_setting(nb, "assets") == ["b.glb"]
    assert sync_bootstrap.notebook_setting(notebook([]), "assets") == []


def test_sync_regenerates_an_out_of_date_cell_and_check_does_not_write(tmp_path):
    path = tmp_path / "nb.ipynb"
    nb = notebook([bootstrap_cell()], {"swift_bootstrap": {"assets": ["robot.glb"]}})
    path.write_text(json.dumps(nb), encoding="utf-8")
    before = path.read_text(encoding="utf-8")

    assert sync_bootstrap.process_notebook(path, TEMPLATE, fix=False) is True
    assert path.read_text(encoding="utf-8") == before

    assert sync_bootstrap.process_notebook(path, TEMPLATE, fix=True) is True
    assert sync_bootstrap.process_notebook(path, TEMPLATE, fix=False) is False
    cell = json.loads(path.read_text(encoding="utf-8"))["cells"][0]
    assert "assets=['robot.glb']" in "".join(cell["source"])
    assert cell["metadata"]["jupyter"] == {"source_hidden": True}


def test_every_cell_gets_an_id(tmp_path):
    path = tmp_path / "nb.ipynb"
    path.write_text(json.dumps(notebook([code("1"), code("2")])), encoding="utf-8")

    sync_bootstrap.process_notebook(path, TEMPLATE, fix=True)

    ids = [c["id"] for c in json.loads(path.read_text(encoding="utf-8"))["cells"]]
    assert len(set(ids)) == 2


# --- clearing outputs -----------------------------------------------------------------


def test_clearing_removes_outputs_counts_and_editor_metadata():
    nb = notebook(
        [code("1", outputs=[{"output_type": "stream"}], execution_count=3)],
        {
            "kernelspec": {"name": "mine"},
            "widgets": {"x": 1},
            "swift_bootstrap": {"assets": ["a"]},
        },
    )

    assert clear_outputs.clear_cell(nb["cells"][0]) is True
    assert clear_outputs.normalize_metadata(nb) is True

    assert nb["cells"][0]["outputs"] == [] and nb["cells"][0]["execution_count"] is None
    assert nb["metadata"]["kernelspec"]["name"] == "python3"
    assert "widgets" not in nb["metadata"]
    assert nb["metadata"]["swift_bootstrap"] == {"assets": ["a"]}  # ours, kept


# --- the committed notebooks ----------------------------------------------------------

NOTEBOOKS = sorted(NOTEBOOKS_DIR.glob("*.ipynb"))


@pytest.mark.parametrize("path", NOTEBOOKS, ids=lambda p: p.name)
def test_a_committed_notebook_is_tidy_and_its_bootstrap_is_current(path):
    # what the Docs workflow checks with --check; the pre-commit hook fixes it
    assert not sync_bootstrap.process_notebook(
        path, TEMPLATE, fix=False
    ), "run sync_bootstrap.py"
    assert not clear_outputs.process_notebook(path, fix=False), "run clear_outputs.py"


@pytest.mark.parametrize("path", NOTEBOOKS, ids=lambda p: p.name)
def test_a_notebooks_assets_exist_in_the_examples(path):
    settings = json.loads(path.read_text(encoding="utf-8"))["metadata"].get(
        "swift_bootstrap", {}
    )

    for name in settings.get("assets", []):
        assert (
            ROOT / "examples" / "assets" / name
        ).is_file(), f"{name} is not in examples/assets"


def test_every_example_notebook_has_a_bootstrap_cell():
    for path in NOTEBOOKS:
        if path.name == "index.ipynb":
            continue  # a page of links, with no code
        cells = json.loads(path.read_text(encoding="utf-8"))["cells"]
        assert any(sync_bootstrap.is_bootstrap_cell(c) for c in cells), path.name


@pytest.mark.parametrize("path", NOTEBOOKS, ids=lambda p: p.name)
def test_a_notebooks_badges_open_that_notebook(path):
    if path.name == "index.ipynb":
        return  # the index has no badges
    nb = json.loads(path.read_text(encoding="utf-8"))
    # the text above the first code cell: the title table, then the badges
    header = ""
    for cell in nb["cells"]:
        if cell["cell_type"] == "code":
            break
        header += "".join(cell["source"])

    # the Colab and JupyterLite buttons, which take the file name, are easy to
    # leave pointing at the notebook this one was copied from or renamed from
    names = re.findall(r"(?:notebooks/|path=)([A-Za-z0-9_]+)\.ipynb", header)
    assert names, "no Colab or JupyterLite badge above the first code cell"
    assert set(names) == {path.stem}, f"badges name {sorted(set(names))}"


def test_the_index_links_to_notebooks_that_exist():
    nb = json.loads((NOTEBOOKS_DIR / "index.ipynb").read_text(encoding="utf-8"))
    text = "".join("".join(c["source"]) for c in nb["cells"])

    links = re.findall(r"\]\(([A-Za-z0-9_]+)\.ipynb\)", text)
    assert links
    for name in links:
        assert (NOTEBOOKS_DIR / f"{name}.ipynb").is_file(), f"index links to {name}"


# --- the bootstrap in each environment ------------------------------------------------


@pytest.fixture
def bootstrap():
    return _load_module("_swift_nb_bootstrap", NOTEBOOKS_DIR / "_swift_nb_bootstrap.py")


def fake_pip(monkeypatch, bootstrap):
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        return types.SimpleNamespace(returncode=0)

    monkeypatch.setattr(bootstrap.subprocess, "run", run)
    return calls


def fake_colab(monkeypatch):
    colab = types.ModuleType("google.colab")
    colab.output = types.SimpleNamespace()
    google = types.ModuleType("google")
    google.colab = colab
    monkeypatch.setitem(sys.modules, "google", google)
    monkeypatch.setitem(sys.modules, "google.colab", colab)


def test_locally_only_swift_and_the_extras_are_installed(monkeypatch, bootstrap):
    calls = fake_pip(monkeypatch, bootstrap)
    monkeypatch.setitem(sys.modules, "google", None)  # an import of google.colab fails

    where = asyncio.run(bootstrap.ensure_installed(["roboticstoolbox-python"]))

    assert where == "local"
    (command,) = calls
    assert bootstrap.SWIFT in command and "roboticstoolbox-python" in command
    assert "anywidget" not in command  # Swift serves the viewer itself


def test_on_colab_anywidget_is_installed_too(monkeypatch, bootstrap):
    calls = fake_pip(monkeypatch, bootstrap)
    fake_colab(monkeypatch)

    where = asyncio.run(bootstrap.ensure_installed(["spatialgeometry[collision]"]))

    assert where == "colab"
    (command,) = calls
    assert "anywidget" in command and bootstrap.SWIFT in command
    assert "spatialgeometry[collision]" in command


def fake_browser(monkeypatch, bootstrap, files):
    """piplite and pyodide's fetch, recording installs and serving ``files``."""
    installs = []

    async def install(requirements, **kwargs):
        installs.append((requirements, kwargs))

    async def pyfetch(url):
        name = url.rsplit("/", 1)[-1]

        async def data():
            return files[name]

        return types.SimpleNamespace(
            ok=name in files, status=200 if name in files else 404, bytes=data
        )

    piplite = types.ModuleType("piplite")
    piplite.install = install
    pyodide = types.ModuleType("pyodide")
    http = types.ModuleType("pyodide.http")
    http.pyfetch = pyfetch
    pyodide.http = http
    for name, module in (
        ("piplite", piplite),
        ("pyodide", pyodide),
        ("pyodide.http", http),
    ):
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(bootstrap.sys, "platform", "emscripten")
    return installs


def test_in_the_browser_spatialmath_needs_a_release_without_pre_commit(
    monkeypatch, bootstrap
):
    # spatialmath-python before 1.1.19 lists pre-commit, which conflicts with the
    # packaging in Pyodide; it is named first, with its floor, and installed with
    # its dependencies like everything else
    installs = fake_browser(monkeypatch, bootstrap, {})

    where = asyncio.run(bootstrap.ensure_installed(["roboticstoolbox-python"]))

    assert where == "jupyterlite"
    order = [requirements for requirements, _ in installs]
    assert order[0] == "spatialmath-python>=1.1.19" and installs[0][1] == {}
    assert all(options == {} for _, options in installs)  # no deps=False any more
    assert (
        order.index("anywidget")
        < order.index(bootstrap.SWIFT)
        < order.index("roboticstoolbox-python")
    )


def test_assets_are_downloaded_into_a_folder_and_not_fetched_twice(
    monkeypatch, tmp_path, bootstrap
):
    fake_browser(monkeypatch, bootstrap, {"robot.glb": b"glTF"})
    monkeypatch.chdir(tmp_path)

    asyncio.run(bootstrap.ensure_installed(assets=["robot.glb"]))

    assert (tmp_path / "assets" / "robot.glb").read_bytes() == b"glTF"

    (tmp_path / "assets" / "robot.glb").write_bytes(b"edited")
    asyncio.run(bootstrap.ensure_installed(assets=["robot.glb"]))
    assert (tmp_path / "assets" / "robot.glb").read_bytes() == b"edited"


def test_a_missing_asset_says_which(monkeypatch, tmp_path, bootstrap):
    fake_browser(monkeypatch, bootstrap, {})
    monkeypatch.chdir(tmp_path)

    with pytest.raises(RuntimeError, match="nothing.glb"):
        asyncio.run(bootstrap.ensure_installed(assets=["nothing.glb"]))


def test_the_pin_is_met_by_the_release_candidate_and_the_release(bootstrap):
    from packaging.requirements import Requirement

    pin = Requirement(bootstrap.SWIFT)

    # a pre-release satisfies it only because the specifier names one
    assert pin.specifier.contains("2.2.0rc1", prereleases=True)
    assert pin.specifier.contains("2.2.0") and pin.specifier.contains("2.3.1")
    assert not pin.specifier.contains("2.1.0")


# --- the hook -------------------------------------------------------------------------


def test_the_hook_is_installed_once_and_never_over_someone_elses(tmp_path):
    hooks = tmp_path / "hooks"

    assert "installed" in pre_commit.install(hooks)
    assert (hooks / "pre-commit").read_text(encoding="utf-8") == pre_commit.STUB
    assert "installed" in pre_commit.install(hooks)  # again is fine

    (hooks / "pre-commit").write_text("#!/bin/sh\necho mine\n", encoding="utf-8")
    assert "left alone" in pre_commit.install(hooks)
    assert "mine" in (hooks / "pre-commit").read_text(encoding="utf-8")


# --- the site -------------------------------------------------------------------------


def test_notebooks_that_cannot_run_in_a_browser_are_left_out_of_the_site(
    monkeypatch, tmp_path
):
    source, files = tmp_path / "notebooks", tmp_path / "lite"
    source.mkdir()
    files.mkdir()
    for name, settings in (
        ("runs", {}),
        ("needs_coal", {"swift_bootstrap": {"jupyterlite": False}}),
    ):
        (source / f"{name}.ipynb").write_text(
            json.dumps(notebook([], settings)), encoding="utf-8"
        )
    monkeypatch.setattr(build_site, "NOTEBOOKS", source)
    monkeypatch.setattr(build_site, "LITE", files)

    staged = build_site.stage_notebooks()

    assert [p.name for p in staged] == ["runs.ipynb"]
    meta = json.loads(staged[0].read_text(encoding="utf-8"))["metadata"]
    assert (
        meta["kernelspec"]["name"] == "python"
        and "Pyodide" in meta["kernelspec"]["display_name"]
    )
