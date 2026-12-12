"""The container boots, every service comes up, and the emulators are all there."""

from __future__ import annotations

import re
import shlex

import pytest
from conftest import Station

# Services the romm overlay and the selkies base must both bring up. If one of
# these is missing from s6's active list the desktop or the broker is not
# actually running, whatever the health endpoint says.
EXPECTED_SERVICES = {
    "init-romm-config",
    "svc-broker",
    "svc-nginx",
    "svc-selkies",
    "svc-shadps4-nofuse",
}

# Emulators the Dockerfile compiles or unpacks from an upstream "latest"
# release. Their versions must be recorded in the image, or the package hash
# in the tag would not move when they update.
EXPECTED_VERSION_ENTRIES = {
    "azahar",
    "cemu",
    "dolphin",
    "dosbox-staging",
    "duckstation",
    "eden",
    "es-de",
    "flips",
    "flycast",
    "freedoom",
    "gzdoom",
    "lichii",
    "melonds",
    "modrinth",
    "romm-broker",
    "rpcs3",
    "shadps4-pkg-extractor",
    "shadps4-qtlauncher",
    "xbased",
    "xemu",
    "xenia-edge",
}

# Where init-romm-config renders /defaults/default.conf.
NGINX_CONFIG = "/etc/nginx/sites-available/default"


def test_health(station: Station) -> None:
    with station.client() as c:
        r = c.get("/api/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_status_reports_no_session(station: Station) -> None:
    with station.client() as c:
        r = c.get("/api/session/status", headers=station.secret_headers)
    assert r.status_code == 200
    body = r.json()
    assert body["active"] is False
    assert body["last_exit"] is None


def test_all_services_active(station: Station) -> None:
    active = set(station.sh("s6-rc -a list").split())
    missing = EXPECTED_SERVICES - active
    assert not missing, f"services not active: {sorted(missing)}"


def test_broker_started_exactly_once(station: Station) -> None:
    """A second uvicorn start means svc-broker crashed and s6 restarted it."""
    starts = station.logs().count("Started server process")
    assert starts == 1, f"broker started {starts} times, expected once"


def test_desktop_launchers_resolve(station: Station) -> None:
    """Every .desktop shipped in /defaults must point at a binary that exists.

    This is the cheapest way to catch an upstream release that renamed or
    dropped its AppImage: the download step would still succeed on an empty
    or wrong file and the launcher would silently do nothing.
    """
    execs = station.sh(r"grep -h '^Exec=' /defaults/desktop/*.desktop | sed 's/^Exec=//'").splitlines()
    assert execs, "no launchers found under /defaults/desktop"
    missing = []
    for line in execs:
        words = shlex.split(line)
        # Skip an `env` prefix and its VAR=value assignments to get to the binary.
        if words and words[0] == "env":
            words = [w for w in words[1:] if "=" not in w]
        binary = words[0]
        r = station.exec("bash", "-lc", f"command -v {shlex.quote(binary)}", check=False)
        if r.returncode != 0:
            missing.append(binary)
    assert not missing, f"launcher binaries missing: {missing}"


def test_nginx_paths_exist(station: Station) -> None:
    """Every root and alias path in the rendered nginx config exists in the image."""
    conf = station.sh(f"cat {NGINX_CONFIG}")
    paths = [
        path.strip().strip("\"'") for path in re.findall(r"^\s*(?:root|alias)\s+([^;]+);", conf, re.MULTILINE)
    ]
    assert paths, "no root or alias found in the nginx config"
    missing = [path for path in paths if station.exec("test", "-e", path, check=False).returncode != 0]
    assert not missing, f"nginx config points at missing paths: {missing}"


def test_nginx_error_pages_have_location(station: Station) -> None:
    """Every error_page target in the rendered nginx config has a matching exact location block.

    An error_page URI with no matching location falls through to nginx's default root, so upstream
    errors surface as a 404.
    """
    conf = station.sh(f"cat {NGINX_CONFIG}")
    targets = re.findall(r"^\s*error_page\s+[\d\s]+?\s([^\s;]+)\s*;", conf, re.MULTILINE)
    assert targets, "no error_page found in the nginx config"
    unmatched = [
        target
        for target in targets
        if not re.search(rf"^\s*location\s+=\s*{re.escape(target)}\s*\{{", conf, re.MULTILINE)
    ]
    assert not unmatched, f"error_page targets without a matching location: {unmatched}"


def test_nginx_error_page_not_public(station: Station) -> None:
    """The 50x page is internal, so a direct request for it gets a 404."""
    with station.client() as c:
        r = c.get("/50x.html")
    assert r.status_code == 404


def test_opt_readable_by_abc(station: Station) -> None:
    """The broker launches emulators as abc, which must be able to reach them.

    Some AppImages extract with a 0700 root (xemu, xenia and shadPS4 did), which
    leaves the emulator behind a directory abc cannot enter.
    """
    blocked = station.sh(r"find /opt \( -type d ! -perm -o+rx \) -o \( -type f ! -perm -o+r \) | head -5")
    assert not blocked.strip(), f"not readable by abc: {blocked}"


def test_versions_manifest_complete(station: Station) -> None:
    r = station.exec("ls", "/usr/share/webstation/versions.d", check=False)
    if r.returncode != 0:
        pytest.skip("image predates the versions manifest")
    present = set(r.stdout.split())
    missing = EXPECTED_VERSION_ENTRIES - present
    assert not missing, f"versions manifest is missing: {sorted(missing)}"
    empty = [n for n in present if not station.sh(f"cat /usr/share/webstation/versions.d/{n}").strip()]
    assert not empty, f"versions manifest entries are empty: {empty}"


def test_build_version_file(station: Station) -> None:
    r = station.exec("cat", "/build_version", check=False)
    if r.returncode != 0:
        pytest.skip("image predates /build_version")
    assert re.search(r"romm-broker:\s+\S+", r.stdout), r.stdout


def test_selkies_framerate_default(station: Station) -> None:
    value = station.sh("cat /run/s6/container_environment/SELKIES_FRAMERATE").strip()
    assert value == "60,30-60", value


def test_broker_package_installed(station: Station) -> None:
    out = station.sh("pip show webstation-broker 2>/dev/null | awk '/^Version:/ {print $2}'")
    assert re.fullmatch(r"\d+\.\d+\.\d+", out.strip()), f"unexpected broker version {out!r}"


# Built in their own images and cached by upstream version (build.yml), so
# they can be older than the runtime image they are copied into. A library
# the base dropped or bumped a soname on shows up here, not at launch.
COMPILED_EMULATORS = ("/usr/local/bin/dolphin-emu", "/usr/bin/eden", "/usr/bin/Cemu")


@pytest.mark.parametrize("binary", COMPILED_EMULATORS)
def test_compiled_emulator_links(station: Station, binary: str) -> None:
    r = station.exec("ldd", binary, check=False)
    assert r.returncode == 0, f"ldd {binary} failed: {r.stdout}{r.stderr}"
    unresolved = [line.strip() for line in r.stdout.splitlines() if "not found" in line]
    assert not unresolved, f"{binary} has unresolved libraries: {unresolved}"


def test_lichii_installed(station: Station) -> None:
    """Lichii is unpacked under /opt/lichii, recorded, and links.

    The version entry is what moves package_versions.txt, and with it the
    published tag, when a new Lichii release lands. The wrapper only execs
    AppRun, so the binary behind it is checked with ldd instead of launched:
    the tarball bundles Qt and most libraries but takes libGL, libusb and
    glibc from the base image.
    """
    version = station.sh("cat /usr/share/webstation/versions.d/lichii").strip()
    assert re.fullmatch(r"[A-Za-z0-9._-]+ sha256:[0-9a-f]{64}", version), version
    assert "/opt/lichii/AppRun" in station.sh("cat /usr/bin/lichii")
    station.exec("test", "-x", "/usr/bin/lichii")
    station.exec("test", "-x", "/opt/lichii/AppRun")
    r = station.exec("ldd", "/opt/lichii/usr/bin/lichii", check=False)
    assert r.returncode == 0, f"ldd lichii failed: {r.stdout}{r.stderr}"
    unresolved = [line.strip() for line in r.stdout.splitlines() if "not found" in line]
    assert not unresolved, f"lichii has unresolved libraries: {unresolved}"


def test_xbased_installed(station: Station) -> None:
    """xbased is the pinned AppImage, extracted under /opt/xbased.

    The manifest entry carries the pinned digest, so a bump that forgot one of
    the two ARGs shows up here. AppRun is a shell wrapper; the binary behind it
    is checked with ldd instead of launched.
    """
    version = station.sh("cat /usr/share/webstation/versions.d/xbased").strip()
    assert re.fullmatch(r"v\d+\.\d+\.\d+ sha256:[0-9a-f]{64}", version), version
    assert station.sh("readlink /usr/bin/xbased").strip() == "/opt/xbased/AppRun"
    station.exec("test", "-x", "/usr/bin/xbased")
    station.exec("test", "-x", "/opt/xbased/AppRun")
    station.exec("test", "-x", "/opt/xbased/usr/bin/xbased")
    r = station.exec("ldd", "/opt/xbased/usr/bin/xbased", check=False)
    assert r.returncode == 0, f"ldd xbased failed: {r.stdout}{r.stderr}"
    unresolved = [line.strip() for line in r.stdout.splitlines() if "not found" in line]
    assert not unresolved, f"xbased has unresolved libraries: {unresolved}"
