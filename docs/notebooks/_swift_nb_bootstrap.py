"""Environment bootstrap for Swift's Jupyter notebooks.

Makes Swift ready to use in each of the places a notebook might run: a local
Jupyter, JupyterLab or VS Code, Google Colab, and JupyterLite (Pyodide, in the
browser).  It installs what is missing, fetches any example files the notebook
needs, and says what it found.

This file is the single source of truth for that logic.  Each notebook's
bootstrap cell is a generated copy of it (``sync_bootstrap.py``), because
Colab fetches only the one ``.ipynb`` it is opened from.  It is also the
template to copy into your own notebook; see ``docs/source/notebook.rst``.
"""

import subprocess
import sys

# swift-sim 2.2.0 is the first release that can show its viewer on Colab and in
# JupyterLite.  The pin names its release candidate, 2.2.0rc1, so that pip, which
# otherwise skips pre-releases, can install that; 2.2.0 and later satisfy it too.
SWIFT = "swift-sim>=2.2.0rc1"

# Where the example files (meshes, textures) come from.
ASSETS_URL = "https://raw.githubusercontent.com/jhavl/swift/main/examples/assets/"


async def ensure_installed(
    extras: tuple[str, ...] | list[str] = (),
    assets: tuple[str, ...] | list[str] = (),
) -> str:
    """Install Swift if needed, fetch example files, and report the environment.

    :param extras: other packages the notebook needs, for example
        ``["roboticstoolbox-python"]``.  They are set per notebook in its
        metadata (``swift_bootstrap.extras``) and passed here by the generated
        cell.
    :param assets: files from Swift's ``examples/assets`` folder to download into
        ``assets/`` next to the notebook, for example ``["robot.glb"]``.  They
        are set per notebook in its metadata (``swift_bootstrap.assets``).
    :returns: ``"colab"``, ``"jupyterlite"`` or ``"local"``.
    """
    if sys.platform == "emscripten":
        where = "jupyterlite"
        # spatialmath-python's docstrings have "\m" in strings that are not raw;
        # Python complains when it compiles them the first time, which in the
        # browser is on install, and shows as a red box that looks like an error.
        import warnings

        warnings.filterwarnings("ignore", category=SyntaxWarning)
        # In JupyterLite, piplite looks in this site's own package index first,
        # so Swift is the wheel that was built with the site.  micropip alone
        # cannot see that index and would install the last release from PyPI.
        # Outside JupyterLite (for example a test under Node) there is no piplite.
        try:
            import piplite

            install = piplite.install
        except ImportError:
            import micropip

            install = micropip.install

        # spatialmath-python <= 1.1.18, which Swift needs through
        # spatialgeometry, lists pre-commit (a dev tool) as a runtime
        # dependency.  Its virtualenv requires packaging>=26.3, which conflicts
        # with the packaging 24.2 built into older Pyodide (JupyterLite kernel
        # 0.6), so a normal resolve fails.  Install it without dependencies, and
        # then the ones it really needs, so that it is already satisfied when
        # Swift is resolved below.  Remove this once a spatialmath release
        # without that dependency is out (rai-opensource/spatialmath-python#250).
        await install("spatialmath-python", deps=False)
        await install(
            ["numpy", "scipy", "matplotlib", "ansitable", "typing_extensions"]
        )
        # The widget that shows the viewer in the page; Swift needs it here
        # because a browser kernel cannot run a web server.
        await install("anywidget")
        await install(SWIFT)
        for package in extras:
            await install(package)
    else:
        try:
            from google.colab import output  # noqa: F401

            where = "colab"
        except ImportError:
            where = "local"

        if where == "colab":
            # Colab shows the viewer with the anywidget package, and has no
            # web server to reach, so Swift needs it there.  Locally Swift
            # serves the viewer itself and the widget is not needed.
            requirements = [SWIFT, "anywidget", *extras]
        else:
            requirements = [SWIFT, *extras]
        print("Installing", ", ".join(requirements), "...")
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "-q", *requirements],
            check=True,
        )

    if assets:
        await _fetch_assets(assets, where)

    import swift

    print(f"Running {where} using Swift v{swift.__version__}")
    return where


async def _fetch_assets(names: tuple[str, ...] | list[str], where: str) -> None:
    """Download example files into ``assets/``, skipping those already there."""
    from pathlib import Path

    folder = Path("assets")
    folder.mkdir(exist_ok=True)
    for name in names:
        target = folder / name
        if target.exists():
            continue
        url = ASSETS_URL + name
        if where == "jupyterlite":
            from pyodide.http import pyfetch

            response = await pyfetch(url)
            if not response.ok:
                raise RuntimeError(f"Could not download {url}: {response.status}")
            target.write_bytes(await response.bytes())
        else:
            from urllib.request import urlopen

            with urlopen(url) as response:
                target.write_bytes(response.read())
