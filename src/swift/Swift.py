#!/usr/bin/env python
"""
@author Jesse Haviland
"""

import os
from typing import Any, Callable, Literal
import numpy as np
from numpy.typing import NDArray
import spatialmath as sm
from spatialmath import SE3
from spatialgeometry import Shape
from spatialgeometry.geom.Shape import ArrayLike
import time
import warnings
from queue import Queue, Empty
from threading import Event
import json
from swift import start_servers, SwiftElement, Button, Select
from swift._comm import CommBridge, in_comm_environment
from swift.Handle import AssemblyHandle
from swift.Light import Light


def _se3_to_wire(T: SE3) -> dict[str, list[float]]:
    """Matches spatialgeometry Shape.fk_dict()'s wire format: t + xyzw q."""
    return {"t": T.t.tolist(), "q": sm.base.r2q(T.R, order="xyzs").tolist()}


def _step_v_py(n: int, valid: bool, dt: float, q: NDArray, qd: NDArray, qlim: NDArray) -> None:
    q += qd * dt
    if valid:
        np.clip(q, qlim[0], qlim[1], out=q)


def _step_shape_py(dt: float, v: NDArray, base: NDArray, sT: NDArray, sq: NDArray) -> None:
    eps = 2.220446049250313e-16
    dv = v * dt
    theta = np.linalg.norm(dv[3:6])
    R = np.eye(3)
    if theta > 10 * eps:
        axis = dv[3:6] / theta
        sk = np.array(
            [
                [0, -axis[2], axis[1]],
                [axis[2], 0, -axis[0]],
                [-axis[1], axis[0], 0],
            ]
        )
        R += np.sin(theta) * sk + (1.0 - np.cos(theta)) * (sk @ sk)
    base[:3, :3] = R @ base[:3, :3]
    o = base[:3, 1].copy()
    a = base[:3, 2].copy()
    n = np.cross(o, a)
    o = np.cross(a, n)
    base[:3, 0] = n / np.linalg.norm(n)
    base[:3, 1] = o / np.linalg.norm(o)
    base[:3, 2] = a / np.linalg.norm(a)
    base[:3, 3] += dv[:3]


try:
    from swift.phys import step_v, step_shape
except ImportError:
    step_v = _step_v_py
    step_shape = _step_shape_py


# Options for the built-in realtime-speed control -- None means uncapped
# (run as fast as possible), otherwise a wall-clock-per-sim-time multiplier.
_REALTIME_SPEED_LABELS = ["Max", "1x", "0.5x", "0.25x"]
_REALTIME_SPEEDS = [None, 1.0, 0.5, 0.25]

# How long to wait for a reply to a message that expects one. The browser
# always replies synchronously -- even "shape_mounted" polls report
# load-in-progress rather than blocking on the load itself (see
# shapes.js:SwiftObject) -- so a hang past this means the tab has gone away
# (closed, crashed, or dropped into a different window/profile mid-drag,
# see bugs.md) rather than being legitimately busy.
_REPLY_TIMEOUT = 15

# How often _send_socket() re-checks for a server-detected disconnect while
# waiting for a reply -- short enough that a disconnect mid-wait (the
# common case during an active step() loop) ends the wait almost
# immediately, rather than only ever bailing out at _REPLY_TIMEOUT.
_DISCONNECT_POLL_INTERVAL = 0.05


def _display_options(browser: str | None, notebook: bool) -> tuple[str | None, bool]:
    """
    Where the Swift page is shown, as given to :meth:`Swift.launch`

    :param browser: the ``browser`` argument of ``launch``
    :param notebook: the ``notebook`` argument of ``launch``
    :returns: ``(browser, notebook)``, with the deprecated ``browser="notebook"``
        turned into ``notebook=True``
    :raises ValueError: a browser is named and ``notebook`` is true
    """
    if browser == "notebook":
        warnings.warn(
            'launch(browser="notebook") is deprecated, use launch(notebook=True)',
            FutureWarning,
            stacklevel=3,
        )
        browser, notebook = None, True
    if notebook and browser is not None:
        raise ValueError(
            f"browser={browser!r} cannot be used with notebook=True: the page is shown "
            "in the cell of the notebook, not in a browser window"
        )
    return browser, notebook


class Swift:
    """
    Graphical backend using Swift

    Swift is a web app built on three.js. It supports many 3D graphical
    primitives including meshes, boxes, ellipsoids and lines. It can render
    Collada objects in full color.

    Examples
    --------
    .. code-block:: python
        :linenos:

        import roboticstoolbox as rtb

        robot = rtb.models.DH.Panda()  # create a robot

        pyplot = rtb.backends.Swift()   # create a Swift backend
        pyplot.add(robot)              # add the robot to the backend
        robot.q = robot.qz             # set the robot configuration
        pyplot.step()                  # update the backend and graphical view

    """

    def __init__(self, _dev: bool = False) -> None:
        self.outq: Queue = Queue()
        self.inq: Queue = Queue()

        # Set by _attach_comm() in notebooks where Python cannot listen on a
        # socket (Colab, JupyterLite); see _comm.py. None means the
        # websocket/queue path above.
        self._comm: CommBridge | None = None

        self._dev = _dev

        self._init()

    def _init(self) -> None:
        """
        A private initialization method to make relaunching easy
        """

        # This is the time that has been simulated according to step(dt)
        self.sim_time = 0.0

        # This holds all simulated objects within swift (Shape instances
        # directly, assemblies/robots wrapped in an AssemblyHandle -- see
        # Handle.py). A removed slot (see remove()) becomes None rather
        # than being deleted, so every other object's index stays stable.
        self.swift_objects: list[Shape | AssemblyHandle | None] = []

        # Debug/display names, keyed by the same id as swift_objects --
        # not stored on the objects themselves (Shape isn't swift's to
        # extend). Set via the name= kwarg on any add_*() method.
        self.swift_names: dict[int, str] = {}

        # Per-step pose callbacks for plain shapes, keyed by swift_objects
        # index -- see add_shape(..., callback=...). AssemblyHandle carries
        # its own .callback directly since it's swift's own class.
        self.shape_callbacks: dict[int, Callable[[float, dict[str, object]], SE3]] = {}

        # Current value of every named UI element with a .value, kept
        # current by each element pushing into this dict on change (see
        # SwiftElement._notify_value_changed()) rather than being
        # rescanned each step -- passed to per-step callbacks as `values`.
        self.values: dict[str, object] = {}

        # Number of custom html elements added to page for id purposes
        self.elementid = 0

        # Frame skipped to keep at rate
        self._skipped = 1

        # Element dict which holds the callback functions for form updates
        self.elements: dict[str, SwiftElement] = {}

        self.headless = False
        self.rendering = True
        self._notrenderperiod = 1
        self.recording = False
        self._laststep = time.time()
        self._paused = False
        # None means uncapped (run as fast as possible); otherwise a
        # multiplier on wall-clock time per unit of simulated time -- 1.0
        # matches real time, 0.5 is half speed (slow motion), etc.
        self.realtime_speed: float | None = None
        self.axes = True
        self.ground_opacity = 1.0
        self.ground_pattern: bool | str = False
        self.ground_pattern_width = 1.0
        self.lights: list[Light] | None = None
        # How long hold() keeps waiting after the browser disconnects
        # before giving up -- see launch()'s timeout= and hold(). None
        # means wait forever (the old behaviour).
        self._hold_timeout: float | None = 1
        # How long the *browser tab* waits after losing its connection to
        # this Python process before closing itself -- see launch()'s
        # browser_timeout=. None means never auto-close. Independent of
        # _hold_timeout: this fires from the browser side, so it still
        # applies even if this process was killed outright rather than
        # exiting through hold().
        self._browser_timeout: float | None = 5
        # Set by launch(notebook=True) -- see close()'s clear_cell=.
        self._notebook_display_handle: Any = None
        # Set by SwiftSocket the instant a disconnect is detected server-
        # side -- lets _send_socket()'s wait bail out well before
        # _REPLY_TIMEOUT. Cleared again at the top of launch(), not
        # recreated -- close()/launch() (the documented reconnect path)
        # don't call _init() again, so the same Event persists and must
        # be explicitly re-armed rather than left set from a prior
        # session's disconnect.
        self._disconnected = Event()

    @property
    def rate(self) -> int:
        return self._rate

    @rate.setter
    def rate(self, new: int) -> None:
        self._rate = new
        self._period = 1 / new

    def _describe(self, i: int, obj: Shape | AssemblyHandle) -> str:
        name = self.swift_names.get(i)
        if isinstance(obj, AssemblyHandle):
            if obj.robot is not None:
                kind = f"AssemblyHandle(robot={obj.robot.name!r}, links={len(obj.robot.links)})"
            else:
                kind = "AssemblyHandle"
        else:
            kind = repr(obj)
        return f"[{i}] {kind}" + (f' "{name}"' if name else "")

    def __repr__(self) -> str:
        s = f"Swift backend, t = {self.sim_time}, scene:"

        for i, ob in enumerate(self.swift_objects):
            if ob is None:
                continue
            s += f"\n  {self._describe(i, ob)}"
            if isinstance(ob, AssemblyHandle) and ob.robot is not None:
                for link in ob.robot.links:
                    counts = []
                    if len(link.geometry):
                        counts.append(f"{len(link.geometry)} geometry")
                    if len(link.collision):
                        counts.append(f"{len(link.collision)} collision")
                    suffix = f" ({', '.join(counts)})" if counts else ""
                    s += f"\n      {link.name}{suffix}"
        return s

    def __getitem__(self, key: int | str) -> Shape | AssemblyHandle:
        """
        Retrieve a previously-added shape/robot/assembly by id or name.

        ``env[3]`` retrieves by the id returned from ``add_shape()`` etc.
        ``env["gripper"]`` retrieves by the ``name=`` given at add time --
        only objects actually given a name are reachable this way.

        :param key: the object's id, or its ``name=``
        :raises KeyError: no object exists under ``key`` (never named,
            already removed, or an out-of-range id)
        """
        if isinstance(key, str):
            for i, name in self.swift_names.items():
                if name == key and self.swift_objects[i] is not None:
                    return self.swift_objects[i]
            raise KeyError(f"no object named {key!r}")

        try:
            obj = self.swift_objects[key]
        except IndexError:
            obj = None
        if obj is None:
            raise KeyError(f"no object with id {key!r} (removed, or never existed)")
        return obj

    def show(self) -> None:
        """
        Print the current display list, for debugging.

        ``env.show()`` prints every object currently added to the scene
        (shapes, assemblies/robots, and UI elements) with its id, a
        ``repr()`` of the object itself, and its name if one was given
        via ``name=`` at add time -- an assembly/robot also lists its
        links, indented, with their geometry/collision shape counts. The
        pause/realtime-speed controls _add_controls() adds to every
        launch() aren't user-added UI, so they're excluded here too.

        Any named object, or any object by its id, can also be
        retrieved directly with ``env[name]`` / ``env[id]`` -- see
        :meth:`__getitem__`.
        """
        print(repr(self))
        for eid, el in self.elements.items():
            if el.builtin:
                continue
            name = getattr(el, "name", None)
            print(f"  UI[{eid}] {type(el).__name__}" + (f' "{name}"' if name else ""))

    #
    #  Basic methods to do with the state of the external program
    #

    def launch(
        self,
        realtime: bool | float = False,
        headless: bool | None = None,
        rate: int = 60,
        browser: str | None = None,
        notebook: bool = False,
        axes: bool = True,
        ground_opacity: float = 1.0,
        ground_pattern: bool | str = False,
        ground_pattern_width: float = 1.0,
        lights: list[Light] | None = None,
        timeout: float | None = 1,
        browser_timeout: float | None = 5,
        width: int = 600,
        height: int = 400,
        **kwargs: Any,
    ) -> None:
        """
        Launch the Swift Simulator

        ``env = launch(args)`` create a 3D scene in a running Swift instance as
        defined by args, and returns a reference to the backend.

        .. warning::

            The scene's lights are fixed in world space and never move on
            their own -- including in response to :meth:`set_camera_pose`.
            Moving the camera far enough from its default position can
            leave every camera-facing surface in shadow, since the
            default lights are positioned specifically to match that
            default camera position. Use ``lights=``/:meth:`set_lights`
            to reposition them to match, if needed.

        ``timeout`` and ``browser_timeout`` cover two independent,
        opposite-direction halves of the same disconnect -- worth
        spelling out in full, since the two are easy to mix up:

        ========================  ================================  ================================
        Parameter                 *Who* is waiting                   *For what*
        ========================  ================================  ================================
        ``timeout``                This Python process, inside        The browser tab to still be there
                                    :meth:`hold`/:meth:`run`
        ``browser_timeout``        The browser tab (JavaScript)       This Python process to still be
                                                                       alive
        ========================  ================================  ================================

        Concretely:

        * Close the **browser tab** -- ``timeout`` (default 1 second) is
          how long :meth:`hold`/:meth:`run` keep polling before giving
          up, printing ``"Swift browser tab closed."``, calling
          :meth:`close`, and returning. Actual wall-clock latency is
          ``timeout`` plus up to ~1 second of polling granularity --
          about 2 seconds with the default.
        * Kill **this Python process** (or it crashes) -- ``browser_timeout``
          (default 5 seconds) is how long the browser tab waits before
          closing itself. Python can't run any code to reconnect a dead
          process, so this side needs its own, independently-configured
          timer running entirely in the browser.

        Neither side can observe the other's half of a disconnect
        directly -- the browser can't poll a dead Python process, and a
        killed Python process can't run any code at all -- which is why
        two separate parameters exist rather than one. Either can be set
        to ``None`` for "wait forever" on that side. See
        :doc:`internals` for the full mechanism (threads, sockets,
        exactly what "the browser is gone" means internally).

        :param realtime: Force the simulator to display no faster than real
            time, note that it may still run slower due to complexity.
            ``True`` is 1x speed; a float (e.g. ``0.5``) sets a specific
            wall-clock-per-sim-time multiplier (slow motion below 1.0);
            ``False`` runs uncapped.
        :param headless: Do not launch the graphical front-end of the
            simulator. Will still simulate the robot. Runs faster due to not
            needing to display anything. ``None`` (default) falls back to
            the ``SWIFT_HEADLESS`` environment variable (headless if set to
            any non-empty value), then ``False`` if that's also unset --
            lets a test harness or CI environment force headless mode
            globally without every calling script having to pass
            ``headless=True`` itself.
        :param rate: The rate (Hz) at which the simulator will be run,
            defaults to 60Hz
        :param browser: the browser to open the page in, or ``None`` (default)
            for the system's default browser.  This is a name known to Python's
            ``webbrowser`` module, which names depend on the operating system,
            for example ``"chrome"``, ``"firefox"`` or ``"safari"`` on macOS,
            ``"google-chrome"``, ``"chromium"`` or ``"firefox"`` on Linux, and
            ``"windows-default"`` on Windows.  ``webbrowser.get(name)`` tells you
            whether a name works on your machine.  It can also be a command line
            with ``%s`` where the URL goes, for example
            ``"/path/to/brave %s"``, to use any other browser.  A name that is not
            known gives a message and the default browser.  Not for use with
            ``notebook=True``
        :param notebook: show the page in a frame of the current cell of a Jupyter
            notebook (using :class:`IPython.display.IFrame`) instead of opening a
            browser window, defaults to False.  The browser showing the notebook
            must be on the machine running the kernel, since the frame points at
            ``localhost``.  Needs IPython.  See :meth:`close` for ``clear_cell``.
            On Google Colab and in JupyterLite the page is always shown in the cell,
            by another route that needs the ``anywidget`` package, and this argument
            makes no difference; see :doc:`notebook`

            .. versionadded:: 2.1.0

            .. deprecated:: 2.1.0
                ``browser="notebook"``, use ``notebook=True``
        :param axes: Show the world-frame axes helper at the origin,
            defaults to True
        :param ground_opacity: Opacity of the ground plane, from 0
            (invisible) to 1 (opaque), defaults to 1
        :param ground_pattern: Repeating pattern on the ground plane.
            ``False`` (default) is a plain flat floor. ``True`` or
            ``"@tile"`` is a built-in checkerboard; ``"@grid"`` is a
            built-in grid. Anything else is treated as an absolute path
            to an image file to tile as a texture -- its tile height
            follows the image's own aspect ratio (never distorted); see
            ``ground_pattern_width``. Whenever a pattern is active, the
            ground plane recentres under the camera every frame (snapped
            to a whole tile, so the pattern never visibly shifts) so its
            edge is never reachable regardless of pan/zoom -- skipped
            entirely for the plain flat floor, which has no visible edge
            to begin with.
        :param ground_pattern_width: x-extent of one tile, in metres.
            Only meaningful when ``ground_pattern`` is set, defaults to 1.
        :param lights: custom scene lights, replacing Swift's default
            3-light rig entirely -- there is no way to add to the
            defaults, only replace them outright. ``None`` (default)
            keeps the default rig unchanged. See :meth:`set_lights` to
            change lights again after launch.
        :param timeout: how long :meth:`hold` keeps waiting, in seconds,
            after the browser tab disconnects before giving up and
            returning. ``None`` means wait indefinitely (the pre-2.1
            behaviour), defaults to 1
        :param browser_timeout: how long the *browser tab* waits, in
            seconds, after losing its connection to this process before
            closing itself. ``None`` means never auto-close, defaults to
            5. Independent of ``timeout`` -- this fires browser-side, so
            it still applies if this process is killed outright rather
            than exiting through :meth:`hold`. Only takes effect on a
            tab the browser considers script-opened; on a normally
            user-opened tab (the common case) ``window.close()`` is a
            silent no-op and the tab is left showing a "Disconnected"
            banner instead.
        :param width: width in pixels of the frame the page is shown in, when it
            is shown in a notebook (``notebook=True``, or in Colab and JupyterLite,
            where it always is), defaults to 600.  The frame is never wider than the
            output of the cell.  Ignored when the page is shown in a browser window
        :param height: height in pixels of the frame, as for ``width``, defaults to 400

        .. note::

            Python's ``webbrowser`` module cannot tell whether a browser is
            installed, so a browser that cannot be opened is not reported as such.
            On macOS the names ``"chrome"``, ``"firefox"`` and ``"safari"`` are always
            accepted, whether or not the app is installed.  If it is not, no window
            opens and there is no error: Swift waits about 10 seconds for the page
            to connect, then reports ``Could not connect to the Swift simulator``
            (as it also does if no browser can be started at all, for example on
            a machine with no display).  If you see that, check that the browser
            named by ``browser`` is installed, or leave it as ``None`` to use the
            system's default browser.

        """

        browser, notebook = _display_options(browser, notebook)
        self.browser = browser
        self.notebook = notebook
        self.rate = rate
        self._hold_timeout = timeout
        self._browser_timeout = browser_timeout
        if isinstance(realtime, bool):
            self.realtime_speed = 1.0 if realtime else None
        else:
            self.realtime_speed = float(realtime)
        if headless is None:
            headless = bool(os.environ.get("SWIFT_HEADLESS"))
        self.headless = headless
        self.axes = axes
        self.ground_opacity = ground_opacity
        if (
            isinstance(ground_pattern, str)
            and ground_pattern not in ("@tile", "@grid")
            and not os.path.isabs(ground_pattern)
        ):
            raise ValueError(
                f"ground_pattern={ground_pattern!r} is a relative path, but "
                "Swift serves custom textures from an absolute path on disk "
                "(via the same mechanism as Mesh filenames) -- pass an "
                "absolute path, e.g. str(Path(__file__).parent / "
                f"{ground_pattern!r})"
            )
        self.ground_pattern = ground_pattern
        self.ground_pattern_width = ground_pattern_width
        self.lights = lights
        # Anchors realtime_speed's pacing clock (see step()) -- needed in
        # headless mode too, not just for rendering.
        self.last_time = time.time()

        if not self.headless and in_comm_environment():
            # No server can be run for a browser to connect to (Colab,
            # JupyterLite), so the viewer is a widget in the cell's output
            from swift._notebook import show_viewer

            self._run_thread = True
            self._notebook_display_handle = show_viewer(self, width=width, height=height)
        elif not self.headless:
            # A flag for our threads to monitor for when to quit
            self._run_thread = True
            self._disconnected.clear()
            self.socket_thread, self.socket, self.server_thread, self.server, self._notebook_display_handle = start_servers(
                self.outq,
                self.inq,
                self._servers_running,
                self._disconnected,
                browser=browser,
                notebook=notebook,
                width=width,
                height=height,
            )

            self._setup_viewer()

    def _attach_comm(self, bridge: CommBridge) -> None:
        """
        Use the comm transport instead of starting the websocket and HTTP
        servers, for notebooks where Python cannot listen on a socket (Colab,
        JupyterLite) -- see :class:`swift._comm.CommBridge`. Called by the
        notebook layer once its viewer exists, in place of
        ``start_servers()`` inside :meth:`launch`.

        :param bridge: sends messages to the viewer and holds what it reports
        """
        self._comm = bridge
        self.headless = False
        self._setup_viewer()

    @property
    def ready(self) -> bool:
        """
        True once the viewer is running. :meth:`launch` waits for this, so it
        is always true afterwards on the desktop; in a notebook that uses the
        comm transport the viewer reports in later, between cells.
        """
        return self._comm.ready if self._comm is not None else True

    def _setup_viewer(self) -> None:
        """Send the initial settings to a viewer that has just connected."""
        # The realtime, render and pause buttons -- added after the
        # browser has connected, since sending them any earlier would
        # block waiting for a reply from a client that isn't there yet.
        self._add_controls()

        if not self.axes:
            self._send_socket("axes", False, expected=False)

        if self.ground_opacity != 1.0:
            self._send_socket("ground_opacity", self.ground_opacity, expected=False)

        if self.ground_pattern:
            if self._comm is not None and isinstance(self.ground_pattern, str):
                if self.ground_pattern not in ("@tile", "@grid"):
                    self._comm.send_files(self.ground_pattern)
            self._send_socket(
                "ground_pattern",
                {"pattern": self.ground_pattern, "width": self.ground_pattern_width},
                expected=False,
            )

        if self.lights is not None:
            self.set_lights(self.lights)

        self._send_socket("browser_timeout", self._browser_timeout, expected=False)

    def _servers_running(self) -> bool:
        return self._run_thread

    def _stop_threads(self) -> None:
        self._run_thread = False
        if self._comm is not None:
            return  # no threads were started
        if not self.headless:
            # Setting _run_thread above only ends serve()'s per-connection
            # message loop -- SwiftSocket.loop.run_forever() itself never
            # checks it and would otherwise keep the thread (and the bound
            # port) alive forever, regardless. stop() actually tells that
            # event loop to return.
            self.socket.stop()
            self.socket_thread.join(1)
        if not self._dev and not self.headless:
            # server.stop() (httpd.shutdown()) is what actually lets
            # serve_forever() return -- without it, Thread.run() never
            # reaches its own cleanup of the arguments it was started
            # with, one of which is a bound method of this Swift
            # instance. That single un-cleared reference, from a thread
            # that runs for the rest of the process's life, is what was
            # keeping every shape ever added (and this env itself) alive
            # long after close() returned -- see jhavl/swift#92.
            self.server.stop()
            self.server_thread.join(1)

    def step(self, dt: float = 0.05, render: bool = True) -> None:
        """
        Update the graphical scene

        :param dt: time step in seconds, defaults to 0.05
        :param render: render the change in Swift. If True, this updates the
            pose of the simulated robots and objects in Swift.

        ``env.step(args)`` triggers an update of the 3D scene in the Swift
        window referenced by ``env``.

        .. note::

            - Each robot in the scene is updated based on
              their control type (position, velocity, acceleration, or torque).
            - Upon acting, the other three of the four control types will be
              updated in the internal state of the robot object.
            - The control type is defined by the robot object, and not all
              robot objects support all control types.
            - Execution is blocked for the specified interval

        :seealso: :meth:`run` for repeatedly calling this in a loop with
            disconnect-awareness built in, instead of hand-writing
            ``while True: env.step(dt)``.

        """

        try:
            # Sim time is incremented first -- callbacks registered via
            # add_shape()/add_assembly()/add_robot()'s callback= see the
            # *new* t for this step, not the one before it.
            self.sim_time += dt
            t = self.sim_time
            values = self.values

            # Update local pose of objects. A registered callback(t, values)
            # -- returning an SE3 for a shape, or a q vector for an
            # assembly/robot -- takes over entirely for that object;
            # otherwise fall back to the existing velocity-integration/
            # shape.v path.
            for i, obj in enumerate(self.swift_objects):
                if isinstance(obj, Shape):
                    cb = self.shape_callbacks.get(i)
                    if cb is not None:
                        obj.T = cb(t, values)
                        self._send_shape_update_if_changed(obj)
                    else:
                        self._step_shape(obj, dt)
                elif isinstance(obj, AssemblyHandle):
                    if obj.callback is not None:
                        obj.q = np.asarray(obj.callback(t, values), dtype=float)
                    else:
                        self._step_assembly(obj, dt)

            # Update world transform of shapes (assemblies/robots render via
            # AssemblyHandle.part_poses(), a pure function of handle.q --
            # no scene-graph propagation needed, see jhavl/swift#85)
            for obj in self.swift_objects:
                if isinstance(obj, Shape):
                    obj.update()

            if self.realtime_speed:
                # Delay progress if we're running too quickly for the
                # target speed -- 0.5x should take twice as long (wall
                # clock) per dt of simulated time as 1x, 0.25x four times
                # as long, etc. Applies in headless mode too -- realtime
                # pacing and rendering are independent concerns; only the
                # rendering itself needs a live browser tab to skip. This
                # sleep is also where most of a realtime-paced script's
                # wall-clock time between step() calls actually goes --
                # which is why ^C is caught around this whole method, not
                # just here: it's overwhelmingly likely to land inside
                # this call, not a caller's own sleep (if it even has one).
                time_taken = time.time() - self.last_time
                diff = (dt * self._skipped) / self.realtime_speed - time_taken
                self._skipped = 1

                if diff > 0:
                    time.sleep(diff)

                self.last_time = time.time()

            if not self.headless:

                if render and self.rendering:

                    if not self.realtime_speed and (time.time() - self._laststep) < self._period:
                        # Only render at 60 FPS
                        self._skipped += 1
                        return

                    self._laststep = time.time()

                    self._step_elements()

                    events = self._draw_all()
                    # print(events)

                    # Process GUI events
                    self.process_events(events)

                elif not self.rendering:
                    if (time.time() - self._laststep) < self._notrenderperiod:
                        return
                    self._laststep = time.time()
                    events = json.loads(self._send_socket("shape_poses", [], True))
                    self.process_events(events)

                # print(events)
                # else:
                #     for i in range(len(self.robots)):
                #         self.robots[i]['ob'].fkine_all(self.robots[i]['ob'].q)

                self._send_socket("sim_time", self.sim_time, expected=False)
        except KeyboardInterrupt:
            # ^C is the normal, expected way to end an interactive session
            # here, not an error -- exit quietly rather than a traceback,
            # regardless of what loop construct the caller wrote (a bare
            # `while True: env.step(dt)` gets this for free, not just
            # hold()/run(), which also catch it independently for the
            # part of their own loops spent outside step()).
            print("\nInterrupted, closing.")
            self.close()
            raise SystemExit

    def reset(self) -> None:
        """
        Reset the graphical scene

        ``env.reset()`` triggers a reset of the 3D scene in the Swift window
        referenced by ``env``. It is restored to the original state defined by
        ``launch()``.

        """

        self.restart()

    def restart(self) -> None:
        """
        Restart the graphics display

        ``env.restart()`` triggers a restart of the Swift view referenced by
        ``env``. It is closed and relaunched to the original state defined by
        ``launch()``.

        """

        prior_speed = self.realtime_speed
        prior_axes = self.axes
        prior_timeout = self._hold_timeout
        prior_browser_timeout = self._browser_timeout

        self._send_socket("close", "0", False)
        self._stop_threads()
        self._init()
        self.launch(
            headless=self.headless,
            rate=self.rate,
            browser=self.browser,
            axes=prior_axes,
            timeout=prior_timeout,
            browser_timeout=prior_browser_timeout,
        )
        self.realtime_speed = prior_speed

    def close(self, clear_cell: bool = False) -> None:
        """
        Close the graphics display

        ``env.close()`` gracefully disconnectes from the Swift visualizer
        referenced by ``env``.

        :param clear_cell: if launched with ``notebook=True``, blank
            out the cell that rendered the iframe instead of leaving its
            last frame visible (the default -- matches prior behaviour).
            No effect for any other ``browser=`` mode, or if the iframe's
            cell was never displayed (e.g. still headless).
        """

        self._send_socket("close", "0", False)
        self._stop_threads()

        if clear_cell and self._notebook_display_handle is not None:
            # Lazy import -- IPython is optional, only actually needed if
            # a notebook display handle was ever created in the first
            # place (notebook=True already requires it be installed).
            from IPython.display import HTML

            self._notebook_display_handle.update(HTML(""))

    #
    #  Methods to interface with the robots created in other environemnts
    #

    def add(
        self,
        ob: object,
        robot_alpha: float = 1.0,
        collision_alpha: float = 0.0,
        readonly: bool = False,
        name: str | None = None,
    ) -> int | AssemblyHandle | SwiftElement | None:
        """
        Add an object to the graphical scene

        .. deprecated:: 2.0

            Kept for backward compatibility. Prefer the explicit
            :meth:`add_shape`, :meth:`add_ui`, :meth:`add_assembly`, or
            :meth:`add_robot` -- one entry point per kind of thing, no
            type-checking required.

        :param ob: the object to add
        :param robot_alpha: Robot visual opacity. If 0, then the geometries
            are invisible, defaults to 1.0
        :param collision_alpha: Robot collision visual opacity. If 0, then
            the geometries defaults to 0.0
        :param readonly: If true, swift will not modify any robot attributes,
            the robot is only being displayed, not simulated,
            defaults to False
        :param name: optional debug/display name, see :meth:`show`
        :return: for a ``Shape``, its object id within the visualizer; for
            a ``Robot``, an :class:`~swift.Handle.AssemblyHandle` owning
            that instance's live joint state; for a ``SwiftElement``, the
            element itself
        """

        if isinstance(ob, Shape):
            return self.add_shape(ob, name=name)
        elif isinstance(ob, SwiftElement):
            return self.add_ui(ob, name=name)
        elif hasattr(ob, "fkine_geometry"):
            # A robot, recognized by the interface add_robot() needs rather
            # than by type: swift must not import roboticstoolbox -- the
            # dependency runs one way only (RTB depends on swift).
            return self.add_robot(
                ob,
                robot_alpha=robot_alpha,
                collision_alpha=collision_alpha,
                readonly=readonly,
                name=name,
            )
        return None

    def add_shape(
        self,
        shape: Shape,
        callback: Callable[[float, dict[str, object]], SE3] | None = None,
        name: str | None = None,
    ) -> int:
        """
        Add a single shape to the graphical scene

        :param shape: the shape to add
        :param callback: optional per-step pose callback ``(t, values) ->
            SE3``, called each ``env.step()`` instead of the default
            velocity/``shape.v``-driven update -- see :meth:`step`
        :param name: optional debug/display name, see :meth:`show`
        :return: the shape's object id within the visualizer

        ``id = env.add_shape(shape)`` adds ``shape`` to the graphical
        environment and returns its id.
        """
        filename = getattr(shape, "filename", None)
        if isinstance(filename, str) and not os.path.isabs(filename):
            raise ValueError(
                f"{type(shape).__name__}(filename={filename!r}) is a "
                "relative path, but Swift serves mesh files from an "
                "absolute path on disk -- pass an absolute path, e.g. "
                f"str(Path(__file__).parent / {filename!r})"
            )
        shape.update()
        shape._added_to_swift = True
        if not self.headless:
            id = self._send_shape([shape.to_dict()])

        else:
            id = len(self.swift_objects)

        self.swift_objects.append(shape)
        if name is not None:
            self.swift_names[int(id)] = name
        if callback is not None:
            self.shape_callbacks[int(id)] = callback
        return int(id)

    def add_ui(self, element: SwiftElement, name: str | None = None) -> SwiftElement:
        """
        Add a UI element (Slider, Button, ...) to the graphical scene

        :param element: the element to add
        :param name: optional name, collected into the ``values`` dict
            per-step callbacks receive -- see :meth:`step`. Only elements
            with a ``.value`` attribute (e.g. ``Slider``, ``Select``)
            contribute a value.
        :return: the element itself

        ``env.add_ui(element)`` adds ``element`` to the sidebar.
        """
        if element._added_to_swift:
            raise ValueError("This element has already been added to Swift")

        element._added_to_swift = True
        element.name = name

        if name is not None and hasattr(element, "value"):
            element._on_change = lambda v, name=name: self.values.__setitem__(name, v)
            self.values[name] = element.value

        id = self.elementid
        self.elementid += 1
        self.elements[str(id)] = element
        element._id = id

        if not self.headless:
            self._send_socket("element", element.to_dict())
        return element

    def add_assembly(
        self,
        fk: Callable[[ArrayLike], list[SE3]],
        parts: list[Shape],
        q0: ArrayLike | None = None,
        callback: Callable[[float, dict[str, object]], ArrayLike] | None = None,
        readonly: bool = False,
        name: str | None = None,
    ) -> AssemblyHandle:
        """
        Add an assembly of parts driven by a pure forward-kinematics function

        :param fk: pure function mapping this assembly's current ``q`` to
            one world-frame :class:`~spatialmath.SE3` pose per entry in
            ``parts``, in the same order
        :param parts: the shapes making up this assembly, in the order
            ``fk`` returns poses for
        :param q0: initial configuration, defaults to an empty array (set
            ``handle.q`` before the first :meth:`step` if ``fk`` needs
            one)
        :param callback: optional per-step callback ``(t, values) -> q``,
            called each ``env.step()`` to compute the new ``q`` directly
            -- see :meth:`step`
        :param readonly: if True, swift will not advance this assembly's
            ``q`` itself, defaults to False
        :param name: optional debug/display name, see :meth:`show`
        :return: a handle owning this assembly's live joint state

        ``handle = env.add_assembly(fk, parts)`` adds ``parts`` to the
        graphical environment as one unit, positioned each step by
        ``fk(handle.q)``.
        """
        for part in parts:
            part.update()
            part._added_to_swift = True

        if not self.headless:
            parts_dict = [p.to_dict() for p in parts]
            id = self._send_shape(parts_dict)

        else:
            id = len(self.swift_objects)

        handle = AssemblyHandle(
            fk, np.zeros(0) if q0 is None else q0, readonly=readonly,
            name=name, callback=callback,
        )
        handle.id = int(id)
        self.swift_objects.append(handle)
        if name is not None:
            self.swift_names[int(id)] = name

        return handle

    def add_robot(
        self,
        robot: Any,
        robot_alpha: float = 1.0,
        collision_alpha: float = 0.0,
        readonly: bool = False,
        callback: Callable[[float, dict[str, object]], ArrayLike] | None = None,
        name: str | None = None,
    ) -> AssemblyHandle:
        """
        Add an ``rtb.Robot`` to the graphical scene

        :param robot: the robot to add. Swift doesn't import
            roboticstoolbox (the dependency is one-way: RTB depends on
            swift), so this is any object providing the interface of RTB's
            ``Robot`` that this method and :class:`~swift.Handle.AssemblyHandle`
            use: ``fkine_geometry()``, ``_to_dict()``, ``_update_link_tf()``,
            ``update()``, ``q``, ``qd``, ``qlim``, ``control_mode``, ``links``
            and the private ``_n``/``_q``/``_qd``/``_valid_qlim`` state
        :param robot_alpha: Robot visual opacity. If 0, then the geometries
            are invisible, defaults to 1.0
        :param collision_alpha: Robot collision visual opacity. If 0, then
            the geometries defaults to 0.0
        :param readonly: If true, swift will not modify any robot attributes,
            the robot is only being displayed, not simulated,
            defaults to False
        :param callback: optional per-step callback ``(t, values) -> q``,
            see :meth:`add_assembly`
        :param name: optional debug/display name, see :meth:`show`
        :return: a handle owning this robot instance's live joint state

        ``handle = env.add_robot(robot)`` adds ``robot`` to the graphical
        environment and returns a handle. ``robot`` itself stays a plain
        kinematic model -- drive it with ``handle.q``/``handle.qd``
        (mutating ``robot.q``/``robot.qd`` directly still works, but is
        deprecated, see :class:`~swift.Handle.AssemblyHandle`).
        """
        robot._update_link_tf()
        robot.update()
        robot._qlim = robot.qlim

        if not self.headless:
            robob = robot._to_dict(
                robot_alpha=robot_alpha, collision_alpha=collision_alpha
            )
            id = self._send_shape(robob)

        else:
            id = len(self.swift_objects)

        handle = AssemblyHandle(
            lambda q: robot.fkine_geometry(q, robot_alpha, collision_alpha),
            robot.q, robot=robot, readonly=readonly, name=name, callback=callback,
        )
        handle.id = int(id)
        self.swift_objects.append(handle)
        if name is not None:
            self.swift_names[int(id)] = name

        return handle

    def remove(self, id: "int | AssemblyHandle | Shape | Any") -> None:
        """
        Remove a robot/shape from the graphical scene

        ``env.remove(robot)`` removes the ``robot`` from the graphical
            environment.

        :param id: the id of the object as returned by the ``add`` method,
            or the instance of the object
        """

        # ob to remove
        idd = None
        code = None

        if isinstance(id, AssemblyHandle):
            idd = id.id
            code = "remove"
            self.swift_objects[idd] = None
        elif isinstance(id, (int, np.integer)):
            # Number corresponding to swift_objects index
            idd = id
            code = "remove"
            self.swift_objects[idd] = None
        else:
            # A Shape, or a robot (matched against its handle) -- found by
            # identity, so no type check on the robot is needed.
            for i in range(len(self.swift_objects)):
                obj = self.swift_objects[i]
                if obj is None:
                    continue
                if obj is id or (isinstance(obj, AssemblyHandle) and obj.robot is id):
                    idd = i
                    code = "remove"
                    self.swift_objects[idd] = None
                    break

        if idd is None:
            raise ValueError(
                "the id argument does not correspond with a robot or shape in Swift"
            )

        if not self.headless:
            self._send_socket(code, idd)

    def hold(self, duration: float | None = None, timeout: float | None = None) -> None:
        """
        Block for up to ``duration`` seconds (or indefinitely)

        Meant to sit at the end of a script: once your simulation loop
        finishes, the script would otherwise exit immediately, killing
        this process and disconnecting the browser tab mid-view. ``hold()``
        keeps this process (and so the tab) alive so you can keep looking
        at the final scene -- for a fixed amount of time if ``duration``
        is given, or until interrupted (^C) or the browser disconnects
        for longer than ``timeout`` otherwise.

        ``duration`` is an unconditional cap -- it elapses regardless of
        whether the browser is still connected, unlike ``timeout``, which
        only ever starts counting *after* a disconnect. ``hold(5)`` reads
        as "hold for 5 seconds" and does exactly that; it will still
        return early if the browser goes away first.

        :param duration: seconds to hold for, regardless of connection
            state; ``None`` (default) holds indefinitely, bounded only
            by ``timeout``/^C
        :type duration: float | None
        :param timeout: seconds to keep waiting after the browser
            disconnects before giving up and returning early; defaults
            to whatever :meth:`launch` was given (itself 1 by default).
            ``None`` never gives up on a disconnect (still stops at
            ``duration``, if given).
        :type timeout: float | None
        """

        if timeout is None:
            timeout = self._hold_timeout

        start_time = time.time()
        disconnected_since = None

        try:
            while duration is None or (time.time() - start_time) < duration:
                time.sleep(1)
                disconnected_since, expired = self._check_disconnected(disconnected_since, timeout)
                if expired:
                    print("\nSwift browser tab closed.")
                    self.close()
                    return
        except KeyboardInterrupt:
            # ^C is the normal, expected way to end an interactive session
            # here, not an error -- exit quietly rather than a traceback.
            # SystemExit (not a plain return) so any code after this call
            # doesn't keep running -- matches step()'s own handling of
            # the same interrupt, since ^C landing inside a step() call
            # this method makes (run()) is otherwise handled differently
            # depending on exactly where it lands, which would be a
            # confusing inconsistency.
            print("\nInterrupted, closing.")
            self.close()
            raise SystemExit

    def _check_disconnected(
        self, disconnected_since: float | None, timeout: float | None
    ) -> tuple[float | None, bool]:
        """
        Shared disconnect-timeout bookkeeping for hold() and run().

        :param disconnected_since: ``time.time()`` the browser was first
            seen disconnected, or ``None`` if it wasn't (yet)
        :param timeout: seconds of continuous disconnection before
            ``expired`` becomes True; ``None`` never expires
        :return: updated ``disconnected_since``, and whether ``timeout``
            has now been exceeded (headless never expires -- there's no
            browser to disconnect from)
        """
        if self.headless or self._comm is not None or len(self.socket.USERS) > 0:
            return None, False
        if disconnected_since is None:
            return time.time(), False
        expired = timeout is not None and time.time() - disconnected_since > timeout
        return disconnected_since, expired

    def run(self, duration: float | None = None, dt: float = 0.05, timeout: float | None = None) -> None:
        """
        Repeatedly call :meth:`step` until ``duration`` (sim-time seconds)
        has elapsed, stopping early if the browser disconnects for longer
        than ``timeout`` -- the same disconnect-timeout ``hold()`` uses,
        and defaulting to the same :meth:`launch`'s ``timeout=`` value.

        ``env.run()`` is the loop most scripts would otherwise hand-write
        as ``while True: env.step(dt); time.sleep(dt)`` at the end of a
        script, with hold()'s disconnect-awareness built in instead of
        looping forever after the browser is long gone.

        :param duration: sim-time seconds to run for; ``None`` runs until
            disconnected (or forever, if ``timeout`` is also ``None``)
        :type duration: float | None
        :param dt: time step passed to each :meth:`step` call, defaults
            to 0.05
        :type dt: float
        :param timeout: seconds to keep running after the browser
            disconnects before giving up and returning; defaults to
            whatever :meth:`launch` was given (itself 1 by default).
            ``None`` never gives up on a disconnect (still stops at
            ``duration``, if given).
        :type timeout: float | None

        :seealso: :meth:`step` for a single manual update, if you need
            finer control than a bounded/unbounded loop gives you.
        """

        if timeout is None:
            timeout = self._hold_timeout

        start_time = self.sim_time
        disconnected_since = None

        try:
            while duration is None or (self.sim_time - start_time) < duration:
                self.step(dt)
                time.sleep(dt)
                disconnected_since, expired = self._check_disconnected(disconnected_since, timeout)
                if expired:
                    print("\nSwift browser tab closed.")
                    self.close()
                    return
        except KeyboardInterrupt:
            # ^C is the normal, expected way to end an interactive session
            # here, not an error -- exit quietly rather than a traceback.
            # SystemExit (not a plain return) so any code after this call
            # doesn't keep running -- matches step()'s own handling of
            # the same interrupt, since ^C landing inside a step() call
            # this method makes (run()) is otherwise handled differently
            # depending on exactly where it lands, which would be a
            # confusing inconsistency.
            print("\nInterrupted, closing.")
            self.close()
            raise SystemExit

    def start_recording(
        self, file_name: str, framerate: float, format: Literal["webm", "gif", "png", "jpg"] = "webm"
    ) -> None:
        """
        Start recording the canvas in the Swift simulator

        :param file_name: The file name for which the recording will be
            saved as (extension added automatically, see ``format``)
        :param framerate: The framerate of the recording - to be timed
            correctly, this should equalt 1 / dt where dt is the time
            supplied to the step function
        :param format: One of 'webm', 'gif', 'png', or 'jpg'. 'webm' and
            'gif' each download as a single video/animation file. 'png'
            and 'jpg' are not a video -- every captured frame is saved as
            a separate image, downloaded together as one ``.tar`` archive
            (not a ``.zip``) containing them

        ``env.start_recording(file_name)`` starts recording the simulation
            scene and will save it as file_name once
            ``env.start_recording(file_name)`` is called
        """

        valid_formats = ["webm", "gif", "png", "jpg"]

        if format not in valid_formats:
            raise ValueError("Format can one of 'webm', 'gif', 'png', or 'jpg'")

        if not self.recording:
            self._send_socket("start_recording", [framerate, file_name, format])
            self.recording = True
        else:
            raise ValueError(
                "You are already recording, you can only record one video at a time"
            )

    def stop_recording(self) -> None:
        """
        Start recording the canvas in the Swift simulator. This is optional
        as the video will be automatically saved when the python script exits

        ``env.stop_recording()`` stops the recording of the simulation, can
            only be called after ``env.start_recording(file_name)``
        """

        if self.recording:
            self._send_socket("stop_recording")
            self.recording = False
        else:
            raise ValueError(
                "You must call swift.start_recording(file_name) before trying"
                " to stop the recording"
            )

    def screenshot(self, file_name: str = "swift_snap") -> None:
        """
        Save a screenshot of the current Swift frame as a png file

        :param file_name: The file name for which the screenshot will be saved as

        ``env.screenshot(file_name)`` saves a screenshot and downloads it as file_name
        """

        if file_name.endswith(".png"):
            file_name = file_name[:-4]

        self._send_socket("screenshot", [file_name])

    def process_events(self, events: dict[str, Any]) -> None:
        """
        Process the event queue from Swift, this invokes the callback functions
        from custom elements added to the page. If using custom elements
        (for example `add_slider`), use this function in your event loop to
        process updates from Swift.
        """
        # events = self._send_socket('check_elements')
        for event in events:
            self.elements[event].update(events[event])
            self.elements[event].cb(events[event])

    def set_camera_pose(self, position: ArrayLike, look_at: ArrayLike) -> None:
        """
        Swift.set_camera_pose(position, look_at) will set the camera
        position and orientation of the camera within the swift scene.
        The camera is located at location and is oriented to look at a
        point in space defined by look_at. Note that the camera is
        oriented with the positive z-axis.

        .. warning::

            The scene's lights do not move with the camera -- they're
            fixed in world space, positioned to match the *default*
            camera position set at launch. Moving the camera far enough
            away with this method can leave every camera-facing surface
            in shadow. Use :meth:`set_lights` to reposition them to
            match, if needed.

        :param position: The desired position of the camera
        :type position: ArrayLike(3)
        :param look_at: A point in the scene in which the camera will look at
        :type look_at: ArrayLike(3)
        """

        # if isinstance(pose, sm.SE3):
        #     pose = pose.A

        # if look_at is None:
        #     q = r2q(pose[:3, :3], order="xyzs").tolist()
        # else:
        #     q = None

        if isinstance(position, np.ndarray):
            position = position.tolist()

        if isinstance(look_at, np.ndarray):
            look_at = look_at.tolist()

        transform = {
            "t": position,
            "look_at": look_at,
        }

        self._send_socket("camera_pose", transform, False)

    def set_lights(self, lights: list[Light]) -> None:
        """
        Replace the scene's current lights.

        ``env.set_lights(lights)`` replaces every light currently in the
        scene -- including Swift's own default rig, if it's still
        active -- with ``lights``. There is no way to add or remove a
        single light individually; the whole rig is always replaced as
        one unit. Call again with the same lights given to
        :meth:`launch` to restore them after temporarily using
        something else.

        :param lights: the new set of lights, replacing every light
            currently in the scene
        """
        self.lights = lights
        if not self.headless:
            self._send_socket("lights", [light.to_dict() for light in lights], expected=False)

    def _step_assembly(self, handle: AssemblyHandle, dt: float) -> None:

        handle._sync_legacy()

        if handle.readonly or handle.control_mode == "p":
            pass  # pragma: no cover

        elif handle.control_mode == "v":

            if handle.robot is None:
                raise ValueError(
                    "control_mode='v' needs a robot's qlim/joint count to "
                    "integrate against -- only available on a handle from "
                    "add_robot(), not a bare add_assembly() handle. Drive "
                    "handle.q directly, or use a callback, instead."
                )

            robot = handle.robot
            step_v(robot._n, robot._valid_qlim, dt, handle.q, handle.qd, robot._qlim)
            handle._push_legacy()

        elif handle.control_mode == "a":
            pass

        else:  # pragma: no cover
            # Should be impossible to reach
            raise ValueError(
                "Invalid handle.control_mode. Must be one of 'p', 'v', or 'a'"
            )

        # No _update_link_tf()/_propogate_scene_tree() call here -- _draw_all()
        # computes geometry poses via AssemblyHandle.part_poses(), a pure
        # function of handle.q, rather than reading the scene-graph's
        # mutated/cached world transform. See jhavl/swift#85.

    def _send_shape_update_if_changed(self, shape: Shape) -> None:
        # A shape's @update-decorated setters (color, opacity, scale, ...)
        # only flip shape._changed -- this is the one place that turns that
        # flag into an actual "shape_update" message. Must run for every
        # shape every step, callback-driven or not (see step()'s caller in
        # the cb-is-not-None branch) -- it used to only run from within
        # _step_shape(), which callback-driven shapes never reach, so a
        # callback shape's color/scale/opacity changes were silently
        # dropped forever, even though its pose kept updating fine via the
        # callback's own SE3 return value.
        if shape._changed:
            shape._changed = False
            id = self.swift_objects.index(shape)
            self._send_socket("shape_update", [id, shape.to_dict()])

    def _step_shape(self, shape: Shape, dt: float) -> None:

        self._send_shape_update_if_changed(shape)

        step_shape(
            dt, shape.v, shape._SceneNode__T, shape._SceneNode__wT, shape._SceneNode__wq
        )
        if shape.collision:
            shape._update_coal()

    def _step_elements(self) -> None:
        """
        Check custom HTML elements to see if any have been updated, if there
        are any updates, send them through to Swift.
        """

        for element in self.elements:
            if self.elements[element]._changed:
                self.elements[element]._changed = False
                self._send_socket(
                    "update_element", self.elements[element].to_dict(), False
                )

    def _draw_all(self) -> Any:
        """
        Sends the transform of every simulated object in the scene
        Recieves bacl a list of events which has occured
        """

        msg = []

        for i in range(len(self.swift_objects)):
            if self.swift_objects[i] is not None:
                if isinstance(self.swift_objects[i], Shape):
                    msg.append([i, [self.swift_objects[i].fk_dict()]])
                elif isinstance(self.swift_objects[i], AssemblyHandle):
                    handle = self.swift_objects[i]
                    handle._sync_legacy()
                    poses = handle.part_poses()
                    msg.append([i, [_se3_to_wire(T) for T in poses]])

        events = self._send_socket("shape_poses", msg, True)
        return json.loads(events)

    def _send_socket(self, code: str, data: Any = None, expected: bool = True) -> Any:
        if self._comm is not None:
            # No reply can be waited for here -- see _comm.py
            return self._comm.send(code, data)

        msg = [expected, [code, data]]

        self.outq.put(msg)

        if expected:
            # Poll in short slices rather than one blocking
            # inq.get(timeout=_REPLY_TIMEOUT) -- so a disconnect
            # SwiftSocket notices mid-wait (see SwiftRoute.py's
            # expect_message()) ends this well before the full timeout,
            # instead of _REPLY_TIMEOUT being the only possible bound.
            start = time.time()
            while True:
                try:
                    return self.inq.get(timeout=_DISCONNECT_POLL_INTERVAL)
                except Empty:
                    elapsed = time.time() - start
                    if self._disconnected.is_set() or elapsed >= _REPLY_TIMEOUT:
                        raise TimeoutError(
                            "Swift browser tab stopped responding (no "
                            f"reply to '{code}' after {elapsed:.1f}s) -- "
                            "it may have been closed, crashed, or dropped "
                            "into a different window/profile mid-drag. "
                            "Call env.close() then env.launch() again to "
                            "reconnect."
                        ) from None
        else:
            return "0"

    def _send_shape(self, parts: list[dict[str, Any]]) -> int:
        """
        Add an object to the browser and return its id, once it has mounted
        where the transport allows waiting for that.

        The websocket transport asks the browser for the id and waits for the
        object to mount. The comm transport cannot wait for a reply, so Python
        assigns the id itself, as headless mode does, and the browser holds
        the object's poses until it has loaded.

        :param parts: the object's parts, as sent in a ``shape`` message
        :returns: the object's id, its index in ``swift_objects``
        """
        if self._comm is not None:
            id = len(self.swift_objects)
            # nothing can be fetched from here, so the files go ahead of the shape
            for part in parts:
                if part.get("filename"):
                    self._comm.send_files(part["filename"])
            self._comm.send("shape", {"id": id, "parts": parts})
            return id

        id = int(self._send_socket("shape", parts))
        self._wait_mounted(id, len(parts))
        return id

    def _wait_mounted(self, id: int, count: int) -> None:
        """
        Block until the browser confirms every part of object ``id`` has
        finished loading (see shapes.js's ``SwiftObject``).

        A "shape_mounted" reply is ``[code, detail]`` (see shapes.js's
        ``load()``/``SwiftObject``): ``[1, None]`` means loaded, ``[0,
        None]`` means still loading (poll again), ``[-1, reason]`` means
        the shape type itself isn't one ``load()`` recognises at all, and
        ``[-2, reason]`` means a genuine asset load failure (bad path,
        unsupported/corrupt mesh format). Either failure stops this loop
        and raises with the browser's own reason instead of polling
        forever with no way to tell the caller why (bugs.md, Bug 2).

        :param id: the object's id, as returned by the preceding "shape"
            message
        :param count: number of parts the object has, for the browser-side
            log/protocol payload only -- the mounted check itself compares
            against the part list ``id`` was created with
        """
        if self._comm is not None:
            # Python cannot wait for the browser; a load failure is reported
            # by the viewer and raised by the next call (see _comm.py)
            return

        while True:
            status, detail = json.loads(self._send_socket("shape_mounted", [id, count]))
            if status == 1:
                return
            if status == -1:
                raise RuntimeError(f"Swift failed to load object {id}: {detail}")
            if status == -2:
                raise RuntimeError(
                    f"Swift failed to load object {id}: {detail} -- check "
                    "the browser's JavaScript console for the full error"
                )
            time.sleep(0.1)

    def _pause_control(self, _: Any) -> None:
        # Button's cb() contract is "argument can be disregarded" -- the
        # click carries no state of its own, so pause/resume is tracked
        # here and just flipped on each click. A second click, arriving
        # while the loop below is polling, recurses back into this same
        # method (via process_events -> cb) and flips it back to False,
        # which is what breaks the outer loop.
        self._paused = not self._paused
        self._pause_button.label = "▶" if self._paused else "||"
        # The loop below bypasses the normal step()/_step_elements() path
        # entirely (it only polls shape_poses directly), so the icon
        # change above would otherwise sit queued and unsent for as long
        # as we're paused -- flush it immediately instead.
        self._step_elements()
        while self._paused:
            time.sleep(0.1)
            events = json.loads(self._send_socket("shape_poses", []))
            self.process_events(events)

    def _time_control(self, index: int) -> None:
        self._skipped = 1
        self.realtime_speed = _REALTIME_SPEEDS[int(index)]

    def _add_controls(self) -> None:
        self._pause_button = Button(self._pause_control, label="||")
        self._pause_button.builtin = True
        self.add_ui(self._pause_button)

        # self.realtime_speed may be an arbitrary float set directly via
        # launch(realtime=<float>) rather than one of the dropdown presets
        # -- fall back to "Max" in the display without touching the actual
        # (still fully respected) speed.
        try:
            speed_index = _REALTIME_SPEEDS.index(self.realtime_speed)
        except ValueError:
            speed_index = 0
        speed_select = Select(
            self._time_control, label="Speed", options=_REALTIME_SPEED_LABELS, value=speed_index
        )
        speed_select.builtin = True
        self.add_ui(speed_select)
