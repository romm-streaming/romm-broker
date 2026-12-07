"""Flycast ROM resolution, transient -config composition, launch, and exit via a graceful close request."""

import itertools
import subprocess
from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from typing import NoReturn, Optional

import pytest
from fastapi.testclient import TestClient

from webstation_broker.emulators import base, flycast

from .conftest import PREFIX, import_zip, preflight_import, restore_import


@pytest.fixture(autouse=True)
def fast_state_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shrink the shutdown-save poll window so exit tests do not sit on real seconds."""
    monkeypatch.setattr(flycast, "STATE_WAIT", 0.5)
    monkeypatch.setattr(flycast, "STATE_STABLE", 0.0)


@pytest.fixture
def rom_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Provide an isolated ROM library root patched onto flycast.ROM_ROOT."""
    root = tmp_path / "romm"
    root.mkdir()
    monkeypatch.setattr(flycast, "ROM_ROOT", root)
    return root


@pytest.fixture
def data_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Provide an isolated Flycast data dir patched onto flycast.DATA_DIR and the class's save layout."""
    d = tmp_path / "data" / "flycast"
    d.mkdir(parents=True)
    monkeypatch.setattr(flycast, "DATA_DIR", d)
    monkeypatch.setattr(flycast.Flycast, "save_root", d.parent)
    monkeypatch.setattr(flycast.Flycast, "save_subtrees", (d.name,))
    return d


# ── resolve_rom_file / _pick_rom_file ───────────────────────────────────


def test_resolve_takes_a_direct_file_as_given(rom_root: Path) -> None:
    """A direct file path is returned as-is without a directory search."""
    rom = rom_root / "game.chd"
    rom.write_bytes(b"")

    assert flycast.Flycast().resolve_rom_file(rom) == rom


def test_resolve_returns_nothing_for_a_path_that_is_neither_file_nor_folder(rom_root: Path) -> None:
    """A path that is neither a file nor a directory resolves to nothing."""
    missing = rom_root / "nope"

    assert flycast.Flycast().resolve_rom_file(missing) is None


def test_resolve_prefers_chd_over_a_raw_gdi_beside_it(rom_root: Path) -> None:
    """A compressed .chd outranks a raw .gdi beside it."""
    folder = rom_root / "MyGame"
    folder.mkdir()
    (folder / "MyGame.gdi").write_bytes(b"")
    chd = folder / "MyGame.chd"
    chd.write_bytes(b"")

    assert flycast.Flycast().resolve_rom_file(folder) == chd


def test_resolve_prefers_disc_1_over_disc_2_at_the_same_extension_rank(rom_root: Path) -> None:
    """Disc 1 outranks disc 2 when both candidates share an extension."""
    folder = rom_root / "MyGame"
    folder.mkdir()
    disc1 = folder / "MyGame (Disc 1).cdi"
    disc1.write_bytes(b"")
    (folder / "MyGame (Disc 2).cdi").write_bytes(b"")

    assert flycast.Flycast().resolve_rom_file(folder) == disc1


def test_resolve_ignores_dotfiles(rom_root: Path) -> None:
    """Dotfiles are never considered candidate ROMs."""
    folder = rom_root / "MyGame"
    folder.mkdir()
    (folder / ".hidden.chd").write_bytes(b"")

    assert flycast.Flycast().resolve_rom_file(folder) is None


def test_resolve_ignores_extensions_it_does_not_recognize(rom_root: Path) -> None:
    """Files with an unrecognized extension are never considered candidate ROMs."""
    folder = rom_root / "MyGame"
    folder.mkdir()
    (folder / "readme.txt").write_bytes(b"")

    assert flycast.Flycast().resolve_rom_file(folder) is None


def test_resolve_accepts_a_homebrew_elf(rom_root: Path) -> None:
    """A homebrew .elf is accepted as a candidate ROM."""
    folder = rom_root / "MyHomebrew"
    folder.mkdir()
    elf = folder / "MyHomebrew.elf"
    elf.write_bytes(b"")

    assert flycast.Flycast().resolve_rom_file(folder) == elf


def test_resolve_refuses_a_disc_image_that_symlinks_outside_the_rom_root(
    rom_root: Path, tmp_path: Path
) -> None:
    """A disc image symlinking outside ROM_ROOT is refused."""
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.chd"
    secret.write_bytes(b"not a game")
    folder = rom_root / "MyGame"
    folder.mkdir()
    (folder / "MyGame.chd").symlink_to(secret)

    assert flycast.Flycast().resolve_rom_file(folder) is None


def test_resolve_accepts_a_disc_image_that_symlinks_inside_the_rom_root(rom_root: Path) -> None:
    """A disc image symlinking to another location inside ROM_ROOT is accepted."""
    shared = rom_root / "SharedAssets"
    shared.mkdir()
    real = shared / "actual.chd"
    real.write_bytes(b"game data")
    folder = rom_root / "MyGame"
    folder.mkdir()
    link = folder / "MyGame.chd"
    link.symlink_to(real)

    assert flycast.Flycast().resolve_rom_file(folder) == real


def test_resolve_searches_one_level_of_subfolders(rom_root: Path) -> None:
    """A candidate one subfolder deep is found by the search."""
    folder = rom_root / "MyGame"
    sub = folder / "disc"
    sub.mkdir(parents=True)
    rom = sub / "MyGame.chd"
    rom.write_bytes(b"")

    assert flycast.Flycast().resolve_rom_file(folder) == rom


def test_resolve_keeps_the_candidates_it_could_read_when_one_search_pattern_fails(
    rom_root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """One unreadable subdirectory must not report a bootable title as having no boot file."""
    folder = rom_root / "MyGame"
    folder.mkdir()
    rom = folder / "MyGame.chd"
    rom.write_bytes(b"")
    real_glob = Path.glob

    def flaky_glob(self: Path, pattern: str) -> Iterator[Path]:
        if pattern == "*/*":
            raise OSError("permission denied")
        return real_glob(self, pattern)

    monkeypatch.setattr(Path, "glob", flaky_glob)

    with caplog.at_level("WARNING"):
        assert flycast.Flycast().resolve_rom_file(folder) == rom

    assert "rom search" in caplog.text


# ── launch ───────────────────────────────────────────────────────────────


def test_launch_stops_then_spawns(data_dir: Path, rom_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Launch stops any running instance before spawning the new one."""
    order = []
    monkeypatch.setattr(flycast.Flycast, "stop", lambda self: order.append("stop"))

    def fake_spawn(
        self: flycast.Flycast, cmd: list[str], env: dict[str, str], stdin_pipe: bool = False
    ) -> None:
        order.append("spawn")

    monkeypatch.setattr(flycast.Flycast, "_spawn", fake_spawn)
    rom = rom_root / "game.chd"
    rom.write_bytes(b"")

    flycast.Flycast().launch(rom, resume_slot=None)

    assert order == ["stop", "spawn"]


def test_a_launch_sends_flycast_to_the_data_dir_the_broker_dumps(
    data_dir: Path, rom_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The spawned emulator resolves the same data dir the broker archives and restores.

    -config carries settings, not paths, so nothing on the command line names
    the tree. The exported XDG root is the whole of the agreement, and a drift
    means the VMU saves and the savestate are written somewhere the dump never
    looks, which loses saves without reporting anything.
    """
    monkeypatch.setattr(flycast.Flycast, "stop", lambda self: None)
    spawned: dict[str, dict[str, str]] = {}

    def fake_spawn(
        self: flycast.Flycast, cmd: list[str], env: dict[str, str], stdin_pipe: bool = False
    ) -> None:
        spawned["env"] = env

    monkeypatch.setattr(flycast.Flycast, "_spawn", fake_spawn)
    rom = rom_root / "game.chd"
    rom.write_bytes(b"")

    flycast.Flycast().launch(rom, resume_slot=None)

    assert spawned["env"]["SDL_VIDEODRIVER"] == "x11"
    assert Path(spawned["env"]["XDG_DATA_HOME"]) / "flycast" == flycast.DATA_DIR


def test_launch_with_no_resume_slot_omits_autoloadstate(
    data_dir: Path, rom_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Launching with no resume slot omits Dreamcast.AutoLoadState entirely."""
    monkeypatch.setattr(flycast.Flycast, "stop", lambda self: None)
    spawned = {}

    def fake_spawn(
        self: flycast.Flycast, cmd: list[str], env: dict[str, str], stdin_pipe: bool = False
    ) -> None:
        spawned["cmd"] = cmd

    monkeypatch.setattr(flycast.Flycast, "_spawn", fake_spawn)
    rom = rom_root / "game.chd"
    rom.write_bytes(b"")

    flycast.Flycast().launch(rom, resume_slot=None)

    assert spawned["cmd"] == [
        flycast.FLYCAST_BIN,
        "-config",
        "config:Dreamcast.AutoSaveState=yes,config:Dreamcast.SavestateSlot=0,"
        "window:fullscreen=yes",
        str(rom),
    ]


def test_launch_with_a_resume_slot_and_a_state_file_enables_autoloadstate(
    data_dir: Path, rom_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A resume slot with an existing state file enables Dreamcast.AutoLoadState."""
    monkeypatch.setattr(flycast.Flycast, "stop", lambda self: None)
    spawned = {}

    def fake_spawn(
        self: flycast.Flycast, cmd: list[str], env: dict[str, str], stdin_pipe: bool = False
    ) -> None:
        spawned["cmd"] = cmd

    monkeypatch.setattr(flycast.Flycast, "_spawn", fake_spawn)
    rom = rom_root / "game.chd"
    rom.write_bytes(b"")
    (data_dir / "game.state").write_bytes(b"state")

    flycast.Flycast().launch(rom, resume_slot=1)

    cmd = spawned["cmd"]
    assert "config:Dreamcast.AutoLoadState=yes" in cmd[2]


def test_launch_with_a_resume_slot_but_no_state_boots_fresh(
    data_dir: Path, rom_root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A resume slot with no existing state file boots fresh and logs a warning."""
    monkeypatch.setattr(flycast.Flycast, "stop", lambda self: None)
    spawned = {}

    def fake_spawn(
        self: flycast.Flycast, cmd: list[str], env: dict[str, str], stdin_pipe: bool = False
    ) -> None:
        spawned["cmd"] = cmd

    monkeypatch.setattr(flycast.Flycast, "_spawn", fake_spawn)
    rom = rom_root / "game.chd"
    rom.write_bytes(b"")

    with caplog.at_level("WARNING"):
        flycast.Flycast().launch(rom, resume_slot=1)

    assert "config:Dreamcast.AutoLoadState=yes" not in spawned["cmd"][2]
    assert "resume requested but no resume state" in caplog.text


def test_launch_with_a_zero_byte_resume_state_boots_fresh(
    data_dir: Path, rom_root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An empty state file is a torn write, not a resume point: booting fresh beats a dead boot."""
    monkeypatch.setattr(flycast.Flycast, "stop", lambda self: None)
    spawned = {}

    def fake_spawn(
        self: flycast.Flycast, cmd: list[str], env: dict[str, str], stdin_pipe: bool = False
    ) -> None:
        spawned["cmd"] = cmd

    monkeypatch.setattr(flycast.Flycast, "_spawn", fake_spawn)
    rom = rom_root / "game.chd"
    rom.write_bytes(b"")
    (data_dir / "game.state").write_bytes(b"")

    with caplog.at_level("WARNING"):
        flycast.Flycast().launch(rom, resume_slot=1)

    assert "config:Dreamcast.AutoLoadState=yes" not in spawned["cmd"][2]
    assert "resume requested but no resume state" in caplog.text


def test_a_resume_state_that_cannot_be_stat_ed_is_not_loaded_and_is_logged(
    data_dir: Path, rom_root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A state the broker cannot look at is never handed to AutoLoadState."""
    state = data_dir / "game.state"
    state.write_bytes(b"state")

    def boom(self: Path) -> NoReturn:
        raise OSError("stale nfs handle")

    monkeypatch.setattr(Path, "stat", boom)

    with caplog.at_level("WARNING"):
        assert flycast._state_is_loadable(state) is False

    assert "could not check the resume state" in caplog.text


# ── _window (class, then title, match confirmed by owning pid) ─────────────


class _FakeProc:
    def __init__(self, pid: int = 4242) -> None:
        self.pid = pid
        self.returncode = None
        self.wait_calls: list[Optional[float]] = []
        self.wait_exc: Optional[Exception] = None
        self.exit_code: Optional[int] = None

    def poll(self) -> Optional[int]:
        return self.exit_code

    def wait(self, timeout: Optional[float] = None) -> int:
        self.wait_calls.append(timeout)
        if self.wait_exc is not None:
            raise self.wait_exc
        self.exit_code = 0
        self.returncode = 0
        return self.exit_code


def test_window_is_none_when_nothing_is_running() -> None:
    """No window is looked up when no process is running."""
    emu = flycast.Flycast()
    emu._proc = None

    assert emu._window() is None


def test_window_is_none_when_both_searches_fail(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """When the class and title searches both fail, no window is returned."""
    emu = flycast.Flycast()
    emu._proc = _FakeProc(pid=4242)
    calls = []

    def fake_xdotool(self: flycast.Flycast, *args: str) -> Optional[str]:
        calls.append(args)
        return None

    monkeypatch.setattr(flycast.Flycast, "_xdotool", fake_xdotool)

    with caplog.at_level("WARNING"):
        assert emu._window() is None

    assert calls == [("search", "--class", "flycast"), ("search", "--name", "^Flycast")]
    assert "no flycast window found for pid 4242" in caplog.text


def test_window_searches_by_class_first_and_skips_the_title_search_on_a_hit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pid-confirmed WM_CLASS hit is returned without running the title search."""
    emu = flycast.Flycast()
    emu._proc = _FakeProc(pid=4242)
    calls = []

    def fake_xdotool(self: flycast.Flycast, *args: str) -> Optional[str]:
        calls.append(args)
        if args == ("search", "--class", "flycast"):
            return "0x600007\n"
        if args == ("getwindowpid", "0x600007"):
            return "4242\n"
        raise AssertionError(f"unexpected xdotool call: {args}")

    monkeypatch.setattr(flycast.Flycast, "_xdotool", fake_xdotool)

    assert emu._window() == "0x600007"
    assert ("search", "--name", "^Flycast") not in calls


def test_window_falls_back_to_the_title_search_when_the_class_search_finds_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty class search falls back to the title search, still pid-confirmed."""
    emu = flycast.Flycast()
    emu._proc = _FakeProc(pid=4242)

    def fake_xdotool(self: flycast.Flycast, *args: str) -> Optional[str]:
        if args == ("search", "--class", "flycast"):
            return None
        if args == ("search", "--name", "^Flycast"):
            return "333\n"
        if args == ("getwindowpid", "333"):
            return "4242\n"
        raise AssertionError(f"unexpected xdotool call: {args}")

    monkeypatch.setattr(flycast.Flycast, "_xdotool", fake_xdotool)

    assert emu._window() == "333"


def test_window_falls_back_to_the_title_search_when_no_class_hit_matches_the_pid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Class hits owned by other pids do not stop the title search from running."""
    emu = flycast.Flycast()
    emu._proc = _FakeProc(pid=4242)

    def fake_xdotool(self: flycast.Flycast, *args: str) -> Optional[str]:
        if args == ("search", "--class", "flycast"):
            return "111\n"
        if args == ("getwindowpid", "111"):
            return "9999\n"
        if args == ("search", "--name", "^Flycast"):
            return "222\n"
        if args == ("getwindowpid", "222"):
            return "4242\n"
        raise AssertionError(f"unexpected xdotool call: {args}")

    monkeypatch.setattr(flycast.Flycast, "_xdotool", fake_xdotool)

    assert emu._window() == "222"


def test_window_returns_the_id_whose_pid_matches_the_launched_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The window id confirmed to belong to the launched process's pid is returned."""
    emu = flycast.Flycast()
    emu._proc = _FakeProc(pid=4242)
    calls = []

    def fake_xdotool(self: flycast.Flycast, *args: str) -> Optional[str]:
        calls.append(args)
        if args[0] == "search":
            return "111\n222\n"
        if args == ("getwindowpid", "111"):
            return "9999\n"
        if args == ("getwindowpid", "222"):
            return "4242\n"
        raise AssertionError(f"unexpected xdotool call: {args}")

    monkeypatch.setattr(flycast.Flycast, "_xdotool", fake_xdotool)

    assert emu._window() == "222"


def test_window_ignores_a_match_owned_by_a_different_pid(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A class or title match owned by a different pid is skipped, not returned."""
    emu = flycast.Flycast()
    emu._proc = _FakeProc(pid=4242)

    def fake_xdotool(self: flycast.Flycast, *args: str) -> Optional[str]:
        if args[0] == "search":
            return "111\n"
        if args == ("getwindowpid", "111"):
            return "9999\n"
        raise AssertionError(f"unexpected xdotool call: {args}")

    monkeypatch.setattr(flycast.Flycast, "_xdotool", fake_xdotool)

    with caplog.at_level("WARNING"):
        assert emu._window() is None

    assert "no flycast window found for pid 4242" in caplog.text


# ── stop (WM_DELETE_WINDOW or Alt+F4 close request, then SIGTERM escalation) ───────────────────


def test_stop_falls_back_to_alt_f4_when_wm_delete_cannot_be_sent(
    monkeypatch: pytest.MonkeyPatch, pid_record: Path
) -> None:
    """When the helper fails, Alt+F4 is sent and a clean exit still skips escalation."""
    escalated = []
    monkeypatch.setattr(base.Emulator, "stop", lambda self: escalated.append(True))
    emu = flycast.Flycast()
    proc = _FakeProc()
    emu._proc = proc
    monkeypatch.setattr(emu, "_window", lambda: "12345")
    monkeypatch.setattr(emu, "_send_wm_delete", lambda win_id: False)
    calls = []

    def fake_xdotool(self: flycast.Flycast, *args: str) -> Optional[str]:
        calls.append(args)
        return ""

    monkeypatch.setattr(flycast.Flycast, "_xdotool", fake_xdotool)

    emu.stop()

    assert calls == [
        ("windowactivate", "--sync", "12345"),
        ("getactivewindow",),
        ("key", "--clearmodifiers", "alt+F4"),
    ]
    assert proc.wait_calls == [emu.term_timeout]
    assert escalated == []
    assert emu._proc is None
    assert not pid_record.exists()


def test_stop_sends_alt_f4_once_the_emulator_window_is_confirmed_focused(
    monkeypatch: pytest.MonkeyPatch, pid_record: Path
) -> None:
    """Alt+F4 goes out over XTEST only once the focused window is the emulator's own."""
    monkeypatch.setattr(base.Emulator, "stop", lambda self: None)
    emu = flycast.Flycast()
    emu._proc = _FakeProc()
    monkeypatch.setattr(emu, "_window", lambda: "12345")
    monkeypatch.setattr(emu, "_send_wm_delete", lambda win_id: False)
    calls = []

    def fake_xdotool(self: flycast.Flycast, *args: str) -> Optional[str]:
        calls.append(args)
        return "12345\n" if args == ("getactivewindow",) else ""

    monkeypatch.setattr(flycast.Flycast, "_xdotool", fake_xdotool)

    emu.stop()

    assert calls[-1] == ("key", "--clearmodifiers", "alt+F4")


def test_stop_skips_alt_f4_when_another_window_holds_the_focus(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A close request is never sent blind: another window in focus escalates instead."""
    escalated = []
    monkeypatch.setattr(base.Emulator, "stop", lambda self: escalated.append(True))
    emu = flycast.Flycast()
    emu._proc = _FakeProc()
    monkeypatch.setattr(emu, "_window", lambda: "12345")
    monkeypatch.setattr(emu, "_send_wm_delete", lambda win_id: False)
    calls = []

    def fake_xdotool(self: flycast.Flycast, *args: str) -> Optional[str]:
        calls.append(args)
        return "99999\n" if args == ("getactivewindow",) else ""

    monkeypatch.setattr(flycast.Flycast, "_xdotool", fake_xdotool)

    with caplog.at_level("WARNING"):
        emu.stop()

    assert ("key", "--clearmodifiers", "alt+F4") not in calls
    assert escalated == [True]
    assert "did not take focus" in caplog.text


def test_stop_falls_back_to_sigterm_when_no_window_is_found(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stop escalates to SIGTERM when no window can be found."""
    escalated = []
    monkeypatch.setattr(base.Emulator, "stop", lambda self: escalated.append(True))
    emu = flycast.Flycast()
    emu._proc = _FakeProc()
    monkeypatch.setattr(emu, "_window", lambda: None)

    emu.stop()

    assert escalated == [True]


def test_stop_falls_back_to_sigterm_when_the_activate_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stop escalates to SIGTERM when window activation fails."""
    escalated = []
    monkeypatch.setattr(base.Emulator, "stop", lambda self: escalated.append(True))
    emu = flycast.Flycast()
    emu._proc = _FakeProc()
    monkeypatch.setattr(emu, "_window", lambda: "12345")
    monkeypatch.setattr(emu, "_send_wm_delete", lambda win_id: False)
    calls = []

    def fake_xdotool(self: flycast.Flycast, *args: str) -> Optional[str]:
        calls.append(args)
        return None if args[0] == "windowactivate" else ""

    monkeypatch.setattr(flycast.Flycast, "_xdotool", fake_xdotool)

    emu.stop()

    assert calls == [("windowactivate", "--sync", "12345")]
    assert escalated == [True]


def test_stop_falls_back_to_sigterm_when_the_process_never_exits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stop escalates to SIGTERM when the process never exits after the close request."""
    escalated = []
    monkeypatch.setattr(base.Emulator, "stop", lambda self: escalated.append(True))
    emu = flycast.Flycast()
    proc = _FakeProc()
    proc.wait_exc = subprocess.TimeoutExpired(cmd="flycast", timeout=emu.term_timeout)
    emu._proc = proc
    monkeypatch.setattr(emu, "_window", lambda: "12345")
    monkeypatch.setattr(emu, "_send_wm_delete", lambda win_id: False)
    monkeypatch.setattr(flycast.Flycast, "_xdotool", lambda self, *a: "")

    emu.stop()

    assert escalated == [True]


def test_stop_sends_wm_delete_and_skips_alt_f4_when_it_is_sent(
    monkeypatch: pytest.MonkeyPatch, pid_record: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A sent WM_DELETE_WINDOW is the whole close request: no activate, no Alt+F4, no escalation."""
    escalated = []
    monkeypatch.setattr(base.Emulator, "stop", lambda self: escalated.append(True))
    emu = flycast.Flycast()
    proc = _FakeProc()
    emu._proc = proc
    monkeypatch.setattr(emu, "_window", lambda: "0x600007")
    sent = []
    monkeypatch.setattr(emu, "_send_wm_delete", lambda win_id: sent.append(win_id) or True)
    xdotool_calls = []
    monkeypatch.setattr(flycast.Flycast, "_xdotool", lambda self, *a: xdotool_calls.append(a) or "")

    with caplog.at_level("INFO"):
        emu.stop()

    assert sent == ["0x600007"]
    assert xdotool_calls == []
    assert proc.wait_calls == [emu.term_timeout]
    assert escalated == []
    assert emu._proc is None
    assert "exited gracefully after a close request" in caplog.text


def test_stop_escalates_when_neither_close_request_can_be_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed helper plus a failed Alt+F4 goes straight to SIGTERM without waiting."""
    escalated = []
    monkeypatch.setattr(base.Emulator, "stop", lambda self: escalated.append(True))
    emu = flycast.Flycast()
    proc = _FakeProc()
    emu._proc = proc
    monkeypatch.setattr(emu, "_window", lambda: "12345")
    monkeypatch.setattr(emu, "_send_wm_delete", lambda win_id: False)
    monkeypatch.setattr(flycast.Flycast, "_xdotool", lambda self, *a: None)

    emu.stop()

    assert proc.wait_calls == []
    assert escalated == [True]


class _FakeRun:
    """Stands in for subprocess.run, recording the call and returning a fixed result."""

    def __init__(self, returncode: int = 0, stderr: str = "", exc: Optional[BaseException] = None) -> None:
        self.returncode = returncode
        self.stderr = stderr
        self.exc = exc
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        self.calls.append((cmd, kwargs))
        if self.exc is not None:
            raise self.exc
        return subprocess.CompletedProcess(cmd, self.returncode, "", self.stderr)


def test_send_wm_delete_runs_the_helper_isolated_with_the_session_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The helper runs as its own isolated python process, against the session display."""
    fake = _FakeRun()
    monkeypatch.setattr(flycast.subprocess, "run", fake)
    monkeypatch.setattr(flycast, "base_launch_env", lambda: {"DISPLAY": ":0"})

    assert flycast.Flycast()._send_wm_delete("0x600007") is True

    cmd, kwargs = fake.calls[0]
    assert cmd == [flycast.sys.executable, "-I", str(flycast._X11_CLOSE), "0x600007"]
    assert flycast._X11_CLOSE.name == "x11_close.py"
    assert flycast._X11_CLOSE.is_file()
    assert kwargs["env"] == {"DISPLAY": ":0"}
    assert kwargs["timeout"] == 10


@pytest.mark.parametrize(
    "fake",
    [
        _FakeRun(returncode=1, stderr="cannot open the X display"),
        _FakeRun(exc=OSError("no python")),
        _FakeRun(exc=subprocess.TimeoutExpired(cmd="x11_close", timeout=10)),
    ],
    ids=["nonzero-exit", "oserror", "timeout"],
)
def test_send_wm_delete_reports_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, fake: _FakeRun
) -> None:
    """A helper that fails, cannot start or hangs reports False with a warning, never raises."""
    monkeypatch.setattr(flycast.subprocess, "run", fake)

    with caplog.at_level("WARNING"):
        assert flycast.Flycast()._send_wm_delete("0x600007") is False

    assert "WM_DELETE_WINDOW to 0x600007 failed" in caplog.text


def test_stop_is_a_no_op_when_nothing_is_running() -> None:
    """Stop does nothing when no process is running."""
    emu = flycast.Flycast()
    emu._proc = None

    emu.stop()

    assert emu._proc is None


def test_stop_skips_the_close_request_and_escalates_when_the_process_already_exited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stop skips the window close request and escalates when the process already exited."""
    escalated = []
    monkeypatch.setattr(base.Emulator, "stop", lambda self: escalated.append(True))
    emu = flycast.Flycast()
    proc = _FakeProc()
    proc.exit_code = 0
    emu._proc = proc
    window_calls = []
    monkeypatch.setattr(emu, "_window", lambda: window_calls.append(True))

    emu.stop()

    assert window_calls == []
    assert escalated == [True]


# ── save_and_exit ────────────────────────────────────────────────────────


def _touch(path: Path, content: bytes = b"state") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def test_exit_without_a_slot_reports_nothing_but_still_stops(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exiting without a slot reports no save but still stops the emulator."""
    stopped = []
    monkeypatch.setattr(flycast.Flycast, "stop", lambda self: stopped.append(True))
    emu = flycast.Flycast()
    monkeypatch.setattr(emu, "alive", lambda: True)

    report = emu.save_and_exit(None)

    assert report == {"state_saved": False, "state_slot": None, "state_file": None}
    assert stopped == [True]


def test_exit_with_a_slot_reports_the_state_the_shutdown_wrote(
    data_dir: Path, rom_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A state file written during a graceful shutdown is reported as saved."""
    rom = rom_root / "game.chd"
    rom.write_bytes(b"")
    state = data_dir / "game.state"

    def fake_stop(self: flycast.Flycast) -> None:
        _touch(state, b"a fresh state")

    monkeypatch.setattr(flycast.Flycast, "stop", fake_stop)
    emu = flycast.Flycast()
    emu._rom_path = rom
    emu._proc = _FakeProc()
    emu._proc.returncode = 0
    monkeypatch.setattr(emu, "alive", lambda: True)

    report = emu.save_and_exit(1)

    assert report["state_saved"] is True
    assert report["state_slot"] == 1
    assert report["state_file"]["path"] == str(state)


def test_exit_waits_for_a_half_written_state_to_settle_before_measuring_it(
    data_dir: Path, rom_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pid dying is not proof the state is whole, and the caller zips DATA_DIR the moment this returns.

    A state still being flushed must be waited out, not measured once and
    shipped to RomM half written.
    """
    rom = rom_root / "game.chd"
    rom.write_bytes(b"")
    state = data_dir / "game.state"
    whole = b"a whole session, once the flush finishes"

    def fake_stop(self: flycast.Flycast) -> None:
        state.write_bytes(b"")

    monkeypatch.setattr(flycast.Flycast, "stop", fake_stop)
    chunks = iter([whole[:8], whole])

    def fake_sleep(_secs: float) -> None:
        chunk = next(chunks, None)
        if chunk is not None:
            state.write_bytes(chunk)

    monkeypatch.setattr(flycast.time, "sleep", fake_sleep)
    emu = flycast.Flycast()
    emu._rom_path = rom
    emu._proc = _FakeProc()
    emu._proc.returncode = 0
    monkeypatch.setattr(emu, "alive", lambda: True)

    report = emu.save_and_exit(1)

    assert report["state_saved"] is True
    assert report["state_file"]["size"] == len(whole)
    assert state.read_bytes() == whole


def test_exit_never_reports_a_state_whose_write_does_not_settle(
    data_dir: Path, rom_root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A state still growing when the deadline passes is not reported, and not destroyed either."""
    rom = rom_root / "game.chd"
    rom.write_bytes(b"")
    state = data_dir / "game.state"

    def fake_stop(self: flycast.Flycast) -> None:
        state.write_bytes(b"x")

    monkeypatch.setattr(flycast.Flycast, "stop", fake_stop)
    written = bytearray(b"x")

    def fake_sleep(_secs: float) -> None:
        written.extend(b"x")
        state.write_bytes(bytes(written))

    # A clock that only moves when it is read keeps the deadline deterministic
    # while the fake writer runs without ever pausing.
    ticks = itertools.count(0.0, 0.05)
    monkeypatch.setattr(flycast.time, "sleep", fake_sleep)
    monkeypatch.setattr(flycast.time, "monotonic", lambda: next(ticks))
    emu = flycast.Flycast()
    emu._rom_path = rom
    emu._proc = _FakeProc()
    emu._proc.returncode = 0
    monkeypatch.setattr(emu, "alive", lambda: True)

    with caplog.at_level("WARNING"):
        report = emu.save_and_exit(1)

    assert report == {"state_saved": False, "state_slot": 1, "state_file": None}
    assert "never finished writing" in caplog.text
    assert state.exists()


def test_exit_never_reports_a_state_left_at_zero_bytes(
    data_dir: Path, rom_root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A created-but-empty state is a write that never happened, however still its size holds."""
    rom = rom_root / "game.chd"
    rom.write_bytes(b"")
    state = data_dir / "game.state"

    def fake_stop(self: flycast.Flycast) -> None:
        state.write_bytes(b"")

    monkeypatch.setattr(flycast.Flycast, "stop", fake_stop)
    emu = flycast.Flycast()
    emu._rom_path = rom
    emu._proc = _FakeProc()
    emu._proc.returncode = 0
    monkeypatch.setattr(emu, "alive", lambda: True)

    with caplog.at_level("WARNING"):
        report = emu.save_and_exit(1)

    assert report == {"state_saved": False, "state_slot": 1, "state_file": None}
    assert "never finished writing" in caplog.text


def test_exit_with_a_slot_reports_no_save_when_the_state_is_unchanged(
    data_dir: Path, rom_root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An unchanged state file after a graceful exit is reported as not saved."""
    rom = rom_root / "game.chd"
    rom.write_bytes(b"")
    state = _touch(data_dir / "game.state", b"stale, never rewritten")

    monkeypatch.setattr(flycast.Flycast, "stop", lambda self: None)
    emu = flycast.Flycast()
    emu._rom_path = rom
    emu._proc = _FakeProc()
    emu._proc.returncode = 0
    monkeypatch.setattr(emu, "alive", lambda: True)

    with caplog.at_level("WARNING"):
        report = emu.save_and_exit(1)

    assert report == {"state_saved": False, "state_slot": 1, "state_file": None}
    assert "unchanged" in caplog.text
    assert state.exists()  # never discarded: a graceful exit, just no rewrite


def test_exit_with_a_slot_sets_aside_a_changed_state_killed_by_bare_sigterm(
    data_dir: Path, rom_root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Flycast has no SIGTERM handler, so the base class's SIGTERM escalation is already a hard kill.

    Same as SIGKILL, it ends the process before dc_exit() can run, so a
    state file that changed during the kill must not be reported as this
    exit's save.
    """
    rom = rom_root / "game.chd"
    rom.write_bytes(b"")
    state = data_dir / "game.state"

    def fake_stop(self: flycast.Flycast) -> None:
        _touch(state)

    monkeypatch.setattr(flycast.Flycast, "stop", fake_stop)
    emu = flycast.Flycast()
    emu._rom_path = rom
    emu._proc = _FakeProc()
    emu._proc.returncode = -15  # -signal.SIGTERM
    monkeypatch.setattr(emu, "alive", lambda: True)

    with caplog.at_level("WARNING"):
        report = emu.save_and_exit(1)

    assert report == {"state_saved": False, "state_slot": 1, "state_file": None}
    assert not state.exists()
    assert "force-killed" in caplog.text
    assert "set aside untrusted resume state" in caplog.text


def test_exit_with_a_slot_keeps_a_changed_state_killed_by_sigkill_as_a_sidecar(
    data_dir: Path, rom_root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A state file that changed during a SIGKILL is set aside, never reported and never destroyed."""
    rom = rom_root / "game.chd"
    rom.write_bytes(b"")
    state = data_dir / "game.state"

    def fake_stop(self: flycast.Flycast) -> None:
        # A close-request escalation to SIGKILL could still land after
        # dc_exit() wrote a complete state, or mid-write; either way the
        # broker cannot tell torn from complete, so a file that changed
        # during the kill is never trusted.
        _touch(state, b"maybe torn, maybe a whole session")

    monkeypatch.setattr(flycast.Flycast, "stop", fake_stop)
    emu = flycast.Flycast()
    emu._rom_path = rom
    emu._proc = _FakeProc()
    emu._proc.returncode = -9  # -signal.SIGKILL
    monkeypatch.setattr(emu, "alive", lambda: True)

    with caplog.at_level("WARNING"):
        report = emu.save_and_exit(1)

    assert report == {"state_saved": False, "state_slot": 1, "state_file": None}
    assert not state.exists()
    aside = data_dir / ("game.state" + flycast.UNTRUSTED_SUFFIX)
    assert aside.read_bytes() == b"maybe torn, maybe a whole session"
    assert "force-killed" in caplog.text
    assert "set aside untrusted resume state" in caplog.text


def test_a_set_aside_state_is_replaced_rather_than_piling_up(
    data_dir: Path, rom_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second force-killed exit for the same rom replaces the earlier sidecar."""
    rom = rom_root / "game.chd"
    rom.write_bytes(b"")
    state = data_dir / "game.state"
    aside = data_dir / ("game.state" + flycast.UNTRUSTED_SUFFIX)
    _touch(aside, b"from the last kill")

    def fake_stop(self: flycast.Flycast) -> None:
        _touch(state, b"from this kill")

    monkeypatch.setattr(flycast.Flycast, "stop", fake_stop)
    emu = flycast.Flycast()
    emu._rom_path = rom
    emu._proc = _FakeProc()
    emu._proc.returncode = -9
    monkeypatch.setattr(emu, "alive", lambda: True)

    emu.save_and_exit(1)

    assert aside.read_bytes() == b"from this kill"
    assert sorted(p.name for p in data_dir.iterdir()) == ["game.state" + flycast.UNTRUSTED_SUFFIX]


def test_a_set_aside_state_is_not_picked_up_as_a_resume_or_swept_by_a_restore(
    data_dir: Path, rom_root: Path
) -> None:
    """A sidecar is invisible to resume-state resolution and survives clear_working_slot."""
    rom = rom_root / "game.chd"
    aside = _touch(data_dir / ("game.state" + flycast.UNTRUSTED_SUFFIX), b"kept")

    flycast.Flycast().clear_working_slot()

    assert aside.exists()
    assert not flycast._state_path_for(rom).exists()


def test_a_state_that_cannot_be_set_aside_is_left_alone_and_logged(
    data_dir: Path, rom_root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A rename that fails leaves the state in place rather than losing it, and is logged."""
    rom = rom_root / "game.chd"
    rom.write_bytes(b"")
    state = data_dir / "game.state"

    def fake_stop(self: flycast.Flycast) -> None:
        _touch(state, b"still the player's only copy")

    def boom(self: Path, target: Path) -> NoReturn:
        raise OSError("read-only filesystem")

    monkeypatch.setattr(flycast.Flycast, "stop", fake_stop)
    monkeypatch.setattr(Path, "replace", boom)
    emu = flycast.Flycast()
    emu._rom_path = rom
    emu._proc = _FakeProc()
    emu._proc.returncode = -9
    monkeypatch.setattr(emu, "alive", lambda: True)

    with caplog.at_level("WARNING"):
        report = emu.save_and_exit(1)

    assert report["state_saved"] is False
    assert state.read_bytes() == b"still the player's only copy"
    assert "could not set aside untrusted resume state" in caplog.text


def test_exit_with_a_slot_leaves_an_unchanged_state_alone_when_force_killed(
    data_dir: Path, rom_root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An unchanged state file from a force-killed exit is left alone, not discarded."""
    rom = rom_root / "game.chd"
    rom.write_bytes(b"")
    state = _touch(data_dir / "game.state", b"from an earlier session")

    monkeypatch.setattr(flycast.Flycast, "stop", lambda self: None)
    emu = flycast.Flycast()
    emu._rom_path = rom
    emu._proc = _FakeProc()
    emu._proc.returncode = -9  # -signal.SIGKILL
    monkeypatch.setattr(emu, "alive", lambda: True)

    with caplog.at_level("WARNING"):
        report = emu.save_and_exit(1)

    assert report == {"state_saved": False, "state_slot": 1, "state_file": None}
    assert state.exists()  # unchanged by the kill, so nothing to discard
    assert "force-killed" in caplog.text


def test_exit_with_a_slot_sets_aside_a_changed_state_when_stop_never_confirms_the_exit(
    data_dir: Path, rom_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A changed state file is set aside when stop cannot confirm a clean exit."""
    rom = rom_root / "game.chd"
    rom.write_bytes(b"")
    state = data_dir / "game.state"

    def fake_stop(self: flycast.Flycast) -> None:
        _touch(state)

    monkeypatch.setattr(flycast.Flycast, "stop", fake_stop)
    emu = flycast.Flycast()
    emu._rom_path = rom
    emu._proc = _FakeProc()
    emu._proc.returncode = None
    monkeypatch.setattr(emu, "alive", lambda: True)

    report = emu.save_and_exit(1)

    assert report == {"state_saved": False, "state_slot": 1, "state_file": None}
    assert not state.exists()


def test_exit_with_a_slot_but_no_rom_loaded_warns_and_reports_nothing(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Exiting with a slot but no rom loaded warns and reports nothing saved."""
    monkeypatch.setattr(flycast.Flycast, "stop", lambda self: None)
    emu = flycast.Flycast()
    emu._rom_path = None
    monkeypatch.setattr(emu, "alive", lambda: True)

    with caplog.at_level("WARNING"):
        report = emu.save_and_exit(1)

    assert report == {"state_saved": False, "state_slot": 1, "state_file": None}
    assert "no rom is currently loaded" in caplog.text


def test_exit_with_a_slot_but_not_alive_reports_nothing(
    data_dir: Path, rom_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exiting with a slot while not alive reports nothing saved."""
    rom = rom_root / "game.chd"
    rom.write_bytes(b"")
    _touch(data_dir / "game.state")
    monkeypatch.setattr(flycast.Flycast, "stop", lambda self: None)
    emu = flycast.Flycast()
    emu._rom_path = rom
    monkeypatch.setattr(emu, "alive", lambda: False)

    report = emu.save_and_exit(1)

    assert report == {"state_saved": False, "state_slot": 1, "state_file": None}


def test_a_torn_state_is_set_aside_on_a_force_kill_even_with_no_slot_requested(
    data_dir: Path, rom_root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """AutoSaveState is on for every launch, so a kill can tear a state no caller asked to save.

    The caller dumps DATA_DIR by mtime the moment this returns, so a state
    left plain would ride the archive as this player's progress.
    """
    rom = rom_root / "game.chd"
    rom.write_bytes(b"")
    state = data_dir / "game.state"

    def fake_stop(self: flycast.Flycast) -> None:
        _touch(state, b"maybe torn")

    monkeypatch.setattr(flycast.Flycast, "stop", fake_stop)
    emu = flycast.Flycast()
    emu._rom_path = rom
    emu._proc = _FakeProc()
    emu._proc.returncode = -9
    monkeypatch.setattr(emu, "alive", lambda: True)

    with caplog.at_level("WARNING"):
        report = emu.save_and_exit(None)

    assert report == {"state_saved": False, "state_slot": None, "state_file": None}
    assert not state.exists()
    aside = data_dir / ("game.state" + flycast.UNTRUSTED_SUFFIX)
    assert aside.read_bytes() == b"maybe torn"
    assert "force-killed" in caplog.text


def test_a_clean_exit_with_no_slot_leaves_its_state_in_place_unreported(
    data_dir: Path, rom_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A graceful exit's state is not quarantined when no slot was asked for, only left unreported."""
    rom = rom_root / "game.chd"
    rom.write_bytes(b"")
    state = data_dir / "game.state"

    def fake_stop(self: flycast.Flycast) -> None:
        _touch(state, b"a whole session")

    monkeypatch.setattr(flycast.Flycast, "stop", fake_stop)
    emu = flycast.Flycast()
    emu._rom_path = rom
    emu._proc = _FakeProc()
    emu._proc.returncode = 0
    monkeypatch.setattr(emu, "alive", lambda: True)

    report = emu.save_and_exit(None)

    assert report == {"state_saved": False, "state_slot": None, "state_file": None}
    assert state.read_bytes() == b"a whole session"
    assert not (data_dir / ("game.state" + flycast.UNTRUSTED_SUFFIX)).exists()


# ── owner markers ────────────────────────────────────────────────────────


def _mark(state: Path, rom: Path) -> Path:
    """Write the owner marker claiming `state` for `rom`."""
    return _touch(
        state.with_name(state.name + flycast.OWNER_SUFFIX),
        f"{rom.resolve()}\n".encode(),
    )


def test_rom_identity_falls_back_to_the_given_path_when_it_cannot_be_resolved(
    rom_root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An unresolvable rom still gets an identity rather than failing the marker outright."""
    rom = rom_root / "game.chd"

    def boom(self: Path, strict: bool = False) -> NoReturn:
        raise OSError("stale nfs handle")

    monkeypatch.setattr(Path, "resolve", boom)

    with caplog.at_level("WARNING"):
        assert flycast._rom_identity(rom) == str(rom)

    assert "could not resolve" in caplog.text


def test_a_confirmed_save_marks_the_state_as_belonging_to_the_rom(
    data_dir: Path, rom_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The state filename carries only a basename, so a confirmed write records the rom it came from."""
    rom = rom_root / "USA" / "game.chd"
    rom.parent.mkdir()
    rom.write_bytes(b"")
    state = data_dir / "game.state"

    def fake_stop(self: flycast.Flycast) -> None:
        _touch(state, b"a fresh state")

    monkeypatch.setattr(flycast.Flycast, "stop", fake_stop)
    emu = flycast.Flycast()
    emu._rom_path = rom
    emu._proc = _FakeProc()
    emu._proc.returncode = 0
    monkeypatch.setattr(emu, "alive", lambda: True)

    assert emu.save_and_exit(1)["state_saved"] is True

    marker = data_dir / ("game.state" + flycast.OWNER_SUFFIX)
    assert marker.read_text(encoding="utf-8").strip() == str(rom.resolve())


def test_an_unconfirmed_save_writes_no_marker(
    data_dir: Path, rom_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A state whose write never settled is not this exit's, so nothing claims it for this rom."""
    rom = rom_root / "game.chd"
    rom.write_bytes(b"")
    _touch(data_dir / "game.state", b"stale, never rewritten")

    monkeypatch.setattr(flycast.Flycast, "stop", lambda self: None)
    emu = flycast.Flycast()
    emu._rom_path = rom
    emu._proc = _FakeProc()
    emu._proc.returncode = 0
    monkeypatch.setattr(emu, "alive", lambda: True)

    assert emu.save_and_exit(1)["state_saved"] is False
    assert not (data_dir / ("game.state" + flycast.OWNER_SUFFIX)).exists()


def test_a_marker_that_cannot_be_written_is_logged_and_the_save_still_reports(
    data_dir: Path, rom_root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An unmarked state still ships and still resumes, so a failed marker costs no progress."""
    rom = rom_root / "game.chd"
    rom.write_bytes(b"")
    state = data_dir / "game.state"

    def fake_stop(self: flycast.Flycast) -> None:
        _touch(state, b"a fresh state")

    def boom(self: Path, data: str, encoding: Optional[str] = None) -> NoReturn:
        raise OSError("read-only filesystem")

    monkeypatch.setattr(flycast.Flycast, "stop", fake_stop)
    monkeypatch.setattr(Path, "write_text", boom)
    emu = flycast.Flycast()
    emu._rom_path = rom
    emu._proc = _FakeProc()
    emu._proc.returncode = 0
    monkeypatch.setattr(emu, "alive", lambda: True)

    with caplog.at_level("WARNING"):
        assert emu.save_and_exit(1)["state_saved"] is True

    assert "could not mark game.state as belonging to" in caplog.text


def test_a_state_with_no_rom_recorded_is_left_unmarked(
    data_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A marker naming no rom would claim the state for nothing, so none is written."""
    state = _touch(data_dir / "game.state")

    with caplog.at_level("WARNING"):
        flycast._write_owner_marker(state, None)

    assert not (data_dir / ("game.state" + flycast.OWNER_SUFFIX)).exists()
    assert "no rom recorded for this session" in caplog.text


def test_a_state_marked_for_another_disc_is_never_resumed_from(
    data_dir: Path, rom_root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A region pair in two folders shares one state filename; the marker is what tells them apart."""
    usa = rom_root / "USA" / "game.chd"
    usa.parent.mkdir()
    usa.write_bytes(b"")
    eur = rom_root / "EUR" / "game.chd"
    eur.parent.mkdir()
    eur.write_bytes(b"")
    _mark(_touch(data_dir / "game.state", b"the USA player's progress"), usa)

    monkeypatch.setattr(flycast.Flycast, "stop", lambda self: None)
    spawned = {}

    def fake_spawn(
        self: flycast.Flycast, cmd: list[str], env: dict[str, str], stdin_pipe: bool = False
    ) -> None:
        spawned["cmd"] = cmd

    monkeypatch.setattr(flycast.Flycast, "_spawn", fake_spawn)

    with caplog.at_level("WARNING"):
        flycast.Flycast().launch(eur, resume_slot=1)

    assert "config:Dreamcast.AutoLoadState=yes" not in spawned["cmd"][2]
    assert "booting clean" in caplog.text


def test_a_state_marked_for_this_disc_is_resumed_from(
    data_dir: Path, rom_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A marker naming the booting rom is what lets its own state load."""
    rom = rom_root / "USA" / "game.chd"
    rom.parent.mkdir()
    rom.write_bytes(b"")
    _mark(_touch(data_dir / "game.state", b"progress"), rom)

    monkeypatch.setattr(flycast.Flycast, "stop", lambda self: None)
    spawned = {}

    def fake_spawn(
        self: flycast.Flycast, cmd: list[str], env: dict[str, str], stdin_pipe: bool = False
    ) -> None:
        spawned["cmd"] = cmd

    monkeypatch.setattr(flycast.Flycast, "_spawn", fake_spawn)

    flycast.Flycast().launch(rom, resume_slot=1)

    assert "config:Dreamcast.AutoLoadState=yes" in spawned["cmd"][2]


def test_a_state_with_no_marker_still_resumes(
    data_dir: Path, rom_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unmarked state is what archives written before markers existed carry."""
    rom = rom_root / "game.chd"
    rom.write_bytes(b"")
    _touch(data_dir / "game.state", b"progress")

    monkeypatch.setattr(flycast.Flycast, "stop", lambda self: None)
    spawned = {}

    def fake_spawn(
        self: flycast.Flycast, cmd: list[str], env: dict[str, str], stdin_pipe: bool = False
    ) -> None:
        spawned["cmd"] = cmd

    monkeypatch.setattr(flycast.Flycast, "_spawn", fake_spawn)

    flycast.Flycast().launch(rom, resume_slot=1)

    assert "config:Dreamcast.AutoLoadState=yes" in spawned["cmd"][2]


def test_a_marker_that_cannot_be_read_is_logged_and_the_state_still_resumes(
    data_dir: Path, rom_root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An unreadable marker is no worse than none: refusing every resume over it helps nobody."""
    rom = rom_root / "game.chd"
    rom.write_bytes(b"")
    state = _touch(data_dir / "game.state", b"progress")
    _mark(state, rom)

    def boom(self: Path, encoding: Optional[str] = None) -> NoReturn:
        raise OSError("stale nfs handle")

    monkeypatch.setattr(Path, "read_text", boom)

    with caplog.at_level("WARNING"):
        assert flycast._state_belongs_to(state, rom) is True

    assert "could not read the state marker" in caplog.text


def test_an_empty_marker_names_no_rom_and_does_not_block_a_resume(
    data_dir: Path, rom_root: Path
) -> None:
    """A truncated marker claims nothing, so it is treated as no marker at all."""
    rom = rom_root / "game.chd"
    rom.write_bytes(b"")
    state = _touch(data_dir / "game.state", b"progress")
    _touch(state.with_name(state.name + flycast.OWNER_SUFFIX), b"")

    assert flycast._state_owner(state) is None
    assert flycast._state_belongs_to(state, rom) is True


def test_a_set_aside_state_takes_its_marker_with_it(
    data_dir: Path, rom_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A marker left behind would claim the next state flycast writes under the same basename."""
    rom = rom_root / "game.chd"
    rom.write_bytes(b"")
    state = data_dir / "game.state"
    _mark(_touch(state), rom)

    def fake_stop(self: flycast.Flycast) -> None:
        _touch(state, b"maybe torn")

    monkeypatch.setattr(flycast.Flycast, "stop", fake_stop)
    emu = flycast.Flycast()
    emu._rom_path = rom
    emu._proc = _FakeProc()
    emu._proc.returncode = -9
    monkeypatch.setattr(emu, "alive", lambda: True)

    emu.save_and_exit(1)

    assert not (data_dir / ("game.state" + flycast.OWNER_SUFFIX)).exists()
    aside_marker = data_dir / (
        "game.state" + flycast.UNTRUSTED_SUFFIX + flycast.OWNER_SUFFIX
    )
    assert aside_marker.read_text(encoding="utf-8").strip() == str(rom.resolve())


def test_a_marker_that_cannot_travel_with_its_state_is_logged(
    data_dir: Path, rom_root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The state still gets set aside when only its marker cannot follow."""
    rom = rom_root / "game.chd"
    rom.write_bytes(b"")
    state = _touch(data_dir / "game.state")
    _mark(state, rom)
    real_replace = Path.replace

    def flaky_replace(self: Path, target: Path) -> Path:
        if self.name.endswith(flycast.OWNER_SUFFIX):
            raise OSError("read-only filesystem")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", flaky_replace)

    with caplog.at_level("WARNING"):
        flycast.Flycast()._set_aside_untrusted_state(state)

    assert (data_dir / ("game.state" + flycast.UNTRUSTED_SUFFIX)).exists()
    assert "could not set aside the state marker" in caplog.text


def test_the_owner_marker_rides_the_archive_as_ordinary_save_data() -> None:
    """A marker is not a state RomM can offer the player, so it is labelled as save data."""
    emulator = flycast.Flycast()
    data = flycast.DATA_DIR.name

    assert emulator.save_file_kind(f"{data}/Game.state{flycast.OWNER_SUFFIX}") == "save"
    assert emulator.save_file_kind(f"{data}/Game.state{flycast.UNTRUSTED_SUFFIX}") == "save"


# ── clear_working_slot ──────────────────────────────────────────────────


def test_clear_working_slot_is_a_noop_without_a_data_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Clearing the working slot without a data dir does nothing and does not raise."""
    missing = tmp_path / "data" / "flycast"
    monkeypatch.setattr(flycast, "DATA_DIR", missing)

    flycast.Flycast().clear_working_slot()  # must not raise

    assert not missing.exists()


def test_clear_working_slot_wipes_every_leftover_resume_state(data_dir: Path) -> None:
    """A leftover resume state from an earlier session must not outrank an incoming archive restore by mtime.

    The filename is only unambiguous once the rom is known, and
    clear_working_slot runs before that determination.
    """
    stale_a = _touch(data_dir / "game.state")
    stale_b = _touch(data_dir / "other.state")

    flycast.Flycast().clear_working_slot()

    assert not stale_a.exists()
    assert not stale_b.exists()
    assert data_dir.is_dir()


def test_clear_working_slot_sweeps_the_previous_players_loose_save_data(data_dir: Path) -> None:
    """VMU images, arcade nvmem and eeprom are not namespaced by title or player.

    Left in place they are handed to the next player and swept into that
    player's exit archive as their own progress.
    """
    leftovers = [
        _touch(data_dir / "vmu_save_A1.bin"),
        _touch(data_dir / "vmu_save_B1.bin"),
        _touch(data_dir / "nvmem.bin"),
        _touch(data_dir / "eeprom.bin"),
        _touch(data_dir / "game.state"),
        _touch(data_dir / ("game.state" + flycast.OWNER_SUFFIX)),
    ]

    flycast.Flycast().clear_working_slot()

    assert [p for p in leftovers if p.exists()] == []
    assert data_dir.is_dir()


def test_clear_working_slot_keeps_the_container_owned_bios_and_config(data_dir: Path) -> None:
    """The BIOS pair and emu.cfg are container setup every session needs, not one player's data."""
    kept = [
        _touch(data_dir / "dc_boot.bin", b"bios"),
        _touch(data_dir / "dc_flash.bin", b"flash"),
        _touch(data_dir / "emu.cfg", b"[config]"),
    ]

    flycast.Flycast().clear_working_slot()

    assert all(p.exists() for p in kept)


def test_clear_working_slot_keeps_a_quarantined_state_and_its_marker(data_dir: Path) -> None:
    """A set-aside state can be the only copy of that progress, and no resume can pick it up anyway."""
    aside = _touch(data_dir / ("game.state" + flycast.UNTRUSTED_SUFFIX), b"kept")
    marker = _touch(
        data_dir / ("game.state" + flycast.UNTRUSTED_SUFFIX + flycast.OWNER_SUFFIX), b"/romm/game.chd"
    )

    flycast.Flycast().clear_working_slot()

    assert aside.exists()
    assert marker.exists()


def test_clear_working_slot_leaves_subdirectories_alone(data_dir: Path) -> None:
    """Flycast's controller mappings are container setup, not session save data."""
    mapping = data_dir / "mappings" / "SDL_Xbox.cfg"
    _touch(mapping, b"[emulator]")

    flycast.Flycast().clear_working_slot()

    assert mapping.exists()


def test_clear_working_slot_tolerates_a_file_it_cannot_delete(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A file that cannot be deleted is logged and does not raise."""
    stuck = _touch(data_dir / "game.state")

    def boom(self: Path) -> NoReturn:
        raise OSError("busy")

    monkeypatch.setattr(Path, "unlink", boom)

    with caplog.at_level("WARNING"):
        flycast.Flycast().clear_working_slot()  # must not raise

    assert stuck.exists()
    assert "could not clear stale save data" in caplog.text


def test_clear_working_slot_tolerates_a_data_dir_it_cannot_list(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A data dir that cannot be listed is logged and does not raise."""

    def boom(self: Path) -> NoReturn:
        raise OSError("stale nfs handle")

    monkeypatch.setattr(Path, "iterdir", boom)

    with caplog.at_level("WARNING"):
        flycast.Flycast().clear_working_slot()  # must not raise

    assert "could not list" in caplog.text


# ── class attributes (API surface parity with the other exit-only emulators) ──


def test_class_attributes_match_the_exit_only_api_surface(data_dir: Path) -> None:
    """The class attributes match the exit-only API surface shared with other emulators."""
    emu = flycast.Flycast()

    assert emu.rom_extensions == (".chd", ".gdi", ".cdi", ".cue", ".elf")
    assert emu.supports_states is False
    assert emu.supports_disc_swap is False


def test_the_savestate_is_labelled_apart_from_the_vmu_saves() -> None:
    """The savestate is labelled apart from the VMU images it sits beside."""
    emulator = flycast.Flycast()
    data = flycast.DATA_DIR.name

    assert emulator.save_file_kind(f"{data}/Game.state") == "state"
    assert emulator.save_file_kind(f"{data}/vmu_save_A1.bin") == "save"


# ── declared imports ─────────────────────────────────────────────────────


_VMU_BYTES = 131072
"""A raw VMU image's size, spelled out so the tests do not lean on the module's constant."""


def _rom(rom_root: Path, name: str = "Game (USA).cdi") -> Path:
    """Write a stand-in disc image under the rom root.

    Args:
        rom_root: The patched rom root.
        name: The image's file name.

    Returns:
        The image's path.
    """
    rom = rom_root / name
    rom.write_bytes(b"disc")
    return rom


def _wrong_size(size: int) -> str:
    """The detail a VMU image of the wrong size is refused with.

    Args:
        size: The member's size.

    Returns:
        The detail.
    """
    return f"a raw VMU image is {_VMU_BYTES} bytes, this one is {size}"


def _export_format(suffix: str) -> str:
    """The detail a VMU export format is refused with.

    Args:
        suffix: The member's suffix, lower-cased.

    Returns:
        The detail.
    """
    return f"{suffix} is a VMU export format; convert it to a raw {_VMU_BYTES}-byte image"


def test_the_import_spec_declares_saves_cards_and_one_archive_state(data_dir: Path) -> None:
    """Flycast takes saves and cards, and one state that rides the archive.

    Args:
        data_dir: The patched data dir.
    """
    spec = flycast.Flycast().import_spec()

    assert spec.as_dict() == {
        "kinds": [
            {
                "kind": "save",
                "shapes": ["vmu_save_<A-D><1-2>.bin", "dc_nvmem.bin"],
                "requires_resume_slot": False,
                "max_members": None,
            },
            {"kind": "state", "shapes": ["<name>.state"], "requires_resume_slot": True, "max_members": 1},
            {
                "kind": "memcard",
                "shapes": [f"raw {_VMU_BYTES}-byte VMU image"],
                "requires_resume_slot": False,
                "max_members": None,
            },
        ],
        "state_channel": "archive",
        "card_subtree": None,
    }
    assert spec.protected == (
        "flycast/dc_boot.bin",
        "flycast/dc_flash.bin",
        "flycast/emu.cfg",
        "*.rom",
        "*.untrusted",
    )
    state = spec.kind("state")
    assert state is not None and state.counts_v1 is True


@pytest.mark.parametrize(
    ("name", "size", "dest"),
    [
        ("vmu_save_A1.bin", _VMU_BYTES, "flycast/vmu_save_A1.bin"),
        ("vmu_save_a1.bin", _VMU_BYTES, "flycast/vmu_save_A1.bin"),
        ("VMU_SAVE_D2.BIN", _VMU_BYTES, "flycast/vmu_save_D2.bin"),
        ("dc_nvmem.bin", 16, "flycast/dc_nvmem.bin"),
        ("DC_NVMEM.BIN", 16, "flycast/dc_nvmem.bin"),
    ],
)
def test_a_save_lands_under_the_name_flycast_reads(data_dir: Path, name: str, size: int, dest: str) -> None:
    """A VMU image or the system flash lands under Flycast's own spelling of its name.

    Args:
        data_dir: The patched data dir.
        name: The member's file name.
        size: The member's size.
        dest: Where it must land, relative to `save_root`.
    """
    body = import_zip({f".import/save/{name}": b"\0" * size})

    result = preflight_import(flycast.Flycast(), body, rom_file=None)

    assert result.refusals == ()
    assert [(p.dest, p.sidecars) for p in result.placements] == [(PurePosixPath(dest), ())]


@pytest.mark.parametrize(
    ("name", "size", "reason", "detail"),
    [
        ("sub/vmu_save_A1.bin", _VMU_BYTES, "unrecognised_layout", "expected a single file"),
        ("Game.srm", 8192, "source_incompatible", "a RetroArch save file"),
        ("vmu_save_A1.bin", 4096, "unrecognised_layout", _wrong_size(4096)),
        ("vmu_save_E1.bin", _VMU_BYTES, "unrecognised_layout", None),
        ("vmu_save_A3.bin", _VMU_BYTES, "unrecognised_layout", None),
        ("dc_nvmem.bin", 0, "incomplete_unit", "the file is empty"),
        ("Game.vms", 512, "needs_conversion", _export_format(".vms")),
        ("Game.DCI", 512, "needs_conversion", _export_format(".dci")),
        ("nvmem.bin", 16, "unrecognised_layout", None),
        ("eeprom.bin", 16, "unrecognised_layout", None),
        ("Game.state", 16, "unrecognised_layout", "a Flycast resume state: declare it as kind state"),
    ],
)
def test_a_save_flycast_cannot_read_is_refused(
    data_dir: Path, name: str, size: int, reason: str, detail: Optional[str]
) -> None:
    """A save in the wrong place, size or format is refused with the reason, before anything is written.

    `nvmem.bin` and `eeprom.bin` are the arcade names; the broker boots no
    arcade content, and the Dreamcast flash is `dc_nvmem.bin`.

    Args:
        data_dir: The patched data dir.
        name: The member's path below `.import/save/`.
        size: The member's size.
        reason: The refusal code.
        detail: The refusal's detail.
    """
    body = import_zip({f".import/save/{name}": b"\0" * size})

    result = preflight_import(flycast.Flycast(), body, rom_file=None)

    assert [(r.reason, r.member, r.detail) for r in result.refusals] == [
        (reason, f".import/save/{name}", detail)
    ]
    assert result.placements == ()


@pytest.mark.parametrize(
    "name",
    [
        "dc_boot.bin",
        "dc_flash.bin",
        "emu.cfg",
        "Game.state.rom",
        "Game.state.untrusted",
        "Game.state.untrusted.rom",
    ],
)
def test_a_save_may_not_overwrite_the_bios_the_config_or_a_marker(data_dir: Path, name: str) -> None:
    """The BIOS pair, emu.cfg, owner markers and set-aside states are the broker's, not the player's.

    Args:
        data_dir: The patched data dir.
        name: The protected file name.
    """
    body = import_zip({f".import/save/{name}": b"x"})

    result = preflight_import(flycast.Flycast(), body, rom_file=None)

    assert [(r.reason, r.detail) for r in result.refusals] == [
        ("protected_destination", f"flycast/{name} is emulator configuration")
    ]


def test_a_state_lands_as_the_rom_s_resume_state_with_its_owner_marker(
    data_dir: Path, rom_root: Path
) -> None:
    """Whatever the member is called, it becomes `<rom stem>.state`, marked as this rom's.

    Args:
        data_dir: The patched data dir.
        rom_root: The patched rom root.
    """
    rom = _rom(rom_root)
    body = import_zip({".import/state/Other Name.STATE": b"progress"})

    result = preflight_import(flycast.Flycast(), body, rom_file=rom, resume_slot=0)

    assert result.refusals == ()
    (placement,) = result.placements
    assert placement.dest == PurePosixPath("flycast/Game (USA).state")
    assert placement.sidecars == (
        (PurePosixPath("flycast/Game (USA).state.rom"), f"{rom.resolve()}\n".encode()),
    )


@pytest.mark.parametrize(
    ("name", "data", "reason", "detail"),
    [
        ("Game.state1", b"x", "source_incompatible", "a RetroArch (libretro) state"),
        ("Game.state.auto", b"x", "source_incompatible", "a RetroArch (libretro) state"),
        ("Game.state", b"", "incomplete_unit", "the file is empty"),
        ("Game.sav", b"x", "unrecognised_layout", None),
        ("sub/Game.state", b"x", "unrecognised_layout", "expected a single file"),
    ],
)
def test_a_state_flycast_cannot_resume_is_refused(
    data_dir: Path, rom_root: Path, name: str, data: bytes, reason: str, detail: Optional[str]
) -> None:
    """A RetroArch state, an empty file, another name or a nested file is refused.

    Args:
        data_dir: The patched data dir.
        rom_root: The patched rom root.
        name: The member's path below `.import/state/`.
        data: The member's bytes.
        reason: The refusal code.
        detail: The refusal's detail.
    """
    body = import_zip({f".import/state/{name}": data})

    result = preflight_import(flycast.Flycast(), body, rom_file=_rom(rom_root), resume_slot=0)

    assert [(r.reason, r.member, r.detail) for r in result.refusals] == [
        (reason, f".import/state/{name}", detail)
    ]


def test_a_state_with_no_rom_to_name_it_after_is_refused(data_dir: Path) -> None:
    """Without a rom file there is no name Flycast would auto-load the state under.

    Args:
        data_dir: The patched data dir.
    """
    body = import_zip({".import/state/Game.state": b"x"})

    result = preflight_import(flycast.Flycast(), body, rom_file=None, resume_slot=0)

    assert [(r.reason, r.detail) for r in result.refusals] == [
        ("destination_unresolvable", "no rom file to name the state after")
    ]


def test_a_state_whose_owner_marker_name_is_too_long_is_refused(data_dir: Path, rom_root: Path) -> None:
    """A state that fits the name limit but whose `.rom` marker does not is refused in preflight.

    The marker is written after the working slot is cleared, so a name only
    the marker overflows has to be caught before anything is touched.

    Args:
        data_dir: The patched data dir.
        rom_root: The patched rom root.
    """
    stem = "A" * 247
    state = f"{stem}.state"
    assert len(state.encode()) == 253
    body = import_zip({".import/state/Game.state": b"x"})

    result = preflight_import(flycast.Flycast(), body, rom_file=_rom(rom_root, f"{stem}.cdi"), resume_slot=0)

    assert result.placements == ()
    assert [(r.reason, r.member, r.detail) for r in result.refusals] == [
        (
            "unsafe_path",
            ".import/state/Game.state",
            f"renamed to {state!r}: component longer than 251 bytes",
        )
    ]


def test_a_state_without_a_resume_slot_is_refused(data_dir: Path, rom_root: Path) -> None:
    """Without `resume_slot` the state is never loaded, and the exit dump would overwrite it.

    Args:
        data_dir: The patched data dir.
        rom_root: The patched rom root.
    """
    body = import_zip({".import/state/Game.state": b"x"})

    result = preflight_import(flycast.Flycast(), body, rom_file=_rom(rom_root), resume_slot=None)

    assert [(r.reason, r.expected) for r in result.refusals] == [
        ("resume_slot_required", "save.resume_slot set on the activate")
    ]


def test_an_imported_state_beside_an_archived_one_is_refused(data_dir: Path, rom_root: Path) -> None:
    """Flycast resumes one state; one in the archive already counts toward that one.

    The archived state's marker never counts as a second state: `Other.state.rom`
    does not end in `.state`, so Flycast's `save_file_kind` labels it a `save`.
    (Its `*.rom` glob also makes it protected, which the count skips as well.)

    Args:
        data_dir: The patched data dir.
        rom_root: The patched rom root.
    """
    body = import_zip(
        {".import/state/Game.state": b"x"},
        v1={"flycast/Other.state": b"old", "flycast/Other.state.rom": b"/romm/Other.cdi\n"},
    )

    result = preflight_import(flycast.Flycast(), body, rom_file=_rom(rom_root), resume_slot=0)

    assert [(r.reason, r.expected, r.detail) for r in result.refusals] == [
        ("destination_conflict", "at most 1 state member(s)", "2 state members in the archive")
    ]


@pytest.mark.parametrize(
    ("name", "dest"),
    [("card.bin", "flycast/vmu_save_A1.bin"), ("vmu_save_c2.bin", "flycast/vmu_save_C2.bin")],
)
def test_a_card_fills_the_socket_its_name_picks_or_a1(data_dir: Path, name: str, dest: str) -> None:
    """A raw VMU image goes into the socket its name picks, or controller A's first.

    Args:
        data_dir: The patched data dir.
        name: The member's file name.
        dest: Where it must land.
    """
    body = import_zip({f".import/memcard/{name}": b"\0" * _VMU_BYTES})

    result = preflight_import(flycast.Flycast(), body, rom_file=None)

    assert result.refusals == ()
    assert [p.dest for p in result.placements] == [PurePosixPath(dest)]


@pytest.mark.parametrize(
    ("name", "size", "reason", "detail"),
    [
        ("card.vmi", 512, "needs_conversion", _export_format(".vmi")),
        ("card.dcm", _VMU_BYTES, "needs_conversion", _export_format(".dcm")),
        ("card.srm", _VMU_BYTES, "source_incompatible", "a RetroArch save file"),
        ("card.bin", 1024, "unrecognised_layout", _wrong_size(1024)),
        ("sub/card.bin", _VMU_BYTES, "unrecognised_layout", "expected a single file"),
    ],
)
def test_a_card_that_is_not_a_raw_vmu_image_is_refused(
    data_dir: Path, name: str, size: int, reason: str, detail: str
) -> None:
    """A VMU export format, a RetroArch file, a wrong size or a nested file is refused.

    Args:
        data_dir: The patched data dir.
        name: The member's path below `.import/memcard/`.
        size: The member's size.
        reason: The refusal code.
        detail: The refusal's detail.
    """
    body = import_zip({f".import/memcard/{name}": b"\0" * size})

    result = preflight_import(flycast.Flycast(), body, rom_file=None)

    assert [(r.reason, r.member, r.detail) for r in result.refusals] == [
        (reason, f".import/memcard/{name}", detail)
    ]


def test_a_card_and_a_save_for_the_same_socket_are_both_refused(data_dir: Path) -> None:
    """Two members landing on vmu_save_A1.bin are a conflict, not a silent overwrite.

    Args:
        data_dir: The patched data dir.
    """
    vmu = b"\0" * _VMU_BYTES
    body = import_zip({".import/memcard/card.bin": vmu, ".import/save/vmu_save_A1.bin": vmu})

    result = preflight_import(flycast.Flycast(), body, rom_file=None)

    assert sorted((r.reason, r.member) for r in result.refusals) == [
        ("destination_conflict", ".import/memcard/card.bin"),
        ("destination_conflict", ".import/save/vmu_save_A1.bin"),
    ]


def test_discovery_names_the_slot_an_archive_state_resumes_through(client: TestClient) -> None:
    """Flycast has no mid-session states, but RomM still needs the slot to send as resume_slot.

    Args:
        client: The app, served without a secret.
    """
    params = {"emulator": "flycast", "platform": "dc"}
    response = client.get(f"{PREFIX}/api/session/import-spec", params=params)

    assert response.status_code == 200
    assert (response.json()["state_channel"], response.json()["state_slot"]) == ("archive", 0)


def test_an_imported_vmu_is_written_where_flycast_mounts_it(data_dir: Path) -> None:
    """The restore writes the image under its canonical name, byte for byte.

    Args:
        data_dir: The patched data dir.
    """
    emu = flycast.Flycast()
    image = bytes(range(256)) * (_VMU_BYTES // 256)
    body = import_zip({".import/save/VMU_SAVE_b1.bin": image})

    report = restore_import(emu, body, preflight_import(emu, body, rom_file=None))

    assert (report["imported"], report["failed"]) == (1, 0)
    assert (data_dir / "vmu_save_B1.bin").read_bytes() == image


def test_an_imported_state_is_resumed_by_the_next_launch(
    data_dir: Path, rom_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Import, restore and launch: the state and its marker land, and Flycast auto-loads it.

    Args:
        data_dir: The patched data dir.
        rom_root: The patched rom root.
        monkeypatch: Pytest's attribute patcher.
    """
    emu = flycast.Flycast()
    rom = _rom(rom_root)
    body = import_zip({".import/state/Game.state": b"progress"})

    report = restore_import(emu, body, preflight_import(emu, body, rom_file=rom, resume_slot=0))

    assert (report["imported"], report["failed"]) == (1, 0)
    assert (data_dir / "Game (USA).state").read_bytes() == b"progress"
    assert (data_dir / "Game (USA).state.rom").read_bytes() == f"{rom.resolve()}\n".encode()

    monkeypatch.setattr(flycast.Flycast, "stop", lambda self: None)
    spawned: dict[str, list[str]] = {}

    def fake_spawn(
        self: flycast.Flycast, cmd: list[str], env: dict[str, str], stdin_pipe: bool = False
    ) -> None:
        """Record the command instead of starting Flycast.

        Args:
            self: The emulator.
            cmd: The argv.
            env: The environment; unused.
            stdin_pipe: Unused; matches `_spawn`.
        """
        spawned["cmd"] = cmd

    monkeypatch.setattr(flycast.Flycast, "_spawn", fake_spawn)

    emu.launch(rom, resume_slot=0)

    assert "config:Dreamcast.AutoLoadState=yes" in spawned["cmd"][2]
