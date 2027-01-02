"""Regression checks for the PPSSPP 2.0+ SDL3 install and broker binary wiring.

Verifies that the image ships the PPSSPP binary the broker launches by default,
that it resolves on `base_launch_env()["PATH"]` and is executable as `abc` with
all shared libraries resolved, that `--version` succeeds, and that the desktop
entry, icon, and `/usr/share/ppsspp/assets` tree are present.
"""

from __future__ import annotations

import shlex
from pathlib import Path

from conftest import Station

DOCKER_DIR = Path(__file__).resolve().parents[1]


def test_overlay_ppsspp_desktop_entry() -> None:
    """The overlay desktop entry targets /usr/games/ppsspp and the ppsspp icon."""
    desktop = (DOCKER_DIR / "root/defaults/desktop/ppsspp.desktop").read_text(encoding="utf-8")
    lines = desktop.splitlines()
    assert "Exec=/usr/games/ppsspp" in lines
    assert "Icon=ppsspp" in lines


def test_ppsspp_broker_binary_resolves_and_links(station: Station) -> None:
    """The broker's default PPSSPP binary resolves on the launch PATH as abc and links cleanly."""
    probe = (
        "import os, shutil; "
        "from webstation_broker.emulators import base, ppsspp; "
        "path = base.base_launch_env()['PATH']; "
        "binary = os.environ.get('PPSSPP_BIN', ppsspp.DEFAULT_BIN); "
        "resolved = shutil.which(binary, path=path); "
        "assert resolved, f'PPSSPP binary {binary!r} not found on PATH={path!r}'; "
        "assert os.access(resolved, os.X_OK), f'{resolved} is not executable by abc'; "
        "print(resolved)"
    )
    resolved = station.exec("s6-setuidgid", "abc", "python3", "-c", probe).stdout.strip()
    assert resolved == "/usr/games/PPSSPPSDL", f"unexpected PPSSPP binary path: {resolved!r}"

    ldd = station.exec("ldd", resolved, check=False)
    assert ldd.returncode == 0, f"ldd {resolved} failed: {ldd.stdout}{ldd.stderr}"
    unresolved = [line.strip() for line in ldd.stdout.splitlines() if "not found" in line]
    assert not unresolved, f"{resolved} has unresolved libraries: {unresolved}"


def test_ppsspp_binary_runs_version_as_abc(station: Station) -> None:
    """/usr/games/PPSSPPSDL --version executes cleanly as abc."""
    result = station.exec("s6-setuidgid", "abc", "/usr/games/PPSSPPSDL", "--version")
    assert result.stdout.strip(), "PPSSPPSDL --version produced empty output"


def test_ppsspp_desktop_entry_icon_and_assets_in_image(station: Station) -> None:
    """Desktop entry, /usr/games/ppsspp symlink, icon, and PPSSPP assets all exist in the image."""
    lines = station.sh("cat /defaults/desktop/ppsspp.desktop").splitlines()
    assert "Exec=/usr/games/ppsspp" in lines, lines

    station.exec("s6-setuidgid", "abc", "test", "-x", "/usr/games/ppsspp")
    target = station.sh("readlink -f /usr/games/ppsspp").strip()
    assert target == "/usr/games/PPSSPPSDL", f"/usr/games/ppsspp resolved to {target!r}"

    icon_lines = [line.split("=", 1)[1].strip() for line in lines if line.startswith("Icon=")]
    assert len(icon_lines) == 1 and icon_lines[0], f"missing Icon= in ppsspp.desktop: {lines}"
    icon_name = icon_lines[0]
    found = station.sh(
        f"find /usr/share/icons /usr/share/pixmaps -type f -name {shlex.quote(icon_name + '.*')} 2>/dev/null"
    ).splitlines()
    assert found, f"icon asset for Icon={icon_name} not found under /usr/share/icons or /usr/share/pixmaps"

    assets = station.sh("ls -A /usr/share/ppsspp/assets").splitlines()
    assert assets, "/usr/share/ppsspp/assets is missing or empty"
