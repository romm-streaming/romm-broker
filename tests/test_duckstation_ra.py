"""DuckStation RetroAchievements login pin (romm-broker#116).

The login RomM sends is encrypted with DuckStation's AES-128-CBC scheme and
written to `settings.ini` (`[Cheevos]`) at mode 0600 before spawn, then removed
on every teardown path while leaving every other section and key intact. The
token (plaintext or encrypted) never reaches the command line, a log, `/status`,
the exit report, or the save archive.
"""

import base64
import io
import logging
import os
import shutil
import stat
import subprocess
import time
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from webstation_broker import saves
from webstation_broker.emulators import base, clear_ra_logins, duckstation, ra_crypto

from .conftest import PREFIX

TOKEN = "FakeDuckTok3n.abc-XYZ_0123456789"
"""An obvious fake Connect token; never a real token."""

MACHINE_KEY = b"0123456789abcdef0123456789abcdef\n"
"""Deterministic test `/etc/machine-id` contents (including trailing newline)."""

OPENSSL_BIN = shutil.which("openssl")
"""Path to `openssl` for test-only decryption oracle, or None when absent."""


def _login(username: str = "Ana_RA", token: str = TOKEN) -> base.RetroAchievementsLogin:
    """Build a test RetroAchievements login.

    Args:
        username: Account name (mixed case by default to cover salt sensitivity).
        token: Fake Connect token.

    Returns:
        The login object.
    """
    return base.RetroAchievementsLogin(username=username, token=token)


def _cheevos_keys(path: Path) -> dict[str, str]:
    """Read `[Cheevos]` keys from `settings.ini`, lowercased, last entry winning.

    Args:
        path: Path to `settings.ini`.

    Returns:
        Mapping of lowercased key name to stripped value.
    """
    found: dict[str, str] = {}
    in_section = False
    for line in path.read_text().splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_section = stripped[1:-1].lower() == "cheevos"
            continue
        if in_section and "=" in stripped:
            key, _, value = stripped.partition("=")
            found[key.strip().lower()] = value.strip()
    return found


@pytest.fixture
def ds_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Path]:
    """Isolate DuckStation paths and `/etc/machine-id` under `tmp_path`.

    Args:
        monkeypatch: Pytest attribute patcher.
        tmp_path: Per-test temp directory.

    Returns:
        Dict of redirected paths (`data_dir`, `ini_path`, `sstate_dir`, `memcard_dir`, `machine_id`).
    """
    data_dir = tmp_path / "duckstation"
    ini_path = data_dir / "settings.ini"
    sstate_dir = data_dir / "savestates"
    memcard_dir = data_dir / "memcards"
    machine_id = tmp_path / "machine-id"
    machine_id.write_bytes(MACHINE_KEY)

    monkeypatch.setattr(duckstation, "DATA_DIR", data_dir)
    monkeypatch.setattr(duckstation, "INI_PATH", ini_path)
    monkeypatch.setattr(duckstation, "SSTATE_DIR", sstate_dir)
    monkeypatch.setattr(duckstation, "MEMCARD_DIR", memcard_dir)
    monkeypatch.setattr(duckstation.Duckstation, "save_root", data_dir)
    monkeypatch.setattr(ra_crypto, "MACHINE_ID_PATH", machine_id)
    return {
        "data_dir": data_dir,
        "ini_path": ini_path,
        "sstate_dir": sstate_dir,
        "memcard_dir": memcard_dir,
        "machine_id": machine_id,
    }


@pytest.fixture
def spawned(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Stub `Duckstation._spawn` and capture each launched command line.

    Args:
        monkeypatch: Pytest attribute patcher.

    Returns:
        List of command lists passed to `_spawn`.
    """
    cmds: list[list[str]] = []
    monkeypatch.setattr(duckstation.Duckstation, "stop", lambda self: None)
    monkeypatch.setattr(duckstation.Duckstation, "_spawn", lambda self, cmd, env: cmds.append(cmd))
    return cmds


def _rom(tmp_path: Path) -> Path:
    """Create a stub PS1 disc image.

    Args:
        tmp_path: Directory to place the stub ROM in.

    Returns:
        Path to the stub `.chd`.
    """
    rom = tmp_path / "Game.chd"
    rom.write_bytes(b"MComprHD")
    return rom


class TestPin:
    """AC1, AC2, AC4, AC5 and AC6: what `launch` writes into `settings.ini`."""

    def test_a_login_is_pinned_encrypted_before_spawn_at_0600(
        self,
        ds_env: dict[str, Path],
        spawned: list[list[str]],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """AC1: Username, encrypted Token, LoginTimestamp, Enabled and ChallengeMode at 0600."""
        ini_path = ds_env["ini_path"]
        seen: dict[str, Any] = {}

        def capture_spawn(self: duckstation.Duckstation, cmd: list[str], env: dict[str, str]) -> None:
            seen["keys"] = _cheevos_keys(ini_path)
            seen["mode"] = stat.S_IMODE(ini_path.stat().st_mode)
            seen["raw"] = ini_path.read_text()
            spawned.append(cmd)

        monkeypatch.setattr(duckstation.Duckstation, "_spawn", capture_spawn)
        before = int(time.time())
        old_umask = os.umask(0o022)
        try:
            emu = duckstation.Duckstation()
            emu.apply_ra_login(_login("Ana_RA", TOKEN))
            emu.launch(_rom(tmp_path), None)
        finally:
            os.umask(old_umask)
        after = int(time.time())

        expected_encrypted = ra_crypto.encrypt_duckstation_token(TOKEN, "Ana_RA", machine_key=MACHINE_KEY)
        assert seen["mode"] == 0o600
        assert TOKEN not in seen["raw"]
        assert seen["keys"]["username"] == "Ana_RA"
        assert seen["keys"]["token"] == expected_encrypted
        assert before <= int(seen["keys"]["logintimestamp"]) <= after
        assert seen["keys"]["enabled"] == "true"
        assert seen["keys"]["challengemode"] == "false"
        assert "avatarurl" not in seen["keys"]
        assert emu._ra_login is None
        # Broker-required settings from _patch_ini are still present.
        assert "SaveStateOnExit = true" in seen["raw"]

        if OPENSSL_BIN is not None:
            aes_key, iv = ra_crypto.derive_duckstation_key("Ana_RA", machine_key=MACHINE_KEY)
            proc = subprocess.run(
                [
                    OPENSSL_BIN,
                    "enc",
                    "-d",
                    "-aes-128-cbc",
                    "-nopad",
                    "-K",
                    aes_key.hex(),
                    "-iv",
                    iv.hex(),
                ],
                input=base64.b64decode(seen["keys"]["token"]),
                capture_output=True,
                check=True,
            )
            assert proc.stdout.rstrip(b"\x00") == TOKEN.encode("utf-8")

    def test_the_token_never_reaches_the_command_line(
        self, ds_env: dict[str, Path], spawned: list[list[str]], tmp_path: Path
    ) -> None:
        """AC4: neither plaintext nor encrypted token appears in the launched command."""
        emu = duckstation.Duckstation()
        emu.apply_ra_login(_login())
        emu.launch(_rom(tmp_path), None)

        cmd = " ".join(spawned[0])
        encrypted = ra_crypto.encrypt_duckstation_token(TOKEN, "Ana_RA", machine_key=MACHINE_KEY)
        assert TOKEN not in cmd
        assert encrypted not in cmd
        assert "Ana_RA" not in cmd

    def test_module_constants_control_enabled_and_challenge_mode(
        self,
        ds_env: dict[str, Path],
        spawned: list[list[str]],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """`RA_FORCE_ENABLED` and `RA_PIN_HARDCORE` toggle `Enabled` and `ChallengeMode`."""
        ini_path = ds_env["ini_path"]
        monkeypatch.setattr(duckstation, "RA_FORCE_ENABLED", False)
        monkeypatch.setattr(duckstation, "RA_PIN_HARDCORE", None)

        emu = duckstation.Duckstation()
        emu.apply_ra_login(_login())
        emu.launch(_rom(tmp_path), None)

        keys = _cheevos_keys(ini_path)
        assert keys["username"] == "Ana_RA"
        assert "token" in keys
        assert "enabled" not in keys
        assert "challengemode" not in keys

    def test_pin_hardcore_true_writes_challenge_mode_true(
        self,
        ds_env: dict[str, Path],
        spawned: list[list[str]],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Setting `RA_PIN_HARDCORE = True` writes `ChallengeMode = true`."""
        ini_path = ds_env["ini_path"]
        monkeypatch.setattr(duckstation, "RA_PIN_HARDCORE", True)

        emu = duckstation.Duckstation()
        emu.apply_ra_login(_login())
        emu.launch(_rom(tmp_path), None)

        assert _cheevos_keys(ini_path)["challengemode"] == "true"

    def test_pin_removes_stale_avatar_url_from_previous_user(
        self, ds_env: dict[str, Path], spawned: list[list[str]], tmp_path: Path
    ) -> None:
        """A previous player's `AvatarURL` is removed when pinning a new login."""
        ini_path = ds_env["ini_path"]
        ini_path.parent.mkdir(parents=True, exist_ok=True)
        ini_path.write_text(
            "[Cheevos]\n"
            "Username = old_user\n"
            "Token = T2xkVG9rZW4=\n"
            "LoginTimestamp = 1700000000\n"
            "AvatarURL = https://media.retroachievements.org/UserPic/old_user.png\n"
            "Notifications = true\n"
        )

        emu = duckstation.Duckstation()
        emu.apply_ra_login(_login())
        emu.launch(_rom(tmp_path), None)

        keys = _cheevos_keys(ini_path)
        assert keys["username"] == "Ana_RA"
        assert "avatarurl" not in keys
        assert keys["notifications"] == "true"

    def test_no_login_blanks_leftover_and_leaves_enabled_and_challenge_mode_alone(
        self, ds_env: dict[str, Path], spawned: list[list[str]], tmp_path: Path
    ) -> None:
        """AC2: activate without a login removes leftover credentials without touching Enabled/Hardcore."""
        ini_path = ds_env["ini_path"]
        ini_path.parent.mkdir(parents=True, exist_ok=True)
        ini_path.write_text(
            "[Cheevos]\n"
            "Enabled = false\n"
            "ChallengeMode = true\n"
            "Username = old_user\n"
            "Token = TGVmdG92ZXJUb2tlbg==\n"
            "LoginTimestamp = 1700000000\n"
            "AvatarURL = https://media.retroachievements.org/UserPic/old_user.png\n"
            "Notifications = false\n"
        )

        emu = duckstation.Duckstation()
        emu.apply_ra_login(None)
        emu.launch(_rom(tmp_path), None)

        keys = _cheevos_keys(ini_path)
        assert "username" not in keys
        assert "token" not in keys
        assert "logintimestamp" not in keys
        assert "avatarurl" not in keys
        assert keys["enabled"] == "false"
        assert keys["challengemode"] == "true"
        assert keys["notifications"] == "false"

    def test_no_login_and_no_cheevos_section_leaves_ini_without_cheevos(
        self, ds_env: dict[str, Path], spawned: list[list[str]], tmp_path: Path
    ) -> None:
        """AC6: launch without a login behaves as before and adds no `[Cheevos]` section."""
        duckstation.Duckstation().launch(_rom(tmp_path), None)

        text = ds_env["ini_path"].read_text()
        assert "[Cheevos]" not in text
        assert "SaveStateOnExit = true" in text

    def test_pin_preserves_other_sections_comments_and_keys(
        self, ds_env: dict[str, Path], spawned: list[list[str]], tmp_path: Path
    ) -> None:
        """AC6: other sections, comments and non-credential `[Cheevos]` keys stay intact."""
        ini_path = ds_env["ini_path"]
        ini_path.parent.mkdir(parents=True, exist_ok=True)
        ini_path.write_text(
            "[Main]\n"
            "SetupWizardIncomplete = false\n"
            "CustomFlag = 42\n\n"
            "[Cheevos]\n"
            "; player preference\n"
            "Notifications = false\n"
            "SoundEffects = false\n"
        )

        emu = duckstation.Duckstation()
        emu.apply_ra_login(_login())
        emu.launch(_rom(tmp_path), None)

        text = ini_path.read_text()
        assert "CustomFlag = 42\n" in text
        assert "; player preference\n" in text
        assert "Notifications = false\n" in text
        assert "SoundEffects = false\n" in text
        assert _cheevos_keys(ini_path)["username"] == "Ana_RA"

    @pytest.mark.parametrize("bad_char", ["\n", "\r", "\x00"])
    def test_defence_in_depth_refuses_control_chars_without_echoing_token(
        self,
        ds_env: dict[str, Path],
        spawned: list[list[str]],
        tmp_path: Path,
        bad_char: str,
    ) -> None:
        """AC5: CR/LF/NUL in username or token is refused before writing or spawning."""
        bad_token = f"{TOKEN}{bad_char}Injected = true"
        emu = duckstation.Duckstation()
        emu.apply_ra_login(_login(token=bad_token))
        with pytest.raises(ValueError) as err_tok:
            emu.launch(_rom(tmp_path), None)
        assert TOKEN not in str(err_tok.value)
        assert not spawned

        emu2 = duckstation.Duckstation()
        emu2.apply_ra_login(_login(username=f"ana{bad_char}Injected = true"))
        with pytest.raises(ValueError) as err_user:
            emu2.launch(_rom(tmp_path), None)
        assert TOKEN not in str(err_user.value)
        assert not spawned

    def test_unwritable_pin_fails_before_spawn(
        self,
        ds_env: dict[str, Path],
        spawned: list[list[str]],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An unwritable `settings.ini` aborts launch before spawning DuckStation."""

        def boom(*args: Any, **kwargs: Any) -> None:
            raise PermissionError(13, "denied")

        monkeypatch.setattr(base, "write_private_file", boom)
        emu = duckstation.Duckstation()
        emu.apply_ra_login(_login())

        with pytest.raises(OSError) as err:
            emu.launch(_rom(tmp_path), None)
        assert TOKEN not in str(err.value)
        assert not spawned

    def test_unwritable_leftover_login_fails_no_login_launch_before_spawn(
        self,
        ds_env: dict[str, Path],
        spawned: list[list[str]],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """AC2: a no-login launch never starts if an existing login could not be cleared."""
        ini_path = ds_env["ini_path"]
        ini_path.parent.mkdir(parents=True, exist_ok=True)
        ini_path.write_text(f"[Cheevos]\nUsername = old\nToken = {TOKEN}\n")

        def boom(*args: Any, **kwargs: Any) -> None:
            raise PermissionError(13, "denied")

        monkeypatch.setattr(base, "write_private_file", boom)

        with pytest.raises(OSError) as err:
            duckstation.Duckstation().launch(_rom(tmp_path), None)
        assert TOKEN not in str(err.value)
        assert not spawned

    def test_held_login_never_appears_in_repr(self) -> None:
        """AC4: holding a login between `apply_ra_login` and `launch` never leaks into `repr`."""
        emu = duckstation.Duckstation()
        emu.apply_ra_login(_login())

        assert TOKEN not in repr(emu)
        assert TOKEN not in repr(emu._ra_login)


class TestClear:
    """AC3, AC4, AC6 and AC7: `clear_ra_login` on every teardown path."""

    def test_clear_removes_all_four_login_keys_and_keeps_the_rest(
        self, ds_env: dict[str, Path]
    ) -> None:
        """AC3/AC6: removes Username, Token, LoginTimestamp, AvatarURL; keeps Enabled and others."""
        ini_path = ds_env["ini_path"]
        ini_path.parent.mkdir(parents=True, exist_ok=True)
        encrypted = ra_crypto.encrypt_duckstation_token(TOKEN, "Ana_RA", machine_key=MACHINE_KEY)
        ini_path.write_text(
            "[Main]\n"
            "SaveStateOnExit = true\n\n"
            "[Cheevos]\n"
            "Enabled = true\n"
            "ChallengeMode = false\n"
            "Notifications = true\n"
            "Username = Ana_RA\n"
            f"Token = {encrypted}\n"
            "LoginTimestamp = 1700000000\n"
            "AvatarURL = https://media.retroachievements.org/UserPic/Ana_RA.png\n"
        )

        duckstation.Duckstation.clear_ra_login()

        text = ini_path.read_text()
        assert encrypted not in text
        assert "Ana_RA" not in text
        assert "1700000000" not in text
        assert "UserPic" not in text
        keys = _cheevos_keys(ini_path)
        assert keys == {"enabled": "true", "challengemode": "false", "notifications": "true"}
        assert "SaveStateOnExit = true" in text
        assert stat.S_IMODE(ini_path.stat().st_mode) == 0o600

    def test_clear_catches_duckstation_rewriting_settings_at_exit(
        self, ds_env: dict[str, Path], spawned: list[list[str]], tmp_path: Path
    ) -> None:
        """AC3: if DuckStation rewrites `settings.ini` with an avatar/token before exit, scrub wins."""
        ini_path = ds_env["ini_path"]
        emu = duckstation.Duckstation()
        emu.apply_ra_login(_login())
        emu.launch(_rom(tmp_path), None)

        encrypted = ra_crypto.encrypt_duckstation_token(TOKEN, "Ana_RA", machine_key=MACHINE_KEY)
        # Simulate DuckStation rewriting settings.ini after in-session login callback.
        ini_path.write_text(
            "[Cheevos]\n"
            "Enabled = true\n"
            "ChallengeMode = false\n"
            "Username = Ana_RA\n"
            f"Token = {encrypted}\n"
            "AvatarURL = https://media.retroachievements.org/UserPic/Ana_RA.png\n"
            "LoginTimestamp = 1799999999\n"
        )

        duckstation.Duckstation.clear_ra_login()

        text = ini_path.read_text()
        assert encrypted not in text
        assert "Ana_RA" not in text
        assert _cheevos_keys(ini_path) == {"enabled": "true", "challengemode": "false"}

    def test_clear_handles_duplicate_and_case_varied_keys_and_section(
        self, ds_env: dict[str, Path]
    ) -> None:
        """AC5: duplicates and varied casing in `[cheevos]` cannot leave a credential behind."""
        ini_path = ds_env["ini_path"]
        ini_path.parent.mkdir(parents=True, exist_ok=True)
        ini_path.write_text(
            "[cheevos]\n"
            "username=first\n"
            "USERNAME = second\n"
            f"token={TOKEN}\n"
            f"TOKEN = {TOKEN}\n"
            "logintimestamp = 123\n"
            "AVATARURL = https://example.invalid/a.png\n"
            "Notifications = true\n"
        )

        duckstation.Duckstation.clear_ra_login()

        text = ini_path.read_text()
        assert TOKEN not in text
        assert _cheevos_keys(ini_path) == {"notifications": "true"}

    def test_clear_leaves_other_sections_untouched(self, ds_env: dict[str, Path]) -> None:
        """AC6: keys with the same names outside `[Cheevos]` are not touched."""
        ini_path = ds_env["ini_path"]
        ini_path.parent.mkdir(parents=True, exist_ok=True)
        original = b"[Other]\nUsername = keep-me\nToken = not-cheevos\n"
        ini_path.write_bytes(original)

        duckstation.Duckstation.clear_ra_login()

        assert ini_path.read_bytes() == original

    def test_clear_is_idempotent_and_does_not_rewrite_clean_file(
        self, ds_env: dict[str, Path], caplog: pytest.LogCaptureFixture
    ) -> None:
        """AC6: a second clear on an already-scrubbed file is a silent no-op."""
        ini_path = ds_env["ini_path"]
        ini_path.parent.mkdir(parents=True, exist_ok=True)
        ini_path.write_text("[Cheevos]\nEnabled = true\nUsername = ana\nToken = tok\n")
        duckstation.Duckstation.clear_ra_login()
        first_bytes = ini_path.read_bytes()
        first_mtime = ini_path.stat().st_mtime_ns

        with caplog.at_level(logging.INFO):
            caplog.clear()
            duckstation.Duckstation.clear_ra_login()

        assert ini_path.read_bytes() == first_bytes
        assert ini_path.stat().st_mtime_ns == first_mtime
        assert "cleared the pinned login" not in caplog.text

    def test_clear_with_missing_file_creates_nothing(self, ds_env: dict[str, Path]) -> None:
        """AC6: missing `settings.ini` stays missing and never raises."""
        duckstation.Duckstation.clear_ra_login()

        assert not ds_env["ini_path"].exists()
        assert not ds_env["data_dir"].exists()

    def test_clear_removes_leftover_temp_files(self, ds_env: dict[str, Path]) -> None:
        """AC3: `.settings.ini.*` temp files left by a killed write are unlinked."""
        ini_path = ds_env["ini_path"]
        ini_path.parent.mkdir(parents=True, exist_ok=True)
        leftover = ini_path.parent / ".settings.ini.k1ll3d"
        leftover.write_text(f"[Cheevos]\nToken = {TOKEN}\n")
        unrelated = ini_path.parent / "other.ini"
        unrelated.write_text("[Other]\n")

        duckstation.Duckstation.clear_ra_login()

        assert not leftover.exists()
        assert unrelated.exists()

    def test_clear_never_raises_on_unwritable_file_and_logs_path_only(
        self,
        ds_env: dict[str, Path],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """AC4/AC6: write errors are swallowed and logged with path only, never credentials."""
        ini_path = ds_env["ini_path"]
        ini_path.parent.mkdir(parents=True, exist_ok=True)
        ini_path.write_text(f"[Cheevos]\nUsername = Ana_RA\nToken = {TOKEN}\n")

        def boom(*args: Any, **kwargs: Any) -> None:
            raise PermissionError(13, "denied")

        monkeypatch.setattr(base, "write_private_file", boom)

        with caplog.at_level(logging.DEBUG):
            duckstation.Duckstation.clear_ra_login()

        assert "could not clear" in caplog.text
        assert str(ini_path) in caplog.text
        assert TOKEN not in caplog.text
        assert "Ana_RA" not in caplog.text

    def test_clear_never_raises_on_unreadable_file(
        self,
        ds_env: dict[str, Path],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """AC6: read errors on `settings.ini` are swallowed and logged with path only."""
        ini_path = ds_env["ini_path"]
        ini_path.parent.mkdir(parents=True, exist_ok=True)
        ini_path.write_text("[Cheevos]\nUsername = Ana_RA\n")
        real_read = Path.read_bytes

        def fail_read(self: Path) -> bytes:
            if self == ini_path:
                raise PermissionError(13, "denied")
            return real_read(self)

        monkeypatch.setattr(Path, "read_bytes", fail_read)

        with caplog.at_level(logging.WARNING):
            duckstation.Duckstation.clear_ra_login()

        assert "could not clear" in caplog.text
        assert str(ini_path) in caplog.text
        assert "Ana_RA" not in caplog.text

    def test_clear_ra_logins_reaches_duckstation(self, ds_env: dict[str, Path]) -> None:
        """AC3: `clear_ra_logins()` (startup and orphan reap) scrubs DuckStation's `settings.ini`."""
        ini_path = ds_env["ini_path"]
        ini_path.parent.mkdir(parents=True, exist_ok=True)
        ini_path.write_text(f"[Cheevos]\nUsername = Ana_RA\nToken = {TOKEN}\n")

        clear_ra_logins()

        assert TOKEN not in ini_path.read_text()
        assert "Ana_RA" not in ini_path.read_text()

    def test_settings_ini_is_never_in_the_save_archive(
        self, ds_env: dict[str, Path], spawned: list[list[str]], tmp_path: Path
    ) -> None:
        """AC7: `settings.ini` sits outside every save subtree and never lands in a save archive."""
        root = duckstation.Duckstation.save_root
        for sub in duckstation.Duckstation.save_subtrees:
            assert root / sub not in ds_env["ini_path"].parents

        emu = duckstation.Duckstation()
        emu.apply_ra_login(_login())
        emu.launch(_rom(tmp_path), None)

        # Write a real save file so the archive is non-empty, while the pin is still on disk.
        ds_env["memcard_dir"].mkdir(parents=True, exist_ok=True)
        (ds_env["memcard_dir"] / duckstation.PINNED_CARD).write_bytes(b"\x00" * 64)
        encrypted = ra_crypto.encrypt_duckstation_token(TOKEN, "Ana_RA", machine_key=MACHINE_KEY)

        report = saves.build_save_archive(
            emu.save_root,
            emu.save_subtrees,
            baseline=0.0,
        )
        assert report["error"] is None
        assert report["zip_bytes"] is not None

        with zipfile.ZipFile(io.BytesIO(report["zip_bytes"])) as zf:
            names = zf.namelist()
            assert "settings.ini" not in names
            assert all(not name.endswith("settings.ini") for name in names)
            for name in names:
                content = zf.read(name)
                assert TOKEN.encode("utf-8") not in content
                assert encrypted.encode("utf-8") not in content


class TestRoutes:
    """AC1, AC3 and AC4 through the FastAPI activate/status/exit endpoints."""

    def test_activate_pins_then_exit_blanks_and_nothing_leaks(
        self,
        client: TestClient,
        broker_dirs: dict[str, Path],
        ds_env: dict[str, Path],
        spawned: list[list[str]],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Pinned while running, scrubbed on exit, absent from logs, /status and exit report."""
        monkeypatch.setattr(duckstation, "ROM_ROOT", broker_dirs["roms"])
        monkeypatch.setattr(duckstation.Duckstation, "alive", lambda self: False)
        game = broker_dirs["roms"] / "Game.chd"
        game.write_bytes(b"MComprHD")
        encrypted = ra_crypto.encrypt_duckstation_token(TOKEN, "Ana_RA", machine_key=MACHINE_KEY)
        body = {
            "session_id": "sess-ds-1",
            "emulator": "duckstation",
            "user": {"id": 1, "username": "ana", "display_name": "Ana"},
            "rom": {"id": 7, "name": "Game", "platform": "psx", "path": str(game)},
            "retroachievements": {"username": "Ana_RA", "token": TOKEN},
        }

        with caplog.at_level(logging.DEBUG):
            activated = client.post(f"{PREFIX}/api/session/activate", json=body)
            assert activated.status_code == 200, activated.text
            keys_during = _cheevos_keys(ds_env["ini_path"])
            assert keys_during["username"] == "Ana_RA"
            assert keys_during["token"] == encrypted
            assert stat.S_IMODE(ds_env["ini_path"].stat().st_mode) == 0o600
            status = client.get(f"{PREFIX}/api/session/status").text
            exited = client.post(f"{PREFIX}/api/session/exit")

        assert exited.status_code == 200
        keys_after = _cheevos_keys(ds_env["ini_path"])
        assert "username" not in keys_after
        assert "token" not in keys_after
        assert "logintimestamp" not in keys_after
        assert "avatarurl" not in keys_after
        for text in (activated.text, status, exited.text, caplog.text, " ".join(spawned[0])):
            assert TOKEN not in text
            assert encrypted not in text

    def test_failed_launch_scrubs_pinned_login(
        self,
        client: TestClient,
        broker_dirs: dict[str, Path],
        ds_env: dict[str, Path],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """AC3: if `_spawn` fails after the pin is written, teardown scrubs `settings.ini`."""
        monkeypatch.setattr(duckstation, "ROM_ROOT", broker_dirs["roms"])
        monkeypatch.setattr(duckstation.Duckstation, "stop", lambda self: None)

        def fail_spawn(self: duckstation.Duckstation, cmd: list[str], env: dict[str, str]) -> None:
            raise OSError("spawn boom")

        monkeypatch.setattr(duckstation.Duckstation, "_spawn", fail_spawn)
        game = broker_dirs["roms"] / "Game.chd"
        game.write_bytes(b"MComprHD")
        encrypted = ra_crypto.encrypt_duckstation_token(TOKEN, "Ana_RA", machine_key=MACHINE_KEY)
        body = {
            "session_id": "sess-ds-fail",
            "emulator": "duckstation",
            "user": {"id": 1, "username": "ana", "display_name": "Ana"},
            "rom": {"id": 8, "name": "Game", "platform": "psx", "path": str(game)},
            "retroachievements": {"username": "Ana_RA", "token": TOKEN},
        }

        with caplog.at_level(logging.DEBUG):
            resp = client.post(f"{PREFIX}/api/session/activate", json=body)

        assert resp.status_code >= 500
        keys_after = _cheevos_keys(ds_env["ini_path"])
        assert "username" not in keys_after
        assert "token" not in keys_after
        assert "logintimestamp" not in keys_after
        assert "avatarurl" not in keys_after
        assert TOKEN not in caplog.text
        assert encrypted not in caplog.text
        assert TOKEN not in resp.text
