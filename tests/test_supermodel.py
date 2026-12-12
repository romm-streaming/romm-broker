"""Supermodel ROM resolution, launch command, display size and save isolation."""

import io
import os
import subprocess
import time
import zipfile
from pathlib import Path
from typing import Optional
from unittest.mock import Mock

import pytest

from webstation_broker import saves, settings
from webstation_broker.emulators import get_emulator, supermodel
from webstation_broker.emulators.supermodel import Supermodel


@pytest.fixture
def emu(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broker_dirs: dict[str, Path]) -> Supermodel:
    """Provide an adapter whose data root is isolated, with a fixed display size.

    Args:
        tmp_path: Test workspace.
        monkeypatch: Scoped module overrides.
        broker_dirs: Shared API test paths, including the live ROM_ROOT.

    Returns:
        The adapter.
    """
    monkeypatch.setattr(supermodel, "_display_size", lambda env: "1280,720")
    monkeypatch.setattr(Supermodel, "save_root", tmp_path / "data")
    return Supermodel()


def _rom(name: str = "eca.zip") -> Path:
    """Create a ROM file in the library and return its path."""
    path = settings.rom_root() / name
    path.touch()
    return path


def test_registered_model3_adapter() -> None:
    """RomM can select Supermodel; it has no broker state controls."""
    adapter = get_emulator("supermodel")
    assert isinstance(adapter, Supermodel)
    assert not adapter.supports_states


@pytest.mark.parametrize("name", ["eca.zip", "-eca.zip"])
def test_launch_passes_absolute_rom_and_size_from_data_root(
    emu: Supermodel, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Even a leading-dash name is an absolute path, never an option."""
    rom = _rom(name)
    spawn = Mock()
    monkeypatch.setattr(emu, "_spawn", spawn)
    monkeypatch.setattr(supermodel, "base_launch_env", lambda: {"WAYLAND_DISPLAY": "wayland-0"})
    emu.launch(emu.resolve_rom_file(rom), None)
    cmd, env = spawn.call_args.args
    assert cmd == [supermodel.SUPERMODEL_BIN, str(rom), "-window", "-borderless", "-res=1280,720"]
    assert env["SDL_VIDEODRIVER"] == "wayland,x11"
    assert spawn.call_args.kwargs == {"cwd": emu.save_root}


def test_launch_uses_x11_in_an_x11_only_session(emu: Supermodel, monkeypatch: pytest.MonkeyPatch) -> None:
    """With no Wayland display in the session, SDL is pointed at X11 instead."""
    spawn = Mock()
    monkeypatch.setattr(emu, "_spawn", spawn)
    monkeypatch.setattr(supermodel, "base_launch_env", lambda: {"DISPLAY": ":0"})
    emu.launch(_rom(), None)
    assert spawn.call_args.args[1]["SDL_VIDEODRIVER"] == "x11"


def test_launch_without_display_size_keeps_ini_resolution(
    emu: Supermodel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No `-res` when the output size can't be read."""
    rom = _rom()
    spawn = Mock()
    monkeypatch.setattr(emu, "_spawn", spawn)
    monkeypatch.setattr(supermodel, "_display_size", lambda env: None)
    emu.launch(rom, None)
    assert spawn.call_args.args[0] == [supermodel.SUPERMODEL_BIN, str(rom), "-window", "-borderless"]


def test_rom_outside_library_is_refused(emu: Supermodel, tmp_path: Path) -> None:
    """A symlink out of ROM_ROOT does not resolve."""
    outside = tmp_path / "eca.zip"
    outside.write_bytes(b"outside")
    link = settings.rom_root() / "eca.zip"
    link.symlink_to(outside)
    assert emu.resolve_rom_file(link) is None


def test_folder_resolves_only_an_unambiguous_zip(emu: Supermodel) -> None:
    """One ZIP, or the one named after the folder; hidden sidecars are ignored."""
    folder = settings.rom_root() / "eca"
    folder.mkdir()
    rom = _rom("eca/ECA.ZIP")
    _rom("eca/._ECA.ZIP")
    assert emu.resolve_rom_file(folder) == rom
    _rom("eca/scud.zip")
    assert emu.resolve_rom_file(folder) == rom
    rom.unlink()
    _rom("eca/daytona2.zip")
    assert emu.resolve_rom_file(folder) is None


def test_save_archive_round_trip_and_player_isolation(emu: Supermodel) -> None:
    """NVRAM and every state slot restore together; another player's files do not survive."""
    files = {"NVRAM/eca.nv": b"nvram", "Saves/eca.st0": b"state", "Saves/eca.st4": b"slot4"}
    for relative, data in files.items():
        (emu.save_root / relative).parent.mkdir(parents=True, exist_ok=True)
        (emu.save_root / relative).write_bytes(data)
    report = saves.build_save_archive(emu.save_root, emu.save_subtrees, baseline=0)
    (emu.save_root / "NVRAM/scud.nv").write_bytes(b"other player")
    (emu.save_root / "Saves/scud.st0").write_bytes(b"other player")
    emu.clear_working_slot()
    result = saves.extract_save_archive(report["zip_bytes"], emu.save_root, emu.restore_subtrees)
    assert result["written"] == 3 and result["failed"] == 0
    for relative, data in files.items():
        assert (emu.save_root / relative).read_bytes() == data
    assert not (emu.save_root / "NVRAM/scud.nv").exists()
    assert not (emu.save_root / "Saves/scud.st0").exists()
    with zipfile.ZipFile(io.BytesIO(report["zip_bytes"])) as archive:
        assert set(archive.namelist()) == set(files)
    assert emu.save_file_kind("Saves/eca.st4") == "state"
    assert emu.save_file_kind("NVRAM/eca.nv") == "save"


@pytest.mark.parametrize("wrote", [0.0, -0.9, None])
def test_exit_to_an_old_romm_ships_restored_saves_the_session_did_not_rewrite(
    emu: Supermodel, wrote: Optional[float]
) -> None:
    """For a RomM that files the exit alone, a restored state survives a session that only rewrote NVRAM.

    An idle session ships nothing. The -0.9 case is a volume that rounded the
    NVRAM write's mtime to before the launch.
    """
    emu.romm_version = "5.4.1"
    old = time.time() - 3600
    for relative in ("NVRAM/eca.nv", "Saves/eca.st0"):
        path = emu.save_root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"restored")
        os.utime(path, (old, old))
    emu._session_start = baseline = time.time()
    if wrote is not None:
        nvram = emu.save_root / "NVRAM/eca.nv"
        nvram.write_bytes(b"rewritten at exit")
        os.utime(nvram, (baseline + wrote, baseline + wrote))
    emu.save_and_exit(None)
    report = saves.build_save_archive(emu.save_root, emu.save_subtrees, baseline=baseline)
    shipped = {f["path"] for f in report["files"]}
    assert shipped == ({"NVRAM/eca.nv", "Saves/eca.st0"} if wrote is not None else set())


@pytest.mark.parametrize(
    "answer,expected",
    [
        ("1920 1080\n", "1920,1080"),
        ("1668 892\n", "1668,892"),
        ("", None),
        ("0 1080\n", None),
        ("1920\n", None),
        ("Can't open display\n", None),
    ],
)
def test_display_size(monkeypatch: pytest.MonkeyPatch, answer: str, expected: Optional[str]) -> None:
    """The display geometry xdotool reports, or None for anything but two positive numbers."""
    run = Mock(return_value=subprocess.CompletedProcess(["xdotool"], 0, answer))
    monkeypatch.setattr(subprocess, "run", run)
    assert supermodel._display_size({"DISPLAY": ":0"}) == expected
    assert run.call_args.args[0] == ["xdotool", "getdisplaygeometry"]
    assert run.call_args.kwargs["env"] == {"DISPLAY": ":0"}


@pytest.mark.parametrize(
    "failure",
    [
        FileNotFoundError(),
        subprocess.TimeoutExpired("xdotool", 3),
        subprocess.CalledProcessError(1, "xdotool"),
    ],
)
def test_display_query_failure_keeps_ini_resolution(
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception,
) -> None:
    """Without an answer from xdotool the INI's resolution stands."""
    monkeypatch.setattr(subprocess, "run", Mock(side_effect=failure))
    assert supermodel._display_size({}) is None


@pytest.mark.parametrize("romm_version", ["5.5.0", "5.5.2", "unknown", None])
def test_exit_to_a_merging_romm_ships_only_what_the_session_wrote(
    emu: Supermodel, romm_version: Optional[str]
) -> None:
    """A RomM that merges the exit over the restored archive gets the rewritten NVRAM alone."""
    emu.romm_version = romm_version
    old = time.time() - 3600
    for relative in ("NVRAM/eca.nv", "Saves/eca.st0"):
        path = emu.save_root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"restored")
        os.utime(path, (old, old))
    emu._session_start = baseline = time.time()
    (emu.save_root / "NVRAM/eca.nv").write_bytes(b"rewritten at exit")
    emu.save_and_exit(None)
    report = saves.build_save_archive(emu.save_root, emu.save_subtrees, baseline=baseline)
    assert {f["path"] for f in report["files"]} == {"NVRAM/eca.nv"}


def test_exit_to_an_old_romm_restamps_states_newest_first_under_the_size_limit(
    emu: Supermodel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Restored NVRAM goes first, then states newest first; a state that would pass the limit stays out."""
    monkeypatch.setattr(saves, "SAVE_FILE_MAX_BYTES", 25 + supermodel._MANIFEST_ROOM)
    emu.romm_version = "5.4.1"
    old = time.time() - 3600
    restored = {
        "NVRAM/scud.nv": (b"nvra", 0),
        "Saves/eca.st0": (b"8 bytes0", 1),
        "Saves/eca.st1": (b"8 bytes1", 2),
        "Saves/eca.st2": (b"8 bytes2", 3),
    }
    for relative, (data, age) in restored.items():
        path = emu.save_root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        os.utime(path, (old + age, old + age))
    emu._session_start = baseline = time.time()
    (emu.save_root / "NVRAM/eca.nv").write_bytes(b"5byte")
    emu.save_and_exit(None)
    identity = {"session_id": "s", "game_id": "g"}
    report = saves.build_save_archive(emu.save_root, emu.save_subtrees, baseline=baseline, identity=identity)
    assert report["error"] is None
    assert saves.read_archive(report["zip_bytes"]).error is None
    assert {f["path"] for f in report["files"]} == {
        "NVRAM/eca.nv",
        "NVRAM/scud.nv",
        "Saves/eca.st2",
        "Saves/eca.st1",
    }


def test_exit_to_an_old_romm_ships_a_write_from_just_before_the_dump_baseline(emu: Supermodel) -> None:
    """The dump's baseline is taken after the launch, so a write between the two is restamped too."""
    emu.romm_version = "5.4.1"
    baseline = time.time()
    emu._session_start = baseline - 1.5
    nvram = emu.save_root / "NVRAM/eca.nv"
    nvram.parent.mkdir(parents=True)
    nvram.write_bytes(b"written")
    os.utime(nvram, (baseline - 2.5, baseline - 2.5))
    emu.save_and_exit(None)
    report = saves.build_save_archive(emu.save_root, emu.save_subtrees, baseline=baseline)
    assert {f["path"] for f in report["files"]} == {"NVRAM/eca.nv"}
