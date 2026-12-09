# PyInstaller one-file build. Invoke from the repository root with scripts/build.ps1.
from pathlib import Path

from PyInstaller.utils.hooks import collect_all

root = Path(SPECPATH).parent
datas = [
    (str(root / "basalt_worker" / "tui" / "theme.tcss"), "basalt_worker/tui"),
    (str(root / "basalt_worker" / "core" / "prompt_adapter" / "adapters"), "basalt_worker/core/prompt_adapter/adapters"),
]
hiddenimports = []
binaries = []
for package in ("textual", "httpx", "pydantic", "platformdirs", "tomli_w"):
    package_datas, package_binaries, package_hiddenimports = collect_all(package)
    datas += package_datas
    binaries += package_binaries
    hiddenimports += package_hiddenimports

a = Analysis(
    [str(root / "basalt_worker" / "__main__.py")],
    pathex=[str(root)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["PyQt5", "PyQt6", "PySide2", "PySide6", "tkinter", "IPython", "pytest", "matplotlib", "numpy", "scipy", "zmq"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="basalt-worker",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
)
