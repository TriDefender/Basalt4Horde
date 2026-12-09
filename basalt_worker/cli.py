"""The command line: ``--version``, ``--screenshot``, and the default ``serve``.

Module-level imports stay light on purpose so ``basalt-worker --version`` prints the
frozen identity line without pulling in Textual or the runtime; the heavy imports live
inside the functions that need them.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

import httpx

from basalt_worker.config.paths import CONFIG_DIR_ENV
from basalt_worker.constants import BRIDGE_AGENT, __version__

__all__ = ["VERSION_LINE", "main", "parse_args", "screenshots", "serve"]

#: The exact line ``--version`` prints (built from the frozen identity, never a second literal).
VERSION_LINE = f"basalt-worker {__version__} (bridge agent {BRIDGE_AGENT})"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the command line.

    Args:
        argv: The arguments (``sys.argv[1:]`` when ``None``).

    Returns:
        The parsed namespace (``config_dir``, ``screenshot``, ``pane`` attributes).

    Raises:
        SystemExit: ``--version`` or ``--help`` was given (argparse's own exit), or a
            ``--pane`` name outside :data:`~basalt_worker.tui.messages.PANE_NAMES` was
            given (exit code 2, naming the valid ones).
    """
    from basalt_worker.tui.messages import PANE_NAMES

    parser = argparse.ArgumentParser(
        prog="basalt-worker",
        description="BasaltWorker - the Basalt <-> AI-Horde text-worker bridge with a terminal interface.",
    )
    parser.add_argument("--version", action="version", version=VERSION_LINE, help="print the version line and exit")
    parser.add_argument(
        "--config-dir",
        metavar="DIR",
        help=f"use DIR as the configuration directory (sets {CONFIG_DIR_ENV} to its absolute path)",
    )
    parser.add_argument(
        "--screenshot",
        metavar="PATH",
        help="write one SVG screenshot per pane into PATH (a demo session) and exit",
    )
    parser.add_argument(
        "--pane",
        metavar="NAME",
        choices=list(PANE_NAMES),
        help="with --screenshot: only this pane (one of: " + ", ".join(PANE_NAMES) + ")",
    )
    args = parser.parse_args(argv)
    if args.config_dir is not None:
        # Set before anything reads a path: paths.config_dir() consults this variable.
        os.environ[CONFIG_DIR_ENV] = os.path.abspath(args.config_dir)
    return args


async def screenshots(directory: Path, pane: str | None = None) -> list[Path]:
    """Boot the shell headless on the demo store and write one SVG per wanted pane.

    Args:
        directory: The directory the ``<pane>.svg`` files are written into (must exist).
        pane: One pane name, or ``None`` for every pane in :data:`PANE_NAMES` order.

    Returns:
        The written paths, in :data:`PANE_NAMES` order (or the single one requested).
    """
    from basalt_worker.tui.app import BridgeApp
    from basalt_worker.tui.demo import demo_store
    from basalt_worker.tui.messages import PANE_NAMES, PaneOpen

    wanted = [pane] if pane is not None else list(PANE_NAMES)
    app = BridgeApp(supervisor=None, store=demo_store())
    async with app.run_test(size=(100, 32)) as pilot:
        for name in wanted:
            app.post_message(PaneOpen(name))
            await pilot.pause()
            await pilot.pause()
            app.save_screenshot(filename=f"{name}.svg", path=directory)
    return [directory / f"{name}.svg" for name in wanted]


async def serve(
    *,
    horde_transport: httpx.AsyncBaseTransport | None = None,
    basalt_transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    """Load settings and secrets, build and run the runtime, and run the interface.

    A second instance on the same configuration directory runs read-only: it announces
    itself on stderr, gets one alert in its store, and shows the interface without the
    worker. Before the interface runs, the exit guards are installed so a window close
    or a SIGTERM still tells the horde the worker is in maintenance.

    Returns:
        The app's return code (``0`` when unset).
    """
    from basalt_worker.adapters.horde_client import HordeClient
    from basalt_worker.config import paths
    from basalt_worker.config.store import (
        SettingsError,
        load_secrets,
        load_settings,
        resolve_basalt_key,
        resolve_horde_key,
        save_settings,
    )
    from basalt_worker.engine.events import AlertEvent
    from basalt_worker.logsink import RotatingLogSink
    from basalt_worker.runtime import build_runtime
    from basalt_worker.tui.app import BridgeApp
    from basalt_worker.tui.exit_guard import emergency_maintenance, install_console_exit, install_signal_exit
    from basalt_worker.tui.store import Store

    try:
        settings = load_settings()
    except SettingsError as exc:
        print(f"basalt-worker: cannot load settings: {exc}", file=sys.stderr)
        return 2
    secrets = load_secrets()
    horde_key = resolve_horde_key(secrets)
    runtime = build_runtime(
        settings,
        horde_key=horde_key,
        basalt_key=resolve_basalt_key(secrets),
        horde_transport=horde_transport,
        basalt_transport=basalt_transport,
        save_settings=save_settings,
        start_when_ready=True,  # the worker works from launch on, as the legacy bridge did
    )
    store = Store(settings)
    if not runtime.owns_instance:
        print("basalt-worker: another instance owns the worker; this session is read-only.", file=sys.stderr)
        store.apply(
            AlertEvent(
                level="warning",
                title="Another instance is running",
                body="another instance owns the worker",
                key="instance-lock",
            )
        )

    log_path = paths.log_dir() / "basalt-worker.log"
    sink = RotatingLogSink(
        log_path,
        secrets=[key for key in (horde_key, runtime.basalt_key) if key],
        level=settings.ui.log_level.lower(),
    )
    unsubscribe_sink = runtime.bus.subscribe(sink)
    app = BridgeApp(
        supervisor=runtime.worker,
        store=store,
        bus=runtime.bus,
        horde_factory=lambda url, key: HordeClient(url, key, transport=horde_transport),
        horde_key=horde_key,
        install_horde_credentials=lambda url, key: runtime.install_horde_credentials(url=url, api_key=key),
        save_settings=save_settings,
        log_path=log_path,
        runtime=runtime,
        first_run=horde_key is None,  # no key yet: the interface opens on Settings, where the first run begins
    )

    loop = asyncio.get_running_loop()

    def _request_exit() -> None:
        """Schedule the runtime's exit on the loop, from whatever thread the guard runs in."""

        async def _ask_exit() -> None:
            await runtime.worker.request_exit()

        loop.call_soon_threadsafe(lambda: asyncio.ensure_future(_ask_exit()))

    install_signal_exit(_request_exit)
    install_console_exit(
        lambda: emergency_maintenance(settings.horde.url, horde_key, settings.worker.name, timeout=3.0)
    )
    try:
        # serve() runs inside a loop (asyncio.run in main), so the app must run on that
        # loop: App.run() would start a nested asyncio.run and raise.
        await app.run_async()
    finally:
        unsubscribe_sink()
        sink.close()
    return app.return_code or 0


def main(argv: list[str] | None = None) -> int:
    """The console entry point: dispatch on the parsed arguments.

    Args:
        argv: The arguments (``sys.argv[1:]`` when ``None``).

    Returns:
        The process exit code: ``0`` for ``--version`` and screenshots, ``2`` for a
        refused settings file or a bad ``--pane``, else the app's return code.
    """
    if argv is None:
        argv = sys.argv[1:]
    if "--version" in argv:  # before anything is imported: --version must stay light
        print(VERSION_LINE)
        return 0
    try:
        args = parse_args(argv)
    except SystemExit as requested:
        code = requested.code
        return code if isinstance(code, int) else 0
    if args.screenshot is not None:
        directory = Path(args.screenshot)
        directory.mkdir(parents=True, exist_ok=True)
        asyncio.run(screenshots(directory, args.pane))
        return 0
    return asyncio.run(serve())
