"""Regression checks for the PCSX2 PPA pcsx2-stable 2.8.x upgrade (#227).

Verifies that the image installs pcsx2-stable 2.8.x (and not Ubuntu's 2.6.3
pcsx2 package), strips file capabilities from /usr/bin/pcsx2-qt so containers
without NET_ADMIN do not hit EPERM, ships a valid patches.zip via
pcsx2-patches without leaving /tmp/pcsx2-patches.deb behind, ships a matching
desktop entry and icon, and refreshes stale /usr/games/pcsx2-qt shortcuts on
startup without invoking sudo.
"""

from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path

import pytest

from conftest import Station

DOCKER_DIR = Path(__file__).resolve().parents[1]
STARTWM_SCRIPTS = ("startwm.sh", "startwm_wayland.sh")


def test_overlay_pcsx2_desktop_entry() -> None:
    """The overlay desktop entry targets /usr/bin/pcsx2-qt and the PCSX2 icon."""
    desktop = (DOCKER_DIR / "root/defaults/desktop/pcsx2-qt.desktop").read_text(encoding="utf-8")
    lines = desktop.splitlines()
    assert "Exec=/usr/bin/pcsx2-qt" in lines
    assert "Icon=PCSX2" in lines


@pytest.mark.parametrize("script_name", STARTWM_SCRIPTS)
def test_startwm_refreshes_stale_pcsx2_desktop_entry(tmp_path: Path, script_name: str) -> None:
    """Startup scripts refresh a stale /usr/games/pcsx2-qt shortcut without calling sudo."""
    defaults_dir = tmp_path / "defaults/desktop"
    defaults_dir.mkdir(parents=True)
    new_desktop = (DOCKER_DIR / "root/defaults/desktop/pcsx2-qt.desktop").read_text(encoding="utf-8")
    (defaults_dir / "pcsx2-qt.desktop").write_text(new_desktop, encoding="utf-8")

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    sudo_marker = tmp_path / "sudo-called"
    sudo_stub = fake_bin / "sudo"
    sudo_stub.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(sudo_marker))}\nexit 99\n", encoding="utf-8")
    sudo_stub.chmod(0o755)

    home_dir = tmp_path / "home"
    desktop_dir = home_dir / "Desktop"
    desktop_dir.mkdir(parents=True)
    stale = desktop_dir / "pcsx2-qt.desktop"
    stale.write_text(
        "[Desktop Entry]\nType=Application\nName=PCSX2\nExec=/usr/games/pcsx2-qt\nIcon=pcsx2-qt\n",
        encoding="utf-8",
    )

    script_src = (DOCKER_DIR / "root/defaults" / script_name).read_text(encoding="utf-8")
    adapted = script_src.replace("/defaults/desktop", str(defaults_dir)).replace(
        "exec sleep infinity", "exit 0"
    )
    runner = tmp_path / script_name
    runner.write_text(adapted, encoding="utf-8")

    env = {**os.environ, "HOME": str(home_dir), "PATH": f"{fake_bin}:{os.environ['PATH']}"}
    result = subprocess.run(["bash", str(runner)], env=env, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert not sudo_marker.exists(), f"{script_name} invoked sudo during desktop refresh"
    refreshed = stale.read_text(encoding="utf-8").splitlines()
    assert "Exec=/usr/bin/pcsx2-qt" in refreshed
    assert "Icon=PCSX2" in refreshed
    assert stale.stat().st_mode & 0o111 != 0


@pytest.mark.parametrize("script_name", STARTWM_SCRIPTS)
def test_startwm_preserves_custom_pcsx2_desktop_entry(tmp_path: Path, script_name: str) -> None:
    """Startup scripts do not overwrite a user-customized pcsx2-qt.desktop shortcut."""
    defaults_dir = tmp_path / "defaults/desktop"
    defaults_dir.mkdir(parents=True)
    new_desktop = (DOCKER_DIR / "root/defaults/desktop/pcsx2-qt.desktop").read_text(encoding="utf-8")
    (defaults_dir / "pcsx2-qt.desktop").write_text(new_desktop, encoding="utf-8")

    home_dir = tmp_path / "home"
    desktop_dir = home_dir / "Desktop"
    desktop_dir.mkdir(parents=True)
    custom_content = "[Desktop Entry]\nType=Application\nName=PCSX2\nExec=/custom/pcsx2-qt --bigpicture\n"
    custom = desktop_dir / "pcsx2-qt.desktop"
    custom.write_text(custom_content, encoding="utf-8")

    script_src = (DOCKER_DIR / "root/defaults" / script_name).read_text(encoding="utf-8")
    adapted = script_src.replace("/defaults/desktop", str(defaults_dir)).replace(
        "exec sleep infinity", "exit 0"
    )
    runner = tmp_path / script_name
    runner.write_text(adapted, encoding="utf-8")

    env = {**os.environ, "HOME": str(home_dir)}
    result = subprocess.run(["bash", str(runner)], env=env, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert custom.read_text(encoding="utf-8") == custom_content


def test_pcsx2_stable_package_installed(station: Station) -> None:
    """Container has PPA pcsx2-stable 2.8.x and does not have Ubuntu's pcsx2 installed."""
    version = station.sh("dpkg-query -W -f='${Version}\\n' pcsx2-stable").strip()
    assert version.startswith("2.8."), f"expected pcsx2-stable 2.8.x, got {version!r}"

    ubuntu_pkg = station.exec("dpkg-query", "-W", "-f=${Status}\\n", "pcsx2", check=False)
    assert ubuntu_pkg.returncode != 0 or "install ok installed" not in ubuntu_pkg.stdout, (
        f"Ubuntu pcsx2 package is still installed: {ubuntu_pkg.stdout!r}"
    )


def test_pcsx2_binary_path(station: Station) -> None:
    """pcsx2-qt resolves to /usr/bin/pcsx2-qt and /usr/games/pcsx2-qt is absent."""
    resolved = station.sh("which pcsx2-qt").strip()
    assert resolved == "/usr/bin/pcsx2-qt", f"unexpected pcsx2-qt path: {resolved!r}"
    station.exec("test", "-x", "/usr/bin/pcsx2-qt")
    assert station.exec("test", "!", "-e", "/usr/games/pcsx2-qt", check=False).returncode == 0, (
        "/usr/games/pcsx2-qt should not exist"
    )


def test_pcsx2_binary_has_no_file_capabilities(station: Station) -> None:
    """/usr/bin/pcsx2-qt has no security.capability xattr so NET_ADMIN-less containers can exec it."""
    caps = station.sh("getcap /usr/bin/pcsx2-qt").strip()
    assert caps == "", f"unexpected file capabilities on /usr/bin/pcsx2-qt: {caps!r}"

    check_xattr = (
        "import errno, os, sys\n"
        "try:\n"
        "    val = os.getxattr('/usr/bin/pcsx2-qt', 'security.capability')\n"
        "except OSError as exc:\n"
        "    assert exc.errno == errno.ENODATA, f'unexpected errno {exc.errno}'\n"
        "    sys.exit(0)\n"
        "sys.exit(f'security.capability still present: {val!r}')\n"
    )
    station.exec("python3", "-c", check_xattr)


def test_pcsx2_patches_zip_installed_and_valid(station: Station) -> None:
    """/usr/share/PCSX2/resources/patches.zip is shipped by pcsx2-patches and passes broker validation."""
    patches_status = station.sh("dpkg-query -W -f='${Status}\\n' pcsx2-patches").strip()
    assert patches_status == "install ok installed", f"pcsx2-patches status: {patches_status!r}"
    station.exec("test", "-f", "/usr/share/PCSX2/resources/patches.zip")

    validate = (
        "from pathlib import Path; "
        "from webstation_broker.emulators import pcsx2; "
        "problem = pcsx2._patches_zip_problem(Path('/usr/share/PCSX2/resources/patches.zip')); "
        "assert problem is None, f'patches.zip invalid: {problem}'"
    )
    station.exec("python3", "-c", validate)


def test_pcsx2_patches_deb_cleaned_up(station: Station) -> None:
    """The temporary pcsx2-patches.deb installer file is removed in the build layer."""
    assert station.exec("test", "!", "-e", "/tmp/pcsx2-patches.deb", check=False).returncode == 0, (
        "/tmp/pcsx2-patches.deb was left in the image"
    )


def test_pcsx2_desktop_entry_and_icon_in_image(station: Station) -> None:
    """/defaults/desktop/pcsx2-qt.desktop points to /usr/bin/pcsx2-qt and a shipped icon asset."""
    lines = station.sh("cat /defaults/desktop/pcsx2-qt.desktop").splitlines()
    assert "Exec=/usr/bin/pcsx2-qt" in lines, lines

    icon_lines = [line.split("=", 1)[1].strip() for line in lines if line.startswith("Icon=")]
    assert len(icon_lines) == 1 and icon_lines[0], f"missing Icon= in pcsx2-qt.desktop: {lines}"
    icon_name = icon_lines[0]

    found = station.sh(
        f"find /usr/share/icons /usr/share/pixmaps -type f -name {shlex.quote(icon_name + '.*')} 2>/dev/null"
    ).splitlines()
    assert found, f"icon asset for Icon={icon_name} not found under /usr/share/icons or /usr/share/pixmaps"


@pytest.mark.parametrize("script_name", STARTWM_SCRIPTS)
def test_startwm_refreshes_stale_pcsx2_desktop_in_image(station: Station, script_name: str) -> None:
    """The shipped startwm scripts migrate a stale /usr/games/pcsx2-qt shortcut in-place as abc."""
    probe = f"""
set -euo pipefail
tmp_home=$(mktemp -d)
trap 'rm -rf "$tmp_home"' EXIT
mkdir -p "$tmp_home/Desktop"
cat > "$tmp_home/Desktop/pcsx2-qt.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=PCSX2
Exec=/usr/games/pcsx2-qt
Icon=pcsx2-qt
EOF
HOME="$tmp_home" bash -c "$(sed 's/^exec sleep infinity$/exit 0/' /defaults/{script_name})"
grep -qx 'Exec=/usr/bin/pcsx2-qt' "$tmp_home/Desktop/pcsx2-qt.desktop"
test -x "$tmp_home/Desktop/pcsx2-qt.desktop"
"""
    station.exec("s6-setuidgid", "abc", "bash", "-c", probe)
