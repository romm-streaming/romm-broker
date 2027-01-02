"""Emulator interface and shared launch plumbing.

Defines the `Emulator` base class every launcher in this package subclasses, the
environment apps are launched into, and the on-disk pid record that lets a broker
process kill an emulator it never spawned.
"""

import errno
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, Any, Optional, Union

from .. import imports, memcard, selkies

if TYPE_CHECKING:
    from .. import firmware

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class RetroAchievementsLogin:
    """A player's RetroAchievements login, as RomM stores it for them.

    The token stands in for the password: the emulator logs in with it alone
    and never needs the password. It stays out of `repr` so a stray log line
    or traceback cannot print it.

    Attributes:
        username: The RetroAchievements account name.
        token: The Connect token RomM got from RetroAchievements when the player linked the account.
    """

    username: str
    token: str = field(repr=False)


RA_CREDENTIAL_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,128}\Z")
"""What a RetroAchievements username or token may contain to be written into a quoted config line.

`\\Z`, not `$`, which would also match before a trailing newline and let it through.
"""

_INI_FORBIDDEN_VALUE_CHARS = ("\r", "\n", "\x00")
"""Control characters refused in an INI value so a value can never add a line or truncate."""


def write_private_file(path: Path, data: bytes, mode: int = 0o600) -> None:
    """Replace `path` atomically with `data`, at `mode` from the first byte written.

    `tempfile` creates the temp file owner-only, it is only set to `mode` once
    complete, and it is removed if anything fails, since it can hold a token.

    Args:
        path: The file to replace.
        data: Its new contents.
        mode: The permission bits it ends with (default `0o600`).

    Raises:
        OSError: When the write or the replace fails.
    """
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as fh:
        tmp = Path(fh.name)
    try:
        tmp.write_bytes(data)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def remove_stale_temp(path: Path) -> None:
    """Delete `.{name}.*` temp files a killed write left beside `path`.

    `write_private_file` removes its temp file on any Python exception, so a
    leftover only exists when the broker process was killed mid-write, at which
    point that temp file can still hold a login token. Never raises: failures
    are logged with the path only, never a value.

    Args:
        path: The target file whose sibling temp files should be removed.
    """
    prefix = f".{path.name}."
    try:
        entries = list(os.scandir(path.parent))
    except FileNotFoundError:
        return
    except OSError as exc:
        log.warning("ra login: could not scan %s for leftover temp files: %s", path.parent, exc)
        return
    for entry in entries:
        if not entry.name.startswith(prefix):
            continue
        try:
            os.unlink(entry.path)
        except FileNotFoundError:
            continue
        except OSError as exc:
            log.warning("ra login: could not remove the leftover %s: %s", entry.path, exc)


def _validate_ini_updates(
    section: str,
    values: Mapping[str, Optional[str]],
) -> dict[bytes, tuple[str, Optional[str]]]:
    """Validate `section` and `values` for `set_ini_keys`, returning the case-folded lookup table.

    Never echoes a rejected value into the exception text, since values can be
    login tokens.

    Args:
        section: Target INI section name, without brackets.
        values: Key to new string value, or None to remove the key.

    Returns:
        Lowercased UTF-8 key bytes mapped to `(canonical_key, value)`.

    Raises:
        ValueError: On an invalid section or key, duplicate case-folded keys, or
            a value containing CR, LF or NUL.
    """
    if not section or any(ch in section for ch in ("\r", "\n", "\x00", "[", "]")):
        raise ValueError("invalid ini section name")
    wanted: dict[bytes, tuple[str, Optional[str]]] = {}
    for key, value in values.items():
        if (
            not key
            or key != key.strip()
            or key.startswith(("[", "#", ";"))
            or any(ch in key for ch in ("\r", "\n", "\x00", "="))
        ):
            raise ValueError(f"invalid ini key {key!r}")
        if value is not None and any(ch in value for ch in _INI_FORBIDDEN_VALUE_CHARS):
            raise ValueError(f"ini value for {key!r} contains a forbidden control character")
        folded = key.lower().encode("utf-8")
        if folded in wanted:
            raise ValueError(f"duplicate ini key {key!r}")
        wanted[folded] = (key, value)
    return wanted


def _split_lines_preserving_bytes(data: bytes) -> list[bytes]:
    """Split `data` on LF boundaries only, keeping every byte and line ending intact.

    Unlike `bytes.splitlines(keepends=True)`, bare CR bytes inside an untouched
    comment or value do not split a line.

    Args:
        data: Raw file contents.

    Returns:
        Lines whose concatenation `b"".join(lines)` equals `data`.
    """
    if not data:
        return []
    parts = data.split(b"\n")
    lines = [part + b"\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def set_ini_keys(
    path: Path,
    section: str,
    values: Mapping[str, Optional[str]],
    mode: int = 0o600,
) -> bool:
    """Set or remove keys in one section of an INI file, keeping every other line byte for byte.

    Section headers and keys in `section` are matched case-insensitively, with
    optional spaces or tabs around `=`. Non-None values are formatted as
    `Key = Value` using the key casing in `values`; None removes the key.
    Replaced and inserted lines use LF line endings. Missing sections are
    appended when setting at least one non-None value. A missing file is created
    only when setting at least one non-None value. Writes go through
    `write_private_file` at `mode`.

    Args:
        path: The INI file to update or create.
        section: Section name without brackets, matched case-insensitively as
            `[section]` and used verbatim when appending a missing section.
        values: Mapping of key names to string values, or None to remove a key.
        mode: Permission bits passed to `write_private_file` (default `0o600`).

    Returns:
        True when `path` was created or rewritten (always True when setting at
        least one non-None value, which rewrites to enforce `mode` even if the
        bytes are unchanged); False when `values` is empty or all values are
        None and no matching key was present to remove.

    Raises:
        ValueError: When `section`, a key, or a value fails validation (such as
            CR, LF or NUL in a value).
        OSError: When reading or writing `path` fails.
    """
    wanted = _validate_ini_updates(section, values)
    if not wanted:
        return False
    has_non_none = any(val is not None for val in values.values())
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        if not has_non_none:
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        created = [f"[{section}]\n".encode("utf-8")]
        for key, val in values.items():
            if val is not None:
                created.append(f"{key} = {val}\n".encode("utf-8"))
        write_private_file(path, b"".join(created), mode)
        return True

    section_lower = section.encode("utf-8").lower()
    lines = _split_lines_preserving_bytes(data)
    out: list[bytes] = []
    in_target = False
    insert_at: Optional[int] = None
    seen: set[bytes] = set()

    for idx, raw_line in enumerate(lines):
        parse_line = raw_line[3:] if idx == 0 and raw_line.startswith(b"\xef\xbb\xbf") else raw_line
        body = parse_line.rstrip(b"\n")
        if body.endswith(b"\r"):
            body = body[:-1]
        stripped = body.strip(b" \t")
        if stripped.startswith(b"[") and stripped.endswith(b"]") and b"]" not in stripped[1:-1]:
            in_target = stripped[1:-1].lower() == section_lower
            out.append(raw_line)
            if in_target and insert_at is None:
                insert_at = len(out)
            continue
        if not in_target or not stripped or stripped.startswith((b"#", b";")) or b"=" not in body:
            out.append(raw_line)
            continue
        raw_key, _, _ = body.partition(b"=")
        key_lower = raw_key.strip(b" \t").lower()
        if key_lower not in wanted:
            out.append(raw_line)
            insert_at = len(out)
            continue
        canonical_key, new_val = wanted[key_lower]
        if new_val is None:
            seen.add(key_lower)
            continue
        if key_lower not in seen:
            seen.add(key_lower)
            out.append(f"{canonical_key} = {new_val}\n".encode("utf-8"))
            insert_at = len(out)

    remaining = [
        f"{key} = {val}\n".encode("utf-8")
        for key, val in values.items()
        if val is not None and key.lower().encode("utf-8") not in seen
    ]
    if insert_at is not None:
        if remaining:
            if not out[insert_at - 1].endswith(b"\n"):
                out[insert_at - 1] += b"\n"
            out[insert_at:insert_at] = remaining
    elif remaining:
        block = [f"[{section}]\n".encode("utf-8"), *remaining]
        if not out or out == [b"\xef\xbb\xbf"]:
            out.extend(block)
        else:
            if not out[-1].endswith(b"\n"):
                out[-1] += b"\n"
            last_check = out[-1][3:] if len(out) == 1 and out[-1].startswith(b"\xef\xbb\xbf") else out[-1]
            if last_check.strip(b" \t\r\n") != b"":
                out.append(b"\n")
            out.extend(block)

    new_data = b"".join(out)
    if not has_non_none and new_data == data:
        return False
    write_private_file(path, new_data, mode)
    return True


class CoreRejectedError(ValueError):
    """A `core:` the broker will not launch on this platform; `detail` is shown to the player."""

    def __init__(self, detail: str) -> None:
        """Keep the detail for the 422.

        Args:
            detail: The message, naming the options.
        """
        super().__init__(detail)
        self.detail = detail


class EmulatorNotInstalledError(FileNotFoundError):
    """The emulator's binary is not there, so the launch cannot start it.

    Attributes:
        binary: The binary or path the launch looked for.
        message: Why, worded for the player.
    """

    def __init__(self, emulator: str, binary: str, message: Optional[str] = None) -> None:
        """Build the error.

        Args:
            emulator: The broker's name for the emulator.
            binary: The binary or path the launch looked for.
            message: Why, worded for the player. Defaults to the binary missing from the image.
        """
        super().__init__(errno.ENOENT, f"{emulator} binary not found: {binary}", binary)
        self.binary = binary
        self.message = message or f"{emulator} is not installed in this webstation image ({binary} not found)"


class EmulatorNotRunnableError(OSError):
    """The emulator's binary is there but the kernel will not run it (no exec bit, noexec mount).

    Attributes:
        binary: The binary the launch tried to run.
    """

    def __init__(self, binary: str, err: int) -> None:
        """Build the error.

        Args:
            binary: The binary the launch tried to run.
            err: The errno that refused it, such as EACCES or ENOEXEC.
        """
        super().__init__(err, os.strerror(err), binary)
        self.binary = binary


_NOT_RUNNABLE_ERRNOS = frozenset({errno.EACCES, errno.EPERM, errno.ENOEXEC})
"""Popen errnos that mean the binary is there but the kernel will not run it."""


def raise_spawn_error(emulator: str, binary: str, exc: OSError) -> None:
    """Re-raise an `OSError` from `Popen` as the error the activate body names, when it is one.

    Returns without raising for any other errno, so the caller re-raises `exc` as is.

    Args:
        emulator: The broker's name for the emulator.
        binary: The binary `Popen` was asked to run.
        exc: What `Popen` raised.

    Raises:
        EmulatorNotInstalledError: For a missing binary. A missing loader or script
            interpreter reads the same to `Popen`.
        EmulatorNotRunnableError: For a binary the kernel refuses to run.
    """
    if isinstance(exc, FileNotFoundError):
        raise EmulatorNotInstalledError(emulator, binary) from exc
    if exc.errno in _NOT_RUNNABLE_ERRNOS:
        raise EmulatorNotRunnableError(binary, exc.errno) from exc


class ImportPendingError(RuntimeError):
    """An interrupted profile import is on record, so the broker will not launch the emulator."""

    def __init__(self, message: str, state_dir: Optional[Path] = None) -> None:
        """Keep the import record directory so the API message can name the files to delete.

        Args:
            message: The exception text, for the log.
            state_dir: The directory holding the `pending` / `journal` record, when known.
        """
        super().__init__(message)
        self.state_dir = state_dir


XDG_RUNTIME_DIR = os.environ.get("XDG_RUNTIME_DIR", "/config/.XDG")
"""The session's runtime directory, from `XDG_RUNTIME_DIR` (default `/config/.XDG`)."""

PID_FILE = Path(os.environ.get("BROKER_PID_FILE", "/config/broker-emulator.json"))
"""Where the running emulator's pid is recorded, from `BROKER_PID_FILE`.

Defaults to `/config/broker-emulator.json`. The record exists so the emulator can
still be killed by a broker process that never spawned it. Emulators are started
in their own session, so nothing else ties them to the broker: a broker restart
(an s6 bounce, or uvicorn --reload picking up an edit mid-session) otherwise
leaves one playing with no handle on it, and the next launch stacks a second
emulator on top of the first.
"""

# Explicitly named broker secrets, plus a suffix pattern for anything shaped
# like one, stripped from every spawned emulator's environment. RetroArch in
# particular dlopen()s third-party cores with no sandboxing; a compromised
# core inheriting these could impersonate the broker's own API client.
_SENSITIVE_ENV_VARS = {"BROKER_SECRET", "SELKIES_MASTER_TOKEN", "GITHUB_TOKEN"}
_SENSITIVE_ENV_SUFFIXES = ("_SECRET", "_TOKEN", "_PASSWORD", "_KEY")

_DEFAULT_TERM_TIMEOUT = 5.0
"""Seconds SIGTERM gets before SIGKILL when nothing names a longer grace."""

_DEFAULT_KILL_TIMEOUT = 10.0
"""Seconds SIGKILL gets to land before the emulator is written off as unkillable.

Only spent on a process that already ignored SIGTERM for its whole
`term_timeout`, so this is the uninterruptible-sleep case (a stuck FUSE or NFS
read), not a slow shutdown: nothing the emulator does with the time can change
the outcome. Long enough for that I/O to come back, short enough that the exit
route still answers.
"""

SESSION_TAG_ENV = "WEBSTATION_SESSION_TAG"
"""Env var stamping a launched session, so what it starts can be found again at teardown.

Only the desktop sets it (see `Desktop.launch`). The desktop shell starts each
app with a double fork, which leaves the app parented to pid 1 and sitting in a
session whose leader has already exited, so nothing in the process tree ties it
back to the session that started it. An inherited environment variable does,
and survives the app re-execing itself, which the launcher-style entries in the
menu do.
"""

_PROC_DIR = Path("/proc")
"""Process table root, walked to find the apps carrying a session tag."""

SHELL_ID_ENV = "SELKIES_SHELL_ID"
"""Env var selkies sets on its desktop shell, inherited by what the shell launches."""

SESSION_DESKTOP = "selkies"
"""The `XDG_CURRENT_DESKTOP` selkies sets on the session's apps but not its services."""

AUTOSTART_LOCK = Path(XDG_RUNTIME_DIR) / "selkies-autostart.lock"
"""Lock file held open by whatever the container's `autostart` started."""

SESSION_ENV_FILE = Path(XDG_RUNTIME_DIR) / "selkies-session-env.json"
"""Where selkies writes the environment it starts the session's apps in."""

WAYLAND_DISPLAY = "wayland-0"
"""The socket under `XDG_RUNTIME_DIR` apps render into when the session names none.

The selkies session environment (see `_session_env`) names the session's
socket itself and wins when it does; this is the fallback for a selkies
without the session mode API, or a session file that leaves it out.
"""

X_DISPLAY = ":0"
"""The session's Xwayland server when the session names none.

Like `WAYLAND_DISPLAY`, a fallback for the session file's own `DISPLAY`. The
container's own `DISPLAY` is never used: it can name the Xvfb server of the X11
image variant, which never starts in Wayland mode.
"""

STATE_HEAD_BYTES = 64
"""Bytes of a pushed state the push route hands `check_state_bytes`."""

DISC_RE = re.compile(r"(?:^|[^a-z0-9])(?:disc|disk|cd)[\s._-]*(\d+)", re.IGNORECASE)
"""Matches a disc number in a path.

Disc numbering keeps a multi-disc game booting the same disc each session, so
a save state taken for Disc 1 resumes on Disc 1.
"""


def disc_number(rel: Path) -> int:
    """The disc number a ROM path names, for ranking multi-disc candidates.

    Args:
        rel: The candidate's path relative to the ROM folder being searched.

    Returns:
        The number following a `disc`, `disk` or `cd` marker in the path,
        floored at 1, or 1 when the path names no disc.
    """
    match = DISC_RE.search(str(rel))
    if match is None:
        return 1
    return max(1, int(match.group(1)))


ADDON_RE = re.compile(r"(?:^|[^a-z0-9])(?:update|upd|dlc|patch)(?:[^a-z0-9]|$)", re.IGNORECASE)
"""Matches update, patch and DLC markers in a ROM's relative path.

Updates and DLC often sit beside the base game in library folders; ranking
them behind the base game keeps the game itself booting.
"""

ROM_SEARCH_GLOBS: tuple[str, ...] = ("*", "*/*")
"""Default glob patterns a ROM folder is searched with, top level and one wrapper folder deep."""


def has_hidden_part(rel: PurePath) -> bool:
    """Whether any component of `rel` starts with a dot.

    Checking every part rather than only the file name keeps ROMs inside
    hidden subfolders (such as `.snapshot/` or `.Trash-1000/`) from being
    picked alongside dotfiles.

    Args:
        rel: A path relative to the ROM folder or archive root.

    Returns:
        True when any part of `rel` starts with `.`.
    """
    return any(part.startswith(".") for part in rel.parts)


def search_rom_folder(
    folder: Path,
    patterns: Iterable[str] = ROM_SEARCH_GLOBS,
    *,
    logger: Optional[logging.Logger] = None,
) -> list[Path]:
    """Gather non-hidden candidate paths under `folder` across `patterns`.

    Each pattern is globbed independently so an `OSError` on one unreadable
    pattern or subdirectory is logged and costs only what that pattern failed
    to yield, rather than discarding candidates found by the other patterns.
    Any match with a dot-prefixed component relative to `folder` (a dotfile
    or a path inside a hidden subfolder) is skipped.

    Args:
        folder: The ROM folder to search.
        patterns: Relative glob patterns to evaluate under `folder`.
        logger: Logger to warn on when a pattern fails; defaults to this
            module's logger.

    Returns:
        Matching paths whose components relative to `folder` are all visible.
    """
    target_log = logger or log
    candidates: list[Path] = []
    for pattern in patterns:
        try:
            for candidate in folder.glob(pattern):
                try:
                    rel = candidate.relative_to(folder)
                except ValueError as exc:
                    target_log.debug("skipping rom candidate %s outside %s: %s", candidate, folder, exc)
                    continue
                if has_hidden_part(rel):
                    continue
                candidates.append(candidate)
        except OSError as exc:
            # One unreadable subdirectory must not discard what the other
            # patterns already found and report the title as unbootable.
            target_log.warning("rom search of %s for %r failed: %s", folder, pattern, exc)
    return candidates


def _xdg_dir(app: str, var: str, fallback: str) -> Path:
    """Resolve one XDG directory the way a Linux app following the spec does.

    A relative `XDG_*` value is ignored, as the spec requires, rather than
    resolved against the working directory the broker happens to have.

    Args:
        app: The application's own directory name under the XDG root.
        var: The XDG environment variable to honour when set to an absolute path.
        fallback: The path under `$HOME` used otherwise, such as `.config`.

    Returns:
        The app's directory under the chosen root.
    """
    xdg = os.environ.get(var)
    if xdg and os.path.isabs(xdg):
        return Path(xdg) / app
    return Path(os.environ.get("HOME", "/config")) / fallback / app


def config_roots() -> list[Path]:
    """The roots that app config and data directories resolve under.

    Returns:
        `$HOME` (default `/config`) and any absolute `XDG_CONFIG_HOME` or `XDG_DATA_HOME`.
    """
    roots = [Path(os.environ.get("HOME", "/config"))]
    for var in ("XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        value = os.environ.get(var)
        if value and os.path.isabs(value):
            roots.append(Path(value))
    return roots


def xdg_config_dir(app: str) -> Path:
    """Resolve an app's config directory: `$XDG_CONFIG_HOME/<app>`, else `$HOME/.config/<app>`.

    Args:
        app: The application's own directory name, such as `dolphin-emu`.

    Returns:
        The app's config directory.
    """
    return _xdg_dir(app, "XDG_CONFIG_HOME", ".config")


def xdg_data_dir(app: str) -> Path:
    """Resolve an app's data directory: `$XDG_DATA_HOME/<app>`, else `$HOME/.local/share/<app>`.

    Args:
        app: The application's own directory name, such as `dolphin-emu`.

    Returns:
        The app's data directory.
    """
    return _xdg_dir(app, "XDG_DATA_HOME", ".local/share")


def scrubbed_env() -> dict[str, str]:
    """Copy the broker's environment with secret-shaped variables stripped out.

    For helper tools (archive extractors, pkg_extractor, qemu-img, curl) that
    parse untrusted input but need none of the display setup
    `base_launch_env` adds. They get the same scrub as the emulators, since a
    bug in any of them hands its environment to whoever crafted the input.

    Returns:
        A copy of `os.environ` without `_SENSITIVE_ENV_VARS` or any variable
        ending in one of `_SENSITIVE_ENV_SUFFIXES`.
    """
    return _scrub(os.environ)


def _scrub(env: Mapping[str, str]) -> dict[str, str]:
    """Copy an environment without its secret-shaped variables.

    Args:
        env: The environment to copy.

    Returns:
        The copy, without `_SENSITIVE_ENV_VARS` or any variable ending in one
        of `_SENSITIVE_ENV_SUFFIXES`.
    """
    return {
        k: v
        for k, v in env.items()
        if k not in _SENSITIVE_ENV_VARS and not k.endswith(_SENSITIVE_ENV_SUFFIXES)
    }


def _session_env() -> dict[str, str]:
    """Read the environment selkies starts the session's apps in.

    Skipped without the session mode API: the file persists on the config
    volume, so it can be stale there.

    Returns:
        The environment without its secret-shaped variables, or an empty one
        when there is none to read.
    """
    if not selkies.session_api_available:
        return {}
    try:
        env = json.loads(SESSION_ENV_FILE.read_text())
    except (OSError, ValueError) as exc:
        log.warning("could not read the session environment at %s: %s", SESSION_ENV_FILE, exc)
        return {}
    if not isinstance(env, dict):
        log.warning("the session environment at %s is not a JSON object", SESSION_ENV_FILE)
        return {}
    return _scrub({k: v for k, v in env.items() if isinstance(v, str)})


def _merge_preload(*values: Optional[str]) -> str:
    """Join `LD_PRELOAD` values into one, in order, dropping repeats.

    The dynamic linker takes entries separated by colons or whitespace, so
    either is accepted here; the result is colon-separated.

    Args:
        *values: `LD_PRELOAD` values, earliest first. None or empty ones are
            skipped.

    Returns:
        Every distinct entry, first occurrence kept, or an empty string when
        there are none.
    """
    merged: list[str] = []
    for value in values:
        for entry in re.split(r"[:\s]+", value or ""):
            if entry and entry not in merged:
                merged.append(entry)
    return ":".join(merged)


def _merge_path(*values: Optional[str]) -> str:
    """Join colon-separated `PATH` values into one, in order, dropping repeats.

    Args:
        *values: `PATH` strings, earliest first. None or empty ones are skipped.

    Returns:
        Every distinct non-empty directory, first occurrence kept.
    """
    merged: list[str] = []
    for value in values:
        for entry in (value or "").split(":"):
            if entry and entry not in merged:
                merged.append(entry)
    return ":".join(merged)


def _is_x11_session(session: Mapping[str, str], own: Mapping[str, str]) -> bool:
    """Whether the container is running an X11-only session rather than Wayland.

    Checks `XDG_SESSION_TYPE` from the selkies session file first, then the
    container's `SELKIES_WAYLAND` (ahead of `PIXELFLUX_WAYLAND`, stripping any
    `|locked` suffix the way the image's init does). Defaults to False
    (Wayland) when nothing names a backend.

    Args:
        session: The environment read from `SESSION_ENV_FILE`.
        own: The broker's own scrubbed environment.

    Returns:
        True when the session is X11-only, False for Wayland.
    """
    session_type = session.get("XDG_SESSION_TYPE", "").strip().lower()
    if session_type == "x11":
        return True
    if session_type == "wayland":
        return False
    for key in ("SELKIES_WAYLAND", "PIXELFLUX_WAYLAND"):
        raw = own.get(key)
        if raw is not None and raw.strip():
            value = raw.split("|", 1)[0].strip().lower()
            return value not in ("1", "true", "yes", "on")
    return False


def base_launch_env() -> dict[str, str]:
    """Build the environment apps are launched into.

    This is the broker's own environment, with what it lacks filled in from the
    selkies session (see `_session_env`), pointed at the session's displays,
    and with secret-shaped variables stripped out (see `_SENSITIVE_ENV_VARS`).

    In Wayland mode the displays come from the session file when it names them,
    else `WAYLAND_DISPLAY` and `X_DISPLAY`; the broker's inherited ones are
    never used. In an X11-only session (`XDG_SESSION_TYPE=x11`, or
    `SELKIES_WAYLAND` / `PIXELFLUX_WAYLAND` off), `WAYLAND_DISPLAY` is removed
    rather than defaulted and `DISPLAY` falls back to the broker's own before
    `X_DISPLAY`. `LD_PRELOAD` and `PATH` are merged rather than overridden:
    the session's entries (selkies' input interposer, the fake libudev, v4l2,
    and `~/.local/bin`) stay intact beside the broker's own.

    Returns:
        A copy of the broker's environment with the display variables, the
        merged `LD_PRELOAD` and Qt audio backend set, and the session and
        emulator binary directories in `PATH`.
    """
    session = _session_env()
    own = scrubbed_env()
    env = {**session, **own}
    if session.get("XAUTHORITY"):
        env["XAUTHORITY"] = session["XAUTHORITY"]
    if _is_x11_session(session, own):
        env.pop("WAYLAND_DISPLAY", None)
        env["DISPLAY"] = session.get("DISPLAY") or own.get("DISPLAY") or X_DISPLAY
    else:
        env["WAYLAND_DISPLAY"] = session.get("WAYLAND_DISPLAY") or WAYLAND_DISPLAY
        env["DISPLAY"] = session.get("DISPLAY") or X_DISPLAY
    preload = _merge_preload(session.get("LD_PRELOAD"), own.get("LD_PRELOAD"))
    if preload:
        env["LD_PRELOAD"] = preload
    else:
        env.pop("LD_PRELOAD", None)
    # The container runs PulseAudio and no PipeWire daemon; Qt 6.12's audio
    # code segfaults on its PipeWire path when left to pick a backend.
    env["QT_AUDIO_BACKEND"] = "pulseaudio"
    # s6 services get a minimal PATH; emulator binaries live in /usr/games and
    # selkies adds ~/.local/bin for proot/bwrap in the session environment.
    env["PATH"] = _merge_path(
        own.get("PATH") or "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        session.get("PATH"),
        "/usr/local/bin:/usr/bin:/usr/games:/usr/local/games",
    )
    return env


def _record_pid(
    name: str,
    pid: int,
    cmd: list[str],
    term_timeout: Optional[float] = None,
    tag: Optional[str] = None,
    start_time: Optional[int] = None,
) -> None:
    """Write the running emulator's pid record to `PID_FILE`.

    Written through a temp file: the record exists for the case where the broker
    dies, and a broker that dies mid-write would otherwise leave half a line of
    JSON and no way to find the emulator it left behind.

    Args:
        name: The emulator's `name`, so the reaper can say what it killed.
        pid: The spawned process's pid.
        cmd: The argv it was spawned with, used later to confirm the pid still
            runs that command when no `start_time` is recorded.
        term_timeout: The emulator's own SIGTERM grace, stored so a later
            broker process reaps it on its own teardown budget rather than a
            fixed one. None leaves it out and the reaper falls back.
        tag: The session tag the process was launched with, stored because it
            is otherwise readable only off the live process: a shell that exits
            before its teardown takes the only copy with it, and the apps it
            detached would then be unfindable (see `SESSION_TAG_ENV`).
        start_time: Kernel process start time from `/proc/<pid>/stat` (field
            22), which stays unchanged across `exec` by wrapper scripts and
            AppRun launchers while distinguishing recycled pids.

    Raises:
        OSError: When the record cannot be written. A session whose emulator
            has no record survives a broker restart unreapable, so the caller
            has to know rather than find out at the next launch.
    """
    tmp = PID_FILE.with_suffix(".tmp")
    record: dict[str, Any] = {"name": name, "pid": pid, "cmd": cmd}
    if term_timeout is not None:
        record["term_timeout"] = term_timeout
    if tag is not None:
        record["tag"] = tag
    if start_time is not None:
        record["start_time"] = start_time
    try:
        tmp.write_text(json.dumps(record))
        tmp.replace(PID_FILE)
    except OSError as exc:
        log.error("could not record %s pid %d at %s: %s", name, pid, PID_FILE, exc)
        raise


def _clear_pid_record() -> None:
    """Remove `PID_FILE`, ignoring its absence and logging any other failure."""
    try:
        PID_FILE.unlink()
    except FileNotFoundError:
        log.debug("no emulator pid record to clear")
    except OSError as exc:
        log.warning("could not clear emulator pid record: %s", exc)


def _proc_pids() -> list[int]:
    """Every pid currently visible in `/proc`.

    Returns:
        The pids, or an empty list (logged) when `/proc` cannot be listed.
    """
    try:
        return [int(entry) for entry in os.listdir(_PROC_DIR) if entry.isdigit()]
    except OSError as exc:
        log.warning("could not list %s to find stray emulator processes: %s", _PROC_DIR, exc)
        return []
def _start_time(pid: int) -> Optional[int]:
    """Read a process's kernel start time (field 22 of `/proc/<pid>/stat`).

    Start time in clock ticks since boot survives `execve` (such as a wrapper
    script or AppRun execing the real emulator binary) while changing when the
    kernel recycles a pid for a new process.

    Args:
        pid: The process to look up.

    Returns:
        The integer start time, or None when the process is gone or unreadable.
    """
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(errors="replace")
    except OSError as exc:
        log.debug("could not read stat for pid %d: %s", pid, exc)
        return None
    # comm (field 2) can contain spaces or parentheses, so split after its last ')'.
    close = stat.rfind(")")
    if close == -1:
        return None
    fields = stat[close + 2 :].split()
    # Field 3 is fields[0], so field 22 (starttime) is fields[19].
    if len(fields) <= 19:
        return None
    try:
        return int(fields[19])
    except ValueError:
        return None


def _cmdline(pid: int) -> list[str]:
    """Read a process's argv out of `/proc`.

    Args:
        pid: The process to look up.

    Returns:
        The argv as a list of strings, or an empty list when the process is gone
        or unreadable.
    """
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError as exc:
        log.debug("could not read cmdline for pid %d: %s", pid, exc)
        return []
    return [part for part in raw.decode(errors="replace").split("\0") if part]


def _record_term_timeout(record: dict[str, Any]) -> float:
    """The SIGTERM grace a pid record asks for, in seconds.

    Args:
        record: The decoded pid record.

    Returns:
        The record's `term_timeout` when it is a usable positive number, else
        `_DEFAULT_TERM_TIMEOUT`. Records written before the field existed, and
        anything that did not survive the JSON round trip as a number, land on
        the fallback rather than on a grace of zero.
    """
    grace = record.get("term_timeout")
    if isinstance(grace, bool) or not isinstance(grace, (int, float)):
        return _DEFAULT_TERM_TIMEOUT
    if grace <= 0:
        log.warning(
            "pid record for %s names a non-positive term_timeout %s, using %s s",
            record.get("name", "emulator"),
            grace,
            _DEFAULT_TERM_TIMEOUT,
        )
        return _DEFAULT_TERM_TIMEOUT
    return float(grace)


def _environ(pid: int) -> dict[str, str]:
    """Read a process's environment out of `/proc`.

    Args:
        pid: The process to look up.

    Returns:
        The environment as a dict, or an empty one when the process is gone or
        belongs to another user. Only the block the process was exec'd with is
        visible here, which is the whole point: it is what the process
        inherited and cannot quietly drop.
    """
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError as exc:
        log.debug("could not read the environment of pid %d: %s", pid, exc)
        return {}
    env = {}
    for entry in raw.decode(errors="replace").split("\0"):
        key, sep, value = entry.partition("=")
        if sep:
            env[key] = value
    return env


def session_tag(pid: int) -> Optional[str]:
    """Read the session tag a process was launched with, if it carries one.

    Args:
        pid: The process to look up.

    Returns:
        The value of `SESSION_TAG_ENV` in the process's environment, or None
        when it has none.
    """
    return _environ(pid).get(SESSION_TAG_ENV) or None


def tagged_processes(tag: str, exclude: Collection[int] = ()) -> list[tuple[int, list[str]]]:
    """Find every process carrying a session tag.

    The tag is an environment variable, so it reaches an app however it was
    started: a process inherits its parent's environment across fork and exec
    and cannot shed it, which is what makes this hold where the process tree
    does not. A desktop app is double-forked away from its parent and into a
    session led by a pid that has already exited, so by the time the session
    ends nothing in the tree still connects it to the shell that started it.

    Args:
        tag: The tag to match, as returned by `session_tag`.
        exclude: Pids to leave out of the result, normally the tagged process
            that is being stopped through its own handle.

    Returns:
        A `(pid, argv)` pair per match. The argv is what the pid was running
        when it was found, which is what lets a later kill tell it apart from
        whatever the kernel may have given the pid to since.
    """
    return _processes_where(lambda env: env.get(SESSION_TAG_ENV) == tag, exclude)


def _is_session_app(env: Mapping[str, str], cmd: list[str]) -> bool:
    """Whether a process is an app in selkies' session rather than a bus service.

    Processes started by `selkies-desktop` carry `SHELL_ID_ENV`. Processes
    started from selkies' window-manager menus carry `XDG_CURRENT_DESKTOP=selkies`.
    Selkies also pushes `XDG_CURRENT_DESKTOP=selkies` into the session D-Bus
    activation environment, so bus-activated services (`DBUS_STARTER_BUS_TYPE`
    set) and `dbus-daemon` itself are excluded to avoid tearing down session
    infrastructure on teardown.

    Args:
        env: The process's initial environment from `/proc/<pid>/environ`.
        cmd: The process's argv from `/proc/<pid>/cmdline`.

    Returns:
        True when the process belongs to the interactive session's apps.
    """
    if env.get(SHELL_ID_ENV):
        return True
    if env.get("XDG_CURRENT_DESKTOP") != SESSION_DESKTOP:
        return False
    if env.get("DBUS_STARTER_BUS_TYPE") or (cmd and os.path.basename(cmd[0]) == "dbus-daemon"):
        return False
    return True


def session_apps() -> list[tuple[int, list[str]]]:
    """Find every app running in the session selkies manages, its desktop shell included.

    Leaves out what the container's `autostart` started, `dbus-daemon`, and
    D-Bus-activated services. Some of these share a process group with the
    selkies server, so signal them with `group=False`.

    Returns:
        A `(pid, argv)` pair per match, as `tagged_processes` returns them.
    """
    found = _processes_where(
        lambda env: env.get("XDG_CURRENT_DESKTOP") == SESSION_DESKTOP or bool(env.get(SHELL_ID_ENV)),
        cmd_match=_is_session_app,
    )
    return [entry for entry in found if not _from_autostart(entry[0])]


def _from_autostart(pid: int) -> bool:
    """Whether a process holds the `autostart` lock open.

    Args:
        pid: The process to look up.

    Returns:
        True when it does, False when it does not or cannot be read.
    """
    lock = os.path.realpath(AUTOSTART_LOCK)
    try:
        for fd in Path(f"/proc/{pid}/fd").iterdir():
            try:
                if os.readlink(fd) == lock:
                    return True
            except FileNotFoundError:
                continue
    except OSError as exc:
        log.debug("could not read the open files of pid %d: %s", pid, exc)
    return False


def _processes_where(
    match: Callable[[dict[str, str]], bool],
    exclude: Collection[int] = (),
    cmd_match: Optional[Callable[[dict[str, str], list[str]], bool]] = None,
) -> list[tuple[int, list[str]]]:
    """Find every process whose environment matches, other than the broker.

    Args:
        match: Called with each process's environment.
        exclude: Pids to leave out of the result.
        cmd_match: Optional second predicate receiving `(env, cmd)` once `match`
            passed and `cmd` was read.

    Returns:
        A `(pid, argv)` pair per match.
    """
    found: list[tuple[int, list[str]]] = []
    for entry in _PROC_DIR.glob("[0-9]*"):
        try:
            pid = int(entry.name)
        except ValueError:
            continue
        if pid in exclude or pid == os.getpid():
            continue
        env = _environ(pid)
        if not match(env):
            continue
        cmd = _cmdline(pid)
        if cmd and (cmd_match is None or cmd_match(env, cmd)):
            found.append((pid, cmd))
    return found


def _still_running(pid: int, cmd: list[str]) -> bool:
    """Whether a pid is still running the argv it was snapshotted with.

    Args:
        pid: The process to check.
        cmd: The argv the process was running when it was snapshotted.

    Returns:
        True only while the pid is alive and its argv still matches, which is
        false for a pid that exited and false for one the kernel handed to an
        unrelated process since.
    """
    return _cmdline(pid) == cmd


def _signal_process(
    entry: tuple[int, list[str]], sig: signal.Signals, group: bool = True
) -> bool:
    """Send one signal to a snapshotted process, by default addressing its whole group.

    The group is what carries an app's own helper processes, so signalling it
    rather than the pid is what takes an emulator's children down with it. The
    group normally outlives the pid that led it: the desktop shell's second
    fork leaves each app in a group whose leader has already exited, and a
    group lives as long as any member of it does.

    Args:
        entry: The `(pid, argv)` pair to signal.
        sig: The signal to send.
        group: Whether the process's whole group is signalled.

    Returns:
        True when the signal was delivered, False when the process was already
        gone, had been replaced by an unrelated one, or could not be signalled.
    """
    pid, cmd = entry
    if not _still_running(pid, cmd):
        return False
    try:
        if not group:
            os.kill(pid, sig)
            return True
        pgid = os.getpgid(pid)
        # Signalling a whole process group is worth one guard against ever
        # aiming one at the broker: the sweep is driven by what /proc reports,
        # and a match on the broker's own group would end the session that is
        # running the teardown.
        if pid == os.getpid() or pgid == os.getpgid(0):
            log.error(
                "refusing to signal pid %d (group %d), which is the broker's own", pid, pgid
            )
            return False
        # Looked at again with the group already resolved, so the last thing
        # before the signal is a fresh confirmation that the pid is still the
        # process that was snapshotted. The snapshot is taken before the shell
        # is signalled and acted on a grace period later, and a pid the kernel
        # reissued in between would otherwise take its new group down with it.
        if not _still_running(pid, cmd):
            return False
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError) as exc:
        log.warning("could not signal leftover pid %d (%s): %s", pid, cmd[0], exc)
        return False
    return True


def _await_exit(
    entries: list[tuple[int, list[str]]], timeout: float
) -> list[tuple[int, list[str]]]:
    """Wait out a grace period and report which snapshotted processes are left.

    Args:
        entries: The `(pid, argv)` pairs to wait on.
        timeout: Seconds to wait before giving up on the stragglers.

    Returns:
        The entries still running their snapshotted argv when the time ran out.
    """
    remaining = [entry for entry in entries if _still_running(*entry)]
    deadline = time.monotonic() + timeout
    while remaining and time.monotonic() < deadline:
        time.sleep(0.2)
        remaining = [entry for entry in remaining if _still_running(*entry)]
    return remaining


def term_processes(
    snapshot: list[tuple[int, list[str]]], group: bool = True
) -> list[tuple[int, list[str]]]:
    """SIGTERM every process in a snapshot without waiting on any of them.

    Split from the waiting half so a caller with its own grace period to spend
    can start this one first and let the two run down together. `kill_processes`
    is the version for callers with nothing else to do meanwhile.

    Args:
        snapshot: `(pid, argv)` pairs, normally from `tagged_processes`.
        group: Whether each process's whole group is signalled.

    Returns:
        The entries the signal reached, which is what `kill_survivors` then
        waits on. Empty is the ordinary case: it means whatever was launched
        had already been closed.
    """
    signalled = [entry for entry in snapshot if _signal_process(entry, signal.SIGTERM, group)]
    if signalled:
        log.info(
            "stopping %d process(es) left behind: %s",
            len(signalled),
            ", ".join(f"{cmd[0]} (pid {pid})" for pid, cmd in signalled),
        )
    return signalled


def kill_survivors(
    signalled: list[tuple[int, list[str]]],
    deadline: float,
    kill_timeout: float = _DEFAULT_KILL_TIMEOUT,
    group: bool = True,
) -> int:
    """Wait out the rest of a SIGTERM grace period, then SIGKILL what is left.

    The grace is given as a deadline rather than a duration because the clock
    starts at the signal, not here: the caller may have spent some of it
    already, and charging it again would double the wait.

    Args:
        signalled: `(pid, argv)` pairs SIGTERM reached, from `term_processes`.
        deadline: `time.monotonic()` value the SIGTERM grace expires at.
        kill_timeout: Seconds SIGKILL gets before the survivors are written off.
        group: Whether each survivor's whole group is killed.

    Returns:
        How many of the signalled processes are confirmed gone. Anything that
        outlived SIGKILL is left out, so the count never claims to have closed
        something still running.
    """
    if not signalled:
        return 0
    survivors = _await_exit(signalled, max(deadline - time.monotonic(), 0.0))
    if survivors:
        # How long this call waited is not how long the process was given: the
        # grace started at the signal, which the caller may have sent well
        # before handing the wait over here.
        log.warning(
            "%d leftover process(es) were still running when the SIGTERM grace ran out, "
            "killing: %s",
            len(survivors),
            ", ".join(f"{cmd[0]} (pid {pid})" for pid, cmd in survivors),
        )
        for entry in survivors:
            _signal_process(entry, signal.SIGKILL, group)
        survivors = _await_exit(survivors, kill_timeout)
        if survivors:
            log.error(
                "%d leftover process(es) outlived SIGKILL and are still running: %s",
                len(survivors),
                ", ".join(f"{cmd[0]} (pid {pid})" for pid, cmd in survivors),
            )
    return len(signalled) - len(survivors)


def kill_processes(
    snapshot: list[tuple[int, list[str]]],
    term_timeout: float = _DEFAULT_TERM_TIMEOUT,
    kill_timeout: float = _DEFAULT_KILL_TIMEOUT,
    group: bool = True,
) -> int:
    """Put down every process in a snapshot, SIGTERM first and SIGKILL after.

    Every process is signalled before any of them is waited on, so a desktop
    session that left four emulators running costs one grace period rather than
    four in a row on the exit route.

    Args:
        snapshot: `(pid, argv)` pairs, normally from `tagged_processes`.
        term_timeout: Seconds SIGTERM gets before the escalation to SIGKILL.
        kill_timeout: Seconds SIGKILL gets before the survivors are written off.
        group: Whether each process's whole group is signalled.

    Returns:
        How many of the snapshotted processes were signalled and are confirmed
        gone. Zero is the ordinary case: it means whatever was launched had
        already been closed. Anything that outlived SIGKILL is left out, so the
        count never claims to have closed something still running.
    """
    signalled = term_processes(snapshot, group)
    return kill_survivors(signalled, time.monotonic() + term_timeout, kill_timeout, group)


def reap_orphan() -> Optional[dict[str, Any]]:
    """Kill an emulator left running by an earlier broker process.

    Only ever kills the pid the broker itself recorded, and only while that pid
    is still running the command it was recorded with, so a recycled pid is
    left alone. The process group gets SIGTERM, then SIGKILL if it is still
    running the recorded command once the grace in the record has passed. That
    grace is the emulator's own `term_timeout`, so an orphan gets the same
    teardown budget here as it would from `Emulator.stop`; a record written
    without one falls back to `_DEFAULT_TERM_TIMEOUT`. The record is cleared
    whatever happens.

    Anything sharing the orphan's session tag goes with it, which is what a
    reaped desktop record means in practice: the apps configured through that
    session are in neither its process group nor its process tree, and would
    otherwise be left running with nothing that knows about them (see
    `SESSION_TAG_ENV` and `Desktop.stop`). That sweep also runs when the record
    names a process that is already gone or out of reach: a shell that exited
    on its own is what strands the apps it detached, not what makes them safe
    to leave.

    Returns:
        The record that was acted on, a dict with `{"name", "pid", "cmd"}` and
        optionally `term_timeout` and `tag`, or None when the record named
        nothing this could reap. None does not mean nothing was closed: a
        record that names no reachable process is still swept by tag.
    """
    try:
        record = json.loads(PID_FILE.read_text())
    except FileNotFoundError:
        return None
    except ValueError as exc:
        # Dropped rather than left where it is: nothing can be recovered from
        # it, and a record that stays on disk is re-read and warned about again
        # on every activate for the rest of the container's life.
        log.warning("emulator pid record is corrupt, dropping it: %s", exc)
        _clear_pid_record()
        return None
    except OSError as exc:
        log.warning("could not read emulator pid record: %s", exc)
        _clear_pid_record()
        return None

    pid, cmd = record.get("pid"), record.get("cmd")
    grace = _record_term_timeout(record)
    recorded_start = record.get("start_time")
    has_start = isinstance(recorded_start, int) and not isinstance(recorded_start, bool)
    live_cmd = _cmdline(pid) if isinstance(pid, int) else []
    # An empty cmd would match the empty cmdline every dead pid reports, so a
    # record that cannot identify its process is not acted on: the pid may
    # belong to something else entirely by now. When `start_time` is recorded,
    # it identifies the exact process across wrapper/AppRun execs whose argv
    # changes; older records fall back to exact argv matching.
    if has_start:
        names_its_process = (
            isinstance(pid, int)
            and bool(cmd)
            and bool(live_cmd)
            and _start_time(pid) == recorded_start
        )
    else:
        names_its_process = isinstance(pid, int) and bool(cmd) and live_cmd == cmd

    # Preferred off the record, because the process is not always there to read
    # it from: the environment is readable only while the pid lives, and a
    # shell that exited already is the case where the apps it detached most
    # need finding. A record written before the tag was stored has only the
    # live process to offer, and only while that pid is still the process the
    # record names: a pid the kernel has reissued carries whatever tag its new
    # owner was launched with, and sweeping by that would take a live session's
    # apps down.
    tag = record.get("tag")
    if not isinstance(tag, str) or not tag:
        tag = session_tag(pid) if names_its_process else None

    def sweep_by_tag(exclude: Collection[int] = ()) -> None:
        """Close whatever still carries the record's tag, if it named one.

        Every path that gives up on the recorded pid goes through here first.
        The apps a desktop session detached are in neither its process group
        nor its process tree, so the tag is the only thing still connecting
        them to the record about to be dropped, and it finds them whether the
        process that started them is still around or not.

        Args:
            exclude: Pids to leave out, for the caller that gave up on the
                recorded pid because signalling it would reach the wrong
                process group. The sweep would otherwise walk straight into
                that group by the other route.
        """
        if tag:
            kill_processes(tagged_processes(tag, exclude=exclude), grace)

    if not names_its_process:
        sweep_by_tag()
        _clear_pid_record()
        return None

    try:
        # Emulators are spawned with start_new_session, so the recorded pid is
        # its own session and group leader. A pid that is not one is not the
        # process that was recorded, whatever its cmdline says.
        if os.getpgid(pid) != pid:
            # Left out of the sweep as well: it carries the tag if the session
            # started it, and signalling it there would take down the same
            # group this branch exists to keep out of.
            sweep_by_tag(exclude={pid})
            _clear_pid_record()
            return None
        left_open = tagged_processes(tag, exclude={pid}) if tag else []
    except (ProcessLookupError, PermissionError) as exc:
        # The orphan is out of reach; what it detached is not. This is the
        # branch above one moment later - the pid died between the cmdline
        # check and this call - so it ends the same way rather than dropping
        # the record on the apps.
        log.warning("could not reach orphaned pid %d: %s", pid, exc)
        sweep_by_tag()
        _clear_pid_record()
        return None

    log.warning("reaping orphaned %s (pid %d) from an earlier broker process",
                record.get("name", "emulator"), pid)
    # The orphan rides in the same snapshot as the apps it detached, so every
    # SIGTERM goes out before any of them is waited on and the whole teardown
    # costs one grace period rather than two in a row on the activate route.
    kill_processes([(pid, live_cmd)] + left_open, grace)
    _clear_pid_record()
    return record


def _under_subtree(rel: str, subtree: str) -> bool:
    """Whether a member path lies inside a subtree, or is the subtree itself.

    Args:
        rel: The member path, relative to the save root and posix-separated.
        subtree: The subtree name to test against.

    Returns:
        True when `rel` equals `subtree` or starts with it followed by a slash.
    """
    return rel == subtree or rel.startswith(subtree + "/")


class Emulator:
    """Contract every launcher implements, plus the process plumbing they share.

    A subclass describes itself through the class attributes below and must
    override `launch` and `resolve_rom_file`; both raise `NotImplementedError`
    here. Everything else is an optional hook with a safe default:

    * `save_state`, `load_state`, `state_path`, `state_target` and
      `wait_for_state` are the save-state hooks. The broker only calls the
      first two when `supports_states` is on; the defaults report an empty
      slot. The frame RomM shows beside a state is not the emulator's to
      produce: the broker captures the streamed desktop on the way into a
      save and keeps it on `state_screenshot`.
    * `swap_disc` is only called when `supports_disc_swap` is on.
    * `toggle_menu` is only called when `supports_menu` is on.
    * `memory_card_path` pairs with `memory_card_subtree` for emulators whose
      whole memory card travels on its own routes.
    * `clear_working_slot` and `prepare_restore` both run at every activate.
      Any subclass with real save data has to clear the previous session's
      saves in one of them and declare `clears_stale_saves`; see
      `clear_working_slot` for the contract.
    * `save_and_exit` is the exit path; the default writes no state.

    The lifecycle as the broker drives it:

    1. Activate: `clear_working_slot` drops the previous session's leftover
       saves and states, `prepare_restore` runs (always, archive or not), and
       the incoming save archive is extracted into `save_root`, scoped to
       `save_subtrees`.
    2. `launch` spawns the process through `_spawn`, which captures output to
       `log_path`, starts it in its own session and records its pid so a later
       broker process can reap it (see `reap_orphan`).
    3. Mid-session: `save_state` and `load_state` work the one slot in
       `state_slot`. The state-file routes serve `state_path` and write through
       `state_target`, with `wait_for_state` bridging a resume state that
       arrives after launch.
    4. `save_and_exit` saves when asked and stops. `stop` sends SIGTERM to the
       process group, escalates to SIGKILL after `term_timeout`, and `_forget`
       drops both the handle and the pid record once the process is confirmed
       gone.

    Attributes:
        name: Registry key and log label for the emulator.
        display_name: Human-readable name the UI shows.
        platform: The RomM platform slug the session was activated for, or None.
        language: The language the rom was activated for, or None.
        gui_language: The player's own interface language, or None.
        romm_version: The version of the RomM that launched the game, or None.
        requires_rom: Whether a launch needs a ROM; the desktop session does not.
        rom_cacheable: Whether the ROM cache may boot this emulator from a
            local copy of its ROM.
        save_root: Root of the emulator's writable data.
        save_subtrees: Subtrees under `save_root` that hold save data; save
            restore and dump are scoped to these.
        state_subtrees: The subset of `save_subtrees` holding savestates, for
            labelling an archive's members.
        retired_subtrees: Subtrees older archives carry that a restore passes
            over instead of writing.
        rom_extensions: File extensions the emulator will boot, in preference
            order.
        supports_states: Whether the emulator can save and load state
            mid-session.
        supports_disc_swap: Whether the emulator can change the mounted disc
            without restarting.
        supports_game_swap: Whether a swap-out saves a live state first.
        saves_state_on_exit: Whether a graceful stop writes a resume state on its own.
        supports_menu: Whether the room can open and close the emulator's
            own menu.
        supports_settings_reset: Whether the room can ask for the emulator's
            core options to be reset to their defaults at the next launch.
        state_slot: The one slot the broker saves into.
        state_dir: Where that slot's file lives.
        log_path: Where the emulator's stdout and stderr are appended.
        term_timeout: Seconds SIGTERM gets before escalating to SIGKILL.
        kill_timeout: Seconds SIGKILL gets before the process is written off.
        clears_stale_saves: The subclass's declaration that it wipes the
            previous session's save data before a restore.
        memory_card_subtree: The save subtree holding the whole memory card, or
            None for emulators without one.
        memory_card_marker: A file the emulator needs inside the card directory
            before it treats it as a card, or None.
        boot_failed: Set by an emulator that can tell its process is alive but
            never reached a running game.
        extraction_phase: Set while a slow pre-launch extraction is running,
            else None.
    """

    name: str = "base"
    """Registry key and log label for the emulator."""
    display_name: str = "Webstation"
    """Human-readable name the UI shows."""
    platform: Optional[str] = None
    """The RomM platform slug the session was activated for, or None.

    The activate route sets it on every instance it builds, before `launch`,
    so a launcher that is one shell over many backends (RetroArch picks its
    core from it) has the slug to dispatch on. Declared here because the route
    assigns it whether or not the emulator reads it, and a reader of any
    subclass has to be able to find where it comes from.
    """
    core: Optional[str] = None
    """The core RomM asked for (`rom.core`), for a launcher that fronts many; None for its default.

    Set by the activate route and the import-spec route, like `platform`.
    """
    experimental_cores: bool = False
    """Whether RomM opted this launch in to known-broken cores (`rom.experimental_cores`)."""
    language: Optional[str] = None
    """The language the rom was activated for, or None.

    The activate route sets it on every instance it builds, before `launch`,
    the same way it sets `platform`. Only a launcher whose games ship several
    languages in one folder has any use for it (ScummVM registers one target
    per detected language and the target is what boots), and every other
    launcher ignores it.
    """
    gui_language: Optional[str] = None
    """The player's own interface language, or None.

    Set by the activate route on every instance it builds, like `platform` and
    `language`, but describing the player rather than the rom: it is set even
    for a launch with no rom. Only a launcher with a translated interface has
    any use for it (ScummVM pins it in scummvm.ini and falls back to it when
    the rom carries no language of its own).
    """
    romm_version: Optional[str] = None
    """The version the RomM that launched the game reported, as a string, or None.

    Set by activate and swap-in once they have detected the version, so an exit can
    pass it to `compat.supports` where what it ships depends on the RomM that
    files it. None, like `unknown`, reads as the newest RomM.
    """
    requires_rom: bool = True
    """Whether a launch needs a ROM; the desktop session is the one that does not."""
    rom_cacheable: bool = False
    """Whether `rom_cache` may hand `launch()` a local copy of the ROM instead of the `ROM_ROOT` path.

    Off by default. Before turning it on, check the launcher against both ways a copy breaks:

    - Every booted path it saves or compares (a resume-state owner marker, a playlist match
      against a disc RomM names) goes through `rom_cache.logical()`, or it never matches the
      `ROM_ROOT` path.
    - Nothing loads files from beside the ROM entry RomM handed over (an arcade core's parent
      or BIOS set), since a copy holds that entry and nothing else.

    Launchers with an extraction cache of their own stay off, so an archive is never stored
    twice. `tests/test_rom_cache.py` pins the launchers that opt in.
    """
    save_root: Path = Path("/config")
    """Root of the emulator's writable data."""
    save_subtrees: tuple[str, ...] = ()
    """The subtrees under `save_root` that hold save data; save restore and dump are scoped to these."""
    state_subtrees: tuple[str, ...] = ()
    """The subset of `save_subtrees` holding savestates rather than the game's own save data.

    Empty for emulators with no states, and for the few whose states share a
    directory with their saves; those tell the two apart in `save_file_kind`
    instead.
    """
    retired_subtrees: tuple[str, ...] = ()
    """Subtrees older archives carry that a restore passes over instead of writing.

    A subtree that leaves `save_subtrees` still sits in every archive dumped
    while it was in. Listing it here has activate count and drop those
    members, the way it drops a separately synced memory card, so such an
    archive restores its saves without writing into a tree that no later
    clear or dump looks after.
    """
    rom_extensions: tuple[str, ...] = ()
    """File extensions the emulator will boot, in preference order."""
    supports_states: bool = False
    """Whether the emulator can save and load state mid-session.

    Emulators whose only persistence is the game's own save data leave this off,
    so the state routes refuse instead of silently doing nothing.
    """
    supports_disc_swap: bool = False
    """Whether the emulator can change the mounted disc without restarting.

    Off by default so the swap route refuses instead of silently doing nothing on
    an emulator that has no tray.
    """
    supports_game_swap: bool = False
    """Whether a swap-out saves a live state before it stops the game.

    Every game can be swapped; this picks the state path, and only counts
    together with `supports_states`. Off by default, so the game is swapped
    out without a state and starts fresh next time. On for RetroArch and
    PCSX2, whose live save-integrity check is still pending.
    """
    saves_state_on_exit: bool = False
    """Whether a graceful stop writes a resume state on its own, with no live save.

    On for the exit-only emulators (DuckStation, RPCS3, Flycast). A stateless
    swap-out passes its slot to `save_and_exit` for these, so the exit state is
    confirmed and reported as on a saving exit; every other stateless emulator
    is stopped with no slot.
    """
    supports_menu: bool = False
    """Whether the room can open and close the emulator's own menu.

    Off by default so the menu route refuses, and the room hides its button, on
    an emulator with no way to reach its menu but a key the player may not have.
    """
    supports_settings_reset: bool = False
    """Whether the room can ask for the emulator's core options to be reset to their defaults.

    Off by default so the reset route refuses, and the room hides its button, on
    an emulator with no per-core options of its own to reset.
    """
    state_slot: int = 0
    """The one slot the broker saves into.

    RomM is the library of states: every save is pulled out of the container and
    every stored state is pushed back into this slot, so nothing here needs to
    address more than one. Requested slots resolve to it rather than being
    honoured, which is why the routes echo the effective slot back.
    """
    state_dir: Path = Path("/config")
    """Where that slot's file lives, for the state-file routes to read and write."""
    log_path: Path = Path("/config/broker-app.log")
    """Where the emulator's stdout and stderr are appended."""
    term_timeout: float = _DEFAULT_TERM_TIMEOUT
    """Seconds SIGTERM gets before escalating to SIGKILL.

    Recorded alongside the pid so `reap_orphan` gives an orphan of this
    emulator the same grace a live `stop` would.
    """
    kill_timeout: float = _DEFAULT_KILL_TIMEOUT
    """Seconds SIGKILL gets before the process is written off as unkillable.

    Raise it for an emulator whose shutdown blocks on storage that can stall
    for longer than `_DEFAULT_KILL_TIMEOUT`.
    """
    clears_stale_saves: bool = False
    """Whether this emulator wipes the previous session's save data at activate.

    Set it True in a subclass whose `clear_working_slot` (or another activate
    hook) clears the whole save tree the archive restores into. See
    `clear_working_slot` for the contract itself; the flag is what the registry
    tests assert on, so an emulator that carries real save data and leaves both
    the flag and the hook alone is caught rather than silently leaking one
    player's saves into the next player's session.
    """
    memory_card_subtree: Optional[str] = None
    """The save subtree holding the whole memory card, for emulators that have one.

    With whole-card sync on, that subtree travels on the memory-card routes
    instead of inside the save archive, so activate drops it from the restore
    and exit drops it from the dump.
    """
    memory_card_marker: Optional[str] = None
    """A file the emulator looks for inside the card directory before it treats it as a card.

    The broker lays it down empty, the way the emulator does when it creates a
    card itself; a card holding nothing but this is still an empty slot.
    """

    def __init__(self) -> None:
        """Start with no process handle, no boot failure, no extraction running, and no frame."""
        self._proc: Optional[subprocess.Popen[bytes]] = None
        self.boot_failed: bool = False
        """Whether the process is alive but never reached a running game.

        Set by an emulator that can tell: the boot-error-dialog case. Passive
        signal only: the broker surfaces it and takes no action of its own.
        """
        self.extraction_phase: Optional[str] = None
        """Set while a slow pre-launch extraction is running, else None.

        e.g. "extracting_archive", "extracting_pkg". Passive signal only, like
        boot_failed: the broker surfaces it, RomM decides what to show.
        """
        self.state_screenshot: Optional[bytes] = None
        """The frame captured just before the working slot's state was written, as PNG bytes.

        Set by the broker on every confirmed save and replaced, or cleared,
        by the next one, so it never outlives the state it was taken with.
        """

    def _spawn(
        self,
        cmd: list[str],
        env: dict[str, str],
        stdin_pipe: bool = False,
        stdin_tty: bool = False,
        cwd: Optional[Path] = None,
    ) -> None:
        """Start the app in its own process group with output captured.

        A launch banner and then the child's stdout and stderr are appended to
        `log_path`; if the log cannot be opened the output is discarded. The pid
        is recorded through `_record_pid` once the process is up.

        Args:
            cmd: The argv to run.
            env: The environment to run it in, normally `base_launch_env()`.
            stdin_pipe: Keep the child's stdin as a pipe so emulators with a
                stdin control protocol (shadPS4 IPC) can be driven headlessly.
            stdin_tty: Give the child a pseudo-terminal for stdin, for apps
                that print an error to stdout and exit when stdin is a
                terminal but raise a blocking dialog when it is not (Xenia).
            cwd: Working directory for emulators with relative data paths.
                None inherits the broker's directory.

        Raises:
            ValueError: When both `stdin_pipe` and `stdin_tty` are set.
            EmulatorNotInstalledError: When the binary in `cmd` does not exist.
            EmulatorNotRunnableError: When the binary exists but cannot be executed.
            OSError: When the process started but its pid could not be
                recorded. The process is killed first: an emulator no record
                names outlives the next broker restart with nothing able to
                find it, so the launch fails rather than leaving one behind.
        """
        if stdin_pipe and stdin_tty:
            raise ValueError("stdin_pipe and stdin_tty are mutually exclusive")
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
        tty_fds: tuple[int, ...] = ()
        try:
            stdin: Optional[int] = subprocess.PIPE if stdin_pipe else None
            if stdin_tty:
                tty_fds = os.openpty()
                stdin = tty_fds[1]
            try:
                self._proc = subprocess.Popen(
                    cmd,
                    env=env,
                    cwd=cwd,
                    stdin=stdin,
                    stdout=log_fh if log_fh else subprocess.DEVNULL,
                    stderr=subprocess.STDOUT if log_fh else subprocess.DEVNULL,
                    # The child keeps the pty master open itself. Closing the last
                    # copy of a master hangs its terminal up, and isatty() on a
                    # hung-up terminal is false, so the broker dropping its copy
                    # below would otherwise undo the terminal it just handed over.
                    pass_fds=tty_fds[:1],
                    start_new_session=True,
                )
            except OSError as exc:
                raise_spawn_error(self.name, cmd[0], exc)
                raise
        finally:
            if log_fh:
                log_fh.close()
            for fd in tty_fds:
                os.close(fd)
        try:
            _record_pid(
                self.name,
                self._proc.pid,
                cmd,
                self.term_timeout,
                env.get(SESSION_TAG_ENV),
                _start_time(self._proc.pid),
            )
        except OSError:
            # Emulator.stop rather than self.stop: a subclass stop drives a
            # control channel (IPC, a hotkey) the process has not come up far
            # enough to answer yet, and this only needs the signal path.
            Emulator.stop(self)
            raise

    def alive(self) -> bool:
        """Whether a spawned process exists and has not exited."""
        return self._proc is not None and self._proc.poll() is None

    @property
    def exit_code(self) -> Optional[int]:
        """The spawned process's exit code once it has exited, else None.

        Negative for a process killed by a signal, as `subprocess` reports it:
        `-11` is a segfault.
        """
        return self._proc.returncode if self._proc is not None else None

    def _forget(self) -> None:
        """Drop the handle on the emulator and the record of it on disk.

        Every path that ends with the process gone has to go through here.
        A graceful exit that only clears `_proc` leaves a record pointing at a
        pid nobody owns, and the next broker start would hunt it.
        """
        self._proc = None
        _clear_pid_record()

    def stop(self) -> None:
        """Terminate the running emulator, if any, and forget it.

        The process group gets SIGTERM, escalating to SIGKILL once
        `term_timeout` passes, and SIGKILL gets `kill_timeout` to land. A
        process that is already gone is a no-op.

        The handle and the pid record are only dropped once the process is
        confirmed gone. An emulator that outlived SIGKILL, or that refused the
        signal outright, keeps both: dropping the record while it still runs
        would leave it with nothing able to find it, which is the orphan
        `PID_FILE` exists to prevent, and every subclass `launch` opens with a
        `stop` that would then be its next chance to try again.

        This reaches the process and its group, which is every emulator here.
        An app that starts other apps and detaches them needs more than a
        signal to one group, and overrides this (see `Desktop.stop`).
        """
        proc = self._proc
        if proc is None or proc.poll() is not None:
            self._forget()
            return
        log.info("stopping %s (pid %d)", self.name, proc.pid)
        gone = False
        try:
            pgid = os.getpgid(proc.pid)
            os.killpg(pgid, signal.SIGTERM)
            try:
                proc.wait(timeout=self.term_timeout)
                gone = True
            except subprocess.TimeoutExpired:
                log.warning(
                    "%s (pid %d) ignored SIGTERM for %.1fs, escalating to SIGKILL",
                    self.name,
                    proc.pid,
                    self.term_timeout,
                )
                os.killpg(pgid, signal.SIGKILL)
                try:
                    proc.wait(timeout=self.kill_timeout)
                    gone = True
                except subprocess.TimeoutExpired:
                    log.error(
                        "%s (pid %d) did not exit after SIGKILL, keeping its pid record",
                        self.name,
                        proc.pid,
                    )
        except ProcessLookupError:
            log.debug("%s (pid %d) was already gone", self.name, proc.pid)
            gone = True
        except PermissionError as exc:
            log.error(
                "not allowed to signal %s (pid %d), keeping its pid record: %s",
                self.name,
                proc.pid,
                exc,
            )
        if gone:
            self._forget()

    def apply_ra_login(self, login: Optional[RetroAchievementsLogin]) -> None:
        """Hook run at activate, right before `launch`, with the player's RetroAchievements login.

        Called with None when RomM sent no login, so an override pins it empty.
        An override drops the login once `launch` wrote it: the object outlives
        the session in `session.LAST_EXIT`.

        Args:
            login: The controlling player's login, or None.
        """

    @classmethod
    def clear_ra_login(cls) -> None:
        """Hook run on every teardown path and at broker startup: take any pinned login off disk.

        A classmethod, since startup and the orphan reap have no instance.
        Idempotent and never raises; a failure is logged without the token.
        """

    def prepare_restore(self) -> None:
        """Hook run at activate, after `clear_working_slot` and before any extract.

        Called on every activate, whether or not there is an archive to
        restore: a session that starts with no archive is exactly the one where
        a stale save left in place would be picked up as the player's own.

        Default: nothing. Override to clear anything that would block or
        outrank the restore: a process holding a save file open, or an existing
        file the newer-file guard would wrongly keep over the archived one.
        """

    def launch(self, rom_path: Optional[Path], resume_slot: Optional[int]) -> None:
        """Start the emulator on `rom_path`, optionally resuming a state.

        Args:
            rom_path: The file to boot, as returned by `resolve_rom_file`, or
                None for an emulator that does not require a ROM.
            resume_slot: The slot to load once the game is up, or None for a
                fresh start.

        Raises:
            NotImplementedError: Always; every subclass overrides this.
        """
        raise NotImplementedError

    def save_state(self, slot: int) -> bool:
        """Save the running game to `slot`.

        Only called when `supports_states`.

        Args:
            slot: The slot RomM asked for; implementations may resolve it to
                `state_slot`.

        Returns:
            True once the state is confirmed written.

        Raises:
            NotImplementedError: When the emulator does not support states.
        """
        raise NotImplementedError

    def load_state(self, slot: int) -> bool:
        """Load `slot` into the running game.

        Only called when `supports_states`.

        Args:
            slot: The slot RomM asked for; implementations may resolve it to
                `state_slot`.

        Returns:
            True once the load was delivered to the emulator.

        Raises:
            NotImplementedError: When the emulator does not support states.
        """
        raise NotImplementedError

    def load_state_status(self, slot: int) -> str:
        """Load `slot` into the running game and report whether the load was confirmed.

        Only called when `supports_states`. Returns `"loaded"` when the load
        was confirmed, `"unconfirmed"` when the load was sent without an
        observable read-confirmation channel on the mount, or `"failed"` when
        the slot is empty, dispatch failed, or a working confirmation channel
        timed out.

        The default delegates to `load_state`, mapping True to `"loaded"` and
        False to `"failed"`.

        Args:
            slot: The slot RomM asked for; implementations may resolve it to
                `state_slot`.

        Returns:
            `"loaded"`, `"unconfirmed"`, or `"failed"`.
        """
        return "loaded" if self.load_state(slot) else "failed"

    def state_path(self) -> Optional[Path]:
        """The file the working slot holds right now, or None if it is empty.

        This is what the state-file GET serves, so it has to be the file the
        emulator just wrote, not the newest state in the directory: another
        slot or another game's state would otherwise be filed in RomM as this
        save.

        Returns:
            The state file's path, or None. The default reports an empty slot.
        """
        return None

    def note_state_handout(self) -> None:
        """Record that the state-file GET route is about to read the file `state_path` returned.

        That read moves the file's access time, which some implementations
        also watch to confirm a load actually happened. Called before the
        route reads the file's bytes, so the window it opens covers that read
        instead of starting after the access time has already moved; callers
        of `load_state` can then tell their own load's read from this one.
        The default does nothing, for implementations that confirm loads some
        other way.
        """
        return None

    def note_broker_state_write(self, path: Path) -> None:
        """Record that the broker itself just wrote `path` as a state file.

        Called right after a mid-session state push (the state-file PUT
        route) lands the file on disk. An implementation that infers where a
        core actually saves by watching the filesystem needs to tell its own
        writes apart from the core's, since a push the broker made itself
        proves nothing about the core's own behavior. The default does
        nothing, for implementations with no such inference to protect.

        Args:
            path: The state file's path, as returned by `state_target`.
        """
        return None

    def lock_for_state_write(self) -> bool:
        """Take whatever lock a pushed state file should hold before it overwrites the working slot.

        A push lands as a raw file replace with no confirmation step of its
        own, so nothing else stops it landing in the middle of another
        implementation's own confirmation window for that same file (a resume
        retry, an in-flight load) and being mistaken for whatever that other
        read or write was watching for. The default has no such window to
        protect and always succeeds.

        Returns:
            True once locked (or when there is nothing to lock); False when
            an implementation's lock could not be taken in time, in which case
            the caller must not write the file and must not call
            `unlock_state_write`.
        """
        return True

    def unlock_state_write(self) -> None:
        """Release whatever `lock_for_state_write` took. No-op by default.

        Only called after a `lock_for_state_write` call that returned True.
        """
        return None

    def _clear_subtree(
        self, subtree: str, keep: Optional[Callable[[Path], bool]] = None
    ) -> None:
        """Empty one of `save_subtrees` without removing the directory itself.

        The directory stays because an emulator that finds its save directory
        missing at launch writes its saves somewhere else entirely, or refuses
        to boot at all.

        Args:
            subtree: A path relative to `save_root`, as `save_subtrees` names it.
            keep: Called with each top-level entry; returning True leaves that
                entry in place. The default clears everything.
        """
        root = self.save_root
        target = root / subtree
        try:
            resolved = target.resolve()
            # A relative escape in a subtree name would otherwise point this
            # delete outside the save tree.
            if not resolved.is_relative_to(root.resolve()):
                log.error(
                    "%s: refusing to clear %s, it escapes the save root %s",
                    self.name,
                    target,
                    root,
                )
                return
            if not target.is_dir():
                return
            entries = list(target.iterdir())
        except OSError as exc:
            log.warning(
                "%s: could not scan %s for stale save data, an earlier session's "
                "saves may survive into this one: %s",
                self.name,
                target,
                exc,
            )
            return
        for entry in entries:
            if keep is not None and keep(entry):
                continue
            try:
                if entry.is_symlink() or entry.is_file():
                    entry.unlink()
                else:
                    shutil.rmtree(entry)
            except OSError as exc:
                log.warning(
                    "%s: could not clear stale save data %s: %s", self.name, entry, exc
                )
                continue
            log.info("%s: cleared stale save data %s", self.name, entry)

    def _clear_save_subtrees(
        self,
        excluded: tuple[str, ...] = (),
        keep: Optional[Callable[[Path], bool]] = None,
    ) -> None:
        """Empty every save subtree this session is responsible for.

        Args:
            excluded: Subtrees the whole-card routes carry, which this session
                must leave alone; the card is laid down before activate runs,
                so clearing one here would delete what RomM just synced.
            keep: Passed through to `_clear_subtree` for each subtree.
        """
        for subtree in self.save_subtrees:
            if subtree in excluded:
                continue
            self._clear_subtree(subtree, keep)

    def clear_working_slot(self, excluded: tuple[str, ...] = ()) -> None:
        """Drop what an earlier session left in the save tree, before the restore.

        Every subclass that carries real save data MUST empty the save tree
        here (or in `prepare_restore`) and declare `clears_stale_saves`. This
        is not an optimisation and not optional. The restore only overwrites
        the members the incoming archive happens to carry, so anything the
        previous session wrote and this one's archive does not name survives
        untouched: on a pooled or shared container that is one player's saves
        left readable, and mixed into the dump, in the next player's session. A
        clear scoped to a state slot or to one title is not enough on its own
        unless nothing else under `save_subtrees` can hold another player's
        data.

        Deleting more than the container's own leftovers is the failure in the
        other direction, so the clear is scoped to `save_subtrees` and runs
        before the archive is extracted, never after. `_clear_save_subtrees`
        is the usual implementation; an emulator with app data, DLC or
        quarantined files sharing a subtree passes a `keep` predicate.

        The default only reports the gap: the base class cannot know which
        paths are safe to delete, so an emulator with save data that reaches
        this warns rather than silently starting a session on the last
        player's files.

        Args:
            excluded: Save subtrees the whole-card routes carry for this
                session, which the clear must leave alone.
        """
        if self.save_subtrees and not self.clears_stale_saves:
            log.warning(
                "%s holds save data in %s but clears none of it at activate: "
                "an earlier session's saves may survive into this one",
                self.name,
                ", ".join(self.save_subtrees),
            )

    def memory_card_path(self, platform: Optional[str] = None) -> Optional[Path]:
        """The directory holding the card the memory-card routes sync, or None.

        The broker names the card rather than reading the name out of the
        emulator's own config, because RomM lays a card down before the first
        launch has written that config. `platform` is the ROM's platform slug,
        for an emulator whose card exists on only one of several platforms it
        serves (GameCube vs Wii on Dolphin); most emulators ignore it.

        Returns:
            The card directory, or None for emulators without a memory card.
        """
        return None

    def arrange_card(self, heads: dict[str, bytes]) -> memcard.Placement:
        """Where each member of a card pushed on the memory-card route goes inside the card.

        The default writes every member where the image put it. An emulator
        that reads only one layout overrides it to move a member the player
        packed differently to where the emulator will look for it.

        Args:
            heads: Each member's zip name mapped to its first `memcard.HEAD_BYTES` bytes.

        Returns:
            Every member name mapped to its destination relative to the card
            root, and the members left somewhere the emulator will not read.
        """
        return memcard.Placement({name: name for name in heads})

    def select_core(self) -> None:
        """Resolve `core` for this launch, before anything is cleared.

        Default: a launcher that is its own backend takes no core.

        Raises:
            CoreRejectedError: When `core` is set.
        """
        if self.core is not None:
            raise CoreRejectedError(f"emulator {self.name} does not take a core")

    def core_identity(self) -> dict[str, Any]:
        """Extra manifest and activate-response fields describing the running core.

        Returns:
            Nothing by default.
        """
        return {}

    def state_library(self, path: Path) -> Optional[str]:
        """The folder RomM should file the state at `path` under.

        Args:
            path: The state file the state GET is serving.

        Returns:
            None by default: only RetroArch sorts states into per-core folders.
        """
        return None

    def adopt_archive_identity(self, identity: Optional[Mapping[str, Any]]) -> None:
        """Learn from the restored archive's session identity, before the launch.

        Default: nothing. A launcher that fronts many cores reads the
        previous session's core here.

        Args:
            identity: The restored archive's manifest `session`, or None.
        """

    def activate_report(self) -> dict[str, Any]:
        """Extra fields for the activate response, read once the launch returned.

        Returns:
            Nothing by default.
        """
        return {}

    def boot_context(self) -> str:
        """Extra words for a launch or early-exit message, naming what booted.

        Returns:
            Empty by default.
        """
        return ""

    def archive_core(self) -> Optional[str]:
        """The core or backend actually running the game, or None.

        Only meaningful for a launcher that is one shell over many cores; it
        goes in the archive manifest so the parent can tell a RetroArch PSP
        archive from a standalone PPSSPP one.

        Returns:
            The core name, or None for emulators that are their own backend.
        """
        return None

    def carry_save_across_cores(
        self, identity: Optional[Mapping[str, Any]], rom_file: Optional[Path]
    ) -> None:
        """Move a battery save into the new core's save dir on a core switch.

        Default: nothing. A launcher that fronts many cores, each sorting its
        saves under its own dir, overrides this to carry the file across.

        Args:
            identity: The restored archive's manifest `session`, or None.
            rom_file: The file being booted, or None.
        """

    def save_file_kind(self, rel: str) -> str:
        """What an archive member holds, for the manifest the parent reads.

        Every emulator lays its save directories out differently, so this is
        what lets the parent sort an archive without a table of those layouts.
        The default classifies by subtree; emulators whose states and saves
        share a directory override it.

        Args:
            rel: The member path, relative to `save_root` and posix-separated.

        Returns:
            One of `state`, `state_screenshot`, `memcard` or `save`.
        """
        if self.memory_card_subtree and _under_subtree(rel, self.memory_card_subtree):
            return "memcard"
        if any(_under_subtree(rel, sub) for sub in self.state_subtrees):
            # The frame captured with a state is written beside it, and the
            # parent shows it rather than restoring it.
            return "state_screenshot" if rel.lower().endswith((".png", ".jpg")) else "state"
        return "save"

    def always_restore(self, rel: str) -> bool:
        """Whether an archive member outranks whatever sits on disk at activate.

        The restore skips a member the disk already holds a newer copy of, so
        it can never roll back progress made since the archive was taken. That
        reasoning only holds for files whose mtime records this player's own
        saving. An emulator with a file the container writes on behalf of
        whoever is using it (a signed-in profile package, an account store)
        overrides this: the freshest copy of one of those is the last player's,
        and passing over the incoming one silently runs the session under their
        identity.

        Args:
            rel: The member path, relative to `save_root` and posix-separated.

        Returns:
            True to restore the member unconditionally. The default exempts
            nothing, so every member stays under the guard.
        """
        return False

    import_identity: Optional[imports.SessionIdentity] = None
    """The game id this session runs as, set on every activate.

    Preflight sets it when the archive has imports; `resolve_activate_identity`
    sets it when it has none. The push route's identity checks read it.
    """

    def firmware_targets(self, source: "firmware.Source") -> list["firmware.Target"]:
        """Where this emulator looks for one firmware file RomM holds for the platform.

        Called on activate, after the working slot is restored and before
        launch, for each file RomM sends. `firmware.place` does the copying
        and checks every target stays under its root.

        Args:
            source: The firmware file.

        Returns:
            Every place the file should be copied to. The default is none, for
            an emulator that needs no firmware or has to be pointed at it in
            its own settings.
        """
        return []

    def import_spec(self) -> imports.ImportSpec:
        """What this emulator accepts as a declared import, on `self.platform`.

        Returns:
            The spec. The default accepts nothing, so every import member is
            refused with `kind_not_accepted` before `place_import` is called.
        """
        return imports.ImportSpec()

    def place_import(
        self, member: imports.ImportMember, spec: imports.ImportSpec, ctx: imports.ImportCtx
    ) -> Union[imports.Placement, imports.ImportRefusal]:
        """Place one member that passed hygiene and the kind gate.

        Must be pure: nothing is written, nothing is deleted, and the only
        reads allowed are `member.head()` and the rom through `ctx`.

        Args:
            member: The member.
            spec: This emulator's spec, as `import_spec` answered it.
            ctx: The launch context.

        Returns:
            Where the member lands, or why it cannot. The default refuses.
        """
        return imports.ImportRefusal("kind_not_accepted", member.name, "no imports")

    def validate_import_plan(
        self, plan: list[imports.Placement], ctx: imports.ImportCtx
    ) -> list[imports.ImportRefusal]:
        """Check the placements together, after the shared checks.

        Args:
            plan: Every placement.
            ctx: The launch context.

        Returns:
            Any refusals. The default has none.
        """
        return []

    def identity_source(self) -> Optional[imports.IdentitySource]:
        """Where this emulator's session identity comes from.

        Returns:
            The source, or None when the emulator checks no identity.
        """
        return None

    @property
    def link_roots(self) -> tuple[Path, ...]:
        """Directories a save subtree may be a symlink to although they lie outside `save_root`.

        The chain check and the write check refuse a path through a link that
        resolves outside the save root. An emulator whose data is split
        across two trees declares the second tree here, and a subtree link
        that resolves exactly to it is allowed.

        Returns:
            No roots by default.
        """
        return ()

    @property
    def restore_subtrees(self) -> tuple[str, ...]:
        """The subtrees an archive may restore into, read before the working slot is cleared.

        Returns:
            `save_subtrees` by default. An emulator whose `save_subtrees`
            depends on state the clear sets overrides this.
        """
        return self.save_subtrees

    def state_target(self, filename: str) -> Optional[Path]:
        """Where a pushed state called `filename` belongs.

        Validating the name against the emulator's own convention is what keeps
        a caller from dropping arbitrary files into the save tree. The slot in
        it is not part of that test: RomM holds the library, so a stored state
        carries whatever slot it was captured in and lands in this broker's own
        working slot regardless.

        Args:
            filename: The name the pushed state was stored under.

        Returns:
            The path to write it to, or None if the name is not one this
            emulator would write for the loaded game. The default accepts
            nothing.
        """
        return None

    def check_state_bytes(self, head: bytes) -> bool:
        """Tell whether a pushed state may be written for this session, going by its first bytes.

        The push route calls this once the whole body is in, before the state
        replaces the slot's. The base takes every state: only an emulator
        whose states open with the id of the game they belong to can tell.

        Args:
            head: Up to `STATE_HEAD_BYTES` bytes from the start of the pushed state.

        Returns:
            False when the state provably belongs to another game.
        """
        return True

    def wait_for_state(self, deadline: float, poll: float = 0.5) -> bool:
        """Block until the working slot holds a state file, or `deadline` passes.

        A resume state can turn up after launch: the state-file routes only
        answer while a session is up, so RomM pushes its pick once activate has
        returned and the game is already booting. Waiting for it here is what
        keeps a deferred resume load from firing on a slot that is still empty
        and reporting a fresh start.

        Args:
            deadline: A `time.monotonic()` value to give up at.
            poll: Seconds between checks of `state_path`.

        Returns:
            True if the slot holds a state file by the time this returns.
        """
        while time.monotonic() < deadline:
            if self.state_path() is not None:
                return True
            time.sleep(poll)
        return self.state_path() is not None

    def save_and_exit(self, slot: Optional[int]) -> dict[str, Any]:
        """Save state (best effort) and stop.

        Default: nothing to save. A `slot` of None is an exit that writes no
        state. The game's own save data is still flushed and shipped: not
        writing a state is the whole of "exit without saving", and discarding
        an in-game save the player made at a save point would be losing real
        progress.

        Args:
            slot: The slot to save into before stopping, or None to skip the
                state save.

        Returns:
            A dict with `{"state_saved", "state_slot", "state_file",
            "sram_flushed"}`: whether a state was written, the effective
            slot, the written file's `{"path", "size", "mtime"}`, and whether
            the game's own save data was confirmed flushed before exit
            (None where an implementation has no such confirmation to give).
            The default reports all four as None.
        """
        self.stop()
        return {
            "state_saved": None,
            "state_slot": None,
            "state_file": None,
            "sram_flushed": None,
        }

    def resolve_rom_file(self, path: Path) -> Optional[Path]:
        """File the emulator should boot for `path` (folder or file).

        Args:
            path: The ROM as RomM delivered it, either a single file or a folder
                holding the game's files.

        Returns:
            The file to hand to `launch`, or None if nothing bootable is there.

        Raises:
            NotImplementedError: Always; every subclass overrides this.
        """
        raise NotImplementedError

    def swap_disc(self, path: Path) -> bool:
        """Mount `path` in place of the running disc.

        Only called when `supports_disc_swap`.

        Args:
            path: The disc image to mount.

        Returns:
            True once the new disc is in the tray.

        Raises:
            NotImplementedError: When the emulator has no tray.
        """
        raise NotImplementedError

    def toggle_menu(self) -> bool:
        """Open the emulator's menu, or close it when it is already open.

        Only called when `supports_menu`.

        Returns:
            True once the toggle reached the emulator.

        Raises:
            NotImplementedError: When the emulator has no menu to reach.
        """
        raise NotImplementedError

    def request_settings_reset(self) -> None:
        """Ask for the emulator's core options to be reset to their defaults at the next launch.

        Only called when `supports_settings_reset`. A no-op on the base.

        Raises:
            OSError: When the subclass cannot record the request.
        """

    def settings_reset_pending(self) -> bool:
        """Report whether a reset asked for by `request_settings_reset` is still waiting for a launch.

        Returns:
            False on the base, which never has a reset to apply.
        """
        return False
