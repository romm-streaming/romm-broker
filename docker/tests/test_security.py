"""Basic security posture of a running container.

Nothing in here is a vulnerability scan; that runs separately against the
SBOM. These are the invariants a broken build or a bad default would violate.
"""

from __future__ import annotations

import time
import uuid

import pytest

from conftest import STARTUP_TIMEOUT, Station, start_container, stop_container, wait_for_health

# selkies 2.3.0 runs the window manager in process, so there is no separate WM
# to check; pulseaudio is the copy bundled with selkies. selkies-desktop only
# runs while a desktop session is active, so it is not listed.
UNPRIVILEGED_PROCESSES = {"webstation-brok", "selkies", "pulseaudio"}
LOOPBACK_ONLY_PORTS = {8000, 8082}
PUBLIC_PORTS = {3000, 3001}


def test_services_run_as_abc(station: Station) -> None:
    rows = station.sh("ps -eo user:20,comm --no-headers").splitlines()
    owners: dict[str, set[str]] = {}
    for row in rows:
        parts = row.split(None, 1)
        if len(parts) == 2:
            owners.setdefault(parts[1].strip(), set()).add(parts[0])
    for proc in UNPRIVILEGED_PROCESSES:
        assert proc in owners, f"{proc} is not running"
        assert owners[proc] == {"abc"}, f"{proc} runs as {owners[proc]}, expected abc"


def test_internal_ports_bound_to_loopback(station: Station) -> None:
    rows = station.sh("ss -ltnH").splitlines()
    wildcard_ports = set()
    seen = set()
    for row in rows:
        local = row.split()[3]
        host, _, port = local.rpartition(":")
        port = int(port)
        seen.add(port)
        if host in ("0.0.0.0", "*", "[::]", "::"):
            wildcard_ports.add(port)
    assert LOOPBACK_ONLY_PORTS <= seen, f"expected internal listeners missing: {LOOPBACK_ONLY_PORTS - seen}"
    assert not (wildcard_ports & LOOPBACK_ONLY_PORTS), (
        f"internal ports bound to all interfaces: {sorted(wildcard_ports & LOOPBACK_ONLY_PORTS)}"
    )
    assert wildcard_ports <= PUBLIC_PORTS, (
        f"unexpected public listeners: {sorted(wildcard_ports - PUBLIC_PORTS)}"
    )


def test_dev_mode_is_off(station: Station) -> None:
    r = station.exec("test", "-e", "/run/s6/container_environment/BROKER_DEV_MODE", check=False)
    assert r.returncode != 0, "BROKER_DEV_MODE is set in the container environment"
    assert "dev mode" not in station.logs().lower()


def test_master_token_not_exposed(station: Station) -> None:
    token = station.sh("cat /run/s6/container_environment/SELKIES_MASTER_TOKEN").strip()
    assert len(token) >= 32, "master token missing or too short"
    with station.client() as c:
        bodies = [
            c.get("/").text,
            c.get("/stream/").text,
            c.get("/api/health").text,
            c.get("/openapi.json").text,
            c.get("/api/session/status", headers=station.secret_headers).text,
        ]
    assert not any(token in b for b in bodies), "SELKIES_MASTER_TOKEN appears in an HTTP response"


def test_broker_secret_not_in_logs(station: Station) -> None:
    assert station.secret not in station.logs(), "BROKER_SECRET is printed in the container log"


@pytest.mark.slow
def test_refuses_to_start_without_secret(image: str) -> None:
    """Without BROKER_SECRET the broker must refuse rather than start open."""
    st = start_container(image, secret=None, name=f"webstation-ci-nosecret-{uuid.uuid4().hex[:8]}")
    try:
        deadline = time.monotonic() + 180
        refused = False
        while time.monotonic() < deadline:
            log = st.logs()
            if "BROKER_SECRET" in log:
                refused = True
                break
            time.sleep(3)
        assert refused, f"broker never complained about a missing BROKER_SECRET\n{st.logs()[-3000:]}"
        assert not st.health_ok(), "broker answered health with no BROKER_SECRET set"
    finally:
        stop_container(st, "container-nosecret.log")


def _frame_ancestors(station: Station) -> str:
    """The frame-ancestors directive on the stream page selkies serves.

    Broker health does not prove selkies is listening yet, so a non-200 is retried briefly.
    """
    deadline = time.monotonic() + 30
    with station.client() as c:
        r = c.get("/stream/")
        while r.status_code != 200 and time.monotonic() < deadline:
            time.sleep(2)
            r = c.get("/stream/")
    assert r.status_code == 200, f"stream page: {r.status_code} {r.text[:200]}"
    policy = r.headers.get("content-security-policy", "")
    found = [d.strip() for d in policy.split(";") if d.strip().startswith("frame-ancestors")]
    assert found, f"stream page has no frame-ancestors: {policy!r}"
    return found[0]


def test_stream_page_frameable_by_default(station: Station) -> None:
    """RomM -> room -> stream: with no room policy any page may frame the stream, like the room."""
    assert _frame_ancestors(station) == "frame-ancestors *"


# (env handed to the container, expected directive on the stream page)
FRAME_POLICIES = {
    "broker-ancestors": (
        {"BROKER_FRAME_ANCESTORS": "https://romm.example"},
        "frame-ancestors 'self' https://romm.example",
    ),
    "blank-broker": (
        {"BROKER_FRAME_ANCESTORS": "  "},
        "frame-ancestors *",
    ),
    "user-wins": (
        {
            "BROKER_FRAME_ANCESTORS": "https://romm.example",
            "SELKIES_FRAME_ANCESTORS": "https://portal.example",
        },
        "frame-ancestors https://portal.example",
    ),
}


@pytest.mark.slow
@pytest.mark.parametrize("case", list(FRAME_POLICIES))
def test_stream_page_frame_ancestors_follow_env(image: str, case: str) -> None:
    """The room's BROKER_FRAME_ANCESTORS carries to the stream (blank counts as unset); the user's wins."""
    env, expected = FRAME_POLICIES[case]
    st = start_container(
        image,
        secret="ci-secret",
        name=f"webstation-ci-frame-{case}-{uuid.uuid4().hex[:8]}",
        extra_env=env,
    )
    try:
        wait_for_health(st, STARTUP_TIMEOUT)
        assert _frame_ancestors(st) == expected
    finally:
        stop_container(st, f"container-frame-{case}.log")
