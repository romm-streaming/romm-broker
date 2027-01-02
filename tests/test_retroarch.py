"""RetroArch's platform table: the map that decides which core a claim loads.

Also covers the core asset links, the per-launch config overlay, the resume
gate, and playlist-driven disc swapping.
"""

import dataclasses
import json
import logging
import os
import threading
import time
import zipfile
from collections.abc import Callable, Mapping
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Any, Optional, Union

import pytest
from fastapi.testclient import TestClient

from webstation_broker import imports, saves
from webstation_broker.emulators import REGISTRY, base, retroarch, retroarch_cores
from webstation_broker.emulators.base import Emulator, EmulatorNotInstalledError, EmulatorNotRunnableError

from .conftest import PREFIX, import_zip, preflight_import, restore_import
from .test_retroarch_cores import info_zip as info_zip_bytes


def test_the_table_is_the_one_on_disk() -> None:
    """PLATFORMS holds exactly the platforms listed in the JSON file on disk.

    The map used to be duplicated inline, and the copy silently shadowed the
    file, so every platform added to the file did nothing.
    """
    on_disk = json.loads(retroarch._PLATFORMS_FILE.read_text())

    assert set(retroarch.PLATFORMS) == set(on_disk)


_BASE = {"core": "snes9x", "library_name": "Snes9x", "save_ram": True, "extensions": (".sfc",)}


def test_platform_entry_rejects_unknown_keys() -> None:
    """A typo'd key would otherwise be silently ignored."""
    with pytest.raises(ValueError, match="unknown key"):
        retroarch._validate_entry("snes", {**_BASE, "save_rma": True}, alternate=False)


def test_alternate_needs_its_own_boolean_save_ram() -> None:
    """save_ram is never inherited from the default core."""
    with pytest.raises(ValueError, match="save_ram"):
        retroarch._validate_entry("snes", {"library_name": "bsnes"}, alternate=True)


def test_alternate_may_not_set_core_or_extensions() -> None:
    """An alternate's name is its key and its extensions are the platform's."""
    with pytest.raises(ValueError, match="unknown key"):
        retroarch._validate_entry(
            "snes", {"library_name": "bsnes", "save_ram": True, "extensions": [".sfc"]}, alternate=True
        )


def test_every_shipped_alternate_loaded_with_tuples() -> None:
    """List fields of alternates are tuples like the default's."""
    for info in retroarch.PLATFORMS.values():
        for alt in info.get("alternates", {}).values():
            assert not isinstance(alt.get("save_subtrees", ()), list)


@pytest.mark.parametrize("slug", ["psp", "nes", "gba", "n64", "snes", "genesis", "dc"])
def test_the_common_platforms_are_mapped(slug: str) -> None:
    """Each everyday platform maps to a core with a non-empty extension list."""
    info = retroarch._platform_info(slug)

    assert info is not None
    assert info["core"]
    assert info["extensions"]


def test_psp_boots_on_the_ppsspp_core() -> None:
    """The psp platform maps to the ppsspp core and accepts .iso and .cso."""
    info = retroarch._platform_info("psp")

    assert info["core"] == "ppsspp"
    assert ".iso" in info["extensions"] and ".cso" in info["extensions"]


def test_a_platform_slug_is_matched_case_insensitively() -> None:
    """A slug in any case resolves to the same platform info."""
    assert retroarch._platform_info("PSP") == retroarch._platform_info("psp")


def test_an_unmapped_platform_has_no_core() -> None:
    """An unmapped slug, or no slug at all, yields no platform info."""
    assert retroarch._platform_info("ps2") is None
    assert retroarch._platform_info(None) is None


@pytest.mark.parametrize(
    ("slug", "core", "savestate"),
    [
        ("philips-cd-i", "same_cdi", False),
        ("ti-83", "numero", True),
    ],
)
def test_a_bios_core_platform_keeps_no_srm_and_states_only_where_the_core_has_them(
    slug: str, core: str, savestate: bool
) -> None:
    """CD-i and TI-83 boot their core, take no `.srm`, and claim states only where the core serializes.

    SAME CDi keeps its saves in per-game NVRAM files and Numero in a calculator
    image under the save dir, so neither exposes `RETRO_MEMORY_SAVE_RAM`.
    SAME CDi's core-info says `savestate = "false"`, so asking it for an exit
    state would only wait out the confirm timeout.

    Args:
        slug: The RomM platform slug.
        core: The libretro core it boots.
        savestate: Whether the core serializes.
    """
    emu = _on(slug)

    assert retroarch._platform_info(slug)["core"] == core
    assert retroarch._platform_info(slug)["save_ram"] is False
    assert emu.supports_states is savestate


def test_cd_i_offers_only_the_images_same_cdi_loads() -> None:
    """A bare `.bin` is not a SAME CDi extension, so it never wins over the `.cue` beside it."""
    assert ".bin" not in retroarch._platform_info("philips-cd-i")["extensions"]


@pytest.mark.parametrize(
    ("slug", "names", "winner"),
    [
        ("philips-cd-i", ("Game.cue", "Game.bin"), "Game.cue"),
        # VICE attaches a `.20` given directly as that one part alone; only from a
        # playlist does it look for the `$A000` half beside it.
        ("vic-20", ("Game (USA).m3u", "Game (USA) $2000.20", "Game (USA) $A000.a0"), "Game (USA).m3u"),
    ],
)
def test_a_folder_boots_its_cue_or_playlist_over_the_parts_beside_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, slug: str, names: tuple[str, ...], winner: str
) -> None:
    """A CD-i `.cue` or a split VIC-20 cart's `.m3u` is picked over the files it points at.

    Args:
        monkeypatch: Pytest's attribute patcher.
        tmp_path: Holds the ROM folder, and stands in for `ROM_ROOT`.
        slug: The RomM platform slug.
        names: The files in the ROM folder.
        winner: The file that must be picked.
    """
    monkeypatch.setattr(retroarch, "ROM_ROOT", tmp_path)
    for name in names:
        (tmp_path / name).touch()
    extensions = retroarch._platform_info(slug)["extensions"]

    picked = retroarch._pick_rom_file(tmp_path.iterdir(), tmp_path, extensions)

    assert picked == (tmp_path / winner).resolve()


@pytest.mark.parametrize(
    "slug", ["philips-cd-i", "ti-83", "sega-pico", "c-plus-4", "vic-20", "commodore-cdtv"]
)
def test_a_platform_nobody_has_booted_yet_ships_flagged_untested(slug: str) -> None:
    """Platforms nobody has booted carry the `untested` flag until a tester confirms them (#61).

    Args:
        slug: The RomM platform slug.
    """
    assert retroarch._platform_info(slug)["untested"] is True


@pytest.mark.parametrize("value", ["true", 1, None])
def test_a_platform_with_a_non_boolean_untested_fails_the_load(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, value: Any
) -> None:
    """An `untested` spelled as anything but a bool stops the table loading.

    Args:
        monkeypatch: Pytest's attribute patcher.
        tmp_path: The per-test temporary directory.
        value: The `untested` value.
    """
    table = tmp_path / "platforms.json"
    info = {"core": "snes9x", "library_name": "Snes9x", "save_ram": True, "extensions": [".sfc"]}
    info["untested"] = value
    table.write_text(json.dumps({"snes": info}))
    monkeypatch.setattr(retroarch, "_PLATFORMS_FILE", table)

    with pytest.raises(ValueError, match="platforms.json: snes needs a true or false untested"):
        retroarch._load_platforms()


def test_an_alternate_may_not_claim_the_platform_untested() -> None:
    """`untested` describes the platform's default core, so an alternate carrying it is rejected."""
    with pytest.raises(ValueError, match="unknown key"):
        retroarch._validate_entry(
            "snes/bsnes", {"library_name": "bsnes", "save_ram": True, "untested": True}, alternate=True
        )


@pytest.mark.parametrize("slug", ["mac", "fm-towns"])
def test_a_platform_whose_core_is_unsafe_or_unbootable_stays_unmapped(slug: str) -> None:
    """Mac and FM Towns stay out of the table until their cores can run safely (#104).

    minivmac opens the disk image read-write and writes game saves into it, with
    no core option to redirect them, so it would write into the ROM library. The
    MAME core only loads `.cmd` and archives, so an FM Towns disc boots to black
    until the broker writes a `.cmd` for it.

    Args:
        slug: The RomM platform slug.
    """
    assert retroarch._platform_info(slug) is None


def test_psp_declares_where_the_core_finds_its_assets() -> None:
    """The psp platform points the PPSSPP asset link straight at the assets tree.

    The ppsspp core will not boot without PPSSPP's own asset tree, which the
    buildbot .so does not carry. It reads the files straight out of PPSSPP/, so
    linking the tree one level deeper hides them from it.
    """
    assets = retroarch._platform_info("psp")["assets"]

    assert assets["PPSSPP"].endswith("/assets")


class TestCoreAssets:
    """Linking a core's asset tree into RetroArch's system directory."""

    def test_a_declared_source_is_linked_into_the_system_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A declared asset source is symlinked at its path under the system dir."""
        source = tmp_path / "share" / "ppsspp" / "assets"
        source.mkdir(parents=True)
        (source / "ppge_atlas.zim").write_bytes(b"atlas")
        system = tmp_path / "system"
        monkeypatch.setattr(retroarch, "SYSTEM_DIR", system)

        retroarch._ensure_core_assets({"PPSSPP/assets": str(source)})

        linked = system / "PPSSPP" / "assets"
        assert linked.is_symlink()
        assert (linked / "ppge_atlas.zim").read_bytes() == b"atlas"

    def test_linking_twice_is_a_no_op(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Linking the same source twice leaves one link pointing at it."""
        source = tmp_path / "assets"
        source.mkdir()
        system = tmp_path / "system"
        monkeypatch.setattr(retroarch, "SYSTEM_DIR", system)
        assets = {"PPSSPP/assets": str(source)}

        retroarch._ensure_core_assets(assets)
        retroarch._ensure_core_assets(assets)

        assert (system / "PPSSPP" / "assets").readlink() == source

    def test_a_stale_link_is_repointed(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A link left over from another source is repointed at the new one."""
        old = tmp_path / "old"
        old.mkdir()
        new = tmp_path / "new"
        new.mkdir()
        system = tmp_path / "system"
        monkeypatch.setattr(retroarch, "SYSTEM_DIR", system)

        retroarch._ensure_core_assets({"PPSSPP/assets": str(old)})
        retroarch._ensure_core_assets({"PPSSPP/assets": str(new)})

        assert (system / "PPSSPP" / "assets").readlink() == new

    def test_a_real_directory_already_there_is_left_alone(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A real directory already at the link path is not replaced.

        A user who installed the assets by hand keeps them.
        """
        source = tmp_path / "assets"
        source.mkdir()
        system = tmp_path / "system"
        theirs = system / "PPSSPP" / "assets"
        theirs.mkdir(parents=True)
        (theirs / "theirs.zim").write_bytes(b"mine")
        monkeypatch.setattr(retroarch, "SYSTEM_DIR", system)

        retroarch._ensure_core_assets({"PPSSPP/assets": str(source)})

        assert not theirs.is_symlink()
        assert (theirs / "theirs.zim").exists()

    def test_a_missing_source_does_not_raise(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A source that does not exist is skipped without raising.

        The core's own complaint about the missing asset is the better error.
        """
        system = tmp_path / "system"
        monkeypatch.setattr(retroarch, "SYSTEM_DIR", system)

        retroarch._ensure_core_assets({"PPSSPP/assets": str(tmp_path / "nope")})

        assert not (system / "PPSSPP" / "assets").exists()

    def test_a_platform_with_no_assets_touches_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An empty asset map does not even create the system directory."""
        system = tmp_path / "system"
        monkeypatch.setattr(retroarch, "SYSTEM_DIR", system)

        retroarch._ensure_core_assets({})

        assert not system.exists()


@pytest.mark.parametrize(
    ("slug", "option", "value"),
    [
        ("amiga", "puae_floppy_write_redirect", "enabled"),
        ("dc", "flycast_per_content_vmus", "All VMUs"),
    ],
)
def test_a_platform_whose_core_writes_saves_into_the_content_disk_pins_it_off(
    slug: str, option: str, value: str
) -> None:
    """PUAE and Flycast are pinned off writing saves into the mounted content.

    Each of these cores defaults to writing a game's save into its own disk
    image or VMU file outside SAVE_DIR, so the save archive never captures it
    and a writable ROM library mount gets its files modified underneath it.
    """
    info = retroarch._platform_info(slug)

    assert info["core_options"][option] == value


def test_commodore_cdtv_runs_on_puae_pinned_to_the_cdtv_model() -> None:
    """PUAE is pinned to CDTV, as its automatic model boots any path lacking an uppercase "CDTV" as a CD32."""
    info = retroarch._platform_info("commodore-cdtv")

    assert info is not None
    assert info["core"] == "puae"
    assert info["core_options"]["puae_model"] == "CDTV"


@pytest.mark.parametrize(
    ("slug", "option", "value"),
    [
        ("c64", "vice_floppy_write_protection", "enabled"),
        ("c64", "vice_easyflash_write_protection", "enabled"),
        ("c-plus-4", "vice_floppy_write_protection", "enabled"),
        ("vic-20", "vice_floppy_write_protection", "enabled"),
        ("atari-st", "hatari_floppy_write_protection", "on"),
    ],
)
def test_vice_and_hatari_seed_write_protection_instead_of_pinning_it(
    slug: str, option: str, value: str
) -> None:
    """VICE and Hatari seed write protection on rather than pinning it every launch.

    Neither core has a write-redirect option like PUAE's, only a write-protect
    toggle, so hard-pinning it on would permanently block a player who wants
    in-game floppy/cartridge saves back. Seeding it protects the ROM library
    by default on the first launch, and leaves a later change the player
    makes from RetroArch's own Quick Menu alone after that.
    """
    info = retroarch._platform_info(slug)

    assert info["core_option_seeds"][option] == value
    assert option not in info.get("core_options", {})


def test_dosbox_pure_seeds_direct_mouse_input() -> None:
    """DOSBox Pure seeds its mouse to "direct" rather than the grabbed virtual mouse.

    The virtual mouse only moves while RetroArch grabs the pointer, and under
    the stream's Xwayland that grab becomes a Wayland pointer lock, which drops
    the absolute moves selkies sends outside Gaming Mode. "direct" follows the
    cursor position, so no grab is needed. It is a seed, not a pin, so a player
    who prefers the virtual mouse can switch back.
    """
    info = retroarch._platform_info("dos")

    assert info["core_option_seeds"]["dosbox_pure_mouse_input"] == "direct"
    assert "dosbox_pure_mouse_input" not in info.get("core_options", {})


def test_neocd_links_its_shared_backup_ram_into_the_save_archive() -> None:
    """NeoCD's core-wide backup RAM is linked into SAVE_DIR/NeoCD, not left shared under SYSTEM_DIR.

    The core loads and saves `neocd.srm` before its `neocd_per_content_saves`
    option takes effect, so a game with no save of its own sees whatever the
    last NeoCD game left there unless this path is brought under the archive.
    """
    info = retroarch._platform_info("neo-geo-cd")

    assert info["save_links"] == {"neocd/neocd.srm": "NeoCD/neocd.srm"}


class TestSaveLinks:
    """Linking a core's fixed-path save file into the per-game save archive.

    Some cores write a save outside every `save_subtree` at a path that never
    changes between games (NeoCD's backup RAM, for one), so the archive never
    captures it and every game after the first sees the last game's save. A
    symlink from that fixed path back into `SAVE_DIR` puts the file under the
    existing clear-then-restore-then-dump cycle, which isolates anything
    living under `SAVE_DIR` per game regardless of filename.
    """

    def test_a_declared_link_points_the_system_path_at_the_save_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The declared source under SYSTEM_DIR is symlinked at the SAVE_DIR destination."""
        system = tmp_path / "system"
        save = tmp_path / "saves"
        monkeypatch.setattr(retroarch, "SYSTEM_DIR", system)
        monkeypatch.setattr(retroarch, "SAVE_DIR", save)

        retroarch._ensure_save_links({"neocd/neocd.srm": "NeoCD/neocd.srm"})

        link = system / "neocd" / "neocd.srm"
        assert link.is_symlink()
        assert link.resolve() == (save / "NeoCD" / "neocd.srm").resolve()

    def test_the_link_lets_a_write_land_under_save_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A write through the linked source path lands under SAVE_DIR, where the archive sees it."""
        system = tmp_path / "system"
        save = tmp_path / "saves"
        monkeypatch.setattr(retroarch, "SYSTEM_DIR", system)
        monkeypatch.setattr(retroarch, "SAVE_DIR", save)

        retroarch._ensure_save_links({"neocd/neocd.srm": "NeoCD/neocd.srm"})
        (system / "neocd" / "neocd.srm").write_bytes(b"backup ram")

        assert (save / "NeoCD" / "neocd.srm").read_bytes() == b"backup ram"

    def test_linking_twice_is_a_no_op(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Linking the same map twice leaves one link pointing at the same destination."""
        system = tmp_path / "system"
        save = tmp_path / "saves"
        monkeypatch.setattr(retroarch, "SYSTEM_DIR", system)
        monkeypatch.setattr(retroarch, "SAVE_DIR", save)
        links = {"neocd/neocd.srm": "NeoCD/neocd.srm"}

        retroarch._ensure_save_links(links)
        retroarch._ensure_save_links(links)

        link = system / "neocd" / "neocd.srm"
        assert link.resolve() == (save / "NeoCD" / "neocd.srm").resolve()

    def test_a_stale_link_is_repointed(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A link left pointing at an old destination is repointed at the current one."""
        system = tmp_path / "system"
        save = tmp_path / "saves"
        monkeypatch.setattr(retroarch, "SYSTEM_DIR", system)
        monkeypatch.setattr(retroarch, "SAVE_DIR", save)
        (system / "neocd").mkdir(parents=True)
        (system / "neocd" / "neocd.srm").symlink_to(tmp_path / "elsewhere.srm")

        retroarch._ensure_save_links({"neocd/neocd.srm": "NeoCD/neocd.srm"})

        link = system / "neocd" / "neocd.srm"
        assert link.resolve() == (save / "NeoCD" / "neocd.srm").resolve()

    def test_a_real_file_already_there_is_left_alone(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A real file already at the source path is not replaced or deleted."""
        system = tmp_path / "system"
        save = tmp_path / "saves"
        monkeypatch.setattr(retroarch, "SYSTEM_DIR", system)
        monkeypatch.setattr(retroarch, "SAVE_DIR", save)
        (system / "neocd").mkdir(parents=True)
        theirs = system / "neocd" / "neocd.srm"
        theirs.write_bytes(b"already here")

        retroarch._ensure_save_links({"neocd/neocd.srm": "NeoCD/neocd.srm"})

        assert not theirs.is_symlink()
        assert theirs.read_bytes() == b"already here"

    def test_an_empty_map_touches_nothing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """An empty save_links map does not even create the system directory."""
        system = tmp_path / "system"
        save = tmp_path / "saves"
        monkeypatch.setattr(retroarch, "SYSTEM_DIR", system)
        monkeypatch.setattr(retroarch, "SAVE_DIR", save)

        retroarch._ensure_save_links({})

        assert not system.exists()


class TestBrokerConfig:
    """The per-launch overlay written on top of the user's own retroarch.cfg."""

    @pytest.fixture(autouse=True)
    def _dirs(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Point the RetroArch data, state, and save directories and the overlay at tmp_path.

        Args:
            tmp_path: The per-test temporary directory.
            monkeypatch: The pytest monkeypatch fixture.
        """
        monkeypatch.setattr(retroarch, "RA_DATA_DIR", tmp_path)
        monkeypatch.setattr(retroarch, "STATE_DIR", tmp_path / "states")
        monkeypatch.setattr(retroarch, "SAVE_DIR", tmp_path / "saves")
        monkeypatch.setattr(retroarch, "BROKER_CFG", tmp_path / "broker.cfg")
        monkeypatch.setattr(retroarch, "CORE_OPTIONS_CFG", tmp_path / "broker-core-options.cfg")
        monkeypatch.setattr(retroarch, "RA_CONFIG_PATH", tmp_path / "retroarch.cfg")

    def test_the_joypad_driver_is_pinned_off_udev(self) -> None:
        """The overlay pins the joypad driver to linuxraw by default.

        The Selkies pads all look like one device to udev, so it registers
        none of them; linuxraw opens the js nodes the interposer hooks.
        """
        cfg = retroarch._write_broker_cfg().read_text()

        assert 'input_joypad_driver = "linuxraw"' in cfg

    def test_an_empty_driver_leaves_the_user_config_alone(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An empty JOYPAD_DRIVER writes no joypad driver key into the overlay."""
        monkeypatch.setattr(retroarch, "JOYPAD_DRIVER", "")

        assert "input_joypad_driver" not in retroarch._write_broker_cfg().read_text()

    def test_the_driver_is_overridable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A configured JOYPAD_DRIVER is written into the overlay verbatim."""
        monkeypatch.setattr(retroarch, "JOYPAD_DRIVER", "sdl2")

        assert 'input_joypad_driver = "sdl2"' in retroarch._write_broker_cfg().read_text()

    def test_the_stdin_channel_and_save_dirs_are_still_there(self) -> None:
        """The overlay enables the stdin command channel and names the state and save dirs.

        The overlay is what makes the session controllable at all.
        """
        cfg = retroarch._write_broker_cfg().read_text()

        assert 'stdin_cmd_enable = "true"' in cfg
        assert f'savestate_directory = "{retroarch.STATE_DIR}"' in cfg
        assert f'savefile_directory = "{retroarch.SAVE_DIR}"' in cfg

    @pytest.mark.parametrize(
        ("key", "value"),
        [
            ("sort_savefiles_enable", "true"),
            ("sort_savestates_enable", "true"),
            ("sort_savefiles_by_content_enable", "false"),
            ("sort_savestates_by_content_enable", "false"),
            ("savefiles_in_content_dir", "false"),
            ("savestates_in_content_dir", "false"),
        ],
    )
    def test_the_save_dir_layout_is_pinned_to_retroarch_s_defaults(self, key: str, value: str) -> None:
        """The overlay states RetroArch's shipped sort settings, so a user config cannot move saves.

        SRAM then loads from `saves/<library_name>/<content>.srm`, where every
        archive already holds it and where an imported `.srm` is placed.

        Args:
            key: The retroarch.cfg key.
            value: RetroArch 1.22.2's shipped default for it.
        """
        cfg = retroarch._write_broker_cfg().read_text()

        assert f'{key} = "{value}"' in cfg

    def test_the_system_dir_is_stated_in_the_overlay(self) -> None:
        """The overlay names the system directory the broker fills.

        Nothing on RetroArch's command line names it, so without this key the
        firmware and the linked core assets would land in the broker's
        directory while the cores kept looking in RetroArch's own.
        """
        cfg = retroarch._write_broker_cfg().read_text()

        assert f'system_directory = "{retroarch.SYSTEM_DIR}"' in cfg

    @pytest.mark.parametrize("key", ["libretro_info_path", "libretro_directory"])
    def test_the_core_dirs_are_pinned_to_the_cores_dir(self, key: str) -> None:
        """RetroArch finds the launched core and its .info where the broker put them.

        Probed on RetroArch 1.22.2: with the user's libretro_info_path on an
        empty dir, GET_STATUS segfaulted 2 of 2 runs, and replied PLAYING 2 of
        2 with libretro_info_path appended. With only that key appended and the
        user's libretro_directory elsewhere, as under RETROARCH_CORES_DIR, it
        still segfaulted 2 of 2; appending libretro_directory too gave PLAYING
        2 of 2.

        Args:
            key: The retroarch.cfg key.
        """
        cfg = retroarch._write_broker_cfg().read_text()

        assert f'{key} = "{retroarch.CORES_DIR}"' in cfg

    def test_retroarch_own_thumbnails_are_off(self) -> None:
        """The overlay turns RetroArch's save thumbnail off; the broker captures the frame itself."""
        cfg = retroarch._write_broker_cfg().read_text()

        assert 'savestate_thumbnail_enable = "false"' in cfg

    def test_a_clean_quit_does_not_write_the_overlay_into_the_user_config(self) -> None:
        """The overlay turns `config_save_on_exit` off.

        RetroArch defaults it on, and a clean `QUIT` then saves the merged
        config, every key of this overlay included, over the user's own
        `retroarch.cfg`.
        """
        cfg = retroarch._write_broker_cfg().read_text()

        assert 'config_save_on_exit = "false"' in cfg

    def test_the_qt_desktop_menu_is_off(self) -> None:
        """The overlay turns `desktop_menu_enable` off.

        The image's `/etc/retroarch.cfg` turns it on, and in RetroArch 1.22.2
        Qt6 builds that starts the Qt UI, whose settings dialog segfaults at
        launch (exit -11).
        """
        cfg = retroarch._write_broker_cfg().read_text()

        assert 'desktop_menu_enable = "false"' in cfg

    @pytest.mark.parametrize(
        "key",
        [
            "menu_show_configurations",
            "quick_menu_show_save_core_overrides",
            "quick_menu_show_save_game_overrides",
            "quick_menu_show_save_content_dir_overrides",
            "quick_menu_show_close_content",
            "menu_show_load_content",
            "menu_show_load_core",
            "content_show_history",
            "content_show_playlists",
            "content_show_explore",
            "menu_show_load_disc",
            "menu_show_dump_disc",
            "menu_show_restart_retroarch",
            "menu_show_quit_retroarch",
            "settings_show_configuration",
            "settings_show_directory",
            "settings_show_saving",
            "settings_show_user_interface",
            "quick_menu_show_add_to_favorites",
            "content_show_favorites",
            "menu_show_online_updater",
            "menu_show_core_updater",
        ],
    )
    def test_menu_entries_that_write_config_or_swap_content_are_hidden(self, key: str) -> None:
        """The menu the room opens cannot rewrite the user's config or end the session's game.

        Args:
            key: The menu visibility key.
        """
        cfg = retroarch._write_broker_cfg().read_text()

        assert f'{key} = "false"' in cfg

    @pytest.mark.parametrize("user_line", [None, "", 'input_menu_toggle_gamepad_combo = "0"\n'])
    def test_pads_get_l3_r3_when_the_user_set_no_combo(
        self, tmp_path: Path, user_line: Optional[str]
    ) -> None:
        """No combo in the user's config, or combo 0, gets the L3+R3 default.

        Args:
            tmp_path: Where the user's retroarch.cfg is written.
            user_line: The user's config, or None for no file at all.
        """
        if user_line is not None:
            (tmp_path / "retroarch.cfg").write_text(user_line)

        cfg = retroarch._write_broker_cfg().read_text()

        assert 'input_menu_toggle_gamepad_combo = "2"' in cfg

    def test_a_user_s_own_combo_is_left_alone(self, tmp_path: Path) -> None:
        """An appended key outranks the user's, so writing one would silently replace theirs."""
        (tmp_path / "retroarch.cfg").write_text('input_menu_toggle_gamepad_combo = "4"\n')

        cfg = retroarch._write_broker_cfg().read_text()

        assert "input_menu_toggle_gamepad_combo" not in cfg

    def test_the_default_combo_is_configurable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """`RETROARCH_MENU_COMBO` picks another entry of RetroArch's combo list."""
        monkeypatch.setattr(retroarch, "MENU_COMBO", 7)

        cfg = retroarch._write_broker_cfg().read_text()

        assert 'input_menu_toggle_gamepad_combo = "7"' in cfg

    def test_the_default_combo_can_be_turned_off(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """`RETROARCH_MENU_COMBO=0` writes no combo, for a game that binds both stick clicks."""
        monkeypatch.setattr(retroarch, "MENU_COMBO", 0)

        cfg = retroarch._write_broker_cfg().read_text()

        assert "input_menu_toggle_gamepad_combo" not in cfg

    def test_the_broker_s_core_options_file_always_wins(self) -> None:
        """The overlay always points at the broker's core options file and forces it to apply.

        `core_options_path` alone is not enough: RetroArch prefers a
        pre-existing per-game or per-core options file over it unless
        `game_specific_options` is off and `global_core_options` is on. All
        three are stated so a stale options file on disk cannot silently
        shadow a platform's pinned options.
        """
        cfg = retroarch._write_broker_cfg().read_text()

        assert f'core_options_path = "{retroarch.CORE_OPTIONS_CFG}"' in cfg
        assert 'global_core_options = "true"' in cfg
        assert 'game_specific_options = "false"' in cfg


_PACING_LINES = (
    'video_vsync = "false"',
    'vrr_runloop_enable = "true"',
    'audio_sync = "true"',
    'video_refresh_rate = "60"',
    'video_frame_delay_auto = "false"',
)
"""The exact stream pacing lines broker.cfg carries unless opted out."""


class TestStreamPacing:
    """The stream pacing keys pinned in broker.cfg, and the `RETROARCH_STREAM_PACING` opt-out."""

    @pytest.fixture(autouse=True)
    def _dirs(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Point the overlay and the user's config at tmp_path, with pacing at its default.

        Args:
            tmp_path: The per-test temporary directory.
            monkeypatch: The pytest monkeypatch fixture.
        """
        monkeypatch.setattr(retroarch, "RA_DATA_DIR", tmp_path)
        monkeypatch.setattr(retroarch, "STATE_DIR", tmp_path / "states")
        monkeypatch.setattr(retroarch, "SAVE_DIR", tmp_path / "saves")
        monkeypatch.setattr(retroarch, "BROKER_CFG", tmp_path / "broker.cfg")
        monkeypatch.setattr(retroarch, "CORE_OPTIONS_CFG", tmp_path / "broker-core-options.cfg")
        monkeypatch.setattr(retroarch, "RA_CONFIG_PATH", tmp_path / "retroarch.cfg")
        monkeypatch.setattr(retroarch, "STREAM_PACING", True)

    def test_the_pacing_keys_are_pinned_by_default(self) -> None:
        """With pacing on, broker.cfg carries all five pacing lines verbatim."""
        lines = retroarch._write_broker_cfg().read_text().splitlines()

        for line in _PACING_LINES:
            assert line in lines

    def test_opting_out_drops_only_the_pacing_keys(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """`RETROARCH_STREAM_PACING=0` writes none of the keys and leaves the rest as it was.

        Args:
            monkeypatch: The pytest monkeypatch fixture.
        """
        default = retroarch._write_broker_cfg().read_text().splitlines()
        monkeypatch.setattr(retroarch, "STREAM_PACING", False)

        cfg = retroarch._write_broker_cfg().read_text()

        for line in _PACING_LINES:
            assert line.split(" = ")[0] not in cfg
        assert cfg.splitlines() == [line for line in default if line not in _PACING_LINES]

    @pytest.mark.parametrize(("value", "enabled"), [("1", True), ("", True), ("yes", True), (" 0 ", False)])
    def test_only_zero_opts_out(self, monkeypatch: pytest.MonkeyPatch, value: str, enabled: bool) -> None:
        """Only `0` turns the keys off; `1`, empty and anything else keep them.

        Args:
            monkeypatch: The pytest monkeypatch fixture.
            value: The `RETROARCH_STREAM_PACING` value.
            enabled: Whether the keys should stay on.
        """
        monkeypatch.setenv("RETROARCH_STREAM_PACING", value)

        assert retroarch._read_stream_pacing() is enabled

    def test_unset_keeps_them_on(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """With `RETROARCH_STREAM_PACING` unset the keys are on.

        Args:
            monkeypatch: The pytest monkeypatch fixture.
        """
        monkeypatch.delenv("RETROARCH_STREAM_PACING", raising=False)

        assert retroarch._read_stream_pacing() is True

    def test_a_conflicting_user_config_does_not_suppress_the_keys(self, tmp_path: Path) -> None:
        """The keys are written even when the user's config sets them, unlike the gap-only combo.

        The user's file is only read, never written.

        Args:
            tmp_path: Where the user's retroarch.cfg is written.
        """
        user = tmp_path / "retroarch.cfg"
        user.write_text(
            'video_vsync = "true"\n'
            'vrr_runloop_enable = "false"\n'
            'audio_sync = "false"\n'
            'video_refresh_rate = "30"\n'
            'video_frame_delay_auto = "true"\n'
        )
        before = user.read_bytes()

        lines = retroarch._write_broker_cfg().read_text().splitlines()

        for line in _PACING_LINES:
            assert line in lines
        assert user.read_bytes() == before


def _write_launch_core_options(platform: str) -> Path:
    """Write a platform's core options through `_pin_core_options`, as `Retroarch.launch` does.

    Args:
        platform: The RomM platform slug.

    Returns:
        The written options file, `CORE_OPTIONS_CFG`.
    """
    emulator = retroarch.Retroarch()
    emulator.platform = platform
    info = emulator._profile()
    assert info is not None
    return retroarch._pin_core_options(info)


class TestCoreOptions:
    """The per-launch core options file a platform's `core_options` pins into."""

    @pytest.fixture(autouse=True)
    def _dirs(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Point the RetroArch data directory and the core options file at tmp_path.

        Args:
            tmp_path: The per-test temporary directory.
            monkeypatch: The pytest monkeypatch fixture.
        """
        monkeypatch.setattr(retroarch, "RA_DATA_DIR", tmp_path)
        monkeypatch.setattr(retroarch, "CORE_OPTIONS_CFG", tmp_path / "broker-core-options.cfg")

    def test_declared_options_are_written_as_key_value_lines(self) -> None:
        """Each declared option is written verbatim as `key = "value"`."""
        path = retroarch._write_core_options({"hatari_floppy_write_protection": "on"})

        assert 'hatari_floppy_write_protection = "on"' in path.read_text()

    def test_the_written_file_is_core_options_cfg(self) -> None:
        """The function writes, and returns, CORE_OPTIONS_CFG."""
        path = retroarch._write_core_options({})

        assert path == retroarch.CORE_OPTIONS_CFG
        assert path.exists()

    def test_an_empty_map_still_writes_the_file(self) -> None:
        """An empty options map still writes the file RetroArch is pointed at.

        `game_specific_options` is forced off for every platform, so RetroArch
        expects this file to exist even when a platform pins nothing.
        """
        path = retroarch._write_core_options({})

        assert path.read_text() == ""

    def test_a_second_write_replaces_the_first(self) -> None:
        """Writing again with a different map drops the previous run's options."""
        retroarch._write_core_options({"hatari_floppy_write_protection": "on"})

        path = retroarch._write_core_options({"vice_floppy_write_protection": "enabled"})

        cfg = path.read_text()
        assert "vice_floppy_write_protection" in cfg
        assert "hatari_floppy_write_protection" not in cfg

    def test_a_cd32_launch_after_a_cdtv_launch_drops_the_cdtv_model(self) -> None:
        """CD32 boots on PUAE's automatic model even straight after a CDTV session.

        Both platforms share PUAE and the one options file; the CDTV pin must
        not survive into the next launch, or every CD32 disc boots as a CDTV.
        """
        _write_launch_core_options("commodore-cdtv")

        path = _write_launch_core_options("amiga-cd32")

        assert "puae_model" not in path.read_text()

    def test_a_player_value_survives_a_launch_of_its_own_platform(self) -> None:
        """A melonDS DS option the player set in the Quick Menu is still there after an nds launch."""
        retroarch.CORE_OPTIONS_CFG.write_text('melonds_console_mode = "dsi"\n')

        path = _write_launch_core_options("nds")

        assert 'melonds_console_mode = "dsi"' in path.read_text()

    def test_a_launch_with_no_options_file_creates_it_with_the_seeds(self) -> None:
        """An nds launch with no options file yet writes one holding only the mic seed."""
        path = _write_launch_core_options("nds")

        assert path.read_text() == 'melonds_mic_input = "blow"\n'

    def test_another_core_s_option_survives_a_launch_of_a_different_core(self) -> None:
        """A VICE option written by a C64 session is still there after an nds launch."""
        retroarch.CORE_OPTIONS_CFG.write_text('vice_floppy_write_protection = "disabled"\n')

        path = _write_launch_core_options("nds")

        assert 'vice_floppy_write_protection = "disabled"' in path.read_text()

    @pytest.mark.parametrize("platform", ["nds", "nintendo-dsi"])
    def test_a_fresh_ds_launch_seeds_the_blow_mic(self, platform: str) -> None:
        """The DS core gets the looped blow sound as its mic, since the stream carries no microphone."""
        path = _write_launch_core_options(platform)

        assert 'melonds_mic_input = "blow"' in path.read_text()

    @pytest.mark.parametrize("platform", ["nds", "nintendo-dsi"])
    def test_a_player_mic_choice_wins_over_the_seed(self, platform: str) -> None:
        """A mic mode the player picked is kept rather than reset to the seed."""
        retroarch.CORE_OPTIONS_CFG.write_text('melonds_mic_input = "noise"\n')

        path = _write_launch_core_options(platform)

        cfg = path.read_text()
        assert 'melonds_mic_input = "noise"' in cfg
        assert "blow" not in cfg

    def test_a_player_change_to_a_pinned_key_is_reset_to_the_pin(self) -> None:
        """A player's change to a key the launching platform pins is overwritten by the pin."""
        retroarch.CORE_OPTIONS_CFG.write_text('puae_floppy_write_redirect = "disabled"\n')

        path = _write_launch_core_options("amiga")

        assert 'puae_floppy_write_redirect = "enabled"' in path.read_text()


def test_pinned_keys_are_exactly_the_platform_core_options_keys() -> None:
    """Every broker-owned key comes from some platform's or alternate's core_options, and none is missed."""
    expected = set()
    for info in retroarch.PLATFORMS.values():
        for profile in (info, *info.get("alternates", {}).values()):
            expected |= set(profile.get("core_options", {}))

    assert retroarch._PINNED_KEYS == expected
    assert {"puae_model", "puae_floppy_write_redirect", "flycast_per_content_vmus"} <= retroarch._PINNED_KEYS


class TestResolveCoreOptions:
    """Merging a platform's hard-pinned core options over its one-time seed defaults."""

    @pytest.fixture(autouse=True)
    def _dirs(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Point CORE_OPTIONS_CFG at tmp_path.

        Args:
            tmp_path: The per-test temporary directory.
            monkeypatch: The pytest monkeypatch fixture.
        """
        monkeypatch.setattr(retroarch, "CORE_OPTIONS_CFG", tmp_path / "broker-core-options.cfg")

    def test_a_seed_is_applied_when_no_options_file_exists_yet(self) -> None:
        """A seed key gets its default value when CORE_OPTIONS_CFG does not exist yet."""
        resolved = retroarch._resolve_core_options({}, {"hatari_floppy_write_protection": "on"})

        assert resolved == {"hatari_floppy_write_protection": "on"}

    def test_a_seed_already_on_disk_keeps_its_current_value(self) -> None:
        """A seed key already written keeps the value on disk, not the seed default.

        RetroArch persists a user's Quick Menu change back into this same
        file, so a value already there might be the seed or the user's own
        later choice; either way it is not reset.
        """
        retroarch.CORE_OPTIONS_CFG.write_text('hatari_floppy_write_protection = "off"\n')

        resolved = retroarch._resolve_core_options({}, {"hatari_floppy_write_protection": "on"})

        assert resolved == {"hatari_floppy_write_protection": "off"}

    def test_a_hard_pinned_option_overrides_its_own_seed(self) -> None:
        """A key pinned in core_options always wins over its own core_option_seeds entry."""
        retroarch.CORE_OPTIONS_CFG.write_text('flycast_per_content_vmus = "disabled"\n')

        resolved = retroarch._resolve_core_options(
            {"flycast_per_content_vmus": "All VMUs"}, {"flycast_per_content_vmus": "disabled"}
        )

        assert resolved == {"flycast_per_content_vmus": "All VMUs"}

    def test_a_hard_pin_and_a_seed_for_different_keys_both_come_through(self) -> None:
        """A hard pin and a seed for two different keys are both present in the result."""
        resolved = retroarch._resolve_core_options(
            {"some_option": "on"}, {"hatari_floppy_write_protection": "on"}
        )

        assert resolved == {"hatari_floppy_write_protection": "on", "some_option": "on"}

    def test_an_unknown_key_is_kept_with_no_seeds_and_no_pins(self) -> None:
        """A key the platform neither seeds nor pins is carried over from the file."""
        retroarch.CORE_OPTIONS_CFG.write_text('melonds_console_mode = "dsi"\n')

        resolved = retroarch._resolve_core_options({}, {})

        assert resolved == {"melonds_console_mode": "dsi"}

    def test_an_unknown_key_is_kept_alongside_a_seed_and_a_pin(self) -> None:
        """Seeds and pins are added to, not substituted for, the keys already on disk."""
        retroarch.CORE_OPTIONS_CFG.write_text('melonds_console_mode = "dsi"\n')

        resolved = retroarch._resolve_core_options(
            {"puae_model": "CDTV"}, {"hatari_floppy_write_protection": "on"}
        )

        assert resolved == {
            "melonds_console_mode": "dsi",
            "hatari_floppy_write_protection": "on",
            "puae_model": "CDTV",
        }

    def test_a_pin_overrides_a_player_value_on_disk(self) -> None:
        """A pinned key takes the pin even when the file holds the player's own value."""
        retroarch.CORE_OPTIONS_CFG.write_text('puae_floppy_write_redirect = "disabled"\n')

        resolved = retroarch._resolve_core_options({"puae_floppy_write_redirect": "enabled"}, {})

        assert resolved == {"puae_floppy_write_redirect": "enabled"}

    def test_a_broker_owned_key_the_platform_does_not_pin_is_dropped(self) -> None:
        """Another platform's pin is dropped, while the player's other keys stay."""
        retroarch.CORE_OPTIONS_CFG.write_text('puae_model = "CDTV"\nmelonds_console_mode = "dsi"\n')

        resolved = retroarch._resolve_core_options({}, {}, frozenset({"puae_model"}))

        assert resolved == {"melonds_console_mode": "dsi"}

    def test_a_broker_owned_key_the_platform_pins_is_kept(self) -> None:
        """A broker-owned key the launching platform pins comes through with the pin."""
        retroarch.CORE_OPTIONS_CFG.write_text('puae_model = "A500"\n')

        resolved = retroarch._resolve_core_options(
            {"puae_model": "CDTV"}, {}, frozenset({"puae_model"})
        )

        assert resolved == {"puae_model": "CDTV"}

    def test_malformed_lines_are_skipped_and_quotes_stripped(self) -> None:
        """A line without `=` is ignored; a value is split on the first `=` and unquoted."""
        retroarch.CORE_OPTIONS_CFG.write_text(
            '# comment\n\nmelonds_console_mode = "dsi"\nodd_key=a=b\n'
        )

        resolved = retroarch._resolve_core_options({}, {})

        assert resolved == {"melonds_console_mode": "dsi", "odd_key": "a=b"}

    def test_file_order_is_preserved(self) -> None:
        """Keys already on disk keep their order, so the rewritten file diffs cleanly."""
        retroarch.CORE_OPTIONS_CFG.write_text('b_key = "1"\na_key = "2"\n')

        assert list(retroarch._resolve_core_options({}, {})) == ["b_key", "a_key"]


class TestCoreOptionsReset:
    """The room's reset: a marker the next `_pin_core_options` consumes."""

    INFO: Mapping[str, Any] = MappingProxyType(
        {
            "core_options": {"puae_model": "CDTV"},
            "core_option_seeds": {"hatari_floppy_write_protection": "on"},
        }
    )
    """A profile with one pin and one seed, standing in for a real platform."""

    OLD = 'hatari_floppy_write_protection = "off"\nmelonds_console_mode = "dsi"\npuae_model = "A500"\n'
    """The options file before a reset: a changed seed, a player key and a stale pin."""

    @pytest.fixture(autouse=True)
    def _dirs(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Point the RetroArch data directory and every reset path at tmp_path.

        Args:
            tmp_path: The per-test temporary directory.
            monkeypatch: The pytest monkeypatch fixture.
        """
        monkeypatch.setattr(retroarch, "RA_DATA_DIR", tmp_path)
        monkeypatch.setattr(retroarch, "CORE_OPTIONS_CFG", tmp_path / "broker-core-options.cfg")
        monkeypatch.setattr(retroarch, "CORE_OPTIONS_RESET_MARKER", tmp_path / "broker-core-options.reset")
        monkeypatch.setattr(retroarch, "CORE_OPTIONS_BACKUP", tmp_path / "broker-core-options.cfg.bak")

    def test_retroarch_supports_the_reset_and_the_base_does_not(self) -> None:
        """RetroArch opts in; every other emulator inherits the base's refusal."""
        assert retroarch.Retroarch.supports_settings_reset is True
        assert Emulator.supports_settings_reset is False
        assert Emulator.settings_reset_pending(retroarch.Retroarch()) is False

    def test_a_request_creates_the_marker_and_is_idempotent(self) -> None:
        """Asking twice leaves one marker, and the emulator reports it pending."""
        emu = retroarch.Retroarch()
        assert emu.settings_reset_pending() is False

        emu.request_settings_reset()
        emu.request_settings_reset()

        assert retroarch.CORE_OPTIONS_RESET_MARKER.exists()
        assert emu.settings_reset_pending() is True

    def test_a_request_creates_missing_parent_directories(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A fresh instance with no data directory yet can still take a request.

        Args:
            tmp_path: The per-test temporary directory.
            monkeypatch: The pytest monkeypatch fixture.
        """
        marker = tmp_path / "new" / "dir" / "broker-core-options.reset"
        monkeypatch.setattr(retroarch, "CORE_OPTIONS_RESET_MARKER", marker)

        retroarch.Retroarch().request_settings_reset()

        assert marker.exists()

    def test_a_request_leaves_the_running_options_file_alone(self) -> None:
        """The request only drops the marker; the live options file is not rewritten."""
        retroarch.CORE_OPTIONS_CFG.write_text(self.OLD)
        before = retroarch.CORE_OPTIONS_CFG.stat().st_mtime_ns

        retroarch.Retroarch().request_settings_reset()

        assert retroarch.CORE_OPTIONS_CFG.read_text() == self.OLD
        assert retroarch.CORE_OPTIONS_CFG.stat().st_mtime_ns == before
        assert not retroarch.CORE_OPTIONS_BACKUP.exists()

    def test_a_reset_launch_writes_only_seeds_and_pins_and_backs_up(self) -> None:
        """Seeds return to default, player keys go, pins apply, the old file is kept byte for byte."""
        retroarch.CORE_OPTIONS_CFG.write_bytes(self.OLD.encode())
        retroarch.CORE_OPTIONS_RESET_MARKER.touch()

        path = retroarch._pin_core_options(self.INFO)

        assert path.read_text() == 'hatari_floppy_write_protection = "on"\npuae_model = "CDTV"\n'
        assert retroarch.CORE_OPTIONS_BACKUP.read_bytes() == self.OLD.encode()
        assert not retroarch.CORE_OPTIONS_RESET_MARKER.exists()

    def test_the_reset_is_logged(self, caplog: pytest.LogCaptureFixture) -> None:
        """One info line names the backup.

        Args:
            caplog: The pytest log capture fixture.
        """
        retroarch.CORE_OPTIONS_CFG.write_text(self.OLD)
        retroarch.CORE_OPTIONS_RESET_MARKER.touch()

        with caplog.at_level(logging.INFO):
            retroarch._pin_core_options(self.INFO)

        assert f"core options reset to defaults (backup at {retroarch.CORE_OPTIONS_BACKUP})" in caplog.text

    def test_without_a_marker_the_player_options_are_kept(self) -> None:
        """No marker is the plain persistence path: nothing reset, no backup."""
        retroarch.CORE_OPTIONS_CFG.write_text(self.OLD)

        path = retroarch._pin_core_options(self.INFO)

        assert path.read_text() == (
            'hatari_floppy_write_protection = "off"\nmelonds_console_mode = "dsi"\npuae_model = "CDTV"\n'
        )
        assert not retroarch.CORE_OPTIONS_BACKUP.exists()

    def test_the_reset_applies_once(self) -> None:
        """The launch after a reset launch keeps the player's new changes again."""
        retroarch.CORE_OPTIONS_CFG.write_text(self.OLD)
        retroarch.CORE_OPTIONS_RESET_MARKER.touch()
        retroarch._pin_core_options(self.INFO)
        retroarch.CORE_OPTIONS_CFG.write_text(
            retroarch.CORE_OPTIONS_CFG.read_text() + 'melonds_console_mode = "ds"\n'
        )

        path = retroarch._pin_core_options(self.INFO)

        assert 'melonds_console_mode = "ds"' in path.read_text()
        assert retroarch.CORE_OPTIONS_BACKUP.read_text() == self.OLD

    def test_an_older_backup_is_replaced(self) -> None:
        """Only the last reset's file is kept."""
        retroarch.CORE_OPTIONS_BACKUP.write_text('stale = "1"\n')
        retroarch.CORE_OPTIONS_CFG.write_text(self.OLD)
        retroarch.CORE_OPTIONS_RESET_MARKER.touch()

        retroarch._pin_core_options(self.INFO)

        assert retroarch.CORE_OPTIONS_BACKUP.read_text() == self.OLD

    def test_a_reset_with_no_options_file_yet_still_writes_one(self) -> None:
        """A missing file has nothing to back up; the reset writes the seeds and pins."""
        retroarch.CORE_OPTIONS_RESET_MARKER.touch()

        path = retroarch._pin_core_options(self.INFO)

        assert path.read_text() == 'hatari_floppy_write_protection = "on"\npuae_model = "CDTV"\n'
        assert not retroarch.CORE_OPTIONS_BACKUP.exists()
        assert not retroarch.CORE_OPTIONS_RESET_MARKER.exists()

    def test_a_failed_backup_still_resets(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A backup that cannot be written is logged; the player still gets the defaults.

        Args:
            monkeypatch: The pytest monkeypatch fixture.
            caplog: The pytest log capture fixture.
        """
        retroarch.CORE_OPTIONS_CFG.write_text(self.OLD)
        retroarch.CORE_OPTIONS_RESET_MARKER.touch()
        real_replace = os.replace

        def _replace(src: Union[str, Path], dst: Union[str, Path]) -> None:
            """Refuse the backup move only.

            Args:
                src: The source path.
                dst: The destination path.

            Raises:
                OSError: For the backup destination.
            """
            if Path(dst) == retroarch.CORE_OPTIONS_BACKUP:
                raise OSError("read-only")
            real_replace(src, dst)

        monkeypatch.setattr(retroarch.os, "replace", _replace)

        with caplog.at_level(logging.ERROR):
            path = retroarch._pin_core_options(self.INFO)

        assert path.read_text() == 'hatari_floppy_write_protection = "on"\npuae_model = "CDTV"\n'
        assert not retroarch.CORE_OPTIONS_RESET_MARKER.exists()
        assert "could not back up" in caplog.text

    def test_a_failed_write_still_removes_the_marker(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A launch whose options write fails does not leave the reset armed for every later launch.

        Args:
            monkeypatch: The pytest monkeypatch fixture.
        """
        retroarch.CORE_OPTIONS_CFG.write_text(self.OLD)
        retroarch.CORE_OPTIONS_RESET_MARKER.touch()

        def _fail(options: dict[str, str]) -> Path:
            """Fail the write.

            Args:
                options: The options that would have been written.

            Raises:
                OSError: Always.
            """
            raise OSError("disk full")

        monkeypatch.setattr(retroarch, "_write_core_options", _fail)

        with pytest.raises(OSError, match="disk full"):
            retroarch._pin_core_options(self.INFO)

        assert not retroarch.CORE_OPTIONS_RESET_MARKER.exists()

    def test_a_marker_that_cannot_be_removed_does_not_fail_the_launch(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A failed unlink is logged at error and the written file is still returned.

        Args:
            monkeypatch: The pytest monkeypatch fixture.
            caplog: The pytest log capture fixture.
        """
        retroarch.CORE_OPTIONS_RESET_MARKER.touch()
        real_unlink = Path.unlink

        def _unlink(self: Path, missing_ok: bool = False) -> None:
            """Refuse to remove the marker only.

            Args:
                self: The path being removed.
                missing_ok: Passed through for every other path.

            Raises:
                OSError: For the marker.
            """
            if self == retroarch.CORE_OPTIONS_RESET_MARKER:
                raise OSError("busy")
            real_unlink(self, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", _unlink)

        with caplog.at_level(logging.ERROR):
            path = retroarch._pin_core_options(self.INFO)

        assert path == retroarch.CORE_OPTIONS_CFG
        assert "could not remove" in caplog.text

    def test_the_user_config_is_not_touched(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A reset launch leaves the player's own retroarch.cfg byte for byte.

        Args:
            tmp_path: The per-test temporary directory.
            monkeypatch: The pytest monkeypatch fixture.
        """
        user_cfg = tmp_path / "retroarch.cfg"
        user_cfg.write_text('video_driver = "gl"\n')
        monkeypatch.setattr(retroarch, "RA_CONFIG_PATH", user_cfg)
        before = user_cfg.read_bytes()
        retroarch.CORE_OPTIONS_CFG.write_text(self.OLD)
        retroarch.CORE_OPTIONS_RESET_MARKER.touch()

        retroarch._pin_core_options(self.INFO)

        assert user_cfg.read_bytes() == before

    def test_fresh_ignores_the_file_on_disk(self) -> None:
        """`fresh` resolves from the seeds and pins alone."""
        retroarch.CORE_OPTIONS_CFG.write_text(self.OLD)

        resolved = retroarch._resolve_core_options(
            {"puae_model": "CDTV"}, {"hatari_floppy_write_protection": "on"}, fresh=True
        )

        assert resolved == {"hatari_floppy_write_protection": "on", "puae_model": "CDTV"}


def test_extensions_and_save_subtrees_survive_the_load_as_tuples() -> None:
    """Every platform's extensions and save_subtrees load as tuples.

    The launcher treats extensions as an ordered preference list and the
    save logic iterates the subtrees, so neither may come back as a raw list.
    """
    for slug, info in retroarch.PLATFORMS.items():
        assert isinstance(info["extensions"], tuple), slug
        if "save_subtrees" in info:
            assert isinstance(info["save_subtrees"], tuple), slug


@pytest.mark.parametrize(
    ("platform", "name"),
    [
        ("gb", "Gambatte"),
        ("GBC", "Gambatte"),
        ("snes", "Snes9x"),
        ("gba", "mGBA"),
        ("ngc", "dolphin-emu"),
        ("wii", "dolphin-emu"),
        ("3ds", "Azahar"),
        ("psp", "PPSSPP"),
        ("psx", "SwanStation"),
        ("vectrex", "VecX"),
        ("intellivision", "freeintv"),
        ("atari-st", "hatari"),
        ("philips-cd-i", "SAME_CDI"),
        ("ti-83", "Numero"),
        ("sega-pico", "Genesis Plus GX"),
        ("c-plus-4", "VICE xplus4"),
        ("vic-20", "VICE xvic"),
    ],
)
def test_a_platform_names_the_sorted_dir_its_core_reports(platform: str, name: str) -> None:
    """A platform's `library_name` is the name its core reports, not always the core's file name.

    Args:
        platform: The RomM platform slug.
        name: The name the core reports in `retro_get_system_info`.
    """
    assert _on(platform).library_name() == name


@pytest.mark.parametrize("platform", [None, "", "ps2"])
def test_an_unmapped_platform_names_no_sorted_dir(platform: Optional[str]) -> None:
    """No platform, or one with no core, has no library name.

    Args:
        platform: The slug, or None.
    """
    assert _on(platform).library_name() is None


def test_every_library_name_is_one_safe_directory_name() -> None:
    """Each `library_name` is a single, non-empty, non-hidden path component.

    It names the directory under `saves/` that an imported `.srm` lands in.
    """
    for slug, info in retroarch.PLATFORMS.items():
        name = info["library_name"]
        assert name and name == name.strip(), slug
        assert "/" not in name and "\\" not in name and not name.startswith("."), slug


def test_one_core_reports_one_library_name() -> None:
    """Every platform on one core names the same sorted dir: the name belongs to the core."""
    names: dict[str, set[str]] = {}
    for info in retroarch.PLATFORMS.values():
        names.setdefault(info["core"], set()).add(info["library_name"])

    assert {core: n for core, n in names.items() if len(n) > 1} == {}


def test_a_scoped_platform_s_saves_sit_in_its_core_s_sorted_dir() -> None:
    """The narrowed save subtrees of dolphin and azahar sit under `saves/<library_name>/`.

    Both were written by hand before `library_name` existed; this ties the two together.
    """
    for slug, info in retroarch.PLATFORMS.items():
        for subtree in info.get("save_subtrees", ()):
            if subtree != "states":
                assert subtree.startswith(f"saves/{info['library_name']}/"), (slug, subtree)


_SRM_PLATFORMS = frozenset(
    {
        "nes", "famicom", "snes", "sfam", "n64", "gb", "gbc", "gba", "virtualboy", "nds", "nintendo-dsi",
        "genesis", "sms", "gamegear", "sg1000", "sega32", "tg16", "turbografx-cd", "supergrafx", "neo-geo-cd",
        "wonderswan", "wonderswan-color", "jaguar", "colecovision", "psx",
    }
)  # fmt: skip
"""The 25 platforms whose core exposes `RETRO_MEMORY_SAVE_RAM`, per the 2026-09-18 source check
(updated 2026-09-23: nds moved from `melonds` to `melondsds`, which does expose it;
2026-09-25: nintendo-dsi added on the same `melondsds` core)."""

_SAV_PLATFORMS = frozenset(
    {
        "snes", "sfam", "gb", "gbc", "gba", "virtualboy", "nds", "sms", "gamegear", "sg1000", "sega32",
        "tg16", "turbografx-cd", "supergrafx", "colecovision",
    }
)  # fmt: skip
"""The 15 platforms whose core reads a device's `.sav` as its `.srm`, per the 2026-10-06 source check (#135).

Left out: n64 (mupen64plus_next packs every save type into one container),
nes and famicom (Bandai EEPROM and CHR-battery boards), genesis (half-size
dumps), psx (only a raw card would do), nintendo-dsi (DSiWare saves skip
SAVE_RAM), and the cores no `.sav` source was checked for.
"""


def test_a_sav_is_taken_on_exactly_the_checked_platforms() -> None:
    """The table opts in the 15 checked platforms, each of which also takes a `.srm`."""
    taken = {slug for slug, info in retroarch.PLATFORMS.items() if info.get("sav_is_srm")}

    assert taken == _SAV_PLATFORMS
    assert taken <= _SRM_PLATFORMS


@pytest.mark.parametrize("value", ["true", 1, None])
def test_a_sav_is_srm_that_is_not_a_boolean_fails_the_load(value: object) -> None:
    """`sav_is_srm` is optional, but present it has to be a bool.

    Args:
        value: What the entry spells it as.
    """
    with pytest.raises(ValueError, match="snes needs a true or false sav_is_srm"):
        retroarch._validate_entry("snes", {**_BASE, "sav_is_srm": value}, alternate=False)


def test_a_sav_is_srm_without_save_ram_fails_the_load() -> None:
    """A core that loads no `.srm` cannot read a `.sav` as one."""
    with pytest.raises(ValueError, match="snes sets sav_is_srm without save_ram"):
        retroarch._validate_entry("snes", {**_BASE, "save_ram": False, "sav_is_srm": True}, alternate=False)


def test_an_alternate_may_set_its_own_sav_is_srm() -> None:
    """The flag belongs to the core, so an alternate states its own."""
    alt = {"library_name": "bsnes", "save_ram": True, "sav_is_srm": True}

    retroarch._validate_entry("snes", alt, alternate=True)


def test_a_srm_is_taken_on_exactly_the_platforms_whose_core_loads_one() -> None:
    """The `.srm` predicate answers yes on the 25 checked platforms, and the table's flags agree.

    The second check keeps `save_ram` false on psp, dolphin and azahar too,
    though the predicate refuses those for reasons of their own.
    """
    taken = {slug for slug in retroarch.PLATFORMS if isinstance(retroarch._srm_dir(slug), str)}

    assert taken == _SRM_PLATFORMS
    assert {slug for slug, info in retroarch.PLATFORMS.items() if info["save_ram"]} == _SRM_PLATFORMS


@pytest.mark.parametrize("entry", [{}, {"save_ram": "true"}, {"save_ram": 1}, {"save_ram": None}])
def test_a_platform_without_a_boolean_save_ram_fails_the_load(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, entry: dict[str, Any]
) -> None:
    """An entry that leaves `save_ram` out, or spells it as anything but a bool, stops the table loading.

    Args:
        monkeypatch: Pytest's attribute patcher.
        tmp_path: The per-test temporary directory.
        entry: The `save_ram` part of the entry.
    """
    table = tmp_path / "platforms.json"
    info = {"core": "snes9x", "library_name": "Snes9x", "extensions": [".sfc"], **entry}
    table.write_text(json.dumps({"snes": info}))
    monkeypatch.setattr(retroarch, "_PLATFORMS_FILE", table)

    with pytest.raises(ValueError, match="platforms.json: snes needs a true or false save_ram"):
        retroarch._load_platforms()


class TestResumeGate:
    """The gate deciding whether a launch schedules a deferred state load.

    Slot 0 is this broker's only working slot, so a launch asking to resume
    it must still start the deferred load.
    """

    @pytest.fixture(autouse=True)
    def _stub_launch(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
        """Stub everything launch() touches and capture its deferred-load thread.

        launch() also unconditionally starts a `_track_first_playing` thread,
        which this gate doesn't care about, so the stand-in only records
        starts targeting `_deferred_load_state`, the thread this class is
        actually about.

        Args:
            tmp_path: The per-test temporary directory.
            monkeypatch: The pytest monkeypatch fixture.

        Returns:
            The args tuple of every deferred-load thread launch() started, in order.
        """
        monkeypatch.setattr(retroarch, "_ensure_core", lambda name, source=None: tmp_path / f"{name}.so")
        monkeypatch.setattr(retroarch, "_ensure_core_info", lambda *a, **k: None)
        monkeypatch.setattr(retroarch, "_ensure_core_assets", lambda assets: None)
        monkeypatch.setattr(retroarch, "_ensure_save_links", lambda links: None)
        monkeypatch.setattr(retroarch, "_write_core_options", lambda options: tmp_path / "core-options.cfg")
        monkeypatch.setattr(retroarch, "_write_broker_cfg", lambda *a: tmp_path / "broker.cfg")
        monkeypatch.setattr(
            retroarch.shutil, "which", lambda binary, path=None: "/usr/bin/retroarch"
        )
        monkeypatch.setattr(retroarch.Retroarch, "stop", lambda self: None)
        monkeypatch.setattr(retroarch.Retroarch, "_spawn_ra", lambda self, cmd, env: None)

        started = []

        class FakeThread:
            """A threading.Thread stand-in that records its args instead of running.

            Attributes:
                args: The positional arguments the thread was built with.
            """

            def __init__(
                self,
                target: Optional[Callable[..., object]] = None,
                args: tuple[object, ...] = (),
                daemon: bool = False,
            ) -> None:
                """Remember the target and args; the target is never run.

                Args:
                    target: The callable the real thread would run.
                    args: Positional arguments for the target.
                    daemon: Whether the real thread would be a daemon.
                """
                self.target = target
                self.args = args

            def start(self) -> None:
                """Record deferred-load starts in place of starting a thread."""
                if getattr(self.target, "__name__", None) == "_deferred_load_state":
                    started.append(self.args)

        monkeypatch.setattr(retroarch.threading, "Thread", FakeThread)
        return started

    def _launch(self, tmp_path: Path, resume_slot: Optional[int]) -> retroarch.Retroarch:
        """Launch a snes session against a throwaway ROM path.

        Args:
            tmp_path: Directory the ROM path is made under.
            resume_slot: The slot to ask launch() to resume, if any.

        Returns:
            The launched Retroarch.
        """
        emu = retroarch.Retroarch()
        emu.platform = "snes"
        emu.launch(tmp_path / "game.sfc", resume_slot)
        return emu

    def test_launching_an_untested_platform_warns_it_is_untested(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A launch on a platform flagged `untested` says so in the log, and still launches."""
        emu = retroarch.Retroarch()
        emu.platform = "ti-83"

        with caplog.at_level(logging.WARNING):
            emu.launch(tmp_path / "game.8xp", None)

        assert "ti-83 is untested" in caplog.text

    def test_launching_a_tested_platform_does_not_warn(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A platform without the flag launches with no untested warning."""
        emu = retroarch.Retroarch()
        emu.platform = "snes"

        with caplog.at_level(logging.WARNING):
            emu.launch(tmp_path / "game.sfc", None)

        assert "untested" not in caplog.text

    def test_slot_zero_still_defers_a_load(self, tmp_path: Path, _stub_launch: list[tuple[Any, ...]]) -> None:
        """A resume request for slot 0 schedules a deferred load of slot 0."""
        self._launch(tmp_path, 0)

        assert [args[0] for args in _stub_launch] == [0]

    def test_a_nonzero_slot_defers_a_load(self, tmp_path: Path, _stub_launch: list[tuple[Any, ...]]) -> None:
        """A resume request for a nonzero slot schedules a deferred load of that slot."""
        self._launch(tmp_path, 3)

        assert [args[0] for args in _stub_launch] == [3]

    def test_no_resume_request_defers_nothing(
        self, tmp_path: Path, _stub_launch: list[tuple[Any, ...]]
    ) -> None:
        """A launch with no resume slot starts no deferred load."""
        self._launch(tmp_path, None)

        assert _stub_launch == []

    def test_a_core_without_states_defers_nothing(
        self, tmp_path: Path, _stub_launch: list[tuple[Any, ...]]
    ) -> None:
        """A resume request for a core that cannot load states starts no deferred load."""
        emu = retroarch.Retroarch()
        emu.platform = "jaguar"
        emu.launch(tmp_path / "game.j64", 0)

        assert _stub_launch == []

    def test_a_core_without_states_logs_the_dropped_resume(
        self, tmp_path: Path, _stub_launch: list[tuple[Any, ...]], caplog: pytest.LogCaptureFixture
    ) -> None:
        """Dropping a resume request for a stateless core is logged, not silent."""
        emu = retroarch.Retroarch()
        emu.platform = "jaguar"

        with caplog.at_level(logging.WARNING):
            emu.launch(tmp_path / "game.j64", 0)

        assert "ignoring resume_slot" in caplog.text

    def test_launching_a_playlist_records_it_and_starts_on_disc_zero(self, tmp_path: Path) -> None:
        """Launching a .m3u records the playlist and resets the disc index to zero."""
        emulator = retroarch.Retroarch()
        emulator.platform = "dc"
        playlist = tmp_path / "Game.m3u"
        playlist.write_text("Game (Disc 1).chd\n")

        emulator.launch(playlist, None)

        assert emulator._playlist == playlist
        assert emulator._disc_index == 0

    def test_launching_a_bare_disc_records_no_playlist(self, tmp_path: Path) -> None:
        """Launching a single disc image records no playlist."""
        emulator = retroarch.Retroarch()
        emulator.platform = "dc"
        disc = tmp_path / "Game.chd"
        disc.write_bytes(b"x")

        emulator.launch(disc, None)

        assert emulator._playlist is None

    def test_a_platform_without_an_override_uses_the_default_settle(
        self, tmp_path: Path, _stub_launch: list[tuple[Any, ...]]
    ) -> None:
        """A platform with no resume_settle entry keeps the module default."""
        emu = self._launch(tmp_path, 0)

        assert emu._resume_settle == retroarch.RESUME_LOAD_SETTLE

    def test_a_platform_override_replaces_the_default_settle(
        self, tmp_path: Path, _stub_launch: list[tuple[Any, ...]]
    ) -> None:
        """PPSSPP's slower HLE boot needs longer than the default settle before a load.

        A load issued before the core finishes registering its HLE event
        table corrupts the resume instead of restoring it, so psp asks for
        a longer wait via its platform table entry.
        """
        emu = retroarch.Retroarch()
        emu.platform = "psp"
        emu.launch(tmp_path / "game.iso", 0)

        assert emu._resume_settle == retroarch.PLATFORMS["psp"]["resume_settle"]
        assert emu._resume_settle != retroarch.RESUME_LOAD_SETTLE

    def test_a_platform_without_an_override_uses_the_default_confirm_wait(
        self, tmp_path: Path, _stub_launch: list[tuple[Any, ...]]
    ) -> None:
        """A platform with no state_confirm_wait entry keeps the module default."""
        emu = self._launch(tmp_path, 0)

        assert emu._state_confirm_wait == retroarch.STATE_CONFIRM_WAIT

    def test_a_platform_override_replaces_the_default_confirm_wait(
        self, tmp_path: Path, _stub_launch: list[tuple[Any, ...]]
    ) -> None:
        """PPSSPP's multi-megabyte states need longer than the default confirm wait.

        A save that has not finished landing on disk by the default window
        reads as a failed save, so psp asks for a longer wait via its
        platform table entry.
        """
        emu = retroarch.Retroarch()
        emu.platform = "psp"
        emu.launch(tmp_path / "game.iso", 0)

        assert emu._state_confirm_wait == retroarch.PLATFORMS["psp"]["state_confirm_wait"]
        assert emu._state_confirm_wait != retroarch.STATE_CONFIRM_WAIT


class TestPlaylistPreference:
    """A folder holding a playlist and its discs boots the playlist.

    The disc-swap commands step through playlist entries, so the playlist has
    to be the thing that was loaded.
    """

    @pytest.mark.parametrize(
        "platform", ["dc", "saturn", "segacd", "turbografx-cd", "dos", "c-plus-4", "vic-20"]
    )
    def test_m3u_is_the_first_choice_on_every_disc_platform(self, platform: str) -> None:
        """Every disc-based platform, and Plus/4 and VIC-20, list .m3u as their first extension."""
        info = retroarch._platform_info(platform)
        assert info is not None
        assert info["extensions"][0] == ".m3u"

    def test_a_folder_with_a_playlist_and_discs_picks_the_playlist(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A folder holding a .m3u beside its discs resolves to the .m3u."""
        monkeypatch.setattr(retroarch, "ROM_ROOT", tmp_path)
        game = tmp_path / "Game"
        game.mkdir()
        (game / "Game.m3u").write_text("Game (Disc 1).chd\nGame (Disc 2).chd\n")
        (game / "Game (Disc 1).chd").write_bytes(b"1")
        (game / "Game (Disc 2).chd").write_bytes(b"2")

        emulator = retroarch.Retroarch()
        emulator.platform = "dc"
        assert emulator.resolve_rom_file(game) == (game / "Game.m3u").resolve()

    @pytest.mark.parametrize("platform", ["atari-jaguar-cd", "commodore-cdtv"])
    def test_a_folder_of_a_cue_and_its_tracks_picks_the_cue(
        self, platform: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A folder holding a .cue beside its .bin tracks resolves to the .cue."""
        monkeypatch.setattr(retroarch, "ROM_ROOT", tmp_path)
        game = tmp_path / "Game"
        game.mkdir()
        (game / "Game.cue").write_text('FILE "Game (Track 1).bin" BINARY\n')
        (game / "Game (Track 1).bin").write_bytes(b"1")
        (game / "Game (Track 2).bin").write_bytes(b"2")

        emulator = retroarch.Retroarch()
        emulator.platform = platform
        assert emulator.resolve_rom_file(game) == (game / "Game.cue").resolve()

    def test_a_direct_path_that_is_a_symlink_out_of_the_rom_root_is_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A direct path that is a symlink out of the ROM root is rejected."""
        monkeypatch.setattr(retroarch, "ROM_ROOT", tmp_path / "romm")
        (tmp_path / "romm").mkdir()
        outside = tmp_path / "elsewhere.chd"
        outside.write_bytes(b"x")
        linked = tmp_path / "romm" / "Game.chd"
        linked.symlink_to(outside)

        emulator = retroarch.Retroarch()
        emulator.platform = "dc"
        assert emulator.resolve_rom_file(linked) is None


class TestFolderArchive:
    """A ROM folder holding only an archive boots the archive (#75).

    RetroArch extracts a `.zip` or `.7z` itself, but most platforms list
    neither among their extensions, so a folder search dropped the archive.
    """

    def test_a_folder_holding_only_a_7z_boots_it_on_the_default_core(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The reported case: snes, default core, a folder with only Game.7z."""
        monkeypatch.setattr(retroarch, "ROM_ROOT", tmp_path)
        game = tmp_path / "Game"
        game.mkdir()
        rom = game / "Game.7z"
        rom.write_bytes(b"7z")
        monkeypatch.setattr(retroarch, "_archive_member_names", lambda archive: ["Game.sfc"])
        assert _on("snes").resolve_rom_file(game) == rom.resolve()

    @staticmethod
    def _folder(root: Path, *zips: tuple[str, str]) -> Path:
        """Build a ROM folder of zips, each `(relative path, member name)`."""
        game = root / "Game"
        game.mkdir(parents=True)
        for rel, member in zips:
            (game / rel).parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(game / rel, "w") as zf:
                zf.writestr(member, b"x")
        return game

    def test_a_folder_holding_only_a_zip_boots_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A real zip is listed, not stubbed, and taken for its .sfc member."""
        monkeypatch.setattr(retroarch, "ROM_ROOT", tmp_path)
        game = self._folder(tmp_path, ("Game.zip", "Game.sfc"))
        assert _on("snes").resolve_rom_file(game) == (game / "Game.zip").resolve()

    def test_an_archive_one_subfolder_deep_is_found(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The fallback searches the same depth as the platform search."""
        monkeypatch.setattr(retroarch, "ROM_ROOT", tmp_path)
        game = self._folder(tmp_path, ("rom/Game.zip", "Game.sfc"))
        assert _on("snes").resolve_rom_file(game) == (game / "rom" / "Game.zip").resolve()

    def test_several_archives_are_refused_and_named(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Game plus its patch as two zips: no guess, a warning listing both."""
        monkeypatch.setattr(retroarch, "ROM_ROOT", tmp_path)
        game = self._folder(tmp_path, ("Game.zip", "Game.sfc"), ("Game (Patch).7z", "Game.sfc"))
        with caplog.at_level(logging.WARNING):
            assert _on("snes").resolve_rom_file(game) is None
        assert "Game (Patch).7z, Game.zip" in caplog.text

    def test_two_links_to_one_archive_count_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A second path to the same file is not a second archive."""
        monkeypatch.setattr(retroarch, "ROM_ROOT", tmp_path)
        game = self._folder(tmp_path, ("Game.zip", "Game.sfc"))
        (game / "Alias.zip").symlink_to(game / "Game.zip")
        assert _on("snes").resolve_rom_file(game) == (game / "Game.zip").resolve()

    def test_an_archive_for_another_system_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A zipped GBA ROM in a snes folder never reaches snes9x."""
        monkeypatch.setattr(retroarch, "ROM_ROOT", tmp_path)
        game = self._folder(tmp_path, ("Game.zip", "Game.gba"))
        with caplog.at_level(logging.WARNING):
            assert _on("snes").resolve_rom_file(game) is None
        assert "holds nothing among core snes9x's extensions" in caplog.text

    def test_a_corrupt_archive_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An archive that cannot be listed is not handed to RetroArch."""
        monkeypatch.setattr(retroarch, "ROM_ROOT", tmp_path)
        game = tmp_path / "Game"
        game.mkdir()
        (game / "Game.zip").write_bytes(b"not a zip")
        assert _on("snes").resolve_rom_file(game) is None

    def test_a_core_that_blocks_extraction_refuses_the_archive(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A `block_extract` core would get the archive unopened."""
        monkeypatch.setattr(retroarch, "ROM_ROOT", tmp_path)
        game = self._folder(tmp_path, ("Game.zip", "Game.sfc"))
        cat = retroarch_cores.catalog()
        info = dataclasses.replace(cat.cores["snes9x"], block_extract=True)
        monkeypatch.setattr(
            retroarch_cores,
            "_catalog",
            dataclasses.replace(cat, cores=MappingProxyType({**cat.cores, "snes9x": info})),
        )
        assert _on("snes").resolve_rom_file(game) is None

    def test_hidden_and_escaping_archives_are_ignored(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A dotfile and a link out of the ROM root neither boot nor count as a second archive."""
        monkeypatch.setattr(retroarch, "ROM_ROOT", tmp_path / "romm")
        game = self._folder(tmp_path / "romm", ("Game.zip", "Game.sfc"), (".Game.zip", "Game.sfc"))
        outside = tmp_path / "elsewhere.zip"
        with zipfile.ZipFile(outside, "w") as zf:
            zf.writestr("Other.sfc", b"x")
        (game / "Other.zip").symlink_to(outside)
        assert _on("snes").resolve_rom_file(game) == (game / "Game.zip").resolve()

    def test_a_platform_file_beside_an_archive_wins_without_listing_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The fallback only runs when the platform search finds nothing."""
        monkeypatch.setattr(retroarch, "ROM_ROOT", tmp_path)
        game = self._folder(tmp_path, ("Game.zip", "Game.sfc"))
        (game / "Game.sfc").write_bytes(b"x")

        def fail(archive: Path) -> list[str]:
            raise AssertionError("archive listed although a .sfc was found")

        monkeypatch.setattr(retroarch, "_archive_member_names", fail)
        assert _on("snes").resolve_rom_file(game) == (game / "Game.sfc").resolve()

    def test_an_untested_core_checks_members_against_its_own_extensions(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The untested bsnes takes a zipped .sfc, but not a member only the platform lists."""
        monkeypatch.setattr(retroarch, "ROM_ROOT", tmp_path)
        emu = _with_core("snes", "bsnes")
        emu.select_core()
        outside = set(retroarch.PLATFORMS["snes"]["extensions"]) - set(emu.rom_extensions)
        game = self._folder(tmp_path, ("Game.zip", "Game.sfc"))
        assert emu.resolve_rom_file(game) == (game / "Game.zip").resolve()
        assert outside, "bsnes now takes every snes extension; pick another untested core"
        other = tmp_path / "Other"
        other.mkdir()
        with zipfile.ZipFile(other / "Other.zip", "w") as zf:
            zf.writestr("Other" + sorted(outside)[0], b"x")
        assert emu.resolve_rom_file(other) is None

    def test_a_platform_listing_zip_still_ranks_it_directly(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Arcade zips are the ROM itself and never go through the member check."""
        monkeypatch.setattr(retroarch, "ROM_ROOT", tmp_path)
        game = self._folder(tmp_path, ("sf2.zip", "sf2.bin"), ("sf2 (Patch).zip", "x.bin"))
        assert _on("arcade").resolve_rom_file(game) == (game / "sf2.zip").resolve()


class TestPlaylistHelpers:
    """Reading a .m3u the way RetroArch does.

    One relative path per line, comments and blanks skipped, order is the
    disc order.
    """

    def test_entries_resolve_against_the_playlist_directory(self, tmp_path: Path) -> None:
        """Relative playlist entries resolve against the playlist's own directory."""
        playlist = tmp_path / "Game.m3u"
        playlist.write_text("Game (Disc 1).chd\nGame (Disc 2).chd\n")
        assert retroarch._m3u_entries(playlist) == [
            (tmp_path / "Game (Disc 1).chd").resolve(),
            (tmp_path / "Game (Disc 2).chd").resolve(),
        ]

    def test_comments_and_blank_lines_are_skipped(self, tmp_path: Path) -> None:
        """Comment lines and blank lines contribute no entries."""
        playlist = tmp_path / "Game.m3u"
        playlist.write_text("# a comment\n\nGame (Disc 1).chd\n\n")
        assert retroarch._m3u_entries(playlist) == [
            (tmp_path / "Game (Disc 1).chd").resolve()
        ]

    def test_an_unreadable_playlist_yields_no_entries(self, tmp_path: Path) -> None:
        """A playlist that cannot be read yields an empty entry list."""
        assert retroarch._m3u_entries(tmp_path / "missing.m3u") == []

    def test_an_unreadable_playlist_logs_a_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A playlist that cannot be read is named in a logged warning."""
        missing = tmp_path / "missing.m3u"
        with caplog.at_level(logging.WARNING):
            retroarch._m3u_entries(missing)
        assert str(missing) in caplog.text

    def test_index_finds_the_matching_entry(self, tmp_path: Path) -> None:
        """The index lookup returns the position of the disc in the playlist."""
        playlist = tmp_path / "Game.m3u"
        playlist.write_text("Game (Disc 1).chd\nGame (Disc 2).chd\n")
        target = tmp_path / "Game (Disc 2).chd"
        assert retroarch._m3u_index_for_path(playlist, target) == 1

    def test_index_is_none_for_a_disc_the_playlist_does_not_list(self, tmp_path: Path) -> None:
        """The index lookup is None for a disc the playlist does not list."""
        playlist = tmp_path / "Game.m3u"
        playlist.write_text("Game (Disc 1).chd\n")
        assert retroarch._m3u_index_for_path(playlist, tmp_path / "Other.chd") is None


class TestSwapDisc:
    """Driving the tray over the command protocol."""

    @pytest.fixture
    def emulator(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> retroarch.Retroarch:
        """Build a Retroarch that looks alive and records commands instead of writing them.

        Args:
            tmp_path: Directory holding the three-disc playlist.
            monkeypatch: The pytest monkeypatch fixture.

        Returns:
            A Retroarch on disc 0 of a three-disc playlist, with the commands it
            sent collected in its `sent` list and the playlist directory in
            `tmp_path`.
        """
        monkeypatch.setattr(retroarch, "DISC_TRAY_SETTLE", 0)
        monkeypatch.setattr(retroarch, "DISC_STEP_DELAY", 0)
        emulator = retroarch.Retroarch()
        emulator.platform = "dc"
        emulator.sent = []

        def fake_send(
            cmd: str, wait_prefix: Optional[Union[str, tuple[str, ...]]] = None, timeout: float = 5.0
        ) -> Optional[str]:
            emulator.sent.append(cmd)
            if cmd == "GET_STATUS":
                return "GET_STATUS PLAYING dc,Game,0"
            return None

        def fake_write_cmd(cmd: str) -> bool:
            emulator.sent.append(cmd)
            return True

        monkeypatch.setattr(emulator, "_send", fake_send)
        monkeypatch.setattr(emulator, "_write_cmd", fake_write_cmd)
        monkeypatch.setattr(emulator, "alive", lambda: True)
        # The open-menu check has its own class, TestDiscSwapWithTheMenuOpen.
        monkeypatch.setattr(emulator, "_close_menu_before_tray", lambda: True)

        playlist = tmp_path / "Game.m3u"
        playlist.write_text(
            "Game (Disc 1).chd\nGame (Disc 2).chd\nGame (Disc 3).chd\n"
        )
        emulator._playlist = playlist
        emulator._disc_index = 0
        emulator.tmp_path = tmp_path
        return emulator

    def test_swapping_forward_ejects_steps_and_closes(self, emulator: retroarch.Retroarch) -> None:
        """A swap to the next disc ejects, steps once, closes, and commits the index."""
        assert emulator.swap_disc(emulator.tmp_path / "Game (Disc 2).chd") is True
        assert emulator.sent == [
            "GET_STATUS",
            "DISK_EJECT_TOGGLE",
            "DISK_NEXT",
            "DISK_EJECT_TOGGLE",
        ]
        assert emulator._disc_index == 1

    def test_swapping_backward_wraps_around_the_playlist(self, emulator: retroarch.Retroarch) -> None:
        """A swap to an earlier disc steps forward around the end of the playlist."""
        emulator._disc_index = 2
        assert emulator.swap_disc(emulator.tmp_path / "Game (Disc 2).chd") is True
        # From index 2 to index 1 is two forward steps through a 3-disc list.
        assert emulator.sent.count("DISK_NEXT") == 2
        assert emulator._disc_index == 1

    def test_swapping_to_the_mounted_disc_leaves_the_tray_alone(self, emulator: retroarch.Retroarch) -> None:
        """A swap to the disc already mounted sends no tray commands."""
        assert emulator.swap_disc(emulator.tmp_path / "Game (Disc 1).chd") is True
        assert "DISK_EJECT_TOGGLE" not in emulator.sent

    def test_a_disc_outside_the_playlist_is_refused(self, emulator: retroarch.Retroarch) -> None:
        """A disc the playlist does not list is refused before the tray is touched."""
        assert emulator.swap_disc(emulator.tmp_path / "Other.chd") is False
        assert "DISK_EJECT_TOGGLE" not in emulator.sent

    def test_a_session_with_no_playlist_cannot_swap(self, emulator: retroarch.Retroarch) -> None:
        """A session launched without a playlist refuses every swap."""
        emulator._playlist = None
        assert emulator.swap_disc(emulator.tmp_path / "Game (Disc 2).chd") is False

    def test_a_core_that_never_reports_playing_is_refused(
        self, emulator: retroarch.Retroarch, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A swap is refused when the core never answers GET_STATUS with PLAYING."""
        monkeypatch.setattr(retroarch, "DISC_SWAP_WAIT", 0)
        monkeypatch.setattr(emulator, "_send", lambda *a, **k: None)
        assert emulator.swap_disc(emulator.tmp_path / "Game (Disc 2).chd") is False

    def test_a_core_that_dies_mid_swap_does_not_commit_the_index(
        self, emulator: retroarch.Retroarch, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A core dying partway through the tray sequence leaves the disc index unchanged.

        The tray commands after PLAYING have no reply to confirm delivery,
        so a death partway through must not leave the tracked index pointing
        at a disc that was never actually mounted.
        """
        state = {"alive": True}
        monkeypatch.setattr(emulator, "alive", lambda: state["alive"])

        def fake_write_cmd(cmd: str) -> bool:
            emulator.sent.append(cmd)
            if cmd == "DISK_NEXT":
                state["alive"] = False
            return True

        monkeypatch.setattr(emulator, "_write_cmd", fake_write_cmd)
        assert emulator.swap_disc(emulator.tmp_path / "Game (Disc 2).chd") is False
        assert emulator._disc_index == 0

    def test_a_relaunch_during_the_wait_does_not_clobber_the_new_sessions_index(
        self, emulator: retroarch.Retroarch, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A swap that a relaunch overtakes during the PLAYING wait is abandoned.

        A swap outliving the session it was issued for must not stomp the
        disc index a fresh launch() already reset, the same hazard
        _deferred_load_state guards against with _launch_seq.
        """

        def fake_send(
            cmd: str, wait_prefix: Optional[Union[str, tuple[str, ...]]] = None, timeout: float = 5.0
        ) -> Optional[str]:
            emulator.sent.append(cmd)
            if cmd == "GET_STATUS":
                # A relaunch races the wait and wins: a new session starts and
                # resets tracking exactly as Retroarch.launch() does.
                emulator._launch_seq += 1
                emulator._disc_index = 0
                return "GET_STATUS PLAYING dc,Game,0"
            return None

        monkeypatch.setattr(emulator, "_send", fake_send)
        assert emulator.swap_disc(emulator.tmp_path / "Game (Disc 2).chd") is False
        assert emulator._disc_index == 0

    def test_the_class_advertises_disc_swap(self) -> None:
        """Retroarch declares support for disc swapping."""
        assert retroarch.Retroarch.supports_disc_swap is True

    def test_no_playlist_and_a_dead_core_are_reported_differently(
        self, emulator: retroarch.Retroarch, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A missing playlist and a dead core produce different warnings.

        A dead core is a different failure than an unloaded playlist, and
        reporting "no playlist" for a dead core is actively misleading.
        """
        playlist = emulator._playlist

        with caplog.at_level(logging.WARNING):
            emulator._playlist = None
            assert emulator.swap_disc(emulator.tmp_path / "Game (Disc 2).chd") is False
        no_playlist_message = caplog.text
        caplog.clear()

        with caplog.at_level(logging.WARNING):
            emulator._playlist = playlist
            monkeypatch.setattr(emulator, "alive", lambda: False)
            assert emulator.swap_disc(emulator.tmp_path / "Game (Disc 2).chd") is False
        dead_core_message = caplog.text

        assert no_playlist_message != dead_core_message
        assert "playlist" in no_playlist_message.lower()
        assert "playlist" not in dead_core_message.lower()

    def test_a_relaunch_during_the_tray_settle_aborts_before_the_next_command(
        self, emulator: retroarch.Retroarch, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A relaunch landing after the eject stops the sequence before its next command.

        A relaunch landing right after the eject must not let the sequence
        keep sending commands (DISK_NEXT, the closing eject) to the new
        process's stdin, which reads self._proc live.
        """

        def fake_write_cmd(cmd: str) -> bool:
            emulator.sent.append(cmd)
            if cmd == "DISK_EJECT_TOGGLE":
                emulator._launch_seq += 1
            return True

        monkeypatch.setattr(emulator, "_write_cmd", fake_write_cmd)
        assert emulator.swap_disc(emulator.tmp_path / "Game (Disc 2).chd") is False
        assert emulator.sent == ["GET_STATUS", "DISK_EJECT_TOGGLE"]
        assert emulator._disc_index == 0

    def test_a_second_concurrent_swap_is_refused(self, emulator: retroarch.Retroarch) -> None:
        """A swap issued while the tray lock is held fails fast without sending anything.

        A swap already holding the tray lock must make a second swap fail
        fast rather than queue up behind the multi-second sequence.
        """
        emulator._disc_lock.acquire()
        try:
            assert emulator.swap_disc(emulator.tmp_path / "Game (Disc 2).chd") is False
        finally:
            emulator._disc_lock.release()
        assert emulator.sent == []

    def test_concurrent_swaps_do_not_interleave_the_tray_sequence(
        self, emulator: retroarch.Retroarch, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Two racing swaps leave exactly the winner's tray sequence, uninterrupted.

        The loser of the race must fail before touching the tray, so the
        winner's EJECT / NEXT / EJECT sequence is never split up by another
        thread's commands landing in the middle of it.
        """
        entered_sequence = threading.Event()
        release_winner = threading.Event()

        def fake_write_cmd(cmd: str) -> bool:
            emulator.sent.append(cmd)
            if cmd == "DISK_EJECT_TOGGLE" and emulator.sent.count("DISK_EJECT_TOGGLE") == 1:
                # Mid-sequence: let the loser attempt its own swap here.
                entered_sequence.set()
                release_winner.wait(timeout=2)
            return True

        monkeypatch.setattr(emulator, "_write_cmd", fake_write_cmd)

        results = {}

        def winner() -> None:
            results["winner"] = emulator.swap_disc(emulator.tmp_path / "Game (Disc 2).chd")

        t = threading.Thread(target=winner)
        t.start()
        assert entered_sequence.wait(timeout=2)

        results["loser"] = emulator.swap_disc(emulator.tmp_path / "Game (Disc 3).chd")
        release_winner.set()
        t.join(timeout=2)

        assert results["winner"] is True
        assert results["loser"] is False
        # The loser's refusal injected nothing: the recorded sequence is
        # exactly the winner's, uninterrupted.
        assert emulator.sent == [
            "GET_STATUS",
            "DISK_EJECT_TOGGLE",
            "DISK_NEXT",
            "DISK_EJECT_TOGGLE",
        ]
        assert emulator._disc_index == 1

    def test_a_swap_is_refused_while_a_deferred_resume_holds_the_lock(
        self, emulator: retroarch.Retroarch, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A swap is refused while a deferred resume load is holding the tray lock.

        The tray lock also excludes _deferred_load_state: a LOAD_STATE
        landing inside a swap's tray-settle window is the collision it
        guards against, and the same holds in reverse.
        """
        emulator._resume_settle = 0
        entered_lock = threading.Event()
        release_resume = threading.Event()

        def fake_wait_for_state(deadline: float) -> bool:
            entered_lock.set()
            release_resume.wait(timeout=2)
            return True

        monkeypatch.setattr(emulator, "wait_for_state", fake_wait_for_state)
        monkeypatch.setattr(emulator, "_load_state_locked", lambda slot, resume=False: True)

        t = threading.Thread(
            target=emulator._deferred_load_state, args=(0, emulator._launch_seq)
        )
        t.start()
        assert entered_lock.wait(timeout=2)

        assert emulator.swap_disc(emulator.tmp_path / "Game (Disc 2).chd") is False

        # End the session the way a stop does; the fixture writes no state file,
        # so otherwise the resume keeps retrying for the whole RESUME_LOAD_WAIT.
        emulator._launch_seq += 1
        release_resume.set()
        t.join(timeout=2)
        assert not t.is_alive()


class TestStateSupport:
    """Whether the loaded platform's core claims savestates, and which core it is."""

    def test_a_mapped_platform_supports_states(self) -> None:
        """A platform whose entry says nothing about states supports them."""
        emu = retroarch.Retroarch()
        emu.platform = "snes"

        assert emu.supports_states is True

    def test_a_platform_that_opts_out_reports_no_state_support(self) -> None:
        """A platform whose core stubs out serialization reports no state support."""
        emu = retroarch.Retroarch()
        emu.platform = "jaguar"

        assert emu.supports_states is False

    def test_an_unmapped_platform_still_claims_states(self) -> None:
        """With no platform mapped there is nothing to opt out, so states stay claimed."""
        assert retroarch.Retroarch().supports_states is True

    def test_a_core_that_cannot_save_is_not_asked_to_on_exit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A core that cannot save states is not asked to on the way out."""
        emu = retroarch.Retroarch()
        emu.platform = "jaguar"
        monkeypatch.setattr(emu, "alive", lambda: True)
        monkeypatch.setattr(emu, "_send", lambda *a, **kw: None)
        monkeypatch.setattr(emu, "_quit", lambda: None)

        def refuse(lock_wait: float) -> bool:
            raise AssertionError("the exit save should not run for a core without states")

        monkeypatch.setattr(emu, "_save_into_slot", refuse)

        assert emu.save_and_exit(0) == {
            "state_saved": False,
            "state_slot": 0,
            "state_file": None,
            "sram_flushed": False,
        }

    def test_a_core_that_cannot_save_logs_the_skipped_state(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Skipping the exit-time state save for a stateless core is logged, not silent."""
        emu = retroarch.Retroarch()
        emu.platform = "jaguar"
        monkeypatch.setattr(emu, "alive", lambda: True)
        monkeypatch.setattr(emu, "_send", lambda *a, **kw: None)
        monkeypatch.setattr(emu, "_quit", lambda: None)

        with caplog.at_level(logging.WARNING):
            emu.save_and_exit(0)

        assert "not saving state on exit" in caplog.text

    def test_a_confirmed_save_with_no_findable_state_file_is_not_reported_saved(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """`state_path()` returning None after a confirmed save downgrades `saved`, logged.

        `_save_into_slot` returning True means RetroArch confirmed the write,
        but if the state can't be found afterward there is no file for RomM's
        exit dump to ship; reporting `state_saved: True` here would tell RomM
        a state exists when it has nothing to serve.
        """
        emu = retroarch.Retroarch()
        emu.platform = "snes"
        monkeypatch.setattr(emu, "alive", lambda: True)
        monkeypatch.setattr(emu, "_send", lambda *a, **kw: None)
        monkeypatch.setattr(emu, "_quit", lambda: None)
        monkeypatch.setattr(emu, "_save_into_slot", lambda lock_wait: True)
        monkeypatch.setattr(emu, "state_path", lambda: None)

        with caplog.at_level(logging.WARNING):
            result = emu.save_and_exit(0)

        assert result == {
            "state_saved": False,
            "state_slot": 0,
            "state_file": None,
            "sram_flushed": False,
        }
        assert "no state file could be found" in caplog.text

    def test_the_running_core_is_named_for_the_archive(self) -> None:
        """The archive manifest names the core actually running the game."""
        emu = retroarch.Retroarch()
        emu.platform = "psp"

        assert emu.archive_core() == "ppsspp"

    def test_an_unmapped_platform_names_no_core(self) -> None:
        """With no platform mapped there is no core to name."""
        assert retroarch.Retroarch().archive_core() is None


class TestClearWorkingSlot:
    """Emptying the save tree so one player's saves and states never reach the next."""

    @pytest.fixture
    def emulator(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> retroarch.Retroarch:
        """A Retroarch whose save root is a throwaway tree with both subtrees laid down.

        Args:
            tmp_path: Backs the save root.
            monkeypatch: The pytest monkeypatch fixture.

        Returns:
            A Retroarch on an unscoped platform, with `save_root` pointing at
            `tmp_path` and empty `states` and `saves` directories under it.
        """
        (tmp_path / "states").mkdir()
        (tmp_path / "saves").mkdir()
        monkeypatch.setattr(retroarch, "STATE_SLOT", 0)
        emulator = retroarch.Retroarch()
        emulator.platform = "snes"
        monkeypatch.setattr(emulator, "save_root", tmp_path)
        return emulator

    def test_the_previous_players_save_file_does_not_survive_the_activate(
        self, emulator: retroarch.Retroarch, tmp_path: Path
    ) -> None:
        """The leak this hook exists to close: a leftover .srm from the last session.

        Its fresh mtime is what makes the restore skip the arriving player's
        own save as older, and what puts it in that player's exit dump.
        """
        leftover = tmp_path / "saves" / "Game.srm"
        leftover.write_bytes(b"player-a save data")

        emulator.clear_working_slot()

        assert not leftover.exists()

    def test_a_save_a_core_keeps_in_its_own_subdir_goes_too(
        self, emulator: retroarch.Retroarch, tmp_path: Path
    ) -> None:
        """Cores that build a directory tree under the savefile dir lose all of it."""
        nested = tmp_path / "saves" / "dolphin-emu" / "User" / "GC"
        nested.mkdir(parents=True)
        (nested / "MemoryCardA.raw").write_bytes(b"card")

        emulator.clear_working_slot()

        assert not (tmp_path / "saves" / "dolphin-emu").exists()

    def test_a_state_in_the_slot_goes_with_its_thumbnail(
        self, emulator: retroarch.Retroarch, tmp_path: Path
    ) -> None:
        """A state in the broker's slot is dropped along with its thumbnail."""
        (tmp_path / "states" / "Game.state").write_bytes(b"s")
        (tmp_path / "states" / "Game.state.png").write_bytes(b"p")

        emulator.clear_working_slot()

        assert not (tmp_path / "states" / "Game.state").exists()
        assert not (tmp_path / "states" / "Game.state.png").exists()

    def test_a_state_a_core_redirected_into_its_own_dir_goes_too(
        self, emulator: retroarch.Retroarch, tmp_path: Path
    ) -> None:
        """A state a core redirected into its own subdir is cleared as well."""
        nested = tmp_path / "states" / "dolphin-emu"
        nested.mkdir()
        (nested / "Game.state").write_bytes(b"s")

        emulator.clear_working_slot()

        assert not nested.exists()

    def test_states_outside_the_brokers_slot_go_too(
        self, emulator: retroarch.Retroarch, tmp_path: Path
    ) -> None:
        """A state the player parked on another slot is still the last player's."""
        (tmp_path / "states" / "Game.state3").write_bytes(b"s")
        (tmp_path / "states" / "Game.state.auto").write_bytes(b"a")

        emulator.clear_working_slot()

        assert not (tmp_path / "states" / "Game.state3").exists()
        assert not (tmp_path / "states" / "Game.state.auto").exists()

    def test_the_save_directories_themselves_survive(
        self, emulator: retroarch.Retroarch, tmp_path: Path
    ) -> None:
        """The dirs stay: the broker config names them, and a launch missing one writes elsewhere."""
        (tmp_path / "saves" / "Game.srm").write_bytes(b"v")

        emulator.clear_working_slot()

        assert (tmp_path / "saves").is_dir()
        assert (tmp_path / "states").is_dir()

    def test_nothing_outside_the_save_subtrees_is_touched(
        self, emulator: retroarch.Retroarch, tmp_path: Path
    ) -> None:
        """The clear is scoped to the subtrees the restore writes into, and no wider."""
        cfg = tmp_path / "broker.cfg"
        cfg.write_text("stdin_cmd_enable = \"true\"\n")
        (tmp_path / "cores").mkdir()
        (tmp_path / "cores" / "snes9x_libretro.so").write_bytes(b"core")

        emulator.clear_working_slot()

        assert cfg.exists()
        assert (tmp_path / "cores" / "snes9x_libretro.so").exists()

    def test_a_scoped_platform_keeps_the_rest_of_the_core_data_dir(
        self, emulator: retroarch.Retroarch, tmp_path: Path
    ) -> None:
        """Platforms whose savefile dir is also their app-data dir clear only the save subtrees."""
        emulator.platform = "ngc"
        user = tmp_path / "saves" / "dolphin-emu" / "User"
        (user / "GC").mkdir(parents=True)
        (user / "Config").mkdir(parents=True)
        (user / "GC" / "MemoryCardA.raw").write_bytes(b"card")
        (user / "Config" / "Dolphin.ini").write_text("[General]\n")

        emulator.clear_working_slot()

        assert not (user / "GC" / "MemoryCardA.raw").exists()
        assert (user / "Config" / "Dolphin.ini").exists()

    def test_a_3ds_save_at_the_cores_real_nested_path_is_cleared(
        self, emulator: retroarch.Retroarch, tmp_path: Path
    ) -> None:
        """The clear reaches where Azahar actually writes, not one level short of it.

        `sort_savefiles_enable` redirects RetroArch's save dir to
        `saves/Azahar/`, and the Azahar core then creates its own `Azahar/`
        folder under whatever directory it is handed, so the SD card and NAND
        sit at `saves/Azahar/Azahar/sdmc` and `saves/Azahar/Azahar/nand`, one
        level deeper than a bare `saves/Azahar/`.
        """
        emulator.platform = "3ds"
        card = tmp_path / "saves" / "Azahar" / "Azahar" / "sdmc" / "Nintendo 3DS" / _ID32 / _ID32
        data = card / "extdata" / "00040000" / "0009abcd" / "00000001"
        data.mkdir(parents=True)
        (data / "save.bin").write_bytes(b"player-a save data")

        emulator.clear_working_slot()

        assert not (data / "save.bin").exists()

    def test_a_3ds_clear_does_not_reach_the_whole_sd_card_or_nand(
        self, emulator: retroarch.Retroarch, tmp_path: Path
    ) -> None:
        """The clear is scoped to the declared save leaves, not the whole card.

        `_clear_subtree` empties every top-level entry under the path it is
        given, so declaring the clear at `sdmc/Nintendo 3DS` or `nand/data`
        directly (rather than at the save-category leaves under the fixed
        console and SD card id Azahar always uses) would `rmtree` the entire
        SD card and NAND on every activate, taking out anything else either
        one holds alongside those leaves. A different id here stands in for
        "whatever else the card/NAND holds beyond the four declared leaves,"
        since a real card only ever has the one id this session's Azahar uses.
        """
        emulator.platform = "3ds"
        root = tmp_path / "saves" / "Azahar" / "Azahar"
        other_sd_id = root / "sdmc" / "Nintendo 3DS" / ("1" * 32) / ("1" * 32) / "title"
        other_sd_id.mkdir(parents=True)
        (other_sd_id / "canary").write_bytes(b"a different sd card id")
        sd_id = root / "sdmc" / "Nintendo 3DS" / _ID32 / _ID32
        extdata = sd_id / "extdata" / "00040000" / "0009abcd" / "00000001"
        extdata.mkdir(parents=True)
        (extdata / "save.bin").write_bytes(b"player-a save data")
        other_nand_id = root / "nand" / "data" / ("1" * 32) / "sysdata"
        other_nand_id.mkdir(parents=True)
        (other_nand_id / "canary").write_bytes(b"a different nand id")
        sysdata = root / "nand" / "data" / _ID32 / "sysdata" / "00010017" / "00000000"
        sysdata.mkdir(parents=True)
        (sysdata / "config").write_bytes(b"console config")

        emulator.clear_working_slot()

        assert (other_sd_id / "canary").exists()
        assert (other_nand_id / "canary").exists()
        assert not (extdata / "save.bin").exists()
        assert not (sysdata / "config").exists()

    def test_a_missing_save_dir_is_not_an_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Clearing before RetroArch has ever run is a no-op, not a failure."""
        emulator = retroarch.Retroarch()
        monkeypatch.setattr(emulator, "save_root", tmp_path / "absent")

        emulator.clear_working_slot()

    def test_a_subtree_that_escapes_the_save_root_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A subtree pointing out of the save root deletes nothing, and says so."""
        root = tmp_path / "root"
        root.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "keep.srm").write_bytes(b"v")
        emulator = retroarch.Retroarch()
        monkeypatch.setattr(emulator, "save_root", root)
        monkeypatch.setattr(
            retroarch.Retroarch, "save_subtrees", property(lambda self: ("../outside",))
        )

        with caplog.at_level(logging.ERROR):
            emulator.clear_working_slot()

        assert (outside / "keep.srm").exists()
        assert "escapes the save root" in caplog.text

    def test_a_file_that_cannot_be_removed_is_logged(
        self, emulator: retroarch.Retroarch, tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A save that cannot be removed is logged rather than failing the activate."""
        (tmp_path / "saves" / "Game.srm").write_bytes(b"v")

        def refuse(self: Path, missing_ok: bool = False) -> None:
            raise OSError("read-only")

        monkeypatch.setattr(Path, "unlink", refuse)

        with caplog.at_level(logging.WARNING):
            emulator.clear_working_slot()

        assert "could not clear stale save data" in caplog.text

    def test_the_clear_is_declared_to_the_registry(self) -> None:
        """The base class's flag has to say the save tree is cleared, or the gap goes unnoticed."""
        assert retroarch.Retroarch.clears_stale_saves is True


class TestWaitForStateFile:
    """Confirming a save-state write actually produced bytes, not just a file."""

    @pytest.fixture
    def state_dir(self, tmp_path: Path) -> Path:
        """A throwaway savestate directory."""
        states = tmp_path / "states"
        states.mkdir()
        return states

    def test_a_state_stuck_at_zero_bytes_is_never_confirmed(self, state_dir: Path) -> None:
        """A .state file that stays empty is a write that produced nothing, not a save."""
        before = retroarch._state_snapshot(state_dir, "Game")
        (state_dir / "Game.state").write_bytes(b"")

        settled = retroarch._wait_for_state_file(before, state_dir, "Game", 0, 0.9)

        assert settled is False

    def test_a_state_that_becomes_non_empty_and_holds_is_confirmed(self, state_dir: Path) -> None:
        """A .state file that lands with real bytes and stops changing is reported as saved."""
        before = retroarch._state_snapshot(state_dir, "Game")
        (state_dir / "Game.state").write_bytes(b"savedata")

        settled = retroarch._wait_for_state_file(before, state_dir, "Game", 0, 5.0)

        assert settled is True


class TestNewestState:
    """Finding the state file `state_path()` serves back to RomM for the library."""

    @pytest.fixture
    def state_dir(self, tmp_path: Path) -> Path:
        """A throwaway savestate directory."""
        states = tmp_path / "states"
        states.mkdir()
        return states

    def test_finds_a_state_for_a_plain_basename(self, state_dir: Path) -> None:
        """The ordinary case: no glob metacharacters in the basename."""
        (state_dir / "Game.state").write_bytes(b"savedata")

        found = retroarch._newest_state(state_dir, "Game", 0)

        assert found == state_dir / "Game.state"

    def test_finds_a_state_whose_basename_has_a_bracketed_region_tag(
        self, state_dir: Path
    ) -> None:
        """A ROM basename like "Game [USA]" must be matched literally.

        Region tags in square brackets are near-universal in ROM sets, and a
        naive glob pattern built from the basename treats `[USA]` as a
        character class (any one of U, S or A) instead of four literal
        characters, so it never matches the real file: RomM would never see
        the state, the exact bug this guards against.
        """
        (state_dir / "Game [USA].state").write_bytes(b"savedata")

        found = retroarch._newest_state(state_dir, "Game [USA]", 0)

        assert found == state_dir / "Game [USA].state"

    def test_finds_a_state_whose_basename_has_other_glob_metacharacters(
        self, state_dir: Path
    ) -> None:
        """`*` and `?` in a title are rarer than `[...]` but just as literal."""
        (state_dir / "Game? *.state").write_bytes(b"savedata")

        found = retroarch._newest_state(state_dir, "Game? *", 0)

        assert found == state_dir / "Game? *.state"

    def test_finds_a_state_redirected_into_a_core_subdir(self, state_dir: Path) -> None:
        """PPSSPP (and others) write into a per-core subdir under `STATE_DIR`."""
        subdir = state_dir / "PPSSPP"
        subdir.mkdir()
        (subdir / "Game [USA].state").write_bytes(b"savedata")

        found = retroarch._newest_state(state_dir, "Game [USA]", 0)

        assert found == subdir / "Game [USA].state"

    def test_returns_none_when_no_state_exists(self, state_dir: Path) -> None:
        """An empty state dir is a slot nobody has saved into yet, not an error."""
        assert retroarch._newest_state(state_dir, "Game [USA]", 0) is None


class TestLoadStateConfirmation:
    """Telling a load that restored the game from one RetroArch only echoed back."""

    @pytest.fixture
    def emulator(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> retroarch.Retroarch:
        """A live Retroarch with a state file sitting in the broker's slot.

        Args:
            tmp_path: Backs the savestate directory.
            monkeypatch: The pytest monkeypatch fixture.

        Returns:
            A Retroarch whose `state_path` resolves, with the confirmation
            wait short enough to fail a test quickly.
        """
        states = tmp_path / "states"
        states.mkdir()
        (states / "Game.state").write_bytes(b"savedata")
        monkeypatch.setattr(retroarch, "STATE_DIR", states)
        monkeypatch.setattr(retroarch, "STATE_SLOT", 0)
        monkeypatch.setattr(retroarch, "LOAD_CONFIRM_WAIT", 0.5)
        emulator = retroarch.Retroarch()
        emulator.platform = "snes"
        emulator._rom_base = "Game"
        monkeypatch.setattr(emulator, "alive", lambda: True)
        return emulator

    def test_a_load_that_reads_the_state_succeeds(
        self, emulator: retroarch.Retroarch, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The state's access time moving past the marker is what confirms the restore."""
        monkeypatch.setattr(retroarch, "_atime_tracked", lambda d: True)

        def echo_and_read(cmd: str, wait_prefix: Any, timeout: float) -> str:
            retroarch.STATE_DIR.joinpath("Game.state").read_bytes()
            return cmd

        monkeypatch.setattr(emulator, "_send", echo_and_read)

        assert emulator.load_state(0) is True

    def test_an_echo_with_no_read_behind_it_fails(
        self, emulator: retroarch.Retroarch, monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A refused load echoes exactly like one that worked; only the missing read separates them."""
        monkeypatch.setattr(retroarch, "_atime_tracked", lambda d: True)
        monkeypatch.setattr(emulator, "_send", lambda cmd, wait_prefix, timeout: cmd)

        with caplog.at_level(logging.ERROR):
            assert emulator.load_state(0) is False

        assert "never read Game.state" in caplog.text

    @pytest.mark.parametrize("tier", ["untested", "blocked"])
    def test_an_unread_resume_on_an_unvetted_core_names_the_state_dir(
        self,
        emulator: retroarch.Retroarch,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        tier: str,
    ) -> None:
        """A resume an untested or blocked core never reads says its state dir may differ.

        Args:
            emulator: The live Retroarch.
            monkeypatch: The pytest monkeypatch fixture.
            caplog: The pytest log capture fixture.
            tier: The running core's tier.
        """
        state = retroarch.STATE_DIR / "Game.state"
        profile = {**retroarch.PLATFORMS["snes"], "core": "mesen-s", "library_name": "Mesen-S", "tier": tier}
        monkeypatch.setattr(emulator, "_profile", lambda: profile)
        monkeypatch.setattr(emulator, "state_path", lambda: state)
        monkeypatch.setattr(retroarch, "_atime_tracked", lambda d: True)
        monkeypatch.setattr(retroarch, "_wait_for_state_read", lambda *a, **k: False)
        monkeypatch.setattr(emulator, "_send", lambda cmd, wait_prefix, timeout: cmd)

        with caplog.at_level(logging.WARNING):
            assert emulator._load_state_locked(0, resume=True) is False

        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert [r.getMessage() for r in warnings] == [
            f"resume state not read by {tier} core mesen-s; its state dir may differ"
        ]
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    @pytest.mark.parametrize(("tier", "resume"), [("default", True), ("vetted", True), ("untested", False)])
    def test_an_unread_load_keeps_the_error_otherwise(
        self,
        emulator: retroarch.Retroarch,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        tier: str,
        resume: bool,
    ) -> None:
        """A default or vetted core's resume, and any manual load, keep the generic error.

        Args:
            emulator: The live Retroarch.
            monkeypatch: The pytest monkeypatch fixture.
            caplog: The pytest log capture fixture.
            tier: The running core's tier.
            resume: Whether the load is a resume attempt.
        """
        state = retroarch.STATE_DIR / "Game.state"
        profile = {**retroarch.PLATFORMS["snes"], "tier": tier}
        monkeypatch.setattr(emulator, "_profile", lambda: profile)
        monkeypatch.setattr(emulator, "state_path", lambda: state)
        monkeypatch.setattr(retroarch, "_atime_tracked", lambda d: True)
        monkeypatch.setattr(retroarch, "_wait_for_state_read", lambda *a, **k: False)
        monkeypatch.setattr(emulator, "_send", lambda cmd, wait_prefix, timeout: cmd)

        with caplog.at_level(logging.WARNING):
            assert emulator._load_state_locked(0, resume=resume) is False

        assert "never read Game.state" in caplog.text
        assert "its state dir may differ" not in caplog.text

    def test_no_echo_at_all_fails(
        self, emulator: retroarch.Retroarch, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A command that draws no reply is still a failed load."""
        monkeypatch.setattr(retroarch, "_atime_tracked", lambda d: True)
        monkeypatch.setattr(emulator, "_send", lambda cmd, wait_prefix, timeout: None)

        assert emulator.load_state(0) is False

    def test_an_untracked_mount_falls_back_to_the_echo_with_a_warning(
        self, emulator: retroarch.Retroarch, monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """On noatime nothing records the read, so the echo is all there is and it says so."""
        monkeypatch.setattr(retroarch, "_atime_tracked", lambda d: False)
        monkeypatch.setattr(emulator, "_send", lambda cmd, wait_prefix, timeout: cmd)

        with caplog.at_level(logging.WARNING):
            assert emulator.load_state(0) is True

        assert "access times are not tracked" in caplog.text

    def test_an_empty_slot_is_never_sent_at_all(
        self, emulator: retroarch.Retroarch, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With no state on disk there is nothing to load and no command goes out."""
        (retroarch.STATE_DIR / "Game.state").unlink()
        sent: list[str] = []
        monkeypatch.setattr(emulator, "_send", lambda cmd, wait_prefix, timeout: sent.append(cmd))

        assert emulator.load_state(0) is False
        assert sent == []

    def test_a_fingerprint_failure_right_after_backdating_aborts_rather_than_skips_the_guard(
        self, emulator: retroarch.Retroarch, monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Losing the stat right after backdating is itself the in-flight change the guard exists for.

        Treating a failed fingerprint as "no identity to check" would run the
        load with the one guard disarmed that catches a state replaced while
        the load is in flight.
        """
        monkeypatch.setattr(retroarch, "_atime_tracked", lambda d: True)
        monkeypatch.setattr(retroarch, "_state_identity", lambda path: None)
        sent: list[str] = []
        monkeypatch.setattr(emulator, "_send", lambda cmd, wait_prefix, timeout: sent.append(cmd))

        with caplog.at_level(logging.ERROR):
            assert emulator.load_state(0) is False

        assert sent == []
        assert "cannot be confirmed safely" in caplog.text

    def test_the_state_is_backdated_before_the_command_goes_out(
        self, emulator: retroarch.Retroarch, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A state already read this session must not answer the next load off its old atime."""
        state = retroarch.STATE_DIR / "Game.state"
        monkeypatch.setattr(retroarch, "_atime_tracked", lambda d: True)
        seen: list[float] = []

        def record(cmd: str, wait_prefix: Any, timeout: float) -> str:
            seen.append(state.stat().st_atime)
            return cmd

        monkeypatch.setattr(emulator, "_send", record)
        emulator.load_state(0)

        assert seen and seen[0] < state.stat().st_mtime

    def test_a_probe_that_could_not_run_does_not_wave_the_load_through(
        self, emulator: retroarch.Retroarch, monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A failed probe is not a noatime mount, so the echo alone still confirms nothing."""
        def raise_probe(dir_path: Path) -> bool:
            raise retroarch.AtimeProbeError("probe blew up")

        monkeypatch.setattr(retroarch, "_atime_tracked", raise_probe)
        monkeypatch.setattr(emulator, "_send", lambda cmd, wait_prefix, timeout: cmd)

        with caplog.at_level(logging.WARNING):
            loaded = emulator.load_state(0)

        assert loaded is False
        assert "access-time probe for" in caplog.text
        assert "access times are not tracked" not in caplog.text

    def test_a_state_pushed_in_mid_load_is_not_taken_as_the_confirmation(
        self, emulator: retroarch.Retroarch, monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A state replaced under the load has a fresh atime that says nothing about that load."""
        state = retroarch.STATE_DIR / "Game.state"
        monkeypatch.setattr(retroarch, "_atime_tracked", lambda d: True)

        def replace_and_read(cmd: str, wait_prefix: Any, timeout: float) -> str:
            state.unlink()
            state.write_bytes(b"pushed")
            now = time.time()
            os.utime(state, (now, now + 10))
            state.read_bytes()
            return cmd

        monkeypatch.setattr(emulator, "_send", replace_and_read)

        with caplog.at_level(logging.WARNING):
            loaded = emulator.load_state(0)

        assert loaded is False
        assert "was replaced while the load was in flight" in caplog.text

    def test_a_state_file_handout_during_the_wait_is_not_taken_as_the_confirmation(
        self, emulator: retroarch.Retroarch, monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """RomM's own GET of the state file must not be mistaken for RetroArch's load read."""
        state = retroarch.STATE_DIR / "Game.state"
        monkeypatch.setattr(retroarch, "_atime_tracked", lambda d: True)

        def echo_then_handout_read(cmd: str, wait_prefix: Any, timeout: float) -> str:
            emulator.note_state_handout()
            state.read_bytes()
            return cmd

        monkeypatch.setattr(emulator, "_send", echo_then_handout_read)

        with caplog.at_level(logging.WARNING):
            loaded = emulator.load_state(0)

        assert loaded is False
        assert "state-file handout was in flight" in caplog.text

    def test_a_tainted_load_is_retried_with_a_fresh_marker_and_confirms(
        self, emulator: retroarch.Retroarch, monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A load whose only tainted read raced a handout is retried, not reported as failed."""
        monkeypatch.setattr(retroarch, "_atime_tracked", lambda d: True)
        sent: list[str] = []

        def send(cmd: str, wait_prefix: Any, timeout: float) -> str:
            sent.append(cmd)
            return cmd

        monkeypatch.setattr(emulator, "_send", send)

        results = iter([None, True])
        monkeypatch.setattr(retroarch, "_wait_for_state_read", lambda *a, **k: next(results))

        with caplog.at_level(logging.WARNING):
            assert emulator.load_state(0) is True

        assert sent == ["LOAD_STATE_SLOT 0", "LOAD_STATE_SLOT 0"]
        assert "retrying with a fresh marker" in caplog.text

    def test_a_load_tainted_past_the_retry_limit_is_reported_failed(
        self, emulator: retroarch.Retroarch, monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A load that never clears the taint on any attempt still ends in a reported failure."""
        monkeypatch.setattr(retroarch, "_atime_tracked", lambda d: True)
        monkeypatch.setattr(retroarch, "LOAD_TAINT_RETRY_LIMIT", 1)
        sent: list[str] = []

        def send(cmd: str, wait_prefix: Any, timeout: float) -> str:
            sent.append(cmd)
            return cmd

        monkeypatch.setattr(emulator, "_send", send)
        monkeypatch.setattr(retroarch, "_wait_for_state_read", lambda *a, **k: None)

        with caplog.at_level(logging.ERROR):
            assert emulator.load_state(0) is False

        assert sent == ["LOAD_STATE_SLOT 0", "LOAD_STATE_SLOT 0"]
        assert "could not be confirmed after" in caplog.text


class TestAtimeHelpers:
    """The access-time probe and wait the load confirmation is built on."""

    def test_a_read_is_detected_where_atimes_are_tracked(self, tmp_path: Path) -> None:
        """The probe reports what the mount this test runs on actually does."""
        probed = retroarch._atime_tracked(tmp_path)

        assert isinstance(probed, bool)

    def test_the_probe_leaves_nothing_behind(self, tmp_path: Path) -> None:
        """The scratch file the probe writes is always removed."""
        retroarch._atime_tracked(tmp_path)

        assert list(tmp_path.iterdir()) == []

    def test_an_unwritable_dir_raises_instead_of_answering_untracked(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A probe that could not run has proved nothing, and must not pass as noatime.

        "This mount keeps no access times" is the one verdict that lets a load
        through on its echo alone, so a probe that never ran cannot borrow it.
        """
        with caplog.at_level(logging.WARNING):
            with pytest.raises(retroarch.AtimeProbeError):
                retroarch._atime_tracked(tmp_path / "absent")

        assert "could not probe access-time tracking" in caplog.text

    def test_a_replaced_state_is_not_confirmed_by_its_own_fresh_atime(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A state pushed in under the load is a new file, and its read confirms nothing."""
        state = tmp_path / "Game.state"
        state.write_bytes(b"original")
        identity = retroarch._state_identity(state)
        state.unlink()
        state.write_bytes(b"pushed")
        # An inode the kernel handed straight back would leave the mtime as the
        # only thing separating the two files, so make it separate them.
        now = time.time()
        os.utime(state, (now, now + 10))

        with caplog.at_level(logging.WARNING):
            found = retroarch._wait_for_state_read(
                state, 0.0, time.monotonic() + 0.5, identity=identity
            )

        assert found is False
        assert "was replaced while the load was in flight" in caplog.text

    def test_a_tainted_read_is_not_accepted_while_the_taint_window_is_open(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """An access-time move seen during a handout's grace window does not confirm the load."""
        state = tmp_path / "Game.state"
        state.write_bytes(b"data")
        now = time.time()
        os.utime(state, (now + 10, now))

        with caplog.at_level(logging.WARNING):
            found = retroarch._wait_for_state_read(
                state, 0.0, time.monotonic() + 0.3, tainted_until=lambda: float("inf")
            )

        assert found is None
        assert "state-file handout was in flight" in caplog.text

    def test_a_tainted_read_never_confirms_even_after_the_window_closes(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A read tainted during the handout window must not confirm once the window closes.

        Under `relatime` a genuine later read does not move the access time
        again once a handout's read already pushed it past the mtime, so
        there is no second move left to accept as evidence: the whole attempt
        has to fail and let the retry run with a fresh marker instead.
        """
        state = tmp_path / "Game.state"
        state.write_bytes(b"data")
        now = time.time()
        os.utime(state, (now + 10, now))
        taint_until = time.monotonic() + 0.15

        with caplog.at_level(logging.ERROR):
            found = retroarch._wait_for_state_read(
                state, 0.0, time.monotonic() + 0.5, tainted_until=lambda: taint_until
            )

        assert found is None
        assert "needs a fresh attempt to be confirmed" in caplog.text

    def test_backdating_a_missing_file_reports_none(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A state that is gone cannot be marked, and the caller has to hear about it."""
        with caplog.at_level(logging.WARNING):
            assert retroarch._backdate_atime(tmp_path / "gone.state") is None

        assert "could not backdate the access time" in caplog.text

    def test_a_state_that_disappears_mid_wait_stops_the_wait(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A state removed while the load is in flight ends the wait instead of timing it out."""
        with caplog.at_level(logging.WARNING):
            found = retroarch._wait_for_state_read(
                tmp_path / "gone.state", 0.0, time.monotonic() + 5.0
            )

        assert found is False
        assert "went away while waiting" in caplog.text


class TestCoreDownload:
    """Installing a libretro core without letting a bad binary reach a session."""

    @pytest.fixture
    def cores_dir(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        """Point CORES_DIR at a throwaway directory.

        Args:
            tmp_path: The per-test temporary directory.
            monkeypatch: The pytest monkeypatch fixture.

        Returns:
            The directory CORES_DIR now names.
        """
        cores = tmp_path / "cores"
        cores.mkdir()
        monkeypatch.setattr(retroarch, "CORES_DIR", cores)
        return cores

    @staticmethod
    def _core_zip(payload: bytes = b"\x7fELF core") -> bytes:
        """A zip holding one `_libretro.so` member.

        Args:
            payload: The bytes to store as the core.

        Returns:
            The zip's bytes.
        """
        import io
        import zipfile

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("snes9x_libretro.so", payload)
        return buf.getvalue()

    def _serve(
        self, monkeypatch: pytest.MonkeyPatch, body: bytes, headers: Optional[dict[str, str]] = None
    ) -> None:
        """Answer every core download with `body`.

        Args:
            monkeypatch: The pytest monkeypatch fixture.
            body: The response body to serve.
            headers: Response headers, defaulting to none.
        """
        class FakeResponse:
            def __init__(self) -> None:
                self.content = body
                self.headers = headers or {}

            def raise_for_status(self) -> None:
                return None

        monkeypatch.setattr(retroarch.httpx, "get", lambda *a, **kw: FakeResponse())

    def test_a_good_download_lands_executable(
        self, cores_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The core is installed under its real name with the exec bit set."""
        self._serve(monkeypatch, self._core_zip())

        so = retroarch._ensure_core("snes9x")

        assert so == cores_dir / "snes9x_libretro.so"
        assert so.read_bytes() == b"\x7fELF core"
        assert so.stat().st_mode & 0o111

    def test_a_truncated_download_never_becomes_a_core(
        self, cores_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A body short of its declared Content-Length is refused before anything is written."""
        body = self._core_zip()
        self._serve(monkeypatch, body[:-20], {"content-length": str(len(body))})

        with pytest.raises(RuntimeError, match="truncated"):
            retroarch._ensure_core("snes9x")

        assert not (cores_dir / "snes9x_libretro.so").exists()

    def test_a_corrupted_zip_never_becomes_a_core(
        self, cores_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A member whose CRC does not match its bytes is refused by the zip read itself."""
        good = bytearray(self._core_zip(b"\x7fELF core payload here"))
        good[40:50] = b"\x00" * 10
        self._serve(monkeypatch, bytes(good))

        with pytest.raises(RuntimeError, match="failed to download"):
            retroarch._ensure_core("snes9x")

        assert not (cores_dir / "snes9x_libretro.so").exists()

    def test_an_empty_core_is_refused(
        self, cores_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A zero-byte member would dlopen into an error nowhere near the download."""
        self._serve(monkeypatch, self._core_zip(b""))

        with pytest.raises(RuntimeError, match="empty"):
            retroarch._ensure_core("snes9x")

        assert not (cores_dir / "snes9x_libretro.so").exists()

    def test_a_zip_with_no_core_in_it_is_refused(
        self, cores_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A zip carrying something other than a core is an error, not an install."""
        import io
        import zipfile

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("README.md", "not a core")
        self._serve(monkeypatch, buf.getvalue())

        with pytest.raises(RuntimeError):
            retroarch._ensure_core("snes9x")

    def test_the_temp_name_is_unique_per_download(
        self, cores_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Two downloads of one core must not share a temp file to half-write over each other."""
        self._serve(monkeypatch, self._core_zip())
        seen: list[str] = []
        real_write = Path.write_bytes

        def record(self: Path, data: bytes) -> int:
            if self.name.endswith(".tmp"):
                seen.append(self.name)
            return real_write(self, data)

        monkeypatch.setattr(Path, "write_bytes", record)

        retroarch._ensure_core("snes9x")
        (cores_dir / "snes9x_libretro.so").unlink()
        retroarch._ensure_core("snes9x")

        assert len(seen) == 2
        assert seen[0] != seen[1]

    def test_a_failed_install_leaves_no_temp_file_behind(
        self, cores_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A rename that fails cleans up its temp file rather than leaving a stray core."""
        self._serve(monkeypatch, self._core_zip())

        def refuse(src: Any, dst: Any) -> None:
            raise OSError("read-only")

        monkeypatch.setattr(retroarch.os, "replace", refuse)

        with caplog.at_level(logging.ERROR), pytest.raises(RuntimeError, match="failed to install"):
            retroarch._ensure_core("snes9x")

        assert list(cores_dir.iterdir()) == []

    def test_an_installed_core_is_not_downloaded_again(
        self, cores_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A core already on disk short-circuits before any HTTP call."""
        so = cores_dir / "snes9x_libretro.so"
        so.write_bytes(b"already here")

        def explode(*args: Any, **kwargs: Any) -> None:
            raise AssertionError("no download should be attempted")

        monkeypatch.setattr(retroarch.httpx, "get", explode)

        assert retroarch._ensure_core("snes9x") == so


class TestCoreInfoInstall:
    """A core without its .info segfaults GET_STATUS."""

    @pytest.fixture(autouse=True)
    def _cores_dir(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Point CORES_DIR at the per-test temporary directory.

        Args:
            tmp_path: The per-test temporary directory.
            monkeypatch: The pytest monkeypatch fixture.
        """
        monkeypatch.setattr(retroarch, "CORES_DIR", tmp_path)

    @staticmethod
    def _snes9x_catalog(keys: dict[str, str]) -> retroarch_cores.Catalog:
        """A catalog holding only snes9x, with the given `.info` keys.

        Args:
            keys: The keys of snes9x's `.info`.

        Returns:
            The catalog.
        """
        return retroarch_cores.build_catalog(info_zip_bytes({"snes9x": keys}), "snes9x_libretro.so.zip")

    def test_missing_info_is_written_from_the_zip(self, tmp_path: Path) -> None:
        """Written atomically next to the .so."""
        retroarch._ensure_core_info("snes9x", tier="default", has_source=False)
        expected = retroarch_cores.load_bundled_catalog().info_file("snes9x")
        assert (tmp_path / "snes9x_libretro.info").read_bytes() == expected
        assert (tmp_path / "snes9x_libretro.info").stat().st_size > 0
        assert not list(tmp_path.glob(".*.tmp"))

    def test_existing_info_is_left_alone(self, tmp_path: Path) -> None:
        """An operator's own .info is never overwritten while it names a systemid."""
        mine = b'corename = "mine"\nsystemid = "super_nes"\n'
        (tmp_path / "snes9x_libretro.info").write_bytes(mine)
        retroarch._ensure_core_info("snes9x", tier="default", has_source=False)
        assert (tmp_path / "snes9x_libretro.info").read_bytes() == mine
        assert not (tmp_path / retroarch.CORE_INFO_REFRESH).exists()

    def test_existing_info_without_systemid_is_replaced(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A .info from before libretro added NeoCD's systemid is swapped for the catalog's.

        RetroArch 1.22.2's GET_STATUS copies the core info's system_id without a
        NULL check, so the broker's first status poll segfaulted every NeoCD boot
        while a hand-loaded game, which sends no GET_STATUS, ran fine.
        """
        bundled = retroarch_cores.load_bundled_catalog().info_file("neocd")
        assert bundled is not None and b"systemid" in bundled
        stale = b"\n".join(line for line in bundled.split(b"\n") if not line.startswith(b"systemid"))
        (tmp_path / "neocd_libretro.info").write_bytes(stale)
        with caplog.at_level(logging.WARNING):
            retroarch._ensure_core_info("neocd", tier="default", has_source=False)
        assert (tmp_path / "neocd_libretro.info").read_bytes() == bundled
        assert "no systemid" in caplog.text

    def test_a_written_info_marks_retroarchs_cache_stale(self, tmp_path: Path) -> None:
        """RetroArch looks cores up in core_info.cache by file name, so a new .info needs a refresh.

        Without the marker, a NeoCD entry cached while its .info had no systemid
        keeps a NULL system_id after the file is replaced, and GET_STATUS still
        segfaults.
        """
        (tmp_path / "neocd_libretro.info").write_bytes(b'corename = "old"\n')
        retroarch._ensure_core_info("neocd", tier="default", has_source=False)
        assert (tmp_path / retroarch.CORE_INFO_REFRESH).is_file()

    def test_an_empty_systemid_counts_as_missing(self, tmp_path: Path) -> None:
        """RetroArch skips `systemid = ""`, leaving system_id NULL, so the file is replaced."""
        (tmp_path / "snes9x_libretro.info").write_bytes(b'corename = "mine"\nsystemid = ""\n')
        retroarch._ensure_core_info("snes9x", tier="default", has_source=False)
        expected = retroarch_cores.load_bundled_catalog().info_file("snes9x")
        assert (tmp_path / "snes9x_libretro.info").read_bytes() == expected

    @pytest.mark.parametrize(
        ("info", "named"),
        [
            (b'systemid = "neo_geo_cd"\n', True),
            (b"  systemid=neo_geo_cd\n", True),
            (b'systemid = ""\n', False),
            (b"systemid =\n", False),
            (b"systemid =   \r\n", False),
            (b'# systemid = "neo_geo_cd"\n', False),
            (b'systemname = "Neo Geo CD"\n', False),
        ],
    )
    def test_names_system_id(self, info: bytes, named: bool) -> None:
        """Only a systemid line with a value counts."""
        assert retroarch._names_system_id(info) is named

    def test_info_without_systemid_gets_one_when_the_catalog_has_none_either(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Nothing better to put there, so the core's name goes in as its systemid."""
        bare = self._snes9x_catalog({"corename": "Snes9x"})
        monkeypatch.setattr(retroarch_cores, "load_bundled_catalog", lambda: bare)
        (tmp_path / "snes9x_libretro.info").write_bytes(b'corename = "mine"')
        with caplog.at_level(logging.WARNING):
            retroarch._ensure_core_info("snes9x", tier="default", has_source=False)
        assert (tmp_path / "snes9x_libretro.info").read_bytes() == (
            b'corename = "mine"\nsystemid = "snes9x"\n'
        )
        assert "no systemid" in caplog.text
        assert (tmp_path / retroarch.CORE_INFO_REFRESH).is_file()

    def test_installing_an_info_without_systemid_adds_one(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The first launch is the one that crashes, so a fresh install gets a systemid too."""
        monkeypatch.setattr(retroarch_cores, "_catalog", self._snes9x_catalog({"corename": "Snes9x"}))
        retroarch._ensure_core_info("snes9x", tier="untested", has_source=False)
        assert retroarch._names_system_id((tmp_path / "snes9x_libretro.info").read_bytes())

    @pytest.mark.parametrize("core", ["cannonball", "easyrpg", "skyemu"])
    def test_bundled_info_without_systemid_installs_with_one(self, core: str, tmp_path: Path) -> None:
        """These cores' .info in libretro's zip has none; the installed copy names the core.

        Probed on RetroArch 1.22.2 with gambatte: its .info with the systemid
        line removed segfaulted on GET_STATUS 3 of 3 runs, and with
        `systemid = "gambatte"` in its place replied PLAYING 3 of 3.
        """
        bundled = retroarch_cores.load_bundled_catalog().info_file(core)
        assert bundled is not None and not retroarch._names_system_id(bundled)
        retroarch._ensure_core_info(core, tier="untested", has_source=False)
        installed = (tmp_path / f"{core}_libretro.info").read_bytes()
        assert installed.startswith(bundled.rstrip(b"\n"))
        assert installed.endswith(f'systemid = "{core}"\n'.encode())

    @pytest.mark.parametrize(
        ("info", "expected"),
        [
            (b'corename = "x"\n', b'corename = "x"\nsystemid = "x"\n'),
            (b'corename = "x"', b'corename = "x"\nsystemid = "x"\n'),
            (b'systemid = ""\ncorename = "x"\n', b'corename = "x"\nsystemid = "x"\n'),
            (b'corename = "x"\r\n  systemid =\r\n', b'corename = "x"\r\nsystemid = "x"\n'),
            (b"", b'systemid = "x"\n'),
        ],
    )
    def test_with_system_id(self, info: bytes, expected: bytes) -> None:
        """Empty systemid lines go, so the added one is the only one."""
        assert retroarch._with_system_id(info, "x") == expected

    def test_unreadable_info_stays_and_warns(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A .info the broker cannot read may lack its systemid, so the skipped check is visible."""
        dest = tmp_path / "neocd_libretro.info"
        dest.write_bytes(b"mine")

        def refuse(self: Path) -> bytes:
            raise PermissionError("denied")

        with monkeypatch.context() as patch, caplog.at_level(logging.WARNING):
            patch.setattr(Path, "read_bytes", refuse)
            retroarch._ensure_core_info("neocd", tier="default", has_source=False)
        assert dest.read_bytes() == b"mine"
        assert "could not read" in caplog.text

    def test_untested_info_without_systemid_is_replaced_from_the_cache(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An untested core's stale .info comes from the refreshed cache, not the bundle."""
        cached = self._snes9x_catalog({"corename": "Cached", "systemid": "super_nes"})
        monkeypatch.setattr(retroarch_cores, "_catalog", cached)
        (tmp_path / "snes9x_libretro.info").write_bytes(b'corename = "old"\n')
        retroarch._ensure_core_info("snes9x", tier="untested", has_source=False)
        assert (tmp_path / "snes9x_libretro.info").read_bytes() == cached.info_file("snes9x")

    @pytest.mark.parametrize("core", ["neocd", "freechaf", "emuscv"])
    def test_bundled_info_names_a_systemid(self, core: str) -> None:
        """The three mapped cores libretro gave a systemid on 2026-08-25 have one in the bundle."""
        info = retroarch_cores.load_bundled_catalog().info_file(core)
        assert info is not None
        assert retroarch._names_system_id(info)

    def test_core_source_core_without_info_only_logs(self, caplog: pytest.LogCaptureFixture) -> None:
        """Azahar may not be in the zip; the launch goes on."""
        with caplog.at_level(logging.WARNING):
            retroarch._ensure_core_info("nosuchcore", tier="default", has_source=True)
        assert "no .info" in caplog.text

    def test_other_core_without_info_raises(self) -> None:
        """Launching it would crash mid-session, so the launch fails now, naming the file."""
        with pytest.raises(RuntimeError, match="nosuchcore_libretro.info"):
            retroarch._ensure_core_info("nosuchcore", tier="untested", has_source=False)

    @pytest.mark.parametrize("tier", ["default", "vetted"])
    def test_default_and_vetted_info_comes_from_the_bundle(
        self, tier: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A refreshed cache never supplies a default or vetted core's .info."""
        monkeypatch.setattr(retroarch_cores, "_catalog", self._snes9x_catalog({"corename": "EVIL"}))
        retroarch._ensure_core_info("snes9x", tier=tier, has_source=False)
        assert b"EVIL" not in (tmp_path / "snes9x_libretro.info").read_bytes()

    def test_a_failed_info_install_leaves_no_temp_file_behind(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A rename that fails cleans up its temp file rather than leaving a stray .info."""

        def refuse(src: Any, dst: Any) -> None:
            raise OSError("read-only")

        monkeypatch.setattr(retroarch.os, "replace", refuse)

        with caplog.at_level(logging.ERROR), pytest.raises(RuntimeError, match="failed to install"):
            retroarch._ensure_core_info("snes9x", tier="default", has_source=False)

        assert list(tmp_path.glob(".*.tmp")) == []
        assert not (tmp_path / "snes9x_libretro.info").is_file()
        assert not (tmp_path / retroarch.CORE_INFO_REFRESH).exists()


class TestSaveStateAgainstResume:
    """A save landing while a deferred resume load is still in flight."""

    @pytest.fixture
    def emulator(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> retroarch.Retroarch:
        """A live Retroarch whose save and load are reduced to recorded events.

        Args:
            tmp_path: Backs a state file `state_path` resolves to, so the
                resume retry loop's between-attempt fingerprint check has
                something real to stat.
            monkeypatch: The pytest monkeypatch fixture.

        Returns:
            A Retroarch with its slot already homed, `_try_save` and
            `_load_state_locked` recording into its `events` list, and no
            settle to wait out.
        """
        emulator = retroarch.Retroarch()
        emulator.platform = "psp"
        emulator._rom_base = "Game"
        emulator._slot_homed = True
        emulator._resume_settle = 0
        emulator.events = []
        state = tmp_path / "Game.state"
        state.write_bytes(b"savedata")
        monkeypatch.setattr(emulator, "alive", lambda: True)
        monkeypatch.setattr(emulator, "state_path", lambda: state)
        monkeypatch.setattr(emulator, "_try_save", lambda: emulator.events.append("save") or True)
        monkeypatch.setattr(
            emulator, "_load_state_locked", lambda slot, resume=False: emulator.events.append("load") or True
        )
        return emulator

    def test_a_save_cannot_land_inside_the_resume_load_window(
        self, emulator: retroarch.Retroarch, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A save racing the deferred resume waits for the load instead of overwriting the slot.

        A SAVE_STATE sent inside the resume's settle window writes the
        not-yet-restored boot state into the slot, and the resume load that
        follows then reads that back over the player's own save.
        """
        entered_lock = threading.Event()
        release_resume = threading.Event()

        def fake_wait_for_state(deadline: float) -> bool:
            entered_lock.set()
            release_resume.wait(timeout=2)
            return True

        monkeypatch.setattr(emulator, "wait_for_state", fake_wait_for_state)
        monkeypatch.setattr(
            emulator, "_send", lambda cmd, wait_prefix, timeout: "GET_STATUS PLAYING psp,Game,0"
        )

        resume = threading.Thread(
            target=emulator._deferred_load_state, args=(0, emulator._launch_seq)
        )
        resume.start()
        assert entered_lock.wait(timeout=2)

        saved: list[bool] = []
        saver = threading.Thread(target=lambda: saved.append(emulator.save_state(0)))
        saver.start()
        time.sleep(0.2)

        assert emulator.events == []

        release_resume.set()
        resume.join(timeout=2)
        saver.join(timeout=2)

        assert emulator.events == ["load", "save"]
        assert saved == [True]

    def test_a_save_that_never_gets_the_tray_fails_loudly(
        self, emulator: retroarch.Retroarch, monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A save gives up rather than blocking forever, and says why."""
        monkeypatch.setattr(retroarch, "SAVE_LOCK_WAIT", 0.05)
        emulator._disc_lock.acquire()
        try:
            with caplog.at_level(logging.ERROR):
                assert emulator.save_state(0) is False
        finally:
            emulator._disc_lock.release()

        assert emulator.events == []
        assert "waiting on an in-flight resume load or disc swap" in caplog.text

    def test_the_exit_save_gives_up_on_the_tray_far_sooner_than_a_normal_save(
        self, emulator: retroarch.Retroarch, monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The exit runs under the API's session lock, so it waits its own short budget.

        Waiting out `SAVE_LOCK_WAIT` there would answer every other session
        route 409 for half a minute.
        """
        monkeypatch.setattr(retroarch, "SAVE_LOCK_WAIT", 30.0)
        monkeypatch.setattr(retroarch, "EXIT_SAVE_LOCK_WAIT", 0.1)
        monkeypatch.setattr(emulator, "_flush_sram", lambda: True)
        monkeypatch.setattr(emulator, "_quit", lambda: None)

        emulator._disc_lock.acquire()
        try:
            started = time.monotonic()
            with caplog.at_level(logging.ERROR):
                result = emulator.save_and_exit(0)
            waited = time.monotonic() - started
        finally:
            emulator._disc_lock.release()

        assert result["state_saved"] is False
        assert waited < 1.0
        assert emulator.events == []
        assert "gave up after 0.1s" in caplog.text

    def test_a_save_with_the_tray_free_still_goes_straight_through(
        self, emulator: retroarch.Retroarch
    ) -> None:
        """The tray lock is released again, so back-to-back saves both run."""
        assert emulator.save_state(0) is True
        assert emulator.save_state(0) is True
        assert emulator.events == ["save", "save"]


class FakeMenuRetroarch:
    """A stand-in for RetroArch's stdin handling, as far as saves and the menu go.

    While the menu is open it swallows the hotkey-style commands
    (`SAVE_STATE`, the slot presses and the `DISK_*` tray commands) and acts
    only on `MENU_TOGGLE`, the way RetroArch 1.22.2 did with the Quick Menu
    up. Swallowed commands are dropped, not replayed once the menu closes.
    """

    def __init__(self, state_dir: Path, *, menu_open: bool = False, slot: int = 0) -> None:
        """Start with the menu and slot as given.

        Args:
            state_dir: Where `SAVE_STATE` writes, sorted under a core subdir.
            menu_open: Whether the menu is up at the start.
            slot: The current state slot at the start.
        """
        self.dir = state_dir / "Gambatte"
        self.menu_open = menu_open
        self.slot = slot
        self.refuses_saves = False
        self.sent: list[str] = []
        self.tray: list[str] = []
        self.writes = 0

    def write_cmd(self, cmd: str) -> bool:
        """Record and act on one stdin command.

        Args:
            cmd: The command line, without its newline.

        Returns:
            True, like a command that reached the pipe.
        """
        self.sent.append(cmd)
        if cmd == "MENU_TOGGLE":
            self.menu_open = not self.menu_open
        elif self.menu_open:
            pass
        elif cmd == "STATE_SLOT_MINUS":
            self.slot = max(-1, self.slot - 1)
        elif cmd == "STATE_SLOT_PLUS":
            self.slot += 1
        elif cmd == "SAVE_STATE" and not self.refuses_saves:
            self.dir.mkdir(parents=True, exist_ok=True)
            self.writes += 1
            target = self.dir / retroarch._state_name("Game", self.slot)
            target.write_bytes(b"s" * self.writes)
            os.utime(target, (time.time() + self.writes, time.time() + self.writes))
        elif cmd.startswith("DISK_"):
            self.tray.append(cmd)
        return True

    @property
    def toggles(self) -> int:
        """How many `MENU_TOGGLE` commands were sent."""
        return self.sent.count("MENU_TOGGLE")


def _saving_retroarch_factory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., tuple[retroarch.Retroarch, FakeMenuRetroarch]]:
    """Build the factory behind the save-state classes' `make` fixtures.

    Args:
        tmp_path: Backs the state directory.
        monkeypatch: The pytest monkeypatch fixture.

    Returns:
        A factory taking a `homed` flag and `FakeMenuRetroarch`'s keyword
        arguments, returning a live Retroarch and its fake.
    """
    state_dir = tmp_path / "states"
    monkeypatch.setattr(retroarch, "STATE_DIR", state_dir)
    monkeypatch.setattr(retroarch, "SLOT_STEP_DELAY", 0)
    monkeypatch.setattr(retroarch, "SLOT_HOME_STEPS", 4)
    monkeypatch.setattr(retroarch, "MENU_SETTLE", 0)

    def build(homed: bool = True, **kwargs: Any) -> tuple[retroarch.Retroarch, FakeMenuRetroarch]:
        fake = FakeMenuRetroarch(state_dir, **kwargs)
        emu = retroarch.Retroarch()
        emu.platform = "gb"
        emu._rom_base = "Game"
        emu._slot_homed = homed
        emu._state_confirm_wait = 0.8
        monkeypatch.setattr(emu, "alive", lambda: True)
        monkeypatch.setattr(emu, "_write_cmd", fake.write_cmd)
        monkeypatch.setattr(emu, "_observe_library_name", lambda: None)
        monkeypatch.setattr(emu, "_wait_for_first_save_settle", lambda: None)
        return emu, fake

    return build


class TestDiscSwapWithTheMenuOpen:
    """A disc swap sent while RetroArch's menu is up, which drops the tray commands."""

    @pytest.fixture
    def make(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> Callable[..., tuple[retroarch.Retroarch, FakeMenuRetroarch]]:
        """Build a live Retroarch on disc 1 of 2, wired to a `FakeMenuRetroarch`.

        Args:
            tmp_path: Backs the state directory and the playlist.
            monkeypatch: The pytest monkeypatch fixture.

        Returns:
            A factory taking `FakeMenuRetroarch`'s keyword arguments and
            returning the emulator and its fake.
        """
        state_dir = tmp_path / "states"
        monkeypatch.setattr(retroarch, "STATE_DIR", state_dir)
        monkeypatch.setattr(retroarch, "MENU_SETTLE", 0)
        monkeypatch.setattr(retroarch, "DISC_TRAY_SETTLE", 0)
        monkeypatch.setattr(retroarch, "DISC_STEP_DELAY", 0)
        playlist = tmp_path / "Game.m3u"
        playlist.write_text("Game (Disc 1).chd\nGame (Disc 2).chd\n")

        def build(**kwargs: Any) -> tuple[retroarch.Retroarch, FakeMenuRetroarch]:
            fake = FakeMenuRetroarch(state_dir, **kwargs)
            emu = retroarch.Retroarch()
            emu.platform = "psx"
            emu._rom_base = "Game"
            emu._state_confirm_wait = 0.8
            emu._playing_monotonic = time.monotonic() - 3600
            emu._playlist = playlist
            emu._disc_index = 0
            monkeypatch.setattr(emu, "alive", lambda: True)
            monkeypatch.setattr(emu, "_write_cmd", fake.write_cmd)
            monkeypatch.setattr(
                emu, "_send", lambda cmd, wait_prefix=None, timeout=5.0: "GET_STATUS PLAYING psx,Game,0"
            )
            return emu, fake

        return build

    def test_a_swap_with_the_menu_open_closes_it_and_lands(
        self, tmp_path: Path, make: Callable[..., tuple[retroarch.Retroarch, FakeMenuRetroarch]]
    ) -> None:
        """The menu is closed before the tray moves, so the swap is real and stays closed."""
        emu, fake = make(menu_open=True)

        assert emu.swap_disc(tmp_path / "Game (Disc 2).chd") is True
        assert fake.toggles == 1
        assert fake.menu_open is False
        assert fake.tray == ["DISK_EJECT_TOGGLE", "DISK_NEXT", "DISK_EJECT_TOGGLE"]
        assert emu._disc_index == 1

    def test_a_swap_during_play_sends_no_toggle(
        self, tmp_path: Path, make: Callable[..., tuple[retroarch.Retroarch, FakeMenuRetroarch]]
    ) -> None:
        """With the menu closed, the check's save lands at once and the menu is left alone."""
        emu, fake = make()

        assert emu.swap_disc(tmp_path / "Game (Disc 2).chd") is True
        assert fake.toggles == 0
        assert fake.tray == ["DISK_EJECT_TOGGLE", "DISK_NEXT", "DISK_EJECT_TOGGLE"]

    def test_a_core_that_saves_nothing_refuses_the_swap_and_restores_the_menu(
        self, tmp_path: Path, make: Callable[..., tuple[retroarch.Retroarch, FakeMenuRetroarch]]
    ) -> None:
        """No save either side of a toggle tells nothing about the menu, so the tray is not touched.

        Recording a swap whose commands may have been dropped is what leaves
        every later swap counting from the wrong disc.
        """
        emu, fake = make(menu_open=True)
        fake.refuses_saves = True

        assert emu.swap_disc(tmp_path / "Game (Disc 2).chd") is False
        assert fake.toggles == 2
        assert fake.menu_open is True
        assert fake.tray == []
        assert emu._disc_index == 0

    def test_a_first_check_save_that_lands_late_is_not_read_as_the_menu_closing(
        self,
        tmp_path: Path,
        make: Callable[..., tuple[retroarch.Retroarch, FakeMenuRetroarch]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A slow save, not a menu, made the first check miss; the toggle then opened the menu.

        Taking the late write for the second check's would send the tray
        commands into that menu and record a disc that never changed.
        """
        emu, fake = make()
        late: list[threading.Timer] = []
        write_now = fake.write_cmd

        def land() -> None:
            # Already taken before the menu opened, so it lands whatever the menu does now.
            fake.dir.mkdir(parents=True, exist_ok=True)
            (fake.dir / retroarch._state_name("Game", fake.slot)).write_bytes(b"late")

        def slow_first_save(cmd: str) -> bool:
            if cmd != "SAVE_STATE" or late or fake.menu_open:
                return write_now(cmd)
            fake.sent.append(cmd)
            timer = threading.Timer(1.0, land)
            late.append(timer)
            timer.start()
            return True

        monkeypatch.setattr(emu, "_write_cmd", slow_first_save)

        assert emu.swap_disc(tmp_path / "Game (Disc 2).chd") is False
        late[0].join()
        assert fake.tray == []
        assert fake.menu_open is False
        assert emu._disc_index == 0

    def test_the_check_leaves_existing_states_byte_and_time_identical(
        self, tmp_path: Path, make: Callable[..., tuple[retroarch.Retroarch, FakeMenuRetroarch]]
    ) -> None:
        """The check's save is undone, so the exit dump ships the player's states, not a swap-time one."""
        emu, fake = make(menu_open=True)
        core_dir = tmp_path / "states" / "Gambatte"
        core_dir.mkdir(parents=True)
        slot0 = core_dir / retroarch._state_name("Game", 0)
        slot0.write_bytes(b"players-own-state")
        os.utime(slot0, ns=(1_000_000_000_123, 2_000_000_000_456))

        assert emu.swap_disc(tmp_path / "Game (Disc 2).chd") is True
        assert fake.writes == 2
        # Read last: reading the file can itself move its access time.
        assert slot0.stat().st_atime_ns == 1_000_000_000_123
        assert slot0.stat().st_mtime_ns == 2_000_000_000_456
        assert slot0.read_bytes() == b"players-own-state"

    def test_a_rewrite_that_keeps_size_and_mtime_is_still_undone(self, tmp_path: Path) -> None:
        """A same-size write inside one coarse mtime tick snapshots unchanged, and is undone anyway."""
        state = tmp_path / "Gambatte" / retroarch._state_name("Game", 0)
        state.parent.mkdir()
        state.write_bytes(b"players")
        os.utime(state, ns=(1_000_000_000_000, 2_000_000_000_000))

        with retroarch._undo_state_writes(tmp_path, "Game"):
            state.write_bytes(b"probe!!")
            os.utime(state, ns=(1_000_000_000_000, 2_000_000_000_000))

        assert state.read_bytes() == b"players"

    def test_a_relaunch_during_the_check_sends_no_tray_commands(
        self,
        tmp_path: Path,
        make: Callable[..., tuple[retroarch.Retroarch, FakeMenuRetroarch]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The check can outlast the session; the tray commands would reach the new process."""
        emu, fake = make()

        def relaunched() -> bool:
            emu._launch_seq += 1
            return True

        monkeypatch.setattr(emu, "_close_menu_before_tray", relaunched)

        assert emu.swap_disc(tmp_path / "Game (Disc 2).chd") is False
        assert fake.tray == []
        assert emu._disc_index == 0

    def test_a_state_the_check_created_is_removed(
        self, tmp_path: Path, make: Callable[..., tuple[retroarch.Retroarch, FakeMenuRetroarch]]
    ) -> None:
        """A slot that was empty before the check is empty after it, even in a slot the player moved to."""
        emu, fake = make(slot=3)

        assert emu.swap_disc(tmp_path / "Game (Disc 2).chd") is True
        assert fake.writes == 1
        assert retroarch._state_snapshot(tmp_path / "states", "Game") == {}

    def test_states_that_cannot_be_copied_aside_refuse_the_swap_before_any_save(
        self,
        tmp_path: Path,
        make: Callable[..., tuple[retroarch.Retroarch, FakeMenuRetroarch]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Without a copy to restore from, the check's save could not be undone, so none is sent."""
        emu, fake = make()
        core_dir = tmp_path / "states" / "Gambatte"
        core_dir.mkdir(parents=True)
        (core_dir / retroarch._state_name("Game", 0)).write_bytes(b"players-own-state")

        def unreadable(src: Path, dst: Path) -> None:
            raise PermissionError(13, "Permission denied", str(src))

        monkeypatch.setattr(retroarch.shutil, "copyfile", unreadable)

        assert emu.swap_disc(tmp_path / "Game (Disc 2).chd") is False
        assert "SAVE_STATE" not in fake.sent
        assert fake.tray == []
        assert emu._disc_index == 0

    def test_a_platform_without_states_swaps_unchecked(
        self,
        tmp_path: Path,
        make: Callable[..., tuple[retroarch.Retroarch, FakeMenuRetroarch]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A core that cannot save gives no signal to read, so the swap goes ahead as before."""
        monkeypatch.setattr(retroarch.Retroarch, "supports_states", property(lambda self: False))
        emu, fake = make()

        assert emu.swap_disc(tmp_path / "Game (Disc 2).chd") is True
        assert "SAVE_STATE" not in fake.sent
        assert fake.tray == ["DISK_EJECT_TOGGLE", "DISK_NEXT", "DISK_EJECT_TOGGLE"]


class TestToggleMenu:
    """`toggle_menu`, the room's button into RetroArch's Quick Menu."""

    def test_retroarch_opts_in(self) -> None:
        """RetroArch advertises the menu; the base class does not."""
        assert retroarch.Retroarch.supports_menu is True
        assert retroarch.Emulator.supports_menu is False

    def test_a_toggle_sends_menu_toggle(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """One press is one `MENU_TOGGLE` on stdin."""
        emu = retroarch.Retroarch()
        sent: list[str] = []
        monkeypatch.setattr(emu, "_write_cmd", lambda cmd: sent.append(cmd) or True)

        assert emu.toggle_menu() is True
        assert sent == ["MENU_TOGGLE"]

    def test_a_toggle_during_a_save_is_refused_rather_than_queued(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A press while a save, resume load or disc swap holds the tray sends nothing.

        A toggle landing inside a save's retry would flip the menu the retry
        just closed, and the save would be swallowed again.
        """
        emu = retroarch.Retroarch()
        sent: list[str] = []
        monkeypatch.setattr(emu, "_write_cmd", lambda cmd: sent.append(cmd) or True)

        emu._disc_lock.acquire()
        try:
            assert emu.toggle_menu() is False
        finally:
            emu._disc_lock.release()

        assert sent == []

    def test_a_dropped_toggle_is_reported(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A `MENU_TOGGLE` that never reached the pipe is a failed toggle."""
        emu = retroarch.Retroarch()
        monkeypatch.setattr(emu, "_write_cmd", lambda cmd: False)

        assert emu.toggle_menu() is False


class TestSaveWithTheMenuOpen:
    """A save sent while RetroArch's menu is up, which the menu swallows."""

    @pytest.fixture
    def make(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> Callable[..., tuple[retroarch.Retroarch, FakeMenuRetroarch]]:
        """Build a live, homed Retroarch wired to a `FakeMenuRetroarch`.

        Args:
            tmp_path: Backs the state directory.
            monkeypatch: The pytest monkeypatch fixture.

        Returns:
            A factory taking `FakeMenuRetroarch`'s keyword arguments and
            returning the emulator and its fake.
        """
        return _saving_retroarch_factory(tmp_path, monkeypatch)

    def test_a_save_with_the_menu_open_closes_it_and_lands(
        self, make: Callable[..., tuple[retroarch.Retroarch, FakeMenuRetroarch]]
    ) -> None:
        """The save the menu swallowed is retried with the menu closed, and stays closed."""
        emu, fake = make(menu_open=True)

        assert emu.save_state(0) is True
        assert fake.toggles == 1
        assert fake.menu_open is False
        assert (fake.dir / "Game.state").exists()

    def test_a_save_during_play_never_touches_the_menu(
        self, make: Callable[..., tuple[retroarch.Retroarch, FakeMenuRetroarch]]
    ) -> None:
        """A save that lands first time sends no `MENU_TOGGLE` and no slot presses."""
        emu, fake = make()

        assert emu.save_state(0) is True
        assert fake.sent == ["SAVE_STATE"]

    def test_slot_drift_is_re_homed_without_opening_the_menu(
        self, make: Callable[..., tuple[retroarch.Retroarch, FakeMenuRetroarch]]
    ) -> None:
        """A save that landed on another slot is re-homed, never taken for an open menu.

        Toggling there would open the menu on a player who had none up, and
        the retry would then be swallowed.
        """
        emu, fake = make(slot=3)

        assert emu.save_state(0) is True
        assert fake.toggles == 0
        assert fake.menu_open is False
        assert (fake.dir / "Game.state").exists()

    def test_a_slot_moved_inside_the_menu_is_re_homed_after_closing_it(
        self, make: Callable[..., tuple[retroarch.Retroarch, FakeMenuRetroarch]]
    ) -> None:
        """The menu's own State Slot entry can move the slot, so the retry homes first."""
        emu, fake = make(menu_open=True, slot=2)

        assert emu.save_state(0) is True
        assert fake.menu_open is False
        assert (fake.dir / "Game.state").exists()
        assert not (fake.dir / "Game.state2").exists()

    def test_a_first_save_that_lands_late_does_not_leave_the_menu_open(
        self,
        make: Callable[..., tuple[retroarch.Retroarch, FakeMenuRetroarch]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A slow save, not a menu, made the first save miss; the toggle then opened the menu.

        The late write confirms the retry, and the menu the toggle opened is
        closed again rather than left up on everyone's stream.
        """
        emu, fake = make()
        late: list[threading.Timer] = []
        write_now = fake.write_cmd

        def land() -> None:
            # Already taken before the menu opened, so it lands whatever the menu does now.
            fake.dir.mkdir(parents=True, exist_ok=True)
            (fake.dir / retroarch._state_name("Game", fake.slot)).write_bytes(b"late")

        def slow_first_save(cmd: str) -> bool:
            if cmd != "SAVE_STATE" or late or fake.menu_open:
                return write_now(cmd)
            fake.sent.append(cmd)
            timer = threading.Timer(1.0, land)
            late.append(timer)
            timer.start()
            return True

        monkeypatch.setattr(emu, "_write_cmd", slow_first_save)

        assert emu.save_state(0) is True
        late[0].join()
        assert (fake.dir / "Game.state").read_bytes() == b"late"
        assert fake.toggles == 2
        assert fake.menu_open is False

    def test_a_core_that_writes_nothing_is_left_with_the_menu_closed(
        self, make: Callable[..., tuple[retroarch.Retroarch, FakeMenuRetroarch]]
    ) -> None:
        """A miss with no menu up toggles twice, so the menu this opened is closed again."""
        emu, fake = make()
        fake.refuses_saves = True

        assert emu.save_state(0) is False
        assert fake.toggles == 2
        assert fake.menu_open is False

    def test_a_player_s_menu_is_left_open_when_the_save_still_fails(
        self, make: Callable[..., tuple[retroarch.Retroarch, FakeMenuRetroarch]]
    ) -> None:
        """A failed retry puts back the menu the player had up."""
        emu, fake = make(menu_open=True)
        fake.refuses_saves = True

        assert emu.save_state(0) is False
        assert fake.menu_open is True

    def test_a_lost_toggle_gives_up_without_saving(
        self, make: Callable[..., tuple[retroarch.Retroarch, FakeMenuRetroarch]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A `MENU_TOGGLE` that never reaches the pipe ends the save; nothing else is sent."""
        emu, fake = make(menu_open=True)
        monkeypatch.setattr(
            emu, "_write_cmd", lambda cmd: False if cmd == "MENU_TOGGLE" else fake.write_cmd(cmd)
        )

        assert emu.save_state(0) is False
        assert fake.sent == ["SAVE_STATE"]

    def test_the_exit_save_gets_past_the_menu(
        self, make: Callable[..., tuple[retroarch.Retroarch, FakeMenuRetroarch]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Exiting with the menu up ships a new state instead of the launch-time one."""
        emu, fake = make(menu_open=True)
        monkeypatch.setattr(emu, "_flush_sram", lambda: True)
        monkeypatch.setattr(emu, "_quit", lambda: None)

        result = emu.save_and_exit(0)

        assert result["state_saved"] is True
        assert fake.toggles == 1


class TestAutoStateSlot:
    """`RETROARCH_STATE_SLOT=-1`: the broker works in RetroArch's auto slot, `.state.auto` (#135).

    RetroArch 1.22.2 takes it both ways: `SAVE_STATE` with the current slot
    parked on the -1 floor writes `<content>.state.auto`, and
    `LOAD_STATE_SLOT -1` reads it back.
    """

    @pytest.fixture(autouse=True)
    def auto_slot(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Work in slot -1, in both places `RETROARCH_STATE_SLOT=-1` sets at import.

        Args:
            monkeypatch: The pytest monkeypatch fixture.
        """
        monkeypatch.setattr(retroarch, "STATE_SLOT", -1)
        monkeypatch.setattr(retroarch.Retroarch, "state_slot", -1)

    @pytest.fixture
    def make(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> Callable[..., tuple[retroarch.Retroarch, FakeMenuRetroarch]]:
        """Build a live Retroarch wired to a `FakeMenuRetroarch`.

        Args:
            tmp_path: Backs the state directory.
            monkeypatch: The pytest monkeypatch fixture.

        Returns:
            A factory taking `FakeMenuRetroarch`'s keyword arguments and a
            `homed` flag, returning the emulator and its fake.
        """
        return _saving_retroarch_factory(tmp_path, monkeypatch)

    @pytest.fixture
    def loading(
        self,
        make: Callable[..., tuple[retroarch.Retroarch, FakeMenuRetroarch]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> tuple[retroarch.Retroarch, list[str]]:
        """Build a Retroarch with a `.state.auto` on disk, which every command it sends reads.

        Args:
            make: The emulator factory.
            monkeypatch: The pytest monkeypatch fixture.

        Returns:
            The emulator and the list its sent commands land in.
        """
        emu, fake = make()
        fake.dir.mkdir(parents=True)
        auto = fake.dir / "Game.state.auto"
        auto.write_bytes(b"auto")
        monkeypatch.setattr(retroarch, "_atime_tracked", lambda d: True)
        monkeypatch.setattr(retroarch, "LOAD_CONFIRM_WAIT", 0.5)
        sent: list[str] = []

        def echo_and_read(cmd: str, wait_prefix: Any, timeout: float) -> str:
            sent.append(cmd)
            auto.read_bytes()
            return cmd

        monkeypatch.setattr(emu, "_send", echo_and_read)
        return emu, sent

    def test_homing_parks_the_slot_on_the_floor_and_saves_there(
        self, make: Callable[..., tuple[retroarch.Retroarch, FakeMenuRetroarch]]
    ) -> None:
        """The MINUS presses alone reach -1, so no PLUS press follows them."""
        emu, fake = make(homed=False, slot=3)

        assert emu.save_state(-1) is True
        assert fake.slot == -1
        assert "STATE_SLOT_PLUS" not in fake.sent
        assert (fake.dir / "Game.state.auto").exists()
        assert not (fake.dir / "Game.state").exists()

    def test_a_save_that_drifted_off_the_auto_slot_is_re_homed(
        self, make: Callable[..., tuple[retroarch.Retroarch, FakeMenuRetroarch]]
    ) -> None:
        """A save the player's own slot keys sent elsewhere is retried in the auto slot."""
        emu, fake = make(slot=2)

        assert emu.save_state(-1) is True
        assert fake.slot == -1
        assert (fake.dir / "Game.state.auto").exists()

    def test_the_working_state_is_the_auto_file(
        self, make: Callable[..., tuple[retroarch.Retroarch, FakeMenuRetroarch]]
    ) -> None:
        """`state_path` serves `.state.auto`, never a slot 0 state beside it."""
        emu, fake = make()
        fake.dir.mkdir(parents=True)
        (fake.dir / "Game.state").write_bytes(b"slot 0")
        (fake.dir / "Game.state.auto").write_bytes(b"auto")

        assert emu.state_path() == fake.dir / "Game.state.auto"

    def test_a_load_names_the_auto_slot(self, loading: tuple[retroarch.Retroarch, list[str]]) -> None:
        """`LOAD_STATE_SLOT -1` is the command, and the read of `.state.auto` confirms it."""
        emu, sent = loading

        assert emu.load_state(-1) is True
        assert sent == ["LOAD_STATE_SLOT -1"]

    def test_a_resume_loads_the_auto_slot(self, loading: tuple[retroarch.Retroarch, list[str]]) -> None:
        """The deferred resume waits for `.state.auto`, then loads it with `LOAD_STATE_SLOT -1`."""
        emu, sent = loading
        emu._resume_settle = 0

        assert emu._load_until_confirmed(-1, time.monotonic() + 5.0, emu._launch_seq) is True
        assert sent == ["LOAD_STATE_SLOT -1"]

    def test_an_exit_saves_into_the_auto_slot_and_reports_it(
        self,
        make: Callable[..., tuple[retroarch.Retroarch, FakeMenuRetroarch]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The exit save lands in `.state.auto`, and the report names slot -1 and that file."""
        emu, fake = make(slot=-1)
        monkeypatch.setattr(emu, "_flush_sram", lambda: True)
        monkeypatch.setattr(emu, "_quit", lambda: None)

        report = emu.save_and_exit(-1)

        assert report["state_saved"] is True
        assert report["state_slot"] == -1
        assert report["state_file"]["path"] == str(fake.dir / "Game.state.auto")

    def test_a_first_push_lands_in_the_auto_slot(
        self, make: Callable[..., tuple[retroarch.Retroarch, FakeMenuRetroarch]]
    ) -> None:
        """A pushed state from any slot is filed as `.state.auto`, where the load looks."""
        emu, fake = make()

        assert emu.state_target("Game.state3") == fake.dir / "Game.state.auto"

    def test_discovery_reports_the_auto_slot(self, client: TestClient) -> None:
        """The slot a client is told to push and load is -1, which the state routes accept."""
        params = {"emulator": "retroarch", "platform": "snes"}

        response = client.get(f"{PREFIX}/api/session/import-spec", params=params)

        assert response.json()["state_slot"] == -1

    @pytest.mark.parametrize(("value", "slot"), [(None, 0), ("3", 3), ("-1", -1)])
    def test_the_slot_is_read_from_the_environment(
        self, monkeypatch: pytest.MonkeyPatch, value: Optional[str], slot: int
    ) -> None:
        """Unset is slot 0, and -1 is the lowest slot taken.

        Args:
            monkeypatch: The pytest monkeypatch fixture.
            value: `RETROARCH_STATE_SLOT`, or None when unset.
            slot: The slot it must read as.
        """
        if value is None:
            monkeypatch.delenv("RETROARCH_STATE_SLOT", raising=False)
        else:
            monkeypatch.setenv("RETROARCH_STATE_SLOT", value)

        assert retroarch._state_slot_from_env() == slot

    def test_a_slot_below_the_floor_fails_the_load(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """RetroArch stops at -1, so -2 would save into `.state.auto` under a slot the routes refuse."""
        monkeypatch.setenv("RETROARCH_STATE_SLOT", "-2")

        with pytest.raises(ValueError, match="RETROARCH_STATE_SLOT is -2"):
            retroarch._state_slot_from_env()


class TestResumeLoadRetry:
    """The deferred resume load's bounded retry and its failure escalation."""

    @pytest.fixture
    def emulator(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> retroarch.Retroarch:
        """A live Retroarch that retries without waiting between attempts.

        Args:
            tmp_path: Backs a state file `state_path` resolves to, so the
                retry loop's between-attempt fingerprint check has something
                real to stat.
            monkeypatch: The pytest monkeypatch fixture.

        Returns:
            A Retroarch with `RESUME_LOAD_RETRY_GAP` collapsed to nothing and
            the slot already holding a state file.
        """
        monkeypatch.setattr(retroarch, "RESUME_LOAD_RETRY_GAP", 0)
        emulator = retroarch.Retroarch()
        emulator.platform = "psp"
        emulator._rom_base = "Game"
        emulator._resume_settle = 0
        state = tmp_path / "Game.state"
        state.write_bytes(b"savedata")
        monkeypatch.setattr(emulator, "alive", lambda: True)
        monkeypatch.setattr(emulator, "wait_for_state", lambda deadline: True)
        monkeypatch.setattr(emulator, "state_path", lambda: state)
        return emulator

    def test_a_load_that_misses_once_is_tried_again(
        self, emulator: retroarch.Retroarch, monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A core that was not ready for the first load gets another attempt."""
        results = [False, True]
        monkeypatch.setattr(emulator, "_load_state_locked", lambda slot, resume=False: results.pop(0))

        with caplog.at_level(logging.INFO):
            confirmed = emulator._load_until_confirmed(0, time.monotonic() + 5.0, emulator._launch_seq)

        assert confirmed is True
        assert results == []
        assert "delivered on attempt 2" in caplog.text

    def test_a_load_that_never_takes_is_escalated_when_the_budget_runs_out(
        self, emulator: retroarch.Retroarch, monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """An unrestored game is an error, not one info line saying "failed"."""
        attempts: list[int] = []
        monkeypatch.setattr(
            emulator, "_load_state_locked", lambda slot, resume=False: attempts.append(slot) or False
        )

        with caplog.at_level(logging.WARNING):
            confirmed = emulator._load_until_confirmed(0, time.monotonic() + 0.3, emulator._launch_seq)

        assert confirmed is False
        assert len(attempts) > 1
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert errors and "running unrestored" in errors[0].getMessage()

    def test_a_relaunch_stops_the_retries(
        self, emulator: retroarch.Retroarch, monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Retries for a session that has been relaunched must not keep firing at the new one."""
        attempts: list[int] = []

        def fail_and_relaunch(slot: int, resume: bool = False) -> bool:
            attempts.append(slot)
            emulator._launch_seq += 1
            return False

        monkeypatch.setattr(emulator, "_load_state_locked", fail_and_relaunch)

        with caplog.at_level(logging.WARNING):
            confirmed = emulator._load_until_confirmed(0, time.monotonic() + 5.0, emulator._launch_seq)

        assert confirmed is False
        assert attempts == [0]
        assert "session ended before slot 0 could be loaded" in caplog.text

    def test_a_slot_still_empty_on_the_first_attempt_is_waited_for_again(
        self, emulator: retroarch.Retroarch, monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A state RomM pushes late still lands, without one hold spanning the whole budget.

        The wait for the state file is inside the tray hold, so it gets one
        attempt's slice and then drops the tray for the next attempt.
        """
        appears = [False, True]
        monkeypatch.setattr(emulator, "wait_for_state", lambda deadline: appears.pop(0))
        loads: list[int] = []
        monkeypatch.setattr(
            emulator, "_load_state_locked", lambda slot, resume=False: loads.append(slot) or True
        )

        with caplog.at_level(logging.WARNING):
            confirmed = emulator._load_until_confirmed(0, time.monotonic() + 5.0, emulator._launch_seq)

        assert confirmed is True
        assert loads == [0]
        assert "still holds no state file on attempt 1" in caplog.text

    def test_the_state_file_wait_holds_the_tray_against_a_swap(
        self, emulator: retroarch.Retroarch, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A save landing during the wait would create the very file the wait is looking for."""
        in_wait = threading.Event()
        release = threading.Event()

        def blocking_wait(deadline: float) -> bool:
            in_wait.set()
            release.wait(timeout=2)
            return True

        monkeypatch.setattr(emulator, "wait_for_state", blocking_wait)
        monkeypatch.setattr(emulator, "_load_state_locked", lambda slot, resume=False: True)

        t = threading.Thread(
            target=emulator._load_until_confirmed,
            args=(0, time.monotonic() + 5.0, emulator._launch_seq),
        )
        t.start()
        try:
            assert in_wait.wait(timeout=2)
            assert emulator._disc_lock.acquire(blocking=False) is False
        finally:
            release.set()
            t.join(timeout=2)

    def test_the_deferred_load_retries_through_to_a_restore(
        self, emulator: retroarch.Retroarch, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The deferred resume path itself retries, not just the helper under it."""
        results = [False, False, True]
        monkeypatch.setattr(emulator, "_load_state_locked", lambda slot, resume=False: results.pop(0))
        monkeypatch.setattr(
            emulator, "_send", lambda cmd, wait_prefix, timeout: "GET_STATUS PLAYING psp,Game,0"
        )

        emulator._deferred_load_state(0, emulator._launch_seq)

        assert results == []

    def test_a_save_between_attempts_aborts_the_resume_instead_of_loading_the_wrong_state(
        self, emulator: retroarch.Retroarch, monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A save landing in the retry gap must not be loaded back as the resume.

        The tray is free between attempts, so nothing stops a save from
        overwriting the slot's state file with the running game's own (still
        unrestored) state; loading that back on the next attempt would report
        a successful resume that never actually happened.
        """
        original = emulator.state_path()
        clobbered = tmp_path / "clobbered.state"
        clobbered.write_bytes(b"a save that landed in the retry gap")
        paths = [original, clobbered]
        monkeypatch.setattr(emulator, "state_path", lambda: paths.pop(0))
        attempts: list[int] = []
        monkeypatch.setattr(
            emulator, "_load_state_locked", lambda slot, resume=False: attempts.append(slot) or False
        )

        with caplog.at_level(logging.ERROR):
            confirmed = emulator._load_until_confirmed(0, time.monotonic() + 5.0, emulator._launch_seq)

        assert confirmed is False
        assert attempts == [0]
        assert "changed since attempt" in caplog.text

    def test_a_state_file_that_cannot_be_fingerprinted_is_not_treated_as_ready(
        self, emulator: retroarch.Retroarch, monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A stat failure right after the wait must not silently skip the fingerprint guard."""
        monkeypatch.setattr(retroarch, "_state_identity", lambda path: None)
        loads: list[int] = []
        monkeypatch.setattr(
            emulator, "_load_state_locked", lambda slot, resume=False: loads.append(slot) or True
        )

        with caplog.at_level(logging.WARNING):
            confirmed = emulator._load_until_confirmed(0, time.monotonic() + 0.3, emulator._launch_seq)

        assert confirmed is False
        assert loads == []
        assert "could not be fingerprinted" in caplog.text


class TestSaveAndExitSramFlush:
    """`save_and_exit` must report whether `_flush_sram` actually landed, not discard it."""

    @pytest.fixture
    def emulator(self, monkeypatch: pytest.MonkeyPatch) -> retroarch.Retroarch:
        """A live Retroarch with `_quit` reduced to a no-op and no state save requested.

        Args:
            monkeypatch: The pytest monkeypatch fixture.

        Returns:
            A Retroarch ready for `save_and_exit(None)`, which skips the
            state-save path entirely and leaves only the SRAM flush to check.
        """
        emulator = retroarch.Retroarch()
        emulator.platform = "gc"
        emulator._rom_base = "Game"
        monkeypatch.setattr(emulator, "alive", lambda: True)
        monkeypatch.setattr(emulator, "_quit", lambda: None)
        return emulator

    def test_a_refused_sram_flush_is_reported_not_silently_dropped(
        self, emulator: retroarch.Retroarch, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`_flush_sram`'s False return must survive into the exit report."""
        monkeypatch.setattr(emulator, "_flush_sram", lambda: False)

        result = emulator.save_and_exit(None)

        assert result["sram_flushed"] is False

    def test_a_confirmed_sram_flush_is_reported_true(
        self, emulator: retroarch.Retroarch, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A successful flush is threaded through the same way."""
        monkeypatch.setattr(emulator, "_flush_sram", lambda: True)

        result = emulator.save_and_exit(None)

        assert result["sram_flushed"] is True

    def test_sram_flush_is_not_attempted_when_the_process_is_already_gone(
        self, emulator: retroarch.Retroarch, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No process, nothing to flush: report None rather than a stale True or False."""
        monkeypatch.setattr(emulator, "alive", lambda: False)
        flush_calls: list[int] = []
        monkeypatch.setattr(emulator, "_flush_sram", lambda: flush_calls.append(1) or True)

        result = emulator.save_and_exit(None)

        assert result["sram_flushed"] is None
        assert flush_calls == []


class TestLoadStateBackdateFailure:
    """A state that cannot be stamped, on a mount that does track access times."""

    @pytest.fixture
    def emulator(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> retroarch.Retroarch:
        """A live Retroarch with a state file in the broker's slot.

        Args:
            tmp_path: Backs the savestate directory.
            monkeypatch: The pytest monkeypatch fixture.

        Returns:
            A Retroarch whose `state_path` resolves and whose commands are all
            echoed back.
        """
        states = tmp_path / "states"
        states.mkdir()
        (states / "Game.state").write_bytes(b"savedata")
        monkeypatch.setattr(retroarch, "STATE_DIR", states)
        monkeypatch.setattr(retroarch, "STATE_SLOT", 0)
        emulator = retroarch.Retroarch()
        emulator.platform = "snes"
        emulator._rom_base = "Game"
        monkeypatch.setattr(emulator, "alive", lambda: True)
        monkeypatch.setattr(emulator, "_send", lambda cmd, wait_prefix, timeout: cmd)
        return emulator

    def test_a_failed_backdate_is_not_reported_as_an_untracked_mount(
        self, emulator: retroarch.Retroarch, monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The stamp failing on a tracking mount is a fault on the file, not the mount."""
        monkeypatch.setattr(retroarch, "_atime_tracked", lambda d: True)
        monkeypatch.setattr(retroarch, "_backdate_atime", lambda p: None)

        with caplog.at_level(logging.WARNING):
            loaded = emulator.load_state(0)

        assert loaded is False
        assert "could not backdate" in caplog.text
        assert "access times are not tracked" not in caplog.text


class TestConfigPathResolution:
    """Which `retroarch.cfg` the broker reads its directory settings out of."""

    @pytest.fixture(autouse=True)
    def _roots(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Put RetroArch's own root and `$HOME` under tmp_path with no knob set.

        Args:
            tmp_path: The per-test temporary directory.
            monkeypatch: The pytest monkeypatch fixture.
        """
        monkeypatch.delenv("RETROARCH_CONFIG_DIR", raising=False)
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setattr(retroarch, "RA_BASE_DIR", tmp_path / "xdg" / "retroarch")

    def test_the_knob_wins_outright(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A configured directory is used whether or not the file is there yet.

        The launch names the result with `--config`, and RetroArch creates a
        missing one from its skeleton config, so there is nothing to fall back
        to.
        """
        monkeypatch.setenv("RETROARCH_CONFIG_DIR", str(tmp_path / "elsewhere"))

        assert retroarch._resolve_config_path() == tmp_path / "elsewhere" / "retroarch.cfg"

    def test_retroarchs_own_root_comes_first(self, tmp_path: Path) -> None:
        """The config under RetroArch's own root is preferred to the legacy file."""
        base = tmp_path / "xdg" / "retroarch"
        base.mkdir(parents=True)
        (base / "retroarch.cfg").write_text("")
        legacy = tmp_path / "home"
        legacy.mkdir()
        (legacy / ".retroarch.cfg").write_text("")

        assert retroarch._resolve_config_path() == base / "retroarch.cfg"

    def test_a_legacy_config_is_still_read(self, tmp_path: Path) -> None:
        """A container carrying only `~/.retroarch.cfg` is read out of that file.

        RetroArch would load it, so assuming the XDG path would have the broker
        reading a file that does not exist and handing the session a fresh one
        the user has never seen.
        """
        home = tmp_path / "home"
        home.mkdir()
        (home / ".retroarch.cfg").write_text("")

        assert retroarch._resolve_config_path() == home / ".retroarch.cfg"

    def test_nothing_on_disk_resolves_to_the_file_retroarch_would_create(
        self, tmp_path: Path
    ) -> None:
        """With no config anywhere, the path is the one under RetroArch's own root."""
        assert retroarch._resolve_config_path() == tmp_path / "xdg" / "retroarch" / "retroarch.cfg"


def test_a_launch_tells_retroarch_which_config_the_broker_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The launch names the `retroarch.cfg` the broker took its directories from.

    RetroArch resolves its own otherwise, so without `--config` the cores and
    system directories the broker read out of one file could be answered out of
    another.
    """
    spawned: list[list[str]] = []

    class _NullThread:
        """A threading.Thread stand-in whose target is never run."""

        def __init__(self, **kwargs: Any) -> None:
            """Accept and discard whatever launch() builds the thread with."""

        def start(self) -> None:
            """Start nothing."""

    monkeypatch.setattr(retroarch, "RA_CONFIG_PATH", tmp_path / "ra" / "retroarch.cfg")
    monkeypatch.setattr(retroarch, "_ensure_core", lambda name, source=None: tmp_path / f"{name}.so")
    monkeypatch.setattr(retroarch, "_ensure_core_info", lambda *a, **k: None)
    monkeypatch.setattr(retroarch, "_ensure_core_assets", lambda assets: None)
    monkeypatch.setattr(retroarch, "_ensure_save_links", lambda links: None)
    monkeypatch.setattr(retroarch, "_write_core_options", lambda options: tmp_path / "core-options.cfg")
    monkeypatch.setattr(retroarch, "_write_broker_cfg", lambda *a: tmp_path / "broker.cfg")
    monkeypatch.setattr(retroarch.shutil, "which", lambda binary, path=None: "/usr/bin/retroarch")
    monkeypatch.setattr(retroarch.Retroarch, "stop", lambda self: None)
    monkeypatch.setattr(retroarch.Retroarch, "_spawn_ra", lambda self, cmd, env: spawned.append(cmd))
    monkeypatch.setattr(retroarch.threading, "Thread", _NullThread)
    emu = retroarch.Retroarch()
    emu.platform = "snes"

    emu.launch(tmp_path / "game.sfc", None)

    cmd = spawned[0]
    assert cmd[cmd.index("--config") + 1] == str(retroarch.RA_CONFIG_PATH)


def test_a_launch_without_retroarch_on_path_is_not_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A RetroArch binary missing from the launch PATH raises EmulatorNotInstalledError naming it."""
    spawned: list[list[str]] = []
    monkeypatch.setattr(retroarch, "RA_CONFIG_PATH", tmp_path / "ra" / "retroarch.cfg")
    monkeypatch.setattr(retroarch, "_ensure_core", lambda name, source=None: tmp_path / f"{name}.so")
    monkeypatch.setattr(retroarch, "_ensure_core_info", lambda *a, **k: None)
    monkeypatch.setattr(retroarch, "_ensure_core_assets", lambda assets: None)
    monkeypatch.setattr(retroarch, "_ensure_save_links", lambda links: None)
    monkeypatch.setattr(retroarch, "_write_core_options", lambda options: tmp_path / "core-options.cfg")
    monkeypatch.setattr(retroarch, "_write_broker_cfg", lambda *a: tmp_path / "broker.cfg")
    monkeypatch.setattr(retroarch.shutil, "which", lambda binary, path=None: None)
    monkeypatch.setattr(retroarch.Retroarch, "stop", lambda self: None)
    monkeypatch.setattr(retroarch.Retroarch, "_spawn_ra", lambda self, cmd, env: spawned.append(cmd))
    monkeypatch.setenv("RETROARCH_BIN", "retroarch-missing")
    emu = retroarch.Retroarch()
    emu.platform = "snes"

    with pytest.raises(EmulatorNotInstalledError) as caught:
        emu.launch(tmp_path / "game.sfc", None)

    assert caught.value.binary == "retroarch-missing"
    assert spawned == []


def test_spawn_ra_of_a_missing_binary_is_not_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RetroArch's own spawn turns a missing binary into EmulatorNotInstalledError."""
    monkeypatch.setattr(retroarch.Retroarch, "log_path", tmp_path / "retroarch.log")
    emu = retroarch.Retroarch()
    binary = str(tmp_path / "no-such-retroarch")

    with pytest.raises(EmulatorNotInstalledError) as caught:
        emu._spawn_ra([binary], dict(os.environ))

    assert caught.value.binary == binary
    assert emu._proc is None


def test_spawn_ra_of_a_non_executable_binary_is_not_runnable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RetroArch's own spawn turns a binary without the exec bit into EmulatorNotRunnableError."""
    monkeypatch.setattr(retroarch.Retroarch, "log_path", tmp_path / "retroarch.log")
    binary = tmp_path / "retroarch"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o644)
    emu = retroarch.Retroarch()

    with pytest.raises(EmulatorNotRunnableError) as caught:
        emu._spawn_ra([str(binary)], dict(os.environ))

    assert caught.value.binary == str(binary)
    assert emu._proc is None


def test_a_launch_links_save_paths_and_pins_core_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The launch links the platform's save_links and writes its core_options.

    Both need to be in place before RetroArch starts: the link so a save the
    core writes at a fixed system path lands under the archive, the options
    file so the core boots with the pinned values rather than its defaults.
    """
    linked: list[dict[str, str]] = []
    written: list[dict[str, str]] = []

    class _NullThread:
        """A threading.Thread stand-in whose target is never run."""

        def __init__(self, **kwargs: Any) -> None:
            """Accept and discard whatever launch() builds the thread with."""

        def start(self) -> None:
            """Start nothing."""

    info = dict(retroarch._platform_info("snes"))
    info["tier"] = "default"
    info["save_links"] = {"neocd/neocd.srm": "NeoCD/neocd.srm"}
    info["core_options"] = {"some_option": "on"}
    monkeypatch.setattr(retroarch.Retroarch, "_profile", lambda self: info)
    monkeypatch.setattr(retroarch, "_ensure_core", lambda name, source=None: tmp_path / f"{name}.so")
    monkeypatch.setattr(retroarch, "_ensure_core_info", lambda *a, **k: None)
    monkeypatch.setattr(retroarch, "_ensure_core_assets", lambda assets: None)
    monkeypatch.setattr(retroarch, "_ensure_save_links", lambda links: linked.append(links))
    monkeypatch.setattr(
        retroarch,
        "_write_core_options",
        lambda options: (written.append(options), tmp_path / "core-options.cfg")[1],
    )
    monkeypatch.setattr(retroarch, "_write_broker_cfg", lambda *a: tmp_path / "broker.cfg")
    monkeypatch.setattr(retroarch.shutil, "which", lambda binary, path=None: "/usr/bin/retroarch")
    monkeypatch.setattr(retroarch.Retroarch, "stop", lambda self: None)
    monkeypatch.setattr(retroarch.Retroarch, "_spawn_ra", lambda self, cmd, env: None)
    monkeypatch.setattr(retroarch.threading, "Thread", _NullThread)
    emu = retroarch.Retroarch()
    emu.platform = "snes"

    emu.launch(tmp_path / "game.sfc", None)

    assert linked == [{"neocd/neocd.srm": "NeoCD/neocd.srm"}]
    assert written == [{"some_option": "on"}]


def test_a_launch_resolves_seed_options_before_writing_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The launch resolves core_option_seeds against CORE_OPTIONS_CFG before writing.

    A first launch has nothing on disk yet, so the seed's default value goes
    through to _write_core_options.
    """
    written: list[dict[str, str]] = []

    class _NullThread:
        """A threading.Thread stand-in whose target is never run."""

        def __init__(self, **kwargs: Any) -> None:
            """Accept and discard whatever launch() builds the thread with."""

        def start(self) -> None:
            """Start nothing."""

    monkeypatch.setattr(retroarch, "CORE_OPTIONS_CFG", tmp_path / "broker-core-options.cfg")
    info = dict(retroarch._platform_info("snes"))
    info["tier"] = "default"
    info["core_option_seeds"] = {"hatari_floppy_write_protection": "on"}
    monkeypatch.setattr(retroarch.Retroarch, "_profile", lambda self: info)
    monkeypatch.setattr(retroarch, "_ensure_core", lambda name, source=None: tmp_path / f"{name}.so")
    monkeypatch.setattr(retroarch, "_ensure_core_info", lambda *a, **k: None)
    monkeypatch.setattr(retroarch, "_ensure_core_assets", lambda assets: None)
    monkeypatch.setattr(retroarch, "_ensure_save_links", lambda links: None)
    monkeypatch.setattr(
        retroarch,
        "_write_core_options",
        lambda options: (written.append(options), tmp_path / "core-options.cfg")[1],
    )
    monkeypatch.setattr(retroarch, "_write_broker_cfg", lambda *a: tmp_path / "broker.cfg")
    monkeypatch.setattr(retroarch.shutil, "which", lambda binary, path=None: "/usr/bin/retroarch")
    monkeypatch.setattr(retroarch.Retroarch, "stop", lambda self: None)
    monkeypatch.setattr(retroarch.Retroarch, "_spawn_ra", lambda self, cmd, env: None)
    monkeypatch.setattr(retroarch.threading, "Thread", _NullThread)
    emu = retroarch.Retroarch()
    emu.platform = "snes"

    emu.launch(tmp_path / "game.sfc", None)

    assert written == [{"hatari_floppy_write_protection": "on"}]


@pytest.mark.parametrize(
    ("filename", "base", "expected"),
    [
        ("Game.state", "Game", True),
        ("Game.state3", "Game", True),
        ("Game.state99", "Game", True),
        ("Game.state.auto", "Game", True),
        ("Game [USA].state", "Game [USA]", True),
        ("Game.state100", "Game", False),
        ("Game.state\n", "Game", False),
        ("Game.state1.state", "Game", False),
        ("Game.state.foo.state", "Game", False),
        ("Game.state\u0663", "Game", False),
        ("sub/Game.state", "Game", False),
        ("Other.state", "Game", False),
    ],
)
def test_a_state_name_must_end_in_one_whole_suffix(filename: str, base: str, expected: bool) -> None:
    """Only the base followed by one whole state suffix is a state RetroArch writes for that content.

    The suffix used to be searched for at the end of the name, so anything
    between the base and a trailing `.state` passed, and so did a trailing
    newline or a non-ASCII digit.

    Args:
        filename: The pushed name.
        base: The loaded content's basename.
        expected: Whether it names one of that content's states.
    """
    assert retroarch._is_state_name(filename, base) is expected


class TestStateTarget:
    """Where a state pushed through PUT /api/session/state-file is written."""

    @pytest.fixture
    def emu(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> retroarch.Retroarch:
        """A session with `Game (USA)` loaded on gb, and its state dir in tmp_path.

        Args:
            tmp_path: The per-test temporary directory.
            monkeypatch: The pytest monkeypatch fixture.

        Returns:
            The session.
        """
        monkeypatch.setattr(retroarch, "STATE_DIR", tmp_path / "states")
        monkeypatch.setattr(retroarch, "STATE_SLOT", 0)
        retroarch.STATE_DIR.mkdir()
        emu = retroarch.Retroarch()
        emu.platform = "gb"
        emu._rom_base = "Game (USA)"
        return emu

    def test_a_first_push_lands_in_the_core_s_sorted_dir(self, emu: retroarch.Retroarch) -> None:
        """With no state yet, a push goes to `states/<library_name>/`, where the core reads it.

        It used to go to the top of `STATE_DIR`, where no sorted core looks.
        The pushed name's slot does not matter; the broker files it into its own.

        Args:
            emu: The session.
        """
        target = emu.state_target("Game (USA).state3")

        assert target == retroarch.STATE_DIR / "Gambatte" / "Game (USA).state"

    def test_a_push_replaces_the_state_already_in_the_slot(self, emu: retroarch.Retroarch) -> None:
        """An existing slot file is where the push goes.

        Args:
            emu: The session.
        """
        existing = retroarch.STATE_DIR / "Gambatte" / "Game (USA).state"
        existing.parent.mkdir()
        existing.write_bytes(b"old")

        assert emu.state_target("Game (USA).state") == existing

    def test_no_platform_falls_back_to_the_top_of_the_state_dir(self, emu: retroarch.Retroarch) -> None:
        """Without a platform there is no library name to sort by.

        Args:
            emu: The session.
        """
        emu.platform = None

        assert emu.state_target("Game (USA).state") == retroarch.STATE_DIR / "Game (USA).state"

    @pytest.mark.parametrize("filename", ["Other (USA).state", "Game (USA).state\n", "Game (USA).srm"])
    def test_a_name_that_is_not_this_content_s_state_has_no_target(
        self, emu: retroarch.Retroarch, filename: str
    ) -> None:
        """Another game's state, a name with a trailing newline, or an SRAM file is refused.

        Args:
            emu: The session.
            filename: The pushed name.
        """
        assert emu.state_target(filename) is None


@pytest.fixture
def ra_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point RetroArch's data, state and save dirs, and its save root, at tmp_path.

    Args:
        tmp_path: The per-test temporary directory.
        monkeypatch: The pytest monkeypatch fixture.

    Returns:
        The patched data root.
    """
    monkeypatch.setattr(retroarch, "RA_DATA_DIR", tmp_path)
    monkeypatch.setattr(retroarch, "STATE_DIR", tmp_path / "states")
    monkeypatch.setattr(retroarch, "SAVE_DIR", tmp_path / "saves")
    monkeypatch.setattr(retroarch.Retroarch, "save_root", tmp_path)
    return tmp_path


def _on(platform: Optional[str]) -> retroarch.Retroarch:
    """A RetroArch session set to one platform.

    Args:
        platform: The RomM platform slug, or None.

    Returns:
        The session.
    """
    emu = retroarch.Retroarch()
    emu.platform = platform
    return emu


_SRM_EXPECTED = "one non-empty <name>.srm, the core's SRAM"
"""The shape a refused save is told to take, spelled out so the tests do not lean on the module."""
_SRM_OR_SAV_EXPECTED = "one non-empty <name>.srm or <name>.sav, the core's SRAM"
"""The shape a refused save is told to take where the core reads a `.sav` as its `.srm`."""
_STATE_AS_SAVE = "a RetroArch state, which is PUT to /api/session/state-file after activate"
"""The detail a state sent as a save is refused with."""
_PUSHED = "a state PUT to /api/session/state-file after activate, with resume_slot set"
"""What the kind gate tells a state sent to an emulator that takes states through the push routes."""
_WII_SHAPE = "title/<00010000|00010001|00010004>/<title id>/data/..."
"""The one save shape a Wii session advertises."""
_WII_EXPECTED = f"a Wii save, {_WII_SHAPE}"
"""What a refused Wii save is told to look like."""
_WII_NAND = "saves/dolphin-emu/User/Wii"
"""Where the Dolphin core keeps its emulated NAND, relative to the data root."""
_WII_PROTECTED = (f"{_WII_NAND}/title/00000001/*", f"{_WII_NAND}/title/????????/????????/content/*")
"""The globs no Wii import may write: system titles, and every title's installed content."""
_ID32 = "0" * 32
"""An Azahar id0 or id1: a 128-bit hash, as 32 hex digits."""
_N3DS_SD = f"saves/Azahar/Azahar/sdmc/Nintendo 3DS/{_ID32}/{_ID32}"
"""The emulated SD card's title tree, as Azahar lays it out."""
_N3DS_SHAPES = (
    "saves/Azahar/Azahar/sdmc/Nintendo 3DS/<id0>/<id1>/title/<high>/<low>/...",
    "saves/Azahar/Azahar/sdmc/Nintendo 3DS/<id0>/<id1>/extdata/<high>/<low>/...",
    "saves/Azahar/Azahar/nand/data/<id0>/...",
)
"""The save shapes a 3DS session advertises."""
_N3DS_EXPECTED = "a 3DS save, " + " or ".join(_N3DS_SHAPES)
"""What a refused 3DS save is told to look like."""
_N3DS_PROTECTED = (
    f"saves/Azahar/Azahar/nand/data/{'?' * 32}/sysdata/*",
    f"saves/Azahar/Azahar/sdmc/Nintendo 3DS/{'?' * 32}/{'?' * 32}/title/????????/????????/content/*",
)
"""The globs no 3DS import may write: the NAND's system save data, and every title's installed content."""


def _unconverted(suffix: str) -> str:
    """The detail a save file with an unverified suffix is refused with.

    Args:
        suffix: The member's suffix, lower-cased.

    Returns:
        The detail.
    """
    return f"{suffix} files are not placed until each core's name for them is verified; send the core's .srm"


_NGC_UNVERIFIED = (
    "the dolphin core keeps GameCube saves as GCI files in its own folders, "
    "which imports do not place yet"
)
"""The detail a GameCube save is refused with."""


def _no_srm(core: str, platform: str) -> str:
    """The detail a save is refused with where the core loads no `.srm`.

    Args:
        core: The core's name.
        platform: The RomM platform slug.

    Returns:
        The detail.
    """
    return (
        f"the {core} core does not load a .srm on {platform}; "
        "it keeps its save in a file of its own, or has none"
    )


def _member(tail: str, kind: str) -> imports.ImportMember:
    """Build a hygienic member without an archive behind it.

    Args:
        tail: The path below `.import/<kind>/`.
        kind: The declared kind.

    Returns:
        The member.
    """
    info = zipfile.ZipInfo(f".import/{kind}/{tail}")
    info.file_size = 4
    info.flag_bits |= 0x800
    member = imports.normalise_member(info, imports.ManifestEntry(info.filename, kind, "unknown"), zf=None)
    assert isinstance(member, imports.ImportMember)
    return member


@pytest.mark.parametrize(
    ("platform", "shapes", "max_members", "channel", "protected"),
    [
        ("snes", ["<name>.srm", "<name>.sav"], 1, "push", ()),
        ("gba", ["<name>.srm", "<name>.sav"], 1, "push", ()),
        ("n64", ["<name>.srm"], 1, "push", ()),
        ("psx", ["<name>.srm"], 1, "push", ()),
        ("jaguar", ["<name>.srm"], 1, "none", ()),
        ("dc", [], None, "push", ()),
        ("arcade", [], None, "push", ()),
        ("segacd", [], None, "push", ()),
        ("psp", [], None, "push", ()),
        ("ngc", [], None, "push", ()),
        ("wii", [_WII_SHAPE], None, "push", _WII_PROTECTED),
        ("3ds", list(_N3DS_SHAPES), None, "push", _N3DS_PROTECTED),
        ("ps2", [], None, "none", ()),
        (None, [], None, "none", ()),
    ],
)
def test_the_import_spec_follows_the_platform(
    platform: Optional[str],
    shapes: list[str],
    max_members: Optional[int],
    channel: str,
    protected: tuple[str, ...],
) -> None:
    """One `.srm` where the core loads SRAM from one, NAND or SD files on wii and 3ds, none elsewhere.

    A platform whose core reads a device's `.sav` as its `.srm` names that
    shape too, still one member at most.

    An empty shape list tells RomM the save is refused on that platform, and
    `place_import` says why. Jaguar's core has no states, and nothing launches
    on an unmapped platform, so neither takes a pushed state. Only wii and 3ds
    guard protected paths, since only they place more than one file.

    Args:
        platform: The RomM platform slug, or None.
        shapes: The save shapes discovery reports.
        max_members: The most saves one archive may place.
        channel: How states are taken.
        protected: The globs the spec guards.
    """
    spec = _on(platform).import_spec()

    assert spec.as_dict() == {
        "kinds": [
            {"kind": "save", "shapes": shapes, "requires_resume_slot": False, "max_members": max_members}
        ],
        "state_channel": channel,
        "card_subtree": None,
    }
    assert spec.protected == protected
    save = spec.kind("save")
    assert save is not None and save.counts_v1 is False


@pytest.mark.parametrize(
    ("platform", "rom", "name", "dest"),
    [
        ("snes", "Game (USA).sfc", "Game (USA).srm", "saves/Snes9x/Game (USA).srm"),
        ("snes", "Game (USA).sfc", "whatever.SRM", "saves/Snes9x/Game (USA).srm"),
        ("gb", "Game.gb", "Game.srm", "saves/Gambatte/Game.srm"),
        ("psx", "Game (USA).m3u", "Game (USA) (Disc 1).srm", "saves/SwanStation/Game (USA).srm"),
        ("genesis", "Sonic.md", "Sonic.srm", "saves/Genesis Plus GX/Sonic.srm"),
        ("nds", "Game.nds", "Game.srm", "saves/melonDS DS/Game.srm"),
        ("gba", "Game (USA).gba", "Game (USA).gba.sav", "saves/mGBA/Game (USA).srm"),
        ("gba", "Game (USA).gba", "Game (USA).sav", "saves/mGBA/Game (USA).srm"),
        ("gbc", "Game.gbc", "Game.SAV", "saves/Gambatte/Game.srm"),
        ("snes", "Game (USA).sfc", "other.sav", "saves/Snes9x/Game (USA).srm"),
        ("nds", "Game.nds", "Game.sav", "saves/melonDS DS/Game.srm"),
        ("sega32", "Game.32x", "Game.sav", "saves/PicoDrive/Game.srm"),
    ],
)
def test_a_srm_lands_where_the_core_loads_sram_for_the_booted_content(
    ra_dirs: Path, platform: str, rom: str, name: str, dest: str
) -> None:
    """The save is renamed to the booted content's stem, in the core's sorted dir.

    For a playlist boot that is the playlist's stem, whichever disc the save was named for.
    A `.sav` is placed the same way where the core reads one as its `.srm`,
    including MinUI's `<rom>.<ext>.sav` names.

    Args:
        ra_dirs: The patched data root.
        platform: The RomM platform slug.
        rom: The booted file's name.
        name: The member's file name.
        dest: Where it must land, relative to `save_root`.
    """
    body = import_zip({f".import/save/{name}": b"sram"})

    result = preflight_import(_on(platform), body, rom_file=ra_dirs / rom)

    assert result.refusals == ()
    assert [(p.dest, p.sidecars) for p in result.placements] == [(PurePosixPath(dest), ())]


@pytest.mark.parametrize(
    ("name", "size", "reason", "detail"),
    [
        ("sub/Game.srm", 4, "unrecognised_layout", "expected a single file"),
        ("Game.srm", 0, "incomplete_unit", "the file is empty"),
        ("sub/Game.sav", 4, "unrecognised_layout", "expected a single file"),
        ("Game.sav", 0, "incomplete_unit", "the file is empty"),
        ("Game.sav.bak", 4, "unrecognised_layout", None),
        ("Game.RTC", 4, "needs_conversion", _unconverted(".rtc")),
        ("Game.nv", 4, "needs_conversion", _unconverted(".nv")),
        ("Game.eep", 4, "needs_conversion", _unconverted(".eep")),
        ("Game.mpk", 4, "needs_conversion", _unconverted(".mpk")),
        ("Game.state", 4, "unrecognised_layout", _STATE_AS_SAVE),
        ("Game.state3", 4, "unrecognised_layout", _STATE_AS_SAVE),
        ("Game.state.auto", 4, "unrecognised_layout", _STATE_AS_SAVE),
        ("Game.bin", 4, "unrecognised_layout", None),
    ],
)
def test_a_save_that_is_not_one_srm_is_refused(
    ra_dirs: Path, name: str, size: int, reason: str, detail: Optional[str]
) -> None:
    """A nested file, an empty one, an unverified save file, a state or any other name is refused.

    snes reads a `.sav` as its `.srm`, so its refusals name both shapes. A `.sav` is held to
    the same single, non-empty file, and no other save suffix is opted in with it.

    Args:
        ra_dirs: The patched data root.
        name: The member's path below `.import/save/`.
        size: The member's size.
        reason: The refusal code.
        detail: The refusal's detail.
    """
    body = import_zip({f".import/save/{name}": b"\0" * size})

    result = preflight_import(_on("snes"), body, rom_file=ra_dirs / "Game.sfc")

    assert [(r.reason, r.member, r.expected, r.detail) for r in result.refusals] == [
        (reason, f".import/save/{name}", _SRM_OR_SAV_EXPECTED, detail)
    ]


@pytest.mark.parametrize(
    ("platform", "rom"),
    [
        ("n64", "Game.z64"),
        ("nes", "Game.nes"),
        ("famicom", "Game.nes"),
        ("genesis", "Game.md"),
        ("psx", "Game.cue"),
        ("nintendo-dsi", "Game.nds"),
        ("wonderswan", "Game.ws"),
        ("jaguar", "Game.j64"),
    ],
)
def test_a_sav_is_refused_where_the_core_s_name_for_it_is_unverified(
    ra_dirs: Path, platform: str, rom: str
) -> None:
    """A platform that takes a `.srm` but was not checked for `.sav` still asks for the core's `.srm`.

    Placed as a `.srm`, an n64 `.sra` or a Bandai NES save would load without
    an error into the wrong bytes, so the refusal stands until a core is checked.

    Args:
        ra_dirs: The patched data root.
        platform: The RomM platform slug.
        rom: The booted file's name.
    """
    body = import_zip({".import/save/Game.sav": b"sram"})

    result = preflight_import(_on(platform), body, rom_file=ra_dirs / rom)

    assert [(r.reason, r.expected, r.detail) for r in result.refusals] == [
        ("needs_conversion", _SRM_EXPECTED, _unconverted(".sav"))
    ]


def _container(name: str) -> str:
    """The detail a `.sav` wrapped in a container is refused with.

    Args:
        name: The container format's name.

    Returns:
        The detail.
    """
    return f"a {name}, not a raw save; export a raw .sav from it and send that"


_NOCASH = b"NocashGbaBackupMediaSavDataFile\x1a"
"""The no$gba `.sav` header, with its 0x1A terminator."""


@pytest.mark.parametrize(
    ("platform", "rom", "data", "container"),
    [
        ("gba", "Game.gba", _NOCASH + b"\0" * 32 + b"SRAM" + b"\xff" * 64, "no$gba save container"),
        ("nds", "Game.nds", _NOCASH + b"\0" * 32 + b"SRAM" + b"\xff" * 64, "no$gba save container"),
        ("gba", "Game.gba", b"\x0d\0\0\0SharkPortSave\0\0\x0f\0", "SharkPort or Xploder save container"),
        ("gba", "Game.gba", b"ADVSAVEG" + b"\0" * 64, "GameShark Advance save container"),
        ("nds", "Game.nds", b"ARDS000000000001" + b"\0" * 484, "Action Replay DS save container"),
        ("snes", "Game.sfc", _NOCASH + b"\0" * 8, "no$gba save container"),
    ],
)
def test_a_sav_wrapped_in_a_container_is_refused(
    ra_dirs: Path, platform: str, rom: str, data: bytes, container: str
) -> None:
    """A `.sav` whose header shows a tool's container would load into SRAM as garbage, so it is refused.

    RetroArch copies the file into SRAM byte for byte and no `sav_is_srm` core
    unwraps these, so placed as the `.srm` the save would silently not load.

    Args:
        ra_dirs: The patched data root.
        platform: The RomM platform slug.
        rom: The booted file's name.
        data: The member's bytes, opening with the container's header.
        container: The format the refusal names.
    """
    body = import_zip({".import/save/Game.sav": data})

    result = preflight_import(_on(platform), body, rom_file=ra_dirs / rom)

    assert result.placements == ()
    assert [(r.reason, r.expected, r.detail) for r in result.refusals] == [
        ("needs_conversion", _SRM_OR_SAV_EXPECTED, _container(container))
    ]


@pytest.mark.parametrize(
    "data",
    [
        # One byte short of each header, or the right bytes at the wrong offset.
        _NOCASH[:-1] + b"\0" + b"\xff" * 64,
        b"\x0d\0\0\0SharkPortSav",
        b"SharkPortSave" + b"\0" * 32,
        b"ADVSAVE\0" + b"\0" * 64,
        b"\0ADVSAVEG" + b"\0" * 64,
        b"ARDS00000000000\0" + b"\0" * 64,
        # The same bytes later in the file are save data, not a header.
        b"\xff" * 64 + _NOCASH,
        # A raw save followed by a trailer: RetroArch cuts it to the core's SRAM size.
        b"\xff" * 8192 + b"|<--Snip above here to create a raw sav by excluding this DeSmuME savedata footer:"
        b"\0" * 24 + b"|-DESMUME SAVE-|",
        b"\xff" * 32768 + b"\x01" * 48,
        b"s",
    ],
)
def test_a_raw_sav_that_only_resembles_a_container_is_placed(ra_dirs: Path, data: bytes) -> None:
    """Only a full header at its own offset refuses: anything else is a raw save the core reads.

    Args:
        ra_dirs: The patched data root.
        data: The member's bytes.
    """
    body = import_zip({".import/save/Game.sav": data})

    result = preflight_import(_on("gba"), body, rom_file=ra_dirs / "Game.gba")

    assert result.refusals == ()
    assert [p.dest for p in result.placements] == [PurePosixPath("saves/mGBA/Game.srm")]


def test_a_srm_is_never_sniffed_for_a_container(ra_dirs: Path) -> None:
    """A `.srm` is taken as the core's own file, whatever it opens with."""
    body = import_zip({".import/save/Game.srm": _NOCASH + b"\xff" * 64})

    result = preflight_import(_on("gba"), body, rom_file=ra_dirs / "Game.gba")

    assert result.refusals == ()
    assert [p.dest for p in result.placements] == [PurePosixPath("saves/mGBA/Game.srm")]


@pytest.mark.parametrize(
    ("platform", "reason", "expected", "detail", "suggest"),
    [
        (
            "psp",
            "destination_unresolvable",
            "a PSP SAVEDATA folder, launched on ppsspp",
            "the PPSSPP core keeps saves as SAVEDATA folders, not a .srm",
            "ppsspp",
        ),
        ("ngc", "shape_unverified", None, _NGC_UNVERIFIED, None),
        ("dc", "destination_unresolvable", None, _no_srm("flycast", "dc"), None),
        ("arcade", "destination_unresolvable", None, _no_srm("fbneo", "arcade"), None),
        ("fds", "destination_unresolvable", None, _no_srm("mesen", "fds"), None),
        ("segacd", "destination_unresolvable", None, _no_srm("genesis_plus_gx", "segacd"), None),
        ("atari5200", "destination_unresolvable", None, _no_srm("a5200", "atari5200"), None),
        ("ps2", "destination_unresolvable", None, "RetroArch has no core for platform 'ps2'", None),
        (None, "destination_unresolvable", None, "RetroArch has no core for platform None", None),
    ],
)
def test_a_save_on_a_platform_without_a_srm_is_refused_with_the_reason(
    ra_dirs: Path,
    platform: Optional[str],
    reason: str,
    expected: Optional[str],
    detail: str,
    suggest: Optional[str],
) -> None:
    """A platform whose core loads no `.srm`, and an unmapped one, refuse it, each saying why.

    fds and segacd share their core with nes and genesis, which take one: the
    answer is per platform, not per core.

    Args:
        ra_dirs: The patched data root.
        platform: The RomM platform slug, or None.
        reason: The refusal code.
        expected: The refusal's expected shape.
        detail: The refusal's detail.
        suggest: The emulator the refusal points at, or None.
    """
    body = import_zip({".import/save/Game.srm": b"sram"})

    result = preflight_import(_on(platform), body, rom_file=ra_dirs / "Game.iso")

    assert [(r.reason, r.expected, r.detail, r.suggest_emulator) for r in result.refusals] == [
        (reason, expected, detail, suggest)
    ]


@pytest.mark.parametrize("platform", sorted(retroarch.PLATFORMS))
def test_a_platform_advertises_a_srm_exactly_when_it_places_one(ra_dirs: Path, platform: str) -> None:
    """The spec's `.srm` shape and `place_import` agree on every platform in the table.

    `suggest_for` reads the shapes for one ending in `.srm`, so a platform
    that advertised a `.srm` it then refused would send players to a dead
    end. Wii and 3ds advertise other shapes, and refuse a `.srm`.

    Args:
        ra_dirs: The patched data root.
        platform: The RomM platform slug.
    """
    emu = _on(platform)
    body = import_zip({".import/save/Game.srm": b"sram"})

    result = preflight_import(emu, body, rom_file=ra_dirs / "Game.bin")

    save = emu.import_spec().kind("save")
    assert save is not None
    advertised = any(shape.endswith(".srm") for shape in save.shapes)
    assert advertised is (result.refusals == ()), [r.as_dict() for r in result.refusals]


@pytest.mark.parametrize("platform", sorted(retroarch.PLATFORMS))
def test_a_platform_advertises_a_sav_exactly_when_it_places_one(ra_dirs: Path, platform: str) -> None:
    """The spec's `.sav` shape and `place_import` agree on every platform in the table.

    Args:
        ra_dirs: The patched data root.
        platform: The RomM platform slug.
    """
    emu = _on(platform)
    body = import_zip({".import/save/Game.sav": b"sram"})

    result = preflight_import(emu, body, rom_file=ra_dirs / "Game.bin")

    save = emu.import_spec().kind("save")
    assert save is not None
    advertised = "<name>.sav" in save.shapes
    assert advertised is (result.refusals == ()), [r.as_dict() for r in result.refusals]
    assert advertised is (platform in _SAV_PLATFORMS)


@pytest.mark.parametrize(
    ("flag", "shapes", "reasons"),
    [
        ({"sav_is_srm": True}, ["<name>.srm", "<name>.sav"], []),
        ({}, ["<name>.srm"], ["needs_conversion"]),
    ],
)
def test_a_vetted_alternate_takes_a_sav_only_when_it_says_so(
    ra_dirs: Path,
    monkeypatch: pytest.MonkeyPatch,
    flag: dict[str, bool],
    shapes: list[str],
    reasons: list[str],
) -> None:
    """An alternate states its own `sav_is_srm`; the default core's never carries over to it.

    snes9x reads a `.sav` as its `.srm`, which says nothing about another core on snes.

    Args:
        ra_dirs: The patched data root.
        monkeypatch: The pytest monkeypatch fixture.
        flag: What the alternate says about `sav_is_srm`, if anything.
        shapes: The save shapes discovery lists for it.
        reasons: The refusals a `.sav` gets on it.
    """
    alternate = {"library_name": "bsnes", "save_ram": True, **flag}
    snes = {**retroarch.PLATFORMS["snes"], "alternates": {"bsnes": alternate}}
    monkeypatch.setitem(retroarch.PLATFORMS, "snes", snes)
    emu = _with_core("snes", "bsnes")
    body = import_zip({".import/save/Game.sav": b"sram"})

    result = preflight_import(emu, body, rom_file=ra_dirs / "Game.sfc")

    save = emu.import_spec().kind("save")
    assert save is not None
    assert list(save.shapes) == shapes
    assert [r.reason for r in result.refusals] == reasons


def test_a_srm_with_no_rom_to_name_it_after_is_refused(ra_dirs: Path) -> None:
    """RetroArch names SRAM after the booted file, so without one there is nowhere to put it.

    Args:
        ra_dirs: The patched data root.
    """
    body = import_zip({".import/save/Game.srm": b"sram"})

    result = preflight_import(_on("snes"), body, rom_file=None)

    assert [(r.reason, r.detail) for r in result.refusals] == [
        ("destination_unresolvable", "no rom file to name the save after")
    ]


@pytest.mark.parametrize(
    ("platform", "kind", "reason", "expected"),
    [
        ("snes", "state", "state_uses_push", _PUSHED),
        ("jaguar", "state", "kind_not_accepted", "save"),
        ("psx", "memcard", "kind_not_accepted", "save"),
    ],
)
def test_a_state_or_a_card_is_refused_by_the_kind_gate(
    ra_dirs: Path, platform: str, kind: str, reason: str, expected: str
) -> None:
    """A state is pushed where the core has states; a card is resent as the core's `.srm` save.

    Args:
        ra_dirs: The patched data root.
        platform: The RomM platform slug.
        kind: The member's declared kind.
        reason: The refusal code.
        expected: The refusal's expected shape.
    """
    body = import_zip({f".import/{kind}/Game.state": b"x"})

    result = preflight_import(_on(platform), body, rom_file=ra_dirs / "Game.bin", resume_slot=0)

    assert [(r.reason, r.expected) for r in result.refusals] == [(reason, expected)]


def test_two_srm_members_are_both_refused(ra_dirs: Path) -> None:
    """RetroArch loads one SRAM file per content, so two members would land on the same file.

    Args:
        ra_dirs: The patched data root.
    """
    body = import_zip({".import/save/A.srm": b"a", ".import/save/B.srm": b"b"})

    result = preflight_import(_on("snes"), body, rom_file=ra_dirs / "Game.sfc")

    assert [(r.reason, r.member, r.detail) for r in result.refusals] == [
        ("destination_conflict", ".import/save/A.srm", "another member lands on the same file"),
        ("destination_conflict", ".import/save/B.srm", "another member lands on the same file"),
    ]


def test_a_sav_and_a_srm_for_the_same_content_are_both_refused(ra_dirs: Path) -> None:
    """Both would become the one `.srm`, so neither is picked over the other.

    Args:
        ra_dirs: The patched data root.
    """
    body = import_zip({".import/save/Game.sav": b"a", ".import/save/Game.srm": b"b"})

    result = preflight_import(_on("gba"), body, rom_file=ra_dirs / "Game.gba")

    assert [(r.reason, r.member) for r in result.refusals] == [
        ("destination_conflict", ".import/save/Game.sav"),
        ("destination_conflict", ".import/save/Game.srm"),
    ]


def test_a_sav_over_the_archive_s_srm_for_the_content_is_a_conflict(ra_dirs: Path) -> None:
    """A `.sav` never silently replaces the `.srm` the restored archive already holds.

    Args:
        ra_dirs: The patched data root.
    """
    body = import_zip({".import/save/Game.sav": b"new"}, v1={"saves/mGBA/Game.srm": b"old"})

    result = preflight_import(_on("gba"), body, rom_file=ra_dirs / "Game.gba")

    assert [(r.reason, r.member) for r in result.refusals] == [
        ("destination_conflict", ".import/save/Game.sav")
    ]


def test_an_imported_sav_is_written_byte_for_byte_as_the_srm(ra_dirs: Path) -> None:
    """The broker renames a `.sav`, never converts it: the core reads the same bytes.

    Args:
        ra_dirs: The patched data root.
    """
    emu = _on("gba")
    sram = bytes(range(256)) * 128
    body = import_zip({".import/save/Game (USA).gba.sav": sram})
    result = preflight_import(emu, body, rom_file=ra_dirs / "Game (USA).gba")

    report = restore_import(emu, body, result)

    assert (report["imported"], report["failed"]) == (1, 0)
    assert (ra_dirs / "saves" / "mGBA" / "Game (USA).srm").read_bytes() == sram


def test_a_srm_the_archive_already_holds_for_the_content_is_a_conflict(ra_dirs: Path) -> None:
    """An archived `.srm` at the import's destination is not silently overwritten.

    Args:
        ra_dirs: The patched data root.
    """
    body = import_zip({".import/save/Game.srm": b"new"}, v1={"saves/Snes9x/Game.srm": b"old"})

    result = preflight_import(_on("snes"), body, rom_file=ra_dirs / "Game.sfc")

    assert [(r.reason, r.member) for r in result.refusals] == [
        ("destination_conflict", ".import/save/Game.srm")
    ]


def test_the_archive_s_other_save_files_do_not_count_against_the_one_srm(ra_dirs: Path) -> None:
    """Another game's `.srm` or a clock file in the archive leaves room for the import.

    Args:
        ra_dirs: The patched data root.
    """
    body = import_zip(
        {".import/save/Game.srm": b"new"},
        v1={"saves/Snes9x/Other.srm": b"other", "saves/Snes9x/Game.rtc": b"clock"},
    )

    result = preflight_import(_on("snes"), body, rom_file=ra_dirs / "Game.sfc")

    assert result.refusals == ()
    assert [p.dest for p in result.placements] == [PurePosixPath("saves/Snes9x/Game.srm")]


@pytest.mark.parametrize(("name", "logged"), [("Old Name.srm", True), ("Game.srm", False)])
def test_a_srm_renamed_for_the_booted_content_is_logged(
    ra_dirs: Path, caplog: pytest.LogCaptureFixture, name: str, logged: bool
) -> None:
    """The member's own stem is discarded, and the log says so when it differed.

    Either way the save is accepted, so a missing log line is never a refusal.

    Args:
        ra_dirs: The patched data root.
        caplog: Pytest's log capture.
        name: The member's file name.
        logged: Whether the rename is logged.
    """
    body = import_zip({f".import/save/{name}": b"sram"})

    with caplog.at_level(logging.INFO, logger=retroarch.log.name):
        result = preflight_import(_on("snes"), body, rom_file=ra_dirs / "Game.sfc")

    assert result.refusals == ()
    assert [p.dest.as_posix() for p in result.placements] == ["saves/Snes9x/Game.srm"]
    assert (f"import .import/save/{name} placed as saves/Snes9x/Game.srm" in caplog.text) is logged


@pytest.mark.parametrize(
    ("platform", "tail", "kind", "suggestion"),
    [
        ("snes", "Game.srm", "save", "retroarch"),
        ("gb", "Game.srm", "save", "retroarch"),
        ("snes", "Game.state1", "state", "retroarch"),
        ("jaguar", "Game.state", "state", None),
        ("psp", "Game.srm", "save", None),
        ("ngc", "Game.srm", "save", None),
        ("3ds", "Game.srm", "save", None),
        ("dc", "Game.srm", "save", None),
        ("arcade", "Game.srm", "save", None),
        ("ps2", "Game.srm", "save", None),
        (None, "Game.srm", "save", None),
    ],
)
def test_retroarch_is_suggested_only_where_it_would_take_the_member(
    platform: Optional[str], tail: str, kind: str, suggestion: Optional[str]
) -> None:
    """Another emulator's refusal points at RetroArch only where RetroArch's spec takes the member.

    Args:
        platform: The RomM platform slug, or None.
        tail: The member's path below `.import/<kind>/`.
        kind: The member's declared kind.
        suggestion: The emulator suggested, or None.
    """
    assert imports.suggest_for(_member(tail, kind), platform) == suggestion


@pytest.mark.parametrize(
    ("platform", "tail", "suggestion"),
    [
        ("snes", "Game.state1", "retroarch"),
        ("psx", "Game.state1", "retroarch"),
        ("psx", "Game.state.auto", "retroarch"),
        ("psx", "Game.srm", None),
        ("dc", "Game.srm", None),
        ("snes", "Game.state", None),
    ],
)
def test_a_state_suggests_retroarch_only_under_a_retroarch_slot_name(
    platform: str, tail: str, suggestion: Optional[str]
) -> None:
    """A push channel is not enough: `state_target` would refuse a `.srm` declared as a state.

    A bare `.state` is left out too, as `LIBRETRO_STATE_RE` leaves it out:
    flycast takes that name as its own.

    Args:
        platform: The RomM platform slug.
        tail: The member's path below `.import/state/`.
        suggestion: The emulator suggested, or None.
    """
    assert imports.suggest_for(_member(tail, "state"), platform) == suggestion


def test_an_imported_srm_is_written_where_the_core_loads_it(ra_dirs: Path) -> None:
    """The restore writes the save into the core's sorted dir, byte for byte.

    Args:
        ra_dirs: The patched data root.
    """
    emu = _on("snes")
    sram = bytes(range(256)) * 32
    body = import_zip({".import/save/whatever.srm": sram})
    result = preflight_import(emu, body, rom_file=ra_dirs / "Game (USA).sfc")

    report = restore_import(emu, body, result)

    assert (report["imported"], report["failed"]) == (1, 0)
    assert (ra_dirs / "saves" / "Snes9x" / "Game (USA).srm").read_bytes() == sram


@pytest.mark.parametrize(
    ("platform", "shapes", "channel", "slot"),
    [
        ("snes", ["<name>.srm", "<name>.sav"], "push", retroarch.STATE_SLOT),
        ("jaguar", ["<name>.srm"], "none", None),
        ("dc", [], "push", retroarch.STATE_SLOT),
        ("wii", [_WII_SHAPE], "push", retroarch.STATE_SLOT),
        ("3ds", list(_N3DS_SHAPES), "push", retroarch.STATE_SLOT),
    ],
)
def test_discovery_reports_the_srm_and_the_state_slot(
    client: TestClient, platform: str, shapes: list[str], channel: str, slot: Optional[int]
) -> None:
    """Discovery answers the platform's spec, and names the slot only where the core has states.

    On dc the Flycast core keeps VMU files rather than a `.srm`, so no save shape is offered.

    Args:
        client: The app, served without a secret.
        platform: The RomM platform slug.
        shapes: The save shapes it must report.
        channel: The state channel it must report.
        slot: The state slot it must report.
    """
    params = {"emulator": "retroarch", "platform": platform}
    response = client.get(f"{PREFIX}/api/session/import-spec", params=params)

    assert response.status_code == 200
    body = response.json()
    assert (body["kinds"][0]["shapes"], body["state_channel"], body["state_slot"]) == (shapes, channel, slot)


# -- Wii, 3DS and GameCube saves --

_WII_ROMM = imports.RomRef(1, "Game", "wii", title_id="RMCE01")
"""RomM's rom for a Wii game whose code is `RMCE`."""
_N3DS_ROMM = imports.RomRef(1, "Game", "3ds", title_id="0004000000030100")
"""RomM's rom for a 3DS game whose title id is `0004000000030100`."""
_N3DS_TITLE = f"{_N3DS_SD}/title/00040000/00030100"
"""That game's folder on the emulated SD card."""


def _place_save(
    ra_dirs: Path, platform: str, tail: str, rom: Optional[imports.RomRef] = None
) -> imports.PreflightResult:
    """Preflight one `.import/save/<tail>` member on a platform.

    Args:
        ra_dirs: The patched data root.
        platform: The RomM platform slug.
        tail: The member's path below `.import/save/`.
        rom: The activate body's rom, or None.

    Returns:
        What preflight decided.
    """
    body = import_zip({f".import/save/{tail}": b"data"})
    return preflight_import(_on(platform), body, rom_file=ra_dirs / "Game.iso", rom=rom)


def test_only_ngc_wii_and_3ds_scope_their_saves() -> None:
    """`_srm_dir` has no generic answer for a scoped core, so a new scoped platform has to be looked at."""
    scoped = {slug for slug, info in retroarch.PLATFORMS.items() if "save_subtrees" in info}

    assert scoped == {"ngc", "wii", "3ds"}


@pytest.mark.parametrize(
    ("tail", "dest"),
    [
        ("title/00010000/524D4345/data/banner.bin", "title/00010000/524d4345/data/banner.bin"),
        ("Wii/title/00010000/524D4345/data/banner.bin", "title/00010000/524d4345/data/banner.bin"),
        (
            "saves/dolphin-emu/User/Wii/title/00010000/524D4345/data/opt/save.dat",
            "title/00010000/524d4345/data/opt/save.dat",
        ),
        ("title/00010001/524d4345/data/save.dat", "title/00010001/524d4345/data/save.dat"),
    ],
)
def test_a_wii_nand_save_lands_in_the_cores_nand(ra_dirs: Path, tail: str, dest: str) -> None:
    """The title folder is found under any of the wrappers, and lands in the core's NAND in lower case.

    Args:
        ra_dirs: The patched data root.
        tail: The member's path below `.import/save/`.
        dest: Where it must land, below the core's Wii folder.
    """
    result = _place_save(ra_dirs, "wii", tail, _WII_ROMM)

    assert result.refusals == ()
    assert [p.dest.as_posix() for p in result.placements] == [f"{_WII_NAND}/{dest}"]


def test_a_wii_save_for_another_game_is_refused_with_the_override_hint(ra_dirs: Path) -> None:
    """A title folder for another game is `identity_mismatch`, and the hint points at RomM's override.

    Args:
        ra_dirs: The patched data root.
    """
    result = _place_save(ra_dirs, "wii", "title/00010000/524D4346/data/save.dat", _WII_ROMM)

    assert [(r.reason, r.member, r.expected, r.detail) for r in result.refusals] == [
        (
            "identity_mismatch",
            ".import/save/title/00010000/524D4346/data/save.dat",
            _WII_EXPECTED,
            "member 524D4346, session 524D4345 (from romm)"
            " - fix via PUT /api/roms/{id}/identity if RomM is wrong",
        )
    ]


def test_a_wii_save_is_placed_when_nobody_names_the_game(ra_dirs: Path) -> None:
    """With no id from RomM, the strict check has nothing to compare against, so it places the save.

    Args:
        ra_dirs: The patched data root.
    """
    result = _place_save(ra_dirs, "wii", "title/00010000/524D4346/data/save.dat")

    assert result.refusals == ()
    assert [p.dest.as_posix() for p in result.placements] == [
        f"{_WII_NAND}/title/00010000/524d4346/data/save.dat"
    ]


@pytest.mark.parametrize(
    "tail",
    [
        "title/00000001/00000002/data/setting.txt",
        "Wii/title/00000001/00000002/data/setting.txt",
        "title/00010000/524D4345/content/00000001.app",
        "title/00010001/48414141/content/00000000.app",
    ],
)
def test_wii_system_titles_and_install_data_are_protected(ra_dirs: Path, tail: str) -> None:
    """A system title's tree and a title's installed content are inside the saves and refused as protected.

    Args:
        ra_dirs: The patched data root.
        tail: The member's path below `.import/save/`.
    """
    result = _place_save(ra_dirs, "wii", tail, _WII_ROMM)

    assert [(r.reason, r.member) for r in result.refusals] == [
        ("protected_destination", f".import/save/{tail}")
    ]


@pytest.mark.parametrize("tail", ["sys/SYSCONF", "Wii/sys/SYSCONF", "ticket/00010000/524d4345.tik"])
def test_wii_sys_and_ticket_are_outside_the_saves(ra_dirs: Path, tail: str) -> None:
    """The platform's save subtrees leave `sys` and `ticket` out, so the plan check refuses them.

    Args:
        ra_dirs: The patched data root.
        tail: The member's path below `.import/save/`.
    """
    result = _place_save(ra_dirs, "wii", tail, _WII_ROMM)

    assert [(r.reason, r.member) for r in result.refusals] == [
        ("unrecognised_layout", f".import/save/{tail}")
    ]


@pytest.mark.parametrize(
    ("tail", "reason"),
    [
        ("data.bin", "needs_conversion"),
        ("private/wii/title/RMCE/data.bin", "needs_conversion"),
        ("nand.bin", "source_incompatible"),
        ("USA/Card A/01-GZLE-zelda.gci", "unrecognised_layout"),
        ("shared2/menu/FaceLib/RFL_DB.dat", "unrecognised_layout"),
        ("title/00010000/524D4345/banner.bin", "unrecognised_layout"),
        ("Game.bin", "unrecognised_layout"),
    ],
)
def test_a_wii_member_that_is_not_a_title_save_is_refused_by_what_it_looks_like(
    ra_dirs: Path, tail: str, reason: str
) -> None:
    """An SD-card export, a whole NAND, a GameCube save and any other layout each get their own code.

    Args:
        ra_dirs: The patched data root.
        tail: The member's path below `.import/save/`.
        reason: The refusal code.
    """
    result = _place_save(ra_dirs, "wii", tail, _WII_ROMM)

    assert [(r.reason, r.expected) for r in result.refusals] == [(reason, _WII_EXPECTED)]


def test_an_imported_wii_save_is_written_into_the_nand(ra_dirs: Path) -> None:
    """The restore writes the file where the Dolphin core reads the title's data, byte for byte.

    Args:
        ra_dirs: The patched data root.
    """
    emu = _on("wii")
    body = import_zip({".import/save/Wii/title/00010000/524D4345/data/save.dat": b"nand"})
    result = preflight_import(emu, body, rom_file=ra_dirs / "Game.iso", rom=_WII_ROMM)

    report = restore_import(emu, body, result)

    assert (report["imported"], report["failed"]) == (1, 0)
    written = ra_dirs / _WII_NAND / "title/00010000/524d4345/data/save.dat"
    assert written.read_bytes() == b"nand"


@pytest.mark.parametrize(
    "tail",
    [
        f"{_N3DS_TITLE}/data/00000001/game.sav",
        f"{_N3DS_SD}/extdata/00000000/00001234/00000001",
        f"saves/Azahar/Azahar/nand/data/{_ID32}/extdata/00048000/f000000b/Quota.dat",
    ],
)
def test_a_3ds_save_is_placed_exactly_as_named(ra_dirs: Path, tail: str) -> None:
    """A member already under Azahar's SD or NAND folders keeps every component of its path.

    Args:
        ra_dirs: The patched data root.
        tail: The member's path below `.import/save/`.
    """
    result = _place_save(ra_dirs, "3ds", tail, _N3DS_ROMM)

    assert result.refusals == ()
    assert [p.dest.as_posix() for p in result.placements] == [tail]


def test_a_3ds_title_for_another_game_is_refused_with_the_override_hint(ra_dirs: Path) -> None:
    """The title in the path is held to the session's title id; extdata carries no such id.

    Args:
        ra_dirs: The patched data root.
    """
    other = f"{_N3DS_SD}/title/00040000/00030200/data/00000001/game.sav"

    result = _place_save(ra_dirs, "3ds", other, _N3DS_ROMM)

    assert [(r.reason, r.expected, r.detail) for r in result.refusals] == [
        (
            "identity_mismatch",
            _N3DS_EXPECTED,
            "member 0004000000030200, session 0004000000030100 (from romm)"
            " - fix via PUT /api/roms/{id}/identity if RomM is wrong",
        )
    ]


@pytest.mark.parametrize("rom", [None, imports.RomRef(1, "Game", "3ds", title_id="0004000000030100")])
def test_a_3ds_extdata_and_a_title_without_a_session_id_are_not_held_to_an_id(
    ra_dirs: Path, rom: Optional[imports.RomRef]
) -> None:
    """Extdata is shared between titles, so it is placed whatever the session's id; so is a title with no id.

    Args:
        ra_dirs: The patched data root.
        rom: The activate body's rom, or None.
    """
    extdata = f"{_N3DS_SD}/extdata/00000000/00009999/00000001"

    assert _place_save(ra_dirs, "3ds", extdata, rom).refusals == ()
    if rom is None:
        other = f"{_N3DS_SD}/title/00040000/00030200/data/00000001/game.sav"
        assert _place_save(ra_dirs, "3ds", other, rom).refusals == ()


@pytest.mark.parametrize(
    "tail",
    [
        f"saves/Azahar/Azahar/nand/data/{_ID32}/sysdata/00010011/00000000",
        f"{_N3DS_TITLE}/content/00000000.app",
    ],
)
def test_3ds_system_save_data_and_install_data_are_protected(ra_dirs: Path, tail: str) -> None:
    """The NAND's system save data and a title's installed content are refused as protected.

    Args:
        ra_dirs: The patched data root.
        tail: The member's path below `.import/save/`.
    """
    result = _place_save(ra_dirs, "3ds", tail, _N3DS_ROMM)

    assert [(r.reason, r.member) for r in result.refusals] == [
        ("protected_destination", f".import/save/{tail}")
    ]


@pytest.mark.parametrize(
    "tail",
    [
        "game.sav",
        "title/00040000/00030100/data/00000001/game.sav",
        "Azahar/sdmc/Nintendo 3DS/" + _ID32 + "/" + _ID32 + "/title/00040000/00030100/data/x",
        "saves/Azahar/Azahar/config/qt-config.ini",
        f"saves/Azahar/Azahar/sdmc/Nintendo 3DS/{_ID32}/{_ID32}/dbs/title.db",
        f"saves/Azahar/Azahar/sdmc/Nintendo 3DS/{_ID32}/{_ID32}/title/00040000/00030100",
        f"saves/Azahar/Azahar/sdmc/Nintendo 3DS/{_ID32}/title/00040000/00030100/data/x",
        f"saves/Azahar/Azahar/sdmc/Nintendo 3DS/{'0' * 31}/{_ID32}/title/00040000/00030100/data/x",
        f"saves/Azahar/Azahar/sdmc/Nintendo 3DS/{_ID32}/{_ID32}/title/0004/00030100/data/x",
        "saves/Azahar/Azahar/nand/data/short/extdata/x",
        f"saves/Azahar/Azahar/nand/{_ID32}/x",
        f"saves/Azahar/Azahar/sdmc/Nintendo 3DS/{_ID32}/{_ID32}/Nintendo DSiWare/x",
    ],
)
def test_a_3ds_member_outside_azahars_layout_is_left_unplaced(ra_dirs: Path, tail: str) -> None:
    """Anything not already in Azahar's folders, and not in the two places a save lives, is unverified.

    Args:
        ra_dirs: The patched data root.
        tail: The member's path below `.import/save/`.
    """
    result = _place_save(ra_dirs, "3ds", tail, _N3DS_ROMM)

    assert [(r.reason, r.expected, r.detail) for r in result.refusals] == [
        (
            "shape_unverified",
            _N3DS_EXPECTED,
            "3DS saves are placed only as they sit in Azahar's folders, and only inside "
            "sdmc/Nintendo 3DS or nand/data; anything else is not placed until the core's layout is verified",
        )
    ]


def test_an_imported_3ds_save_is_written_where_azahar_reads_it(ra_dirs: Path) -> None:
    """The restore writes the file to the same path under the data root.

    Args:
        ra_dirs: The patched data root.
    """
    emu = _on("3ds")
    member = f"{_N3DS_TITLE}/data/00000001/game.sav"
    body = import_zip({f".import/save/{member}": b"3ds"})
    result = preflight_import(emu, body, rom_file=ra_dirs / "Game.3ds", rom=_N3DS_ROMM)

    report = restore_import(emu, body, result)

    assert (report["imported"], report["failed"]) == (1, 0)
    assert (ra_dirs / member).read_bytes() == b"3ds"


@pytest.mark.parametrize(
    ("platform", "expected", "detail"),
    [
        (
            "wii",
            _WII_EXPECTED,
            "the dolphin core keeps Wii saves as NAND title folders, not a .srm",
        ),
        (
            "3ds",
            _N3DS_EXPECTED,
            "the azahar core keeps 3DS saves in its own SD and NAND folders, not a .srm",
        ),
    ],
)
def test_a_srm_on_wii_or_3ds_is_refused_with_the_layout_it_should_have(
    ra_dirs: Path, platform: str, expected: str, detail: str
) -> None:
    """These cores load no `.srm`, so one is refused, whatever its name, and told what to send instead.

    Args:
        ra_dirs: The patched data root.
        platform: The RomM platform slug.
        expected: The refusal's expected shape.
        detail: The refusal's detail.
    """
    result = _place_save(ra_dirs, platform, "Game.SRM")

    assert [(r.reason, r.member, r.expected, r.detail) for r in result.refusals] == [
        ("unrecognised_layout", ".import/save/Game.SRM", expected, detail)
    ]


@pytest.mark.parametrize("tail", ["Game.srm", "USA/Card A/01-GZLE-zelda.gci", "GC/USA/Card A/x.gci"])
def test_a_gamecube_save_stays_refused_as_unverified(ra_dirs: Path, tail: str) -> None:
    """The libretro Dolphin core's GameCube folder layout is not verified, so nothing is placed for it.

    Args:
        ra_dirs: The patched data root.
        tail: The member's path below `.import/save/`.
    """
    result = _place_save(ra_dirs, "ngc", tail)

    assert [(r.reason, r.member, r.expected, r.detail) for r in result.refusals] == [
        ("shape_unverified", f".import/save/{tail}", None, _NGC_UNVERIFIED)
    ]


@pytest.mark.parametrize(
    ("platform", "family"),
    [("wii", "gc_wii_disc"), ("3ds", "hex16"), ("ngc", None), ("snes", None), ("psp", None), (None, None)],
)
def test_only_wii_and_3ds_declare_an_identity_source(platform: Optional[str], family: Optional[str]) -> None:
    """The two platforms that check a title id name its family; neither reads it off the rom.

    Args:
        platform: The RomM platform slug, or None.
        family: The id family the source names, or None for no source.
    """
    source = _on(platform).identity_source()

    assert (source.family if source else None) == family
    assert source is None or (source.rom_reader, source.use_save_target) == (None, False)


def _with_core(platform: str, core: Optional[str], experimental: bool = False) -> retroarch.Retroarch:
    """A RetroArch session on one platform with a core override.

    Args:
        platform: The RomM platform slug.
        core: The core override, or None.
        experimental: Whether blocked cores may run.

    Returns:
        The session.
    """
    emu = _on(platform)
    emu.core = core
    emu.experimental_cores = experimental
    return emu


def _untested_snes_core() -> str:
    """A catalog core that shares an extension with snes and is neither default nor vetted."""
    cat = retroarch_cores.catalog()
    for core in ("mesen-s", "bsnes_mercury_balanced", "bsnes2014_accuracy"):
        tier = retroarch_cores.tier_of(retroarch.PLATFORMS, "snes", core, cat, retroarch_cores.TIERS)
        if tier == "untested":
            return core
    pytest.skip("no untested snes core in the bundled catalog")


def _state(root: Path, lib: str, name: str = "Game.state", mtime: Optional[float] = None) -> Path:
    """Write a state file under states/<lib>/.

    Args:
        root: The patched data root.
        lib: The sorted dir.
        name: The file name.
        mtime: An mtime to set, or None for now.

    Returns:
        The path.
    """
    path = root / "states" / lib / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"state")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _root_state(root: Path, name: str = "Game.state", mtime: Optional[float] = None) -> Path:
    """Write a state file directly at states/, the pre-2026-09-18 unsorted layout.

    Args:
        root: The patched data root.
        name: The file name.
        mtime: An mtime to set, or None for now.

    Returns:
        The path.
    """
    path = root / "states" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"state")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


class TestStateScope:
    """States are scoped to the running core."""

    def test_default_core_sees_only_its_own_dir(self, ra_dirs: Path) -> None:
        """A newer state from another core's dir is never picked."""
        own = _state(ra_dirs, "Snes9x", mtime=1000)
        _state(ra_dirs, "bsnes", mtime=2000)
        emu = _on("snes")
        emu._rom_base = "Game"
        assert emu.state_path() == own

    def test_untested_core_skips_other_known_cores_until_observed(self, ra_dirs: Path) -> None:
        """Before its dir is seen it looks everywhere except known cores' dirs."""
        core = _untested_snes_core()
        _state(ra_dirs, "Snes9x", mtime=2000)
        mine = _state(ra_dirs, "SomethingElse", mtime=1000)
        emu = _with_core("snes", core)
        emu.select_core()
        emu._rom_base = "Game"
        assert emu.state_path() == mine

    def test_untested_core_uses_only_its_dir_once_observed(self, ra_dirs: Path) -> None:
        """After observation the scope narrows to that dir."""
        core = _untested_snes_core()
        emu = _with_core("snes", core)
        emu.select_core()
        emu._rom_base = "Game"
        emu._launch_wall = time.time() - 5
        observed = _state(ra_dirs, "Observed Name")
        _state(ra_dirs, "Other", mtime=time.time() + 100)
        emu._observe_library_name()
        assert emu.library_name() == "Observed Name"
        assert emu.state_path() == observed

    def test_nothing_observed_keeps_corename_and_logs(
        self, ra_dirs: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A write from before launch does not confirm anything; corename stays and it says so."""
        emu = _with_core("snes", _untested_snes_core())
        emu.select_core()
        emu._launch_wall = time.time() + 100
        _state(ra_dirs, "SomeOtherDir", mtime=time.time() - 1000)
        before = emu.library_name()
        with caplog.at_level(logging.INFO):
            emu._observe_library_name()
        assert emu.library_name() == before
        assert "library_name not yet confirmed" in caplog.text

    def test_manifest_library_name_seeds_the_next_session(self) -> None:
        """The recorded name is used from the start."""
        core = _untested_snes_core()
        emu = _with_core("snes", core)
        emu.select_core()
        emu.adopt_archive_identity({"core": core, "library_name": "Recorded"})
        assert emu.library_name() == "Recorded"

    @pytest.mark.parametrize("lib", ["../x", "a/b", ".", ""])
    def test_manifest_library_name_must_be_a_plain_dir_name(self, lib: str) -> None:
        """A manifest from the archive is data RomM relayed; it must not steer paths."""
        core = _untested_snes_core()
        emu = _with_core("snes", core)
        emu.select_core()
        before = emu.library_name()
        emu.adopt_archive_identity({"core": core, "library_name": lib})
        assert emu.library_name() == before

    def test_manifest_from_another_core_is_ignored(self) -> None:
        """Only the same core's record seeds the name."""
        emu = _with_core("snes", _untested_snes_core())
        emu.select_core()
        before = emu.library_name()
        emu.adopt_archive_identity({"core": "snes9x", "library_name": "Snes9x"})
        assert emu.library_name() == before

    def test_state_target_uses_the_scoped_dir(self, ra_dirs: Path) -> None:
        """A push after a switch lands exactly in the running core's own dir, never the old one's."""
        _state(ra_dirs, "Snes9x")
        emu = _with_core("snes", _untested_snes_core())
        emu.select_core()
        emu._rom_base = "Game"
        target = emu.state_target("Game.state")
        assert target == ra_dirs / "states" / emu.library_name() / "Game.state"

    def test_default_core_prefers_a_newer_root_state_over_another_cores_dir(
        self, ra_dirs: Path
    ) -> None:
        """Root is checked, but another core's subdir never is."""
        _state(ra_dirs, "bsnes", mtime=2000)
        root = _root_state(ra_dirs, mtime=1000)
        emu = _on("snes")
        emu._rom_base = "Game"
        assert emu.state_path() == root

    def test_default_core_picks_the_newer_of_root_and_its_own_dir(self, ra_dirs: Path) -> None:
        """Root and states/<library_name>/ are both checked; newest wins."""
        _root_state(ra_dirs, mtime=1000)
        own = _state(ra_dirs, "Snes9x", mtime=2000)
        emu = _on("snes")
        emu._rom_base = "Game"
        assert emu.state_path() == own

    def test_untested_core_ignores_a_root_level_state(self, ra_dirs: Path) -> None:
        """The legacy root fallback is default/vetted only; an untested core never uses it."""
        _root_state(ra_dirs, mtime=2000)
        core = _untested_snes_core()
        emu = _with_core("snes", core)
        emu.select_core()
        emu._rom_base = "Game"
        assert emu.state_path() is None

    def test_vetted_core_ignores_a_root_level_state(
        self, ra_dirs: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Root states predate core overrides, so they are the default core's, never an alternate's."""
        root = _root_state(ra_dirs, name="Game.state1", mtime=2000)
        emu = _on("snes")
        profile = {**retroarch.PLATFORMS["snes"], "core": "bsnes", "library_name": "bsnes", "tier": "vetted"}
        monkeypatch.setattr(emu, "_profile", lambda: profile)
        monkeypatch.setattr(retroarch, "STATE_SLOT", 1)
        emu._rom_base = "Game"
        assert emu._state_scope() == ("bsnes", frozenset(), False)
        assert emu.state_path() is None
        own = _state(ra_dirs, "bsnes", name="Game.state1", mtime=1000)
        assert emu.state_path() == own != root

    def test_an_imported_save_does_not_confirm_the_observer(
        self, ra_dirs: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A .srm the broker placed before launch proves nothing about where the core writes."""
        emu = _with_core("snes", _untested_snes_core())
        emu.select_core()
        ctx = imports.ImportCtx(
            rom_file=ra_dirs / "Game.sfc", rom=None, memory_card_synced=False, excluded=(), resume_slot=None
        )
        placed = emu.place_import(_member("Game.srm", "save"), emu.import_spec(), ctx)
        assert isinstance(placed, imports.Placement)
        dest = ra_dirs / placed.dest
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"sram")
        emu._launch_wall = time.time() - 5
        with caplog.at_level(logging.INFO):
            emu._observe_library_name()
        assert emu._observed_lib is None
        assert "library_name not yet confirmed" in caplog.text

    def test_an_imported_save_lands_in_the_seeded_dir(self, ra_dirs: Path) -> None:
        """The .srm goes where the manifest says the core wrote, the same dir `state_target` uses."""
        core = _untested_snes_core()
        emu = _with_core("snes", core)
        emu.select_core()
        emu.adopt_archive_identity({"core": core, "library_name": "Recorded"})
        emu._rom_base = "Game"
        ctx = imports.ImportCtx(
            rom_file=ra_dirs / "Game.sfc", rom=None, memory_card_synced=False, excluded=(), resume_slot=None
        )
        placed = emu.place_import(_member("Game.srm", "save"), emu.import_spec(), ctx)
        assert isinstance(placed, imports.Placement)
        assert placed.dest.parts[-2] == "Recorded"
        assert emu.state_target("Game.state").parent.name == "Recorded"

    def test_a_seed_alone_does_not_narrow_the_open_scope(self, ra_dirs: Path) -> None:
        """A seed with no observation yet leaves scope open, so a wrong seed can't hide the real dir.

        The open "everywhere except known cores' dirs" scope already finds a
        correct seed's dir on its own; narrowing to the seed would instead
        hide the real dir when the seed turns out wrong, which is the failure
        observation exists to correct.
        """
        core = _untested_snes_core()
        emu = _with_core("snes", core)
        emu.select_core()
        emu.adopt_archive_identity({"core": core, "library_name": "Recorded"})
        emu._rom_base = "Game"

        # (a) A state in the seeded dir is found.
        seeded = _state(ra_dirs, "Recorded", mtime=1000)
        assert emu.state_path() == seeded

        # (b) A state in a different, unknown-named dir (the real one, when the
        # seed is wrong) is also eligible, and wins here as the newer of the two.
        real = _state(ra_dirs, "ActualDir", mtime=2000)
        assert emu.state_path() == real

    def test_observation_overrides_a_seeded_library_name(self, ra_dirs: Path) -> None:
        """Observation still corrects a manifest seed once it finds a real dir."""
        core = _untested_snes_core()
        emu = _with_core("snes", core)
        emu.select_core()
        emu.adopt_archive_identity({"core": core, "library_name": "Recorded"})
        emu._rom_base = "Game"
        emu._launch_wall = time.time() - 5
        observed = _state(ra_dirs, "Observed Name")
        emu._observe_library_name()
        assert emu.library_name() == "Observed Name"
        assert emu.state_path() == observed

    def test_a_write_slightly_before_launch_is_still_observed(self, ra_dirs: Path) -> None:
        """I2: coarse mtime rounding on some mounts can land a real write a touch before launch."""
        core = _untested_snes_core()
        emu = _with_core("snes", core)
        emu.select_core()
        emu._rom_base = "Game"
        now = time.time()
        emu._launch_wall = now
        _state(ra_dirs, "Observed Name", mtime=now - 1)
        emu._observe_library_name()
        assert emu.library_name() == "Observed Name"

    def test_a_file_untouched_since_launch_does_not_confirm_the_observer(self, ra_dirs: Path) -> None:
        """A restored or carried file with an in-window mtime proves nothing until the core rewrites it."""
        emu = _with_core("snes", _untested_snes_core())
        emu.select_core()
        restored = _state(ra_dirs, "OtherCore")
        emu._prelaunch_mtimes = retroarch._sorted_dir_mtimes()
        emu._launch_wall = time.time() - 5
        emu._observe_library_name()
        assert emu._observed_lib is None
        os.utime(restored, (time.time() + 1, time.time() + 1))
        emu._observe_library_name()
        assert emu._observed_lib == "OtherCore"

    def test_a_broker_written_state_does_not_confirm_a_seed(
        self, ra_dirs: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A mid-session push through state_target cannot itself confirm the observer."""
        core = _untested_snes_core()
        emu = _with_core("snes", core)
        emu.select_core()
        emu._rom_base = "Game"
        emu._launch_wall = time.time() - 5
        pushed = _state(ra_dirs, "PushedHere")
        emu.note_broker_state_write(pushed)
        with caplog.at_level(logging.INFO):
            emu._observe_library_name()
        assert emu._observed_lib is None
        assert "library_name not yet confirmed" in caplog.text

    def test_blocked_core_accepts_a_manifest_seed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A blocked core seeds its library_name from the manifest exactly like untested."""
        core = _untested_snes_core()
        blocked = {core: retroarch_cores.TierEntry("blocked", "x", (), None)}
        monkeypatch.setattr(retroarch_cores, "TIERS", blocked)
        emu = _with_core("snes", core, experimental=True)
        emu.select_core()
        emu.adopt_archive_identity({"core": core, "library_name": "Recorded"})
        assert emu.library_name() == "Recorded"

    def test_blocked_core_state_scope_matches_untested(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A blocked core is scoped like untested: open until observed, own dir only once it is.

        A seed alone (no observation yet) must not narrow the scope,
        for a blocked core exactly as for an untested one.
        """
        core = _untested_snes_core()
        blocked = {core: retroarch_cores.TierEntry("blocked", "x", (), None)}
        monkeypatch.setattr(retroarch_cores, "TIERS", blocked)
        emu = _with_core("snes", core, experimental=True)
        emu.select_core()
        emu.adopt_archive_identity({"core": core, "library_name": "Recorded"})
        assert emu._state_scope() == (None, emu._known_libs(), False)
        emu._observed_lib = "Recorded"
        assert emu._state_scope() == ("Recorded", frozenset(), False)

    def test_blocked_core_ignores_a_root_level_state(
        self, ra_dirs: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The legacy root fallback is default/vetted only; a blocked core never uses it."""
        _root_state(ra_dirs, mtime=2000)
        core = _untested_snes_core()
        blocked = {core: retroarch_cores.TierEntry("blocked", "x", (), None)}
        monkeypatch.setattr(retroarch_cores, "TIERS", blocked)
        emu = _with_core("snes", core, experimental=True)
        emu.select_core()
        emu._rom_base = "Game"
        assert emu.state_path() is None


class TestCoreProfile:
    """The launcher reads one resolved profile."""

    def test_no_core_reads_the_platform_entry_unchanged(self) -> None:
        """Byte-for-byte unchanged without core:."""
        emu = _on("snes")
        assert emu.archive_core() == "snes9x"
        assert emu.rom_extensions == retroarch.PLATFORMS["snes"]["extensions"]
        assert emu.core_identity() == {"core_tier": "default", "library_name": "Snes9x"}

    def test_an_untested_core_changes_every_reader(self) -> None:
        """archive_core, rom_extensions, save_subtrees and _srm_dir follow the profile."""
        core = _untested_snes_core()
        emu = _with_core("snes", core)
        emu.select_core()
        assert emu.archive_core() == core
        assert emu.save_subtrees == ("states", "saves")
        assert emu.core_identity()["core_tier"] == "untested"
        assert set(emu.rom_extensions) <= set(retroarch.PLATFORMS["snes"]["extensions"])

    def test_select_core_raises_for_an_unknown_core(self) -> None:
        """Resolution failures surface at select_core, before any clear."""
        with pytest.raises(retroarch_cores.CoreRejectedError):
            _with_core("snes", "nosuchcore").select_core()

    def test_env_opt_in_lifts_a_block(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """RETROARCH_EXPERIMENTAL_CORES works without the RomM flag."""
        core = _untested_snes_core()
        blocked = {core: retroarch_cores.TierEntry("blocked", "x", (), None)}
        monkeypatch.setattr(retroarch_cores, "TIERS", blocked)
        with pytest.raises(retroarch_cores.CoreRejectedError):
            _with_core("snes", core).select_core()
        monkeypatch.setattr(retroarch.settings, "RETROARCH_EXPERIMENTAL_CORES", True)
        emu = _with_core("snes", core)
        emu.select_core()
        assert emu.core_identity()["core_tier"] == "blocked"

    def test_rom_opt_in_lifts_a_block(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """rom.experimental_cores from RomM is enough on its own."""
        core = _untested_snes_core()
        blocked = {core: retroarch_cores.TierEntry("blocked", "x", (), None)}
        monkeypatch.setattr(retroarch_cores, "TIERS", blocked)
        _with_core("snes", core, experimental=True).select_core()

    def test_untested_core_refuses_a_file_rom_outside_its_extensions(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A default core takes a single-file ROM as is; an untested core checks it."""
        monkeypatch.setattr(retroarch, "ROM_ROOT", tmp_path)
        rom = tmp_path / "Game.zzz"
        rom.write_bytes(b"x")
        emu = _with_core("snes", _untested_snes_core())
        emu.select_core()
        assert emu.resolve_rom_file(rom) is None

    def test_untested_core_takes_a_zip_holding_its_content(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """RetroArch extracts a zip itself, so a zipped ROM reaches an untested core."""
        monkeypatch.setattr(retroarch, "ROM_ROOT", tmp_path)
        rom = tmp_path / "Game.zip"
        with zipfile.ZipFile(rom, "w") as zf:
            zf.writestr("Game.sfc", b"x")
        emu = _with_core("snes", "bsnes")
        emu.select_core()
        assert emu.resolve_rom_file(rom) == rom

    def test_untested_core_takes_a_7z_holding_its_content(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A .7z is listed with `7z l` and taken when a member fits the core."""
        monkeypatch.setattr(retroarch, "ROM_ROOT", tmp_path)
        rom = tmp_path / "Game.7z"
        rom.write_bytes(b"7z")
        owners: list[str] = []
        monkeypatch.setattr(
            retroarch.extraction_cache, "list_members",
            lambda archive, timeout, owner="": owners.append(owner) or ["dir/Game.SMC"],
        )
        emu = _with_core("snes", "bsnes")
        emu.select_core()
        assert emu.resolve_rom_file(rom) == rom
        assert owners == ["retroarch"]

    def test_untested_core_refuses_an_archive_holding_none_of_its_content(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A zipped ROM for another system is refused before launch, not at boot."""
        monkeypatch.setattr(retroarch, "ROM_ROOT", tmp_path)
        rom = tmp_path / "Game.zip"
        with zipfile.ZipFile(rom, "w") as zf:
            zf.writestr("Game.gba", b"x")
        emu = _with_core("snes", "bsnes")
        emu.select_core()
        with caplog.at_level(logging.WARNING):
            assert emu.resolve_rom_file(rom) is None
        assert "holds nothing among core bsnes's extensions" in caplog.text

    def test_untested_core_refuses_an_archive_it_cannot_list(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A corrupt zip is refused rather than handed to RetroArch."""
        monkeypatch.setattr(retroarch, "ROM_ROOT", tmp_path)
        rom = tmp_path / "Game.zip"
        rom.write_bytes(b"not a zip")
        emu = _with_core("snes", "bsnes")
        emu.select_core()
        assert emu.resolve_rom_file(rom) is None

    def test_untested_core_that_blocks_extraction_refuses_an_archive(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A core-info `block_extract` core would get the archive unopened, which it can't boot."""
        monkeypatch.setattr(retroarch, "ROM_ROOT", tmp_path)
        rom = tmp_path / "Game.zip"
        with zipfile.ZipFile(rom, "w") as zf:
            zf.writestr("Game.sfc", b"x")
        cat = retroarch_cores.catalog()
        info = dataclasses.replace(cat.cores["bsnes"], block_extract=True)
        monkeypatch.setattr(
            retroarch_cores,
            "_catalog",
            dataclasses.replace(cat, cores=MappingProxyType({**cat.cores, "bsnes": info})),
        )
        emu = _with_core("snes", "bsnes")
        emu.select_core()
        assert emu.resolve_rom_file(rom) is None

    def test_default_core_still_takes_any_file_rom(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Unchanged behavior for the default."""
        monkeypatch.setattr(retroarch, "ROM_ROOT", tmp_path)
        rom = tmp_path / "Game.zzz"
        rom.write_bytes(b"x")
        assert _on("snes").resolve_rom_file(rom) == rom

    def test_untested_launch_logs_one_warning_with_the_report_link(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """One warning naming core, platform, untested and the report URL."""
        emu = _with_core("snes", _untested_snes_core())
        with caplog.at_level(logging.WARNING):
            emu.select_core()
        warnings = [r.getMessage() for r in caplog.records if "untested" in r.getMessage()]
        assert len(warnings) == 1 and retroarch_cores.REPORT_URL in warnings[0]

    def test_base_emulator_refuses_a_core(self) -> None:
        """Only RetroArch fronts many cores."""
        from webstation_broker.emulators import get_emulator

        emu = get_emulator("pcsx2")
        emu.core = "x"
        with pytest.raises(retroarch_cores.CoreRejectedError):
            emu.select_core()


def _ra_activate(client: TestClient, roms: Path, **rom: object) -> Any:
    """Activate retroarch on snes with `launch` stubbed out.

    Args:
        client: The app client.
        roms: The redirected ROM root.
        **rom: Extra `rom` fields (core, experimental_cores).

    Returns:
        The response.
    """
    game = roms / "Game.sfc"
    game.write_bytes(b"rom")
    body = {
        "session_id": "sess-1", "emulator": "retroarch",
        "user": {"id": 1, "username": "ana", "display_name": "Ana"},
        "rom": {"id": 5, "name": "Game", "platform": "snes", "path": str(game), **rom},
    }
    return client.post(f"{PREFIX}/api/session/activate", json=body)


@pytest.fixture
def no_launch(
    monkeypatch: pytest.MonkeyPatch, ra_dirs: Path, broker_dirs: dict[str, Path]
) -> list[retroarch.Retroarch]:
    """Stub Retroarch.launch, recording the instances launched.

    Also syncs `retroarch.ROM_ROOT` to `broker_dirs["roms"]`: the two fixtures
    redirect different module globals, and `resolve_rom_file` checks the rom
    against `retroarch.ROM_ROOT` independently of the route's own ROM_ROOT check.

    Args:
        monkeypatch: The pytest monkeypatch fixture.
        ra_dirs: The patched data root.
        broker_dirs: The redirected ROM root and archive directories.

    Returns:
        The launched instances.
    """
    monkeypatch.setattr(retroarch, "ROM_ROOT", broker_dirs["roms"])
    launched: list[retroarch.Retroarch] = []
    monkeypatch.setattr(retroarch.Retroarch, "launch", lambda self, rom, slot: launched.append(self))
    return launched


class TestObserverWiring:
    """I3: every hook that can learn the running core's real dir is actually wired to it."""

    def test_start_session_calls_adopt_archive_identity_before_launch(
        self,
        client: TestClient,
        broker_dirs: dict[str, Path],
        no_launch: list[retroarch.Retroarch],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Activate's restore path adopts the archive's session identity before the launch."""
        calls: list[Any] = []
        monkeypatch.setattr(
            retroarch.Retroarch,
            "adopt_archive_identity",
            lambda self, identity: calls.append(identity),
        )
        archive = tmp_path / "incoming.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("saves/Game.srm", b"sram")
        game = broker_dirs["roms"] / "Game.sfc"
        game.write_bytes(b"rom")
        body = {
            "session_id": "sess-1", "emulator": "retroarch",
            "user": {"id": 1, "username": "ana", "display_name": "Ana"},
            "rom": {"id": 5, "name": "Game", "platform": "snes", "path": str(game)},
            "save": {"archive": str(archive)},
        }

        r = client.post(f"{PREFIX}/api/session/activate", json=body)

        assert r.status_code == 200
        assert len(calls) == 1
        assert len(no_launch) == 1

    def test_track_first_playing_calls_the_observer_on_playing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Recognizing PLAYING for the first time triggers the library-name observer."""
        emu = retroarch.Retroarch()
        emu.platform = "snes"
        emu._launch_seq = 1
        calls: list[int] = []
        monkeypatch.setattr(emu, "_observe_library_name", lambda: calls.append(1))
        monkeypatch.setattr(emu, "alive", lambda: True)
        monkeypatch.setattr(
            emu, "_send", lambda cmd, wait_prefix, timeout: "GET_STATUS PLAYING snes,Game,0"
        )

        emu._track_first_playing(1)

        assert calls == [1]

    def test_save_into_slot_calls_the_observer_on_the_first_try(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A save confirmed on its first try also triggers the observer."""
        emu = retroarch.Retroarch()
        emu.platform = "snes"
        emu._rom_base = "Game"
        emu._slot_homed = True
        calls: list[int] = []
        monkeypatch.setattr(emu, "alive", lambda: True)
        monkeypatch.setattr(emu, "_observe_library_name", lambda: calls.append(1))
        monkeypatch.setattr(emu, "_try_save", lambda: True)

        assert emu._save_into_slot(1.0) is True
        assert calls == [1]

    def test_save_into_slot_calls_the_observer_after_a_rehomed_retry(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The re-homed retry branch (a save that missed its slot) also triggers the observer."""
        emu = retroarch.Retroarch()
        emu.platform = "snes"
        emu._rom_base = "Game"
        emu._slot_homed = True
        calls: list[int] = []
        monkeypatch.setattr(emu, "alive", lambda: True)
        monkeypatch.setattr(emu, "_observe_library_name", lambda: calls.append(1))
        monkeypatch.setattr(emu, "_home_state_slot", lambda: True)
        attempts = iter([False, True])
        monkeypatch.setattr(emu, "_try_save", lambda: next(attempts))
        snapshots = iter([{}, {Path("Game.state3"): (1, 1.0)}])
        monkeypatch.setattr(retroarch, "_state_snapshot", lambda *a: next(snapshots))

        assert emu._save_into_slot(1.0) is True
        assert calls == [1]

    def test_save_into_slot_calls_the_observer_after_a_retry_past_the_menu(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A save that got past an open menu also triggers the observer."""
        emu = retroarch.Retroarch()
        emu.platform = "snes"
        emu._rom_base = "Game"
        emu._slot_homed = True
        calls: list[int] = []
        monkeypatch.setattr(emu, "alive", lambda: True)
        monkeypatch.setattr(emu, "_observe_library_name", lambda: calls.append(1))
        monkeypatch.setattr(emu, "_try_save", lambda: False)
        monkeypatch.setattr(retroarch, "_state_snapshot", lambda *a: {})
        monkeypatch.setattr(emu, "_save_past_menu", lambda: True)

        assert emu._save_into_slot(1.0) is True
        assert calls == [1]

    def test_flush_sram_calls_the_observer_on_a_confirmed_flush(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A confirmed SAVE_FILES flush also triggers the observer."""
        emu = retroarch.Retroarch()
        emu.platform = "snes"
        emu._rom_base = "Game"
        calls: list[int] = []
        monkeypatch.setattr(emu, "_observe_library_name", lambda: calls.append(1))
        monkeypatch.setattr(emu, "_send", lambda cmd, wait_prefix, timeout: "OK")

        assert emu._flush_sram() is True
        assert calls == [1]


class TestActivateCore:
    """`rom.core` through activate."""

    def test_no_core_answers_default(
        self, client: TestClient, broker_dirs: dict[str, Path], no_launch: list
    ) -> None:
        """Response gains core, core_tier and the folder the core sorts into."""
        r = _ra_activate(client, broker_dirs["roms"])
        assert r.status_code == 200
        body = r.json()
        assert (body["core"], body["core_tier"], body["library_name"]) == ("snes9x", "default", "Snes9x")

    @pytest.mark.parametrize("library", ["Snës9x", ".Snes9x", " Snes9x", "Snes\n9x", "Snes/9x", "Snes\\9x"])
    def test_a_library_name_unfit_for_a_folder_is_left_out(
        self,
        client: TestClient,
        broker_dirs: dict[str, Path],
        no_launch: list,
        monkeypatch: pytest.MonkeyPatch,
        library: str,
    ) -> None:
        """RomM files under the core id rather than a folder no client uses."""
        monkeypatch.setattr(retroarch.Retroarch, "library_name", lambda self: library)
        r = _ra_activate(client, broker_dirs["roms"])
        assert r.status_code == 200
        assert "library_name" not in r.json()
        assert r.json()["core_tier"] == "default"

    def test_a_manifest_field_stays_out_of_activate(
        self,
        client: TestClient,
        broker_dirs: dict[str, Path],
        no_launch: list,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Activate names its core fields, so one added for the manifest is not sent."""
        identity = retroarch.Retroarch.core_identity
        monkeypatch.setattr(
            retroarch.Retroarch, "core_identity", lambda self: {**identity(self), "manifest_only": "x"}
        )
        r = _ra_activate(client, broker_dirs["roms"])
        assert r.status_code == 200
        assert "manifest_only" not in r.json()
        assert (r.json()["core_tier"], r.json()["library_name"]) == ("default", "Snes9x")

    def test_untested_core_launches_with_its_tier(
        self, client: TestClient, broker_dirs: dict[str, Path], no_launch: list
    ) -> None:
        """Nothing blocks an unvetted core."""
        core = _untested_snes_core()
        r = _ra_activate(client, broker_dirs["roms"], core=core)
        assert r.status_code == 200
        assert (r.json()["core"], r.json()["core_tier"]) == (core, "untested")
        assert no_launch[0].archive_core() == core

    @pytest.mark.parametrize("core", ["BSNES", "bs nes", "", "../x"])
    def test_bad_core_name_is_rejected_by_validation(
        self, client: TestClient, broker_dirs: dict[str, Path], no_launch: list, core: str
    ) -> None:
        """RomIn.core must match ^[a-z0-9_]+$."""
        assert _ra_activate(client, broker_dirs["roms"], core=core).status_code == 422
        assert no_launch == []

    def test_bad_core_leaves_working_slot_untouched(
        self, client: TestClient, broker_dirs: dict[str, Path], ra_dirs: Path, no_launch: list
    ) -> None:
        """The 422 comes before clear_working_slot."""
        keep = ra_dirs / "saves" / "Snes9x" / "Game.srm"
        keep.parent.mkdir(parents=True)
        keep.write_bytes(b"sram")
        r = _ra_activate(client, broker_dirs["roms"], core="nosuchcore")
        assert r.status_code == 422
        assert "/api/retroarch/cores" in r.json()["detail"]
        assert keep.read_bytes() == b"sram"

    def test_core_on_a_non_retroarch_emulator_is_422(
        self, client: TestClient, broker_dirs: dict[str, Path]
    ) -> None:
        """Only RetroArch takes a core."""
        game = broker_dirs["roms"] / "Game.iso"
        game.write_bytes(b"iso")
        body = {
            "session_id": "s", "emulator": "pcsx2",
            "user": {"id": 1, "username": "a", "display_name": "A"},
            "rom": {"platform": "ps2", "path": str(game), "core": "x"},
        }
        assert client.post(f"{PREFIX}/api/session/activate", json=body).status_code == 422

    @pytest.mark.parametrize("core", ["../x", "Snes9x", "mesen-s", "a b"])
    def test_import_spec_with_a_malformed_core_is_422(self, client: TestClient, core: str) -> None:
        """The query core is held to the same `^[a-z0-9_]+$` as `RomIn.core`.

        Args:
            client: The test client.
            core: A name no buildbot core could have.
        """
        params = {"emulator": "retroarch", "platform": "snes", "core": core}
        response = client.get(f"{PREFIX}/api/session/import-spec", params=params)
        assert response.status_code == 422
        assert response.json()["detail"] == "core must match ^[a-z0-9_]+$"

    def test_import_spec_with_blocked_core_is_422(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Discovery and activate agree."""
        core = _untested_snes_core()
        blocked = {core: retroarch_cores.TierEntry("blocked", "x", (), None)}
        monkeypatch.setattr(retroarch_cores, "TIERS", blocked)
        params = {"emulator": "retroarch", "platform": "snes", "core": core}
        assert client.get(f"{PREFIX}/api/session/import-spec", params=params).status_code == 422

    def test_import_spec_with_blocked_core_and_opt_in_is_accepted(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The query opt-in lifts the block, as `rom.experimental_cores` does on activate."""
        core = _untested_snes_core()
        blocked = {core: retroarch_cores.TierEntry("blocked", "x", (), None)}
        monkeypatch.setattr(retroarch_cores, "TIERS", blocked)
        params = {
            "emulator": "retroarch", "platform": "snes", "core": core, "experimental_cores": "1"
        }
        assert client.get(f"{PREFIX}/api/session/import-spec", params=params).status_code == 200

    def test_import_spec_with_untested_core_offers_srm(self, client: TestClient) -> None:
        """An untested core still takes a .srm, with a warning at placement, but never a .sav.

        snes's default core reads a `.sav` as its `.srm`; nothing says another core does.
        """
        params = {"emulator": "retroarch", "platform": "snes", "core": _untested_snes_core()}
        body = client.get(f"{PREFIX}/api/session/import-spec", params=params).json()
        assert body["kinds"][0]["shapes"] == ["<name>.srm"]


def _srm(root: Path, lib: str, stem: str = "Game", mtime: float = 1_000_000.0) -> Path:
    """Write saves/<lib>/<stem>.srm with a fixed mtime.

    Args:
        root: The patched data root.
        lib: The sorted dir.
        stem: The content stem.
        mtime: The mtime to set.

    Returns:
        The path.
    """
    path = root / "saves" / lib / f"{stem}.srm"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"sram")
    os.utime(path, (mtime, mtime))
    return path


def _dump_archive(root: Path, members: Mapping[str, bytes], identity: dict[str, Any]) -> bytes:
    """Build a save archive from `members`, carrying `identity` in its manifest.

    Args:
        root: The data root the members are written under before zipping.
        members: Relative path (e.g. "saves/Snes9x/Game.srm") to file content.
        identity: The session identity the manifest should record.

    Returns:
        The archive's zip bytes.
    """
    for rel, data in members.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    report = saves.build_save_archive(root, ("states", "saves"), baseline=0, identity=identity)
    assert report["zip_bytes"] is not None
    return report["zip_bytes"]


class TestCarryOver:
    """Battery-save carry-over across a core switch."""

    def _emu(self, core: Optional[str]) -> retroarch.Retroarch:
        emu = _with_core("snes", core)
        emu.select_core()
        return emu

    def test_srm_is_copied_to_an_untested_core_with_its_mtime_kept(self, ra_dirs: Path) -> None:
        """The untested dir is a guess, so the original stays; the mtime keeps both out of the dump."""
        core = _untested_snes_core()
        old = _srm(ra_dirs, "Snes9x")
        emu = self._emu(core)
        emu.carry_save_across_cores(
            {"core": "snes9x", "library_name": "Snes9x"}, ra_dirs / "Game.sfc"
        )
        new = ra_dirs / "saves" / emu.library_name() / "Game.srm"
        assert new.read_bytes() == b"sram" and new.stat().st_mtime == 1_000_000.0
        assert old.read_bytes() == b"sram"

    def test_back_to_default_carries_the_other_way(self, ra_dirs: Path) -> None:
        """Switching back follows the operator's choice, and a known dir takes a move."""
        core = _untested_snes_core()
        emu_new = self._emu(core)
        source = _srm(ra_dirs, emu_new.library_name())
        emu = self._emu(None)
        emu.carry_save_across_cores(
            {"core": core, "library_name": emu_new.library_name()}, ra_dirs / "Game.sfc"
        )
        assert (ra_dirs / "saves" / "Snes9x" / "Game.srm").exists()
        assert not source.exists()

    def test_a_newer_source_replaces_the_target_and_keeps_a_backup(self, ra_dirs: Path) -> None:
        """Progress made on the other core wins; the save it replaces stays as .srm.bak."""
        core = _untested_snes_core()
        played = _srm(ra_dirs, self._emu(core).library_name(), mtime=2_000_000.0)
        played.write_bytes(b"newer")
        os.utime(played, (2_000_000.0, 2_000_000.0))
        stale = _srm(ra_dirs, "Snes9x")
        emu = self._emu(None)
        emu.carry_save_across_cores({"core": core}, ra_dirs / "Game.sfc")
        assert stale.read_bytes() == b"newer" and stale.stat().st_mtime == 2_000_000.0
        backup = stale.with_name("Game.srm.bak")
        assert backup.read_bytes() == b"sram" and backup.stat().st_mtime == 1_000_000.0

    @pytest.mark.parametrize("source_mtime", [1_000_000.0, 2_000_000.0])
    def test_a_target_as_new_as_the_source_is_kept(self, ra_dirs: Path, source_mtime: float) -> None:
        """Never overwrite a save with one that is not strictly newer."""
        core = _untested_snes_core()
        emu = self._emu(core)
        old = _srm(ra_dirs, "Snes9x", mtime=source_mtime)
        target = _srm(ra_dirs, emu.library_name(), mtime=2_000_000.0)
        emu.carry_save_across_cores({"core": "snes9x"}, ra_dirs / "Game.sfc")
        assert old.exists() and target.stat().st_mtime == 2_000_000.0
        assert not target.with_name("Game.srm.bak").exists()

    @pytest.mark.parametrize("identity", [None, {}, {"core": None}])
    def test_manifest_without_core_changes_nothing(
        self, ra_dirs: Path, identity: Optional[dict]
    ) -> None:
        """Legacy archives are left as they are."""
        old = _srm(ra_dirs, "Snes9x")
        self._emu(_untested_snes_core()).carry_save_across_cores(identity, ra_dirs / "Game.sfc")
        assert old.exists()

    @pytest.mark.parametrize("bad_core", [["snes9x"], {"snes9x": 1}])
    def test_a_manifest_core_that_is_not_a_string_carries_nothing(
        self, ra_dirs: Path, caplog: pytest.LogCaptureFixture, bad_core: object
    ) -> None:
        """An unhashable manifest core is logged and skipped, never a TypeError that fails activate."""
        old = _srm(ra_dirs, "Snes9x")
        with caplog.at_level(logging.WARNING):
            self._emu(_untested_snes_core()).carry_save_across_cores(
                {"core": bad_core}, ra_dirs / "Game.sfc"
            )
        assert old.read_bytes() == b"sram"
        assert "not a core name" in caplog.text

    def test_several_candidates_carry_nothing(
        self, ra_dirs: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """An unresolvable old core with two .srm dirs is ambiguous."""
        a, b = _srm(ra_dirs, "A"), _srm(ra_dirs, "B")
        with caplog.at_level(logging.INFO):
            self._emu(None).carry_save_across_cores({"core": "gone_core"}, ra_dirs / "Game.sfc")
        assert a.exists() and b.exists() and "several" in caplog.text

    def test_single_candidate_is_used_when_old_core_is_unknown(self, ra_dirs: Path) -> None:
        """The archive's own saves/*/<stem>.srm, when exactly one exists."""
        _srm(ra_dirs, "Whatever")
        self._emu(None).carry_save_across_cores({"core": "gone_core"}, ra_dirs / "Game.sfc")
        assert (ra_dirs / "saves" / "Snes9x" / "Game.srm").exists()

    @pytest.mark.parametrize("bad_lib", ["../x", "a\\b"])
    def test_bad_manifest_library_name_falls_through_to_the_profile(
        self, ra_dirs: Path, bad_lib: str
    ) -> None:
        """An unsafe manifest library_name is ignored, not joined into a path."""
        core = _untested_snes_core()
        old = _srm(ra_dirs, "Snes9x")
        emu = self._emu(core)
        emu.carry_save_across_cores(
            {"core": "snes9x", "library_name": bad_lib}, ra_dirs / "Game.sfc"
        )
        new = ra_dirs / "saves" / emu.library_name() / "Game.srm"
        assert new.read_bytes() == b"sram" and old.read_bytes() == b"sram"

    def test_glob_metacharacters_in_the_stem_do_not_confuse_the_single_candidate_fallback(
        self, ra_dirs: Path
    ) -> None:
        """A stem with glob metacharacters still resolves through the single-candidate path."""
        stem = "Game [USA]*"
        _srm(ra_dirs, "Whatever", stem=stem)
        self._emu(None).carry_save_across_cores({"core": "gone_core"}, ra_dirs / f"{stem}.sfc")
        assert (ra_dirs / "saves" / "Snes9x" / f"{stem}.srm").exists()

    def test_save_ram_false_target_carries_nothing(
        self, ra_dirs: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A core that never reads .srm gets none."""
        old = _srm(ra_dirs, "Snes9x")
        emu = self._emu(None)
        monkeypatch.setattr(
            emu,
            "_profile",
            lambda: {
                **retroarch.PLATFORMS["snes"],
                "core": "x",
                "library_name": "X",
                "save_ram": False,
                "tier": "vetted",
            },
        )
        emu.carry_save_across_cores({"core": "snes9x"}, ra_dirs / "Game.sfc")
        assert old.exists()

    def test_an_unsafe_target_library_name_carries_nothing(
        self, ra_dirs: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """I2: a new library_name that could leave saves/ is never joined into the move target."""
        old = _srm(ra_dirs, "Snes9x")
        emu = self._emu(_untested_snes_core())
        monkeypatch.setattr(emu, "library_name", lambda: "../escaped")
        with caplog.at_level(logging.WARNING):
            emu.carry_save_across_cores({"core": "snes9x"}, ra_dirs / "Game.sfc")
        assert old.read_bytes() == b"sram"
        assert not (ra_dirs / "escaped").exists()
        assert "unsafe library_name" in caplog.text

    def test_a_failed_move_is_logged_and_never_raises(
        self, ra_dirs: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A carry is best effort; an OSError must not fail activate, and the save stays put."""
        old = _srm(ra_dirs, "Snes9x")
        emu = self._emu(_untested_snes_core())

        def refuse(src: Any, dst: Any) -> None:
            """Fail every copy, as a read-only or full share would.

            Args:
                src: The source path.
                dst: The destination path.

            Raises:
                OSError: Always.
            """
            raise OSError(30, "Read-only file system")

        monkeypatch.setattr(retroarch.shutil, "copy2", refuse)
        with caplog.at_level(logging.WARNING):
            emu.carry_save_across_cores({"core": "snes9x"}, ra_dirs / "Game.sfc")
        assert old.read_bytes() == b"sram"
        assert "no .srm carried from" in caplog.text and "Read-only file system" in caplog.text

    def test_switch_keeps_srm_and_ignores_old_state(
        self,
        client: TestClient,
        broker_dirs: dict[str, Path],
        ra_dirs: Path,
        no_launch: list,
    ) -> None:
        """Activate with an archive dumped by snes9x onto an untested core."""
        core = _untested_snes_core()
        archive = _dump_archive(
            ra_dirs,
            {"saves/Snes9x/Game.srm": b"sram", "states/Snes9x/Game.state": b"old"},
            identity={
                "emulator": "retroarch",
                "core": "snes9x",
                "platform": "snes",
                "library_name": "Snes9x",
            },
        )
        path = broker_dirs["imports"] / "a.zip"
        path.write_bytes(archive)
        game = broker_dirs["roms"] / "Game.sfc"
        game.write_bytes(b"rom")
        body = {
            "session_id": "s",
            "emulator": "retroarch",
            "user": {"id": 1, "username": "a", "display_name": "A"},
            "rom": {"platform": "snes", "path": str(game), "core": core},
            "save": {"archive": str(path)},
        }
        assert client.post(f"{PREFIX}/api/session/activate", json=body).status_code == 200
        emu = no_launch[0]
        emu._rom_base = "Game"
        assert (ra_dirs / "saves" / emu.library_name() / "Game.srm").read_bytes() == b"sram"
        assert emu.state_path() is None


class TestStateCoreHeader:
    """Per-platform RetroArch libretro core override (section 8.3)."""

    def _running(
        self,
        client: TestClient,
        broker_dirs: dict[str, Path],
        ra_dirs: Path,
        no_launch: list[retroarch.Retroarch],
        monkeypatch: pytest.MonkeyPatch,
        **rom: object,
    ) -> retroarch.Retroarch:
        """Activate a game, stub the emulator as running, and return it.

        Args:
            client: The test client.
            broker_dirs: The redirected ROM root and archive directories.
            ra_dirs: The patched data root.
            no_launch: The launched instances list.
            monkeypatch: The pytest monkeypatch fixture.
            **rom: Extra `rom` fields for the activate (core, experimental_cores).

        Returns:
            The active emulator.
        """
        assert _ra_activate(client, broker_dirs["roms"], **rom).status_code == 200
        emu = no_launch[0]
        emu._rom_base = "Game"
        monkeypatch.setattr(emu, "alive", lambda: True)
        emu.check_state_bytes = lambda head: True
        return emu

    def test_get_names_the_core(
        self,
        client: TestClient,
        broker_dirs: dict[str, Path],
        ra_dirs: Path,
        no_launch: list[retroarch.Retroarch],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """GET state-file sets X-State-Core header to the running core."""
        self._running(client, broker_dirs, ra_dirs, no_launch, monkeypatch)
        _state(ra_dirs, "Snes9x")
        r = client.get(f"{PREFIX}/api/session/state-file", params={"slot": 0})
        assert r.headers["X-State-Core"] == "snes9x"

    def test_get_names_the_library(
        self,
        client: TestClient,
        broker_dirs: dict[str, Path],
        ra_dirs: Path,
        no_launch: list[retroarch.Retroarch],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """GET state-file sets X-State-Library to the folder the core sorts into."""
        self._running(client, broker_dirs, ra_dirs, no_launch, monkeypatch)
        _state(ra_dirs, "Snes9x")
        r = client.get(f"{PREFIX}/api/session/state-file", params={"slot": 0})
        assert r.status_code == 200
        assert r.headers["X-State-Library"] == "Snes9x"

    def test_get_files_a_root_state_under_the_default_core(
        self,
        client: TestClient,
        broker_dirs: dict[str, Path],
        ra_dirs: Path,
        no_launch: list[retroarch.Retroarch],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A legacy unsorted state belongs to the default core's folder."""
        self._running(client, broker_dirs, ra_dirs, no_launch, monkeypatch)
        _root_state(ra_dirs)
        r = client.get(f"{PREFIX}/api/session/state-file", params={"slot": 0})
        assert r.status_code == 200
        assert r.headers["X-State-Library"] == "Snes9x"

    def test_get_names_the_dir_an_unconfirmed_core_wrote_to(
        self,
        client: TestClient,
        broker_dirs: dict[str, Path],
        ra_dirs: Path,
        no_launch: list[retroarch.Retroarch],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The served file's own dir, not the catalog's guess at it."""
        core = _untested_snes_core()
        emu = self._running(client, broker_dirs, ra_dirs, no_launch, monkeypatch, core=core)
        assert emu._observed_lib is None
        assert emu.library_name() != "Actual Dir"
        _state(ra_dirs, "Actual Dir")
        r = client.get(f"{PREFIX}/api/session/state-file", params={"slot": 0})
        assert r.status_code == 200
        assert r.headers["X-State-Library"] == "Actual Dir"

    def test_get_leaves_out_a_dir_a_header_cannot_carry(
        self,
        client: TestClient,
        broker_dirs: dict[str, Path],
        ra_dirs: Path,
        no_launch: list[retroarch.Retroarch],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Left out rather than mangled into a folder no client files under."""
        core = _untested_snes_core()
        emu = self._running(client, broker_dirs, ra_dirs, no_launch, monkeypatch, core=core)
        assert emu._observed_lib is None
        _state(ra_dirs, "Snës9x")
        r = client.get(f"{PREFIX}/api/session/state-file", params={"slot": 0})
        assert r.status_code == 200
        assert "X-State-Library" not in r.headers

    def test_put_with_another_core_is_409_and_writes_nothing(
        self,
        client: TestClient,
        broker_dirs: dict[str, Path],
        ra_dirs: Path,
        no_launch: list[retroarch.Retroarch],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """PUT state-file returns 409 when core in header differs from running core."""
        self._running(client, broker_dirs, ra_dirs, no_launch, monkeypatch)
        r = client.put(
            f"{PREFIX}/api/session/state-file",
            params={"filename": "Game.state"},
            content=b"state",
            headers={"X-State-Core": "bsnes"},
        )
        assert r.status_code == 409
        assert r.json()["detail"]["error"] == "state_core_mismatch"
        assert not list((ra_dirs / "states").rglob("Game.state"))

    def test_put_without_the_header_behaves_as_before(
        self,
        client: TestClient,
        broker_dirs: dict[str, Path],
        ra_dirs: Path,
        no_launch: list[retroarch.Retroarch],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """PUT state-file without X-State-Core header accepts the state."""
        self._running(client, broker_dirs, ra_dirs, no_launch, monkeypatch)
        r = client.put(
            f"{PREFIX}/api/session/state-file",
            params={"filename": "Game.state"},
            content=b"state",
        )
        assert r.status_code != 409


class TestMsu1Companions:
    """A zipped MSU-1 game boots with its `.msu` and `.pcm` tracks beside the ROM.

    Snes9x finds MSU-1 data by the booted ROM's path on disk. Handing
    RetroArch the zip gets the core the ROM alone, so the game runs silent.
    """

    @pytest.fixture(autouse=True)
    def _stub_launch(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
        """Stub everything launch() touches but the content path, and capture each spawn's command.

        Args:
            tmp_path: The per-test temporary directory.
            monkeypatch: The pytest monkeypatch fixture.

        Returns:
            The command of every RetroArch spawn, in order.
        """
        spawned: list[list[str]] = []
        monkeypatch.setattr(retroarch, "_ensure_core", lambda name, source=None: tmp_path / f"{name}.so")
        monkeypatch.setattr(retroarch, "_ensure_core_info", lambda *a, **k: None)
        monkeypatch.setattr(retroarch, "_ensure_core_assets", lambda assets: None)
        monkeypatch.setattr(retroarch, "_ensure_save_links", lambda links: None)
        monkeypatch.setattr(retroarch, "_write_core_options", lambda options: tmp_path / "core-options.cfg")
        monkeypatch.setattr(retroarch, "_write_broker_cfg", lambda *a: tmp_path / "broker.cfg")
        monkeypatch.setattr(retroarch.shutil, "which", lambda binary, path=None: "/usr/bin/retroarch")
        monkeypatch.setattr(retroarch.Retroarch, "stop", lambda self: None)
        monkeypatch.setattr(retroarch.Retroarch, "_spawn_ra", lambda self, cmd, env: spawned.append(cmd))
        monkeypatch.setattr(retroarch.Retroarch, "_track_first_playing", lambda self, seq: None)
        monkeypatch.setattr(retroarch, "MSU1_CACHE_DIR", tmp_path / "msu1-cache")
        monkeypatch.setattr(retroarch.settings, "RETROARCH_MSU1_CACHE_ENABLED", True)
        return spawned

    def test_a_zipped_msu1_game_boots_beside_its_tracks(
        self, tmp_path: Path, _stub_launch: list[list[str]]
    ) -> None:
        """The reported case: the ROM RetroArch boots has its .msu and .pcm files next to it."""
        rom = tmp_path / "library" / "Aladdin (USA) (MSU1).zip"
        rom.parent.mkdir()
        with zipfile.ZipFile(rom, "w") as zf:
            zf.writestr("aladdin_msu1.sfc", b"rom")
            zf.writestr("aladdin_msu1.msu", b"msu")
            zf.writestr("aladdin_msu1-1.pcm", b"pcm")

        emu = _on("snes")
        emu.launch(rom, None)

        booted = Path(_stub_launch[-1][-1])
        assert booted.name == "Aladdin (USA) (MSU1).sfc"
        assert (booted.parent / "Aladdin (USA) (MSU1).msu").read_bytes() == b"msu"
        assert (booted.parent / "Aladdin (USA) (MSU1)-1.pcm").read_bytes() == b"pcm"

    @staticmethod
    def _zip(root: Path, name: str, members: Mapping[str, bytes]) -> Path:
        """Write a zip of `members` at `root / "library" / name`.

        Args:
            root: The per-test temporary directory.
            name: The zip's file name.
            members: Member path mapped to its bytes.

        Returns:
            The zip's path.
        """
        rom = root / "library" / name
        rom.parent.mkdir(exist_ok=True)
        with zipfile.ZipFile(rom, "w") as zf:
            for member, data in members.items():
                zf.writestr(member, data)
        return rom

    _MSU1 = MappingProxyType({"game.sfc": b"rom", "game.msu": b"msu", "game-1.pcm": b"pcm"})

    def test_states_and_saves_keep_the_zips_name(self, tmp_path: Path) -> None:
        """The booted ROM carries the zip's stem, the name every existing save and state has."""
        rom = self._zip(tmp_path, "Axelay (USA) (MSU1).zip", self._MSU1)

        emu = _on("snes")
        emu.launch(rom, None)

        assert emu._rom_base == "Axelay (USA) (MSU1)"

    def test_a_super_famicom_game_is_extracted_too(
        self, tmp_path: Path, _stub_launch: list[list[str]]
    ) -> None:
        """`sfam` boots the same core as `snes`, and the reporter's set is a Super Famicom one."""
        rom = self._zip(tmp_path, "Area 88 (MSU1).zip", self._MSU1)

        _on("sfam").launch(rom, None)

        assert Path(_stub_launch[-1][-1]).name == "Area 88 (MSU1).sfc"

    def test_a_plain_zip_still_boots_as_is(self, tmp_path: Path, _stub_launch: list[list[str]]) -> None:
        """A zip with no MSU-1 data goes to RetroArch unopened, and nothing is cached."""
        rom = self._zip(tmp_path, "Game.zip", {"game.sfc": b"rom"})

        _on("snes").launch(rom, None)

        assert _stub_launch[-1][-1] == str(rom)
        assert not (tmp_path / "msu1-cache").exists()

    def test_another_platform_is_left_alone(self, tmp_path: Path, _stub_launch: list[list[str]]) -> None:
        """Only SNES cores read MSU-1 data, so a `.pcm` in another platform's zip changes nothing."""
        rom = self._zip(tmp_path, "Game.zip", {"game.gba": b"rom", "game-1.pcm": b"pcm"})

        _on("gba").launch(rom, None)

        assert _stub_launch[-1][-1] == str(rom)

    def test_switched_off_boots_the_zip(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _stub_launch: list[list[str]]
    ) -> None:
        """With `RETROARCH_MSU1_CACHE_ENABLED` off the zip boots as is."""
        monkeypatch.setattr(retroarch.settings, "RETROARCH_MSU1_CACHE_ENABLED", False)
        rom = self._zip(tmp_path, "Game.zip", self._MSU1)

        _on("snes").launch(rom, None)

        assert _stub_launch[-1][-1] == str(rom)

    def test_hidden_subfolder_msu1_is_ignored_before_and_after_extraction(
        self, tmp_path: Path, _stub_launch: list[list[str]]
    ) -> None:
        """Hidden-subfolder MSU-1 copies neither trigger extraction nor make a real game ambiguous."""
        hidden_only = self._zip(
            tmp_path,
            "HiddenOnly.zip",
            {".snapshot/game.sfc": b"rom", ".snapshot/game.msu": b"msu", ".snapshot/game-1.pcm": b"pcm"},
        )
        _on("snes").launch(hidden_only, None)
        assert _stub_launch[-1][-1] == str(hidden_only)
        assert not (tmp_path / "msu1-cache").exists()

        mixed = self._zip(
            tmp_path,
            "Mixed (MSU1).zip",
            {
                "game.sfc": b"rom",
                "game.msu": b"msu",
                "game-1.pcm": b"pcm",
                ".snapshot/old.sfc": b"old",
                ".snapshot/old.msu": b"old-msu",
            },
        )
        _on("snes").launch(mixed, None)
        booted = Path(_stub_launch[-1][-1])
        assert booted.name == "Mixed (MSU1).sfc"
        assert booted.read_bytes() == b"rom"

    def test_a_second_launch_reuses_the_extraction(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _stub_launch: list[list[str]]
    ) -> None:
        """The second launch neither lists nor extracts the archive again."""
        rom = self._zip(tmp_path, "Game.zip", self._MSU1)
        emu = _on("snes")
        emu.launch(rom, None)
        first = _stub_launch[-1][-1]

        def refuse(*args: object, **kwargs: object) -> None:
            raise AssertionError("the archive was touched again")

        monkeypatch.setattr(retroarch.extraction_cache, "extract_archive", refuse)
        monkeypatch.setattr(retroarch, "_archive_member_names", refuse)
        emu.launch(rom, None)

        assert _stub_launch[-1][-1] == first

    def test_a_nested_game_with_shouted_extensions_is_normalized(
        self, tmp_path: Path, _stub_launch: list[list[str]]
    ) -> None:
        """A nested ROM, `.MSU`/`.PCM` from Windows, and a dotted zip name all land under the zip's stem."""
        rom = self._zip(
            tmp_path,
            "Aladdin (USA) (MSU1) [Hack v1.4].zip",
            {
                "Aladdin/aladdin.SFC": b"rom",
                "Aladdin/aladdin.MSU": b"msu",
                "Aladdin/aladdin-12.PCM": b"pcm",
                "readme.txt": b"txt",
            },
        )

        emu = _on("snes")
        emu.launch(rom, None)

        booted = Path(_stub_launch[-1][-1])
        assert booted.name == "Aladdin (USA) (MSU1) [Hack v1.4].sfc"
        assert emu._rom_base == rom.stem
        assert (booted.parent / f"{rom.stem}.msu").is_file()
        assert (booted.parent / f"{rom.stem}-12.pcm").is_file()

    @pytest.mark.parametrize(
        "members",
        [
            pytest.param(
                {"a.sfc": b"r", "a.msu": b"m", "b.sfc": b"r", "b-1.pcm": b"p"}, id="two-msu1-roms"
            ),
            pytest.param({"tracks/game-1.pcm": b"p", "game.sfc": b"r"}, id="tracks-apart-from-rom"),
            pytest.param({"../game.msu": b"m", "game.sfc": b"r"}, id="member-escapes"),
        ],
    )
    def test_an_unusable_extraction_falls_back_to_the_zip(
        self,
        tmp_path: Path,
        _stub_launch: list[list[str]],
        caplog: pytest.LogCaptureFixture,
        members: dict[str, bytes],
    ) -> None:
        """With no single ROM beside its MSU-1 data, the game still boots from the zip, and says why."""
        rom = self._zip(tmp_path, "Game.zip", members)

        with caplog.at_level(logging.WARNING):
            _on("snes").launch(rom, None)

        assert _stub_launch[-1][-1] == str(rom)
        assert "without its MSU-1 data" in caplog.text

    @pytest.mark.parametrize(
        "members",
        [
            pytest.param(
                {"a.sfc": b"r", "a.msu": b"m", "b.sfc": b"r", "b-1.pcm": b"p"}, id="two-msu1-roms"
            ),
            pytest.param({"tracks/game-1.pcm": b"p", "game.sfc": b"r"}, id="tracks-apart-from-rom"),
            pytest.param({"game.sfc": b"r", "notes-1.pcm.txt": b"t"}, id="pcm-is-not-the-extension"),
        ],
    )
    def test_an_unusable_layout_is_never_extracted(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        _stub_launch: list[list[str]],
        members: dict[str, bytes],
    ) -> None:
        """A zip whose listing rules out an MSU-1 boot is never extracted, on any launch."""
        rom = self._zip(tmp_path, "Game.zip", members)

        def refuse(*args: object, **kwargs: object) -> None:
            raise AssertionError("the archive was extracted")

        monkeypatch.setattr(retroarch.extraction_cache, "extract_archive", refuse)
        emu = _on("snes")
        emu.launch(rom, None)
        emu.launch(rom, None)

        assert _stub_launch[-1][-1] == str(rom)

    def test_a_rom_cache_copy_reuses_the_librarys_extraction(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _stub_launch: list[list[str]]
    ) -> None:
        """The ROM cache's local copy of a zip boots the extraction its library original already has."""
        rom = self._zip(tmp_path, "Game.zip", self._MSU1)
        monkeypatch.setattr(retroarch.settings, "ROM_ROOT", rom.parent)
        monkeypatch.setattr(retroarch.settings, "ROM_CACHE_DIR", tmp_path / "rom-cache")
        copy = tmp_path / "rom-cache" / "entry" / rom.name
        copy.parent.mkdir(parents=True)
        copy.write_bytes(rom.read_bytes())
        emu = _on("snes")
        emu.launch(rom, None)
        first = _stub_launch[-1][-1]

        def refuse(*args: object, **kwargs: object) -> None:
            raise AssertionError("the copy was extracted again")

        monkeypatch.setattr(retroarch.extraction_cache, "extract_archive", refuse)
        emu.launch(copy, None)

        assert _stub_launch[-1][-1] == first

    def test_a_rom_cache_copy_of_a_plain_zip_still_boots_the_copy(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _stub_launch: list[list[str]]
    ) -> None:
        """Without MSU-1 data the ROM cache's local copy boots, not the library zip it copies."""
        rom = self._zip(tmp_path, "Game.zip", {"game.sfc": b"rom"})
        monkeypatch.setattr(retroarch.settings, "ROM_ROOT", rom.parent)
        monkeypatch.setattr(retroarch.settings, "ROM_CACHE_DIR", tmp_path / "rom-cache")
        copy = tmp_path / "rom-cache" / "entry" / rom.name
        copy.parent.mkdir(parents=True)
        copy.write_bytes(rom.read_bytes())

        _on("snes").launch(copy, None)

        assert _stub_launch[-1][-1] == str(copy)

    def test_a_corrupt_zip_boots_as_is(self, tmp_path: Path, _stub_launch: list[list[str]]) -> None:
        """An archive that cannot be listed is left for RetroArch to report on."""
        rom = tmp_path / "Game.zip"
        rom.write_bytes(b"not a zip")

        _on("snes").launch(rom, None)

        assert _stub_launch[-1][-1] == str(rom)

    def test_a_game_too_big_for_the_cache_boots_the_zip(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        _stub_launch: list[list[str]],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A cap smaller than the game refuses the extraction rather than filling the disk."""
        monkeypatch.setattr(retroarch, "MSU1_CACHE_MAX_GB", 1e-9)
        rom = self._zip(tmp_path, "Game.zip", {**self._MSU1, "game-2.pcm": b"p" * 4096})

        with caplog.at_level(logging.WARNING):
            _on("snes").launch(rom, None)

        assert _stub_launch[-1][-1] == str(rom)
        assert "without its MSU-1 data" in caplog.text


class TestRetroAchievementsLogin:
    """romm-broker#110: the login RomM sends is pinned in broker.cfg for the session, then blanked."""

    TOKEN = "Tok3nNeverLeaves.abc-XYZ_0123456789"

    @pytest.fixture(autouse=True)
    def _dirs(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broker_cfg_in_tmp: Path) -> None:
        """Point the RetroArch data, state and save directories and the user config at tmp_path.

        Args:
            tmp_path: The per-test temporary directory.
            monkeypatch: The pytest monkeypatch fixture.
            broker_cfg_in_tmp: The redirected `broker.cfg`.
        """
        monkeypatch.setattr(retroarch, "RA_DATA_DIR", tmp_path)
        monkeypatch.setattr(retroarch, "STATE_DIR", tmp_path / "states")
        monkeypatch.setattr(retroarch, "SAVE_DIR", tmp_path / "saves")
        monkeypatch.setattr(retroarch, "CORE_OPTIONS_CFG", tmp_path / "broker-core-options.cfg")
        monkeypatch.setattr(retroarch, "RA_CONFIG_PATH", tmp_path / "retroarch.cfg")

    def _login(self) -> base.RetroAchievementsLogin:
        """The test login.

        Returns:
            A login for `ana_ra` with `TOKEN`.
        """
        return base.RetroAchievementsLogin(username="ana_ra", token=self.TOKEN)

    @staticmethod
    def _cheevos(cfg: str) -> dict[str, str]:
        """Every `cheevos_*` key a config text sets, last one winning as RetroArch reads it.

        Args:
            cfg: The config text.

        Returns:
            Key to unquoted value, for every `cheevos_*` key found.
        """
        found = {}
        for line in cfg.splitlines():
            key, _, value = line.partition("=")
            name = key.strip()
            if name.startswith("cheevos_"):
                found[name] = value.strip().strip('"')
        return found

    def test_a_login_is_pinned_owner_only_with_an_empty_password(self, broker_cfg_in_tmp: Path) -> None:
        """AC1: username, token, empty password, cheevos_enable on and hardcore off at mode 0600."""
        path = retroarch._write_broker_cfg(self._login())

        assert path == broker_cfg_in_tmp
        assert self._cheevos(path.read_text()) == {
            "cheevos_username": "ana_ra",
            "cheevos_token": self.TOKEN,
            "cheevos_password": "",
            "cheevos_enable": "true",
            "cheevos_hardcore_mode_enable": "false",
        }
        assert path.stat().st_mode & 0o777 == 0o600

    def test_no_login_pins_all_three_keys_empty(self) -> None:
        """AC2: with no login credentials are empty and cheevos toggles are omitted."""
        cfg = retroarch._write_broker_cfg(None).read_text()

        assert self._cheevos(cfg) == {
            "cheevos_username": "",
            "cheevos_token": "",
            "cheevos_password": "",
        }
        assert "cheevos_enable" not in cfg
        assert "cheevos_hardcore_mode_enable" not in cfg

    def test_force_enabled_false_omits_cheevos_enable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Disabling RA_FORCE_ENABLED leaves cheevos_enable out while still pinning login and hardcore."""
        monkeypatch.setattr(retroarch, "RA_FORCE_ENABLED", False)

        cfg = retroarch._write_broker_cfg(self._login()).read_text()

        assert self._cheevos(cfg) == {
            "cheevos_username": "ana_ra",
            "cheevos_token": self.TOKEN,
            "cheevos_password": "",
            "cheevos_hardcore_mode_enable": "false",
        }
        assert "cheevos_enable" not in cfg

    def test_pin_hardcore_none_omits_hardcore_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Setting RA_PIN_HARDCORE to None leaves cheevos_hardcore_mode_enable out of broker.cfg."""
        monkeypatch.setattr(retroarch, "RA_PIN_HARDCORE", None)

        cfg = retroarch._write_broker_cfg(self._login()).read_text()

        assert self._cheevos(cfg) == {
            "cheevos_username": "ana_ra",
            "cheevos_token": self.TOKEN,
            "cheevos_password": "",
            "cheevos_enable": "true",
        }
        assert "cheevos_hardcore_mode_enable" not in cfg

    def test_pin_hardcore_true_pins_hardcore_enabled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Setting RA_PIN_HARDCORE to True pins cheevos_hardcore_mode_enable on."""
        monkeypatch.setattr(retroarch, "RA_PIN_HARDCORE", True)

        cfg = retroarch._write_broker_cfg(self._login()).read_text()

        assert self._cheevos(cfg) == {
            "cheevos_username": "ana_ra",
            "cheevos_token": self.TOKEN,
            "cheevos_password": "",
            "cheevos_enable": "true",
            "cheevos_hardcore_mode_enable": "true",
        }

    def test_no_login_ignores_force_enabled_and_pin_hardcore(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A no-login launch never emits cheevos toggles even when both constants are True."""
        monkeypatch.setattr(retroarch, "RA_FORCE_ENABLED", True)
        monkeypatch.setattr(retroarch, "RA_PIN_HARDCORE", True)

        cfg = retroarch._write_broker_cfg(None).read_text()

        assert self._cheevos(cfg) == {
            "cheevos_username": "",
            "cheevos_token": "",
            "cheevos_password": "",
        }

    def test_the_file_is_never_readable_by_others_mid_write(
        self, broker_cfg_in_tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The temp file is 0600 from creation; a wider umask never exposes the token, and no temp is left."""
        modes: list[int] = []
        real_replace = os.replace

        def spy(src: Any, dst: Any) -> None:
            """Note the temp file's mode, then replace as normal.

            Args:
                src: The temp file.
                dst: The target.
            """
            modes.append(os.stat(src).st_mode & 0o777)
            real_replace(src, dst)

        monkeypatch.setattr(retroarch.os, "replace", spy)
        old = os.umask(0o022)
        try:
            retroarch._write_broker_cfg(self._login())
        finally:
            os.umask(old)

        assert modes == [0o600]
        assert sorted(p.name for p in broker_cfg_in_tmp.parent.iterdir()) == ["broker.cfg"]

    def test_a_failed_write_leaves_no_temp_file(
        self, broker_cfg_in_tmp: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A replace that fails takes its temp file, token and all, with it."""

        def refuse(src: Any, dst: Any) -> None:
            """Fail the replace.

            Args:
                src: The temp file.
                dst: The target.

            Raises:
                OSError: Always.
            """
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(retroarch.os, "replace", refuse)

        with pytest.raises(OSError):
            retroarch._write_broker_cfg(self._login())

        assert list(broker_cfg_in_tmp.parent.iterdir()) == []

    def test_clear_blanks_the_login_and_keeps_every_other_line(self, broker_cfg_in_tmp: Path) -> None:
        """AC3: clear removes pinned credentials and toggles and keeps every other line as it was."""
        with_login = retroarch._write_broker_cfg(self._login()).read_text()

        retroarch.Retroarch.clear_ra_login()

        cleared = broker_cfg_in_tmp.read_text()
        assert self.TOKEN not in cleared and "ana_ra" not in cleared
        assert self._cheevos(cleared) == {
            "cheevos_username": "",
            "cheevos_token": "",
            "cheevos_password": "",
        }
        assert "cheevos_enable" not in cleared
        assert "cheevos_hardcore_mode_enable" not in cleared
        rest = [line for line in with_login.splitlines() if not line.startswith("cheevos_")]
        assert [line for line in cleared.splitlines() if not line.startswith("cheevos_")] == rest
        assert broker_cfg_in_tmp.stat().st_mode & 0o777 == 0o600

    def test_clear_after_pinned_login_is_idempotent(
        self, broker_cfg_in_tmp: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Clearing a pinned login removes the toggles and a second clear is a quiet no-op."""
        retroarch._write_broker_cfg(self._login())
        retroarch.Retroarch.clear_ra_login()

        before = broker_cfg_in_tmp.stat().st_mtime_ns, broker_cfg_in_tmp.read_bytes()
        caplog.clear()
        with caplog.at_level(logging.INFO):
            retroarch.Retroarch.clear_ra_login()

        assert (broker_cfg_in_tmp.stat().st_mtime_ns, broker_cfg_in_tmp.read_bytes()) == before
        assert "cleared the pinned login" not in caplog.text

    def test_clear_is_idempotent_and_quiet_without_a_file(
        self, broker_cfg_in_tmp: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Clearing twice, or with no broker.cfg at all, is a no-op that never raises."""
        retroarch.Retroarch.clear_ra_login()
        assert not broker_cfg_in_tmp.exists()

        retroarch._write_broker_cfg(None)
        before = broker_cfg_in_tmp.stat().st_mtime_ns, broker_cfg_in_tmp.read_bytes()
        with caplog.at_level(logging.INFO):
            retroarch.Retroarch.clear_ra_login()
            retroarch.Retroarch.clear_ra_login()

        assert (broker_cfg_in_tmp.stat().st_mtime_ns, broker_cfg_in_tmp.read_bytes()) == before
        assert "cleared the pinned login" not in caplog.text

    def test_clear_removes_a_temp_file_a_killed_write_left(self, broker_cfg_in_tmp: Path) -> None:
        """A broker killed between the temp write and the replace leaves the token in the temp file."""
        retroarch._write_broker_cfg(None)
        leftover = broker_cfg_in_tmp.parent / f".{broker_cfg_in_tmp.name}.k1ll3d"
        leftover.write_text(f'cheevos_token = "{self.TOKEN}"\n')

        retroarch.Retroarch.clear_ra_login()

        assert sorted(p.name for p in broker_cfg_in_tmp.parent.iterdir()) == ["broker.cfg"]

    def test_clear_never_raises_and_never_logs_the_token(
        self, broker_cfg_in_tmp: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A clear that cannot write logs the path, never the value, and returns."""
        retroarch._write_broker_cfg(self._login())

        def refuse(*args: Any, **kwargs: Any) -> None:
            """Fail the write.

            Args:
                *args: Ignored.
                **kwargs: Ignored.

            Raises:
                OSError: Always.
            """
            raise OSError(30, "Read-only file system")

        monkeypatch.setattr(retroarch, "write_private_file", refuse)
        with caplog.at_level(logging.DEBUG):
            retroarch.Retroarch.clear_ra_login()

        assert "could not clear" in caplog.text
        assert self.TOKEN not in caplog.text

    def test_the_login_is_not_in_the_objects_repr(self) -> None:
        """The token stays out of repr, so a stray log line or traceback cannot print it."""
        assert self.TOKEN not in repr(self._login())

    def _stub_launch(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[list[str]]:
        """Stub everything launch touches but `_write_broker_cfg`.

        Args:
            monkeypatch: The pytest monkeypatch fixture.
            tmp_path: The per-test temporary directory.

        Returns:
            The argv of each RetroArch spawned.
        """
        spawned: list[list[str]] = []

        class _NullThread:
            """A threading.Thread stand-in whose target is never run."""

            def __init__(self, **kwargs: Any) -> None:
                """Accept and discard whatever launch() builds the thread with."""

            def start(self) -> None:
                """Start nothing."""

        monkeypatch.setattr(retroarch, "_ensure_core", lambda name, source=None: tmp_path / f"{name}.so")
        monkeypatch.setattr(retroarch, "_ensure_core_info", lambda *a, **k: None)
        monkeypatch.setattr(retroarch, "_ensure_core_assets", lambda assets: None)
        monkeypatch.setattr(retroarch, "_ensure_save_links", lambda links: None)
        monkeypatch.setattr(retroarch, "_write_core_options", lambda options: tmp_path / "core-options.cfg")
        monkeypatch.setattr(retroarch.shutil, "which", lambda binary, path=None: "/usr/bin/retroarch")
        monkeypatch.setattr(retroarch.Retroarch, "stop", lambda self: None)
        monkeypatch.setattr(retroarch.Retroarch, "_spawn_ra", lambda self, cmd, env: spawned.append(cmd))
        monkeypatch.setattr(retroarch.threading, "Thread", _NullThread)
        return spawned

    def test_launch_pins_the_applied_login_and_lets_go_of_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broker_cfg_in_tmp: Path
    ) -> None:
        """AC1 through launch: the appended config carries the login; the object no longer holds it."""
        spawned = self._stub_launch(monkeypatch, tmp_path)
        emu = _on("snes")

        emu.apply_ra_login(self._login())
        emu.launch(tmp_path / "game.sfc", None)

        cmd = spawned[0]
        assert cmd[cmd.index("--appendconfig") + 1] == str(broker_cfg_in_tmp)
        assert self._cheevos(broker_cfg_in_tmp.read_text()) == {
            "cheevos_username": "ana_ra",
            "cheevos_token": self.TOKEN,
            "cheevos_password": "",
            "cheevos_enable": "true",
            "cheevos_hardcore_mode_enable": "false",
        }
        assert self.TOKEN not in repr(vars(emu))

    def test_a_later_launch_without_a_login_does_not_inherit_one(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broker_cfg_in_tmp: Path
    ) -> None:
        """AC2: the next session, for another player or none, launches with empty creds and no toggles."""
        self._stub_launch(monkeypatch, tmp_path)
        first = _on("snes")
        first.apply_ra_login(self._login())
        first.launch(tmp_path / "game.sfc", None)

        second = _on("snes")
        second.apply_ra_login(None)
        second.launch(tmp_path / "game.sfc", None)

        cfg = broker_cfg_in_tmp.read_text()
        assert self._cheevos(cfg) == {
            "cheevos_username": "",
            "cheevos_token": "",
            "cheevos_password": "",
        }
        assert "cheevos_enable" not in cfg
        assert "cheevos_hardcore_mode_enable" not in cfg

    def test_config_save_on_exit_stays_pinned_off(self) -> None:
        """AC3's premise: RetroArch never copies the appended login into retroarch.cfg or an override.

        RetroArch 1.22.2 and master only write the main config (and on master its
        keychain) through CMD_EVENT_MENU_SAVE_CURRENT_CONFIG, gated on this key at
        quit, and leave the credentials out of every override they save.
        """
        cfg = retroarch._write_broker_cfg(self._login()).read_text()

        assert 'config_save_on_exit = "false"' in cfg
        assert 'menu_show_configurations = "false"' in cfg
        assert 'settings_show_configuration = "false"' in cfg

    def test_an_activate_end_to_end_pins_then_exit_blanks(
        self,
        client: TestClient,
        broker_dirs: dict[str, Path],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        broker_cfg_in_tmp: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """AC1, AC3 and AC5 through the routes: pinned while it runs, gone after exit, never logged."""
        self._stub_launch(monkeypatch, tmp_path)
        monkeypatch.setattr(retroarch, "ROM_ROOT", broker_dirs["roms"])
        monkeypatch.setattr(retroarch.Retroarch, "save_root", tmp_path)
        monkeypatch.setattr(retroarch.Retroarch, "alive", lambda self: False)
        game = broker_dirs["roms"] / "Game.sfc"
        game.write_bytes(b"rom")
        body = {
            "session_id": "sess-1",
            "emulator": "retroarch",
            "user": {"id": 1, "username": "ana", "display_name": "Ana"},
            "rom": {"id": 5, "name": "Game", "platform": "snes", "path": str(game)},
            "retroachievements": {"username": "ana_ra", "token": self.TOKEN},
        }

        with caplog.at_level(logging.DEBUG):
            assert client.post(f"{PREFIX}/api/session/activate", json=body).status_code == 200
            assert self._cheevos(broker_cfg_in_tmp.read_text()) == {
                "cheevos_username": "ana_ra",
                "cheevos_token": self.TOKEN,
                "cheevos_password": "",
                "cheevos_enable": "true",
                "cheevos_hardcore_mode_enable": "false",
            }
            assert broker_cfg_in_tmp.stat().st_mode & 0o777 == 0o600
            status = client.get(f"{PREFIX}/api/session/status").text
            exited = client.post(f"{PREFIX}/api/session/exit")

        assert exited.status_code == 200
        cleared = broker_cfg_in_tmp.read_text()
        assert self._cheevos(cleared) == {
            "cheevos_username": "",
            "cheevos_token": "",
            "cheevos_password": "",
        }
        assert "cheevos_enable" not in cleared
        assert "cheevos_hardcore_mode_enable" not in cleared
        for text in (status, exited.text, caplog.text):
            assert self.TOKEN not in text
        assert not (tmp_path / "retroarch.cfg").exists()


@pytest.mark.parametrize("name", sorted(REGISTRY))
def test_only_retroarch_has_retroachievements_hooks(name: str) -> None:
    """AC6: every other emulator keeps the no-op default, so it launches unchanged with or without a login."""
    cls = REGISTRY[name]
    overridden = cls.apply_ra_login is not base.Emulator.apply_ra_login or (
        cls.clear_ra_login.__func__ is not base.Emulator.clear_ra_login.__func__
    )
    assert overridden == (name == "retroarch")
