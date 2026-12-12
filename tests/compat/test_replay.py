"""Replay what each released RomM sends the broker, and check the reply it reads.

Every file under `fixtures/romm-<version>/` is one call that RomM release
makes, recorded from its source: the request as it builds it, the statuses it
handles and the reply keys it reads, with their types. A failure here means a
RomM already in the field would break against this broker. Fix the broker, or
gate the new behaviour through `compat.FEATURES`; never edit the recording.
"""

import io
import json
import zipfile
from pathlib import Path
from typing import Any, Optional

import httpx
import pytest
from fastapi.testclient import TestClient

from webstation_broker import emulators, settings
from webstation_broker.emulators import pcsx2

from ..conftest import PREFIX, FakeEmulator

FIXTURES = Path(__file__).parent / "fixtures"
"""One directory per RomM release, one JSON file per recorded call."""

CASES = sorted(FIXTURES.glob("romm-*/*.json"))
"""Every recorded call of every release."""

SECRET = "s3cret"
"""The broker secret the replayed RomM is configured with."""

PNG = b"\x89PNG\r\n\x1a\n"
"""The signature RomM checks a state screenshot for."""

_TYPES: dict[str, type] = {"str": str, "int": int, "bool": bool, "list": list, "dict": dict}
"""The JSON types a recording names, as Python sees them."""

_FRAMELESS = {"11-state-screenshot-get"}
"""Calls the test world answers 404 to, because the frame capture is stubbed out."""

_RELIED_ON: dict[str, dict[str, Any]] = {
    "06-activate": {"url": str},
    "07-status": {"extraction_phase": None},
    "15-exit": {"state_saved": True, "state_slot": int},
    "19-activate-desktop": {"url": str},
    "20-exit-no-save": {"state_saved": False},
}
"""What a call's reply has to carry here for the player's flow to work.

A recording marks a key optional when RomM survives its absence, which lets an
empty reply through. In this test's world each of these is known: a type means
a value of that type, anything else is the exact value.
"""


def _zip(members: dict[str, bytes]) -> bytes:
    """Build a zip archive in memory.

    Args:
        members: Member name mapped to its content.

    Returns:
        The archive bytes.
    """
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in members.items():
            zf.writestr(name, content)
    return buf.getvalue()


def _fill(value: Any, world: dict[str, Any]) -> Any:
    """Swap a recording's `{placeholder}` strings for this run's values.

    Args:
        value: Any part of a recording.
        world: Placeholder name mapped to its value.

    Returns:
        The same structure with each whole-string placeholder replaced.
    """
    if isinstance(value, dict):
        return {k: _fill(v, world) for k, v in value.items()}
    if isinstance(value, list):
        return [_fill(v, world) for v in value]
    if isinstance(value, str) and value.startswith("{") and value.endswith("}"):
        return world[value[1:-1]]
    return value


def _send(client: TestClient, call: dict[str, Any], world: dict[str, Any]) -> httpx.Response:
    """Send one recorded call as RomM would.

    Args:
        client: The broker under test.
        call: The recording.
        world: Placeholder values for this run.

    Returns:
        The broker's reply.
    """
    headers = {
        k: _fill(v, world) for k, v in call.get("headers", {}).items() if k != "Content-Length"
    }
    body = call.get("body")
    return client.request(
        call["method"],
        world.get("path", call["path"]),
        headers=headers,
        params=call.get("query"),
        json=_fill(call["json"], world) if "json" in call else None,
        content=_fill(body["bytes"], world) if body else None,
    )


def _is(value: Any, spec: str) -> bool:
    """Check a reply value against the type a recording names.

    Args:
        value: The value the broker sent, or None when the key is absent.
        spec: A type name, with a trailing `?` when RomM copes without it.

    Returns:
        Whether RomM would read the value as it expects.
    """
    if spec.endswith("?") and value is None:
        return True
    kind = _TYPES[spec.rstrip("?")]
    if kind is int and isinstance(value, bool):
        return False
    return isinstance(value, kind)


def _dig(body: dict[str, Any], dotted: str) -> list[Any]:
    """Collect the values a `list[].key` path names.

    Args:
        body: The reply.
        dotted: A path such as `exports[].name`.

    Returns:
        The named key of every item in the list, None where an item lacks it.
    """
    outer, inner = dotted.split("[].")
    return [item.get(inner) for item in body.get(outer) or []]


@pytest.fixture
def romm_client(
    secret_client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> TestClient:
    """Serve the broker as a deployment a released RomM talks to.

    The secret is on, the prefix is the default RomM assumes, and PCSX2's card
    lives in tmp_path so the whole-card routes run for real.

    Args:
        secret_client: The running client, demanding `X-Broker-Secret`.
        monkeypatch: Pytest's attribute patcher, undone when the test ends.
        tmp_path: The per-test temporary directory.

    Returns:
        The same client.
    """
    assert settings.BROKER_SECRET == SECRET
    monkeypatch.setattr(pcsx2, "DATA_DIR", tmp_path / "pcsx2")
    monkeypatch.setattr(pcsx2, "MEMCARD_DIR", tmp_path / "pcsx2" / "memcards")
    monkeypatch.setattr(pcsx2.Pcsx2, "save_root", tmp_path / "pcsx2")
    return secret_client


@pytest.fixture
def launched(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[FakeEmulator]:
    """Stand a recording emulator in for the ones RomM names on activate.

    Only the process is faked. The request still names `retroarch` or
    `desktop`, and the broker still runs its whole launch path for it.

    Args:
        monkeypatch: Pytest's attribute patcher, undone when the test ends.
        tmp_path: The per-test temporary directory.

    Returns:
        Every instance the registry builds, in order.
    """
    built: list[FakeEmulator] = []
    root = tmp_path / "fakeconfig"
    (root / "saves").mkdir(parents=True)
    (root / "states").mkdir(parents=True)

    class Game(FakeEmulator):
        """A recording emulator rooted in tmp_path."""

        save_root = root
        save_subtrees = ("saves", "states")
        state_subtrees = ("states",)

        def __init__(self) -> None:
            """Build the fake and note it."""
            super().__init__()
            self.state_file = root / "states" / "Super Mario World.state"
            built.append(self)

    class Desktop(Game):
        """The same fake for a session that boots no ROM."""

        requires_rom = False

    monkeypatch.setitem(emulators.REGISTRY, "retroarch", Game)
    monkeypatch.setitem(emulators.REGISTRY, "desktop", Desktop)
    return built


def _world(call: dict[str, Any], broker_dirs: dict[str, Path]) -> dict[str, Any]:
    """Lay down what a recorded call needs to find, and name its placeholders.

    Args:
        call: The recording about to be replayed.
        broker_dirs: The redirected ROM root and archive directories.

    Returns:
        Placeholder name mapped to this run's value.
    """
    rom = broker_dirs["roms"] / "snes" / "Super Mario World.sfc"
    rom.parent.mkdir(parents=True, exist_ok=True)
    rom.write_bytes(b"rom")
    if call["method"] == "GET" and call["path"].endswith("/memory-card"):
        save = pcsx2.MEMCARD_DIR / pcsx2.SLOT1_CARD_NAME / "BASLUS-00000" / "save"
        save.parent.mkdir(parents=True)
        save.write_bytes(b"save")
    return {
        "secret": SECRET,
        "rom_path": str(rom),
        "core": "snes9x",
        "state_file": b"state",
        "memory_card_zip": _zip({"BASLUS-00000/save": b"save"}),
        "save_archive_zip": _zip({"saves/Super Mario World.srm": b"save"}),
    }


def _in_session(
    client: TestClient, path: Path, world: dict[str, Any], launched: list[FakeEmulator]
) -> None:
    """Bring up the game session a recorded mid-session call runs inside.

    Args:
        client: The broker under test.
        path: The recording about to be replayed; its release's own activate is used.
        world: Placeholder values for this run.
        launched: The emulators the registry built.
    """
    activate = json.loads((path.parent / "06-activate.json").read_text())
    assert _send(client, activate, world).status_code == 200
    state: Optional[Path] = launched[-1].state_file
    assert state is not None
    if path.stem != "12-state-file-put":
        state.write_bytes(b"state")


def _listed_export(client: TestClient, call: dict[str, Any], broker_dirs: dict[str, Path]) -> str:
    """Leave an archive behind as an exit would, and find it the way RomM does.

    Args:
        client: The broker under test.
        call: The recording, whose path names an illustrative archive.
        broker_dirs: The redirected ROM root and archive directories.

    Returns:
        The recorded path with the archive name the exports listing answered.
    """
    (broker_dirs["exports"] / "0123456789abcdef-1700000000.zip").write_bytes(
        _zip({"saves/Super Mario World.srm": b"save"})
    )
    listing = client.get(
        f"{PREFIX}/api/session/exports", headers={"X-Broker-Secret": SECRET}
    ).json()
    name = listing["exports"][0]["name"]
    return call["path"].rsplit("/", 1)[0] + "/" + name


@pytest.mark.parametrize("path", CASES, ids=lambda p: f"{p.parent.name}/{p.stem}")
def test_a_released_romm_still_gets_the_reply_it_reads(
    path: Path,
    romm_client: TestClient,
    broker_dirs: dict[str, Path],
    launched: list[FakeEmulator],
) -> None:
    """Each call a released RomM makes is accepted, and answered with what that RomM reads."""
    call = json.loads(path.read_text())
    world = _world(call, broker_dirs)
    if call["needs_session"]:
        _in_session(romm_client, path, world, launched)
    if "/exports/" in call["path"]:
        world["path"] = _listed_export(romm_client, call, broker_dirs)

    response = _send(romm_client, call, world)

    assert response.status_code in call["accepts_status"], response.text
    if path.stem not in _FRAMELESS:
        # The world above holds everything the call asks for, so the answer
        # RomM merely tolerates (a 404 for "nothing there") would hide a break.
        assert response.status_code == 200, response.text
    if response.status_code != 200:
        return
    for header, spec in call.get("reads_headers", {}).items():
        assert _is(response.headers.get(header), spec), header
    if "response_body" in call:
        assert response.content
        if "PNG" in call["response_body"]:
            assert response.content.startswith(PNG)
        if "zip" in call["response_body"]:
            assert zipfile.is_zipfile(io.BytesIO(response.content))
        return
    body = response.json()
    for key, spec in call.get("reads", {}).items():
        assert _is(body.get(key), spec), (key, body.get(key))
    for dotted, spec in call.get("reads_nested", {}).items():
        assert all(_is(value, spec) for value in _dig(body, dotted)), dotted
    for key, value in call.get("expect_values", {}).items():
        assert body[key] == value
    for key, want in _RELIED_ON.get(path.stem, {}).items():
        assert key in body, key
        if isinstance(want, type):
            assert isinstance(body[key], want), (key, body[key])
        else:
            assert body[key] == want, (key, body[key])


def test_every_supported_release_has_recordings() -> None:
    """The replay has something to replay, for both releases the broker supports."""
    assert {p.parent.name for p in CASES} >= {"romm-5.4.0", "romm-5.4.1"}
