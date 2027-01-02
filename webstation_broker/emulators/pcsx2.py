"""PCSX2 launcher: disc-image resolution, PCSX2.ini patching, and PINE-driven save states.

Resolves a RomM ROM folder to the disc image pcsx2-qt boots, forces the
broker-required PCSX2.ini settings before every launch, keeps a folder memory
card waiting in Slot 1, and drives save state load and save over PCSX2's PINE
socket. A boot watchdog confirms the VM actually reaches a running state,
because a disc that fails to boot leaves PCSX2 sitting on an error dialog
rather than exiting.
"""

import contextlib
import logging
import os
import re
import struct
import subprocess
import tempfile
import time
import zipfile
from collections.abc import Iterable
from pathlib import Path, PurePosixPath
from threading import Lock, Thread
from typing import Any, Optional, Union

from .. import firmware, imports, memcard, settings
from . import pine
from .base import (
    XDG_RUNTIME_DIR,
    Emulator,
    RetroAchievementsLogin,
    base_launch_env,
    disc_number,
    has_hidden_part,
    remove_stale_temp,
    scrubbed_env,
    search_rom_folder,
    set_ini_keys,
    xdg_config_dir,
)

log = logging.getLogger(__name__)

ROM_ROOT = Path(os.environ.get("ROM_ROOT", "/romm"))
"""Root of the RomM library mount (env `ROM_ROOT`, default `/romm`).

A resolved disc image must sit under it; candidates resolving outside are discarded.
"""

def _data_root() -> Path:
    """Work out PCSX2's data root the way PCSX2 works it out.

    PCSX2 keeps its whole tree (`inis/`, `memcards/`, `sstates/`) under one
    root, and picks that root from `XDG_CONFIG_HOME`, not `XDG_DATA_HOME`,
    despite what it holds. Probed against the container's build with
    `-testconfig`: a run with only `XDG_CONFIG_HOME` set built the tree under
    `$XDG_CONFIG_HOME/PCSX2`, and one with only `XDG_DATA_HOME` set ignored it
    and built the tree under `$HOME/.config/PCSX2`. Following the data
    variable because the tree holds save states and memory cards would point
    the broker at a directory PCSX2 never writes.

    Returns:
        `$XDG_CONFIG_HOME/PCSX2` when that variable is set to an absolute
        path, otherwise `$HOME/.config/PCSX2` (`$HOME` default `/config`).
    """
    return xdg_config_dir("PCSX2")


DATA_DIR = _data_root()
"""PCSX2's data root, holding `inis/`, `memcards/` and `sstates/`.

Not configurable, and deliberately: nothing on pcsx2-qt's command line names
it (`-help` offers only `-portable`, which forces the tree next to the
binary), so an override would move only the ini the broker patches and the
states it globs, while PCSX2 kept resolving its own. `launch` exports the root
this resolved to instead.
"""

INI_PATH = DATA_DIR / "inis" / "PCSX2.ini"
"""The PCSX2.ini the broker patches before every launch, `inis/PCSX2.ini` under `DATA_DIR`."""
SECRETS_INI_PATH = DATA_DIR / "inis" / "secrets.ini"
"""PCSX2's secrets layer, holding `[Achievements] Token` at mode 0600 (`inis/secrets.ini` under `DATA_DIR`).

PCSX2 loads `secrets.ini` beside `PCSX2.ini` (`QtHost.cpp`) and reads
`[Achievements] Token` from it while keeping `Username` and `LoginTimestamp`
in `PCSX2.ini`.
"""
RA_SECTION = "Achievements"
"""The INI section in `PCSX2.ini` and `secrets.ini` holding RetroAchievements settings."""
RA_FORCE_ENABLED: bool = True
"""Switch `[Achievements] Enabled = true` in `PCSX2.ini` when pinning a login.

PCSX2 defaults `Enabled` off, so without it the pinned login would never be
used. Only written when a login is sent; a no-login launch leaves `Enabled`
alone.
"""
RA_PIN_HARDCORE: Optional[bool] = False
"""Hardcore setting pinned in `PCSX2.ini` when pinning a login, or None to leave it alone.

PCSX2 stores `Achievements.HardcoreMode` under the INI key `ChallengeMode`
(`Pcsx2Config.cpp`). Hardcore disables save states and blocks broker resume,
so this pins `ChallengeMode = false` while a login is pinned until the
hardcore follow-up adds a per-user choice. Never written without a login.
"""
SSTATE_DIR = DATA_DIR / "sstates"
"""Directory PCSX2 writes its `.p2s` save states into, `sstates` under `DATA_DIR`."""
_PATCHES_ZIP_SYSTEM_PATH = Path("/usr/share/PCSX2/resources/patches.zip")
"""The one path pcsx2-qt opens the patch bundle from, kept apart so tests can redirect `PATCHES_ZIP`."""
PATCHES_ZIP = _PATCHES_ZIP_SYSTEM_PATH
"""The GameDB/widescreen/fix patch bundle PCSX2 opens at boot, from its install resources.

Not configurable, and not under `DATA_DIR`: pcsx2-qt reads this one path and
no other (a copy under the user tree is ignored), and it never downloads the
file itself. The Ubuntu `+dfsg` package ships without it, so a missing file
means a permanent "Failed to open patches.zip" warning and no game fixes.
`_ensure_patches_zip` fetches it before a launch.
"""
PATCHES_URL = "https://github.com/PCSX2/pcsx2_patches/releases/download/latest/patches.zip"
"""Upstream's rolling release of the patch bundle, rebuilt by CI on every push to its main branch.

Hardcoded, like the destination: this download ends in a root-owned file, so
neither end of it may come from a request, the environment or config.
Upstream publishes no checksum, so trust rests on TLS to GitHub plus
`_patches_zip_problem`.
"""
_PATCHES_MAX_BYTES = 64 * 1024 * 1024
"""Download ceiling handed to curl; the real bundle is about 2 MB."""
_CURL = "/usr/bin/curl"
"""Absolute, so a `PATH` entry ahead of `/usr/bin` cannot stand in for it."""
_SUDO = "/usr/bin/sudo"
"""Absolute for the same reason as `_CURL`; only the install and the rename run under it."""
_INSTALL = "/usr/bin/install"
"""Copies the validated download to a root-owned staging name beside `PATCHES_ZIP`."""
_MV = "/usr/bin/mv"
"""Renames the staged copy over `PATCHES_ZIP`, atomic because both sit in one directory."""
_TRUE = "/usr/bin/true"
"""Target of the `sudo -n` availability probe, absolute like `_INSTALL` and `_MV`."""
_PATCHES_LOCK = Lock()
"""Held for a whole fetch, so overlapping launches never run two at once."""
_PATCHES_SUDO_LOCK = Lock()
"""Serializes the one-time sudo availability probe across launch and background threads."""
_patches_sudo_usable: Optional[bool] = None
"""Cached sudo availability for patches refresh (`None` until first checked).

Once sudo is found disabled or unusable, the process remembers that so later
launches skip quietly without re-probing, re-downloading, or repeating the
warning.
"""


def _fetch_enabled(value: str) -> bool:
    """Read the `PCSX2_PATCHES_FETCH` switch, which is on unless it says off.

    Accepts the spellings the other emulators' switches accept, so `0`, `no`
    or `off` turn off sudo and network use just as `false` does.

    Args:
        value: The raw environment value.

    Returns:
        False for `0`, `false`, `no` or `off` in any case, True otherwise.
    """
    return value.strip().lower() not in ("0", "false", "no", "off")


PATCHES_FETCH = _fetch_enabled(os.environ.get("PCSX2_PATCHES_FETCH", "true"))
"""Whether launches fetch patches.zip (env `PCSX2_PATCHES_FETCH`, default `true`).

Set it to `false` (or `0`, `no`, `off`) on a deploy with no route to GitHub, or one that should not
use sudo at all: PCSX2 then runs without game patches, as it did before.
"""
PATCHES_MAX_AGE = 7 * 24 * 3600.0
"""Age in seconds past which an installed bundle is refreshed in the background.

Upstream rebuilds on every merge, but patches change slowly; a week keeps
launches to one fetch between container recreations without letting fixes
lag far behind.
"""
PCSX2_LOG_PATH = Path(os.environ.get("PCSX2_LOG_PATH", "/config/pcsx2-qt.log"))
"""Log file the broker tails for this emulator (env `PCSX2_LOG_PATH`, default `/config/pcsx2-qt.log`)."""
STATE_SLOT = int(os.environ.get("PCSX2_STATE_SLOT", "10"))
"""Default slot the broker works in (env `PCSX2_STATE_SLOT`, default 10).

10 is PCSX2's own autosave slot, which the per-emulator broker has always
used, so containers that ran that one keep resolving their existing states.

Only a default: each `Pcsx2` copies it into `state_slot` at construction and
every state operation reads that instance attribute, so a session can be
pointed at another slot without moving the whole process.
"""

MEMCARD_DIR = DATA_DIR / "memcards"
"""Directory PCSX2 keeps its memory cards in, `memcards` under `DATA_DIR`."""
_DEFAULT_SLOT1_CARD = "romm-slot1"
"""Card name used when the environment names none, or names one the broker will not carry."""
_CARD_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}", re.ASCII)
"""Card names the broker accepts: one path component, and safe as an ini value."""


def _slot1_card_name(raw: str) -> str:
    """Return the Slot-1 card name to use, rejecting one the broker cannot carry.

    The name goes straight into `Slot1_Filename` and is joined onto
    `MEMCARD_DIR`, so a newline in it would append further ini keys of the
    caller's choosing, and a path separator would aim the whole-card routes,
    which replace the card by deleting what is there, at a directory outside
    the memcards folder.

    Args:
        raw: The name as the environment gave it.

    Returns:
        `raw` when it is a single safe path component, otherwise `_DEFAULT_SLOT1_CARD`.
    """
    if _CARD_NAME_RE.fullmatch(raw):
        return raw
    log.warning(
        "PCSX2_SLOT1_CARD %r is not a usable card name, falling back to %s",
        raw,
        _DEFAULT_SLOT1_CARD,
    )
    return _DEFAULT_SLOT1_CARD


SLOT1_CARD_NAME = _slot1_card_name(os.environ.get("PCSX2_SLOT1_CARD", _DEFAULT_SLOT1_CARD))
"""Name of the Slot-1 card the broker owns (env `PCSX2_SLOT1_CARD`, default `romm-slot1`).

PCSX2 tells a folder card from a file card by what it finds at the path, so
this is a directory and the name carries no `.ps2` extension, to keep it from
reading as one of PCSX2's own file cards. Validated by `_slot1_card_name`.
"""
SLOT1_MARKER = "_pcsx2_superblock"
"""File that marks a directory as a folder card.

PCSX2 only counts a directory as a folder card once this file is inside it,
and skips the directory entirely otherwise, which leaves the slot reading as
missing with nowhere for the game to save.
"""

_CARD_EXPECTED = f"a folder memory card: <card>/{SLOT1_MARKER} and its game folders"
"""The `expected` text on the refusals PCSX2's own hooks give a card member."""

_CARD_IMAGE_SUFFIXES = (".ps2", ".mc2", ".mcd", ".mcr", ".bin", ".max", ".psu", ".cbs", ".xps", ".sps")
"""Suffixes of a lone file that is a card image or a single-save export, never a folder card.

`.ps2`, `.mc2`, `.mcd`, `.mcr` and `.bin` hold a whole card as one image;
`.max`, `.psu`, `.cbs`, `.xps` and `.sps` hold one game's save, as a save
manager exports it. Either has to be made into a folder card before it can
be the slot-1 card.
"""

_ONE_CARD = "one folder card per archive"
"""The `expected` text on a refusal for a second card, or for one beside the archive's own."""

PINE_WAIT = float(os.environ.get("PINE_WAIT", "20.0"))
"""Seconds a save state has to land on disk after the PINE save command (env `PINE_WAIT`, default 20)."""
RESUME_LOAD_WAIT = float(os.environ.get("RESUME_LOAD_WAIT", "90.0"))
"""Seconds the boot watchdog gives the VM to start running (env `RESUME_LOAD_WAIT`, default 90)."""
RESUME_LOAD_SETTLE = float(os.environ.get("RESUME_LOAD_SETTLE", "3.0"))
"""Seconds to wait after the VM reports running before a resume load is sent (env `RESUME_LOAD_SETTLE`)."""
RESUME_STATE_WAIT = float(os.environ.get("PCSX2_RESUME_STATE_WAIT", "60.0"))
"""Seconds a booted VM gives the resume state to arrive (env `PCSX2_RESUME_STATE_WAIT`, default 60).

Its own budget rather than whatever is left of the boot deadline: RomM pushes
its resume pick after activate returns, so a slow boot would otherwise leave
the wait no time at all and the player would start a fresh game.
"""

PINE_SOCKET = Path(XDG_RUNTIME_DIR) / "pcsx2.sock"
"""Path of the PINE Unix socket pcsx2-qt listens on."""

_PINE_MSG_SAVE_STATE = 0x09
_PINE_MSG_LOAD_STATE = 0x0A
_PINE_MSG_GAME_ID = 0x0C
_PINE_MSG_EMU_STATUS = 0x0F

ROM_EXTENSIONS = (".chd", ".iso", ".cso", ".zso", ".gz", ".mdf", ".dump", ".bin", ".elf")
"""Disc formats pcsx2-qt can boot, best first.

A folder holding several candidates picks by this order so a `.chd` beats the
raw `.bin` beside it.
"""


def _pick_rom_file(candidates: Iterable[Path], base: Path) -> Optional[Path]:
    """Pick the best bootable disc image out of a set of candidate paths.

    Hidden files, unsupported extensions, non-files and anything resolving
    outside `ROM_ROOT` are dropped. The rest rank by disc number, then by
    position in `ROM_EXTENSIONS`, then by depth and name, so disc 1 in the
    best format wins.

    Args:
        candidates: Paths found under the ROM folder.
        base: The ROM folder the candidates are relative to.

    Returns:
        The resolved path of the winning image, or None when nothing qualifies.
    """
    ranked = []
    for p in candidates:
        ext = p.suffix.lower()
        if ext not in ROM_EXTENSIONS:
            continue
        try:
            rel = p.relative_to(base)
            if has_hidden_part(rel) or not p.is_file():
                continue
            real = p.resolve()
        except (OSError, ValueError) as exc:
            log.debug("pcsx2: skipping the unusable rom candidate %s under %s: %s", p, base, exc)
            continue
        if not real.is_relative_to(ROM_ROOT):
            continue
        ranked.append(
            (disc_number(rel), ROM_EXTENSIONS.index(ext), len(rel.parts), p.name.lower(), real)
        )
    if not ranked:
        return None
    return min(ranked)[4]


_PAD1_SDL_BINDINGS = (
    ("Up", "DPadUp"),
    ("Right", "DPadRight"),
    ("Down", "DPadDown"),
    ("Left", "DPadLeft"),
    ("Triangle", "FaceNorth"),
    ("Circle", "FaceEast"),
    ("Cross", "FaceSouth"),
    ("Square", "FaceWest"),
    ("Select", "Back"),
    ("Start", "Start"),
    ("L1", "LeftShoulder"),
    ("L2", "+LeftTrigger"),
    ("R1", "RightShoulder"),
    ("R2", "+RightTrigger"),
    ("L3", "LeftStick"),
    ("R3", "RightStick"),
    ("LUp", "-LeftY"),
    ("LRight", "+LeftX"),
    ("LDown", "+LeftY"),
    ("LLeft", "-LeftX"),
    ("RUp", "-RightY"),
    ("RRight", "+RightX"),
    ("RDown", "+RightY"),
    ("RLeft", "-RightX"),
    ("Analog", "Guide"),
    ("LargeMotor", "LargeMotor"),
    ("SmallMotor", "SmallMotor"),
)
"""Pad1 action to SDL binding pairs for the virtual gamepad.

Selkies exposes the browser gamepad as an SDL device, but PCSX2 only maps a
controller through its setup wizard, which never runs here, so Pad1 would
stay on the keyboard-only defaults.
"""


def _ensure_sdl_pad(lines: list[str]) -> list[str]:
    """Bind Pad1 to the virtual SDL pad, once.

    Repeated keys are how PCSX2 itself stores a second binding per action, so
    the keyboard defaults keep working alongside the gamepad. Skipped when
    Pad1 already names an SDL device, so a player's own remapping survives
    the next launch.

    Args:
        lines: The PCSX2.ini contents, one entry per line.

    Returns:
        The same lines with the SDL bindings appended to the `[Pad1]` section, or the section
        created at the end when the file has none.
    """
    bindings = [f"{action} = SDL-0/{binding}" for action, binding in _PAD1_SDL_BINDINGS]
    start = None
    end = len(lines)
    for i, line in enumerate(lines):
        stripped = line.strip()
        if not (stripped.startswith("[") and stripped.endswith("]")):
            continue
        if stripped == "[Pad1]":
            start = i
        elif start is not None:
            end = i
            break
    if start is None:
        return lines + ["", "[Pad1]", "Type = DualShock2"] + bindings
    if any("SDL-0/" in ln for ln in lines[start:end]):
        return lines
    insert = end
    while insert > start + 1 and not lines[insert - 1].strip():
        insert -= 1
    return lines[:insert] + bindings + lines[insert:]


def _patch_ini() -> None:
    """Force broker-required PCSX2.ini settings before every launch.

    On a fresh container the file does not exist yet: PCSX2 writes it during
    its own first start, by which point it is already sitting on the setup
    wizard with PINE off. Seeding an empty file here means the patch below
    creates the sections it needs, so the very first launch boots the disc.
    Existing keys are rewritten in place, missing ones are added under their
    section (created when absent), the SDL pad is bound, and the result is
    written through a temp file.

    A failure is raised rather than logged and stepped over: without
    `EnablePINE` the broker has no way to save a state, and no way to see the
    VM running either, so a launch that goes ahead anyway costs the player the
    whole session and reports a game that booted fine as a boot failure.

    Raises:
        RuntimeError: When the file cannot be read or rewritten.
    """
    patches: dict[tuple[str, str], str] = {
        ("EmuCore", "EnablePINE"): "EnablePINE = true",
        ("UI", "StartFullscreen"): "StartFullscreen = true",
        ("UI", "ConfirmShutdown"): "ConfirmShutdown = false",
        ("UI", "SetupWizardIncomplete"): "SetupWizardIncomplete = false",
        ("EmuCore", "SaveStateOnShutdown"): "SaveStateOnShutdown = false",
        ("MemoryCards", "Slot1_Enable"): "Slot1_Enable = true",
        ("MemoryCards", "Slot1_Filename"): f"Slot1_Filename = {SLOT1_CARD_NAME}",
    }
    try:
        if not INI_PATH.exists():
            log.info("PCSX2.ini not found at %s, seeding one", INI_PATH)
            INI_PATH.parent.mkdir(parents=True, exist_ok=True)
            INI_PATH.write_text("[UI]\nSettingsVersion = 1\n")
        lines = INI_PATH.read_text().splitlines()
        section = ""
        applied: set[tuple[str, str]] = set()
        new_lines: list[str] = []
        for line in lines:
            stripped = line.strip()
            if stripped.startswith("[") and stripped.endswith("]"):
                section = stripped[1:-1]
                new_lines.append(line)
                continue
            matched = False
            for (sec, key), val in patches.items():
                if section != sec:
                    continue
                if stripped.startswith(f"{key} =") or stripped.startswith(f"{key}="):
                    new_lines.append(val)
                    applied.add((sec, key))
                    matched = True
                    break
            if not matched:
                new_lines.append(line)
        missing = [(s, k, v) for (s, k), v in patches.items() if (s, k) not in applied]
        if missing:
            present = {
                ln.strip()[1:-1]
                for ln in new_lines
                if ln.strip().startswith("[") and ln.strip().endswith("]")
            }
            for sec, _key, val in missing:
                if sec in present:
                    out: list[str] = []
                    inserted = False
                    for ln in new_lines:
                        out.append(ln)
                        if not inserted and ln.strip() == f"[{sec}]":
                            out.append(val)
                            inserted = True
                    new_lines = out
                else:
                    new_lines.extend(["", f"[{sec}]", val])
                    present.add(sec)
        new_lines = _ensure_sdl_pad(new_lines)
        tmp = INI_PATH.with_suffix(".tmp")
        tmp.write_text("\n".join(new_lines) + "\n")
        tmp.replace(INI_PATH)
    except OSError as exc:
        log.error("pcsx2: PCSX2.ini patch failed at %s: %s", INI_PATH, exc)
        raise RuntimeError(
            f"could not apply broker settings to {INI_PATH}: {exc}"
        ) from exc


_BIOS_MIN_BYTES = 4 * 1024 * 1024
"""Smallest file PCSX2 takes for a BIOS image when it searches its BIOS folder."""
_BIOS_MAX_BYTES = 8 * 1024 * 1024
"""Largest file PCSX2 takes for a BIOS image when it searches its BIOS folder."""
_ROMDIR_ENTRY = struct.Struct("<10sHI")
"""One 16-byte romdir entry in a PS2 BIOS image: name, extended info size, file size."""

_SERIAL_REGIONS = {"U": "A", "E": "E", "P": "J", "K": "H", "A": "H", "C": "C"}
"""Third letter of a disc serial to the BIOS region letter PCSX2 reads from ROMVER.

`SLUS`/`SCUS` are USA (`A`), `SLES`/`SCES` Europe (`E`), `SLPS`/`SLPM`/`SCPS`
Japan (`J`), `SLKA`/`SCKA` and `SLAJ`/`SCAJ` Asia (`H`), `SCCS` China (`C`).
"""


def _ini_lines() -> Optional[list[str]]:
    """Read PCSX2.ini as lines.

    Returns:
        The lines, an empty list when the file does not exist yet, or None
        when it exists but cannot be read.
    """
    try:
        return INI_PATH.read_text().splitlines()
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError) as exc:
        log.warning("pcsx2: cannot read %s (%s)", INI_PATH, exc)
        return None


def _ini_value(lines: list[str], section: str, key: str) -> Optional[str]:
    """The value of one key in an ini, as PCSX2 would read it.

    Args:
        lines: The ini contents, one entry per line.
        section: The section name, without brackets.
        key: The key.

    Returns:
        The value with surrounding whitespace stripped, or None when the key
        is not in that section.
    """
    current = ""
    value = None
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            current = stripped[1:-1]
        elif current == section and "=" in stripped:
            name, _, raw = stripped.partition("=")
            if name.strip() == key:
                value = raw.strip()
    return value


def _bios_dir(lines: Optional[list[str]] = None) -> Path:
    """The folder PCSX2 looks for BIOS images in.

    PCSX2 reads `[Folders] Bios` and resolves a relative value against its
    data root, with `bios` as the default.

    Args:
        lines: PCSX2.ini's lines when the caller already read them; read
            here when None.

    Returns:
        That folder, or `bios` under DATA_DIR when the ini names none or
        cannot be read.
    """
    if lines is None:
        lines = _ini_lines() or []
    folder = _ini_value(lines, "Folders", "Bios")
    if not folder:
        return DATA_DIR / "bios"
    return DATA_DIR / folder


def _bios_region(path: Path) -> Optional[str]:
    """The region letter a PS2 BIOS image carries, read the way PCSX2 reads it.

    PCSX2 walks the image's romdir, the table of 16-byte entries that starts
    with `RESET`, to the `ROMVER` file, whose fifth character is the region
    (`J`, `A`, `E`, `H`, `C`, ...). A file with no romdir or no `ROMVER` is
    not a BIOS to PCSX2.

    Args:
        path: The candidate file, already known to be 4 to 8 MiB.

    Returns:
        The region letter, or None when the file is not a BIOS image PCSX2
        would recognise.

    Raises:
        OSError: When the file cannot be read.
    """
    with path.open("rb") as fh:
        data = fh.read(_BIOS_MAX_BYTES)
    size = _ROMDIR_ENTRY.size
    start = None
    for pos in range(0, len(data) - size + 1, size):
        if data[pos : pos + 6] == b"RESET\0":
            start = pos
            break
    if start is None:
        return None
    offset = 0
    for pos in range(start, len(data) - size + 1, size):
        name, _ext, file_size = _ROMDIR_ENTRY.unpack_from(data, pos)
        if not name[:1].strip(b"\0") or b"\0" not in name:
            break
        if name.split(b"\0", 1)[0] == b"ROMVER":
            romver = data[offset : offset + 14]
            return chr(romver[4]) if len(romver) == 14 else None
        offset += file_size if file_size % 16 == 0 else (file_size + 16) & ~15
    return None


def _game_region(serial: Optional[str]) -> Optional[str]:
    """The BIOS region a disc serial asks for.

    Args:
        serial: The game's serial, such as `SLUS-20946`, or None.

    Returns:
        The region letter `_bios_region` would read off a matching BIOS, or
        None when the serial is missing or names no known region.
    """
    if not serial or len(serial) < 3:
        return None
    return _SERIAL_REGIONS.get(serial[2].upper())


def _ini_safe_name(name: str) -> bool:
    """Whether a file name can be written as an ini value and read back unchanged.

    Args:
        name: The file name.

    Returns:
        False for a name with a line break, other control characters,
        surrounding whitespace, or bytes that are not valid text (those decode
        to unprintable surrogates).
    """
    return bool(name) and name == name.strip() and name.isprintable()


def _choose_bios(serial: Optional[str]) -> None:
    """Point `[Filenames] BIOS` at a BIOS in the BIOS folder when none usable is set.

    A key naming a file that is still there is the player's choice and stays.
    Otherwise the folder's BIOS images (4 to 8 MiB with a `ROMVER`, as PCSX2
    checks) are read and one of the game's region wins, else the first by
    name; PCSX2 alone would take its directory listing's first, any region.
    Every failure is logged and leaves the ini as it was.

    Args:
        serial: The game's serial, such as `SLUS-20946`, or None.
    """
    lines = _ini_lines()
    if not lines:
        return
    folder = _bios_dir(lines)
    current = _ini_value(lines, "Filenames", "BIOS")
    try:
        if current and (folder / current).is_file():
            return
        with os.scandir(folder) as entries:
            names = sorted(entry.name for entry in entries if entry.is_file())
    except OSError as exc:
        log.warning("pcsx2: cannot list the BIOS folder %s (%s); BIOS left as set", folder, exc)
        return
    images: list[tuple[str, str]] = []
    for name in names:
        if not _ini_safe_name(name):
            continue
        path = folder / name
        try:
            if not _BIOS_MIN_BYTES <= path.stat().st_size <= _BIOS_MAX_BYTES:
                continue
            region = _bios_region(path)
        except OSError as exc:
            log.warning("pcsx2: cannot read %s (%s); not considered as the BIOS", path, exc)
            continue
        if region is not None:
            images.append((name, region))
    if not images:
        log.info("pcsx2: no BIOS image in %s to select", folder)
        return
    want = _game_region(serial)
    chosen = next((name for name, region in images if region == want), images[0][0])
    _set_ini_value("Filenames", "BIOS", chosen, lines)
    log.info("pcsx2: selected BIOS %s (game region %s, was %r)", chosen, want or "unknown", current or "")


def _set_ini_value(section: str, key: str, value: str, lines: list[str]) -> None:
    """Set one key in PCSX2.ini, keeping every other line, written through a temp file.

    Args:
        section: The section name, without brackets.
        key: The key.
        value: The new value.
        lines: The ini's current lines.
    """
    entry = f"{key} = {value}"
    out: list[str] = []
    current = ""
    done = False
    section_at = None
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            current = stripped[1:-1]
            out.append(line)
            if current == section and section_at is None:
                section_at = len(out)
            continue
        if current == section and "=" in stripped and stripped.partition("=")[0].strip() == key:
            if not done:
                out.append(entry)
                done = True
            continue
        out.append(line)
    if not done:
        if section_at is None:
            out.extend(["", f"[{section}]", entry])
        else:
            out.insert(section_at, entry)
    tmp = INI_PATH.with_suffix(".bios.tmp")
    try:
        tmp.write_text("\n".join(out) + "\n")
        tmp.replace(INI_PATH)
    except OSError as exc:
        log.warning("pcsx2: could not set %s in %s (%s); BIOS left as set", key, INI_PATH, exc)
        with contextlib.suppress(OSError):
            tmp.unlink()


def _patches_zip_problem(path: Path) -> Optional[str]:
    """Say what, if anything, makes a patches.zip unusable to PCSX2.

    Used on both the installed file and a fresh download, so a bad download
    is never moved over a good install. Beyond opening and passing its CRC
    check, the archive must hold at least one `.pnach`: an HTML error page or
    a restructured release can arrive with a 200 and still be a valid zip.

    Args:
        path: The zip to check.

    Returns:
        None when the file is usable, otherwise a short reason: `"missing"`,
        `"empty"`, `"failed its CRC check"`, `"holds no .pnach patches"`, or
        the error the zip reader raised.
    """
    try:
        if not path.exists():
            return "missing"
        if path.stat().st_size == 0:
            return "empty"
        with zipfile.ZipFile(path) as zf:
            if zf.testzip() is not None:
                return "failed its CRC check"
            if not any(name.endswith(".pnach") for name in zf.namelist()):
                return "holds no .pnach patches"
    # testzip() decompresses every member, and each decompressor raises its own
    # types (zlib.error, EOFError, lzma.LZMAError, RuntimeError for an
    # encrypted member, NotImplementedError for an unknown method). A broken
    # download must become a reason here, never an exception out of launch().
    except Exception as exc:
        return str(exc) or type(exc).__name__
    return None


def _run_step(verb: str, cmd: list[str], timeout: float) -> bool:
    """Run one step of the patches fetch, logging rather than raising on failure.

    Args:
        verb: What the step does, for the log line (`"download"`, `"install"`, `"rename"`).
        cmd: The argv, list-form.
        timeout: Seconds before the step is abandoned.

    Returns:
        True when the step exited 0.
    """
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, errors="replace", timeout=timeout, env=scrubbed_env()
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.warning("patches fetch: %s failed: %s", verb, exc)
        return False
    if result.returncode != 0:
        log.warning(
            "patches fetch: %s exited %s: %s", verb, result.returncode, result.stderr.strip()
        )
        return False
    return True


def _sudo_unavailable_reason() -> Optional[str]:
    """Report why passwordless sudo cannot install `patches.zip`, or None if it can.

    Checks `DISABLE_SUDO` and the sudo binary's own existence and execute bit
    before spawning a subprocess, then probes with `sudo -n /usr/bin/true` so
    missing sudoers rules are caught before curl downloads anything.

    Returns:
        None when passwordless sudo is usable, otherwise a short reason it is not.
    """
    if settings.truthy(os.environ.get("DISABLE_SUDO")):
        return "DISABLE_SUDO is set"
    try:
        if not Path(_SUDO).is_file() or not os.access(_SUDO, os.X_OK):
            return f"{_SUDO} is missing or not executable"
    except OSError as exc:
        return f"cannot check {_SUDO}: {exc}"
    try:
        result = subprocess.run(
            [_SUDO, "-n", _TRUE],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=5,
            env=scrubbed_env(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"sudo probe failed: {exc}"
    if result.returncode != 0:
        detail = result.stderr.strip()
        if detail:
            return f"sudo -n exited {result.returncode}: {detail}"
        return f"sudo -n exited {result.returncode}"
    return None


def _patches_sudo_available() -> bool:
    """Check whether passwordless sudo is usable, warning once when it is not.

    Caches the result for the rest of the process so a hardened container
    (such as `DISABLE_SUDO=true` or `HARDEN_DESKTOP=true`) logs a single clear
    warning and skips later launches without re-downloading `patches.zip`.

    Returns:
        True when passwordless sudo is available, False otherwise.
    """
    global _patches_sudo_usable
    with _PATCHES_SUDO_LOCK:
        if _patches_sudo_usable is not None:
            return _patches_sudo_usable
        reason = _sudo_unavailable_reason()
        if reason is None:
            _patches_sudo_usable = True
            return True
        _patches_sudo_usable = False
        log.warning(
            "patches fetch: sudo is unavailable (%s), skipping patches.zip refresh "
            "(install %s at container init or set PCSX2_PATCHES_FETCH=false)",
            reason,
            PATCHES_ZIP,
        )
        return False


def _refresh_patches_zip() -> bool:
    """Download the patch bundle and move it into the path PCSX2 reads.

    The download and the validation run as the broker's own user in a private
    temp directory. Only the copy into `/usr/share` and the rename over the
    live file go through `sudo -n`, so neither curl nor anything it fetched
    ever runs with root's rights. The live file only ever changes by rename,
    so a PCSX2 booting mid-refresh sees the old bundle or the new one, never a
    partial copy.

    Every failure is logged and swallowed: patches are nice to have, and a
    launch without them still plays. This includes an `OSError` raised by the
    filesystem work around the subprocess steps (a full or read-only
    `TMPDIR`, a permission error `Path.is_dir` does not swallow, a `stat` on a
    file removed out from under it), not just a failed step: the caller in
    `launch` relies on this never raising.

    Returns:
        True when a new bundle was put in place.
    """
    if not _PATCHES_LOCK.acquire(blocking=False):
        # Only a background refresh can hold it (launches are serialized), so
        # the bundle it is replacing is still there for this launch to use.
        log.info("patches fetch: a refresh is already running, skipping")
        return False
    try:
        if not PATCHES_ZIP.parent.is_dir():
            log.warning(
                "patches fetch: %s does not exist, is PCSX2 installed? skipping",
                PATCHES_ZIP.parent,
            )
            return False
        if not _patches_sudo_available():
            return False
        with tempfile.TemporaryDirectory(prefix="pcsx2-patches-") as tmp:
            download = Path(tmp) / "patches.zip"
            fetched = _run_step(
                "download",
                [
                    _CURL,
                    "--fail",
                    "--silent",
                    "--show-error",
                    "--location",
                    "--proto",
                    "=https",
                    "--proto-redir",
                    "=https",
                    "--connect-timeout",
                    "10",
                    "--max-time",
                    "30",
                    "--max-filesize",
                    str(_PATCHES_MAX_BYTES),
                    "--output",
                    str(download),
                    "--",
                    PATCHES_URL,
                ],
                timeout=40,
            )
            if not fetched:
                return False
            problem = _patches_zip_problem(download)
            if problem is not None:
                log.warning(
                    "patches fetch: download from %s is %s, not installing it",
                    PATCHES_URL,
                    problem,
                )
                return False
            size = download.stat().st_size
            staged = PATCHES_ZIP.with_name(".patches.zip.new")
            installed = _run_step(
                "install",
                [
                    _SUDO,
                    "-n",
                    _INSTALL,
                    "-m",
                    "0644",
                    "-o",
                    "root",
                    "-g",
                    "root",
                    "--",
                    str(download),
                    str(staged),
                ],
                timeout=10,
            )
            if not installed or not _run_step(
                "rename", [_SUDO, "-n", _MV, "-f", "--", str(staged), str(PATCHES_ZIP)], timeout=10
            ):
                return False
            log.info(
                "patches fetch: installed %s (%d bytes) from %s", PATCHES_ZIP, size, PATCHES_URL
            )
            return True
    except OSError as exc:
        log.warning("patches fetch: failed: %s", exc)
        return False
    finally:
        _PATCHES_LOCK.release()


def _ensure_patches_zip() -> None:
    """Make sure PCSX2 has a patch bundle to open, without ever failing the launch.

    A missing or unusable bundle is fetched inline, since PCSX2 opens it at
    boot and a later fetch would come too late for this session. A usable but
    stale one is refreshed on a background thread and this launch boots with
    what is there. A fresh one costs nothing. When passwordless sudo is
    disabled or unavailable, one warning is logged and refreshes are skipped
    for the rest of the process.
    """
    if not PATCHES_FETCH or _patches_sudo_usable is False:
        return
    problem = _patches_zip_problem(PATCHES_ZIP)
    if problem is not None:
        if not _patches_sudo_available():
            return
        log.info("patches fetch: %s is %s, fetching it before launch", PATCHES_ZIP, problem)
        _refresh_patches_zip()
        return
    try:
        age = time.time() - PATCHES_ZIP.stat().st_mtime
    except OSError as exc:
        log.warning("patches fetch: could not stat %s: %s", PATCHES_ZIP, exc)
        return
    if age >= PATCHES_MAX_AGE:
        if not _patches_sudo_available():
            return
        log.info(
            "patches fetch: %s is %.0f days old, refreshing in the background",
            PATCHES_ZIP,
            age / 86400,
        )
        Thread(target=_refresh_patches_zip, daemon=True).start()


def _sstate_snapshot() -> dict[Path, tuple[int, float]]:
    """Snapshot every `.p2s` state in `SSTATE_DIR`.

    Returns:
        A dict of state path to `(size, mtime)`, empty when the directory is missing. Files that
        vanish mid-scan are skipped.
    """
    if not SSTATE_DIR.is_dir():
        return {}
    snap: dict[Path, tuple[int, float]] = {}
    for p in SSTATE_DIR.glob("*.p2s"):
        try:
            st = p.stat()
            snap[p] = (st.st_size, st.st_mtime)
        except OSError as exc:
            # Debug, not warning: this runs on a 0.1s poll and a state PCSX2
            # is replacing is expected to go missing between scans.
            log.debug("pcsx2: could not stat the state %s while snapshotting: %s", p, exc)
    return snap


def _matches_slot(p: Path, slot: int) -> bool:
    """Tell whether a state file belongs to `slot`, in either the padded or unpadded spelling.

    Args:
        p: A state file path.
        slot: The slot number to test against.

    Returns:
        True when the name ends in `.<slot>.p2s` with or without zero padding.
    """
    return p.name.endswith(f".{slot:02d}.p2s") or p.name.endswith(f".{slot}.p2s")


_STATE_NAME_RE = re.compile(r"(?P<serial>[^/]+)\.\d{1,2}\.p2s", re.ASCII)
"""Matches `<serial> (<crc>).<slot>.p2s`, the name PCSX2 builds for a save state.

The serial is what ties the file to a disc, the slot is just which of the ten
it went in. A serial stops at a path separator, so a pushed name carrying
directories is not a state name here whatever else checks it.
"""


_STATE_CRC_RE = re.compile(r"\s*\([0-9A-Fa-f]+\)$", re.ASCII)
"""The `(<crc>)` suffix PCSX2 appends to the serial in a state name."""


def _state_serial(filename: str) -> Optional[str]:
    """Return the disc serial a state file was captured from.

    Args:
        filename: The basename of a state file.

    Returns:
        The serial with PCSX2's CRC suffix stripped, or None when `filename` is
        not a state name or names no serial.
    """
    match = _STATE_NAME_RE.fullmatch(filename)
    if match is None:
        return None
    return _STATE_CRC_RE.sub("", match.group("serial")).strip() or None


def _restamp_slot(filename: str, slot: int) -> Optional[str]:
    """Rename a state for `slot`, keeping the serial that ties it to its disc.

    RomM holds the library, so a stored state carries whatever slot it happened
    to be captured in. Only the serial has to survive the trip: PCSX2 looks a
    state up by the serial it reads off the running disc, so moving the name
    into this broker's one slot is what makes any stored capture loadable.

    Args:
        filename: The basename a stored state arrived with.
        slot: The slot to stamp into the name.

    Returns:
        The same state named for `slot`, or None if `filename` is not a state name.
    """
    match = _STATE_NAME_RE.fullmatch(filename)
    if match is None:
        return None
    return f"{match.group('serial')}.{slot:02d}.p2s"


def _card_parts(parts: tuple[str, ...]) -> tuple[str, ...]:
    """Drop the `memcards/` wrapper a copy of PCSX2's data folder leaves around a card.

    A lone file named `memcards` is no wrapper and is kept. After the drop,
    `memcards/x.ps2` is the single file `x.ps2`, a card image, not a card
    folder named `memcards`.

    Args:
        parts: A member's path components below `.import/<kind>/`.

    Returns:
        The components from the card's own folder down.
    """
    return parts[1:] if len(parts) > 1 and parts[0] == MEMCARD_DIR.name else parts


def _place_card(member: imports.ImportMember) -> Union[imports.Placement, imports.ImportRefusal]:
    """Place one file of a folder memory card inside the broker's slot-1 card.

    The card's own folder, whatever it was called, is replaced by
    `SLOT1_CARD_NAME`, so the card lands where PCSX2 mounts Slot 1. A lone
    file has no card folder above it: a known suffix makes it a card image or
    a single-save export, and anything else is no card at all.

    Args:
        member: The member.

    Returns:
        The placement, or a refusal.
    """
    card_parts = _card_parts(member.parts)
    if len(card_parts) == 1:
        if card_parts[0].lower().endswith(_CARD_IMAGE_SUFFIXES):
            return imports.ImportRefusal(
                "needs_conversion",
                member.name,
                _CARD_EXPECTED,
                detail="a card image or a single-save export; send the folder card instead",
            )
        return imports.ImportRefusal(
            "unrecognised_layout",
            member.name,
            _CARD_EXPECTED,
            detail=f"expected a folder card: <card>/{SLOT1_MARKER} and its game folders",
        )
    dest = imports.build_dest(
        MEMCARD_DIR.name, (SLOT1_CARD_NAME,), card_parts[1:], member=member, expected=_CARD_EXPECTED
    )
    if isinstance(dest, imports.ImportRefusal):
        return dest
    return imports.Placement(member, dest)


def _holds_open(pid: Optional[int], path: Path) -> bool:
    """Tell whether `pid` still has `path` open.

    A file the writer has not closed yet is a write still in flight, however
    long its size happens to sit still: PCSX2 compresses a state in blocks and
    a busy or stalled host can leave it the same size for a full poll window
    mid-write.

    Args:
        pid: The emulator process, or None when the broker holds no handle on it.
        path: The state file being watched.

    Returns:
        True only when the descriptor is confirmed open. No pid, a `/proc` that
        cannot be read, and a process already gone all read as False, so the
        size test stays the answer where this one cannot contribute.
    """
    if pid is None:
        return False
    try:
        target = os.path.realpath(path)
        for fd in Path(f"/proc/{pid}/fd").iterdir():
            try:
                if os.path.realpath(fd) == target:
                    return True
            except OSError as exc:
                log.debug("could not resolve the pcsx2 descriptor %s: %s", fd, exc)
                continue
    except OSError as exc:
        log.debug("could not read the open files of pcsx2 pid %s for %s: %s", pid, path, exc)
    return False


def _wait_for_sstate_write(
    before: dict[Path, tuple[int, float]],
    deadline: float,
    slot: Optional[int] = None,
    pid: Optional[int] = None,
) -> bool:
    """Poll `SSTATE_DIR` until a slot-matching write completes or the deadline passes.

    A write counts as complete once the file is non-empty, PCSX2 has closed it,
    and its size has been stable for 0.5 s. PCSX2 acks PINE saves before
    writing, so the file itself is the only confirmation there is, and size
    alone is not enough of one: an emulator that stalls mid-write holds a
    steady size while the state on disk is still truncated. A target that
    disappears mid-write is dropped and the scan starts over.

    Args:
        before: Snapshot from `_sstate_snapshot` taken before the save was requested.
        deadline: `time.monotonic` value to give up at.
        slot: Only consider files in this slot; None watches every state.
        pid: The running pcsx2 process, whose open descriptors say whether the write
            has finished; None falls back to the size test alone.

    Returns:
        True once a new or modified state has settled, False on timeout.
    """
    STABLE_SECS = 0.5
    POLL_SECS = 0.1
    target: Optional[Path] = None
    last_size: Optional[int] = None
    stable_since: Optional[float] = None
    while time.monotonic() < deadline:
        after = _sstate_snapshot()
        if target is None:
            for p, (size, mtime) in after.items():
                if slot is not None and not _matches_slot(p, slot):
                    continue
                prev = before.get(p)
                # Size as well as mtime: mtime lands on a 1s granularity on
                # some mounts, so a rewrite inside the same second as the
                # snapshot is only visible as a change of size.
                if prev is None or prev != (size, mtime):
                    target = p
                    last_size = size
                    stable_since = time.monotonic()
                    break
        else:
            cur = after.get(target)
            if cur is None:
                target = None
            else:
                if cur[0] != last_size:
                    last_size = cur[0]
                    stable_since = time.monotonic()
                elif (
                    time.monotonic() - stable_since >= STABLE_SECS
                    and last_size > 0
                    and not _holds_open(pid, target)
                ):
                    log.info("save state write complete: %s (%d bytes)", target.name, last_size)
                    return True
        time.sleep(POLL_SECS)
    if target is not None:
        log.warning(
            "save state write never settled before the deadline: %s (%s bytes, pid %s)",
            target.name,
            last_size,
            pid,
        )
    return False


def _discard_unfinished_states(before: dict[Path, tuple[int, float]], slot: int) -> list[Path]:
    """Delete the states in `slot` that a failed save wrote.

    A save PCSX2 acked but never finished leaves a truncated `.p2s` behind, and
    the exit archive ships whatever is in the state directory. Shipping it hands
    RomM a file that looks like the session's save and loads into a crash, or
    silently replaces the good state the player actually had, so a write that
    was never confirmed is deleted instead. Only files this save touched are
    considered, which leaves a state that was already in the slot alone.

    Args:
        before: Snapshot from `_sstate_snapshot` taken before the save was requested.
        slot: The slot the failed save was aimed at.

    Returns:
        The states that were deleted.
    """
    removed: list[Path] = []
    for p, meta in _sstate_snapshot().items():
        if not _matches_slot(p, slot) or before.get(p) == meta:
            continue
        try:
            p.unlink()
        except OSError as exc:
            log.warning("pcsx2: could not discard the unfinished state %s: %s", p, exc)
            continue
        removed.append(p)
        log.warning("pcsx2: discarded %s, left unfinished by a failed save into slot %d", p.name, slot)
    return removed


def newest_state_for_slot(slot: int) -> Optional[Path]:
    """Find the most recently written state in `slot`.

    Two states written inside the same second are indistinguishable by mtime
    alone, so size breaks the tie: of two same-second writes the larger is the
    one that got further, and a truncated leftover never outranks a complete
    state.

    Args:
        slot: The slot number, matched in both its padded and unpadded spelling.

    Returns:
        The newest matching `.p2s` by mtime then size, or None when the slot holds nothing.
    """
    if not SSTATE_DIR.is_dir():
        return None
    candidates: list[tuple[float, int, Path]] = []
    for pattern in {f"*.{slot:02d}.p2s", f"*.{slot}.p2s"}:
        for p in SSTATE_DIR.glob(pattern):
            try:
                st = p.stat()
            except OSError as exc:
                log.warning("pcsx2: could not stat the state %s in slot %d: %s", p, slot, exc)
                continue
            candidates.append((st.st_mtime, st.st_size, p))
    if not candidates:
        return None
    return max(candidates)[2]


def _pine_request(opcode: int, payload: bytes = b"", timeout: float = 5.0) -> Optional[bytes]:
    """Send one PINE request to PCSX2's socket and return the reply body.

    Args:
        opcode: The PINE message opcode.
        payload: Bytes following the opcode.
        timeout: Seconds the whole exchange gets, connect through reply.

    Returns:
        The reply payload (possibly empty), or None on any failure (see `pine.request`).
    """
    return pine.request(PINE_SOCKET, opcode, payload, timeout)


def _pine_emu_status() -> Optional[int]:
    """Query the VM status over PINE.

    Returns:
        0 running, 1 paused, 2 shutdown, or None if PINE is down or the reply is malformed.
    """
    body = _pine_request(_PINE_MSG_EMU_STATUS, timeout=2.0)
    if body is None or len(body) < 4:
        return None
    return struct.unpack("<I", body[:4])[0]


def _pine_game_serial() -> Optional[str]:
    """Ask PCSX2 for the serial of the disc it is running.

    The reply is a u32 length followed by a null-terminated string, and the
    serial is the same identity PCSX2 names its state files after, which is
    what makes it comparable with a state on disk.

    Returns:
        The running disc's serial (such as `SLUS-20946`), or None when PINE is
        down, refuses the opcode, or names no disc.
    """
    body = _pine_request(_PINE_MSG_GAME_ID, timeout=2.0)
    if body is None or len(body) < 4:
        return None
    length = struct.unpack("<I", body[:4])[0]
    raw = body[4 : 4 + length] if length else body[4:]
    serial = raw.split(b"\x00", 1)[0].decode("utf-8", "replace").strip()
    return serial or None


def _blank_ra_login() -> bool:
    """Remove the RetroAchievements credentials from `secrets.ini` and `PCSX2.ini`.

    Removes `[Achievements] Token` from `SECRETS_INI_PATH` and removes
    `Username`, `LoginTimestamp`, and any legacy `Token` from `INI_PATH`
    (PCSX2 migrates a `Token` found in `PCSX2.ini` over `secrets.ini` on
    startup). Every other line and key, including broker-managed PINE and
    memory card keys, `Enabled`, and `ChallengeMode`, is preserved byte for
    byte. Missing or already-clean files are left untouched, and stale
    `.{name}.*` temp files from killed writes are removed next to both files.
    Never raises: failures are logged with the path only, never a value.

    Returns:
        True when both files are clean (or absent), False if either file could
        not be read or updated.
    """
    remove_stale_temp(SECRETS_INI_PATH)
    remove_stale_temp(INI_PATH)
    ok = True
    try:
        if set_ini_keys(SECRETS_INI_PATH, RA_SECTION, {"Token": None}, 0o600):
            log.info("ra login: cleared the pinned token from %s", SECRETS_INI_PATH)
    except OSError as exc:
        log.warning("ra login: could not clear %s: %s", SECRETS_INI_PATH, exc)
        ok = False
    try:
        if set_ini_keys(
            INI_PATH,
            RA_SECTION,
            {"Username": None, "LoginTimestamp": None, "Token": None},
            0o600,
        ):
            log.info("ra login: cleared the pinned login from %s", INI_PATH)
    except OSError as exc:
        log.warning("ra login: could not clear %s: %s", INI_PATH, exc)
        ok = False
    return ok


def _pin_ra_login(login: Optional[RetroAchievementsLogin]) -> None:
    """Write `login` into `PCSX2.ini` and `secrets.ini` before launch, or ensure both are blank.

    With a login, writes `[Achievements] Username`, `LoginTimestamp` (current
    epoch seconds), and removes any legacy `[Achievements] Token` in
    `PCSX2.ini` (along with `Enabled` and `ChallengeMode` according to
    `RA_FORCE_ENABLED` and `RA_PIN_HARDCORE`), then writes `[Achievements] Token`
    to `SECRETS_INI_PATH` at mode `0o600`. Without a login, scrubs any leftover
    credentials without touching `Enabled` or `ChallengeMode`.

    Args:
        login: The login to pin, or None to ensure no login is present on disk.

    Raises:
        ValueError: When `login.username` or `login.token` contains a forbidden
            control character (CR, LF, or NUL); never echoes the rejected value.
        OSError: When pinning fails, or when a leftover login cannot be cleared
            before a no-login launch.
    """
    if login is None:
        if not _blank_ra_login():
            raise OSError(f"could not clear the RetroAchievements login in {INI_PATH.parent}")
        return
    if any(ch in login.username for ch in ("\r", "\n", "\x00")):
        raise ValueError("RetroAchievements username contains a forbidden control character")
    if any(ch in login.token for ch in ("\r", "\n", "\x00")):
        raise ValueError("RetroAchievements token contains a forbidden control character")
    remove_stale_temp(SECRETS_INI_PATH)
    remove_stale_temp(INI_PATH)
    ini_updates: dict[str, Optional[str]] = {
        "Username": login.username,
        "LoginTimestamp": str(int(time.time())),
        # PCSX2 migrates a legacy Token in PCSX2.ini into secrets.ini on
        # startup, which would overwrite the pinned token below.
        "Token": None,
    }
    if RA_FORCE_ENABLED:
        ini_updates["Enabled"] = "true"
    if RA_PIN_HARDCORE is not None:
        ini_updates["ChallengeMode"] = "true" if RA_PIN_HARDCORE else "false"
    set_ini_keys(INI_PATH, RA_SECTION, ini_updates, 0o600)
    try:
        set_ini_keys(SECRETS_INI_PATH, RA_SECTION, {"Token": login.token}, 0o600)
    except BaseException:
        _blank_ra_login()
        raise
    log.info("ra login: pinned a login in %s and %s", INI_PATH, SECRETS_INI_PATH)


class Pcsx2(Emulator):
    """PlayStation 2 sessions on pcsx2-qt.

    The broker launches `pcsx2-qt -nogui -batch -fullscreen -- <disc>` after forcing
    its settings into PCSX2.ini (PINE on, fullscreen, no shutdown confirm, no
    setup wizard, no state on shutdown, the broker's folder card in Slot 1)
    and binding Pad1 to the Selkies SDL gamepad. Save states are driven over
    the PINE Unix socket: a save command into `state_slot` followed by a poll
    of the state directory, because PINE acks before the file is written, and
    a load command once a state is confirmed on disk. Every launch starts a
    boot watchdog that polls the VM status; a resume is delivered as a
    deferred load once the VM reports running, and a VM that never runs while
    the process stays alive is flagged as a boot failure, since PCSX2 parks on
    an error dialog instead of exiting.

    Save data lives in a folder memory card the broker owns in Slot 1, so the
    whole-card routes can ship and replace it as an image; a missing card path
    would make PCSX2 create a file card instead, which cannot. States and
    memory cards both ride the save archive. A state file is named for the
    serial PCSX2 reads off the running disc, so pushed names are restamped
    into the broker's slot and the working slot is cleared before a boot, to
    stop the previous session's state being served as this one's.

    Declared imports take one folder memory card, under `save` or
    `memcard`; states go to the push route. See `import_spec`.

    Attributes:
        name: RomM platform key, `pcsx2`.
        display_name: Human-readable name shown in the UI.
        rom_cacheable: On; with the ROM cache enabled, launch boots a local copy of the ROM.
        save_root: PCSX2's data root (`DATA_DIR`), which the save subtrees hang off.
        save_subtrees: `memcards` and `sstates`, the directories the save archive carries.
        memory_card_subtree: Subtree the whole-card routes operate on.
        memory_card_marker: File whose presence makes PCSX2 treat a directory as a folder card.
        rom_extensions: Bootable disc formats, best first.
        supports_states: True, states are saved and loaded over PINE.
        supports_game_swap: True, a swap-out saves a live state first.
        state_slot: The slot this instance works in, echoed back as the effective slot.
            Defaults to `STATE_SLOT` and is the only slot any state operation reads.
        state_dir: Where PCSX2 writes `.p2s` files.
        log_path: The pcsx2-qt log the broker exposes.
        boot_failed: Set by the boot watchdog when the VM never reached a running state.
        clears_stale_saves: On; activate empties the save subtrees this session owns.
    """

    name = "pcsx2"
    rom_cacheable = True
    display_name = "PCSX2"
    clears_stale_saves = True
    save_root = DATA_DIR
    save_subtrees = ("memcards", "sstates")
    state_subtrees = ("sstates",)
    memory_card_subtree = "memcards"
    memory_card_marker = SLOT1_MARKER
    rom_extensions = ROM_EXTENSIONS
    supports_states = True
    supports_game_swap = True
    state_slot = STATE_SLOT
    state_dir = SSTATE_DIR
    log_path = PCSX2_LOG_PATH

    def __init__(self) -> None:
        """Set up the process state, the working slot, and the sequence counter that fences the watchdog."""
        super().__init__()
        self._launch_seq = 0
        self._ra_login: Optional[RetroAchievementsLogin] = None
        """The login `apply_ra_login` handed over, held only until `launch` pins it on disk."""
        # Per instance: a slot changed on one session must not move the slot
        # every other session is saving into.
        self.state_slot = STATE_SLOT

    def resolve_rom_file(self, path: Path) -> Optional[Path]:
        """Resolve a RomM path to the disc image to boot.

        A file is taken as is. A directory is searched one level deep for the
        best candidate by `_pick_rom_file`.

        Args:
            path: The ROM file or folder RomM handed over.

        Returns:
            The image to pass to pcsx2-qt, or None when there is nothing bootable.
        """
        if path.is_file():
            # Defense in depth: api.py already validates path is under
            # ROM_ROOT before calling in, but this checks it independently
            # rather than trusting every future caller to do the same.
            try:
                if not path.resolve().is_relative_to(ROM_ROOT):
                    log.warning("pcsx2: %s resolves outside the rom library, refusing to boot it", path)
                    return None
            except OSError as exc:
                log.warning("pcsx2: could not resolve the rom path %s: %s", path, exc)
                return None
            return path
        if not path.is_dir():
            return None
        candidates = search_rom_folder(path, logger=log)
        return _pick_rom_file(candidates, path)

    def memory_card_path(self, platform: Optional[str] = None) -> Optional[Path]:
        """Return the path of the Slot-1 folder card the whole-card routes ship and replace."""
        return MEMCARD_DIR / SLOT1_CARD_NAME

    def _ensure_folder_card(self) -> None:
        """Have a folder card waiting at the Slot-1 path before PCSX2 opens it.

        A path that is not there is what makes PCSX2 write itself a fresh 8 MB
        file card, and a file card cannot be shipped or replaced as an image,
        so the whole-card routes would refuse the container from then on. A
        failure to create the card is logged, not raised.
        """
        card = MEMCARD_DIR / SLOT1_CARD_NAME
        try:
            memcard.ensure_card(card, SLOT1_MARKER)
        except OSError as exc:
            log.warning("could not create the slot 1 folder card at %s: %s", card, exc)

    def launch(self, rom_path: Path, resume_slot: Optional[int]) -> None:
        """Fetch the patch bundle if needed, stop the running instance, prepare config and card, then start.

        The binary comes from env `PCSX2_BIN` (default `pcsx2-qt`). A boot
        watchdog thread is always started; it verifies boot and only delivers
        a state load when `resume_slot` is set.

        Args:
            rom_path: The disc image to boot.
            resume_slot: Slot to load once the VM is running, or None to boot clean.

        Raises:
            RuntimeError: When PCSX2.ini could not be patched, which leaves PINE off and
                the session with no save states and no boot signal.
            OSError: When the RetroAchievements login cannot be pinned or a leftover login
                cannot be cleared before spawn.
            ValueError: When a pinned RetroAchievements credential contains a forbidden
                control character.
        """
        # Drop the reference immediately so the instance never retains a token
        # if an earlier launch step raises.
        login, self._ra_login = self._ra_login, None
        # Before stop(): a slow fetch then keeps the old game on screen instead
        # of a dead stream while the player waits.
        _ensure_patches_zip()
        self.stop()
        _patch_ini()
        identity = self.import_identity
        try:
            _choose_bios(identity.value if identity is not None else None)
        except Exception:  # noqa: BLE001 - a BIOS PCSX2 can still find on its own must not stop the launch
            log.exception("pcsx2: choosing the BIOS failed; PCSX2 picks one itself")
        self._ensure_folder_card()
        _pin_ra_login(login)
        self.boot_failed = False  # every launch starts clean
        self._launch_seq += 1
        seq = self._launch_seq

        binary = os.environ.get("PCSX2_BIN", "pcsx2-qt")
        # Nothing on the command line names the data root, so PCSX2 resolves
        # it itself, from XDG_CONFIG_HOME. Export the root the broker resolved
        # so the ini just patched, the card just prepared and the states this
        # run writes all belong to the tree the broker reads back.
        env = base_launch_env()
        env["XDG_CONFIG_HOME"] = str(DATA_DIR.parent)
        env["QT_QPA_PLATFORM"] = "xcb"
        log.info(
            "launching pcsx2 (rom=%s, resume_slot=%s, data=%s)", rom_path, resume_slot, DATA_DIR
        )
        # -nogui: otherwise pcsx2-qt shows and focuses its game list window, which
        # selkies-wm then keeps above the unfocused fullscreen game.
        # -name lets only broker-launched windows match the no-decoration rule.
        self._spawn(
            [
                binary,
                "-name",
                "romm-pcsx2",
                "-nogui",
                "-batch",
                "-fullscreen",
                "--",
                str(rom_path),
            ],
            env,
        )

        # Always: the watchdog verifies boot, and delivers a state only if one
        # was asked for.
        Thread(
            target=self._boot_watchdog, args=(resume_slot, seq), daemon=True
        ).start()

    def _boot_watchdog(self, slot: Optional[int], seq: int) -> None:
        """Verify the launched game reaches a running VM and deliver a deferred state load.

        Polls the PINE status once a second until `RESUME_LOAD_WAIT` runs out.
        Once the VM runs, a requested resume waits `RESUME_LOAD_SETTLE`, then
        up to `RESUME_STATE_WAIT` for the state file to exist, then loads it.
        The state wait starts from that point rather than sharing the boot
        deadline, which a slow boot can have already used up. A process that is still
        alive when the deadline passes without the VM ever running is the
        boot-error-dialog case: PCSX2 does not exit, so nothing else in the
        broker would ever notice; `boot_failed` is set for it. The watchdog
        abandons itself whenever `seq` no longer matches the current launch.

        Args:
            slot: Slot to load after boot, or None for boot verification only.
            seq: The launch sequence number this watchdog belongs to.
        """
        deadline = time.monotonic() + RESUME_LOAD_WAIT
        while time.monotonic() < deadline:
            if self._launch_seq != seq:
                log.info("boot watchdog: launch superseded, abandoning")
                return
            if _pine_emu_status() == 0:
                # Booted. Everything from here is the pre-existing resume path.
                if slot is None:
                    return
                time.sleep(RESUME_LOAD_SETTLE)
                if not self.wait_for_state(time.monotonic() + RESUME_STATE_WAIT):
                    log.warning("resume: slot %d never got a state file", slot)
                    return
                if self._launch_seq != seq:
                    return
                ok = self.load_state(slot)
                log.info("resume: deferred load of slot %d %s", slot, "delivered" if ok else "failed")
                return
            time.sleep(1.0)

        # Deadline passed without a running VM.
        if self._launch_seq != seq:
            return
        if self.alive():
            self.boot_failed = True
            log.warning(
                "boot watchdog: VM never reached running state and pcsx2 is "
                "still alive, treating as a boot failure"
            )
        else:
            log.warning("boot watchdog: pcsx2 exited before the VM ever ran")

    def save_state(self, slot: int) -> bool:
        """Save a state into the broker's slot over PINE and wait for it to land.

        `slot` is what RomM asked for and is ignored: this saves into
        `state_slot` and the caller reads the effective slot back off that same
        attribute. PINE can address any slot directly, but RomM keeps the
        library of states, so working in one slot is all this needs to do. A
        write that never settles is not left on disk, because the exit archive
        would ship the truncated file as this session's save.

        Args:
            slot: The slot RomM requested; not used.

        Returns:
            True once the state file has been written and settled within `PINE_WAIT`, False if
            PINE rejected the command or the write never completed.
        """
        before = _sstate_snapshot()
        if _pine_request(_PINE_MSG_SAVE_STATE, bytes([self.state_slot])) is None:
            log.warning("pcsx2: PINE refused a save into slot %d", self.state_slot)
            return False
        pid = self._proc.pid if self._proc is not None else None
        if _wait_for_sstate_write(before, time.monotonic() + PINE_WAIT, self.state_slot, pid):
            return True
        log.warning("pcsx2: save into slot %d never landed, discarding what it wrote", self.state_slot)
        _discard_unfinished_states(before, self.state_slot)
        return False

    def _state_matches_disc(self, state: Path) -> bool:
        """Tell whether `state` was captured from the disc PCSX2 is running.

        PCSX2 resolves a load by the serial it reads off the running disc, not
        by the path the broker points at, and acks the command whether or not
        it found anything. A state belonging to another disc is therefore
        reported back as a successful load while the player carries on in an
        untouched game, so the two serials are compared here instead of
        trusting the ack. An unavailable serial skips the check rather than
        failing it: a build that does not answer the game-id opcode would
        otherwise lose every resume.

        Args:
            state: The state file about to be loaded.

        Returns:
            False only when both serials are known and name different discs.
        """
        captured = _state_serial(state.name)
        running = _pine_game_serial()
        if captured is None or running is None:
            log.debug(
                "pcsx2: load serial check skipped for %s (captured %s, running %s)",
                state.name,
                captured,
                running,
            )
            return True
        if captured.casefold() != running.casefold():
            log.warning(
                "pcsx2: refusing to load %s, captured from %s but the running disc is %s",
                state.name,
                captured,
                running,
            )
            return False
        return True

    def load_state(self, slot: int) -> bool:
        """Load the broker's slot over PINE.

        PINE acks a load for an empty slot and for a state belonging to another
        disc, so both have to be caught here or the caller reads a no-op as
        success.

        Args:
            slot: The slot RomM requested; the broker's `state_slot` is what gets loaded.

        Returns:
            True when a state file for the running disc exists and PINE accepted the load,
            False otherwise.
        """
        state = self.state_path()
        if state is None:
            log.warning("load state: slot %d holds no state file", self.state_slot)
            return False
        if not self._state_matches_disc(state):
            return False
        return _pine_request(_PINE_MSG_LOAD_STATE, bytes([self.state_slot])) is not None

    def state_path(self) -> Optional[Path]:
        """Return the newest state file in the broker's slot, or None when it holds nothing."""
        return newest_state_for_slot(self.state_slot)

    def clear_working_slot(self, excluded: tuple[str, ...] = ()) -> None:
        """Empty the save subtrees this session owns before the archive restore.

        A `.p2s` is named for the disc it was taken from, and the serial only
        comes off the running disc, so a leftover cannot be told apart from the
        state of the game about to boot. Anything still here belongs to a
        session that has already exited and whose states RomM holds, so
        dropping it is what stops the last player's save being served as this
        one's. The archive restore and the resume push both land afterwards.

        The memory cards go the same way whenever they travel in the archive.
        A `.ps2` card is named by slot, not by player, so the last player's
        card would otherwise be mounted for this one and ship back out in
        their dump.

        Args:
            excluded: Subtrees carried by the whole-card routes. `memcards`
                lands here when the caller syncs the card separately, and the
                card is written before activate runs, so clearing it here
                would delete what RomM just laid down.
        """
        self._clear_save_subtrees(excluded)

    def state_target(self, filename: str) -> Optional[Path]:
        """Map a pushed state's filename to where it may be written.

        PCSX2 finds a state by the serial it reads off the running disc, so
        the serial is what a pushed name has to get right; the slot it was
        captured in is rewritten to this broker's. With the slot already
        holding a state, that name is the one to match, otherwise the serial
        is taken on trust, bounded to a `<serial>.<slot>.p2s` basename in the
        state dir.

        Args:
            filename: The basename RomM is pushing.

        Returns:
            The path to write to, or None when the name is not a plain, printable basename, is not
            a state name, names another game than the session's, or does not match the state
            already in the slot.
        """
        if not imports.check_state_basename(filename):
            return None
        restamped = _restamp_slot(filename, self.state_slot)
        if restamped is None:
            return None
        foreign = imports.foreign_id(_state_serial(restamped), self.import_identity, "ps_serial_dashed")
        if foreign is not None and self.import_identity is not None:
            log.warning(
                "pcsx2: refusing pushed state %s, which names another game:"
                " member %s, session %s (from %s)%s",
                filename,
                foreign,
                self.import_identity.value,
                self.import_identity.source,
                imports.override_hint(self.import_identity),
            )
            return None
        existing = self.state_path()
        if existing is not None:
            return existing if restamped == existing.name else None
        return SSTATE_DIR / restamped

    def firmware_targets(self, source: "firmware.Source") -> list["firmware.Target"]:
        """The BIOS folder, under the file's own name.

        PCSX2 reads a BIOS image by its contents, and `launch` points
        `[Filenames] BIOS` at one when the ini names none that is there, so
        the uploaded name is kept. Companion files (`.rom1`, `.rom2`, `.nvm`,
        `.mec`) land beside it under their own names, where PCSX2 looks for
        them.

        Args:
            source: The firmware file.

        Returns:
            One target in the BIOS folder PCSX2.ini names.
        """
        return [firmware.Target(_bios_dir(), PurePosixPath(source.name))]

    def import_spec(self) -> imports.ImportSpec:
        """Declare what PCSX2 takes: one folder memory card, as kind `save` or `memcard`.

        Players call the card either, so both kinds take the same shape, and
        the card lands as the broker's slot-1 card. States stay on the push
        route, which restamps them into `state_slot`. A folder card holds
        every game's saves, so no member is held to the session's serial.

        Returns:
            The spec.
        """
        card = (f"<card>/{SLOT1_MARKER} and its game folders",)
        return imports.ImportSpec(
            kinds=(imports.KindSpec("save", card), imports.KindSpec("memcard", card)),
            state_channel="push",
            card_subtree=self.memory_card_subtree,
        )

    def place_import(
        self, member: imports.ImportMember, spec: imports.ImportSpec, ctx: imports.ImportCtx
    ) -> Union[imports.Placement, imports.ImportRefusal]:
        """Place one file of the declared folder card inside the broker's slot-1 card.

        No member is held to the session's serial: one card holds many
        games' saves, and a player's card rightly carries the others.

        Args:
            member: The member, already past the kind gate.
            spec: This emulator's spec.
            ctx: The launch context.

        Returns:
            The placement, or a refusal.
        """
        return _place_card(member)

    def validate_import_plan(
        self, plan: list[imports.Placement], ctx: imports.ImportCtx
    ) -> list[imports.ImportRefusal]:
        """Refuse an imported card that is not one whole folder card, alone in the archive.

        Slot 1 mounts one card, so every member must come from one card
        folder. The archive must not carry a `memcards/` card of its own: the
        import would be merged into it, or leave it beside the slot-1 card,
        mounted nowhere, with its saves out of play. PCSX2 skips a folder
        with no `_pcsx2_superblock`, and an empty one is a card cut short.

        The first of those checks that fails refuses every member the shared
        one-member-per-destination check has not already refused. A member it
        did refuse still counts toward the facts: two cards' superblocks
        clash with each other, and are still two cards. With the card on its
        own routes this session, `check_plan` has already refused every
        member as `memcard_synced_separately`.

        Args:
            plan: The placements that passed every per-member check.
            ctx: The launch context; its `archive_paths` are the archive's ordinary members.

        Returns:
            One refusal per card member the shared check left alone, or none.
        """
        if not plan or self.memory_card_subtree in ctx.excluded:
            return []
        conflicted = imports.destination_conflicts(plan, ctx.archive_paths, False)
        live = [p for p in plan if p.member.name not in conflicted]
        if not live:
            return []
        cards = MEMCARD_DIR.name
        roots = sorted({_card_parts(p.member.parts)[0] for p in plan})
        superblock = PurePosixPath(cards, SLOT1_CARD_NAME, SLOT1_MARKER)
        sizes = [p.member.size for p in plan if p.dest == superblock]
        problem: Optional[tuple[str, str, str]] = None
        if len(roots) > 1:
            problem = ("destination_conflict", _ONE_CARD, f"cards declared: {', '.join(roots)}")
        elif any(PurePosixPath(rel).parts[:1] == (cards,) for rel in ctx.archive_paths):
            # Keyed the way the shared check keys them: PurePosixPath drops `.`
            # and empty components, so `./memcards/x` is under `memcards/`.
            problem = ("destination_conflict", _ONE_CARD, f"the archive already carries a {cards}/ card")
        elif not sizes:
            problem = ("shape_unverified", _CARD_EXPECTED, f"no {SLOT1_MARKER}: not a whole folder card")
        elif 0 in sizes:
            problem = ("incomplete_unit", _CARD_EXPECTED, f"the card's {SLOT1_MARKER} is empty")
        if problem is None:
            return []
        reason, expected, detail = problem
        return [imports.ImportRefusal(reason, p.member.name, expected, detail=detail) for p in live]

    def identity_source(self) -> Optional[imports.IdentitySource]:
        """Take the session's serial from RomM, for the push route's check.

        The broker never reads a serial off the disc, so RomM's `title_id` is
        the only source. No imported member is held to it; a pushed state
        named for another serial is refused.

        Returns:
            A PlayStation serial source with no rom reader.
        """
        return imports.IdentitySource("ps_serial_dashed")

    def save_and_exit(self, slot: Optional[int]) -> dict[str, Any]:
        """Save a state if asked, then stop the emulator.

        Args:
            slot: Slot RomM asked to save into (resolved to `state_slot`), or None to exit
                without saving a state.

        Returns:
            A dict with `state_saved` (bool), `state_slot` (the effective slot, or None when no
            save was requested) and `state_file` (a dict of `path`, `size` and `mtime` for the
            saved state, or None).
        """
        saved = False
        state_file: Optional[dict[str, Any]] = None
        if slot is not None and self.alive():
            saved = self.save_state(slot)
            if saved:
                p = self.state_path()
                if p is not None:
                    try:
                        st = p.stat()
                    except OSError as exc:
                        log.warning("could not stat saved state %s: %s", p, exc)
                        saved = False
                    else:
                        state_file = {"path": str(p), "size": st.st_size, "mtime": st.st_mtime}
        self.stop()
        return {
            "state_saved": saved,
            "state_slot": self.state_slot if slot is not None else None,
            "state_file": state_file,
        }

    def apply_ra_login(self, login: Optional[RetroAchievementsLogin]) -> None:
        """Hold the player's RetroAchievements login for `launch` to pin on disk.

        Args:
            login: The controlling player's login, or None to ensure none is pinned.
        """
        self._ra_login = login

    @classmethod
    def clear_ra_login(cls) -> None:
        """Remove RetroAchievements credentials from `secrets.ini` and `PCSX2.ini`.

        Called on every teardown path after PCSX2 is confirmed stopped, plus on
        orphan reap and broker startup; see `_blank_ra_login`.
        """
        _blank_ra_login()

    def stop(self) -> None:
        """Invalidate any in-flight boot watchdog, and any state load it might still deliver, then kill."""
        self._launch_seq += 1
        super().stop()
