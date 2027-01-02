"""PPSSPP (Sony PSP) launcher: ROM resolution, ini patching, and hotkey save states.

PPSSPP has no control socket. Everything the broker needs pinned lives in two
inis, both patched before every launch. ppsspp.ini gets FirstRun and
CheckForNewVersion so a freshly seeded /config never opens the setup wizard or
an update toast behind a session nobody can click into, and StateSlot so every
save/load hotkey lands on the broker's one working slot without ever cycling
it. controls.ini gets the bracket keys added to Save State and Load State:
F1-F12 never reach PPSSPP through this container's streaming/input stack
(confirmed empirically, including with a real keyboard through the user's own
desktop session), so the brackets go in on every launch rather than being
trusted to survive from a one-off manual bind through PPSSPP's own remap UI.
They are merged into the action's existing comma-separated mapping list, not
written over it, so whatever else the player bound to those actions still
works. Both files are written with a leading UTF-8 BOM; the patcher has to strip
it on read and put it back on write; a naive line scan would loosen the BOM
onto the first `[section]` line and never match it.

Save states have no boot-time load flag, unlike Dolphin's `-s`, so a resume
always goes through the deferred hotkey load below rather than loading before
the window exists to fail into.
"""

import logging
import os
import re
import stat
import subprocess
import tempfile
import time
from collections.abc import Iterable, Iterator
from pathlib import Path, PurePosixPath
from threading import Thread
from typing import Any, Optional, Union

from .. import imports, settings
from . import extraction_cache
from .base import (
    ROM_SEARCH_GLOBS,
    Emulator,
    RetroAchievementsLogin,
    base_launch_env,
    has_hidden_part,
    remove_stale_temp,
    search_rom_folder,
    set_ini_keys,
    write_private_file,
    xdg_config_dir,
    xdg_data_dir,
)
from .extraction_cache import ExtractionCache

log = logging.getLogger(__name__)

ROM_ROOT = Path(os.environ.get("ROM_ROOT", "/romm"))
"""Root of the RomM library mount (env `ROM_ROOT`, default `/romm`).

A resolved ROM must sit under it; candidates resolving outside are discarded.
"""

CONFIG_DIR = xdg_config_dir("ppsspp")
"""PPSSPP's config root, which also holds the emulated memory stick.

Not configurable, and deliberately: nothing on PPSSPP's command line names it,
so an override would move only the copy the broker reads and writes. Since the
save data and states live under it too, that would point the dump and restore
at a tree PPSSPP does not write to. `launch` exports the root this resolved to
instead, which is an agreement the two cannot fall out of.
"""
PSP_DIR = CONFIG_DIR / "PSP"
"""The emulated memory stick root, holding save data, states and the system inis."""
SYSTEM_DIR = PSP_DIR / "SYSTEM"
"""Directory holding ppsspp.ini and controls.ini."""
INI_PATH = SYSTEM_DIR / "ppsspp.ini"
"""The main ini the broker patches before every launch."""
CONTROLS_INI_PATH = SYSTEM_DIR / "controls.ini"
"""The control mapping ini the broker patches before every launch."""
INSTANCE_SHM_PATH = Path("/dev/shm/PPSSPP_ID")
"""POSIX shared-memory file PPSSPP uses to count running instances.

PPSSPP creates `/PPSSPP_ID` via `shm_open` (which lands at
`/dev/shm/PPSSPP_ID` on Linux) and increments its counter at startup, only
unlinking the file on a clean exit. Because the broker ends PPSSPP with a
signal, a leftover file makes every later launch treat itself as a secondary
instance and mute game audio (`iGameVolume = 0`).
"""
STATE_DIR = PSP_DIR / "PPSSPP_STATE"
"""Directory PPSSPP writes its `.ppst` save states and their `.jpg` screenshots into."""
PPSSPP_LOG_PATH = Path(os.environ.get("PPSSPP_LOG_PATH", "/config/ppsspp.log"))
"""Log file the broker tails for this emulator (env `PPSSPP_LOG_PATH`, default `/config/ppsspp.log`)."""

STATE_SLOT = int(os.environ.get("PPSSPP_STATE_SLOT", "1"))
"""The one slot the broker works in (env `PPSSPP_STATE_SLOT`, default 1).

RomM holds the library of states, so a requested slot resolves to this one
and the routes echo the effective slot.
"""

SAVE_KEY = "bracketleft"
"""xdotool key for saving the working slot.

F1-F12 never reach PPSSPP through this container's streaming/input stack
(confirmed empirically: bound and unbound alike, nothing was ever
delivered), so the working hotkeys are the bracket keys instead. The
device-1 code is NKCODE (device 1 is the keyboard; device 10 entries
elsewhere in this file are the gamepad's own, unrelated numbering) per
PPSSPP's `Qt/NKCodeFromQt.h`, which maps `Qt::Key_BracketLeft/Right` to
`NKCODE_LEFT_BRACKET/RIGHT_BRACKET` (71/72, `Common/Input/KeyCodes.h`), not
the 132/134 an earlier remap-UI capture recorded, which traced back to the
same broken injection path this binding works around.
"""
LOAD_KEY = "bracketright"
"""xdotool key for loading the working slot; see `SAVE_KEY` for why it is a bracket key."""

STATE_WAIT = float(os.environ.get("PPSSPP_STATE_WAIT", "20.0"))
"""Seconds a save state has to land on disk after the save hotkey (env `PPSSPP_STATE_WAIT`, default 20)."""
STATE_STABLE = float(os.environ.get("PPSSPP_STATE_STABLE", "1.5"))
"""Seconds a state's size and mtime must both hold still before the write counts as finished.

From env `PPSSPP_STATE_STABLE`, default 1.5. Long enough that a stalled write
is not mistaken for a finished one, short enough to stay well inside
`STATE_WAIT`.
"""
LOAD_WAIT = float(os.environ.get("PPSSPP_LOAD_WAIT", "20.0"))
"""Seconds PPSSPP has to read the state back after the load hotkey (env `PPSSPP_LOAD_WAIT`, default 20)."""
LOAD_SETTLE = float(os.environ.get("PPSSPP_LOAD_SETTLE", "2.0"))
"""Seconds a load gets to deserialize once the state file has been read.

From env `PPSSPP_LOAD_SETTLE`, default 2. The deserialize itself is
unobservable from outside the process, so this is the one bounded guess in
the load path.
"""
_ATIME_BACKDATE = 1.0
"""Seconds a state's access time is set behind its mtime, so the next read of it stands out."""

RESUME_LOAD_WAIT = float(os.environ.get("PPSSPP_RESUME_LOAD_WAIT", "90.0"))
"""Seconds a deferred resume has to find both a state file and a game window (env `PPSSPP_RESUME_LOAD_WAIT`).

Defaults to 90. One budget covers both: a resume state is usually already on
disk from the save archive, so nearly all of it goes on the boot.
"""
RESUME_LOAD_SETTLE = float(os.environ.get("PPSSPP_RESUME_LOAD_SETTLE", "12.0"))
"""Seconds to wait after the game window is up before the load hotkey goes in.

From env `PPSSPP_RESUME_LOAD_SETTLE`, default 12. PPSSPP titles its window
with the game as soon as the disc is mounted, but keeps loading and
registering HLE module state well past that point, and a load that lands
before the event table is complete leaves the core reporting an unregistered
event and a black screen. This is not the wait for the window itself (that is
polled for): it is the margin between a window saying a game is running and a
core that can actually be loaded into.
"""

ROM_EXTENSIONS = (".chd", ".cso", ".pbp", ".iso", ".elf", ".prx")
"""All formats PPSSPP boots directly, best first.

Best means most likely to be the verified, compressed copy; a folder holding
several candidates picks by this order. PSP has no multi-disc titles, so
there is no disc number to rank on.
"""

_ARCHIVE_EXTS = extraction_cache._ARCHIVE_EXTS
"""Archive formats a ROM can come in: `.7z`, `.zip` and `.rar`. PPSSPP boots none of them itself."""

CACHE_DIR = Path(os.environ.get("PPSSPP_CACHE_DIR", str(xdg_data_dir("ppsspp") / "extracted")))
"""Where archived ROMs are extracted and booted from (env `PPSSPP_CACHE_DIR`).

Defaults to `$XDG_DATA_HOME/ppsspp/extracted`.

An extraction is kept and reused by every later launch of the same archive.
"""
CACHE_MAX_GB = float(os.environ.get("PPSSPP_CACHE_MAX_GB", "20"))
"""Cap on the extraction cache in GB (env `PPSSPP_CACHE_MAX_GB`, default 20).

The least recently booted ROMs are evicted to make room for a new one.
"""
ARCHIVE_LIST_TIMEOUT = 60.0
"""Seconds `7z` or `unrar` gets to list an archive's members before it is considered hung."""

_MAX_MEMBER_DEPTH = max(len(PurePosixPath(g).parts) for g in ROM_SEARCH_GLOBS)
"""How deep in an archive a PSP image can sit and still be found once extracted, from `ROM_SEARCH_GLOBS`."""

_STAGING_SUFFIX = ".tmp"
"""Suffix PPSSPP saves a state under before renaming it over the real name once the save succeeds."""

_STATE_NAME_RE = re.compile(r"(?P<prefix>[^/]+)_(?P<slot>\d+)\.ppst", re.ASCII)
"""Matches `<game id>_<version>_<slot>.ppst`, the name PPSSPP builds for a save state.

PPSSPP writes a `.jpg` of its own beside it, under the same stem.
"""

_STATE_JPG_RE = re.compile(r"(?P<prefix>[^/]+)_(?P<slot>\d+)\.jpg", re.ASCII)
"""Matches `<game id>_<version>_<slot>.jpg`, the screenshot PPSSPP writes beside a state."""

_SAVEDATA = "SAVEDATA"
"""The memory stick folder PSP games keep their save folders in."""

_SAVE_EXPECTED = "a PSP save folder, SAVEDATA/<product code><suffix>/, holding PARAM.SFO"
"""What a `save` member must look like, for refusals."""

_STATE_EXPECTED = "one PPSSPP state, <game id>_<version>_<n>.ppst, and optionally its .jpg"
"""What a `state` member must look like, for refusals."""

_XDOTOOL = os.environ.get("XDOTOOL_BIN", "xdotool")
_WINDOW_CLASS = "PPSSPPQt"
_GAME_TITLE_MARK = " - "
"""Substring a PPSSPP window title gains once a game is running.

Before a game is running the title is just `PPSSPP <ver>`; once one is
loaded PPSSPP appends ` - <id> : <name>`, which is what a hotkey needs.
"""

_INI_SECTION = "General"
_INI_PATCHES: dict[tuple[str, str], str] = {
    (_INI_SECTION, "FirstRun"): "False",
    (_INI_SECTION, "CheckForNewVersion"): "False",
    (_INI_SECTION, "StateSlot"): str(STATE_SLOT),
}
"""Settings forced into ppsspp.ini: no first-run wizard, no update toast, and the working slot pinned."""

_CONTROLS_SECTION = "ControlMapping"
_CONTROLS_DEFAULTS: dict[tuple[str, str], str] = {
    (_CONTROLS_SECTION, "Up"): "1-19,10-19",
    (_CONTROLS_SECTION, "Down"): "1-20,10-20",
    (_CONTROLS_SECTION, "Left"): "1-21,10-21",
    (_CONTROLS_SECTION, "Right"): "1-22,10-22",
    (_CONTROLS_SECTION, "Circle"): "1-52,10-190",
    (_CONTROLS_SECTION, "Cross"): "1-54,10-189",
    (_CONTROLS_SECTION, "Square"): "1-29,10-191",
    (_CONTROLS_SECTION, "Triangle"): "1-47,10-188",
    (_CONTROLS_SECTION, "Start"): "1-62,10-197",
    (_CONTROLS_SECTION, "Select"): "1-66,10-196",
    (_CONTROLS_SECTION, "L"): "1-45,10-194",
    (_CONTROLS_SECTION, "R"): "1-51,10-195",
    (_CONTROLS_SECTION, "An.Up"): "1-37,10-4003",
    (_CONTROLS_SECTION, "An.Down"): "1-39,10-4002",
    (_CONTROLS_SECTION, "An.Left"): "1-38,10-4001",
    (_CONTROLS_SECTION, "An.Right"): "1-40,10-4000",
    (_CONTROLS_SECTION, "Analog limiter"): "1-60",
    (_CONTROLS_SECTION, "RapidFire"): "1-59",
    (_CONTROLS_SECTION, "Fast-forward"): "1-61",
    (_CONTROLS_SECTION, "Pause"): "1-111,10-109,10-104,10-4034",
    (_CONTROLS_SECTION, "Pause (no menu)"): "1-138",
    (_CONTROLS_SECTION, "SpeedToggle"): "1-68",
    (_CONTROLS_SECTION, "Analog speed"): "10-4036",
    (_CONTROLS_SECTION, "Rewind"): "1-67",
    (_CONTROLS_SECTION, "Toggle Debugger"): "1-142",
}
"""PPSSPP 1.20.4 Linux default `[ControlMapping]` bindings (keyboard device 1 + pad 0 device 10).

Derived from `Core/KeyMapDefaults.cpp` (`defaultQwertyKeyboardKeyMap` and
`defaultPadMap`), `Core/KeyMap.cpp` (`psp_button_names`), and
`Common/Input/KeyCodes.h` + `Common/Input/InputState.h` (axis codes encoded
as `4000 + axis * 2 + (1 if direction < 0 else 0)`).

Once `controls.ini` has a `[ControlMapping]` section, `KeyMap::LoadFromIni`
erases the default mapping of every action absent from that section, so
seeding only `Save State` and `Load State` leaves gameplay controls unbound.
"""
_CONTROLS_PATCHES: dict[tuple[str, str], str] = {
    (_CONTROLS_SECTION, "Save State"): "1-71",
    (_CONTROLS_SECTION, "Load State"): "1-72",
}
"""Bindings added to controls.ini: device-1 (keyboard) NKCODE for the bracket keys.

See the `SAVE_KEY` note for where 71/72 come from. These are merged into
whatever the action already carries rather than replacing it, so a pad button
or a second key the player mapped to Save State keeps working.
"""

RA_TOKEN_PATH = SYSTEM_DIR / "ppsspp_retroachievements.dat"
"""File holding PPSSPP's raw RetroAchievements Connect token (`NativeSaveSecret("retroachievements")`)."""

RA_INI_SECTION = "Achievements"
"""`ppsspp.ini` section registered for `achievementSettings` in PPSSPP `Core/Config.cpp`."""

RA_USERNAME_KEY = "AchievementsUserName"
"""`ppsspp.ini` key for the RetroAchievements account name (`g_Config.sAchievementsUserName`)."""

RA_ENABLE_KEY = "AchievementsEnable"
"""`ppsspp.ini` key enabling RetroAchievements (`g_Config.bAchievementsEnable`)."""

RA_HARDCORE_KEY = "AchievementsChallengeMode"
"""`ppsspp.ini` key for RetroAchievements hardcore mode (`g_Config.bAchievementsHardcoreMode`)."""

RA_FORCE_ENABLE = True
"""Force `AchievementsEnable = True` while pinning a login; leave untouched when no login is sent."""

RA_FORCE_HARDCORE_OFF = True
"""Pin `AchievementsChallengeMode = False` while pinning a login so save-state resume keeps working."""

_RA_FORBIDDEN_CHARS = ("\r", "\n", "\x00")
"""Control characters refused in RetroAchievements credentials before touching disk."""


def _qualifying(
    candidates: Iterable[Path], base: Path, exts: tuple[str, ...], root: Path
) -> Iterator[tuple[str, int, Path, Path]]:
    """The candidates that are real, visible files with one of `exts`, inside `root`.

    Args:
        candidates: Paths found under the ROM folder.
        base: The ROM folder the candidates are relative to.
        exts: The lower-cased suffixes that count.
        root: The tree every candidate must resolve inside.

    Yields:
        Each qualifying candidate's suffix, its depth under `base`, the path
        as found, and its resolved path.
    """
    for p in candidates:
        ext = p.suffix.lower()
        if ext not in exts:
            continue
        try:
            rel = p.relative_to(base)
            if has_hidden_part(rel) or not p.is_file():
                continue
            real = p.resolve()
            depth = len(rel.parts)
        except (OSError, ValueError) as exc:
            log.debug("ppsspp: skipping candidate %s: %s", p, exc)
            continue
        if real.is_relative_to(root):
            yield ext, depth, p, real


def _pick_rom_file(candidates: Iterable[Path], base: Path, root: Optional[Path] = None) -> Optional[Path]:
    """Pick the best bootable ROM out of a set of candidate paths.

    Hidden files, unsupported extensions, non-files and anything resolving
    outside `root` are dropped. The rest rank by position in
    `ROM_EXTENSIONS`, then by depth and name.

    Args:
        candidates: Paths found under the ROM folder.
        base: The ROM folder the candidates are relative to.
        root: The tree every pick must resolve inside; `ROM_ROOT` when None.

    Returns:
        The resolved path of the winning ROM, or None when nothing qualifies.
    """
    ranked = [
        (ROM_EXTENSIONS.index(ext), depth, p.name.lower(), real)
        for ext, depth, p, real in _qualifying(candidates, base, ROM_EXTENSIONS, root or ROM_ROOT.resolve())
    ]
    if not ranked:
        return None
    return min(ranked)[-1]


def _extracted_rom(folder: Path) -> Optional[Path]:
    """The ROM to boot out of an extracted archive, ranked as a ROM folder is.

    Args:
        folder: Where the archive was extracted to.

    Returns:
        The ROM, or None when the extraction holds nothing PPSSPP boots.
    """
    try:
        root = folder.resolve()
    except OSError as exc:
        log.warning("ppsspp: could not resolve the extraction %s: %s", folder, exc)
        return None
    return _pick_rom_file(search_rom_folder(folder, logger=log), folder, root)


def _archive_holds_rom(archive: Path) -> bool:
    """Whether an archive's members include a format PPSSPP boots.

    Checked before the launch, off its member listing, so an archive holding
    no PSP image is a clean refusal rather than an extraction that fails.
    Only members `_extracted_rom` would find count: no deeper than one folder
    down, and not hidden.

    Args:
        archive: The archive.

    Returns:
        True when a member carries one of `ROM_EXTENSIONS`; a refusal is logged.
    """
    try:
        members = extraction_cache.list_members(archive, ARCHIVE_LIST_TIMEOUT, "ppsspp")
    except RuntimeError as exc:
        log.warning("ppsspp: could not list %s: %s", archive.name, exc)
        return False
    for member in members:
        path = PurePosixPath(member.replace("\\", "/"))
        reachable = 1 <= len(path.parts) <= _MAX_MEMBER_DEPTH and not has_hidden_part(path)
        if reachable and path.suffix.lower() in ROM_EXTENSIONS:
            return True
    log.warning(
        "ppsspp: %s holds nothing PPSSPP boots within one folder of its top (%s)",
        archive.name,
        ", ".join(ROM_EXTENSIONS),
    )
    return False


_CACHE = ExtractionCache(
    name="ppsspp",
    cache_dir=lambda: CACHE_DIR,
    enabled=lambda: settings.PPSSPP_CACHE_ENABLED,
    max_gb=lambda: CACHE_MAX_GB,
    find_boot_target=_extracted_rom,
    missing_target_error="held no PSP image",
)
"""Extracts archived ROMs into CACHE_DIR, one folder per archive, reused on every later launch."""


def sweep_stale_extractions() -> None:
    """Remove extraction scratch dirs orphaned by a crashed broker process.

    Call once at broker startup, so the space is reclaimed before the first
    launch rather than only when the next extraction happens to run.
    """
    try:
        _CACHE.sweep_stale_extractions()
    except (RuntimeError, OSError) as exc:
        log.warning("ppsspp cache: startup scratch sweep skipped: %s", exc)


def _merge_binding(existing: str, required: str) -> str:
    """Add one mapping to an action's binding list without dropping the rest.

    PPSSPP keeps every binding for an action on a single comma-separated
    line, so rewriting that line whole is what silently unmaps the pad button
    or second key a player put on the same action.

    Args:
        existing: The value side of the action's line, as the ini holds it.
        required: The `device-keycode` mapping the broker needs bound.

    Returns:
        The action's mappings with `required` appended, or unchanged when it is already there.
    """
    parts = [p.strip() for p in existing.split(",") if p.strip()]
    if required not in parts:
        parts.append(required)
    return ",".join(parts)


def _section_has_other_keys(lines: list[str], target_section: str, ignored_keys: set[str]) -> bool:
    """Return True if `target_section` defines any key outside `ignored_keys`.

    Args:
        lines: Lines read from the ini file (BOM already stripped).
        target_section: Section name to inspect, without brackets.
        ignored_keys: Key names that do not count as existing mappings.

    Returns:
        True when `target_section` holds at least one key not in `ignored_keys`.
    """
    section = ""
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", ";")):
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped[1:-1]
            continue
        if section == target_section and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key and key not in ignored_keys:
                return True
    return False


def _write_ini_atomic(path: Path, text: str) -> None:
    """Write `text` to `path` via a same-directory temp file and atomic replace.

    Args:
        path: Destination ini file path.
        text: Full UTF-8 contents to write.

    Raises:
        OSError: When creating, writing, or replacing the file fails.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        mode = 0o644
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _patch_ini_file(
    path: Path,
    patches: dict[tuple[str, str], str],
    merge_existing: bool = False,
    seed_defaults: Optional[dict[tuple[str, str], str]] = None,
) -> None:
    """Force a set of settings into one of PPSSPP's inis before every launch.

    Written and read with a leading UTF-8 BOM, matching PPSSPP's own files: a
    naive scan without `utf-8-sig` would loosen the BOM onto the first
    `[section]` line and never match it. Missing files and existing files whose
    target section has no keys outside `patches` receive `seed_defaults` (when
    provided) alongside `patches`. Existing keys are rewritten in place, missing
    ones are added under their section (created when absent), and every write
    goes atomically through a same-directory temp file.

    Args:
        path: The ini file to patch.
        patches: `(section, key)` to the value the broker needs the key to carry.
        merge_existing: Treat an existing value as a comma-separated list and
            add the broker's value to it instead of replacing the line. Set
            for controls.ini, where the line is the player's whole mapping for
            that action, not a setting the broker owns.
        seed_defaults: Optional `(section, key)` defaults written alongside
            `patches` when the file is missing or its seeded section holds no
            keys outside `patches`.

    Raises:
        RuntimeError: When the file could not be read or rewritten. Launching
            on an unpatched config is worse than not launching: ppsspp.ini
            unpatched parks the session on the setup wizard nobody can click
            through, and controls.ini unpatched leaves the bracket keys
            unbound, so every save and load hotkey the broker sends does
            nothing while the routes still report success.
    """
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines() if path.exists() else []
        effective_patches = patches
        if seed_defaults:
            seed_sections = {sec for sec, _ in seed_defaults}
            if not any(
                _section_has_other_keys(lines, sec, {k for s, k in patches if s == sec})
                for sec in seed_sections
            ):
                effective_patches = {**seed_defaults, **patches}
        section = ""
        applied: set[tuple[str, str]] = set()
        new_lines: list[str] = []
        for line in lines:
            stripped = line.strip()
            if stripped.startswith("[") and stripped.endswith("]"):
                section = stripped[1:-1]
                new_lines.append(line)
                continue
            key_raw, sep, val_raw = stripped.partition("=")
            if sep:
                line_key = key_raw.strip()
                if (section, line_key) in effective_patches:
                    val = effective_patches[(section, line_key)]
                    value = _merge_binding(val_raw, val) if merge_existing else val
                    new_lines.append(f"{line_key} = {value}")
                    applied.add((section, line_key))
                    continue
            new_lines.append(line)
        missing_by_section: dict[str, list[tuple[str, str]]] = {}
        for (sec, key), val in effective_patches.items():
            if (sec, key) not in applied:
                missing_by_section.setdefault(sec, []).append((key, val))
        if missing_by_section:
            present = {
                ln.strip()[1:-1]
                for ln in new_lines
                if ln.strip().startswith("[") and ln.strip().endswith("]")
            }
            for sec, entries in missing_by_section.items():
                formatted = [f"{key} = {val}" for key, val in entries]
                if sec in present:
                    out: list[str] = []
                    inserted = False
                    for ln in new_lines:
                        out.append(ln)
                        if not inserted and ln.strip() == f"[{sec}]":
                            out.extend(formatted)
                            inserted = True
                    new_lines = out
                else:
                    if new_lines:
                        new_lines.append("")
                    new_lines.extend([f"[{sec}]", *formatted])
                    present.add(sec)
        _write_ini_atomic(path, "\ufeff" + "\n".join(new_lines) + "\n")
    except (OSError, UnicodeDecodeError) as exc:
        log.exception("ppsspp: %s patch failed at %s, refusing to launch", path.name, path)
        raise RuntimeError(f"could not apply broker settings to {path}: {exc}") from exc


def _clear_instance_shm() -> None:
    """Unlink `INSTANCE_SHM_PATH` if present so the next launch keeps audio.

    Missing files are a no-op; `OSError` is logged as a warning so an
    unwritable `/dev/shm` never blocks launch or teardown.
    """
    try:
        INSTANCE_SHM_PATH.unlink(missing_ok=True)
    except OSError as exc:
        log.warning("clear instance shm: could not unlink %s: %s", INSTANCE_SHM_PATH, exc)


def _patch_config() -> None:
    """Patch both ppsspp.ini and controls.ini with the broker's forced settings.

    Raises:
        RuntimeError: When either ini could not be patched; see `_patch_ini_file`.
    """
    _patch_ini_file(INI_PATH, _INI_PATCHES)
    _patch_ini_file(
        CONTROLS_INI_PATH,
        _CONTROLS_PATCHES,
        merge_existing=True,
        seed_defaults=_CONTROLS_DEFAULTS,
    )


def _state_for_slot(slot: int) -> Optional[Path]:
    """Find the most recently written state in `slot`.

    Args:
        slot: The slot number, matched as the `_<slot>.ppst` suffix.

    Returns:
        The newest state in `slot` by mtime, or None if it holds nothing.
    """
    if not STATE_DIR.is_dir():
        return None
    candidates: list[tuple[float, Path]] = []
    for p in STATE_DIR.glob(f"*_{slot}.ppst"):
        try:
            candidates.append((p.stat().st_mtime, p))
        except OSError as exc:
            # Unlike _snapshot, a dropped candidate here can leave an older
            # state silently picked as the newest, which reads as a good
            # resume of the wrong save.
            log.warning("ppsspp: could not stat state candidate %s for slot %d: %s", p, slot, exc)
    if not candidates:
        return None
    return max(candidates)[1]


def _snapshot() -> dict[Path, tuple[int, float]]:
    """Snapshot every state in the broker's working slot.

    Returns:
        A dict of state path to `(size, mtime)`, empty when the directory is missing. Files that
        vanish mid-scan are skipped.
    """
    if not STATE_DIR.is_dir():
        return {}
    snap: dict[Path, tuple[int, float]] = {}
    for p in STATE_DIR.glob(f"*_{STATE_SLOT}.ppst"):
        try:
            st = p.stat()
            snap[p] = (st.st_size, st.st_mtime)
        except OSError as exc:
            log.debug("ppsspp: state %s vanished mid-scan, skipping: %s", p, exc)
    return snap


def _staging_in_flight(state: Path) -> bool:
    """Whether PPSSPP still has the staging file for `state` on disk.

    Args:
        state: The state file the save is expected to land on.

    Returns:
        True while a `_STAGING_SUFFIX` sibling exists, False when it is gone
        or cannot be looked at.
    """
    try:
        return state.with_name(state.name + _STAGING_SUFFIX).exists()
    except OSError as exc:
        log.warning("could not look for a staging file beside %s: %s", state.name, exc)
        return False


def _wait_for_state_write(before: dict[Path, tuple[int, float]], deadline: float) -> bool:
    """Poll the working slot until a write completes or the deadline passes.

    The hotkey is fire-and-forget, so the file itself is the only
    acknowledgement there is. A write only counts as complete once the state
    is non-empty, PPSSPP's staging file for it is gone (it saves to that name
    and renames it over the real one once the save succeeds), and neither
    size nor mtime has moved for `STATE_STABLE`. Size alone over a short
    window is not enough: an emulator that stalls mid-write passes that test,
    and the broker would ship a truncated state to RomM as the player's
    progress. A target that disappears mid-write is dropped and the scan
    starts over.

    Args:
        before: Snapshot from `_snapshot` taken before the hotkey was sent.
        deadline: `time.monotonic` value to give up at.

    Returns:
        True once a new or modified state has settled, False on timeout.
    """
    POLL_SECS = 0.1
    target: Optional[Path] = None
    last: Optional[tuple[int, float]] = None
    stable_since = 0.0
    while time.monotonic() < deadline:
        after = _snapshot()
        if target is None:
            for p, stamp in after.items():
                if before.get(p) != stamp:
                    target = p
                    last = stamp
                    stable_since = time.monotonic()
                    break
        else:
            cur = after.get(target)
            if cur is None:
                log.warning("save state %s vanished mid-write, waiting for another", target.name)
                target = None
                last = None
            elif cur != last:
                last = cur
                stable_since = time.monotonic()
            elif cur[0] == 0 or _staging_in_flight(target):
                stable_since = time.monotonic()
            elif time.monotonic() - stable_since >= STATE_STABLE:
                log.info("save state write complete: %s (%d bytes)", target.name, cur[0])
                return True
        time.sleep(POLL_SECS)
    if target is not None:
        log.warning("save state %s never finished writing before the deadline", target.name)
    else:
        log.warning("no save state was written before the deadline")
    return False


def _backdate_atime(path: Path) -> Optional[float]:
    """Stamp `path`'s access time behind its own mtime and return what was written.

    Under `relatime`, the mount default, the kernel refreshes an access time
    only while it still sits at or behind the file's mtime. A state loaded
    twice in one session would already carry an atime past its mtime by the
    second load, and that read would leave no trace at all, so the stamp goes
    back behind the mtime before every load.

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
        log.warning("could not backdate the access time of the state %s: %s", path, exc)
        return None
    return marker


def _atime_tracked(dir_path: Path) -> bool:
    """Tell whether reading a file in `dir_path` moves its access time.

    A `noatime` mount records nothing, and on one of those the read a load
    makes is invisible: without this the broker would report every load as
    failed. Measured on a scratch file, because the probe's own read is the
    thing being measured and making it against the state would spend the
    backdated marker the load itself needs.

    Args:
        dir_path: The directory the state file lives in.

    Returns:
        True only when the probe's read demonstrably moved the access time.
    """
    probe = dir_path / f".atime-probe.{os.getpid()}"
    try:
        probe.write_bytes(b"probe")
        st = probe.stat()
        marker = st.st_mtime - _ATIME_BACKDATE
        os.utime(probe, (marker, st.st_mtime))
        with probe.open("rb") as fh:
            fh.read(1)
        moved = probe.stat().st_atime > marker
    except OSError as exc:
        log.warning("could not probe access-time tracking in %s: %s", dir_path, exc)
        return False
    finally:
        try:
            probe.unlink(missing_ok=True)
        except OSError as exc:
            log.warning("could not remove the access-time probe %s: %s", probe, exc)
    return moved


def _wait_for_state_read(path: Path, marker: float, deadline: float) -> bool:
    """Poll until `path`'s access time moves past `marker`, or the deadline passes.

    Args:
        path: The state file whose access time was backdated to `marker`.
        marker: The access time stamped on before the load hotkey was sent.
        deadline: `time.monotonic` value to give up at.

    Returns:
        True once the access time has moved past `marker`, False on timeout or if the file goes
        away first.
    """
    POLL_SECS = 0.1
    while time.monotonic() < deadline:
        try:
            if path.stat().st_atime > marker:
                return True
        except OSError as exc:
            log.warning("state %s went away while waiting for the load to read it: %s", path, exc)
            return False
        time.sleep(POLL_SECS)
    return False


def _restamp_slot(filename: str, slot: int) -> Optional[str]:
    """Rename a state for `slot`, keeping the game id and version that tie it to its game.

    PPSSPP resolves a state by the game id (and version) in the name, so that
    is what has to survive the trip; the slot a stored capture happens to
    carry is rewritten into this broker's one working slot.

    Args:
        filename: The basename a stored state arrived with.
        slot: The slot to stamp into the name.

    Returns:
        The same state named for `slot`, or None if `filename` is not a state name.
    """
    match = _STATE_NAME_RE.fullmatch(filename)
    if match is None:
        return None
    return f"{match.group('prefix')}_{slot}.ppst"


def _place_save(
    member: imports.ImportMember, session: imports.SessionIdentity
) -> Union[imports.Placement, imports.ImportRefusal]:
    """Place a file of a PSP save folder under `SAVEDATA`.

    The folder is found below at most one wrapper: `PSP/SAVEDATA`,
    `SAVEDATA` or nothing, after dropping one folder the player copied the
    whole memory stick into. Its product code is only logged when it is not
    the session's: a sequel reads its predecessor's saves.

    Args:
        member: The member.
        session: The session's identity.

    Returns:
        The placement, or a refusal.
    """
    parts = member.parts
    if len(parts) > 2 and parts[1] == "PSP":
        parts = parts[1:]
    if len(parts) == 1:
        if parts[0].lower().endswith(".srm"):
            return imports.ImportRefusal(
                "source_incompatible", member.name, _SAVE_EXPECTED, detail="a RetroArch save file"
            )
        return imports.ImportRefusal(
            "unrecognised_layout", member.name, _SAVE_EXPECTED, detail="a single file; a PSP save is a folder"
        )
    head = parts[1:] if parts[0] == "PSP" else parts
    if head[0] == "SYSTEM":
        return imports.ImportRefusal(
            "protected_destination",
            member.name,
            _SAVE_EXPECTED,
            detail="PSP/SYSTEM is emulator configuration",
        )
    if head[0] == STATE_DIR.name:
        return imports.ImportRefusal(
            "unrecognised_layout",
            member.name,
            _SAVE_EXPECTED,
            detail="a PPSSPP state: declare it as kind state",
        )
    if parts[0] == "PSP" and head[0] != _SAVEDATA:
        return imports.ImportRefusal(
            "unrecognised_layout", member.name, _SAVE_EXPECTED, detail=f"PSP/{head[0]} holds no saves"
        )
    found = imports.match_anchored(
        parts, wrappers=(("PSP", _SAVEDATA), (_SAVEDATA,), ()), levels=(imports.PSP_SAVEDATA_DIR,)
    )
    if found is None:
        return imports.ImportRefusal("unrecognised_layout", member.name, _SAVE_EXPECTED)
    imports.check_member_identity(
        member,
        imports.NORMALISERS["ps_serial_nodash"](found.ids[0][:9]),
        session,
        family="ps_serial_nodash",
        policy="advisory",
        expected=_SAVE_EXPECTED,
    )
    dest = imports.build_dest(_SAVEDATA, found.ids, found.tail, member=member, expected=_SAVE_EXPECTED)
    if isinstance(dest, imports.ImportRefusal):
        return dest
    return imports.Placement(member, dest)


def _place_state(
    member: imports.ImportMember, session: imports.SessionIdentity
) -> Union[imports.Placement, imports.ImportRefusal]:
    """Place a state, or its screenshot, in the broker's working slot.

    PPSSPP finds a state by the game id and version in its name, so those
    are kept and only the slot is rewritten, as `_restamp_slot` does for a
    stored state.

    Args:
        member: The member.
        session: The session's identity.

    Returns:
        The placement, or a refusal.
    """
    screenshot = member.parts[-1].endswith(".jpg")
    pattern = _STATE_JPG_RE if screenshot else _STATE_NAME_RE
    suffix = ".jpg" if screenshot else ".ppst"

    def rename(name: str) -> Optional[str]:
        """Stamp the broker's slot into the name, keeping the game id and version.

        Args:
            name: The member's file name.

        Returns:
            The new name, or None when `name` is not a state's or a screenshot's.
        """
        found = pattern.fullmatch(name)
        if found is None:
            return None
        return f"{found['prefix']}_{STATE_SLOT}{suffix}"

    dest = imports.place_single_file(
        member,
        subtree=STATE_DIR.name,
        pattern=pattern,
        rename=rename,
        expected=_STATE_EXPECTED,
        allow_wrappers=(f"PSP/{STATE_DIR.name}", STATE_DIR.name),
        nonempty=True,
    )
    if isinstance(dest, imports.ImportRefusal):
        return dest
    # Homebrew ids are not product codes; keyed=False takes those on trust.
    refusal = imports.check_member_identity(
        member,
        imports.NORMALISERS["ps_serial_nodash"](dest.name.split("_", 1)[0]),
        session,
        family="ps_serial_nodash",
        policy="strict",
        expected=_STATE_EXPECTED,
        keyed=False,
    )
    if refusal is not None:
        return refusal
    return imports.Placement(member, dest)


def _ini_has_ra_username(data: bytes) -> bool:
    """Whether `data` sets a non-empty `AchievementsUserName` under `[Achievements]`.

    Matches sections and keys case-insensitively and tolerates a leading
    UTF-8 BOM on the first line, matching `set_ini_keys`.

    Args:
        data: Raw bytes of `ppsspp.ini`.

    Returns:
        True when any `[Achievements]` section carries a non-empty
        `AchievementsUserName` value.
    """
    section_lower = RA_INI_SECTION.encode("utf-8").lower()
    key_lower = RA_USERNAME_KEY.encode("utf-8").lower()
    in_target = False
    for idx, raw_line in enumerate(data.split(b"\n")):
        line = raw_line[3:] if idx == 0 and raw_line.startswith(b"\xef\xbb\xbf") else raw_line
        if line.endswith(b"\r"):
            line = line[:-1]
        stripped = line.strip(b" \t")
        if stripped.startswith(b"[") and stripped.endswith(b"]") and b"]" not in stripped[1:-1]:
            in_target = stripped[1:-1].lower() == section_lower
            continue
        if not in_target or not stripped or stripped.startswith((b"#", b";")) or b"=" not in line:
            continue
        raw_key, _, raw_val = line.partition(b"=")
        if raw_key.strip(b" \t").lower() == key_lower and raw_val.strip(b" \t"):
            return True
    return False


def _write_ra_login(login: Optional[RetroAchievementsLogin]) -> None:
    """Pin `login` into `ppsspp.ini` and `ppsspp_retroachievements.dat`, or scrub both when None.

    When `login` is present, writes `AchievementsUserName` (plus
    `AchievementsEnable` and `AchievementsChallengeMode` per `RA_FORCE_ENABLE`
    and `RA_FORCE_HARDCORE_OFF`) into `INI_PATH` and writes the raw token bytes
    with no trailing newline into `RA_TOKEN_PATH` at mode `0o600`. When `login`
    is None, unlinks `RA_TOKEN_PATH` and blanks any non-empty
    `AchievementsUserName` in `INI_PATH` without touching the enabled or
    hardcore settings.

    Args:
        login: The controlling player's login, or None to ensure the store is blank.

    Raises:
        ValueError: When `login` carries an empty credential or a control character.
        OSError: When writing or clearing either file fails, so launch aborts
            instead of running with a stale or partial login.
    """
    if login is not None:
        if not login.username or any(ch in login.username for ch in _RA_FORBIDDEN_CHARS):
            raise ValueError("retroachievements username is empty or contains a forbidden character")
        if not login.token or any(ch in login.token for ch in _RA_FORBIDDEN_CHARS):
            raise ValueError("retroachievements token is empty or contains a forbidden character")

    remove_stale_temp(RA_TOKEN_PATH)
    remove_stale_temp(INI_PATH)

    if login is None:
        RA_TOKEN_PATH.unlink(missing_ok=True)
        try:
            data = INI_PATH.read_bytes()
        except FileNotFoundError:
            return
        if _ini_has_ra_username(data):
            set_ini_keys(INI_PATH, RA_INI_SECTION, {RA_USERNAME_KEY: ""}, mode=0o600)
        return

    updates: dict[str, Optional[str]] = {RA_USERNAME_KEY: login.username}
    if RA_FORCE_ENABLE:
        updates[RA_ENABLE_KEY] = "True"
    if RA_FORCE_HARDCORE_OFF:
        updates[RA_HARDCORE_KEY] = "False"
    set_ini_keys(INI_PATH, RA_INI_SECTION, updates, mode=0o600)
    try:
        RA_TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
        write_private_file(RA_TOKEN_PATH, login.token.encode("utf-8"), 0o600)
    except OSError:
        _clear_ra_login()
        raise
    log.info("ra login: pinned credentials in %s and %s", INI_PATH, RA_TOKEN_PATH)


def _clear_ra_login() -> None:
    """Unlink `ppsspp_retroachievements.dat`, blank `AchievementsUserName`, and drop stale temps.

    Idempotent and never raises: each step is guarded independently so a
    failure on one file still scrubs the other, and warnings log paths only.
    """
    remove_stale_temp(RA_TOKEN_PATH)
    remove_stale_temp(INI_PATH)

    removed_token = False
    try:
        RA_TOKEN_PATH.unlink()
        removed_token = True
    except FileNotFoundError:
        pass
    except OSError as exc:
        log.warning("ra login: could not remove %s: %s", RA_TOKEN_PATH, exc)

    blanked_ini = False
    data: Optional[bytes] = None
    try:
        data = INI_PATH.read_bytes()
    except FileNotFoundError:
        pass
    except OSError as exc:
        log.warning("ra login: could not read %s to clear it: %s", INI_PATH, exc)

    if data is not None and _ini_has_ra_username(data):
        try:
            set_ini_keys(INI_PATH, RA_INI_SECTION, {RA_USERNAME_KEY: ""}, mode=0o600)
            blanked_ini = True
        except (OSError, ValueError) as exc:
            log.warning("ra login: could not clear %s: %s", INI_PATH, exc)

    if removed_token or blanked_ini:
        log.info("ra login: cleared the pinned login from %s and %s", INI_PATH, RA_TOKEN_PATH)


class Ppsspp(Emulator):
    """Sony PSP sessions on PPSSPPQt.

    The broker launches `PPSSPPQt --fullscreen -- <rom>` after patching both
    of PPSSPP's inis: ppsspp.ini so a fresh container never shows the setup
    wizard or an update toast and so the working state slot is pinned, and
    controls.ini so Save State and Load State are bound to the bracket keys,
    the only hotkeys that reach PPSSPP through this container's input stack.
    Both files carry a UTF-8 BOM that the patcher strips and restores. Save
    and load are hotkey only: the game window is activated, the key is sent
    through XTEST, and because the hotkey gives no acknowledgement, a save
    polls the state directory until the file settles and a load watches the
    state's access time until PPSSPP reads it back. There is no
    boot-time state-load flag, so a resume always goes through a deferred
    thread that waits for the state file, polls for the game window, and only
    then sends the load hotkey.

    Save data (`SAVEDATA`) and states (`PPSSPP_STATE`) both ride the save
    archive. A state is named for the game id and version, so pushed names
    are restamped into the broker's slot and the working slot is cleared
    before a boot. PPSSPP writes a `.jpg` of its own beside every state, and
    clearing a state drops that too.

    Declared imports take PSP save folders and one state with its
    screenshot; see `import_spec`.

    Attributes:
        name: RomM platform key, `ppsspp`.
        display_name: Human-readable name shown in the UI.
        save_root: The emulated memory stick root, which the save subtrees hang off.
        save_subtrees: `SAVEDATA` and `PPSSPP_STATE`, the directories the save archive carries.
        rom_extensions: Bootable ROM formats, best first, then the archive formats while the cache is on.
        supports_states: True, states are saved and loaded over the bracket hotkeys.
        state_slot: The one slot the broker works in, echoed back as the effective slot.
        state_dir: Where PPSSPP writes `.ppst` files.
        log_path: The PPSSPP log the broker exposes.
        clears_stale_saves: On; activate empties both save subtrees.
    """

    name = "ppsspp"
    display_name = "PPSSPP"
    clears_stale_saves = True
    save_root = PSP_DIR
    save_subtrees = ("SAVEDATA", "PPSSPP_STATE")
    state_subtrees = ("PPSSPP_STATE",)
    supports_states = True
    state_slot = STATE_SLOT
    state_dir = STATE_DIR
    log_path = PPSSPP_LOG_PATH

    def __init__(self) -> None:
        """Set up the process state and the launch sequence counter that fences deferred loads."""
        super().__init__()
        self._launch_seq = 0
        self._ra_login: Optional[RetroAchievementsLogin] = None
        """The login `apply_ra_login` handed over, held only until `launch` writes it."""

    @property
    def rom_extensions(self) -> tuple[str, ...]:
        """Bootable formats, plus the archive formats while the extraction cache is on."""
        if settings.PPSSPP_CACHE_ENABLED:
            return ROM_EXTENSIONS + _ARCHIVE_EXTS
        return ROM_EXTENSIONS

    def resolve_rom_file(self, path: Path) -> Optional[Path]:
        """Resolve a RomM path to the ROM to boot.

        A file is taken as is, an archive once its members show a PSP image.
        A directory is searched one level deep for the best candidate by
        `_pick_rom_file`, and when it holds none, a lone archive holding one is
        taken instead. A pattern that cannot be walked (an unreadable
        subdirectory, a broken mount) costs only what that pattern would have
        contributed: the candidates already found still rank, since reporting
        a title unbootable over one bad directory is worse than booting the
        best of what could be read.

        Args:
            path: The ROM file or folder RomM handed over.

        Returns:
            The ROM or archive to pass to `launch`, or None when there is
            nothing bootable.
        """
        if path.is_file():
            # Defense in depth: api.py already validates path is under
            # ROM_ROOT before calling in, but this checks it independently
            # rather than trusting every future caller to do the same.
            try:
                if not path.resolve().is_relative_to(ROM_ROOT.resolve()):
                    return None
            except OSError as exc:
                log.debug("resolve_rom_file: could not resolve %s: %s", path, exc)
                return None
            if path.suffix.lower() in _ARCHIVE_EXTS:
                return path if self._archive_bootable(path) else None
            log.debug("resolve_rom_file: resolved directly to %s", path)
            return path
        if not path.is_dir():
            return None
        candidates = search_rom_folder(path, logger=log)
        resolved = _pick_rom_file(candidates, path)
        if resolved is None:
            resolved = self._folder_archive(candidates, path)
        if resolved is not None:
            log.debug("resolve_rom_file: resolved %s to %s", path, resolved)
        return resolved

    def _archive_bootable(self, archive: Path) -> bool:
        """Whether an archive can be booted: the cache is on and a member is a PSP image.

        Args:
            archive: The archive, already checked to sit under the ROM root.

        Returns:
            True when `launch` can extract and boot it; a refusal is logged.
        """
        if not settings.PPSSPP_CACHE_ENABLED:
            log.warning(
                "ppsspp: refusing %s, an archived ROM needs the extraction cache "
                "(set PPSSPP_CACHE_ENABLED=true, or extract it)",
                archive.name,
            )
            return False
        # Already extracted means it held a PSP image, so only a new archive is listed.
        return _CACHE.entry_dir(archive) is not None or _archive_holds_rom(archive)

    def _folder_archive(self, candidates: list[Path], base: Path) -> Optional[Path]:
        """A ROM folder's lone archive, for a folder holding no PSP image of its own.

        Only the shallowest archives count, so one in an extras subfolder
        never makes the game's own archive ambiguous. Several at that depth
        are refused rather than guessed between.

        Args:
            candidates: The paths found under `base`.
            base: The ROM folder.

        Returns:
            The resolved archive, or None when there is none, more than one
            at the shallowest depth, or it cannot be booted.
        """
        found = [
            (depth, real)
            for _, depth, _, real in _qualifying(candidates, base, _ARCHIVE_EXTS, ROM_ROOT.resolve())
        ]
        if not found:
            return None
        shallowest = min(depth for depth, _ in found)
        archives = [real for depth, real in found if depth == shallowest]
        if len(archives) > 1:
            log.warning(
                "ppsspp: %s holds %d archives and no PSP image, refusing to guess: %s",
                base.name,
                len(archives),
                ", ".join(sorted(a.name for a in archives)),
            )
            return None
        return archives[0] if self._archive_bootable(archives[0]) else None

    def _xdotool(self, *args: str) -> Optional[str]:
        """Run one xdotool command against the session display.

        Args:
            *args: Arguments passed to the xdotool binary.

        Returns:
            Its stdout, or None if it could not be run, timed out, or exited non-zero.
        """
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

    def _game_window(self, log_missing: bool = True) -> Optional[str]:
        """Find the window this launch is running the game in.

        Two things have to hold. The window must belong to the process this
        broker spawned, since a window left behind by the previous emulator
        process carries the same class and title shape and would swallow the
        save hotkey, and its title must carry `_GAME_TITLE_MARK`, which
        PPSSPP only appends once a game is loaded: before that the window is
        a menu a hotkey does nothing useful to.

        Args:
            log_missing: Whether a miss is worth a warning. Off while polling
                a booting emulator, where a miss is the expected answer until
                the game comes up.

        Returns:
            The X window id as xdotool prints it, or None when this launch has no game window up.
        """
        proc = self._proc
        if proc is None:
            return None
        out = self._xdotool("search", "--class", _WINDOW_CLASS)
        if out is None:
            return None
        for win_id in out.split():
            pid = self._xdotool("getwindowpid", win_id)
            if pid is None or pid.strip() != str(proc.pid):
                continue
            name = self._xdotool("getwindowname", win_id)
            if name and _GAME_TITLE_MARK in name:
                return win_id
        if log_missing:
            log.warning("no ppsspp game window found for pid %s", proc.pid)
        return None

    def _wait_for_game_window(self, deadline: float) -> bool:
        """Poll until this launch has a game window up, or `deadline` passes.

        Args:
            deadline: `time.monotonic` value to give up at.

        Returns:
            True once `_game_window` names a window, False on timeout.
        """
        POLL_SECS = 1.0
        while time.monotonic() < deadline:
            if self._game_window(log_missing=False) is not None:
                return True
            time.sleep(POLL_SECS)
        return self._game_window(log_missing=False) is not None

    def _send_key(self, key: str) -> bool:
        """Focus the game window and send `key` through XTEST.

        Activating first is what makes this survive the player clicking back
        into the page: XTEST delivers to whatever holds focus, so a key sent
        at an unfocused PPSSPP goes to the desktop instead.

        Args:
            key: The key name in xdotool's syntax, for example `bracketleft`.

        Returns:
            True when the window was found, activated and the key sent, False otherwise.
        """
        win_id = self._game_window()
        if win_id is None:
            return False
        if self._xdotool("windowactivate", "--sync", win_id) is None:
            return False
        return self._xdotool("key", "--clearmodifiers", key) is not None

    def apply_ra_login(self, login: Optional[RetroAchievementsLogin]) -> None:
        """Hold the player's RetroAchievements login for `launch` to pin before spawning.

        Args:
            login: The controlling player's login, or None to ensure the store is blank.
        """
        self._ra_login = login

    @classmethod
    def clear_ra_login(cls) -> None:
        """Blank `AchievementsUserName` in `ppsspp.ini` and unlink `ppsspp_retroachievements.dat`."""
        _clear_ra_login()

    def launch(self, rom_path: Path, resume_slot: Optional[int]) -> None:
        """Stop any running instance, patch the inis, and start PPSSPPQt.

        The binary comes from env `PPSSPP_BIN` (default `PPSSPPQt`). With
        `resume_slot` set, a deferred thread waits for the state file and
        loads it over the hotkey once the window is up.

        An archive is extracted into the cache first (or its earlier
        extraction reused), and the PSP image inside it is what boots.

        Args:
            rom_path: The ROM or archive to boot.
            resume_slot: Slot to resume from, or None to boot clean.

        Raises:
            RuntimeError: When either ini could not be patched or an archive
                could not be extracted, so nothing is spawned; see
                `_patch_ini_file`.
        """
        # Drop the held login at once so the instance never retains it past launch.
        login, self._ra_login = self._ra_login, None
        self.stop()
        _patch_config()
        if rom_path.suffix.lower() in _ARCHIVE_EXTS:
            rom_path = _CACHE.extract(rom_path, self)
        _write_ra_login(login)
        self._launch_seq += 1
        seq = self._launch_seq

        binary = os.environ.get("PPSSPP_BIN", "PPSSPPQt")
        env = base_launch_env()
        # Force Xwayland so xdotool can locate PPSSPPQt and send save/load
        # hotkeys even when qt6-wayland is installed.
        env["QT_QPA_PLATFORM"] = "xcb"
        # Nothing on the command line names the config root, so PPSSPP resolves
        # it itself. Export the root the broker resolved so the inis it just
        # patched, and the memory stick the saves are read back from, are the
        # ones this launch uses.
        env["XDG_CONFIG_HOME"] = str(CONFIG_DIR.parent)
        cmd = [binary, "--fullscreen", "--", str(rom_path)]
        log.info(
            "launching ppsspp (rom=%s, resume_slot=%s, config=%s)",
            rom_path,
            resume_slot,
            CONFIG_DIR,
        )
        self._spawn(cmd, env)

        # PPSSPP has no boot-time state-load flag, so a resume always has to
        # go in over the hotkey once the window is up.
        if resume_slot is not None:
            Thread(target=self._deferred_load_state, args=(seq,), daemon=True).start()

    def _deferred_load_state(self, seq: int) -> None:
        """Wait for the resume state and a booted game, then load it over the hotkey.

        Both waits share `RESUME_LOAD_WAIT`. The window wait is the
        load-bearing one: a resume state restored from the save archive is
        already on disk when the thread starts, so waiting only on the file
        would fire the one hotkey this path ever sends seconds into a boot
        with no window to take it, losing the resume silently. Once the game
        window is up, `RESUME_LOAD_SETTLE` covers the rest of PPSSPP's own
        boot. Abandons itself whenever `seq` no longer matches the current
        launch, so a superseded launch never gets a stray load.

        Args:
            seq: The launch sequence number this load belongs to.
        """
        deadline = time.monotonic() + RESUME_LOAD_WAIT
        if not self.wait_for_state(deadline):
            log.warning("resume: no state file ever arrived")
            return
        if self._launch_seq != seq:
            log.info("resume: launch superseded, load abandoned")
            return
        if not self._wait_for_game_window(deadline):
            log.warning("resume: no game window came up in time, load abandoned")
            return
        if self._launch_seq != seq:
            log.info("resume: launch superseded, load abandoned")
            return
        time.sleep(RESUME_LOAD_SETTLE)
        if self._launch_seq != seq:
            return
        if self.load_state(STATE_SLOT):
            log.info("resume: deferred load delivered")
        else:
            log.warning("resume: deferred load failed, the session starts the game from scratch")

    def save_state(self, slot: int) -> bool:
        """Save a state into the broker's slot over the hotkey and wait for it to land.

        `slot` is what RomM asked for and is ignored: this saves into
        `STATE_SLOT` and the caller reads the effective slot back off
        `state_slot`.

        Args:
            slot: The slot RomM requested; not used.

        Returns:
            True once the state file has been written and settled within `STATE_WAIT`, False if
            the hotkey could not be sent or the write never completed.
        """
        before = _snapshot()
        if not self._send_key(SAVE_KEY):
            return False
        return _wait_for_state_write(before, time.monotonic() + STATE_WAIT)

    def load_state(self, slot: int) -> bool:
        """Load the broker's slot over the hotkey and confirm PPSSPP read the state back.

        The hotkey is silent on an empty slot, so an absent file has to be
        caught here or the caller reads a no-op as success. A hotkey that was
        sent is no proof either: PPSSPP swallows one that lands on an
        unfocused window or a core still registering HLE modules, so the
        state's access time is backdated first and the load only counts once a
        read has moved it. The deserialize that read starts is unobservable,
        and `LOAD_SETTLE` covers it rather than handing the caller a session
        mid-restore.

        Args:
            slot: The slot RomM requested; the broker's `STATE_SLOT` is what gets loaded.

        Returns:
            True once the state has been read back and settled, False when the slot is empty,
            the hotkey could not be sent, or nothing read the state within `LOAD_WAIT`.
        """
        state = self.state_path()
        if state is None:
            log.warning("load state: slot %d holds no state file", STATE_SLOT)
            return False
        marker = _backdate_atime(state) if _atime_tracked(STATE_DIR) else None
        if not self._send_key(LOAD_KEY):
            log.warning("load state: could not send the load hotkey for %s", state.name)
            return False
        if marker is None:
            log.warning(
                "load state: %s cannot be confirmed, nothing tracks access times under %s",
                state.name,
                STATE_DIR,
            )
            time.sleep(LOAD_SETTLE)
            return True
        if not _wait_for_state_read(state, marker, time.monotonic() + LOAD_WAIT):
            log.warning("load state: ppsspp never read %s back within %.1fs", state.name, LOAD_WAIT)
            return False
        time.sleep(LOAD_SETTLE)
        log.info("load state: %s read back and settled", state.name)
        return True

    def state_path(self) -> Optional[Path]:
        """Return the newest state file in the broker's slot, or None when it holds nothing."""
        return _state_for_slot(STATE_SLOT)

    def clear_working_slot(self, excluded: tuple[str, ...] = ()) -> None:
        """Empty the state tree and the memory stick saves before the restore.

        A state is named for the game it was taken from, and the game id only
        comes off the running disc, so a leftover cannot be told apart from
        the state of the game about to boot. Anything still here belongs to a
        session that has already exited and whose states RomM holds.

        The staging files go with them. A session killed mid-save leaves one
        behind with no state to pair it against, and the save archive sweeps
        up whatever sits in the state tree, so it would ship to RomM as a
        state of its own. So would a `.jpg` whose state is already gone.

        `SAVEDATA` is cleared for the stronger reason: it is the memory stick,
        the player's actual in-game progress, keyed by game id with nothing in
        the path naming whose session wrote it. PPSSPP has no whole-card route
        to move it on, so the archive is the only thing that should ever put a
        save there, and a directory the last player left would otherwise be
        loaded by this one and ship back out in their dump.

        Args:
            excluded: Subtrees carried by the whole-card routes. PPSSPP names
                no memory card subtree, so this is always empty.
        """
        self._clear_save_subtrees(excluded)

    def state_target(self, filename: str) -> Optional[Path]:
        """Map a pushed state's filename to where it may be written.

        With the slot already holding a state, a pushed name has to match it;
        otherwise the game id is taken on trust, bounded to a
        `<game>_<slot>.ppst` basename in the state dir.

        Args:
            filename: The basename RomM is pushing.

        Returns:
            The path to write to, or None when the name is not a plain, printable basename, is not
            a state name, names another game than the session's, or does not match the state
            already in the slot.
        """
        if not imports.check_state_basename(filename):
            return None
        restamped = _restamp_slot(filename, STATE_SLOT)
        if restamped is None:
            return None
        foreign = imports.foreign_id(restamped.split("_", 1)[0], self.import_identity, "ps_serial_nodash")
        if foreign is not None and self.import_identity is not None:
            log.warning(
                "ppsspp: refusing pushed state %s, which names another game:"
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
        return STATE_DIR / restamped

    def import_spec(self) -> imports.ImportSpec:
        """Declare what PPSSPP takes: PSP save folders, and one state with its screenshot.

        Every folder under `SAVEDATA` is a unit that must hold `PARAM.SFO`,
        the file PPSSPP lists a save by. The state rides the archive and
        resumes through `save.resume_slot`.

        Returns:
            The spec.
        """
        return imports.ImportSpec(
            kinds=(
                imports.KindSpec("save", (f"{_SAVEDATA}/<GAMEID><suffix>/ with PARAM.SFO",)),
                imports.KindSpec(
                    "state",
                    ("<game id>_<version>_<n>.ppst, plus its same-stem .jpg",),
                    requires_resume_slot=True,
                    max_members=1,
                    counts_v1=True,
                    companions=("*.jpg",),
                ),
            ),
            state_channel="archive",
            # PPSSPP's undo buffers share the state dir (on by default outside
            # mobile): a save moves the slot's old state to `<stem>.undo.ppst`,
            # and a load writes `load_undo.ppst` first. Neither is a slot state,
            # so an archived one must not count against an imported state.
            protected=(
                f"{STATE_DIR.name}/*.tmp",
                f"{STATE_DIR.name}/*.undo.ppst",
                f"{STATE_DIR.name}/load_undo.ppst",
            ),
            unit_depth=2,
            unit_requires=frozenset({"PARAM.SFO"}),
            unit_subtree=_SAVEDATA,
        )

    def place_import(
        self, member: imports.ImportMember, spec: imports.ImportSpec, ctx: imports.ImportCtx
    ) -> Union[imports.Placement, imports.ImportRefusal]:
        """Place one declared member: a save folder's file under `SAVEDATA`, a state in the slot.

        Args:
            member: The member, already past the kind gate.
            spec: This emulator's spec.
            ctx: The launch context.

        Returns:
            The placement, or a refusal.
        """
        session = imports.identity_for(self, ctx)
        if member.kind == "state":
            return _place_state(member, session)
        return _place_save(member, session)

    def validate_import_plan(
        self, plan: list[imports.Placement], ctx: imports.ImportCtx
    ) -> list[imports.ImportRefusal]:
        """Refuse a screenshot whose state is not in the plan.

        Args:
            plan: The placements that passed every per-member check.
            ctx: The launch context.

        Returns:
            One `incomplete_unit` per orphaned screenshot.
        """
        states = {p.dest for p in plan if p.dest.suffix == ".ppst"}
        return [
            imports.ImportRefusal(
                "incomplete_unit",
                p.member.name,
                _STATE_EXPECTED,
                detail=f"no {p.dest.with_suffix('.ppst').name} for this screenshot",
            )
            for p in plan
            if p.member.kind == "state"
            and p.dest.suffix == ".jpg"
            and p.dest.with_suffix(".ppst") not in states
        ]

    def identity_source(self) -> Optional[imports.IdentitySource]:
        """Take the session's product code from RomM; a PSP image is not read for one.

        Returns:
            The source.
        """
        return imports.IdentitySource("ps_serial_nodash")

    def save_and_exit(self, slot: Optional[int]) -> dict[str, Any]:
        """Save a state if asked, then stop the emulator.

        Args:
            slot: Slot RomM asked to save into (resolved to `STATE_SLOT`), or None to exit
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
            "state_slot": STATE_SLOT if slot is not None else None,
            "state_file": state_file,
        }

    def stop(self) -> None:
        """Invalidate any in-flight deferred state load, stop PPSSPP, and clear its shm counter."""
        self._launch_seq += 1
        super().stop()
        if not self.alive():
            _clear_instance_shm()
