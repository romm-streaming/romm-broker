"""In-session game swap: the room/game split, swap-out, swap-in and the swap timeout.

Covers the broker half of an in-session game swap: a room keeps its seats,
invites and stream tokens across games, the swap-out saves before anything is
stopped, and every other lifecycle route is refused while the room is between
two games.
"""

import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Optional

import httpx
import pytest
from fastapi.testclient import TestClient

from webstation_broker import api, callback, emulators, selkies, session, settings
from webstation_broker.emulators import REGISTRY
from webstation_broker.emulators.base import Emulator, EmulatorNotInstalledError
from webstation_broker.emulators.pcsx2 import Pcsx2
from webstation_broker.emulators.retroarch import Retroarch

from .conftest import PREFIX, FakeEmulator

API = f"{PREFIX}/api"


@pytest.fixture(autouse=True)
def swappable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the fake emulator take part in a game swap and skip the token-clear grace.

    Args:
        monkeypatch: Pytest's attribute patcher, undone when the test ends.
    """
    monkeypatch.setattr(FakeEmulator, "supports_game_swap", True)
    monkeypatch.setattr(api, "TOKEN_CLEAR_GRACE_SECONDS", 0.0)


@pytest.fixture(autouse=True)
def no_leftover_timer() -> Iterator[None]:
    """Cancel a swap timeout a test left armed, so it never fires into the next test.

    Yields:
        Nothing; the test runs before the cleanup.
    """
    yield
    api._cancel_swap_timeout()


@pytest.fixture
def broadcasts(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Record every room broadcast instead of fanning it out.

    Args:
        monkeypatch: Pytest's attribute patcher, undone when the test ends.

    Returns:
        The list each broadcast payload is appended to.
    """
    sent: list[dict[str, Any]] = []

    async def _record(payload: dict[str, Any]) -> None:
        """Keep the payload."""
        sent.append(payload)

    monkeypatch.setattr(session, "broadcast_to_room", _record)
    return sent


def _rom(broker_dirs: dict[str, Path], name: str) -> Path:
    """Write a placeholder ROM into the redirected library.

    Args:
        broker_dirs: The redirected ROM root and archive directories.
        name: File name to create under the ROM root.

    Returns:
        The path of the written ROM.
    """
    rom = broker_dirs["roms"] / name
    rom.write_bytes(b"iso")
    return rom


def _game(broker_dirs: dict[str, Path], rom_id: int, name: str) -> dict[str, Any]:
    """Build the game half of a launch body for the fake emulator.

    Args:
        broker_dirs: The redirected ROM root and archive directories.
        rom_id: The rom's RomM id.
        name: The rom's display name, also its file stem.

    Returns:
        A `GameIn`-shaped body.
    """
    return {
        "emulator": "fake",
        "rom": {"id": rom_id, "name": name, "platform": "ps2", "path": str(_rom(broker_dirs, f"{name}.iso"))},
    }


def _activate(client: TestClient, broker_dirs: dict[str, Path]) -> httpx.Response:
    """Open room `room-1` playing game A.

    Args:
        client: The client to send the request through.
        broker_dirs: The redirected ROM root and archive directories.

    Returns:
        The activate response.
    """
    body = {
        "session_id": "room-1",
        "user": {"id": 1, "username": "ana", "display_name": "Ana"},
        "multiplayer": True,
        **_game(broker_dirs, 5, "GameA"),
    }
    response = client.post(f"{API}/session/activate", json=body)
    assert response.status_code == 200, response.text
    return response


def _swap_out(client: TestClient, slot: int = 0) -> httpx.Response:
    """Swap the room's game out.

    Args:
        client: The client to send the request through.
        slot: The state slot to save into.

    Returns:
        The swap-out response.
    """
    return client.post(f"{API}/session/swap-out", params={"slot": slot})


def _sess() -> dict[str, Any]:
    """Return the active session, failing the test when there is none.

    Returns:
        `session.SESSION`, narrowed to a dict.
    """
    sess = session.SESSION
    assert sess is not None
    return sess


def _last_exit() -> dict[str, Any]:
    """Return the retired game, failing the test when there is none.

    Returns:
        `session.LAST_EXIT`, narrowed to a dict.
    """
    last = session.LAST_EXIT
    assert last is not None
    return last


def _last_outcome() -> dict[str, Any]:
    """Return the last exit's outcome, failing the test when there is none.

    Returns:
        `session.LAST_OUTCOME`, narrowed to a dict.
    """
    outcome = session.LAST_OUTCOME
    assert outcome is not None
    return outcome


def _room_snapshot() -> dict[str, Any]:
    """Copy the room fields a swap must keep.

    Returns:
        The controller token, invites, viewers and slots of the active room.
    """
    sess = _sess()
    return {
        "id": sess["id"],
        "controller_token": sess["controller_token"],
        "controller_public_id": sess["controller_public_id"],
        "invites": dict(sess["invites"]),
        "viewers": [dict(v) for v in sess["viewers"]],
        "controller_slot": sess["controller_slot"],
        "created_at": sess["created_at"],
    }


def _swap_messages(sent: list[dict[str, Any]]) -> list[tuple[str, Optional[str], bool]]:
    """Pull the `game_swap` steps out of the recorded broadcasts.

    Args:
        sent: The recorded broadcast payloads.

    Returns:
        `(phase, rom_name, game_running)` for each `game_swap` message, in order.
    """
    return [(m["phase"], m["rom_name"], m["game_running"]) for m in sent if m.get("type") == "game_swap"]


# ── the room/game split ───────────────────────────────────────────────


def test_a_new_session_holds_its_game_under_game_and_names_it_after_the_room() -> None:
    """The first game's `game_id` is the room id."""
    sess = session.new_session(
        {"session_id": "room-1", "emulator": "fake", "rom": {"id": 5, "name": "A"}},
        FakeEmulator(),
        "/r/A.iso",
    )

    assert sess["phase"] == session.PHASE_PLAYING
    assert sess["game"]["game_id"] == "room-1"
    assert sess["game"]["rom"] == {"id": 5, "name": "A"}
    assert sess["game"]["rom_file"] == "/r/A.iso"
    for moved in ("emulator", "rom", "rom_file", "save", "callback", "save_baseline", "emulator_obj"):
        assert moved not in sess


def test_each_swapped_in_game_gets_its_own_id_in_the_same_room() -> None:
    """Every later game is `<room>-g<n>`, and the room id does not move."""
    session.new_session({"session_id": "room-1", "emulator": "fake"}, FakeEmulator(), None)
    session.retire_game()
    second = session.new_game({"emulator": "fake"}, FakeEmulator(), None)
    session.retire_game()
    third = session.new_game({"emulator": "fake"}, FakeEmulator(), None)

    assert (second["game_id"], third["game_id"]) == ("room-1-g1", "room-1-g2")
    assert _sess()["id"] == "room-1"


def test_retiring_a_game_keeps_the_room_and_the_state_reader() -> None:
    """The ended game's emulator stays readable under its game id, and the room stays up."""
    emulator = FakeEmulator()
    session.new_session({"session_id": "room-1", "emulator": "fake", "rom": {"id": 5}}, emulator, None)

    session.retire_game()

    assert session.SESSION is not None and _sess()["game"] is None
    assert session.LAST_EXIT == {"id": "room-1", "rom": {"id": 5}, "emulator_obj": emulator}
    assert session.current_game() is None


# ── swap-out ──────────────────────────────────────────────────────────


def test_swap_out_saves_first_then_ends_the_game_and_keeps_the_room(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    broadcasts: list[dict[str, Any]],
) -> None:
    """The state is taken with the game running, the game is stopped, and the room waits."""
    _activate(client, broker_dirs)
    emulator = fake_emulator[0]
    state = broker_dirs["roms"].parent / "slot.state"
    state.write_bytes(b"state")
    emulator.state_file = state

    response = _swap_out(client, slot=2)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "swapped_out"
    assert body["phase"] == "swapping"
    assert body["session_id"] == "room-1"
    assert body["game_id"] == "room-1"
    assert body["state_saved"] is True
    assert body["state_file"]["path"] == str(state)
    # Saved over the save route with the emulator up, then stopped without a second save.
    assert emulator.saved_slots == [2]
    assert emulator.exit_slots == [None]
    assert emulator.running is False
    assert _sess()["phase"] == session.PHASE_SWAPPING
    assert _sess()["game"] is None
    assert _last_exit()["emulator_obj"] is emulator
    assert _swap_messages(broadcasts)[0] == ("saving", "GameA", False)


def test_a_state_that_does_not_save_aborts_the_swap_with_the_game_running(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    broadcasts: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed save is a 502 and nothing is stopped, dumped or retired."""
    _activate(client, broker_dirs)
    emulator = fake_emulator[0]
    monkeypatch.setattr(emulator, "save_state", lambda slot: False)
    before = _room_snapshot()
    game_before = _sess()["game"]

    response = _swap_out(client)

    assert response.status_code == 502
    assert "keeps running" in response.json()["detail"]
    assert emulator.running is True
    assert emulator.exit_slots == []
    assert _sess()["phase"] == session.PHASE_PLAYING
    assert _sess()["game"] is game_before
    assert _room_snapshot() == before
    assert session.LAST_OUTCOME is None
    assert _swap_messages(broadcasts) == [("saving", "GameA", False), ("failed", "GameA", True)]


def test_a_state_save_that_raises_also_aborts_the_swap(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An emulator that throws on the save is treated like one that refused it."""
    _activate(client, broker_dirs)

    def _boom(slot: int) -> bool:
        """Fail the save loudly."""
        raise RuntimeError("pine went away")

    monkeypatch.setattr(fake_emulator[0], "save_state", _boom)

    assert _swap_out(client).status_code == 502
    assert fake_emulator[0].running is True


def test_a_state_that_saves_no_file_aborts_the_swap(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """A confirmed save with no state file behind it is not a save to swap on."""
    _activate(client, broker_dirs)
    fake_emulator[0].state_file = None

    assert _swap_out(client).status_code == 502
    assert fake_emulator[0].running is True


def test_swap_out_refuses_an_emulator_that_cannot_swap_games(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An emulator with the swap flag off is a 400 before anything is touched."""
    monkeypatch.setattr(FakeEmulator, "supports_game_swap", False)
    _activate(client, broker_dirs)

    response = _swap_out(client)

    assert response.status_code == 400
    assert "cannot swap games" in response.json()["detail"]
    assert fake_emulator[0].saved_slots == []


def test_swap_out_refuses_an_emulator_without_save_states(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The swap flag only counts with save states, since the swap-out has to save one."""
    monkeypatch.setattr(FakeEmulator, "supports_states", False)
    _activate(client, broker_dirs)

    assert _swap_out(client).status_code == 400


def test_swap_out_without_a_session_is_a_409(client: TestClient) -> None:
    """There is nothing to swap out."""
    assert _swap_out(client).status_code == 409


def test_swap_out_uploads_the_archive_under_the_outgoing_game(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The archive and the callback carry A's rom and game id, not whatever comes next."""
    monkeypatch.setattr(settings, "DEV_MODE", False)
    pushed: list[tuple[str, dict[str, Any]]] = []

    async def _push(cb: Any, zip_bytes: bytes, name: str, sess: dict[str, Any]) -> dict[str, Any]:
        """Record the push and accept it."""
        pushed.append((name, sess))
        return {"mode": "uploaded", "ok": True, "url": "x"}

    monkeypatch.setattr(callback, "push_save_archive", _push)
    _activate(client, broker_dirs)
    fake_emulator[0].state_file = broker_dirs["roms"].parent / "slot.state"
    fake_emulator[0].state_file.write_bytes(b"s")
    (fake_emulator[0].save_root / "saves" / "a.srm").write_bytes(b"a")

    assert _swap_out(client).status_code == 200

    [(name, sent)] = pushed
    assert name.startswith("room-1-")
    assert sent["id"] == "room-1"
    assert sent["room_id"] == "room-1"
    assert sent["rom"]["id"] == 5
    assert _last_outcome()["game_id"] == "room-1"


# ── while swapping ────────────────────────────────────────────────────


@pytest.fixture
def swapping(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> TestClient:
    """Leave room `room-1` between game A and the next one.

    Args:
        client: The app client.
        broker_dirs: The redirected ROM root and archive directories.
        fake_emulator: The fake emulator registry list.

    Returns:
        The client, with the room in the swapping phase.
    """
    _activate(client, broker_dirs)
    fake_emulator[0].state_file = broker_dirs["roms"].parent / "slot.state"
    fake_emulator[0].state_file.write_bytes(b"state")
    assert _swap_out(client).status_code == 200
    return client


@pytest.mark.parametrize(
    ("method", "path", "kwargs"),
    [
        ("post", "/session/swap-out", {}),
        ("post", "/session/save-state", {"json": {"slot": 0}}),
        ("post", "/session/load-state", {"json": {"slot": 0}}),
        ("post", "/session/swap-disc", {"json": {"path": "/nope.iso"}}),
        ("post", "/session/menu", {}),
        ("put", "/session/state-file", {"params": {"filename": "x"}, "content": b"x"}),
        ("post", "/retroarch/reset-options", {}),
    ],
    ids=["second swap-out", "save-state", "load-state", "swap-disc", "menu", "state push", "reset-options"],
)
def test_game_routes_are_refused_while_swapping(
    swapping: TestClient, method: str, path: str, kwargs: dict[str, Any]
) -> None:
    """Nothing can act on a game that is not there, and a second swap-out cannot start."""
    response = getattr(swapping, method)(f"{API}{path}", **kwargs)

    assert response.status_code == 409
    assert response.json()["detail"] == "a game swap is in progress"


def test_activate_is_refused_while_swapping(
    swapping: TestClient, broker_dirs: dict[str, Path]
) -> None:
    """A swap in progress is still an active session; activate cannot open another room over it."""
    response = swapping.post(
        f"{API}/session/activate", json={"session_id": "room-2", **_game(broker_dirs, 6, "GameB")}
    )

    assert response.status_code == 409
    assert "swap" in response.json()["detail"]
    assert _sess()["id"] == "room-1"


def test_the_swapped_out_state_stays_readable_for_romm_to_pull(swapping: TestClient) -> None:
    """RomM files A's state from the retired game before it swaps B in."""
    response = swapping.get(f"{API}/session/state-file")

    assert response.status_code == 200
    assert response.content == b"state"


def test_memory_card_routes_are_open_between_games(
    swapping: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RomM evacuates A's card and lays down B's while nothing is running."""
    calls: list[str] = []
    monkeypatch.setattr(api, "_memory_card", lambda name, platform: (Path("/nope"), None, None))
    monkeypatch.setattr(api.memcard, "build_archive", lambda card, marker: calls.append("capture"))

    response = swapping.get(f"{API}/session/memory-card", params={"emulator": "fake"})

    assert calls == ["capture"]
    # build_archive answered None, which is the broker's empty-slot answer.
    assert response.status_code == 404


@pytest.mark.parametrize("method", ["get", "put"])
def test_memory_card_routes_refuse_an_emulator_that_outlived_its_stop(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
    method: str,
) -> None:
    """A swapped-out emulator still holding the card keeps the card routes shut."""
    _activate(client, broker_dirs)
    emulator = fake_emulator[0]
    emulator.state_file = broker_dirs["roms"].parent / "slot.state"
    emulator.state_file.write_bytes(b"state")
    # The process ignores every stop, so _confirm_stopped gives up on it.
    monkeypatch.setattr(emulator, "stop", lambda: None)
    monkeypatch.setattr(emulator, "save_and_exit", lambda slot: {"state_saved": False})
    calls: list[str] = []
    monkeypatch.setattr(api, "_memory_card", lambda name, platform: (Path("/nope"), None, None))
    monkeypatch.setattr(api.memcard, "build_archive", lambda card, marker: calls.append("capture"))
    monkeypatch.setattr(
        api.memcard, "replace", lambda card, content, marker, arrange: calls.append("replace")
    )

    assert _swap_out(client).status_code == 200
    assert emulator.running is True
    params = {"emulator": "fake"}
    if method == "get":
        response = client.get(f"{API}/session/memory-card", params=params)
    else:
        response = client.put(f"{API}/session/memory-card", params=params, content=b"card")

    assert response.status_code == 409
    assert "still running" in response.json()["detail"]
    assert calls == []


def test_status_reports_the_swapping_phase_with_no_game(swapping: TestClient) -> None:
    """RomM can tell the room is waiting, and that nothing is running."""
    body = swapping.get(f"{API}/session/status").json()

    assert body["active"] is True
    assert body["session_id"] == "room-1"
    assert body["phase"] == "swapping"
    assert body["game_id"] is None
    assert body["rom"] is None
    assert body["emulator_alive"] is False
    assert body["supports_game_swap"] is False
    assert body["last_exit"]["game_id"] == "room-1"


def test_exit_while_swapping_ends_the_room_with_nothing_to_save(
    swapping: TestClient, fake_emulator: list[FakeEmulator], broadcasts: list[dict[str, Any]]
) -> None:
    """An exit between games has no game to save; it just ends the room."""
    exits_before = list(fake_emulator[0].exit_slots)

    response = swapping.post(f"{API}/session/exit")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "exited"
    assert body["rom"] is None
    assert body["upload"]["mode"] == "skipped"
    assert body["selkies_tokens_cleared"] is True
    assert fake_emulator[0].exit_slots == exits_before
    assert session.SESSION is None
    assert {"type": "session_ended"} in broadcasts
    last = swapping.get(f"{API}/session/status").json()["last_exit"]
    assert (last["session_id"], last["game_id"], last["state_saved"]) == ("room-1", "room-1", True)


def test_a_room_left_waiting_past_the_timeout_is_ended(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No swap-in within GAME_SWAP_TIMEOUT ends the room."""
    monkeypatch.setattr(settings, "GAME_SWAP_TIMEOUT", 0.05)
    _activate(client, broker_dirs)
    fake_emulator[0].state_file = broker_dirs["roms"].parent / "slot.state"
    fake_emulator[0].state_file.write_bytes(b"state")
    assert _swap_out(client).status_code == 200

    deadline = time.monotonic() + 5
    while session.SESSION is not None and time.monotonic() < deadline:
        time.sleep(0.02)

    assert session.SESSION is None
    assert client.get(f"{API}/session/status").json()["active"] is False


def test_a_swap_in_before_the_timeout_keeps_the_room(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The timeout is dropped once the next game is up."""
    monkeypatch.setattr(settings, "GAME_SWAP_TIMEOUT", 0.2)
    _activate(client, broker_dirs)
    fake_emulator[0].state_file = broker_dirs["roms"].parent / "slot.state"
    fake_emulator[0].state_file.write_bytes(b"state")
    assert _swap_out(client).status_code == 200
    assert client.post(f"{API}/session/swap-in", json=_game(broker_dirs, 6, "GameB")).status_code == 200

    time.sleep(0.4)

    assert session.SESSION is not None
    assert _sess()["phase"] == session.PHASE_PLAYING


def test_a_failed_swap_in_still_lets_the_timeout_end_the_room(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A swap-in whose launch fails re-arms the timeout, so the room cannot wait forever."""
    monkeypatch.setattr(settings, "GAME_SWAP_TIMEOUT", 0.3)
    _activate(client, broker_dirs)
    fake_emulator[0].state_file = broker_dirs["roms"].parent / "slot.state"
    fake_emulator[0].state_file.write_bytes(b"state")
    assert _swap_out(client).status_code == 200
    monkeypatch.setattr(FakeEmulator, "launch_fails", True)
    response = client.post(f"{API}/session/swap-in", json=_game(broker_dirs, 6, "GameB"))
    assert response.status_code == 500
    assert response.json()["detail"]["error"] == "emulator_launch_failed"
    assert session.SESSION is not None
    assert _sess()["phase"] == session.PHASE_SWAPPING

    deadline = time.monotonic() + 5
    while session.SESSION is not None and time.monotonic() < deadline:
        time.sleep(0.02)

    assert session.SESSION is None


def test_a_refused_swap_in_does_not_extend_the_deadline(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A swap-in refused before launch leaves the swap-out's timer running, not a fresh one."""
    monkeypatch.setattr(settings, "GAME_SWAP_TIMEOUT", 0.4)
    _activate(client, broker_dirs)
    fake_emulator[0].state_file = broker_dirs["roms"].parent / "slot.state"
    fake_emulator[0].state_file.write_bytes(b"state")
    assert _swap_out(client).status_code == 200
    timer = api._SWAP_TIMER

    response = client.post(f"{API}/session/swap-in", json={"emulator": "nope"})

    assert response.status_code == 422
    assert api._SWAP_TIMER is timer
    deadline = time.monotonic() + 5
    while session.SESSION is not None and time.monotonic() < deadline:
        time.sleep(0.02)
    assert session.SESSION is None


def test_swap_in_is_refused_while_the_old_emulator_outlives_its_stop(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No game launches over an emulator that ignored its stop, and the card routes stay shut."""
    _activate(client, broker_dirs)
    emulator = fake_emulator[0]
    emulator.state_file = broker_dirs["roms"].parent / "slot.state"
    emulator.state_file.write_bytes(b"state")
    monkeypatch.setattr(emulator, "stop", lambda: None)
    monkeypatch.setattr(emulator, "save_and_exit", lambda slot: {"state_saved": False})
    assert _swap_out(client).status_code == 200
    assert emulator.running is True

    response = client.post(f"{API}/session/swap-in", json=_game(broker_dirs, 6, "GameB"))

    assert response.status_code == 409
    assert "still running" in response.json()["detail"]
    assert len(fake_emulator) == 1
    assert _sess()["phase"] == session.PHASE_SWAPPING
    assert _last_exit()["emulator_obj"] is emulator


# ── swap-in ───────────────────────────────────────────────────────────


def test_swap_in_launches_the_next_game_in_the_same_room(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    broadcasts: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Seats, invites, slots and tokens survive A to B, and nobody is re-pushed or cleared."""
    _activate(client, broker_dirs)
    joined = client.post(f"{API}/session/join", json={"user": {"id": 2, "username": "bo"}}).json()
    invite = session.invite_token("participant")
    _sess()["viewers"][0]["slot"] = 2
    fake_emulator[0].state_file = broker_dirs["roms"].parent / "slot.state"
    fake_emulator[0].state_file.write_bytes(b"state")
    before = _room_snapshot()
    pushes: list[dict[str, Any]] = []
    clears: list[bool] = []

    async def _push(sess: dict[str, Any]) -> bool:
        """Record a token push."""
        pushes.append(sess)
        return True

    async def _clear() -> bool:
        """Record a token clear."""
        clears.append(True)
        return True

    monkeypatch.setattr(selkies, "push_tokens", _push)
    monkeypatch.setattr(selkies, "clear_tokens", _clear)

    assert _swap_out(client).status_code == 200
    response = client.post(
        f"{API}/session/swap-in",
        json={**_game(broker_dirs, 6, "GameB"), "save": {"resume_slot": 3}},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "launching"
    assert body["phase"] == "playing"
    assert body["session_id"] == "room-1"
    assert body["game_id"] == "room-1-g1"
    assert body["selkies_tokens_pushed"] is None
    assert _room_snapshot() == before
    assert session.find_invite(invite) == "participant"
    assert _sess()["viewers"][0]["username"] == joined["username"]
    assert _sess()["viewers"][0]["slot"] == 2
    assert pushes == [] and clears == []
    game = _sess()["game"]
    assert game["rom"]["id"] == 6
    second = fake_emulator[-1]
    assert second is not fake_emulator[0]
    assert second.launched == (broker_dirs["roms"] / "GameB.iso", 3)
    assert {"type": "session_ended"} not in broadcasts
    assert _swap_messages(broadcasts) == [
        ("saving", "GameA", False),
        ("launching", "GameB", False),
        ("ready", "GameB", True),
    ]
    status = client.get(f"{API}/session/status").json()
    assert (status["phase"], status["game_id"], status["rom"]["id"]) == ("playing", "room-1-g1", 6)


def test_swap_in_may_change_emulator(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The next game may run on another emulator the container serves."""
    _activate(client, broker_dirs)
    tracked = type(fake_emulator[0])
    monkeypatch.setitem(emulators.REGISTRY, "other", type("Other", (tracked,), {"name": "other"}))
    fake_emulator[0].state_file = broker_dirs["roms"].parent / "slot.state"
    fake_emulator[0].state_file.write_bytes(b"state")
    assert _swap_out(client).status_code == 200

    body = {**_game(broker_dirs, 6, "GameB"), "emulator": "other"}
    response = client.post(f"{API}/session/swap-in", json=body)

    assert response.status_code == 200, response.text
    assert _sess()["game"]["emulator"] == "other"
    assert client.get(f"{API}/session/context", params={"token": _sess()["controller_token"]}).json()[
        "emulator"
    ] == "other"


def test_launching_and_ready_name_the_game_the_same_way(
    swapping: TestClient, broker_dirs: dict[str, Path], broadcasts: list[dict[str, Any]]
) -> None:
    """With no rom name, both steps fall back to the emulator's display name."""
    body = _game(broker_dirs, 6, "GameB")
    del body["rom"]["name"]

    assert swapping.post(f"{API}/session/swap-in", json=body).status_code == 200

    name = FakeEmulator.display_name
    assert _swap_messages(broadcasts)[-2:] == [("launching", name, False), ("ready", name, True)]


def test_swap_in_without_a_swap_out_is_a_409(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """A room that is playing has no slot for a second game."""
    _activate(client, broker_dirs)

    response = client.post(f"{API}/session/swap-in", json=_game(broker_dirs, 6, "GameB"))

    assert response.status_code == 409
    assert fake_emulator[0].running is True
    assert len(fake_emulator) == 1


def test_swap_in_without_a_session_is_a_409(client: TestClient, broker_dirs: dict[str, Path]) -> None:
    """There is no room to swap into."""
    assert client.post(f"{API}/session/swap-in", json=_game(broker_dirs, 6, "GameB")).status_code == 409


def test_a_swap_in_answers_with_the_coded_launch_error(
    swapping: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Swap-in shares activate's launch error codes, and the room still waits."""

    def launch(self: FakeEmulator, rom_path: Optional[Path], resume_slot: Optional[int]) -> None:
        raise EmulatorNotInstalledError("fake", "/usr/bin/fake-emu")

    monkeypatch.setattr(FakeEmulator, "launch", launch)

    response = swapping.post(f"{API}/session/swap-in", json=_game(broker_dirs, 6, "GameB"))

    assert response.status_code == 500
    detail = response.json()["detail"]
    assert detail["error"] == "emulator_not_installed"
    assert detail["binary"] == "/usr/bin/fake-emu"
    assert session.SESSION is not None
    assert _sess()["phase"] == session.PHASE_SWAPPING
    assert _sess()["game"] is None


def test_a_swap_in_that_fails_to_launch_leaves_the_room_waiting(
    swapping: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    broadcasts: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The host can pick again or exit; the room and its seats are untouched."""
    before = _room_snapshot()
    monkeypatch.setattr(FakeEmulator, "launch_fails", True)

    response = swapping.post(f"{API}/session/swap-in", json=_game(broker_dirs, 6, "GameB"))
    assert response.status_code == 500
    assert response.json()["detail"]["error"] == "emulator_launch_failed"

    assert session.SESSION is not None
    assert _sess()["phase"] == session.PHASE_SWAPPING
    assert _sess()["game"] is None
    assert _room_snapshot() == before
    assert _swap_messages(broadcasts)[-1] == ("failed", "GameB", False)

    monkeypatch.setattr(FakeEmulator, "launch_fails", False)
    response = swapping.post(f"{API}/session/swap-in", json=_game(broker_dirs, 7, "GameC"))
    assert response.status_code == 200
    assert response.json()["game_id"] == "room-1-g2"


def test_a_refused_swap_in_body_leaves_the_room_waiting(
    swapping: TestClient, broker_dirs: dict[str, Path]
) -> None:
    """A rom the broker will not boot is refused before anything changes."""
    response = swapping.post(
        f"{API}/session/swap-in", json={"emulator": "fake", "rom": {"path": "/etc/passwd"}}
    )

    assert response.status_code == 400
    assert _sess()["phase"] == session.PHASE_SWAPPING


def test_swap_back_round_trip_files_each_game_on_its_own(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """A to B to A: three games, three ids, one room."""
    _activate(client, broker_dirs)
    ids = [_sess()["game"]["game_id"]]
    for rom_id, name in ((6, "GameB"), (5, "GameA")):
        fake_emulator[-1].state_file = broker_dirs["roms"].parent / f"{name}.state"
        fake_emulator[-1].state_file.write_bytes(b"s")
        out = _swap_out(client)
        assert out.status_code == 200
        assert client.post(f"{API}/session/swap-in", json=_game(broker_dirs, rom_id, name)).status_code == 200
        ids.append(_sess()["game"]["game_id"])

    assert ids == ["room-1", "room-1-g1", "room-1-g2"]
    assert _sess()["game"]["rom"]["id"] == 5
    assert _sess()["id"] == "room-1"


def test_exit_after_a_swap_saves_the_current_game_and_ends_the_room(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """The ordinary exit still works on a swapped-in game, unchanged."""
    _activate(client, broker_dirs)
    fake_emulator[0].state_file = broker_dirs["roms"].parent / "slot.state"
    fake_emulator[0].state_file.write_bytes(b"s")
    assert _swap_out(client).status_code == 200
    assert client.post(f"{API}/session/swap-in", json=_game(broker_dirs, 6, "GameB")).status_code == 200

    body = client.post(f"{API}/session/exit").json()

    assert body["status"] == "exited"
    assert body["game_id"] == "room-1-g1"
    assert body["rom"]["id"] == 6
    assert fake_emulator[-1].exit_slots == [0]
    assert session.SESSION is None


# ── status and the emulator flag ──────────────────────────────────────


def test_status_reports_game_swap_support_and_the_phase(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RomM reads supports_game_swap to enable or disable its picker."""
    _activate(client, broker_dirs)
    body = client.get(f"{API}/session/status").json()
    assert (body["phase"], body["game_id"], body["supports_game_swap"]) == ("playing", "room-1", True)

    monkeypatch.setattr(FakeEmulator, "supports_game_swap", False)
    assert client.get(f"{API}/session/status").json()["supports_game_swap"] is False


def test_game_swap_is_off_by_default_and_on_for_retroarch_and_pcsx2() -> None:
    """RetroArch cores and PCSX2 have the flag on, everyone else off."""
    assert Emulator.supports_game_swap is False
    assert Retroarch.supports_game_swap is True
    assert Pcsx2.supports_game_swap is True
    on = sorted(name for name, cls in REGISTRY.items() if cls.supports_game_swap)
    assert on == ["pcsx2", "retroarch"]


def test_context_reports_the_phase(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """The room bootstraps knowing whether a swap is in progress."""
    _activate(client, broker_dirs)
    token = _sess()["controller_token"]
    assert client.get(f"{API}/session/context", params={"token": token}).json()["phase"] == "playing"

    fake_emulator[0].state_file = broker_dirs["roms"].parent / "slot.state"
    fake_emulator[0].state_file.write_bytes(b"s")
    assert _swap_out(client).status_code == 200
    ctx = client.get(f"{API}/session/context", params={"token": token}).json()
    assert (ctx["phase"], ctx["emulator"], ctx["gameName"]) == ("swapping", None, None)


async def test_the_upload_names_the_room_only_when_it_differs(monkeypatch: pytest.MonkeyPatch) -> None:
    """A room's first game posts exactly the fields it always did; a later one adds room_id."""
    sent: list[dict[str, Any]] = []

    class _Client:
        """A stand-in httpx client that records the form."""

        def __init__(self, **kwargs: Any) -> None:
            """Take the client options."""

        async def __aenter__(self) -> "_Client":
            """Enter."""
            return self

        async def __aexit__(self, *exc: object) -> None:
            """Exit."""

        async def post(self, url: str, data: dict[str, Any], **kwargs: Any) -> httpx.Response:
            """Record the form and answer 200."""
            sent.append(data)
            return httpx.Response(200, request=httpx.Request("POST", url))

    monkeypatch.setattr(callback.httpx, "AsyncClient", _Client)
    cb = {"base_url": "http://romm"}
    await callback.push_save_archive(
        cb, b"z", "a.zip", {"id": "r", "room_id": "r", "emulator": "fake", "rom": {}}
    )
    await callback.push_save_archive(
        cb, b"z", "b.zip", {"id": "r-g1", "room_id": "r", "emulator": "fake", "rom": {"id": 6}}
    )

    assert sent[0] == {"session_id": "r", "emulator": "fake"}
    assert sent[1] == {"session_id": "r-g1", "emulator": "fake", "room_id": "r", "rom_id": "6"}


# ── failed boots ──────────────────────────────────────────────────────


def _fail_boot(emulator: FakeEmulator, *, stopped: bool = True) -> None:
    """Put `emulator` in the state the PCSX2 boot watchdog leaves a failed boot in.

    Args:
        emulator: The game's emulator.
        stopped: True for a startup error or an early exit (process gone, not
            dismissible); False for the 90 s timeout (left running, dismissible).
    """
    emulator.boot_failed = True
    emulator.boot_failure_dismissible = not stopped
    emulator.running = not stopped


def _record_pushes(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Turn dev mode off and record every save archive pushed to RomM.

    Args:
        monkeypatch: Pytest's attribute patcher, undone when the test ends.

    Returns:
        The archive names pushed, in order.
    """
    monkeypatch.setattr(settings, "DEV_MODE", False)
    pushed: list[str] = []

    async def _push(cb: Any, zip_bytes: bytes, name: str, sess: dict[str, Any]) -> dict[str, Any]:
        """Record the push and accept it."""
        pushed.append(name)
        return {"mode": "uploaded", "ok": True, "url": "x"}

    monkeypatch.setattr(callback, "push_save_archive", _push)
    return pushed


def _wait_for(sent: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    """Wait up to two seconds for a broadcast of `kind` scheduled from another thread.

    Args:
        sent: The recorded broadcast payloads.
        kind: The message `type` to wait for.

    Returns:
        Every recorded message of that type.
    """
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        found = [m for m in sent if m.get("type") == kind]
        if found:
            return found
        time.sleep(0.01)
    return []


def test_swap_out_of_a_stopped_failed_boot_needs_no_state_and_ships_nothing(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    broadcasts: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A game that never booted swaps out with state_saved false, no save attempt and no archive."""
    pushed = _record_pushes(monkeypatch)
    _activate(client, broker_dirs)
    emulator = fake_emulator[0]
    (emulator.save_root / "saves" / "a.srm").write_bytes(b"a")
    _fail_boot(emulator)

    response = _swap_out(client)

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["status"], body["phase"]) == ("swapped_out", "swapping")
    assert body["state_saved"] is False
    assert body["state_slot"] is None
    assert body["save_dump"]["files"] == []
    assert body["upload"]["mode"] == "skipped"
    assert pushed == []
    assert emulator.saved_slots == []
    assert _sess()["phase"] == session.PHASE_SWAPPING
    assert _swap_messages(broadcasts)[0] == ("saving", "GameA", False)


def test_a_swap_in_after_a_failed_boot_runs_and_clears_the_notice(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    broadcasts: list[dict[str, Any]],
) -> None:
    """Swapping a good game in after a failed boot leaves boot_failed false on status and context."""
    _activate(client, broker_dirs)
    token = _sess()["controller_token"]
    _fail_boot(fake_emulator[0])
    assert client.get(f"{API}/session/context", params={"token": token}).json()["bootFailed"] is True
    assert _swap_out(client).status_code == 200

    response = client.post(f"{API}/session/swap-in", json=_game(broker_dirs, 6, "GameB"))

    assert response.status_code == 200, response.text
    assert fake_emulator[-1] is not fake_emulator[0]
    assert client.get(f"{API}/session/status").json()["boot_failed"] is False
    ctx = client.get(f"{API}/session/context", params={"token": token}).json()
    assert (ctx["bootFailed"], ctx["bootFailureDismissible"]) == (False, False)
    assert _swap_messages(broadcasts)[-1] == ("ready", "GameB", True)


def test_swap_out_of_a_failed_boot_left_running_still_saves_first(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """The 90 s timeout leaves PCSX2 running, so a swap-out still needs the state to save."""
    _activate(client, broker_dirs)
    emulator = fake_emulator[0]
    _fail_boot(emulator, stopped=False)

    response = _swap_out(client)

    assert response.status_code == 502
    assert emulator.saved_slots == [0]
    assert emulator.running is True
    assert _sess()["phase"] == session.PHASE_PLAYING


def test_swap_out_of_a_failed_boot_still_refuses_an_emulator_that_cannot_swap(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The failed-boot path answers the same 400 as any swap-out for an emulator without game swap."""
    _activate(client, broker_dirs)
    _fail_boot(fake_emulator[0])
    monkeypatch.setattr(FakeEmulator, "supports_game_swap", False)

    assert _swap_out(client).status_code == 400
    assert _sess()["game"] is not None


def test_exit_after_a_failed_boot_with_a_pushed_resume_state_ships_nothing(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A state pushed for the resume is never uploaded back as a save, and a new launch works."""
    pushed = _record_pushes(monkeypatch)
    _activate(client, broker_dirs)
    emulator = fake_emulator[0]
    # Written after the launch's baseline, as the state push route would.
    (emulator.save_root / "states").mkdir(parents=True, exist_ok=True)
    (emulator.save_root / "states" / "pushed.state").write_bytes(b"resume")
    _fail_boot(emulator)

    response = client.post(f"{API}/session/exit")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "exited"
    assert body["state_saved"] is False
    assert body["save_dump"]["files"] == []
    assert body["save_dump"]["error"] is None
    assert body["upload"]["mode"] == "skipped"
    assert pushed == []
    assert session.SESSION is None
    _activate(client, broker_dirs)


def test_the_room_is_told_when_the_boot_fails(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    broadcasts: list[dict[str, Any]],
) -> None:
    """The watchdog's callback, from its own thread, broadcasts the game name and nothing else."""
    _activate(client, broker_dirs)
    emulator = fake_emulator[0]
    assert emulator.on_boot_failed is not None
    _fail_boot(emulator)

    emulator.on_boot_failed()

    [message] = _wait_for(broadcasts, "boot_failed")
    assert message == {"type": "boot_failed", "rom_name": "GameA", "dismissible": False}
    assert str(broker_dirs["roms"]) not in repr(message)


def test_a_dismissible_boot_failure_says_so(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    broadcasts: list[dict[str, Any]],
) -> None:
    """A boot failure that left the emulator running is marked dismissible, live and on context."""
    _activate(client, broker_dirs)
    emulator = fake_emulator[0]
    _fail_boot(emulator, stopped=False)

    emulator.on_boot_failed()

    [message] = _wait_for(broadcasts, "boot_failed")
    assert message["dismissible"] is True
    ctx = client.get(f"{API}/session/context", params={"token": _sess()["controller_token"]}).json()
    assert (ctx["bootFailed"], ctx["bootFailureDismissible"]) == (True, True)


def test_a_late_boot_failure_from_a_swapped_out_game_is_not_broadcast(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    broadcasts: list[dict[str, Any]],
) -> None:
    """A callback that fires after its game left the room never reaches the room."""
    _activate(client, broker_dirs)
    old = fake_emulator[0]
    old.state_file = broker_dirs["roms"].parent / "slot.state"
    old.state_file.write_bytes(b"s")
    assert _swap_out(client).status_code == 200
    assert client.post(f"{API}/session/swap-in", json=_game(broker_dirs, 6, "GameB")).status_code == 200
    _fail_boot(old)

    old.on_boot_failed()
    # A marker sent afterwards: once it lands, the stale notice would have too.
    fake_emulator[-1].boot_failed = True
    fake_emulator[-1].on_boot_failed()

    [message] = _wait_for(broadcasts, "boot_failed")
    assert message["rom_name"] == "GameB"


def test_a_boot_failed_callback_without_the_flag_is_not_broadcast(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    broadcasts: list[dict[str, Any]],
) -> None:
    """The broadcast re-reads boot_failed, so a relaunch that cleared it in between sends nothing."""
    _activate(client, broker_dirs)

    fake_emulator[0].on_boot_failed()

    assert _wait_for(broadcasts, "boot_failed") == []


def test_context_reports_no_boot_failure_for_a_healthy_game_or_between_games(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """Both flags are false while the game runs and while the room waits for the next one."""
    _activate(client, broker_dirs)
    token = _sess()["controller_token"]
    ctx = client.get(f"{API}/session/context", params={"token": token}).json()
    assert (ctx["bootFailed"], ctx["bootFailureDismissible"]) == (False, False)

    _fail_boot(fake_emulator[0])
    ctx = client.get(f"{API}/session/context", params={"token": token}).json()
    assert (ctx["bootFailed"], ctx["bootFailureDismissible"]) == (True, False)

    assert _swap_out(client).status_code == 200
    ctx = client.get(f"{API}/session/context", params={"token": token}).json()
    assert (ctx["bootFailed"], ctx["bootFailureDismissible"]) == (False, False)


def test_a_dismissible_failure_that_later_exits_is_ended_like_any_dead_game(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A game left running by the timeout may have played, so its exit still ships its saves."""
    pushed = _record_pushes(monkeypatch)
    _activate(client, broker_dirs)
    emulator = fake_emulator[0]
    (emulator.save_root / "saves" / "a.srm").write_bytes(b"a")
    _fail_boot(emulator, stopped=False)
    emulator.running = False

    assert _swap_out(client).status_code == 409
    body = client.post(f"{API}/session/exit").json()

    assert body["status"] == "exited"
    assert body["upload"]["mode"] == "uploaded"
    assert len(pushed) == 1
