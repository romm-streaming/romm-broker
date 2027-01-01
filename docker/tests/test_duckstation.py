"""DuckStation has to be able to start at all.

An official upstream Linux build refuses to run unpacked: Core::ProcessStartup()
(src/core/core.cpp) returns false unless $APPIMAGE names an existing file *and*
AppRoot sits on the AppImage's FUSE mount, and it leaves the error description
empty on all of those paths, so Qt shows a dialog with a title and no body. The
emulator then sits at four threads with no /dev/dri handle and no log output
past "Memory allocation took" until the broker force-kills the session (#210).
The image compiles DuckStation instead of unpacking its AppImage, so these are
the checks that keep it that way: the version is pinned to a tag, upstream moves
these gates, and a rebuild of an unchanged Dockerfile could otherwise put the
hang back with nothing in the logs to explain it.
"""

from __future__ import annotations

import subprocess
import time

import pytest

from conftest import Station

# upstream's unofficial-build warning only honours its own "Do not show again"
# box when the install sits under /home, so that is where the tree lives
INSTALL = "/home/duckstation"
LAUNCHER = "/usr/bin/duckstation-qt"
BINARY = f"{INSTALL}/usr/bin/duckstation-qt"
SETTINGS = "/config/.local/share/duckstation/settings.ini"
# the session the broker launches emulators into (romm-broker emulators/base.py)
LAUNCH_ENV = [
    "-e",
    "HOME=/config",
    "-e",
    "DISPLAY=:0",
    "-e",
    "WAYLAND_DISPLAY=wayland-0",
    "-e",
    "XDG_RUNTIME_DIR=/config/.XDG",
]


def test_launcher_resolves_to_the_home_install(station: Station) -> None:
    assert station.sh(f"readlink {LAUNCHER}").strip() == f"{INSTALL}/AppRun"
    # the /home prefix is not cosmetic: it is what makes the unofficial-build
    # warning skippable at all
    assert station.sh(f"readlink -f {LAUNCHER}").strip().startswith("/home/")
    station.exec("test", "-x", BINARY)


def test_binary_carries_no_official_build_gate(station: Station) -> None:
    """The code that refuses anything but a mounted AppImage must not be linked in.

    Those strings only appear in the branches that compare AppRoot against the
    repackaging targets and look for a running flatpak/snap, so their absence is
    a cheap stand-in for "this build will run from an extracted tree".
    """
    for marker in ("FLATPAK_ID", "SNAP", "/.flatpak-info"):
        found = station.sh(f"grep -c -a -F -e {marker} {BINARY} || true").strip()
        assert found in ("", "0"), f"{BINARY} mentions {marker}: built as an official release"


def test_ships_the_project_license_and_source(station: Station) -> None:
    """Redistributing CC BY-NC-ND-4.0 material means keeping its licence with it.

    Upstream's own AppImage tree carries licence text only for the bundled
    libraries, so the build stage adds DuckStation's licence and what it was
    built from. Newer upstream tags link PolyForm-Strict-1.0.0 files that
    forbid redistribution, so the check also fails if that licence appears.
    """
    license_text = station.sh(f"cat {INSTALL}/usr/share/doc/duckstation/LICENSE", check=False)
    assert "Attribution-NonCommercial-NoDerivatives 4.0" in license_text, license_text[:200]
    assert "PolyForm-Strict" not in license_text, license_text[:200]
    source = station.sh(f"cat {INSTALL}/usr/share/doc/duckstation/SOURCE", check=False)
    assert "github.com/stenzek/duckstation" in source and "commit" in source, source
    assert "tag: v0.1-12870" in source, source


def test_unofficial_build_warning_is_left_to_the_user(station: Station) -> None:
    """A fresh /config must not arrive with upstream's unofficial-build warning already answered."""
    out = station.sh(f"cat {SETTINGS} 2>/dev/null || true")
    assert "UnofficialBuildWarningConfirmed" not in out, f"{SETTINGS}: {out}"


def test_emulator_starts_without_a_rom(station: Station) -> None:
    """Launch it the way the broker does and expect an emulator, not a modal.

    The settings this seeds are what makes the run deterministic on a runner:
    no GPU, so the software renderer, the first-run wizard off, and the
    unofficial-build warning confirmed, since nobody is there to click it. Without a
    boot filename no -batch flag, and no game list scan, is allowed upstream.
    """
    station.sh("pkill -9 -x AppRun; pkill -9 -x duckstation-qt; true")
    station.sh(
        f"mkdir -p $(dirname {SETTINGS}); "
        "printf '[Main]\\nSetupWizardIncomplete = false\\n\\n[GPU]\\nRenderer = Software\\n\\n"
        "[UI]\\nUnofficialBuildWarningConfirmed = true\\n' >> "
        f"{SETTINGS}; lsiown -R abc:abc /config/.local"
    )
    try:
        subprocess.run(
            [
                "docker",
                "exec",
                "-d",
                "-u",
                "abc",
                *LAUNCH_ENV,
                station.name,
                LAUNCHER,
                "-earlyconsole",
                "-nofullscreen",
            ],
            check=True,
            timeout=30,
        )
        pid = ""
        deadline = time.monotonic() + 30
        while not pid and time.monotonic() < deadline:
            pid = station.sh("pgrep -u abc -f duckstation | head -1", check=False).strip()
            time.sleep(0.5)
        assert pid, "duckstation was not running"

        names: list[str] = []
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            names = station.sh(f"for t in /proc/{pid}/task/*; do cat $t/comm; done", check=False).split()
            if "CoreThread" in names:
                break
            time.sleep(1)
    finally:
        station.sh("pkill -TERM -f duckstation || true", check=False)

    assert "CoreThread" in names, (
        f"duckstation never started its emulator thread; it has {names}. Four threads "
        "(Qt, two Wayland readers, D-Bus) means it is parked in a startup dialog, "
        "which is what an official build does when it refuses to run unpacked (#210)."
    )
    # a build that is wedged in a modal ignores SIGTERM and needs -9
    gone = time.monotonic() + 20
    while time.monotonic() < gone:
        if not station.sh("pgrep -u abc -f duckstation | head -1", check=False).strip():
            break
        time.sleep(1)
    else:
        pytest.fail("duckstation did not exit on SIGTERM; something is holding a modal open")
