"""Offline acceptance for the final one-file executable, run on both release hosts."""

import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree


def main() -> None:
    exe = Path("dist", "basalt-worker.exe" if sys.platform == "win32" else "basalt-worker").resolve(strict=True)
    cases = {
        "en": ("usage:", "Settings"),
        "zh": ("用法", "设置"),
        "fr": ("utilisation", "Paramètres"),
        "ru": ("использование", "Настройки"),
        "de": ("usage:", "Settings"),
    }
    for code, (usage, settings) in cases.items():
        env = os.environ.copy()
        if sys.platform == "win32":
            # Don't change the runner's Windows display language.
            env["BASALT_WORKER_UI_LANGUAGE"] = code
        else:
            env.pop("BASALT_WORKER_UI_LANGUAGE", None)
            env.pop("LANGUAGE", None)
            env["LC_ALL"] = f"{code}.UTF-8"
        with TemporaryDirectory() as cwd:
            help_text = subprocess.check_output([exe, "--help"], cwd=cwd, env=env, timeout=60)
            if usage not in help_text.decode("utf-8").lower():
                raise RuntimeError(f"Unexpected {code} help: {help_text!r}")
            subprocess.run(
                [exe, "--config-dir", "config", "--screenshot", "shots", "--pane", "settings"],
                cwd=cwd,
                env=env,
                check=True,
                timeout=90,
            )
            screen = ElementTree.parse(Path(cwd, "shots", "settings.svg"))
            if settings not in "".join(screen.getroot().itertext()):
                raise RuntimeError(f"No {code} Settings label on the rendered screen")
            print(f"{code}: help and Settings passed")


if __name__ == "__main__":
    main()
