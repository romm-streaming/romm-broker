"""PCSX2 RetroAchievements login pin (romm-broker#115).

The login RomM sends is written to `PCSX2.ini` (`Username`, `LoginTimestamp`,
plus `Enabled` and `ChallengeMode` per the module constants) and
`inis/secrets.ini` (`Token`, mode 0600) before launch, and scrubbed on every
teardown path, keeping every other key and line intact. The token never reaches
the command line, a log, `/status`, the exit report, or a save archive.
"""

import io
import logging
import os
import stat
import time
import zipfile
from pathlib import Path
from typing import Any, Optional

import pytest
from fastapi.testclient import TestClient

from webstation_broker import saves, session
from webstation_broker.emulators import base, clear_ra_logins, pcsx2

from .conftest import PREFIX

TOKEN = "FakePcsx2Tok3n.abc-XYZ_0123456789"
"""An obvious fake; never a real token."""


def _login(username: str = "ana_ra", token: str = TOKEN) -> base.RetroAchievementsLogin:
    """Build a test RetroAchievements login.

    Args:
        username: Account name to carry.
        token: Fake Connect token to carry.

    Returns:
        The login dataclass.
    """
    return base.RetroAchievementsLogin(username=username, token=token)


def _section_keys(path: Path, section: str = "Achievements") -> dict[str, str]:
    """Read one INI section's keys, lowercased, last one winning.

    Args:
        path: The INI file to read.
        section: Section name without brackets, matched case-insensitively.

    Returns:
        Lowercased key to stripped value.
    """
    found: dict[str, str] = {}
    in_section = False
    target = section.lower()
    for line in path.read_text().splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_section = stripped[1:-1].lower() == target
            continue
        if in_section and "=" in stripped:
            key, _, value = stripped.partition("=")
            found[key.strip().lower()] = value.strip()
    return found


@pytest.fixture
def pcsx2_inis(pcsx2_inis_in_tmp: Path) -> tuple[Path, Path]:
    """Return the redirected `(PCSX2.ini, secrets.ini)` paths under the isolated data root.

    Args:
        pcsx2_inis_in_tmp: Autouse fixture pointing PCSX2's data root at a fresh temp dir.

    Returns:
        Tuple of `(INI_PATH, SECRETS_INI_PATH)` (neither file created yet).
    """
    return pcsx2_inis_in_tmp / "inis" / "PCSX2.ini", pcsx2_inis_in_tmp / "inis" / "secrets.ini"


@pytest.fixture
def spawned(monkeypatch: pytest.MonkeyPatch) -> list[tuple[list[str], dict[str, str]]]:
    """Stub patches fetch, watchdog thread, and `_spawn` while keeping `_patch_ini` and RA pin real.

    Args:
        monkeypatch: The pytest monkeypatch fixture.

    Returns:
        List of `(cmd, env)` tuples passed to `_spawn`, in order.
    """
    calls: list[tuple[list[str], dict[str, str]]] = []
    monkeypatch.setattr(pcsx2, "_ensure_patches_zip", lambda: None)
    monkeypatch.setattr(pcsx2, "Thread", lambda **kw: type("T", (), {"start": lambda s: None})())
    monkeypatch.setattr(pcsx2.Pcsx2, "_spawn", lambda self, cmd, env: calls.append((cmd, env)))
    return calls


def _rom(root: Path, name: str = "Game.iso") -> Path:
    """Create a stub PS2 disc image under `root`.

    Args:
        root: Directory to create the image in.
        name: Disc filename.

    Returns:
        The created path.
    """
    rom = root / name
    rom.write_bytes(b"ps2-disc")
    return rom


class TestPin:
    """AC1, AC2, AC4, AC5, and AC6: pinning and no-login scrubbing during `launch`."""

    def test_a_login_pins_pcsx2_ini_and_secrets_ini_at_0600_before_spawn(
        self,
        pcsx2_inis: tuple[Path, Path],
        spawned: list[tuple[list[str], dict[str, str]]],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """AC1: PCSX2.ini and secrets.ini carry the pinned login at 0600 before pcsx2-qt starts."""
        ini_path, secrets_path = pcsx2_inis
        seen: dict[str, Any] = {}
        replace_modes: dict[Path, int] = {}
        real_replace = os.replace

        def spy_replace(src: Any, dst: Any) -> None:
            replace_modes[Path(dst)] = stat.S_IMODE(os.stat(src).st_mode)
            real_replace(src, dst)

        def capture_spawn(self: pcsx2.Pcsx2, cmd: list[str], env: dict[str, str]) -> None:
            seen["ini_keys"] = _section_keys(ini_path, "Achievements")
            seen["emucore"] = _section_keys(ini_path, "EmuCore")
            seen["secrets_keys"] = _section_keys(secrets_path, "Achievements")
            seen["ini_mode"] = stat.S_IMODE(ini_path.stat().st_mode)
            seen["secrets_mode"] = stat.S_IMODE(secrets_path.stat().st_mode)
            seen["cmd"] = cmd
            seen["env"] = env

        monkeypatch.setattr(base.os, "replace", spy_replace)
        monkeypatch.setattr(pcsx2.Pcsx2, "_spawn", capture_spawn)

        before = int(time.time())
        old_umask = os.umask(0o022)
        try:
            emu = pcsx2.Pcsx2()
            emu.apply_ra_login(_login())
            emu.launch(_rom(tmp_path), None)
        finally:
            os.umask(old_umask)
        after = int(time.time())

        assert seen["ini_keys"]["username"] == "ana_ra"
        ts = int(seen["ini_keys"]["logintimestamp"])
        assert before <= ts <= after
        assert seen["ini_keys"]["enabled"] == "true"
        assert seen["ini_keys"]["challengemode"] == "false"
        assert "token" not in seen["ini_keys"]
        assert TOKEN not in ini_path.read_text()

        assert seen["secrets_keys"] == {"token": TOKEN}
        assert seen["secrets_mode"] == 0o600
        assert seen["ini_mode"] == 0o600
        assert replace_modes[secrets_path] == 0o600
        assert replace_modes[ini_path] == 0o600

        # Broker-managed PCSX2.ini keys remain intact.
        assert seen["emucore"]["enablepine"] == "true"
        assert seen["emucore"]["savestateonshutdown"] == "false"
        assert emu._ra_login is None

    def test_pin_removes_legacy_token_from_pcsx2_ini(
        self,
        pcsx2_inis: tuple[Path, Path],
        spawned: list[tuple[list[str], dict[str, str]]],
        tmp_path: Path,
    ) -> None:
        """A legacy `[Achievements] Token` in PCSX2.ini is removed so PCSX2 cannot migrate it over secrets."""
        ini_path, secrets_path = pcsx2_inis
        ini_path.parent.mkdir(parents=True, exist_ok=True)
        ini_path.write_text("[Achievements]\nToken = OldMigratedFakeToken\nUsername = old_user\n")

        emu = pcsx2.Pcsx2()
        emu.apply_ra_login(_login())
        emu.launch(_rom(tmp_path), None)

        assert "OldMigratedFakeToken" not in ini_path.read_text()
        assert "token" not in _section_keys(ini_path, "Achievements")
        assert _section_keys(secrets_path, "Achievements") == {"token": TOKEN}

    def test_the_token_never_reaches_command_line_or_env(
        self,
        pcsx2_inis: tuple[Path, Path],
        spawned: list[tuple[list[str], dict[str, str]]],
        tmp_path: Path,
    ) -> None:
        """AC1/AC4: neither the spawned argv nor environment carries the token or username."""
        emu = pcsx2.Pcsx2()
        emu.apply_ra_login(_login())
        emu.launch(_rom(tmp_path), None)

        cmd, env = spawned[0]
        joined_cmd = " ".join(cmd)
        joined_env = " ".join(f"{k}={v}" for k, v in env.items())
        assert TOKEN not in joined_cmd
        assert "ana_ra" not in joined_cmd
        assert TOKEN not in joined_env
        assert "ana_ra" not in joined_env

    def test_module_constants_control_enabled_and_hardcore(
        self,
        pcsx2_inis: tuple[Path, Path],
        spawned: list[tuple[list[str], dict[str, str]]],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """`RA_FORCE_ENABLED` and `RA_PIN_HARDCORE` gate `Enabled` and `ChallengeMode` writes."""
        ini_path, secrets_path = pcsx2_inis
        ini_path.parent.mkdir(parents=True, exist_ok=True)
        ini_path.write_text("[Achievements]\nEnabled = false\nChallengeMode = true\n")

        monkeypatch.setattr(pcsx2, "RA_FORCE_ENABLED", False)
        monkeypatch.setattr(pcsx2, "RA_PIN_HARDCORE", None)
        emu = pcsx2.Pcsx2()
        emu.apply_ra_login(_login())
        emu.launch(_rom(tmp_path), None)

        keys = _section_keys(ini_path, "Achievements")
        assert keys["username"] == "ana_ra"
        assert keys["enabled"] == "false"
        assert keys["challengemode"] == "true"
        assert _section_keys(secrets_path, "Achievements") == {"token": TOKEN}

        ini_path.write_text("[Achievements]\nEnabled = false\nChallengeMode = false\n")
        monkeypatch.setattr(pcsx2, "RA_PIN_HARDCORE", True)
        emu2 = pcsx2.Pcsx2()
        emu2.apply_ra_login(_login())
        emu2.launch(_rom(tmp_path), None)
        keys2 = _section_keys(ini_path, "Achievements")
        assert keys2["enabled"] == "false"
        assert keys2["challengemode"] == "true"

    def test_no_login_scrubs_leftover_credentials_and_preserves_enabled_and_hardcore(
        self,
        pcsx2_inis: tuple[Path, Path],
        spawned: list[tuple[list[str], dict[str, str]]],
        tmp_path: Path,
    ) -> None:
        """AC2: without a login, leftover credentials in both files are removed and toggles stay untouched."""
        ini_path, secrets_path = pcsx2_inis
        ini_path.parent.mkdir(parents=True, exist_ok=True)
        ini_path.write_text(
            "[Achievements]\n"
            "Enabled = false\n"
            "ChallengeMode = true\n"
            "Username = leftover_user\n"
            "LoginTimestamp = 1700000000\n"
            "Token = LegacyFakeToken\n"
        )
        secrets_path.write_text(f"[Achievements]\nToken = {TOKEN}\n")

        emu = pcsx2.Pcsx2()
        emu.apply_ra_login(None)
        emu.launch(_rom(tmp_path), None)

        ini_keys = _section_keys(ini_path, "Achievements")
        assert "username" not in ini_keys
        assert "logintimestamp" not in ini_keys
        assert "token" not in ini_keys
        assert ini_keys["enabled"] == "false"
        assert ini_keys["challengemode"] == "true"
        assert _section_keys(ini_path, "EmuCore")["enablepine"] == "true"

        assert "token" not in _section_keys(secrets_path, "Achievements")
        assert TOKEN not in secrets_path.read_text()

    def test_no_login_with_no_secrets_file_creates_none(
        self,
        pcsx2_inis: tuple[Path, Path],
        spawned: list[tuple[list[str], dict[str, str]]],
        tmp_path: Path,
    ) -> None:
        """AC6: launching without a login creates no `secrets.ini` and behaves as before."""
        _ini_path, secrets_path = pcsx2_inis

        pcsx2.Pcsx2().launch(_rom(tmp_path), None)

        assert not secrets_path.exists()
        assert len(spawned) == 1

    def test_pin_preserves_other_keys_comments_and_sections(
        self,
        pcsx2_inis: tuple[Path, Path],
        spawned: list[tuple[list[str], dict[str, str]]],
        tmp_path: Path,
    ) -> None:
        """AC6: pinning keeps unrelated sections, comments, and keys in both INIs intact."""
        ini_path, secrets_path = pcsx2_inis
        ini_path.parent.mkdir(parents=True, exist_ok=True)
        ini_path.write_text(
            "[UI]\n"
            "SettingsVersion = 1\n"
            "StartFullscreen = true\n"
            "\n"
            "[Filenames]\n"
            "BIOS = ps2-usa.bin\n"
            "\n"
            "[Achievements]\n"
            "; keep this comment\n"
            "Notifications = true\n"
            "Username = old_user\n"
            "\n"
            "[CustomSection]\n"
            "KeepMe = 42\n"
        )
        secrets_path.write_text("[Other]\nKeepSecret = yes\n\n[Achievements]\n; comment\n")

        emu = pcsx2.Pcsx2()
        emu.apply_ra_login(_login())
        emu.launch(_rom(tmp_path), None)

        ini_text = ini_path.read_text()
        assert "; keep this comment\n" in ini_text
        assert "Notifications = true\n" in ini_text
        assert "BIOS = ps2-usa.bin\n" in ini_text
        assert "[CustomSection]\nKeepMe = 42\n" in ini_text
        assert "old_user" not in ini_text
        assert _section_keys(ini_path, "EmuCore")["enablepine"] == "true"

        secrets_text = secrets_path.read_text()
        assert "[Other]\nKeepSecret = yes\n" in secrets_text
        assert "; comment\n" in secrets_text
        assert _section_keys(secrets_path, "Achievements") == {"token": TOKEN}

    @pytest.mark.parametrize(
        ("username", "token"),
        [
            ("bad\nInjected=1", TOKEN),
            ("bad\rInjected=1", TOKEN),
            ("bad\x00user", TOKEN),
            ("ana_ra", "FakeTok\nInjected=1"),
            ("ana_ra", "FakeTok\rInjected=1"),
            ("ana_ra", "FakeTok\x00tail"),
        ],
    )
    def test_pin_refuses_control_characters_without_leaking_or_writing(
        self,
        username: str,
        token: str,
        pcsx2_inis: tuple[Path, Path],
        spawned: list[tuple[list[str], dict[str, str]]],
        tmp_path: Path,
    ) -> None:
        """AC5: CR, LF, and NUL are refused before either INI is touched and never echoed."""
        ini_path, secrets_path = pcsx2_inis
        emu = pcsx2.Pcsx2()
        emu.apply_ra_login(_login(username=username, token=token))

        with pytest.raises(ValueError) as err:
            emu.launch(_rom(tmp_path), None)

        assert token not in str(err.value)
        assert "Injected" not in str(err.value)
        assert not secrets_path.exists()
        assert "username" not in _section_keys(ini_path, "Achievements")
        assert spawned == []

    def test_unwritable_secrets_ini_fails_launch_and_cleans_pcsx2_ini(
        self,
        pcsx2_inis: tuple[Path, Path],
        spawned: list[tuple[list[str], dict[str, str]]],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A secrets.ini write failure aborts launch before spawn and rolls back the PCSX2.ini pin."""
        ini_path, secrets_path = pcsx2_inis
        real_write = base.write_private_file

        def fail_secrets(path: Path, data: bytes, mode: int = 0o600) -> None:
            if path == secrets_path:
                raise PermissionError(13, "denied")
            real_write(path, data, mode)

        monkeypatch.setattr(base, "write_private_file", fail_secrets)
        emu = pcsx2.Pcsx2()
        emu.apply_ra_login(_login())

        with pytest.raises(OSError) as err:
            emu.launch(_rom(tmp_path), None)

        assert TOKEN not in str(err.value)
        assert spawned == []
        assert not secrets_path.exists()
        ini_keys = _section_keys(ini_path, "Achievements")
        assert "username" not in ini_keys
        assert "logintimestamp" not in ini_keys

    def test_unwritable_pcsx2_ini_fails_launch_before_writing_secrets(
        self,
        pcsx2_inis: tuple[Path, Path],
        spawned: list[tuple[list[str], dict[str, str]]],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An unwritable PCSX2.ini fails before secrets.ini is created or PCSX2 spawns."""
        ini_path, secrets_path = pcsx2_inis

        def fail_ini(path: Path, data: bytes, mode: int = 0o600) -> None:
            raise PermissionError(13, "denied")

        monkeypatch.setattr(base, "write_private_file", fail_ini)
        emu = pcsx2.Pcsx2()
        emu.apply_ra_login(_login())

        with pytest.raises(OSError) as err:
            emu.launch(_rom(tmp_path), None)

        assert TOKEN not in str(err.value)
        assert not secrets_path.exists()
        assert spawned == []

    def test_unscrubbable_leftover_login_fails_no_login_launch(
        self,
        pcsx2_inis: tuple[Path, Path],
        spawned: list[tuple[list[str], dict[str, str]]],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """AC2: a no-login launch never starts if a leftover token in secrets.ini cannot be cleared."""
        _ini_path, secrets_path = pcsx2_inis
        secrets_path.parent.mkdir(parents=True, exist_ok=True)
        secrets_path.write_text(f"[Achievements]\nToken = {TOKEN}\n")

        def fail_write(path: Path, data: bytes, mode: int = 0o600) -> None:
            raise PermissionError(13, "denied")

        monkeypatch.setattr(base, "write_private_file", fail_write)

        with pytest.raises(OSError) as err:
            pcsx2.Pcsx2().launch(_rom(tmp_path), None)

        assert TOKEN not in str(err.value)
        assert spawned == []

    def test_held_login_is_not_in_repr_and_dropped_if_patch_ini_fails(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """AC4: the token never appears in repr, and a failed `_patch_ini` does not leave it held."""
        emu = pcsx2.Pcsx2()
        emu.apply_ra_login(_login())

        assert TOKEN not in repr(emu)
        assert TOKEN not in repr(emu._ra_login)

        def fail_patch() -> None:
            raise RuntimeError("patch failed")

        monkeypatch.setattr(pcsx2, "_ensure_patches_zip", lambda: None)
        monkeypatch.setattr(pcsx2, "_patch_ini", fail_patch)

        with pytest.raises(RuntimeError):
            emu.launch(_rom(tmp_path), None)

        assert emu._ra_login is None


class TestClear:
    """AC3, AC4, AC6, and AC7: scrubbing, idempotence, error resilience, and archive exclusion."""

    def test_clear_removes_credentials_from_both_files_and_keeps_rest(
        self, pcsx2_inis: tuple[Path, Path]
    ) -> None:
        """AC3/AC6: removes Username, LoginTimestamp, and Token (any casing) and keeps everything else."""
        ini_path, secrets_path = pcsx2_inis
        ini_path.parent.mkdir(parents=True, exist_ok=True)
        ini_path.write_text(
            "[EmuCore]\n"
            "EnablePINE = true\n"
            "\n"
            "[achievements]\n"
            "Enabled = true\n"
            "ChallengeMode = false\n"
            "username = ana_ra\n"
            "USERNAME = dup_user\n"
            "LoginTimestamp = 1700000000\n"
            f"token = {TOKEN}\n"
            "Notifications = true\n"
        )
        secrets_path.write_text(f"[Other]\nKeep = 1\n\n[achievements]\ntoken = {TOKEN}\nTOKEN={TOKEN}\n")

        pcsx2.Pcsx2.clear_ra_login()

        ini_text = ini_path.read_text()
        secrets_text = secrets_path.read_text()
        assert TOKEN not in ini_text
        assert "ana_ra" not in ini_text
        assert "dup_user" not in ini_text
        assert "1700000000" not in ini_text
        assert TOKEN not in secrets_text

        ini_keys = _section_keys(ini_path, "Achievements")
        assert ini_keys == {
            "enabled": "true",
            "challengemode": "false",
            "notifications": "true",
        }
        assert _section_keys(ini_path, "EmuCore") == {"enablepine": "true"}
        assert _section_keys(secrets_path, "Achievements") == {}
        assert _section_keys(secrets_path, "Other") == {"keep": "1"}
        assert stat.S_IMODE(ini_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(secrets_path.stat().st_mode) == 0o600

    def test_clear_catches_pcsx2_rewriting_at_its_own_exit(
        self,
        pcsx2_inis: tuple[Path, Path],
        spawned: list[tuple[list[str], dict[str, str]]],
        tmp_path: Path,
    ) -> None:
        """AC3: PCSX2 re-saves PCSX2.ini and secrets.ini on exit or in-app login; post-exit scrub wins."""
        ini_path, secrets_path = pcsx2_inis
        emu = pcsx2.Pcsx2()
        emu.apply_ra_login(_login())
        emu.launch(_rom(tmp_path), None)

        # Simulate PCSX2 rewriting both files during session or shutdown.
        ini_path.write_text(
            "[EmuCore]\nEnablePINE = true\n\n"
            "[Achievements]\nEnabled = true\nChallengeMode = false\n"
            "Username = Ana_RA\nLoginTimestamp = 1700009999\n"
        )
        secrets_path.write_text(f"[Achievements]\nToken = {TOKEN}\n")

        pcsx2.Pcsx2.clear_ra_login()

        assert TOKEN not in secrets_path.read_text()
        assert "Ana_RA" not in ini_path.read_text()
        assert "1700009999" not in ini_path.read_text()
        assert _section_keys(ini_path, "EmuCore") == {"enablepine": "true"}

    def test_clear_leaves_keys_outside_achievements_section_alone(
        self, pcsx2_inis: tuple[Path, Path]
    ) -> None:
        """AC6: only `[Achievements]` is touched; matching key names in other sections stay byte for byte."""
        ini_path, secrets_path = pcsx2_inis
        ini_path.parent.mkdir(parents=True, exist_ok=True)
        orig_ini = b"[Other]\nUsername = keep\nLoginTimestamp = 1\nToken = keep\n"
        orig_secrets = b"[Other]\nToken = keep\n"
        ini_path.write_bytes(orig_ini)
        secrets_path.write_bytes(orig_secrets)

        pcsx2.Pcsx2.clear_ra_login()

        assert ini_path.read_bytes() == orig_ini
        assert secrets_path.read_bytes() == orig_secrets

    def test_clear_is_idempotent_and_does_not_rewrite_clean_files(
        self, pcsx2_inis: tuple[Path, Path], caplog: pytest.LogCaptureFixture
    ) -> None:
        """AC6: a second clear is a quiet no-op that leaves mtime and bytes untouched."""
        ini_path, secrets_path = pcsx2_inis
        ini_path.parent.mkdir(parents=True, exist_ok=True)
        ini_path.write_text("[Achievements]\nUsername = ana_ra\nLoginTimestamp = 123\n")
        secrets_path.write_text(f"[Achievements]\nToken = {TOKEN}\n")

        pcsx2.Pcsx2.clear_ra_login()
        ini_before = (ini_path.stat().st_mtime_ns, ini_path.read_bytes())
        secrets_before = (secrets_path.stat().st_mtime_ns, secrets_path.read_bytes())
        caplog.clear()

        with caplog.at_level(logging.INFO):
            pcsx2.Pcsx2.clear_ra_login()

        assert (ini_path.stat().st_mtime_ns, ini_path.read_bytes()) == ini_before
        assert (secrets_path.stat().st_mtime_ns, secrets_path.read_bytes()) == secrets_before
        assert "cleared the pinned" not in caplog.text

    def test_clear_with_missing_files_creates_nothing(self, pcsx2_inis: tuple[Path, Path]) -> None:
        """AC6: clearing when neither file nor directory exists creates nothing and never raises."""
        ini_path, secrets_path = pcsx2_inis

        pcsx2.Pcsx2.clear_ra_login()

        assert not ini_path.exists()
        assert not secrets_path.exists()
        assert not ini_path.parent.exists()

    def test_clear_removes_leftover_temp_files_beside_both_inis(self, pcsx2_inis: tuple[Path, Path]) -> None:
        """AC3: `.{name}.*` temp files left by a killed write are deleted beside both INIs."""
        ini_path, secrets_path = pcsx2_inis
        ini_path.parent.mkdir(parents=True, exist_ok=True)
        stale_secrets = secrets_path.parent / f".{secrets_path.name}.k1ll3d"
        stale_ini = ini_path.parent / f".{ini_path.name}.k1ll3d"
        unrelated = ini_path.parent / "unrelated.ini"
        stale_secrets.write_text(f"[Achievements]\nToken = {TOKEN}\n")
        stale_ini.write_text("[Achievements]\nUsername = ana_ra\n")
        unrelated.write_text("[Keep]\nA = 1\n")

        pcsx2.Pcsx2.clear_ra_login()

        assert not stale_secrets.exists()
        assert not stale_ini.exists()
        assert unrelated.exists()

    def test_clear_never_raises_and_scrubs_pcsx2_ini_even_if_secrets_fails(
        self,
        pcsx2_inis: tuple[Path, Path],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """AC4/AC6: an unwritable secrets.ini logs only the path and still scrubs PCSX2.ini."""
        ini_path, secrets_path = pcsx2_inis
        ini_path.parent.mkdir(parents=True, exist_ok=True)
        ini_path.write_text("[Achievements]\nUsername = ana_ra\nLoginTimestamp = 123\n")
        secrets_path.write_text(f"[Achievements]\nToken = {TOKEN}\n")
        real_write = base.write_private_file

        def fail_secrets(path: Path, data: bytes, mode: int = 0o600) -> None:
            if path == secrets_path:
                raise PermissionError(13, "denied")
            real_write(path, data, mode)

        monkeypatch.setattr(base, "write_private_file", fail_secrets)

        with caplog.at_level(logging.DEBUG):
            pcsx2.Pcsx2.clear_ra_login()

        assert "could not clear" in caplog.text
        assert str(secrets_path) in caplog.text
        assert TOKEN not in caplog.text
        assert "ana_ra" not in caplog.text
        assert "username" not in _section_keys(ini_path, "Achievements")
        assert "logintimestamp" not in _section_keys(ini_path, "Achievements")

    def test_clear_never_raises_on_unreadable_files_and_logs_no_token(
        self,
        pcsx2_inis: tuple[Path, Path],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """AC4/AC6: unreadable files are logged by path only and swallowed."""
        ini_path, secrets_path = pcsx2_inis
        ini_path.parent.mkdir(parents=True, exist_ok=True)
        ini_path.write_text("[Achievements]\nUsername = ana_ra\n")
        secrets_path.write_text(f"[Achievements]\nToken = {TOKEN}\n")
        real_read = Path.read_bytes

        def deny_read(self: Path) -> bytes:
            if self in (ini_path, secrets_path):
                raise PermissionError(13, "denied")
            return real_read(self)

        monkeypatch.setattr(Path, "read_bytes", deny_read)

        with caplog.at_level(logging.DEBUG):
            pcsx2.Pcsx2.clear_ra_login()

        assert str(secrets_path) in caplog.text
        assert str(ini_path) in caplog.text
        assert TOKEN not in caplog.text
        assert "ana_ra" not in caplog.text

    def test_clear_ra_logins_reaches_pcsx2(self, pcsx2_inis: tuple[Path, Path]) -> None:
        """AC3: `clear_ra_logins` (startup and orphan reap) scrubs PCSX2 too."""
        ini_path, secrets_path = pcsx2_inis
        ini_path.parent.mkdir(parents=True, exist_ok=True)
        ini_path.write_text("[Achievements]\nUsername = ana_ra\nLoginTimestamp = 123\n")
        secrets_path.write_text(f"[Achievements]\nToken = {TOKEN}\n")

        clear_ra_logins()

        assert TOKEN not in secrets_path.read_text()
        assert "ana_ra" not in ini_path.read_text()

    def test_secrets_and_pcsx2_ini_stay_out_of_save_archive(
        self,
        pcsx2_inis: tuple[Path, Path],
        spawned: list[tuple[list[str], dict[str, str]]],
        tmp_path: Path,
    ) -> None:
        """AC7: `inis/secrets.ini` and `inis/PCSX2.ini` sit outside `save_subtrees` and stay out of dumps."""
        ini_path, secrets_path = pcsx2_inis
        root = pcsx2.Pcsx2.save_root
        for sub in pcsx2.Pcsx2.save_subtrees:
            assert root / sub not in secrets_path.parents
            assert root / sub not in ini_path.parents

        emu = pcsx2.Pcsx2()
        emu.apply_ra_login(_login())
        emu.launch(_rom(tmp_path), None)

        state_file = pcsx2.SSTATE_DIR / "SLUS-20946 (7D3A8B4E).10.p2s"
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_bytes(b"fake-state-bytes")

        report = saves.build_save_archive(root, pcsx2.Pcsx2.save_subtrees, baseline=0.0)
        zip_bytes = report["zip_bytes"]

        assert TOKEN.encode() not in zip_bytes
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            names = zf.namelist()
        assert any(name.endswith(".p2s") for name in names)
        assert not any(
            "secrets.ini" in name or "PCSX2.ini" in name or name.startswith("inis/") for name in names
        )


class TestRoutes:
    """AC1, AC2, AC3, and AC4 end-to-end through the HTTP session routes."""

    def _activate_body(
        self,
        rom: Path,
        ra: Optional[dict[str, str]],
        session_id: str = "sess-pcsx2-1",
    ) -> dict[str, Any]:
        """Build an activate payload for PCSX2.

        Args:
            rom: Path to the stub disc image under `ROM_ROOT`.
            ra: Optional `retroachievements` payload dict, or None to omit.
            session_id: Session identifier.

        Returns:
            JSON body for `POST /api/session/activate`.
        """
        body: dict[str, Any] = {
            "session_id": session_id,
            "emulator": "pcsx2",
            "user": {"id": 1, "username": "ana", "display_name": "Ana"},
            "rom": {"id": 5, "name": "Game", "platform": "ps2", "path": str(rom)},
        }
        if ra is not None:
            body["retroachievements"] = ra
        return body

    def test_activate_pins_then_exit_blanks_and_nothing_leaks(
        self,
        client: TestClient,
        broker_dirs: dict[str, Path],
        pcsx2_inis: tuple[Path, Path],
        spawned: list[tuple[list[str], dict[str, str]]],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """AC1/AC3/AC4: pinned on activate, scrubbed on exit, absent from logs, status, and exit report."""
        ini_path, secrets_path = pcsx2_inis
        monkeypatch.setattr(pcsx2, "ROM_ROOT", broker_dirs["roms"])
        monkeypatch.setattr(pcsx2.Pcsx2, "alive", lambda self: False)
        game = _rom(broker_dirs["roms"])
        body = self._activate_body(game, {"username": "ana_ra", "token": TOKEN})

        with caplog.at_level(logging.DEBUG):
            activated = client.post(f"{PREFIX}/api/session/activate", json=body)
            assert activated.status_code == 200, activated.text
            assert _section_keys(secrets_path, "Achievements") == {"token": TOKEN}
            assert stat.S_IMODE(secrets_path.stat().st_mode) == 0o600
            assert _section_keys(ini_path, "Achievements")["username"] == "ana_ra"
            status = client.get(f"{PREFIX}/api/session/status").text
            exited = client.post(f"{PREFIX}/api/session/exit")

        assert exited.status_code == 200
        assert "token" not in _section_keys(secrets_path, "Achievements")
        assert "username" not in _section_keys(ini_path, "Achievements")
        assert "logintimestamp" not in _section_keys(ini_path, "Achievements")
        cmd, env = spawned[0]
        for text in (
            activated.text,
            status,
            exited.text,
            repr(session.LAST_EXIT),
            caplog.text,
            " ".join(cmd),
            " ".join(f"{k}={v}" for k, v in env.items()),
        ):
            assert TOKEN not in text

    def test_failed_launch_blanks_pinned_login(
        self,
        client: TestClient,
        broker_dirs: dict[str, Path],
        pcsx2_inis: tuple[Path, Path],
        spawned: list[tuple[list[str], dict[str, str]]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """AC3: if `_spawn` fails after pinning, activate's error handler scrubs both files."""
        ini_path, secrets_path = pcsx2_inis
        monkeypatch.setattr(pcsx2, "ROM_ROOT", broker_dirs["roms"])

        def boom(self: pcsx2.Pcsx2, cmd: list[str], env: dict[str, str]) -> None:
            raise RuntimeError("spawn exploded")

        monkeypatch.setattr(pcsx2.Pcsx2, "_spawn", boom)
        game = _rom(broker_dirs["roms"])
        body = self._activate_body(game, {"username": "ana_ra", "token": TOKEN})

        resp = client.post(f"{PREFIX}/api/session/activate", json=body)

        assert resp.status_code >= 500
        assert TOKEN not in resp.text
        assert "token" not in _section_keys(secrets_path, "Achievements")
        assert "username" not in _section_keys(ini_path, "Achievements")
        assert "logintimestamp" not in _section_keys(ini_path, "Achievements")

    def test_game_swap_without_login_blanks_previous_games_login(
        self,
        client: TestClient,
        broker_dirs: dict[str, Path],
        pcsx2_inis: tuple[Path, Path],
        spawned: list[tuple[list[str], dict[str, str]]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """AC2/AC3: swap-out scrubs the prior login, and swap-in without a login launches blank."""
        ini_path, secrets_path = pcsx2_inis
        monkeypatch.setattr(pcsx2, "ROM_ROOT", broker_dirs["roms"])
        running = {"flag": False}
        monkeypatch.setattr(pcsx2.Pcsx2, "alive", lambda self: running["flag"])

        def spawn_alive(self: pcsx2.Pcsx2, cmd: list[str], env: dict[str, str]) -> None:
            spawned.append((cmd, env))
            running["flag"] = True

        def stop_alive(self: pcsx2.Pcsx2) -> None:
            running["flag"] = False

        def fake_save_state(self: pcsx2.Pcsx2, slot: int) -> bool:
            state = pcsx2.SSTATE_DIR / f"SLUS-20946 (7D3A8B4E).{self.state_slot:02d}.p2s"
            state.parent.mkdir(parents=True, exist_ok=True)
            state.write_bytes(b"state")
            return True

        monkeypatch.setattr(pcsx2.Pcsx2, "_spawn", spawn_alive)
        monkeypatch.setattr(pcsx2.Pcsx2, "stop", stop_alive)
        monkeypatch.setattr(pcsx2.Pcsx2, "save_state", fake_save_state)
        game1 = _rom(broker_dirs["roms"], "Game1.iso")
        game2 = _rom(broker_dirs["roms"], "Game2.iso")

        first = client.post(
            f"{PREFIX}/api/session/activate",
            json=self._activate_body(game1, {"username": "ana_ra", "token": TOKEN}, session_id="sess-swap"),
        )
        assert first.status_code == 200, first.text
        assert _section_keys(secrets_path, "Achievements") == {"token": TOKEN}

        swapped_out = client.post(f"{PREFIX}/api/session/swap-out")
        assert swapped_out.status_code == 200, swapped_out.text
        assert "token" not in _section_keys(secrets_path, "Achievements")
        assert "username" not in _section_keys(ini_path, "Achievements")

        # Simulate a stale login on disk before swap-in without credentials.
        secrets_path.write_text(f"[Achievements]\nToken = {TOKEN}\n")
        swap_in_body = {
            "emulator": "pcsx2",
            "rom": {"id": 6, "name": "Game2", "platform": "ps2", "path": str(game2)},
        }
        swapped_in = client.post(f"{PREFIX}/api/session/swap-in", json=swap_in_body)
        assert swapped_in.status_code == 200, swapped_in.text
        assert "token" not in _section_keys(secrets_path, "Achievements")
        assert "username" not in _section_keys(ini_path, "Achievements")
        assert "logintimestamp" not in _section_keys(ini_path, "Achievements")

    def test_failed_swap_launch_blanks_pinned_login(
        self,
        client: TestClient,
        broker_dirs: dict[str, Path],
        pcsx2_inis: tuple[Path, Path],
        spawned: list[tuple[list[str], dict[str, str]]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """AC3: a failed swap-in launch after pinning scrubs both files on the swap error branch."""
        ini_path, secrets_path = pcsx2_inis
        monkeypatch.setattr(pcsx2, "ROM_ROOT", broker_dirs["roms"])
        running = {"flag": False}
        monkeypatch.setattr(pcsx2.Pcsx2, "alive", lambda self: running["flag"])

        def spawn_alive(self: pcsx2.Pcsx2, cmd: list[str], env: dict[str, str]) -> None:
            spawned.append((cmd, env))
            running["flag"] = True

        def stop_alive(self: pcsx2.Pcsx2) -> None:
            running["flag"] = False

        def fake_save_state(self: pcsx2.Pcsx2, slot: int) -> bool:
            state = pcsx2.SSTATE_DIR / f"SLUS-20946 (7D3A8B4E).{self.state_slot:02d}.p2s"
            state.parent.mkdir(parents=True, exist_ok=True)
            state.write_bytes(b"state")
            return True

        monkeypatch.setattr(pcsx2.Pcsx2, "_spawn", spawn_alive)
        monkeypatch.setattr(pcsx2.Pcsx2, "stop", stop_alive)
        monkeypatch.setattr(pcsx2.Pcsx2, "save_state", fake_save_state)
        game1 = _rom(broker_dirs["roms"], "Game1.iso")
        game2 = _rom(broker_dirs["roms"], "Game2.iso")

        first = client.post(
            f"{PREFIX}/api/session/activate",
            json=self._activate_body(game1, None, session_id="sess-swap-fail"),
        )
        assert first.status_code == 200, first.text
        assert client.post(f"{PREFIX}/api/session/swap-out").status_code == 200

        def boom(self: pcsx2.Pcsx2, cmd: list[str], env: dict[str, str]) -> None:
            raise RuntimeError("swap spawn exploded")

        monkeypatch.setattr(pcsx2.Pcsx2, "_spawn", boom)
        swap_in_body = {
            "emulator": "pcsx2",
            "rom": {"id": 6, "name": "Game2", "platform": "ps2", "path": str(game2)},
            "retroachievements": {"username": "ana_ra", "token": TOKEN},
        }
        second = client.post(f"{PREFIX}/api/session/swap-in", json=swap_in_body)

        assert second.status_code >= 500
        assert TOKEN not in second.text
        assert "token" not in _section_keys(secrets_path, "Achievements")
        assert "username" not in _section_keys(ini_path, "Achievements")
        assert "logintimestamp" not in _section_keys(ini_path, "Achievements")
