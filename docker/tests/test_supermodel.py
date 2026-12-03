"""Check the Supermodel desktop wrapper with a fake binary, without a container or GPU."""

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("xdg", ["", "xdg"])
def test_wrapper_runs_from_data_dir_with_absolute_rom(tmp_path: Path, xdg: str) -> None:
    """A relative ROM path still names the same file once the wrapper moves to the broker's data dir."""
    binary = tmp_path / "supermodel"
    binary.write_text('#!/bin/sh\npwd\nprintf "%s\\n" "$@" "$SDL_VIDEODRIVER"\n')
    binary.chmod(0o755)
    script = tmp_path / "wrapper"
    script.write_text(
        (ROOT / "root/usr/bin/supermodel").read_text().replace("/opt/supermodel/supermodel", str(binary))
    )
    data = (tmp_path / xdg if xdg else tmp_path / "home/.local/share") / "supermodel"
    data.mkdir(parents=True)
    env = {**os.environ, "HOME": str(tmp_path / "home"), "XDG_DATA_HOME": str(tmp_path / xdg) if xdg else ""}
    result = subprocess.run(
        ["bash", str(script), "eca.zip", "-fullscreen", "/roms/scud.zip"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        str(data),
        str(tmp_path / "eca.zip"),
        "-fullscreen",
        "/roms/scud.zip",
        "wayland",
    ]
