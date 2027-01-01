"""Flycast (Sega Dreamcast) launcher.

Handles ROM resolution, save state via a graceful close request, and boot-time resume.

Flycast has no control socket and, unlike DuckStation, installs no
SIGTERM/SIGINT handler at all: a bare SIGTERM is a hard kill. Its only
graceful-shutdown path is SDL_QUIT (a window close request), which
`dc_exit()` turns into `unloadGame()`, and that is also the only place
`Dreamcast.AutoSaveState` gets written.

Getting a real SDL_QUIT out of it takes more than an xdotool window-close
command: `windowclose` is a raw XDestroyWindow, which never reaches SDL's own
event loop, and `windowquit`'s `_NET_CLOSE_WINDOW` is sent to the root window
for a window manager to pick up, and the session's compositor has no handler
for that message. What a window manager's Close action really sends is a
WM_PROTOCOLS ClientMessage carrying WM_DELETE_WINDOW, straight to the window,
so `stop()` sends exactly that itself, through the small libX11 helper in
`x11_close`. It needs no focus and no compositor keybind, so it also works
with selkies' keybinds turned off (`HARDEN_KEYBINDS=true`). Alt+F4 through
XTEST stays as a fallback for when the helper cannot run; on webstation 2.3.0
it did not close flycast even with the default keybinds (HOM-2118). After the
close request comes the base SIGTERM->SIGKILL escalation, the same
graceful-trigger-then-escalate shape shadPS4 uses for its IPC STOP command.

Session preferences (auto-load, auto-save, slot, fullscreen, and the optional
RetroAchievements enabled and hardcore flags when a login is pinned) ride
`-config section:key=value` transient overrides on the command line rather than
modifying `emu.cfg`. The section for the typed Dreamcast.* options is "config"
(that's the whole key, dot included; see core/cfg/option.cpp), not "Dreamcast"
as the key's own name might suggest. RetroAchievements credentials (`UserName`
and `Token` under `[achievements]`) are edited in place in `CONFIG_DIR/emu.cfg`
at mode 0600 and blanked on teardown, never passed through `-config`, so the
token never appears in the process command line.

Save state is a single deterministic file, `<rom-basename>.state`, in the
flat XDG data dir ($XDG_DATA_HOME/flycast or ~/.local/share/flycast, same
resolution flycast itself does). With slot pinned to 0 the broker can compute
that path itself instead of guessing at the newest or most-recently-changed
file in the directory.

That name is flycast's, not the broker's to pick, and it carries the rom's
basename alone: two discs sharing a basename in different folders (a region
or revision pair) write the same state file. So a confirmed write also
records a `<rom-basename>.state.rom` marker naming the rom it came from, the
same ownership trick duckstation.py uses on its flat savestates directory,
and a resume is refused when the marker names a different rom. A state with
no marker still loads, since an unidentified state is all the broker had
before.

VMU saves are loose files in the same flat data dir (vmu_save_A1.bin etc.,
shared across games by default), beside the arcade nvmem and eeprom files.
The whole directory ships as one save subtree rather than named files, since
nothing here otherwise separates VMU saves from savestates from a first-run
onboarding artifact. clear_working_slot() sweeps all of it at activate: none
of it is namespaced by title or by player, and it runs before the rom is even
known (activate resolves the rom, then clears the slot, then launches), so
anything left behind is handed to the next player as their own and swept into
their exit archive. The BIOS pair, emu.cfg and flycast's own subdirectories
stay; they belong to the container, not to a session.
"""

import logging
import os
import re
import stat
import subprocess
import sys
import time
from pathlib import Path, PurePosixPath
from typing import Optional, Union

from .. import firmware, imports
from . import rom_cache
from .base import (
    Emulator,
    RetroAchievementsLogin,
    base_launch_env,
    disc_number,
    remove_stale_temp,
    set_ini_keys,
    xdg_config_dir,
    xdg_data_dir,
)

log = logging.getLogger(__name__)

ROM_ROOT = Path(os.environ.get("ROM_ROOT", "/romm"))

FLYCAST_BIN = os.environ.get("FLYCAST_BIN", "/opt/flycast/AppRun")

CONFIG_DIR = xdg_config_dir("flycast")
"""Flycast's config directory (`$XDG_CONFIG_HOME/flycast`), where `emu.cfg` lives.

Not configurable, for the same reason as `DATA_DIR`: nothing on Flycast's
command line names it, so `launch` exports `XDG_CONFIG_HOME` to keep Flycast's
`emu.cfg` aligned with the file the broker pins and scrubs.
"""

DATA_DIR = xdg_data_dir("flycast")
"""Flycast's data directory, holding the VMU saves and the savestate.

Not configurable, and deliberately: nothing on Flycast's command line names it,
so an override would move only the tree the broker dumps and restores and leave
Flycast writing its own. That loses saves without reporting anything. `launch`
exports the root this resolved to instead.
"""
FLYCAST_LOG_PATH = Path(os.environ.get("FLYCAST_LOG_PATH", "/config/flycast.log"))

RA_FORCE_ENABLED = True
"""Whether to turn `[achievements] Enabled` on via `-config` when a login is pinned.

Left alone when no login is sent, so Flycast's own setting stays untouched.
"""

RA_PIN_HARDCORE: Optional[bool] = False
"""Value to pin `[achievements] HardcoreMode` to via `-config` when a login is pinned, or None.

False keeps save-state resume usable until per-user hardcore selection lands.
"""

_RA_SECTION = "achievements"
"""INI section in `emu.cfg` holding Flycast's RetroAchievements settings."""
_RA_USER_KEY = "UserName"
"""INI key in `[achievements]` holding the RetroAchievements username."""
_RA_TOKEN_KEY = "Token"
"""INI key in `[achievements]` holding the RetroAchievements Connect token."""
_RA_CREDENTIAL_KEYS_LOWER = frozenset({b"username", b"token"})
"""Lowercased key names checked when deciding whether `emu.cfg` still holds a login."""

# Discs flycast boots, best first, so a folder holding several candidates
# picks the compressed image over the raw one beside it. .elf is homebrew;
# flycast's own CLI parser flips bios.UseReios on for it automatically.
ROM_EXTENSIONS = (".chd", ".gdi", ".cdi", ".cue", ".elf")
_ROM_SEARCH_GLOBS = ("*", "*/*")

_XDOTOOL = os.environ.get("XDOTOOL_BIN", "xdotool")
_X11_CLOSE = Path(__file__).with_name("x11_close.py")
"""The WM_DELETE_WINDOW helper `_close_request` runs as its own process."""
# Window lookups, tried in order. The WM_CLASS search comes first: on the
# webstation 2.3.0 image (Xwayland under selkies-wm) the window's WM_CLASS is
# "flycast" but `xdotool search --name` matches nothing, even though the title
# is "Flycast - <game title>" (HOM-2075). The title search stays as a fallback
# for images where the class differs. Every hit is still confirmed by pid.
_WINDOW_SEARCHES = (("--class", "flycast"), ("--name", "^Flycast"))


def _pick_rom_file(candidates: list[Path], base: Path) -> Optional[Path]:
    ranked = []
    for p in candidates:
        if p.name.startswith("."):
            continue
        ext = p.suffix.lower()
        if ext not in ROM_EXTENSIONS:
            continue
        try:
            if not p.is_file():
                continue
            real = p.resolve()
            rel = p.relative_to(base)
        except (OSError, ValueError) as exc:
            log.debug("skipping rom candidate %s: %s", p, exc)
            continue
        if not real.is_relative_to(ROM_ROOT):
            continue
        ranked.append(
            (disc_number(rel), ROM_EXTENSIONS.index(ext), len(rel.parts), p.name.lower(), real)
        )
    if not ranked:
        return None
    return min(ranked)[4]


UNTRUSTED_SUFFIX = ".untrusted"
"""Suffix a resume state is renamed with when a force-killed exit leaves it unusable.

The file is only suspected of being torn, never known to be, so it is set
aside under this name rather than deleted. It stops matching `*.state`, so
neither `clear_working_slot` nor a resume can pick it up, and it rides the
save archive as ordinary save data (see `save_file_kind`), which is what
makes it recoverable at all: DATA_DIR itself does not outlive the container.
"""

OWNER_SUFFIX = ".rom"
"""Suffix of the marker file recording which rom a resume state belongs to.

The marker sits beside the state it names, holds the booted rom's resolved
path, and rides the save archive with it. It does not match `*.state`, so it
is never mistaken for a state.
"""

BIOS_FILES = ("dc_boot.bin", "dc_flash.bin")
"""The Dreamcast BIOS pair Flycast reads from DATA_DIR, which firmware sync places."""

CONTAINER_FILES = frozenset({*BIOS_FILES, "emu.cfg"})
"""DATA_DIR entries that belong to the container rather than to a session.

The Dreamcast BIOS pair is uploaded once during setup and every session needs
it, and emu.cfg holds the graphics, audio and controller preferences the
desktop session set. Everything else in the flat data dir is one player's
progress, so `clear_working_slot` sweeps it and leaves these three, and
`dump_excluded_paths` leaves all three out of the exit archive.
"""


def _emu_cfg() -> Path:
    """The `emu.cfg` file Flycast reads and writes under `CONFIG_DIR`.

    Returns:
        `CONFIG_DIR / "emu.cfg"`.
    """
    return CONFIG_DIR / "emu.cfg"


def _has_nonempty_ra_credentials(data: bytes) -> bool:
    """Whether raw `emu.cfg` bytes hold a non-empty `UserName` or `Token` under `[achievements]`.

    Uses the same BOM, CRLF, section, comment, and case-insensitive key matching
    rules as `set_ini_keys` so already-blank files are left untouched and
    `clear_ra_login` stays idempotent.

    Args:
        data: Raw bytes of `emu.cfg`.

    Returns:
        True when any `UserName` or `Token` entry inside `[achievements]` has a
        non-empty value.
    """
    section_lower = _RA_SECTION.encode("utf-8").lower()
    in_target = False
    for idx, raw_line in enumerate(data.split(b"\n")):
        if idx == 0 and raw_line.startswith(b"\xef\xbb\xbf"):
            raw_line = raw_line[3:]
        if raw_line.endswith(b"\r"):
            raw_line = raw_line[:-1]
        stripped = raw_line.strip(b" \t")
        if stripped.startswith(b"[") and stripped.endswith(b"]") and b"]" not in stripped[1:-1]:
            in_target = stripped[1:-1].lower() == section_lower
            continue
        if not in_target or not stripped or stripped.startswith((b"#", b";")) or b"=" not in raw_line:
            continue
        raw_key, _, raw_value = raw_line.partition(b"=")
        if raw_key.strip(b" \t").lower() in _RA_CREDENTIAL_KEYS_LOWER and raw_value.strip(b" \t"):
            return True
    return False


def _pin_ra_login(login: Optional[RetroAchievementsLogin]) -> None:
    """Pin `login` into `emu.cfg` at mode 0600, or blank any existing login when `login` is None.

    When `login` is None and `emu.cfg` does not exist or already holds no
    credentials, the file is left untouched. Any read or write error propagates
    so `launch` aborts before spawning the emulator on a stale login.

    Args:
        login: The controlling player's RetroAchievements login, or None.

    Raises:
        OSError: When reading, writing, or replacing `emu.cfg` fails.
        ValueError: When a credential contains a forbidden INI control character.
    """
    cfg = _emu_cfg()
    remove_stale_temp(cfg)
    if login is not None:
        set_ini_keys(
            cfg,
            _RA_SECTION,
            {_RA_USER_KEY: login.username, _RA_TOKEN_KEY: login.token},
            mode=0o600,
        )
        return
    try:
        data = cfg.read_bytes()
    except FileNotFoundError:
        return
    if _has_nonempty_ra_credentials(data):
        set_ini_keys(cfg, _RA_SECTION, {_RA_USER_KEY: "", _RA_TOKEN_KEY: ""}, mode=0o600)


def _blank_ra_login() -> None:
    """Blank RetroAchievements credentials in `emu.cfg` and remove leftover temp files.

    Idempotent and never raises: missing files and already-blank files are left
    untouched, and any I/O failure is logged with the file path only, never a
    credential value.
    """
    cfg = _emu_cfg()
    remove_stale_temp(cfg)
    try:
        data = cfg.read_bytes()
    except FileNotFoundError:
        return
    except OSError as exc:
        log.warning("ra login: could not read %s to clear it: %s", cfg, exc)
        return
    if not _has_nonempty_ra_credentials(data):
        return
    try:
        set_ini_keys(cfg, _RA_SECTION, {_RA_USER_KEY: "", _RA_TOKEN_KEY: ""}, mode=0o600)
    except OSError as exc:
        log.warning("ra login: could not clear %s: %s", cfg, exc)
        return
    log.info("ra login: cleared the pinned login from %s", cfg)


def _is_quarantined(name: str) -> bool:
    """Whether a DATA_DIR entry is a set-aside resume state or that state's marker."""
    return name.endswith(UNTRUSTED_SUFFIX) or name.endswith(UNTRUSTED_SUFFIX + OWNER_SUFFIX)


STATE_WAIT = float(os.environ.get("FLYCAST_STATE_WAIT", "30.0"))
"""Seconds a shutdown save gets to land on disk (env `FLYCAST_STATE_WAIT`, default 30)."""
STATE_STABLE = float(os.environ.get("FLYCAST_STATE_STABLE", "1.5"))
"""Seconds size and mtime must both hold still before a state counts as written.

From env `FLYCAST_STATE_STABLE`, default 1.5. Long enough that a stalled
write does not read as a finished one on a loaded host.
"""


def _state_path_for(rom_path: Path) -> Path:
    """The resume state Flycast writes on exit and auto-loads on boot for one rom.

    Args:
        rom_path: The booted rom.

    Returns:
        `<rom stem>.state` in DATA_DIR.
    """
    return DATA_DIR / f"{rom_path.stem}.state"


def _rom_identity(rom: Path) -> str:
    """The rom identity an owner marker records.

    Args:
        rom: The disc image or file the session booted.

    Returns:
        The resolved absolute path as text, with a ROM cache copy mapped back
        to its ROM_ROOT path, so the same disc matches across
        sessions while two discs sharing a basename stay distinct.
    """
    try:
        return str(rom_cache.logical(rom.resolve()))
    except OSError as exc:
        log.warning("could not resolve %s for its state marker: %s", rom, exc)
        return str(rom)


def _owner_marker(state: Path) -> Path:
    """The owner marker path belonging to a resume state."""
    return state.with_name(state.name + OWNER_SUFFIX)


def _state_owner(state: Path) -> Optional[str]:
    """The rom identity recorded for a resume state.

    Args:
        state: The resume state to look up.

    Returns:
        The identity in its marker, or None when the state carries no
        readable marker.
    """
    marker = _owner_marker(state)
    try:
        recorded = marker.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        log.debug("no state marker at %s, treating %s as unmarked", marker, state.name)
        return None
    except (OSError, ValueError) as exc:
        log.warning("could not read the state marker %s: %s", marker, exc)
        return None
    return recorded or None


def _write_owner_marker(state: Path, rom: Optional[Path]) -> None:
    """Record which rom wrote a resume state, so a later resume can identify it.

    A failure is logged and stepped over: an unmarked state still ships in
    the archive and still resumes, so the cost is a resume that stays as
    ambiguous as it was before markers existed, not lost progress.

    Args:
        state: The resume state this exit confirmed.
        rom: The rom the session booted, or None when no launch on this
            object recorded one.
    """
    if rom is None:
        log.warning("no rom recorded for this session, leaving %s unmarked", state.name)
        return
    marker = _owner_marker(state)
    try:
        marker.write_text(_rom_identity(rom) + "\n", encoding="utf-8")
    except OSError as exc:
        log.warning("could not mark %s as belonging to %s: %s", state.name, rom, exc)
    else:
        log.info("marked resume state %s as belonging to %s", state.name, rom)


def _state_belongs_to(state: Path, rom: Path) -> bool:
    """Whether a resume state may be loaded for the rom about to boot.

    Flycast names the state after the rom's basename alone, so a region or
    revision pair in two folders writes the same filename. The marker the
    last confirmed exit left is what tells them apart, and it is matched
    exactly. A state with no marker is still taken, which is what carries
    archives written before markers existed.

    Args:
        state: The resume state found for this rom's basename.
        rom: The rom about to boot.

    Returns:
        True when the state is unmarked or marked for this exact rom.
    """
    owner = _state_owner(state)
    if owner is None or owner == _rom_identity(rom):
        return True
    log.warning(
        "resume state %s is marked for %s, not %s, booting clean", state.name, owner, rom
    )
    return False


def _state_is_loadable(path: Path) -> bool:
    """Whether a resume state is worth pointing Dreamcast.AutoLoadState at.

    A zero-byte state is what an interrupted write or a truncated restore
    leaves behind, and flycast auto-loading one gives the player a dead boot
    instead of the fresh start it would otherwise have had.

    Args:
        path: The resume state to check.

    Returns:
        True when the file is a regular file holding any data at all.
    """
    try:
        st = path.stat()
    except FileNotFoundError:
        log.debug("no resume state at %s, nothing to load", path)
        return False
    except OSError as exc:
        log.warning("could not check the resume state at %s: %s", path, exc)
        return False
    return stat.S_ISREG(st.st_mode) and st.st_size > 0


def _wait_for_state_write(
    path: Path, before: Optional[tuple[int, float]], deadline: float
) -> Optional[tuple[int, float]]:
    """Poll a resume state until this exit's write settles, or the deadline passes.

    The process being gone is not proof the state is whole: flycast writes it
    from `unloadGame()` on its way out, and the broker zips DATA_DIR into the
    upload archive the moment `save_and_exit` returns, so a single stat taken
    the instant the pid dies can measure a half-flushed file and ship it to
    RomM as the player's progress. A write therefore only counts once the file
    differs from `before`, is non-empty, and has held both size and mtime still
    for `STATE_STABLE`. Size alone over one sample is not enough, and neither
    is a stalled writer's steady size over a short window.

    Args:
        path: The resume state this exit should have written.
        before: `(size, mtime)` the state carried before the exit, or None when
            there was no state then.
        deadline: `time.monotonic` value to give up at.

    Returns:
        The settled `(size, mtime)`, or None when nothing was written, nothing
        changed, or the write never settled in time.
    """
    POLL_SECS = 0.1
    last: Optional[tuple[int, float]] = None
    stable_since = 0.0
    reason = ""
    stat_error_logged = False
    while True:
        try:
            st = path.stat()
        except OSError as exc:
            cur = None
            if not stat_error_logged:
                stat_error_logged = True
                log.warning(
                    "could not stat resume state %s while waiting for its write: %s", path, exc
                )
        else:
            cur = (st.st_size, st.st_mtime)
        if cur is None:
            reason = "no resume state written during shutdown"
        elif cur == before:
            reason = "resume state unchanged, exit may not have saved"
        else:
            reason = "resume state never finished writing before the deadline"
            if cur != last:
                last = cur
                stable_since = time.monotonic()
            elif cur[0] > 0 and time.monotonic() - stable_since >= STATE_STABLE:
                log.info("resume state write complete: %s (%d bytes)", path.name, cur[0])
                return cur
        if time.monotonic() >= deadline:
            break
        time.sleep(POLL_SECS)
    if last is None:
        log.warning("%s: %s", reason, path)
    else:
        log.warning("%s: %s (%d bytes)", reason, path, last[0])
    return None


VMU_IMAGE_BYTES = 131072
"""The size of a raw VMU image, which is what Flycast mounts: 256 blocks of 512 bytes."""

DEFAULT_VMU = "vmu_save_A1.bin"
"""The VMU a memory-card import fills when its name picks none: controller A's first socket."""

NVMEM_NAME = "dc_nvmem.bin"
"""The Dreamcast's writable system flash (clock, language, and so on), as the Flycast binary names it."""

_VMU_NAME = re.compile(r"vmu_save_([A-D])([12])\.bin", re.IGNORECASE | re.ASCII)
"""A VMU image name: controller port A to D, socket 1 or 2."""

_STATE_NAME = re.compile(r"[^/]+\.state", re.IGNORECASE | re.ASCII)
"""A resume state's file name."""

_CONVERTIBLE_SUFFIXES = frozenset({".vms", ".vmi", ".dci", ".dcm"})
"""VMU export formats: each holds a save, but not as the raw image Flycast mounts."""

_SAVE_EXPECTED = f"a raw {VMU_IMAGE_BYTES}-byte vmu_save_<A-D><1-2>.bin, or {NVMEM_NAME}, as a single file"
"""The `expected` text on every refusal Flycast's own hook gives a `save` member."""
_STATE_EXPECTED = "one non-empty .state file, as a single file"
"""The `expected` text on every refusal Flycast's own hook gives a `state` member."""
_CARD_EXPECTED = f"one raw {VMU_IMAGE_BYTES}-byte VMU image"
"""The `expected` text on every refusal Flycast's own hook gives a `memcard` member."""


def _vmu_name(leaf: str) -> Optional[str]:
    """Spell a VMU image name the way Flycast writes it.

    Args:
        leaf: A file name.

    Returns:
        `vmu_save_<port><socket>.bin` with the port upper-cased, or None when
        `leaf` names no VMU.
    """
    m = _VMU_NAME.fullmatch(leaf)
    return f"vmu_save_{m.group(1).upper()}{m.group(2)}.bin" if m else None


def _foreign_format(
    member: imports.ImportMember, leaf: str, expected: str
) -> Optional[imports.ImportRefusal]:
    """Refuse a save in a format Flycast does not mount, naming the format.

    Args:
        member: The member.
        leaf: Its file name.
        expected: The accepted shape, in words.

    Returns:
        `source_incompatible` for a RetroArch file, `needs_conversion` for a
        VMU export format, or None when the name is neither.
    """
    suffix = PurePosixPath(leaf).suffix.lower()
    if suffix == ".srm":
        return imports.ImportRefusal(
            "source_incompatible", member.name, expected, detail="a RetroArch save file"
        )
    if suffix in _CONVERTIBLE_SUFFIXES:
        return imports.ImportRefusal(
            "needs_conversion",
            member.name,
            expected,
            detail=f"{suffix} is a VMU export format; convert it to a raw {VMU_IMAGE_BYTES}-byte image",
        )
    return None


def _place_vmu(
    member: imports.ImportMember, name: str, expected: str
) -> Union[imports.Placement, imports.ImportRefusal]:
    """Place a raw VMU image in the data dir under a canonical name.

    Args:
        member: The member.
        name: The canonical `vmu_save_<port><socket>.bin` it lands as.
        expected: The accepted shape, in words.

    Returns:
        The placement, or `unrecognised_layout` when the member is not a raw image's size.
    """
    if member.size != VMU_IMAGE_BYTES:
        return imports.ImportRefusal(
            "unrecognised_layout",
            member.name,
            expected,
            detail=f"a raw VMU image is {VMU_IMAGE_BYTES} bytes, this one is {member.size}",
        )
    return imports.Placement(member, PurePosixPath(DATA_DIR.name, name))


def _place_save(member: imports.ImportMember) -> Union[imports.Placement, imports.ImportRefusal]:
    """Place a `save` member: a VMU image or the system flash.

    Args:
        member: The member.

    Returns:
        The placement, or a refusal.
    """
    if len(member.parts) != 1:
        return imports.ImportRefusal(
            "unrecognised_layout", member.name, _SAVE_EXPECTED, detail="expected a single file"
        )
    leaf = member.parts[0]
    foreign = _foreign_format(member, leaf, _SAVE_EXPECTED)
    if foreign is not None:
        return foreign
    vmu = _vmu_name(leaf)
    if vmu is not None:
        return _place_vmu(member, vmu, _SAVE_EXPECTED)
    if leaf.lower() == NVMEM_NAME:
        if member.size == 0:
            return imports.ImportRefusal(
                "incomplete_unit", member.name, _SAVE_EXPECTED, detail="the file is empty"
            )
        return imports.Placement(member, PurePosixPath(DATA_DIR.name, NVMEM_NAME))
    if leaf in CONTAINER_FILES or leaf.endswith(OWNER_SUFFIX) or _is_quarantined(leaf):
        # Placed as named so the plan check refuses it as protected_destination,
        # which tells the player more than "not recognised" would.
        return imports.Placement(member, PurePosixPath(DATA_DIR.name, leaf))
    if _STATE_NAME.fullmatch(leaf):
        return imports.ImportRefusal(
            "unrecognised_layout",
            member.name,
            _SAVE_EXPECTED,
            detail="a Flycast resume state: declare it as kind state",
        )
    return imports.ImportRefusal("unrecognised_layout", member.name, _SAVE_EXPECTED)


def _place_card(member: imports.ImportMember) -> Union[imports.Placement, imports.ImportRefusal]:
    """Place a `memcard` member: one raw VMU image, in the socket its name picks or in A1.

    Args:
        member: The member.

    Returns:
        The placement, or a refusal.
    """
    if len(member.parts) != 1:
        return imports.ImportRefusal(
            "unrecognised_layout", member.name, _CARD_EXPECTED, detail="expected a single file"
        )
    leaf = member.parts[0]
    foreign = _foreign_format(member, leaf, _CARD_EXPECTED)
    if foreign is not None:
        return foreign
    return _place_vmu(member, _vmu_name(leaf) or DEFAULT_VMU, _CARD_EXPECTED)


def _place_state(
    member: imports.ImportMember, ctx: imports.ImportCtx
) -> Union[imports.Placement, imports.ImportRefusal]:
    """Place a `state` member as the booted rom's resume state, with its owner marker.

    Flycast auto-loads only `<rom stem>.state`, and the broker only asks it to
    when the marker beside the state names the rom, so the member is renamed
    and the marker written as a sidecar.

    Args:
        member: The member.
        ctx: The launch context; its `rom_file` names the state.

    Returns:
        The placement, or a refusal.
    """
    rom_file = ctx.rom_file
    if rom_file is None:
        return imports.ImportRefusal(
            "destination_unresolvable",
            member.name,
            _STATE_EXPECTED,
            detail="no rom file to name the state after",
        )

    def rename(leaf: str) -> str:
        """Name the state after the rom, whatever the member was called.

        Args:
            leaf: The member's file name; unused.

        Returns:
            `<rom stem>.state`, the only name Flycast auto-loads.
        """
        return _state_path_for(rom_file).name

    dest = imports.place_single_file(
        member,
        subtree=DATA_DIR.name,
        pattern=_STATE_NAME,
        rename=rename,
        expected=_STATE_EXPECTED,
        nonempty=True,
        # The marker's name is the state's plus `.rom`, and it is written only
        # after the working slot is cleared, so the state leaves room for it.
        max_component_bytes=255 - len(imports.OWNER_MARKER_SUFFIX),
    )
    if isinstance(dest, imports.ImportRefusal):
        return dest
    return imports.Placement(member, dest, (imports.owner_marker_sidecar(dest, rom_file),))


class Flycast(Emulator):
    """Exit-only Flycast (Sega Dreamcast) launcher.

    Save state is triggered by a graceful window-close request
    (WM_DELETE_WINDOW) rather than a control socket, since Flycast has no other clean shutdown
    path; see the module docstring for the full hardware/protocol rationale.
    """

    name = "flycast"
    rom_cacheable = True
    display_name = "Flycast"
    save_root = DATA_DIR.parent
    # DATA_DIR itself: VMU saves and the savestate both sit loose at its
    # root, with nothing else here to split them into named subtrees.
    save_subtrees = (DATA_DIR.name,)
    clears_stale_saves = True
    rom_extensions = ROM_EXTENSIONS
    log_path = FLYCAST_LOG_PATH
    # The window-close request goes through the SDL event loop into
    # dc_exit(); give it room before escalating to a SIGTERM that flycast
    # has no handler for and which would skip AutoSaveState entirely.
    term_timeout = float(os.environ.get("FLYCAST_STOP_WAIT", "20"))

    def __init__(self) -> None:
        """Initialize the emulator with no ROM or RetroAchievements login loaded yet."""
        super().__init__()
        self._rom_path: Optional[Path] = None
        self._ra_login: Optional[RetroAchievementsLogin] = None

    @property
    def dump_excluded_paths(self) -> frozenset[str]:
        """Leave container-owned files (`emu.cfg` and the BIOS pair) out of the exit archive.

        Returns:
            Root-relative posix paths under `DATA_DIR.name` for every entry in
            `CONTAINER_FILES`. Built from `DATA_DIR` on each call so tests
            patching `DATA_DIR` stay in sync.
        """
        return frozenset(f"{DATA_DIR.name}/{name}" for name in CONTAINER_FILES)

    def apply_ra_login(self, login: Optional[RetroAchievementsLogin]) -> None:
        """Hold the player's RetroAchievements login for `launch` to pin in `emu.cfg`.

        Args:
            login: The controlling player's login, or None to blank any existing login.
        """
        self._ra_login = login

    @classmethod
    def clear_ra_login(cls) -> None:
        """Blank the RetroAchievements credentials in `emu.cfg`; see `_blank_ra_login`."""
        _blank_ra_login()

    def save_file_kind(self, rel: str) -> str:
        """Classify an archive member for the manifest.

        Flycast keeps the savestate loose beside the VMU images, so the
        subtree-based default cannot split them; the `.state` suffix can.

        Args:
            rel: The member path, relative to `save_root` and posix-separated.

        Returns:
            `state` for the savestate, `save` for everything else.
        """
        return "state" if rel.lower().endswith(".state") else "save"

    def firmware_targets(self, source: "firmware.Source") -> list["firmware.Target"]:
        """The Dreamcast BIOS pair, in DATA_DIR, where Flycast looks for it.

        A file is matched by the names its hash is known by; when none of
        those is one of the pair, by its uploaded name. Only `dc_boot.bin` and
        `dc_flash.bin` are taken.
        Both are in `CONTAINER_FILES`, so `clear_working_slot` keeps them.

        Args:
            source: The firmware file.

        Returns:
            The target, or none for any other file.
        """
        wanted = {name.lower() for name in firmware.known_names(source)}
        matched = [name for name in BIOS_FILES if name in wanted]
        if not matched:
            matched = [name for name in BIOS_FILES if name == source.name.lower()]
        return [firmware.Target(DATA_DIR, PurePosixPath(name)) for name in matched]

    def import_spec(self) -> imports.ImportSpec:
        """Declare what Flycast takes: VMU and flash saves, raw VMU cards, and one resume state.

        The state rides the archive and resumes through `save.resume_slot`,
        like the one the broker saves on exit. There is still no mid-session
        save or load, so `supports_states` stays False.

        Returns:
            The spec. Its paths follow DATA_DIR, so it is built on every call.
        """
        data = DATA_DIR.name
        return imports.ImportSpec(
            kinds=(
                imports.KindSpec("save", ("vmu_save_<A-D><1-2>.bin", NVMEM_NAME)),
                imports.KindSpec(
                    "state", ("<name>.state",), requires_resume_slot=True, max_members=1, counts_v1=True
                ),
                imports.KindSpec("memcard", (f"raw {VMU_IMAGE_BYTES}-byte VMU image",)),
            ),
            state_channel="archive",
            # The BIOS pair and emu.cfg are the container's. `*.rom` covers every
            # owner marker, including a set-aside state's: only the broker writes one.
            protected=(
                *(f"{data}/{name}" for name in sorted(CONTAINER_FILES)),
                f"*{OWNER_SUFFIX}",
                f"*{UNTRUSTED_SUFFIX}",
            ),
        )

    def place_import(
        self, member: imports.ImportMember, spec: imports.ImportSpec, ctx: imports.ImportCtx
    ) -> Union[imports.Placement, imports.ImportRefusal]:
        """Place one declared member in the flat data dir.

        Args:
            member: The member, already past the kind gate.
            spec: This emulator's spec.
            ctx: The launch context.

        Returns:
            The placement, or a refusal.
        """
        if member.kind == "state":
            return _place_state(member, ctx)
        if member.kind == "memcard":
            return _place_card(member)
        return _place_save(member)

    def resolve_rom_file(self, path: Path) -> Optional[Path]:
        """Resolve a ROM path to a single playable disc image or file.

        A pattern that cannot be walked (an unreadable subdirectory, a broken
        mount) costs only what that pattern would have contributed: the
        candidates already found still rank, since reporting a title
        unbootable over one bad directory is worse than booting the best of
        what could be read.

        Args:
            path: A direct file path, or a folder searched up to one level
                deep for the best candidate, ranked by disc number,
                extension preference, and path depth.

        Returns:
            The resolved file path, or None if no suitable candidate was
            found.
        """
        if path.is_file():
            return path
        if not path.is_dir():
            return None
        candidates: list[Path] = []
        for pattern in _ROM_SEARCH_GLOBS:
            try:
                candidates.extend(path.glob(pattern))
            except OSError as exc:
                log.warning("rom search %r under %s failed: %s", pattern, path, exc)
        picked = _pick_rom_file(candidates, path)
        if picked is not None:
            log.debug("resolved rom directory %s to %s", path, picked)
        return picked

    def _xdotool(self, *args: str) -> Optional[str]:
        """Run xdotool, returning its stdout, or None if it failed."""
        try:
            result = subprocess.run(
                [_XDOTOOL, *args],
                env=base_launch_env(),
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            log.warning("xdotool %s failed: %s", " ".join(args), exc)
            return None
        if result.returncode != 0:
            log.warning("xdotool %s: %s", " ".join(args), result.stderr.strip())
            return None
        return result.stdout

    def _window(self) -> Optional[str]:
        """The window id belonging to this launch's own process, or None.

        Searched by WM_CLASS first, then by title (see `_WINDOW_SEARCHES`),
        and every hit is confirmed by pid rather than trusting the first
        match, since the close request acts on whatever id comes back and a stray match
        would close the wrong thing instead of just failing a hotkey. The
        title search only runs when the class search confirms nothing.
        """
        proc = self._proc
        if proc is None:
            return None
        for option, pattern in _WINDOW_SEARCHES:
            out = self._xdotool("search", option, pattern)
            if out is None:
                continue
            for win_id in out.split():
                pid = self._xdotool("getwindowpid", win_id)
                if pid is not None and pid.strip() == str(proc.pid):
                    return win_id
        log.warning("no flycast window found for pid %s", proc.pid)
        return None

    def _send_wm_delete(self, win_id: str) -> bool:
        """Send the window a WM_DELETE_WINDOW close request through `x11_close`.

        The helper runs as its own process: Xlib's default error handler exits
        whatever process hits an X error such as BadWindow, and that must be
        the helper, not the broker.

        Args:
            win_id: Window id already confirmed to belong to this launch.

        Returns:
            True when the helper reported the event sent.
        """
        try:
            result = subprocess.run(
                [sys.executable, "-I", str(_X11_CLOSE), win_id],
                env=base_launch_env(),
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            log.warning("WM_DELETE_WINDOW to %s failed: %s", win_id, exc)
            return False
        if result.returncode != 0:
            log.warning(
                "WM_DELETE_WINDOW to %s failed (exit %s): %s",
                win_id,
                result.returncode,
                result.stderr.strip(),
            )
            return False
        log.info("sent WM_DELETE_WINDOW to %s window %s", self.name, win_id)
        return True

    def _send_alt_f4(self, win_id: str) -> bool:
        """Activate the emulator's own window and send it Alt+F4.

        The fallback when WM_DELETE_WINDOW cannot be sent. The keystroke goes
        through XTEST (no `key --window`) on purpose: Alt+F4 is a compositor
        keybind, and the compositor only acts on input that reaches the seat.
        XTEST lands on whatever holds focus, so focus is read back and the
        request is abandoned when a different window owns it, rather than
        closing something the player did not ask to close. On webstation 2.3.0
        this did not close flycast even with the default keybinds (HOM-2118),
        so it is a best effort only.

        Args:
            win_id: Window id already confirmed to belong to this launch.

        Returns:
            True when the keystroke was sent, False when the window could not
            be activated or a different window holds focus.
        """
        if self._xdotool("windowactivate", "--sync", win_id) is None:
            return False
        active = (self._xdotool("getactivewindow") or "").strip()
        if active and active != win_id:
            log.warning(
                "%s window %s did not take focus (active window is %s), skipping the close request",
                self.name,
                win_id,
                active,
            )
            return False
        if not active:
            log.debug("could not read the active window, trusting the synced activate of %s", win_id)
        return self._xdotool("key", "--clearmodifiers", "alt+F4") is not None

    def _close_request(self, win_id: str) -> bool:
        """Ask the emulator's own window to close, the way a window manager would.

        WM_DELETE_WINDOW goes straight to the window, so it needs neither focus
        nor any compositor keybind and works with `HARDEN_KEYBINDS=true` too.
        Alt+F4 is tried only when that cannot be sent.

        Args:
            win_id: Window id already confirmed to belong to this launch.

        Returns:
            True when a close request was sent.
        """
        if self._send_wm_delete(win_id):
            return True
        log.warning("falling back to Alt+F4 for %s window %s", self.name, win_id)
        return self._send_alt_f4(win_id)

    def launch(self, rom_path: Path, resume_slot: Optional[int]) -> None:
        """Stop any running instance, pin or blank RA credentials, and launch Flycast.

        Args:
            rom_path: The resolved disc image or file to boot.
            resume_slot: If not None and a loadable resume state claimed by
                this rom exists, enable auto-load on boot; otherwise boot
                fresh.
        """
        login = self._ra_login
        self._ra_login = None
        self.stop()
        self._rom_path = rom_path
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        _pin_ra_login(login)

        resume_path = _state_path_for(rom_path) if resume_slot is not None else None
        config_opts = [
            "config:Dreamcast.AutoSaveState=yes",
            "config:Dreamcast.SavestateSlot=0",
            "window:fullscreen=yes",
        ]
        if resume_path is not None:
            if not _state_is_loadable(resume_path):
                log.warning("resume requested but no resume state at %s", resume_path)
            elif _state_belongs_to(resume_path, rom_path):
                config_opts.append("config:Dreamcast.AutoLoadState=yes")
        if login is not None:
            if RA_FORCE_ENABLED:
                config_opts.append("achievements:Enabled=yes")
            if RA_PIN_HARDCORE is not None:
                config_opts.append(
                    f"achievements:HardcoreMode={'yes' if RA_PIN_HARDCORE else 'no'}"
                )

        # -config carries settings, not paths, so nothing on the command line
        # names the config or data dirs and Flycast resolves them itself.
        # Export both roots the broker resolved so the emu.cfg just pinned and
        # the tree the broker dumps and restores are the ones this launch uses.
        env = base_launch_env()
        # Force SDL onto Xwayland so xdotool and x11_close can find the window
        # and deliver WM_DELETE_WINDOW (SDL_QUIT) for a clean VMU/state flush.
        env["SDL_VIDEODRIVER"] = "x11"
        env["XDG_CONFIG_HOME"] = str(CONFIG_DIR.parent)
        env["XDG_DATA_HOME"] = str(DATA_DIR.parent)
        log.info(
            "launching flycast (rom=%s, resume_slot=%s, config=%s, data=%s)",
            rom_path,
            resume_slot,
            CONFIG_DIR,
            DATA_DIR,
        )
        self._spawn([FLYCAST_BIN, "-config", ",".join(config_opts), str(rom_path)], env)

    def stop(self) -> None:
        """Request a graceful exit with a window close request, then escalate if it does not take.

        Sends the emulator's own window a close request (see
        `_close_request`) to trigger Flycast's only clean-shutdown path
        (SDL_QUIT). Falls back to the base class's SIGTERM/SIGKILL escalation
        if no window can be found, no close request can be sent, or the
        process has not exited within term_timeout.
        """
        proc = self._proc
        if proc is not None and proc.poll() is None:
            win_id = self._window()
            if win_id is not None and self._close_request(win_id):
                try:
                    proc.wait(timeout=self.term_timeout)
                    self._forget()
                    log.info("%s exited gracefully after a close request", self.name)
                    return
                except subprocess.TimeoutExpired:
                    log.warning(
                        "%s did not exit after a close request, escalating to SIGTERM", self.name
                    )
        super().stop()

    def clear_working_slot(self, excluded: tuple[str, ...] = ()) -> None:
        """Drop every session-owned file left in DATA_DIR before a restore.

        Resume states, their owner markers, VMU images, arcade nvmem and
        eeprom all sit loose in one flat directory, none of them namespaced
        by title or by player, and this runs before the rom is even known
        (activate resolves the rom, clears the slot, then launches). A
        leftover would either outrank its incoming archive member by mtime
        and get skipped by extract_save_archive's newer-file guard, or, with
        no member to replace it at all, be handed to the next player and
        swept into their exit archive as their own progress. Anything still
        here belongs to a session that already exited, so dropping it all is
        the same trade-off DuckStation's clear_working_slot makes.

        `CONTAINER_FILES` and subdirectories (flycast's controller mappings)
        are left: they are container setup, not one session's data. So are
        states set aside under `UNTRUSTED_SUFFIX`, which can be the only copy
        of that progress and which no resume can pick up anyway.

        Args:
            excluded: Subtrees carried by the whole-card routes. Flycast names
                no memory card subtree, so this is always empty.
        """
        if not DATA_DIR.is_dir():
            return
        try:
            entries = list(DATA_DIR.iterdir())
        except OSError as exc:
            log.warning("could not list %s to clear the working slot: %s", DATA_DIR, exc)
            return
        for stale in entries:
            if stale.name in CONTAINER_FILES or _is_quarantined(stale.name):
                continue
            if stale.is_dir():
                log.debug("leaving the %s directory in place", stale.name)
                continue
            try:
                stale.unlink()
                log.info("cleared stale save data %s", stale.name)
            except OSError as exc:
                log.warning("could not clear stale save data %s: %s", stale.name, exc)

    def _set_aside_untrusted_state(self, path: Path) -> None:
        """Rename a resume state that a force-killed exit may have torn, marker and all.

        Size and mtime are all the broker has to judge a state by, and that
        is enough to refuse to resume from one but not enough to destroy the
        only copy of a player's progress, so the file is moved to a
        `UNTRUSTED_SUFFIX` sidecar instead of unlinked. A previous sidecar
        for the same rom is replaced, which bounds the leftovers at one per
        title. The owner marker travels with it: left behind it would claim
        the next state flycast writes under the same basename.

        Args:
            path: The resume state to move aside.
        """
        aside = path.with_name(path.name + UNTRUSTED_SUFFIX)
        try:
            path.replace(aside)
        except OSError as exc:
            log.warning("could not set aside untrusted resume state at %s: %s", path, exc)
            return
        log.warning("set aside untrusted resume state at %s as %s", path, aside.name)
        marker = _owner_marker(path)
        if not marker.exists():
            return
        try:
            marker.replace(_owner_marker(aside))
        except OSError as exc:
            log.warning("could not set aside the state marker %s: %s", marker, exc)

    def save_and_exit(self, slot: Optional[int]) -> dict:
        """Stop the emulator and report whether this exit actually saved state.

        A state the exit may have torn is not reported and not resumed from,
        but it is kept: `_set_aside_untrusted_state` renames it rather than
        deleting it. That quarantine does not depend on `slot`, since
        AutoSaveState is on for every launch and the caller dumps DATA_DIR by
        mtime whether or not a slot was asked for.

        Args:
            slot: The resume slot to report on. If None, a torn state is
                still caught and set aside, but a good one is not waited for
                or reported.

        Returns:
            A dict with "state_saved" (bool), "state_slot" (the given
            slot), and "state_file" (a dict of the trusted state file's
            path, size, and mtime, or None). A state file is only trusted
            when the process was not force-killed (no SIGTERM/SIGKILL
            escalation) and its size or mtime changed during this exit and
            then settled, per `_wait_for_state_write`. Returning is what
            releases the caller to zip DATA_DIR, so waiting for the write to
            settle here is what keeps a torn state out of the archive.
        """
        saved = False
        state_file = None
        was_alive = self.alive()
        rom_path = self._rom_path
        proc = self._proc
        p = _state_path_for(rom_path) if rom_path is not None else None
        before = None
        if p is not None:
            try:
                st = p.stat()
                before = (st.st_size, st.st_mtime)
            except OSError as exc:
                log.debug("no resume state at %s before exit: %s", p, exc)

        self.stop()

        # Flycast has no SIGTERM handler at all, so the base class's SIGTERM
        # escalation is already a hard kill here, not just its SIGKILL
        # follow-up: any negative returncode means a signal ended it before
        # dc_exit() could run, and a state file left over from an earlier
        # session for this same rom name must not be reported as this exit's
        # save.
        killed = proc is None or proc.returncode is None or proc.returncode < 0
        if was_alive:
            if p is None:
                if slot is not None:
                    log.warning("save_and_exit requested a slot but no rom is currently loaded")
            elif killed:
                # Independent of `slot`: AutoSaveState is on for every launch,
                # so the kill can have torn a state the caller's mtime-based
                # dump would sweep into this player's archive either way.
                log.warning("flycast had to be force-killed, resume state not trusted")
                try:
                    st = p.stat()
                except OSError as exc:
                    log.debug("no resume state at %s after a force-killed exit: %s", p, exc)
                else:
                    if before is None or before != (st.st_size, st.st_mtime):
                        self._set_aside_untrusted_state(p)
            elif slot is None:
                log.info("flycast exited with no slot requested, resume state left unreported")
            else:
                stamp = _wait_for_state_write(p, before, time.monotonic() + STATE_WAIT)
                if stamp is not None:
                    saved = True
                    state_file = {"path": str(p), "size": stamp[0], "mtime": stamp[1]}
                    _write_owner_marker(p, rom_path)
        return {"state_saved": saved, "state_slot": slot, "state_file": state_file}
