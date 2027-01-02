"""RetroArch launcher for any libretro core.

Covers the platform to core mapping, the buildbot core download, and the stdin
command protocol for save, state and quit.

This is the general purpose provider: instead of one class per emulator we
keep a map from RomM platform slug to libretro core.

RetroArch is the user's own desktop app, so we never touch its config file.
The launch uses `--appendconfig <broker.cfg>` to layer the broker's settings
on top of the user's config: the protocol-required ones (the stdin command
interface, and the broker-managed save directories so the save archive logic
tracks real files), plus the stream pacing keys that keep game speed
independent of the stream's capture rate. `RETROARCH_STREAM_PACING=0` leaves
the pacing keys out.

Control plane: RetroArch's stdin command interface (config key
`stdin_cmd_enable`) reads newline-delimited commands from stdin and writes
replies to *stdout*. Commands:

* `SAVE_STATE`: no reply; dispatches `CMD_EVENT_SAVE_STATE` from the runloop
  (the save-state hotkey path).
* `LOAD_STATE_SLOT <n>`: bare echo `LOAD_STATE_SLOT <n>` (no success bit).
* `STATE_SLOT_PLUS`: no reply; current slot +1.
* `STATE_SLOT_MINUS`: no reply; current slot -1, floored at -1 (auto).
* `SAVE_FILES`: `OK` / `NO` (newline-terminated).
* `GET_STATUS`: `GET_STATUS PLAYING <core_id>,<basename>` (newline-terminated)
  or `GET_STATUS CONTENTLESS`.
* `DISK_EJECT_TOGGLE`: open or close the virtual tray.
* `DISK_NEXT`: step to the next disc in the loaded playlist.
* `QUIT`: no reply; queued for the runloop.

Saves and loads are confirmed on the filesystem instead of from a reply: a
save by the state file it writes, a load by the access time of the state file
it reads.

Save slots: there is no "save to slot n" command. `SAVE_STATE` writes whichever
slot is current, nothing reports which that is, and a `state_slot` in the
appended config does not survive content load (verified on 1.22.2: pinning 10
still wrote slot 0). None of that matters much here, because RomM keeps the
library of states and this only ever works in `STATE_SLOT`. What RetroArch does
have is that hard floor at -1, so counting MINUS presses down to it and PLUS
presses back up parks the slot absolutely. That runs once per launch, and
again only if a save lands somewhere else, which is the one thing that can
happen: the player cycling slots with their own hotkeys.

State file naming, under `states/<library_name>/`, the dir RetroArch sorts
each core's states into (`library_name` is the name the core reports):

* `<content_basename>.state` for slot 0.
* `<content_basename>.state<n>` for slot n.
* `<content_basename>.state.auto` for slot -1.
* SRAM: `<content_basename>.srm` under `saves/<library_name>/`.

Because stdout carries only command replies here, the child is spawned with
a real stdout pipe drained by a reader thread, unlike the shared `_spawn`
which merges stderr into stdout (that would corrupt the reply stream).
"""

import contextlib
import dataclasses
import glob
import io
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import zipfile
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Optional, Union

import httpx

from .. import firmware, imports, settings
from . import arcade_cores, extraction_cache, retroarch_cores, rom_cache, wii_nand
from .base import (
    ADDON_RE,
    Emulator,
    EmulatorNotInstalledError,
    RetroAchievementsLogin,
    _record_pid,
    base_launch_env,
    disc_number,
    has_hidden_part,
    raise_spawn_error,
    remove_stale_temp,
    search_rom_folder,
    write_private_file,
    xdg_config_dir,
)
from .retroarch_cores import safe_dir_name

log = logging.getLogger(__name__)

ROM_ROOT = Path(os.environ.get("ROM_ROOT", "/romm"))
"""Root of the RomM library mount, from `ROM_ROOT` (default `/romm`).

A ROM candidate has to resolve to somewhere under it to be booted.
"""

RA_BASE_DIR = xdg_config_dir("retroarch")
"""RetroArch's own directory root: `$XDG_CONFIG_HOME/retroarch`, else `$HOME/.config/retroarch`.

Every directory RetroArch has no explicit setting for hangs off this one root
on Linux, whatever that directory holds. Probed against the container's build
(1.22.2): started on a config naming none of them, RetroArch saved
`libretro_directory` and `libretro_info_path` as `cores` under this root, and
`system_directory`, `savefile_directory` and `savestate_directory` as
`system`, `saves` and `states` under it.
"""


def _resolve_config_path() -> Path:
    """Work out which `retroarch.cfg` the broker and RetroArch should share.

    `RETROARCH_CONFIG_DIR` wins when it is set, because the launch names the
    result with `--config`: RetroArch loads that file whether or not it exists
    yet, having probed that a missing one is created from the skeleton config.
    Without the knob, RetroArch's own search order is followed instead of
    assuming the first candidate, so a container carrying only the legacy
    `~/.retroarch.cfg` keeps being read out of it rather than being handed a
    fresh file the user has never seen.

    Returns:
        The config file to read the directory settings out of and to name on
        the command line. When none of the candidates exists yet, the first is
        returned, which is the one RetroArch would create for itself.
    """
    configured = os.environ.get("RETROARCH_CONFIG_DIR")
    if configured:
        return Path(configured) / "retroarch.cfg"
    home = Path(os.environ.get("HOME", "/config"))
    candidates = [
        RA_BASE_DIR / "retroarch.cfg",
        home / ".config" / "retroarch" / "retroarch.cfg",
        home / ".retroarch.cfg",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[0]


RA_CONFIG_PATH = _resolve_config_path()
"""The user's `retroarch.cfg`, under `RETROARCH_CONFIG_DIR` when that is set.

Safe to move, because the launch states it: `--config` names this file on
RetroArch's own command line. Without that the knob would move only the file
the broker reads the cores and system directories out of, while RetroArch kept
loading the one its own search order found.
"""


def _user_setting(setting: str) -> Optional[str]:
    """A setting's raw value read out of the user's RetroArch config.

    Args:
        setting: The config key to look up, such as `libretro_directory`.

    Returns:
        The value with its quotes stripped, or None when the config is
        unreadable or the key is absent.
    """
    try:
        text = RA_CONFIG_PATH.read_text(errors="replace")
    except OSError as exc:
        log.debug(
            "retroarch: could not read retroarch.cfg for %s, treating as unconfigured: %s", setting, exc
        )
        return None
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() == setting:
            return value.strip().strip('"').strip()
    return None


def _configured_dir(setting: str) -> Optional[Path]:
    """A directory setting read out of the user's RetroArch config.

    Args:
        setting: The config key to look up, such as `libretro_directory`.

    Returns:
        The configured path with `~` expanded, or None when the config is
        unreadable, the key is absent, or it is set to `default`.
    """
    raw = _user_setting(setting)
    if raw and raw != "default":
        return Path(os.path.expanduser(raw))
    return None


CORES_DIR = Path(
    os.environ.get("RETROARCH_CORES_DIR")
    or _configured_dir("libretro_directory")
    or RA_BASE_DIR / "cores"
)
"""Where libretro cores are installed and loaded from.

Taken from `RETROARCH_CORES_DIR`, else the `libretro_directory` in the user's
config, else `cores` under `RA_BASE_DIR`, which is RetroArch's own default
`libretro_directory`. RetroArch only gives a core its core info when the core
sits in its `libretro_directory` and the `.info` in its `libretro_info_path`,
so the broker config pins both here. Without it, `GET_STATUS` segfaults
RetroArch mid-session (1.22.2). Following the user's own `libretro_directory`
is also what makes a downloaded core show up in the desktop RetroArch without
its in-app core downloader.
"""
SYSTEM_DIR = Path(
    os.environ.get("RETROARCH_SYSTEM_DIR")
    or _configured_dir("system_directory")
    or RA_BASE_DIR / "system"
)
"""Where cores look for the assets and firmware they cannot ship themselves.

Taken from `RETROARCH_SYSTEM_DIR`, else the `system_directory` in the user's
config, else `system` under `RA_BASE_DIR`, which is where RetroArch looks when
nothing configures it.

Safe to move, because the launch states it: `_write_broker_cfg` puts this path
in `system_directory`, and `--appendconfig` gives that priority over the user's
config. Without that the knob would drop the firmware and the linked core
assets into a directory no core ever opens.
"""
CORES_BASE_URL = os.environ.get(
    "RETROARCH_CORES_BASE_URL",
    "https://buildbot.libretro.com/nightly/linux/x86_64/latest",
)
"""Base URL cores are downloaded from, from `RETROARCH_CORES_BASE_URL`.

Defaults to the libretro buildbot's latest linux x86_64 nightly. The buildbot
ships every core as `<core>_libretro.so.zip`.
"""
GITHUB_API_BASE = os.environ.get("GITHUB_API_BASE", "https://api.github.com").rstrip("/")
"""GitHub API root, from `GITHUB_API_BASE` (default `https://api.github.com`).

Cores the buildbot does not carry name their own release source instead, and
their releases are looked up here.
"""

RA_DATA_DIR = Path(os.environ.get("RETROARCH_DATA_DIR", "/config/.retroarch"))
"""Root of the broker-managed RetroArch data, from `RETROARCH_DATA_DIR`.

Defaults to `/config/.retroarch`. Holds the save data and the append-config we
layer onto the user's RetroArch config at launch.
"""
STATE_DIR = RA_DATA_DIR / "states"
"""The broker-managed savestate directory, `states` under `RA_DATA_DIR`."""
SAVE_DIR = RA_DATA_DIR / "saves"
"""The broker-managed savefile (SRAM) directory, `saves` under `RA_DATA_DIR`."""
BROKER_CFG = RA_DATA_DIR / "broker.cfg"
"""The append-config written per launch, `broker.cfg` under `RA_DATA_DIR`."""
CORE_OPTIONS_CFG = RA_DATA_DIR / "broker-core-options.cfg"
"""Every core's options, rewritten per launch, `broker-core-options.cfg` under `RA_DATA_DIR`.

`_write_broker_cfg` points `core_options_path` at this file and forces
`global_core_options`/`game_specific_options` so it always applies; see
`_write_core_options`. It is shared by every core and player of this broker
instance: each launch keeps every key already in it (the player's Quick Menu
changes), drops the broker-owned `_PINNED_KEYS` the launching platform does
not pin, and applies that platform's seeds and pins; see `_resolve_core_options`.
A pending `CORE_OPTIONS_RESET_MARKER` makes the next launch start it fresh.
"""
CORE_OPTIONS_RESET_MARKER = RA_DATA_DIR / "broker-core-options.reset"
"""The room's request to reset every core option, `broker-core-options.reset` under `RA_DATA_DIR`.

Created by `Retroarch.request_settings_reset`, consumed (always removed) by the
next `_pin_core_options`, which moves `CORE_OPTIONS_CFG` to `CORE_OPTIONS_BACKUP`
and writes only the launching platform's seeds and pins.
"""
CORE_OPTIONS_BACKUP = RA_DATA_DIR / "broker-core-options.cfg.bak"
"""The options file a reset replaced, `broker-core-options.cfg.bak` under `RA_DATA_DIR`.

Only the last reset's file is kept; an older backup is replaced.
"""
RA_LOG_PATH = Path(os.environ.get("RETROARCH_LOG_PATH", "/config/retroarch.log"))
"""Where RetroArch's stderr is appended, from `RETROARCH_LOG_PATH` (default `/config/retroarch.log`)."""

SAVE_FILES_WAIT = float(os.environ.get("RETROARCH_SAVE_FILES_WAIT", "10.0"))
"""Seconds to wait for the `SAVE_FILES` reply at exit, from `RETROARCH_SAVE_FILES_WAIT` (default 10)."""
STATE_CONFIRM_WAIT = float(os.environ.get("RETROARCH_STATE_CONFIRM_WAIT", "10.0"))
"""Seconds a save gets to land on disk, from `RETROARCH_STATE_CONFIRM_WAIT` (default 10).

The platform table's `state_confirm_wait` overrides this per platform, for
cores whose state files are large enough that this default is too tight.
"""
SAVE_LOCK_WAIT = float(os.environ.get("RETROARCH_SAVE_LOCK_WAIT", "30.0"))
"""Seconds a save waits for an in-flight resume load or disc swap, from `RETROARCH_SAVE_LOCK_WAIT`.

Defaults to 30. A save queues rather than failing fast (the way a second disc
swap does) because the state it would write mid-resume is the pre-resume one,
and the resume then loads that back over the player's own save.
"""
EXIT_SAVE_LOCK_WAIT = float(os.environ.get("RETROARCH_EXIT_SAVE_LOCK_WAIT", "3.0"))
"""Seconds the exit save waits for the tray, from `RETROARCH_EXIT_SAVE_LOCK_WAIT`.

Defaults to 3, far below `SAVE_LOCK_WAIT`. The exit runs under the API's
process-wide session lock, so every second spent here is a second every other
session route answers 409 for. A resume load still holding the tray at exit is
already off the rails, and waiting out the full save budget inside that lock
would not make it any likelier to finish.
"""
QUIT_WAIT = float(os.environ.get("RETROARCH_QUIT_WAIT", "10.0"))
"""Seconds the second `QUIT` gets before SIGTERM, from `RETROARCH_QUIT_WAIT` (default 10)."""
QUIT_CONFIRM_GAP = float(os.environ.get("RETROARCH_QUIT_CONFIRM_GAP", "0.1"))
"""Seconds the first `QUIT` gets before a second press, from `RETROARCH_QUIT_CONFIRM_GAP` (default 0.1)."""
RESUME_LOAD_WAIT = float(os.environ.get("RETROARCH_RESUME_WAIT", "90.0"))
"""Seconds a deferred resume load waits for a running game and a state file.

From `RETROARCH_RESUME_WAIT` (default 90).
"""
RESUME_LOAD_SETTLE = float(os.environ.get("RETROARCH_RESUME_SETTLE", "3.0"))
"""Seconds between the core reporting PLAYING and the load, from `RETROARCH_RESUME_SETTLE` (default 3)."""
RESUME_LOAD_RETRY_GAP = float(os.environ.get("RETROARCH_RESUME_RETRY_GAP", "2.0"))
"""Seconds between resume load attempts, from `RETROARCH_RESUME_RETRY_GAP` (default 2).

A core that echoed the load but never read the state was not ready for it, so
the next attempt is worth spacing out rather than firing back immediately.
"""
RESUME_ATTEMPT_LOCK_WAIT = float(os.environ.get("RETROARCH_RESUME_LOCK_WAIT", "15.0"))
"""Seconds one resume load attempt waits for the tray, from `RETROARCH_RESUME_LOCK_WAIT`.

Defaults to 15, which covers a save running to its own confirmation timeout
at the global `STATE_CONFIRM_WAIT` default. A platform whose
`state_confirm_wait` override runs longer than that can make one attempt
give up on a save still in flight; the retries drop the tray between
attempts, so this bounds a single attempt rather than the whole resume
budget, and the next attempt picks the tray up once the save releases it.
"""
LOAD_ACK_WAIT = float(os.environ.get("RETROARCH_LOAD_ACK_WAIT", "10.0"))
"""Seconds to wait for the `LOAD_STATE_SLOT` echo, from `RETROARCH_LOAD_ACK_WAIT` (default 10)."""
LOAD_CONFIRM_WAIT = float(os.environ.get("RETROARCH_LOAD_CONFIRM_WAIT", "10.0"))
"""Seconds RetroArch gets to actually read the state file after the echo.

From `RETROARCH_LOAD_CONFIRM_WAIT` (default 10). The echo says the command
was parsed, not that a state was restored; the read is what says that.
"""
LOAD_LOCK_WAIT = float(os.environ.get("RETROARCH_LOAD_LOCK_WAIT", "30.0"))
"""Seconds a manual load waits for the tray, from `RETROARCH_LOAD_LOCK_WAIT` (default 30).

Matches `SAVE_LOCK_WAIT`: a manual load and a deferred resume attempt both
back-date the same state file's access time and poll it to confirm their own
read, so they must never run that confirmation concurrently, or either one
can mistake the other's read for its own.
"""
LOAD_TAINT_RETRY_LIMIT = int(os.environ.get("RETROARCH_LOAD_TAINT_RETRY_LIMIT", "2"))
"""Extra backdate-and-send cycles a tainted load gets, from `RETROARCH_LOAD_TAINT_RETRY_LIMIT`.

A handout landing inside the read wait taints that attempt for good under
`relatime` (see `_wait_for_state_read`), so a fresh marker is the only way
left to detect the load actually happening; without a retry here a load that
RetroArch genuinely performed would surface to the caller as a plain failure
whenever it raced a state-file handout.
"""
_ATIME_BACKDATE = 1.0
"""Seconds a state's access time is set behind its own mtime, so the load's read of it stands out."""
STATE_READ_HANDOUT_GRACE = float(os.environ.get("RETROARCH_STATE_HANDOUT_GRACE", "2.0"))
"""Seconds a handed-out state path stays suspect, from `RETROARCH_STATE_HANDOUT_GRACE`.

Defaults to 2, enough to cover the gap between a caller asking `state_path`
for the file and its own read of it landing.
"""


def _state_slot_from_env() -> int:
    """Read `RETROARCH_STATE_SLOT`, refusing a slot below RetroArch's floor.

    Returns:
        The slot, 0 when the variable is unset.

    Raises:
        ValueError: On a slot below -1. RetroArch's slot stops there, so the
            broker would work in `.state.auto` while reporting a slot the
            state routes refuse.
    """
    slot = int(os.environ.get("RETROARCH_STATE_SLOT", "0"))
    if slot < -1:
        raise ValueError(f"RETROARCH_STATE_SLOT is {slot}, below RetroArch's lowest slot, -1")
    return slot


STATE_SLOT = _state_slot_from_env()
"""The one slot the broker works in, from `RETROARCH_STATE_SLOT` (default 0).

0 is RetroArch's own default, so a state written here is also the one the
player's own load hotkey reaches for. -1 works in the auto slot,
`<content>.state.auto`, instead: the homing presses stop on that floor,
`SAVE_STATE` writes it, and `LOAD_STATE_SLOT -1` reads it. The appended config
keeps `savestate_auto_save` and `savestate_auto_load` off either way, so
RetroArch never writes or loads that file behind the broker's back.
"""
SLOT_STEP_DELAY = float(os.environ.get("RETROARCH_SLOT_STEP_DELAY", "0.1"))
"""Seconds between slot-homing presses, from `RETROARCH_SLOT_STEP_DELAY` (default 0.1).

The pause is what keeps RetroArch from dropping presses.
"""
MENU_SETTLE = float(os.environ.get("RETROARCH_MENU_SETTLE", "0.5"))
"""Seconds after a `MENU_TOGGLE` before the next command, from `RETROARCH_MENU_SETTLE` (default 0.5).

The menu swallows the hotkey-style commands (`SAVE_STATE`, the slot presses),
so one sent before the toggle has taken effect is lost the same way.
"""
MENU_COMBO = int(os.environ.get("RETROARCH_MENU_COMBO", "2"))
"""Pad combo that opens the menu, from `RETROARCH_MENU_COMBO` (default 2, L3 + R3).

An index into RetroArch's `input_menu_toggle_gamepad_combo` list, applied only
when the user's own config sets no combo; 0 writes none. Without one, a player
on a pad has no way into the menu: the room's pads have no F1 key. RetroArch
reads the combo from every pad during play but only port 0 once the menu is
up, so any player can open the menu but only player 1 or the room's button
can close it.
"""
SLOT_HOME_STEPS = int(os.environ.get("RETROARCH_SLOT_HOME_STEPS", "24"))
"""`STATE_SLOT_MINUS` presses used to home the slot, from `RETROARCH_SLOT_HOME_STEPS` (default 24).

The step count has to outrun any slot the player could have cycled to.
"""
FIRST_SAVE_SETTLE = float(os.environ.get("RETROARCH_FIRST_SAVE_SETTLE", "3.0"))
"""Seconds a session's first save waits after PLAYING, from `RETROARCH_FIRST_SAVE_SETTLE` (default 3).

A fast-booting core (gambatte) can still be showing its own boot sequence
(the Nintendo logo scroll, or a flat boot-transition frame) rather than the
game's first real frame when the very first save of a session reaches
`_try_save`: the state file confirms fine, but the frame captured with
the save shows whatever is on screen at that instant. Counted from PLAYING
rather than from process spawn, since core load and ROM load between spawn
and PLAYING are themselves variable and would otherwise eat into (or blow
past) the budget before the game has actually started. Only the first save
pays this cost, since `_slot_homed` is already true for every later one; a
session whose first save comes well after PLAYING naturally owes no wait
at all.
"""
FIRST_SAVE_SETTLE_WAIT = float(os.environ.get("RETROARCH_FIRST_SAVE_SETTLE_WAIT", "20.0"))
"""Seconds `_wait_for_first_save_settle` waits for a PLAYING timestamp, from
`RETROARCH_FIRST_SAVE_SETTLE_WAIT` (default 20).

Covers a save requested before `_track_first_playing` has observed PLAYING
even once, e.g. a very fast player or a slow-booting core; past this the
save proceeds unsettled rather than blocking indefinitely on a core that
never came up.
"""
DISC_TRAY_SETTLE = float(os.environ.get("RETROARCH_DISC_TRAY_SETTLE", "1.5"))
"""Seconds the tray gets to open before discs are stepped, from `RETROARCH_DISC_TRAY_SETTLE` (default 1.5).

The settle is not optional: RetroArch drops a disc index change that arrives
while the tray is still opening, and the failure is silent (the old disc stays
mounted).
"""
OBSERVE_WINDOW_BEFORE_SLACK = float(os.environ.get("RETROARCH_OBSERVE_WINDOW_BEFORE_SLACK", "2.0"))
"""Seconds `_observe_library_name` backdates `_launch_wall` by, from
`RETROARCH_OBSERVE_WINDOW_BEFORE_SLACK` (default 2.0).

Some network mounts (SMB, FAT) round a file's mtime to a coarse unit (as
little as 2 seconds), so a state written right at launch can read back as a
hair older than `_launch_wall` itself; without this slack that write would
be mistaken for stale save data from a previous session.
"""
OBSERVE_WINDOW_AFTER_SLACK = float(os.environ.get("RETROARCH_OBSERVE_WINDOW_AFTER_SLACK", "30.0"))
"""Seconds `_observe_library_name` extends past "now" by, from
`RETROARCH_OBSERVE_WINDOW_AFTER_SLACK` (default 30.0).

The share and the broker's clocks are not guaranteed to agree; a mtime that
is genuinely from this session but arrives slightly ahead of the broker's
own clock should not be discarded as bogus. Wide enough to absorb ordinary
skew, narrow enough that a stale future-dated file (a bad clock, a copied
save) still fails the check.
"""
DISC_STEP_DELAY = float(os.environ.get("RETROARCH_DISC_STEP_DELAY", "0.1"))
"""Seconds between `DISK_NEXT` presses, from `RETROARCH_DISC_STEP_DELAY` (default 0.1)."""
DISC_SWAP_WAIT = float(os.environ.get("RETROARCH_DISC_SWAP_WAIT", "90.0"))
"""How long a swap waits for the core to report a running game, from `RETROARCH_DISC_SWAP_WAIT`.

Defaults to 90 seconds. A mid-session swap answers on the first poll; a swap
issued right after launch waits out the boot.
"""
CORE_DOWNLOAD_TIMEOUT = float(os.environ.get("RETROARCH_CORE_DOWNLOAD_TIMEOUT", "180"))
"""HTTP timeout for core downloads and release lookups, from `RETROARCH_CORE_DOWNLOAD_TIMEOUT`.

Defaults to 180 seconds.
"""
JOYPAD_DRIVER = os.environ.get("RETROARCH_JOYPAD_DRIVER", "linuxraw")
"""The joypad driver forced at launch, from `RETROARCH_JOYPAD_DRIVER` (default `linuxraw`).

The pads here are Selkies interposer sockets, not real devices, and the fake
libudev behind them gives every one the same identity. RetroArch's udev joypad
driver reads that as one device plugged eight times ("Device ID 0 is already
plugged") and ends up with no pads at all. linuxraw opens the js nodes
directly, which the interposer does hook, so there is nothing to collide on.
Set empty to leave the user's own driver alone.
"""

STREAM_PACING_KEYS = (
    # Presents do not wait on frame callbacks, which fire at the capture rate.
    'video_vsync = "false"\n'
    # With vsync off, the timer limiter keeps the runloop at the core's fps.
    'vrr_runloop_enable = "true"\n'
    # Audio as the second real-time clock pacing the runloop.
    'audio_sync = "true"\n'
    # Pinned so a saved refresh estimate taken at a low capture rate cannot stick.
    'video_refresh_rate = "60"\n'
    # Automatic frame delay would tune itself against the capture rate.
    'video_frame_delay_auto = "false"\n'
)
"""The broker.cfg lines that pace RetroArch by its own clock, not the stream's.

Selkies lowers its capture rate for a slow client, and with vsync on RetroArch
waits for compositor frame callbacks that then arrive at that rate, so the game
itself runs slow. These keys outrank the user's `retroarch.cfg` (RetroArch's own
override files, per core, per content dir and per game, still load after them) unless
`RETROARCH_STREAM_PACING=0` (see `STREAM_PACING`).
"""


def _read_stream_pacing() -> bool:
    """Read `RETROARCH_STREAM_PACING`: only `0` turns the pacing keys off.

    Returns:
        False only when the variable is `0`.
    """
    return os.environ.get("RETROARCH_STREAM_PACING", "1").strip() != "0"


STREAM_PACING = _read_stream_pacing()
"""Whether broker.cfg carries `STREAM_PACING_KEYS`, from `RETROARCH_STREAM_PACING` (default `1`)."""

RA_FORCE_ENABLED: bool = True
"""Switch `cheevos_enable = "true"` in `broker.cfg` when pinning a login.

RetroArch defaults `cheevos_enable` off, so without it the pinned login would
never be used until the player toggled achievements on manually. Only written
when a login is sent; a no-login launch leaves `cheevos_enable` alone so the
user's own `retroarch.cfg` setting stays untouched.
"""
RA_PIN_HARDCORE: Optional[bool] = False
"""Hardcore setting pinned in `broker.cfg` when pinning a login, or None to leave it alone.

RetroArch disables save states when `cheevos_hardcore_mode_enable` is on, which
would break broker save-state resume. Pinning it off keeps save states usable
until per-user hardcore selection lands. Only written when a login is sent; a
no-login launch leaves the user's own `retroarch.cfg` setting untouched.
"""

_PLATFORMS_FILE = Path(__file__).with_name("retroarch_platforms.json")
"""The RomM platform slug to libretro core table, `retroarch_platforms.json` next to this module."""


_ENTRY_KEYS = (
    frozenset({
        "core", "library_name", "save_ram", "sav_is_srm", "extensions", "alternates", "untested",
        "core_rules",
    })
    | retroarch_cores.CORE_OWNED_FIELDS
)
"""Every key a platform entry may carry."""
_ALTERNATE_KEYS = frozenset({"library_name", "save_ram", "sav_is_srm"}) | retroarch_cores.CORE_OWNED_FIELDS
"""Every key an alternate may carry: its name is its key and its extensions are the platform's."""


def _validate_entry(slug: str, info: dict[str, Any], *, alternate: bool) -> None:
    """Check one platform entry or alternate, turning its list fields into tuples.

    Args:
        slug: The platform (and core, for an alternate) the entry is for, for the message.
        info: The entry, modified in place.
        alternate: Whether it is an `alternates` profile rather than a default.

    Raises:
        ValueError: On an unknown key, a missing `library_name`, or a
            `save_ram` that is not a boolean. It decides whether an import may
            place a `.srm`, so a missing one is never read as either answer.
            Also on an `untested` or `sav_is_srm` that is present but not a
            boolean, on a `sav_is_srm` set where `save_ram` is not, and on a
            `core_rules` that `arcade_cores.validate_core_rules` refuses.
    """
    unknown = set(info) - (_ALTERNATE_KEYS if alternate else _ENTRY_KEYS)
    if unknown:
        raise ValueError(f"{_PLATFORMS_FILE.name}: {slug} has unknown key {sorted(unknown)}")
    if not isinstance(info.get("save_ram"), bool):
        raise ValueError(f"{_PLATFORMS_FILE.name}: {slug} needs a true or false save_ram")
    if not isinstance(info.get("library_name"), str):
        raise ValueError(f"{_PLATFORMS_FILE.name}: {slug} needs a library_name")
    if "untested" in info and not isinstance(info["untested"], bool):
        raise ValueError(f"{_PLATFORMS_FILE.name}: {slug} needs a true or false untested")
    if "sav_is_srm" in info and not isinstance(info["sav_is_srm"], bool):
        raise ValueError(f"{_PLATFORMS_FILE.name}: {slug} needs a true or false sav_is_srm")
    if info.get("sav_is_srm") and not info["save_ram"]:
        raise ValueError(f"{_PLATFORMS_FILE.name}: {slug} sets sav_is_srm without save_ram")
    for key in ("extensions", "save_subtrees", "extra_extensions"):
        if key in info:
            info[key] = tuple(info[key])
    if "core_rules" in info:
        try:
            arcade_cores.validate_core_rules(slug, info)
        except ValueError as exc:
            raise ValueError(f"{_PLATFORMS_FILE.name}: {exc}") from exc


def _load_platforms() -> dict[str, dict[str, Any]]:
    """Read and validate the platform table, turning its list fields into tuples.

    Returns:
        Platform slug to its entry, alternates included.

    Raises:
        ValueError: When an entry or alternate fails `_validate_entry`, or an
            alternate is keyed by a name that is not a core name.
    """
    platforms = json.loads(_PLATFORMS_FILE.read_text())
    for slug, info in platforms.items():
        _validate_entry(slug, info, alternate=False)
        for core, alt in info.get("alternates", {}).items():
            if not retroarch_cores.CORE_NAME_RE.match(core):
                raise ValueError(f"{_PLATFORMS_FILE.name}: {slug} alternate {core!r} is not a core name")
            _validate_entry(f"{slug}/{core}", alt, alternate=True)
    return platforms


PLATFORMS: dict[str, dict[str, Any]] = _load_platforms()
"""RomM platform slug to libretro core, loaded from `_PLATFORMS_FILE`.

Each entry names the `core` and its `extensions`; the extensions order doubles
as the preference order when a folder holds several candidates.

`library_name` is the name the core reports in `retro_get_system_info`.
RetroArch names the sorted save and state dirs after it, and it is not
always the core's file name: dolphin reports `dolphin-emu`.

`save_ram` is required, and says whether the core exposes
`RETRO_MEMORY_SAVE_RAM` on this platform, so that RetroArch loads its battery
save from `<stem>.srm`. Where it is false the core keeps its save in a file of
its own, or has none, so an imported `.srm` would never reach the game.

`sav_is_srm` is optional, and true only where a device's `.sav` for this
platform was checked to hold the same bytes, at the same offsets, as the
core's `.srm`. There an import places a `.sav` as the `.srm`; it is
renamed, never converted. An alternate states its own, and an untested core
has none.

`savestate` is assumed true; only specialized cores opt out.

`assets` maps a path under the RetroArch system dir to the directory on the
image holding those files, for cores that need data the .so does not carry.

`core_source` names where a core the buildbot does not carry comes from, and
`save_subtrees` narrows the save archive for cores whose savefile dir is also
their app-data dir.

`resume_settle` and `state_confirm_wait` override `RESUME_LOAD_SETTLE` and
`STATE_CONFIRM_WAIT` for cores that are slower than the defaults assume,
such as PPSSPP's multi-megabyte state files.

`core_options` pins libretro core option keys to values on every launch, via
`_write_core_options`; for cores that default to writing a game's save into
its own content file or disk image (PUAE) rather than `SAVE_DIR`, so the ROM
library never gets a save mixed into it. It also pins the machine a shared
core would otherwise guess from the content path (PUAE's `puae_model` for CDTV).
A pinned key is broker-owned (`_PINNED_KEYS`): a player's change to it is
reset at the next launch, to the pin on a platform that pins it and to the
core's default on one that does not.

`core_option_seeds` sets a core option key the same way, but only while it is
missing from `CORE_OPTIONS_CFG`; once seeded, whatever value is already on
disk wins, including a value the user changed from RetroArch's own Quick
Menu, since `_write_broker_cfg` makes that file the one every core's option
changes round-trip through. Every other unpinned key in that file persists
across launches the same way. `_resolve_core_options` computes the seed,
and a key also present in `core_options` always keeps the pinned value
instead. Used for VICE and Hatari's floppy/cartridge write protection, which
have no write-redirect option like PUAE's: seeding it on protects the ROM
library by default without permanently blocking a player who wants in-game
floppy saves back.

`save_links` maps a `SYSTEM_DIR`-relative path to a `SAVE_DIR`-relative one,
for a core that keeps a fixed-path save file outside every `save_subtree`
(NeoCD's backup RAM); `_ensure_save_links` symlinks the source at the
destination so the save archive's existing per-game isolation reaches it.

`alternates` names other cores vetted for the platform, keyed by core name,
for an operator's `core:` override to pick. An alternate takes only the
platform's `extensions`; it never inherits a core-owned field from the
default (the fields in `retroarch_cores.CORE_OWNED_FIELDS`), since those
belong to the core that set them, not to the platform.

`extra_extensions` lists extensions a core handles that core-info's
`supported_extensions` omits, so the offline check that `extensions` is a
subset of what the core supports (plus this list) still passes.

`core_rules` (arcade only, so far) has `arcade_cores.pick_core` choose the
core per ROM when RomM sends none: the platform's `core` for a romset in the
`set_list` file beside this table, `fallback` for the rest. See `arcade_cores`.

`untested` marks a platform whose default core nobody has booted a real game
on yet. It still launches; the cores route reports the default unverified, the
docs tier table tags it, and every launch logs a warning. It belongs to the
platform rather than the core, so an alternate may not carry it.
"""

_PINNED_KEYS: frozenset[str] = frozenset(
    key
    for info in PLATFORMS.values()
    for profile in (info, *info.get("alternates", {}).values())
    for key in profile.get("core_options", {})
)
"""Every core option key some platform or alternate pins in `core_options`.

Broker-owned: `_resolve_core_options` drops one from `CORE_OPTIONS_CFG` on a
launch whose profile does not pin it, so a pin never leaks across platforms
that share a core (CDTV's `puae_model` into CD32).
"""

RA_ARCHIVE_EXTS = (".zip", ".7z")
"""Archives RetroArch extracts itself before handing a core the content inside."""
_ROMSET_CORE_PREFIXES = ("fbneo", "fbalpha", "mame", "hbmame", "supermodel")
"""Cores that load parent and BIOS romsets from beside the game, so the ROM cache leaves them be."""
ARCHIVE_LIST_TIMEOUT = 30.0
"""Seconds `7z l` gets to list a ROM archive for an untested core's extension check."""
MSU1_CACHE_DIR = Path(os.environ.get("RETROARCH_MSU1_CACHE_DIR", str(RA_DATA_DIR / "msu1")))
"""Where zipped MSU-1 games are extracted and booted from (env `RETROARCH_MSU1_CACHE_DIR`).

Defaults to `msu1` under `RA_DATA_DIR`, outside the `states` and `saves`
subtrees the save archive carries.
"""
MSU1_CACHE_MAX_GB = float(os.environ.get("RETROARCH_MSU1_CACHE_MAX_GB", "20"))
"""Cap on the MSU-1 extraction cache in GB (env `RETROARCH_MSU1_CACHE_MAX_GB`, default 20).

The least recently booted games are evicted to make room for a new one.
"""
_MSU1_PLATFORMS = frozenset({"snes", "sfam"})
"""Platforms whose zipped games are checked for MSU-1 companions."""
_MSU1_ROM_EXTS = (".sfc", ".smc")
"""ROM formats an MSU-1 game ships as."""
_MSU1_TRACK_RE = re.compile(r"-\d+\.pcm", re.IGNORECASE)
"""The part of an MSU-1 audio track's name after the ROM's stem: `-<track>.pcm`."""


def _platform_info(platform: Optional[str]) -> Optional[dict[str, Any]]:
    """Look a RomM platform slug up in `PLATFORMS`, case-insensitively.

    Args:
        platform: The slug from the activate payload, or None.

    Returns:
        The platform's entry, or None when it is unset or unmapped.
    """
    if not platform:
        return None
    return PLATFORMS.get(platform.lower())


def _github_release_asset(repo: str, asset_pattern: str) -> str:
    """Download URL of the newest release asset matching `asset_pattern`.

    /releases/latest is the stable channel: GitHub leaves prereleases out of
    it, which is what keeps a nightly build from installing itself into a
    player's session. A `GITHUB_TOKEN` in the environment is sent as a bearer
    token when present.

    Args:
        repo: The `owner/name` of the GitHub repository.
        asset_pattern: A regular expression an asset's full name must match.

    Returns:
        The matching asset's `browser_download_url`.

    Raises:
        RuntimeError: When no asset in the latest release matches.
        httpx.HTTPError: When the release lookup fails.
    """
    url = f"{GITHUB_API_BASE}/repos/{repo}/releases/latest"
    headers = {"Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    resp = httpx.get(url, headers=headers, follow_redirects=True, timeout=CORE_DOWNLOAD_TIMEOUT)
    resp.raise_for_status()
    release = resp.json()
    tag = release.get("tag_name")
    pattern = re.compile(asset_pattern)
    for asset in release.get("assets", []):
        if pattern.fullmatch(asset.get("name", "")):
            log.info("retroarch: %s stable release %s -> %s", repo, tag, asset["name"])
            return asset["browser_download_url"]
    raise RuntimeError(f"no asset matching {asset_pattern!r} in {repo} release {tag!r}")


def _core_url(core: str, source: Optional[dict[str, Any]]) -> str:
    """Where `core`'s zip comes from.

    The buildbot unless the platform names a `core_source`; an env override
    (`RETROARCH_CORE_URL_<CORE>`) pins a build without editing the table.

    Args:
        core: The libretro core name, without the `_libretro.so` suffix.
        source: The platform's `core_source` entry, holding either a direct
            `url` or a `github_release` repo plus an `asset` pattern, or None.

    Returns:
        The URL of the zip to download.
    """
    override = os.environ.get(f"RETROARCH_CORE_URL_{core.upper()}", "").strip()
    if override:
        return override
    if source:
        if source.get("url"):
            return source["url"]
        if source.get("github_release"):
            return _github_release_asset(source["github_release"], source["asset"])
    return f"{CORES_BASE_URL}/{core}_libretro.so.zip"


def _download_core_bytes(core: str, url: str) -> bytes:
    """Fetch `url` and return the `_libretro.so` inside it, verified.

    A truncated transfer is the failure this guards against, because the
    result of one is a shorter but perfectly loadable file: RetroArch would
    dlopen it and crash somewhere unrelated. Three checks rule that out. The
    body has to match the declared `Content-Length`, the zip's own per-member
    CRC-32 has to match (`ZipFile.read` raises `BadZipFile` when it does not),
    and the extracted core has to hold bytes.

    Args:
        core: The libretro core name, without the `_libretro.so` suffix.
        url: Where the zip is downloaded from.

    Returns:
        The bytes of the core shared object.

    Raises:
        RuntimeError: When the download fails, arrives short, holds no core,
            or the core inside it is empty.
    """
    try:
        resp = httpx.get(url, follow_redirects=True, timeout=CORE_DOWNLOAD_TIMEOUT)
        resp.raise_for_status()
        body = resp.content
        declared = resp.headers.get("content-length")
        if declared is not None and declared.isdigit() and int(declared) != len(body):
            raise RuntimeError(
                f"core download for {core} was truncated: got {len(body)} of {declared} bytes"
            )
        with zipfile.ZipFile(io.BytesIO(body)) as zf:
            names = [n for n in zf.namelist() if n.endswith("_libretro.so")]
            if not names:
                raise RuntimeError(f"core zip for {core} contained no _libretro.so")
            data = zf.read(sorted(names)[0])
    except (httpx.HTTPError, zipfile.BadZipFile, OSError) as exc:
        log.error("retroarch: core %s could not be downloaded from %s: %s", core, url, exc)
        raise RuntimeError(f"failed to download libretro core {core}: {exc}") from exc
    if not data:
        log.error("retroarch: core %s downloaded from %s is empty", core, url)
        raise RuntimeError(f"core {core} downloaded from {url} is empty")
    return data


def _ensure_core(core: str, source: Optional[dict[str, Any]] = None) -> Path:
    """Return the core's .so, downloading it if missing.

    The zip is fetched into memory, the first `_libretro.so` inside it is
    verified by `_download_core_bytes`, written to a uniquely named temp file
    in `CORES_DIR`, made executable, and moved into place. The temp name
    carries a random token because two sessions can activate the same
    unmapped platform at once: a shared name would let one download's partial
    write be renamed into place by the other.

    Args:
        core: The libretro core name, without the `_libretro.so` suffix.
        source: The platform's `core_source` entry, or None for the buildbot.

    Returns:
        The path of the installed `.so`.

    Raises:
        RuntimeError: When no download can be resolved, the download fails or
            arrives incomplete, the zip holds no core, or the core cannot be
            written into `CORES_DIR`.
    """
    so = CORES_DIR / f"{core}_libretro.so"
    if so.is_file():
        return so
    CORES_DIR.mkdir(parents=True, exist_ok=True)
    try:
        url = _core_url(core, source)
    except (httpx.HTTPError, KeyError, ValueError) as exc:
        log.error("retroarch: no download could be resolved for core %s: %s", core, exc)
        raise RuntimeError(f"could not resolve a download for core {core}: {exc}") from exc
    log.info("retroarch: downloading core %s from %s", core, url)
    data = _download_core_bytes(core, url)
    tmp = CORES_DIR / f".{core}_libretro.so.{secrets.token_hex(8)}.tmp"
    try:
        tmp.write_bytes(data)
        written = tmp.stat().st_size
        if written != len(data):
            raise RuntimeError(
                f"core {core} was written short: {written} of {len(data)} bytes on disk"
            )
        tmp.chmod(0o755)
        os.replace(tmp, so)
    except (OSError, RuntimeError) as exc:
        try:
            tmp.unlink(missing_ok=True)
        except OSError as cleanup_exc:
            log.warning("retroarch: could not remove the partial core %s: %s", tmp, cleanup_exc)
        log.error("retroarch: core %s could not be installed at %s: %s", core, so, exc)
        raise RuntimeError(f"failed to install libretro core {core}: {exc}") from exc
    log.info("retroarch: core %s installed at %s (%d bytes)", core, so, len(data))
    return so


_SYSTEM_ID_LINE = re.compile(rb'^[ \t]*systemid[ \t]*=[ \t]*(?:"[^"\r\n]|[^"\s])', re.MULTILINE)
"""A non-empty `systemid` value; RetroArch leaves `system_id` NULL for `systemid = ""`."""

_SYSTEM_ID_LINES = re.compile(rb"^[ \t]*systemid[ \t]*=.*(?:\r?\n|$)", re.MULTILINE)
"""Every `systemid` line, value and line ending included."""

CORE_INFO_REFRESH = "core_info.refresh"
"""Makes RetroArch rebuild `core_info.cache`, which otherwise ignores a rewritten `.info`."""


def _names_system_id(info: bytes) -> bool:
    """Whether a core's `.info` sets a non-empty `systemid`.

    RetroArch 1.22.2's `GET_STATUS` segfaults on a core without one, and
    NeoCD, FreeChaF and EmuSCV only gained it upstream on 2026-08-25.

    Args:
        info: The `.info` file's bytes.

    Returns:
        True when a `systemid` line with a non-empty value is present.
    """
    return _SYSTEM_ID_LINE.search(info) is not None


def _with_system_id(info: bytes, core: str) -> bytes:
    """A `.info` with `systemid` set to the core's name.

    Any empty `systemid` line is dropped first, so the added one is the only
    one. The value is only echoed back in `GET_STATUS PLAYING <systemid>,...`,
    which the broker matches on its prefix, so the core name serves.

    Args:
        info: The `.info` file's bytes, without a non-empty `systemid`.
        core: The core name.

    Returns:
        The file's bytes with a `systemid = "<core>"` line appended.
    """
    body = _SYSTEM_ID_LINES.sub(b"", info)
    if body and not body.endswith(b"\n"):
        body += b"\n"
    return body + f'systemid = "{core}"\n'.encode()


def _ensure_core_info(core: str, *, tier: str, has_source: bool) -> None:
    """Make sure `<core>_libretro.info` sits beside the core in `CORES_DIR`.

    `CORES_DIR` is also RetroArch's `libretro_info_path`, and a core loaded
    without its info file leaves the core info unset, after which
    `GET_STATUS` segfaults RetroArch mid-session. An existing file without a
    `systemid` crashes it the same way, so the catalog's copy replaces it.
    When neither has one, as with a few dozen of libretro's own files,
    the core's name is written in as its `systemid`.

    Args:
        core: The core name.
        tier: The profile's tier; default and vetted cores always take the
            bundled file, never one from a refreshed cache.
        has_source: Whether the core comes from a `core_source` rather than
            the buildbot, in which case the zip may not hold its info.

    Raises:
        RuntimeError: When the info file is missing, not in the catalog, and
            the core is not a `core_source` one; or it cannot be written.
    """
    dest = CORES_DIR / f"{core}_libretro.info"
    existing = None
    if dest.is_file():
        try:
            existing = dest.read_bytes()
        except OSError as exc:
            log.warning(
                "retroarch: could not read %s to check its systemid; RetroArch may crash on "
                "status: %s",
                dest,
                exc,
            )
            return
        if _names_system_id(existing):
            return
    catalog = (
        retroarch_cores.load_bundled_catalog()
        if tier in ("default", "vetted")
        else retroarch_cores.catalog()
    )
    data = catalog.info_file(core)
    if data is not None and _names_system_id(data):
        if existing is not None:
            log.warning("retroarch: %s has no systemid, replacing it with the catalog's", dest.name)
    elif existing is not None:
        log.warning("retroarch: %s has no systemid, adding %r", dest.name, core)
        data = _with_system_id(existing, core)
    elif data is not None:
        log.info("retroarch: the catalog's %s has no systemid, adding %r", dest.name, core)
        data = _with_system_id(data, core)
    elif has_source:
        log.warning(
            "retroarch: core %s has no .info in the catalog; RetroArch may crash on status", core
        )
        return
    else:
        raise RuntimeError(f"no {dest.name} in the core-info catalog")
    CORES_DIR.mkdir(parents=True, exist_ok=True)
    try:
        retroarch_cores._write_atomic(dest, data)
    except OSError as exc:
        log.error("retroarch: info file %s could not be installed: %s", dest.name, exc)
        raise RuntimeError(f"failed to install {dest.name}: {exc}") from exc
    log.info("retroarch: installed %s", dest.name)
    try:
        (CORES_DIR / CORE_INFO_REFRESH).touch()
    except OSError as exc:
        log.warning(
            "retroarch: could not mark the core-info cache stale, RetroArch may keep the old "
            "entry for %s: %s",
            core,
            exc,
        )


def _ensure_core_assets(assets: dict[str, str]) -> None:
    """Link a core's asset directories into the RetroArch system dir.

    Some cores need data files the buildbot .so does not carry: the ppsspp
    core refuses to boot without PPSSPP's own asset tree. The container
    already ships those alongside the standalone app, so this points the core
    at them rather than downloading a second copy. Symlinks, so an image that
    updates the app updates what the core reads too.

    Best effort: a missing source is left alone, and the core reports the
    missing asset itself, which is a clearer error than one raised here.

    Args:
        assets: Path under `SYSTEM_DIR` to the directory on the image that
            should appear there.
    """
    for target, source in assets.items():
        src = Path(source)
        dest = SYSTEM_DIR / target
        if not src.is_dir():
            log.warning("retroarch: asset source %s is missing, skipping %s", src, dest)
            continue
        if dest.exists() and not dest.is_symlink():
            # Something real is already there; whoever put it there wins.
            continue
        try:
            if dest.is_symlink():
                if dest.readlink() == src:
                    continue
                dest.unlink()
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.symlink_to(src, target_is_directory=True)
        except OSError as exc:
            log.error("retroarch: could not link assets %s -> %s: %s", dest, src, exc)
            continue
        log.info("retroarch: linked core assets %s -> %s", dest, src)


def _ensure_save_links(links: dict[str, str]) -> None:
    """Link a core's fixed-path save file into the per-game save archive.

    Some cores write a save outside every `save_subtree`, at a path that
    never changes between games (NeoCD's backup RAM, shared because the core
    applies its per-content option too late to matter). The archive's
    clear-then-restore-then-dump cycle already isolates anything under
    `SAVE_DIR` per game regardless of filename, so symlinking the fixed
    source path at its `SAVE_DIR` destination is enough to bring it under
    that isolation.

    Best effort: a real file already at the source path is left alone with a
    loud warning, never silently deleted or moved.

    Args:
        links: `SYSTEM_DIR`-relative source path to `SAVE_DIR`-relative
            destination path.
    """
    for source_rel, dest_rel in links.items():
        source = SYSTEM_DIR / source_rel
        dest = SAVE_DIR / dest_rel
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            source.parent.mkdir(parents=True, exist_ok=True)
            if source.is_symlink():
                if source.resolve() == dest.resolve():
                    continue
                source.unlink()
            elif source.exists():
                log.warning(
                    "retroarch: %s is a real file, not a link to %s, so its saves will "
                    "stay shared across every game on this core; move or remove it to "
                    "restore per-game save isolation",
                    source,
                    dest,
                )
                continue
            source.symlink_to(dest)
        except OSError as exc:
            log.error("retroarch: could not link save %s -> %s: %s", source, dest, exc)
            continue
        log.info("retroarch: linked save %s -> %s", source, dest)


def _read_core_options() -> dict[str, str]:
    """Read the option map currently in `CORE_OPTIONS_CFG`, in file order.

    Each line is `key = "value"`, split on its first `=`, both sides stripped
    and the value's surrounding quotes dropped; a line without `=` is skipped.

    Returns:
        Option key to value, or an empty map when the file cannot be read.
    """
    try:
        text = CORE_OPTIONS_CFG.read_text()
    except OSError:
        return {}
    existing: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            existing[key.strip()] = value.strip().strip('"')
    return existing


def _resolve_core_options(
    options: dict[str, str],
    seeds: dict[str, str],
    broker_owned: frozenset[str] = frozenset(),
    fresh: bool = False,
) -> dict[str, str]:
    """Merge a platform's pins and seeds into the options already on disk.

    Starts from every key already in `CORE_OPTIONS_CFG`, so a change the
    player made from RetroArch's own Quick Menu (which lands in the same
    file, because `_write_broker_cfg` forces `global_core_options`) survives
    the next launch, whatever core it belongs to. A key in `broker_owned`
    that this platform does not pin is dropped, so another platform's pin
    (the CDTV `puae_model`) never leaks into this launch. A seed key gets its
    default only while it is absent; a key named in `options` always takes
    the pinned value, even over a seed or a player's value for the same key.

    Args:
        options: A platform's hard-pinned `core_options`; always applied.
        seeds: A platform's `core_option_seeds`; applied only for a key
            currently absent from `CORE_OPTIONS_CFG`.
        broker_owned: Keys some platform pins (`_PINNED_KEYS`); dropped from
            the file unless `options` pins them for this launch.
        fresh: Ignore `CORE_OPTIONS_CFG` entirely, so the result is only the
            seeds and the pins; every other key falls back to the core's own
            default. Set by a reset.

    Returns:
        The full option map to pass to `_write_core_options`.
    """
    existing = {} if fresh else _read_core_options()
    resolved = {key: value for key, value in existing.items() if key not in broker_owned}
    for key, default in seeds.items():
        resolved.setdefault(key, default)
    resolved.update(options)
    return resolved


def _write_core_options(options: dict[str, str]) -> Path:
    """Write the per-launch core options file a platform's `core_options` pins into.

    Written unconditionally, even when `options` is empty: `_write_broker_cfg`
    forces `game_specific_options` off for every platform, so RetroArch
    expects `CORE_OPTIONS_CFG` to exist on every launch. The file is written
    through a temp file.

    Args:
        options: Core option key to the value it is pinned to, both exactly
            as the core's own `retro_variable` names and values.

    Returns:
        The path of the written file, `CORE_OPTIONS_CFG`.
    """
    RA_DATA_DIR.mkdir(parents=True, exist_ok=True)
    cfg = "".join(f'{key} = "{value}"\n' for key, value in options.items())
    tmp = CORE_OPTIONS_CFG.with_suffix(".tmp")
    tmp.write_text(cfg)
    os.replace(tmp, CORE_OPTIONS_CFG)
    return CORE_OPTIONS_CFG


def _pin_core_options(info: Mapping[str, Any]) -> Path:
    """Write a launch profile's pinned and seeded core options, as every launch does.

    Every other key already in `CORE_OPTIONS_CFG` is kept, except the
    broker-owned `_PINNED_KEYS` this profile does not pin; see
    `_resolve_core_options`.

    When `CORE_OPTIONS_RESET_MARKER` exists, the room asked for a reset: the
    current file is moved to `CORE_OPTIONS_BACKUP` (replacing an older one) and
    the new file holds only this profile's seeds and pins. A backup that cannot
    be written is logged and the reset goes ahead anyway, so the player still
    gets the defaults. The marker is removed after the attempt whatever
    happened, so a failed launch never resets again on every later one. The
    reset is applied here and not when it is requested because RetroArch
    rewrites `CORE_OPTIONS_CFG` itself when the running core unloads
    (`global_core_options`). Nothing but `CORE_OPTIONS_CFG` is touched: not
    the user's `retroarch.cfg`, `BROKER_CFG`, overrides, remaps or shaders.

    Args:
        info: The launch profile, read for `core_options` and `core_option_seeds`.

    Returns:
        The path of the written file, `CORE_OPTIONS_CFG`.
    """
    options = info.get("core_options", {})
    seeds = info.get("core_option_seeds", {})
    if not CORE_OPTIONS_RESET_MARKER.exists():
        return _write_core_options(_resolve_core_options(options, seeds, _PINNED_KEYS))
    try:
        try:
            os.replace(CORE_OPTIONS_CFG, CORE_OPTIONS_BACKUP)
        except FileNotFoundError:
            pass
        except OSError as exc:
            log.error(
                "retroarch: could not back up %s to %s before the reset: %s",
                CORE_OPTIONS_CFG,
                CORE_OPTIONS_BACKUP,
                exc,
            )
        path = _write_core_options(_resolve_core_options(options, seeds, _PINNED_KEYS, fresh=True))
        log.info("retroarch: core options reset to defaults (backup at %s)", CORE_OPTIONS_BACKUP)
        return path
    finally:
        try:
            CORE_OPTIONS_RESET_MARKER.unlink(missing_ok=True)
        except OSError as exc:
            log.error("retroarch: could not remove %s: %s", CORE_OPTIONS_RESET_MARKER, exc)


def _write_broker_cfg(login: Optional[RetroAchievementsLogin] = None) -> Path:
    """Write the minimal per-launch config, applied *on top of* the user's config.

    The stdin interface, the system dir, the broker save dirs and how saves
    are sorted inside them, the joypad driver the streamed pads need, the
    stream pacing keys unless `RETROARCH_STREAM_PACING=0`, and the player's
    RetroAchievements login (plus `cheevos_enable` and
    `cheevos_hardcore_mode_enable` when a login is pinned); nothing else.
    Save thumbnails are off: the frame RomM files beside a state comes from
    the broker's own capture, and the framebuffer grab RetroArch would do
    instead deadlocks GPU-rendered cores.
    The Qt desktop menu is off, since its settings dialog segfaults RetroArch
    1.22.2 at launch and the streamed session never shows it.
    The broker data directories are created first, and the file is written
    owner-only through a temp file, since it can hold a login token.

    Args:
        login: The controlling player's RetroAchievements login, or None to
            pin the credentials empty.

    Returns:
        The path of the written config, `BROKER_CFG`.
    """
    RA_DATA_DIR.mkdir(parents=True, exist_ok=True)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    SAVE_DIR.mkdir(parents=True, exist_ok=True)
    cfg = (
        'stdin_cmd_enable = "true"\n'
        # Stated, so the firmware and core assets the broker drops in SYSTEM_DIR
        # are what this run's cores look for. Nothing on the command line names
        # it, and an --appendconfig key outranks the user's own config.
        f'system_directory = "{SYSTEM_DIR}"\n'
        # RetroArch looks up the launched core's info among the cores in
        # libretro_directory, reading .info files from libretro_info_path. The
        # broker puts both in CORES_DIR; either key elsewhere leaves the core
        # without its info, and GET_STATUS then segfaults RetroArch (1.22.2).
        f'libretro_directory = "{CORES_DIR}"\n'
        f'libretro_info_path = "{CORES_DIR}"\n'
        f'savestate_directory = "{STATE_DIR}"\n'
        f'savefile_directory = "{SAVE_DIR}"\n'
        # RetroArch's shipped defaults, stated so a user config cannot move
        # them: SRAM loads from saves/<library_name>/<content>.srm and states
        # from states/<library_name>/, where every archive already holds them
        # and where an imported .srm is placed.
        'sort_savefiles_enable = "true"\n'
        'sort_savestates_enable = "true"\n'
        'sort_savefiles_by_content_enable = "false"\n'
        'sort_savestates_by_content_enable = "false"\n'
        'savefiles_in_content_dir = "false"\n'
        'savestates_in_content_dir = "false"\n'
        'savestate_auto_save = "false"\n'
        'savestate_auto_load = "false"\n'
        'savestate_auto_index = "false"\n'
        'savestate_thumbnail_enable = "false"\n'
        # The stdin QUIT must exit immediately, not arm a "press again"
        # confirmation.
        'confirm_quit = "false"\n'
        'quit_press_twice = "false"\n'
        # A clean quit otherwise writes the merged config, this file's keys
        # included, over the user's retroarch.cfg.
        'config_save_on_exit = "false"\n'
        # The streamed session never uses the Qt desktop menu, and in
        # RetroArch 1.22.2 Qt6 builds this key alone starts the Qt UI, whose
        # settings dialog segfaults on launch.
        'desktop_menu_enable = "false"\n'
        # The room can open the menu, so its entries that write the user's
        # config or overrides, or swap or end the session's game, are hidden.
        'menu_show_configurations = "false"\n'
        'quick_menu_show_save_core_overrides = "false"\n'
        'quick_menu_show_save_game_overrides = "false"\n'
        'quick_menu_show_save_content_dir_overrides = "false"\n'
        'quick_menu_show_close_content = "false"\n'
        'menu_show_load_content = "false"\n'
        'menu_show_load_disc = "false"\n'
        'menu_show_dump_disc = "false"\n'
        'menu_show_restart_retroarch = "false"\n'
        'menu_show_quit_retroarch = "false"\n'
        # Each of these starts something else in place of the session's game:
        # Load Core unloads it, and the tabs list other games to launch.
        'menu_show_load_core = "false"\n'
        'content_show_history = "false"\n'
        'content_show_playlists = "false"\n'
        'content_show_explore = "false"\n'
        # Settings pages that would undo the above: Configuration re-enables
        # config_save_on_exit, Directory and Saving move the states away, and
        # User Interface holds these visibility toggles.
        'settings_show_configuration = "false"\n'
        'settings_show_directory = "false"\n'
        'settings_show_saving = "false"\n'
        'settings_show_user_interface = "false"\n'
        # Writes that outlive the session: a favourite is a launch entry the
        # next host could start, and the Online Updater and Download a Core
        # overwrite the cores every later session loads.
        'quick_menu_show_add_to_favorites = "false"\n'
        'content_show_favorites = "false"\n'
        'menu_show_online_updater = "false"\n'
        'menu_show_core_updater = "false"\n'
        # core_options_path alone is not enough: RetroArch prefers a
        # pre-existing per-game or per-core options file over it unless
        # game_specific_options is off and global_core_options is on. All
        # three are stated so a stale options file on disk cannot silently
        # shadow a platform's pinned options.
        f'core_options_path = "{CORE_OPTIONS_CFG}"\n'
        'global_core_options = "true"\n'
        'game_specific_options = "false"\n'
    )
    if JOYPAD_DRIVER:
        cfg += f'input_joypad_driver = "{JOYPAD_DRIVER}"\n'
    # Unlike the combo below, not only into a gap: the user's vsync is the bug.
    if STREAM_PACING:
        cfg += STREAM_PACING_KEYS
    # Only into a gap: an appended key outranks the user's own combo.
    if MENU_COMBO and _user_setting("input_menu_toggle_gamepad_combo") in (None, "", "0"):
        cfg += f'input_menu_toggle_gamepad_combo = "{MENU_COMBO}"\n'
    cfg += _ra_credential_lines(login)
    write_private_file(BROKER_CFG, cfg.encode(), 0o600)
    return BROKER_CFG


RA_CREDENTIAL_LINE = re.compile(
    rb"^\s*(?:cheevos_username|cheevos_password|cheevos_token"
    rb"|cheevos_enable|cheevos_hardcore_mode_enable)\s*="
)
"""A config line managed for a RetroAchievements login, whatever its spacing or value."""


def _ra_credential_lines(login: Optional[RetroAchievementsLogin]) -> str:
    """The RetroAchievements lines `broker.cfg` carries for this launch.

    The three credential keys are always emitted, empty when RomM sent no
    login so any credentials left in the user's `retroarch.cfg` are outranked.
    When a login is present, `cheevos_enable` and
    `cheevos_hardcore_mode_enable` are also emitted according to
    `RA_FORCE_ENABLED` and `RA_PIN_HARDCORE`. When `login` is None, those
    toggle keys are omitted so the user's own `retroarch.cfg` settings stay
    untouched. Both credential values passed `RA_CREDENTIAL_RE` at the API
    boundary.

    Args:
        login: The login to pin, or None for none.

    Returns:
        The config lines, each ending in a newline.
    """
    username, token = (login.username, login.token) if login is not None else ("", "")
    lines = [
        f'cheevos_username = "{username}"\n',
        f'cheevos_token = "{token}"\n',
        'cheevos_password = ""\n',
    ]
    if login is not None:
        if RA_FORCE_ENABLED:
            lines.append('cheevos_enable = "true"\n')
        if RA_PIN_HARDCORE is not None:
            hardcore = "true" if RA_PIN_HARDCORE else "false"
            lines.append(f'cheevos_hardcore_mode_enable = "{hardcore}"\n')
    return "".join(lines)


def _blank_ra_login() -> None:
    """Rewrite `BROKER_CFG` with empty RetroAchievements credentials, if it pins any.

    Any broker-pinned `cheevos_enable` and `cheevos_hardcore_mode_enable` lines
    are removed along with the credentials so the user's own `retroarch.cfg`
    toggles stay untouched. Every other line is kept as it is, so a RetroArch
    still reading the file sees the same session config. A missing file, or one
    whose RetroAchievements lines are already blank, is left alone. A temp file
    a killed write left behind is removed too, since it can hold a token. Never
    raises: a failure is logged with the path only, never a value.
    """
    remove_stale_temp(BROKER_CFG)
    try:
        data = BROKER_CFG.read_bytes()
    except FileNotFoundError:
        return
    except OSError as exc:
        log.warning("ra login: could not read %s to clear it: %s", BROKER_CFG, exc)
        return
    lines = data.splitlines(keepends=True)
    kept = [line for line in lines if not RA_CREDENTIAL_LINE.match(line)]
    if kept and not kept[-1].endswith(b"\n"):
        kept[-1] += b"\n"
    blanked = b"".join(kept) + _ra_credential_lines(None).encode()
    if blanked == data:
        return
    try:
        write_private_file(BROKER_CFG, blanked, 0o600)
    except OSError as exc:
        log.warning("ra login: could not clear %s: %s", BROKER_CFG, exc)
        return
    log.info("ra login: cleared the pinned login from %s", BROKER_CFG)


def _state_suffix(slot: int) -> str:
    """The slot suffix RetroArch appends to a state's content basename.

    Args:
        slot: The slot number; negative means the auto slot.

    Returns:
        `.state` for slot 0, `.state<n>` for slot n, `.state.auto` for the
        auto slot.
    """
    if slot < 0:
        return ".state.auto"
    return ".state" if slot == 0 else f".state{slot}"


def _state_name(base: str, slot: int) -> str:
    """RetroArch's state filename for a slot.

    Args:
        base: The content basename the state is named after.
        slot: The slot number; negative means the auto slot.

    Returns:
        `base.state` for slot 0, `base.state<n>` for slot n, and
        `base.state.auto` for the auto slot.
    """
    return base + _state_suffix(slot)


_STATE_SUFFIX_RE = re.compile(r"\.state(?:\d{1,2}|\.auto)?", re.ASCII)
"""The state suffix RetroArch writes: `.state`, `.state<n>` (up to two digits) or `.state.auto`.

`_is_state_name` matches it with `fullmatch` from the end of the base, so
nothing may follow it, not even a newline.
"""


def _is_state_name(filename: str, base: str) -> bool:
    """Whether `filename` is a state RetroArch would write for `base`, in any slot.

    Which slot does not matter: RomM keeps the library, so a stored state
    carries whatever slot it was captured in and this broker files it into its
    own. What does matter is the basename, since that is what says the state
    belongs to the content currently loaded.

    Args:
        filename: The bare filename a pushed state arrived under.
        base: The content basename of the loaded game.

    Returns:
        True when the name is a plain filename made of `base` and one whole
        state suffix.
    """
    return (
        "/" not in filename
        and filename.startswith(base)
        and _STATE_SUFFIX_RE.fullmatch(filename, len(base)) is not None
    )


def _state_snapshot(dir_path: Path, base: str) -> dict[Path, tuple[int, float]]:
    """Snapshot the state files of one content basename.

    Recursive because RetroArch sorts every core's states into its own
    subdir, `states/<library_name>/` (`states/dolphin-emu/` for dolphin),
    where a flat lookup would never see the write.

    Args:
        dir_path: The savestate directory to walk.
        base: The content basename whose states to collect.

    Returns:
        Path to `(size, mtime)` for every file under `dir_path` whose name
        starts with `base.state`; empty when the directory is missing.
    """
    if not dir_path.is_dir():
        return {}
    prefix = f"{base}.state"
    snap: dict[Path, tuple[int, float]] = {}
    try:
        for p in dir_path.rglob("*"):
            if not p.is_file() or not p.name.startswith(prefix):
                continue
            try:
                st = p.stat()
            except OSError as exc:
                # A miss here must not blank the rest of the walk: that would
                # make _stable_file_wait read every other file in this snapshot
                # as freshly created, not just the one that failed to stat.
                log.warning(
                    "retroarch: could not stat %s while snapshotting state files, leaving it out: %s", p, exc
                )
                continue
            snap[p] = (st.st_size, st.st_mtime)
    except OSError as exc:
        log.warning("retroarch: could not walk %s while snapshotting state files: %s", dir_path, exc)
    return snap


def _wait_for_any_state_write(
    before: dict[Path, tuple[int, float]], dir_path: Path, base: str, timeout: float
) -> bool:
    """Poll until any of `base`'s state files changes since `before`, then let it settle.

    Any slot counts, unlike `_wait_for_state_file`: the question is only
    whether a save got through at all, not where it landed.

    Args:
        before: The `_state_snapshot` taken before the save was sent.
        dir_path: The savestate directory to watch.
        base: The content basename of the loaded game.
        timeout: Seconds to keep polling.

    Returns:
        True once a change was seen, after it held still for half a second
        or the timeout ran out; False when nothing changed in time.
    """
    STABLE = 0.5
    POLL = 0.1
    deadline = time.monotonic() + timeout
    last: Optional[dict[Path, tuple[int, float]]] = None
    since = 0.0
    while time.monotonic() < deadline:
        cur = _state_snapshot(dir_path, base)
        if cur != before:
            if cur != last:
                last, since = cur, time.monotonic()
            elif time.monotonic() - since >= STABLE:
                return True
        time.sleep(POLL)
    return last is not None


@contextlib.contextmanager
def _undo_state_writes(dir_path: Path, base: str) -> Iterator[None]:
    """Put `base`'s state files back the way they were once the block ends.

    For a save that is only asked a question. The exit dump ships every state
    file that changed in the session, so a save left in place would reach
    RomM as a state the player never made. Each file is restored with its
    bytes and timestamps, and one the block created is deleted.

    Args:
        dir_path: The savestate directory.
        base: The content basename of the loaded game.

    Yields:
        Nothing; the files are copied aside before and restored after.

    Raises:
        OSError: When a file cannot be copied aside, before the block runs.
    """
    before = _state_snapshot(dir_path, base)
    with tempfile.TemporaryDirectory(prefix="retroarch-state-undo-") as tmp:
        kept: dict[Path, tuple[Path, int, int]] = {}
        for i, path in enumerate(before):
            # Stamped before the copy, whose read can move the access time.
            st = path.stat()
            copy = Path(tmp) / str(i)
            shutil.copyfile(path, copy)
            kept[path] = (copy, st.st_atime_ns, st.st_mtime_ns)
        try:
            yield
        finally:
            # Every kept file goes back, not only the ones a snapshot sees
            # change: states are usually one fixed size, so a rewrite inside
            # a coarse mtime tick snapshots the same as the original.
            for path, (copy, atime, mtime) in kept.items():
                try:
                    shutil.copyfile(copy, path)
                    os.utime(path, ns=(atime, mtime))
                except OSError as exc:
                    log.error("retroarch: could not undo the check save over %s: %s", path, exc)
            for path in _state_snapshot(dir_path, base):
                if path in kept:
                    continue
                try:
                    path.unlink()
                except OSError as exc:
                    log.error("retroarch: could not remove the check save %s: %s", path, exc)


def _stable_file_wait(
    before: dict[Path, tuple[int, float]], dir_path: Path, base: str, target_name: str, deadline: float
) -> Optional[int]:
    """Poll until `target_name` is rewritten and holds a stable, non-empty size.

    A write is confirmed by a changed mtime since `before` followed by a
    non-zero size holding steady. Zero bytes never counts as stable: a file RetroArch created but
    stalled on before writing anything would otherwise pass as complete.

    Args:
        before: The `_state_snapshot` taken before the write was triggered.
        dir_path: The savestate directory to watch.
        base: The content basename of the loaded game.
        target_name: The exact filename to watch for.
        deadline: A `time.monotonic()` value to stop polling at.

    Returns:
        The file's final size once it has changed since `before`, is
        non-empty, and has held that size for half a second; None once
        `deadline` passes first.
    """
    STABLE = 0.5
    POLL = 0.1
    last_size: Optional[int] = None
    stable_since: Optional[float] = None
    seen_change = False
    while time.monotonic() < deadline:
        after = _state_snapshot(dir_path, base)
        targets = [p for p in after if p.name == target_name]
        if not targets:
            time.sleep(POLL)
            continue
        cur_path = max(targets, key=lambda p: after[p][1])
        cur = after[cur_path]
        prev = before.get(cur_path)
        if not seen_change and (prev is None or prev[1] != cur[1]):
            seen_change = True
        if not seen_change:
            time.sleep(POLL)
            continue
        if last_size is None or cur[0] != last_size:
            last_size = cur[0]
            stable_since = time.monotonic()
        elif last_size > 0 and time.monotonic() - stable_since >= STABLE:
            return last_size
        time.sleep(POLL)
    return None


def _wait_for_state_file(
    before: dict[Path, tuple[int, float]], dir_path: Path, base: str, slot: int, timeout: float
) -> bool:
    """Poll until `slot`'s state file is rewritten and its size is stable and non-empty.

    That is the only reliable confirmation a save-state landed. The name has
    to match `slot` exactly: accepting any state file would let a save that
    landed on the wrong slot pass as a save of the requested one.

    Args:
        before: The `_state_snapshot` taken before the save was sent.
        dir_path: The savestate directory to watch.
        base: The content basename of the loaded game.
        slot: The slot whose file has to change.
        timeout: Seconds to keep polling.

    Returns:
        True once the slot's file has changed since `before`, is non-empty,
        and held a stable size for half a second; False on timeout, with a
        warning that names any other state files that changed instead.
    """
    target_name = _state_name(base, slot)
    size = _stable_file_wait(before, dir_path, base, target_name, time.monotonic() + timeout)
    if size is not None:
        log.info("retroarch: save state write complete: %s (%d bytes)", target_name, size)
        return True
    stray = sorted(
        p.name
        for p, meta in _state_snapshot(dir_path, base).items()
        if not p.name.endswith(".png") and before.get(p) != meta
    )
    log.warning(
        "retroarch: %s not confirmed on disk within %.1fs%s",
        target_name,
        timeout,
        f"; {', '.join(stray)} changed instead" if stray else "",
    )
    return False


def _newest_state(
    dir_path: Path,
    base: str,
    slot: int,
    *,
    only: Optional[str] = None,
    skip: frozenset[str] = frozenset(),
    include_root: bool = False,
) -> Optional[Path]:
    """Find the most recently written file named for `base` and `slot`.

    Searched recursively, since RetroArch sorts every core's states into
    `states/<library_name>/`; where several copies exist the newest by
    mtime wins.

    Args:
        dir_path: The savestate directory to walk.
        base: The content basename of the loaded game.
        slot: The slot whose file to find.
        only: Restrict the search to `dir_path/only`, when given.
        skip: Drop a match whose first path component under `dir_path` is in
            this set; has no effect when `only` is also given, since every
            match then already sits under `only` itself, never under one of
            the names in `skip`. When `skip` is given and `only` is not, a
            file sitting directly in `dir_path` (no sorted subdirectory at
            all) is also dropped: that bare-root case is `include_root`'s
            alone, so an untested or blocked core's "everywhere except known
            cores' dirs" search can't pick up a legacy default-core root
            state by accident. A plain unscoped call (no `skip`)
            matches a bare-root file.
        include_root: Also match a file sitting directly in `dir_path`,
            non-recursively (ignored without `only`). `sort_savestates_enable`
            was only pinned on 2026-09-18 (451da72); an install or restored
            archive from before that can still have the default core's
            state sitting unsorted at the root, and resume has to keep
            finding it. This never reaches another core's subdirectory,
            which is the whole point of the `only`/`skip` scoping.

    Returns:
        The newest matching file, or None when there is none or the directory
        cannot be read.
    """
    name = _state_name(base, slot)
    root = dir_path / only if only is not None else dir_path
    # `base` is a ROM content basename, not a pattern: bracketed region tags
    # like "[USA]" are near-universal in ROM sets and glob.escape is what
    # keeps a `[U]` character class from swallowing them, the same way a
    # plain `*` or `?` in a title would otherwise silently make the glob
    # match nothing (or the wrong thing) instead of raising.
    pattern = f"{glob.escape(base)}.state*"
    best: Optional[tuple[float, Path]] = None
    try:
        # A missing `root` (an untested core's dir not yet observed, or a
        # default core's dir never written) yields no matches from rglob
        # rather than raising: that is "the slot is empty", not an error.
        for p in root.rglob(pattern):
            if not p.is_file() or p.name != name:
                continue
            rel_parts = p.relative_to(dir_path).parts
            if skip and only is None and len(rel_parts) == 1:
                continue
            if skip and only is None and rel_parts[0] in skip:
                continue
            st = p.stat()
            if best is None or st.st_mtime > best[0]:
                best = (st.st_mtime, p)
        if include_root and root != dir_path:
            for p in dir_path.glob(pattern):
                if not p.is_file() or p.name != name:
                    continue
                st = p.stat()
                if best is None or st.st_mtime > best[0]:
                    best = (st.st_mtime, p)
    except OSError as exc:
        # Every caller treats None as "slot is empty"; log so a directory
        # that failed to read doesn't pass for a game that was never saved.
        log.warning("retroarch: could not search %s for %s's state: %s", root, name, exc)
        return None
    return best[1] if best is not None else None


def _backdate_atime(path: Path) -> Optional[float]:
    """Stamp `path`'s access time behind its own mtime and return what was written.

    Under `relatime`, the mount default, the kernel refreshes an access time
    only while it still sits at or behind the file's mtime. A state loaded
    twice in one session would already carry an atime past its mtime by the
    second load, and that read would leave no trace, so the stamp goes back
    behind the mtime before every load.

    Args:
        path: The state file about to be loaded.

    Returns:
        The access time stamped on, or None when it could not be read or set.
    """
    try:
        st = path.stat()
        marker = st.st_mtime - _ATIME_BACKDATE
        os.utime(path, (marker, st.st_mtime))
    except OSError as exc:
        log.warning("retroarch: could not backdate the access time of the state %s: %s", path, exc)
        return None
    return marker


class AtimeProbeError(RuntimeError):
    """The access-time probe could not be run, so the mount's behaviour is unknown."""


def _atime_tracked(dir_path: Path) -> bool:
    """Tell whether reading a file in `dir_path` moves its access time.

    A `noatime` mount records nothing, and on one of those the read a load
    makes is invisible: without this every load would be reported as failed.
    Measured on a scratch file, because the probe's own read is the thing
    being measured and making it against the state would spend the backdated
    marker the load itself needs.

    A probe that cannot run raises rather than answering False: "this mount
    keeps no access times" is the one verdict that lets a load pass on its
    echo alone, and a probe file that could not be written or removed has
    proven nothing about the mount.

    Args:
        dir_path: The directory the state file lives in.

    Returns:
        True only when the probe's read demonstrably moved the access time.

    Raises:
        AtimeProbeError: When the probe file itself could not be written,
            stamped, read or removed.
    """
    probe = dir_path / f".atime-probe.{os.getpid()}.{secrets.token_hex(4)}"
    try:
        probe.write_bytes(b"probe")
        st = probe.stat()
        marker = st.st_mtime - _ATIME_BACKDATE
        os.utime(probe, (marker, st.st_mtime))
        with probe.open("rb") as fh:
            fh.read(1)
        moved = probe.stat().st_atime > marker
    except OSError as exc:
        log.warning("retroarch: could not probe access-time tracking in %s: %s", dir_path, exc)
        raise AtimeProbeError(f"access-time probe failed in {dir_path}: {exc}") from exc
    finally:
        try:
            probe.unlink(missing_ok=True)
        except OSError as exc:
            log.warning("retroarch: could not remove the access-time probe %s: %s", probe, exc)
    return moved


def _state_identity(path: Path) -> Optional[tuple[int, float]]:
    """The inode and mtime that say a state file is still the same file.

    Args:
        path: The state file to fingerprint.

    Returns:
        `(st_ino, st_mtime)`, or None when the file cannot be stat'd.
    """
    try:
        st = path.stat()
    except OSError as exc:
        log.warning("retroarch: could not fingerprint the state %s: %s", path, exc)
        return None
    return (st.st_ino, st.st_mtime)


def _wait_for_state_read(
    path: Path,
    marker: float,
    deadline: float,
    identity: Optional[tuple[int, float]] = None,
    tainted_until: Callable[[], float] = lambda: float("-inf"),
) -> Optional[bool]:
    """Poll until `path`'s access time moves past `marker`, or `deadline` passes.

    A libretro load only reads the state, it writes nothing back, so the
    access time is the whole of the on-disk trace and any other reader of the
    same file satisfies it too. `identity` closes the one impostor this file
    can name on its own: a state replaced under the load (a pushed state
    landing through `state_target`) is a new inode whose fresh access time
    would otherwise read as a confirmation. Readers that leave the file
    itself alone are indistinguishable here and are ruled out by the caller,
    which knows who was handed the path: `tainted_until` names a window, as of
    the moment it is called, inside which some other reader touched the file.
    An access-time move seen inside that window taints this call for good,
    not just until the window closes: under `relatime` a second, genuine
    read by the load does not move the access time again once the handout's
    read has already pushed it past the mtime, so there is no later move left
    to wait for. A tainted call reports `None` rather than `False`, so the
    caller can tell "genuinely never read" apart from "read, but only where it
    couldn't be trusted" and retry the latter with a fresh marker instead of
    reporting the load failed outright.

    Args:
        path: The state file whose access time was backdated to `marker`.
        marker: The access time stamped on before the load command was sent.
        deadline: A `time.monotonic()` value to give up at.
        identity: The `_state_identity` taken with `marker`, or None to skip
            the check.
        tainted_until: Called on each poll; an access-time move seen while
            `time.monotonic()` is before its return value taints the rest of
            this call. Defaults to a window that is always closed.

    Returns:
        True once the access time has moved past `marker` on the same file,
        untainted; False on timeout with no move at all, or if the file went
        away or was replaced; None when the only move seen was tainted by a
        handout, meaning the load needs a fresh marker to be confirmable.
    """
    POLL = 0.1
    tainted = False
    while time.monotonic() < deadline:
        try:
            st = path.stat()
        except OSError as exc:
            log.warning(
                "retroarch: state %s went away while waiting for the load to read it: %s", path, exc
            )
            return False
        if identity is not None and (st.st_ino, st.st_mtime) != identity:
            log.warning(
                "retroarch: state %s was replaced while the load was in flight, its access time "
                "no longer says anything about that load",
                path,
            )
            return False
        if st.st_atime > marker:
            if tainted:
                pass
            elif time.monotonic() >= tainted_until():
                return True
            else:
                log.warning(
                    "retroarch: state %s was read while a state-file handout was in flight, not "
                    "trusting that access time for this load",
                    path,
                )
                tainted = True
        time.sleep(POLL)
    if tainted:
        log.error(
            "retroarch: state %s was only read during a state-file handout, the load needs a "
            "fresh attempt to be confirmed",
            path,
        )
        return None
    return False


def _m3u_entries(playlist: Path) -> list[Path]:
    """Disc paths a .m3u lists, in playlist order, resolved absolute.

    Entry order is the order RetroArch assigns disc indices in, so the list
    index is the number of `DISK_NEXT` presses from the first disc.

    Args:
        playlist: The .m3u file to read.

    Returns:
        The listed discs, resolved relative to the playlist's directory, with
        blank lines and `#` comments skipped; empty when the file is unreadable.
    """
    try:
        text = playlist.read_text(errors="replace")
    except OSError as exc:
        log.warning("retroarch: could not read playlist %s: %s", playlist, exc)
        return []
    entries: list[Path] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        entries.append((playlist.parent / line).resolve())
    return entries


def _m3u_index_for_path(playlist: Path, target: Path) -> Optional[int]:
    """Disc index `target` occupies in `playlist`, or None if unlisted.

    A playlist booted from the ROM cache lists its copies, while a swap names
    the disc under `ROM_ROOT`, so both sides are compared as library paths.

    Args:
        playlist: The .m3u file the session booted.
        target: The disc image to look for.

    Returns:
        The zero-based index of `target` among the playlist's entries, or None.
    """
    wanted = rom_cache.logical(target.resolve())
    for index, entry in enumerate(_m3u_entries(playlist)):
        if rom_cache.logical(entry) == wanted:
            return index
    return None


def _archive_member_names(archive: Path) -> Optional[list[str]]:
    """The member paths of a ROM archive RetroArch opens itself.

    Args:
        archive: A `.zip` or `.7z` file.

    Returns:
        Its member paths, or None when it cannot be listed.
    """
    try:
        return extraction_cache.list_members(archive, ARCHIVE_LIST_TIMEOUT, "retroarch")
    except RuntimeError as exc:
        log.warning("retroarch: could not list archive %s: %s", archive.name, exc)
        return None


def _untested_core_takes(path: Path, profile: Mapping[str, Any]) -> bool:
    """Whether an untested or blocked core can boot a single-file ROM.

    A file with one of the profile's extensions boots as is. A `.zip` or `.7z`
    boots when the core lets RetroArch extract it and a member carries one of
    those extensions, since RetroArch then hands the core that member.

    Args:
        path: The ROM file.
        profile: The resolved profile.

    Returns:
        True when the core can boot it; a refusal is logged.
    """
    ext = path.suffix.lower()
    extensions = profile["extensions"]
    if ext in extensions:
        return True
    if ext not in RA_ARCHIVE_EXTS:
        log.warning(
            "retroarch: %s is not among core %s's extensions %s", path.name, profile["core"], extensions
        )
        return False
    return _archive_holds_content(path, profile)


def _archive_holds_content(path: Path, profile: Mapping[str, Any]) -> bool:
    """Whether the profile's core can boot a `.zip` or `.7z` RetroArch extracts.

    Args:
        path: The archive.
        profile: The resolved profile.

    Returns:
        True when the core lets RetroArch extract it and a member carries one
        of the profile's extensions; a refusal is logged.
    """
    extensions = profile["extensions"]
    info = retroarch_cores.catalog().cores.get(profile["core"])
    if info is None or info.block_extract:
        log.warning("retroarch: core %s takes no archive, refusing %s", profile["core"], path.name)
        return False
    members = _archive_member_names(path)
    if members is None:
        return False
    if any(PurePosixPath(m).suffix.lower() in extensions for m in members):
        return True
    log.warning(
        "retroarch: %s holds nothing among core %s's extensions %s", path.name, profile["core"], extensions
    )
    return False


def _is_msu1_companion(stem: str, name: str) -> bool:
    """Whether `name` is MSU-1 data Snes9x opens for a ROM named `stem`: `<stem>.msu` or `<stem>-N.pcm`.

    Matched case-insensitively on the extension, since an archive made on
    Windows may carry `.MSU` or `.PCM`.

    Args:
        stem: The ROM's file name without its extension.
        name: A file name, without its folders.

    Returns:
        True for the ROM's `.msu` data file or one of its `-<track>.pcm` tracks.
    """
    if not name.startswith(stem):
        return False
    rest = name[len(stem):]
    return rest.lower() == ".msu" or _MSU1_TRACK_RE.fullmatch(rest) is not None


def _holds_msu1(archive: Path) -> bool:
    """Whether an archive holds the one ROM with MSU-1 data beside it that `_stage_msu1` boots.

    Judged from the member list, so an archive `_stage_msu1` would reject is
    never extracted, on this launch or any later one.

    Args:
        archive: A `.zip` or `.7z`.

    Returns:
        True when exactly one visible ROM, at the top or one folder down as
        `base.ROM_SEARCH_GLOBS` searches, has MSU-1 data beside it; False
        otherwise, or when the archive cannot be listed.
    """
    members = [PurePosixPath(m.replace("\\", "/")) for m in _archive_member_names(archive) or []]
    roms = [
        p
        for p in members
        if p.suffix.lower() in _MSU1_ROM_EXTS
        and len(p.parts) <= 2
        and not has_hidden_part(p)
        and any(q.parent == p.parent and _is_msu1_companion(p.stem, q.name) for q in members)
    ]
    if len(roms) != 1 and any(p.suffix.lower() in (".msu", ".pcm") for p in members):
        log.warning(
            "retroarch: booting %s without its MSU-1 data: want one ROM with MSU-1 data beside it, found %s",
            archive.name,
            ", ".join(sorted(str(p) for p in roms)) or "none",
        )
    return len(roms) == 1


def _msu1_companions(rom: Path) -> list[Path]:
    """The files Snes9x opens beside `rom` for MSU-1: `<stem>.msu` and `<stem>-N.pcm`.

    Args:
        rom: The ROM file.

    Returns:
        The companions in `rom`'s folder, empty when it has none.
    """
    return [
        sibling
        for sibling in rom.parent.iterdir()
        if sibling != rom and _is_msu1_companion(rom.stem, sibling.name) and sibling.is_file()
    ]


def _msu1_rom(folder: Path) -> Optional[Path]:
    """The ROM to boot out of an MSU-1 extraction: the one top-level ROM with companions.

    Args:
        folder: The extraction, after `_stage_msu1` moved the game to its top.

    Returns:
        The ROM, or None when no top-level ROM, or more than one, has MSU-1 data beside it.
    """
    try:
        roms = [
            f for f in folder.iterdir()
            if f.suffix.lower() in _MSU1_ROM_EXTS and f.is_file() and _msu1_companions(f)
        ]
    except OSError as exc:
        log.warning("retroarch: could not read the MSU-1 extraction %s: %s", folder, exc)
        return None
    return roms[0] if len(roms) == 1 else None


def _stage_msu1(archive: Path, staged: Path, scratch: Path, emulator: Emulator, kept_bytes: int) -> None:
    """Extract an MSU-1 archive and name the game after the archive, at the extraction's top.

    RetroArch names the `.srm` and states after the content path it was
    given, so the zip's own stem is what every save this game already has is
    called. Booting the member under its own name would orphan them. The ROM
    and its companions are moved to `<archive stem>.sfc`, `.msu` and `-N.pcm`
    together, since Snes9x finds the companions by the ROM's stem.

    Args:
        archive: The zipped game.
        staged: The scratch folder the extraction goes into.
        scratch: The scratch folder holding `staged`; unused.
        emulator: The launching emulator; unused.
        kept_bytes: The extraction's budgeted size; unused.

    Raises:
        RuntimeError: When the extraction fails, or holds no ROM, or several,
            with MSU-1 data beside it.
    """
    extraction_cache.extract_archive(archive, staged, MSU1_EXTRACT_TIMEOUT, owner="retroarch")
    roms = [
        f
        for f in search_rom_folder(staged, logger=log)
        if f.suffix.lower() in _MSU1_ROM_EXTS and f.is_file() and _msu1_companions(f)
    ]
    if len(roms) != 1:
        names = ", ".join(sorted(f.name for f in roms)) or "none"
        raise RuntimeError(f"want one ROM with MSU-1 data beside it, found {names}")
    rom = roms[0]
    for member in [*_msu1_companions(rom), rom]:
        member.replace(staged / f"{archive.stem}{member.name[len(rom.stem):].lower()}")


MSU1_EXTRACT_TIMEOUT = 1800.0
"""Seconds `7z` gets to extract an MSU-1 archive, which can run to most of a gigabyte."""

_MSU1_CACHE = extraction_cache.ExtractionCache(
    name="retroarch msu1",
    cache_dir=lambda: MSU1_CACHE_DIR,
    enabled=lambda: settings.RETROARCH_MSU1_CACHE_ENABLED,
    max_gb=lambda: MSU1_CACHE_MAX_GB,
    find_boot_target=_msu1_rom,
    stage=_stage_msu1,
    extract_timeout=lambda: MSU1_EXTRACT_TIMEOUT,
    missing_target_error="held no ROM with MSU-1 data beside it",
)
"""Extracts zipped MSU-1 games into MSU1_CACHE_DIR, one folder per archive, reused on every later launch."""


def sweep_stale_extractions() -> None:
    """Remove MSU-1 extraction scratch dirs orphaned by a crashed broker process.

    Call once at broker startup, so the space is reclaimed before the first
    launch rather than only when the next extraction happens to run.
    """
    try:
        _MSU1_CACHE.sweep_stale_extractions()
    except (RuntimeError, OSError) as exc:
        log.warning("retroarch msu1 cache: startup scratch sweep skipped: %s", exc)


def _pick_rom_file(candidates: Iterable[Path], base: Path, extensions: tuple[str, ...]) -> Optional[Path]:
    """Choose the file to boot out of a ROM folder's candidates.

    Args:
        candidates: The paths found under `base`.
        base: The ROM folder the candidates came from.
        extensions: The platform's extensions, in preference order.

    Returns:
        The resolved path of the best candidate, or None if nothing qualifies.
    """
    ranked = _ranked_rom_files(candidates, base, extensions)
    return ranked[0] if ranked else None


def _ranked_rom_files(candidates: Iterable[Path], base: Path, extensions: tuple[str, ...]) -> list[Path]:
    """The bootable files among a ROM folder's candidates, best first.

    Hidden files, unsupported extensions, non-files and anything resolving
    outside `ROM_ROOT` are dropped, as are repeats of one resolved file. The
    rest are ranked so that the game beats its add-ons, the lowest disc number
    wins, then the extension preference, then the shallowest path, then the
    name.

    Args:
        candidates: The paths found under `base`.
        base: The ROM folder the candidates came from.
        extensions: The extensions to keep, in preference order.

    Returns:
        The resolved paths of the qualifying candidates, best first.
    """
    ranked = []
    for p in candidates:
        ext = p.suffix.lower()
        if ext not in extensions:
            continue
        try:
            rel = p.relative_to(base)
            if has_hidden_part(rel) or not p.is_file():
                continue
            real = p.resolve()
        except (OSError, ValueError) as exc:
            log.debug("retroarch: skipping candidate %s, could not resolve it: %s", p, exc)
            continue
        if not real.is_relative_to(ROM_ROOT):
            continue
        is_addon = 1 if ADDON_RE.search(str(rel)) else 0
        ranked.append(
            (
                is_addon,
                disc_number(rel),
                extensions.index(ext),
                len(rel.parts),
                p.name.lower(),
                real,
            )
        )
    seen: set[Path] = set()
    ordered = []
    for entry in sorted(ranked):
        if entry[5] not in seen:
            seen.add(entry[5])
            ordered.append(entry[5])
    return ordered


def _pick_folder_archive(candidates: list[Path], base: Path, profile: Mapping[str, Any]) -> Optional[Path]:
    """Choose a ROM folder's lone archive when nothing in it has a platform extension.

    Most platforms list neither `.zip` nor `.7z`, yet RetroArch extracts both
    itself, so a folder holding only an archive still boots. Several archives
    are refused rather than guessed between.

    Args:
        candidates: The paths found under `base`.
        base: The ROM folder the candidates came from.
        profile: The resolved profile.

    Returns:
        The resolved path of the one archive whose members the core takes, or
        None when there is no archive, more than one, or the core can't boot it.
    """
    archives = _ranked_rom_files(candidates, base, RA_ARCHIVE_EXTS)
    if not archives:
        return None
    if len(archives) > 1:
        log.warning(
            "retroarch: %s holds %d archives and nothing else to boot, refusing to guess: %s",
            base.name,
            len(archives),
            ", ".join(sorted(a.name for a in archives)),
        )
        return None
    archive = archives[0]
    return archive if _archive_holds_content(archive, profile) else None


def _find_reply(buf: bytes, prefixes: tuple[str, ...]) -> Optional[tuple[str, int]]:
    """Find the first reply line in `buf` beginning with one of `prefixes`.

    Matching is anchored to the start of a line: an unanchored search lets the
    basename inside a `GET_STATUS PLAYING <core>,<basename>` line answer a wait
    for `OK` or `NO`. The offset is counted in bytes rather than decoded
    characters, because the caller slices a byte buffer with it and a non-ASCII
    basename would otherwise leave half a line behind and corrupt every reply
    after it.

    Args:
        buf: The bytes read off RetroArch's stdout and not yet consumed.
        prefixes: Reply prefixes the caller is waiting for.

    Returns:
        The matched line and the number of bytes to drop from the front of
        `buf` to consume it, or None when no line matches. A match with no
        newline after it consumes the whole buffer, since the bare echoes of
        the `*_SLOT` commands and `GET_STATUS CONTENTLESS` are not
        newline-terminated.
    """
    start = 0
    while True:
        newline = buf.find(b"\n", start)
        end = len(buf) if newline == -1 else newline
        line = buf[start:end].decode("utf-8", errors="replace")
        if line.startswith(prefixes):
            return line, len(buf) if newline == -1 else newline + 1
        if newline == -1:
            return None
        start = newline + 1


_SRM_NAME_RE = re.compile(r"[^/]+\.srm", re.IGNORECASE | re.ASCII)
"""An imported save's name: any `<name>.srm`, in any case. The name itself is replaced."""
_STATE_LEAF_RE = re.compile(f".+{_STATE_SUFFIX_RE.pattern}", re.IGNORECASE | re.ASCII)
"""A RetroArch state's name in any slot; a state is pushed after activate, not imported as a save.

Built from `_STATE_SUFFIX_RE` so the two never disagree on the slot grammar.
Unlike that one, it ignores case.
"""
_UNCONVERTED_SAVE_SUFFIXES: frozenset[str] = frozenset({".sav", ".rtc", ".nv", ".eep", ".mpk"})
"""Other save-file suffixes cores write, not placed until each core's name for them is verified.

A `.sav` is the one exception, where the core reads it as its `.srm` (`sav_is_srm`).
"""
_SRM_EXPECTED = "one non-empty <name>.srm, the core's SRAM"
"""The save shape RetroArch takes, in words, for a refusal's `expected`."""
_SRM_OR_SAV_NAME_RE = re.compile(r"[^/]+\.(?:srm|sav)", re.IGNORECASE | re.ASCII)
"""`_SRM_NAME_RE` where the core reads a `.sav` as its `.srm` (`sav_is_srm`)."""
_SRM_OR_SAV_EXPECTED = "one non-empty <name>.srm or <name>.sav, the core's SRAM"
"""`_SRM_EXPECTED` where the core reads a `.sav` as its `.srm`."""


_SAV_CONTAINERS: tuple[tuple[int, bytes, str], ...] = (
    (0, b"NocashGbaBackupMediaSavDataFile\x1a", "no$gba save container"),
    (4, b"SharkPortSave", "SharkPort or Xploder save container"),
    (0, b"ADVSAVEG", "GameShark Advance save container"),
    (0, b"ARDS000000000001", "Action Replay DS save container"),
)
"""Headers of `.sav` files that wrap a save rather than hold it: offset, bytes, and the name to refuse with.

RetroArch copies the file into the core's SRAM byte for byte (only its own
`#RZIPv` compression is unwrapped first), and none of the `sav_is_srm` cores
parses these, so a wrapped save would load as garbage. A trailer after the raw
save, such as an RTC block or DeSmuME's footer, is not listed: RetroArch cuts
the file to the core's SRAM size, so that save still loads.
"""
_SAV_SNIFF_BYTES = max(offset + len(magic) for offset, magic, _ in _SAV_CONTAINERS)
"""How much of a `.sav` the container check reads."""


def _sav_container(member: imports.ImportMember) -> Optional[str]:
    """Name the container format a `.sav` member is wrapped in, if any.

    Args:
        member: A `.sav` save member, read while its archive is open.

    Returns:
        The format's name from `_SAV_CONTAINERS`, or None for a raw save.

    Raises:
        imports.MemberReadError: When the member's data cannot be read.
    """
    head = member.head(_SAV_SNIFF_BYTES)
    for offset, magic, name in _SAV_CONTAINERS:
        if head[offset : offset + len(magic)] == magic:
            return name
    return None


def _sav_is_srm(info: Optional[Mapping[str, Any]]) -> bool:
    """Whether the profile's core reads a device's `.sav` as its `.srm`.

    Args:
        info: The resolved profile, or None for an unmapped platform.

    Returns:
        True only where the table sets `sav_is_srm`; an untested core never does.
    """
    return info is not None and info.get("sav_is_srm") is True


_LAYOUT_WII = "wii"
"""`_layout`'s answer for the Dolphin core on the Wii: an emulated NAND tree."""
_LAYOUT_3DS = "3ds"
"""`_layout`'s answer for the Azahar core: an emulated SD card and NAND."""
_WII_NAND = "saves/dolphin-emu/User/Wii"
"""Where the Dolphin core keeps its emulated Wii NAND, relative to `RA_DATA_DIR`."""
_WII_WRAPPERS: tuple[tuple[str, ...], ...] = (("saves", "dolphin-emu", "User", "Wii"), ("Wii",))
"""The leading folders a Wii NAND path may arrive under, longest first; a bare path has none."""
_WII_PROTECTED = (
    f"{_WII_NAND}/title/00000001/*",
    f"{_WII_NAND}/title/????????/????????/content/*",
)
"""Wii destinations no import may write: system titles, and every title's installed content.

`sys` and `ticket` need no glob, as the platform's save subtrees leave them
out. `check_plan` matches these with `fnmatch`, whose `*` also crosses `/`.
"""
_N3DS_ROOT = "saves/Azahar/Azahar"
"""Where the Azahar core keeps its data, relative to `RA_DATA_DIR`.

`sort_savefiles_enable` (pinned in `_write_broker_cfg`) redirects RetroArch's
GET_SAVE_DIRECTORY answer to `saves/Azahar/`, the dir sorted by the core's
`library_name`; Azahar then creates and uses its own `Azahar/` folder under
whatever directory it is handed, landing one level deeper still.
"""
_N3DS_ROOT_PARTS = tuple(_N3DS_ROOT.split("/"))
"""`_N3DS_ROOT` split on `/`.

Lets `_place_n3ds` strip exactly as many leading components as the root
has, however many that is.
"""
_N3DS_SHAPES = (
    "saves/Azahar/Azahar/sdmc/Nintendo 3DS/<id0>/<id1>/title/<high>/<low>/...",
    "saves/Azahar/Azahar/sdmc/Nintendo 3DS/<id0>/<id1>/extdata/<high>/<low>/...",
    "saves/Azahar/Azahar/nand/data/<id0>/...",
)
"""The save shapes a 3DS session advertises: a member is placed exactly as it is named."""
_N3DS_EXPECTED = "a 3DS save, " + " or ".join(_N3DS_SHAPES)
"""What a refused 3DS save is told to look like."""
_N3DS_UNVERIFIED = (
    "3DS saves are placed only as they sit in Azahar's folders, and only inside "
    "sdmc/Nintendo 3DS or nand/data; anything else is not placed until the core's layout is verified"
)
"""Why a 3DS member outside the two places a save lives is left unplaced."""
_N3DS_ID = re.compile(r"[0-9A-Fa-f]{32}", re.ASCII)
"""An id0 or id1: a 128-bit hash in hex, the name of the folders under `Nintendo 3DS` and `nand/data`."""
_N3DS_HEX8 = re.compile(r"[0-9A-Fa-f]{8}", re.ASCII)
"""Half of a 3DS title id: eight hex digits."""
_N3DS_ID_GLOB = "?" * 32
"""`_N3DS_ID` as an `fnmatch` pattern. Each `?` also matches a `/`, so a glob can match more than an id."""
_N3DS_PROTECTED = (
    f"{_N3DS_ROOT}/nand/data/{_N3DS_ID_GLOB}/sysdata/*",
    f"{_N3DS_ROOT}/sdmc/Nintendo 3DS/{_N3DS_ID_GLOB}/{_N3DS_ID_GLOB}/title/????????/????????/content/*",
)
"""3DS destinations no import may write: the NAND's system save data, and every title's installed content."""


def _layout(platform: Optional[str], info: Optional[Mapping[str, Any]] = None) -> Optional[str]:
    """Tell which folder layout, if any, the loaded platform's core keeps its saves in.

    Args:
        platform: The slug from the activate payload, or None.
        info: The resolved profile, when the caller already has one; defaults
            to the platform's own entry.

    Returns:
        `_LAYOUT_WII` for the Dolphin core on the Wii, `_LAYOUT_3DS` for the
        Azahar core, else None. GameCube runs the Dolphin core too, but keeps
        GCI files whose layout is not verified, so it has none.
    """
    info = info if info is not None else _platform_info(platform)
    if info is None:
        return None
    if info["core"] == "azahar":
        return _LAYOUT_3DS
    if info["core"] == "dolphin" and (platform or "").lower() == "wii":
        return _LAYOUT_WII
    return None


def _srm_dir(
    platform: Optional[str], info: Optional[Mapping[str, Any]] = None
) -> Union[str, imports.ImportRefusal]:
    """Where an imported `.srm` lands on this platform, or why it lands nowhere.

    The one answer both `Retroarch.import_spec` and `Retroarch.place_import`
    read, so discovery never offers a `.srm` that placement then refuses.
    Only a core with `save_ram` set in the platform table loads a `.srm`.
    The PPSSPP core keeps SAVEDATA folders, the Dolphin core a Wii NAND and
    GameCube GCI folders, and the Azahar core its SD card and NAND folders;
    each of those, and an unmapped platform, gets a reason of its own.

    Args:
        platform: The slug from the activate payload, or None.
        info: The resolved profile, when the caller already has one; defaults
            to the platform's own entry.

    Returns:
        The core's `library_name`, which names the sorted save dir, or the
        refusal a `.srm` gets here, with its `member` left unset.
    """
    info = info if info is not None else _platform_info(platform)
    if info is None:
        return imports.ImportRefusal(
            "destination_unresolvable", None, None, detail=f"RetroArch has no core for platform {platform!r}"
        )
    if info["core"] == "ppsspp":
        return imports.ImportRefusal(
            "destination_unresolvable",
            None,
            "a PSP SAVEDATA folder, launched on ppsspp",
            detail="the PPSSPP core keeps saves as SAVEDATA folders, not a .srm",
            suggest_emulator="ppsspp",
        )
    layout = _layout(platform, info)
    if layout == _LAYOUT_WII:
        return imports.ImportRefusal(
            "unrecognised_layout",
            None,
            wii_nand.NAND_EXPECTED,
            detail="the dolphin core keeps Wii saves as NAND title folders, not a .srm",
        )
    if layout == _LAYOUT_3DS:
        return imports.ImportRefusal(
            "unrecognised_layout",
            None,
            _N3DS_EXPECTED,
            detail="the azahar core keeps 3DS saves in its own SD and NAND folders, not a .srm",
        )
    if info["core"] == "dolphin":
        return imports.ImportRefusal(
            "shape_unverified",
            None,
            None,
            detail=(
                "the dolphin core keeps GameCube saves as GCI files in its own folders, "
                "which imports do not place yet"
            ),
        )
    if info["save_ram"] is False:
        return imports.ImportRefusal(
            "destination_unresolvable",
            None,
            None,
            detail=(
                f"the {info['core']} core does not load a .srm on {platform}; "
                "it keeps its save in a file of its own, or has none"
            ),
        )
    # None is an untested core: nothing proves it reads a .srm, but one it
    # ignores is harmless, so it is placed with a warning.
    return info["library_name"]


def _n3ds_kind(rest: tuple[str, ...]) -> Optional[str]:
    """Classify a path below `saves/Azahar/Azahar/` as one of the places a 3DS save lives.

    Both id levels have to be a 32-digit hex hash and a title id's halves
    eight digits each. `_N3DS_PROTECTED`'s globs cover every path this
    accepts, and more, because an `fnmatch` `?` or `*` also matches a `/`.

    Args:
        rest: The member's components below `saves/Azahar/Azahar`.

    Returns:
        `title` or `extdata` for a file under `sdmc/Nintendo 3DS/<id0>/<id1>/`,
        `nand` for one under `nand/data/<id0>/`, or None for anything else.
    """
    if rest[:2] == ("sdmc", "Nintendo 3DS"):
        if (
            len(rest) > 7
            and all(_N3DS_ID.fullmatch(p) for p in rest[2:4])
            and rest[4] in ("title", "extdata")
            and all(_N3DS_HEX8.fullmatch(p) for p in rest[5:7])
        ):
            return rest[4]
        return None
    if rest[:2] == ("nand", "data") and len(rest) > 3 and _N3DS_ID.fullmatch(rest[2]):
        return "nand"
    return None


def _place_n3ds(
    member: imports.ImportMember, session: imports.SessionIdentity
) -> Union[imports.Placement, imports.ImportRefusal]:
    """Place one file of a 3DS save exactly where the Azahar core keeps it.

    A member has to arrive under `saves/Azahar/Azahar/` and then under the SD card's
    `title` or `extdata` folders or the NAND's `data`; the ids are copied,
    never rewritten, so a copy from real hardware whose id0 and id1 differ
    from this Azahar's is placed under names the core never reads. A title
    save is held strictly to the session's title id. Extdata and NAND data
    are shared between titles and carry no such check. System save data and
    installed content are placed as named, for the plan check to refuse.

    Args:
        member: The member.
        session: The session's identity.

    Returns:
        The placement, or a `shape_unverified` refusal for any other layout,
        or an identity refusal for another title.
    """
    parts = member.parts
    root = _N3DS_ROOT_PARTS
    rest = parts[len(root):] if parts[:len(root)] == root else ()
    kind = _n3ds_kind(rest)
    if kind is None:
        return imports.ImportRefusal(
            "shape_unverified", member.name, _N3DS_EXPECTED, detail=_N3DS_UNVERIFIED
        )
    if kind == "title":
        refusal = imports.check_member_identity(
            member,
            imports.NORMALISERS["hex16"](rest[5] + rest[6]),
            session,
            family="hex16",
            policy="strict",
            expected=_N3DS_EXPECTED,
        )
        if refusal is not None:
            return refusal
    dest = imports.build_dest(_N3DS_ROOT, (), rest, member=member, expected=_N3DS_EXPECTED)
    if isinstance(dest, imports.ImportRefusal):
        return dest
    return imports.Placement(member, dest)


def _place_srm(
    member: imports.ImportMember, lib: str, rom_file: Optional[Path], *, sav: bool
) -> Union[imports.Placement, imports.ImportRefusal]:
    """Place one `.srm` where the core loads SRAM for the booted content.

    RetroArch names SRAM after the content it loaded, so the member's own
    stem is replaced with the booted file's; for a playlist boot that is the
    playlist's stem. With `sav`, a `.sav` is placed the same way, renamed to
    the `.srm` and left byte for byte as it came, unless its header shows a
    container (`_SAV_CONTAINERS`) rather than a raw save.

    Args:
        member: The save member, already past the kind gate.
        lib: The core's `library_name`, which names the sorted save dir.
        rom_file: The booted file, or None when the launch named none.
        sav: Whether the core reads a `.sav` as its `.srm` (`sav_is_srm`).

    Returns:
        The placement at `saves/<lib>/<rom_file.stem>.srm`, or a refusal.
    """
    expected = _SRM_OR_SAV_EXPECTED if sav else _SRM_EXPECTED
    if rom_file is None:
        return imports.ImportRefusal(
            "destination_unresolvable",
            member.name,
            expected,
            detail="no rom file to name the save after",
        )
    stem = rom_file.stem
    if len(member.parts) != 1:
        return imports.ImportRefusal(
            "unrecognised_layout", member.name, expected, detail="expected a single file"
        )
    leaf = member.parts[0]
    if _STATE_LEAF_RE.fullmatch(leaf):
        return imports.ImportRefusal(
            "unrecognised_layout",
            member.name,
            expected,
            detail="a RetroArch state, which is PUT to /api/session/state-file after activate",
        )
    suffix = PurePosixPath(leaf).suffix.lower()
    if suffix in _UNCONVERTED_SAVE_SUFFIXES and not (sav and suffix == ".sav"):
        return imports.ImportRefusal(
            "needs_conversion",
            member.name,
            expected,
            detail=(
                f"{suffix} files are not placed until each core's name for them is verified; "
                "send the core's .srm"
            ),
        )
    if suffix == ".sav":
        container = _sav_container(member)
        if container is not None:
            return imports.ImportRefusal(
                "needs_conversion",
                member.name,
                expected,
                detail=f"a {container}, not a raw save; export a raw .sav from it and send that",
            )

    def rename(name: str) -> str:
        """Name the save for the booted content.

        Args:
            name: The member's file name, which is discarded.

        Returns:
            `<rom_file.stem>.srm`.
        """
        return f"{stem}.srm"

    dest = imports.place_single_file(
        member,
        subtree=f"{SAVE_DIR.name}/{lib}",
        pattern=_SRM_OR_SAV_NAME_RE if sav else _SRM_NAME_RE,
        rename=rename,
        expected=expected,
        nonempty=True,
        # A state name is refused above, with the route it belongs on.
        refuse_libretro_states=False,
    )
    if isinstance(dest, imports.ImportRefusal):
        return dest
    if PurePosixPath(leaf).stem != stem or suffix == ".sav":
        log.info("retroarch: import %s placed as %s, named for the loaded content", member.name, dest)
    return imports.Placement(member, dest)


def _old_library_name(identity: Mapping[str, Any], platform: str, stem: str) -> Optional[str]:
    """The sorted-dir name the archive's core saved under.

    Args:
        identity: The archive manifest's `session`.
        platform: The platform slug.
        stem: The content stem the `.srm` is named after.

    Returns:
        The manifest's `library_name`; else the old core's, from the bundled
        table and catalog only (a refresh must not change where an old save is
        looked for); else the dir of the only `saves/*/<stem>.srm`; else None.
    """
    lib = safe_dir_name(identity.get("library_name"))
    if lib is not None:
        return lib
    try:
        profile = retroarch_cores.resolve_profile(
            PLATFORMS,
            platform,
            identity.get("core"),
            experimental=True,
            catalog=retroarch_cores.load_bundled_catalog(),
            tiers=retroarch_cores.TIERS,
        )
        return profile["library_name"]
    except retroarch_cores.CoreRejectedError:
        pass
    candidates = [p.parent.name for p in SAVE_DIR.glob(f"*/{glob.escape(stem)}.srm") if p.is_file()]
    if len(candidates) == 1:
        return candidates[0]
    if candidates:
        log.info("retroarch: no .srm carried: several candidates %s", sorted(candidates))
    return None


def _sorted_dir_mtimes() -> dict[Path, float]:
    """Map every file one level under a `saves/` or `states/` subdirectory to its mtime.

    Returns:
        The files RetroArch's sorted save and state dirs hold now; unreadable
        entries are left out.
    """
    found: dict[Path, float] = {}
    for parent in (SAVE_DIR, STATE_DIR):
        try:
            children = [c for c in parent.iterdir() if c.is_dir()]
        except OSError:
            continue
        for child in children:
            try:
                files = list(child.iterdir())
            except OSError:
                continue
            for f in files:
                try:
                    if f.is_file():
                        found[f] = f.stat().st_mtime
                except OSError:
                    continue
    return found


class Retroarch(Emulator):
    """RetroArch driven over its stdin command interface.

    One launcher for every platform in `PLATFORMS`: `platform` is set from the
    activate payload before `launch`, and picks the core, the ROM extensions and
    the save scope. Saves, loads and quit go over stdin; replies come back on a
    stdout pipe drained by a reader thread, and saves are confirmed on disk.

    Declared imports take one `.srm` save per archive, renamed to the booted
    content's stem and placed in `saves/<library_name>/`, where the core
    loads SRAM. Only a platform whose core loads a `.srm` (`save_ram` in
    `PLATFORMS`) takes one, and where the core reads a device's `.sav` the
    same way (`sav_is_srm`), a `.sav` is placed as the `.srm`. The Wii and
    3DS platforms take the files of their core's own tree instead, a NAND
    title folder or a path in Azahar's SD card and NAND, and GameCube and
    every other platform whose core keeps its saves elsewhere take nothing.
    States are never imported; they are pushed after activate.

    Attributes:
        name: Registry key, `retroarch`.
        display_name: Shown as "RetroArch".
        rom_cacheable: Whether, with the ROM cache enabled, launch boots a local
            copy of the ROM; off for the arcade cores that load romsets from beside it.
        save_root: `RA_DATA_DIR`, the broker-managed data root.
        log_path: `RA_LOG_PATH`, where RetroArch's stderr goes.
        supports_states: Whether the loaded platform's core can save states.
        state_subtrees: `states`, where savestates land.
        supports_disc_swap: On; discs are swapped through the virtual tray.
        supports_game_swap: On; the state swap only applies on a core that saves states.
        supports_menu: On; the Quick Menu is toggled over stdin.
        supports_settings_reset: On; a reset is applied to `CORE_OPTIONS_CFG`
            at the next launch.
        state_slot: `STATE_SLOT`, the one slot the broker works in.
        state_dir: `STATE_DIR`, the broker-managed savestate directory.
        clears_stale_saves: On; activate empties the platform's save subtrees.
        term_timeout: Seconds `QUIT` gets before SIGTERM, from
            `RETROARCH_STOP_WAIT` (default 15).
        platform: The RomM platform slug, set before launch.
    """

    name = "retroarch"
    """Registry key for the RetroArch launcher."""
    display_name = "RetroArch"
    """Name the UI shows for RetroArch."""
    save_root = RA_DATA_DIR
    """The broker-managed data root; saves and states live under it."""
    state_subtrees = ("states",)
    """Savestates live under `states`, whichever subtrees the platform scopes the dump to."""
    log_path = RA_LOG_PATH
    """Where RetroArch's stderr is appended."""
    supports_disc_swap = True
    """Discs are swapped through RetroArch's virtual tray."""
    supports_game_swap = True
    """A game can be swapped out in the room, on every core that saves states."""
    supports_menu = True
    """The Quick Menu is toggled over stdin with `MENU_TOGGLE`."""
    supports_settings_reset = True
    """Core options are reset by `CORE_OPTIONS_RESET_MARKER` at the next launch."""
    state_slot = STATE_SLOT
    """The one slot the broker works in."""
    state_dir = STATE_DIR
    """The broker-managed savestate directory."""
    clears_stale_saves = True
    """`clear_working_slot` empties every save subtree before a restore."""
    term_timeout = float(os.environ.get("RETROARCH_STOP_WAIT", "15"))
    """Seconds the graceful exit gets before SIGTERM, from `RETROARCH_STOP_WAIT` (default 15).

    `QUIT` walks a graceful core teardown; give it room before SIGTERM.
    """

    def __init__(self) -> None:
        """Set up the reply buffer, reader thread slot and tray tracking for a session."""
        super().__init__()
        self.platform: Optional[str] = None
        """The RomM platform slug, set from the activate payload's `rom.platform` before launch."""
        self._rom_base: str = ""
        """The loaded content's basename, which RetroArch names its state and SRAM files after."""
        self._slot_homed = False
        """Whether the current slot has been parked on `STATE_SLOT` since launch."""
        self._playing_monotonic: Optional[float] = None
        """`time.monotonic()` when `_track_first_playing` first saw PLAYING; None until then.

        Anchors `_wait_for_first_save_settle`. Reset to None on every launch.
        """
        self._launch_seq = 0
        """Launch generation, bumped on every launch and stop so stale background waits bail out."""
        self._resume_settle = RESUME_LOAD_SETTLE
        """Seconds between PLAYING and a deferred resume load; set from the platform table at launch."""
        self._state_confirm_wait = STATE_CONFIRM_WAIT
        """Seconds a save gets to land on disk; set from the platform table at launch."""
        self._stdout_buf = bytearray()
        """Replies read off RetroArch's stdout and not yet consumed."""
        self._stdout_lock = threading.Lock()
        """Guards `_stdout_buf` between the reader thread and the callers waiting on replies."""
        self._reply_lock = threading.Lock()
        """Serializes command/reply exchanges.

        Replies carry no request id, so two threads waiting at once would each
        be free to consume the other's line.
        """
        self._reader: Optional[threading.Thread] = None
        """The thread draining RetroArch's stdout into `_stdout_buf`."""
        self._playlist: Optional[Path] = None
        """The playlist this session booted, or None when the content was not an .m3u."""
        self._disc_index: int = 0
        """Where the tray currently sits.

        RetroArch has no way to read the mounted disc back, so the broker
        remembers what it did and steps relative to that.
        """
        self._ra_login: Optional[RetroAchievementsLogin] = None
        """The login `apply_ra_login` handed over, held only until `launch` writes it to `broker.cfg`."""
        self._disc_lock = threading.Lock()
        """Serializes `swap_disc`, `save_state` and one resume load attempt.

        All three act on the live process after polling for PLAYING: a
        `LOAD_STATE` landing inside a tray-settle window, or a `SAVE_STATE`
        landing inside a resume's settle window, is the collision. The waiters
        differ: a swap fails fast, a save queues. The resume's retry loop holds
        this only for an attempt at a time, never across the gaps between them.
        """
        self._state_handout_at: float = float("-inf")
        """`time.monotonic()` of the last time the state-file GET route read the file.

        Set by `note_state_handout`. `load_state`'s confirmation watches the
        same access time that read moves, so a handout landing mid-load reads
        as a false confirmation unless the wait knows to discount it.
        """
        self.core_pick: Optional[arcade_cores.CorePick] = None
        """The per-ROM core pick activate made, for `boot_context`; None when it made none."""
        self._resolved: Optional[tuple[Optional[str], Optional[str], retroarch_cores.Profile]] = None
        """The (platform, core) the profile was resolved for, and the profile; see `_profile`."""
        self._observed_lib: Optional[str] = None
        """An untested core's `library_name` as confirmed on disk.

        Unlike `_seeded_lib`, this is never overridden once set: it came from
        watching RetroArch actually write the dir, not from a guess.
        """
        self._seeded_lib: Optional[str] = None
        """An untested core's `library_name` as recorded in a restored archive's manifest.

        Only a seed, not a confirmation: `adopt_archive_identity` sets this,
        but `_observe_library_name` keeps running and its result overrides it
        (the manifest only seeds the name; observation may still correct it).
        """
        self._launch_wall: float = 0.0
        """`time.time()` set right before the launch spawn; anchors `_observe_library_name`."""
        self._prelaunch_mtimes: dict[Path, float] = {}
        """Every sorted-dir file's mtime just before the launch spawn.

        `_observe_library_name` skips a file still at its recorded mtime: the
        restore and the save carry stamp old mtimes, so an untouched file
        proves nothing about where RetroArch writes.
        """
        self._broker_written_states: set[Path] = set()
        """Paths this session's broker wrote itself: a mid-session state push or an import placement.

        `_observe_library_name` excludes these: a file the broker itself put
        there cannot be evidence of where RetroArch writes, and would
        otherwise falsely confirm whatever dir the push happened to target.
        """

    @property
    def save_subtrees(self) -> tuple[str, ...]:
        """Per-platform dump scope.

        Cores whose savefile dir is also their app-data dir (dolphin) narrow
        the archive to real save files.

        Returns:
            The platform's `save_subtrees`, or `("states", "saves")` by default.
        """
        info = self._profile()
        scoped = info.get("save_subtrees") if info else None
        return scoped or ("states", "saves")

    def _experimental(self) -> bool:
        """Whether a blocked core may run: RomM's flag or `RETROARCH_EXPERIMENTAL_CORES`.

        Returns:
            True when either is on.
        """
        return self.experimental_cores or settings.RETROARCH_EXPERIMENTAL_CORES

    def _profile(self) -> Optional[retroarch_cores.Profile]:
        """The profile for the current platform and core, resolved once per pair.

        Callers that only set `platform` (import-spec, most tests) get the
        default profile. `select_core` is where a bad core raises; here an
        unmapped platform with no core is None.

        Returns:
            The profile, or None when the platform is unset or unmapped.
        """
        key = ((self.platform or "").lower() or None, self.core)
        if self._resolved is not None and self._resolved[:2] == key:
            return self._resolved[2]
        if key[0] is None or (key[0] not in PLATFORMS and self.core is None):
            return None
        profile = retroarch_cores.resolve_profile(
            PLATFORMS,
            key[0],
            self.core,
            experimental=self._experimental(),
            catalog=retroarch_cores.catalog(),
            tiers=retroarch_cores.TIERS,
        )
        self._resolved = (key[0], key[1], profile)
        return profile

    def select_core(self) -> None:
        """Resolve the platform's profile now, and warn about an untested or blocked core.

        Raises:
            CoreRejectedError: For a core that is not offered, or blocked without the opt-in.
        """
        self._resolved = None
        self._observed_lib = None
        self._seeded_lib = None
        profile = self._profile()
        if profile is None:
            return
        tier = profile["tier"]
        if tier == "untested":
            log.warning(
                "retroarch: core %s on %s is untested; saves, states and imports may not work. "
                "Report how it works: %s",
                profile["core"],
                self.platform,
                retroarch_cores.REPORT_URL,
            )
        elif tier == "blocked":
            reason = retroarch_cores.TIERS[profile["core"]].reason
            log.error(
                "retroarch: core %s on %s is known broken (%s) and runs only because experimental "
                "cores are on. Report how it works: %s",
                profile["core"],
                self.platform,
                reason,
                retroarch_cores.REPORT_URL,
            )

    def library_name(self) -> Optional[str]:
        """The sorted-dir name in effect: observed, then seeded, then the profile's.

        An observed name (confirmed on disk) always wins. Absent that, a
        manifest seed from `adopt_archive_identity` is used until observation
        either confirms it or replaces it with something else.

        Returns:
            The name, or None when unmapped.
        """
        profile = self._profile()
        if profile is None:
            return None
        return self._observed_lib or self._seeded_lib or profile["library_name"]

    def core_identity(self) -> dict[str, Any]:
        """The tier and library name, for the manifest and the activate response.

        Returns:
            `core_tier` and `library_name`, or nothing when unmapped.
        """
        profile = self._profile()
        if profile is None:
            return {}
        return {"core_tier": profile["tier"], "library_name": self.library_name()}

    def state_library(self, path: Path) -> Optional[str]:
        """The sorted dir `path` sits in, which can differ from `library_name`.

        An unconfirmed core's state sits where RetroArch put it, not where the
        catalog guessed; a legacy state at the unsorted root is the default core's.

        Args:
            path: The state file the state GET is serving.

        Returns:
            The file's first dir under `STATE_DIR`, else `library_name()`.
        """
        parts = path.relative_to(STATE_DIR).parts
        return parts[0] if len(parts) > 1 else self.library_name()

    def _known_libs(self) -> frozenset[str]:
        """Sorted-dir names that belong to cores other than the running one.

        Returns:
            Every library_name in the platform table (defaults and alternates)
            and every catalog corename, minus the running core's own.
        """
        profile = self._profile()
        own = {profile["library_name"]} if profile else set()
        names = {info["library_name"] for info in PLATFORMS.values()}
        names |= {
            alt["library_name"]
            for info in PLATFORMS.values()
            for alt in info.get("alternates", {}).values()
        }
        names |= {info.corename for info in retroarch_cores.catalog().cores.values()}
        return frozenset(names - own)

    def _state_scope(self) -> tuple[Optional[str], frozenset[str], bool]:
        """Where this core's states may be looked up.

        Returns:
            (`only`, `skip`, `include_root`) for `_newest_state`. The default
            core looks in its own dir plus a legacy unsorted state sitting at
            the root; a vetted core looks in its own dir only; an
            untested or blocked core whose dir is confirmed by observation
            looks in its own dir only; otherwise everywhere except other known
            cores' dirs. Root inclusion is for the default core alone: the
            unsorted layout predates core overrides, so every root state was
            written by the default core, and handing one to any other core
            would resume a state it cannot read. A manifest seed
            (`_seeded_lib`) does NOT narrow this: narrowing on a seed
            that turns out wrong would hide the real dir, whereas the open
            scope already finds a correct seed's dir on its own.
        """
        profile = self._profile()
        if profile is None:
            return None, frozenset(), False
        if profile["tier"] in ("default", "vetted"):
            return self.library_name(), frozenset(), profile["tier"] == "default"
        if self._observed_lib:
            return self.library_name(), frozenset(), False
        return None, self._known_libs(), False

    def _observe_library_name(self) -> None:
        """Adopt the sorted dir RetroArch actually wrote for an untested core.

        Takes the newest subdirectory of `saves/` or `states/` holding a file
        genuinely written since launch. Called after PLAYING and after each
        confirmed save; a no-op once a name is confirmed (`_observed_lib`
        set), and for default and vetted cores. Keeps running even after a
        manifest seed (`_seeded_lib`) is in place: the manifest only
        seeds the name, and this observer's result, once it has one,
        overrides that seed.

        A candidate file's mtime has to fall in
        `[launch - OBSERVE_WINDOW_BEFORE_SLACK, now + OBSERVE_WINDOW_AFTER_SLACK]`:
        the lower bound is "since launch" from the spec, loosened by
        `OBSERVE_WINDOW_BEFORE_SLACK` for a mount that only tracks mtime to a
        coarse unit; the upper bound discards a clock-skewed or otherwise
        bogus future timestamp, widened by `OBSERVE_WINDOW_AFTER_SLACK` to
        tolerate the share and the broker's clocks disagreeing slightly.
        Files this session's own broker wrote (`_broker_written_states`), and
        files still at their pre-launch mtime (`_prelaunch_mtimes`), are
        skipped outright: they prove nothing about where RetroArch writes.
        """
        profile = self._profile()
        if profile is None or profile["tier"] in ("default", "vetted") or self._observed_lib:
            return
        now = time.time()
        window_start = self._launch_wall - OBSERVE_WINDOW_BEFORE_SLACK
        window_end = now + OBSERVE_WINDOW_AFTER_SLACK
        best: Optional[tuple[float, str]] = None
        for f, mtime in _sorted_dir_mtimes().items():
            if f in self._broker_written_states or self._prelaunch_mtimes.get(f) == mtime:
                continue
            in_window = window_start <= mtime <= window_end
            if in_window and (best is None or mtime > best[0]):
                best = (mtime, f.parent.name)
        if best is None:
            log.info(
                "retroarch: untested core %s: library_name not yet confirmed, using %s",
                profile["core"],
                profile["library_name"],
            )
            return
        self._observed_lib = best[1]
        if best[1] != profile["library_name"]:
            log.warning(
                "retroarch: untested core %s: library_name is %s, not %s",
                profile["core"],
                best[1],
                profile["library_name"],
            )

    def adopt_archive_identity(self, identity: Optional[Mapping[str, Any]]) -> None:
        """Seed the library name from the restored archive's manifest.

        Only a seed: `_observe_library_name` keeps running afterward, and its
        result overrides this one once it has confirmed a real dir.

        Args:
            identity: The restored archive's manifest `session`, or None.
        """
        profile = self._profile()
        if not identity or profile is None or profile["tier"] in ("default", "vetted"):
            return
        raw_lib = identity.get("library_name")
        if identity.get("core") != profile["core"] or not isinstance(raw_lib, str):
            return
        lib = safe_dir_name(raw_lib)
        if lib is None:
            log.warning("retroarch: ignoring manifest library_name %r", raw_lib)
            return
        self._seeded_lib = lib

    def carry_save_across_cores(
        self, identity: Optional[Mapping[str, Any]], rom_file: Optional[Path]
    ) -> None:
        """Carry the battery save from the archive's core's dir into this core's.

        Runs after the archive is restored and before the baseline, so the
        carry, which keeps the file's mtime, does not count as this session's
        write. A default or vetted core's dir is known, so the save moves; an
        untested or blocked core's dir is a guess, so the save is copied and
        the original stays where the old core reads it. An existing target is
        replaced only by a strictly newer source, and kept beside it as
        `.srm.bak`. States are never carried. A carry that fails, or a target
        dir name that is not a single safe path component, is logged and
        skipped; it never fails activate.

        Args:
            identity: The restored archive's manifest `session`, or None.
            rom_file: The file being booted; its stem names the `.srm`.
        """
        profile = self._profile()
        old_core = identity.get("core") if identity else None
        if profile is None or rom_file is None or not old_core or old_core == profile["core"]:
            return
        if not isinstance(old_core, str):
            # The manifest is archive content: a list or dict here would reach
            # the alternates lookup as an unhashable key, and this runs after
            # the working slot was already emptied and restored.
            log.warning(
                "retroarch: no .srm carried: the archive's manifest core is a %s, not a core name",
                type(old_core).__name__,
            )
            return
        if profile["save_ram"] is False:
            log.info("retroarch: no .srm carried: core %s does not read one", profile["core"])
            return
        stem = rom_file.stem
        old_lib = _old_library_name(identity, (self.platform or "").lower(), stem)
        new_lib = self.library_name()
        if old_lib is None or new_lib is None or old_lib == new_lib:
            return
        if safe_dir_name(new_lib) is None:
            # The catalog parse already refuses an unsafe corename; this is the
            # last check before the name is joined into a path the save moves to.
            log.warning("retroarch: no .srm carried: unsafe library_name %r for %s", new_lib, stem)
            return
        source = SAVE_DIR / old_lib / f"{stem}.srm"
        target = SAVE_DIR / new_lib / f"{stem}.srm"
        if not source.is_file():
            log.info("retroarch: no .srm carried: %s has none for %s", old_core, stem)
            return
        try:
            if target.exists():
                if source.stat().st_mtime <= target.stat().st_mtime:
                    log.info("retroarch: no .srm carried: %s is as new as %s", target, source)
                    return
                os.rename(target, target.with_name(f"{target.name}.bak"))
            target.parent.mkdir(parents=True, exist_ok=True)
            # Both keep the mtime.
            if profile["tier"] in ("default", "vetted"):
                os.rename(source, target)
            else:
                shutil.copy2(source, target)
        except OSError as exc:
            # A carry is a convenience on top of the restored archive, which is
            # already on disk untouched; failing activate over it would cost the
            # player the session and gain nothing.
            log.warning("retroarch: no .srm carried from %s to %s: %s", source, target, exc)
            return
        if profile["save_ram"] is None:
            log.warning(
                "retroarch: carried .srm from %s to untested core %s, which may not read it",
                old_core,
                profile["core"],
            )
        else:
            log.info("retroarch: carried .srm from %s to %s", old_core, profile["core"])

    def note_broker_state_write(self, path: Path) -> None:
        """Track `path` so `_observe_library_name` does not mistake it for a core's own write.

        Called for a mid-session state push and for every file a declared
        import places (and its sidecars).

        Args:
            path: The file's absolute path: a pushed state as returned by
                `state_target`, or `save_root` joined with a placement's dest.
        """
        self._broker_written_states.add(path)

    @property
    def supports_states(self) -> bool:
        """Whether the loaded platform's core can save and load states.

        A core that stubs out the libretro serialize calls (jaguar) opts out
        in its platform entry, so the flag has to follow the platform rather
        than the launcher.

        Returns:
            True unless the platform entry sets `savestate` false.
        """
        info = self._profile()
        return True if info is None else bool(info.get("savestate", True))

    def boot_context(self) -> str:
        """Name the set, core and rule when `arcade_cores` picked the core.

        So a romset that will not boot on the core it was routed to (a 0.78-era
        set on `mame`) says which set, which core and why, in the same line.

        Returns:
            ` (set <romset>, core <core>, picked by <rule>)`, or empty when no
            per-ROM pick was made.
        """
        pick = self.core_pick
        if pick is None or pick.romset is None:
            return ""
        return f" (set {pick.romset}, core {self.archive_core() or pick.core}, picked by {pick.rule})"

    def archive_core(self) -> Optional[str]:
        """The libretro core booting the loaded platform, or None when unmapped."""
        info = self._profile()
        return info["core"] if info else None

    @property
    def rom_cacheable(self) -> bool:
        """Whether the ROM cache may boot a local copy for the loaded platform's core.

        The arcade cores load a clone's parent romset and the system's BIOS
        set (`neogeo.zip`) from the folder the game sits in. A cached copy
        holds the game's own zip and nothing beside it, so those cores boot
        from the library.

        Returns:
            False for a core in `_ROMSET_CORE_PREFIXES`, else True, including
            when no platform is loaded yet.
        """
        info = self._profile()
        core = str(info.get("core") or "") if info else ""
        return not core.startswith(_ROMSET_CORE_PREFIXES)

    @property
    def rom_extensions(self) -> tuple[str, ...]:
        """The loaded platform's ROM extensions, or none when no platform is mapped."""
        info = self._profile()
        return info["extensions"] if info else ()

    def resolve_rom_file(self, path: Path) -> Optional[Path]:
        """File the core should boot for `path`.

        A file is taken as is. A folder is searched one level deep and ranked by
        `_pick_rom_file` against the platform's extensions; when that finds
        nothing, a lone archive holding content the core takes is booted.

        Args:
            path: The ROM as RomM delivered it, a file or a folder.

        Returns:
            The file to boot, or None when the platform is unmapped, the path
            is neither file nor folder, or nothing in it qualifies.
        """
        info = self._profile()
        if info is None:
            log.warning(
                "retroarch: no core mapped for platform %r; mapped: %s",
                self.platform,
                ", ".join(sorted(PLATFORMS)),
            )
            return None
        if path.is_file():
            # Defense in depth: api.py already validates path is under
            # ROM_ROOT before calling in, but this checks it independently
            # rather than trusting every future caller to do the same.
            try:
                if not path.resolve().is_relative_to(ROM_ROOT):
                    return None
            except OSError as exc:
                log.debug("retroarch: could not resolve rom candidate %s: %s", path, exc)
                return None
            # A default or vetted core was tested against the platform's own
            # files; an untested one only claims the extensions it shares with
            # the platform, and a file outside them would reach a core that
            # cannot boot it.
            if info["tier"] in ("untested", "blocked") and not _untested_core_takes(path, info):
                return None
            return path
        if not path.is_dir():
            return None
        candidates = search_rom_folder(path, logger=log)
        picked = _pick_rom_file(candidates, path, info["extensions"])
        if picked is None:
            picked = _pick_folder_archive(candidates, path, info)
        return picked

    def _spawn_ra(self, cmd: list[str], env: dict[str, str]) -> None:
        """Spawn with a real stdout pipe (stderr to the log).

        stdout carries the command replies, so it must stay clean. A reader
        thread drains it into `_stdout_buf`. The pid is recorded the way the
        shared `_spawn` records it, so a broker that restarts mid-session can
        still reap the RetroArch it no longer has a handle on.

        Args:
            cmd: The argv to run.
            env: The environment to run it in.

        Raises:
            EmulatorNotInstalledError: When the binary in `cmd` does not exist.
            EmulatorNotRunnableError: When the binary exists but cannot be executed.
        """
        log_fh = None
        try:
            log_fh = open(self.log_path, "ab", buffering=0)
            log_fh.write(
                f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} launch ({' '.join(cmd)}) ===\n".encode()
            )
        except OSError as exc:
            log.warning(
                "could not open %s for %s launch output, discarding it: %s",
                self.log_path,
                self.name,
                exc,
            )
            log_fh = None
        try:
            self._proc = subprocess.Popen(
                cmd,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=log_fh if log_fh else subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            raise_spawn_error(self.name, cmd[0], exc)
            raise
        finally:
            if log_fh:
                log_fh.close()
        _record_pid(self.name, self._proc.pid, cmd)
        self._stdout_buf = bytearray()
        self._reader = threading.Thread(target=self._read_stdout, daemon=True)
        self._reader.start()

    def _read_stdout(self) -> None:
        """Reader thread body: copy RetroArch's stdout into `_stdout_buf` until it closes."""
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        fd = proc.stdout.fileno()
        try:
            while True:
                chunk = os.read(fd, 4096)
                if not chunk:
                    break
                with self._stdout_lock:
                    self._stdout_buf.extend(chunk)
        except (OSError, ValueError) as exc:
            log.debug("retroarch: stdout reader stopped draining (platform=%s): %s", self.platform, exc)

    def _wait_for_reply(self, prefixes: tuple[str, ...], timeout: float) -> Optional[str]:
        """Poll the reply buffer for a line beginning with one of `prefixes`.

        Only `_send` calls this, and only while holding `_reply_lock`, so the
        line consumed here belongs to the command that exchange just sent.

        Args:
            prefixes: Reply prefixes the caller is waiting for.
            timeout: Seconds to keep polling the buffer.

        Returns:
            The matched line, with everything up to and including it dropped
            from the buffer, or None on timeout or if the process dies first.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self.alive():
                return None
            with self._stdout_lock:
                found = _find_reply(bytes(self._stdout_buf), prefixes)
                if found is not None:
                    line, consumed = found
                    del self._stdout_buf[:consumed]
                    return line
            time.sleep(0.05)
        return None

    def _write_cmd(self, cmd: str) -> bool:
        """Write one command line to RetroArch's stdin.

        Args:
            cmd: The command line to send; the newline is added here.

        Returns:
            True once the line is flushed. False when there is no running
            process or the pipe is broken, which the caller has to treat as a
            command that never reached the emulator: nothing but this return
            says a press was dropped.
        """
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            log.warning(
                "retroarch: dropping %r, no running process (platform=%s, rom=%s)",
                cmd, self.platform, self._rom_base,
            )
            return False
        try:
            proc.stdin.write(f"{cmd}\n".encode())
            proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            log.warning(
                "retroarch: could not send %r (platform=%s, rom=%s): %s",
                cmd, self.platform, self._rom_base, exc,
            )
            return False
        return True

    def _send(
        self, cmd: str, wait_prefix: Union[str, tuple[str, ...]], timeout: float = 5.0
    ) -> Optional[str]:
        """Send one command and return the reply it answers with.

        A reply carries nothing naming the command that produced it, so one
        exchange runs at a time and the buffer is emptied before the command
        goes out. Without that, a background `GET_STATUS` poll consumes the
        `OK` or the `LOAD_STATE_SLOT` echo another thread is waiting on, and a
        reply left over from an earlier command answers this one.

        Args:
            cmd: The command line to send; the newline is added here.
            wait_prefix: One reply prefix, or several of which the earliest
                matching line wins.
            timeout: Seconds to wait for the reply.

        Returns:
            The reply line, or None when the command could not be sent or no
            reply arrived in time.
        """
        prefixes = (wait_prefix,) if isinstance(wait_prefix, str) else tuple(wait_prefix)
        with self._reply_lock:
            with self._stdout_lock:
                self._stdout_buf.clear()
            if not self._write_cmd(cmd):
                return None
            return self._wait_for_reply(prefixes, timeout)

    def apply_ra_login(self, login: Optional[RetroAchievementsLogin]) -> None:
        """Hold the player's RetroAchievements login for `launch` to pin in `broker.cfg`.

        Args:
            login: The controlling player's login, or None to pin it empty.
        """
        self._ra_login = login

    @classmethod
    def clear_ra_login(cls) -> None:
        """Blank the RetroAchievements credentials in `broker.cfg`; see `_blank_ra_login`.

        With `config_save_on_exit` pinned off, RetroArch never copies the pin
        into `retroarch.cfg`, its keychain or an override.
        """
        _blank_ra_login()

    def launch(self, rom_path: Path, resume_slot: Optional[int]) -> None:
        """Start RetroArch on `rom_path` with the platform's core.

        Any running session is stopped first. The core is downloaded if
        missing, its assets linked, its fixed-path saves linked into the
        archive, its core options pinned or seeded, and the broker config
        written; then RetroArch starts fullscreen with that config appended.
        A resume is deferred to a background thread that waits for the game
        to be up.

        Args:
            rom_path: The file to boot, as returned by `resolve_rom_file`.
            resume_slot: The slot to load once the game is running, or None.

        Raises:
            RuntimeError: When `platform` has no core mapped.
            EmulatorNotInstalledError: When the RetroArch binary
                (`RETROARCH_BIN`) is not on `PATH`.
        """
        self.stop()
        info = self._profile()
        if info is None:
            raise RuntimeError(
                f"no retroarch core mapped for platform {self.platform!r}; "
                f"mapped: {', '.join(sorted(PLATFORMS))}"
            )
        if info.get("untested"):
            log.warning(
                "retroarch: %s is untested; %s has not been confirmed to boot a real game here",
                self.platform,
                info["core"],
            )
        core = _ensure_core(info["core"], info.get("core_source"))
        _ensure_core_info(info["core"], tier=info["tier"], has_source="core_source" in info)
        _ensure_core_assets(info.get("assets", {}))
        _ensure_save_links(info.get("save_links", {}))
        _pin_core_options(info)
        self._resume_settle = info.get("resume_settle", RESUME_LOAD_SETTLE)
        self._state_confirm_wait = info.get("state_confirm_wait", STATE_CONFIRM_WAIT)
        # The login is on disk from here until a teardown path clears it; the
        # object lets go of it at once, since it outlives the session.
        login, self._ra_login = self._ra_login, None
        cfg_path = _write_broker_cfg(login)

        env = base_launch_env()
        binary = os.environ.get("RETROARCH_BIN", "retroarch")
        # Probed against the PATH the child gets, not the broker's own: the
        # launch env appends /usr/games, where the packaged binary lives.
        launch_path = env.get("PATH")
        if "/" not in binary and shutil.which(binary, path=launch_path) is None:
            log.error("retroarch binary not found in PATH (%s): %s", launch_path, binary)
            raise EmulatorNotInstalledError(self.name, binary)

        rom_path = self._msu1_boot_path(rom_path)
        self._rom_base = rom_path.stem
        # A fresh process starts on whatever slot the config left it on.
        self._slot_homed = False
        self._launch_seq += 1
        seq = self._launch_seq
        self._playlist = rom_path if rom_path.suffix.lower() == ".m3u" else None
        self._disc_index = 0

        cmd = [
            binary,
            "-L",
            str(core),
            # --config, so the file the cores and system directories were read
            # out of is the one this run loads; --appendconfig still outranks it.
            "--config",
            str(RA_CONFIG_PATH),
            "--appendconfig",
            str(cfg_path),
            "--fullscreen",
            str(rom_path),
        ]
        log.info(
            "launching retroarch (core=%s, rom=%s, resume_slot=%s)",
            core.name,
            rom_path,
            resume_slot,
        )
        self._prelaunch_mtimes = _sorted_dir_mtimes()
        self._launch_wall = time.time()
        self._spawn_ra(cmd, env)
        self._playing_monotonic = None
        threading.Thread(target=self._track_first_playing, args=(seq,), daemon=True).start()

        # Slot 0 is a real slot here, so the gate is on the request, not on the
        # number: `if resume_slot` would drop every resume this broker asks for.
        if resume_slot is not None:
            if self.supports_states:
                threading.Thread(
                    target=self._deferred_load_state, args=(resume_slot, seq), daemon=True
                ).start()
            else:
                log.warning(
                    "retroarch: ignoring resume_slot=%s, platform %r has no savestate support",
                    resume_slot,
                    self.platform,
                )

    def _msu1_boot_path(self, rom_path: Path) -> Path:
        """The file to boot for `rom_path`: an MSU-1 extraction for a zipped MSU-1 game, else itself.

        Snes9x finds MSU-1 audio and video beside the ROM on disk, so a zip
        RetroArch opens itself boots silent. Its extraction keeps the zip's
        stem, so saves and states keep their names. A game that cannot be
        extracted still boots from the zip, without the MSU-1 data.

        Args:
            rom_path: The file `launch` was handed.

        Returns:
            The extracted ROM, or `rom_path` unchanged.
        """
        if (
            not settings.RETROARCH_MSU1_CACHE_ENABLED
            or (self.platform or "").lower() not in _MSU1_PLATFORMS
            or rom_path.suffix.lower() not in RA_ARCHIVE_EXTS
        ):
            return rom_path
        # A ROM cache copy keys its extraction differently from the library
        # zip it copies, so the library zip is extracted, once, for both.
        library = rom_cache.logical(rom_path)
        source = library if library != rom_path and library.is_file() else rom_path
        # Already extracted means it held MSU-1 data, so only a new archive is listed.
        if _MSU1_CACHE.entry_dir(source) is None and not _holds_msu1(source):
            return rom_path
        try:
            return _MSU1_CACHE.extract(source, self)
        except (RuntimeError, OSError) as exc:
            log.warning("retroarch: booting %s without its MSU-1 data: %s", rom_path.name, exc)
            return rom_path

    def _deferred_load_state(self, slot: int, seq: int) -> None:
        """Load `slot` once RetroArch reports the content PLAYING.

        Cores with no game running yet (Dolphin boot screen) reject loads, so
        this polls `GET_STATUS` first and does nothing else itself. Everything
        the load needs (the wait for the slot's state file, `_resume_settle`,
        the load and its retries) belongs to `_load_until_confirmed`, which
        runs all of it under the tray lock for what is left of
        `RESUME_LOAD_WAIT`.

        The status poll is the one part that stays outside the tray: it sends
        no tray command and reads nothing off disk, so a save or disc swap
        running alongside it cannot collide with anything.

        Args:
            slot: The slot to load.
            seq: The launch generation this load belongs to; a relaunch or stop
                bumps `_launch_seq` and ends the wait.
        """
        deadline = time.monotonic() + RESUME_LOAD_WAIT
        while time.monotonic() < deadline:
            if self._launch_seq != seq or not self.alive():
                return
            reply = self._send("GET_STATUS", wait_prefix="GET_STATUS", timeout=2.0)
            if reply and reply.startswith("GET_STATUS PLAYING"):
                self._load_until_confirmed(slot, deadline, seq)
                return
            time.sleep(1.0)
        log.warning(
            "resume: retroarch never reported PLAYING, slot %d not loaded", slot
        )

    def _load_until_confirmed(self, slot: int, deadline: float, seq: int) -> bool:
        """Wait for the slot's state file, settle, then load it, retrying until `deadline`.

        A load RetroArch echoes but never reads leaves the player in a fresh
        boot with the resume silently lost, and one attempt is too little to
        call it: the core can still be finishing its own startup past the
        settle. Attempts repeat every `RESUME_LOAD_RETRY_GAP` while the resume
        budget holds. Nothing on the status route carries a resume result, so
        an exhausted budget is escalated to an `error` log rather than setting
        `boot_failed`, which means a game that never started at all.

        Each attempt takes `_disc_lock` on its own and drops it again, rather
        than the whole retry run holding it: an attempt is a few seconds long
        while the run can span the entire resume budget, and a save queued
        behind that would time out and be lost. The first attempt keeps the
        wait for the state file and `_resume_settle` inside its own hold, since
        a save landing in either window writes exactly the unrestored state the
        resume is about to read back. Waiting outside the tray is not enough:
        that save creates the very file the wait is looking for. Later attempts
        already know the file is there and only re-send the load, but the tray
        is free between attempts, so a save can still land in the retry gap;
        the file is fingerprinted the moment it is found ready and re-checked
        before every later attempt, and a mismatch ends the run rather than
        loading whatever is there now back as if it were the resume.

        The state-file wait gets no longer than `RESUME_ATTEMPT_LOCK_WAIT` of
        any one hold; a slot still empty at that point drops the tray and comes
        back on the next attempt, so a state RomM pushes late is still caught
        without a save waiting out the whole resume budget behind it.

        Args:
            slot: The slot to load.
            deadline: A `time.monotonic()` value to stop retrying at.
            seq: The launch generation this load belongs to.

        Returns:
            True once a load is confirmed; False when the budget runs out, the
            session is relaunched, or the process dies.
        """
        attempts = 0
        ready = False
        ready_identity: Optional[tuple[int, float]] = None
        while True:
            attempts += 1
            loaded = False
            if not self._disc_lock.acquire(timeout=RESUME_ATTEMPT_LOCK_WAIT):
                log.warning(
                    "resume: attempt %d at slot %d gave up after %.1fs waiting on a save or disc "
                    "swap for the tray (platform=%s, rom=%s)",
                    attempts, slot, RESUME_ATTEMPT_LOCK_WAIT, self.platform, self._rom_base,
                )
            else:
                try:
                    if self._launch_seq != seq or not self.alive():
                        log.warning(
                            "resume: session ended before slot %d could be loaded "
                            "(platform=%s, rom=%s)",
                            slot, self.platform, self._rom_base,
                        )
                        return False
                    if not ready:
                        slice_end = min(deadline, time.monotonic() + RESUME_ATTEMPT_LOCK_WAIT)
                        if self.wait_for_state(slice_end):
                            time.sleep(self._resume_settle)
                            current = self.state_path()
                            fingerprint = _state_identity(current) if current is not None else None
                            if fingerprint is not None:
                                ready = True
                                ready_identity = fingerprint
                            else:
                                log.warning(
                                    "resume: slot %d's state file could not be fingerprinted right "
                                    "after the wait, treating attempt %d as not ready "
                                    "(platform=%s, rom=%s)",
                                    slot, attempts, self.platform, self._rom_base,
                                )
                        else:
                            log.warning(
                                "resume: slot %d still holds no state file on attempt %d "
                                "(platform=%s, rom=%s)",
                                slot, attempts, self.platform, self._rom_base,
                            )
                    else:
                        current = self.state_path()
                        current_identity = _state_identity(current) if current is not None else None
                        if current_identity != ready_identity:
                            log.error(
                                "resume: slot %d's state file changed since attempt %d found it "
                                "ready, most likely a save or a state push landed in the retry "
                                "gap; the game is running unrestored and no further attempt "
                                "would load the right content (platform=%s, rom=%s)",
                                slot, attempts, self.platform, self._rom_base,
                            )
                            return False
                    if ready:
                        loaded = self._load_state_locked(slot, resume=True)
                finally:
                    self._disc_lock.release()
            if loaded:
                log.info("resume: load of slot %d delivered on attempt %d", slot, attempts)
                return True
            if self._launch_seq != seq or not self.alive():
                log.warning(
                    "resume: session ended before slot %d could be loaded (platform=%s, rom=%s)",
                    slot, self.platform, self._rom_base,
                )
                return False
            if time.monotonic() + RESUME_LOAD_RETRY_GAP >= deadline:
                log.error(
                    "resume: load of slot %d failed on all %d attempt(s) within the resume "
                    "budget, the game is running unrestored (platform=%s, rom=%s)",
                    slot, attempts, self.platform, self._rom_base,
                )
                return False
            log.warning(
                "resume: load of slot %d failed on attempt %d, retrying in %.1fs "
                "(platform=%s, rom=%s)",
                slot, attempts, RESUME_LOAD_RETRY_GAP, self.platform, self._rom_base,
            )
            time.sleep(RESUME_LOAD_RETRY_GAP)

    def _wait_until_playing(self, deadline: float, seq: int) -> bool:
        """Block until the core reports a running game, or `deadline` passes.

        A tray command sent before the content is up is dropped, and there is
        no error to catch when it is. `seq` is the launch generation this
        wait belongs to, checked the same way `_deferred_load_state` checks
        `_launch_seq`, so a relaunch during the wait ends it rather than
        letting a stale wait later act on the new session.

        Args:
            deadline: A `time.monotonic()` value to give up at.
            seq: The launch generation this wait belongs to.

        Returns:
            True once `GET_STATUS` reports PLAYING; False on timeout, relaunch
            or the process dying.
        """
        while time.monotonic() < deadline:
            if self._launch_seq != seq or not self.alive():
                return False
            reply = self._send("GET_STATUS", wait_prefix="GET_STATUS", timeout=2.0)
            if reply and reply.startswith("GET_STATUS PLAYING"):
                return True
            time.sleep(1.0)
        return False

    def swap_disc(self, path: Path) -> bool:
        """Mount the playlist entry at `path` without restarting the core.

        Stepping is relative and wraps, because the command protocol has
        `DISK_NEXT` but no way to set an index or read the current one back.
        The tray is opened, stepped the needed number of times, and closed;
        the tracked index only moves once the session is confirmed to have
        outlived the sequence. An open menu would drop those commands, so
        `_close_menu_before_tray` closes one first.

        Args:
            path: The disc image to mount; it must be listed in the session's
                playlist.

        Returns:
            True once the new disc is in the tray (or was already mounted);
            False when no playlist is loaded, the core is not running, the
            disc is unlisted, another swap or resume holds the tray, a menu
            could not be ruled out, or the session ended mid-swap.
        """
        playlist = self._playlist
        if playlist is None:
            log.warning("disc swap: no playlist loaded for this session")
            return False
        if not self.alive():
            log.warning("disc swap: core is not running")
            return False
        entries = _m3u_entries(playlist)
        index = _m3u_index_for_path(playlist, path)
        if not entries or index is None:
            log.warning("disc swap: %s is not listed in %s", path, playlist)
            return False
        if index == self._disc_index:
            return True

        # Non-blocking: a second swap (or a resume load) already driving the
        # tray must fail fast rather than queue up behind a multi-second
        # sequence and then interleave with it.
        if not self._disc_lock.acquire(blocking=False):
            log.warning("disc swap: another disc swap or resume is already in progress")
            return False
        try:
            seq = self._launch_seq
            if not self._wait_until_playing(time.monotonic() + DISC_SWAP_WAIT, seq):
                log.warning("disc swap: core never reported a running game")
                return False
            if self._launch_seq != seq:
                log.warning("disc swap: session ended mid-swap, index %d not committed", index)
                return False
            if not self._close_menu_before_tray():
                return False
            # The check can take several confirm waits, long enough for a
            # relaunch to land and take the tray commands below.
            if self._launch_seq != seq:
                log.warning("disc swap: session ended mid-swap, index %d not committed", index)
                return False

            steps = (index - self._disc_index) % len(entries)
            # A command that never reached the emulator leaves the tray
            # somewhere other than where the tracked index would say.
            if not self._write_cmd("DISK_EJECT_TOGGLE"):
                log.warning("disc swap: tray open not delivered, index %d not committed", index)
                return False
            time.sleep(DISC_TRAY_SETTLE)
            for _ in range(steps):
                # Re-checked between every step: a relaunch landing here must
                # not keep sending DISK_NEXT into the new process's stdin.
                if self._launch_seq != seq:
                    break
                if not self._write_cmd("DISK_NEXT"):
                    log.warning("disc swap: disc step not delivered, index %d not committed", index)
                    return False
                time.sleep(DISC_STEP_DELAY)
            if self._launch_seq == seq and not self._write_cmd("DISK_EJECT_TOGGLE"):
                log.warning("disc swap: tray close not delivered, index %d not committed", index)
                return False
            # The wait can outlast the session it started for (a relaunch bumps
            # _launch_seq) or the core can die mid-sequence; either way nothing
            # confirms the commands above actually landed, so the tracked index
            # only moves once both are still true.
            if self._launch_seq != seq or not self.alive():
                log.warning("disc swap: session ended mid-swap, index %d not committed", index)
                return False
            self._disc_index = index
            log.info("disc swap: now on index %d (%s)", index, path.name)
            return True
        finally:
            self._disc_lock.release()

    def _track_first_playing(self, seq: int) -> None:
        """Record the moment GET_STATUS first reports PLAYING, for `_wait_for_first_save_settle`.

        Runs from `launch` in the background, polling tightly so the recorded
        timestamp tracks the real transition closely rather than lagging it by
        a coarse poll interval. `_send` is safe to call concurrently with the
        rest of the session (see `_reply_lock`/`_stdout_lock`), so this can run
        alongside a deferred resume load's own PLAYING poll without colliding.

        Args:
            seq: The launch generation this belongs to; a relaunch or stop
                bumps `_launch_seq` and ends the wait.
        """
        while self._launch_seq == seq and self.alive():
            reply = self._send("GET_STATUS", wait_prefix="GET_STATUS", timeout=2.0)
            if reply and reply.startswith("GET_STATUS PLAYING"):
                self._playing_monotonic = time.monotonic()
                self._observe_library_name()
                return
            time.sleep(0.2)

    def _wait_for_first_save_settle(self) -> None:
        """Sleep off whatever is left of `FIRST_SAVE_SETTLE` since PLAYING.

        Called once, right before a session's first `_home_state_slot()`. A
        fast-booting core can already be running well past its own boot
        sequence by the time the player's first save request arrives, in
        which case this is a no-op; only a save requested within
        `FIRST_SAVE_SETTLE` of PLAYING actually waits.

        If `_track_first_playing` has not observed PLAYING yet (a very fast
        first save, or a slow-booting core), this waits up to
        `FIRST_SAVE_SETTLE_WAIT` for it before giving up and proceeding
        unsettled.
        """
        deadline = time.monotonic() + FIRST_SAVE_SETTLE_WAIT
        while self._playing_monotonic is None:
            if not self.alive() or time.monotonic() >= deadline:
                return
            time.sleep(0.1)
        remaining = FIRST_SAVE_SETTLE - (time.monotonic() - self._playing_monotonic)
        if remaining > 0:
            time.sleep(remaining)

    def _home_state_slot(self) -> bool:
        """Park RetroArch's current state slot on `STATE_SLOT`.

        Absolute, not relative: MINUS runs the slot down onto its -1 floor
        first, so this holds wherever the slot was, as long as it was no
        higher than `SLOT_HOME_STEPS` presses above the floor. Nothing in the
        protocol reads the slot back, so a player who cycled past that is only
        caught by the save confirmation missing the slot afterwards.

        Returns:
            True when every press was delivered. A dropped press leaves the
            slot somewhere unknown, so `_slot_homed` stays off and the next
            save homes again rather than trusting this one.
        """
        for _ in range(SLOT_HOME_STEPS):
            if not self._write_cmd("STATE_SLOT_MINUS"):
                log.warning(
                    "retroarch: slot homing lost a press (platform=%s, rom=%s)",
                    self.platform, self._rom_base,
                )
                return False
            time.sleep(SLOT_STEP_DELAY)
        for _ in range(STATE_SLOT + 1):
            if not self._write_cmd("STATE_SLOT_PLUS"):
                log.warning(
                    "retroarch: slot homing lost a press (platform=%s, rom=%s)",
                    self.platform, self._rom_base,
                )
                return False
            time.sleep(SLOT_STEP_DELAY)
        self._slot_homed = True
        return True

    def _states(self) -> dict[Path, tuple[int, float]]:
        """Snapshot the loaded game's state files.

        Returns:
            `_state_snapshot` of `STATE_DIR` for the loaded content.
        """
        return _state_snapshot(STATE_DIR, self._rom_base)

    def _toggle_menu_settled(self) -> bool:
        """Send `MENU_TOGGLE` and give the menu `MENU_SETTLE` to open or close.

        Returns:
            False when the command could not be written.
        """
        if not self._write_cmd("MENU_TOGGLE"):
            return False
        time.sleep(MENU_SETTLE)
        return True

    def _try_save(self) -> bool:
        """Send `SAVE_STATE` once and confirm the file landed in `STATE_SLOT`.

        Returns:
            True when the slot's state file changed on disk, is non-empty,
            and held a stable size within `_state_confirm_wait`.
        """
        before = self._states()
        if not self._write_cmd("SAVE_STATE"):
            return False
        return _wait_for_state_file(
            before, STATE_DIR, self._rom_base, STATE_SLOT, self._state_confirm_wait
        )

    def save_state(self, slot: int) -> bool:
        """Save the running game into `STATE_SLOT`.

        `slot` is what RomM asked for and is ignored: this saves into
        `STATE_SLOT` and the caller reads the effective slot back off
        `state_slot`.

        Homing costs a couple of seconds, so it runs once per launch and then
        only to recover: a save landing on another slot means the player moved
        it with their own hotkeys, and re-homing puts the next one back.

        The save takes `_disc_lock`, so it cannot land inside a deferred resume
        load's settle window: a save written there captures the game before the
        resume was restored, and the resume then loads that back over what the
        player had. Unlike `swap_disc` this waits (up to `SAVE_LOCK_WAIT`)
        instead of failing fast, because after the resume finishes the save is
        exactly the one the caller asked for.

        Args:
            slot: The slot RomM asked for; ignored.

        Returns:
            True once the state file is confirmed on disk; False when the core
            is not running, a resume load or disc swap still holds the tray
            after `SAVE_LOCK_WAIT`, or both the save and its retry miss.
        """
        return self._save_into_slot(SAVE_LOCK_WAIT)

    def _save_into_slot(self, lock_wait: float) -> bool:
        """Take the tray within `lock_wait` and write the running game into `STATE_SLOT`.

        The wait is the caller's to pick because the cost of waiting is not the
        same everywhere: an ordinary save only delays itself, while the exit
        save holds the API's process-wide session lock for as long as it sits
        here.

        A miss is retried once, and which retry depends on what the miss left
        behind: a state written to another slot means the player moved the
        slot, so it is re-homed; nothing written anywhere means a menu is
        swallowing the command, so `_save_past_menu` closes it first.

        Args:
            lock_wait: Seconds to wait for `_disc_lock` before giving up.

        Returns:
            True once the state file is confirmed on disk; False when the core
            is not running, the tray is still held after `lock_wait`, or both
            the save and its retry miss.
        """
        if not self.alive():
            return False
        if not self._disc_lock.acquire(timeout=lock_wait):
            log.error(
                "retroarch: save of slot %d gave up after %.1fs waiting on an in-flight resume "
                "load or disc swap (platform=%s, rom=%s)",
                STATE_SLOT, lock_wait, self.platform, self._rom_base,
            )
            return False
        try:
            if not self.alive():
                log.warning(
                    "retroarch: core died while the save of slot %d waited for the tray "
                    "(platform=%s, rom=%s)",
                    STATE_SLOT, self.platform, self._rom_base,
                )
                return False
            if not self._slot_homed:
                self._wait_for_first_save_settle()
            if not self._slot_homed and not self._home_state_slot():
                log.warning(
                    "retroarch: state slot not parked on %d, saving into whatever slot is current "
                    "(platform=%s, rom=%s)",
                    STATE_SLOT, self.platform, self._rom_base,
                )
            before = self._states()
            if self._try_save():
                self._observe_library_name()
                return True
            if not self.alive():
                return False
            if self._states() == before:
                saved = self._save_past_menu()
            else:
                log.info("retroarch: save missed slot %d, re-homing and retrying", STATE_SLOT)
                self._home_state_slot()
                saved = self._try_save()
            if saved:
                self._observe_library_name()
            return saved
        finally:
            self._disc_lock.release()

    def _save_past_menu(self) -> bool:
        """Close the menu a save could not get past, retry, and reopen it if that missed too.

        Called when a `SAVE_STATE` wrote nothing to any slot. That is what an
        open menu does: it swallows the command, and nothing over stdin reports
        whether the menu is up. A save that landed on another slot means the
        player moved the slot instead, which `_save_into_slot` re-homes without
        coming here. The slot is re-homed after the toggle because the menu
        swallows slot presses too, and its own State Slot entry can move it.

        Returns:
            True once the retried save is confirmed on disk. False when the
            toggle or the retry fails; a retry that wrote nothing anywhere
            toggles the menu back, so a menu the player had open is left
            open, and one this opened (the miss had another cause) is closed.
            A confirmed retry is followed by one more save, and one that
            writes nothing means the confirmed write was the first save
            landing late into a menu the toggle opened, which is closed again.
        """
        log.info(
            "retroarch: save wrote nothing to any slot, closing the menu and retrying "
            "(platform=%s, rom=%s)",
            self.platform, self._rom_base,
        )
        if not self._toggle_menu_settled():
            return False
        self._home_state_slot()
        before = self._states()
        if self._try_save():
            # A first save that was only slow lands about now and would read
            # as this one, with the toggle having opened a menu. A second save
            # tells them apart: that menu would swallow it.
            before = self._states()
            if not self._try_save() and self.alive() and self._states() == before:
                log.warning(
                    "retroarch: the first save landed late, toggling back the menu the retry "
                    "opened (platform=%s, rom=%s)",
                    self.platform, self._rom_base,
                )
                self._write_cmd("MENU_TOGGLE")
            return True
        if self.alive() and self._states() == before:
            log.warning(
                "retroarch: save still wrote nothing with the menu toggled, toggling it back "
                "(platform=%s, rom=%s)",
                self.platform, self._rom_base,
            )
            self._write_cmd("MENU_TOGGLE")
        return False

    def _close_menu_before_tray(self) -> bool:
        """Make sure no menu is up to drop a swap's tray commands, closing one that is.

        The menu drops `DISK_*` the way it drops `SAVE_STATE`, and `GET_STATUS`
        still says PLAYING with it open, so a save is the only probe: one that
        writes nothing means a menu took it. The probe's writes are undone, so
        the exit dump never ships them. Called with `_disc_lock` held.

        Returns:
            True when the menu is closed (or was closed here), and when the
            platform cannot save a state to probe with. False when a save
            writes nothing with the menu either way, which toggles it back, or
            when the states could not be copied aside first.
        """
        if not self.supports_states:
            log.info(
                "disc swap: platform %s cannot save a state, swapping without the menu check",
                self.platform,
            )
            return True
        self._wait_for_first_save_settle()
        try:
            with _undo_state_writes(STATE_DIR, self._rom_base):
                if self._probe_save():
                    return True
                if not self.alive():
                    return False
                log.info(
                    "disc swap: check save wrote nothing, closing the menu (platform=%s, rom=%s)",
                    self.platform, self._rom_base,
                )
                if not self._toggle_menu_settled():
                    return False
                # Two saves, for the late first save `_save_past_menu` describes.
                if self._probe_save() and self._probe_save():
                    return True
                log.warning(
                    "disc swap: check save still wrote nothing with the menu toggled, toggling it "
                    "back and refusing the swap (platform=%s, rom=%s)",
                    self.platform, self._rom_base,
                )
                if self.alive():
                    self._write_cmd("MENU_TOGGLE")
                return False
        except OSError as exc:
            log.error(
                "disc swap: could not copy the states aside for the menu check, refusing the "
                "swap (platform=%s, rom=%s): %s",
                self.platform, self._rom_base, exc,
            )
            return False

    def _probe_save(self) -> bool:
        """Send `SAVE_STATE` and report whether any state file changed.

        Returns:
            True once a write to any slot is seen within `_state_confirm_wait`.
        """
        before = self._states()
        if not self._write_cmd("SAVE_STATE"):
            return False
        return _wait_for_any_state_write(
            before, STATE_DIR, self._rom_base, self._state_confirm_wait
        )

    def toggle_menu(self) -> bool:
        """Send `MENU_TOGGLE`, which opens the Quick Menu or closes it.

        Fails fast while a save, resume load or disc swap holds `_disc_lock`:
        a toggle landing inside a save's retry would reopen the menu the retry
        just closed, and the save would be swallowed again.

        Returns:
            True once the command reached RetroArch's stdin; False when the
            tray is held or the command was dropped.
        """
        if not self._disc_lock.acquire(blocking=False):
            log.warning(
                "menu: refused while a save, resume load or disc swap is in progress "
                "(platform=%s, rom=%s)",
                self.platform, self._rom_base,
            )
            return False
        try:
            return self._write_cmd("MENU_TOGGLE")
        finally:
            self._disc_lock.release()

    def request_settings_reset(self) -> None:
        """Create `CORE_OPTIONS_RESET_MARKER`, so the next launch resets every core option.

        The running game is not touched; `_pin_core_options` applies the reset
        when the next game starts. Asking twice is the same as asking once.

        Raises:
            OSError: When the marker cannot be written.
        """
        CORE_OPTIONS_RESET_MARKER.parent.mkdir(parents=True, exist_ok=True)
        CORE_OPTIONS_RESET_MARKER.touch()
        log.info("retroarch: core options reset requested for the next launch")

    def settings_reset_pending(self) -> bool:
        """Report whether `CORE_OPTIONS_RESET_MARKER` is waiting for the next launch.

        Returns:
            True while the marker exists.
        """
        return CORE_OPTIONS_RESET_MARKER.exists()

    def load_state(self, slot: int) -> bool:
        """Take `_disc_lock` and load `STATE_SLOT`, confirming the state was read.

        The lock keeps this load's access-time backdate-and-poll from
        overlapping a deferred resume attempt's: both watch the same state
        file to confirm their own read, and without serializing them one can
        mistake the other's read for its own and report a load that never
        happened.

        Args:
            slot: The slot RomM asked for; ignored in favour of `STATE_SLOT`.

        Returns:
            True once the load is confirmed by `_load_state_locked`; False
            when `_disc_lock` could not be taken within `LOAD_LOCK_WAIT`, or
            for any reason `_load_state_locked` itself returns False.
        """
        if not self._disc_lock.acquire(timeout=LOAD_LOCK_WAIT):
            log.error(
                "load state: gave up after %.1fs waiting on an in-flight resume load or disc "
                "swap (platform=%s, rom=%s)",
                LOAD_LOCK_WAIT, self.platform, self._rom_base,
            )
            return False
        try:
            return self._load_state_locked(slot)
        finally:
            self._disc_lock.release()

    def _load_state_locked(self, slot: int, *, resume: bool = False) -> bool:
        """Load `STATE_SLOT` into the running game and confirm the state was read.

        Assumes `_disc_lock` is already held; called by `load_state` and by
        the resume retry loop, which holds the lock across its own attempt.

        `LOAD_STATE_SLOT` is absolute and does not move the current slot, so
        this needs no homing. Its echo is a bare repeat of the command with no
        success bit, and a load writes nothing to disk, so the echo alone
        cannot tell a restored game from a refused load (a core that has no
        content up yet rejects one). What does separate them is the read: a
        load that happens opens the state file, so the file's access time is
        stamped behind its own mtime beforehand and polled for afterwards.

        On a `noatime` mount nothing records that read, and there the echo is
        all there is; the load is then reported as delivered and the warning
        says the result is unconfirmed. That charity is for the mount, where no
        load could ever be confirmed. A mount that does track access times but
        whose state file could not be stamped is a fault on that one file, so
        it is reported as a failed load and left for the caller to retry. A
        probe that could not run at all proved nothing about the mount, so it
        is treated as tracking rather than earning the same charity: guessing
        `noatime` there would pass every load through unchecked.

        The state is fingerprinted alongside the stamp, so a state pushed in
        over the slot while the load is in flight is not mistaken for the load
        having read the one that was there. The state-file GET route reads the
        same file and moves the same access time; an access-time move seen
        within `STATE_READ_HANDOUT_GRACE` of one of those reads taints that
        attempt's read for good (see `_wait_for_state_read`), so a tainted
        attempt is retried with a fresh marker up to `LOAD_TAINT_RETRY_LIMIT`
        times rather than being reported as a failed load RetroArch actually
        performed.

        A resume load an untested or blocked core never reads is logged as a
        warning naming the likely cause: a state pushed before the
        core's sorted dir was known may sit where that core does not look.

        Args:
            slot: The slot RomM asked for; ignored in favour of `STATE_SLOT`.
            resume: Whether this is a resume attempt rather than a manual load.

        Returns:
            True once RetroArch has read the slot's state file (or echoed the
            command, where access times are not tracked); False when the core
            is not running, the slot holds no state file, the state's access
            time could not be backdated, no echo arrives within
            `LOAD_ACK_WAIT`, or the state is replaced or never read within
            `LOAD_CONFIRM_WAIT` after every tainted attempt is used up.
        """
        if not self.alive():
            return False
        state = self.state_path()
        if state is None:
            log.warning("load state: slot %d holds no state file", STATE_SLOT)
            return False
        try:
            tracked = _atime_tracked(state.parent)
        except AtimeProbeError as exc:
            log.error(
                "load state: the access-time probe for %s failed (%s), so the load of slot %d "
                "cannot be trusted on its echo and has to be confirmed like any tracked mount "
                "(platform=%s, rom=%s)",
                state.parent, exc, STATE_SLOT, self.platform, self._rom_base,
            )
            tracked = True
        for attempt in range(1, LOAD_TAINT_RETRY_LIMIT + 2):
            marker = _backdate_atime(state) if tracked else None
            if marker is not None:
                identity = _state_identity(state)
                if identity is None:
                    # The backdate a moment ago proved the file was there; losing
                    # the stat now is itself the kind of in-flight change this
                    # guard exists to catch, not a reason to run without it.
                    log.error(
                        "load state: could not fingerprint %s right after backdating it, the load "
                        "of slot %d cannot be confirmed safely (platform=%s, rom=%s)",
                        state, STATE_SLOT, self.platform, self._rom_base,
                    )
                    return False
            else:
                identity = None
            echo = self._send(
                f"LOAD_STATE_SLOT {STATE_SLOT}",
                wait_prefix="LOAD_STATE_SLOT",
                timeout=LOAD_ACK_WAIT,
            )
            if echo is None:
                log.warning("load state: retroarch did not acknowledge slot %d", STATE_SLOT)
                return False
            if marker is None:
                if tracked:
                    log.error(
                        "load state: could not backdate %s to confirm the load of slot %d, so the "
                        "load is unverifiable and the game may still be running unrestored "
                        "(platform=%s, rom=%s)",
                        state, STATE_SLOT, self.platform, self._rom_base,
                    )
                    return False
                log.warning(
                    "load state: access times are not tracked for %s, so slot %d is reported on "
                    "the echo alone and the game may still be running unrestored "
                    "(platform=%s, rom=%s)",
                    state.parent, STATE_SLOT, self.platform, self._rom_base,
                )
                return True
            confirmed = _wait_for_state_read(
                state,
                marker,
                time.monotonic() + LOAD_CONFIRM_WAIT,
                identity=identity,
                tainted_until=lambda: self._state_handout_at + STATE_READ_HANDOUT_GRACE,
            )
            if confirmed is True:
                log.info("load state: slot %d restored from %s", STATE_SLOT, state.name)
                return True
            if confirmed is False:
                profile = self._profile()
                if resume and profile is not None and profile["tier"] in ("untested", "blocked"):
                    # The resume loop still escalates to an error once its budget
                    # is spent; this only names the likely cause per attempt.
                    log.warning(
                        "resume state not read by %s core %s; its state dir may differ",
                        profile["tier"], profile["core"],
                    )
                    return False
                log.error(
                    "load state: retroarch echoed slot %d but never read %s within %.1fs, the "
                    "game is still running unrestored (platform=%s, rom=%s)",
                    STATE_SLOT, state.name, LOAD_CONFIRM_WAIT, self.platform, self._rom_base,
                )
                return False
            if attempt <= LOAD_TAINT_RETRY_LIMIT:
                log.warning(
                    "load state: slot %d's read was tainted by a state-file handout, retrying "
                    "with a fresh marker (attempt %d/%d) (platform=%s, rom=%s)",
                    STATE_SLOT, attempt, LOAD_TAINT_RETRY_LIMIT, self.platform, self._rom_base,
                )
                continue
            log.error(
                "load state: slot %d could not be confirmed after %d tainted attempt(s), the "
                "game is still running unrestored (platform=%s, rom=%s)",
                STATE_SLOT, attempt, self.platform, self._rom_base,
            )
            return False
        return False

    def state_path(self) -> Optional[Path]:
        """The newest state file for the loaded content in `STATE_SLOT`, or None.

        Scoped to the running core's own sorted dir once it is known
        (default, vetted, or an untested core whose dir has been observed),
        plus the legacy unsorted root for the default core only; otherwise
        everywhere except another known core's dir.

        Returns:
            The file found by `_newest_state`, or None before a launch has set
            the content basename or when the slot is empty.
        """
        if not self._rom_base:
            return None
        only, skip, include_root = self._state_scope()
        return _newest_state(
            STATE_DIR, self._rom_base, STATE_SLOT, only=only, skip=skip, include_root=include_root
        )

    def note_state_handout(self) -> None:
        """Record now as the last time the state-file GET route read our state.

        See `_state_handout_at`.
        """
        self._state_handout_at = time.monotonic()

    def lock_for_state_write(self) -> bool:
        """Take `_disc_lock` before a pushed state overwrites the working slot.

        Without this, a push racing an in-flight resume attempt or manual
        load would replace the file those are backdating and polling for
        their own confirmation, which reads as a save landing in the retry
        gap even when it is the resume's own seed pushed twice.

        Returns:
            True once `_disc_lock` is held; False after `LOAD_LOCK_WAIT` with
            no luck.
        """
        return self._disc_lock.acquire(timeout=LOAD_LOCK_WAIT)

    def unlock_state_write(self) -> None:
        """Release `_disc_lock` taken by `lock_for_state_write`."""
        self._disc_lock.release()

    def clear_working_slot(self, excluded: tuple[str, ...] = ()) -> None:
        """Empty every save subtree the incoming archive restores into.

        The states alone are not enough. RetroArch names both a state and an
        SRAM file after the loaded content and nothing in either name says
        whose session wrote it, so in a shared container the previous player's
        `.srm` sits there with a fresh mtime when the next player activates
        the same title. The restore then skips its own member as older than
        what is on disk, and the exit dump ships the leftover back as the new
        player's save. Clearing the whole tree first is what leaves the
        restore the only thing that puts save data in place.

        Scoped to `save_subtrees`, so the platforms that share a savefile dir
        with their core's app data (dolphin, azahar) lose their saves and keep
        the rest of that dir.

        Args:
            excluded: Subtrees carried by the whole-card routes. RetroArch
                names no memory card subtree, so this is always empty.
        """
        self._clear_save_subtrees(excluded)

    def state_target(self, filename: str) -> Optional[Path]:
        """Where a pushed state called `filename` belongs.

        RetroArch looks a state up by the name it derives from the loaded
        content, so the target is that name in this broker's slot and a pushed
        one only has to say which content it belongs to.

        Args:
            filename: The name the pushed state was stored under.

        Returns:
            The existing slot file when there is one, else the slot's path in
            the core's sorted dir, `STATE_DIR/<library_name>/` (the top of
            `STATE_DIR` when no platform is mapped); None when nothing is
            loaded or the name is not a state RetroArch would write for the
            loaded content.
        """
        if not self._rom_base or not _is_state_name(filename, self._rom_base):
            return None
        existing = self.state_path()
        # A push has to land where the last save did, which is where the core
        # looks for it.
        if existing is not None:
            return existing
        # With no state yet, the core reads one from its sorted dir. The PUT
        # route creates the dir.
        name = _state_name(self._rom_base, STATE_SLOT)
        lib = self.library_name()
        return STATE_DIR / lib / name if lib else STATE_DIR / name

    def firmware_targets(self, source: "firmware.Source") -> list["firmware.Target"]:
        """Where the booted core looks for a firmware file, under SYSTEM_DIR.

        A file core info names by its hash goes to every path the core lists
        under that name. When none of those names is one the core lists, the
        uploaded name is matched instead: core info files one BIOS under a
        different name per core (the US Saturn BIOS is `mpr-17933.bin` to
        mednafen_saturn but `saturn_bios.bin` to yabasanshiro), so a file
        uploaded under the booted core's name still lands where it looks.
        Neither matching, it goes under its known names (else its uploaded
        name) into the folder the core keeps all its firmware in (`dc/` for
        flycast), or the system dir itself.

        Args:
            source: The firmware file.

        Returns:
            The targets, all under SYSTEM_DIR.
        """
        core = self.archive_core()
        paths = retroarch_cores.firmware_paths(core) if core else ()
        names = firmware.known_names(source)
        wanted = {name.lower() for name in names}
        matched = [path for path in paths if path.name.lower() in wanted]
        if not matched:
            matched = [path for path in paths if path.name.lower() == source.name.lower()]
        if matched:
            return [firmware.Target(SYSTEM_DIR, path) for path in matched]
        folders = {path.parent for path in paths}
        folder = folders.pop() if len(folders) == 1 else PurePosixPath()
        return [firmware.Target(SYSTEM_DIR, folder / name) for name in sorted(names) or [source.name]]

    def import_spec(self) -> imports.ImportSpec:
        """Take one `.srm` (or `.sav`), NAND or SD files, or nothing; take states through the push routes.

        A platform whose core reads a `.sav` as its `.srm` (`sav_is_srm`)
        names both shapes, still one member at most.

        A platform whose core loads no `.srm` and has no layout of its own
        (see `_srm_dir` and `_layout`), and an unmapped platform, declare the
        save kind with no shapes: discovery tells RomM the save is refused
        there, and `place_import` says why. Wii and 3DS declare the shape of
        their core's tree and the globs no import may write. A state placed in
        the archive would race the resume's fingerprint check, so a mapped
        platform whose core has states takes them through
        PUT /api/session/state-file after activate.

        Returns:
            The spec for the loaded platform.
        """
        # counts_v1 stays False: the archive's other save files belong to other
        # content, and a file at a placed destination is already a conflict.
        profile = self._profile()
        layout = _layout(self.platform, profile)
        protected: tuple[str, ...] = ()
        if layout == _LAYOUT_WII:
            save = imports.KindSpec("save", (wii_nand.SAVE_SHAPE,))
            protected = _WII_PROTECTED
        elif layout == _LAYOUT_3DS:
            save = imports.KindSpec("save", _N3DS_SHAPES)
            protected = _N3DS_PROTECTED
        elif isinstance(_srm_dir(self.platform, profile), str):
            shapes = ("<name>.srm", "<name>.sav") if _sav_is_srm(profile) else ("<name>.srm",)
            save = imports.KindSpec("save", shapes, max_members=1)
        else:
            save = imports.KindSpec("save", ())
        channel: imports.StateChannel = "push" if profile is not None and self.supports_states else "none"
        return imports.ImportSpec(kinds=(save,), state_channel=channel, protected=protected)

    def identity_source(self) -> Optional[imports.IdentitySource]:
        """Name the game id a Wii or 3DS save has to match: RomM's, as neither is read off the rom.

        The Dolphin module reads a disc's id in `_rom_game_id`, but RetroArch
        may not import another emulator's module, so the session's id is
        RomM's `title_id` alone, and a session without one places any title.

        Returns:
            A GameCube/Wii disc-id source on the Wii, a sixteen-digit title-id
            source on the 3DS, and None on every other platform.
        """
        layout = _layout(self.platform, self._profile())
        if layout == _LAYOUT_WII:
            return imports.IdentitySource("gc_wii_disc")
        if layout == _LAYOUT_3DS:
            return imports.IdentitySource("hex16")
        return None

    def place_import(
        self, member: imports.ImportMember, spec: imports.ImportSpec, ctx: imports.ImportCtx
    ) -> Union[imports.Placement, imports.ImportRefusal]:
        """Place a Wii or 3DS file in its core's tree, or one `.srm` named for the booted content.

        Only saves reach here: the kind gate refuses a state, which is pushed,
        and a memory card, which is resent as the core's `.srm` save. On Wii
        and 3DS a member that is not a `.srm` is placed by the layout; a
        `.srm` there, and every member on any other platform, is answered by
        `_srm_dir`. Where the core reads a `.sav` as its `.srm`
        (`sav_is_srm`), a `.sav` is placed as that `.srm`.

        Args:
            member: The save member, already past the kind gate.
            spec: This emulator's spec.
            ctx: The launch context.

        Returns:
            The placement, or a refusal saying why this platform takes no such file.
        """
        placed = self._place_import_unnoted(member, ctx)
        if isinstance(placed, imports.Placement):
            # The observer adopts the newest sorted dir written since launch; a
            # file the broker itself placed there says nothing about where the
            # core writes, so it is excluded just like a pushed state.
            for dest in (placed.dest, *(d for d, _ in placed.sidecars)):
                self.note_broker_state_write(self.save_root / dest)
        return placed

    def _place_import_unnoted(
        self, member: imports.ImportMember, ctx: imports.ImportCtx
    ) -> Union[imports.Placement, imports.ImportRefusal]:
        """Work out `place_import`'s answer, before the placed paths are noted.

        Args:
            member: The save member, already past the kind gate.
            ctx: The launch context.

        Returns:
            The placement, or a refusal saying why this platform takes no such file.
        """
        profile = self._profile()
        layout = _layout(self.platform, profile)
        if layout is not None and not _SRM_NAME_RE.fullmatch(member.parts[-1]):
            session = imports.identity_for(self, ctx)
            if layout == _LAYOUT_WII:
                return wii_nand.place_nand(member, session, subtree=_WII_NAND, wrappers=_WII_WRAPPERS)
            return _place_n3ds(member, session)
        lib = _srm_dir(self.platform, profile)
        if isinstance(lib, imports.ImportRefusal):
            return dataclasses.replace(lib, member=member.name)
        # The dir the restored archive's manifest recorded for this core, when
        # there is one, rather than the untested core's guess: the core loads
        # SRAM from the dir it really writes, and `state_target` uses it too.
        lib = self.library_name() or lib
        placed = _place_srm(member, lib, ctx.rom_file, sav=_sav_is_srm(profile))
        if isinstance(placed, imports.Placement) and profile is not None and profile["save_ram"] is None:
            log.warning(
                "retroarch: placed %s for untested core %s, which may not read a .srm",
                placed.dest,
                profile["core"],
            )
        return placed

    def _flush_sram(self) -> bool:
        """Ask RetroArch to write the game's SRAM out before the archive is dumped.

        `SAVE_FILES` answers `OK` or `NO`, and a refusal has to be reported:
        the dump that follows ships whatever is on disk either way, so an
        unflushed session ships the previous save as if it were current.

        Returns:
            True when RetroArch answered `OK`; False when it refused or never
            answered, both of which are logged with the loaded content.
        """
        reply = self._send("SAVE_FILES", wait_prefix=("OK", "NO"), timeout=SAVE_FILES_WAIT)
        if reply is None:
            log.error(
                "retroarch: no SAVE_FILES reply within %.1fs, the save archive may ship stale "
                "save data (platform=%s, rom=%s, core=%s)",
                SAVE_FILES_WAIT, self.platform, self._rom_base, self.archive_core(),
            )
            return False
        if reply.startswith("NO"):
            log.error(
                "retroarch: SAVE_FILES refused, SRAM was not flushed and the save archive may "
                "ship stale save data (platform=%s, rom=%s, core=%s)",
                self.platform, self._rom_base, self.archive_core(),
            )
            return False
        log.info("retroarch: SRAM flushed for %s", self._rom_base)
        self._observe_library_name()
        return True

    def save_and_exit(self, slot: Optional[int]) -> dict[str, Any]:
        """Save state when asked, flush SRAM, and quit RetroArch.

        The state save is skipped when `slot` is None or the platform entry
        opts out of `savestate`. The SRAM flush always runs so the save dump
        ships current save data, then the process is quit through `_quit`. A
        flush RetroArch refuses is logged by `_flush_sram`; the exit still goes
        ahead, since holding the session open would not make the refusal any
        more likely to succeed.

        The save here waits only `EXIT_SAVE_LOCK_WAIT` for the tray, not the
        `SAVE_LOCK_WAIT` an ordinary save gets: this runs under the API's
        process-wide session lock, so the wait is paid by every other session
        route as well.

        Args:
            slot: The slot to save into, or None to exit without writing a
                state.

        Returns:
            A dict with `{"state_saved", "state_slot", "state_file",
            "sram_flushed"}`: whether the save was confirmed, `STATE_SLOT`
            (or None when no save was asked for), the saved file's
            `{"path", "size", "mtime"}` or None, and whether `_flush_sram`
            got its `OK` (None when the process was already gone, so no
            flush was attempted).
        """
        saved = False
        state_file = None
        flushed = None
        if self.alive():
            if slot is not None and not self.supports_states:
                log.warning(
                    "retroarch: not saving state on exit, platform %r has no savestate support",
                    self.platform,
                )
            if slot is not None and self.supports_states:
                saved = self._save_into_slot(EXIT_SAVE_LOCK_WAIT)
                if saved:
                    p = self.state_path()
                    if p is None:
                        log.warning(
                            "retroarch: save confirmed but no state file could be found "
                            "afterward (platform=%s, rom=%s)",
                            self.platform, self._rom_base,
                        )
                        saved = False
                    else:
                        try:
                            st = p.stat()
                        except OSError as exc:
                            log.warning("could not stat saved state %s: %s", p, exc)
                            saved = False
                        else:
                            state_file = {"path": str(p), "size": st.st_size, "mtime": st.st_mtime}
            flushed = self._flush_sram()
        self._quit()
        return {
            "state_saved": saved,
            "state_slot": STATE_SLOT if slot is not None else None,
            "state_file": state_file,
            "sram_flushed": flushed,
        }

    def _quit(self) -> None:
        """Quit RetroArch gracefully over stdin, escalating to `stop` if it stays up.

        `QUIT` is sent, then sent again after `QUIT_CONFIRM_GAP` if the process
        is still running, and given `QUIT_WAIT` to exit. A graceful exit
        forgets the handle; anything else falls through to `self.stop`
        (not the base class's) and its SIGTERM, so an in-flight deferred
        resume load is invalidated the same as any other exit path even when
        the process outlives that SIGTERM/SIGKILL escalation.
        """
        proc = self._proc
        if proc is not None and proc.poll() is None and proc.stdin is not None:
            log.info("stopping %s (pid %d) via QUIT", self.name, proc.pid)
            try:
                proc.stdin.write(b"QUIT\n")
                proc.stdin.flush()
            except (BrokenPipeError, OSError) as exc:
                log.debug(
                    "retroarch: first QUIT write failed for pid %d, likely already exiting: %s",
                    proc.pid, exc,
                )
            try:
                proc.wait(timeout=QUIT_CONFIRM_GAP)
                self._forget()
                log.info("%s exited gracefully", self.name)
                return
            except subprocess.TimeoutExpired as exc:
                log.debug(
                    "retroarch: pid %d still up %.1fs after first QUIT: %s",
                    proc.pid, QUIT_CONFIRM_GAP, exc,
                )
            if proc.poll() is None:
                log.info(
                    "%s (pid %d) still up after first QUIT, pressing again",
                    self.name, proc.pid,
                )
                try:
                    proc.stdin.write(b"QUIT\n")
                    proc.stdin.flush()
                except (BrokenPipeError, OSError) as exc:
                    log.debug(
                        "retroarch: second QUIT write failed for pid %d, likely already exiting: %s",
                        proc.pid, exc,
                    )
            try:
                proc.wait(timeout=QUIT_WAIT)
                self._forget()
                log.info("%s exited gracefully", self.name)
                return
            except subprocess.TimeoutExpired:
                log.warning(
                    "%s did not exit after QUIT, escalating to SIGTERM", self.name
                )
        self.stop()

    def stop(self) -> None:
        """Stop RetroArch, invalidating any in-flight deferred state load before the kill."""
        self._launch_seq += 1
        super().stop()
