"""The HTTP surface RomM drives the container through.

Covers every route under the API prefix: health, activate, join, states, memory cards, imports,
exports, context, exit and disc swap.
"""

import io
import json
import logging
import os
import shutil
import signal
import subprocess
import time
import zipfile
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Any, Optional, Union

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketState

from webstation_broker import (
    api,
    callback,
    compat,
    imports,
    room,
    saves,
    screenshot,
    selkies,
    session,
    settings,
)
from webstation_broker.app import create_app
from webstation_broker.emulators import (
    base,
    dolphin,
    extraction_cache,
    ppsspp,
    rom_cache,
    rpcs3,
    scummvm,
    shadps4,
)
from webstation_broker.outbox import Outbox

from .conftest import PREFIX, SLEEPER_CMD, FakeEmulator, corrupt_zip_member, mangle_zip_member

API = f"{PREFIX}/api"


@pytest.fixture(autouse=True)
def no_token_clear_grace(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip the exit route's real 1.5s token-clear sleep.

    Only the test that measures the grace period needs it, and it sets its
    own shorter value.

    Args:
        monkeypatch: Used to zero `api.TOKEN_CLEAR_GRACE_SECONDS`.
    """
    monkeypatch.setattr(api, "TOKEN_CLEAR_GRACE_SECONDS", 0.0)


def _zip(members: dict[str, bytes]) -> bytes:
    """Build an in-memory zip archive from a name-to-content mapping.

    Args:
        members: Archive member names mapped to their bytes.

    Returns:
        The zip file contents.
    """
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in members.items():
            zf.writestr(name, content)
    return buf.getvalue()


def _rom(broker_dirs: dict[str, Path], name: str = "Game.iso") -> Path:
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


def _activate(client: TestClient, broker_dirs: dict[str, Path], **overrides: object) -> httpx.Response:
    """Post a well-formed activate request for the fake emulator.

    Args:
        client: The client to send the request through.
        broker_dirs: The redirected ROM root and archive directories. The ROM is written into them.
        **overrides: Body fields that replace the defaults.

    Returns:
        The activate response.
    """
    body = {
        "session_id": "sess-1",
        "emulator": "fake",
        "user": {"id": 1, "username": "ana", "display_name": "Ana"},
        "rom": {"id": 5, "name": "Game", "platform": "ps2", "path": str(_rom(broker_dirs))},
    }
    body.update(overrides)
    return client.post(f"{API}/session/activate", json=body)


def test_health_answers_without_a_secret(client: TestClient) -> None:
    """Health answers without a secret."""
    assert client.get(f"{API}/health").json() == {"status": "ok"}


def test_status_is_inactive_before_anything_runs(client: TestClient) -> None:
    """Status reports inactive before anything runs."""
    assert client.get(f"{API}/session/status").json() == {"active": False, "last_exit": None}


def test_status_requires_the_broker_secret_when_one_is_set(
    secret_client: TestClient, broker_dirs: dict[str, Path]
) -> None:
    """Status requires X-Broker-Secret, unlike /health, since it exposes usernames and ROM details."""
    response = secret_client.get(f"{API}/session/status")

    assert response.status_code == 403

    secret_client.headers["X-Broker-Secret"] = "s3cret"
    assert secret_client.get(f"{API}/session/status").json() == {"active": False, "last_exit": None}


def test_capabilities_require_the_broker_secret(secret_client: TestClient) -> None:
    """The capabilities route is gated like status, and answers with the secret."""
    assert secret_client.get(f"{API}/capabilities").status_code == 403

    secret_client.headers["X-Broker-Secret"] = "s3cret"
    body = secret_client.get(f"{API}/capabilities").json()
    assert set(body) == {"emulators", "retroarch_platforms"}


def test_a_wrong_secret_is_refused(secret_client: TestClient, broker_dirs: dict[str, Path]) -> None:
    """A request carrying the wrong secret is refused with 403."""
    response = _activate(secret_client, broker_dirs)

    assert response.status_code == 403


def test_the_right_secret_gets_through(
    secret_client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """A request carrying the right secret gets through."""
    secret_client.headers["X-Broker-Secret"] = "s3cret"

    assert _activate(secret_client, broker_dirs).status_code == 200


def test_activate_hands_the_emulator_the_rom_language(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """The rom's language reaches the emulator, the same way its platform does.

    A launcher whose games ship several languages in one folder (ScummVM
    registers one target per language) has no other way to know which to boot.
    """
    rom = {
        "id": 5,
        "name": "Game",
        "platform": "ps2",
        "language": "fr",
        "path": str(broker_dirs["roms"] / "Game.iso"),
    }

    assert _activate(client, broker_dirs, rom=rom).status_code == 200
    assert fake_emulator[0].language == "fr"


def test_activate_without_a_language_leaves_it_unset(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """A payload that names no language leaves the emulator on its own default."""
    assert _activate(client, broker_dirs).status_code == 200
    assert fake_emulator[0].language is None


def test_activate_hands_the_emulator_the_gui_language(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """The player's interface language reaches the emulator too.

    An emulator with a translated UI follows it, and a multilingual game folder
    falls back to it when the rom names no language of its own.
    """
    assert _activate(client, broker_dirs, gui_language="fr").status_code == 200
    assert fake_emulator[0].gui_language == "fr"


def test_activate_without_a_gui_language_leaves_it_unset(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """A payload that names no interface language leaves the emulator's own."""
    assert _activate(client, broker_dirs).status_code == 200
    assert fake_emulator[0].gui_language is None


def test_activate_launches_the_rom_and_hands_back_a_landing_url(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """Activate launches the ROM and hands back a landing URL."""
    response = _activate(client, broker_dirs)
    body = response.json()

    assert response.status_code == 200
    assert body["status"] == "launching"
    assert body["rom_file"] == str(broker_dirs["roms"] / "Game.iso")
    assert body["url"].startswith(f"{PREFIX}/?token=")
    emulator = fake_emulator[0]
    assert emulator.launched == (broker_dirs["roms"] / "Game.iso", None)
    # The slot is emptied before the restore so the incoming archive, not the
    # last session, decides what the emulator resumes from.
    assert emulator.cleared is True


def test_activate_refuses_a_second_session_over_a_running_one(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """Activate refuses a second session over a running one."""
    _activate(client, broker_dirs)

    assert _activate(client, broker_dirs).status_code == 409


def test_activate_retires_the_session_when_launch_fails(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A launch failure retires the session instead of leaving every retry stuck on 409."""
    monkeypatch.setattr(FakeEmulator, "launch_fails", True)

    response = _activate(client, broker_dirs)

    assert response.status_code == 500
    assert response.json()["detail"]["error"] == "emulator_launch_failed"
    assert session.SESSION is None

    monkeypatch.setattr(FakeEmulator, "launch_fails", False)
    assert _activate(client, broker_dirs).status_code == 200


@pytest.fixture
def config_home(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the config roots to `/config`, so the error paths in these tests sit under one.

    Args:
        monkeypatch: Pytest's attribute patcher, undone when the test ends.
    """
    monkeypatch.setenv("HOME", "/config")
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)


def _launch_raising(exc: Exception) -> Callable[..., None]:
    """Build a FakeEmulator.launch replacement that raises `exc`.

    Args:
        exc: What the launch raises.

    Returns:
        The replacement method.
    """

    def launch(self: FakeEmulator, rom_path: Optional[Path], resume_slot: Optional[int]) -> None:
        raise exc

    return launch


@pytest.mark.parametrize(
    ("exc", "status", "code"),
    [
        (base.EmulatorNotInstalledError("fake", "/usr/bin/fake"), 500, "emulator_not_installed"),
        (
            base.EmulatorNotRunnableError("/usr/bin/fake", 13),
            500,
            "emulator_not_runnable",
        ),
        (base.ImportPendingError("interrupted profile import"), 409, "emulator_import_pending"),
        (PermissionError(13, "Permission denied", "/config/fake.ini"), 500, "emulator_config_unwritable"),
        (PermissionError(1, "Not permitted", "/config/fake.ini"), 500, "emulator_config_unwritable"),
        (PermissionError(1, "Not permitted", "/roms/fake.iso"), 500, "emulator_launch_failed"),
        (OSError(30, "Read-only file system", "/config/fake"), 500, "emulator_config_unwritable"),
        (OSError(5, "Input/output error"), 500, "emulator_launch_failed"),
        (ValueError("bad"), 500, "emulator_launch_failed"),
    ],
)
def test_activate_answers_a_failed_launch_with_a_coded_error(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    config_home: None,
    monkeypatch: pytest.MonkeyPatch,
    exc: Exception,
    status: int,
    code: str,
) -> None:
    """Each known launch failure gets its own status and `error` code, and the session still retires."""
    monkeypatch.setattr(FakeEmulator, "launch", _launch_raising(exc))

    response = _activate(client, broker_dirs)

    assert response.status_code == status
    detail = response.json()["detail"]
    assert detail["error"] == code
    assert detail["emulator"] == "fake"
    assert detail["message"]
    assert session.SESSION is None


def test_an_interrupted_import_spells_out_the_recovery_step(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    config_home: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The import-pending body tells the player where the desktop is and which Lichii buttons to click."""
    pending = base.ImportPendingError("interrupted import")
    monkeypatch.setattr(FakeEmulator, "launch", _launch_raising(pending))

    response = _activate(client, broker_dirs)

    assert response.status_code == 409
    message = response.json()["detail"]["message"]
    steps = ("Administration > Streaming", "Open desktop", "Retry", "Start fresh", "launch the game again")
    for step in steps:
        assert step in message
    assert "\u2014" not in message


def test_an_interrupted_import_also_shows_the_delete_command(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    config_home: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After the Lichii steps, the message names the files to delete by hand and warns about the journal."""
    state_dir = Path("/config/.local/share/lichii.migration")
    pending = base.ImportPendingError("interrupted import", state_dir=state_dir)
    monkeypatch.setattr(FakeEmulator, "launch", _launch_raising(pending))

    message = _activate(client, broker_dirs).json()["detail"]["message"]

    command = f"rm -f {state_dir / 'pending'} {state_dir / 'journal'}"
    assert command in message
    assert message.index("Retry") < message.index(command)
    assert "discards the recovery journal" in message


def test_a_missing_binary_names_the_binary(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    config_home: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The not-installed body names the binary so the player knows which image lacks what."""
    monkeypatch.setattr(
        FakeEmulator, "launch", _launch_raising(base.EmulatorNotInstalledError("fake", "/usr/bin/fake-emu"))
    )

    detail = _activate(client, broker_dirs).json()["detail"]

    assert detail["binary"] == "/usr/bin/fake-emu"
    assert "/usr/bin/fake-emu" in detail["message"]


def test_an_unwritable_config_names_the_path(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    config_home: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The unwritable body names the path that failed and points at PUID/PGID."""
    monkeypatch.setattr(
        FakeEmulator, "launch", _launch_raising(PermissionError(13, "Permission denied", "/config/x.ini"))
    )

    detail = _activate(client, broker_dirs).json()["detail"]

    assert detail["path"] == "/config/x.ini"
    assert "PUID/PGID" in detail["message"]


def test_a_full_disk_is_not_blamed_on_ownership(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    config_home: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ENOSPC asks for space, not a chown."""
    monkeypatch.setattr(
        FakeEmulator, "launch", _launch_raising(OSError(28, "No space left on device", "/config/x.ini"))
    )

    detail = _activate(client, broker_dirs).json()["detail"]

    assert detail["error"] == "emulator_config_unwritable"
    assert "PUID/PGID" not in detail["message"]
    assert "space" in detail["message"]


def test_a_settings_write_wrapped_in_runtime_error_is_still_unwritable(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    config_home: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Emulators that re-raise the write error as RuntimeError still get the unwritable code."""

    def launch(self: FakeEmulator, rom_path: Optional[Path], resume_slot: Optional[int]) -> None:
        try:
            raise PermissionError(13, "Permission denied", "/config/emu.ini")
        except OSError as exc:
            raise RuntimeError(f"could not apply broker settings: {exc}") from exc

    monkeypatch.setattr(FakeEmulator, "launch", launch)

    detail = _activate(client, broker_dirs).json()["detail"]

    assert detail["error"] == "emulator_config_unwritable"
    assert detail["path"] == "/config/emu.ini"


@pytest.mark.parametrize(
    "path",
    ["/roms/switch/game.nsp", "/config/../roms/game.nsp", "7z", None],
)
def test_a_permission_error_outside_config_is_not_blamed_on_config(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    config_home: None,
    monkeypatch: pytest.MonkeyPatch,
    path: Optional[str],
) -> None:
    """EACCES on a ROM read or a helper tool, wrapped or not, stays a plain launch failure."""

    def launch(self: FakeEmulator, rom_path: Optional[Path], resume_slot: Optional[int]) -> None:
        try:
            raise PermissionError(13, "Permission denied", path)
        except OSError as exc:
            raise RuntimeError(f"could not read: {exc}") from exc

    monkeypatch.setattr(FakeEmulator, "launch", launch)

    detail = _activate(client, broker_dirs).json()["detail"]

    assert detail["error"] == "emulator_launch_failed"


@pytest.mark.parametrize(
    ("xdg_data_home", "code"),
    [
        ("/srv/xdg-data", "emulator_config_unwritable"),
        ("srv/xdg-data", "emulator_launch_failed"),
    ],
)
def test_only_an_absolute_xdg_data_home_is_a_config_root(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    config_home: None,
    monkeypatch: pytest.MonkeyPatch,
    xdg_data_home: str,
    code: str,
) -> None:
    """EACCES under an absolute XDG_DATA_HOME is a config error; a relative one is ignored."""
    monkeypatch.setenv("XDG_DATA_HOME", xdg_data_home)
    monkeypatch.setattr(
        FakeEmulator,
        "launch",
        _launch_raising(PermissionError(13, "Permission denied", "/srv/xdg-data/fake/data.bin")),
    )

    assert _activate(client, broker_dirs).json()["detail"]["error"] == code


def test_activate_boots_the_rom_cache_copy_and_reports_the_library_path(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the cache on, launch gets the local copy while everything else keeps the library path."""
    monkeypatch.setattr(FakeEmulator, "rom_cacheable", True)
    monkeypatch.setattr(settings, "ROM_CACHE_ENABLED", True)
    monkeypatch.setattr(settings, "ROM_CACHE_MODE", "blocking")
    original = broker_dirs["roms"] / "Game.iso"

    response = _activate(client, broker_dirs)

    assert response.status_code == 200
    assert response.json()["rom_file"] == str(original)
    assert session.SESSION is not None
    assert session.SESSION["game"]["rom_file"] == str(original)
    booted = fake_emulator[0].launched[0]
    assert booted.is_relative_to(settings.ROM_CACHE_DIR)
    assert booted.read_bytes() == b"iso"
    assert rom_cache.logical(booted) == original.resolve()
    assert fake_emulator[0].extraction_phase is None


def test_activate_leaves_the_cache_alone_when_it_is_off(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cache is opt-in: off, launch gets the library path and nothing is written."""
    monkeypatch.setattr(FakeEmulator, "rom_cacheable", True)

    assert _activate(client, broker_dirs).status_code == 200

    assert fake_emulator[0].launched == (broker_dirs["roms"] / "Game.iso", None)
    assert not settings.ROM_CACHE_DIR.exists()


def test_activate_refuses_an_emulator_that_is_not_installed(
    client: TestClient, broker_dirs: dict[str, Path]
) -> None:
    """Activate refuses an emulator that is not installed."""
    assert _activate(client, broker_dirs, emulator="gameboy").status_code == 422


def test_activate_names_the_romm_upgrade_for_core_shorthand_as_the_emulator(
    client: TestClient, broker_dirs: dict[str, Path]
) -> None:
    """A RomM too old for `core:` sends `retroarch:bsnes` whole; the 422 says to upgrade."""
    response = _activate(client, broker_dirs, emulator="retroarch:bsnes")
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail.startswith("unknown emulator: retroarch:bsnes; ")
    assert "Upgrade RomM past 5.3.1" in detail


def test_activate_keeps_the_plain_detail_when_the_prefix_is_not_an_emulator(
    client: TestClient, broker_dirs: dict[str, Path]
) -> None:
    """A colon after a name that is not an emulator is just an unknown emulator."""
    response = _activate(client, broker_dirs, emulator="gameboy:bsnes")
    assert response.status_code == 422
    assert response.json()["detail"] == "unknown emulator: gameboy:bsnes"


def test_activate_refuses_a_rom_outside_the_library(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator], tmp_path: Path
) -> None:
    """Activate refuses a ROM outside the library."""
    outside = tmp_path / "elsewhere.iso"
    outside.write_bytes(b"iso")

    response = _activate(
        client, broker_dirs, rom={"path": str(outside), "platform": "ps2"}
    )

    assert response.status_code == 400


def test_activate_reports_a_rom_that_is_not_there(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """Activate reports a ROM that is not there as 404, naming the path and the mount fix."""
    missing = str(broker_dirs["roms"] / "gone.iso")
    response = _activate(client, broker_dirs, rom={"path": missing, "platform": "ps2"})

    assert response.status_code == 404
    detail = response.json()["detail"]
    assert missing in detail
    assert "same path as in RomM" in detail


def test_activate_reports_a_folder_holding_nothing_bootable(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """Activate reports a folder holding nothing bootable as 422."""
    folder = broker_dirs["roms"] / "game"
    folder.mkdir()
    (folder / "readme.txt").write_bytes(b"nope")

    response = _activate(client, broker_dirs, rom={"path": str(folder), "platform": "ps2"})

    assert response.status_code == 422
    assert response.json()["detail"]["error"] == "no bootable file found"


def test_activate_restores_the_save_archive_it_is_pointed_at(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator], tmp_path: Path
) -> None:
    """Activate restores the save archive it is pointed at."""
    archive = tmp_path / "incoming.zip"
    archive.write_bytes(_zip({"saves/card.bin": b"restored"}))

    response = _activate(client, broker_dirs, save={"archive": str(archive)})

    assert response.json()["save_restore"]["written"] == 1
    root = fake_emulator[0].save_root
    assert (root / "saves" / "card.bin").read_bytes() == b"restored"


@pytest.fixture
def rpcs3_session(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Path]:
    """Register the real RPCS3 module under a redirected layout, with only the process launch stubbed.

    The rest is the real emulator: its `link_roots`, its `restore_subtrees` and the
    `clear_working_slot` that creates the savestates link.

    Args:
        monkeypatch: Pytest's attribute patcher, undone when the test ends.
        tmp_path: The per-test temporary directory.

    Returns:
        The layout, keyed "dev_hdd0", "sstate_root" and "sstate_link".
    """
    data_dir = tmp_path / "rpcs3data"
    dev_hdd0 = data_dir / "dev_hdd0"
    user_home = dev_hdd0 / "home" / "00000001"
    game_dir = dev_hdd0 / "game"
    (user_home / "savedata").mkdir(parents=True)
    game_dir.mkdir()
    layout = {
        "dev_hdd0": dev_hdd0,
        "sstate_root": data_dir / "savestates",
        "sstate_link": dev_hdd0 / "savestates",
    }
    monkeypatch.setattr(rpcs3, "DATA_DIR", data_dir)
    monkeypatch.setattr(rpcs3, "DEV_HDD0", dev_hdd0)
    monkeypatch.setattr(rpcs3, "USER_HOME", user_home)
    monkeypatch.setattr(rpcs3, "GAME_DIR", game_dir)
    monkeypatch.setattr(rpcs3, "SSTATE_ROOT", layout["sstate_root"])
    monkeypatch.setattr(rpcs3, "_SSTATE_LINK", layout["sstate_link"])
    monkeypatch.setattr(rpcs3.Rpcs3, "save_root", dev_hdd0)
    monkeypatch.setattr(rpcs3.Rpcs3, "launch", lambda self, rom_path, resume_slot: None)
    return layout


@pytest.mark.parametrize("link_first", [True, False], ids=["link-already-there", "link-made-by-the-clear"])
def test_activate_restores_a_savestate_through_rpcs3s_link_root(
    client: TestClient,
    broker_dirs: dict[str, Path],
    rpcs3_session: dict[str, Path],
    link_first: bool,
) -> None:
    """A v1 savestate restores through `dev_hdd0/savestates` on either activate ordering.

    With the link in place, the plan (`plan_v1`) has to accept the member. Without it,
    the plan runs before `clear_working_slot` creates the link and the write runs after,
    so the `ArchivePlan` has to carry the link root into the write-time check. Dropping
    either wiring in `activate` refuses the state, the second one as a 422 after the
    clear.

    Args:
        client: The app client.
        broker_dirs: The redirected ROM root and archive directories.
        rpcs3_session: The redirected RPCS3 layout.
        link_first: Whether the savestates link exists before the activate.
    """
    if link_first:
        rpcs3._ensure_sstate_link()
    assert rpcs3_session["sstate_link"].is_symlink() is link_first
    archive = broker_dirs["imports"] / "sess-1.zip"
    archive.write_bytes(_zip({"savestates/BLUS30443/BLUS30443.SAVESTAT": b"state"}))

    response = _activate(client, broker_dirs, emulator="rpcs3", save={"archive": str(archive)})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "launching"
    assert (body["save_restore"]["written"], body["save_restore"]["failed"]) == (1, 0)
    assert (rpcs3_session["sstate_root"] / "BLUS30443" / "BLUS30443.SAVESTAT").read_bytes() == b"state"
    assert rpcs3_session["sstate_link"].is_symlink()


@pytest.mark.parametrize("linked", [False, True], ids=["game-dir", "game-dir-linked-off-the-root"])
def test_activate_restores_an_rpcs3_archive_and_passes_its_game_data_over(
    client: TestClient,
    broker_dirs: dict[str, Path],
    rpcs3_session: dict[str, Path],
    tmp_path: Path,
    linked: bool,
) -> None:
    """An archive carrying `game/` restores its save and writes nothing under `game/`.

    Nothing clears or dumps `game/`, so a member written there would reach
    every later session. A `game/` linked off the root, onto a bigger disk,
    must not refuse the restore over members it never writes.

    Args:
        client: The app client.
        broker_dirs: The redirected ROM root and archive directories.
        rpcs3_session: The redirected RPCS3 layout.
        tmp_path: The per-test temporary directory.
        linked: Whether `dev_hdd0/game` is a symlink to a dir outside `dev_hdd0`.
    """
    game_dir = rpcs3_session["dev_hdd0"] / "game"
    if linked:
        game_dir.rmdir()
        elsewhere = tmp_path / "games-disk"
        elsewhere.mkdir()
        game_dir.symlink_to(elsewhere)
    archive = broker_dirs["imports"] / "sess-1.zip"
    archive.write_bytes(
        _zip(
            {
                "home/00000001/savedata/BLUS30443-AUTO/SAVE.BIN": b"progress",
                "game/BLES00001/USRDIR/DATA.BIN": b"data",
            }
        )
    )

    response = _activate(client, broker_dirs, emulator="rpcs3", save={"archive": str(archive)})

    assert response.status_code == 200, response.text
    restore = response.json()["save_restore"]
    assert (restore["written"], restore["excluded"], restore["failed"]) == (1, 1, 0)
    save = rpcs3_session["dev_hdd0"] / "home" / "00000001" / "savedata" / "BLUS30443-AUTO" / "SAVE.BIN"
    assert save.read_bytes() == b"progress"
    assert list(game_dir.iterdir()) == []


def test_activate_refuses_a_save_archive_that_is_not_there(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator], tmp_path: Path
) -> None:
    """Activate refuses a save archive that is not there, with the working slot untouched.

    The slot is emptied to make room for the restore, so a refusal that had
    already emptied it would have thrown away the save data of whoever played
    last in exchange for a 404.
    """
    response = _activate(client, broker_dirs, save={"archive": str(tmp_path / "gone.zip")})

    assert response.status_code == 404
    assert fake_emulator[0].cleared is False


def test_activate_rejects_an_archive_it_cannot_unpack(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator], tmp_path: Path
) -> None:
    """Activate rejects an archive it cannot unpack."""
    archive = tmp_path / "bad.zip"
    archive.write_bytes(b"not a zip")

    assert _activate(client, broker_dirs, save={"archive": str(archive)}).status_code == 422


def test_status_reports_what_romm_reads_off_the_running_session(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """Status reports what RomM reads off the running session."""
    _activate(client, broker_dirs)

    body = client.get(f"{API}/session/status").json()

    assert body["active"] is True
    assert body["session_id"] == "sess-1"
    assert body["emulator"] == "fake"
    assert body["emulator_alive"] is True
    assert body["boot_failed"] is False
    assert body["extraction_phase"] is None
    assert body["supports_states"] is True
    assert body["state_slot"] == 3


def test_joining_hands_the_viewer_their_own_landing_url(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """Joining hands the viewer their own landing URL."""
    _activate(client, broker_dirs)

    body = client.post(
        f"{API}/session/join",
        json={"user": {"id": 7, "username": "bo"}, "permission": "readonly"},
    ).json()

    assert body["username"] == "bo"
    assert body["url"] != f"{PREFIX}/?token={session.SESSION['controller_token']}"


def test_joining_nothing_is_a_conflict(client: TestClient) -> None:
    """Joining with no session running is a conflict."""
    response = client.post(f"{API}/session/join", json={"permission": "participant"})

    assert response.status_code == 409


def test_an_unknown_permission_is_refused(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """An unknown permission is refused on join."""
    _activate(client, broker_dirs)

    response = client.post(f"{API}/session/join", json={"permission": "admin"})

    assert response.status_code == 422


def test_a_state_save_resolves_to_the_emulator_working_slot(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """A state save resolves to the emulator working slot."""
    _activate(client, broker_dirs)

    body = client.post(f"{API}/session/save-state", json={"slot": 7}).json()

    assert body == {"status": "saved", "slot": 3, "saved": True}
    # The requested slot is passed through, but the emulator is the authority
    # on where it actually lands.
    assert fake_emulator[0].saved_slots == [7]


def test_a_state_load_answers_with_the_same_working_slot(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """A state load answers with the same working slot."""
    _activate(client, broker_dirs)

    body = client.post(f"{API}/session/load-state", json={"slot": 0}).json()

    assert body == {"status": "loaded", "slot": 3, "loaded": True}


def test_a_state_load_unconfirmed_returns_loaded_true_and_releases_session_lock(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unconfirmed load reports loaded=True, logs a warning, and releases _SESSION_LOCK."""
    _activate(client, broker_dirs)
    monkeypatch.setattr(fake_emulator[0], "load_state_status", lambda slot: "unconfirmed")

    with caplog.at_level(logging.WARNING, logger=api.log.name):
        load_resp = client.post(f"{API}/session/load-state", json={"slot": 1})
    save_resp = client.post(f"{API}/session/save-state", json={"slot": 1})

    assert load_resp.status_code == 200
    assert load_resp.json() == {"status": "unconfirmed", "slot": 3, "loaded": True}
    assert any(
        record.levelno == logging.WARNING and "unconfirmed" in record.getMessage()
        for record in caplog.records
    )
    assert save_resp.status_code == 200
    assert save_resp.json() == {"status": "saved", "slot": 3, "saved": True}


def test_a_state_load_failure_delegates_through_default_load_state_status(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Emulators that only override load_state report failed through load_state_status."""
    _activate(client, broker_dirs)
    monkeypatch.setattr(fake_emulator[0], "load_state", lambda slot: False)

    with caplog.at_level(logging.ERROR, logger=api.log.name):
        resp = client.post(f"{API}/session/load-state", json={"slot": 1})

    assert resp.status_code == 200
    assert resp.json() == {"status": "failed", "slot": 3, "loaded": False}
    assert any(
        record.levelno == logging.ERROR and "failed" in record.getMessage()
        for record in caplog.records
    )


def test_dolphin_noatime_unconfirmed_load_releases_lock_for_immediate_save(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dolphin on a noatime mount without inotify returns unconfirmed promptly and allows saving."""
    _activate(client, broker_dirs)
    state_dir = tmp_path / "StateSaves"
    state_dir.mkdir()
    (state_dir / "GXCE01.s01").write_bytes(b"GXCE01state")
    monkeypatch.setattr(dolphin, "STATE_DIR", state_dir)
    monkeypatch.setattr(dolphin, "STATE_SLOT", 1)
    monkeypatch.setattr(dolphin, "LOAD_WAIT", 20.0)
    monkeypatch.setattr(dolphin, "LOAD_SETTLE", 0.05)
    monkeypatch.setattr(dolphin, "_atime_tracked", lambda d: False)
    monkeypatch.setattr(dolphin, "_inotify_tracked", lambda d: False)

    emu = dolphin.Dolphin()
    monkeypatch.setattr(emu, "alive", lambda: True)
    monkeypatch.setattr(emu, "_send_key", lambda key: True)
    monkeypatch.setattr(emu, "save_state", lambda slot: True)
    assert session.SESSION is not None
    session.SESSION["game"]["emulator_obj"] = emu

    start = time.monotonic()
    load_resp = client.post(f"{API}/session/load-state", json={"slot": 1})
    elapsed = time.monotonic() - start
    save_resp = client.post(f"{API}/session/save-state", json={"slot": 1})

    assert elapsed < 1.0
    assert load_resp.status_code == 200
    assert load_resp.json() == {"status": "unconfirmed", "slot": 1, "loaded": True}
    assert save_resp.status_code == 200
    assert save_resp.json() == {"status": "saved", "slot": 1, "saved": True}


def test_a_state_route_with_no_session_is_a_conflict(client: TestClient) -> None:
    """A state route with no session is a conflict."""
    assert client.post(f"{API}/session/save-state", json={"slot": 1}).status_code == 409


@pytest.mark.parametrize("path", ["state-file", "state-screenshot"])
def test_a_state_read_with_no_live_or_retired_session_is_not_found(
    client: TestClient, path: str
) -> None:
    """A fresh broker has nothing to read, which is a 404 rather than a conflict.

    RomM treats 404 as the normal "nothing here" answer and logs anything else,
    so a 409 here made every pull after a broker restart look like an error.
    """
    assert session.current_game() is None
    assert session.LAST_EXIT is None

    response = client.get(f"{API}/session/{path}", params={"slot": 10})

    assert response.status_code == 404
    assert response.json() == {"detail": "no session to read a state from"}


@pytest.mark.parametrize("path", ["state-file", "state-screenshot"])
def test_a_state_read_with_no_session_still_stands_off_a_held_lock(
    client: TestClient, path: str
) -> None:
    """Lock contention stays a 409 even when there is no session to read from."""
    assert api._SESSION_LOCK.acquire(blocking=False)
    try:
        response = client.get(f"{API}/session/{path}", params={"slot": 10})
    finally:
        api._SESSION_LOCK.release()

    assert response.status_code == 409
    assert response.json()["detail"] == "another session operation is in progress"


@pytest.mark.parametrize("path", ["state-file", "state-screenshot"])
@pytest.mark.parametrize(("presented", "expected"), [(None, 403), ("wrong", 403), ("s3cret", 404)])
def test_a_state_read_with_no_session_checks_the_secret_first(
    secret_client: TestClient, path: str, presented: Optional[str], expected: int
) -> None:
    """A missing or bad secret is a 403 before the missing session is looked at.

    With the right secret the same request gets the "nothing to read" 404.
    """
    headers = {} if presented is None else {"X-Broker-Secret": presented}

    response = secret_client.get(f"{API}/session/{path}", params={"slot": 10}, headers=headers)

    assert response.status_code == expected
    if expected == 404:
        assert response.json() == {"detail": "no session to read a state from"}


def test_a_state_route_refuses_a_slot_outside_the_accepted_range(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """A state route refuses a slot outside the accepted range."""
    _activate(client, broker_dirs)

    assert client.post(f"{API}/session/save-state", json={"slot": 99}).status_code == 422


@pytest.mark.parametrize(("route", "calls"), [("save-state", "saved_slots"), ("load-state", "loaded_slots")])
def test_the_auto_slot_resolves_to_the_working_slot_like_any_other(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    route: str,
    calls: str,
) -> None:
    """Slot -1, RetroArch's auto slot, is passed through and resolved on any emulator, not refused."""
    _activate(client, broker_dirs)

    response = client.post(f"{API}/session/{route}", json={"slot": -1})

    assert response.status_code == 200
    assert response.json()["slot"] == 3
    assert getattr(fake_emulator[0], calls) == [-1]


def test_a_slot_below_the_auto_slot_is_refused(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """-1 is the floor RetroArch's slots stop at, so -2 is garbage everywhere."""
    _activate(client, broker_dirs)

    assert client.post(f"{API}/session/save-state", json={"slot": -2}).status_code == 422
    assert client.post(f"{API}/session/exit", params={"slot": -2}).status_code == 422
    assert fake_emulator[0].saved_slots == fake_emulator[0].exit_slots == []


def test_an_exit_into_the_auto_slot_saves(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exit passes -1 through to the emulator, which resolves it, so the session is saved, not left up."""
    monkeypatch.setattr(settings, "DEV_MODE", True)
    _activate(client, broker_dirs)

    body = client.post(f"{API}/session/exit", params={"slot": -1}).json()

    assert body["status"] == "exited"
    assert fake_emulator[0].exit_slots == [-1]


def test_a_stop_without_a_state_ignores_the_slot_it_names(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`save=0` writes no state, so a slot -1 riding along never reaches the emulator."""
    monkeypatch.setattr(settings, "DEV_MODE", True)
    _activate(client, broker_dirs)

    body = client.post(f"{API}/session/exit", params={"slot": -1, "save": False}).json()

    assert body["status"] == "exited"
    assert fake_emulator[0].exit_slots == [None]


def test_a_state_route_refuses_an_emulator_that_died(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """A state route refuses an emulator that died."""
    _activate(client, broker_dirs)
    fake_emulator[0].running = False

    assert client.post(f"{API}/session/save-state", json={"slot": 1}).status_code == 409


def test_the_state_file_is_served_with_the_name_and_slot_romm_files_it_under(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator], tmp_path: Path
) -> None:
    """The state file is served with the name and slot RomM files it under."""
    _activate(client, broker_dirs)
    state = tmp_path / "GAME.03.p2s"
    state.write_bytes(b"state bytes")
    fake_emulator[0].state_file = state

    response = client.get(f"{API}/session/state-file")

    assert response.content == b"state bytes"
    assert response.headers["X-State-Filename"] == "GAME.03.p2s"
    assert response.headers["X-State-Slot"] == "3"


def test_note_state_handout_fires_before_the_read_that_moves_the_access_time(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The handout hook must arm before the read, not after it.

    A load's confirmation wait can sample the access-time move the instant it
    happens; arming the taint window only after the read returns leaves a gap
    where that same move reads as the load's own and confirms a resume that
    never actually landed.
    """
    _activate(client, broker_dirs)
    state = tmp_path / "GAME.03.p2s"
    state.write_bytes(b"state bytes")
    fake_emulator[0].state_file = state

    events: list[str] = []
    fake_emulator[0].note_state_handout = lambda: events.append("handout")
    original_read_bytes = Path.read_bytes

    def recording_read_bytes(self: Path) -> bytes:
        events.append("read")
        return original_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", recording_read_bytes)

    response = client.get(f"{API}/session/state-file")

    assert response.status_code == 200
    assert events == ["handout", "read"]


def test_an_empty_working_slot_serves_no_state_file(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """An empty working slot serves no state file."""
    _activate(client, broker_dirs)

    assert client.get(f"{API}/session/state-file").status_code == 404


def test_a_pushed_state_lands_under_the_name_the_emulator_chose(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator], tmp_path: Path
) -> None:
    """A pushed state lands under the name the emulator chose."""
    _activate(client, broker_dirs)
    target = tmp_path / "GAME.03.p2s"
    fake_emulator[0].state_file = target

    response = client.put(
        f"{API}/session/state-file", params={"filename": "GAME.01.p2s"}, content=b"pushed"
    )

    assert response.json() == {"status": "ok", "filename": "GAME.03.p2s", "slot": 3}
    assert target.read_bytes() == b"pushed"


def test_a_pushed_state_the_emulator_would_never_write_is_refused(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """A pushed state the emulator would never write is refused."""
    _activate(client, broker_dirs)
    fake_emulator[0].state_file = None

    response = client.put(
        f"{API}/session/state-file", params={"filename": "junk.bin"}, content=b"pushed"
    )

    assert response.status_code == 400


def test_an_empty_state_push_leaves_nothing_behind(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator], tmp_path: Path
) -> None:
    """An empty state push leaves nothing behind."""
    _activate(client, broker_dirs)
    target = tmp_path / "GAME.03.p2s"
    fake_emulator[0].state_file = target

    response = client.put(
        f"{API}/session/state-file", params={"filename": "GAME.01.p2s"}, content=b""
    )

    assert response.status_code == 400
    assert not target.exists()
    assert list(tmp_path.glob(".*.tmp")) == []


def test_a_pushed_state_that_opens_as_another_games_is_refused(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The route hands the emulator the state's first bytes, and writes nothing when it says no.

    The log line names the session's id and where it came from, so an
    operator can tell a wrong id from a wrong state.

    Args:
        client: The app's test client.
        broker_dirs: The patched broker directories.
        fake_emulator: The registry's fake emulator, as a one-element list.
        tmp_path: The per-test temporary directory.
        caplog: The pytest log capture fixture.
    """
    _activate(client, broker_dirs)
    fake_emulator[0].import_identity = imports.SessionIdentity("GZLE", "romm")
    target = tmp_path / "GAME.01.p2s"
    fake_emulator[0].state_file = target
    heads: list[bytes] = []

    def foreign(head: bytes) -> bool:
        """Record the head and call it another game's.

        Args:
            head: The state's first bytes.

        Returns:
            False, always.
        """
        heads.append(head)
        return False

    fake_emulator[0].check_state_bytes = foreign
    content = bytes(range(100))

    with caplog.at_level("WARNING"):
        response = client.put(
            f"{API}/session/state-file", params={"filename": "GAME.01.p2s"}, content=content
        )

    assert response.status_code == 400
    assert response.json()["detail"] == "state file belongs to another game"
    assert (
        "state-file push refused: GAME.01.p2s belongs to another game; session GZLE (from romm)"
        " - fix via PUT /api/roms/{id}/identity if RomM is wrong"
    ) in caplog.text
    assert heads == [content[: base.STATE_HEAD_BYTES]]
    assert not target.exists()
    assert list(tmp_path.glob(".*.tmp")) == []


def test_the_memory_card_routes_refuse_an_emulator_without_one(
    client: TestClient, fake_emulator: list[FakeEmulator]
) -> None:
    """The memory card routes refuse an emulator without a card."""
    response = client.get(f"{API}/session/memory-card", params={"emulator": "fake"})

    assert response.status_code == 400


def test_the_memory_card_routes_refuse_an_emulator_that_is_not_installed(client: TestClient) -> None:
    """The memory card routes refuse an emulator that is not installed."""
    response = client.get(f"{API}/session/memory-card", params={"emulator": "gameboy"})

    assert response.status_code == 422


def test_an_empty_card_push_is_refused(client: TestClient, fake_emulator: list[FakeEmulator]) -> None:
    """An empty card push is refused."""
    response = client.put(
        f"{API}/session/memory-card", params={"emulator": "fake"}, content=b""
    )

    assert response.status_code == 400


def test_an_import_is_stored_under_the_path_activate_takes(
    client: TestClient, broker_dirs: dict[str, Path]
) -> None:
    """An import is stored under the path activate takes."""
    body = client.put(f"{API}/session/imports/sess-1.zip", content=_zip({"a": b"x"})).json()

    assert body["path"] == str(broker_dirs["imports"] / "sess-1.zip")
    assert body["status"] == "stored"


def test_an_import_that_is_not_a_zip_is_refused(client: TestClient) -> None:
    """An import that is not a zip is refused."""
    response = client.put(f"{API}/session/imports/sess-1.zip", content=b"not a zip")

    assert response.status_code == 422


@pytest.mark.parametrize("name", ["sess-1.tar", ".hidden.zip"])
def test_an_import_that_is_not_a_plain_zip_name_is_refused(client: TestClient, name: str) -> None:
    """An import that is not a plain zip name is refused."""
    response = client.put(f"{API}/session/imports/{name}", content=_zip({"a": b"x"}))

    assert response.status_code == 400


@pytest.mark.parametrize("name", ["../escape.zip", "sub/dir.zip", "/abs.zip", ""])
def test_an_archive_name_carrying_path_structure_is_refused(name: str) -> None:
    """An archive name carrying path structure is refused."""
    from fastapi import HTTPException

    from webstation_broker.api import _archive_name

    with pytest.raises(HTTPException) as raised:
        _archive_name(name)
    assert raised.value.status_code == 400


def test_exports_list_newest_first(client: TestClient, broker_dirs: dict[str, Path]) -> None:
    """Exports list newest first."""
    import os

    old = broker_dirs["exports"] / "old.zip"
    new = broker_dirs["exports"] / "new.zip"
    old.write_bytes(b"old")
    new.write_bytes(b"new")
    os.utime(old, (1000, 1000))
    os.utime(new, (3000, 3000))

    names = [e["name"] for e in client.get(f"{API}/session/exports").json()["exports"]]

    assert names == ["new.zip", "old.zip"]


def test_an_export_downloads_and_then_deletes(client: TestClient, broker_dirs: dict[str, Path]) -> None:
    """An export downloads and then deletes."""
    (broker_dirs["exports"] / "sess-1.zip").write_bytes(b"archive")

    assert client.get(f"{API}/session/exports/sess-1.zip").content == b"archive"
    assert client.delete(f"{API}/session/exports/sess-1.zip").json()["status"] == "deleted"
    assert not (broker_dirs["exports"] / "sess-1.zip").exists()


def test_an_export_that_was_never_written_is_a_404(client: TestClient) -> None:
    """An export that was never written is a 404."""
    assert client.get(f"{API}/session/exports/gone.zip").status_code == 404


def test_context_resolves_the_controller_token(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """Context resolves the controller token."""
    token = _activate(client, broker_dirs).json()["url"].split("token=")[1]

    body = client.get(f"{API}/session/context", params={"token": token}).json()

    assert body["userRole"] == "controller"
    assert body["username"] == "Ana"
    assert body["gameName"] == "Game"
    assert body["iframeSrc"] == f"stream/#token={token}"


def test_context_resolves_a_viewer_token_to_their_permission(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """Context resolves a viewer token to their permission."""
    _activate(client, broker_dirs)
    url = client.post(
        f"{API}/session/join",
        json={"user": {"id": 7, "username": "bo"}, "permission": "readonly"},
    ).json()["url"]

    body = client.get(
        f"{API}/session/context", params={"token": url.split("token=")[1]}
    ).json()

    assert body["userRole"] == "viewer"
    assert body["userPermission"] == "readonly"


@pytest.mark.parametrize("params", [{}, {"token": "made-up"}])
def test_context_refuses_a_token_it_cannot_place(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    params: dict[str, str],
) -> None:
    """Context refuses a token it cannot place."""
    _activate(client, broker_dirs)

    assert client.get(f"{API}/session/context", params=params).status_code == 401


def _write_save_after_launch(path: Path, data: bytes) -> None:
    """Write a save file whose mtime is unambiguously later than the session baseline.

    The kernel stamps files with its coarse clock, which lags `time.time()` by up to a tick, so a
    file written straight after activate can carry an mtime earlier than the baseline the exit
    dump measures against and be left out of the delta. Pushing the mtime a second ahead keeps
    these tests about the delta logic rather than the host's clock granularity.

    Args:
        path: Where to write the file.
        data: Its contents.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    later = time.time() + 1
    os.utime(path, (later, later))


def test_exit_dumps_the_save_delta_and_retires_the_session(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exit dumps the save delta and retires the session."""
    monkeypatch.setattr(settings, "DEV_MODE", True)
    _activate(client, broker_dirs)
    _write_save_after_launch(fake_emulator[0].save_root / "saves" / "card.bin", b"played")

    body = client.post(f"{API}/session/exit").json()

    assert body["status"] == "exited"
    assert [f["path"] for f in body["save_dump"]["files"]] == ["saves/card.bin"]
    assert body["upload"]["mode"] == "report-only"
    assert fake_emulator[0].running is False
    assert session.SESSION is None


def test_activate_logs_how_long_the_launch_took(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A successful activate logs one line naming the session, the emulator and the launch time."""
    with caplog.at_level(logging.INFO, logger="webstation_broker.api"):
        session_id = _activate(client, broker_dirs).json()["session_id"]

    launched = [r.getMessage() for r in caplog.records if r.getMessage().startswith("activate: session")]
    assert len(launched) == 1
    assert session_id in launched[0]
    assert " launched " in launched[0]


def test_exit_outcome_survives_the_next_activate_on_the_status_route(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Status reports how the last exit ended, before and after the next activate.

    A failed upload has to stay visible until another exit replaces it, so a
    check polling status between games still sees it.
    """
    monkeypatch.setattr(settings, "DEV_MODE", True)
    _activate(client, broker_dirs)
    exited = client.post(f"{API}/session/exit").json()

    idle = client.get(f"{API}/session/status").json()
    _activate(client, broker_dirs)
    playing = client.get(f"{API}/session/status").json()

    assert idle["last_exit"]["session_id"] == exited["session_id"]
    assert idle["last_exit"]["upload"] == "report-only"
    assert idle["last_exit"]["dump_error"] is None
    assert idle["last_exit"]["duration_s"] >= 0
    assert playing["last_exit"] == idle["last_exit"]


def test_a_failed_upload_logs_the_exit_line_as_a_warning(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An exit whose archive never reached the parent logs `upload=failed` at WARNING."""
    _activate(client, broker_dirs)
    _write_save_after_launch(fake_emulator[0].save_root / "saves" / "card.bin", b"played")

    async def _refuse_upload(
        cb: Optional[dict[str, Any]], zip_bytes: bytes, filename: str, sess: dict[str, Any]
    ) -> dict[str, Any]:
        """Report an upload the parent would not take.

        Args:
            cb: The session's callback block.
            zip_bytes: The archive body.
            filename: The archive name.
            sess: The session the archive belongs to.

        Returns:
            A failed upload report.
        """
        return {"mode": "failed", "ok": False, "error": "connection refused"}

    monkeypatch.setattr(callback, "push_save_archive", _refuse_upload)

    with caplog.at_level(logging.INFO, logger="webstation_broker.api"):
        client.post(f"{API}/session/exit")

    done = [r for r in caplog.records if r.getMessage().startswith("exit: session")]
    assert [r.levelname for r in done] == ["WARNING"]
    assert "upload=failed" in done[0].getMessage()
    assert session.LAST_OUTCOME is not None
    assert session.LAST_OUTCOME["archive_path"] in done[0].getMessage()


def test_exit_reports_files_skipped_during_the_dump(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Files skipped mid-dump are named in the exit report, not just logged server-side."""
    monkeypatch.setattr(settings, "DEV_MODE", True)
    _activate(client, broker_dirs)
    root = fake_emulator[0].save_root
    kept = root / "saves" / "card.bin"
    _write_save_after_launch(kept, b"played")
    gone = root / "saves" / "gone.bin"

    def _listing(walk_root: Path, subtrees: tuple[str, ...]) -> list[Path]:
        return [kept, gone]

    monkeypatch.setattr(saves, "_iter_save_files", _listing)

    body = client.post(f"{API}/session/exit").json()

    assert body["save_dump"]["skipped_files"] == ["saves/gone.bin"]
    assert [f["path"] for f in body["save_dump"]["files"]] == ["saves/card.bin"]


def test_the_exit_archive_carries_a_manifest_romm_can_sort_by(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The exit archive carries a manifest naming the session and each member's kind."""
    monkeypatch.setattr(settings, "DEV_MODE", True)
    _activate(client, broker_dirs)
    root = fake_emulator[0].save_root
    _write_save_after_launch(root / "saves" / "card.bin", b"played")
    _write_save_after_launch(root / "states" / "game.p2s", b"state")

    body = client.post(f"{API}/session/exit").json()
    archive = Path(body["upload"]["would_send"]["archive_path"])
    with zipfile.ZipFile(archive) as zf:
        manifest = json.loads(zf.read(saves.MANIFEST_NAME))

    assert manifest["session"] == {
        "emulator": "fake",
        "core": None,
        "platform": "ps2",
        "rom_id": 5,
        "rom": "Game",
        "rom_file": str(_rom(broker_dirs)),
        "state_slot": 3,
    }
    assert {f["path"]: f["kind"] for f in manifest["files"]} == {
        "saves/card.bin": "save",
        "states/game.p2s": "state",
    }


def test_exit_leaves_the_state_readable_for_the_pull_that_follows(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator], tmp_path: Path
) -> None:
    """Exit leaves the state readable for the pull that follows."""
    _activate(client, broker_dirs)
    state = tmp_path / "GAME.03.p2s"
    state.write_bytes(b"final state")
    fake_emulator[0].state_file = state

    client.post(f"{API}/session/exit")

    # RomM comes back for the exit state after the teardown has answered, so
    # the retired emulator has to keep serving it.
    assert client.get(f"{API}/session/state-file").content == b"final state"


def test_the_controller_token_is_enough_to_exit(
    secret_client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """The controller token is enough to exit."""
    secret_client.headers["X-Broker-Secret"] = "s3cret"
    token = _activate(secret_client, broker_dirs).json()["url"].split("token=")[1]
    del secret_client.headers["X-Broker-Secret"]

    response = secret_client.post(f"{API}/session/exit", params={"token": token})

    assert response.status_code == 200


def test_a_stranger_cannot_exit_someone_else_session(
    secret_client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """A stranger cannot exit someone else's session."""
    secret_client.headers["X-Broker-Secret"] = "s3cret"
    _activate(secret_client, broker_dirs)
    del secret_client.headers["X-Broker-Secret"]

    response = secret_client.post(f"{API}/session/exit", params={"token": "made-up"})

    assert response.status_code == 403
    assert session.SESSION is not None


def test_exit_with_save_off_writes_no_state_but_still_dumps_the_saves(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exit with save off writes no state but still dumps the saves.

    A player leaving without saving gets no state written, and the game's own save data still
    travels: that progress is theirs either way.
    """
    monkeypatch.setattr(settings, "DEV_MODE", True)
    _activate(client, broker_dirs)
    _write_save_after_launch(fake_emulator[0].save_root / "saves" / "card.bin", b"played")

    body = client.post(f"{API}/session/exit", params={"save": "false"}).json()

    assert fake_emulator[0].exit_slots == [None]
    assert body["state_saved"] is False
    assert body["state_slot"] is None
    assert [f["path"] for f in body["save_dump"]["files"]] == ["saves/card.bin"]


def test_exit_carries_slot_zero_rather_than_falling_back_to_the_default(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """Exit carries slot zero rather than falling back to the default.

    Slot 0 is a real slot here, so a request asking for it has to arrive as 0 and not be mistaken
    for "nothing was asked for".
    """
    _activate(client, broker_dirs)

    client.post(f"{API}/session/exit", params={"slot": 0})

    assert fake_emulator[0].exit_slots == [0]


@pytest.mark.parametrize("prefix", [PREFIX, ""])
def test_starting_the_app_reaps_an_emulator_an_earlier_broker_left(
    prefix: str,
    pid_record: Path,
    sleeper: Callable[[], subprocess.Popen[bytes]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Starting the app reaps an emulator an earlier broker left.

    Exit answers 409 with no session, so a broker that comes back to an orphan can only kill it at
    startup. Both app shapes are checked because Starlette hands the lifespan to the served app,
    never to a mounted one.
    """
    monkeypatch.setattr(settings, "PREFIX", prefix)
    monkeypatch.setattr(settings, "BROKER_SECRET", "s3cret")
    proc = sleeper()
    base._record_pid("fake", proc.pid, SLEEPER_CMD)

    with TestClient(create_app()):
        pass

    assert proc.wait(timeout=10) == -signal.SIGTERM
    assert not pid_record.exists()


@pytest.mark.parametrize("prefix", [PREFIX, ""])
def test_starting_the_app_sweeps_the_scratch_dirs_every_caching_emulator_leaves(
    prefix: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Startup reclaims orphaned extraction scratch for every emulator that extracts.

    Scratch is otherwise only cleared by the next extraction, and a library
    whose games are already extracted may never run one again.
    """
    monkeypatch.setattr(settings, "PREFIX", prefix)
    monkeypatch.setattr(settings, "BROKER_SECRET", "s3cret")
    orphans = []
    for module in (shadps4, rpcs3, scummvm, ppsspp):
        cache = tmp_path / module.__name__.rsplit(".", 1)[-1]
        monkeypatch.setattr(module, "CACHE_DIR", cache)
        scratch = cache / extraction_cache._SCRATCH_DIR_NAME / "dead-run"
        scratch.mkdir(parents=True)
        (scratch / "leftover").write_bytes(b"x")
        orphans.append(scratch)

    with TestClient(create_app()):
        pass

    assert [o.exists() for o in orphans] == [False, False, False, False]


def test_exiting_nothing_is_a_conflict(client: TestClient) -> None:
    """Exiting with no session running is a conflict."""
    assert client.post(f"{API}/session/exit").status_code == 409


# ── callback.base_url scheme validation ─────────────────────────────────


def test_activate_refuses_a_non_http_callback_scheme(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """Activate refuses a non-http(s) callback scheme."""
    response = _activate(
        client, broker_dirs, callback={"base_url": "file:///etc/passwd", "token": "t"}
    )

    assert response.status_code == 422


def test_activate_accepts_an_http_callback_scheme(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Activate accepts an http(s) callback scheme."""
    monkeypatch.setattr(settings, "DEV_MODE", True)
    response = _activate(
        client, broker_dirs, callback={"base_url": "http://romm.example/api", "token": "t"}
    )
    assert response.status_code == 200

    body = client.post(f"{API}/session/exit").json()

    assert body["upload"]["callback"]["base_url"] == "http://romm.example/api"
    assert body["upload"]["callback"]["derived"] is False


def test_activate_accepts_no_callback_and_derives_one(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Activate with no callback derives one from the request origin."""
    monkeypatch.setattr(settings, "DEV_MODE", True)
    response = _activate(client, broker_dirs)
    assert response.status_code == 200

    body = client.post(f"{API}/session/exit").json()

    assert body["upload"]["callback"]["derived"] is True


# ── generic 500s that don't leak filesystem details ─────────────────────


def test_state_file_read_failure_reports_no_path_or_exception_text(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    tmp_path: Path,
) -> None:
    """A state-file read failure reports no path or exception text."""
    _activate(client, broker_dirs)
    blocker = tmp_path / "blocker"
    blocker.write_bytes(b"not a directory")
    fake_emulator[0].state_file = blocker / "state.bin"

    response = client.get(f"{API}/session/state-file")

    assert response.status_code == 500
    assert response.json()["detail"] == "could not read state file"
    assert str(blocker) not in response.text


def test_a_state_save_captures_the_frame_before_the_save_and_serves_it(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The frame is taken before the save is sent and served once the state is confirmed."""
    _activate(client, broker_dirs)
    order: list[str] = []
    monkeypatch.setattr(screenshot, "capture_frame", lambda: order.append("capture") or b"\x89PNG frame")
    real_save = fake_emulator[0].save_state
    fake_emulator[0].save_state = lambda slot: order.append("save") or real_save(slot)

    assert client.post(f"{API}/session/save-state", json={"slot": 0}).status_code == 200
    response = client.get(f"{API}/session/state-screenshot")

    assert order == ["capture", "save"]
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert response.content == b"\x89PNG frame"


def test_a_failed_state_save_keeps_the_previous_frame(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A save that fails leaves the frame of the state actually on disk in place."""
    _activate(client, broker_dirs)
    fake_emulator[0].state_screenshot = b"earlier frame"
    monkeypatch.setattr(screenshot, "capture_frame", lambda: b"new frame")
    fake_emulator[0].save_state = lambda slot: False

    assert client.post(f"{API}/session/save-state", json={"slot": 0}).json()["saved"] is False

    assert client.get(f"{API}/session/state-screenshot").content == b"earlier frame"


def test_a_save_whose_capture_failed_serves_no_frame(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
) -> None:
    """A confirmed save with no frame answers 404 rather than an older save's frame."""
    _activate(client, broker_dirs)
    fake_emulator[0].state_screenshot = b"earlier frame"

    client.post(f"{API}/session/save-state", json={"slot": 0})
    response = client.get(f"{API}/session/state-screenshot")

    assert response.status_code == 404
    assert response.json()["detail"] == "no state screenshot for slot"


def test_exit_with_a_save_captures_the_frame_and_keeps_it_for_the_pull(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The exit save gets a frame too, readable off the retired emulator afterwards."""
    _activate(client, broker_dirs)
    monkeypatch.setattr(screenshot, "capture_frame", lambda: b"exit frame")

    client.post(f"{API}/session/exit")

    assert client.get(f"{API}/session/state-screenshot").content == b"exit frame"


def test_exit_without_a_save_takes_no_frame(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An exit that writes no state has nothing to picture, so the capture is skipped."""
    _activate(client, broker_dirs)
    calls: list[str] = []
    monkeypatch.setattr(screenshot, "capture_frame", lambda: calls.append("capture") or b"frame")

    client.post(f"{API}/session/exit", params={"save": "0"})

    assert calls == []
    assert client.get(f"{API}/session/state-screenshot").status_code == 404


def test_an_exit_whose_state_save_failed_serves_no_frame(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A frame is only bound to a state that was actually written."""
    _activate(client, broker_dirs)
    monkeypatch.setattr(screenshot, "capture_frame", lambda: b"frame")
    fake_emulator[0].save_and_exit = lambda slot: fake_emulator[0].stop() or {
        "state_saved": False,
        "state_slot": None,
        "state_file": None,
    }

    client.post(f"{API}/session/exit")

    assert client.get(f"{API}/session/state-screenshot").status_code == 404


def test_state_file_write_failure_reports_no_path_or_exception_text(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    tmp_path: Path,
) -> None:
    """A state-file write failure reports no path or exception text."""
    _activate(client, broker_dirs)
    blocker = tmp_path / "blocker"
    blocker.write_bytes(b"not a directory")
    fake_emulator[0].state_file = blocker / "GAME.03.p2s"

    response = client.put(
        f"{API}/session/state-file", params={"filename": "GAME.01.p2s"}, content=b"pushed"
    )

    assert response.status_code == 500
    assert response.json()["detail"] == "could not write state file"
    assert str(blocker) not in response.text


def test_activate_records_a_multiplayer_session(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """Activate records a multiplayer session."""
    _activate(client, broker_dirs, multiplayer=True)

    assert session.SESSION["multiplayer"] is True


def test_activate_defaults_to_a_solo_session(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """Activate defaults to a solo session."""
    _activate(client, broker_dirs)

    assert session.SESSION["multiplayer"] is False


def test_context_tells_the_room_which_kind_of_session_it_is(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """Context tells the room which kind of session it is."""
    _activate(client, broker_dirs, multiplayer=True)
    token = session.SESSION["controller_token"]

    body = client.get(f"{API}/session/context", params={"token": token}).json()

    assert body["multiplayer"] is True


def test_context_reports_a_solo_session_as_such(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """Context reports a solo session as such."""
    _activate(client, broker_dirs)
    token = session.SESSION["controller_token"]

    body = client.get(f"{API}/session/context", params={"token": token}).json()

    assert body["multiplayer"] is False


def test_the_controller_can_mint_an_invite_link(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """The controller can mint an invite link.

    The link is the session's shareable one for that permission: the same on every call, and it
    seats nobody until someone opens it.
    """
    _activate(client, broker_dirs)
    token = session.SESSION["controller_token"]

    body = client.post(
        f"{API}/session/invite",
        params={"token": token},
        json={"permission": "participant"},
    ).json()
    again = client.post(
        f"{API}/session/invite",
        params={"token": token},
        json={"permission": "participant"},
    ).json()

    assert body["url"].startswith(f"{PREFIX}/?invite=")
    assert token not in body["url"]
    assert again["url"] == body["url"]
    assert session.SESSION["viewers"] == []


def test_each_arrival_on_an_invite_link_gets_its_own_seat(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """Each arrival on an invite link gets its own seat.

    One link goes to every friend; the context route is what seats each of them, with the link's
    permission and a personal token of their own.
    """
    _activate(client, broker_dirs)
    token = session.SESSION["controller_token"]
    url = client.post(
        f"{API}/session/invite",
        params={"token": token},
        json={"permission": "readonly"},
    ).json()["url"]
    invite = url.split("invite=")[1]

    first = client.get(f"{API}/session/context", params={"invite": invite}).json()
    second = client.get(f"{API}/session/context", params={"invite": invite}).json()

    assert first["userRole"] == "viewer"
    assert first["userPermission"] == "readonly"
    assert first["userToken"] != second["userToken"]
    assert len(session.SESSION["viewers"]) == 2
    # The seat token handed back is a real seat from then on.
    assert client.get(f"{API}/session/context", params={"token": first["userToken"]}).status_code == 200


def test_a_disconnected_arrival_is_reclaimed_at_the_room_cap(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An arrival at the room cap reclaims a disconnected anonymous seat rather than piling up."""
    monkeypatch.setattr(settings, "MAX_ROOM_VIEWERS", 1)
    _activate(client, broker_dirs)
    token = session.SESSION["controller_token"]
    url = client.post(
        f"{API}/session/invite",
        params={"token": token},
        json={"permission": "readonly"},
    ).json()["url"]
    invite = url.split("invite=")[1]
    first = client.get(f"{API}/session/context", params={"invite": invite}).json()
    # Past the grace a just-minted seat gets, so the seat reads as one whose
    # user left rather than one whose browser is still loading.
    session.SESSION["viewers"][0]["last_seen"] = 0.0

    response = client.get(f"{API}/session/context", params={"invite": invite})

    assert response.status_code == 200
    assert response.json()["userToken"] != first["userToken"]
    assert len(session.SESSION["viewers"]) == 1


def test_a_non_ascii_invite_is_refused_not_crashed(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
) -> None:
    """A non-ASCII invite gets a 401 rather than a 500 from the token comparison."""
    _activate(client, broker_dirs)
    client.post(
        f"{API}/session/invite",
        params={"token": session.SESSION["controller_token"]},
        json={"permission": "readonly"},
    )

    response = client.get(f"{API}/session/context", params={"invite": "é"})

    assert response.status_code == 401


def test_an_arrival_past_the_room_cap_gets_a_429_when_nothing_is_reclaimable(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An arrival past the room cap gets a 429 when the seat holding it is a named user."""
    monkeypatch.setattr(settings, "MAX_ROOM_VIEWERS", 1)
    _activate(client, broker_dirs)
    client.post(
        f"{API}/session/join",
        json={"permission": "participant", "user": {"id": 7, "username": "ana"}},
    )

    response = client.post(f"{API}/session/join", json={"permission": "participant"})

    assert response.status_code == 429
    assert len(session.SESSION["viewers"]) == 1


def test_an_unknown_invite_token_is_refused(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """An unknown invite token is refused."""
    _activate(client, broker_dirs)

    response = client.get(f"{API}/session/context", params={"invite": "nope"})

    assert response.status_code == 401
    assert session.SESSION["viewers"] == []


def test_an_invite_works_on_a_solo_session(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """An invite works on a solo session.

    The switch governs discovery and comms, never the link.
    """
    _activate(client, broker_dirs, multiplayer=False)
    token = session.SESSION["controller_token"]

    response = client.post(
        f"{API}/session/invite",
        params={"token": token},
        json={"permission": "participant"},
    )

    assert response.status_code == 200


def test_a_viewer_cannot_mint_invites(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """A viewer cannot mint invites."""
    _activate(client, broker_dirs)
    viewer = client.post(
        f"{API}/session/join", json={"permission": "participant"}
    ).json()
    viewer_token = session.SESSION["viewers"][0]["token"]
    assert viewer["username"]

    response = client.post(
        f"{API}/session/invite",
        params={"token": viewer_token},
        json={"permission": "participant"},
    )

    assert response.status_code == 403


def test_inviting_into_nothing_is_a_conflict(client: TestClient) -> None:
    """Inviting with no session running is a conflict."""
    response = client.post(
        f"{API}/session/invite",
        params={"token": "whatever"},
        json={"permission": "participant"},
    )

    assert response.status_code == 409


def test_an_invite_with_an_unknown_permission_is_refused(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """An invite with an unknown permission is refused."""
    _activate(client, broker_dirs)
    token = session.SESSION["controller_token"]

    response = client.post(
        f"{API}/session/invite",
        params={"token": token},
        json={"permission": "admin"},
    )

    assert response.status_code == 422


class TestSwapDisc:
    """Changing the mounted disc mid-session."""

    def _disc(self, broker_dirs: dict[str, Path], name: str = "Game (Disc 2).chd") -> Path:
        """Write a placeholder disc image into the redirected library.

        Args:
            broker_dirs: The redirected ROM root and archive directories.
            name: File name to create under the ROM root.

        Returns:
            The path of the written disc.
        """
        disc = broker_dirs["roms"] / name
        disc.write_bytes(b"disc")
        return disc

    def _session(self, secret_client: TestClient, broker_dirs: dict[str, Path]) -> None:
        """Activate a session on the secret-guarded client.

        `_activate` sends no secret header of its own, so the header goes on the client first, the
        way test_the_right_secret_gets_through does.

        Args:
            secret_client: The client guarded by the broker secret.
            broker_dirs: The redirected ROM root and archive directories.
        """
        secret_client.headers["X-Broker-Secret"] = "s3cret"
        assert _activate(secret_client, broker_dirs).status_code == 200

    def test_a_swap_reaches_the_emulator(
        self, secret_client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
    ) -> None:
        """A swap reaches the emulator with the resolved disc path."""
        self._session(secret_client, broker_dirs)
        disc = self._disc(broker_dirs)
        r = secret_client.post(
            f"{API}/session/swap-disc", json={"path": str(disc)}
        )
        assert r.status_code == 200
        assert r.json()["status"] == "ok"
        assert fake_emulator[0].swapped_discs == [disc.resolve()]

    def test_a_refused_swap_is_a_bad_gateway(
        self, secret_client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
    ) -> None:
        """A swap the emulator refuses is a 502."""
        self._session(secret_client, broker_dirs)
        fake_emulator[0].swap_ok = False
        r = secret_client.post(
            f"{API}/session/swap-disc",
            json={"path": str(self._disc(broker_dirs))},
        )
        assert r.status_code == 502

    def test_a_disc_outside_the_rom_root_is_rejected(
        self,
        secret_client: TestClient,
        broker_dirs: dict[str, Path],
        fake_emulator: list[FakeEmulator],
        tmp_path: Path,
    ) -> None:
        """A disc outside the ROM root is rejected."""
        self._session(secret_client, broker_dirs)
        outside = tmp_path / "elsewhere.chd"
        outside.write_bytes(b"x")
        r = secret_client.post(
            f"{API}/session/swap-disc", json={"path": str(outside)}
        )
        assert r.status_code == 400

    def test_a_missing_disc_is_a_not_found(
        self, secret_client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
    ) -> None:
        """A missing disc is a 404."""
        self._session(secret_client, broker_dirs)
        r = secret_client.post(
            f"{API}/session/swap-disc",
            json={"path": str(broker_dirs["roms"] / "nope.chd")},
        )
        assert r.status_code == 404

    def test_an_emulator_without_a_tray_is_refused(
        self, secret_client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
    ) -> None:
        """An emulator without a disc tray is refused."""
        self._session(secret_client, broker_dirs)
        fake_emulator[0].supports_disc_swap = False
        r = secret_client.post(
            f"{API}/session/swap-disc",
            json={"path": str(self._disc(broker_dirs))},
        )
        assert r.status_code == 400

    def test_no_session_means_no_swap(self, secret_client: TestClient, broker_dirs: dict[str, Path]) -> None:
        """No session means no swap."""
        secret_client.headers["X-Broker-Secret"] = "s3cret"
        r = secret_client.post(
            f"{API}/session/swap-disc",
            json={"path": str(self._disc(broker_dirs))},
        )
        assert r.status_code == 409

    def test_the_route_needs_the_broker_secret(
        self, secret_client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
    ) -> None:
        """The swap route needs the broker secret."""
        self._session(secret_client, broker_dirs)
        del secret_client.headers["X-Broker-Secret"]
        r = secret_client.post(
            f"{API}/session/swap-disc",
            json={"path": str(self._disc(broker_dirs))},
        )
        assert r.status_code == 403

    def test_a_disc_under_a_symlinked_library_root_is_accepted(
        self,
        secret_client: TestClient,
        broker_dirs: dict[str, Path],
        fake_emulator: list[FakeEmulator],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """A library root reached through a symlink still contains its own discs.

        The path RomM sends is resolved before the check, so a root left
        unresolved never matches and every swap on such a container is refused.
        """
        self._session(secret_client, broker_dirs)
        disc = self._disc(broker_dirs)
        link = tmp_path / "romm-link"
        link.symlink_to(broker_dirs["roms"])
        monkeypatch.setattr(settings, "ROM_ROOT", link)

        r = secret_client.post(
            f"{API}/session/swap-disc", json={"path": str(link / disc.name)}
        )

        assert r.status_code == 200
        assert fake_emulator[0].swapped_discs == [disc.resolve()]


class TestMenuToggle:
    """POST /session/menu, the room's button into the emulator's own menu."""

    def _session(self, secret_client: TestClient, broker_dirs: dict[str, Path]) -> str:
        """Activate a session on the secret-guarded client, then drop the secret.

        Args:
            secret_client: The client guarded by the broker secret.
            broker_dirs: The redirected ROM root and archive directories.

        Returns:
            The controller token.
        """
        secret_client.headers["X-Broker-Secret"] = "s3cret"
        token = _activate(secret_client, broker_dirs).json()["url"].split("token=")[1]
        del secret_client.headers["X-Broker-Secret"]
        return token

    def test_the_controller_token_toggles_the_menu(
        self, secret_client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
    ) -> None:
        """The controller's own token is enough; the room never holds the secret."""
        token = self._session(secret_client, broker_dirs)

        r = secret_client.post(f"{API}/session/menu", params={"token": token})

        assert r.status_code == 200
        assert r.json()["status"] == "ok"
        assert fake_emulator[0].menu_toggles == 1

    def test_the_broker_secret_toggles_the_menu(
        self, secret_client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
    ) -> None:
        """RomM's secret is accepted the same way it is on exit."""
        self._session(secret_client, broker_dirs)

        r = secret_client.post(f"{API}/session/menu", headers={"X-Broker-Secret": "s3cret"})

        assert r.status_code == 200
        assert fake_emulator[0].menu_toggles == 1

    @pytest.mark.parametrize("permission", ["participant", "readonly"])
    def test_a_viewer_token_is_refused(
        self,
        secret_client: TestClient,
        broker_dirs: dict[str, Path],
        fake_emulator: list[FakeEmulator],
        permission: str,
    ) -> None:
        """A viewer's seat token, even one with input, cannot reach the menu.

        Args:
            secret_client: The client guarded by the broker secret.
            broker_dirs: The redirected ROM root and archive directories.
            fake_emulator: The fake the session runs.
            permission: The viewer's seat permission.
        """
        self._session(secret_client, broker_dirs)
        url = secret_client.post(
            f"{API}/session/join",
            headers={"X-Broker-Secret": "s3cret"},
            json={"user": {"id": 7, "username": "bo"}, "permission": permission},
        ).json()["url"]

        r = secret_client.post(f"{API}/session/menu", params={"token": url.split("token=")[1]})

        assert r.status_code == 403
        assert fake_emulator[0].menu_toggles == 0

    @pytest.mark.parametrize("params", [{}, {"token": "made-up"}])
    def test_no_credential_is_refused(
        self,
        secret_client: TestClient,
        broker_dirs: dict[str, Path],
        fake_emulator: list[FakeEmulator],
        params: dict[str, str],
    ) -> None:
        """Neither a controller token nor the secret is a 403.

        Args:
            secret_client: The client guarded by the broker secret.
            broker_dirs: The redirected ROM root and archive directories.
            fake_emulator: The fake the session runs.
            params: The query the request carries.
        """
        self._session(secret_client, broker_dirs)

        assert secret_client.post(f"{API}/session/menu", params=params).status_code == 403
        assert fake_emulator[0].menu_toggles == 0

    def test_an_emulator_without_a_menu_is_refused(
        self, secret_client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
    ) -> None:
        """An emulator that never opted in is a 400, and nothing is sent to it."""
        token = self._session(secret_client, broker_dirs)
        fake_emulator[0].supports_menu = False

        r = secret_client.post(f"{API}/session/menu", params={"token": token})

        assert r.status_code == 400
        assert fake_emulator[0].menu_toggles == 0

    def test_a_dead_emulator_is_a_conflict(
        self, secret_client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
    ) -> None:
        """An emulator that is no longer running is a 409."""
        token = self._session(secret_client, broker_dirs)
        fake_emulator[0].running = False

        r = secret_client.post(f"{API}/session/menu", params={"token": token})

        assert r.status_code == 409

    def test_no_session_means_no_menu(self, secret_client: TestClient) -> None:
        """No session is a 409, once the secret is through."""
        r = secret_client.post(f"{API}/session/menu", headers={"X-Broker-Secret": "s3cret"})

        assert r.status_code == 409

    def test_a_refused_toggle_is_a_bad_gateway(
        self, secret_client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
    ) -> None:
        """A toggle the emulator did not take is a 502."""
        token = self._session(secret_client, broker_dirs)
        fake_emulator[0].menu_ok = False

        r = secret_client.post(f"{API}/session/menu", params={"token": token})

        assert r.status_code == 502

    def test_context_names_the_emulator_the_room_shows_the_button_for(
        self, secret_client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
    ) -> None:
        """`emulator` is the running emulator's name, which the room checks."""
        token = self._session(secret_client, broker_dirs)

        ctx = secret_client.get(f"{API}/session/context", params={"token": token}).json()

        assert ctx["emulator"] == fake_emulator[0].name
        assert "supportsMenu" not in ctx


class TestCoreOptionsResetRoute:
    """POST /retroarch/reset-options, the room's button to reset core options."""

    URL = f"{API}/retroarch/reset-options"
    """The route under test."""

    def _session(self, secret_client: TestClient, broker_dirs: dict[str, Path]) -> str:
        """Activate a session on the secret-guarded client, then drop the secret.

        Args:
            secret_client: The client guarded by the broker secret.
            broker_dirs: The redirected ROM root and archive directories.

        Returns:
            The controller token.
        """
        secret_client.headers["X-Broker-Secret"] = "s3cret"
        token = _activate(secret_client, broker_dirs).json()["url"].split("token=")[1]
        del secret_client.headers["X-Broker-Secret"]
        return token

    def test_the_controller_token_is_accepted(
        self, secret_client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
    ) -> None:
        """The controller's own token asks for the reset; the answer is 202 pending."""
        token = self._session(secret_client, broker_dirs)

        r = secret_client.post(self.URL, params={"token": token})

        assert r.status_code == 202
        assert r.json() == {"status": "pending"}
        assert fake_emulator[0].reset_requests == 1

    def test_the_broker_secret_is_accepted(
        self, secret_client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
    ) -> None:
        """RomM's secret is accepted the same way it is on the menu route."""
        self._session(secret_client, broker_dirs)

        r = secret_client.post(self.URL, headers={"X-Broker-Secret": "s3cret"})

        assert r.status_code == 202
        assert fake_emulator[0].reset_requests == 1

    def test_a_stopped_emulator_still_takes_the_request(
        self, secret_client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
    ) -> None:
        """The request only leaves a marker, so the process need not be running."""
        token = self._session(secret_client, broker_dirs)
        fake_emulator[0].running = False

        assert secret_client.post(self.URL, params={"token": token}).status_code == 202

    @pytest.mark.parametrize("permission", ["participant", "readonly"])
    def test_a_viewer_token_is_refused(
        self,
        secret_client: TestClient,
        broker_dirs: dict[str, Path],
        fake_emulator: list[FakeEmulator],
        permission: str,
    ) -> None:
        """A viewer's seat token, even one with input, cannot reset shared options.

        Args:
            secret_client: The client guarded by the broker secret.
            broker_dirs: The redirected ROM root and archive directories.
            fake_emulator: The fake the session runs.
            permission: The viewer's seat permission.
        """
        self._session(secret_client, broker_dirs)
        url = secret_client.post(
            f"{API}/session/join",
            headers={"X-Broker-Secret": "s3cret"},
            json={"user": {"id": 7, "username": "bo"}, "permission": permission},
        ).json()["url"]

        r = secret_client.post(self.URL, params={"token": url.split("token=")[1]})

        assert r.status_code == 403
        assert fake_emulator[0].reset_requests == 0

    @pytest.mark.parametrize("params", [{}, {"token": "made-up"}])
    def test_no_credential_is_refused(
        self,
        secret_client: TestClient,
        broker_dirs: dict[str, Path],
        fake_emulator: list[FakeEmulator],
        params: dict[str, str],
    ) -> None:
        """Neither a controller token nor the secret is a 403.

        Args:
            secret_client: The client guarded by the broker secret.
            broker_dirs: The redirected ROM root and archive directories.
            fake_emulator: The fake the session runs.
            params: The query the request carries.
        """
        self._session(secret_client, broker_dirs)

        assert secret_client.post(self.URL, params=params).status_code == 403
        assert fake_emulator[0].reset_requests == 0

    def test_an_emulator_without_core_options_is_refused(
        self, secret_client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
    ) -> None:
        """An emulator that never opted in is a 400, and nothing is recorded."""
        token = self._session(secret_client, broker_dirs)
        fake_emulator[0].supports_settings_reset = False

        r = secret_client.post(self.URL, params={"token": token})

        assert r.status_code == 400
        assert r.json()["detail"] == "emulator has no core options to reset"
        assert fake_emulator[0].reset_requests == 0

    def test_no_session_is_a_conflict(self, secret_client: TestClient) -> None:
        """No session is a 409, once the secret is through."""
        r = secret_client.post(self.URL, headers={"X-Broker-Secret": "s3cret"})

        assert r.status_code == 409

    def test_a_busy_session_is_a_conflict(
        self, secret_client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
    ) -> None:
        """The request waits its turn behind exit and activate like every session operation."""
        token = self._session(secret_client, broker_dirs)
        assert api._SESSION_LOCK.acquire(blocking=False)
        try:
            r = secret_client.post(self.URL, params={"token": token})
        finally:
            api._SESSION_LOCK.release()

        assert r.status_code == 409
        assert fake_emulator[0].reset_requests == 0

    def test_a_request_that_cannot_be_recorded_is_a_server_error(
        self, secret_client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
    ) -> None:
        """A marker write failure is a 500, not a false pending."""
        token = self._session(secret_client, broker_dirs)
        fake_emulator[0].reset_fails = True

        assert secret_client.post(self.URL, params={"token": token}).status_code == 500

    def test_context_carries_both_flags(
        self, secret_client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
    ) -> None:
        """The room learns whether to show the button and whether a reset is waiting."""
        token = self._session(secret_client, broker_dirs)

        before = secret_client.get(f"{API}/session/context", params={"token": token}).json()
        secret_client.post(self.URL, params={"token": token})
        after = secret_client.get(f"{API}/session/context", params={"token": token}).json()

        assert before["supportsSettingsReset"] is True
        assert before["settingsResetPending"] is False
        assert after["settingsResetPending"] is True

    def test_context_flags_are_false_for_an_emulator_without_core_options(
        self, secret_client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
    ) -> None:
        """An emulator that never opted in reports neither the button nor a pending reset."""
        token = self._session(secret_client, broker_dirs)
        fake_emulator[0].supports_settings_reset = False
        fake_emulator[0].reset_requests = 1

        ctx = secret_client.get(f"{API}/session/context", params={"token": token}).json()

        assert ctx["supportsSettingsReset"] is False
        assert ctx["settingsResetPending"] is False


class _RoomSocket:
    """A stand-in for a seated member's room socket that records what it is sent.

    Attributes:
        client_state: What the room fanout checks before sending; always connected.
        application_state: The server side of the same check; always connected.
        sent: Every payload this seat received, in order.
    """

    def __init__(self) -> None:
        """Build a connected socket with nothing sent to it yet."""
        self.client_state = WebSocketState.CONNECTED
        self.application_state = WebSocketState.CONNECTED
        self.sent: list[dict[str, Any]] = []

    async def send_json(self, payload: dict[str, Any]) -> None:
        """Record a payload sent to this seat.

        Args:
            payload: The JSON message the broker produced.
        """
        self.sent.append(payload)

    async def close(self, code: int = 1000) -> None:
        """Accept the close the session teardown sends.

        Args:
            code: The close code; unused.
        """


def _seat_room_sockets() -> tuple[_RoomSocket, _RoomSocket]:
    """Seat a recording socket as the controller and another as an invite guest.

    Returns:
        The controller's socket and the guest's socket.
    """
    controller = _RoomSocket()
    guest = _RoomSocket()
    session.ROOM["controller"] = {"websocket": controller, "outbox": Outbox(controller, "host")}
    session.ROOM["viewers"] = {
        "guest-token": {"websocket": guest, "outbox": Outbox(guest, "guest")}
    }
    return controller, guest


def _chat_messages(socket: _RoomSocket) -> list[str]:
    """List the chat bodies a seat received.

    Args:
        socket: The recording socket to read.

    Returns:
        Every chat message body, in the order it arrived.
    """
    return [m["message"] for m in socket.sent if m.get("type") == "chat_message"]


def test_a_failed_save_dump_is_not_reported_as_a_successful_no_op(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
) -> None:
    """A dump that failed is reported as a failure, not as a session with nothing to save.

    Both produce no archive, and calling that a success is what has RomM file
    the session as saved and drop save data it never received.
    """
    _activate(client, broker_dirs)
    shutil.rmtree(fake_emulator[0].save_root)

    body = client.post(f"{API}/session/exit").json()

    assert body["upload"]["mode"] == "failed"
    assert body["upload"]["ok"] is False
    assert "save dump failed" in body["upload"]["error"]
    assert body["save_dump"]["error"]


def test_the_empty_dump_report_matches_the_build_save_archive_shape(tmp_path: Path) -> None:
    """The two report shapes stay identical, since the exit path reads them interchangeably."""
    real = saves.build_save_archive(tmp_path, ("saves",), baseline=0)

    assert api._empty_dump("boom").keys() == real.keys()


def test_a_session_that_saved_nothing_still_reports_a_clean_exit(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
) -> None:
    """A session that wrote no saves is a skipped upload, which is still a success."""
    _activate(client, broker_dirs)

    body = client.post(f"{API}/session/exit").json()

    assert body["upload"]["mode"] == "skipped"
    assert body["upload"]["ok"] is True
    assert body["save_dump"]["error"] is None


def test_a_second_activate_arriving_mid_launch_is_refused(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """An activate arriving while another is still launching is refused rather than run.

    Holding the lock stands in for the first caller being somewhere between the
    409 gate and the session it has not written yet, which is the whole window
    in which two emulators can end up sharing one screen.
    """
    assert api._SESSION_LOCK.acquire(blocking=False)
    try:
        response = _activate(client, broker_dirs)
    finally:
        api._SESSION_LOCK.release()

    assert response.status_code == 409
    assert fake_emulator == []


def test_a_rom_under_a_symlinked_library_root_is_accepted(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A library root reached through a symlink still contains its own ROMs.

    The incoming path is resolved before the containment check, so a root left
    unresolved never matches and every launch on such a container is refused.
    """
    rom = _rom(broker_dirs)
    link = tmp_path / "romm-link"
    link.symlink_to(broker_dirs["roms"])
    monkeypatch.setattr(settings, "ROM_ROOT", link)

    response = _activate(
        client,
        broker_dirs,
        rom={"id": 5, "name": "Game", "platform": "ps2", "path": str(link / rom.name)},
    )

    assert response.status_code == 200
    assert fake_emulator[0].launched[0] == rom.resolve()


def test_a_join_says_when_selkies_never_took_the_seat(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A join whose token push was refused says so, rather than handing back a seat that cannot stream."""
    _activate(client, broker_dirs)

    async def _refuse(_session: dict[str, Any]) -> bool:
        """Refuse the push.

        Args:
            _session: The session whose tokens would have been pushed.

        Returns:
            Always False.
        """
        return False

    monkeypatch.setattr(selkies, "push_tokens", _refuse)

    body = client.post(f"{API}/session/join", json={"permission": "participant"}).json()

    assert body["selkies_tokens_pushed"] is False


def test_exit_reports_stream_tokens_it_could_not_clear(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exit reports a token set selkies would not empty, so a live credential is not left unnoticed."""
    _activate(client, broker_dirs)

    async def _refuse() -> bool:
        """Refuse the clear.

        Returns:
            Always False.
        """
        return False

    monkeypatch.setattr(selkies, "clear_tokens", _refuse)

    body = client.post(f"{API}/session/exit").json()

    assert body["selkies_tokens_cleared"] is False


def test_the_room_gets_its_grace_period_before_the_tokens_go(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The token clear waits out the grace period, so browsers can drop the stream first."""
    monkeypatch.setattr(api, "TOKEN_CLEAR_GRACE_SECONDS", 0.3)
    _activate(client, broker_dirs)
    cleared_at: list[float] = []

    async def _record() -> bool:
        """Record when the clear ran.

        Returns:
            Always True.
        """
        cleared_at.append(time.monotonic())
        return True

    monkeypatch.setattr(selkies, "clear_tokens", _record)
    started = time.monotonic()

    client.post(f"{API}/session/exit")

    assert cleared_at
    assert cleared_at[0] - started >= 0.3


def test_the_exit_summary_keeps_paths_urls_and_errors_off_the_invite_seats(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The room summary names no container path, callback URL or upload error; the controller gets those.

    An invite link seats anonymous guests, and the container layout and the
    parent's endpoints are not theirs to read.
    """

    async def _refuse(
        _cb: Optional[dict[str, Any]],
        _zip_bytes: bytes,
        _name: str,
        _sess: dict[str, Any],
    ) -> dict[str, Any]:
        """Report the upload as refused by the parent.

        Args:
            _cb: The session callback block.
            _zip_bytes: The archive that would have been sent.
            _name: The archive filename.
            _sess: The session being exited.

        Returns:
            A failed upload report naming the endpoint and the error.
        """
        return {
            "mode": "failed",
            "ok": False,
            "url": "https://romm.example/api/webstation/saves",
            "error": "connection refused",
        }

    monkeypatch.setattr(callback, "push_save_archive", _refuse)
    _activate(client, broker_dirs)
    _write_save_after_launch(fake_emulator[0].save_root / "saves" / "card.bin", b"played")
    controller, guest = _seat_room_sockets()

    body = client.post(f"{API}/session/exit").json()
    archive_path = body["save_dump"]["archive_path"]

    assert archive_path
    seen_by_guest = " ".join(_chat_messages(guest))
    assert archive_path not in seen_by_guest
    assert "romm.example" not in seen_by_guest
    assert "connection refused" not in seen_by_guest
    seen_by_controller = " ".join(_chat_messages(controller))
    assert archive_path in seen_by_controller
    assert "connection refused" in seen_by_controller


def test_a_refused_sram_flush_is_flagged_to_the_controller(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An exit report with `sram_flushed: False` tells the controller the upload may be stale.

    The dump ships whatever is already on disk either way, so a refused
    flush means the room's "saves uploaded" message would otherwise read as
    success while shipping save data from before this session.
    """
    monkeypatch.setattr(settings, "DEV_MODE", True)
    _activate(client, broker_dirs)
    real_save_and_exit = fake_emulator[0].save_and_exit

    def _refused_flush(slot: Optional[int]) -> dict[str, Any]:
        return {**real_save_and_exit(slot), "sram_flushed": False}

    monkeypatch.setattr(fake_emulator[0], "save_and_exit", _refused_flush)
    controller, guest = _seat_room_sockets()

    body = client.post(f"{API}/session/exit").json()

    assert body["sram_flushed"] is False
    seen_by_controller = " ".join(_chat_messages(controller))
    assert "refused to flush" in seen_by_controller
    assert "refused to flush" not in " ".join(_chat_messages(guest))


def test_two_state_pushes_never_share_a_staging_file(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Each state push stages under its own name, so no two can interleave into one file.

    A shared staging name lets a second push write into the first one's file
    and the rename then publishes the mixture as a state.
    """
    _activate(client, broker_dirs)
    target = tmp_path / "GAME.03.p2s"
    fake_emulator[0].state_file = target
    staged: list[str] = []
    real_replace = os.replace

    def _spy(src: Path, dst: Path) -> None:
        """Record the staging path a push published from.

        Args:
            src: The staged file being renamed.
            dst: Where it is renamed to.
        """
        staged.append(str(src))
        real_replace(src, dst)

    monkeypatch.setattr(api.os, "replace", _spy)
    for content in (b"first", b"second"):
        response = client.put(
            f"{API}/session/state-file", params={"filename": "GAME.01.p2s"}, content=content
        )
        assert response.status_code == 200

    assert len(set(staged)) == 2
    assert target.read_bytes() == b"second"
    assert list(tmp_path.glob(".*.tmp")) == []


@pytest.mark.parametrize("method", ["get", "put"])
def test_the_memory_card_cannot_be_touched_while_a_session_runs(
    method: str,
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
) -> None:
    """Neither card route runs mid-session: the emulator holds the card open for the whole game.

    Capture reads a card caught mid-write, and replace corrupts it outright.
    """
    _activate(client, broker_dirs)
    params = {"emulator": "pcsx2"}

    if method == "get":
        response = client.get(f"{API}/session/memory-card", params=params)
    else:
        response = client.put(
            f"{API}/session/memory-card", params=params, content=_zip({"a": b"x"})
        )

    assert response.status_code == 409
    assert list(broker_dirs["imports"].iterdir()) == []


def test_a_stored_import_leaves_no_staging_file_behind(
    client: TestClient, broker_dirs: dict[str, Path]
) -> None:
    """A stored import leaves only the archive activate is pointed at."""
    response = client.put(f"{API}/session/imports/sess-1.zip", content=_zip({"a": b"x"}))

    assert response.status_code == 200
    assert [p.name for p in broker_dirs["imports"].iterdir()] == ["sess-1.zip"]


def test_a_refused_import_leaves_nothing_on_disk(
    client: TestClient, broker_dirs: dict[str, Path]
) -> None:
    """An import refused for not being a zip leaves nothing staged."""
    response = client.put(f"{API}/session/imports/sess-1.zip", content=b"not a zip at all")

    assert response.status_code == 422
    assert list(broker_dirs["imports"].iterdir()) == []


def test_an_oversized_import_is_refused_without_keeping_the_body(
    client: TestClient, broker_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An import over the size limit is refused and nothing it sent is kept."""
    monkeypatch.setattr(saves, "SAVE_FILE_MAX_BYTES", 16)

    response = client.put(
        f"{API}/session/imports/sess-1.zip", content=_zip({"a": b"x" * 4096})
    )

    assert response.status_code == 413
    assert list(broker_dirs["imports"].iterdir()) == []



_ZELDA_GCI = b"GZLE01" + bytes(0x40 - 6 + 0x2000)
"""A one-block GCI for `GZLE01`, whose `E` places it in Dolphin's `USA` card."""


@pytest.mark.parametrize(
    "members",
    [
        {"SRAM.raw": bytes(64), "USA/Card A/01-GZLE-zelda.gci": _ZELDA_GCI},
        {"Card A/01-GZLE-zelda.gci": _ZELDA_GCI},
        {"01-GZLE-zelda.gci": _ZELDA_GCI},
        {"GC/USA/Card A/01-GZLE-zelda.gci": _ZELDA_GCI},
    ],
)
def test_a_pushed_gamecube_card_lands_where_dolphin_reads_its_saves(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, members: dict[str, bytes]
) -> None:
    """However the player zipped their card, its GCI ends up in `GC/USA/Card A`.

    A bare `Card A` folder, loose GCIs and the `GC` folder zipped by name all
    used to answer 200 while landing a level off, so the game booted to an
    empty card.

    Args:
        client: The broker test client.
        tmp_path: The pytest temporary directory.
        monkeypatch: The pytest monkeypatch fixture.
        members: The pushed card's members.
    """
    monkeypatch.setattr(dolphin, "USER_DIR", tmp_path / "dolphin-emu")

    response = client.put(
        f"{API}/session/memory-card",
        params={"emulator": "dolphin", "platform": "ngc"},
        content=_zip(members),
    )

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "written": len(members), "unread": [], "slot": 1}
    gc = tmp_path / "dolphin-emu" / "GC"
    assert (gc / "USA" / "Card A" / "01-GZLE-zelda.gci").read_bytes() == _ZELDA_GCI
    assert [p for p in gc.rglob("*.gci") if p.parent != gc / "USA" / "Card A"] == []


def test_a_pushed_gamecube_card_names_the_saves_dolphin_will_not_read(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A GCI the broker cannot place still lands, answering 200, but is named in `unread`.

    A refusal would abort RomM's claim and lock the player out, so the push
    goes through; `unread` is how the caller learns the save will not show.

    Args:
        client: The broker test client.
        tmp_path: The pytest temporary directory.
        monkeypatch: The pytest monkeypatch fixture.
    """
    monkeypatch.setattr(dolphin, "USER_DIR", tmp_path / "dolphin-emu")
    unplaceable = b"GZLX01" + _ZELDA_GCI[6:]

    response = client.put(
        f"{API}/session/memory-card",
        params={"emulator": "dolphin", "platform": "ngc"},
        content=_zip({"Card A/01-GZLX-zelda.gci": unplaceable, "card.raw": b"image"}),
    )

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "written": 2,
        "unread": ["Card A/01-GZLX-zelda.gci", "card.raw"],
        "slot": 1,
    }
    assert (tmp_path / "dolphin-emu" / "GC" / "Card A" / "01-GZLX-zelda.gci").read_bytes() == unplaceable


def test_an_oversized_card_push_is_refused_without_keeping_the_body(
    client: TestClient, broker_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A card over the size limit is refused and nothing it sent is kept."""
    monkeypatch.setattr(saves, "SAVE_FILE_MAX_BYTES", 16)

    response = client.put(
        f"{API}/session/memory-card",
        params={"emulator": "pcsx2"},
        content=_zip({"a": b"x" * 4096}),
    )

    assert response.status_code == 413
    assert list(broker_dirs["imports"].iterdir()) == []


@pytest.mark.parametrize(
    ("method", "path", "kwargs"),
    [
        ("post", "session/save-state", {"json": {"slot": 0}}),
        ("post", "session/load-state", {"json": {"slot": 0}}),
        ("post", "session/exit", {}),
        ("get", "session/state-file", {}),
        ("get", "session/state-screenshot", {}),
        ("put", "session/state-file", {"params": {"filename": "GAME.03.p2s"}, "content": b"x"}),
    ],
)
def test_a_save_route_arriving_mid_teardown_is_refused(
    method: str,
    path: str,
    kwargs: dict[str, Any],
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    tmp_path: Path,
) -> None:
    """No route touching the save data runs while another one is part way through.

    Holding the lock stands in for an exit somewhere between the state it is
    writing and the archive it is about to build, which is the window in which
    a second route archives a half-written file or publishes over the state the
    exit just captured.
    """
    _activate(client, broker_dirs)
    fake_emulator[0].state_file = tmp_path / "GAME.03.p2s"
    fake_emulator[0].state_file.write_bytes(b"captured")
    assert api._SESSION_LOCK.acquire(blocking=False)
    try:
        response = getattr(client, method)(f"{API}/{path}", **kwargs)
    finally:
        api._SESSION_LOCK.release()

    assert response.status_code == 409
    assert response.json()["detail"] == "another session operation is in progress"
    assert fake_emulator[0].saved_slots == []
    assert fake_emulator[0].loaded_slots == []
    assert fake_emulator[0].exit_slots == []
    assert fake_emulator[0].state_file.read_bytes() == b"captured"
    assert session.SESSION is not None


@pytest.mark.parametrize("method", ["get", "put"])
def test_a_card_route_stands_off_a_launch_it_cannot_see_yet(
    method: str, client: TestClient, broker_dirs: dict[str, Path]
) -> None:
    """Neither card route runs while a launch is in flight, session or no session.

    The active-session check only covers a launch that already wrote its
    session; holding the lock stands in for the rest of the launch, where the
    emulator is about to open the very card being read or written.
    """
    params = {"emulator": "pcsx2"}
    assert api._SESSION_LOCK.acquire(blocking=False)
    try:
        if method == "get":
            response = client.get(f"{API}/session/memory-card", params=params)
        else:
            response = client.put(
                f"{API}/session/memory-card", params=params, content=_zip({"a": b"x"})
            )
    finally:
        api._SESSION_LOCK.release()

    assert response.status_code == 409
    assert response.json()["detail"] == "another session operation is in progress"
    assert list(broker_dirs["imports"].iterdir()) == []


def test_the_lock_is_released_once_a_save_route_is_done(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """A route that took the lock hands it back, so the next one is not refused forever."""
    _activate(client, broker_dirs)

    assert client.post(f"{API}/session/save-state", json={"slot": 0}).status_code == 200
    assert client.post(f"{API}/session/save-state", json={"slot": 0}).status_code == 200
    assert api._SESSION_LOCK.acquire(blocking=False)
    api._SESSION_LOCK.release()


def test_an_emulator_that_blows_up_on_exit_still_dumps_its_saves(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A driver that raises on the way out loses its state, not the player's save data.

    The saves are already on disk, so letting the exception out would drop the
    dump and leave the session marked active with a dead emulator behind it.
    """
    monkeypatch.setattr(settings, "DEV_MODE", True)
    _activate(client, broker_dirs)
    _write_save_after_launch(fake_emulator[0].save_root / "saves" / "card.bin", b"played")

    def _blow_up(slot: Optional[int]) -> dict[str, Any]:
        """Fail the way a driver whose state write raised would.

        Args:
            slot: The slot the exit asked for; never reached.

        Raises:
            RuntimeError: Always.
        """
        raise RuntimeError("pine socket died mid-save")

    monkeypatch.setattr(fake_emulator[0], "save_and_exit", _blow_up)

    body = client.post(f"{API}/session/exit").json()

    assert body["exit_error"] == "pine socket died mid-save"
    assert body["state_saved"] is False
    assert [f["path"] for f in body["save_dump"]["files"]] == ["saves/card.bin"]
    # Stopped before the dump walked the tree, so nothing was still writing into it.
    assert fake_emulator[0].running is False
    assert session.SESSION is None


def test_an_archive_that_cannot_be_kept_still_finishes_the_teardown(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed upload whose fallback copy cannot be written still retires the session.

    Raising here would leave the session active forever, with its stream tokens
    live and every later activate refused.
    """
    _activate(client, broker_dirs)
    _write_save_after_launch(fake_emulator[0].save_root / "saves" / "card.bin", b"played")

    async def _refuse_upload(
        cb: Optional[dict[str, Any]], zip_bytes: bytes, filename: str, sess: dict[str, Any]
    ) -> dict[str, Any]:
        """Report an upload the parent would not take.

        Args:
            cb: The session's callback block.
            zip_bytes: The archive body.
            filename: The archive name.
            sess: The session the archive belongs to.

        Returns:
            A failed upload report.
        """
        return {"mode": "failed", "ok": False, "error": "connection refused"}

    def _no_room(zip_bytes: bytes, name: str) -> str:
        """Fail the way a full export volume would.

        Args:
            zip_bytes: The archive body.
            name: The filename it would be written as.

        Raises:
            OSError: Always.
        """
        raise OSError("no space left on device")

    monkeypatch.setattr(callback, "push_save_archive", _refuse_upload)
    monkeypatch.setattr(saves, "write_export", _no_room)

    response = client.post(f"{API}/session/exit")
    body = response.json()

    assert response.status_code == 200
    assert body["upload"]["ok"] is False
    assert body["upload"]["archive_path"] is None
    assert session.SESSION is None


# ── the teardown always finishes, whatever the dump does ────────────────


def test_a_save_dump_that_raises_still_retires_the_session(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dump that raises is reported, and the session is still torn down.

    The emulator is already stopped by the time the dump runs, so an escaping
    exception would leave the session marked active with its stream tokens
    live, nothing able to exit it and every later activate refused.
    """
    _activate(client, broker_dirs)
    _write_save_after_launch(fake_emulator[0].save_root / "saves" / "card.bin", b"played")

    def _explode(*args: object, **kwargs: object) -> dict[str, Any]:
        """Fail the way an unreadable save tree would.

        Raises:
            OSError: Always.
        """
        raise OSError("input/output error")

    monkeypatch.setattr(saves, "build_save_archive", _explode)

    response = client.post(f"{API}/session/exit")
    body = response.json()

    assert response.status_code == 200
    assert body["save_dump"]["error"] == "input/output error"
    assert body["upload"]["mode"] == "failed"
    assert body["upload"]["ok"] is False
    assert body["selkies_tokens_cleared"] is True
    assert session.SESSION is None


def test_a_session_whose_dump_raised_can_be_activated_again(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dump failure does not wedge the container on 409 forever."""
    _activate(client, broker_dirs)

    def _explode(*args: object, **kwargs: object) -> dict[str, Any]:
        """Fail the way an unreadable save tree would.

        Raises:
            OSError: Always.
        """
        raise OSError("input/output error")

    monkeypatch.setattr(saves, "build_save_archive", _explode)
    client.post(f"{API}/session/exit")

    assert _activate(client, broker_dirs).status_code == 200


def test_an_emulator_still_up_after_its_exit_is_stopped_before_the_dump(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An emulator whose exit left it running is stopped before its saves are walked.

    `Emulator.stop` can return with the process still up, so a teardown that
    took its return as proof would zip the save tree mid-write.
    """
    monkeypatch.setattr(settings, "DEV_MODE", True)
    _activate(client, broker_dirs)
    _write_save_after_launch(fake_emulator[0].save_root / "saves" / "card.bin", b"played")

    def _exit_without_stopping(self: FakeEmulator, slot: Optional[int]) -> dict[str, Any]:
        """Return from the exit with the process still running.

        Args:
            self: The emulator being exited.
            slot: The slot the exit asked for.

        Returns:
            A state report claiming nothing was saved.
        """
        return {"state_saved": False, "state_slot": None, "state_file": None}

    monkeypatch.setattr(type(fake_emulator[0]), "save_and_exit", _exit_without_stopping)

    body = client.post(f"{API}/session/exit").json()

    assert fake_emulator[0].running is False
    assert [f["path"] for f in body["save_dump"]["files"]] == ["saves/card.bin"]
    assert body["save_dump"]["error"] is None
    assert session.SESSION is None


def test_an_emulator_that_outlives_its_stop_has_its_save_tree_left_alone(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A process that refused SIGKILL is not dumped mid-write, and the session still retires.

    Zipping a live emulator's save tree files a half-written file in RomM over
    the save the player actually has, which is worse than reporting no archive.
    """
    _activate(client, broker_dirs)
    _write_save_after_launch(fake_emulator[0].save_root / "saves" / "card.bin", b"played")

    def _unkillable(self: FakeEmulator) -> None:
        """Return from the stop with the process still running.

        Args:
            self: The emulator that will not go down.
        """

    monkeypatch.setattr(type(fake_emulator[0]), "stop", _unkillable)

    response = client.post(f"{API}/session/exit")
    body = response.json()

    assert response.status_code == 200
    assert fake_emulator[0].running is True
    assert body["save_dump"]["files"] == []
    assert "still running" in body["save_dump"]["error"]
    assert body["upload"]["mode"] == "failed"
    assert session.SESSION is None


# ── an archive with nowhere to go is reported, not dropped ─────────────


def test_an_archive_with_no_subtree_to_restore_into_is_reported(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An archive that cannot be restored is named in the response, not silently dropped.

    Answering "launching" with no restore and no word of it is how a player
    boots a fresh save with no way to tell it happened.
    """
    from webstation_broker import emulators

    monkeypatch.setattr(emulators.REGISTRY["fake"], "save_subtrees", ())
    archive = broker_dirs["imports"] / "sess-1.zip"
    archive.write_bytes(_zip({"saves/card.bin": b"stored"}))

    body = _activate(client, broker_dirs, save={"archive": str(archive)}).json()

    assert body["status"] == "launching"
    assert body["save_restore"] is None
    assert "no save subtree" in body["save_restore_skipped"]


def test_an_archive_held_back_by_the_card_sync_is_reported(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An archive whose only subtree travels on the card routes is named in the response."""
    from webstation_broker import emulators

    monkeypatch.setattr(emulators.REGISTRY["fake"], "save_subtrees", ("saves",))
    monkeypatch.setattr(emulators.REGISTRY["fake"], "memory_card_subtree", "saves")
    archive = broker_dirs["imports"] / "sess-1.zip"
    archive.write_bytes(_zip({"saves/card.bin": b"stored"}))

    body = _activate(
        client,
        broker_dirs,
        save={"archive": str(archive), "memory_card_synced": True},
    ).json()

    assert body["save_restore"] is None
    assert "memory-card routes" in body["save_restore_skipped"]


@pytest.mark.parametrize("bad", ["unreadable-zip", "read-raises"])
def test_a_skipped_archive_that_cannot_be_read_is_still_just_skipped(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
    bad: str,
) -> None:
    """The look for imports in a skipped archive never turns the old skip into a crash.

    Args:
        client: The app client.
        broker_dirs: The redirected ROM root and archive directories.
        fake_emulator: The instances the registry built.
        monkeypatch: Pytest's attribute patcher.
        bad: How the read fails: a body `zipfile` chokes on, or a reader that raises.
    """
    from webstation_broker import emulators

    monkeypatch.setattr(emulators.REGISTRY["fake"], "save_subtrees", ())
    archive = broker_dirs["imports"] / "sess-1.zip"
    body = _zip({"saves/X": b"stored"})
    if bad == "unreadable-zip":
        body = mangle_zip_member(body, "saves/X", flags=0x800, raw_name=b"saves/\xff")
    else:

        def _boom(content: bytes) -> saves.ArchiveView:
            """Fail the way an unforeseen zip defect would.

            Args:
                content: The archive body.

            Raises:
                RuntimeError: Always.
            """
            raise RuntimeError("unforeseen")

        monkeypatch.setattr(saves, "read_archive", _boom)
    archive.write_bytes(body)

    response = _activate(client, broker_dirs, save={"archive": str(archive)})

    assert response.status_code == 200
    assert response.json()["status"] == "launching"
    assert "no save subtree" in response.json()["save_restore_skipped"]


def test_the_clear_is_told_which_subtree_the_card_routes_carry(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A whole card RomM synced separately is named to the clear so it survives it.

    The card is laid down before activate runs, so a clear that swept it would
    delete the save data this session is supposed to boot from.
    """
    from webstation_broker import emulators

    monkeypatch.setattr(emulators.REGISTRY["fake"], "save_subtrees", ("saves", "states"))
    monkeypatch.setattr(emulators.REGISTRY["fake"], "memory_card_subtree", "saves")

    _activate(client, broker_dirs, save={"memory_card_synced": True})

    assert fake_emulator[0].cleared_excluding == ("saves",)


def test_the_clear_excludes_nothing_when_no_card_was_synced(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """Without a separate card sync there is nothing for the clear to leave behind."""
    _activate(client, broker_dirs)

    assert fake_emulator[0].cleared_excluding == ()


def test_a_fully_failed_restore_is_reported_not_launched(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A restore where every member failed to write must not answer "launching".

    `error` only covers whole-archive problems; a member-by-member write
    failure only shows up as `failed`, and letting that field through
    unchecked is how a player boots a fresh save while the response still
    calls it a restore.
    """
    def _all_fail(*args: object, **kwargs: object) -> dict[str, Any]:
        return {"written": 0, "skipped": 0, "excluded": 0, "failed": 2, "imported": 0, "error": None}

    monkeypatch.setattr(saves, "write_save_archive", _all_fail)
    archive = broker_dirs["imports"] / "sess-1.zip"
    archive.write_bytes(_zip({"saves/card.bin": b"stored"}))

    response = _activate(client, broker_dirs, save={"archive": str(archive)})

    assert response.status_code == 422
    assert "member(s) failed to write" in response.json()["detail"]


def test_a_partially_failed_restore_is_reported_not_launched(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A restore where only some members failed to write must still not launch.

    A `.srm` that failed to restore boots the game with no in-game save; the
    exit dump then ships the fresh one it wrote during play back over the
    archive, wiping whatever progress the failed member actually held, even
    though the rest of the archive landed fine.
    """
    def _partial_fail(*args: object, **kwargs: object) -> dict[str, Any]:
        return {"written": 3, "skipped": 0, "excluded": 0, "failed": 1, "imported": 0, "error": None}

    monkeypatch.setattr(saves, "write_save_archive", _partial_fail)
    archive = broker_dirs["imports"] / "sess-1.zip"
    archive.write_bytes(_zip({"saves/card.bin": b"stored"}))

    response = _activate(client, broker_dirs, save={"archive": str(archive)})

    assert response.status_code == 422
    assert "member(s) failed to write" in response.json()["detail"]


def test_a_restored_archive_reports_no_skip(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """An archive that was restored reports nothing skipped."""
    archive = broker_dirs["imports"] / "sess-1.zip"
    archive.write_bytes(_zip({"saves/card.bin": b"stored"}))

    body = _activate(client, broker_dirs, save={"archive": str(archive)}).json()

    assert body["save_restore_skipped"] is None
    assert body["save_restore"]["error"] is None


@pytest.mark.parametrize(
    ("body", "patch", "link_states", "fragment"),
    [
        (b"not a zip", None, False, "body is not a zip archive"),
        (_zip({"../escape": b"x"}), None, False, "archive member escapes save dir"),
        (_zip({"elsewhere/x": b"x"}), None, False, "archive member outside save subtrees"),
        (_zip({"saves": b"x"}), None, False, "archive member names a save subtree"),
        (_zip({"saves/a": b"xxxx"}), ("SAVE_FILE_MAX_BYTES", 2), False, "archive exceeds size limit"),
        (
            _zip({"saves/a": b"a", "saves/b": b"b"}),
            ("SAVE_FILE_MAX_ENTRIES", 1),
            False,
            "more than 1 entries",
        ),
        (_zip({"states/x": b"x"}), None, True, "archive member resolves outside save dir"),
        (
            mangle_zip_member(_zip({"saves/a": b"a"}), "saves/a", flags=0x1),
            None,
            False,
            "archive member is encrypted",
        ),
        (
            mangle_zip_member(_zip({"saves/a": b"a"}), "saves/a", method=99),
            None,
            False,
            "archive member uses unsupported compression method 99",
        ),
        (
            mangle_zip_member(_zip({"saves/a": b"a"}), "saves/a", dos_date=0),
            None,
            False,
            "archive member has an invalid timestamp",
        ),
        (
            mangle_zip_member(_zip({"saves/X": b"a"}), "saves/X", flags=0x800, raw_name=b"saves/\xff"),
            None,
            False,
            "body is not a zip archive",
        ),
        (
            corrupt_zip_member(_zip({"saves/a": bytes(range(256)) * 64}), "saves/a"),
            None,
            False,
            "archive member is corrupt: saves/a",
        ),
        (
            _zip({"saves/a": b"file", "saves/a/b": b"child"}),
            None,
            False,
            "archive member is also the directory of another member: saves/a",
        ),
        (
            _zip({f"saves/{'x' * 300}": b"x"}),
            None,
            False,
            "archive member has a name component too long for the save filesystem",
        ),
        (
            _zip({"saves/./a": b"one", "saves/a": b"two"}),
            None,
            False,
            "archive holds 2 members for saves/a: saves/./a",
        ),
        (
            _zip({"saves/.a.0123456789abcdef.tmp": b"x"}),
            None,
            False,
            "archive member is named like broker scratch, which is never saved back",
        ),
    ],
    ids=[
        "not-a-zip",
        "escape",
        "outside",
        "names-subtree",
        "size",
        "entries",
        "symlink-escape",
        "encrypted",
        "compression",
        "bad-date",
        "bad-utf8-name",
        "corrupt",
        "file-and-dir",
        "name-too-long",
        "dot-segment-alias",
        "broker-scratch",
    ],
)
def test_a_bad_archive_is_refused_before_the_slot_is_cleared(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    body: bytes,
    patch: Optional[tuple[str, int]],
    link_states: bool,
    fragment: str,
) -> None:
    """Every whole-archive or member problem answers 422 with the slot byte-identical.

    Refusing after the clear left the player with an emptied slot and no
    restore: the saves the slot held were gone before the archive was
    ever checked. The clear here really empties the slot, so a refusal that
    came too late would show in the seeded file.

    Args:
        client: The app client.
        broker_dirs: The redirected ROM root and archive directories.
        fake_emulator: The instances the registry built.
        monkeypatch: Pytest's attribute patcher.
        tmp_path: The per-test temporary directory; the fake's save root lives under it.
        body: The archive body.
        patch: A limit to lower first, as `(name, value)`, or None.
        link_states: Whether to make the `states` subtree a symlink out of the save root.
        fragment: Text the 422 detail must contain.
    """
    from webstation_broker import emulators

    calls = _record_activate_hooks(monkeypatch)
    root = emulators.REGISTRY["fake"].save_root
    seeded = root / "saves" / "keep.bin"
    seeded.write_bytes(b"the player's own save")

    def _wipe(self: FakeEmulator, excluded: tuple[str, ...] = ()) -> None:
        """Record the clear and empty the save subtrees, as a real clear does.

        Args:
            self: The emulator being cleared.
            excluded: Save subtrees the whole-card routes carry this session.
        """
        calls.append("clear_working_slot")
        for sub in ("saves", "states"):
            shutil.rmtree(root / sub, ignore_errors=True)

    monkeypatch.setattr(emulators.REGISTRY["fake"], "clear_working_slot", _wipe)
    if link_states:
        outside = tmp_path / "outside"
        outside.mkdir()
        (root / "states").rmdir()
        (root / "states").symlink_to(outside)
    if patch is not None:
        name, value = patch
        target = saves if name == "SAVE_FILE_MAX_BYTES" else settings
        monkeypatch.setattr(target, name, value)
    archive = broker_dirs["imports"] / "sess-1.zip"
    archive.write_bytes(body)

    response = _activate(client, broker_dirs, save={"archive": str(archive)})

    assert response.status_code == 422
    assert response.json()["detail"].startswith("save restore failed: ")
    assert fragment in response.json()["detail"]
    assert calls == []
    assert seeded.read_bytes() == b"the player's own save"


def test_a_corrupt_member_is_refused_even_where_a_newer_file_would_be_kept(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A corrupt v1 member refuses the restore though the newer-file guard would never have written it.

    The seeded file is written now and the member is dated 2020, so the guard
    keeps the file and the write would skip the member unread. The pre-clear
    read does not ask the guard, so the damage still refuses the activate.

    Args:
        client: The app client.
        broker_dirs: The redirected ROM root and archive directories.
        fake_emulator: The instances the registry built.
        monkeypatch: Pytest's attribute patcher.
    """
    from webstation_broker import emulators

    calls = _record_activate_hooks(monkeypatch)
    fake = emulators.REGISTRY["fake"]
    seeded = fake.save_root / "saves" / "keep.bin"
    seeded.write_bytes(b"the player's newer save")
    kept_mtime = seeded.stat().st_mtime
    member = zipfile.ZipInfo("saves/keep.bin", date_time=(2020, 1, 1, 0, 0, 0))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(member, bytes(range(256)) * 64)
    intact = buf.getvalue()
    plan = saves.ArchivePlan(("saves/keep.bin",), 0)
    # The intact copy writes nothing here: the guard keeps the newer file on disk.
    assert saves.write_save_archive(intact, fake.save_root, plan, fake.always_restore)["skipped"] == 1
    archive = broker_dirs["imports"] / "sess-1.zip"
    archive.write_bytes(corrupt_zip_member(intact, "saves/keep.bin"))

    response = _activate(client, broker_dirs, save={"archive": str(archive)})

    assert response.status_code == 422
    assert response.json()["detail"] == "save restore failed: archive member is corrupt: saves/keep.bin"
    assert calls == []
    assert seeded.read_bytes() == b"the player's newer save"
    assert seeded.stat().st_mtime == kept_mtime


# ── the activate hooks run on every launch ─────────────────────────────


def _record_activate_hooks(
    monkeypatch: pytest.MonkeyPatch,
) -> list[str]:
    """Record the order the fake emulator's activate hooks are called in.

    Args:
        monkeypatch: Pytest's attribute patcher, undone when the test ends.

    Returns:
        The list each hook appends its name to as the route calls it.
    """
    from webstation_broker import emulators

    calls: list[str] = []

    def _clear(self: FakeEmulator, excluded: tuple[str, ...] = ()) -> None:
        """Record the working-slot clear.

        Args:
            self: The emulator being cleared.
            excluded: Save subtrees the whole-card routes carry this session.
        """
        calls.append("clear_working_slot")

    def _prepare(self: FakeEmulator) -> None:
        """Record the restore preparation.

        Args:
            self: The emulator being prepared.
        """
        calls.append("prepare_restore")

    monkeypatch.setattr(emulators.REGISTRY["fake"], "clear_working_slot", _clear)
    monkeypatch.setattr(emulators.REGISTRY["fake"], "prepare_restore", _prepare)
    return calls


def test_prepare_restore_runs_even_with_no_archive_to_restore(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The restore hooks run on a launch with no archive.

    That launch is exactly the one where a stale save left in place gets picked
    up as the player's own, because nothing else overwrites it.
    """
    calls = _record_activate_hooks(monkeypatch)

    _activate(client, broker_dirs)

    assert calls == ["clear_working_slot", "prepare_restore"]


def test_the_activate_hooks_run_in_order_before_an_archive_is_extracted(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both restore hooks run, in order, before the archive lands."""
    calls = _record_activate_hooks(monkeypatch)
    archive = broker_dirs["imports"] / "sess-1.zip"
    archive.write_bytes(_zip({"saves/card.bin": b"stored"}))

    _activate(client, broker_dirs, save={"archive": str(archive)})

    assert calls == ["clear_working_slot", "prepare_restore"]
    assert (fake_emulator[0].save_root / "saves" / "card.bin").read_bytes() == b"stored"


# ── seats are minted under the session lock ────────────────────────────


def test_a_join_arriving_mid_teardown_is_refused(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """No seat is minted while another session operation is part way through.

    Holding the lock stands in for an exit inside its token-clear grace: a seat
    minted there publishes its token to selkies after the clear has run, and
    leaves a live stream credential against whatever launches next.
    """
    _activate(client, broker_dirs)
    assert api._SESSION_LOCK.acquire(blocking=False)
    try:
        response = client.post(f"{API}/session/join", json={"permission": "participant"})
    finally:
        api._SESSION_LOCK.release()

    assert response.status_code == 409
    assert response.json()["detail"] == "another session operation is in progress"
    assert session.ROOM["viewers"] == {}


def test_an_invite_arrival_mid_teardown_is_refused(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """An invite link seats nobody while another session operation is in flight."""
    token = _activate(client, broker_dirs).json()["url"].split("token=")[1]
    url = client.post(
        f"{API}/session/invite", params={"token": token}, json={"permission": "participant"}
    ).json()["url"]
    invite = url.split("invite=")[1]

    assert api._SESSION_LOCK.acquire(blocking=False)
    try:
        response = client.get(f"{API}/session/context", params={"invite": invite})
    finally:
        api._SESSION_LOCK.release()

    assert response.status_code == 409
    assert session.ROOM["viewers"] == {}


def test_a_seated_caller_still_bootstraps_mid_operation(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """Context for a token that already holds a seat mints nothing, so it needs no lock.

    Refusing it would break the room's own reload during any launch or state
    push, for a read that touches neither the save data nor the token set.
    """
    token = _activate(client, broker_dirs).json()["url"].split("token=")[1]

    assert api._SESSION_LOCK.acquire(blocking=False)
    try:
        response = client.get(f"{API}/session/context", params={"token": token})
    finally:
        api._SESSION_LOCK.release()

    assert response.status_code == 200
    assert response.json()["userRole"] == "controller"


# ── the served state body is read while the lock is held ───────────────


async def test_the_state_body_is_read_before_the_session_lock_is_released(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    tmp_path: Path,
) -> None:
    """The state file is read under the lock, not streamed open after it.

    A FileResponse is only opened once the handler has returned and the lock is
    long gone, which puts the read back in the window the lock exists to close.
    Deleting the file the moment the route returns stands in for the exit or
    push that would otherwise rewrite it mid-send.
    """
    _activate(client, broker_dirs)
    state = tmp_path / "GAME.03.p2s"
    state.write_bytes(b"state bytes")
    fake_emulator[0].state_file = state

    response = await api.get_state_file()
    state.unlink()

    assert response.body == b"state bytes"
    assert response.headers["X-State-Filename"] == "GAME.03.p2s"
    assert api._SESSION_LOCK.acquire(blocking=False)
    api._SESSION_LOCK.release()


async def test_the_screenshot_body_is_read_before_the_session_lock_is_released(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
) -> None:
    """The state screenshot is served under the lock the same way the state is."""
    _activate(client, broker_dirs)
    fake_emulator[0].state_screenshot = b"png bytes"

    response = await api.get_state_screenshot()

    assert response.body == b"png bytes"
    assert api._SESSION_LOCK.acquire(blocking=False)
    api._SESSION_LOCK.release()


def test_dump_saves_forces_the_session_import_paths_in(
    broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """`_dump_saves` hands the session's placed paths to the dump."""
    import anyio

    from webstation_broker import emulators

    emulator = emulators.get_emulator("fake")
    assert emulator is not None
    placed = emulator.save_root / "saves" / "placed.srm"
    placed.write_bytes(b"p")
    os.utime(placed, (1_600_000_000, 1_600_000_000))
    sess = {
        "id": "s",
        "save_baseline": time.time(),
        "save": {},
        "import_paths": ["saves/placed.srm"],
        "user": {"id": 1},
        "rom": {},
    }

    report = anyio.run(api._dump_saves, emulator, sess)

    assert [f["path"] for f in report["files"]] == ["saves/placed.srm"]


def test_activate_takes_romm_identity_fields_and_never_refuses_a_layout(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The identity fields are accepted, and an unknown layout is logged, never refused."""
    rom = {
        "id": 5,
        "name": "Game",
        "platform": "ps2",
        "path": str(_rom(broker_dirs)),
        "title_id": "SLUS-20001",
        "save_target": "BASLUS-20001",
        "save_target_layout": "folder-sideways",
    }
    with caplog.at_level(logging.WARNING, logger="webstation_broker.api"):
        response = _activate(client, broker_dirs, rom=rom)

    assert response.status_code == 200
    assert response.json()["status"] == "launching"
    assert "folder-sideways" in caplog.text
    assert session.SESSION is not None
    assert session.SESSION["game"]["rom"]["title_id"] == "SLUS-20001"


# ── declared imports on activate ───────────────────────────────────────


def _import_zip(members: dict[str, bytes]) -> bytes:
    """Build an archive declaring each `.import/` member by its path's kind.

    Args:
        members: Member names mapped to bytes.

    Returns:
        The zip.
    """
    files = [{"path": n, "kind": n.split("/")[1]} for n in members if n.startswith(".import/")]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
        zf.writestr(saves.MANIFEST_NAME, json.dumps({"version": 2, "created_at": 0, "files": files}))
    return buf.getvalue()


def _accept_save_imports(monkeypatch: pytest.MonkeyPatch) -> None:
    """Have the fake emulator accept `save` imports, placing each under `saves/`.

    Args:
        monkeypatch: Pytest's attribute patcher, undone when the test ends.
    """

    def spec(self: FakeEmulator) -> imports.ImportSpec:
        """Accept saves.

        Args:
            self: The emulator.

        Returns:
            The spec.
        """
        return imports.ImportSpec(kinds=(imports.KindSpec("save", ("<name>.srm",)),))

    def place(
        self: FakeEmulator, member: imports.ImportMember, spec: imports.ImportSpec, ctx: imports.ImportCtx
    ) -> Union[imports.Placement, imports.ImportRefusal]:
        """Place the member under `saves/`.

        Args:
            self: The emulator.
            member: The member.
            spec: The spec.
            ctx: The launch context.

        Returns:
            The placement.
        """
        return imports.Placement(member, PurePosixPath("saves", *member.parts))

    monkeypatch.setattr(FakeEmulator, "import_spec", spec)
    monkeypatch.setattr(FakeEmulator, "place_import", place)


def test_an_import_nobody_accepts_is_refused_with_the_slot_untouched(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Every emulator refuses imports in Wave 1, before anything is cleared, and says so at warning."""
    calls = _record_activate_hooks(monkeypatch)
    archive = broker_dirs["imports"] / "sess-1.zip"
    archive.write_bytes(_import_zip({".import/save/a.srm": b"new", "saves/v1.srm": b"v1"}))

    with caplog.at_level(logging.WARNING, logger="webstation_broker.api"):
        response = _activate(client, broker_dirs, save={"archive": str(archive)})

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["error"] == "import_refused"
    assert [(r["reason"], r["member"]) for r in detail["refusals"]] == [
        ("kind_not_accepted", ".import/save/a.srm")
    ]
    assert calls == []
    assert session.SESSION is None
    assert [r.levelname for r in caplog.records if "refused" in r.getMessage()] == ["WARNING"]


def test_a_corrupt_member_in_an_import_archive_is_refused_before_the_clear(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Corrupt data in a placed member or a v1 member refuses the import with the slot untouched.

    Preflight reads only headers, and these headers are intact, so only the
    pre-clear read can catch the damage.

    Args:
        client: The app client.
        broker_dirs: The redirected ROM root and archive directories.
        fake_emulator: The instances the registry built.
        monkeypatch: Pytest's attribute patcher.
    """
    _accept_save_imports(monkeypatch)
    calls = _record_activate_hooks(monkeypatch)
    data = bytes(range(256)) * 64
    body = _import_zip({".import/save/a.srm": data, "saves/v1.srm": data})
    body = corrupt_zip_member(corrupt_zip_member(body, ".import/save/a.srm"), "saves/v1.srm")
    archive = broker_dirs["imports"] / "sess-1.zip"
    archive.write_bytes(body)

    response = _activate(client, broker_dirs, save={"archive": str(archive)})

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["error"] == "import_refused"
    assert [(r["reason"], r["member"]) for r in detail["refusals"]] == [
        ("unreadable_member", ".import/save/a.srm"),
        ("unreadable_member", "saves/v1.srm"),
    ]
    assert calls == []
    assert session.SESSION is None


def test_an_accepted_import_is_placed_recorded_and_reported(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A placed import is written, listed in the report, and remembered for the exit dump."""
    _accept_save_imports(monkeypatch)
    archive = broker_dirs["imports"] / "sess-1.zip"
    archive.write_bytes(_import_zip({".import/save/a.srm": b"new"}))

    response = _activate(client, broker_dirs, save={"archive": str(archive)})

    assert response.status_code == 200
    report = response.json()["save_restore"]
    assert report["imported"] == [{"member": ".import/save/a.srm", "dest": "saves/a.srm", "sidecars": []}]
    assert (fake_emulator[0].save_root / "saves" / "a.srm").read_bytes() == b"new"
    assert session.SESSION is not None
    assert session.SESSION["game"]["import_paths"] == ["saves/a.srm"]
    assert session.SESSION["game"]["import_identity"] == {"value": None, "source": "none"}


def test_a_placed_import_the_game_never_touches_still_ships_in_the_exit_dump(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A placed file older than the dump's baseline ships only because `import_paths` names it.

    The file is back-dated past the baseline cutoff, so the mtime check alone
    would leave it out. It ships only if `import_paths` is recorded in the
    dump walk's own form.
    """
    monkeypatch.setattr(settings, "DEV_MODE", True)
    _accept_save_imports(monkeypatch)
    archive = broker_dirs["imports"] / "sess-1.zip"
    archive.write_bytes(_import_zip({".import/save/a.srm": b"new"}))
    assert _activate(client, broker_dirs, save={"archive": str(archive)}).status_code == 200
    assert session.SESSION is not None
    stale = session.SESSION["game"]["save_baseline"] - 3600
    os.utime(fake_emulator[0].save_root / "saves" / "a.srm", (stale, stale))

    body = client.post(f"{API}/session/exit").json()

    assert [f["path"] for f in body["save_dump"]["files"]] == ["saves/a.srm"]
    dumped = Path(body["upload"]["would_send"]["archive_path"])
    with zipfile.ZipFile(dumped) as zf:
        assert zf.read("saves/a.srm") == b"new"
        assert json.loads(zf.read(saves.MANIFEST_NAME))["imported"] == ["saves/a.srm"]


def test_imports_in_an_oversized_archive_get_the_structured_refusal(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A whole-archive limit on an archive with imports answers `too_large`, logged as a refusal."""
    monkeypatch.setattr(settings, "SAVE_FILE_MAX_ENTRIES", 1)
    archive = broker_dirs["imports"] / "sess-1.zip"
    archive.write_bytes(_import_zip({".import/save/a.srm": b"x", "saves/b.srm": b"y"}))

    with caplog.at_level(logging.WARNING, logger="webstation_broker.api"):
        response = _activate(client, broker_dirs, save={"archive": str(archive)})

    assert response.status_code == 422
    assert [r["reason"] for r in response.json()["detail"]["refusals"]] == ["too_large"]
    assert [r.levelname for r in caplog.records if "refused" in r.getMessage()] == ["WARNING"]


def test_a_preflight_crash_is_a_500_with_the_slot_untouched(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bug in a hook fails the activate loudly, before the clear."""
    calls = _record_activate_hooks(monkeypatch)

    def boom(*args: object, **kwargs: object) -> imports.PreflightResult:
        """Fail like a buggy hook.

        Args:
            *args: Ignored.
            **kwargs: Ignored.

        Raises:
            RuntimeError: Always.
        """
        raise RuntimeError("hook bug")

    monkeypatch.setattr(imports, "preflight", boom)
    archive = broker_dirs["imports"] / "sess-1.zip"
    archive.write_bytes(_import_zip({".import/save/a.srm": b"x"}))

    response = _activate(client, broker_dirs, save={"archive": str(archive)})

    assert response.status_code == 500
    assert response.json()["detail"] == {"error": "import_preflight_failed"}
    assert calls == []


def test_imports_in_an_archive_that_is_not_restored_are_refused(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """With no subtree to restore into, imports are refused rather than silently dropped, and logged."""
    from webstation_broker import emulators

    monkeypatch.setattr(emulators.REGISTRY["fake"], "save_subtrees", ())
    archive = broker_dirs["imports"] / "sess-1.zip"
    archive.write_bytes(_import_zip({".import/save/a.srm": b"x"}))

    with caplog.at_level(logging.WARNING, logger="webstation_broker.api"):
        response = _activate(client, broker_dirs, save={"archive": str(archive)})

    assert response.status_code == 422
    assert [r["reason"] for r in response.json()["detail"]["refusals"]] == ["kind_not_accepted"]
    refused = [r for r in caplog.records if "refused" in r.getMessage()]
    assert [r.levelname for r in refused] == ["WARNING"]
    assert "kind_not_accepted" in refused[0].getMessage()


def test_imports_in_an_archive_held_back_by_the_card_sync_are_refused(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the only subtree on the card routes, imports are refused as synced separately."""
    from webstation_broker import emulators

    calls = _record_activate_hooks(monkeypatch)
    monkeypatch.setattr(emulators.REGISTRY["fake"], "save_subtrees", ("saves",))
    monkeypatch.setattr(emulators.REGISTRY["fake"], "memory_card_subtree", "saves")
    archive = broker_dirs["imports"] / "sess-1.zip"
    archive.write_bytes(_import_zip({".import/save/a.srm": b"x"}))

    response = _activate(client, broker_dirs, save={"archive": str(archive), "memory_card_synced": True})

    assert response.status_code == 422
    refusals = response.json()["detail"]["refusals"]
    assert [(r["reason"], r["member"]) for r in refusals] == [
        ("memcard_synced_separately", ".import/save/a.srm")
    ]
    assert calls == []


def test_a_plain_launch_records_no_imports(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """Without an archive the session still gets an identity and an empty import list."""
    assert _activate(client, broker_dirs).status_code == 200

    assert session.SESSION is not None
    assert session.SESSION["game"]["import_paths"] == []
    assert session.SESSION["game"]["import_identity"] == {"value": None, "source": "none"}


def test_import_spec_describes_what_an_emulator_takes(
    client: TestClient, fake_emulator: list[FakeEmulator]
) -> None:
    """The discovery route answers the spec, the state slot and every refusal code."""
    response = client.get(f"{API}/session/import-spec", params={"emulator": "fake", "platform": "ps2"})

    assert response.status_code == 200
    assert response.json() == {
        "import_api": 1,
        "manifest_version": 2,
        "emulator": "fake",
        "platform": "ps2",
        "kinds": [],
        "state_channel": "none",
        "card_subtree": None,
        "state_slot": 3,
        "reasons": sorted(imports.REASONS),
    }
    assert fake_emulator[0].platform == "ps2"


@pytest.mark.parametrize(("channel", "slot"), [("archive", 3), ("none", None)])
def test_import_spec_names_the_slot_for_an_archive_state_channel(
    client: TestClient,
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
    channel: str,
    slot: Optional[int],
) -> None:
    """An emulator with no mid-session states still names its slot when states ride the archive.

    RomM sends that slot as `save.resume_slot`, and the state never loads without it.

    Args:
        client: The app, served without a secret.
        fake_emulator: The registered fake.
        monkeypatch: Pytest's attribute patcher.
        channel: The spec's state channel.
        slot: The `state_slot` discovery must answer.
    """
    monkeypatch.setattr(FakeEmulator, "supports_states", False)

    def spec(self: FakeEmulator) -> imports.ImportSpec:
        """Answer a spec with only the state channel set.

        Args:
            self: The emulator.

        Returns:
            The spec.
        """
        return imports.ImportSpec(state_channel=channel)

    monkeypatch.setattr(FakeEmulator, "import_spec", spec)

    response = client.get(f"{API}/session/import-spec", params={"emulator": "fake"})

    assert response.status_code == 200
    assert response.json()["state_slot"] == slot


def test_import_spec_refuses_an_unknown_emulator(client: TestClient) -> None:
    """An unknown emulator is a 422, as on the memory-card routes."""
    response = client.get(f"{API}/session/import-spec", params={"emulator": "gameboy"})

    assert response.status_code == 422
    assert response.json()["detail"] == "unknown emulator: gameboy"


def test_import_spec_requires_the_broker_secret(
    secret_client: TestClient, fake_emulator: list[FakeEmulator]
) -> None:
    """The route is gated like every other RomM-facing route."""
    assert secret_client.get(f"{API}/session/import-spec", params={"emulator": "fake"}).status_code == 403

    secret_client.headers["X-Broker-Secret"] = "s3cret"
    assert secret_client.get(f"{API}/session/import-spec", params={"emulator": "fake"}).status_code == 200


def test_api_answers_are_not_cached_or_sniffed(client: TestClient) -> None:
    """API answers can carry a seat token, so none may be stored by a cache."""
    response = client.get(f"{API}/health")

    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["X-Content-Type-Options"] == "nosniff"


async def test_find_viewer_tolerates_a_non_ascii_token() -> None:
    """A junk token is an unknown viewer, not a 500 from the constant-time compare."""
    session.new_session({"emulator": "fake"}, FakeEmulator(), None)
    viewer = await session.add_viewer("participant")

    assert session.find_viewer("éé") is None
    assert session.find_viewer(viewer["token"]) is viewer


def test_redact_url_hides_userinfo() -> None:
    """Credentials in a callback base_url never reach a log line or a report."""
    assert callback.redact_url("https://u:pw@romm.example:8443/x") == "https://***@romm.example:8443/x"
    assert callback.redact_url("https://romm.example/x") == "https://romm.example/x"
    assert callback.public_view({"base_url": "https://u:pw@h", "token": "t"}) == {"base_url": "https://***@h"}


async def test_the_save_upload_log_hides_callback_credentials(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A failed upload logs and reports the URL without its password."""

    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        callback.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(refuse), **kw)
    )
    caplog.set_level(logging.INFO, logger="webstation_broker.callback")

    report = await callback.push_save_archive(
        {"base_url": "https://u:hunter2@romm.example"}, b"PK", "a.zip", {"id": "s", "emulator": "fake"}
    )

    assert report["ok"] is False
    assert "hunter2" not in report["url"]
    assert "hunter2" not in caplog.text


_SECRET_GATED = [
    ("POST", "/session/activate"),
    ("POST", "/session/join"),
    ("POST", "/session/exit"),
    ("POST", "/session/menu"),
    ("POST", "/retroarch/reset-options"),
    ("POST", "/session/save-state"),
    ("POST", "/session/load-state"),
    ("POST", "/session/swap-disc"),
    ("POST", "/session/swap-out"),
    ("POST", "/session/swap-in"),
    ("GET", "/session/state-file"),
    ("GET", "/session/state-screenshot"),
    ("PUT", "/session/state-file"),
    ("GET", "/session/import-spec"),
    ("GET", "/retroarch/cores"),
    ("GET", "/session/memory-card"),
    ("PUT", "/session/memory-card"),
    ("GET", "/session/status"),
    ("GET", "/capabilities"),
    ("PUT", "/session/imports/a.zip"),
    ("GET", "/session/exports"),
    ("GET", "/session/exports/a.zip"),
    ("DELETE", "/session/exports/a.zip"),
]


@pytest.mark.parametrize(("method", "path"), _SECRET_GATED)
@pytest.mark.parametrize("presented", [None, "wrong", "s3crét"])
def test_every_secret_gated_route_refuses_a_bad_secret(
    secret_client: TestClient, method: str, path: str, presented: Optional[str]
) -> None:
    """No gated route answers, or falls over, for a missing, wrong or non-ASCII secret."""
    headers = {} if presented is None else {"X-Broker-Secret": presented.encode("utf-8")}

    headers["Content-Type"] = "application/json"

    response = secret_client.request(method, f"{API}{path}", headers=headers, content=b"{}")

    # 403 before any of the route's own parameters are validated: an
    # unauthenticated caller learns nothing about what a route expects.
    assert response.status_code == 403, response.text


_OPEN_ROUTES = {
    "/api/health",
    "/api/session/invite",
    "/api/session/exit",
    "/api/session/menu",
    "/api/retroarch/reset-options",
    "/api/session/context",
    "/ws/room",
}


def test_every_route_is_behind_the_secret_or_deliberately_open() -> None:
    """A new route is gated by the router it sits on; an open one has to be listed here."""
    gated = {route.path for route in api.secret_router.routes}
    open_ = {route.path for route in api.router.routes} | {route.path for route in room.router.routes}

    assert open_ == _OPEN_ROUTES
    # The sweep above has to cover every gated route, so none is skipped by it.
    assert {f"/api{path}" for _, path in _SECRET_GATED} >= {
        path.replace("{name}", "a.zip") for path in gated
    }


@pytest.fixture
def page_client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    """Serve a stub room page through the real frontend mount, which dev mode leaves out.

    Args:
        monkeypatch: Pytest's attribute patcher, undone when the test ends.
        tmp_path: The per-test temporary directory.

    Returns:
        A client for an app built with a secret and dev mode off. No lifespan
        runs; the page and health routes don't need one.
    """
    (tmp_path / "index.html").write_text("<!doctype html><title>room</title>")
    monkeypatch.setattr(settings, "BROKER_SECRET", "s3cret")
    monkeypatch.setattr(settings, "DEV_MODE", False)
    monkeypatch.setattr(settings, "FRONTEND_DIST", tmp_path)
    return TestClient(create_app())


def test_room_page_csp_is_report_only_by_default(page_client: TestClient) -> None:
    """Off by default the policy only reports, and nothing restricts who may frame the room."""
    response = page_client.get(f"{PREFIX}/")

    assert response.status_code == 200
    assert "script-src 'self' blob:" in response.headers["Content-Security-Policy-Report-Only"]
    assert "Content-Security-Policy" not in response.headers


def test_frame_ancestors_is_enforced_even_while_the_policy_only_reports(
    page_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Browsers ignore frame-ancestors in a report-only policy, so it rides its own enforced header."""
    monkeypatch.setattr(settings, "FRAME_ANCESTORS", "https://romm.example")

    headers = page_client.get(f"{PREFIX}/").headers

    assert headers["Content-Security-Policy"] == "frame-ancestors https://romm.example"
    assert "frame-ancestors" not in headers["Content-Security-Policy-Report-Only"]


@pytest.mark.parametrize("ancestors", ["", "'self'"])
def test_enforced_room_page_csp_carries_frame_ancestors_when_set(
    page_client: TestClient, monkeypatch: pytest.MonkeyPatch, ancestors: str
) -> None:
    """Enforcing folds frame-ancestors into the one policy and drops the report-only header."""
    monkeypatch.setattr(settings, "CSP_ENFORCE", True)
    monkeypatch.setattr(settings, "FRAME_ANCESTORS", ancestors)

    headers = page_client.get(f"{PREFIX}/").headers
    policy = headers["Content-Security-Policy"]

    assert policy.startswith("default-src 'self'")
    assert policy.endswith("frame-ancestors 'self'") == bool(ancestors)
    assert "Content-Security-Policy-Report-Only" not in headers


def test_json_answers_carry_no_csp(page_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """The policy is for the page; a JSON answer has nothing for it to govern."""
    monkeypatch.setattr(settings, "CSP_ENFORCE", True)
    monkeypatch.setattr(settings, "FRAME_ANCESTORS", "'self'")

    headers = page_client.get(f"{PREFIX}/api/health").headers

    assert "Content-Security-Policy" not in headers
    assert "Content-Security-Policy-Report-Only" not in headers


# RetroAchievements login (romm-broker#110): pinned at activate, cleared on every teardown.

RA_TOKEN = "Tok3nNeverLeaves.abc-XYZ_0123456789"
"""A token shaped like a real Connect token, distinctive enough to grep for."""

RA_LOGIN = {"username": "ana_ra", "token": RA_TOKEN}


class _RaRecorder:
    """Records the RetroAchievements hook calls one emulator class receives.

    Attributes:
        applied: Each login `apply_ra_login` was given, in order (None included).
        cleared: How many times `clear_ra_login` ran.
        order: `apply`, `launch` and `clear` in the order they happened.
    """

    def __init__(self) -> None:
        """Start with nothing recorded."""
        self.applied: list[Optional[base.RetroAchievementsLogin]] = []
        self.cleared = 0
        self.order: list[str] = []


@pytest.fixture
def ra_hooks(monkeypatch: pytest.MonkeyPatch, fake_emulator: list[FakeEmulator]) -> _RaRecorder:
    """Record the fake emulator's RetroAchievements hook calls.

    Args:
        monkeypatch: Pytest's attribute patcher, undone when the test ends.
        fake_emulator: Registers the fake emulator the hooks are patched onto.

    Returns:
        The recorder.
    """
    rec = _RaRecorder()
    real_launch = FakeEmulator.launch

    def apply(self: FakeEmulator, login: Optional[base.RetroAchievementsLogin]) -> None:
        """Record the login.

        Args:
            self: The emulator.
            login: The login activate handed over.
        """
        rec.applied.append(login)
        rec.order.append("apply")

    def clear(cls: type) -> None:
        """Record the clear.

        Args:
            cls: The emulator class.
        """
        rec.cleared += 1
        rec.order.append("clear")

    def launch(self: FakeEmulator, rom_path: Optional[Path], resume_slot: Optional[int]) -> None:
        """Record the launch, then launch as the fake does.

        Args:
            self: The emulator.
            rom_path: The file to boot.
            resume_slot: The slot to resume, or None.
        """
        rec.order.append("launch")
        real_launch(self, rom_path, resume_slot)

    monkeypatch.setattr(FakeEmulator, "apply_ra_login", apply)
    monkeypatch.setattr(FakeEmulator, "clear_ra_login", classmethod(clear))
    monkeypatch.setattr(FakeEmulator, "launch", launch)
    return rec


def test_activate_hands_the_login_to_the_emulator_before_launch(
    client: TestClient, broker_dirs: dict[str, Path], ra_hooks: _RaRecorder
) -> None:
    """Activate applies the login right before launch, after clearing any earlier pin."""
    assert _activate(client, broker_dirs, retroachievements=RA_LOGIN).status_code == 200

    assert ra_hooks.applied == [base.RetroAchievementsLogin(username="ana_ra", token=RA_TOKEN)]
    assert ra_hooks.order[-2:] == ["apply", "launch"]
    assert "clear" in ra_hooks.order[: ra_hooks.order.index("apply")]


@pytest.mark.parametrize("extra", [{}, {"retroachievements": None}])
def test_activate_without_a_login_applies_none(
    client: TestClient, broker_dirs: dict[str, Path], ra_hooks: _RaRecorder, extra: dict[str, Any]
) -> None:
    """Absent or null, activate still calls the hook, with None, so the emulator pins it empty."""
    assert _activate(client, broker_dirs, **extra).status_code == 200

    assert ra_hooks.applied == [None]


def test_exit_clears_the_login(
    client: TestClient, broker_dirs: dict[str, Path], ra_hooks: _RaRecorder
) -> None:
    """Exit clears the pinned login once the emulator is down."""
    _activate(client, broker_dirs, retroachievements=RA_LOGIN)
    before = ra_hooks.cleared

    assert client.post(f"{API}/session/exit").status_code == 200

    assert ra_hooks.cleared == before + 1


def test_exit_clears_the_login_when_the_emulator_will_not_stop(
    client: TestClient,
    broker_dirs: dict[str, Path],
    ra_hooks: _RaRecorder,
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An emulator that outlives its stop already read its login; the pin still goes."""
    _activate(client, broker_dirs, retroachievements=RA_LOGIN)
    monkeypatch.setattr(FakeEmulator, "stop", lambda self: None)
    before = ra_hooks.cleared

    assert client.post(f"{API}/session/exit").status_code == 200

    assert fake_emulator[0].running is True
    assert ra_hooks.cleared == before + 1


def test_a_failed_launch_clears_the_login(
    client: TestClient, broker_dirs: dict[str, Path], ra_hooks: _RaRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A launch that raises gets no exit, so the retire path clears the login itself."""
    monkeypatch.setattr(FakeEmulator, "launch_fails", True)

    response = _activate(client, broker_dirs, retroachievements=RA_LOGIN)

    assert response.status_code == 500
    assert RA_TOKEN not in response.text
    assert session.SESSION is None
    assert ra_hooks.order[-1] == "clear"
    assert ra_hooks.applied[-1] is None


def test_a_clear_hook_that_raises_does_not_break_exit(
    client: TestClient, broker_dirs: dict[str, Path], ra_hooks: _RaRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A clear hook that raises anyway is logged; the exit still retires the session."""
    _activate(client, broker_dirs)

    def boom(cls: type) -> None:
        """Fail the clear.

        Args:
            cls: The emulator class.

        Raises:
            OSError: Always.
        """
        raise OSError("disk gone")

    monkeypatch.setattr(FakeEmulator, "clear_ra_login", classmethod(boom))

    assert client.post(f"{API}/session/exit").status_code == 200
    assert session.SESSION is None


def test_broker_startup_clears_every_emulators_login(
    monkeypatch: pytest.MonkeyPatch, broker_cfg_in_tmp: Path
) -> None:
    """A broker killed mid-session leaves a pin behind; startup takes it off disk."""
    from webstation_broker.emulators import retroarch

    monkeypatch.setattr(settings, "BROKER_SECRET", "s3cret")
    broker_cfg_in_tmp.write_text(f'stdin_cmd_enable = "true"\ncheevos_token = "{RA_TOKEN}"\n')

    with TestClient(create_app()):
        pass

    cfg = broker_cfg_in_tmp.read_text()
    assert RA_TOKEN not in cfg
    assert 'cheevos_token = ""' in cfg
    assert retroarch.BROKER_CFG == broker_cfg_in_tmp


def test_activate_clears_a_login_left_on_disk_before_launch(
    client: TestClient,
    broker_dirs: dict[str, Path],
    broker_cfg_in_tmp: Path,
    fake_emulator: list[FakeEmulator],
) -> None:
    """A pin an orphaned session left behind is blanked at the next activate, whatever it launches."""
    broker_cfg_in_tmp.write_text(f'cheevos_username = "ana_ra"\ncheevos_token = "{RA_TOKEN}"\n')

    assert _activate(client, broker_dirs).status_code == 200

    cfg = broker_cfg_in_tmp.read_text()
    assert RA_TOKEN not in cfg and "ana_ra" not in cfg
    assert 'cheevos_token = ""' in cfg


@pytest.mark.parametrize(
    "login",
    [
        {"username": "ana_ra", "token": 'Tok3n"\ncheevos_hardcore_mode_enable = "true'},
        {"username": "ana_ra", "token": "Tok3n\n"},
        {"username": "ana_ra", "token": ""},
        {"username": "ana_ra", "token": "x" * 129},
        {"username": "ana ra", "token": RA_TOKEN},
        {"username": 'ana"', "token": RA_TOKEN},
        {"username": "ana_ra"},
        {"token": RA_TOKEN},
        "Tok3nNotAnObject",
    ],
)
def test_an_invalid_login_is_refused_without_echoing_the_token(
    client: TestClient, broker_dirs: dict[str, Path], ra_hooks: _RaRecorder, login: Any
) -> None:
    """An invalid username or token is a 422 that quotes no part of the login, and nothing launches."""
    response = _activate(client, broker_dirs, retroachievements=login)

    assert response.status_code == 422
    text = response.text
    assert "Tok3n" not in text and "x" * 129 not in text
    assert "retroachievements" in text
    assert ra_hooks.applied == []
    assert "launch" not in ra_hooks.order
    assert session.SESSION is None


def test_a_422_elsewhere_in_the_body_does_not_echo_the_login(
    client: TestClient, broker_dirs: dict[str, Path], ra_hooks: _RaRecorder
) -> None:
    """A missing top-level field echoes the whole body by default; the login must not ride along."""
    response = client.post(f"{API}/session/activate", json={"retroachievements": RA_LOGIN})

    assert response.status_code == 422
    assert RA_TOKEN not in response.text


def test_a_422_with_no_login_keeps_its_input(client: TestClient) -> None:
    """Only errors that could carry the login lose `input`; the rest keep FastAPI's shape."""
    response = client.post(f"{API}/session/activate", json={"emulator": "fake", "multiplayer": "maybe"})

    assert response.status_code == 422
    assert response.json()["detail"][0]["input"] == "maybe"


def test_the_token_never_reaches_logs_status_or_the_exit_report(
    client: TestClient,
    broker_dirs: dict[str, Path],
    ra_hooks: _RaRecorder,
    fake_emulator: list[FakeEmulator],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Grep every surface a session has for the token: logs, status, the exit report, LAST_EXIT."""
    with caplog.at_level(logging.DEBUG):
        activated = _activate(client, broker_dirs, retroachievements=RA_LOGIN)
        status = client.get(f"{API}/session/status")
        exited = client.post(f"{API}/session/exit")
        after = client.get(f"{API}/session/status")

    assert activated.status_code == status.status_code == exited.status_code == 200
    for text in (activated.text, status.text, exited.text, after.text, caplog.text):
        assert RA_TOKEN not in text
    assert "retroachievements" not in status.json().get("user", {})
    assert "retroachievements" not in exited.json()
    assert RA_TOKEN not in repr(session.LAST_EXIT)
    assert RA_TOKEN not in repr(ra_hooks.applied)


@pytest.mark.parametrize("extra", [{}, {"retroachievements": RA_LOGIN}])
def test_an_emulator_without_the_hooks_launches_the_same_either_way(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator], extra: dict[str, Any]
) -> None:
    """AC6: an emulator on the no-op defaults launches identically with or without a login."""
    response = _activate(client, broker_dirs, **extra)

    assert response.status_code == 200
    assert fake_emulator[0].launched == (broker_dirs["roms"] / "Game.iso", None)
    assert RA_TOKEN not in repr(vars(fake_emulator[0]))


def test_the_session_record_never_holds_the_login(
    client: TestClient, broker_dirs: dict[str, Path], ra_hooks: _RaRecorder
) -> None:
    """The session dict is what status and the room read; the login is the emulator hook's alone."""
    _activate(client, broker_dirs, retroachievements=RA_LOGIN)

    assert session.SESSION is not None
    assert "retroachievements" not in session.SESSION
    assert RA_TOKEN not in repr({k: v for k, v in session.SESSION.items() if k != "emulator_obj"})


def _swap_to_waiting(
    client: TestClient, broker_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Activate with a login, then swap the game out so the room waits for a swap-in.

    Args:
        client: The app client.
        broker_dirs: The redirected ROM root and archive directories.
        monkeypatch: Pytest's attribute patcher, undone when the test ends.
    """
    monkeypatch.setattr(FakeEmulator, "supports_game_swap", True)
    monkeypatch.setattr(api, "TOKEN_CLEAR_GRACE_SECONDS", 0.0)
    assert _activate(client, broker_dirs, retroachievements=RA_LOGIN).status_code == 200
    emulator = session.current_game()["emulator_obj"]
    emulator.state_file = broker_dirs["roms"].parent / "slot.state"
    emulator.state_file.write_bytes(b"state")
    assert client.post(f"{API}/session/swap-out", params={"slot": 0}).status_code == 200


def _swap_in_body(broker_dirs: dict[str, Path], **extra: Any) -> dict[str, Any]:
    """Build a swap-in body for the fake emulator.

    Args:
        broker_dirs: The redirected ROM root and archive directories.
        **extra: Fields merged over the defaults.

    Returns:
        A `GameIn`-shaped body.
    """
    rom = broker_dirs["roms"] / "GameB.iso"
    rom.write_bytes(b"iso")
    rom_in = {"id": 6, "name": "GameB", "platform": "ps2", "path": str(rom)}
    return {"emulator": "fake", "rom": rom_in, **extra}


def test_swap_out_clears_the_login(
    client: TestClient,
    broker_dirs: dict[str, Path],
    ra_hooks: _RaRecorder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ending the game at swap-out takes its pinned login off disk while the room waits."""
    monkeypatch.setattr(FakeEmulator, "supports_game_swap", True)
    monkeypatch.setattr(api, "TOKEN_CLEAR_GRACE_SECONDS", 0.0)
    _activate(client, broker_dirs, retroachievements=RA_LOGIN)
    emulator = session.current_game()["emulator_obj"]
    emulator.state_file = broker_dirs["roms"].parent / "slot.state"
    emulator.state_file.write_bytes(b"state")
    before = ra_hooks.cleared

    assert client.post(f"{API}/session/swap-out", params={"slot": 0}).status_code == 200

    assert ra_hooks.cleared == before + 1
    assert ra_hooks.order[-1] == "clear"


def test_stateless_swap_out_clears_the_login(
    client: TestClient,
    broker_dirs: dict[str, Path],
    ra_hooks: _RaRecorder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stateless swap-out still runs the teardown clear so the login comes off disk."""
    monkeypatch.setattr(FakeEmulator, "supports_game_swap", False)
    monkeypatch.setattr(api, "TOKEN_CLEAR_GRACE_SECONDS", 0.0)
    _activate(client, broker_dirs, retroachievements=RA_LOGIN)
    before = ra_hooks.cleared

    response = client.post(f"{API}/session/swap-out", params={"slot": 0})

    assert response.status_code == 200
    assert response.json()["state_kept"] is False
    assert ra_hooks.cleared == before + 1
    assert ra_hooks.order[-1] == "clear"


def test_swap_in_with_a_login_pins_it_before_launch(
    client: TestClient,
    broker_dirs: dict[str, Path],
    ra_hooks: _RaRecorder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Swap-in takes the same field as activate and hands it over right before launch."""
    _swap_to_waiting(client, broker_dirs, monkeypatch)

    body = _swap_in_body(broker_dirs, retroachievements=RA_LOGIN)
    response = client.post(f"{API}/session/swap-in", json=body)

    assert response.status_code == 200, response.text
    assert ra_hooks.applied[-1] == base.RetroAchievementsLogin(username="ana_ra", token=RA_TOKEN)
    assert ra_hooks.order[-2:] == ["apply", "launch"]
    assert RA_TOKEN not in response.text
    game = session.current_game()
    assert game is not None and "retroachievements" not in game
    assert RA_TOKEN not in repr({k: v for k, v in game.items() if k != "emulator_obj"})


@pytest.mark.parametrize("extra", [{}, {"retroachievements": None}])
def test_swap_in_without_a_login_blanks_it(
    client: TestClient,
    broker_dirs: dict[str, Path],
    ra_hooks: _RaRecorder,
    monkeypatch: pytest.MonkeyPatch,
    extra: dict[str, Any],
) -> None:
    """A swap-in without the field applies None, so the next game never inherits the last login."""
    _swap_to_waiting(client, broker_dirs, monkeypatch)

    response = client.post(f"{API}/session/swap-in", json=_swap_in_body(broker_dirs, **extra))

    assert response.status_code == 200, response.text
    assert ra_hooks.applied[-1] is None
    assert ra_hooks.order[-2:] == ["apply", "launch"]


def test_a_failed_swap_in_clears_the_login(
    client: TestClient,
    broker_dirs: dict[str, Path],
    ra_hooks: _RaRecorder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A swap-in whose launch raises drops the game and clears the pin; the room keeps waiting."""
    _swap_to_waiting(client, broker_dirs, monkeypatch)
    monkeypatch.setattr(FakeEmulator, "launch_fails", True)

    body = _swap_in_body(broker_dirs, retroachievements=RA_LOGIN)
    response = client.post(f"{API}/session/swap-in", json=body)

    assert response.status_code == 500
    assert ra_hooks.order[-1] == "clear"
    assert ra_hooks.applied[-1] is None
    assert session.SESSION is not None
    assert session.SESSION["phase"] == session.PHASE_SWAPPING


def test_an_invalid_swap_in_login_is_refused_without_echoing_the_token(
    client: TestClient,
    broker_dirs: dict[str, Path],
    ra_hooks: _RaRecorder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Swap-in validates the login like activate: a 422 that quotes none of it, and nothing launches."""
    _swap_to_waiting(client, broker_dirs, monkeypatch)
    launches = ra_hooks.order.count("launch")
    bad = {"username": "ana_ra", "token": "Tok3n\n"}

    body = _swap_in_body(broker_dirs, retroachievements=bad)
    response = client.post(f"{API}/session/swap-in", json=body)

    assert response.status_code == 422
    assert "Tok3n" not in response.text
    assert ra_hooks.order.count("launch") == launches


_STATUS_KEYS = {
    "last_exit", "active", "session_id", "phase", "game_id", "emulator", "rom", "rom_file",
    "multiplayer", "emulator_alive", "boot_failed", "extraction_phase", "supports_states",
    "supports_game_swap", "state_slot", "started_at", "user", "viewers",
}
"""Every key status carried before it reported the RomM version."""

_CONTEXT_KEYS = {
    "sessionId", "userRole", "userToken", "userPublicId", "userPermission", "username",
    "gameName", "controllerName", "multiplayer", "emulator", "phase", "supportsSettingsReset",
    "settingsResetPending", "iframeSrc",
}
"""Every key context carried before it reported the RomM version."""


def _romm_answers(monkeypatch: pytest.MonkeyPatch, version: str) -> list[httpx.Request]:
    """Stand a RomM heartbeat up behind the version probe.

    Args:
        monkeypatch: The test's monkeypatch.
        version: The version the heartbeat reports.

    Returns:
        The probes made, appended to as they arrive.
    """
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"SYSTEM": {"VERSION": version}})

    monkeypatch.setattr(compat, "_transport", httpx.MockTransport(answer))
    return seen


def test_a_version_header_on_activate_is_reported_with_its_flags(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The version RomM names on activate is echoed, with each feature on or off for it."""
    monkeypatch.setattr(
        compat, "FEATURES", {"old": compat.parse("5.4.0"), "new": compat.parse("5.5.0")}
    )
    seen = _romm_answers(monkeypatch, "9.9.9")
    body = {
        "session_id": "sess-1",
        "emulator": "fake",
        "user": {"id": 1, "username": "ana", "display_name": "Ana"},
        "rom": {"id": 5, "name": "Game", "platform": "ps2", "path": str(_rom(broker_dirs))},
    }

    response = client.post(
        f"{API}/session/activate", json=body, headers={"X-RomM-Version": "5.4.0"}
    )
    status = client.get(f"{API}/session/status").json()

    assert response.status_code == 200
    assert seen == []
    assert status["romm_version"] == "5.4.0"
    assert fake_emulator[-1].romm_version == "5.4.0"
    assert status["features"] == {"old": True, "new": False}
    assert status["features"] == compat.flags(compat.parse("5.4.0"))


def test_without_a_header_the_callback_origin_is_asked(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A RomM that sends no version is asked over its heartbeat, at the origin it called from."""
    monkeypatch.setattr(compat, "FEATURES", {"new": compat.parse("5.5.0")})
    seen = _romm_answers(monkeypatch, "5.4.1")

    assert _activate(client, broker_dirs).status_code == 200
    status = client.get(f"{API}/session/status").json()

    assert [str(r.url) for r in seen] == ["http://testserver/api/heartbeat"]
    assert status["romm_version"] == "5.4.1"
    assert status["features"] == {"new": False}


def test_an_explicit_callback_origin_is_the_one_asked(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A split-origin deployment is asked at the base URL it gave, not where the request came from."""
    seen = _romm_answers(monkeypatch, "5.4.1")

    _activate(client, broker_dirs, callback={"base_url": "http://romm.internal:8080"})

    assert [str(r.url) for r in seen] == ["http://romm.internal:8080/api/heartbeat"]


def test_an_unreachable_romm_does_not_hold_up_the_launch(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With nothing answering the probe the game still launches, and nothing is gated."""
    monkeypatch.setattr(compat, "FEATURES", {"new": compat.parse("5.5.0")})

    response = _activate(client, broker_dirs)
    status = client.get(f"{API}/session/status").json()

    assert response.status_code == 200
    assert status["emulator_alive"] is True
    assert status["romm_version"] == "unknown"
    assert status["features"] == {"new": True}


def test_a_probe_that_blows_up_does_not_reach_the_launch(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even a bug in detection leaves the launch alone: the version is just unknown."""

    async def explode(base_url: str, header: Optional[str] = None) -> compat.Version:
        """Fail in a way detection does not expect.

        Args:
            base_url: The RomM origin.
            header: The version header.

        Raises:
            RuntimeError: Always.
        """
        raise RuntimeError("detection bug")

    monkeypatch.setattr(compat, "romm_version", explode)

    response = _activate(client, broker_dirs)

    assert response.status_code == 200
    assert client.get(f"{API}/session/status").json()["romm_version"] == "unknown"


def test_status_and_context_keep_every_key_they_had(
    client: TestClient, broker_dirs: dict[str, Path], fake_emulator: list[FakeEmulator]
) -> None:
    """Reporting the version is additive: no key an older RomM or room reads went away."""
    token = _activate(client, broker_dirs).json()["url"].split("token=")[1]

    status = client.get(f"{API}/session/status").json()
    context = client.get(f"{API}/session/context", params={"token": token}).json()

    assert set(status) >= _STATUS_KEYS
    assert set(context) >= _CONTEXT_KEYS


def test_context_tells_the_room_the_version_and_flags(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[FakeEmulator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The room page gets the same version and flags status reports."""
    monkeypatch.setattr(compat, "FEATURES", {"new": compat.parse("5.5.0")})
    _romm_answers(monkeypatch, "5.4.1")
    token = _activate(client, broker_dirs).json()["url"].split("token=")[1]

    context = client.get(f"{API}/session/context", params={"token": token}).json()

    assert context["rommVersion"] == "5.4.1"
    assert context["features"] == {"new": False}


def test_status_with_no_session_is_unchanged(client: TestClient) -> None:
    """With nothing running there is no RomM to name, and the shape stays as it was."""
    assert set(client.get(f"{API}/session/status").json()) == {"active", "last_exit"}
