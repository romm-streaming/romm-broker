"""Shared fixtures.

Every test runs against a broker whose on-disk locations are redirected into
tmp_path, so nothing here can touch a real container's config tree. The
emulator modules read their paths at import time into module globals, which is
why the redirect is a monkeypatch of those globals rather than of the env.
"""

import contextlib
import io
import json
import os
import signal
import struct
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, Optional

import httpx
import pytest
from fastapi.testclient import TestClient

from webstation_broker import compat, imports, saves, screenshot, selkies, session, settings
from webstation_broker.app import create_app
from webstation_broker.emulators import (
    base,
    pcsx2,
    ppsspp,
    retroarch,
    retroarch_cores,
    rom_cache,
    rpcs3,
    scummvm,
    shadps4,
    xemu,
)
from webstation_broker.emulators.base import Emulator

PREFIX = settings.PREFIX

SLEEPER_CMD = ["/usr/bin/sleep", "60"]
"""Argv every `sleeper` process runs, and what a record naming one has to hold."""

DETACHED_CMD = ["/usr/bin/sleep", "61"]
"""Argv the stand-in detached app runs, distinct from `SLEEPER_CMD` so the two are told apart."""

SECTOR = 2048
"""The sector an XISO addresses its volume descriptor and directory table in."""


def xiso(
    path: Path, title_id: int = 0x4D530064, *, partition_at: int = 0, xbe_name: bytes = b"default.xbe"
) -> Path:
    """Write a minimal XISO image and return its path.

    The image holds a volume descriptor, a one-entry root directory table, and
    an XBE whose certificate carries `title_id`.

    Args:
        path: Where the image is written.
        title_id: Title id stamped into the XBE certificate.
        partition_at: Byte offset of the game partition, mimicking a disc that
            carries a video partition up front.
        xbe_name: Name of the single root directory entry.

    Returns:
        The path the image was written to.
    """
    root_sector, xbe_sector, xbe_size = 33, 34, 0x200
    image = bytearray((xbe_sector + 1) * SECTOR)

    vd = bytearray(SECTOR)
    vd[: len(xemu._XISO_MAGIC)] = xemu._XISO_MAGIC
    vd[20:24] = struct.pack("<I", root_sector)
    vd[24:28] = struct.pack("<I", SECTOR)
    image[32 * SECTOR : 33 * SECTOR] = vd

    entry = bytearray(SECTOR)
    entry[0:2] = struct.pack("<H", 0)  # left
    entry[2:4] = struct.pack("<H", 0)  # right
    entry[4:8] = struct.pack("<I", xbe_sector)
    entry[8:12] = struct.pack("<I", xbe_size)
    entry[13] = len(xbe_name)
    entry[14 : 14 + len(xbe_name)] = xbe_name
    image[root_sector * SECTOR : (root_sector + 1) * SECTOR] = entry

    xbe = bytearray(xbe_size)
    xbe[0:4] = b"XBEH"
    xbe[0x104:0x108] = struct.pack("<I", 0x10000)
    xbe[0x118:0x11C] = struct.pack("<I", 0x10100)
    xbe[0x108:0x10C] = struct.pack("<I", title_id)  # certificate title id
    off = xbe_sector * SECTOR
    image[off : off + xbe_size] = xbe

    # Seeking past the video partition leaves it a sparse hole that reads
    # back as zeros, rather than writing hundreds of MB of them to disk.
    with open(path, "wb") as f:
        f.seek(partition_at)
        f.write(image)
    return path


def mangle_zip_member(
    body: bytes,
    name: str,
    *,
    flags: int = 0,
    method: Optional[int] = None,
    dos_date: Optional[int] = None,
    raw_name: Optional[bytes] = None,
) -> bytes:
    """Patch one member's local and central headers into a shape `zipfile` cannot write.

    Args:
        body: A zip built by `zipfile`, with `name` stored uncompressed.
        name: The member to patch.
        flags: General-purpose flag bits to set on it.
        method: A compression method number to claim, or None to keep it.
        dos_date: A raw DOS date to stamp, or None to keep it.
        raw_name: Replacement name bytes of the same length, or None to keep it.

    Returns:
        The patched archive.
    """
    buf = bytearray(body)
    with zipfile.ZipFile(io.BytesIO(body)) as zf:
        local = zf.getinfo(name).header_offset
    encoded = name.encode()
    central = buf.find(b"PK\x01\x02")
    while central != -1:
        (length,) = struct.unpack_from("<H", buf, central + 28)
        if bytes(buf[central + 46 : central + 46 + length]) == encoded:
            break
        central = buf.find(b"PK\x01\x02", central + 1)
    assert central != -1, f"{name} has no central directory entry"
    # (flags, method, date, name) offsets in the local header, then the central one.
    for flags_at, method_at, date_at, name_at in (
        (local + 6, local + 8, local + 12, local + 30),
        (central + 8, central + 10, central + 14, central + 46),
    ):
        (old_flags,) = struct.unpack_from("<H", buf, flags_at)
        struct.pack_into("<H", buf, flags_at, old_flags | flags)
        if method is not None:
            struct.pack_into("<H", buf, method_at, method)
        if dos_date is not None:
            struct.pack_into("<H", buf, date_at, dos_date)
        if raw_name is not None:
            assert len(raw_name) == len(encoded), "the replacement name must keep the length"
            buf[name_at : name_at + len(raw_name)] = raw_name
    return bytes(buf)


def corrupt_zip_member(body: bytes, name: str) -> bytes:
    """Flip one byte in the middle of a member's data, leaving every header intact.

    The headers still read, so the damage shows only once the member is
    decompressed or its CRC is checked.

    Args:
        body: A zip built by `zipfile`.
        name: The member to damage. Its compressed data must be at least one byte long.

    Returns:
        The damaged archive.
    """
    with zipfile.ZipFile(io.BytesIO(body)) as zf:
        info = zf.getinfo(name)
    buf = bytearray(body)
    name_len, extra_len = struct.unpack_from("<HH", buf, info.header_offset + 26)
    start = info.header_offset + 30 + name_len + extra_len
    buf[start + info.compress_size // 2] ^= 0xFF
    return bytes(buf)


def import_zip(members: dict[str, bytes], v1: Optional[dict[str, bytes]] = None) -> bytes:
    """Build a version 2 archive declaring each import member by its path's kind.

    Args:
        members: `.import/<kind>/...` names mapped to bytes; the second path
            component is the declared kind.
        v1: Ordinary archive members to carry beside them, or None.

    Returns:
        The zip.
    """
    files = [{"path": name, "kind": name.split("/")[1]} for name in members]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in {**(v1 or {}), **members}.items():
            zf.writestr(name, data)
        zf.writestr(saves.MANIFEST_NAME, json.dumps({"version": 2, "created_at": 0, "files": files}))
    return buf.getvalue()


def preflight_import(
    emulator: Emulator,
    body: bytes,
    *,
    rom_file: Optional[Path],
    resume_slot: Optional[int] = None,
    rom: Optional[imports.RomRef] = None,
    memory_card_synced: bool = False,
    excluded: tuple[str, ...] = (),
) -> imports.PreflightResult:
    """Run preflight on an archive the way activate does, with the subtrees in `excluded` left alone.

    Args:
        emulator: The emulator, with its dirs already patched into tmp_path.
        body: The archive.
        rom_file: The resolved bootable file, or None.
        resume_slot: The activate's `save.resume_slot`, or None.
        rom: The activate body's rom, or None.
        memory_card_synced: Whether the card travels on its own routes.
        excluded: Subtrees the restore leaves alone, as activate passes them when the card syncs separately.

    Returns:
        What preflight decided.
    """
    return imports.preflight(
        emulator,
        saves.read_archive(body),
        body,
        rom_file=rom_file,
        rom=rom,
        memory_card_synced=memory_card_synced,
        excluded=excluded,
        resume_slot=resume_slot,
    )


def restore_import(emulator: Emulator, body: bytes, result: imports.PreflightResult) -> dict[str, Any]:
    """Write a clean preflight's placements and sidecars the way activate does.

    The archive's v1 members are left out, so the test sees only what the
    import placed.

    Args:
        emulator: The emulator whose `save_root` the files land under.
        body: The archive preflight read.
        result: Preflight's answer; it must hold no refusals.

    Returns:
        `saves.write_save_archive`'s report.
    """
    assert result.refusals == (), result.refusals
    placements = result.placements
    return saves.write_save_archive(
        body,
        emulator.save_root,
        saves.ArchivePlan(
            (),
            0,
            tuple((p.member.name, p.dest) for p in placements),
            tuple(sidecar for p in placements for sidecar in p.sidecars),
            emulator.link_roots,
        ),
    )


POOLED_THREAD_NAMES = frozenset({"AnyIO worker thread"})
"""Names of pool workers that idle between tests by design and are never a leak."""

THREAD_LEAK_GRACE = 1.0
"""Seconds a thread a test started gets to finish after the test before it counts as leaked."""

_real_monotonic = time.monotonic
"""The clock the leak check reads, bound at import so a test's own patch of it never reaches the check."""


@pytest.fixture(autouse=True)
def no_leaked_threads() -> Iterator[None]:
    """Fail a test that leaves a thread it started still running.

    A leaked thread keeps acting on module-global state while later tests run,
    so it can make those tests pass or fail for reasons of its own. This once
    hid a resume thread retrying for its whole 90 s budget behind a test that
    looked like it passed.

    Yields:
        Nothing; the test runs between the snapshot and the check.
    """
    before = set(threading.enumerate())
    yield
    deadline = _real_monotonic() + THREAD_LEAK_GRACE
    leaked = []
    for thread in threading.enumerate():
        if thread in before or thread.name in POOLED_THREAD_NAMES:
            continue
        thread.join(timeout=max(0.0, deadline - _real_monotonic()))
        if thread.is_alive():
            leaked.append(thread.name)
    if leaked:
        pytest.fail(f"test left {len(leaked)} thread(s) running: {', '.join(leaked)}")


@pytest.fixture(autouse=True)
def clean_session() -> Iterator[None]:
    """Reset the module-global session state on both sides of every test.

    Session state is module-global, so a leak between tests is a false pass.

    Yields:
        Nothing; the test runs between the two resets.
    """
    session.SESSION = None
    session.LAST_EXIT = None
    session.LAST_OUTCOME = None
    session.ROOM["controller"] = None
    session.ROOM["viewers"] = {}
    session.ROOM["cooldowns"] = {}
    yield
    session.SESSION = None
    session.LAST_EXIT = None
    session.LAST_OUTCOME = None
    session.ROOM["controller"] = None
    session.ROOM["viewers"] = {}
    session.ROOM["cooldowns"] = {}


@pytest.fixture(autouse=True)
def no_frame_capture(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub the frame capture so a save never reaches for a selkies screenshot endpoint.

    A test that wants a frame patches `screenshot.capture_frame` itself.

    Args:
        monkeypatch: Pytest's attribute patcher, undone when the test ends.
    """
    monkeypatch.setattr(screenshot, "capture_frame", lambda: None)


@pytest.fixture(autouse=True)
def no_romm(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Refuse the RomM version probe, and forget its answers around every test.

    Every launch asks the callback origin for its version. Without this each
    one would try to resolve the test client's host on the real network.

    Args:
        monkeypatch: Pytest's attribute patcher, undone when the test ends.

    Yields:
        Nothing; the probe cache is cleared on both sides.
    """

    def _refuse(request: httpx.Request) -> httpx.Response:
        """Fail like a RomM that is not listening.

        Args:
            request: The probe.

        Raises:
            httpx.ConnectError: Always.
        """
        raise httpx.ConnectError("no RomM in tests", request=request)

    monkeypatch.setattr(compat, "_transport", httpx.MockTransport(_refuse))
    compat.forget()
    yield
    compat.forget()


@pytest.fixture(autouse=True)
def no_selkies(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub the selkies control plane so activate never waits on a refused connection.

    Without it every activate waits on a refused connection to a selkies that is not running.

    Args:
        monkeypatch: Pytest's attribute patcher, undone when the test ends.
    """

    async def _push(_session: dict[str, Any]) -> bool:
        """Pretend the token map was pushed.

        Args:
            _session: The session whose tokens would have been pushed.

        Returns:
            Always True.
        """
        return True

    async def _clear() -> bool:
        """Pretend the token map was cleared.

        Returns:
            Always True.
        """
        return True

    monkeypatch.setattr(selkies, "push_tokens", _push)
    monkeypatch.setattr(selkies, "clear_tokens", _clear)
    monkeypatch.setattr(selkies, "session_api_available", False)
    monkeypatch.setattr(settings, "SELKIES_SESSION_URLS", [])


@pytest.fixture(autouse=True)
def broker_cfg_in_tmp(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Point RetroArch's `broker.cfg` into a temp dir, so no test can read or blank a real one.

    Broker startup and every activate clear the RetroAchievements login in it.
    The dir is its own, not under `tmp_path`, which several tests expect to
    find empty.

    Args:
        monkeypatch: Pytest's attribute patcher, undone when the test ends.
        tmp_path_factory: Makes the per-test directory.

    Returns:
        The redirected path; the file does not exist yet.
    """
    path = tmp_path_factory.mktemp("broker-cfg") / "broker.cfg"
    monkeypatch.setattr(retroarch, "BROKER_CFG", path)
    return path


@pytest.fixture(autouse=True)
def pcsx2_inis_in_tmp(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Point PCSX2's data root and INI files into a temp dir, so no test can touch real ones.

    Broker startup and every activate clear the RetroAchievements login in
    `PCSX2.ini` and `secrets.ini`. Uses its own directory outside `tmp_path` so
    tests expecting an empty `tmp_path` still see one.

    Args:
        monkeypatch: Pytest's attribute patcher, undone when the test ends.
        tmp_path_factory: Makes the per-test directory.

    Returns:
        The redirected PCSX2 data root; nothing inside exists yet.
    """
    root = tmp_path_factory.mktemp("pcsx2-data")
    monkeypatch.setattr(pcsx2, "DATA_DIR", root)
    monkeypatch.setattr(pcsx2, "INI_PATH", root / "inis" / "PCSX2.ini")
    monkeypatch.setattr(pcsx2, "SECRETS_INI_PATH", root / "inis" / "secrets.ini")
    monkeypatch.setattr(pcsx2, "SSTATE_DIR", root / "sstates")
    monkeypatch.setattr(pcsx2, "MEMCARD_DIR", root / "memcards")
    monkeypatch.setattr(pcsx2.Pcsx2, "save_root", root)
    monkeypatch.setattr(pcsx2.Pcsx2, "state_dir", root / "sstates")
    return root


@pytest.fixture(autouse=True)
def clean_retroarch_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the RetroArch core catalog settings, so a developer's shell never changes a test.

    Args:
        monkeypatch: Pytest's attribute patcher, undone when the test ends.
    """
    monkeypatch.setattr(settings, "RETROARCH_EXPERIMENTAL_CORES", False)
    monkeypatch.setattr(settings, "RETROARCH_CORE_INFO_REFRESH", False)


@pytest.fixture(autouse=True)
def clean_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reset the module-global RetroArch core catalog before and after every test.

    `retroarch_cores._catalog` is module-global state, so a test's `set_catalog`
    would otherwise leak into the next one.

    Args:
        monkeypatch: Pytest's attribute patcher, undone (restoring the pre-test
            value, which this same fixture already reset to None) when the test ends.
    """
    monkeypatch.setattr(retroarch_cores, "_catalog", None)


@pytest.fixture(autouse=True)
def clean_rom_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """Turn the ROM cache off, point it into tmp_path, and forget the last boot and copy.

    Autouse because a developer's shell may set `ROM_CACHE_ENABLED`, and the
    default cache dir is the real `/config/rom-cache`. After the test it waits
    out any copy the test started, before the settings it reads are undone, so
    a copy never holds the copy slot into the next test.

    Args:
        monkeypatch: Pytest's attribute patcher, undone when the test ends.
        tmp_path: The per-test temporary directory.

    Yields:
        Nothing; the test runs at the yield.
    """
    monkeypatch.setattr(settings, "ROM_CACHE_ENABLED", False)
    monkeypatch.setattr(settings, "ROM_CACHE_DIR", tmp_path / "rom-cache")
    monkeypatch.setattr(rom_cache, "_active", None)
    monkeypatch.setattr(rom_cache, "_background_thread", None)
    yield
    rom_cache.join_background_copy(10.0)


@pytest.fixture(autouse=True)
def pid_record(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point the emulator pid record at tmp_path and hand back its path.

    Autouse because the app reaps whatever the record names at startup, and a developer box running
    the broker has a real one naming a real emulator.

    Args:
        monkeypatch: Pytest's attribute patcher, undone when the test ends.
        tmp_path: The per-test temporary directory.

    Returns:
        The path the pid record is written to.
    """
    path = tmp_path / "broker-emulator.json"
    monkeypatch.setattr(base, "PID_FILE", path)
    return path


@pytest.fixture
def sleeper() -> Iterator[Callable[[], subprocess.Popen[bytes]]]:
    """Hand out processes in their own session, each standing in for a running emulator.

    A sleeper is handed back only once `/proc` reports the argv the reaper
    matches its record against. `Popen` returns as soon as the exec closes the
    error pipe, which is before the loader has published the new argv, so a
    caller that records the pid straight away can record a process whose
    cmdline still reads empty. The reaper then refuses that record, kills
    nothing, and the test waits out its deadline on a process nobody signalled.

    Every process spawned is killed and reaped when the test ends.

    Yields:
        A callable that spawns a sixty second sleep in a new session and returns it.
    """
    procs = []

    def spawn() -> subprocess.Popen[bytes]:
        """Start one sleeper, wait for it to be identifiable, and remember it for teardown.

        Returns:
            The spawned process, whose pid `base._cmdline` already reports
            `SLEEPER_CMD` for.
        """
        proc = subprocess.Popen(SLEEPER_CMD, start_new_session=True)
        # Appended before the wait so teardown still kills it if it never shows.
        procs.append(proc)
        deadline = time.monotonic() + 10.0
        while base._cmdline(proc.pid) != SLEEPER_CMD:
            if time.monotonic() >= deadline:
                pytest.fail(f"sleeper pid {proc.pid} never reported its argv")
            time.sleep(0.01)
        return proc

    yield spawn
    for proc in procs:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


@pytest.fixture
def broker_dirs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Path]:
    """Point the ROM root and the archive directories at tmp_path.

    Args:
        monkeypatch: Pytest's attribute patcher, undone when the test ends.
        tmp_path: The per-test temporary directory.

    Returns:
        The created directories keyed as "roms", "exports" and "imports".
    """
    roms = tmp_path / "romm"
    exports = tmp_path / "exports"
    import_dir = tmp_path / "imports"
    for d in (roms, exports, import_dir):
        d.mkdir()
    monkeypatch.setattr(settings, "ROM_ROOT", roms)
    monkeypatch.setattr(settings, "EXPORT_DIR", exports)
    monkeypatch.setattr(settings, "IMPORT_DIR", import_dir)
    return {"roms": roms, "exports": exports, "imports": import_dir}


class FakeEmulator(Emulator):
    """An emulator that records calls instead of spawning anything.

    Stands in for a real Emulator subclass so the routes can be driven without a process behind
    them.

    Attributes:
        launched: The (rom_path, resume_slot) pair of the last launch, or None.
        cleared: Whether clear_working_slot was called.
        cleared_excluding: The subtrees activate told the last clear to leave alone.
        saved_slots: Every slot passed to save_state, in order.
        loaded_slots: Every slot passed to load_state, in order.
        exit_slots: Every slot passed to save_and_exit, in order.
        running: What alive reports; stop flips it off.
        state_file: The path state_path and state_target answer with.
        swapped_discs: Every path passed to swap_disc, in order.
        swap_ok: What swap_disc answers.
        menu_toggles: How many times toggle_menu was called.
        menu_ok: What toggle_menu answers.
        reset_requests: How many times request_settings_reset was called.
        reset_fails: Whether request_settings_reset raises OSError.
        launch_fails: Whether launch raises instead of recording the call.
    """

    name = "fake"
    display_name = "Fake"
    rom_extensions = (".iso",)
    supports_states = True
    supports_disc_swap = True
    supports_menu = True
    supports_settings_reset = True
    state_slot = 3
    launch_fails = False

    def __init__(self) -> None:
        """Build the fake with nothing launched and every recorder empty."""
        super().__init__()
        self.launched = None
        self.cleared = False
        self.cleared_excluding: tuple[str, ...] = ()
        self.saved_slots = []
        self.loaded_slots = []
        self.exit_slots = []
        self.running = True
        self.state_file: Optional[Path] = None
        self.swapped_discs: list[Path] = []
        self.swap_ok = True
        self.menu_toggles = 0
        self.menu_ok = True
        self.reset_requests = 0
        self.reset_fails = False

    def alive(self) -> bool:
        """Report whether the fake is still running.

        Returns:
            The value of the running flag.
        """
        return self.running

    def stop(self) -> None:
        """Mark the fake as no longer running."""
        self.running = False

    def clear_working_slot(self, excluded: tuple[str, ...] = ()) -> None:
        """Record that the working slot was emptied, and what activate excluded from it.

        Args:
            excluded: Save subtrees the whole-card routes carry this session.
        """
        self.cleared = True
        self.cleared_excluding = excluded

    def resolve_rom_file(self, path: Path) -> Optional[Path]:
        """Pick the bootable file for a ROM path.

        Args:
            path: A ROM file, or a folder holding one.

        Returns:
            The path itself when it is a file, else the first file in the folder with
            a known extension, or None when there is none.
        """
        if path.is_file():
            return path
        candidates = sorted(p for p in path.glob("*") if p.suffix.lower() in self.rom_extensions)
        return candidates[0] if candidates else None

    def launch(self, rom_path: Optional[Path], resume_slot: Optional[int]) -> None:
        """Record the launch instead of spawning anything.

        Args:
            rom_path: The ROM handed to the emulator.
            resume_slot: The state slot to resume from, or None.

        Raises:
            RuntimeError: When launch_fails is set, so a test can drive the failure path.
        """
        if self.launch_fails:
            raise RuntimeError("fake launch failure")
        self.launched = (rom_path, resume_slot)

    def save_state(self, slot: int) -> bool:
        """Record a state save request.

        Args:
            slot: The slot the caller asked for.

        Returns:
            Always True.
        """
        self.saved_slots.append(slot)
        return True

    def load_state(self, slot: int) -> bool:
        """Record a state load request.

        Args:
            slot: The slot the caller asked for.

        Returns:
            Always True.
        """
        self.loaded_slots.append(slot)
        return True

    def state_path(self) -> Optional[Path]:
        """Report where the working slot's state lives.

        Returns:
            Whatever the test stored in state_file.
        """
        return self.state_file

    def state_target(self, filename: str) -> Optional[Path]:
        """Report where a pushed state would be written.

        Args:
            filename: The name RomM files the state under; ignored by the fake.

        Returns:
            Whatever the test stored in state_file.
        """
        return self.state_file

    def save_and_exit(self, slot: Optional[int]) -> dict[str, Any]:
        """Record the exit slot and stop.

        Args:
            slot: The slot to save to before exiting, or None to skip the state.

        Returns:
            The state report the exit route echoes: nothing saved for None, else the
            working slot.
        """
        self.exit_slots.append(slot)
        self.stop()
        if slot is None:
            return {"state_saved": False, "state_slot": None, "state_file": None}
        return {"state_saved": True, "state_slot": self.state_slot, "state_file": None}

    def swap_disc(self, path: Path) -> bool:
        """Record a disc swap request.

        Args:
            path: The disc image to mount.

        Returns:
            The value of swap_ok, so a test can make the swap fail.
        """
        self.swapped_discs.append(path)
        return self.swap_ok

    def toggle_menu(self) -> bool:
        """Record a menu toggle.

        Returns:
            The value of menu_ok, so a test can make the toggle fail.
        """
        self.menu_toggles += 1
        return self.menu_ok

    def request_settings_reset(self) -> None:
        """Record a reset request.

        Raises:
            OSError: When reset_fails is set, as a marker write would.
        """
        if self.reset_fails:
            raise OSError("read-only")
        self.reset_requests += 1

    def settings_reset_pending(self) -> bool:
        """Report a reset as pending once one was requested.

        Returns:
            Whether request_settings_reset has been called.
        """
        return self.reset_requests > 0


@pytest.fixture
def fake_emulator(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[FakeEmulator]:
    """Register FakeEmulator under "fake" and hand back the list the registry appends to.

    The list is how a test reaches the instance the route is holding.

    save_root lands in tmp_path as well: the exit path dumps whatever is under it, and the class
    default is the real /config.

    Args:
        monkeypatch: Pytest's attribute patcher, undone when the test ends.
        tmp_path: The per-test temporary directory.

    Returns:
        The list every instance the registry builds is appended to.
    """
    from webstation_broker import emulators

    built = []
    root = tmp_path / "fakeconfig"
    (root / "saves").mkdir(parents=True)
    (root / "states").mkdir(parents=True)

    class Tracked(FakeEmulator):
        """A FakeEmulator rooted in tmp_path that appends each instance to the shared list."""

        save_root = root
        save_subtrees = ("saves", "states")
        state_subtrees = ("states",)

        def __init__(self) -> None:
            """Build the fake and append it to the shared list."""
            super().__init__()
            built.append(self)

    monkeypatch.setitem(emulators.REGISTRY, "fake", Tracked)
    return built


@pytest.fixture
def client(
    broker_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[TestClient]:
    """Serve the app through a TestClient with no secret and dev mode off.

    Also redirects RetroArch's data dir and core dir, and every extraction
    cache, into tmp_path before the app starts, so neither the lifespan's core
    catalog load nor its scratch sweeps reach a real container's config tree.

    Args:
        broker_dirs: The redirected ROM root and archive directories. Requested so they exist before
            the app starts.
        monkeypatch: Pytest's attribute patcher, undone when the test ends.
        tmp_path: The per-test temporary directory.

    Yields:
        A client whose app lifespan is running for the duration of the test.
    """
    monkeypatch.setattr(settings, "BROKER_SECRET", "")
    # create_app refuses to build with neither a secret nor dev mode, which is
    # the very shape these tests drive the unauthenticated routes in. Dev mode
    # covers the construction and comes straight back off for the requests.
    monkeypatch.setattr(settings, "DEV_MODE", True)
    monkeypatch.setattr(retroarch, "RA_DATA_DIR", tmp_path / "retroarch_data")
    monkeypatch.setattr(retroarch, "CORES_DIR", tmp_path / "retroarch_cores")
    for module in (shadps4, rpcs3, scummvm, ppsspp):
        monkeypatch.setattr(module, "CACHE_DIR", tmp_path / "extracted" / module.__name__.rsplit(".", 1)[-1])
    app = create_app()
    monkeypatch.setattr(settings, "DEV_MODE", False)
    with TestClient(app) as c:
        yield c


@pytest.fixture
def secret_client(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """Turn the broker secret on for an already running client.

    Args:
        client: The running test client.
        monkeypatch: Pytest's attribute patcher, undone when the test ends.

    Returns:
        The same client, now served by a broker that demands X-Broker-Secret.
    """
    monkeypatch.setattr(settings, "BROKER_SECRET", "s3cret")
    return client


def shell_with_detached_app(pid_file: Path, tag: str) -> subprocess.Popen[bytes]:
    """Start a stand-in for the desktop shell that has one app open.

    Mirrors how selkies-desktop runs a `.desktop` entry: fork, `setsid`, fork
    again, exec, with the intermediate child exiting. What comes out is
    parented to pid 1, sits in a process group whose leader has already gone,
    and shares nothing with the shell but the environment it inherited, which
    is the shape the teardown has to find.

    Args:
        pid_file: Where the shell writes the detached app's pid, so a test can
            name it without going through the code under test.
        tag: The session tag to put in the shell's environment, which the app
            it starts then inherits.

    Returns:
        The shell process, running `SLEEPER_CMD`.
    """
    script = (
        "import os\n"
        "if os.fork() == 0:\n"
        "    os.setsid()\n"
        "    pid = os.fork()\n"
        "    if pid == 0:\n"
        f"        os.execv({DETACHED_CMD[0]!r}, {DETACHED_CMD!r})\n"
        f"    tmp = {str(pid_file)!r} + '.tmp'\n"
        "    open(tmp, 'w').write(str(pid))\n"
        f"    os.rename(tmp, {str(pid_file)!r})\n"
        "    os._exit(0)\n"
        f"os.execv({SLEEPER_CMD[0]!r}, {SLEEPER_CMD!r})\n"
    )
    return subprocess.Popen(
        [sys.executable, "-c", script],
        env={**os.environ, base.SESSION_TAG_ENV: tag},
        start_new_session=True,
    )


def await_cmdline(pid: int, cmd: list[str]) -> None:
    """Block until a pid reports the argv expected of it, or fail the test.

    Args:
        pid: The process to watch.
        cmd: The argv it should come to report.
    """
    deadline = time.monotonic() + 10.0
    while base._cmdline(pid) != cmd:
        if time.monotonic() >= deadline:
            pytest.fail(f"pid {pid} never reported {cmd}")
        time.sleep(0.01)


def await_gone(pid: int, cmd: list[str], timeout: float = 10.0) -> bool:
    """Whether a pid stops running an argv within a timeout.

    Args:
        pid: The process to watch.
        cmd: The argv that means the process is still the one of interest.
        timeout: Seconds to wait before giving up.

    Returns:
        True once the pid no longer reports `cmd`, False if it still does when
        the time runs out.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if base._cmdline(pid) != cmd:
            return True
        time.sleep(0.05)
    return base._cmdline(pid) != cmd


@pytest.fixture
def desktop_tree(tmp_path: Path) -> Iterator[tuple[subprocess.Popen[bytes], int, str]]:
    """A running shell stand-in with one detached app, cleaned up either way.

    Args:
        tmp_path: The per-test temporary directory.

    Yields:
        The shell process, the pid of the app it detached, and the session tag
        both carry. Both processes already report their argv.
    """
    pid_file = tmp_path / "detached.pid"
    tag = uuid.uuid4().hex
    shell = shell_with_detached_app(pid_file, tag)
    await_cmdline(shell.pid, SLEEPER_CMD)
    deadline = time.monotonic() + 10.0
    while not pid_file.exists():
        if time.monotonic() >= deadline:
            pytest.fail("the shell stand-in never reported the pid it detached")
        time.sleep(0.01)
    app_pid = int(pid_file.read_text())
    await_cmdline(app_pid, DETACHED_CMD)
    try:
        yield shell, app_pid, tag
    finally:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(os.getpgid(app_pid), signal.SIGKILL)
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(app_pid, signal.SIGKILL)
        if shell.poll() is None:
            shell.kill()
        shell.wait()
