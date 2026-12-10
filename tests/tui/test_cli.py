"""Tests for the command line: version line, flags, and the headless screenshot mode."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from basalt_worker.cli import VERSION_LINE, main, parse_args, screenshots, serve
from basalt_worker.config.paths import CONFIG_DIR_ENV
from basalt_worker.config.settings import EngineSettings, Settings, WorkerSettings
from basalt_worker.config.store import load_secrets, save_settings
from basalt_worker.constants import BRIDGE_AGENT, __version__
from basalt_worker.tui.app import BridgeApp
from basalt_worker.tui.messages import PANE_NAMES
from tests.contract.fake_basalt import FakeBasalt
from tests.contract.fake_horde import FakeHorde

PROJECT_ROOT = Path(__file__).resolve().parents[2]
TEST_HORDE_KEY = "first-run-fake-key-0000"


def test_version_line_is_built_from_the_constants() -> None:
    """The version line is assembled from the frozen identity, never a second literal."""
    assert f"basalt-worker {__version__} (bridge agent {BRIDGE_AGENT})" == VERSION_LINE
    assert VERSION_LINE == "basalt-worker 0.7.0 (bridge agent BasaltWorker:0.7.0:jesdga95/basalt)"


def test_main_version_prints_exactly_the_version_line(capsys: pytest.CaptureFixture[str]) -> None:
    """main(["--version"]) prints exactly VERSION_LINE and returns 0."""
    code = main(["--version"])
    assert code == 0
    assert capsys.readouterr().out == f"{VERSION_LINE}\n"


def test_module_version_prints_the_line_in_a_fresh_process() -> None:
    """`python -m basalt_worker --version` prints the line without Textual ever loading."""
    result = subprocess.run(
        [sys.executable, "-c", "import sys; import basalt_worker.cli; sys.exit(basalt_worker.cli.main(['--version']))"],
        capture_output=True,
        text=True,
        cwd=PROJECT_ROOT,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0
    assert result.stdout == f"{VERSION_LINE}\n"
    assert "textual" not in result.stderr


def test_module_version_never_imports_textual() -> None:
    """A fresh `--version` process carries no Textual module: the light-import rule holds."""
    probe = (
        "import sys;"
        " from basalt_worker.cli import main;"
        " code = main(['--version']);"
        " sys.stderr.write('textual' if any(m == 'textual' or m.startswith('textual.') for m in sys.modules) else 'clean');"
        " sys.exit(code)"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        cwd=PROJECT_ROOT,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0
    assert result.stdout == f"{VERSION_LINE}\n"
    assert result.stderr.strip() == "clean"


def test_parse_args_config_dir_sets_the_environment_absolute(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """parse_args(["--config-dir", X]) sets BASALT_WORKER_CONFIG_DIR to X's absolute path."""
    monkeypatch.setenv(CONFIG_DIR_ENV, "was-unset")
    target = tmp_path / "cfg"
    args = parse_args(["--config-dir", str(target)])
    assert args.config_dir == str(target)
    assert os.environ[CONFIG_DIR_ENV] == os.path.abspath(str(target))


def test_parse_args_defaults() -> None:
    """With no arguments every option carries its default."""
    args = parse_args([])
    assert args.config_dir is None
    assert args.screenshot is None
    assert args.pane is None


async def test_screenshots_writes_every_pane(tmp_path: Path) -> None:
    """screenshots(tmp_path) writes one SVG per PANE_NAMES entry, in display order."""
    written = await screenshots(tmp_path)
    assert [path.name for path in written] == [f"{name}.svg" for name in PANE_NAMES]
    for path in written:
        assert path.is_file()
        assert path.read_text(encoding="utf-8").lstrip().startswith("<")


@pytest.mark.parametrize("pane", ["jobs", "engine_config"])
async def test_screenshots_writes_one_named_pane(tmp_path: Path, pane: str) -> None:
    """With a pane name, exactly that registered pane's SVG is written."""
    written = await screenshots(tmp_path, pane)
    assert written == [tmp_path / f"{pane}.svg"]
    assert (tmp_path / f"{pane}.svg").is_file()
    assert len(list(tmp_path.iterdir())) == 1


@pytest.mark.parametrize("size", [(80, 24), (200, 60)])
async def test_first_run_serve_installs_credentials_and_pops_without_restart(
    size: tuple[int, int], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real serve composition installs validated credentials and reaches its first fake pop."""
    monkeypatch.setenv(CONFIG_DIR_ENV, str(tmp_path))
    selected_url = "https://selected-horde.test"
    settings = Settings(
        worker=WorkerSettings(name="serve-first-run"),
        engine=EngineSettings(mode="attached", url="http://fake-basalt.test"),
    )
    save_settings(settings)
    horde = FakeHorde(api_key=TEST_HORDE_KEY)
    basalt = FakeBasalt()
    basalt.loaded = "test-model"
    requested_hosts: list[str] = []

    async def horde_handler(request: httpx.Request) -> httpx.Response:
        requested_hosts.append(request.url.host)
        return await horde.transport.handle_async_request(request)

    monkeypatch.setattr(
        "basalt_worker.tui.exit_guard.install_signal_exit",
        lambda callback: None,
    )
    monkeypatch.setattr(
        "basalt_worker.tui.exit_guard.install_console_exit",
        lambda callback: None,
    )

    async def drive_first_run(app: BridgeApp) -> None:
        async with app.run_test(size=size) as pilot:
            await pilot.pause()
            pane = app.query_one("#main").query_one("#horde-key")
            pane.value = TEST_HORDE_KEY
            app.query_one("#horde-url").value = selected_url
            button = app.query_one("#validate-key")
            button.focus()
            await pilot.press("enter")
            await pilot.pause()
            try:
                async with asyncio.timeout(5):
                    while not any(path == "/api/v2/generate/text/pop" for _, path, _ in horde.calls):
                        await pilot.pause()
            except TimeoutError as exc:
                runtime = app._runtime
                raise AssertionError(
                    f"first pop missing; worker={runtime.worker.state}, engine={runtime.engine.state}, "
                    f"key_result={app.query_one('#key-result').render().plain!r}, "
                    f"endpoints={[path for _, path, _ in horde.calls]!r}"
                ) from exc
            assert "fake-owner" in app.query_one("#key-result").render().plain
            assert load_secrets().horde_api_key == TEST_HORDE_KEY
            assert any(
                method == "POST" and path == "/api/v2/generate/text/pop" and key == TEST_HORDE_KEY
                for method, path, key in horde.calls
            )
            assert requested_hosts and set(requested_hosts) == {"selected-horde.test"}
            await app._runtime.worker.request_exit()
            await pilot.pause()

    monkeypatch.setattr(BridgeApp, "run_async", drive_first_run)
    assert await serve(horde_transport=httpx.MockTransport(horde_handler), basalt_transport=basalt.transport) == 0


def test_main_unknown_pane_returns_2_naming_the_valid_ones(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """An unknown --pane is refused with exit code 2 and the valid names on stderr."""
    code = main(["--screenshot", str(tmp_path), "--pane", "nope"])
    err = capsys.readouterr().err
    assert code == 2
    assert "invalid choice: 'nope'" in err
    for name in PANE_NAMES:
        assert name in err


def test_main_help_lists_every_flag(capsys: pytest.CaptureFixture[str]) -> None:
    """--help lists --version, --config-dir, --screenshot and --pane, and exits 0."""
    code = main(["--help"])
    out = capsys.readouterr().out
    assert code == 0
    for flag in ("--version", "--config-dir", "--screenshot", "--pane", "--help"):
        assert flag in out
