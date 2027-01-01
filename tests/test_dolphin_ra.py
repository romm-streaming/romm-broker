"""Dolphin RetroAchievements login pin (romm-broker#117).

The login RomM sends is written to `RetroAchievements.ini` before the spawn,
0600, and blanked on every teardown path, leaving every other key alone. The
token never reaches the command line, a log, `/status` or the exit report.
"""

import logging
import os
import stat
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from webstation_broker.emulators import base, clear_ra_logins, dolphin

from .conftest import PREFIX

TOKEN = "FakeDolphinTok3n.abc-XYZ_0123456789"
"""An obvious fake; never a real token."""


def _login() -> base.RetroAchievementsLogin:
    """The test login.

    Returns:
        A login for `ana_ra` with `TOKEN`.
    """
    return base.RetroAchievementsLogin(username="ana_ra", token=TOKEN)


def _keys(path: Path) -> dict[str, str]:
    """The `[Achievements]` keys of an INI (matched case-insensitively), lowercased, last one winning.

    Args:
        path: The INI to read.

    Returns:
        Lowercased key to stripped value.
    """
    found: dict[str, str] = {}
    in_section = False
    for line in path.read_text().splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]") and "]" not in stripped[1:-1]:
            in_section = stripped[1:-1].lower() == "achievements"
            continue
        if in_section and "=" in stripped:
            key, _, value = stripped.partition("=")
            found[key.strip().lower()] = value.strip()
    return found


@pytest.fixture
def ra_ini(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point Dolphin's config directory and `RA_CONFIG` at tmp_path.

    Args:
        monkeypatch: The pytest monkeypatch fixture.
        tmp_path: The per-test temporary directory.

    Returns:
        The redirected `RetroAchievements.ini` path (not created).
    """
    cfg = tmp_path / "cfg" / "dolphin-emu"
    monkeypatch.setattr(dolphin, "CONFIG_DIR", cfg)
    monkeypatch.setattr(dolphin, "RA_CONFIG", cfg / "RetroAchievements.ini")
    return cfg / "RetroAchievements.ini"


@pytest.fixture
def spawned(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[list[str]]:
    """Stub everything `launch` touches but the RA pin, and capture each spawn's command.

    Args:
        monkeypatch: The pytest monkeypatch fixture.
        tmp_path: The per-test temporary directory.

    Returns:
        The commands `_spawn` was called with, in order.
    """
    cmds: list[list[str]] = []
    monkeypatch.setattr(dolphin, "USER_DIR", tmp_path / "data" / "dolphin-emu")
    monkeypatch.setattr(dolphin, "STATE_DIR", tmp_path / "data" / "dolphin-emu" / "StateSaves")
    monkeypatch.setattr(dolphin, "_seed_gcpad", lambda: None)
    monkeypatch.setattr(dolphin.Dolphin, "_spawn", lambda self, cmd, env: cmds.append(cmd))
    return cmds


def _rom(tmp_path: Path) -> Path:
    """A stub GameCube disc.

    Args:
        tmp_path: The per-test temporary directory.

    Returns:
        The disc path.
    """
    rom = tmp_path / "Game.iso"
    rom.write_bytes(b"GXCE01" + b"\0" * 32)
    return rom


class TestPin:
    """AC1, AC2, AC5 and AC6: what `launch` writes and passes."""

    def test_a_login_is_written_before_the_spawn_at_0600(
        self, ra_ini: Path, spawned: list[list[str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC1: Username and ApiToken are on disk, owner-only, by the time Dolphin starts."""
        seen: dict[str, Any] = {}

        def spawn(self: dolphin.Dolphin, cmd: list[str], env: dict[str, str]) -> None:
            seen["keys"] = _keys(ra_ini)
            seen["mode"] = stat.S_IMODE(ra_ini.stat().st_mode)

        monkeypatch.setattr(dolphin.Dolphin, "_spawn", spawn)
        old = os.umask(0o022)
        try:
            emu = dolphin.Dolphin()
            emu.apply_ra_login(_login())
            emu.launch(_rom(tmp_path), None)
        finally:
            os.umask(old)

        assert seen["keys"]["username"] == "ana_ra"
        assert seen["keys"]["apitoken"] == TOKEN
        assert seen["mode"] == 0o600
        assert emu._ra_login is None

    def test_the_token_never_reaches_the_command_line(
        self, ra_ini: Path, spawned: list[list[str]], tmp_path: Path
    ) -> None:
        """AC1/AC4: no `-C` override carries the login, which `ps` would show."""
        emu = dolphin.Dolphin()
        emu.apply_ra_login(_login())
        emu.launch(_rom(tmp_path), None)

        cmd = " ".join(spawned[0])
        assert TOKEN not in cmd
        assert "ana_ra" not in cmd
        assert "ApiToken" not in cmd
        assert "Username" not in cmd

    def test_a_login_switches_achievements_on_and_hardcore_off_for_the_run(
        self, ra_ini: Path, spawned: list[list[str]], tmp_path: Path
    ) -> None:
        """Enabled on and hardcore off for a pinned session, as one-run overrides never written to disk."""
        emu = dolphin.Dolphin()
        emu.apply_ra_login(_login())
        emu.launch(_rom(tmp_path), None)

        cmd = spawned[0]
        assert "Achievements.Achievements.Enabled=True" in cmd
        assert "Achievements.Achievements.HardcoreEnabled=False" in cmd
        assert cmd[cmd.index("Achievements.Achievements.Enabled=True") - 1] == "-C"
        assert "enabled" not in _keys(ra_ini)
        assert "hardcoreenabled" not in _keys(ra_ini)

    def test_the_constants_switch_the_overrides_off(
        self, ra_ini: Path, spawned: list[list[str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With both module constants disabled, no RA `-C` override is passed at launch."""
        monkeypatch.setattr(dolphin, "RA_FORCE_ENABLED", False)
        monkeypatch.setattr(dolphin, "RA_PIN_HARDCORE", None)
        emu = dolphin.Dolphin()
        emu.apply_ra_login(_login())
        emu.launch(_rom(tmp_path), None)

        assert not [arg for arg in spawned[0] if arg.startswith("Achievements.")]
        assert _keys(ra_ini)["apitoken"] == TOKEN

    def test_no_login_passes_no_overrides_and_blanks_a_leftover(
        self, ra_ini: Path, spawned: list[list[str]], tmp_path: Path
    ) -> None:
        """AC2: without a login, a login left in the file is blanked and nothing RA is forced."""
        ra_ini.parent.mkdir(parents=True)
        ra_ini.write_text(
            "[Achievements]\nEnabled = True\nUsername = someone\nApiToken = LeftoverFakeToken\n"
        )
        emu = dolphin.Dolphin()
        emu.apply_ra_login(None)
        emu.launch(_rom(tmp_path), None)

        keys = _keys(ra_ini)
        assert keys["username"] == ""
        assert keys["apitoken"] == ""
        assert keys["enabled"] == "True"
        assert not [arg for arg in spawned[0] if arg.startswith("Achievements.")]

    @pytest.mark.parametrize("section", ["[achievements]", "[ACHIEVEMENTS]"])
    def test_no_login_blanks_leftover_under_case_varied_section(
        self, section: str, ra_ini: Path, spawned: list[list[str]], tmp_path: Path
    ) -> None:
        """AC2: Dolphin matches section names case-insensitively, so no-login launch blanks them too."""
        ra_ini.parent.mkdir(parents=True)
        ra_ini.write_text(f"{section}\nEnabled = True\nUsername = someone\nApiToken = {TOKEN}\n")
        emu = dolphin.Dolphin()
        emu.apply_ra_login(None)
        emu.launch(_rom(tmp_path), None)

        text = ra_ini.read_text()
        assert TOKEN not in text
        keys = _keys(ra_ini)
        assert keys["username"] == ""
        assert keys["apitoken"] == ""
        assert keys["enabled"] == "True"
        assert not [arg for arg in spawned[0] if arg.startswith("Achievements.")]

    def test_no_login_and_no_file_creates_nothing(
        self, ra_ini: Path, spawned: list[list[str]], tmp_path: Path
    ) -> None:
        """AC6: a launch without a login behaves as before and writes no file."""
        dolphin.Dolphin().launch(_rom(tmp_path), None)

        assert not ra_ini.exists()
        assert spawned

    def test_a_pin_keeps_the_other_keys_and_sections(
        self, ra_ini: Path, spawned: list[list[str]], tmp_path: Path
    ) -> None:
        """AC6: every other line of the player's file is kept byte for byte."""
        ra_ini.parent.mkdir(parents=True)
        ra_ini.write_bytes(
            b"[Other]\r\nKeep = 1\r\n[Achievements]\nEnabled = True\nHardcoreEnabled = True\n"
            b"; a comment\nusername=old\nProgressEnabled = True\n"
        )
        emu = dolphin.Dolphin()
        emu.apply_ra_login(_login())
        emu.launch(_rom(tmp_path), None)

        data = ra_ini.read_bytes()
        assert data.startswith(b"[Other]\r\nKeep = 1\r\n[Achievements]\nEnabled = True\n")
        assert b"HardcoreEnabled = True\n; a comment\nUsername = ana_ra\n" in data
        assert b"ProgressEnabled = True\n" in data
        assert f"ApiToken = {TOKEN}\n".encode() in data
        assert b"username=old" not in data

    def test_a_pin_that_cannot_be_written_fails_the_launch(
        self, ra_ini: Path, spawned: list[list[str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An unwritable config fails before the spawn, so the session never runs unpinned."""

        def boom(*args: Any, **kwargs: Any) -> None:
            raise PermissionError(13, "denied")

        monkeypatch.setattr(base, "write_private_file", boom)
        emu = dolphin.Dolphin()
        emu.apply_ra_login(_login())

        with pytest.raises(OSError):
            emu.launch(_rom(tmp_path), None)
        assert not spawned

    def test_a_leftover_login_that_cannot_be_blanked_fails_the_launch(
        self, ra_ini: Path, spawned: list[list[str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC2: a no-login session never starts on somebody else's login it could not clear."""
        ra_ini.parent.mkdir(parents=True)
        ra_ini.write_text(f"[Achievements]\nUsername = someone\nApiToken = {TOKEN}\n")

        def boom(*args: Any, **kwargs: Any) -> None:
            raise PermissionError(13, "denied")

        monkeypatch.setattr(base, "write_private_file", boom)

        with pytest.raises(OSError) as err:
            dolphin.Dolphin().launch(_rom(tmp_path), None)
        assert TOKEN not in str(err.value)
        assert not spawned

    def test_a_held_login_is_not_in_repr(self) -> None:
        """AC4: the object holding the login between activate and launch never prints the token."""
        emu = dolphin.Dolphin()
        emu.apply_ra_login(_login())

        assert TOKEN not in repr(emu)
        assert TOKEN not in repr(emu._ra_login)


class TestClear:
    """AC3, AC4 and AC6: `clear_ra_login` on every teardown path."""

    def test_clear_blanks_both_and_keeps_the_rest(self, ra_ini: Path) -> None:
        """AC3/AC6: Username and ApiToken go empty; Enabled, Hardcore and other keys stay."""
        ra_ini.parent.mkdir(parents=True)
        ra_ini.write_text(
            "[Achievements]\nEnabled = True\nHardcoreEnabled = False\n"
            f"Username = ana_ra\nApiToken = {TOKEN}\nHostUrl = \n"
        )

        dolphin.Dolphin.clear_ra_login()

        text = ra_ini.read_text()
        assert TOKEN not in text
        keys = _keys(ra_ini)
        assert keys["username"] == ""
        assert keys["apitoken"] == ""
        assert keys["enabled"] == "True"
        assert keys["hardcoreenabled"] == "False"
        assert "hosturl" in keys
        assert stat.S_IMODE(ra_ini.stat().st_mode) == 0o600

    def test_clear_catches_dolphin_rewriting_at_its_own_exit(
        self, ra_ini: Path, spawned: list[list[str]], tmp_path: Path
    ) -> None:
        """AC3: Dolphin saves the token back (login callback, alias fix) after the pin; the scrub wins."""
        emu = dolphin.Dolphin()
        emu.apply_ra_login(_login())
        emu.launch(_rom(tmp_path), None)
        # What Dolphin's IniFile::Save writes: its own key order, `Key = Value`.
        ra_ini.write_text(f"[Achievements]\nApiToken = {TOKEN}\nEnabled = True\nUsername = Ana_RA\n")

        dolphin.Dolphin.clear_ra_login()

        assert TOKEN not in ra_ini.read_text()
        assert _keys(ra_ini)["username"] == ""
        assert _keys(ra_ini)["enabled"] == "True"

    def test_clear_blanks_every_duplicate_and_any_case(self, ra_ini: Path) -> None:
        """AC5: a duplicate or oddly cased key cannot keep a token alive."""
        ra_ini.parent.mkdir(parents=True)
        ra_ini.write_text(f"[Achievements]\napitoken={TOKEN}\nAPITOKEN  =  {TOKEN}\nUSERNAME=x\n")

        dolphin.Dolphin.clear_ra_login()

        assert TOKEN not in ra_ini.read_text()
        assert _keys(ra_ini) == {"username": "", "apitoken": ""}

    @pytest.mark.parametrize("section", ["[achievements]", "[ACHIEVEMENTS]"])
    def test_clear_blanks_case_varied_section(self, section: str, ra_ini: Path) -> None:
        """AC3: `[achievements]` and `[ACHIEVEMENTS]` are scrubbed just like `[Achievements]`."""
        ra_ini.parent.mkdir(parents=True)
        ra_ini.write_text(f"{section}\nEnabled = True\nUsername = ana_ra\nApiToken = {TOKEN}\n")

        dolphin.Dolphin.clear_ra_login()

        text = ra_ini.read_text()
        assert TOKEN not in text
        keys = _keys(ra_ini)
        assert keys["username"] == ""
        assert keys["apitoken"] == ""
        assert keys["enabled"] == "True"
        assert stat.S_IMODE(ra_ini.stat().st_mode) == 0o600

    def test_clear_ignores_malformed_section_header_with_embedded_bracket(self, ra_ini: Path) -> None:
        """A header containing an embedded `]` is not treated as `[Achievements]`."""
        ra_ini.parent.mkdir(parents=True)
        original = f"[Achievements]extra]\nUsername = ana_ra\nApiToken = {TOKEN}\n".encode()
        ra_ini.write_bytes(original)

        dolphin.Dolphin.clear_ra_login()

        assert ra_ini.read_bytes() == original

    def test_clear_leaves_a_token_outside_the_section_alone(self, ra_ini: Path) -> None:
        """AC6: only `[Achievements]` is Dolphin's login; another section is not touched."""
        ra_ini.parent.mkdir(parents=True)
        original = b"[Other]\nApiToken = not-ours\n"
        ra_ini.write_bytes(original)

        dolphin.Dolphin.clear_ra_login()

        assert ra_ini.read_bytes() == original

    def test_clear_is_idempotent_and_does_not_rewrite_a_blank_file(self, ra_ini: Path) -> None:
        """AC6: an already blank file is left as it is, so a second clear is a no-op."""
        ra_ini.parent.mkdir(parents=True)
        ra_ini.write_text(f"[Achievements]\nUsername = ana_ra\nApiToken = {TOKEN}\n")
        dolphin.Dolphin.clear_ra_login()
        first = ra_ini.read_bytes()
        mtime = ra_ini.stat().st_mtime_ns

        dolphin.Dolphin.clear_ra_login()

        assert ra_ini.read_bytes() == first
        assert ra_ini.stat().st_mtime_ns == mtime

    def test_clear_with_no_file_creates_none(self, ra_ini: Path) -> None:
        """AC6: a missing file stays missing."""
        dolphin.Dolphin.clear_ra_login()

        assert not ra_ini.exists()
        assert not ra_ini.parent.exists()

    def test_clear_removes_leftover_temp_files(self, ra_ini: Path) -> None:
        """AC3: a killed write's temp file, the broker's or Dolphin's `.xxx`, can hold a token."""
        ra_ini.parent.mkdir(parents=True)
        ours = ra_ini.parent / ".RetroAchievements.ini.abc123"
        theirs = ra_ini.parent / "RetroAchievements.ini.xxx"
        other = ra_ini.parent / "Dolphin.ini"
        for path in (ours, theirs):
            path.write_text(f"[Achievements]\nApiToken = {TOKEN}\n")
        other.write_text("[General]\n")

        dolphin.Dolphin.clear_ra_login()

        assert not ours.exists()
        assert not theirs.exists()
        assert other.exists()

    def test_clear_never_raises_and_logs_no_token(
        self, ra_ini: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """AC4/AC6: an unwritable file is logged by path only, and the hook returns."""
        ra_ini.parent.mkdir(parents=True)
        ra_ini.write_text(f"[Achievements]\nUsername = ana_ra\nApiToken = {TOKEN}\n")

        def boom(*args: Any, **kwargs: Any) -> None:
            raise PermissionError(13, "denied")

        monkeypatch.setattr(base, "write_private_file", boom)

        with caplog.at_level(logging.DEBUG):
            dolphin.Dolphin.clear_ra_login()

        assert "could not clear" in caplog.text
        assert str(ra_ini) in caplog.text
        assert TOKEN not in caplog.text
        assert "ana_ra" not in caplog.text

    def test_clear_on_an_unreadable_file_never_raises(
        self, ra_ini: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """AC6: a read error is logged by path and swallowed."""
        ra_ini.parent.mkdir(parents=True)
        ra_ini.write_text("[Achievements]\n")
        real = Path.read_bytes

        def read_bytes(self: Path) -> bytes:
            if self == ra_ini:
                raise PermissionError(13, "denied")
            return real(self)

        monkeypatch.setattr(Path, "read_bytes", read_bytes)

        with caplog.at_level(logging.WARNING):
            dolphin.Dolphin.clear_ra_login()

        assert "could not read" in caplog.text

    def test_startup_and_reap_clear_dolphin_too(self, ra_ini: Path) -> None:
        """AC3: `clear_ra_logins`, run at broker startup and the orphan reap, reaches Dolphin."""
        ra_ini.parent.mkdir(parents=True)
        ra_ini.write_text(f"[Achievements]\nUsername = ana_ra\nApiToken = {TOKEN}\n")

        clear_ra_logins()

        assert TOKEN not in ra_ini.read_text()

    def test_ra_config_is_not_in_the_save_archive(self) -> None:
        """AC7: the config directory sits outside every subtree the archive carries."""
        root = dolphin.Dolphin.save_root
        for sub in dolphin.Dolphin.save_subtrees:
            assert root / sub not in dolphin.RA_CONFIG.parents
        assert dolphin.CONFIG_DIR != dolphin.USER_DIR


class TestRoutes:
    """AC1, AC3 and AC4 through the API."""

    def test_activate_pins_then_exit_blanks_and_nothing_leaks(
        self,
        client: TestClient,
        broker_dirs: dict[str, Path],
        ra_ini: Path,
        spawned: list[list[str]],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Pinned while it runs, blank after exit, never in a log, /status or the exit report."""
        monkeypatch.setattr(dolphin, "ROM_ROOT", broker_dirs["roms"])
        monkeypatch.setattr(dolphin.Dolphin, "save_root", tmp_path / "data" / "dolphin-emu")
        monkeypatch.setattr(dolphin.Dolphin, "alive", lambda self: False)
        game = broker_dirs["roms"] / "Game.iso"
        game.write_bytes(b"GXCE01" + b"\0" * 32)
        body = {
            "session_id": "sess-1",
            "emulator": "dolphin",
            "user": {"id": 1, "username": "ana", "display_name": "Ana"},
            "rom": {"id": 5, "name": "Game", "platform": "ngc", "path": str(game)},
            "retroachievements": {"username": "ana_ra", "token": TOKEN},
        }

        with caplog.at_level(logging.DEBUG):
            activated = client.post(f"{PREFIX}/api/session/activate", json=body)
            assert activated.status_code == 200, activated.text
            assert _keys(ra_ini)["apitoken"] == TOKEN
            status = client.get(f"{PREFIX}/api/session/status").text
            exited = client.post(f"{PREFIX}/api/session/exit")

        assert exited.status_code == 200
        assert _keys(ra_ini) == {"username": "", "apitoken": ""}
        for text in (activated.text, status, exited.text, caplog.text, " ".join(spawned[0])):
            assert TOKEN not in text
