"""Check the Supermodel desktop wrapper, window rule and seeded INI, without a container or GPU."""

import os
import subprocess
import xml.etree.ElementTree as ET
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
        "wayland,x11",
    ]


def test_window_rule_maximizes_supermodel() -> None:
    """selkies-wm maximizes Supermodel's fixed-size window only by rule, so it follows the display."""
    root = ET.parse(ROOT / "root/etc/xdg/labwc/rc.xml").getroot()
    # Any other section here would change selkies-wm's defaults for every app.
    assert [child.tag for child in root] == ["applications"]
    rule = next((r for r in root.findall("applications/application") if r.get("class") == "supermodel"), None)
    assert rule is not None
    # Only maximized: desktop launches keep their title bar, and RomM's are borderless.
    assert [(child.tag, child.text) for child in rule] == [("maximized", "yes")]


def test_seeded_ini_leaves_supermodel_windowed() -> None:
    """Fullscreen Supermodel keeps its launch size when the display resizes, so the INI leaves it off."""
    ini = (ROOT / "root/defaults/Supermodel.ini").read_text()
    assert "FullScreen" not in ini
