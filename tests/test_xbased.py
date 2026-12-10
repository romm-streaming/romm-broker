"""The xbased launcher: disc resolution, launch command, save layout, xemu archives, imports and stop."""

import errno
import io
import json
import logging
import os
import signal
import subprocess
import sys
import textwrap
import time
import zipfile
from pathlib import Path
from typing import Any, Optional

import pytest
from fastapi.testclient import TestClient

from webstation_broker import api, imports, saves, settings
from webstation_broker.emulators import base, xbased

from .conftest import PREFIX, SECTOR, import_zip, preflight_import, restore_import, xiso

API = f"{PREFIX}/api"


@pytest.fixture
def data_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point xbased's data, hard disk, config and log paths into tmp_path.

    Args:
        monkeypatch: Pytest's attribute patcher.
        tmp_path: The per-test temporary directory.

    Returns:
        The data directory.
    """
    data = tmp_path / "xbased"
    monkeypatch.setattr(xbased, "XBASED_DATA_DIR", data)
    monkeypatch.setattr(xbased, "XBASED_HDD_DIR", data / "hdd")
    monkeypatch.setattr(xbased, "XBASED_CONFIG", data / "xbased.ini")
    monkeypatch.setattr(xbased.Xbased, "log_path", tmp_path / "xbased.log")
    return data


@pytest.fixture
def rom_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point the ROM root at a fresh directory under tmp_path.

    Args:
        monkeypatch: Pytest's attribute patcher.
        tmp_path: The per-test temporary directory.

    Returns:
        The ROM root.
    """
    root = tmp_path / "romm"
    root.mkdir()
    monkeypatch.setattr(settings, "ROM_ROOT", root)
    return root


@pytest.fixture
def emulator(data_dir: Path) -> xbased.Xbased:
    """A fresh launcher whose paths live in tmp_path.

    Args:
        data_dir: The redirected data directory.

    Returns:
        The launcher.
    """
    return xbased.Xbased()


@pytest.fixture
def spawned(monkeypatch: pytest.MonkeyPatch) -> list[tuple[list[str], dict[str, str]]]:
    """Stub out process spawning, stop and the stray reaper, recording each spawn.

    Args:
        monkeypatch: Pytest's attribute patcher.

    Returns:
        The `(argv, env)` of each spawn, in order.
    """
    calls: list[tuple[list[str], dict[str, str]]] = []
    monkeypatch.setattr(xbased, "_reap_strays", lambda exclude=(): None)
    monkeypatch.setattr(xbased.Xbased, "stop", lambda self: None)
    monkeypatch.setattr(xbased.Xbased, "_spawn", lambda self, cmd, env: calls.append((cmd, env)))
    return calls


def _folder_game(path: Path, title_id: int = 0x4D530017) -> Path:
    """Write an extracted game folder whose default.xbe carries `title_id`.

    Args:
        path: The folder to create.
        title_id: The certificate title id.

    Returns:
        The folder.
    """
    path.mkdir(parents=True)
    xbe = bytearray(0x400)
    xbe[0:4] = b"XBEH"
    xbe[0x104:0x108] = (0x10000).to_bytes(4, "little")
    xbe[0x118:0x11C] = (0x10100).to_bytes(4, "little")
    xbe[0x108:0x10C] = title_id.to_bytes(4, "little")
    (path / "default.xbe").write_bytes(bytes(xbe))
    return path


def _chd(path: Path) -> Path:
    """Write a file carrying only the CHD header magic.

    Args:
        path: Where it goes.

    Returns:
        The path.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"MComprHD" + bytes(120))
    return path


def _write(path: Path, data: bytes = b"x") -> Path:
    """Write a file, creating its parents.

    Args:
        path: The file.
        data: Its bytes.

    Returns:
        The path.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


# -- Registry and declarations --


def test_xbased_is_registered_beside_xemu() -> None:
    """Both Xbox launchers are selectable; xbased does not replace xemu."""
    from webstation_broker import emulators

    assert emulators.REGISTRY["xbased"] is xbased.Xbased
    assert "xemu" in emulators.REGISTRY


def test_xbased_declares_its_save_layout(emulator: xbased.Xbased, data_dir: Path) -> None:
    """The save root is the data dir; UDATA, TDATA and console ship, and saves/ restores only."""
    assert emulator.save_root == data_dir
    assert emulator.save_subtrees == ("hdd/Partition1/UDATA", "hdd/Partition1/TDATA", "console")
    assert emulator.restore_subtrees == (*emulator.save_subtrees, "saves")
    assert emulator.clears_stale_saves is True
    assert emulator.supports_states is False
    assert emulator.state_subtrees == ()


def test_the_manifest_carries_the_xbased_save_format(emulator: xbased.Xbased) -> None:
    """Every archive xbased dumps says it is xbased format, beside the emulator name."""
    identity = api._archive_identity({"rom": {"platform": "xbox"}}, emulator)

    assert identity["emulator"] == "xbased"
    assert identity["save_format"] == "xbased-1"


def test_settings_have_the_documented_defaults() -> None:
    """The env settings default to the paths the design and the docs name."""
    assert xbased.XBASED_BIN == os.environ.get("XBASED_BIN", "/opt/xbased/AppRun")
    if "XBASED_DATA_DIR" not in os.environ:
        assert Path("/config/.local/share/xbased") == xbased.Path(
            os.environ.get("XBASED_DATA_DIR", "/config/.local/share/xbased")
        )
    if "XBASED_STOP_WAIT" not in os.environ:
        assert xbased.Xbased.term_timeout == 10.0


def test_a_hard_disk_outside_the_data_dir_falls_back(
    monkeypatch: pytest.MonkeyPatch, data_dir: Path, tmp_path: Path
) -> None:
    """A hard disk the save subtrees cannot reach is replaced by `<data>/hdd`, not trusted."""
    monkeypatch.setattr(xbased, "XBASED_HDD_DIR", tmp_path / "elsewhere")

    emu = xbased.Xbased()

    assert emu.hdd_dir == data_dir / "hdd"


def test_a_custom_hard_disk_inside_the_data_dir_moves_the_subtrees(
    monkeypatch: pytest.MonkeyPatch, data_dir: Path
) -> None:
    """A hard disk at another place under the data dir names the save subtrees after it."""
    monkeypatch.setattr(xbased, "XBASED_HDD_DIR", data_dir / "disks" / "one")

    emu = xbased.Xbased()

    assert emu.save_subtrees[:2] == ("disks/one/Partition1/UDATA", "disks/one/Partition1/TDATA")


def test_a_hard_disk_escaping_the_data_dir_through_dotdot_falls_back(
    monkeypatch: pytest.MonkeyPatch, data_dir: Path, tmp_path: Path
) -> None:
    """`<data>/../elsewhere` is outside the data dir, even though it starts with it."""
    monkeypatch.setattr(xbased, "XBASED_HDD_DIR", data_dir / ".." / "elsewhere")

    emu = xbased.Xbased()

    assert emu.hdd_dir == data_dir / "hdd"
    assert emu.save_subtrees[:2] == ("hdd/Partition1/UDATA", "hdd/Partition1/TDATA")


# -- ROM resolution and the disc pre-check --


@pytest.mark.parametrize("name", ["Game.iso", "Game.xiso"])
def test_an_xiso_file_resolves_to_itself(rom_root: Path, emulator: xbased.Xbased, name: str) -> None:
    """An XISO named `.iso` or `.xiso` boots as it stands."""
    disc = xiso(rom_root / name)

    assert emulator.resolve_rom_file(disc) == disc


def test_a_chd_file_resolves_to_itself(rom_root: Path, emulator: xbased.Xbased) -> None:
    """A CHD boots on its header magic."""
    disc = _chd(rom_root / "Game.chd")

    assert emulator.resolve_rom_file(disc) == disc


def test_an_extracted_folder_resolves_to_itself(rom_root: Path, emulator: xbased.Xbased) -> None:
    """A folder holding default.xbe is the boot target, not a file inside it."""
    folder = _folder_game(rom_root / "Game")

    assert emulator.resolve_rom_file(folder) == folder


def test_a_non_xbox_disc_is_refused(rom_root: Path, emulator: xbased.Xbased) -> None:
    """An ISO without an XISO volume descriptor resolves to nothing."""
    junk = rom_root / "PS2 Game.iso"
    junk.write_bytes(bytes(40 * SECTOR))

    assert emulator.resolve_rom_file(junk) is None


def test_a_folder_search_skips_non_xbox_images(rom_root: Path, emulator: xbased.Xbased) -> None:
    """A wrapper folder picks the Xbox disc over a same-named image that is not one."""
    folder = rom_root / "Game"
    folder.mkdir()
    (folder / "A.iso").write_bytes(bytes(40 * SECTOR))
    disc = xiso(folder / "B.iso")

    assert emulator.resolve_rom_file(folder) == disc.resolve()


def test_a_folder_search_prefers_disc_one_and_finds_a_nested_game(
    rom_root: Path, emulator: xbased.Xbased
) -> None:
    """Disc 1 wins, and a game folder one level down is found."""
    folder = rom_root / "Set"
    folder.mkdir()
    xiso(folder / "Game (Disc 2).iso")
    one = xiso(folder / "Game (Disc 1).iso")

    assert emulator.resolve_rom_file(folder) == one.resolve()
    nested = rom_root / "Wrapper"
    inner = _folder_game(nested / "Game")
    assert emulator.resolve_rom_file(nested) == inner.resolve()


def test_a_folder_with_nothing_bootable_resolves_to_nothing(rom_root: Path, emulator: xbased.Xbased) -> None:
    """A folder of unrelated files gives nothing to boot."""
    folder = rom_root / "Game"
    folder.mkdir()
    (folder / "readme.txt").write_text("hi")

    assert emulator.resolve_rom_file(folder) is None


def test_a_disc_outside_the_rom_root_is_refused(
    rom_root: Path, emulator: xbased.Xbased, tmp_path: Path
) -> None:
    """A disc that resolves outside the library is never booted."""
    outside = xiso(tmp_path / "outside.iso")
    link = rom_root / "link.iso"
    link.symlink_to(outside)

    assert emulator.resolve_rom_file(link) is None


def test_activate_refuses_a_non_xbox_disc_and_never_starts_xbased(
    client: TestClient,
    broker_dirs: dict[str, Path],
    data_dir: Path,
    spawned: list[tuple[list[str], dict[str, str]]],
) -> None:
    """A non-Xbox disc is a 422 at activate, before xbased is ever spawned."""
    junk = broker_dirs["roms"] / "Other.iso"
    junk.write_bytes(bytes(40 * SECTOR))

    response = client.post(
        f"{API}/session/activate",
        json={
            "session_id": "sess-1",
            "emulator": "xbased",
            "user": {"id": 1, "username": "ana", "display_name": "Ana"},
            "rom": {"id": 5, "name": "Other", "platform": "xbox", "path": str(junk)},
        },
    )

    assert response.status_code == 422
    assert response.json()["detail"]["error"] == "no bootable file found"
    assert spawned == []


def test_activate_launches_an_xbox_disc(
    client: TestClient,
    broker_dirs: dict[str, Path],
    data_dir: Path,
    spawned: list[tuple[list[str], dict[str, str]]],
) -> None:
    """An Xbox disc activates and spawns xbased once, on that disc."""
    disc = xiso(broker_dirs["roms"] / "Game.iso")

    response = client.post(
        f"{API}/session/activate",
        json={
            "session_id": "sess-1",
            "emulator": "xbased",
            "user": {"id": 1, "username": "ana", "display_name": "Ana"},
            "rom": {"id": 5, "name": "Game", "platform": "xbox", "path": str(disc)},
        },
    )

    assert response.status_code == 200, response.text
    assert len(spawned) == 1
    assert spawned[0][0][-1] == str(disc)


# -- Launch command, env and settings file --


def test_launch_runs_the_documented_command(
    emulator: xbased.Xbased, rom_root: Path, data_dir: Path, spawned: list[tuple[list[str], dict[str, str]]]
) -> None:
    """The argv is `XBASED_BIN -c <ini> hdd=<dir> fullscreen=1 <disc>`."""
    disc = xiso(rom_root / "Game.iso")

    emulator.launch(disc, None)

    assert spawned[0][0] == [
        xbased.XBASED_BIN,
        "-c",
        str(data_dir / "xbased.ini"),
        f"hdd={data_dir / 'hdd'}",
        "fullscreen=1",
        str(disc),
    ]


def test_launch_drops_appimage_from_the_env(
    emulator: xbased.Xbased,
    rom_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    spawned: list[tuple[list[str], dict[str, str]]],
) -> None:
    """`APPIMAGE` never reaches xbased, so its self-updater has nothing to replace."""
    monkeypatch.setenv("APPIMAGE", "/tmp/xbased.AppImage")
    monkeypatch.setenv("BROKER_SECRET", "s3cret")

    emulator.launch(xiso(rom_root / "Game.iso"), None)

    env = spawned[0][1]
    assert "APPIMAGE" not in env
    assert "BROKER_SECRET" not in env


def test_launch_creates_the_settings_file_with_the_pins(
    emulator: xbased.Xbased, rom_root: Path, data_dir: Path, spawned: list[tuple[list[str], dict[str, str]]]
) -> None:
    """A container where xbased never ran gets an ini with the update check off."""
    emulator.launch(xiso(rom_root / "Game.iso"), None)

    assert (data_dir / "xbased.ini").read_text().splitlines() == ["update.check=0", "fullscreen=1"]


def test_launch_pins_keys_in_place_and_keeps_the_rest(
    emulator: xbased.Xbased, rom_root: Path, data_dir: Path, spawned: list[tuple[list[str], dict[str, str]]]
) -> None:
    """Existing pinned keys are rewritten where they stand; other settings and their order stay."""
    ini = _write(data_dir / "xbased.ini", b"scale=3\nupdate.check=1\nuncap\nfullscreen = 0\nlang=2\n")
    os.chmod(ini, 0o640)

    emulator.launch(xiso(rom_root / "Game.iso"), None)

    assert ini.read_text().splitlines() == ["scale=3", "update.check=0", "uncap", "fullscreen=1", "lang=2"]
    assert ini.stat().st_mode & 0o777 == 0o640


def test_pinning_rewrites_a_duplicate_and_a_lone_switch() -> None:
    """A key given twice, or as a bare switch, is pinned on every line it appears."""
    text = "update.check\nscale=2\nupdate.check=1\n"

    assert xbased._pin_ini_text(text, (("update.check", "0"),)) == "update.check=0\nscale=2\nupdate.check=0\n"


def test_pinning_an_already_pinned_file_leaves_it_untouched(
    emulator: xbased.Xbased, rom_root: Path, data_dir: Path, spawned: list[tuple[list[str], dict[str, str]]]
) -> None:
    """A file that already holds the pins is not rewritten."""
    ini = _write(data_dir / "xbased.ini", b"update.check=0\nfullscreen=1\n")
    os.utime(ini, (1_000_000, 1_000_000))

    emulator.launch(xiso(rom_root / "Game.iso"), None)

    assert ini.stat().st_mtime == 1_000_000


def test_an_unwritable_settings_file_fails_the_launch(
    emulator: xbased.Xbased,
    rom_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    spawned: list[tuple[list[str], dict[str, str]]],
) -> None:
    """When the update check cannot be pinned off, xbased is not started at all."""

    def _fail(*_a: Any, **_k: Any) -> tuple[int, str]:
        raise OSError("read-only")

    monkeypatch.setattr(xbased.tempfile, "mkstemp", _fail)

    with pytest.raises(OSError):
        emulator.launch(xiso(rom_root / "Game.iso"), None)
    assert spawned == []


def test_a_resume_slot_is_ignored(
    emulator: xbased.Xbased,
    rom_root: Path,
    caplog: pytest.LogCaptureFixture,
    spawned: list[tuple[list[str], dict[str, str]]],
) -> None:
    """There are no save states: the slot is logged and the game boots fresh."""
    with caplog.at_level(logging.INFO, logger="webstation_broker.emulators.xbased"):
        emulator.launch(xiso(rom_root / "Game.iso"), 3)

    assert any("no save states" in r.getMessage() for r in caplog.records)
    assert not any(a.startswith("loadstate") for a in spawned[0][0])


def test_launch_reads_the_title_id_except_from_a_chd(
    emulator: xbased.Xbased, rom_root: Path, spawned: list[tuple[list[str], dict[str, str]]]
) -> None:
    """The title id comes off an XISO or folder; a CHD has none before launch."""
    emulator.launch(xiso(rom_root / "Game.iso", 0x4D530064), None)
    assert emulator.save_and_exit(None)["title_id"] == "4D530064"

    emulator.launch(_folder_game(rom_root / "Folder"), None)
    assert emulator.save_and_exit(None)["title_id"] == "4D530017"

    emulator.launch(_chd(rom_root / "Game.chd"), None)
    assert emulator.save_and_exit(None)["title_id"] is None


# -- Stale saves and the EEPROM --


def test_prepare_restore_empties_every_title_and_both_eeproms(
    emulator: xbased.Xbased, data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing of the last player's survives: every title in UDATA and TDATA, and both EEPROMs."""
    monkeypatch.setattr(xbased, "_reap_strays", lambda exclude=(): None)
    hdd = data_dir / "hdd"
    _write(hdd / "Partition1/UDATA/4d530064/save.bin")
    _write(hdd / "Partition1/UDATA/4d530017/save.bin")
    _write(hdd / "Partition1/TDATA/4d530064/dlc.bin")
    _write(hdd / "eeprom.bin", bytes(256))
    _write(data_dir / "console/eeprom.bin", bytes(256))
    _write(data_dir / "saves/UDATA/4D530064/old.bin")
    keep = _write(hdd / "Partition2/xboxdash.xbe")
    ini = _write(data_dir / "xbased.ini", b"scale=2\n")

    emulator.prepare_restore()

    assert list((hdd / "Partition1/UDATA").iterdir()) == []
    assert list((hdd / "Partition1/TDATA").iterdir()) == []
    assert not (hdd / "eeprom.bin").exists()
    assert not (data_dir / "console/eeprom.bin").exists()
    assert list((data_dir / "saves").iterdir()) == []
    assert keep.exists() and ini.exists()


def test_prepare_restore_on_a_fresh_container_is_quiet(
    emulator: xbased.Xbased, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no data dir yet there is nothing to clear and nothing raises."""
    monkeypatch.setattr(xbased, "_reap_strays", lambda exclude=(): None)

    emulator.prepare_restore()


def test_the_archived_eeprom_goes_into_the_hard_disk_and_back(
    emulator: xbased.Xbased, rom_root: Path, data_dir: Path, spawned: list[tuple[list[str], dict[str, str]]]
) -> None:
    """`console/eeprom.bin` is copied in before launch, and xbased's copy is copied back after exit."""
    _write(data_dir / "console/eeprom.bin", b"A" * 256)

    emulator.launch(xiso(rom_root / "Game.iso"), None)
    hdd_eeprom = data_dir / "hdd/eeprom.bin"
    assert hdd_eeprom.read_bytes() == b"A" * 256
    assert not hdd_eeprom.is_symlink()
    hdd_eeprom.write_bytes(b"B" * 256)
    emulator.save_and_exit(None)

    assert (data_dir / "console/eeprom.bin").read_bytes() == b"B" * 256


def test_an_archived_eeprom_that_cannot_be_restored_fails_the_launch(
    emulator: xbased.Xbased,
    rom_root: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    spawned: list[tuple[list[str], dict[str, str]]],
) -> None:
    """A launch never boots xbased on a default EEPROM that the exit would copy over the player's own."""
    _write(data_dir / "console/eeprom.bin", b"A" * 256)
    monkeypatch.setattr(xbased, "_copy_file", lambda src, dst: False)

    with pytest.raises(OSError, match="EEPROM"):
        emulator.launch(xiso(rom_root / "Game.iso"), None)

    assert spawned == []
    assert (data_dir / "console/eeprom.bin").read_bytes() == b"A" * 256


def test_an_eeprom_that_cannot_be_copied_back_is_reported(
    emulator: xbased.Xbased,
    rom_root: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    spawned: list[tuple[list[str], dict[str, str]]],
) -> None:
    """A failed copy-back is in the exit report, and flags the upload as possibly stale."""
    emulator.launch(xiso(rom_root / "Game.iso"), None)
    _write(data_dir / "hdd/eeprom.bin", b"B" * 256)
    monkeypatch.setattr(xbased, "_copy_file", lambda src, dst: False)

    report = emulator.save_and_exit(None)

    assert report["eeprom_saved"] is False
    assert report["sram_flushed"] is False


def test_an_eeprom_copied_back_is_reported(
    emulator: xbased.Xbased, rom_root: Path, data_dir: Path, spawned: list[tuple[list[str], dict[str, str]]]
) -> None:
    """A good copy-back reports `eeprom_saved` and leaves `sram_flushed` unset."""
    emulator.launch(xiso(rom_root / "Game.iso"), None)
    _write(data_dir / "hdd/eeprom.bin", b"B" * 256)

    report = emulator.save_and_exit(None)

    assert report["eeprom_saved"] is True
    assert report["sram_flushed"] is None


def test_no_eeprom_after_exit_is_reported_as_none(
    emulator: xbased.Xbased, rom_root: Path, spawned: list[tuple[list[str], dict[str, str]]]
) -> None:
    """With no EEPROM left by xbased there is nothing to copy, which is not a failure."""
    emulator.launch(xiso(rom_root / "Game.iso"), None)

    report = emulator.save_and_exit(None)

    assert report["eeprom_saved"] is None
    assert report["sram_flushed"] is None


def test_a_failed_copy_leaves_no_temp_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A copy that fails after the temp file is written removes it, so no dump ships it."""
    src = tmp_path / "eeprom.bin"
    src.write_bytes(b"E" * 256)
    dst = tmp_path / "console" / "eeprom.bin"

    def fail(a: Any, b: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(xbased.os, "replace", fail)

    assert xbased._copy_file(src, dst) is False
    assert list((tmp_path / "console").iterdir()) == []


def test_a_first_run_eeprom_is_shipped_in_the_next_dump(
    emulator: xbased.Xbased, rom_root: Path, data_dir: Path, spawned: list[tuple[list[str], dict[str, str]]]
) -> None:
    """With no EEPROM archived, the one xbased creates is copied out with a fresh mtime and dumped."""
    emulator.launch(xiso(rom_root / "Game.iso"), None)
    baseline = time.time()
    _write(data_dir / "hdd/eeprom.bin", b"C" * 256)
    os.utime(data_dir / "hdd/eeprom.bin", (1_000_000, 1_000_000))
    emulator.save_and_exit(None)

    report = saves.build_save_archive(
        emulator.save_root, emulator.save_subtrees, baseline, {"emulator": "xbased"}, emulator.save_file_kind
    )

    assert [f["path"] for f in report["files"]] == ["console/eeprom.bin"]


def test_launch_creates_the_save_folders(
    emulator: xbased.Xbased, rom_root: Path, data_dir: Path, spawned: list[tuple[list[str], dict[str, str]]]
) -> None:
    """UDATA, TDATA and console exist before xbased starts."""
    emulator.launch(xiso(rom_root / "Game.iso"), None)

    for sub in emulator.save_subtrees:
        assert (data_dir / sub).is_dir()


# -- xemu archives --


def _zip(members: dict[str, bytes], manifest: Optional[dict[str, Any]] = None) -> bytes:
    """Build a save archive with an optional manifest.

    Args:
        members: Member names mapped to bytes.
        manifest: The manifest, or None for an archive without one.

    Returns:
        The zip.
    """
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
        if manifest is not None:
            zf.writestr(saves.MANIFEST_NAME, json.dumps(manifest))
    return buf.getvalue()


def _restore(emulator: xbased.Xbased, content: bytes) -> dict[str, Any]:
    """Run the activate's restore steps: identity, clear, write.

    Args:
        emulator: The launcher.
        content: The archive.

    Returns:
        The restore report.
    """
    emulator.adopt_archive_identity(saves.archive_session_identity(content))
    view = saves.read_archive(content)
    plan = saves.plan_v1(view, emulator.save_root, emulator.restore_subtrees, ())
    assert plan.error is None, plan.error
    emulator.prepare_restore()
    report = saves.write_save_archive(
        content, emulator.save_root, saves.ArchivePlan(plan.names, plan.excluded_count, (), (), ())
    )
    assert report["error"] is None and report["failed"] == 0, report
    return report


_XEMU_MEMBERS = {
    "saves/UDATA/4D530064/TitleMeta.xbx": b"meta",
    "saves/UDATA/4D530064/000000000000/SaveMeta.xbx": b"save",
    "saves/TDATA/4D530064/settings.dat": b"tdata",
}
"""An xemu archive's members, rooted at its staging directory."""


@pytest.mark.parametrize(
    "manifest",
    [
        {"version": 1, "session": {"emulator": "xemu", "platform": "xbox"}, "files": []},
        None,
    ],
    ids=["by-manifest", "by-layout"],
)
def test_an_xemu_archive_is_moved_into_partition1(
    emulator: xbased.Xbased,
    rom_root: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    spawned: list[tuple[list[str], dict[str, str]]],
    manifest: Optional[dict[str, Any]],
) -> None:
    """An xemu archive, told by its manifest or by its `saves/` layout, lands in Partition1."""
    monkeypatch.setattr(xbased, "_reap_strays", lambda exclude=(): None)
    _restore(emulator, _zip(_XEMU_MEMBERS, manifest))

    emulator.launch(xiso(rom_root / "Game.iso"), None)

    p1 = data_dir / "hdd/Partition1"
    assert (p1 / "UDATA/4d530064/TitleMeta.xbx").read_bytes() == b"meta"
    assert (p1 / "UDATA/4d530064/000000000000/SaveMeta.xbx").read_bytes() == b"save"
    assert (p1 / "TDATA/4d530064/settings.dat").read_bytes() == b"tdata"
    assert [e.name for e in (p1 / "UDATA").iterdir()] == ["4d530064"]
    assert list((data_dir / "saves").iterdir()) == []


def test_a_failed_xemu_move_refuses_the_launch_and_keeps_the_saves(
    emulator: xbased.Xbased,
    rom_root: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    spawned: list[tuple[list[str], dict[str, str]]],
) -> None:
    """A save that cannot be moved stops the launch instead of being emptied with `saves/`."""
    monkeypatch.setattr(xbased, "_reap_strays", lambda exclude=(): None)
    _restore(emulator, _zip(_XEMU_MEMBERS, None))
    real_replace = os.replace

    def failing_replace(src: Any, dst: Any) -> None:
        if str(src).endswith("SaveMeta.xbx"):
            raise OSError(errno.EIO, "I/O error")
        real_replace(src, dst)

    monkeypatch.setattr(xbased.os, "replace", failing_replace)

    with pytest.raises(OSError, match="could not move every xemu save"):
        emulator.launch(xiso(rom_root / "Game.iso"), None)

    assert spawned == []
    assert (data_dir / "saves/UDATA/4D530064/000000000000/SaveMeta.xbx").read_bytes() == b"save"


def test_the_xemu_move_lowercases_title_folders_and_merges_both_cases(tmp_path: Path) -> None:
    """Upper and lower case folders of one title end up in one lower-case folder."""
    src = tmp_path / "saves/UDATA"
    dst = tmp_path / "hdd/Partition1/UDATA"
    for rel, data in {
        "4D530064/TitleMeta.xbx": b"archive-upper",
        "4d530064/000000000000/SaveMeta.xbx": b"archive-lower",
        "Notes/readme.txt": b"kept",
    }.items():
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        (src / rel).write_bytes(data)
    (dst / "4D530064").mkdir(parents=True)
    (dst / "4D530064/TitleMeta.xbx").write_bytes(b"old")
    (dst / "4D530064/TitleImage.xbx").write_bytes(b"image")

    moved = xbased._merge_titles(src, dst)

    assert moved == 3
    assert sorted(e.name for e in dst.iterdir()) == ["4d530064", "Notes"]
    title = dst / "4d530064"
    assert (title / "TitleMeta.xbx").read_bytes() == b"archive-upper"
    assert (title / "TitleImage.xbx").read_bytes() == b"image"
    assert (title / "000000000000/SaveMeta.xbx").read_bytes() == b"archive-lower"
    assert (dst / "Notes/readme.txt").read_bytes() == b"kept"


def test_the_first_exit_after_an_xemu_restore_dumps_the_whole_set(
    emulator: xbased.Xbased,
    rom_root: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    spawned: list[tuple[list[str], dict[str, str]]],
) -> None:
    """Every save file is restamped at exit, so the archive is whole rather than a delta over xemu's."""
    monkeypatch.setattr(xbased, "_reap_strays", lambda exclude=(): None)
    _restore(emulator, _zip(_XEMU_MEMBERS, {"version": 1, "session": {"emulator": "xemu"}, "files": []}))
    emulator.launch(xiso(rom_root / "Game.iso"), None)
    baseline = time.time()
    _write(data_dir / "hdd/eeprom.bin", bytes(256))

    report = emulator.save_and_exit(None)
    dump = saves.build_save_archive(
        emulator.save_root, emulator.save_subtrees, baseline, {"emulator": "xbased"}, emulator.save_file_kind
    )

    assert report["xemu_restore"] is True
    assert report["restamped"] == 4
    assert sorted(f["path"] for f in dump["files"]) == [
        "console/eeprom.bin",
        "hdd/Partition1/TDATA/4d530064/settings.dat",
        "hdd/Partition1/UDATA/4d530064/000000000000/SaveMeta.xbx",
        "hdd/Partition1/UDATA/4d530064/TitleMeta.xbx",
    ]


def test_an_xbased_archive_is_not_restamped(
    emulator: xbased.Xbased,
    rom_root: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    spawned: list[tuple[list[str], dict[str, str]]],
) -> None:
    """A native archive keeps the delta dump: untouched saves are not shipped again."""
    monkeypatch.setattr(xbased, "_reap_strays", lambda exclude=(): None)
    native = {
        "hdd/Partition1/UDATA/4d530064/save.bin": b"s",
        "console/eeprom.bin": bytes(256),
    }
    _restore(emulator, _zip(native, {"version": 1, "session": {"emulator": "xbased"}, "files": []}))
    emulator.launch(xiso(rom_root / "Game.iso"), None)
    baseline = time.time() + 5

    report = emulator.save_and_exit(None)
    dump = saves.build_save_archive(
        emulator.save_root, emulator.save_subtrees, baseline, {"emulator": "xbased"}, emulator.save_file_kind
    )

    assert report["xemu_restore"] is False
    assert report["restamped"] == 0
    assert (data_dir / "hdd/Partition1/UDATA/4d530064/save.bin").read_bytes() == b"s"
    assert dump["files"] == []


def test_a_session_with_no_archive_is_not_an_xemu_restore(
    emulator: xbased.Xbased, rom_root: Path, spawned: list[tuple[list[str], dict[str, str]]]
) -> None:
    """No archive, no adoption and no restamp."""
    emulator.adopt_archive_identity(None)
    emulator.launch(xiso(rom_root / "Game.iso"), None)

    assert emulator.save_and_exit(None)["xemu_restore"] is False


def test_the_xemu_landing_dir_is_never_dumped(emulator: xbased.Xbased) -> None:
    """`saves/` restores but is not a save subtree, so the dump cannot ship it."""
    assert "saves" not in emulator.save_subtrees
    assert "saves" in emulator.restore_subtrees


# -- Imports --


def test_an_import_lands_lowercase_under_partition1(
    emulator: xbased.Xbased, rom_root: Path, data_dir: Path
) -> None:
    """A `UDATA/<tid>/...` import goes under `hdd/Partition1/UDATA/<tid lower>/`."""
    disc = xiso(rom_root / "Game.iso", 0x4D530064)
    body = import_zip(
        {
            ".import/save/UDATA/4D530064/TitleMeta.xbx": b"meta",
            ".import/save/tdata/4d530064/dl/content.bin": b"dlc",
        }
    )

    result = preflight_import(emulator, body, rom_file=disc)
    restore_import(emulator, body, result)

    assert (data_dir / "hdd/Partition1/UDATA/4d530064/TitleMeta.xbx").read_bytes() == b"meta"
    assert (data_dir / "hdd/Partition1/TDATA/4d530064/dl/content.bin").read_bytes() == b"dlc"


def test_an_import_for_another_title_is_refused(emulator: xbased.Xbased, rom_root: Path) -> None:
    """Another game's save is an identity mismatch."""
    disc = xiso(rom_root / "Game.iso", 0x4D530064)
    body = import_zip({".import/save/UDATA/4D530017/TitleMeta.xbx": b"meta"})

    result = preflight_import(emulator, body, rom_file=disc)

    assert [r.reason for r in result.refusals] == ["identity_mismatch"]


def test_a_chd_session_takes_an_import_on_romms_title_id(emulator: xbased.Xbased, rom_root: Path) -> None:
    """A CHD gives no title id, so RomM's Xbox id scopes the import; the wipe covers every title."""
    disc = _chd(rom_root / "Game.chd")
    body = import_zip({".import/save/UDATA/4D530064/TitleMeta.xbx": b"meta"})

    result = preflight_import(
        emulator, body, rom_file=disc, rom=imports.RomRef(1, "Game", "xbox", title_id="4D530064")
    )

    assert result.refusals == ()
    assert [p.dest.as_posix() for p in result.placements] == ["hdd/Partition1/UDATA/4d530064/TitleMeta.xbx"]


def test_an_import_with_no_title_anywhere_is_refused(emulator: xbased.Xbased, rom_root: Path) -> None:
    """With neither the disc nor RomM naming the title, nothing is placed."""
    disc = _chd(rom_root / "Game.chd")
    body = import_zip({".import/save/UDATA/4D530064/TitleMeta.xbx": b"meta"})

    result = preflight_import(emulator, body, rom_file=disc)

    assert [r.reason for r in result.refusals] == ["identity_unknown"]


@pytest.mark.parametrize("rel", ["4D530064/TitleMeta.xbx", "E/UDATA/4D530064/a.bin", "UDATA/notahex/a.bin"])
def test_an_import_in_another_shape_is_refused(emulator: xbased.Xbased, rom_root: Path, rel: str) -> None:
    """Only `UDATA|TDATA/<title id>/...` at the top is taken."""
    disc = xiso(rom_root / "Game.iso", 0x4D530064)
    body = import_zip({f".import/save/{rel}": b"x"})

    result = preflight_import(emulator, body, rom_file=disc)

    assert [r.reason for r in result.refusals] == ["unrecognised_layout"]


def test_the_identity_source_reads_the_disc(emulator: xbased.Xbased) -> None:
    """The session id is read off the disc in `hex8`, with RomM's id read as an Xbox one."""
    source = emulator.identity_source()

    assert source is not None
    assert source.family == "hex8"
    assert source.romm_family == "xbox"
    assert source.rom_reader is xbased._rom_title_id


# -- Stop, and processes the broker does not own --


_FORKING_CHILD = textwrap.dedent(
    """
    import os, signal, sys
    pid_file = sys.argv[1]
    parent_ignores = sys.argv[2] == "1"
    if parent_ignores:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    child = os.fork()
    if child == 0:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        with open(pid_file + ".tmp", "w") as fh:
            fh.write(str(os.getpid()))
        os.replace(pid_file + ".tmp", pid_file)
        while True:
            signal.pause()
    while True:
        signal.pause()
    """
)
"""A stand-in xbased: it forks a native-core child that ignores SIGTERM, as a modal dialog makes it.

Both dispositions are set before the pid file appears, and both processes block
in `pause()` rather than timed sleeps, so the test does not race a slow runner.
"""


def _pid_alive(pid: int) -> bool:
    """Whether a pid is a live, non-zombie process.

    Args:
        pid: The process.

    Returns:
        True while it runs.
    """
    return xbased._process_group(pid) is not None


@pytest.mark.parametrize("parent_ignores", [False, True], ids=["child-only", "parent-and-child"])
def test_stop_leaves_no_process_in_the_group(
    emulator: xbased.Xbased, tmp_path: Path, pid_record: Path, parent_ignores: bool
) -> None:
    """A forked child that ignores SIGTERM is SIGKILLed with the group; nothing survives the stop."""
    pid_file = tmp_path / "child.pid"
    emulator.term_timeout = 0.5
    emulator._spawn(
        [sys.executable, "-c", _FORKING_CHILD, str(pid_file), "1" if parent_ignores else "0"],
        dict(os.environ),
    )
    leader = emulator._proc.pid
    deadline = time.monotonic() + 10
    while not pid_file.exists():
        assert time.monotonic() < deadline, "the fake xbased never forked"
        time.sleep(0.02)
    child = int(pid_file.read_text())
    assert set(xbased.group_members(leader)) == {leader, child}

    emulator.stop()

    assert xbased.group_members(leader) == []
    assert not _pid_alive(child)
    assert emulator._proc is None
    assert emulator._forced_exit is True
    assert not pid_record.exists()


def test_stop_after_the_parent_exited_still_ends_its_child(
    emulator: xbased.Xbased, tmp_path: Path, pid_record: Path
) -> None:
    """A native core left running by a parent that already exited is still stopped with the group."""
    pid_file = tmp_path / "child.pid"
    emulator.term_timeout = 0.5
    script = _FORKING_CHILD.rsplit("while True:", 1)[0] + "sys.exit(0)\n"
    emulator._spawn([sys.executable, "-c", script, str(pid_file), "0"], dict(os.environ))
    leader = emulator._proc.pid
    emulator._proc.wait(timeout=10)
    deadline = time.monotonic() + 10
    while not pid_file.exists():
        assert time.monotonic() < deadline, "the fake xbased never forked"
        time.sleep(0.02)
    child = int(pid_file.read_text())
    assert _pid_alive(child)

    emulator.stop()

    assert xbased.group_members(leader) == []
    assert not _pid_alive(child)
    assert emulator._proc is None
    assert emulator._forced_exit is True
    assert not pid_record.exists()


def test_a_clean_group_exit_is_not_forced(emulator: xbased.Xbased, pid_record: Path) -> None:
    """A process that leaves on SIGTERM is a clean stop."""
    emulator._spawn(["/usr/bin/sleep", "60"], dict(os.environ))
    leader = emulator._proc.pid

    emulator.stop()

    assert xbased.group_members(leader) == []
    assert emulator._forced_exit is False


def test_a_stray_is_matched_by_its_executable(monkeypatch: pytest.MonkeyPatch) -> None:
    """The wrapper, its native core and `sh AppRun` match; a tail naming the dir does not."""
    monkeypatch.setattr(xbased, "XBASED_BIN", "/opt/xbased/AppRun")
    argvs = {
        1: ["/opt/xbased/AppRun", "game.iso"],
        2: ["/opt/xbased/usr/bin/xbased", "game.iso"],
        3: ["/bin/sh", "/opt/xbased/AppRun", "game.iso"],
        4: ["tail", "-f", "/opt/xbased/xbased.log"],
        5: ["/opt/xbased-old/AppRun"],
        6: [],
    }
    monkeypatch.setattr(xbased, "_cmdline", lambda pid: argvs.get(pid, []))

    assert [pid for pid in argvs if xbased._is_xbased(pid)] == [1, 2, 3]


def test_a_bare_binary_name_never_matches_everything(monkeypatch: pytest.MonkeyPatch) -> None:
    """With `XBASED_BIN` a bare name there is no install dir to match by prefix."""
    monkeypatch.setattr(xbased, "XBASED_BIN", "xbased")
    monkeypatch.setattr(xbased, "_cmdline", lambda pid: ["/usr/bin/python3", "x"])

    assert xbased._install_dir() is None
    assert not xbased._is_xbased(1)


def test_a_symlinked_binary_matches_under_its_real_install_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`XBASED_BIN` as a symlink names the real dir, never the symlink's own dir."""
    install = tmp_path / "opt" / "xbased"
    (install / "usr/bin").mkdir(parents=True)
    (install / "AppRun").write_text("#!/bin/sh\n")
    bindir = tmp_path / "usr" / "bin"
    bindir.mkdir(parents=True)
    link = bindir / "xbased"
    link.symlink_to(install / "AppRun")
    (bindir / "bash").write_text("")
    monkeypatch.setattr(xbased, "XBASED_BIN", str(link))
    argvs = {
        1: [str(install / "usr/bin/xbased"), "game.iso"],
        2: [str(bindir / "bash")],
        3: ["/bin/sh", str(install / "AppRun")],
    }
    monkeypatch.setattr(xbased, "_cmdline", lambda pid: argvs.get(pid, []))
    monkeypatch.setattr(xbased, "_exe", lambda pid: None)

    assert xbased._install_dir() == str(install.resolve()) + "/"
    assert [pid for pid in argvs if xbased._is_xbased(pid)] == [1, 3]


def test_a_symlinked_binary_matches_on_the_real_executable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A process whose `/proc/<pid>/exe` lies in the real install dir matches."""
    install = tmp_path / "opt" / "xbased"
    install.mkdir(parents=True)
    (install / "AppRun").write_text("#!/bin/sh\n")
    link = tmp_path / "xbased"
    link.symlink_to(install / "AppRun")
    monkeypatch.setattr(xbased, "XBASED_BIN", str(link))
    monkeypatch.setattr(xbased, "_cmdline", lambda pid: ["xbased", "game.iso"])
    exes = {1: str(install.resolve() / "usr/bin/xbased"), 2: "/usr/bin/sleep"}
    monkeypatch.setattr(xbased, "_exe", lambda pid: exes.get(pid))

    assert xbased._is_xbased(1)
    assert not xbased._is_xbased(2)


@pytest.mark.parametrize(
    "binary",
    ["/usr/bin/xbased", "/usr/local/bin/xbased", "/bin/xbased", "/opt/xbased-bin", "/xbased"],
)
def test_a_binary_in_a_shared_dir_never_matches_its_neighbours(
    monkeypatch: pytest.MonkeyPatch, binary: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A binary in `/usr/bin` and the like matches itself only, never bash or sleep."""
    monkeypatch.setattr(xbased, "XBASED_BIN", binary)
    monkeypatch.setattr(xbased.os.path, "realpath", lambda p: p)
    xbased._warn_shared_install.cache_clear()
    argvs = {
        1: ["/usr/bin/bash"],
        2: ["/usr/bin/sleep", "60"],
        3: ["/bin/sh", "-c", "true"],
        4: [binary, "game.iso"],
    }
    exes = {1: "/usr/bin/bash", 2: "/usr/bin/sleep", 3: "/usr/bin/dash", 4: binary}
    monkeypatch.setattr(xbased, "_cmdline", lambda pid: argvs.get(pid, []))
    monkeypatch.setattr(xbased, "_exe", lambda pid: exes.get(pid))

    with caplog.at_level(logging.WARNING, logger=xbased.log.name):
        assert xbased._install_dir() is None
        assert [pid for pid in argvs if xbased._is_xbased(pid)] == [4]
    assert "shared directory" in caplog.text


def test_a_usr_bin_binary_reaps_nothing_on_this_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """`/usr/bin/xbased` never sweeps up the host's processes."""
    monkeypatch.setattr(xbased, "XBASED_BIN", "/usr/bin/xbased")

    assert xbased._stray_xbased_pids() == []


def test_a_real_stray_is_reaped(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A leftover process running the configured binary is stopped; the excluded one is not."""
    install = tmp_path / "opt" / "xbased"
    install.mkdir(parents=True)
    # Named "sleep" because multi-call coreutils (uutils on ubuntu-latest) refuse another argv[0].
    fake = install / "sleep"
    fake.symlink_to("/usr/bin/sleep")
    monkeypatch.setattr(xbased, "XBASED_BIN", str(fake))
    monkeypatch.setattr(xbased, "XBASED_STRAY_TERM_WAIT", 2.0)
    stray = subprocess.Popen([str(fake), "60"], start_new_session=True)
    kept = subprocess.Popen([str(fake), "61"], start_new_session=True)
    try:
        deadline = time.monotonic() + 10
        while not (xbased._is_xbased(stray.pid) and xbased._is_xbased(kept.pid)):
            assert time.monotonic() < deadline
            time.sleep(0.02)

        xbased._reap_strays(exclude=[kept.pid])

        assert stray.wait(timeout=5) == -signal.SIGTERM
        assert kept.poll() is None
    finally:
        for proc in (stray, kept):
            if proc.poll() is None:
                proc.kill()
                proc.wait()


def test_a_stray_that_ignores_sigterm_is_killed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A stray still running after the grace window is SIGKILLed through its pidfd."""
    install = tmp_path / "opt" / "xbased"
    install.mkdir(parents=True)
    fake = install / "python3"
    fake.symlink_to(os.path.realpath(sys.executable))
    monkeypatch.setattr(xbased, "XBASED_BIN", str(fake))
    monkeypatch.setattr(xbased, "XBASED_STRAY_TERM_WAIT", 0.3)
    ready = tmp_path / "ready"
    script = (
        "import signal, sys\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "open(sys.argv[1], 'w').close()\n"
        "while True:\n"
        "    signal.pause()\n"
    )
    stray = subprocess.Popen([str(fake), "-c", script, str(ready)], start_new_session=True)
    try:
        deadline = time.monotonic() + 10
        while not ready.exists():
            assert time.monotonic() < deadline, "the fake stray never started"
            time.sleep(0.02)

        xbased._reap_strays()

        assert stray.wait(timeout=5) == -signal.SIGKILL
    finally:
        if stray.poll() is None:
            stray.kill()
            stray.wait()


def test_a_pid_taken_by_another_process_is_never_signalled(monkeypatch: pytest.MonkeyPatch) -> None:
    """A pid whose start time changed after the match names another process and is left alone."""
    victim = subprocess.Popen(["/usr/bin/sleep", "60"], start_new_session=True)
    try:
        real = xbased._start_time(victim.pid)
        assert real is not None
        monkeypatch.setattr(xbased, "XBASED_STRAY_TERM_WAIT", 0.2)
        monkeypatch.setattr(xbased, "_stray_xbased_pids", lambda exclude=(): [victim.pid])
        monkeypatch.setattr(xbased, "_is_xbased", lambda pid: True)
        # The match sees an older process on this pid; by signal time it is the victim.
        starts = iter([real - 1])
        monkeypatch.setattr(xbased, "_start_time", lambda pid: next(starts, real))

        xbased._reap_strays()

        time.sleep(0.1)
        assert victim.poll() is None
    finally:
        victim.kill()
        victim.wait()


def test_the_start_time_reads_a_live_process_only() -> None:
    """A live pid has a start time; a reaped one has none."""
    proc = subprocess.Popen(["/usr/bin/sleep", "60"])
    pid = proc.pid
    assert xbased._start_time(pid) is not None
    proc.kill()
    proc.wait()

    assert xbased._start_time(pid) is None


def test_both_launchers_share_one_proc_walk() -> None:
    """The xbased and xemu launchers list `/proc` through the base helper, not copies of it."""
    from webstation_broker.emulators import xemu

    assert xbased._proc_pids is base._proc_pids
    assert xemu._proc_pids is base._proc_pids
    assert os.getpid() in base._proc_pids()


def test_every_hook_reaps_strays_first(
    emulator: xbased.Xbased, rom_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """prepare_restore, launch and save_and_exit all stop a stray before touching the disk."""
    calls: list[str] = []
    monkeypatch.setattr(xbased, "_reap_strays", lambda exclude=(): calls.append("reap"))
    monkeypatch.setattr(xbased.Xbased, "_spawn", lambda self, cmd, env: calls.append("spawn"))

    emulator.prepare_restore()
    emulator.launch(xiso(rom_root / "Game.iso"), None)
    emulator.save_and_exit(None)

    assert calls == ["reap", "reap", "spawn", "reap"]


def test_the_session_tag_and_pid_record_come_from_the_base_spawn(
    emulator: xbased.Xbased, pid_record: Path
) -> None:
    """The spawn records the pid like every launcher, so an orphan is reaped after a broker restart."""
    emulator._spawn(["/usr/bin/sleep", "60"], dict(os.environ))
    try:
        record = json.loads(pid_record.read_text())
        assert record["name"] == "xbased"
        assert record["term_timeout"] == emulator.term_timeout
    finally:
        emulator.stop()
    assert base.PID_FILE == pid_record
