"""The registry and the contract every emulator in it has to hold up.

Covers registry lookups, the declarations the routes read off each emulator, and the orphan pid
record.
"""

import importlib
import inspect
import json
import os
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any, Optional

import pytest

from webstation_broker import emulators, imports, saves, settings
from webstation_broker.emulators import base, retroarch, rpcs3, scummvm, xbased, xemu, xenia

from .conftest import (
    DETACHED_CMD,
    SLEEPER_CMD,
    await_cmdline,
    await_gone,
    import_zip,
    preflight_import,
    xiso,
)


@pytest.fixture(autouse=True)
def _xemu_off_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep the registry's xemu instance off /config, which tests never touch.

    Args:
        monkeypatch: Pytest's attribute patcher.
        tmp_path: The per-test temporary directory.
    """
    monkeypatch.setattr(xemu, "XEMU_TOML", tmp_path / "xemu.toml")
    monkeypatch.setattr(xemu, "FALLBACK_HDD_IMAGE", tmp_path / "xemu" / "xbox_hdd.qcow2")
    monkeypatch.setattr(xbased, "XBASED_DATA_DIR", tmp_path / "xbased")
    monkeypatch.setattr(xbased, "XBASED_HDD_DIR", tmp_path / "xbased" / "hdd")
    monkeypatch.setattr(xbased, "XBASED_CONFIG", tmp_path / "xbased" / "xbased.ini")


def test_an_unknown_name_resolves_to_nothing() -> None:
    """An unknown name resolves to nothing."""
    assert emulators.get_emulator("gameboy") is None
    assert emulators.get_emulator("") is None


def test_each_name_builds_its_own_instance() -> None:
    """Each lookup of a name builds its own instance."""
    first = emulators.get_emulator("pcsx2")
    second = emulators.get_emulator("pcsx2")

    assert isinstance(first, emulators.Pcsx2)
    assert first is not second


@pytest.mark.parametrize("name", sorted(emulators.REGISTRY))
def test_every_emulator_declares_what_the_routes_read_off_it(name: str) -> None:
    """Every emulator declares what the routes read off it."""
    emu = emulators.get_emulator(name)

    assert emu.name and emu.display_name
    assert isinstance(emu.save_subtrees, tuple)
    assert isinstance(emu.rom_extensions, tuple)
    # Boot-failure detection is a base-class field every emulator carries,
    # even though only Pcsx2 populates it today (2026-08-14 boot-failure spec).
    assert emu.boot_failed is False
    # A state slot of 0 means the routes have nowhere to put a state, so an
    # emulator that claims states has to name one.
    if emu.supports_states:
        # The state routes read the slot's file off the emulator and validate
        # a pushed name against it, so the base no-op stubs are not enough.
        assert type(emu).state_path is not emulators.Emulator.state_path
        assert type(emu).state_target is not emulators.Emulator.state_target
        assert emu.state_slot >= 0


@pytest.mark.parametrize("name", sorted(emulators.REGISTRY))
def test_every_declared_state_subtree_ships_in_the_save_archive(name: str) -> None:
    """Every declared state subtree ships in the save archive."""
    emu = emulators.get_emulator(name)

    assert isinstance(emu.state_subtrees, tuple)
    # A state subtree the dump never walks would label nothing.
    for sub in emu.state_subtrees:
        assert sub in emu.save_subtrees


@pytest.mark.parametrize("name", sorted(emulators.REGISTRY))
def test_every_emulator_that_carries_saves_clears_the_last_session(name: str) -> None:
    """An emulator holding save data has to empty it before the next player arrives.

    A restore only writes the members the incoming archive names, so whatever
    the last session left under a subtree the archive does not mention survives
    into this session and into this player's dump. Both halves are asserted:
    the flag the routes read, and a hook that actually does the clearing.
    """
    emu = emulators.get_emulator(name)
    if not emu.save_subtrees:
        return

    assert emu.clears_stale_saves
    # Either activate hook may be the one that does it: the clear belongs in
    # prepare_restore for an emulator whose save tree is not ready to be
    # emptied until that hook has made it reachable.
    assert (
        type(emu).clear_working_slot is not emulators.Emulator.clear_working_slot
        or type(emu).prepare_restore is not emulators.Emulator.prepare_restore
    )


@pytest.mark.parametrize("name", sorted(emulators.REGISTRY))
def test_a_clear_takes_the_subtrees_activate_did_not_exclude(name: str) -> None:
    """Every clear accepts the subtrees the whole-card routes carry this session.

    Activate hands the exclusions positionally, so a hook that never grew the
    parameter would raise there rather than here. What each clear then deletes
    is the emulator's own layout, and is asserted in its own tests.
    """
    emu = emulators.get_emulator(name)
    signature = inspect.signature(type(emu).clear_working_slot)

    assert "excluded" in signature.parameters


@pytest.mark.parametrize("name", sorted(emulators.REGISTRY))
def test_every_archive_member_gets_a_kind_the_parent_knows(name: str) -> None:
    """Every archive member gets a kind the parent knows."""
    emu = emulators.get_emulator(name)
    kinds = {"state", "state_screenshot", "memcard", "save"}

    for sub in emu.save_subtrees:
        assert emu.save_file_kind(f"{sub}/title/data.bin") in kinds
    assert emu.save_file_kind("unmapped/data.bin") in kinds


def test_the_default_classifier_sorts_by_subtree() -> None:
    """The default classifier sorts a member by the subtree it sits in."""
    emu = emulators.get_emulator("pcsx2")

    assert emu.save_file_kind("sstates/game.p2s") == "state"
    assert emu.save_file_kind("sstates/game.png") == "state_screenshot"
    assert emu.save_file_kind("memcards/Mcd001.ps2") == "memcard"
    assert emu.save_file_kind("something/else.bin") == "save"


def test_a_subtree_name_is_matched_whole() -> None:
    """A subtree name only matches on a path boundary, never a prefix of a sibling."""
    emu = emulators.get_emulator("duckstation")

    assert emu.save_file_kind("savestates") == "state"
    assert emu.save_file_kind("savestates-old/game.p2s") == "save"


def test_an_emulator_without_a_launcher_core_reports_none() -> None:
    """An emulator that is its own backend names no core."""
    assert emulators.get_emulator("ppsspp").archive_core() is None


# ---- xdg_config_dir / xdg_data_dir ----


def test_an_absolute_xdg_root_is_used_as_it_stands(monkeypatch: pytest.MonkeyPatch) -> None:
    """An absolute XDG root takes the app directory directly underneath it."""
    monkeypatch.setenv("XDG_CONFIG_HOME", "/custom/config")
    monkeypatch.setenv("XDG_DATA_HOME", "/custom/data")

    assert base.xdg_config_dir("dolphin-emu") == Path("/custom/config/dolphin-emu")
    assert base.xdg_data_dir("dolphin-emu") == Path("/custom/data/dolphin-emu")


def test_an_unset_xdg_root_falls_back_under_home(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no XDG root set, the spec's `$HOME`-relative defaults are used."""
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setenv("HOME", "/home/testuser")

    assert base.xdg_config_dir("Cemu") == Path("/home/testuser/.config/Cemu")
    assert base.xdg_data_dir("Cemu") == Path("/home/testuser/.local/share/Cemu")


def test_a_relative_xdg_root_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    """A relative XDG root is ignored, as the spec requires, not resolved against the cwd."""
    monkeypatch.setenv("XDG_CONFIG_HOME", "relative/path")
    monkeypatch.setenv("HOME", "/home/testuser")

    assert base.xdg_config_dir("azahar-emu") == Path("/home/testuser/.config/azahar-emu")


def test_no_home_at_all_falls_back_to_the_container_home(monkeypatch: pytest.MonkeyPatch) -> None:
    """With neither the XDG root nor `HOME` set, the container's own `/config` is used.

    s6 hands a service a near-empty environment, so the broker can genuinely
    start with no `HOME`; resolving to a relative path there would put the
    seeded config wherever the service happened to be started from.
    """
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.delenv("HOME", raising=False)

    assert base.xdg_data_dir("dolphin-emu") == Path("/config/.local/share/dolphin-emu")


@pytest.mark.parametrize("name", sorted(emulators.REGISTRY))
def test_a_memory_card_comes_with_everything_the_card_routes_need(name: str) -> None:
    """A memory card comes with everything the card routes need."""
    emu = emulators.get_emulator(name)
    if emu.memory_card_subtree is None:
        assert emu.memory_card_path() is None
        return

    # The card travels on its own routes, so it has to be removable from the
    # save archive. Findability is platform-gated for an emulator whose card
    # exists on only some of the platforms it serves (Dolphin: GC, not Wii),
    # so that half of the contract is exercised in that emulator's own tests
    # instead of here. A marker is only required for emulators (PCSX2) whose
    # own runtime refuses a markerless folder.
    assert emu.memory_card_subtree in emu.save_subtrees


def test_the_desktop_launcher_needs_no_rom() -> None:
    """The desktop launcher needs no ROM."""
    assert emulators.get_emulator("desktop").requires_rom is False


def _child_of(pid: int) -> Optional[int]:
    """Find the first process reporting `pid` as its parent.

    Read out of PPid rather than /proc/<pid>/task/<pid>/children, which needs a kernel built with
    CONFIG_PROC_CHILDREN and is missing on some of them.

    Args:
        pid: The parent to look for.

    Returns:
        The child's pid, or None when nothing reports that parent.
    """
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            status = (entry / "status").read_text()
        except OSError:
            continue
        for line in status.splitlines():
            if line.startswith("PPid:"):
                if int(line.split()[1]) == pid:
                    return int(entry.name)
                break
    return None


def test_reaping_kills_an_emulator_an_earlier_broker_left_running(
    pid_record: Path, sleeper: Callable[[], subprocess.Popen[bytes]]
) -> None:
    """Reaping kills an emulator an earlier broker left running.

    A restarted broker has no handle on the emulator that outlived it, so the recorded pid is the
    only way it ever gets killed.
    """
    proc = sleeper()
    base._record_pid("fake", proc.pid, SLEEPER_CMD)

    killed = base.reap_orphan()

    assert killed["pid"] == proc.pid
    assert proc.wait(timeout=10) == -signal.SIGTERM
    assert not pid_record.exists()


def test_reaping_kills_what_the_orphan_had_detached(
    pid_record: Path, desktop_tree: tuple[subprocess.Popen[bytes], int, str]
) -> None:
    """Reaping an orphan takes down the apps it had started in sessions of their own.

    This is the desktop record after a broker restart: the shell is still up with the user's
    emulators open, and killing its process group alone would clear the record while leaving those
    running with nothing that knows about them. The tag is read off the recorded pid, so the record
    itself does not have to carry one.
    """
    shell, app_pid, _tag = desktop_tree
    base._record_pid("desktop", shell.pid, SLEEPER_CMD)

    assert base.reap_orphan()["pid"] == shell.pid

    assert await_gone(app_pid, DETACHED_CMD)
    assert not pid_record.exists()


def test_the_pid_record_carries_the_session_tag(pid_record: Path, tmp_path: Path) -> None:
    """A spawn stamped with a tag records it, so a later broker does not need the process.

    The environment is readable only while the process lives, and the shell is the first thing to
    go, so a record that did not carry the tag would leave a dead session's apps unfindable.
    """
    tag = uuid.uuid4().hex

    class _Tagged(base.Emulator):
        """A stand-in emulator that spawns whatever it is handed."""

        name = "tagged"
        """Registry key this stand-in would be registered under."""
        log_path = tmp_path / "tagged.log"
        """Kept inside the test's own directory rather than /config."""

    emu = _Tagged()
    try:
        emu._spawn(SLEEPER_CMD, {**os.environ, base.SESSION_TAG_ENV: tag})
        assert json.loads(pid_record.read_text())["tag"] == tag
    finally:
        base.Emulator.stop(emu)


def test_an_untagged_spawn_records_no_tag(pid_record: Path, tmp_path: Path) -> None:
    """Only the desktop stamps a tag, so every other record stays as it was."""

    class _Plain(base.Emulator):
        """A stand-in emulator spawned without a tag, as every non-desktop session is."""

        name = "plain"
        """Registry key this stand-in would be registered under."""
        log_path = tmp_path / "plain.log"
        """Kept inside the test's own directory rather than /config."""

    emu = _Plain()
    try:
        emu._spawn(SLEEPER_CMD, dict(os.environ))
        assert "tag" not in json.loads(pid_record.read_text())
    finally:
        base.Emulator.stop(emu)


def test_a_spawn_runs_the_child_in_the_given_directory(pid_record: Path, tmp_path: Path) -> None:
    """`cwd` reaches the child, for emulators that read their data relative to it."""

    class _Cwd(base.Emulator):
        """A stand-in emulator started in a chosen directory."""

        name = "cwd"
        """Registry key this stand-in would be registered under."""
        log_path = tmp_path / "cwd.log"
        """Kept inside the test's own directory rather than /config."""

    emu = _Cwd()
    work = tmp_path / "work"
    work.mkdir()
    try:
        emu._spawn([sys.executable, "-c", "import os; print(os.getcwd())"], dict(os.environ), cwd=work)
        assert emu._proc is not None
        emu._proc.wait(timeout=10)
        assert str(work.resolve()) in emu.log_path.read_text()
    finally:
        base.Emulator.stop(emu)


def test_a_tty_spawn_gives_the_child_a_terminal_for_stdin(pid_record: Path, tmp_path: Path) -> None:
    """The child still sees a terminal on stdin after the broker has let go of its end.

    The child checks only after a delay, by which point `_spawn` has closed both of its pty fds.
    Were the child not holding the master itself, that close would hang the terminal up and
    `isatty` would come back false.
    """

    class _Tty(base.Emulator):
        """A stand-in emulator whose stdin should be a terminal."""

        name = "tty"
        """Registry key this stand-in would be registered under."""
        log_path = tmp_path / "tty.log"
        """Kept inside the test's own directory rather than /config."""

    emu = _Tty()
    cmd = [sys.executable, "-c", "import os, time; time.sleep(0.5); print('isatty', os.isatty(0))"]
    try:
        emu._spawn(cmd, dict(os.environ), stdin_tty=True)
        assert emu._proc is not None
        emu._proc.wait(timeout=10)
        assert "isatty True" in emu.log_path.read_text()
    finally:
        base.Emulator.stop(emu)


def test_a_spawn_of_a_missing_binary_names_the_emulator_and_binary(tmp_path: Path) -> None:
    """A binary that is not there raises EmulatorNotInstalledError, still a FileNotFoundError."""

    class _Missing(base.Emulator):
        """A stand-in emulator whose binary is not installed."""

        name = "missing"
        """Registry key this stand-in would be registered under."""
        log_path = tmp_path / "missing.log"
        """Kept inside the test's own directory rather than /config."""

    emu = _Missing()
    binary = str(tmp_path / "no-such-emulator")
    with pytest.raises(base.EmulatorNotInstalledError) as caught:
        emu._spawn([binary, "-f"], dict(os.environ))
    assert isinstance(caught.value, FileNotFoundError)
    assert caught.value.binary == binary
    assert "missing" in caught.value.message
    assert emu._proc is None


def test_a_spawn_of_a_non_executable_binary_is_not_runnable(tmp_path: Path) -> None:
    """A binary without the exec bit raises EmulatorNotRunnableError, not a config-write error."""

    class _NoExec(base.Emulator):
        """A stand-in emulator whose binary lacks the exec bit."""

        name = "noexec"
        """Registry key this stand-in would be registered under."""
        log_path = tmp_path / "noexec.log"
        """Kept inside the test's own directory rather than /config."""

    binary = tmp_path / "emulator"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o644)
    emu = _NoExec()
    with pytest.raises(base.EmulatorNotRunnableError) as caught:
        emu._spawn([str(binary)], dict(os.environ))
    assert caught.value.binary == str(binary)
    assert emu._proc is None


def test_a_spawn_cannot_ask_for_both_a_pipe_and_a_terminal(tmp_path: Path) -> None:
    """Asking for both stdin kinds is refused before anything starts."""

    class _Both(base.Emulator):
        """A stand-in emulator asked for two stdins at once."""

        name = "both"
        """Registry key this stand-in would be registered under."""
        log_path = tmp_path / "both.log"
        """Kept inside the test's own directory rather than /config."""

    emu = _Both()
    with pytest.raises(ValueError):
        emu._spawn(SLEEPER_CMD, dict(os.environ), stdin_pipe=True, stdin_tty=True)
    assert emu._proc is None


def test_reaping_closes_apps_a_shell_that_already_exited_left_open(
    pid_record: Path, desktop_tree: tuple[subprocess.Popen[bytes], int, str]
) -> None:
    """A record whose process is gone is still swept by the tag it carries.

    Quitting the desktop from inside the GUI ends the shell and leaves every app it started
    running. There is then no environment left to read a tag from, and dropping the record on the
    grounds that its pid no longer matches would strand those apps for good.
    """
    shell, app_pid, tag = desktop_tree
    base._record_pid("desktop", shell.pid, SLEEPER_CMD, tag=tag)
    shell.kill()
    shell.wait()

    assert base.reap_orphan() is None

    assert await_gone(app_pid, DETACHED_CMD)
    assert not pid_record.exists()


def test_reaping_does_not_sweep_by_a_tag_read_off_a_recycled_pid(
    pid_record: Path, desktop_tree: tuple[subprocess.Popen[bytes], int, str]
) -> None:
    """A record whose pid now belongs to something else is not swept by that process's tag.

    A record written before the tag was stored leaves the pid as the only place to read one from,
    and a pid the kernel has reissued carries whatever tag its new owner was launched with. Here
    that owner is a live desktop shell, so reading the tag before checking that the pid is still
    the recorded process would take a running session's apps down with a stale record.
    """
    shell, app_pid, _tag = desktop_tree
    base._record_pid("desktop", shell.pid, ["/usr/bin/some-other-emulator"])

    assert base.reap_orphan() is None

    assert base._cmdline(app_pid) == DETACHED_CMD
    assert shell.poll() is None
    assert not pid_record.exists()


def test_reaping_closes_apps_the_orphan_left_open_when_the_orphan_is_out_of_reach(
    pid_record: Path,
    desktop_tree: tuple[subprocess.Popen[bytes], int, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recorded pid that cannot be reached does not take its apps' only handle with it.

    The pid is checked against `/proc` and signalled a moment later, so it can die in between and
    leave the group lookup raising. That is the shell-already-exited case one moment later, and
    dropping the record there would strand the apps the shell detached for good.
    """
    shell, app_pid, tag = desktop_tree
    base._record_pid("desktop", shell.pid, SLEEPER_CMD, tag=tag)
    shell.kill()
    shell.wait()
    real_cmdline = base._cmdline

    def _one_step_behind(pid: int) -> list[str]:
        """Report the reaped shell as still running its recorded argv.

        Standing in for the `/proc` read that happened just before the process exited, which is
        what puts the reaper past the identity check and into a group lookup on a dead pid. Every
        other process is reported as it really is, so the sweep still works off the real table.

        Args:
            pid: The process to look up.

        Returns:
            The recorded argv for the shell, and the real argv for anything else.
        """
        return SLEEPER_CMD if pid == shell.pid else real_cmdline(pid)

    monkeypatch.setattr(base, "_cmdline", _one_step_behind)

    assert base.reap_orphan() is None

    assert await_gone(app_pid, DETACHED_CMD)
    assert not pid_record.exists()


def test_reaping_a_tagged_pid_that_leads_no_group_leaves_its_group_alone(
    pid_record: Path, tmp_path: Path
) -> None:
    """A pid refused for leading no process group is refused by the tag sweep as well.

    Signalling that pid reaches a group the record does not account for, which is why the reaper
    gives up on it. The sweep addresses groups the same way, so without being told to skip that
    pid it walks into the very group the branch above it exists to keep out of.
    """
    tag = uuid.uuid4().hex
    pid_file = tmp_path / "tagged-child.pid"
    # The tag goes on the forked child only, so the group leader is untagged and the sweep has
    # exactly one way to reach it: through the child it is told to leave alone.
    script = (
        "import os\n"
        f"env = dict(os.environ, **{{{base.SESSION_TAG_ENV!r}: {tag!r}}})\n"
        "pid = os.fork()\n"
        "if pid == 0:\n"
        f"    os.execve({SLEEPER_CMD[0]!r}, {SLEEPER_CMD!r}, env)\n"
        f"tmp = {str(pid_file)!r} + '.tmp'\n"
        "open(tmp, 'w').write(str(pid))\n"
        f"os.rename(tmp, {str(pid_file)!r})\n"
        f"os.execv({SLEEPER_CMD[0]!r}, {SLEEPER_CMD!r})\n"
    )
    parent = subprocess.Popen([sys.executable, "-c", script], start_new_session=True)
    try:
        deadline = time.monotonic() + 10.0
        while not pid_file.exists():
            if time.monotonic() >= deadline:
                pytest.fail("the parent stand-in never reported the pid it forked")
            time.sleep(0.01)
        child = int(pid_file.read_text())
        await_cmdline(child, SLEEPER_CMD)
        assert os.getpgid(child) == parent.pid
        base._record_pid("desktop", child, SLEEPER_CMD, tag=tag)

        assert base.reap_orphan() is None

        assert parent.poll() is None
        assert base._cmdline(child) == SLEEPER_CMD
        assert not pid_record.exists()
    finally:
        parent.kill()
        parent.wait()


def test_a_corrupt_record_is_dropped_rather_than_read_again(pid_record: Path) -> None:
    """A record that cannot be parsed is cleared, not left to be re-read on every activate.

    Nothing can be recovered from it, so keeping it only buys the same warning once per session
    start and once per activate for as long as the container runs.
    """
    pid_record.write_text("{not json")

    assert base.reap_orphan() is None

    assert not pid_record.exists()


def test_reaping_follows_a_process_whose_wrapper_execed_another_binary(
    pid_record: Path, sleeper: Callable[[], subprocess.Popen[bytes]]
) -> None:
    """A pid matched by kernel start_time is reaped even after a wrapper execs another binary."""
    proc = sleeper()
    start_time = base._start_time(proc.pid)
    assert start_time is not None
    # Record the wrapper argv the broker originally spawned, not the binary it execed into.
    base._record_pid("duckstation", proc.pid, ["/usr/bin/duckstation-qt", "game.chd"], start_time=start_time)

    killed = base.reap_orphan()

    assert killed is not None
    assert killed["pid"] == proc.pid
    assert proc.wait(timeout=10) == -signal.SIGTERM
    assert not pid_record.exists()


def test_reaping_with_a_mismatched_start_time_leaves_a_recycled_pid_alone(
    pid_record: Path, sleeper: Callable[[], subprocess.Popen[bytes]]
) -> None:
    """A recycled pid with a different kernel start_time is never killed even with matching cmd."""
    proc = sleeper()
    start_time = base._start_time(proc.pid)
    assert start_time is not None
    base._record_pid("fake", proc.pid, SLEEPER_CMD, start_time=start_time + 1)

    assert base.reap_orphan() is None
    assert proc.poll() is None
    assert not pid_record.exists()


def test_reaping_leaves_a_recycled_pid_alone(
    pid_record: Path, sleeper: Callable[[], subprocess.Popen[bytes]]
) -> None:
    """Reaping leaves a recycled pid alone.

    The pid may belong to something else entirely by now, so a record that does not match what is
    running is dropped rather than acted on.
    """
    proc = sleeper()
    base._record_pid("fake", proc.pid, ["/usr/bin/some-other-emulator"])

    assert base.reap_orphan() is None
    assert proc.poll() is None
    assert not pid_record.exists()


def test_reaping_leaves_a_pid_that_leads_no_process_group_alone(pid_record: Path) -> None:
    """Reaping leaves a pid that leads no process group alone.

    Emulators are spawned into their own session, so a recorded pid that is not a group leader is
    not the emulator, and killing its group would take down whatever unrelated process tree it
    belongs to.
    """
    parent = subprocess.Popen(["/bin/sh", "-c", "sleep 60; true"], start_new_session=True)
    try:
        deadline = time.monotonic() + 5.0
        child = None
        while child is None and time.monotonic() < deadline:
            child = _child_of(parent.pid)
            if child is None:
                time.sleep(0.1)
        assert child is not None
        base._record_pid("fake", child, base._cmdline(child))

        assert base.reap_orphan() is None
        assert parent.poll() is None
        assert not pid_record.exists()
    finally:
        parent.kill()
        parent.wait()


def test_reaping_a_record_that_names_no_command_does_nothing(
    pid_record: Path, sleeper: Callable[[], subprocess.Popen[bytes]]
) -> None:
    """Reaping a record that names no command does nothing.

    An empty cmd matches the empty cmdline every dead pid reports, so a record that cannot identify
    its process must not be acted on.
    """
    proc = sleeper()
    pid_record.write_text(json.dumps({"name": "fake", "pid": proc.pid}))

    assert base.reap_orphan() is None
    assert proc.poll() is None
    assert not pid_record.exists()


def test_reaping_with_nothing_recorded_does_nothing(pid_record: Path) -> None:
    """Reaping with nothing recorded does nothing."""
    assert base.reap_orphan() is None


def test_a_graceful_exit_clears_the_record_the_same_as_a_kill(pid_record: Path) -> None:
    """A graceful exit clears the record the same as a kill.

    The emulators that quit over their own control channel never reach the kill path, so they have
    to drop the record themselves.
    """
    emu = emulators.get_emulator("shadps4")
    cmd = ["/bin/sh", "-c", "read line"]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, start_new_session=True)
    emu._proc = proc
    base._record_pid("shadps4", proc.pid, cmd)

    emu.stop()

    assert proc.wait(timeout=10) == 0
    assert not pid_record.exists()


def test_stopping_clears_the_record_so_the_next_launch_reaps_nothing(
    pid_record: Path, sleeper: Callable[[], subprocess.Popen[bytes]]
) -> None:
    """Stopping clears the record so the next launch reaps nothing.

    A clean stop has to take the record with it: leaving it behind would have the next activate
    hunting a pid nobody owns.
    """
    emu = emulators.Emulator()
    emu._proc = sleeper()
    base._record_pid("fake", emu._proc.pid, SLEEPER_CMD)

    emu.stop()

    assert not pid_record.exists()


def test_a_sigkill_escalation_is_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A process that outlasts its SIGTERM grace gets SIGKILL, and the escalation is logged.

    A modal holding SIGTERM off looks like a slow shutdown from the outside; the warning is the
    only trace of why a stop took the whole grace period.
    """

    class _Stubborn:
        pid = 4242

        def __init__(self) -> None:
            self.waits = 0

        def poll(self) -> Optional[int]:
            return None

        def wait(self, timeout: Optional[float] = None) -> int:
            self.waits += 1
            if self.waits == 1:
                raise subprocess.TimeoutExpired(cmd="stubborn", timeout=timeout or 0)
            return -9

    sent: list[int] = []
    monkeypatch.setattr(base.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(base.os, "killpg", lambda pgid, sig: sent.append(sig))
    monkeypatch.setattr(base.Emulator, "_forget", lambda self: None)
    emu = emulators.Emulator()
    emu._proc = _Stubborn()  # type: ignore[assignment]

    with caplog.at_level("WARNING"):
        emu.stop()

    assert sent == [signal.SIGTERM, signal.SIGKILL]
    assert any("escalating to SIGKILL" in r.getMessage() for r in caplog.records)


def test_an_emulator_does_not_support_disc_swap_by_default() -> None:
    """An emulator does not support disc swap by default."""
    assert base.Emulator.supports_disc_swap is False


def test_swapping_a_disc_on_the_base_class_is_not_implemented() -> None:
    """Swapping a disc on the base class is not implemented."""
    with pytest.raises(NotImplementedError):
        base.Emulator().swap_disc(Path("/romm/game/disc2.chd"))


def test_the_launch_env_strips_named_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    """The launch env strips named secrets."""
    monkeypatch.setenv("BROKER_SECRET", "s3cret")
    monkeypatch.setenv("SELKIES_MASTER_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_TOKEN", "gh")

    env = base.base_launch_env()

    assert "BROKER_SECRET" not in env
    assert "SELKIES_MASTER_TOKEN" not in env
    assert "GITHUB_TOKEN" not in env


@pytest.mark.parametrize(
    "name", ["SOME_API_SECRET", "OAUTH_TOKEN", "DB_PASSWORD", "AWS_ACCESS_KEY"]
)
def test_the_launch_env_strips_anything_secret_shaped(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """The launch env strips anything secret-shaped."""
    monkeypatch.setenv(name, "sensitive")

    assert name not in base.base_launch_env()


def test_the_launch_env_keeps_ordinary_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    """The launch env keeps ordinary variables."""
    monkeypatch.setenv("SOME_HARMLESS_VAR", "keep-me")

    assert base.base_launch_env()["SOME_HARMLESS_VAR"] == "keep-me"


def _write_session_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, text: str, available: bool = True
) -> None:
    """Put a selkies session environment where the launch env reads it.

    Args:
        monkeypatch: Pytest's attribute patcher, undone when the test ends.
        tmp_path: The per-test temporary directory.
        text: The file's contents.
        available: Whether selkies counts as having the session mode API.
    """
    path = tmp_path / "selkies-session-env.json"
    path.write_text(text)
    monkeypatch.setattr(base, "SESSION_ENV_FILE", path)
    monkeypatch.setattr(base.selkies, "session_api_available", available)


def test_the_launch_env_takes_what_it_lacks_from_the_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The session fills gaps without overriding variables or adding secrets."""
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
    monkeypatch.delenv("SELKIES_MASTER_TOKEN", raising=False)
    monkeypatch.setenv("TZ", "Etc/UTC")
    session_env = {
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/bus",
        "TZ": "Other/Zone",
        "SELKIES_MASTER_TOKEN": "tok",
        "NOT_A_STRING": 1,
    }
    _write_session_env(monkeypatch, tmp_path, json.dumps(session_env))

    env = base.base_launch_env()

    assert env["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/bus"
    assert env["TZ"] == "Etc/UTC"
    assert "SELKIES_MASTER_TOKEN" not in env
    assert "NOT_A_STRING" not in env


def test_the_launch_env_takes_the_displays_from_the_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The session's own displays win over the fallbacks and whatever the broker inherited."""
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-1")
    monkeypatch.setenv("DISPLAY", ":1")
    _write_session_env(monkeypatch, tmp_path, json.dumps({"WAYLAND_DISPLAY": "wayland-5", "DISPLAY": ":7"}))

    env = base.base_launch_env()

    assert env["WAYLAND_DISPLAY"] == "wayland-5"
    assert env["DISPLAY"] == ":7"


@pytest.mark.parametrize("session_env", [{}, {"WAYLAND_DISPLAY": "", "DISPLAY": ""}])
def test_the_launch_env_falls_back_when_the_session_names_no_displays(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, session_env: dict[str, str]
) -> None:
    """A session file without (or with empty) display variables leaves the fallbacks in place.

    Args:
        monkeypatch: Pytest's attribute patcher, undone when the test ends.
        tmp_path: The per-test temporary directory.
        session_env: The session file's contents.
    """
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-1")
    monkeypatch.setenv("DISPLAY", ":1")
    _write_session_env(monkeypatch, tmp_path, json.dumps(session_env))

    env = base.base_launch_env()

    assert env["WAYLAND_DISPLAY"] == "wayland-0"
    assert env["DISPLAY"] == ":0"


def test_the_launch_env_ignores_leftover_session_displays(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Without the session mode API the displays are the fallbacks, whatever the stale file says."""
    _write_session_env(
        monkeypatch, tmp_path, json.dumps({"WAYLAND_DISPLAY": "wayland-5", "DISPLAY": ":7"}), available=False
    )

    env = base.base_launch_env()

    assert env["WAYLAND_DISPLAY"] == "wayland-0"
    assert env["DISPLAY"] == ":0"


_INTERPOSER = "/usr/lib/selkies_input_interposer.so"
_FAKE_UDEV = "/opt/lib/libudev.so.1.0.0-fake"


def test_the_launch_env_keeps_the_session_preload(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The session's preloads reach the app when the broker carries none."""
    monkeypatch.delenv("LD_PRELOAD", raising=False)
    _write_session_env(monkeypatch, tmp_path, json.dumps({"LD_PRELOAD": f"{_INTERPOSER}:{_FAKE_UDEV}"}))

    assert base.base_launch_env()["LD_PRELOAD"] == f"{_INTERPOSER}:{_FAKE_UDEV}"


def test_the_launch_env_merges_the_session_and_broker_preloads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The broker's own preload is added after the session's, not in place of it, without repeats."""
    monkeypatch.setenv("LD_PRELOAD", f"/usr/lib/libbroker.so {_INTERPOSER}")
    _write_session_env(monkeypatch, tmp_path, json.dumps({"LD_PRELOAD": f"{_INTERPOSER} {_FAKE_UDEV}"}))

    env = base.base_launch_env()

    assert env["LD_PRELOAD"] == f"{_INTERPOSER}:{_FAKE_UDEV}:/usr/lib/libbroker.so"


def test_the_launch_env_keeps_the_broker_preload_without_the_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Without the session mode API only the broker's own preload is used."""
    monkeypatch.setenv("LD_PRELOAD", "/usr/lib/libbroker.so")
    _write_session_env(monkeypatch, tmp_path, json.dumps({"LD_PRELOAD": _INTERPOSER}), available=False)

    assert base.base_launch_env()["LD_PRELOAD"] == "/usr/lib/libbroker.so"


def test_the_launch_env_sets_no_empty_preload(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No preload on either side leaves `LD_PRELOAD` out rather than set empty."""
    monkeypatch.setenv("LD_PRELOAD", " : ")
    _write_session_env(monkeypatch, tmp_path, json.dumps({"LD_PRELOAD": ""}))

    assert "LD_PRELOAD" not in base.base_launch_env()


def test_the_launch_env_takes_no_secrets_from_the_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Secret-shaped variables in the session file are stripped alongside the displays and preload."""
    for name in ("BROKER_SECRET", "SELKIES_MASTER_TOKEN", "SOME_API_KEY", "DB_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    session_env = {
        "BROKER_SECRET": "s",
        "SELKIES_MASTER_TOKEN": "t",
        "SOME_API_KEY": "k",
        "DB_PASSWORD": "p",
        "DISPLAY": ":7",
        "LD_PRELOAD": _INTERPOSER,
    }
    _write_session_env(monkeypatch, tmp_path, json.dumps(session_env))

    env = base.base_launch_env()

    assert not {"BROKER_SECRET", "SELKIES_MASTER_TOKEN", "SOME_API_KEY", "DB_PASSWORD"} & env.keys()
    assert env["DISPLAY"] == ":7"
    assert _INTERPOSER in env["LD_PRELOAD"].split(":")


def test_the_launch_env_ignores_a_leftover_session_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The session environment is ignored without the session mode API."""
    monkeypatch.delenv("PULSE_SERVER", raising=False)
    _write_session_env(monkeypatch, tmp_path, '{"PULSE_SERVER": "unix:/gone"}', available=False)

    assert "PULSE_SERVER" not in base.base_launch_env()


@pytest.mark.parametrize("text", ["{", "[]"])
def test_the_launch_env_survives_an_unusable_session_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, text: str
) -> None:
    """An unusable session environment does not stop a launch.

    Args:
        monkeypatch: Pytest's attribute patcher, undone when the test ends.
        tmp_path: The per-test temporary directory.
        text: The unusable file contents.
    """
    _write_session_env(monkeypatch, tmp_path, text)

    assert base.base_launch_env()["WAYLAND_DISPLAY"] == "wayland-0"


def test_the_launch_env_omits_wayland_in_an_x11_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An X11 session drops WAYLAND_DISPLAY and uses the X11 display."""
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setenv("DISPLAY", ":1")
    _write_session_env(
        monkeypatch,
        tmp_path,
        json.dumps({"XDG_SESSION_TYPE": "x11", "DISPLAY": ":2", "XAUTHORITY": "/tmp/xauth"}),
    )

    env = base.base_launch_env()

    assert "WAYLAND_DISPLAY" not in env
    assert env["DISPLAY"] == ":2"
    assert env["XAUTHORITY"] == "/tmp/xauth"


@pytest.mark.parametrize(
    ("var", "value"),
    [("PIXELFLUX_WAYLAND", "false"), ("SELKIES_WAYLAND", "false|locked")],
)
def test_the_launch_env_queues_x11_off_container_wayland_flags(
    monkeypatch: pytest.MonkeyPatch, var: str, value: str
) -> None:
    """With Wayland turned off in container env, WAYLAND_DISPLAY is omitted and DISPLAY is kept."""
    monkeypatch.delenv("SELKIES_WAYLAND", raising=False)
    monkeypatch.delenv("PIXELFLUX_WAYLAND", raising=False)
    monkeypatch.setenv(var, value)
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setenv("DISPLAY", ":1")

    env = base.base_launch_env()

    assert "WAYLAND_DISPLAY" not in env
    assert env["DISPLAY"] == ":1"


def test_the_launch_env_merges_session_path_entries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Session PATH directories such as ~/.local/bin survive beside the broker's own PATH."""
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    _write_session_env(monkeypatch, tmp_path, json.dumps({"PATH": "/config/.local/bin:/usr/bin"}))

    parts = base.base_launch_env()["PATH"].split(":")

    assert "/config/.local/bin" in parts
    assert "/usr/games" in parts
    assert parts.count("/usr/bin") == 1


def test_the_launch_env_points_at_the_fallback_displays(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the session API the launch env names the fallback displays, whatever the broker inherited."""
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-1")
    monkeypatch.setenv("DISPLAY", ":1")

    env = base.base_launch_env()

    assert env["WAYLAND_DISPLAY"] == "wayland-0"
    assert env["DISPLAY"] == ":0"


def test_the_launch_env_points_qt_audio_at_pulseaudio(monkeypatch: pytest.MonkeyPatch) -> None:
    """The launch env sends Qt audio to the container's PulseAudio, whatever the broker inherited."""
    monkeypatch.setenv("QT_AUDIO_BACKEND", "pipewire")

    assert base.base_launch_env()["QT_AUDIO_BACKEND"] == "pulseaudio"


_IMPORTING: frozenset[str] = frozenset(
    {
        "azahar",
        "cemu",
        "dolphin",
        "duckstation",
        "eden",
        "flycast",
        "lichii",
        "pcsx2",
        "ppsspp",
        "retroarch",
        "rpcs3",
        "scummvm",
        "shadps4",
        "xbased",
        "xemu",
        "xenia",
    }
)
"""The emulators that accept declared imports; every other one inherits the refusing base hooks."""


@pytest.mark.parametrize("name", sorted(set(emulators.REGISTRY) - _IMPORTING))
def test_an_emulator_without_import_support_accepts_nothing(name: str) -> None:
    """An emulator that has not opted in declares an empty spec.

    Args:
        name: The registry name.
    """
    emu = emulators.get_emulator(name)
    assert emu is not None

    assert emu.import_spec().kinds == ()


@pytest.mark.parametrize("name", sorted(set(emulators.REGISTRY) - _IMPORTING))
def test_an_emulator_without_import_support_keeps_the_base_hooks(name: str) -> None:
    """An emulator that has not opted in inherits the base import hooks, which refuse everything.

    The behavioural test below only reaches the kind gate, so an override past
    it, or a platform-dependent spec, would slip by it. An emulator that gains
    real hooks moves into `_IMPORTING`.

    Args:
        name: The registry name.
    """
    emu = emulators.get_emulator(name)
    assert emu is not None

    for hook in ("import_spec", "place_import", "validate_import_plan", "identity_source"):
        assert getattr(type(emu), hook) is getattr(base.Emulator, hook), f"{name} overrides {hook}"


@pytest.mark.parametrize("name", sorted(set(emulators.REGISTRY) - _IMPORTING))
def test_an_emulator_without_import_support_refuses_a_declared_import(name: str) -> None:
    """Preflight refuses each member with `kind_not_accepted`.

    Args:
        name: The registry name.
    """
    emu = emulators.get_emulator(name)
    assert emu is not None
    body = import_zip({".import/save/a.sav": b"x"})

    result = preflight_import(emu, body, rom_file=None)

    assert [(r.reason, r.member) for r in result.refusals] == [("kind_not_accepted", ".import/save/a.sav")]
    assert result.placements == ()


@pytest.mark.parametrize("name", sorted(_IMPORTING))
def test_an_importing_emulator_places_members_itself(name: str) -> None:
    """An emulator listed as importing overrides the spec and placement hooks.

    Guards the list itself: a name left in it after its hooks were removed
    would otherwise escape every test above.

    Args:
        name: The registry name.
    """
    emu = emulators.get_emulator(name)
    assert emu is not None

    for hook in ("import_spec", "place_import"):
        assert getattr(type(emu), hook) is not getattr(base.Emulator, hook), f"{name} inherits {hook}"


@pytest.mark.parametrize("name", sorted(emulators.REGISTRY))
def test_restore_subtrees_covers_every_save_subtree(name: str) -> None:
    """Whatever a restore may write into includes every subtree a dump ships.

    Args:
        name: The registry name.
    """
    emu = emulators.get_emulator(name)
    assert emu is not None

    assert set(emu.save_subtrees) <= set(emu.restore_subtrees) | {
        s for s in emu.save_subtrees if any(s.startswith(r + "/") for r in emu.restore_subtrees)
    }


@pytest.mark.parametrize("name", sorted(emulators.REGISTRY))
def test_a_retired_subtree_shares_nothing_with_the_save_set(name: str) -> None:
    """A restore drops whatever sits under a retired subtree, so one must not reach a live save.

    Args:
        name: The registry name.
    """
    emu = emulators.get_emulator(name)
    assert emu is not None
    live = (*emu.save_subtrees, *emu.restore_subtrees)

    for retired in emu.retired_subtrees:
        assert not any(
            base._under_subtree(s, retired) or base._under_subtree(retired, s) for s in live
        ), f"{name} retires {retired}"


@pytest.mark.parametrize("name", sorted(emulators.REGISTRY))
def test_only_rpcs3_declares_a_link_root(name: str) -> None:
    """A link root widens what a restore may write through, so each one is deliberate.

    Args:
        name: The registry name.
    """
    emu = emulators.get_emulator(name)
    assert emu is not None

    assert bool(emu.link_roots) is (name == "rpcs3")


def _spec_cases() -> list[tuple[str, Optional[str]]]:
    """List every registry emulator once, then RetroArch once per platform and Dolphin once per console.

    RetroArch's spec depends on the loaded platform, so each mapped slug is
    checked on its own, and so is one no table maps. Dolphin's spec depends
    on it too: GameCube and Wii each declare their own kinds.

    Returns:
        `(name, platform)` pairs; the platform is None except in RetroArch's and Dolphin's extra cases.
    """
    cases: list[tuple[str, Optional[str]]] = [(name, None) for name in sorted(emulators.REGISTRY)]
    cases += [("retroarch", slug) for slug in sorted(retroarch.PLATFORMS)]
    cases.append(("retroarch", "not-a-platform"))
    cases += [("dolphin", "ngc"), ("dolphin", "wii")]
    return cases


def _on(name: str, platform: Optional[str]) -> base.Emulator:
    """Build a registry emulator with a platform loaded, as discovery does.

    Args:
        name: The registry name.
        platform: The RomM platform slug, or None.

    Returns:
        A fresh instance.
    """
    emu = emulators.get_emulator(name)
    assert emu is not None
    emu.platform = platform
    return emu


@pytest.mark.parametrize(("name", "platform"), _spec_cases())
def test_a_state_kind_rides_the_archive_and_waits_for_a_resume_slot(
    name: str, platform: Optional[str]
) -> None:
    """A declared state rides the archive, at most one per archive, and needs `save.resume_slot`.

    An archive state resumes through the slot the broker saves into on exit,
    so it needs no mid-session states: Flycast and DuckStation take one with
    `supports_states` off. Counting the archive's own state keeps two states
    from competing for that one slot.

    Args:
        name: The registry name.
        platform: The loaded platform.
    """
    spec = _on(name, platform).import_spec()
    state = spec.kind("state")

    assert (state is not None) == (spec.state_channel == "archive")
    if state is not None:
        assert (state.requires_resume_slot, state.max_members, state.counts_v1) == (True, 1, True)


@pytest.mark.parametrize(("name", "platform"), _spec_cases())
def test_a_push_state_channel_needs_mid_session_states(name: str, platform: Optional[str]) -> None:
    """An emulator only sends states to the push route when that route can take them.

    `state_uses_push` tells RomM to send the state to
    PUT /api/session/state-file after activate, and that route answers 400
    when `supports_states` is off.

    Args:
        name: The registry name.
        platform: The loaded platform.
    """
    emu = _on(name, platform)

    assert emu.import_spec().state_channel != "push" or emu.supports_states


@pytest.mark.parametrize(("name", "platform"), _spec_cases())
def test_each_kind_is_declared_once_and_only_a_state_needs_a_resume_slot(
    name: str, platform: Optional[str]
) -> None:
    """A spec declares each kind at most once, and only its state waits for a resume slot.

    `ImportSpec.kind` answers the first declaration, so a second one would be
    listed by discovery and never used.

    Args:
        name: The registry name.
        platform: The loaded platform.
    """
    kinds = _on(name, platform).import_spec().kinds

    assert len({k.kind for k in kinds}) == len(kinds)
    assert all(k.requires_resume_slot == (k.kind == "state") for k in kinds)


@pytest.mark.parametrize(("name", "platform"), _spec_cases())
def test_a_spec_names_no_card_subtree_but_the_emulators_own(name: str, platform: Optional[str]) -> None:
    """Discovery's `card_subtree` is either absent or the subtree the restore leaves out.

    The restore leaves out `memory_card_subtree` when the card is synced on
    its own routes. A spec naming any other subtree would tell RomM the card
    lives somewhere the broker does not treat as one.

    Args:
        name: The registry name.
        platform: The loaded platform.
    """
    emu = _on(name, platform)

    assert emu.import_spec().card_subtree in (None, emu.memory_card_subtree)


@pytest.mark.parametrize(("name", "platform"), _spec_cases())
def test_only_a_declared_kind_reaches_place_import(
    monkeypatch: pytest.MonkeyPatch, name: str, platform: Optional[str]
) -> None:
    """The kind gate stops every undeclared kind before the emulator's own hook sees it.

    A hook is written for the kinds its spec declares, so a member of any
    other kind must never reach it. A state on a push channel is pointed at
    the push route; every other undeclared member answers
    `kind_not_accepted`.

    Args:
        monkeypatch: Pytest's attribute patcher.
        name: The registry name.
        platform: The loaded platform.
    """
    emu = _on(name, platform)
    declared = emu.import_spec()
    seen: list[str] = []

    def spy(
        member: imports.ImportMember, spec: imports.ImportSpec, ctx: imports.ImportCtx
    ) -> imports.ImportRefusal:
        """Record the member's kind and refuse it.

        Args:
            member: The member that got past the kind gate.
            spec: The emulator's spec.
            ctx: The launch context.

        Returns:
            An `unrecognised_layout` refusal, so nothing is placed.
        """
        seen.append(member.kind)
        return imports.ImportRefusal("unrecognised_layout", member.name, None)

    monkeypatch.setattr(emu, "place_import", spy)
    members = [".import/save/Game.srm", ".import/state/Game.state", ".import/memcard/Game.mcd"]
    body = import_zip({m: b"x" for m in members})

    result = preflight_import(emu, body, rom_file=None, resume_slot=emu.state_slot)

    expected = []
    for m in members:
        kind = m.split("/")[1]
        if declared.kind(kind) is not None:
            expected.append((m, "unrecognised_layout"))
        elif kind == "state" and declared.state_channel == "push":
            expected.append((m, "state_uses_push"))
        else:
            expected.append((m, "kind_not_accepted"))
    assert sorted(seen) == sorted(k.kind for k in declared.kinds)
    assert sorted((r.member, r.reason) for r in result.refusals) == sorted(expected)


@pytest.mark.parametrize("name", ["duckstation", "flycast"])
def test_a_flat_card_is_an_ordinary_save(name: str) -> None:
    """Flycast and DuckStation keep their cards among the saves, not on the memory card routes.

    Each card is a file in a save subtree, so an imported card is restored
    with the rest of the archive, and syncing the card separately never
    turns it away as `memcard_synced_separately`.

    Args:
        name: The registry name.
    """
    emu = _on(name, None)

    assert (emu.memory_card_subtree, emu.import_spec().card_subtree) == (None, None)


_EXAMPLE_PLATFORM: dict[str, str] = {
    "azahar": "3ds",
    "cemu": "wiiu",
    "dolphin": "ngc",
    "duckstation": "psx",
    "eden": "switch",
    "flycast": "dc",
    "lichii": "switch-2",
    "pcsx2": "ps2",
    "ppsspp": "psp",
    "retroarch": "gb",
    "rpcs3": "ps3",
    "scummvm": "scummvm",
    "shadps4": "ps4",
    "xbased": "xbox",
    "xemu": "xbox",
    "xenia": "xbox360",
}
"""The platform each importing emulator's examples below are placed on."""

_AZAHAR_SAVE = (
    f".import/save/sdmc/Nintendo 3DS/{'0' * 32}/{'0' * 32}/title/00040000/00033500/data/00000001.sav"
)
"""A title save on an SD card, in Azahar's own layout."""

_EDEN_DEVICE_SAVE = f".import/save/nand/user/save/{'0' * 16}/{'0' * 32}/0100000000010000/save.bin"
"""A device save unit's file, the one Eden shape that needs no profile store beside it."""

_EXAMPLES: list[tuple[str, str, bytes]] = [
    ("azahar", _AZAHAR_SAVE, b"progress"),
    ("cemu", ".import/save/usr/save/00050000/1010EC00/user/80000001/slot0.dat", b"save"),
    ("dolphin", ".import/save/USA/Card A/01-GZLE-zelda.gci", b"GZLE01" + bytes(0x40 - 6 + 0x2000)),
    ("dolphin", ".import/memcard/USA/Card A/01-GZLE-zelda.gci", b"GZLE01" + bytes(0x40 - 6 + 0x2000)),
    ("dolphin", ".import/state/GZLE01.s01", b"GZLE01" + b"progress"),
    ("duckstation", ".import/save/card.mcd", bytes(131072)),
    ("duckstation", ".import/memcard/card.mcr", bytes(131072)),
    ("duckstation", ".import/state/SLUS-00594_resume.sav", b"progress"),
    ("eden", _EDEN_DEVICE_SAVE, b"save"),
    ("lichii", _EDEN_DEVICE_SAVE, b"save"),
    ("flycast", ".import/save/vmu_save_B2.bin", bytes(131072)),
    ("flycast", ".import/save/dc_nvmem.bin", b"flash"),
    ("flycast", ".import/memcard/card.bin", bytes(131072)),
    ("flycast", ".import/state/Game.state", b"progress"),
    ("pcsx2", ".import/save/mycard/_pcsx2_superblock", b"sb"),
    ("pcsx2", ".import/memcard/mycard/_pcsx2_superblock", b"sb"),
    ("ppsspp", ".import/save/ULUS10041DATA00/PARAM.SFO", b"sfo"),
    ("ppsspp", ".import/state/ULUS10041_1.00_1.ppst", b"progress"),
    ("rpcs3", ".import/save/home/00000001/savedata/BLUS30443-AUTOSAVE/PARAM.SFO", b"sfo"),
    ("rpcs3", ".import/save/PS3/SAVEDATA/BLES00001-SAVE/PARAM.SFO", b"sfo"),
    ("rpcs3", ".import/state/BLUS30443_1.SAVESTAT", b"progress"),
    ("scummvm", ".import/save/monkey.003", b"save"),
    ("scummvm", ".import/state/monkey.s02", b"progress"),
    ("retroarch", ".import/save/Game.srm", b"sram"),
    ("shadps4", ".import/save/CUSA12345/SAVE00/data.bin", b"progress"),
    ("xbased", ".import/save/UDATA/4D530064/TitleMeta.xbx", b"meta"),
    ("xemu", ".import/save/UDATA/4D530064/TitleMeta.xbx", b"meta"),
    ("xenia", ".import/save/content/E0FFFFFFFFFFFFFF/4D5307E6/00000001/SAVEGAME/savedata.bin", b"save"),
    ("xenia", ".import/save/content/E0FFFFFFFFFFFFFF/4D5307E6/Headers/00000001/SAVEGAME", b"header"),
]
"""One member each importing emulator accepts, for every kind it accepts on its example platform."""


def _seed_xenia(emu: base.Emulator) -> None:
    """Sign a profile into the emulator's patched storage root, as the desktop launcher does.

    Args:
        emu: The Xenia instance whose `save_root` the test patched.
    """
    emu.save_root.mkdir(parents=True, exist_ok=True)
    (emu.save_root / xenia.CONFIG_NAME).write_text('logged_profile_slot_0_xuid = "E000123456789ABC"\n')


_EXAMPLE_ROM: dict[str, imports.RomRef] = {
    "azahar": imports.RomRef(1, "Game", "3ds", title_id="0004000000033500", save_target="00040000/00033500"),
    "cemu": imports.RomRef(1, "Game", "wiiu", title_id="1010EC00"),
    "eden": imports.RomRef(1, "Game", "switch", title_id="0100000000010000"),
    "lichii": imports.RomRef(1, "Game", "switch-2", title_id="0100000000010000"),
    "xbased": imports.RomRef(1, "Game", "xbox", title_id="4D530064"),
    "xemu": imports.RomRef(1, "Game", "xbox", title_id="4D530064"),
    "xenia": imports.RomRef(1, "Game", "xbox360", title_id="4D5307E6"),
}
"""The rom RomM would name for an emulator's examples, where the emulator needs a session id."""

_EXAMPLE_SEED: dict[str, Callable[[base.Emulator], None]] = {"xenia": _seed_xenia}
"""What an emulator's hook reads before launch, written into the emulator's patched `save_root`."""

_EXAMPLE_ROM_FILE: dict[str, Callable[[Path], Path]] = {"xbased": xiso, "xemu": xiso}
"""How to write the rom file, where the emulator reads the session's id off it rather than RomM's."""


def test_every_accepted_kind_has_an_example() -> None:
    """Each kind an importing emulator can place has an example in `_EXAMPLES`.

    A kind with shapes on the example platform is one the emulator places,
    so a newly accepted kind fails here until it has an example.
    """
    assert set(_EXAMPLE_PLATFORM) == _IMPORTING
    accepted = {
        (name, k.kind)
        for name, platform in _EXAMPLE_PLATFORM.items()
        for k in _on(name, platform).import_spec().kinds
        if k.shapes
    }

    assert accepted == {(name, member.split("/")[1]) for name, member, _ in _EXAMPLES}


def _example_serial(rom: Path) -> Optional[str]:
    """Answer the title id every example boot target carries.

    Args:
        rom: The boot target, ignored.

    Returns:
        A fixed PS3 title id.
    """
    return "BLUS30443"


def _arrange(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str) -> None:
    """Give an example's emulator what its hooks read beyond the member itself.

    Args:
        monkeypatch: Pytest's attribute patcher.
        tmp_path: Per-test scratch directory, holding the example boot target `Game.bin`.
        name: The registry name.
    """
    if name == "rpcs3":
        monkeypatch.setattr(rpcs3, "_rom_title_id", _example_serial)
    if name == "scummvm":
        ini = tmp_path / "scummvm.ini"
        ini.write_text(f"[monkey]\ngameid=monkey\npath={tmp_path / 'Game.bin'}\n")
        monkeypatch.setattr(scummvm, "INI_PATH", ini)
        monkeypatch.setattr(scummvm, "CONFIG_DIR", tmp_path)


@pytest.mark.parametrize(("name", "member", "data"), _EXAMPLES)
def test_an_accepted_member_lands_inside_the_save_tree(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str, member: str, data: bytes
) -> None:
    """An accepted member, and every sidecar it brings, lands strictly inside a restored subtree.

    `check_plan` holds a member's own destination to the save tree, but not
    its sidecars. A sidecar written outside the tree is never shipped by the
    exit dump, so it is lost with the session, and never cleared, so it
    outlives it. An emulator that needs a session id or a config file gets them from `_EXAMPLE_ROM`
    and `_EXAMPLE_SEED`.

    Args:
        monkeypatch: Pytest's attribute patcher.
        tmp_path: Per-test scratch directory.
        name: The registry name.
        member: The import member.
        data: Its bytes.
    """
    emu = _on(name, _EXAMPLE_PLATFORM[name])
    _arrange(monkeypatch, tmp_path, name)
    monkeypatch.setattr(emu, "save_root", tmp_path / "data")
    seed = _EXAMPLE_SEED.get(name)
    if seed is not None:
        seed(emu)
    rom = tmp_path / "Game.bin"
    write_rom = _EXAMPLE_ROM_FILE.get(name)
    if write_rom is None:
        rom.write_bytes(b"rom")
    else:
        write_rom(rom)

    result = preflight_import(
        emu,
        import_zip({member: data}),
        rom_file=rom,
        resume_slot=emu.state_slot,
        rom=_EXAMPLE_ROM.get(name),
    )

    assert result.refusals == ()
    assert [p.member.name for p in result.placements] == [member]
    subtrees = tuple(emu.restore_subtrees)
    for placement in result.placements:
        for dest in (placement.dest, *(d for d, _ in placement.sidecars)):
            assert saves.under_subtrees(dest, subtrees), dest


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Game.rvz", 1),
        ("Game (Disc 2).rvz", 2),
        ("Game.disc3.iso", 3),
        ("Game.disk3.iso", 3),
        ("Game_cd-4.iso", 4),
        # A digit elsewhere in the name is not a disc number.
        ("Sonic Adventure 2.gcm", 1),
        ("Game (Disc 0).iso", 1),
    ],
)
def test_disc_number_reads_only_a_disc_marker(name: str, expected: int) -> None:
    """The disc number comes from an explicit disc marker, not any digit in the name."""
    assert base.disc_number(Path(name)) == expected


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Game [Update v1.2].nsp", True),
        ("Game (UPD).cia", True),
        ("Game_DLC_Pack.nsp", True),
        ("Game-patch-1.01.pkg", True),
        ("Updates/Game.wua", False),
        ("Update/Game.wua", True),
        ("DLC/Costume.nsp", True),
        ("Patch/Fix.iso", True),
        # Word boundaries keep ordinary titles containing the substrings out.
        ("Super Mario Odyssey.xci", False),
        ("Dispatcher.iso", False),
        ("Updated Edition.iso", False),
        ("Game.iso", False),
    ],
)
def test_addon_re_matches_only_update_dlc_or_patch_markers(name: str, expected: bool) -> None:
    """Shared ADDON_RE recognizes update, upd, dlc and patch markers on word boundaries."""
    assert bool(base.ADDON_RE.search(name)) is expected


@pytest.mark.parametrize(
    ("rel", "expected"),
    [
        ("game.iso", False),
        ("sub/game.iso", False),
        ("sub/inner/game.iso", False),
        (".game.iso", True),
        (".snapshot/old.iso", True),
        (".Trash-1000/files/game.iso", True),
        ("sub/.hidden/game.iso", True),
        ("sub/.game.iso", True),
    ],
)
def test_has_hidden_part_catches_dotfiles_and_hidden_subfolders(rel: str, expected: bool) -> None:
    """Any dot-prefixed segment in a relative path marks the path as hidden."""
    assert base.has_hidden_part(Path(rel)) is expected


def test_search_rom_folder_skips_hidden_files_and_subfolders(tmp_path: Path) -> None:
    """Dotfiles and candidates inside hidden subfolders are omitted, even under a hidden parent root."""
    folder = tmp_path / ".hidden_mount" / "MyGame"
    folder.mkdir(parents=True)
    visible = folder / "game.iso"
    visible.write_bytes(b"a")
    nested = folder / "disc1" / "track.iso"
    nested.parent.mkdir()
    nested.write_bytes(b"b")
    (folder / ".dotfile.iso").write_bytes(b"c")
    snap = folder / ".snapshot" / "old.iso"
    snap.parent.mkdir()
    snap.write_bytes(b"d")
    trash = folder / ".Trash-1000" / "big.iso"
    trash.parent.mkdir()
    trash.write_bytes(b"e")

    found = base.search_rom_folder(folder)

    assert visible in found
    assert nested in found
    assert (folder / ".dotfile.iso") not in found
    assert snap not in found
    assert trash not in found


def test_search_rom_folder_keeps_other_patterns_when_one_glob_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An OSError on one pattern logs a warning and preserves what the other patterns found."""
    folder = tmp_path / "MyGame"
    folder.mkdir()
    top = folder / "game.iso"
    top.write_bytes(b"a")
    real_glob = Path.glob

    def flaky_glob(self: Path, pattern: str) -> object:
        if pattern == "*/*":
            raise OSError("permission denied")
        return real_glob(self, pattern)

    monkeypatch.setattr(Path, "glob", flaky_glob)

    with caplog.at_level("WARNING"):
        found = base.search_rom_folder(folder)

    assert top in found
    assert "rom search of" in caplog.text
    assert "permission denied" in caplog.text


def _write_rom_fixture(path: Path, *, xbox: bool = False) -> Path:
    """Create a ROM fixture file on disk (valid XISO header when `xbox` is True)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if xbox:
        xiso(path)
    else:
        path.write_bytes(b"rom")
    return path


@pytest.mark.parametrize(
    ("name", "module_name", "hidden_name", "real_name", "platform", "xbox"),
    [
        ("azahar", "azahar", "old.3ds", "game.bin", None, False),
        ("cemu", "cemu", "old.wua", "game.elf", None, False),
        ("dolphin", "dolphin", "old.rvz", "game.iso", None, False),
        ("duckstation", "duckstation", "old.m3u", "game.bin", None, False),
        ("eden", "eden", "old.xci", "game.nro", None, False),
        ("flycast", "flycast", "old.chd", "game.cdi", None, False),
        ("lichii", "lichii", "old.nup", "game.nro", None, False),
        ("pcsx2", "pcsx2", "old.chd", "game.bin", None, False),
        ("ppsspp", "ppsspp", "old.chd", "game.iso", None, False),
        ("retroarch", "retroarch", "old.chd", "game.bin", "psx", False),
        ("rpcs3", "rpcs3", "old.iso", "game.pkg", None, False),
        ("xbased", "xbased", "Game (Disc 1).iso", "Game (Disc 2).iso", None, True),
        ("xemu", "xemu", "Game (Disc 1).iso", "Game (Disc 2).iso", None, False),
        ("xenia", "xenia", "old.iso", "game.xex", None, False),
    ],
)
def test_emulator_rom_pickers_skip_hidden_subfolders(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    module_name: str,
    hidden_name: str,
    real_name: str,
    platform: Optional[str],
    xbox: bool,
) -> None:
    """ROMs under hidden subfolders (.snapshot, .Trash-1000) never outrank or boot as the game."""
    mod = importlib.import_module(f"webstation_broker.emulators.{module_name}")
    rom_root = tmp_path / "roms"
    rom_root.mkdir()
    monkeypatch.setattr(settings, "ROM_ROOT", rom_root)
    if hasattr(mod, "ROM_ROOT"):
        monkeypatch.setattr(mod, "ROM_ROOT", rom_root)

    emu = emulators.get_emulator(name)
    if platform is not None:
        emu.platform = platform

    # A folder holding a higher-ranked copy under .snapshot/ and .Trash-1000/
    # alongside the lower-ranked real game must still pick the real game.
    folder = rom_root / "MyGame"
    snap = _write_rom_fixture(folder / ".snapshot" / hidden_name, xbox=xbox)
    trash = _write_rom_fixture(folder / ".Trash-1000" / hidden_name, xbox=xbox)
    real = _write_rom_fixture(folder / real_name, xbox=xbox)

    assert emu.resolve_rom_file(folder) == real.resolve()

    # The picker helper itself must also reject hidden-subfolder paths passed directly.
    if hasattr(mod, "_pick_rom_file"):
        if name == "retroarch":
            picked = mod._pick_rom_file([snap, trash, real], folder, emu.rom_extensions)
        else:
            picked = mod._pick_rom_file([snap, trash, real], folder)
        assert picked == real.resolve()
    elif hasattr(mod, "_pick_rom"):
        assert mod._pick_rom([snap, trash, real], folder) == real.resolve()

    # A folder holding only hidden-subfolder copies must resolve to None.
    hidden_only = rom_root / "HiddenOnly"
    _write_rom_fixture(hidden_only / ".snapshot" / hidden_name, xbox=xbox)
    _write_rom_fixture(hidden_only / ".Trash-1000" / hidden_name, xbox=xbox)

    assert emu.resolve_rom_file(hidden_only) is None


def test_the_scrubbed_env_strips_secrets_but_leaves_the_displays(monkeypatch: pytest.MonkeyPatch) -> None:
    """Helper tools lose the secrets without being pointed at the session's displays."""
    monkeypatch.setenv("BROKER_SECRET", "s3cret")
    monkeypatch.setenv("OAUTH_TOKEN", "tok")
    monkeypatch.setenv("DISPLAY", ":7")

    env = base.scrubbed_env()

    assert "BROKER_SECRET" not in env
    assert "OAUTH_TOKEN" not in env
    assert env["DISPLAY"] == ":7"


@pytest.mark.parametrize(
    ("module", "call"),
    [
        ("extraction_cache", lambda m: m.run_extractor(["7z", "x", "a.7z"], "7z", 5)),
        ("shadps4", lambda m: m._run_pkg_extractor(Path("a.pkg"), Path("out"))),
        ("pcsx2", lambda m: m._run_step("download", ["curl", "x"], 5)),
    ],
)
def test_helper_tools_never_inherit_the_broker_secret(
    monkeypatch: pytest.MonkeyPatch, module: str, call: Callable[[Any], Any]
) -> None:
    """An extractor or fetch parsing untrusted input gets the scrubbed env, not the broker's own."""
    import importlib

    mod = importlib.import_module(f"webstation_broker.emulators.{module}")
    monkeypatch.setenv("BROKER_SECRET", "s3cret")
    seen: dict[str, Any] = {}

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        seen.update(kwargs)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    call(mod)

    assert seen.get("env") is not None
    assert "BROKER_SECRET" not in seen["env"]
