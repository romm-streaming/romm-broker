"""Tests for the RPCS3 emulator module.

Covers config/ipc patching, the savestates symlink, save_subtrees, resume
target selection, save-and-exit, and boot verification.
"""

import io
import logging
import os
import shlex
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import Callable, NoReturn, Optional

import pytest

from webstation_broker import imports, saves, settings
from webstation_broker.emulators import pine, rpcs3
from webstation_broker.emulators.base import EmulatorNotInstalledError, EmulatorNotRunnableError

from .conftest import import_zip, preflight_import, restore_import


@pytest.fixture
def rpcs3_dirs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Path]:
    """Point the RPCS3 emulator's dev_hdd0 layout and the ROM root at temp directories."""
    rom_root = tmp_path / "romm"
    rom_root.mkdir()
    data_dir = tmp_path / "data"
    dev_hdd0 = data_dir / "dev_hdd0"
    user_home = dev_hdd0 / "home" / "00000001"
    game_dir = dev_hdd0 / "game"
    sstate_root = data_dir / "savestates"
    sstate_link = dev_hdd0 / "savestates"
    dev_hdd0.mkdir(parents=True)
    game_dir.mkdir()
    (user_home / "savedata").mkdir(parents=True)

    monkeypatch.setattr(rpcs3, "DATA_DIR", data_dir)
    monkeypatch.setattr(rpcs3, "CONFIG_PATH", data_dir / "config.yml")
    monkeypatch.setattr(rpcs3, "IPC_PATH", data_dir / "ipc.yml")
    monkeypatch.setattr(rpcs3, "DEV_HDD0", dev_hdd0)
    monkeypatch.setattr(rpcs3, "USER_HOME", user_home)
    monkeypatch.setattr(rpcs3, "EXDATA_DIR", user_home / "exdata")
    monkeypatch.setattr(rpcs3, "GAME_DIR", game_dir)
    monkeypatch.setattr(rpcs3, "SSTATE_ROOT", sstate_root)
    monkeypatch.setattr(rpcs3, "_SSTATE_LINK", sstate_link)
    monkeypatch.setattr(rpcs3.Rpcs3, "save_root", dev_hdd0)
    monkeypatch.setattr(rpcs3, "ROM_ROOT", rom_root)
    monkeypatch.setattr(settings, "ROM_ROOT", rom_root)
    return {
        "rom_root": rom_root,
        "data_dir": data_dir,
        "dev_hdd0": dev_hdd0,
        "user_home": user_home,
        "game_dir": game_dir,
        "sstate_root": sstate_root,
        "sstate_link": sstate_link,
    }


def _touch(path: Path, mtime: Optional[float] = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"state")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _write_pkg(path: Path, title_id: str) -> Path:
    """Write a .pkg whose header carries `title_id` in its content id.

    Only the 0x60-byte header `_pkg_title_id` reads is real; the payload a
    genuine PKG carries after it is irrelevant to every code path under test.
    """
    header = bytearray(0x60)
    header[0:4] = b"\x7fPKG"
    content_id = f"UP0001-{title_id}_00-0000000000000000".encode("ascii")
    header[0x30 : 0x30 + len(content_id)] = content_id
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(header))
    return path


def _sfo(title_id: str) -> bytes:
    """Build a PARAM.SFO holding only a TITLE_ID entry."""
    key = b"TITLE_ID\0\0\0\0"
    value = title_id.encode("ascii") + b"\0"
    value += b"\0" * (-len(value) % 4)
    key_start = 0x14 + 16
    data_start = key_start + len(key)
    header = b"\x00PSF" + struct.pack("<IIII", 0x0101, key_start, data_start, 1)
    entry = struct.pack("<HHIII", 0, 0x0204, len(value), len(value), 0)
    return header + entry + key + value


def _iso_record(name: bytes, extent: int, size: int, is_dir: bool) -> bytes:
    """Build one ISO9660 directory record."""
    length = 33 + len(name) + (len(name) + 1) % 2
    rec = bytearray(length)
    rec[0] = length
    rec[2:10] = struct.pack("<I", extent) + struct.pack(">I", extent)
    rec[10:18] = struct.pack("<I", size) + struct.pack(">I", size)
    rec[25] = 2 if is_dir else 0
    rec[32] = len(name)
    rec[33 : 33 + len(name)] = name
    return bytes(rec)


def _write_iso(path: Path, title_id: str, game_dir: bytes = b"PS3_GAME") -> Path:
    """Write a decrypted PS3 disc image whose PS3_GAME/PARAM.SFO carries `title_id`.

    Only the ISO9660 tree down to PARAM.SFO is real: the volume descriptor at
    sector 16, the root at 18, `game_dir` at 19 and the SFO at 20.
    """
    sector = 2048
    sfo = _sfo(title_id)
    image = bytearray(21 * sector)
    pvd = bytearray(sector)
    pvd[0:7] = b"\x01CD001\x01"
    pvd[156:190] = _iso_record(b"\0", 18, sector, True)
    image[16 * sector : 17 * sector] = pvd
    image[17 * sector : 17 * sector + 7] = b"\xffCD001\x01"
    root = _iso_record(b"\0", 18, sector, True) + _iso_record(b"\1", 18, sector, True)
    root += _iso_record(b"PS3_DISC.SFB;1", 20, 0, False) + _iso_record(game_dir, 19, sector, True)
    image[18 * sector : 18 * sector + len(root)] = root
    game = _iso_record(b"\0", 19, sector, True) + _iso_record(b"\1", 18, sector, True)
    game += _iso_record(b"PARAM.SFO;1", 20, len(sfo), False)
    image[19 * sector : 19 * sector + len(game)] = game
    image[20 * sector : 20 * sector + len(sfo)] = sfo
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(image))
    return path


# -- config.yml / ipc.yml patching --


def test_patch_config_seeds_a_missing_file_with_every_forced_key(rpcs3_dirs: dict[str, Path]) -> None:
    """Patch config seeds a missing file with every forced key."""
    rpcs3._patch_config()

    text = rpcs3.CONFIG_PATH.read_text()
    assert "Miscellaneous:" in text
    assert "  Automatically start games after boot: true" in text
    assert "  Exit RPCS3 when process finishes: true" in text
    assert "  Pause emulation on RPCS3 focus loss: false" in text


def test_patch_config_overwrites_a_conflicting_value_but_keeps_the_rest(rpcs3_dirs: dict[str, Path]) -> None:
    """Patch config overwrites a conflicting value but keeps the rest."""
    rpcs3.CONFIG_PATH.write_text(
        "Miscellaneous:\n"
        "  Exit RPCS3 when process finishes: false\n"
        "  Some Other Setting: 5\n"
    )

    rpcs3._patch_config()

    text = rpcs3.CONFIG_PATH.read_text()
    assert "  Exit RPCS3 when process finishes: true" in text
    assert "  Some Other Setting: 5" in text


def test_patch_ipc_seeds_a_missing_file_as_a_flat_key(rpcs3_dirs: dict[str, Path]) -> None:
    """Patch IPC seeds a missing file as a flat key."""
    rpcs3._patch_ipc()

    assert rpcs3.IPC_PATH.read_text().strip() == "IPC Server enabled: true"


def test_patch_ipc_overwrites_an_existing_flat_key(rpcs3_dirs: dict[str, Path]) -> None:
    """Patch IPC overwrites an existing flat key."""
    rpcs3.IPC_PATH.write_text("IPC Server enabled: false\nIPC Port: 28080\n")

    rpcs3._patch_ipc()

    text = rpcs3.IPC_PATH.read_text()
    assert "IPC Server enabled: true" in text
    assert "IPC Port: 28080" in text


# -- savestates symlink --


def test_ensure_sstate_link_creates_a_fresh_symlink(rpcs3_dirs: dict[str, Path]) -> None:
    """Ensure sstate link creates a fresh symlink."""
    rpcs3._ensure_sstate_link()

    link = rpcs3_dirs["sstate_link"]
    assert link.is_symlink()
    assert link.resolve() == rpcs3_dirs["sstate_root"].resolve()


def test_ensure_sstate_link_is_idempotent(rpcs3_dirs: dict[str, Path]) -> None:
    """Ensure sstate link is idempotent."""
    rpcs3._ensure_sstate_link()
    rpcs3._ensure_sstate_link()

    assert rpcs3_dirs["sstate_link"].resolve() == rpcs3_dirs["sstate_root"].resolve()


def test_ensure_sstate_link_repoints_a_symlink_at_the_wrong_target(
    rpcs3_dirs: dict[str, Path], tmp_path: Path
) -> None:
    """Ensure sstate link repoints a symlink at the wrong target."""
    wrong = tmp_path / "wrong"
    wrong.mkdir()
    rpcs3_dirs["sstate_link"].symlink_to(wrong, target_is_directory=True)

    rpcs3._ensure_sstate_link()

    assert rpcs3_dirs["sstate_link"].resolve() == rpcs3_dirs["sstate_root"].resolve()


def test_ensure_sstate_link_leaves_a_real_directory_alone(rpcs3_dirs: dict[str, Path]) -> None:
    """Ensure sstate link leaves a real directory alone."""
    real = rpcs3_dirs["sstate_link"]
    real.mkdir()
    (real / "marker").write_text("do not touch")

    rpcs3._ensure_sstate_link()

    assert not real.is_symlink()
    assert (real / "marker").exists()


def test_clearing_the_working_slot_ensures_the_symlink(rpcs3_dirs: dict[str, Path]) -> None:
    """clear_working_slot creates the savestates symlink even with no prior state."""
    rpcs3.Rpcs3().clear_working_slot()

    assert rpcs3_dirs["sstate_link"].is_symlink()


def test_building_every_emulator_does_not_touch_the_symlink(rpcs3_dirs: dict[str, Path]) -> None:
    """Construction alone must not create the savestates symlink.

    clear_working_slot, not __init__/save_subtrees, is what creates the link:
    a registry sweep constructs every emulator against real paths with no
    per-emulator redirect, so construction alone must stay read-only.
    """
    rpcs3.Rpcs3()

    assert not rpcs3_dirs["sstate_link"].exists()


def test_clearing_the_working_slot_drops_the_incoming_titles_leftover_state(
    rpcs3_dirs: dict[str, Path], tmp_path: Path
) -> None:
    """A stale state from a previous session must not outrank a fresh restore.

    A state left behind by a previous session must not outrank (by mtime)
    whatever this session's own archive restore brings back.
    """
    stale = _touch(rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_1.SAVESTAT")
    pkg = _write_pkg(tmp_path / "roms" / "game.pkg", "BLUS30443")

    emu = rpcs3.Rpcs3()
    assert emu.resolve_rom_file(pkg) == pkg
    emu.clear_working_slot()

    assert not stale.exists()
    assert rpcs3_dirs["sstate_root"].is_dir()


def test_clearing_the_working_slot_spares_every_other_titles_state(
    rpcs3_dirs: dict[str, Path], tmp_path: Path
) -> None:
    """Another title's state may not have been archived yet, so it must survive."""
    other_title = _touch(rpcs3_dirs["sstate_root"] / "OTHER0000" / "OTHER0000_1.SAVESTAT")
    pkg = _write_pkg(tmp_path / "roms" / "game.pkg", "BLUS30443")

    emu = rpcs3.Rpcs3()
    emu.resolve_rom_file(pkg)
    emu.clear_working_slot()

    assert other_title.exists()


def test_clearing_the_working_slot_keeps_states_when_the_title_is_unknown(
    rpcs3_dirs: dict[str, Path], tmp_path: Path
) -> None:
    """An .iso with no readable PARAM.SFO names no title, so the clear has nothing to scope to."""
    kept = _touch(rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_1.SAVESTAT")
    iso = tmp_path / "roms" / "game.iso"
    iso.parent.mkdir(parents=True)
    iso.write_bytes(b"iso")

    emu = rpcs3.Rpcs3()
    emu.resolve_rom_file(iso)
    emu.clear_working_slot()

    assert kept.exists()


def test_clearing_the_working_slot_scopes_to_the_title_an_iso_carries(
    rpcs3_dirs: dict[str, Path], tmp_path: Path
) -> None:
    """A disc image's PARAM.SFO names its title, so its stale state goes and no clear is deferred."""
    stale = _touch(rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_1.SAVESTAT")
    other_title = _touch(rpcs3_dirs["sstate_root"] / "OTHER0000" / "OTHER0000_1.SAVESTAT")
    iso = _write_iso(tmp_path / "roms" / "game.iso", "BLUS30443")

    emu = rpcs3.Rpcs3()
    emu.resolve_rom_file(iso)
    emu.clear_working_slot()

    assert not stale.exists()
    assert other_title.exists()
    assert emu._leftover_snapshot is None


def test_clearing_the_working_slot_keeps_states_without_a_resolved_rom(
    rpcs3_dirs: dict[str, Path],
) -> None:
    """No resolved boot target means no title to clear for, so nothing goes."""
    kept = _touch(rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_1.SAVESTAT")

    rpcs3.Rpcs3().clear_working_slot()

    assert kept.exists()


def test_clearing_the_working_slot_snapshots_leftovers_when_the_title_is_unknown(
    rpcs3_dirs: dict[str, Path], tmp_path: Path
) -> None:
    """An unknown title id must still record a pre-restore snapshot to diff against later.

    clear_working_slot cannot scope a clear without a title id, but the
    files sitting under SSTATE_ROOT right now are exactly what a later
    deferred clear needs to tell a leftover apart from this session's
    restore, once PINE names the title.
    """
    leftover = _touch(rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_1.SAVESTAT")
    iso = tmp_path / "roms" / "game.iso"
    iso.parent.mkdir(parents=True)
    iso.write_bytes(b"iso")

    emu = rpcs3.Rpcs3()
    emu.resolve_rom_file(iso)
    emu.clear_working_slot()

    assert emu._leftover_snapshot == {leftover: (leftover.stat().st_size, leftover.stat().st_mtime)}


def test_clearing_the_working_slot_records_no_snapshot_when_the_title_is_known(
    rpcs3_dirs: dict[str, Path], tmp_path: Path
) -> None:
    """A known title id already scopes its own clear, so no deferred snapshot is needed."""
    pkg = _write_pkg(tmp_path / "roms" / "game.pkg", "BLUS30443")

    emu = rpcs3.Rpcs3()
    emu.resolve_rom_file(pkg)
    emu.clear_working_slot()

    assert emu._leftover_snapshot is None


# -- stale save data --


def test_clearing_the_working_slot_drops_the_last_players_save_data(
    rpcs3_dirs: dict[str, Path], tmp_path: Path
) -> None:
    """A previous player's cellSaveData dir must not survive into this session.

    The restore only writes the members this player's archive names, so an
    untouched leftover would still be sitting in the save dir at exit, where
    the restamp ships the dir whole into this player's own archive.
    """
    leftover = _touch(rpcs3.USER_HOME / "savedata" / "BLUS30443-AUTO" / "SAVE.BIN")
    pkg = _write_pkg(tmp_path / "roms" / "game.pkg", "BLUS30443")

    emu = rpcs3.Rpcs3()
    emu.resolve_rom_file(pkg)
    emu.clear_working_slot()

    assert not leftover.exists()
    assert not leftover.parent.exists()


def test_clearing_the_working_slot_drops_another_titles_save_data_too(
    rpcs3_dirs: dict[str, Path], tmp_path: Path
) -> None:
    """A save dir named for another title is another player's data just the same."""
    other = _touch(rpcs3.USER_HOME / "savedata" / "BLES00001-AUTO" / "SAVE.BIN")
    pkg = _write_pkg(tmp_path / "roms" / "game.pkg", "BLUS30443")

    emu = rpcs3.Rpcs3()
    emu.resolve_rom_file(pkg)
    emu.clear_working_slot()

    assert not other.exists()


def test_clearing_the_working_slot_drops_save_data_without_a_resolved_rom(
    rpcs3_dirs: dict[str, Path],
) -> None:
    """Save data needs no title id to clear, unlike a savestate dir.

    A boot target whose title id only PINE can supply leaves the savestate
    clear waiting on the watchdog, but the save-data clear has nothing to
    wait for and must not be deferred with it.
    """
    leftover = _touch(rpcs3.USER_HOME / "savedata" / "BLUS30443-AUTO" / "SAVE.BIN")

    rpcs3.Rpcs3().clear_working_slot()

    assert not leftover.exists()


def _hdd_install(game_dir: Path, size: int = 16) -> Path:
    """Write a disc game's HDD install: `game/<id>/` with data under USRDIR and no EBOOT.BIN.

    Args:
        game_dir: The `dev_hdd0/game` dir.
        size: The install data's size in bytes.

    Returns:
        The install's folder.
    """
    install = game_dir / "BLUS30359"
    _touch(install / "PARAM.SFO")
    _touch(install / "USRDIR" / "install.dat").write_bytes(b"\0" * size)
    return install


def test_clearing_the_working_slot_keeps_a_disc_games_hdd_install(
    rpcs3_dirs: dict[str, Path], tmp_path: Path
) -> None:
    """A disc game's HDD install has no EBOOT.BIN; clearing it costs a reinstall every boot."""
    install = _hdd_install(rpcs3_dirs["game_dir"])
    iso = _touch(tmp_path / "roms" / "game.iso")

    emu = rpcs3.Rpcs3()
    emu.resolve_rom_file(iso)
    emu.clear_working_slot()

    assert (install / "USRDIR" / "install.dat").exists()


def test_clearing_the_working_slot_keeps_installed_pkg_titles(
    rpcs3_dirs: dict[str, Path],
) -> None:
    """An installed title is the game itself, not save data, so the clear leaves it."""
    eboot = _touch(rpcs3_dirs["game_dir"] / "BLUS30443" / "USRDIR" / "EBOOT.BIN")

    rpcs3.Rpcs3().clear_working_slot()

    assert eboot.exists()


def test_clearing_the_working_slot_logs_save_data_it_cannot_remove(
    rpcs3_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A save dir that cannot be removed is reported, never silently left in place."""
    _touch(rpcs3.USER_HOME / "savedata" / "BLUS30443-AUTO" / "SAVE.BIN")

    def boom(path: Path) -> NoReturn:
        raise OSError("read-only file system")

    monkeypatch.setattr(rpcs3.shutil, "rmtree", boom)

    with caplog.at_level(logging.WARNING):
        rpcs3.Rpcs3().clear_working_slot()

    assert "could not clear stale save data" in caplog.text


def test_rpcs3_declares_that_it_clears_stale_saves(rpcs3_dirs: dict[str, Path]) -> None:
    """The activate contract's flag has to match what clear_working_slot actually does."""
    assert rpcs3.Rpcs3.clears_stale_saves is True


def test_exit_cannot_ship_a_previous_players_leftover_saves(
    rpcs3_dirs: dict[str, Path],
    no_boot_watchdog: list[tuple[str, tuple]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The exit restamp can only reach files this session's own activate left behind.

    save_and_exit restamps a session save dir whole so a partially rewritten
    save ships intact, which is exactly why nothing from an earlier session
    may still be in that dir by then.
    """
    monkeypatch.setattr(rpcs3, "_patch_config", lambda: None)
    monkeypatch.setattr(rpcs3, "_patch_ipc", lambda: None)
    monkeypatch.setattr(rpcs3.Rpcs3, "_spawn", lambda self, cmd, env: None)
    monkeypatch.setattr(rpcs3.Rpcs3, "stop", lambda self: None)
    leftover = _touch(rpcs3.USER_HOME / "savedata" / "BLUS30443-AUTO" / "OLD.BIN", mtime=1000)
    eboot = _touch(rpcs3_dirs["game_dir"] / "BLUS30443" / "USRDIR" / "EBOOT.BIN")

    emu = rpcs3.Rpcs3()
    emu.resolve_rom_file(eboot)
    emu.clear_working_slot()
    emu.launch(eboot, None)
    mine = _touch(rpcs3.USER_HOME / "savedata" / "BLUS30443-AUTO" / "MINE.BIN", mtime=1000)
    emu.save_and_exit(None)

    assert not leftover.exists()
    assert mine.stat().st_mtime > emu._session_start


# -- save_subtrees --


def test_the_dump_leaves_out_everything_under_game(rpcs3_dirs: dict[str, Path]) -> None:
    """Installed titles, patches and disc installs under game/ are not save data."""
    _hdd_install(rpcs3_dirs["game_dir"])
    _touch(rpcs3_dirs["game_dir"] / "BLUS30443" / "USRDIR" / "EBOOT.BIN")

    assert rpcs3.Rpcs3().save_subtrees == ("home/00000001/savedata", "savestates")


def test_the_dump_ships_the_save_beside_an_install_over_the_size_limit(
    rpcs3_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A disc install bigger than the dump's size limit does not sink the save beside it."""
    monkeypatch.setattr(saves, "SAVE_FILE_MAX_BYTES", 1024)
    baseline = time.time() - 1
    _hdd_install(rpcs3_dirs["game_dir"], size=4096)
    _touch(rpcs3.USER_HOME / "savedata" / "BLUS30359-SAVE" / "SAVE.DAT").write_bytes(b"progress")

    emu = rpcs3.Rpcs3()
    report = saves.build_save_archive(emu.save_root, emu.save_subtrees, baseline)

    assert report["error"] is None
    assert report["zip_bytes"] is not None
    with zipfile.ZipFile(io.BytesIO(report["zip_bytes"])) as zf:
        assert "home/00000001/savedata/BLUS30359-SAVE/SAVE.DAT" in zf.namelist()


def test_a_restore_writes_into_what_the_dump_ships_and_passes_game_over(rpcs3_dirs: dict[str, Path]) -> None:
    """A restore writes only where the dump reads, before the clear or after, and never into game/."""
    emu = rpcs3.Rpcs3()
    before = emu.restore_subtrees

    emu.clear_working_slot()

    assert before == emu.restore_subtrees == emu.save_subtrees == ("home/00000001/savedata", "savestates")
    assert emu.retired_subtrees == ("game",)


# -- state snapshot / diff --


def test_newest_state_reads_the_newest_file_for_the_title(rpcs3_dirs: dict[str, Path]) -> None:
    """Newest state reads the newest file for the title."""
    _touch(rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_1.SAVESTAT", mtime=1000)
    newest = _touch(
        rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_2.SAVESTAT", mtime=3000
    )
    _touch(rpcs3_dirs["sstate_root"] / "OTHER00000" / "OTHER00000_9.SAVESTAT", mtime=9000)

    assert rpcs3._newest_state("BLUS30443") == newest


def test_newest_state_is_none_without_a_title_dir(rpcs3_dirs: dict[str, Path]) -> None:
    """Newest state is none without a title dir."""
    assert rpcs3._newest_state("BLUS30443") is None
    assert rpcs3._newest_state(None) is None


@pytest.mark.parametrize("ext", [".SAVESTAT", ".SAVESTAT.zst", ".SAVESTAT.gz"])
def test_newest_state_matches_every_extension_rpcs3_actually_writes(
    rpcs3_dirs: dict[str, Path], ext: str
) -> None:
    """Newest state matches every extension RPCS3 actually writes."""
    state = _touch(rpcs3_dirs["sstate_root"] / "BLUS30443" / f"BLUS30443_1{ext}")

    assert rpcs3._newest_state("BLUS30443") == state


def test_changed_state_finds_the_file_that_appeared(rpcs3_dirs: dict[str, Path]) -> None:
    """Changed state finds the file that appeared."""
    before = rpcs3._state_snapshot("BLUS30443")
    new = _touch(rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_1.SAVESTAT")

    assert rpcs3._changed_state("BLUS30443", before) == new


def test_changed_state_finds_a_rewritten_file_by_size(rpcs3_dirs: dict[str, Path]) -> None:
    """Changed state finds a rewritten file by size."""
    p = _touch(rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_1.SAVESTAT")
    before = rpcs3._state_snapshot("BLUS30443")
    p.write_bytes(b"a longer state than before")

    assert rpcs3._changed_state("BLUS30443", before) == p


def test_changed_state_is_none_when_nothing_moved(rpcs3_dirs: dict[str, Path]) -> None:
    """Changed state is none when nothing moved."""
    _touch(rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_1.SAVESTAT")
    before = rpcs3._state_snapshot("BLUS30443")

    assert rpcs3._changed_state("BLUS30443", before) is None


def test_changed_state_picks_the_newest_when_several_files_changed(rpcs3_dirs: dict[str, Path]) -> None:
    """_changed_state must pick the newest file, not just any changed file.

    Must agree with _newest_state, which resume selection relies on, not
    just report whichever changed file the directory glob happens to yield
    first.
    """
    before = rpcs3._state_snapshot("BLUS30443")
    _touch(rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_1.SAVESTAT", mtime=1000)
    newest = _touch(
        rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_2.SAVESTAT", mtime=3000
    )

    assert rpcs3._changed_state("BLUS30443", before) == newest


def test_all_state_files_spans_every_title_dir(rpcs3_dirs: dict[str, Path]) -> None:
    """All state files spans every title dir."""
    a = _touch(rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_1.SAVESTAT", mtime=1000)
    b = _touch(rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_2.SAVESTAT.zst", mtime=2000)
    c = _touch(rpcs3_dirs["sstate_root"] / "OTHER00000" / "OTHER00000_1.SAVESTAT.gz", mtime=3000)

    snap = rpcs3._all_state_files()

    assert set(snap) == {a, b, c}
    assert snap[c] == (a.stat().st_size, 3000)


def test_all_state_files_is_empty_when_the_root_does_not_exist(
    rpcs3_dirs: dict[str, Path]
) -> None:
    """A savestates root that was never created must read as no states, not raise."""
    assert not rpcs3_dirs["sstate_root"].exists()

    assert rpcs3._all_state_files() == {}


def test_all_state_files_ignores_files_sitting_directly_in_the_root(
    rpcs3_dirs: dict[str, Path]
) -> None:
    """Only title dirs hold states, so a loose file in the root must be skipped."""
    rpcs3_dirs["sstate_root"].mkdir(parents=True)
    (rpcs3_dirs["sstate_root"] / "stray.SAVESTAT").write_bytes(b"state")
    kept = _touch(rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_1.SAVESTAT")

    assert set(rpcs3._all_state_files()) == {kept}


def test_all_state_files_reports_a_root_it_cannot_list(
    rpcs3_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An unlistable savestates root must log and read as no states, not raise."""
    rpcs3_dirs["sstate_root"].mkdir(parents=True)

    def deny(_self: Path) -> NoReturn:
        raise PermissionError("nope")

    monkeypatch.setattr(Path, "iterdir", deny)

    with caplog.at_level(logging.WARNING):
        assert rpcs3._all_state_files() == {}

    assert "could not list" in caplog.text


# -- deferred leftover-savestate clear --


def test_clear_leftover_states_drops_files_unchanged_since_the_snapshot(
    rpcs3_dirs: dict[str, Path]
) -> None:
    """A file that matches the pre-restore snapshot exactly must be dropped."""
    stale = _touch(rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_1.SAVESTAT", mtime=1000)
    before = rpcs3._state_snapshot("BLUS30443")

    rpcs3._clear_leftover_states("BLUS30443", before)

    assert not stale.exists()


def test_clear_leftover_states_keeps_a_file_the_restore_changed(
    rpcs3_dirs: dict[str, Path]
) -> None:
    """A file whose size/mtime moved since the snapshot was taken must be kept.

    The restore can overwrite a leftover in place with a state carrying an
    older archived mtime, so identity, not recency, is what tells a kept
    file apart from a stale one.
    """
    path = _touch(rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_1.SAVESTAT", mtime=1000)
    before = rpcs3._state_snapshot("BLUS30443")
    _touch(path, mtime=500)  # restore overwrote it with an older archived save

    rpcs3._clear_leftover_states("BLUS30443", before)

    assert path.exists()


def test_clear_leftover_states_keeps_a_file_the_restore_added(
    rpcs3_dirs: dict[str, Path]
) -> None:
    """A file absent from the pre-restore snapshot must be kept, not swept."""
    before = rpcs3._state_snapshot("BLUS30443")
    added = _touch(rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_2.SAVESTAT")

    rpcs3._clear_leftover_states("BLUS30443", before)

    assert added.exists()


def test_clear_leftover_states_is_a_noop_with_an_empty_snapshot(
    rpcs3_dirs: dict[str, Path]
) -> None:
    """A known title id with nothing recorded beforehand must touch nothing."""
    kept = _touch(rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_1.SAVESTAT")

    rpcs3._clear_leftover_states("BLUS30443", {})

    assert kept.exists()


def test_clear_leftover_states_logs_a_file_it_cannot_remove(
    rpcs3_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An unremovable leftover must be logged, not raise past the caller."""
    stale = _touch(rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_1.SAVESTAT", mtime=1000)
    before = rpcs3._state_snapshot("BLUS30443")

    def deny(_self: Path) -> NoReturn:
        raise PermissionError("nope")

    monkeypatch.setattr(Path, "unlink", deny)

    with caplog.at_level(logging.WARNING):
        rpcs3._clear_leftover_states("BLUS30443", before)

    assert "could not clear leftover savestate" in caplog.text
    assert stale.exists()


# -- launch process group / open descriptors --

needs_procfs = pytest.mark.skipif(
    not Path("/proc/self/fd").is_dir(), reason="requires a Linux procfs"
)


def _run_in_own_session(script: str) -> "subprocess.Popen[bytes]":
    """Start `script` under `sh` in a session of its own, the way `_spawn` does."""
    return subprocess.Popen(
        ["sh", "-c", script],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _kill_group(proc: "subprocess.Popen[bytes]") -> None:
    """Tear down a whole test launch, children included."""
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except OSError:
        proc.kill()
    proc.wait(timeout=10)


def _wait_until(predicate: Callable[[], bool], timeout: float = 10.0) -> bool:
    """Poll `predicate` until it holds or `timeout` seconds pass."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def test_launch_pids_is_empty_without_a_process_handle() -> None:
    """No handle means no pids to inspect, not a crash."""
    assert rpcs3._launch_pids(None) == []


@needs_procfs
def test_launch_pids_finds_children_of_the_group_leader() -> None:
    """The AppImage wrapper's children must be found, not just the leader.

    RPCS3_BIN is an AppRun wrapper, so the pid the broker holds is never the
    process that writes a savestate; the whole process group has to come back.
    """
    proc = _run_in_own_session("sleep 30 & wait")
    try:
        assert _wait_until(lambda: len(rpcs3._launch_pids(proc.pid)) > 1)
        pids = rpcs3._launch_pids(proc.pid)
        assert proc.pid in pids
        assert all(os.getpgid(p) == proc.pid for p in pids)
    finally:
        _kill_group(proc)


@needs_procfs
def test_launch_pids_falls_back_to_the_leader_when_it_is_already_gone() -> None:
    """A pid that has exited still reports itself, and never raises."""
    proc = _run_in_own_session("exit 0")
    proc.wait(timeout=10)

    # The Popen handle is reaped, so the pid resolves to nothing at all.
    assert rpcs3._launch_pids(proc.pid) in ([proc.pid], [])


def test_launch_pids_falls_back_to_the_leader_when_proc_cannot_be_scanned(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An unreadable /proc must degrade to the leader alone, not raise."""

    def deny(_self: Path) -> NoReturn:
        raise PermissionError("nope")

    monkeypatch.setattr(Path, "iterdir", deny)

    with caplog.at_level(logging.DEBUG, logger=rpcs3.log.name):
        assert rpcs3._launch_pids(os.getpid()) == [os.getpid()]

    assert "could not scan /proc" in caplog.text


@needs_procfs
def test_launch_pids_skips_a_process_that_exits_mid_scan(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pid that disappears between listing /proc and reading it must be skipped."""
    real_getpgid = os.getpgid
    mine = os.getpid()

    def vanishing(pid: int) -> int:
        if pid != mine:
            raise ProcessLookupError(pid)
        return real_getpgid(pid)

    monkeypatch.setattr(rpcs3.os, "getpgid", vanishing)

    assert rpcs3._launch_pids(mine) == [mine]


def test_holds_open_is_false_without_a_process_handle(tmp_path: Path) -> None:
    """No handle means the descriptor test cannot contribute, so it says False."""
    target = tmp_path / "BLUS30443_1.SAVESTAT"
    target.write_bytes(b"state")

    assert rpcs3._holds_open(None, target) is False


@needs_procfs
def test_holds_open_sees_a_descriptor_the_test_process_itself_holds(tmp_path: Path) -> None:
    """An open descriptor on the state file reads as held, read-only included."""
    target = tmp_path / "BLUS30443_1.SAVESTAT"
    target.write_bytes(b"state")

    with target.open("rb"):
        assert rpcs3._holds_open(os.getpid(), target) is True
    assert rpcs3._holds_open(os.getpid(), target) is False


@needs_procfs
def test_holds_open_sees_a_descriptor_held_by_a_child_of_the_leader(tmp_path: Path) -> None:
    """The wrapper's child, not the leader, is what holds the state file open."""
    target = tmp_path / "BLUS30443_1.SAVESTAT"
    target.write_bytes(b"state")
    quoted = shlex.quote(str(target))
    proc = _run_in_own_session(f"sh -c 'exec 3<{quoted}; sleep 30' & wait")
    try:
        assert _wait_until(lambda: rpcs3._holds_open(proc.pid, target))
        # The leader never opened the file, so only the group scan can see the write.
        leader_fds = {os.path.realpath(fd) for fd in Path(f"/proc/{proc.pid}/fd").iterdir()}
        assert os.path.realpath(target) not in leader_fds
    finally:
        _kill_group(proc)


@needs_procfs
def test_holds_open_resolves_the_state_file_through_a_symlink(tmp_path: Path) -> None:
    """dev_hdd0/savestates is a symlink, so both spellings must compare equal."""
    real = tmp_path / "real"
    real.mkdir()
    target = real / "BLUS30443_1.SAVESTAT"
    target.write_bytes(b"state")
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)

    with target.open("rb"):
        assert rpcs3._holds_open(os.getpid(), link / target.name) is True


def test_holds_open_is_false_when_the_descriptor_list_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A /proc entry that vanishes or is unreadable must log and read as False."""
    target = tmp_path / "BLUS30443_1.SAVESTAT"
    target.write_bytes(b"state")
    monkeypatch.setattr(rpcs3, "_launch_pids", lambda _pid: [4242])

    def deny(_self: Path) -> NoReturn:
        raise FileNotFoundError("gone")

    monkeypatch.setattr(Path, "iterdir", deny)

    with caplog.at_level(logging.DEBUG, logger=rpcs3.log.name):
        assert rpcs3._holds_open(4242, target) is False

    assert "could not read the open files" in caplog.text


# -- save state write confirmation --


class _SleepClock:
    """A monotonic clock that only advances when the code under test sleeps."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def sleep_clock(monkeypatch: pytest.MonkeyPatch) -> _SleepClock:
    """Drive `_wait_for_state_write`'s poll loop without real sleeping."""
    clock = _SleepClock()
    monkeypatch.setattr(rpcs3.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(rpcs3.time, "sleep", clock.sleep)
    return clock


def test_wait_for_state_write_returns_the_file_once_its_size_stops_changing(
    rpcs3_dirs: dict[str, Path]
) -> None:
    """Wait for state write returns the file once its size stops changing."""
    serial = "BLUS30443"
    before = rpcs3._state_snapshot(serial)
    target = _touch(rpcs3_dirs["sstate_root"] / serial / f"{serial}_1.SAVESTAT")

    result = rpcs3._wait_for_state_write(serial, before, time.monotonic() + 5.0)

    assert result == target


def test_wait_for_state_write_returns_none_when_the_file_never_stabilizes(
    rpcs3_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file still growing past the deadline must be reported as unsaved.

    A file that keeps growing past the deadline must be reported as
    unsaved, not handed back as if the write had finished.
    """
    monkeypatch.setattr(rpcs3.time, "sleep", lambda _seconds: None)
    serial = "BLUS30443"
    target = _touch(rpcs3_dirs["sstate_root"] / serial / f"{serial}_1.SAVESTAT")
    counter = {"n": 0}

    def growing_changed_state(_serial: Optional[str], _before: dict) -> Path:
        counter["n"] += 1
        target.write_bytes(b"x" * counter["n"])
        return target

    monkeypatch.setattr(rpcs3, "_changed_state", growing_changed_state)

    result = rpcs3._wait_for_state_write(serial, {}, time.monotonic() + 0.2)

    assert result is None
    assert counter["n"] > 1


def test_wait_for_state_write_returns_none_when_nothing_ever_appears(
    rpcs3_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Wait for state write returns none when nothing ever appears."""
    monkeypatch.setattr(rpcs3.time, "sleep", lambda _seconds: None)

    result = rpcs3._wait_for_state_write("BLUS30443", {}, time.monotonic() + 0.1)

    assert result is None


def test_wait_for_state_write_never_hands_back_a_zero_byte_state(
    rpcs3_dirs: dict[str, Path], sleep_clock: _SleepClock
) -> None:
    """A created-but-never-written state holds a steady size of nothing.

    Size stability alone would call that finished and archive an empty file.
    """
    serial = "BLUS30443"
    before = rpcs3._state_snapshot(serial)
    empty = rpcs3_dirs["sstate_root"] / serial / f"{serial}_1.SAVESTAT"
    empty.parent.mkdir(parents=True)
    empty.write_bytes(b"")

    result = rpcs3._wait_for_state_write(serial, before, sleep_clock.monotonic() + 5.0)

    assert result is None


def test_wait_for_state_write_never_takes_rpcs3s_unfinished_temp_for_the_state(
    rpcs3_dirs: dict[str, Path], sleep_clock: _SleepClock
) -> None:
    """Mid-write the state exists only as fs::pending_file's temp, never under its final name."""
    serial = "BLUS30443"
    before = rpcs3._state_snapshot(serial)
    _touch(rpcs3_dirs["sstate_root"] / serial / f"\uff04{serial}_1.SAVESTAT.zst.3kQ9xZ.tmp")

    assert rpcs3._wait_for_state_write(serial, before, sleep_clock.monotonic() + 5.0) is None


# -- launch() resume selection --


@pytest.fixture
def no_boot_watchdog(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, tuple]]:
    """Stub out the boot watchdog thread and record what it would have started."""
    started = []

    def mock_thread(target: Callable[..., object], args: tuple, daemon: bool) -> object:
        started.append((target.__name__, args))
        return type("MockThread", (), {"start": lambda s: None})()

    monkeypatch.setattr(rpcs3, "Thread", mock_thread)
    return started


def test_launch_boots_the_state_file_when_a_resume_is_found(
    rpcs3_dirs: dict[str, Path],
    no_boot_watchdog: list[tuple[str, tuple]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Launch boots the state file when a resume is found."""
    monkeypatch.setattr(rpcs3, "_patch_config", lambda: None)
    monkeypatch.setattr(rpcs3, "_patch_ipc", lambda: None)
    spawned = {}
    monkeypatch.setattr(
        rpcs3.Rpcs3, "_spawn", lambda self, cmd, env: spawned.setdefault("cmd", cmd)
    )
    eboot = rpcs3_dirs["game_dir"] / "BLUS30443" / "USRDIR" / "EBOOT.BIN"
    _touch(eboot)
    state = _touch(rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_3.SAVESTAT")

    rpcs3.Rpcs3().launch(eboot, 1)

    assert spawned["cmd"][-1] == str(state)


def test_launch_resumes_the_state_of_the_title_an_iso_carries(
    rpcs3_dirs: dict[str, Path],
    no_boot_watchdog: list[tuple[str, tuple]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A disc image names its title at launch, so a resume boots its newest state."""
    monkeypatch.setattr(rpcs3, "_patch_config", lambda: None)
    monkeypatch.setattr(rpcs3, "_patch_ipc", lambda: None)
    spawned = {}
    monkeypatch.setattr(
        rpcs3.Rpcs3, "_spawn", lambda self, cmd, env: spawned.setdefault("cmd", cmd)
    )
    iso = _write_iso(rpcs3_dirs["rom_root"] / "Game.iso", "BLUS30443")
    state = _touch(rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_3.SAVESTAT")

    emu = rpcs3.Rpcs3()
    emu.launch(iso, 1)

    assert spawned["cmd"][-1] == str(state)
    assert emu._session_serial == "BLUS30443"


def test_rom_title_id_reads_an_isos_param_sfo(tmp_path: Path) -> None:
    """The title id comes from PS3_GAME/PARAM.SFO inside the image's ISO9660 tree."""
    iso = _write_iso(tmp_path / "Game.ISO", "BLUS30443")

    assert rpcs3._rom_title_id(iso) == "BLUS30443"


@pytest.mark.parametrize(
    "image",
    [
        pytest.param(b"iso", id="too-short"),
        pytest.param(b"\0" * 40960, id="no-volume-descriptor"),
        pytest.param(None, id="no-PS3_GAME"),
        pytest.param(b"truncated", id="truncated-tree"),
    ],
)
def test_rom_title_id_answers_none_for_an_iso_it_cannot_read(
    tmp_path: Path, image: Optional[bytes]
) -> None:
    """An image without a readable PS3_GAME/PARAM.SFO carries no title id.

    Args:
        tmp_path: Pytest's temporary directory.
        image: The image's bytes; None for a tree whose game folder is misnamed,
            `b"truncated"` for a real image cut off inside its root directory.
    """
    iso = tmp_path / "Game.iso"
    if image is None:
        _write_iso(iso, "BLUS30443", game_dir=b"PS3_DATA")
    elif image == b"truncated":
        iso.write_bytes(_write_iso(iso, "BLUS30443").read_bytes()[: 18 * 2048 + 40])
    else:
        iso.write_bytes(image)

    assert rpcs3._rom_title_id(iso) is None


def test_launch_falls_back_to_a_fresh_boot_with_no_resume_state(
    rpcs3_dirs: dict[str, Path], no_boot_watchdog: list[tuple[str, tuple]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Launch falls back to a fresh boot with no resume state."""
    monkeypatch.setattr(rpcs3, "_patch_config", lambda: None)
    monkeypatch.setattr(rpcs3, "_patch_ipc", lambda: None)
    spawned = {}
    monkeypatch.setattr(
        rpcs3.Rpcs3, "_spawn", lambda self, cmd, env: spawned.setdefault("cmd", cmd)
    )
    eboot = rpcs3_dirs["game_dir"] / "BLUS30443" / "USRDIR" / "EBOOT.BIN"
    _touch(eboot)

    rpcs3.Rpcs3().launch(eboot, 1)

    assert spawned["cmd"][-1] == str(eboot)


def test_launch_falls_back_to_a_fresh_boot_with_no_known_serial(
    rpcs3_dirs: dict[str, Path],
    no_boot_watchdog: list[tuple[str, tuple]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Launch falls back to a fresh boot with no known serial."""
    monkeypatch.setattr(rpcs3, "_patch_config", lambda: None)
    monkeypatch.setattr(rpcs3, "_patch_ipc", lambda: None)
    spawned = {}
    monkeypatch.setattr(
        rpcs3.Rpcs3, "_spawn", lambda self, cmd, env: spawned.setdefault("cmd", cmd)
    )
    iso = rpcs3_dirs["rom_root"] / "Game.iso"
    iso.write_bytes(b"iso")

    rpcs3.Rpcs3().launch(iso, 1)

    assert spawned["cmd"][-1] == str(iso)


def test_launch_boots_normally_without_a_resume_slot(
    rpcs3_dirs: dict[str, Path], no_boot_watchdog: list[tuple[str, tuple]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Launch boots normally without a resume slot."""
    monkeypatch.setattr(rpcs3, "_patch_config", lambda: None)
    monkeypatch.setattr(rpcs3, "_patch_ipc", lambda: None)
    spawned = {}
    monkeypatch.setattr(
        rpcs3.Rpcs3, "_spawn", lambda self, cmd, env: spawned.setdefault("cmd", cmd)
    )
    eboot = rpcs3_dirs["game_dir"] / "BLUS30443" / "USRDIR" / "EBOOT.BIN"
    _touch(eboot)
    _touch(rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_3.SAVESTAT")

    rpcs3.Rpcs3().launch(eboot, None)

    assert spawned["cmd"][-1] == str(eboot)


def test_a_launch_sends_rpcs3_to_the_data_root_the_broker_uses(
    rpcs3_dirs: dict[str, Path],
    no_boot_watchdog: list[tuple[str, tuple]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The spawned emulator resolves the same data root the broker patches and dumps.

    RPCS3 keeps dev_hdd0 under the config root, and nothing on its command
    line names that root, so the exported XDG value is the whole of the
    agreement. A drift strands the patched config.yml and points the save
    dump at a dev_hdd0 the running emulator never writes to.
    """
    monkeypatch.setattr(rpcs3, "_patch_config", lambda: None)
    monkeypatch.setattr(rpcs3, "_patch_ipc", lambda: None)
    monkeypatch.setattr(rpcs3, "DATA_DIR", tmp_path / "cfg" / "rpcs3")
    spawned = {}
    monkeypatch.setattr(
        rpcs3.Rpcs3, "_spawn", lambda self, cmd, env: spawned.setdefault("env", env)
    )
    eboot = rpcs3_dirs["game_dir"] / "BLUS30443" / "USRDIR" / "EBOOT.BIN"
    _touch(eboot)

    rpcs3.Rpcs3().launch(eboot, None)

    assert Path(spawned["env"]["XDG_CONFIG_HOME"]) / "rpcs3" == rpcs3.DATA_DIR


def test_a_headless_install_writes_into_the_same_data_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The installer CLI resolves the data root the broker later reads the installed title from.

    The headless run is what puts a PKG into dev_hdd0. Send it to a different
    root than the launch and the install lands where nothing boots it.
    """
    monkeypatch.setattr(rpcs3, "DATA_DIR", tmp_path / "cfg" / "rpcs3")
    monkeypatch.setattr(rpcs3, "RPCS3_LOG_PATH", tmp_path / "rpcs3.log")
    captured = {}

    def fake_popen(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        captured["env"] = kwargs["env"]
        return SimpleNamespace(wait=lambda timeout=None: 0)

    monkeypatch.setattr(rpcs3.subprocess, "Popen", fake_popen)

    rpcs3._run_headless(["--installpkg", str(tmp_path / "title.pkg")], "pkg install")

    assert Path(captured["env"]["XDG_CONFIG_HOME"]) / "rpcs3" == rpcs3.DATA_DIR


def test_default_rpcs3_binary_uses_the_image_wrapper(monkeypatch: pytest.MonkeyPatch) -> None:
    """When RPCS3_BIN is unset, launch uses the image wrapper rather than AppRun directly."""
    monkeypatch.delenv("RPCS3_BIN", raising=False)

    assert rpcs3._rpcs3_bin() == "/usr/bin/rpcs3"


def test_a_headless_install_without_the_binary_is_not_installed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A PKG install with RPCS3 missing raises EmulatorNotInstalledError, not a bare FileNotFoundError."""
    monkeypatch.setattr(rpcs3, "RPCS3_LOG_PATH", tmp_path / "rpcs3.log")
    binary = str(tmp_path / "no-such-rpcs3")
    monkeypatch.setenv("RPCS3_BIN", binary)

    with pytest.raises(EmulatorNotInstalledError) as caught:
        rpcs3._run_headless(["--installpkg", str(tmp_path / "title.pkg")], "pkg install")

    assert caught.value.binary == binary


def test_a_headless_install_with_a_non_executable_binary_is_not_runnable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A PKG install with RPCS3 lacking the exec bit raises EmulatorNotRunnableError."""
    monkeypatch.setattr(rpcs3, "RPCS3_LOG_PATH", tmp_path / "rpcs3.log")
    binary = tmp_path / "AppRun"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o644)
    monkeypatch.setenv("RPCS3_BIN", str(binary))

    with pytest.raises(EmulatorNotRunnableError) as caught:
        rpcs3._run_headless(["--installpkg", str(tmp_path / "title.pkg")], "pkg install")

    assert caught.value.binary == str(binary)


def test_launch_always_spawns_the_boot_watchdog(
    rpcs3_dirs: dict[str, Path], no_boot_watchdog: list[tuple[str, tuple]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Launch always spawns the boot watchdog."""
    monkeypatch.setattr(rpcs3, "_patch_config", lambda: None)
    monkeypatch.setattr(rpcs3, "_patch_ipc", lambda: None)
    monkeypatch.setattr(rpcs3.Rpcs3, "_spawn", lambda self, cmd, env: None)
    eboot = rpcs3_dirs["game_dir"] / "BLUS30443" / "USRDIR" / "EBOOT.BIN"
    _touch(eboot)

    emu = rpcs3.Rpcs3()
    emu.launch(eboot, None)

    assert len(no_boot_watchdog) == 1
    assert no_boot_watchdog[0][0] == "_boot_watchdog"
    assert no_boot_watchdog[0][1] == (emu._launch_seq,)


def test_launch_clears_leftovers_once_the_serial_is_known_synchronously(
    rpcs3_dirs: dict[str, Path], no_boot_watchdog: list[tuple[str, tuple]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A boot target whose serial resolves inside launch() itself must run the deferred clear too.

    An installed/disc-rip EBOOT resolves its serial synchronously in
    launch(), before the boot watchdog ever starts, so a pending
    pre-restore snapshot from clear_working_slot must be consumed here,
    not left for a PINE round trip that will never happen.
    """
    monkeypatch.setattr(rpcs3, "_patch_config", lambda: None)
    monkeypatch.setattr(rpcs3, "_patch_ipc", lambda: None)
    monkeypatch.setattr(rpcs3.Rpcs3, "_spawn", lambda self, cmd, env: None)
    eboot = rpcs3_dirs["game_dir"] / "BLUS30443" / "USRDIR" / "EBOOT.BIN"
    _touch(eboot)
    stale = _touch(rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_1.SAVESTAT")

    emu = rpcs3.Rpcs3()
    emu._leftover_snapshot = rpcs3._state_snapshot("BLUS30443")
    emu.launch(eboot, None)

    assert not stale.exists()
    assert emu._leftover_snapshot is None


def test_launch_refuses_a_rom_symlinked_out_of_the_library(
    rpcs3_dirs: dict[str, Path], no_boot_watchdog: list[tuple[str, tuple]],
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """A boot target resolving outside the library and the data dirs is never spawned.

    The plain-file branch boots the ROM path as it stands, so a symlink in
    the library would otherwise hand rpcs3 a file from anywhere on the host.
    """
    monkeypatch.setattr(rpcs3, "_patch_config", lambda: None)
    monkeypatch.setattr(rpcs3, "_patch_ipc", lambda: None)
    spawned: list[list[str]] = []
    monkeypatch.setattr(rpcs3.Rpcs3, "_spawn", lambda self, cmd, env: spawned.append(cmd))
    outside = tmp_path / "elsewhere" / "secret.iso"
    outside.parent.mkdir(parents=True)
    outside.write_bytes(b"iso")
    link = rpcs3_dirs["rom_root"] / "Game.iso"
    link.symlink_to(outside)

    with pytest.raises(RuntimeError, match="resolves outside"):
        rpcs3.Rpcs3().launch(link, None)

    assert spawned == []


def test_launch_refuses_an_eboot_symlinked_out_of_the_game_dir(
    rpcs3_dirs: dict[str, Path], no_boot_watchdog: list[tuple[str, tuple]],
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """An installed title's EBOOT is re-checked too, not trusted for sitting under game/."""
    monkeypatch.setattr(rpcs3, "_patch_config", lambda: None)
    monkeypatch.setattr(rpcs3, "_patch_ipc", lambda: None)
    spawned: list[list[str]] = []
    monkeypatch.setattr(rpcs3.Rpcs3, "_spawn", lambda self, cmd, env: spawned.append(cmd))
    outside = _touch(tmp_path / "elsewhere" / "EBOOT.BIN")
    eboot = rpcs3_dirs["game_dir"] / "BLUS30443" / "USRDIR" / "EBOOT.BIN"
    eboot.parent.mkdir(parents=True)
    eboot.symlink_to(outside)

    with pytest.raises(RuntimeError, match="resolves outside"):
        rpcs3.Rpcs3().launch(eboot, None)

    assert spawned == []


def test_launch_accepts_a_rom_inside_the_library(
    rpcs3_dirs: dict[str, Path], no_boot_watchdog: list[tuple[str, tuple]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ROM sitting in the library boots normally through the containment check."""
    monkeypatch.setattr(rpcs3, "_patch_config", lambda: None)
    monkeypatch.setattr(rpcs3, "_patch_ipc", lambda: None)
    spawned: list[list[str]] = []
    monkeypatch.setattr(rpcs3.Rpcs3, "_spawn", lambda self, cmd, env: spawned.append(cmd))
    iso = rpcs3_dirs["rom_root"] / "Game.iso"
    iso.write_bytes(b"iso")

    rpcs3.Rpcs3().launch(iso, None)

    assert spawned[0][-1] == str(iso)


def test_verify_boot_target_accepts_a_savestate(rpcs3_dirs: dict[str, Path]) -> None:
    """A resume boots the state file itself, so the savestate root is a boot root."""
    state = _touch(rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_1.SAVESTAT")

    rpcs3._verify_boot_target(state)  # must not raise


def test_verify_boot_target_accepts_an_extraction(
    rpcs3_dirs: dict[str, Path], cache_dir: Path
) -> None:
    """An archive boots out of the extraction cache, which is a boot root of its own."""
    boot = _touch(cache_dir / "Game-abc123" / "EBOOT.BIN")

    rpcs3._verify_boot_target(boot)  # must not raise


def test_wait_for_reboot_load_waits_until_the_reboot_drops_its_read(
    tmp_path: Path, sleep_clock: _SleepClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reboot holds the new state open read-only until the game runs again."""
    target = _touch(tmp_path / "BLUS30443_1.SAVESTAT")
    seen: list[bool] = []

    def held_for_a_while(pid: Optional[int], path: Path) -> bool:
        assert (pid, path) == (4242, target)
        seen.append(True)
        return len(seen) < 4

    monkeypatch.setattr(rpcs3, "_holds_open", held_for_a_while)

    rpcs3._wait_for_reboot_load(4242, target, sleep_clock.monotonic() + 30.0)

    assert len(seen) == 4


def test_wait_for_reboot_load_gives_up_at_the_deadline(
    tmp_path: Path,
    sleep_clock: _SleepClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A load still running at the deadline logs and returns; the state is already written."""
    target = _touch(tmp_path / "BLUS30443_1.SAVESTAT")
    monkeypatch.setattr(rpcs3, "_holds_open", lambda _pid, _path: True)
    deadline = sleep_clock.monotonic() + 5.0

    with caplog.at_level(logging.WARNING):
        rpcs3._wait_for_reboot_load(4242, target, deadline)

    assert sleep_clock.monotonic() >= deadline
    assert "before it finished loading" in caplog.text


# -- save_and_exit --


def test_exit_without_a_slot_saves_nothing(
    rpcs3_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exit without a slot saves nothing."""
    emu = rpcs3.Rpcs3()
    monkeypatch.setattr(rpcs3.Rpcs3, "alive", lambda self: True)
    emu._send_key = lambda key: pytest.fail("hotkey sent with no slot requested")

    report = emu.save_and_exit(None)

    assert report == {"state_saved": False, "state_slot": None, "state_file": None}


def test_exit_with_a_slot_but_no_known_serial_saves_nothing(
    rpcs3_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exit with a slot but no known serial saves nothing."""
    emu = rpcs3.Rpcs3()
    monkeypatch.setattr(rpcs3.Rpcs3, "alive", lambda self: True)
    monkeypatch.setattr(rpcs3, "_pine_title_id", lambda: None)
    emu._session_serial = None
    emu._send_key = lambda key: pytest.fail("hotkey sent with no known title id")

    report = emu.save_and_exit(1)

    assert report == {"state_saved": False, "state_slot": 1, "state_file": None}


def test_exit_resolves_a_title_the_boot_watchdog_never_learned(
    rpcs3_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An .iso whose first-boot compile outlasted the watchdog still saves a state at exit."""
    emu = rpcs3.Rpcs3()
    monkeypatch.setattr(rpcs3.Rpcs3, "alive", lambda self: True)
    monkeypatch.setattr(rpcs3, "_pine_title_id", lambda: "BLUS30443")
    emu._session_serial = None
    written = rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_1.SAVESTAT"

    def fake_send_key(key: str) -> bool:
        _touch(written)
        return True

    emu._send_key = fake_send_key

    report = emu.save_and_exit(1)

    assert emu._session_serial == "BLUS30443"
    assert report["state_saved"] is True
    assert report["state_file"]["path"] == str(written)


def test_exit_restamps_the_save_dirs_of_a_title_resolved_at_exit(
    rpcs3_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The resolved title scopes the restamp too, so its untouched save files still ship."""
    emu = rpcs3.Rpcs3()
    monkeypatch.setattr(rpcs3.Rpcs3, "alive", lambda self: True)
    monkeypatch.setattr(rpcs3, "_pine_title_id", lambda: "BLUS30443")
    emu._session_serial = None
    emu._session_start = time.time()
    old = _touch(
        rpcs3_dirs["user_home"] / "savedata" / "BLUS30443-SAVE00" / "SYS-DATA",
        mtime=emu._session_start - 3600,
    )

    emu.save_and_exit(None)

    assert old.stat().st_mtime >= emu._session_start


def test_exit_finishes_the_deferred_leftover_clear_for_a_title_resolved_at_exit(
    rpcs3_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stale state the activate-time clear could not scope is dropped once PINE names the title."""
    emu = rpcs3.Rpcs3()
    monkeypatch.setattr(rpcs3.Rpcs3, "alive", lambda self: True)
    monkeypatch.setattr(rpcs3, "_pine_title_id", lambda: "BLUS30443")
    stale = _touch(rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_1.SAVESTAT")
    emu._session_serial = None
    emu._leftover_snapshot = rpcs3._state_snapshot("BLUS30443")

    emu.save_and_exit(None)

    assert not stale.exists()
    assert emu._leftover_snapshot is None


def test_exit_asks_pine_only_when_the_title_is_unknown_and_rpcs3_is_alive(
    rpcs3_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A known title, or a dead process, never waits on the PINE socket."""
    emu = rpcs3.Rpcs3()
    monkeypatch.setattr(rpcs3, "_pine_title_id", lambda: pytest.fail("PINE asked needlessly"))
    monkeypatch.setattr(rpcs3.Rpcs3, "alive", lambda self: False)
    emu._session_serial = None
    emu.save_and_exit(None)

    monkeypatch.setattr(rpcs3.Rpcs3, "alive", lambda self: True)
    emu._session_serial = "BLUS30443"
    emu.save_and_exit(None)


def test_exit_reports_the_state_the_hotkey_wrote(
    rpcs3_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exit reports the state the hotkey wrote."""
    emu = rpcs3.Rpcs3()
    emu._session_serial = "BLUS30443"
    monkeypatch.setattr(rpcs3.Rpcs3, "alive", lambda self: True)

    written = rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_1.SAVESTAT"

    def fake_send_key(key: str) -> bool:
        _touch(written)
        return True

    emu._send_key = fake_send_key

    report = emu.save_and_exit(1)

    assert report["state_saved"] is True
    assert report["state_slot"] == 1
    assert report["state_file"]["path"] == str(written)


@pytest.mark.skipif(
    "RPCS3_SAVE_STATE_KEY" in os.environ,
    reason="RPCS3_SAVE_STATE_KEY overrides the default this test pins",
)
def test_the_exit_hotkey_defaults_to_rpcs3s_savestate_shortcut() -> None:
    """ctrl+s is gw_savestate; ctrl+alt+1..4 boot a saved slot and write nothing."""
    assert rpcs3._SAVE_STATE_KEY == "ctrl+s"


def test_exit_names_the_hotkey_when_no_state_appears(
    rpcs3_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A key bound to a slot boot saves nothing, so the timeout has to say what was sent."""
    emu = _exit_confirming(monkeypatch, None)
    monkeypatch.setattr(rpcs3, "_SAVE_STATE_KEY", "ctrl+alt+1")
    emu.stop = lambda: None

    with caplog.at_level(logging.WARNING):
        emu.save_and_exit(1)

    assert "no new state file appeared after sending ctrl+alt+1" in caplog.text


def test_exit_waits_for_the_reboot_load_before_restamping_and_stopping(
    rpcs3_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stopping mid-reboot can leave a game data rewrite half done, and nothing clears game/ after."""
    emu = _exit_confirming(
        monkeypatch, rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_1.SAVESTAT"
    )
    emu._proc = SimpleNamespace(pid=4242)
    order: list[str] = []
    monkeypatch.setattr(
        rpcs3,
        "_wait_for_reboot_load",
        lambda pid, path, deadline: order.append(f"load {pid} {path.name}"),
    )
    monkeypatch.setattr(rpcs3.Rpcs3, "_session_save_dirs", lambda self: order.append("restamp") or [])
    emu.stop = lambda: order.append("stop")

    assert emu.save_and_exit(1)["state_saved"] is True
    assert order == ["load 4242 BLUS30443_1.SAVESTAT", "restamp", "stop"]


def test_exit_waits_on_no_pid_when_the_broker_holds_no_handle(
    rpcs3_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no process handle the reboot wait has nothing to watch and must not guess one."""
    emu = _exit_confirming(
        monkeypatch, rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_1.SAVESTAT"
    )
    seen: list[Optional[int]] = []
    monkeypatch.setattr(
        rpcs3, "_wait_for_reboot_load", lambda pid, path, deadline: seen.append(pid)
    )
    emu.stop = lambda: None

    assert emu.save_and_exit(1)["state_saved"] is True
    assert seen == [None]


def test_exit_skips_the_reboot_wait_when_no_state_was_saved(
    rpcs3_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no state written there is no reboot to wait for."""
    emu = _exit_confirming(monkeypatch, None)
    monkeypatch.setattr(
        rpcs3,
        "_wait_for_reboot_load",
        lambda pid, path, deadline: pytest.fail("waited on a reboot with no state"),
    )
    emu.stop = lambda: None

    assert emu.save_and_exit(1)["state_saved"] is False


def test_exit_reports_no_save_when_the_hotkey_fails_to_send(
    rpcs3_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exit reports no save when the hotkey fails to send."""
    emu = rpcs3.Rpcs3()
    emu._session_serial = "BLUS30443"
    monkeypatch.setattr(rpcs3.Rpcs3, "alive", lambda self: True)
    emu._send_key = lambda key: False

    report = emu.save_and_exit(1)

    assert report == {"state_saved": False, "state_slot": 1, "state_file": None}


def test_exit_reports_no_save_when_no_new_state_appears(
    rpcs3_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exit reports no save when no new state appears."""
    emu = rpcs3.Rpcs3()
    emu._session_serial = "BLUS30443"
    monkeypatch.setattr(rpcs3.Rpcs3, "alive", lambda self: True)
    emu._send_key = lambda key: True
    monkeypatch.setattr(
        rpcs3, "_wait_for_state_write", lambda serial, before, deadline: None
    )

    report = emu.save_and_exit(1)

    assert report == {"state_saved": False, "state_slot": 1, "state_file": None}


def test_exit_does_not_abort_the_save_dump_when_the_state_file_disappears_before_stat(
    rpcs3_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A state file vanishing before stat() must not abort save_and_exit.

    _wait_for_state_write can hand back a path that's gone by the time we
    stat it (e.g. RPCS3 renames it during compression); that must not raise
    out of save_and_exit and skip the stop()/dump that follows.
    """
    emu = rpcs3.Rpcs3()
    emu._session_serial = "BLUS30443"
    monkeypatch.setattr(rpcs3.Rpcs3, "alive", lambda self: True)
    emu._send_key = lambda key: True
    missing = rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_1.SAVESTAT"
    monkeypatch.setattr(
        rpcs3, "_wait_for_state_write", lambda serial, before, deadline: missing
    )
    stopped = {"called": False}
    emu.stop = lambda: stopped.__setitem__("called", True)

    report = emu.save_and_exit(1)

    assert report == {"state_saved": False, "state_slot": 1, "state_file": None}
    assert stopped["called"] is True


# -- state_path: the exit state RomM files in its library --


def _exit_confirming(monkeypatch: pytest.MonkeyPatch, state: Optional[Path]) -> rpcs3.Rpcs3:
    """Build a running BLUS30443 session whose save-and-exit confirms `state` as written.

    None stands for a hotkey whose write never settled.
    """
    emu = rpcs3.Rpcs3()
    emu._session_serial = "BLUS30443"
    monkeypatch.setattr(rpcs3.Rpcs3, "alive", lambda self: True)
    emu._send_key = lambda key: True
    monkeypatch.setattr(
        rpcs3,
        "_wait_for_state_write",
        lambda serial, before, deadline: None if state is None else _touch(state),
    )
    return emu


def test_state_path_serves_the_state_a_saving_exit_confirmed(
    rpcs3_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without it the state-file GET 404s and RomM never files the exit state."""
    _touch(rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_1.SAVESTAT", mtime=1000)
    written = rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_2.SAVESTAT"
    emu = _exit_confirming(monkeypatch, written)

    assert emu.save_and_exit(10)["state_saved"] is True
    assert emu.state_path() == written


def test_state_path_is_empty_before_any_exit(rpcs3_dirs: dict[str, Path]) -> None:
    """A state on disk before the exit came in with the archive, so it is not this session's to file."""
    _touch(rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_1.SAVESTAT")
    emu = rpcs3.Rpcs3()
    emu._session_serial = "BLUS30443"

    assert emu.state_path() is None


def test_state_path_is_empty_after_an_exit_whose_write_never_settled(
    rpcs3_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The older state still on disk would otherwise be filed in RomM as this exit's save."""
    _touch(rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_1.SAVESTAT")
    emu = _exit_confirming(monkeypatch, None)

    assert emu.save_and_exit(10)["state_saved"] is False
    assert emu.state_path() is None


def test_state_path_is_empty_once_the_confirmed_state_is_gone(
    rpcs3_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing file is an empty slot, so the GET answers 404 rather than 500."""
    written = rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_1.SAVESTAT"
    emu = _exit_confirming(monkeypatch, written)
    emu.save_and_exit(10)

    written.unlink()

    assert emu.state_path() is None


def test_a_launch_forgets_the_last_exits_state(
    rpcs3_dirs: dict[str, Path],
    no_boot_watchdog: list[tuple[str, tuple]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The next session has confirmed nothing yet, so a mid-session GET must not serve the old exit state."""
    written = rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_1.SAVESTAT"
    emu = _exit_confirming(monkeypatch, written)
    emu.save_and_exit(10)
    monkeypatch.setattr(rpcs3, "_patch_config", lambda: None)
    monkeypatch.setattr(rpcs3, "_patch_ipc", lambda: None)
    monkeypatch.setattr(rpcs3.Rpcs3, "_spawn", lambda self, cmd, env: None)
    eboot = _touch(rpcs3_dirs["game_dir"] / "BLUS30443" / "USRDIR" / "EBOOT.BIN")

    emu.launch(eboot, None)

    assert written.exists()
    assert emu.state_path() is None


# -- PINE wire protocol --


@pytest.fixture
def pine_socket(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point the PINE unix socket path at an isolated temp file."""
    sock_path = tmp_path / "rpcs3.sock"
    monkeypatch.setattr(rpcs3, "PINE_SOCKET", sock_path)
    return sock_path


def _serve_pine_reply(sock_path: Path, reply: Optional[bytes]) -> threading.Thread:
    """Serve a single PINE reply over a Unix socket for one test connection.

    Accepts one connection, reads and discards the request, then writes
    back `reply` (or nothing, to simulate a closed/no-reply connection).
    """
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(sock_path))
    server.listen(1)

    def run() -> None:
        conn, _ = server.accept()
        with conn:
            conn.settimeout(5)
            header = conn.recv(5)
            if len(header) == 5:
                remaining = struct.unpack("<I", header[:4])[0] - 5
                got = 0
                while got < remaining:
                    chunk = conn.recv(remaining - got)
                    if not chunk:
                        break
                    got += len(chunk)
            if reply is not None:
                conn.sendall(reply)
        server.close()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def test_pine_request_returns_the_reply_body_on_success(pine_socket: Path) -> None:
    """PINE request returns the reply body on success."""
    body = b"status-body"
    reply = struct.pack("<IB", 5 + len(body), 0) + body
    thread = _serve_pine_reply(pine_socket, reply)

    result = rpcs3._pine_request(rpcs3._PINE_MSG_STATUS, timeout=2.0)
    thread.join(timeout=2)

    assert result == body


def test_pine_request_returns_none_on_a_nonzero_result_byte(pine_socket: Path) -> None:
    """PINE request returns none on a nonzero result byte."""
    reply = struct.pack("<IB", 5, 1)
    thread = _serve_pine_reply(pine_socket, reply)

    result = rpcs3._pine_request(rpcs3._PINE_MSG_STATUS, timeout=2.0)
    thread.join(timeout=2)

    assert result is None


def test_pine_request_returns_none_on_a_truncated_header(pine_socket: Path) -> None:
    """PINE request returns none on a truncated header."""
    thread = _serve_pine_reply(pine_socket, b"\x05\x00")

    result = rpcs3._pine_request(rpcs3._PINE_MSG_STATUS, timeout=2.0)
    thread.join(timeout=2)

    assert result is None


def test_pine_request_coerces_a_truncated_body_to_empty(pine_socket: Path) -> None:
    """A truncated PINE body is coerced to empty bytes, not treated as failure.

    The declared size promises 5 payload bytes but the connection closes
    after 2; recv_exact's None gets folded into b"" rather than
    propagated. Both current callers (_pine_status, _pine_title_id) treat an
    empty body the same as None, so this documents the actual coercion
    rather than asserting a failure path that doesn't exist.
    """
    reply = struct.pack("<IB", 10, 0) + b"ab"
    thread = _serve_pine_reply(pine_socket, reply)

    result = rpcs3._pine_request(rpcs3._PINE_MSG_STATUS, timeout=2.0)
    thread.join(timeout=2)

    assert result == b""


class _StubSocket:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = list(chunks)
        self.timeouts: list[float] = []

    def settimeout(self, value: float) -> None:
        self.timeouts.append(value)

    def recv(self, _n: int) -> bytes:
        return self._chunks.pop(0) if self._chunks else b""


def test_pine_recv_exact_accumulates_across_several_recv_calls() -> None:
    """PINE recv exact accumulates across several recv calls."""
    sock = _StubSocket([b"ab", b"cde", b"f"])

    assert pine.recv_exact(sock, 6, time.monotonic() + 5, rpcs3.PINE_SOCKET) == b"abcdef"


def test_pine_recv_exact_returns_none_when_the_socket_closes_early() -> None:
    """PINE recv exact returns none when the socket closes early."""
    sock = _StubSocket([b"ab", b""])

    assert pine.recv_exact(sock, 6, time.monotonic() + 5, rpcs3.PINE_SOCKET) is None


def test_pine_recv_exact_gives_up_once_the_shared_deadline_passes() -> None:
    """A deadline already in the past stops the read before any recv."""
    sock = _StubSocket([b"ab", b"cd", b"ef"])

    assert pine.recv_exact(sock, 6, time.monotonic() - 1, rpcs3.PINE_SOCKET) is None
    assert sock.timeouts == []


def test_pine_recv_exact_spends_the_budget_rather_than_restarting_it() -> None:
    """Each recv gets the time remaining, never a fresh full timeout.

    A peer dribbling one byte per call would otherwise hold the caller
    forever, since a per-recv timeout never expires.
    """
    sock = _StubSocket([b"a", b"b", b"c"])

    pine.recv_exact(sock, 3, time.monotonic() + 5, rpcs3.PINE_SOCKET)

    assert sock.timeouts == sorted(sock.timeouts, reverse=True)
    assert all(t <= 5 for t in sock.timeouts)


def test_pine_request_refuses_a_reply_larger_than_the_cap(pine_socket: Path) -> None:
    """A declared reply above the cap is refused instead of accumulated."""
    reply = struct.pack("<IB", pine.MAX_REPLY_BYTES + 1, 0)
    thread = _serve_pine_reply(pine_socket, reply)

    result = rpcs3._pine_request(rpcs3._PINE_MSG_STATUS, timeout=2.0)
    thread.join(timeout=2)

    assert result is None


# -- boot watchdog --


class _FakeClock:
    def __init__(self, step: float = 30.0) -> None:
        self.now = 0.0
        self.step = step

    def __call__(self) -> float:
        self.now += self.step
        return self.now


@pytest.fixture
def watchdog_env(monkeypatch: pytest.MonkeyPatch) -> _FakeClock:
    """Patch time.sleep and time.monotonic with a fast, deterministic fake clock."""
    monkeypatch.setattr(rpcs3.time, "sleep", lambda _seconds: None)
    clock = _FakeClock()
    monkeypatch.setattr(rpcs3.time, "monotonic", clock)
    return clock


def test_boot_watchdog_clears_the_flag_when_the_game_reports_running(
    rpcs3_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch, watchdog_env: _FakeClock
) -> None:
    """Boot watchdog clears the flag when the game reports running."""
    monkeypatch.setattr(rpcs3, "_pine_status", lambda: 0)
    # alive() forced True: the deadline path would also leave boot_failed
    # False on a real (unpatched) instance, so without this the test would
    # pass even if the "reported running" early return were deleted.
    monkeypatch.setattr(rpcs3.Rpcs3, "alive", lambda self: True)
    emu = rpcs3.Rpcs3()
    emu._session_serial = "BLUS30443"

    emu._boot_watchdog(emu._launch_seq)

    assert emu.boot_failed is False


def test_boot_watchdog_resolves_an_unknown_serial_once_running(
    rpcs3_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch, watchdog_env: _FakeClock
) -> None:
    """Boot watchdog resolves an unknown serial once running."""
    monkeypatch.setattr(rpcs3, "_pine_status", lambda: 0)
    monkeypatch.setattr(rpcs3, "_pine_title_id", lambda: "BLUS30443")
    monkeypatch.setattr(rpcs3.Rpcs3, "alive", lambda self: True)
    emu = rpcs3.Rpcs3()
    emu._session_serial = None

    emu._boot_watchdog(emu._launch_seq)

    assert emu._session_serial == "BLUS30443"
    assert emu.boot_failed is False


def test_boot_watchdog_clears_leftovers_once_the_title_resolves(
    rpcs3_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch, watchdog_env: _FakeClock
) -> None:
    """A bare .iso's leftover states must be cleared once PINE names the title.

    clear_working_slot could not scope its clear at activate time, so the
    boot watchdog is the one place left that ever learns the title id for
    a bare .iso boot; it must finish the deferred clear _all_state_files
    was built to feed.
    """
    monkeypatch.setattr(rpcs3, "_pine_status", lambda: 0)
    monkeypatch.setattr(rpcs3, "_pine_title_id", lambda: "BLUS30443")
    monkeypatch.setattr(rpcs3.Rpcs3, "alive", lambda self: True)
    stale = _touch(rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_1.SAVESTAT")
    emu = rpcs3.Rpcs3()
    emu._session_serial = None
    emu._leftover_snapshot = rpcs3._state_snapshot("BLUS30443")

    emu._boot_watchdog(emu._launch_seq)

    assert not stale.exists()
    assert emu._leftover_snapshot is None


def test_boot_watchdog_keeps_a_restored_state_once_the_title_resolves(
    rpcs3_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch, watchdog_env: _FakeClock
) -> None:
    """A state the archive restore already wrote must survive the deferred clear."""
    monkeypatch.setattr(rpcs3, "_pine_status", lambda: 0)
    monkeypatch.setattr(rpcs3, "_pine_title_id", lambda: "BLUS30443")
    monkeypatch.setattr(rpcs3.Rpcs3, "alive", lambda self: True)
    emu = rpcs3.Rpcs3()
    emu._session_serial = None
    emu._leftover_snapshot = rpcs3._state_snapshot("BLUS30443")  # taken before the restore
    restored = _touch(rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443_1.SAVESTAT")

    emu._boot_watchdog(emu._launch_seq)

    assert restored.exists()


def test_boot_watchdog_discards_a_title_lookup_that_lands_after_a_supersede(
    rpcs3_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch, watchdog_env: _FakeClock
) -> None:
    """A stale title lookup must not stamp a session that has moved on.

    _pine_title_id() can block past a relaunch/stop; the resolved title
    must not be stamped onto a session that has already moved on.
    """
    monkeypatch.setattr(rpcs3, "_pine_status", lambda: 0)
    emu = rpcs3.Rpcs3()
    seq = emu._launch_seq
    emu._session_serial = None

    def title_id() -> str:
        emu._launch_seq += 1  # a relaunch/stop landed during the PINE round trip
        return "BLUS30443"

    monkeypatch.setattr(rpcs3, "_pine_title_id", title_id)

    emu._boot_watchdog(seq)

    assert emu._session_serial is None


def test_boot_watchdog_flags_a_hang_when_the_process_is_still_alive(
    rpcs3_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch, watchdog_env: _FakeClock
) -> None:
    """Boot watchdog flags a hang when the process is still alive."""
    monkeypatch.setattr(rpcs3, "_pine_status", lambda: None)
    monkeypatch.setattr(rpcs3.Rpcs3, "alive", lambda self: True)
    emu = rpcs3.Rpcs3()

    emu._boot_watchdog(emu._launch_seq)

    assert emu.boot_failed is True


def test_boot_watchdog_does_not_flag_a_process_that_already_exited(
    rpcs3_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch, watchdog_env: _FakeClock
) -> None:
    """Boot watchdog does not flag a process that already exited."""
    monkeypatch.setattr(rpcs3, "_pine_status", lambda: None)
    monkeypatch.setattr(rpcs3.Rpcs3, "alive", lambda self: False)
    emu = rpcs3.Rpcs3()

    emu._boot_watchdog(emu._launch_seq)

    assert emu.boot_failed is False


def test_boot_watchdog_abandons_a_superseded_launch(
    rpcs3_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    # A step of 1.0 (vs watchdog_env's 30.0) keeps the loop under the 90s
    # deadline long enough to re-enter the body after the seq bump below,
    # which is what actually exercises the in-loop supersede check rather
    # than just falling through to the post-loop one.
    """Boot watchdog abandons a superseded launch."""
    monkeypatch.setattr(rpcs3.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(rpcs3.time, "monotonic", _FakeClock(step=1.0))
    emu = rpcs3.Rpcs3()
    seq = emu._launch_seq
    calls = {"n": 0}

    def status() -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            emu._launch_seq += 1
        return None

    monkeypatch.setattr(rpcs3, "_pine_status", status)
    monkeypatch.setattr(rpcs3.Rpcs3, "alive", lambda self: True)

    emu._boot_watchdog(seq)

    assert emu.boot_failed is False
    # Exactly 2: the 3rd loop iteration re-enters with the bumped seq and
    # returns from the in-loop check before calling _pine_status again.
    assert calls["n"] == 2


def test_stop_invalidates_an_in_flight_boot_watchdog(rpcs3_dirs: dict[str, Path]) -> None:
    """Stop invalidates an in flight boot watchdog."""
    emu = rpcs3.Rpcs3()
    seq_before = emu._launch_seq

    emu.stop()

    assert emu._launch_seq != seq_before


# -- xdotool window targeting --


def _fake_xdotool(
    calls: list[tuple], windows: str, pids: Optional[dict[str, str]] = None
) -> Callable[..., Optional[str]]:
    """Build an `_xdotool` stub answering a class search and the pid lookups after it.

    Args:
        calls: Collects every invocation, in order.
        windows: Whitespace-separated window ids the class search returns.
        pids: Window id to the `getwindowpid` reply for it; a window missing
            from the mapping answers with no pid at all.

    Returns:
        The stub, ready to be bound in place of `Rpcs3._xdotool`.
    """
    replies = pids or {}

    def run(*args: str) -> Optional[str]:
        calls.append(args)
        if args[0] == "search":
            return windows
        if args[0] == "getwindowpid":
            return replies.get(args[1])
        return "ok"

    return run


def test_send_key_activates_then_sends_the_key(rpcs3_dirs: dict[str, Path]) -> None:
    """Send key activates then sends the key."""
    emu = rpcs3.Rpcs3()
    emu._proc = SimpleNamespace(pid=os.getpid())
    calls: list[tuple] = []
    emu._xdotool = _fake_xdotool(calls, "111\n", {"111": str(os.getpid())})

    assert emu._send_key("ctrl+s") is True
    assert calls[0] == ("search", "--class", rpcs3._WINDOW_CLASS)
    assert calls[1] == ("getwindowpid", "111")
    assert calls[2][0] == "windowactivate"
    assert calls[3] == ("key", "--clearmodifiers", "ctrl+s")


def test_send_key_fails_with_no_window(rpcs3_dirs: dict[str, Path]) -> None:
    """Send key fails with no window."""
    emu = rpcs3.Rpcs3()
    emu._xdotool = lambda *args: None

    assert emu._send_key("ctrl+s") is False


def test_game_window_picks_the_window_owned_by_this_launch(
    rpcs3_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stale instance's window is skipped for the one this session's launch owns.

    The window class is shared by every rpcs3 on the display, so the first
    search hit can be a zombie left by a session that failed to die, and a
    save hotkey sent there would save nothing.
    """
    emu = rpcs3.Rpcs3()
    emu._proc = SimpleNamespace(pid=4242)
    monkeypatch.setattr(rpcs3, "_launch_pids", lambda pid: [4242, 4243])
    emu._xdotool = _fake_xdotool(
        [], "111 222\n", {"111": "9999", "222": "4243"}
    )

    assert emu._game_window() == "222"


def test_game_window_is_none_when_every_window_belongs_to_another_process(
    rpcs3_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """No window of the launch's own means no key is sent, rather than one sent to a stale instance."""
    emu = rpcs3.Rpcs3()
    emu._proc = SimpleNamespace(pid=4242)
    monkeypatch.setattr(rpcs3, "_launch_pids", lambda pid: [4242])
    emu._xdotool = _fake_xdotool([], "111\n", {"111": "9999"})

    with caplog.at_level(logging.WARNING):
        assert emu._game_window() is None

    assert "belongs to this launch" in caplog.text


def test_game_window_falls_back_to_a_window_reporting_no_pid(
    rpcs3_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An X server without _NET_WM_PID still gets its hotkeys, with the gap logged."""
    emu = rpcs3.Rpcs3()
    emu._proc = SimpleNamespace(pid=4242)
    monkeypatch.setattr(rpcs3, "_launch_pids", lambda pid: [4242])
    emu._xdotool = _fake_xdotool([], "111\n")

    with caplog.at_level(logging.WARNING):
        assert emu._game_window() == "111"

    assert "reports no pid" in caplog.text


def test_game_window_prefers_the_launch_pid_over_a_window_with_no_pid(
    rpcs3_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A window the launch positively owns beats one that merely cannot be attributed."""
    emu = rpcs3.Rpcs3()
    emu._proc = SimpleNamespace(pid=4242)
    monkeypatch.setattr(rpcs3, "_launch_pids", lambda pid: [4242])
    emu._xdotool = _fake_xdotool([], "111 222\n", {"222": "4242"})

    assert emu._game_window() == "222"


# -- archive extraction / extraction cache --


@pytest.fixture
def cache_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point the archive extraction cache at an isolated temp directory with caching disabled."""
    cache = tmp_path / "cache"
    monkeypatch.setattr(rpcs3, "CACHE_DIR", cache)
    monkeypatch.setattr(settings, "RPCS3_CACHE_ENABLED", False)
    return cache


def test_cache_size_bytes_sums_across_every_game_dir(cache_dir: Path) -> None:
    """Cache size bytes sums across every game dir."""
    _touch(cache_dir / "GameA" / "EBOOT.BIN")
    _touch(cache_dir / "GameB" / "EBOOT.BIN")

    assert rpcs3._cache_size_bytes() == 10


def test_cache_size_bytes_is_zero_without_a_cache_dir(cache_dir: Path) -> None:
    """Cache size bytes is zero without a cache dir."""
    assert rpcs3._cache_size_bytes() == 0


def test_evict_lru_is_a_noop_when_disabled(cache_dir: Path) -> None:
    """Evict LRU is a no-op when disabled."""
    game_dir = cache_dir / "GameA"
    _touch(game_dir / "EBOOT.BIN")

    rpcs3._evict_lru(10**9, "SomethingElse")

    assert game_dir.exists()


def test_evict_lru_removes_the_least_recently_used_entry_first(
    cache_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Evict LRU removes the least recently used entry first."""
    monkeypatch.setattr(settings, "RPCS3_CACHE_ENABLED", True)
    monkeypatch.setattr(rpcs3, "CACHE_MAX_GB", 8 / 1024**3)
    old = cache_dir / "Old"
    new = cache_dir / "New"
    _touch(old / "EBOOT.BIN")
    _touch(new / "EBOOT.BIN")
    _touch(old / rpcs3._LAST_ACCESSED_MARKER, mtime=1000)
    _touch(new / rpcs3._LAST_ACCESSED_MARKER, mtime=2000)

    rpcs3._evict_lru(2, "Incoming")

    assert not old.exists()
    assert new.exists()


def test_evict_lru_never_removes_the_entry_being_extracted(
    cache_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Evict LRU never removes the entry being extracted."""
    monkeypatch.setattr(settings, "RPCS3_CACHE_ENABLED", True)
    monkeypatch.setattr(rpcs3, "CACHE_MAX_GB", 1 / 1024**3)
    keep = cache_dir / "Incoming"
    _touch(keep / "EBOOT.BIN")
    _touch(keep / rpcs3._LAST_ACCESSED_MARKER, mtime=1)

    rpcs3._evict_lru(50, "Incoming")

    assert keep.exists()


def test_evict_lru_gives_up_and_proceeds_when_nothing_is_left_to_evict(
    cache_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Evict LRU gives up and proceeds when nothing is left to evict."""
    monkeypatch.setattr(settings, "RPCS3_CACHE_ENABLED", True)
    monkeypatch.setattr(rpcs3, "CACHE_MAX_GB", 1 / 1024**3)
    cache_dir.mkdir(parents=True, exist_ok=True)

    rpcs3._evict_lru(10**9, "Incoming")  # must not raise


def test_archive_boot_target_prefers_eboot_over_iso(cache_dir: Path) -> None:
    """Archive boot target prefers eboot over ISO."""
    root = cache_dir / "Game"
    _touch(root / "disc.iso")
    _touch(root / "PS3_GAME" / "USRDIR" / "EBOOT.BIN")

    assert rpcs3._archive_boot_target(root).name == "EBOOT.BIN"


def test_archive_boot_target_falls_back_to_iso(cache_dir: Path) -> None:
    """Archive boot target falls back to ISO."""
    root = cache_dir / "Game"
    iso = _touch(root / "disc.iso")

    assert rpcs3._archive_boot_target(root) == iso


def test_archive_boot_target_is_none_when_nothing_bootable_is_present(cache_dir: Path) -> None:
    """Archive boot target is none when nothing bootable is present."""
    root = cache_dir / "Game"
    _touch(root / "readme.txt")

    assert rpcs3._archive_boot_target(root) is None


def test_archive_boot_target_refuses_an_eboot_that_symlinks_outside_root(
    cache_dir: Path, tmp_path: Path
) -> None:
    """Archive boot target refuses an eboot that symlinks outside root."""
    root = cache_dir / "Game"
    root.mkdir(parents=True)
    outside = _touch(tmp_path / "outside" / "secret.bin")
    (root / "EBOOT.BIN").symlink_to(outside)

    assert rpcs3._archive_boot_target(root) is None


def test_archive_boot_target_refuses_an_iso_that_symlinks_outside_root(
    cache_dir: Path, tmp_path: Path
) -> None:
    """Archive boot target refuses an ISO that symlinks outside root."""
    root = cache_dir / "Game"
    root.mkdir(parents=True)
    outside = _touch(tmp_path / "outside" / "disc.iso")
    (root / "disc.iso").symlink_to(outside)

    assert rpcs3._archive_boot_target(root) is None


def test_archive_boot_target_accepts_an_eboot_that_symlinks_inside_root(cache_dir: Path) -> None:
    """Archive boot target accepts an eboot that symlinks inside root."""
    root = cache_dir / "Game"
    real_eboot = _touch(root / "real" / "actual_eboot.bin")
    linked = root / "PS3_GAME" / "USRDIR" / "EBOOT.BIN"
    linked.parent.mkdir(parents=True)
    linked.symlink_to(real_eboot)

    assert rpcs3._archive_boot_target(root) == linked


def test_archive_boot_target_skips_a_dangling_eboot_symlink(cache_dir: Path) -> None:
    """Archive boot target skips a dangling eboot symlink."""
    root = cache_dir / "Game"
    root.mkdir(parents=True)
    (root / "EBOOT.BIN").symlink_to(root / "does-not-exist")
    iso = _touch(root / "disc.iso")

    assert rpcs3._archive_boot_target(root) == iso


def _make_zip(path: Path, members: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return path


def test_extract_archive_zip_raises_on_a_corrupt_file(cache_dir: Path, tmp_path: Path) -> None:
    """Extract archive zip raises on a corrupt file."""
    archive = tmp_path / "Corrupt.zip"
    archive.write_bytes(b"not a zip")
    dest = cache_dir / "Corrupt"
    dest.mkdir(parents=True)

    with pytest.raises(RuntimeError, match="zip extraction"):
        rpcs3._extract_archive(archive, dest)


def test_extract_archive_dispatches_rar_to_unrar(
    cache_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Extract archive dispatches rar to unrar."""
    calls = []
    timeouts = []
    monkeypatch.setattr(rpcs3, "INSTALL_TIMEOUT", 42.0)

    def fake_run(cmd: list[str], what: str, timeout: float, owner: str = "") -> str:
        calls.append(cmd)
        timeouts.append((timeout, owner))
        return "PS3_GAME/USRDIR/EBOOT.BIN\n"

    monkeypatch.setattr(rpcs3.extraction_cache, "run_extractor", fake_run)
    archive = tmp_path / "Game.rar"
    archive.write_bytes(b"rar")

    rpcs3._extract_archive(archive, cache_dir / "Game")

    assert calls[0] == ["unrar", "lb", "-y", str(archive)]
    assert calls[1][0] == "unrar" and calls[1][1] == "x"
    assert str(archive) in calls[1]
    assert timeouts == [(42.0, "rpcs3"), (42.0, "rpcs3")]


def test_extract_archive_dispatches_7z_and_unknown_exts_to_7z(
    cache_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Extract archive dispatches .7z and unknown extensions to the 7z tool."""
    calls = []
    slt_output = "Path = Game.7z\n\n----------\nPath = PS3_GAME/USRDIR/EBOOT.BIN\nSize = 4\n"
    monkeypatch.setattr(
        rpcs3.extraction_cache, "run_extractor",
        lambda cmd, what, timeout, owner="": calls.append(cmd) or slt_output,
    )
    archive = tmp_path / "Game.7z"
    archive.write_bytes(b"7z")

    rpcs3._extract_archive(archive, cache_dir / "Game")

    assert calls[0] == ["7z", "l", "-slt", str(archive)]
    assert calls[1][0] == "7z" and calls[1][1] == "x"


def test_extract_archive_rar_rejects_a_member_that_escapes_the_dest(
    cache_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Extract archive rar rejects a member that escapes the dest."""
    calls = []

    def fake_run(cmd: list[str], what: str, timeout: float = 0.0, owner: str = "") -> str:
        calls.append(cmd)
        return "../../etc/passwd\n" if cmd[1] == "lb" else ""

    monkeypatch.setattr(rpcs3.extraction_cache, "run_extractor", fake_run)
    archive = tmp_path / "Evil.rar"
    archive.write_bytes(b"rar")

    with pytest.raises(RuntimeError, match="escapes"):
        rpcs3._extract_archive(archive, cache_dir / "Evil")

    assert calls == [["unrar", "lb", "-y", str(archive)]]


def test_extract_archive_7z_rejects_a_member_that_escapes_the_dest(
    cache_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Extract archive 7z rejects a member that escapes the dest."""
    calls = []
    slt_output = "Path = Evil.7z\n\n----------\nPath = ../../etc/passwd\nSize = 4\n"

    def fake_run(cmd: list[str], what: str, timeout: float = 0.0, owner: str = "") -> str:
        calls.append(cmd)
        return slt_output if cmd[1] == "l" else ""

    monkeypatch.setattr(rpcs3.extraction_cache, "run_extractor", fake_run)
    archive = tmp_path / "Evil.7z"
    archive.write_bytes(b"7z")

    with pytest.raises(RuntimeError, match="escapes"):
        rpcs3._extract_archive(archive, cache_dir / "Evil")

    assert calls == [["7z", "l", "-slt", str(archive)]]


def test_extract_and_cache_serializes_a_second_call_racing_the_same_archive(
    cache_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A racing second call must wait for _CACHE_LOCK, not extract concurrently.

    A second launch racing in while the first is mid-extraction must wait
    for _CACHE_LOCK rather than run its own extraction concurrently, which
    could interleave writes into the same not-yet-populated game_dir or
    have one call evict the directory the other is about to boot from.
    """
    monkeypatch.setattr(settings, "RPCS3_CACHE_ENABLED", True)
    archive = tmp_path / "Game.zip"
    archive.write_bytes(b"zip")

    entered = threading.Event()
    release = threading.Event()
    entry_count = []

    def fake_extract_archive(_archive: Path, dest: Path) -> None:
        entry_count.append(1)
        entered.set()
        release.wait(timeout=5)
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "EBOOT.BIN").write_bytes(b"x")

    monkeypatch.setattr(rpcs3, "_extract_archive", fake_extract_archive)

    first = threading.Thread(
        target=rpcs3._extract_and_cache, args=(archive, rpcs3.Rpcs3())
    )
    first.start()
    assert entered.wait(timeout=5)

    second = threading.Thread(
        target=rpcs3._extract_and_cache, args=(archive, rpcs3.Rpcs3())
    )
    second.start()
    time.sleep(0.2)
    # Still 1: the second call is blocked on _CACHE_LOCK, not free to run its
    # own extraction while the first is still inside the critical section.
    assert entry_count == [1]

    release.set()
    first.join(timeout=5)
    second.join(timeout=5)


def test_extract_and_cache_does_not_reuse_a_stale_entry_from_a_replaced_archive(
    cache_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Extract and cache does not reuse a stale entry from a replaced archive."""
    archive = tmp_path / "Game.7z"
    archive.write_bytes(b"original dump")
    stale_eboot = _touch(cache_dir / rpcs3._cache_key(archive) / "EBOOT.BIN")

    archive.write_bytes(b"a completely different, much longer replacement dump")
    os.utime(archive, (archive.stat().st_mtime + 5, archive.stat().st_mtime + 5))

    def fake_extract(archive_: Path, dest: Path) -> None:
        _touch(dest / "EBOOT.BIN")

    monkeypatch.setattr(rpcs3, "_extract_archive", fake_extract)

    boot = rpcs3._extract_and_cache(archive, rpcs3.Rpcs3())

    assert boot != stale_eboot
    assert boot.parent != stale_eboot.parent


def test_extract_and_cache_reuses_an_existing_bootable_extraction(
    cache_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Extract and cache reuses an existing bootable extraction."""
    archive = tmp_path / "Game.7z"
    archive.write_bytes(b"7z")
    key = rpcs3._cache_key(archive)
    eboot = _touch(cache_dir / key / "PS3_GAME" / "USRDIR" / "EBOOT.BIN")
    called = []
    monkeypatch.setattr(rpcs3, "_extract_archive", lambda *a: called.append(a))

    boot = rpcs3._extract_and_cache(archive, rpcs3.Rpcs3())

    assert boot == eboot
    assert called == []
    assert (cache_dir / key / rpcs3._LAST_ACCESSED_MARKER).exists()


def test_extract_and_cache_re_extracts_a_stale_cache_dir_with_no_boot_target(
    cache_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Extract and cache re extracts a stale cache dir with no boot target."""
    archive = tmp_path / "Game.7z"
    archive.write_bytes(b"7z")
    stale = cache_dir / rpcs3._cache_key(archive)
    _touch(stale / "readme.txt")

    def fake_extract(archive_: Path, dest: Path) -> None:
        _touch(dest / "EBOOT.BIN")

    monkeypatch.setattr(rpcs3, "_extract_archive", fake_extract)

    boot = rpcs3._extract_and_cache(archive, rpcs3.Rpcs3())

    assert boot.name == "EBOOT.BIN"
    assert not (stale / "readme.txt").exists()


def test_extract_and_cache_extracts_and_returns_the_boot_target_on_a_miss(
    cache_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Extract and cache extracts and returns the boot target on a miss."""
    archive = tmp_path / "Game.zip"
    archive.write_bytes(b"zip")

    def fake_extract(archive_: Path, dest: Path) -> None:
        _touch(dest / "PS3_GAME" / "USRDIR" / "EBOOT.BIN")

    monkeypatch.setattr(rpcs3, "_extract_archive", fake_extract)

    boot = rpcs3._extract_and_cache(archive, rpcs3.Rpcs3())

    assert boot.name == "EBOOT.BIN"
    assert (cache_dir / rpcs3._cache_key(archive) / rpcs3._LAST_ACCESSED_MARKER).exists()


def test_extract_and_cache_cleans_up_and_raises_when_extraction_fails(
    cache_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Extract and cache cleans up and raises when extraction fails."""
    archive = tmp_path / "Game.zip"
    archive.write_bytes(b"zip")

    def fake_extract(archive_: Path, dest: Path) -> NoReturn:
        raise RuntimeError("boom")

    monkeypatch.setattr(rpcs3, "_extract_archive", fake_extract)

    with pytest.raises(RuntimeError, match="boom"):
        rpcs3._extract_and_cache(archive, rpcs3.Rpcs3())

    assert not (cache_dir / rpcs3._cache_key(archive)).exists()


def test_extract_and_cache_sets_and_clears_the_extraction_phase(
    cache_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Extraction reports the extracting_archive phase, then clears it on success."""
    archive = tmp_path / "Game.zip"
    archive.write_bytes(b"zip")
    emulator = rpcs3.Rpcs3()
    seen_phase = []

    def fake_extract(archive_: Path, dest: Path) -> None:
        seen_phase.append(emulator.extraction_phase)
        _touch(dest / "PS3_GAME" / "USRDIR" / "EBOOT.BIN")

    monkeypatch.setattr(rpcs3, "_extract_archive", fake_extract)

    rpcs3._extract_and_cache(archive, emulator)

    assert seen_phase == ["extracting_archive"]
    assert emulator.extraction_phase is None


def test_extract_and_cache_clears_the_phase_when_extraction_fails(
    cache_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The extraction phase resets to None even when extraction raises."""
    archive = tmp_path / "Game.zip"
    archive.write_bytes(b"zip")
    emulator = rpcs3.Rpcs3()

    def fake_extract(archive_: Path, dest: Path) -> NoReturn:
        raise RuntimeError("boom")

    monkeypatch.setattr(rpcs3, "_extract_archive", fake_extract)

    with pytest.raises(RuntimeError, match="boom"):
        rpcs3._extract_and_cache(archive, emulator)

    assert emulator.extraction_phase is None


def test_extract_and_cache_cleans_up_and_raises_when_nothing_bootable_was_extracted(
    cache_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Extract and cache cleans up and raises when nothing bootable was extracted."""
    archive = tmp_path / "Game.zip"
    archive.write_bytes(b"zip")
    monkeypatch.setattr(rpcs3, "_extract_archive", lambda a, d: None)

    with pytest.raises(RuntimeError, match="no EBOOT.BIN"):
        rpcs3._extract_and_cache(archive, rpcs3.Rpcs3())

    assert not (cache_dir / rpcs3._cache_key(archive)).exists()


def test_a_partial_extraction_never_appears_at_the_cache_key(
    cache_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing is written under the cache key until a boot target is confirmed.

    A process killed mid-extraction must not leave a truncated EBOOT.BIN
    where the next launch would take it for a finished cache entry, so the
    game dir may only appear once, complete, by rename.
    """
    archive = tmp_path / "Game.zip"
    archive.write_bytes(b"zip")
    game_dir = cache_dir / rpcs3._cache_key(archive)
    seen = []

    def fake_extract(archive_: Path, dest: Path) -> None:
        # Mid-extraction: whatever has been unpacked so far is not yet
        # reachable under the cache key.
        seen.append(game_dir.exists())
        _touch(dest / "PS3_GAME" / "USRDIR" / "EBOOT.BIN")

    monkeypatch.setattr(rpcs3, "_extract_archive", fake_extract)

    rpcs3._extract_and_cache(archive, rpcs3.Rpcs3())

    assert seen == [False]
    assert (game_dir / "PS3_GAME" / "USRDIR" / "EBOOT.BIN").is_file()


def test_extraction_reclaims_orphaned_scratch_before_sizing_the_cache(
    cache_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scratch left by a dead process is removed before eviction, not evicted around.

    Scratch is exempt from eviction but still counts toward CACHE_MAX_GB, so
    leaving an orphan in place would make eviction delete real cache entries
    to make room for space that is already garbage.
    """
    orphan = _touch(cache_dir / rpcs3._SCRATCH_DIR_NAME / "dead-run" / "huge.iso").parent
    scratch_at_eviction = []
    monkeypatch.setattr(
        rpcs3,
        "_evict_lru",
        lambda needed, keep: scratch_at_eviction.append(orphan.exists()),
    )
    monkeypatch.setattr(
        rpcs3, "_extract_archive", lambda a, d: _touch(d / "PS3_GAME" / "USRDIR" / "EBOOT.BIN")
    )
    archive = tmp_path / "Game.zip"
    archive.write_bytes(b"zip")

    rpcs3._extract_and_cache(archive, rpcs3.Rpcs3())

    assert scratch_at_eviction == [False]


def test_an_extraction_too_big_for_the_cap_is_refused_before_it_starts(
    cache_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An archive that cannot fit under CACHE_MAX_GB is refused, not attempted anyway.

    Eviction cannot help when there is nothing left to evict, and starting
    regardless means filling the disk over the minutes the unpack takes
    before failing on a write error.
    """
    monkeypatch.setattr(rpcs3, "CACHE_MAX_GB", 0.000001)
    extracted = []
    monkeypatch.setattr(rpcs3, "_extract_archive", lambda a, d: extracted.append(a))
    archive = tmp_path / "Game.zip"
    archive.write_bytes(b"x" * 4096)

    with pytest.raises(RuntimeError, match="RPCS3_CACHE_MAX_GB"):
        rpcs3._extract_and_cache(archive, rpcs3.Rpcs3())

    assert extracted == []
    assert not (cache_dir / rpcs3._cache_key(archive)).exists()


def test_an_extraction_larger_than_the_free_disk_is_refused_before_it_starts(
    cache_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An archive that would not fit on the filesystem is refused even when the cap allows it.

    CACHE_MAX_GB bounds the cache's own contents, not the disk it shares
    with the rest of /config, so the cap passing proves nothing about there
    being room to write.
    """
    monkeypatch.setattr(
        rpcs3.shutil, "disk_usage", lambda p: SimpleNamespace(total=1, used=1, free=1)
    )
    archive = tmp_path / "Game.zip"
    archive.write_bytes(b"x" * 4096)

    with pytest.raises(RuntimeError, match="is free on"):
        rpcs3._extract_and_cache(archive, rpcs3.Rpcs3())


def test_an_uncleared_cache_dir_fails_the_extraction_instead_of_silently_escaping(
    cache_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A game dir that would not delete raises RuntimeError, not a bare OSError.

    The stale-entry cleanup ignores errors, so the rename into place can
    still find the old directory there; launch only translates RuntimeError
    into a useful message.
    """
    archive = tmp_path / "Game.zip"
    archive.write_bytes(b"zip")
    game_dir = _touch(cache_dir / rpcs3._cache_key(archive) / "junk.txt").parent
    monkeypatch.setattr(rpcs3.shutil, "rmtree", lambda *a, **k: None)
    monkeypatch.setattr(
        rpcs3, "_extract_archive", lambda a, d: _touch(d / "PS3_GAME" / "USRDIR" / "EBOOT.BIN")
    )

    with pytest.raises(RuntimeError, match="could not cache the extraction"):
        rpcs3._extract_and_cache(archive, rpcs3.Rpcs3())

    assert (game_dir / "junk.txt").is_file()


def test_sweep_stale_extractions_removes_orphaned_scratch_dirs_but_keeps_real_ones(
    cache_dir: Path,
) -> None:
    """Sweep stale extractions empties the scratch subtree but keeps real cache entries."""
    scratch = _touch(
        cache_dir / rpcs3._SCRATCH_DIR_NAME / "Game-abc123-xyz987" / "leftover.iso"
    ).parent
    game_dir = _touch(cache_dir / "Game-abc123" / "PS3_GAME" / "USRDIR" / "EBOOT.BIN").parent

    rpcs3.sweep_stale_extractions()

    assert not scratch.exists()
    assert game_dir.exists()


def test_sweep_stale_extractions_removes_a_scratch_dir_holding_a_bootable_decoy(
    cache_dir: Path,
) -> None:
    """An orphaned scratch dir is swept even when it holds a bootable-looking file.

    Scratch holds an archive's raw contents, so an EBOOT.BIN under it proves
    nothing; living under the scratch subtree is what makes it scratch.
    """
    scratch = _touch(
        cache_dir / rpcs3._SCRATCH_DIR_NAME / "Game-abc123" / "PS3_GAME" / "USRDIR" / "EBOOT.BIN"
    ).parent.parent.parent

    rpcs3.sweep_stale_extractions()

    assert not scratch.exists()


def test_sweep_stale_extractions_is_a_noop_without_a_cache_dir(cache_dir: Path) -> None:
    """Sweep stale extractions is a no-op when the cache dir does not exist yet."""
    rpcs3.sweep_stale_extractions()  # must not raise


def test_launch_extracts_and_boots_from_an_archive_rom(
    rpcs3_dirs: dict[str, Path],
    cache_dir: Path,
    no_boot_watchdog: list[tuple[str, tuple]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Launch extracts and boots from an archive ROM."""
    monkeypatch.setattr(rpcs3, "_patch_config", lambda: None)
    monkeypatch.setattr(rpcs3, "_patch_ipc", lambda: None)
    spawned = {}
    monkeypatch.setattr(
        rpcs3.Rpcs3, "_spawn", lambda self, cmd, env: spawned.setdefault("cmd", cmd)
    )
    extracted_boot = _touch(cache_dir / "Game-abc123" / "EBOOT.BIN")
    monkeypatch.setattr(rpcs3, "_extract_and_cache", lambda archive, emulator: extracted_boot)
    archive = tmp_path / "Game.7z"
    archive.write_bytes(b"7z")

    rpcs3.Rpcs3().launch(archive, None)

    assert spawned["cmd"][-1] == str(extracted_boot)


def test_stop_keeps_the_extraction_for_the_next_launch(
    rpcs3_dirs: dict[str, Path],
    cache_dir: Path,
    no_boot_watchdog: list[tuple[str, tuple]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Stop leaves the cached extraction alone so the next launch reuses it."""
    monkeypatch.setattr(rpcs3, "_patch_config", lambda: None)
    monkeypatch.setattr(rpcs3, "_patch_ipc", lambda: None)
    monkeypatch.setattr(rpcs3.Rpcs3, "_spawn", lambda self, cmd, env: None)
    archive = tmp_path / "Game.7z"
    archive.write_bytes(b"7z")
    game_dir = cache_dir / rpcs3._cache_key(archive)
    monkeypatch.setattr(
        rpcs3, "_extract_and_cache", lambda archive, emulator: _touch(game_dir / "EBOOT.BIN")
    )

    emu = rpcs3.Rpcs3()
    emu.launch(archive, None)
    emu.stop()

    assert game_dir.exists()


def test_the_cache_is_disabled_by_default() -> None:
    """The cache is disabled by default when RPCS3_CACHE_ENABLED is unset."""
    env = {k: v for k, v in os.environ.items() if k != "RPCS3_CACHE_ENABLED"}
    code = "from webstation_broker import settings; print(settings.RPCS3_CACHE_ENABLED)"
    probe = subprocess.run(
        [sys.executable, "-c", code],
        env=env, capture_output=True, text=True, check=True,
    )
    assert probe.stdout.strip() == "False"


# -- RPCS3_CACHE_ENABLED gating of archive ROMs --


@pytest.mark.parametrize("ext", [".7z", ".zip", ".rar"])
def test_resolve_rejects_an_archive_file_when_the_cache_is_disabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ext: str
) -> None:
    """An archive ROM is refused outright when the extraction cache is disabled.

    Without the cache, an extraction would just be discarded on every
    launch, so only natively bootable formats should resolve at all.
    """
    monkeypatch.setattr(settings, "RPCS3_CACHE_ENABLED", False)
    rom = tmp_path / f"game{ext}"
    rom.write_bytes(b"")

    assert rpcs3.Rpcs3().resolve_rom_file(rom) is None


@pytest.mark.parametrize("ext", [".7z", ".zip", ".rar"])
def test_resolve_accepts_an_archive_file_when_the_cache_is_enabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ext: str
) -> None:
    """An archive ROM resolves normally once the extraction cache is enabled."""
    monkeypatch.setattr(settings, "RPCS3_CACHE_ENABLED", True)
    rom = tmp_path / f"game{ext}"
    rom.write_bytes(b"")

    assert rpcs3.Rpcs3().resolve_rom_file(rom) == rom


@pytest.mark.parametrize("cache_enabled", [False, True])
def test_resolve_accepts_a_pkg_file_regardless_of_the_cache_setting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cache_enabled: bool
) -> None:
    """A .pkg ROM resolves the same whether the cache is on or off.

    .pkg installs through _install_pkgs into GAME_DIR, a separate always-on
    path unrelated to the archive extraction cache.
    """
    monkeypatch.setattr(settings, "RPCS3_CACHE_ENABLED", cache_enabled)
    rom = tmp_path / "game.pkg"
    rom.write_bytes(b"")

    assert rpcs3.Rpcs3().resolve_rom_file(rom) == rom


def test_pick_rom_file_skips_an_archive_candidate_when_the_cache_is_disabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A folder holding only an archive yields nothing when the cache is disabled."""
    monkeypatch.setattr(settings, "RPCS3_CACHE_ENABLED", False)
    monkeypatch.setattr(rpcs3, "ROM_ROOT", tmp_path)
    folder = tmp_path / "MyGame"
    archive = folder / "game.zip"
    archive.parent.mkdir(parents=True)
    archive.write_bytes(b"")

    assert rpcs3._pick_rom_file([archive], folder) is None


def test_pick_rom_file_accepts_an_archive_candidate_when_the_cache_is_enabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A folder holding an archive yields it once the cache is enabled."""
    monkeypatch.setattr(settings, "RPCS3_CACHE_ENABLED", True)
    monkeypatch.setattr(rpcs3, "ROM_ROOT", tmp_path)
    folder = tmp_path / "MyGame"
    archive = folder / "game.zip"
    archive.parent.mkdir(parents=True)
    archive.write_bytes(b"")

    assert rpcs3._pick_rom_file([archive], folder) == archive


def test_resolve_keeps_candidates_when_one_search_pattern_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An OSError on one glob pattern logs a warning and keeps what the other patterns found."""
    monkeypatch.setattr(rpcs3, "ROM_ROOT", tmp_path)
    folder = tmp_path / "MyGame"
    folder.mkdir()
    pkg = folder / "game.pkg"
    pkg.write_bytes(b"")
    real_glob = Path.glob

    def flaky_glob(self: Path, pattern: str) -> object:
        if pattern == "*/*":
            raise OSError("permission denied")
        return real_glob(self, pattern)

    monkeypatch.setattr(Path, "glob", flaky_glob)

    emu = rpcs3.Rpcs3()
    with caplog.at_level("WARNING", logger=rpcs3.log.name):
        resolved = emu.resolve_rom_file(folder)

    assert resolved == pkg.resolve()
    assert emu._pending_rom == pkg.resolve()
    assert "rom search of" in caplog.text
    assert "permission denied" in caplog.text


def test_resolve_skips_roms_under_hidden_subfolders(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Higher-ranked targets under .snapshot or .Trash-1000 do not beat the real game."""
    monkeypatch.setattr(rpcs3, "ROM_ROOT", tmp_path)
    folder = tmp_path / "MyGame"
    _touch(folder / ".snapshot" / "old.iso")
    _touch(folder / ".snapshot" / "USRDIR" / "EBOOT.BIN")
    _touch(folder / ".Trash-1000" / "old.pkg")
    eboot = _touch(folder / "PS3_GAME" / "USRDIR" / "EBOOT.BIN")

    assert rpcs3.Rpcs3().resolve_rom_file(folder) == eboot.resolve()

    hidden_only = tmp_path / "HiddenOnly"
    _touch(hidden_only / ".snapshot" / "old.iso")
    _touch(hidden_only / ".snapshot" / "USRDIR" / "EBOOT.BIN")

    assert rpcs3.Rpcs3().resolve_rom_file(hidden_only) is None


def test_session_save_dirs_is_empty_without_a_launch(
    rpcs3_dirs: dict[str, Path], caplog: pytest.LogCaptureFixture
) -> None:
    """With no launch in this process, no save dir is claimed as the session's.

    A zero baseline would match every file on disk and drag every other
    title's saves into the dump, so the absence of a baseline has to fail
    closed rather than select everything.
    """
    _touch(rpcs3.USER_HOME / "savedata" / "BLES00001" / "SAVE", mtime=1000)
    _touch(rpcs3.USER_HOME / "savedata" / "BLUS99999" / "SAVE", mtime=9_000_000_000)

    emu = rpcs3.Rpcs3()

    with caplog.at_level(logging.WARNING):
        assert emu._session_save_dirs() == []

    assert "no launch" in caplog.text


def test_session_save_dirs_never_claims_a_folder_under_game(rpcs3_dirs: dict[str, Path]) -> None:
    """An install the session wrote to is not restamped into the dump, even when named for the title."""
    _hdd_install(rpcs3_dirs["game_dir"])
    save = _touch(rpcs3.USER_HOME / "savedata" / "BLUS30359-SAVE" / "SAVE.DAT").parent

    emu = rpcs3.Rpcs3()
    emu._session_start = time.time() - 60
    emu._session_serial = "BLUS30359"

    assert emu._session_save_dirs() == [save]


# -- link_roots --


def _state_zip(name: str) -> bytes:
    """Build a one-member v1 archive holding a savestate.

    Args:
        name: The member's name.

    Returns:
        The zip file contents.
    """
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(zipfile.ZipInfo(name, date_time=(2020, 1, 1, 0, 0, 0)), b"state")
    return buf.getvalue()


def test_link_roots_names_the_savestate_root(rpcs3_dirs: dict[str, Path]) -> None:
    """The one directory a subtree may link to is where RPCS3 writes its states.

    Args:
        rpcs3_dirs: The patched RPCS3 layout.
    """
    assert rpcs3.Rpcs3().link_roots == (rpcs3_dirs["sstate_root"],)


def test_a_v1_state_restores_through_the_link_on_a_later_activate(rpcs3_dirs: dict[str, Path]) -> None:
    """With the link already there, the plan takes a v1 state and the write lands beside RPCS3's.

    Args:
        rpcs3_dirs: The patched RPCS3 layout.
    """
    emu = rpcs3.Rpcs3()
    rpcs3._ensure_sstate_link()
    body = _state_zip("savestates/BLUS30443/BLUS30443.SAVESTAT")
    view = saves.read_archive(body)

    control = saves.plan_v1(view, emu.save_root, emu.restore_subtrees, ())
    plan = saves.plan_v1(view, emu.save_root, emu.restore_subtrees, (), link_roots=emu.link_roots)
    result = saves.write_save_archive(
        body, emu.save_root, saves.ArchivePlan(plan.names, 0, link_roots=emu.link_roots)
    )

    assert [p[2] for p in control.problems] == ["symlink"]
    assert plan.problems == ()
    assert (result["written"], result["failed"]) == (1, 0)
    assert (rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443.SAVESTAT").read_bytes() == b"state"


def test_a_v1_state_restores_when_the_link_is_made_after_the_plan(rpcs3_dirs: dict[str, Path]) -> None:
    """On a first activate the link appears between the plan and the write, and the write still lands.

    Args:
        rpcs3_dirs: The patched RPCS3 layout.
    """
    emu = rpcs3.Rpcs3()
    body = _state_zip("savestates/BLUS30443/BLUS30443.SAVESTAT")
    plan = saves.plan_v1(saves.read_archive(body), emu.save_root, emu.restore_subtrees, ())
    assert plan.problems == ()

    rpcs3._ensure_sstate_link()
    result = saves.write_save_archive(
        body, emu.save_root, saves.ArchivePlan(plan.names, 0, link_roots=emu.link_roots)
    )

    assert (result["written"], result["failed"]) == (1, 0)
    assert (rpcs3_dirs["sstate_root"] / "BLUS30443" / "BLUS30443.SAVESTAT").exists()


def test_an_archive_carrying_game_data_restores_its_saves_and_passes_game_over(
    rpcs3_dirs: dict[str, Path],
) -> None:
    """An archive holding game/ members restores its saves and writes nothing under game/.

    Whatever lands in game/ is never cleared or dumped, so it would reach
    every later session; an install's own file is newer than the member here
    and still must not be touched.

    Args:
        rpcs3_dirs: The patched RPCS3 layout.
    """
    install = _hdd_install(rpcs3_dirs["game_dir"])
    emu = rpcs3.Rpcs3()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name in (
            "home/00000001/savedata/BLUS30443-AUTO/SAVE.BIN",
            "game/BLES00001/USRDIR/DATA.BIN",
            "game/BLUS30359/USRDIR/install.dat",
        ):
            zf.writestr(zipfile.ZipInfo(name, date_time=(2099, 1, 1, 0, 0, 0)), b"data")
    body = buf.getvalue()

    result = saves.extract_save_archive(body, emu.save_root, emu.restore_subtrees, emu.retired_subtrees)

    assert result["error"] is None
    assert (result["written"], result["excluded"], result["failed"]) == (1, 2, 0)
    assert (rpcs3.USER_HOME / "savedata" / "BLUS30443-AUTO" / "SAVE.BIN").read_bytes() == b"data"
    assert not (rpcs3_dirs["game_dir"] / "BLES00001").exists()
    assert (install / "USRDIR" / "install.dat").read_bytes() == b"\0" * 16


# -- declared imports --

_SERIAL = "BLUS30443"
"""The title the import tests boot as."""

_SAVEDIR = "BLUS30443-AUTOSAVE"
"""A save folder named for that title, the way a game names its own."""

_SAVE_DEST = f"home/00000001/savedata/{_SAVEDIR}/PARAM.SFO"
"""Where a save folder's `PARAM.SFO` lands, whichever wrapper it was packed in."""

_SAVE_MEMBER = f".import/save/{_SAVE_DEST}"
"""A complete save folder's only file, as an import member."""

_STATE_DEST = f"savestates/{_SERIAL}/{_SERIAL}_import.SAVESTAT"
"""Where an imported state lands for `_SERIAL`."""


def _boot_as(monkeypatch: pytest.MonkeyPatch, serial: Optional[str]) -> None:
    """Make every boot target the test hands preflight read as `serial`, or as carrying none.

    Args:
        monkeypatch: Pytest's attribute patcher.
        serial: The title id `_rom_title_id` answers, or None for a target that carries none.
    """

    def read(rom: Path) -> Optional[str]:
        """Answer the fixed id.

        Args:
            rom: The boot target, ignored.

        Returns:
            `serial`.
        """
        return serial

    monkeypatch.setattr(rpcs3, "_rom_title_id", read)


@pytest.fixture
def booted(monkeypatch: pytest.MonkeyPatch, rpcs3_dirs: dict[str, Path]) -> dict[str, Path]:
    """Boot every target as `_SERIAL` on the patched RPCS3 layout.

    Args:
        monkeypatch: Pytest's attribute patcher.
        rpcs3_dirs: The patched RPCS3 layout.

    Returns:
        The layout.
    """
    _boot_as(monkeypatch, _SERIAL)
    return rpcs3_dirs


def _preflight(
    dirs: dict[str, Path],
    members: dict[str, bytes],
    *,
    rom_file: Optional[Path] = None,
    v1: Optional[dict[str, bytes]] = None,
    resume_slot: Optional[int] = 0,
    rom: Optional[imports.RomRef] = None,
) -> imports.PreflightResult:
    """Preflight an archive of import members on a fresh RPCS3.

    Args:
        dirs: The patched RPCS3 layout.
        members: `.import/<kind>/...` names mapped to bytes.
        rom_file: The boot target; a disc image under the ROM root when None.
        v1: Ordinary archive members to carry beside them, or None.
        resume_slot: The activate's `save.resume_slot`.
        rom: The activate body's rom, or None.

    Returns:
        What preflight decided.
    """
    if rom_file is None:
        rom_file = dirs["rom_root"] / "Game.iso"
    return preflight_import(
        rpcs3.Rpcs3(), import_zip(members, v1), rom_file=rom_file, resume_slot=resume_slot, rom=rom
    )


def _refused(result: imports.PreflightResult) -> list[tuple[str, Optional[str]]]:
    """Summarise a preflight's refusals.

    Args:
        result: What preflight decided.

    Returns:
        Each refusal's reason and member.
    """
    return [(r.reason, r.member) for r in result.refusals]


def test_the_import_spec_takes_saves_and_one_archived_state() -> None:
    """RPCS3 takes save folders and one state, which rides the archive and waits for a resume slot."""
    spec = rpcs3.Rpcs3().import_spec()
    state = spec.kind("state")

    assert [k.kind for k in spec.kinds] == ["save", "state"]
    assert spec.state_channel == "archive"
    assert state is not None
    assert (state.requires_resume_slot, state.max_members, state.counts_v1) == (True, 1, True)
    assert spec.protected == ("home/*/exdata/*", "home/*/trophy/*")
    assert (spec.unit_depth, spec.card_subtree) == (0, None)


@pytest.mark.parametrize(
    "member",
    [
        f"home/00000001/savedata/{_SAVEDIR}/PARAM.SFO",
        f"dev_hdd0/home/00000001/savedata/{_SAVEDIR}/PARAM.SFO",
        f"home/00000002/savedata/{_SAVEDIR}/PARAM.SFO",
        f"dev_hdd0/home/00000042/savedata/{_SAVEDIR}/PARAM.SFO",
        f"PS3/SAVEDATA/{_SAVEDIR}/PARAM.SFO",
        f"SAVEDATA/{_SAVEDIR}/PARAM.SFO",
    ],
)
def test_a_save_folder_lands_under_savedata_whichever_wrapper_it_came_in(
    booted: dict[str, Path], member: str
) -> None:
    """A save folder is found under any wrapper a copy leaves, and any user id becomes 00000001.

    Args:
        booted: The patched RPCS3 layout.
        member: The member's path below `.import/save/`.
    """
    result = _preflight(booted, {f".import/save/{member}": b"sfo"})

    assert result.refusals == ()
    assert [p.dest for p in result.placements] == [PurePosixPath(_SAVE_DEST)]


def test_a_save_folder_keeps_its_own_subfolders(booted: dict[str, Path]) -> None:
    """Everything below the folder's name is kept as it was.

    Args:
        booted: The patched RPCS3 layout.
    """
    result = _preflight(
        booted,
        {
            _SAVE_MEMBER: b"sfo",
            f".import/save/PS3/SAVEDATA/{_SAVEDIR}/USRDIR/SLOT1/DATA.BIN": b"data",
        },
    )

    assert result.refusals == ()
    assert sorted(p.dest.as_posix() for p in result.placements) == [
        f"home/00000001/savedata/{_SAVEDIR}/PARAM.SFO",
        f"home/00000001/savedata/{_SAVEDIR}/USRDIR/SLOT1/DATA.BIN",
    ]


@pytest.mark.parametrize(
    "member",
    [
        f"game/{_SERIAL}/PARAM.SFO",
        f"dev_hdd0/game/{_SERIAL}/PARAM.SFO",
        "game/BLES00001/USRDIR/EBOOT.BIN",
        "game/PARAM.SFO",
    ],
)
def test_a_folder_under_game_is_refused(booted: dict[str, Path], member: str) -> None:
    """game/ holds installed titles and disc installs, so nothing is imported into it.

    Args:
        booted: The patched RPCS3 layout.
        member: The member's path below `.import/save/`.
    """
    result = _preflight(booted, {f".import/save/{member}": b"sfo"})

    assert _refused(result) == [("protected_destination", f".import/save/{member}")]
    assert "not saves" in (result.refusals[0].detail or "")


def test_two_users_saves_for_one_folder_collide(booted: dict[str, Path]) -> None:
    """Both user ids become 00000001, so two copies of one folder name the same file.

    Args:
        booted: The patched RPCS3 layout.
    """
    first = f".import/save/home/00000001/savedata/{_SAVEDIR}/PARAM.SFO"
    second = f".import/save/home/00000002/savedata/{_SAVEDIR}/PARAM.SFO"

    result = _preflight(booted, {first: b"one", second: b"two"})

    assert sorted(_refused(result)) == [("destination_conflict", first), ("destination_conflict", second)]


def test_a_bare_folder_is_refused_as_ambiguous(booted: dict[str, Path]) -> None:
    """A bare folder does not say where it came from, so it is not guessed into save data.

    Args:
        booted: The patched RPCS3 layout.
    """
    result = _preflight(booted, {f".import/save/{_SAVEDIR}/PARAM.SFO": b"sfo"})

    assert [r.reason for r in result.refusals] == ["unrecognised_layout"]
    assert "home/00000001/savedata/" in (result.refusals[0].detail or "")


@pytest.mark.parametrize(
    "member",
    [
        "home/00000001/savedata/PARAM.SFO",
        "home/00000001/localusername",
        "home/00000001/settings/setting.dat",
        "home/notauser/savedata/X/PARAM.SFO",
        "dev_hdd0/PARAM.SFO",
    ],
)
def test_a_path_that_is_no_save_folder_is_unrecognised(booted: dict[str, Path], member: str) -> None:
    """A single file, a home folder that is not save data and a malformed user id are all refused.

    Args:
        booted: The patched RPCS3 layout.
        member: The member's path below `.import/save/`.
    """
    result = _preflight(booted, {f".import/save/{member}": b"sfo"})

    assert _refused(result) == [("unrecognised_layout", f".import/save/{member}")]


@pytest.mark.parametrize("name", ["Bad Name", "$LOCK", "A" * 33, "BLUS30443.SAVE"])
def test_a_folder_name_a_game_could_not_have_written_is_refused(
    booted: dict[str, Path], name: str
) -> None:
    """A save folder is at most 32 characters of letters, digits, `_` and `-`.

    Args:
        booted: The patched RPCS3 layout.
        name: The folder's name.
    """
    member = f".import/save/home/00000001/savedata/{name}/PARAM.SFO"

    result = _preflight(booted, {member: b"sfo"})

    assert _refused(result) == [("unrecognised_layout", member)]


def test_a_savestate_declared_as_a_save_is_pointed_at_the_state_kind(booted: dict[str, Path]) -> None:
    """A `savestates/` path under kind save is refused with a pointer to kind state.

    Args:
        booted: The patched RPCS3 layout.
    """
    member = f".import/save/dev_hdd0/savestates/{_SERIAL}/{_SERIAL}_1.SAVESTAT"

    result = _preflight(booted, {member: b"state"})

    assert _refused(result) == [("unrecognised_layout", member)]
    assert "kind state" in (result.refusals[0].detail or "")


@pytest.mark.parametrize(
    "member",
    [
        "home/00000001/exdata/UP0001-BLUS30443_00-0000000000000000.rap",
        "dev_hdd0/home/00000001/exdata/game.edat",
        "home/00000001/trophy/NPWR00001_00/TROPHY.TRP",
    ],
)
def test_licences_and_trophies_are_protected(booted: dict[str, Path], member: str) -> None:
    """RPCS3's licences and trophies are its own, whatever the archive says.

    Args:
        booted: The patched RPCS3 layout.
        member: The member's path below `.import/save/`.
    """
    result = _preflight(booted, {f".import/save/{member}": b"data"})

    assert _refused(result) == [("protected_destination", f".import/save/{member}")]


def test_a_save_folder_without_param_sfo_is_incomplete(booted: dict[str, Path]) -> None:
    """RPCS3 lists a save by its `PARAM.SFO`; without one the folder is not a save.

    Args:
        booted: The patched RPCS3 layout.
    """
    member = f".import/save/home/00000001/savedata/{_SAVEDIR}/DATA.BIN"

    result = _preflight(booted, {member: b"data"})

    assert [(r.reason, r.member, r.detail) for r in result.refusals] == [
        ("incomplete_unit", member, "missing PARAM.SFO")
    ]


def test_each_folder_is_a_unit_of_its_own(booted: dict[str, Path]) -> None:
    """A folder with its `PARAM.SFO` is taken even beside one without.

    Args:
        booted: The patched RPCS3 layout.
    """
    lone = f".import/save/home/00000001/savedata/{_SERIAL}-SLOT2/USRDIR/DATA.BIN"

    result = _preflight(booted, {_SAVE_MEMBER: b"sfo", lone: b"data"})

    assert _refused(result) == [("incomplete_unit", lone)]


def test_param_sfo_below_the_folders_root_does_not_count(booted: dict[str, Path]) -> None:
    """The file that makes a folder a save is the one at its root.

    Args:
        booted: The patched RPCS3 layout.
    """
    member = f".import/save/home/00000001/savedata/{_SAVEDIR}/BACKUP/PARAM.SFO"

    result = _preflight(booted, {member: b"sfo"})

    assert _refused(result) == [("incomplete_unit", member)]


def test_a_save_named_for_another_title_is_placed_and_noted(
    booted: dict[str, Path], caplog: pytest.LogCaptureFixture
) -> None:
    """A sequel reads its predecessor's folders, so another title's prefix is logged and not refused.

    Args:
        booted: The patched RPCS3 layout.
        caplog: Pytest's log capture.
    """
    caplog.set_level(logging.INFO, logger="webstation_broker.imports")
    member = ".import/save/home/00000001/savedata/BLES00001-SAVE/PARAM.SFO"

    result = _preflight(booted, {member: b"sfo"})

    assert result.refusals == ()
    assert [p.dest.as_posix() for p in result.placements] == [
        "home/00000001/savedata/BLES00001-SAVE/PARAM.SFO"
    ]
    assert any("id mismatch, allowed" in record.getMessage() for record in caplog.records)


def test_the_session_id_is_the_boot_targets_before_romms(
    monkeypatch: pytest.MonkeyPatch, rpcs3_dirs: dict[str, Path]
) -> None:
    """The id read off the boot target wins, and RomM's stands in only when the target has none.

    Args:
        monkeypatch: Pytest's attribute patcher.
        rpcs3_dirs: The patched RPCS3 layout.
    """
    romm = imports.RomRef(1, "Game", "ps3", title_id="BLES-00001")

    _boot_as(monkeypatch, _SERIAL)
    from_rom = _preflight(rpcs3_dirs, {_SAVE_MEMBER: b"sfo"}, rom=romm)
    _boot_as(monkeypatch, None)
    from_romm = _preflight(rpcs3_dirs, {_SAVE_MEMBER: b"sfo"}, rom=romm)

    assert from_rom.identity == imports.SessionIdentity(_SERIAL, "rom")
    assert from_romm.identity == imports.SessionIdentity("BLES00001", "romm")


def test_the_identity_source_reads_the_boot_target_in_the_ps_serial_family() -> None:
    """RPCS3 asks the boot target for its id and normalises it as a PS serial."""
    source = rpcs3.Rpcs3().identity_source()

    assert source == imports.IdentitySource("ps_serial_nodash", rom_reader=rpcs3._rom_title_id)


@pytest.mark.parametrize(
    "member",
    [
        f"{_SERIAL}_1.SAVESTAT",
        f"savestates/{_SERIAL}/{_SERIAL}_1.SAVESTAT",
        f"dev_hdd0/savestates/{_SERIAL}/{_SERIAL}_1.SAVESTAT",
        f"{_SERIAL}/{_SERIAL}_1.SAVESTAT",
        "Some Name.SAVESTAT",
    ],
)
def test_a_state_lands_in_the_titles_own_savestates_folder(booted: dict[str, Path], member: str) -> None:
    """A state is renamed for the title and filed where `launch` looks for the newest one.

    Args:
        booted: The patched RPCS3 layout.
        member: The member's path below `.import/state/`.
    """
    result = _preflight(booted, {f".import/state/{member}": b"progress"})

    assert result.refusals == ()
    assert [p.dest for p in result.placements] == [PurePosixPath(_STATE_DEST)]


@pytest.mark.parametrize("suffix", [".zst", ".gz"])
def test_a_state_keeps_its_compression_suffix(booted: dict[str, Path], suffix: str) -> None:
    """RPCS3 reads a compressed state by its suffix, so the suffix is kept.

    Args:
        booted: The patched RPCS3 layout.
        suffix: The compression suffix.
    """
    result = _preflight(booted, {f".import/state/{_SERIAL}_1.SAVESTAT{suffix}": b"progress"})

    assert result.refusals == ()
    assert [p.dest for p in result.placements] == [PurePosixPath(f"{_STATE_DEST}{suffix}")]


def test_a_state_in_another_titles_folder_is_refused(booted: dict[str, Path]) -> None:
    """A state that arrives in a folder named for another title is that title's.

    Args:
        booted: The patched RPCS3 layout.
    """
    member = ".import/state/savestates/BLES00001/BLES00001_1.SAVESTAT"

    result = _preflight(booted, {member: b"progress"})

    assert [(r.reason, r.member, r.detail) for r in result.refusals] == [
        (
            "identity_mismatch",
            member,
            f"member BLES00001, session {_SERIAL} (from rom)",
        )
    ]


def test_a_state_needs_the_id_the_boot_target_carries(rpcs3_dirs: dict[str, Path]) -> None:
    """A disc image without a readable PARAM.SFO gives no id, and no folder to file a state under.

    Args:
        rpcs3_dirs: The patched RPCS3 layout.
    """
    member = f".import/state/{_SERIAL}_1.SAVESTAT"
    iso = rpcs3_dirs["rom_root"] / "Game.iso"
    iso.write_bytes(b"iso")

    from_iso = _preflight(rpcs3_dirs, {member: b"progress"}, rom_file=iso)
    without_rom = preflight_import(
        rpcs3.Rpcs3(), import_zip({member: b"progress"}), rom_file=None, resume_slot=0
    )

    assert _refused(from_iso) == [("identity_unknown", member)]
    assert _refused(without_rom) == [("identity_unknown", member)]


def test_a_state_files_under_the_title_an_iso_carries(rpcs3_dirs: dict[str, Path]) -> None:
    """A disc image's PARAM.SFO gives the id a state is filed under.

    Args:
        rpcs3_dirs: The patched RPCS3 layout.
    """
    iso = _write_iso(rpcs3_dirs["rom_root"] / "Game.iso", _SERIAL)

    result = _preflight(rpcs3_dirs, {f".import/state/{_SERIAL}_1.SAVESTAT": b"progress"}, rom_file=iso)

    assert result.refusals == ()
    assert [p.dest for p in result.placements] == [PurePosixPath(_STATE_DEST)]


def test_romms_id_does_not_stand_in_for_a_state_the_target_lacks(
    monkeypatch: pytest.MonkeyPatch, rpcs3_dirs: dict[str, Path]
) -> None:
    """A folder named for RomM's id is not the one `launch` reads, so RomM's id files no state.

    Args:
        monkeypatch: Pytest's attribute patcher.
        rpcs3_dirs: The patched RPCS3 layout.
    """
    _boot_as(monkeypatch, None)
    member = f".import/state/{_SERIAL}_1.SAVESTAT"
    romm = imports.RomRef(1, "Game", "ps3", title_id=_SERIAL)

    result = _preflight(rpcs3_dirs, {member: b"progress"}, rom=romm)

    assert _refused(result) == [("identity_unknown", member)]


@pytest.mark.parametrize(
    "name", ["state.savestat", "state.SAVESTAT.7z", "state.SAVESTAT.zst.bak", "state", "state.zst"]
)
def test_a_state_name_the_launch_would_not_find_is_refused(booted: dict[str, Path], name: str) -> None:
    """The launch looks for `*.SAVESTAT`, `.zst` and `.gz` by exact case, so nothing else is taken.

    Args:
        booted: The patched RPCS3 layout.
        name: The member's file name.
    """
    member = f".import/state/{name}"

    result = _preflight(booted, {member: b"progress"})

    assert _refused(result) == [("unrecognised_layout", member)]


def test_a_libretro_state_is_source_incompatible(booted: dict[str, Path]) -> None:
    """A RetroArch state is another emulator's, so it is named as such.

    Args:
        booted: The patched RPCS3 layout.
    """
    member = ".import/state/Game.state1"

    result = _preflight(booted, {member: b"progress"})

    assert _refused(result) == [("source_incompatible", member)]


def test_an_empty_state_is_incomplete(booted: dict[str, Path]) -> None:
    """An empty file cannot resume anything.

    Args:
        booted: The patched RPCS3 layout.
    """
    member = f".import/state/{_SERIAL}_1.SAVESTAT"

    result = _preflight(booted, {member: b""})

    assert _refused(result) == [("incomplete_unit", member)]


def test_a_state_below_a_deeper_folder_is_refused(booted: dict[str, Path]) -> None:
    """A state is one file, alone or in its title's folder.

    Args:
        booted: The patched RPCS3 layout.
    """
    member = f".import/state/savestates/{_SERIAL}/older/{_SERIAL}_1.SAVESTAT"

    result = _preflight(booted, {member: b"progress"})

    assert _refused(result) == [("unrecognised_layout", member)]


def test_a_state_waits_for_a_resume_slot(booted: dict[str, Path]) -> None:
    """A state only boots with `save.resume_slot` set, so it is refused without one.

    Args:
        booted: The patched RPCS3 layout.
    """
    member = f".import/state/{_SERIAL}_1.SAVESTAT"

    result = _preflight(booted, {member: b"progress"}, resume_slot=None)

    assert _refused(result) == [("resume_slot_required", member)]


def test_an_archived_state_leaves_no_room_for_an_imported_one(booted: dict[str, Path]) -> None:
    """The broker resumes one state; an archive that already carries one takes no second.

    Args:
        booted: The patched RPCS3 layout.
    """
    member = f".import/state/{_SERIAL}_1.SAVESTAT"

    result = _preflight(
        booted, {member: b"progress"}, v1={f"savestates/{_SERIAL}/{_SERIAL}_5.SAVESTAT": b"older"}
    )

    assert _refused(result) == [("destination_conflict", member)]


def test_an_imported_state_and_saves_restore_where_a_launch_finds_them(rpcs3_dirs: dict[str, Path]) -> None:
    """Restored, the state is the newest one `launch` picks, and the save lands under savedata.

    Args:
        rpcs3_dirs: The patched RPCS3 layout.
    """
    rom = rpcs3_dirs["game_dir"] / _SERIAL / "USRDIR" / "EBOOT.BIN"
    emu = rpcs3.Rpcs3()
    body = import_zip(
        {
            _SAVE_MEMBER: b"sfo",
            f".import/state/{_SERIAL}_1.SAVESTAT": b"progress",
        }
    )
    result = preflight_import(emu, body, rom_file=rom, resume_slot=0)
    rpcs3._ensure_sstate_link()

    report = restore_import(emu, body, result)

    state = rpcs3_dirs["sstate_root"] / _SERIAL / f"{_SERIAL}_import.SAVESTAT"
    assert (report["imported"], report["failed"]) == (2, 0)
    assert state.read_bytes() == b"progress"
    assert rpcs3._newest_state(_SERIAL) == state
    assert (rpcs3_dirs["user_home"] / "savedata" / _SAVEDIR / "PARAM.SFO").read_bytes() == b"sfo"


def test_lock_folders_are_told_apart_by_prefix(rpcs3_dirs: dict[str, Path]) -> None:
    """RPCS3's lock folders start with a dollar sign, ASCII or full-width, and are never titles.

    Args:
        rpcs3_dirs: The patched RPCS3 layout.
    """
    for name in ("$locks", "\uff04locks", "BLES00001"):
        (rpcs3_dirs["game_dir"] / name).mkdir()

    assert rpcs3._LOCK_DIR_PREFIXES == ("$", "\uff04")
    assert rpcs3._installed_title_dirs() == {"BLES00001"}
