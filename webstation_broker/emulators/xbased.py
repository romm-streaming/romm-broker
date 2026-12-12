"""xbased launcher (original Xbox): a directory hard disk, synced as plain files.

xbased keeps the Xbox hard disk as a host directory rather than an image:
the E: drive is `<hdd>/Partition1`, with game saves under `UDATA/<title id>`
and downloaded content and title data under `TDATA/<title id>`, and the
console's EEPROM (which holds the HD key every console-locked save signature
depends on) at `<hdd>/eeprom.bin`. So the generic file dump and restore carry
the saves directly; there is no image to inject into or extract from.

How a session moves saves in and out:

- activate: `prepare_restore` stops any xbased still running, then empties all
  of `UDATA` and `TDATA` (every title, not just the launched one) and removes
  both EEPROM copies, so nothing from the last player survives into this one.
  The archive is then written into the emptied tree.
- EEPROM: the archive carries it as `console/eeprom.bin`, a broker-owned
  directory, because a save subtree has to be a directory. It is copied to
  `<hdd>/eeprom.bin` before launch and back after exit. A user with none gets
  xbased's first-run default, which the next dump ships.
- xemu archives: an archive dumped by the xemu launcher is rooted at
  `saves/UDATA/...`, so `saves` is a restore subtree (never dumped). When the
  manifest names xemu, or members land under `saves/UDATA` or `saves/TDATA`,
  the launch moves them into `Partition1` (`_adopt_xemu_layout`), and the exit
  restamps the whole save set so the first xbased archive is complete rather
  than a delta over an xemu base. Before the spawn those saves are re-signed
  for xbased (`xbox_resign`), with xemu's keys from the files its xemu.toml
  names; the activate response reports it as `xbox_resign`.
- imports: a declared import `UDATA/<title id>/...` or `TDATA/<title id>/...`
  is placed under `hdd/Partition1/`, the title folder in lower case as the
  console (and xbased's own importer) writes it.
- disc: `.iso`/`.xiso` (XISO), `.chd`, or an extracted folder holding
  `default.xbe`. Anything else is refused before xbased starts, because
  xbased answers a non-Xbox disc with a modal dialog that holds SIGTERM off.
- stop: xbased forks a native-core child, so the whole process group gets
  SIGTERM and then SIGKILL (the base `stop`). Any xbased process the broker
  does not own is reaped before every hook.

There are no save states in this version; a resume slot is logged and ignored.
"""

import functools
import logging
import os
import re
import shutil
import signal
import tempfile
import time
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, Optional, Union

from .. import imports, settings
from . import xbox_disc, xbox_resign, xemu
from .base import Emulator, _cmdline, _proc_pids, base_launch_env, disc_number

log = logging.getLogger(__name__)

XBASED_BIN = os.environ.get("XBASED_BIN", "/opt/xbased/AppRun")
"""The xbased executable to spawn (env `XBASED_BIN`, default `/opt/xbased/AppRun`)."""
XBASED_DATA_DIR = Path(os.environ.get("XBASED_DATA_DIR", "/config/.local/share/xbased"))
"""xbased's data directory, the save root (env `XBASED_DATA_DIR`)."""
XBASED_HDD_DIR = Path(os.environ.get("XBASED_HDD_DIR", str(XBASED_DATA_DIR / "hdd")))
"""The hard disk folder passed as `hdd=` (env `XBASED_HDD_DIR`, default `<data>/hdd`).

It has to sit inside `XBASED_DATA_DIR`: the save subtrees are named relative
to the data directory, so a hard disk elsewhere would be dumped and restored
nowhere. `Xbased.__init__` falls back to `<data>/hdd` (logged) when it does not.
"""
XBASED_CONFIG = Path(os.environ.get("XBASED_CONFIG", str(XBASED_DATA_DIR / "xbased.ini")))
"""The settings file passed as `-c` and pinned before each launch (env `XBASED_CONFIG`)."""
XBASED_LOG_PATH = Path(os.environ.get("XBASED_LOG_PATH", "/config/xbased.log"))
"""Where xbased's stdout and stderr are captured (env `XBASED_LOG_PATH`)."""
XBASED_STRAY_TERM_WAIT = float(os.environ.get("XBASED_STRAY_TERM_WAIT", "5"))
"""Grace a stray xbased gets to exit before SIGKILL (env `XBASED_STRAY_TERM_WAIT`, default 5)."""
XBASED_STRAY_KILL_WAIT = 2.0
"""Seconds the reaper waits for a SIGKILLed stray to be gone before the hooks touch the disk."""

SAVE_FORMAT = "xbased-1"
"""The `save_format` this launcher stamps into every archive manifest."""

CONSOLE_SUBTREE = "console"
"""The broker-owned directory carrying the user's EEPROM in the archive."""
XEMU_STAGING_SUBTREE = "saves"
"""Where an xemu archive's members land (xemu archives are rooted at `saves/UDATA/...`)."""
EEPROM_NAME = "eeprom.bin"
"""The EEPROM file name, both in the hard disk folder and under `console/`."""

INI_PINS: tuple[tuple[str, str], ...] = (("update.check", "0"), ("fullscreen", "1"))
"""xbased.ini keys forced before every launch.

`update.check=0` stops the GitHub release lookup (and the update prompt a
streamed session cannot answer); `fullscreen=1` matches the command line.
"""

ROM_EXTENSIONS = (".iso", ".xiso", ".chd")
"""Bootable disc image formats, best first. An extracted folder is bootable too."""
_ROM_SEARCH_GLOBS = ("*", "*/*")
"""Glob patterns a ROM folder is searched with, one level of wrapper folder deep."""

FATX_NAME_LIMIT = 42
"""The longest file or folder name FATX stores, in bytes; the guest still sees FATX."""
_EXPECTED = "UDATA/<title id>/<tail>, or TDATA/<title id>/<tail>"
"""The shape an import member is asked to take, for refusals."""
_TOP_LEVEL = re.compile(r"[UT]DATA", re.ASCII | re.IGNORECASE)
"""The save partition's two top folders, in either case."""
_TID_LEVEL = re.compile(r"[0-9A-Fa-f]{8}", re.ASCII)
"""A title id, as a folder name."""


_SHARED_BIN_DIRS = frozenset({
    "/", "/bin", "/sbin", "/usr/bin", "/usr/sbin", "/usr/local/bin", "/usr/local/sbin", "/opt",
})
"""System directories that hold far more than xbased; never matched by prefix."""


def _is_shared_dir(path: str) -> bool:
    """Whether `path` is one of `_SHARED_BIN_DIRS`, or resolves to one.

    Args:
        path: An absolute directory, without a trailing slash.

    Returns:
        True for a shared system directory such as `/usr/bin`.
    """
    shared = _SHARED_BIN_DIRS | {os.path.realpath(d) for d in _SHARED_BIN_DIRS}
    return (path or "/") in shared


@functools.lru_cache(maxsize=None)
def _warn_shared_install(binary: str, parent: str) -> None:
    """Log, once per setting, that the prefix rule is off for a shared directory.

    Args:
        binary: The configured `XBASED_BIN`.
        parent: The shared directory it resolves into.
    """
    log.warning(
        "XBASED_BIN %s resolves into the shared directory %s; stray xbased processes are "
        "matched on the exact binary only, never by install directory", binary, parent,
    )


def _install_dir() -> Optional[str]:
    """The directory xbased is installed in, the one its processes run from.

    Derived from the real path of `XBASED_BIN`, so a `/usr/bin/xbased`
    symlink into `/opt/xbased/AppRun` gives `/opt/xbased/`.

    Returns:
        That directory with a trailing slash, so a sibling such as
        `/opt/xbased-old` does not match. None when the binary is a bare name
        or resolves into a shared system directory (`_SHARED_BIN_DIRS`, logged
        once): a prefix like `/usr/bin/` would match every process in the
        container.
    """
    if not os.path.isabs(XBASED_BIN):
        return None
    parent = os.path.dirname(os.path.realpath(XBASED_BIN)).rstrip("/")
    if not parent or _is_shared_dir(parent):
        _warn_shared_install(XBASED_BIN, parent or "/")
        return None
    return parent + "/"


def _exe(pid: int) -> Optional[str]:
    """The resolved executable of a process, from `/proc/<pid>/exe`.

    Args:
        pid: The process.

    Returns:
        The real path, or None when it cannot be read (gone, or not ours).
    """
    try:
        return os.path.realpath(os.readlink(f"/proc/{pid}/exe"))
    except OSError:
        return None


_SHELLS = frozenset({"sh", "dash", "bash"})
"""Interpreters the AppRun wrapper script runs under before it execs xbased."""


def _is_xbased(pid: int) -> bool:
    """Whether a pid is running xbased: the AppRun wrapper or its native core.

    Matched on the executable (`/proc/<pid>/exe` or `argv[0]`), never on an
    arbitrary argument, so an editor or a log tail that merely names the
    install directory is left alone. The one exception is the AppRun script
    itself, which for a moment runs as `sh /opt/xbased/AppRun ...` before it
    execs the real binary.

    Args:
        pid: The process to check.

    Returns:
        True when argv[0] is `XBASED_BIN`, the process is a shell running
        `XBASED_BIN` as its script, or the real path of its executable or of
        an absolute argv[0] lies under `_install_dir()`.
    """
    cmd = _cmdline(pid)
    if not cmd:
        return False
    if cmd[0] == XBASED_BIN:
        return True
    if len(cmd) > 1 and os.path.basename(cmd[0]) in _SHELLS and (
        cmd[1] == XBASED_BIN
        or (os.path.isabs(cmd[1]) and os.path.realpath(cmd[1]) == os.path.realpath(XBASED_BIN))
    ):
        return True
    install = _install_dir()
    if install is None:
        return False
    candidates = [_exe(pid)]
    if os.path.isabs(cmd[0]):
        candidates.append(os.path.realpath(cmd[0]))
    return any(c is not None and c.startswith(install) for c in candidates)


def _process_group(pid: int) -> Optional[int]:
    """The process group a live, non-zombie pid belongs to, read from `/proc`.

    Args:
        pid: The process.

    Returns:
        The group id, or None when the process is gone, a zombie, or unreadable.
    """
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
    except OSError:
        return None
    # The command name sits in parentheses and may itself hold spaces or ")".
    fields = raw[raw.rfind(")") + 2:].split()
    if len(fields) < 3 or fields[0] in ("Z", "X"):
        return None
    try:
        return int(fields[2])
    except ValueError:
        return None


def group_members(pgid: int) -> list[int]:
    """Every live process in group `pgid`, this broker excluded.

    Args:
        pgid: The process group, which for a spawned emulator is its leader's pid.

    Returns:
        The pids, empty once the group has gone.
    """
    own = os.getpid()
    return [pid for pid in _proc_pids() if pid != own and _process_group(pid) == pgid]


def _await_group_gone(pgid: int, timeout: float) -> bool:
    """Wait for a process group to empty.

    Args:
        pgid: The group.
        timeout: Seconds to wait.

    Returns:
        True once no live process is left in it.
    """
    deadline = time.monotonic() + timeout
    while group_members(pgid):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    return True


def _stray_xbased_pids(exclude: Iterable[int] = ()) -> list[int]:
    """The pids running xbased right now that the broker does not own.

    Args:
        exclude: Pids to leave alone, such as the running session's group.

    Returns:
        The matching pids, this process and `exclude` left out.
    """
    skip = {os.getpid(), *exclude}
    return [pid for pid in _proc_pids() if pid not in skip and _is_xbased(pid)]


def _start_time(pid: int) -> Optional[int]:
    """The kernel start time of a live process, from `/proc/<pid>/stat` field 22.

    A pid and its start time together name one process: a pid the kernel
    hands out again belongs to a process with a later start time.

    Args:
        pid: The process.

    Returns:
        The start time in clock ticks since boot, or None when the process is
        gone, a zombie, or unreadable.
    """
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
    except OSError:
        return None
    fields = raw[raw.rfind(")") + 2:].split()
    if len(fields) < 20 or fields[0] in ("Z", "X"):
        return None
    try:
        return int(fields[19])
    except ValueError:
        return None


def _same_stray(pid: int, started: int) -> bool:
    """Whether `pid` is still the xbased process that was matched at `started`.

    Args:
        pid: The process.
        started: Its start time when it was matched.

    Returns:
        False once it has exited, or the pid now names another process.
    """
    return _start_time(pid) == started and _is_xbased(pid)


def _signal_stray(pid: int, started: int, sig: signal.Signals) -> None:
    """Signal a matched stray, re-confirming its identity right before the kill.

    Args:
        pid: The process.
        started: Its start time when it was matched.
        sig: The signal.
    """
    if not _same_stray(pid, started):
        return
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        return
    except OSError as exc:
        log.warning("could not send %s to stray xbased pid %d: %s", sig.name, pid, exc)


def _await_strays(targets: list[tuple[int, int]], timeout: float) -> list[tuple[int, int]]:
    """Wait for matched strays to leave.

    Args:
        targets: `(pid, start time)` pairs.
        timeout: Seconds to wait.

    Returns:
        The pairs still running when the time ran out.
    """
    deadline = time.monotonic() + timeout
    left = [t for t in targets if _same_stray(*t)]
    while left and time.monotonic() < deadline:
        time.sleep(0.1)
        left = [t for t in left if _same_stray(*t)]
    return left


def _reap_strays(exclude: Iterable[int] = ()) -> None:
    """Stop any xbased the broker does not own, SIGTERM first.

    An orphan keeps the hard disk folder open and writes saves into it while
    the hooks around it clear, restore or dump that same folder. SIGTERM gives
    xbased its clean exit; SIGKILL follows after `XBASED_STRAY_TERM_WAIT`.
    Each stray is recorded with its start time when matched and re-checked
    right before every signal, so a pid the kernel reuses during the grace
    window is never signalled.

    Args:
        exclude: Pids to leave alone.
    """
    targets = []
    for pid in _stray_xbased_pids(exclude):
        started = _start_time(pid)
        if started is not None:
            targets.append((pid, started))
    if not targets:
        return
    log.warning("stray xbased process(es) %s hold the hard disk; asking them to exit",
                ", ".join(str(pid) for pid, _started in targets))
    for pid, started in targets:
        _signal_stray(pid, started, signal.SIGTERM)
    left = _await_strays(targets, XBASED_STRAY_TERM_WAIT)
    if not left:
        log.info("stray xbased process(es) exited on SIGTERM")
        return
    for pid, started in left:
        log.warning("stray xbased pid %d ignored SIGTERM for %.0fs; killing it",
                    pid, XBASED_STRAY_TERM_WAIT)
        _signal_stray(pid, started, signal.SIGKILL)
    # The hard disk folder is touched right after this returns, and a kill
    # only queues the exit.
    for pid, _started in _await_strays(left, XBASED_STRAY_KILL_WAIT):
        log.error("stray xbased pid %d still running after SIGKILL", pid)


def _pin_ini_text(text: str, pins: Iterable[tuple[str, str]]) -> str:
    """Set each `key=value` in xbased.ini text, in place, appending a missing one.

    xbased.ini is one `name=value` (or lone `name`) per line, the same lines
    its command line takes. A key already present is rewritten where it
    stands, a duplicate later line included, so the user's other settings and
    their order are kept.

    Args:
        text: The current file content, possibly empty.
        pins: `(key, value)` pairs to force.

    Returns:
        The updated text, ending in a newline.
    """
    lines = text.splitlines()
    for key, value in pins:
        line = f"{key}={value}"
        key_re = re.compile(rf"^\s*{re.escape(key)}\s*(=.*)?$")
        hits = [i for i, existing in enumerate(lines) if key_re.match(existing)]
        if not hits:
            lines.append(line)
            continue
        for i in hits:
            lines[i] = line
    return "\n".join(lines) + "\n"


def _pin_ini(path: Path) -> None:
    """Force `INI_PINS` into xbased.ini, creating the file when it is missing.

    Written through a sibling temp file and swapped in, so a failed write
    never leaves the user's settings half written.

    Args:
        path: The xbased.ini the launch passes as `-c`.

    Raises:
        OSError: When the file cannot be read or written. The launch fails
            rather than starting xbased with its update check on.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    updated = _pin_ini_text(text, INI_PINS)
    if updated == text:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        mode = 0o644
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(updated)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError as cleanup_exc:
            log.debug("could not remove %s: %s", tmp, cleanup_exc)
        raise
    log.info("pinned %s in %s", ", ".join(f"{k}={v}" for k, v in INI_PINS), path)


def _launch_env() -> dict[str, str]:
    """The environment xbased is spawned with.

    Returns:
        The base launch environment without `APPIMAGE`: xbased's updater only
        runs when it believes it was started from an AppImage it can replace.
    """
    env = base_launch_env()
    env.pop("APPIMAGE", None)
    return env


def _empty_dir(root: Path) -> int:
    """Remove everything under `root`, keeping the directory itself.

    Args:
        root: The directory to empty.

    Returns:
        The number of top-level entries removed. Failures are logged and
        stepped over.
    """
    try:
        if not root.is_dir():
            return 0
        entries = list(root.iterdir())
    except OSError as exc:
        log.warning("xbased: could not list %s to clear it: %s", root, exc)
        return 0
    removed = 0
    for entry in entries:
        try:
            if entry.is_symlink() or not entry.is_dir():
                entry.unlink()
            else:
                shutil.rmtree(entry)
        except OSError as exc:
            log.warning("xbased: could not clear stale save data %s: %s", entry, exc)
            continue
        removed += 1
    return removed


def _unlink(path: Path) -> None:
    """Remove a file if it is there, logging a failure.

    Args:
        path: The file.
    """
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        log.warning("xbased: could not remove %s: %s", path, exc)


def _copy_file(src: Path, dst: Path) -> bool:
    """Copy one file's bytes, replacing `dst`, with a fresh mtime.

    Args:
        src: The file to copy.
        dst: Where it goes; its parent is created.

    Returns:
        True once the copy landed, False (logged) when it did not.
    """
    tmp = dst.with_name(f".{dst.name}.tmp")
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, tmp)
        os.replace(tmp, dst)
    except OSError as exc:
        log.error("xbased: could not copy %s to %s: %s", src, dst, exc)
        # A leftover under `console/` would otherwise ride the next dump.
        _unlink(tmp)
        return False
    return True


def _restamp_tree(root: Path, when: float) -> int:
    """Set every file under `root` to `when`, so the delta dump ships it.

    Args:
        root: The directory to walk.
        when: The mtime and atime to write.

    Returns:
        The number of files restamped. Failures are logged and stepped over.
    """
    try:
        files = [p for p in root.rglob("*") if p.is_file() and not p.is_symlink()] if root.is_dir() else []
    except OSError as exc:
        log.warning("xbased: could not walk %s to restamp it: %s", root, exc)
        return 0
    stamped = 0
    for p in files:
        try:
            os.utime(p, (when, when))
        except OSError as exc:
            log.warning("xbased: could not restamp %s, it may be left out of the dump: %s", p, exc)
            continue
        stamped += 1
    return stamped


def _find_child_dir(parent: Path, name: str) -> Optional[Path]:
    """`parent`'s child directory called `name`, whatever its case.

    Args:
        parent: The directory to look in.
        name: The child's name, compared case-insensitively.

    Returns:
        The child, or None when there is none or `parent` cannot be listed.
    """
    wanted = name.lower()
    try:
        for entry in parent.iterdir():
            if entry.name.lower() == wanted and entry.is_dir() and not entry.is_symlink():
                return entry
    except OSError as exc:
        log.debug("could not list %s: %s", parent, exc)
    return None


def _has_files(root: Path) -> bool:
    """Whether a directory tree holds at least one regular file.

    Args:
        root: The tree to check.

    Returns:
        True when any file is found under it.
    """
    try:
        return root.is_dir() and any(p.is_file() for p in root.rglob("*"))
    except OSError as exc:
        log.warning("xbased: could not walk %s: %s", root, exc)
        return False


def _merge_tree(src: Path, dst: Path) -> int:
    """Move every file under `src` to the same relative path under `dst`.

    Args:
        src: The tree to move from.
        dst: The tree to move into; existing files at the same path are replaced.

    Returns:
        The number of files moved. Failures are logged and stepped over.
    """
    moved = 0
    try:
        files = sorted(p for p in src.rglob("*") if p.is_file() and not p.is_symlink())
    except OSError as exc:
        log.error("xbased: could not walk %s to move it: %s", src, exc)
        return 0
    for p in files:
        target = dst / p.relative_to(src)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(p, target)
        except OSError as exc:
            log.error("xbased: could not move %s into %s: %s", p, target, exc)
            continue
        moved += 1
    return moved


def _case_variants(parent: Path, name: str) -> list[Path]:
    """`parent`'s child directories spelled like `name` but in another case.

    Args:
        parent: The directory to look in.
        name: The wanted spelling.

    Returns:
        The other spellings found, `name` itself left out.
    """
    try:
        return sorted(
            entry for entry in parent.iterdir()
            if entry.name != name and entry.name.lower() == name.lower()
            and entry.is_dir() and not entry.is_symlink()
        )
    except OSError:
        return []


def _merge_titles(src: Path, dst: Path) -> int:
    """Move a `UDATA` or `TDATA` tree into `dst`, lower-casing title folders.

    A top-level folder named by 8 hex digits is a title id and lands as
    `dst/<tid lower case>/`, merged with any other spelling already there;
    on a clash the archive's copy wins. Other entries keep their names.

    Args:
        src: The tree to move from, such as `saves/UDATA`.
        dst: The tree to move into, such as `hdd/Partition1/UDATA`.

    Returns:
        The number of files moved. Failures are logged and stepped over.
    """
    try:
        entries = sorted(src.iterdir())
    except OSError as exc:
        log.error("xbased: could not list %s to move it: %s", src, exc)
        return 0
    moved = 0
    for entry in entries:
        if entry.is_symlink():
            continue
        if entry.is_dir() and _TID_LEVEL.fullmatch(entry.name):
            target = dst / entry.name.lower()
            for other in _case_variants(dst, target.name):
                _merge_tree(other, target)
                _empty_dir(other)
                try:
                    other.rmdir()
                except OSError as exc:
                    log.warning("xbased: could not remove %s after merging it: %s", other, exc)
            moved += _merge_tree(entry, target)
        elif entry.is_dir():
            moved += _merge_tree(entry, dst / entry.name)
        elif entry.is_file():
            try:
                dst.mkdir(parents=True, exist_ok=True)
                os.replace(entry, dst / entry.name)
            except OSError as exc:
                log.error("xbased: could not move %s into %s: %s", entry, dst, exc)
                continue
            moved += 1
    return moved


def _pick_rom(candidates: Iterable[Path], base: Path) -> Optional[Path]:
    """Pick the best bootable disc among `candidates`.

    A file qualifies with a `ROM_EXTENSIONS` suffix and an Xbox disc header; a
    directory qualifies when it holds `default.xbe`. Hidden entries and
    anything resolving outside the ROM library root are skipped. Ranking
    prefers disc 1, then the `ROM_EXTENSIONS` order (a folder last), then the
    shallowest path, then the lowercased name.

    Args:
        candidates: Paths found under `base` by the search globs.
        base: The directory the candidates were searched from.

    Returns:
        The resolved path of the best candidate, or None when nothing qualifies.
    """
    ranked = []
    rom_root = settings.rom_root()
    for p in candidates:
        if p.name.startswith("."):
            continue
        try:
            rel = p.relative_to(base)
            real = p.resolve()
            if p.is_dir():
                if not xbox_disc.is_xbox_folder(p):
                    continue
                order = len(ROM_EXTENSIONS)
            elif p.is_file() and p.suffix.lower() in ROM_EXTENSIONS:
                if not xbox_disc.is_xbox_disc(p):
                    log.warning("xbased: skipping %s, it is not an Xbox disc", p)
                    continue
                order = ROM_EXTENSIONS.index(p.suffix.lower())
            else:
                continue
        except (OSError, ValueError) as exc:
            log.debug("xbased: skipping candidate %s: %s", p, exc)
            continue
        if not real.is_relative_to(rom_root):
            log.warning("xbased: skipping %s, it resolves outside %s", p, rom_root)
            continue
        ranked.append((disc_number(rel), order, len(rel.parts), p.name.lower(), real))
    if not ranked:
        return None
    return min(ranked)[4]


def _rom_title_id(rom_path: Path) -> Optional[str]:
    """The disc's title id, for the session identity; None for a CHD.

    Args:
        rom_path: The boot target: an XISO, a CHD or an extracted folder.

    Returns:
        The title id, or None when it cannot be read before launch.
    """
    try:
        if rom_path.is_file() and xbox_disc.is_chd(rom_path):
            return None
    except OSError:
        return None
    return xbox_disc.disc_title_id(rom_path)


_refuse = functools.partial(imports.refuse, expected=_EXPECTED)
"""Refuse a member, naming this emulator's accepted shapes (see `imports.refuse`)."""


def _place_save(
    member: imports.ImportMember,
    session: imports.SessionIdentity,
    *,
    subtrees: tuple[str, str],
    max_component_bytes: int,
) -> Union[imports.Placement, imports.ImportRefusal]:
    """File a save under the session's title in the hard disk's Partition1.

    RomM's id is enough when the disc gives none (a CHD): the clear and the
    dump cover every title on the disk.

    Args:
        member: The member.
        session: The session's identity.
        subtrees: The UDATA and TDATA subtrees, relative to the save root.
        max_component_bytes: The longest name FATX stores.

    Returns:
        The placement, or a refusal.
    """
    found = imports.match_anchored(member.parts, wrappers=((),), levels=(_TOP_LEVEL, _TID_LEVEL))
    if found is None:
        return _refuse(member, "unrecognised_layout", "not a file under UDATA or TDATA and a title id")
    top, title = found.ids
    refusal = imports.check_member_identity(
        member,
        imports.NORMALISERS["hex8"](title),
        session,
        family="hex8",
        policy="required",
        expected=_EXPECTED,
    )
    if refusal is not None:
        return refusal
    subtree = subtrees[0] if top.upper() == "UDATA" else subtrees[1]
    dest = imports.build_dest(
        subtree,
        (title.lower(),),
        found.tail,
        member=member,
        expected=_EXPECTED,
        max_component_bytes=max_component_bytes,
    )
    if isinstance(dest, imports.ImportRefusal):
        return dest
    return imports.Placement(member, dest)


class Xbased(Emulator):
    """Original Xbox via xbased, with saves on a directory hard disk.

    xbased has no control channel the broker uses, so the session is command
    line in and a process-group SIGTERM out, escalating to SIGKILL after
    `term_timeout`. Its settings file is pinned before each launch so the
    update check stays off.

    Attributes:
        name: Provider key, `xbased`.
        display_name: Human-readable name.
        rom_extensions: Bootable disc image formats; an extracted folder also boots.
        log_path: The emulator log file.
        term_timeout: SIGTERM grace before SIGKILL (env `XBASED_STOP_WAIT`, default 10).
        save_root: The xbased data directory.
        save_subtrees: UDATA, TDATA and the broker-owned `console/` EEPROM directory.
        clears_stale_saves: True; `prepare_restore` empties every save subtree.
        data_dir: The data directory, the save root.
        hdd_dir: The hard disk folder passed as `hdd=`.
        config_path: The settings file passed as `-c`.
    """

    name = "xbased"
    display_name = "xbased"
    rom_extensions = ROM_EXTENSIONS
    log_path = XBASED_LOG_PATH
    clears_stale_saves = True
    supports_states = False
    term_timeout = float(os.environ.get("XBASED_STOP_WAIT", "10"))
    """SIGTERM grace before SIGKILL (env `XBASED_STOP_WAIT`, default 10).

    xbased exits in about 0.1 s on a group SIGTERM; the grace only matters when
    a modal dialog holds the signal off, which SIGKILL then ends.
    """

    def __init__(self) -> None:
        """Resolve the data, hard disk and config paths for this session."""
        super().__init__()
        self.data_dir = Path(os.path.normpath(XBASED_DATA_DIR))
        # Normalised first: `is_relative_to` is lexical and would pass `<data>/../x`.
        hdd = Path(os.path.normpath(XBASED_HDD_DIR))
        if not hdd.is_absolute() or not hdd.is_relative_to(self.data_dir) or hdd == self.data_dir:
            log.error("XBASED_HDD_DIR %s is not inside XBASED_DATA_DIR %s; using %s",
                      hdd, self.data_dir, self.data_dir / "hdd")
            hdd = self.data_dir / "hdd"
        self.hdd_dir = hdd
        self.config_path = XBASED_CONFIG
        self.save_root = self.data_dir
        rel_hdd = self.hdd_dir.relative_to(self.data_dir).as_posix()
        self._udata_subtree = f"{rel_hdd}/Partition1/UDATA"
        self._tdata_subtree = f"{rel_hdd}/Partition1/TDATA"
        self.save_subtrees = (self._udata_subtree, self._tdata_subtree, CONSOLE_SUBTREE)
        self._xemu_archive = False
        """Whether the restored archive's manifest names xemu (`adopt_archive_identity`)."""
        self._restamp_on_exit = False
        """Whether this session restored an xemu archive, so the exit ships the whole set."""
        self._forced_exit = False
        """Whether xbased had to be killed rather than exiting on SIGTERM."""
        self._title_id: Optional[str] = None
        """The disc's title id, when it could be read before launch."""
        self._resign_report: Optional[xbox_resign.ResignReport] = None
        """What the re-sign of an adopted xemu archive did, for the activate response."""

    @property
    def partition1(self) -> Path:
        """The E: drive folder, `<hdd>/Partition1`."""
        return self.hdd_dir / "Partition1"

    @property
    def staging_dir(self) -> Path:
        """Where an xemu archive's members land before `_adopt_xemu_layout` moves them."""
        return self.data_dir / XEMU_STAGING_SUBTREE

    @property
    def restore_subtrees(self) -> tuple[str, ...]:
        """What an archive may restore into: the save subtrees plus the xemu landing dir.

        Returns:
            `save_subtrees` and `saves`.
        """
        return (*self.save_subtrees, XEMU_STAGING_SUBTREE)

    def _own_pids(self) -> list[int]:
        """The pid of the process this session spawned, when it still runs.

        Returns:
            The pid, or nothing.
        """
        proc = self._proc
        return [proc.pid] if proc is not None and proc.poll() is None else []

    def stop(self) -> None:
        """Stop xbased's whole process group, SIGKILL for whatever outlives SIGTERM.

        The base stop signals the group but waits on the parent alone. xbased
        forks a native-core child, and when the parent exits on SIGTERM while
        the child does not (a modal dialog holds it), the child would be left
        running with the hard disk open. So once the parent is gone the group
        is checked too: anything still in it gets the rest of `term_timeout`,
        then SIGKILL. A parent that already exited on its own (a crash, or the
        player quitting) gets the same group check, with SIGTERM sent first.
        """
        proc = self._proc
        if proc is None:
            super().stop()
            return
        pgid = proc.pid  # _spawn starts a new session, so the group is the leader's pid.
        started = time.monotonic()
        if proc.poll() is not None:
            super().stop()
            if not group_members(pgid):
                return
            try:
                os.killpg(pgid, signal.SIGTERM)
            except ProcessLookupError:
                return
            except PermissionError as exc:
                log.error("xbased: not allowed to SIGTERM group %d: %s", pgid, exc)
                return
        else:
            super().stop()
            if proc.poll() is None or proc.returncode == -signal.SIGKILL:
                log.warning("xbased (pid %d) did not exit on SIGTERM and was killed", proc.pid)
                self._forced_exit = True
        remaining = max(self.term_timeout - (time.monotonic() - started), 0.0)
        if _await_group_gone(pgid, remaining):
            return
        survivors = group_members(pgid)
        log.warning("xbased: %s still in group %d after SIGTERM; killing the group",
                    ", ".join(str(pid) for pid in survivors), pgid)
        self._forced_exit = True
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            return
        except PermissionError as exc:
            log.error("xbased: not allowed to SIGKILL group %d: %s", pgid, exc)
            return
        if not _await_group_gone(pgid, self.kill_timeout):
            log.error("xbased: group %d still has %s after SIGKILL", pgid,
                      ", ".join(str(pid) for pid in group_members(pgid)))

    def core_identity(self) -> dict[str, Any]:
        """Mark every archive this launcher dumps as xbased format.

        Returns:
            `{"save_format": "xbased-1"}`, which goes into the manifest.
        """
        return {"save_format": SAVE_FORMAT}

    def adopt_archive_identity(self, identity: Optional[Mapping[str, Any]]) -> None:
        """Note whether the archive about to be restored was dumped by xemu.

        Args:
            identity: The restored archive's manifest `session`, or None.
        """
        self._xemu_archive = bool(identity) and identity.get("emulator") == "xemu"
        if self._xemu_archive:
            log.info("xbased: restoring an xemu-format save archive")

    def resolve_rom_file(self, path: Path) -> Optional[Path]:
        """The disc to boot for `path`, refusing anything that is not an Xbox disc.

        Args:
            path: A disc image, an extracted game folder, or a folder holding
                either, searched one wrapper folder deep.

        Returns:
            The disc image or game folder to boot, or None when `path` holds
            nothing xbased can boot. A file with the wrong header is None too,
            so xbased never starts on it and raises its blocking dialog.
        """
        rom_root = settings.rom_root()
        try:
            if not path.resolve().is_relative_to(rom_root):
                log.warning("xbased: refusing %s, it resolves outside %s", path, rom_root)
                return None
            if path.is_file():
                if not xbox_disc.is_xbox_disc(path):
                    log.warning("xbased: refusing %s, it is not an Xbox disc", path)
                    return None
                return path
            if not path.is_dir():
                return None
            if xbox_disc.is_xbox_folder(path):
                return path
        except OSError as exc:
            log.warning("xbased: could not inspect %s (%s)", path, exc)
            return None
        candidates: list[Path] = []
        for pattern in _ROM_SEARCH_GLOBS:
            try:
                candidates.extend(path.glob(pattern))
            except OSError as exc:
                log.warning("xbased: search of %s for %s failed: %s", path, pattern, exc)
        picked = _pick_rom(candidates, path)
        if picked is None:
            log.warning("xbased: no Xbox disc under %s", path)
        return picked

    def prepare_restore(self) -> None:
        """Empty the hard disk's save areas and both EEPROM copies before the restore.

        Every title goes, not just the one launching: the dump ships whatever
        UDATA and TDATA hold, so anything left would reach this player's
        archive. The xemu landing dir is emptied too, so only this archive's
        members are adopted at launch.
        """
        self.stop()
        _reap_strays()
        cleared = 0
        for subtree in (self._udata_subtree, self._tdata_subtree, CONSOLE_SUBTREE, XEMU_STAGING_SUBTREE):
            cleared += _empty_dir(self.data_dir / subtree)
        _unlink(self.hdd_dir / EEPROM_NAME)
        self._restamp_on_exit = False
        self._forced_exit = False
        self._resign_report = None
        if cleared:
            log.info("xbased: cleared %d stale save entries before the restore", cleared)

    def _adopt_xemu_layout(self) -> int:
        """Move an xemu archive's `saves/UDATA` and `saves/TDATA` into Partition1.

        xemu archives are rooted at `saves/`; xbased reads the same trees from
        `<hdd>/Partition1/`. Title folders are lower-cased on the way, as
        imports and xbased's own importer write them. The landing dir is
        emptied afterwards.

        Returns:
            The number of files moved.

        Raises:
            OSError: When a file could not be moved. The launch fails, so no
                dump replaces the archive in RomM with a partial one.
        """
        moved = 0
        for top, subtree in (("UDATA", self._udata_subtree), ("TDATA", self._tdata_subtree)):
            src = _find_child_dir(self.staging_dir, top)
            if src is not None:
                moved += _merge_titles(src, self.data_dir / subtree)
                if _has_files(src):
                    raise OSError(f"could not move every xemu save out of {src}")
        _empty_dir(self.staging_dir)
        log.info("xbased: moved %d file(s) of an xemu archive into %s", moved, self.partition1)
        return moved

    def _xemu_layout_restored(self) -> bool:
        """Whether this activate restored an xemu-format archive.

        Returns:
            True when the manifest named xemu, or when members landed under
            `saves/UDATA` or `saves/TDATA` (an archive with no manifest).
        """
        if self._xemu_archive:
            return True
        return any(
            (found := _find_child_dir(self.staging_dir, top)) is not None and _has_files(found)
            for top in ("UDATA", "TDATA")
        )

    def _prepare_hdd(self) -> None:
        """Create the save folders and put the user's EEPROM in the hard disk.

        Raises:
            OSError: When the save folders cannot be created, or the archived
                EEPROM cannot be copied in. Booting on xbased's default EEPROM
                would ship it over the player's own and orphan their saves.
        """
        for subtree in (self._udata_subtree, self._tdata_subtree, CONSOLE_SUBTREE):
            (self.data_dir / subtree).mkdir(parents=True, exist_ok=True)
        user_eeprom = self.data_dir / CONSOLE_SUBTREE / EEPROM_NAME
        if user_eeprom.is_file():
            if not _copy_file(user_eeprom, self.hdd_dir / EEPROM_NAME):
                raise OSError(f"could not restore the console EEPROM into {self.hdd_dir}")
            log.info("xbased: restored the console EEPROM into %s", self.hdd_dir)
        else:
            log.info("xbased: no console EEPROM in the archive; xbased creates its default")

    def launch(self, rom_path: Path, resume_slot: Optional[int]) -> None:
        """Lay the restored saves out, pin the settings and boot the disc fullscreen.

        Args:
            rom_path: The disc image or game folder to boot.
            resume_slot: Ignored with a log line; there are no save states.

        Raises:
            OSError: When the save folders or the settings file cannot be
                written, so nothing is spawned.
        """
        self.stop()
        _reap_strays()
        self._resign_report = None
        xemu_restore = self._xemu_layout_restored()
        if xemu_restore:
            self._adopt_xemu_layout()
            self._restamp_on_exit = True
        else:
            _empty_dir(self.staging_dir)
        self._prepare_hdd()
        if xemu_restore:
            # After `_prepare_hdd`: the new console signatures take the HD key
            # of the EEPROM this session boots with.
            self._resign_report = xbox_resign.resign_xemu_saves(
                self.partition1, rom_path, self.hdd_dir, xemu.XEMU_TOML
            )
        _pin_ini(self.config_path)
        self._title_id = _rom_title_id(rom_path)
        if self._title_id:
            log.info("xbased: disc title id %s", self._title_id)
        if resume_slot is not None:
            log.info("xbased has no save states; resume_slot %s ignored, booting fresh", resume_slot)
        self._forced_exit = False
        cmd = [
            XBASED_BIN,
            "-c",
            str(self.config_path),
            f"hdd={self.hdd_dir}",
            "fullscreen=1",
            str(rom_path),
        ]
        log.info("launching xbased (rom=%s, hdd=%s)", rom_path, self.hdd_dir)
        self._spawn(cmd, _launch_env())

    def activate_report(self) -> dict[str, Any]:
        """Report the re-sign of an adopted xemu archive in the activate response.

        Returns:
            `{"xbox_resign": {files, resigned, unverified, no_key,
            skipped_reason}}` after an xemu restore, else nothing.
        """
        if self._resign_report is None:
            return {}
        return {"xbox_resign": self._resign_report.as_dict()}

    def save_and_exit(self, slot: Optional[int]) -> dict[str, Any]:
        """Stop xbased, copy the EEPROM back for the dump, and restamp after an xemu restore.

        Args:
            slot: Ignored; there are no save states.

        Returns:
            The state fields all None (`state_saved`, `state_slot`,
            `state_file`), plus `title_id`, `forced_exit`, `xemu_restore`
            (whether this session adopted an xemu archive), `restamped`
            (files restamped so the dump ships them), `eeprom_saved` (None
            when xbased left no EEPROM, else whether it was copied back) and
            `sram_flushed` (False when the EEPROM copy-back failed, so the exit
            reports the upload as possibly stale; None otherwise).
        """
        self.stop()
        _reap_strays(self._own_pids())
        hdd_eeprom = self.hdd_dir / EEPROM_NAME
        eeprom_saved: Optional[bool] = None
        if hdd_eeprom.is_file():
            eeprom_saved = _copy_file(hdd_eeprom, self.data_dir / CONSOLE_SUBTREE / EEPROM_NAME)
        else:
            log.warning("xbased: no %s after exit; the archive carries no console EEPROM", hdd_eeprom)
        restamped = 0
        if self._restamp_on_exit:
            now = time.time()
            for subtree in self.save_subtrees:
                restamped += _restamp_tree(self.data_dir / subtree, now)
            log.info("xbased: restamped %d file(s) so the first xbased archive is whole", restamped)
        return {
            "state_saved": None,
            "state_slot": None,
            "state_file": None,
            "title_id": self._title_id,
            "forced_exit": self._forced_exit,
            "xemu_restore": self._restamp_on_exit,
            "restamped": restamped,
            "eeprom_saved": eeprom_saved,
            # False makes the exit tell the controller the upload may be stale:
            # the dump then ships the EEPROM from before this session.
            "sram_flushed": False if eeprom_saved is False else None,
        }

    def import_spec(self) -> imports.ImportSpec:
        """Declare what xbased takes: UDATA and TDATA title trees, and nothing else.

        The guest still sees FATX, so names are 42 bytes at most and compare
        without regard to case.

        Returns:
            The spec.
        """
        shapes = ("UDATA/<title id>/<tail>", "TDATA/<title id>/<tail>")
        return imports.ImportSpec(
            kinds=(imports.KindSpec("save", shapes),),
            case_insensitive_dest=True,
            max_component_bytes=FATX_NAME_LIMIT,
        )

    def place_import(
        self, member: imports.ImportMember, spec: imports.ImportSpec, ctx: imports.ImportCtx
    ) -> Union[imports.Placement, imports.ImportRefusal]:
        """File one declared save file under the session's title.

        Args:
            member: The member, already past the kind gate.
            spec: This emulator's spec.
            ctx: The launch context.

        Returns:
            The placement, or a refusal.
        """
        return _place_save(
            member,
            imports.identity_for(self, ctx),
            subtrees=(self._udata_subtree, self._tdata_subtree),
            max_component_bytes=spec.max_component_bytes,
        )

    def identity_source(self) -> Optional[imports.IdentitySource]:
        """Take the session's title from the disc's certificate, then from RomM's Xbox id.

        Returns:
            A `hex8` source that reads the disc (XISO or folder) and reads
            RomM's id as an Xbox one.
        """
        return imports.IdentitySource("hex8", rom_reader=_rom_title_id, romm_family="xbox")
