"""Supermodel ROM resolution, launch command, display size and save isolation."""

import io
import json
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
    emu.launch(emu.resolve_rom_file(rom), None)
    cmd, env = spawn.call_args.args
    assert cmd == [supermodel.SUPERMODEL_BIN, str(rom), "-res=1280,720"]
    assert env["SDL_VIDEODRIVER"] == "wayland"
    assert spawn.call_args.kwargs == {"cwd": emu.save_root}


def test_launch_without_display_size_keeps_ini_resolution(
    emu: Supermodel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No `-res` when the output size can't be read."""
    rom = _rom()
    spawn = Mock()
    monkeypatch.setattr(emu, "_spawn", spawn)
    monkeypatch.setattr(supermodel, "_display_size", lambda env: None)
    emu.launch(rom, None)
    assert spawn.call_args.args[0] == [supermodel.SUPERMODEL_BIN, str(rom)]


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
def test_exit_ships_restored_saves_the_session_did_not_rewrite(
    emu: Supermodel, wrote: Optional[float]
) -> None:
    """A restored state survives a session that only rewrote NVRAM; an idle session ships nothing.

    The -0.9 case is a volume that rounded the NVRAM write's mtime to before the launch.
    """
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


def _output(
    name: str, enabled: bool, width: int, height: int, transform: str = "normal", scale: float = 1.0
) -> dict:
    """One output as `wlr-randr --json` prints it, with no refresh on a nested output."""
    return {
        "name": name,
        "enabled": enabled,
        "transform": transform,
        "scale": scale,
        "modes": [
            {"width": 800, "height": 600, "refresh": 0.0, "current": False},
            {"width": width, "height": height, "refresh": 0.0, "current": True},
        ],
    }


@pytest.mark.parametrize(
    "outputs,expected",
    [
        ([_output("WL-1", True, 1668, 892)], "1668,892"),
        ([_output("OFF", False, 640, 480), _output("WL-1", True, 1920, 1080)], "1920,1080"),
        ([_output("HDMI-A-1", True, 2560, 1600, scale=2.0)], "1280,800"),
        ([_output("HDMI-A-1", True, 1920, 1080, transform="flipped-90")], "1080,1920"),
        ([_output("OFF", False, 640, 480)], None),
    ],
)
def test_display_size(monkeypatch: pytest.MonkeyPatch, outputs: list, expected: Optional[str]) -> None:
    """The first enabled output's current mode, in logical pixels."""
    run = Mock(return_value=subprocess.CompletedProcess(["wlr-randr"], 0, json.dumps(outputs)))
    monkeypatch.setattr(subprocess, "run", run)
    assert supermodel._display_size({"WAYLAND_DISPLAY": "wayland-0"}) == expected
    assert run.call_args.args[0] == ["wlr-randr", "--json"]


@pytest.mark.parametrize("failure", [FileNotFoundError(), subprocess.TimeoutExpired("wlr-randr", 3)])
def test_display_query_failure_keeps_ini_resolution(
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception,
) -> None:
    """Without wlr-randr the INI's resolution stands."""
    monkeypatch.setattr(subprocess, "run", Mock(side_effect=failure))
    assert supermodel._display_size({}) is None
