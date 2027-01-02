"""Flycast RetroAchievements login pinning, teardown scrubbing, and exit-archive exclusion."""

import logging
import os
import time
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from webstation_broker import emulators, saves, session, settings
from webstation_broker.emulators import base, flycast

from .conftest import PREFIX

FAKE_USER = "flycast_ra_player"
FAKE_TOKEN = "FakeFlycastTok3n0000000000000000"
"""Obvious synthetic token value used across assertions that secrets never leak."""

EXISTING_EMU_CFG = (
    b"[config]\n"
    b"Dreamcast.Cable = 3\n"
    b"rend.Resolution = 960\n"
    b"\n"
    b"[achievements]\n"
    b"; keep user comments and unrelated keys intact\n"
    b"Enabled = no\n"
    b"HardcoreMode = yes\n"
    b"HostUrl = https://example.invalid\n"
    b"UserName = stale_player\n"
    b"Token = StaleOldTok3n000000000000000000\n"
    b"\n"
    b"[window]\n"
    b"width = 1280\n"
)


@pytest.fixture
def flycast_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Path]:
    """Isolate Flycast ROM, config, and data directories under `tmp_path`."""
    roms = tmp_path / "romm"
    cfg = tmp_path / "config" / "flycast"
    data = tmp_path / "data" / "flycast"
    roms.mkdir(parents=True, exist_ok=True)
    cfg.mkdir(parents=True, exist_ok=True)
    data.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(flycast, "ROM_ROOT", roms)
    monkeypatch.setattr(flycast, "CONFIG_DIR", cfg)
    monkeypatch.setattr(flycast, "DATA_DIR", data)
    monkeypatch.setattr(flycast.Flycast, "save_root", data.parent)
    monkeypatch.setattr(flycast.Flycast, "save_subtrees", (data.name,))
    monkeypatch.setattr(flycast, "STATE_WAIT", 0.5)
    monkeypatch.setattr(flycast, "STATE_STABLE", 0.0)
    rom = roms / "Sonic.chd"
    rom.write_bytes(b"chd")
    return {"roms": roms, "cfg": cfg, "data": data, "rom": rom}


def _stub_spawn(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[list[str], dict[str, str]]]:
    """Stub `Flycast.stop` and `Flycast._spawn`, returning captured `(cmd, env)` calls."""
    captured: list[tuple[list[str], dict[str, str]]] = []
    monkeypatch.setattr(flycast.Flycast, "stop", lambda self: None)

    def fake_spawn(
        self: flycast.Flycast,
        cmd: list[str],
        env: dict[str, str],
        stdin_pipe: bool = False,
    ) -> None:
        captured.append((cmd, env))

    monkeypatch.setattr(flycast.Flycast, "_spawn", fake_spawn)
    return captured


def _login(username: str = FAKE_USER, token: str = FAKE_TOKEN) -> base.RetroAchievementsLogin:
    """Build a synthetic `RetroAchievementsLogin` for tests."""
    return base.RetroAchievementsLogin(username=username, token=token)


def _ini_values(path: Path, section: str = "achievements") -> dict[str, str]:
    """Parse one section's key/value pairs from `path` for assertions."""
    values: dict[str, str] = {}
    in_section = False
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_section = stripped[1:-1].lower() == section.lower()
            continue
        if not in_section or not stripped or stripped.startswith(("#", ";")) or "=" not in line:
            continue
        key, _, val = line.partition("=")
        values[key.strip()] = val.strip()
    return values


class TestFlycastRaPin:
    """AC1, AC2, AC4, AC5, AC6 on Flycast launch and `-config` composition."""

    def test_launch_pins_credentials_in_place_at_0600_and_preserves_other_lines(
        self, flycast_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Pin updates only `[achievements] UserName` and `Token` at mode 0600 and drops held state."""
        captured = _stub_spawn(monkeypatch)
        emu_cfg = flycast_env["cfg"] / "emu.cfg"
        emu_cfg.write_bytes(EXISTING_EMU_CFG)
        os.chmod(emu_cfg, 0o644)

        observed_modes: list[int] = []
        real_replace = base.os.replace

        def spy_replace(src: Any, dst: Any) -> None:
            observed_modes.append(os.stat(src).st_mode & 0o777)
            real_replace(src, dst)

        monkeypatch.setattr(base.os, "replace", spy_replace)
        emu = flycast.Flycast()
        emu.apply_ra_login(_login())

        old_umask = os.umask(0o022)
        try:
            emu.launch(flycast_env["rom"], resume_slot=None)
        finally:
            os.umask(old_umask)

        assert observed_modes == [0o600]
        assert emu_cfg.stat().st_mode & 0o777 == 0o600
        assert _ini_values(emu_cfg) == {
            "Enabled": "no",
            "HardcoreMode": "yes",
            "HostUrl": "https://example.invalid",
            "UserName": FAKE_USER,
            "Token": FAKE_TOKEN,
        }
        text = emu_cfg.read_text(encoding="utf-8")
        assert "Dreamcast.Cable = 3\n" in text
        assert "rend.Resolution = 960\n" in text
        assert "; keep user comments and unrelated keys intact\n" in text
        assert "[window]\nwidth = 1280\n" in text
        assert FAKE_TOKEN not in repr(emu)
        assert FAKE_TOKEN not in repr(vars(emu))
        assert len(captured) == 1

    def test_launch_creates_missing_emu_cfg_when_login_is_pinned(
        self, flycast_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Missing `CONFIG_DIR` and `emu.cfg` are created at 0600 when pinning a login."""
        _stub_spawn(monkeypatch)
        cfg_dir = flycast_env["cfg"] / "nested"
        monkeypatch.setattr(flycast, "CONFIG_DIR", cfg_dir)
        emu_cfg = cfg_dir / "emu.cfg"

        emu = flycast.Flycast()
        emu.apply_ra_login(_login())
        emu.launch(flycast_env["rom"], resume_slot=None)

        assert emu_cfg.is_file()
        assert emu_cfg.stat().st_mode & 0o777 == 0o600
        assert _ini_values(emu_cfg) == {"UserName": FAKE_USER, "Token": FAKE_TOKEN}

    def test_token_and_username_never_appear_in_command_or_env(
        self, flycast_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Credentials are written to `emu.cfg` only, never passed through `-config` or env."""
        captured = _stub_spawn(monkeypatch)
        emu = flycast.Flycast()
        emu.apply_ra_login(_login())
        emu.launch(flycast_env["rom"], resume_slot=None)

        cmd, env = captured[0]
        joined_cmd = " ".join(cmd)
        assert FAKE_TOKEN not in joined_cmd
        assert FAKE_USER not in joined_cmd
        assert "UserName" not in joined_cmd
        assert "Token" not in joined_cmd
        for val in env.values():
            assert FAKE_TOKEN not in val
            assert FAKE_USER not in val
        assert Path(env["XDG_CONFIG_HOME"]) / "flycast" == flycast_env["cfg"]
        assert Path(env["XDG_DATA_HOME"]) / "flycast" == flycast_env["data"]

    def test_enabled_and_hardcore_flags_follow_module_constants(
        self, flycast_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`RA_FORCE_ENABLED` and `RA_PIN_HARDCORE` drive `-config` only when a login is pinned."""
        captured = _stub_spawn(monkeypatch)

        # Default constants (force_on=True, pin_off=False) with login.
        emu = flycast.Flycast()
        emu.apply_ra_login(_login())
        emu.launch(flycast_env["rom"], resume_slot=None)
        opts_default = captured[-1][0][2].split(",")
        assert "achievements:Enabled=yes" in opts_default
        assert "achievements:HardcoreMode=no" in opts_default

        # Without login, neither flag is added even with defaults on.
        emu.apply_ra_login(None)
        emu.launch(flycast_env["rom"], resume_slot=None)
        opts_no_login = captured[-1][0][2].split(",")
        assert not any(o.startswith("achievements:") for o in opts_no_login)

        # Turning RA_FORCE_ENABLED off and RA_PIN_HARDCORE to None omits both even with a login.
        monkeypatch.setattr(flycast, "RA_FORCE_ENABLED", False)
        monkeypatch.setattr(flycast, "RA_PIN_HARDCORE", None)
        emu.apply_ra_login(_login())
        emu.launch(flycast_env["rom"], resume_slot=None)
        opts_off = captured[-1][0][2].split(",")
        assert not any(o.startswith("achievements:") for o in opts_off)

        # Setting RA_PIN_HARDCORE to True passes HardcoreMode=yes.
        monkeypatch.setattr(flycast, "RA_PIN_HARDCORE", True)
        emu.apply_ra_login(_login())
        emu.launch(flycast_env["rom"], resume_slot=None)
        opts_hc_on = captured[-1][0][2].split(",")
        assert "achievements:HardcoreMode=yes" in opts_hc_on
        assert "achievements:Enabled=yes" not in opts_hc_on

    def test_no_login_blanks_existing_credentials_and_preserves_other_keys(
        self, flycast_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC2: launching without a login blanks pre-existing credentials regardless of casing."""
        _stub_spawn(monkeypatch)
        emu_cfg = flycast_env["cfg"] / "emu.cfg"
        emu_cfg.write_bytes(
            b"\xef\xbb\xbf[config]\r\nDreamcast.Cable = 3\r\n"
            b"[ACHIEVEMENTS]\r\nusername=old_user\r\ntoken=OldSecretTok3n\r\nEnabled = yes\r\n"
        )

        emu = flycast.Flycast()
        emu.apply_ra_login(None)
        emu.launch(flycast_env["rom"], resume_slot=None)

        assert _ini_values(emu_cfg) == {"UserName": "", "Token": "", "Enabled": "yes"}
        raw = emu_cfg.read_bytes()
        assert raw.startswith(b"\xef\xbb\xbf[config]\r\nDreamcast.Cable = 3\r\n")
        assert b"OldSecretTok3n" not in raw
        assert b"old_user" not in raw

    def test_no_login_leaves_missing_or_already_blank_emu_cfg_untouched(
        self, flycast_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC2 & AC6: no-login launch never creates `emu.cfg` and skips rewriting an already clean one."""
        _stub_spawn(monkeypatch)
        emu_cfg = flycast_env["cfg"] / "emu.cfg"
        emu = flycast.Flycast()
        emu.apply_ra_login(None)
        emu.launch(flycast_env["rom"], resume_slot=None)
        assert not emu_cfg.exists()

        emu_cfg.write_bytes(b"[config]\nDreamcast.Cable = 3\n[achievements]\nUserName = \nToken = \n")
        old_mtime = 1_700_000_000.0
        os.utime(emu_cfg, (old_mtime, old_mtime))

        emu.apply_ra_login(None)
        emu.launch(flycast_env["rom"], resume_slot=None)
        assert emu_cfg.stat().st_mtime == old_mtime

    def test_pin_failure_aborts_before_spawn_and_drops_held_login(
        self, flycast_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An unwritable config fails launch before spawning and leaves no token on the instance."""
        captured = _stub_spawn(monkeypatch)

        def fail_ini(*args: Any, **kwargs: Any) -> bool:
            raise OSError("read-only filesystem")

        monkeypatch.setattr(flycast, "set_ini_keys", fail_ini)
        emu = flycast.Flycast()
        emu.apply_ra_login(_login())

        with pytest.raises(OSError):
            emu.launch(flycast_env["rom"], resume_slot=None)

        assert captured == []
        assert FAKE_TOKEN not in repr(vars(emu))

    def test_no_login_blank_failure_aborts_before_spawn(
        self, flycast_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """If blanking a stale login fails on a no-login launch, launch refuses to spawn."""
        captured = _stub_spawn(monkeypatch)
        emu_cfg = flycast_env["cfg"] / "emu.cfg"
        emu_cfg.write_bytes(EXISTING_EMU_CFG)

        def fail_ini(*args: Any, **kwargs: Any) -> bool:
            raise PermissionError("cannot write")

        monkeypatch.setattr(flycast, "set_ini_keys", fail_ini)
        emu = flycast.Flycast()
        emu.apply_ra_login(None)

        with pytest.raises(PermissionError):
            emu.launch(flycast_env["rom"], resume_slot=None)

        assert captured == []

    def test_control_character_in_token_is_refused_without_echoing_value(
        self, flycast_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC5: defence in depth refuses CR/LF/NUL without putting the token in exception text."""
        captured = _stub_spawn(monkeypatch)
        bad_token = f"{FAKE_TOKEN}\nInjected = 1"
        emu = flycast.Flycast()
        emu.apply_ra_login(_login(token=bad_token))

        with pytest.raises(ValueError) as exc_info:
            emu.launch(flycast_env["rom"], resume_slot=None)

        assert FAKE_TOKEN not in str(exc_info.value)
        assert captured == []


class TestFlycastRaClear:
    """AC3 & AC6 on `Flycast.clear_ra_login` and `emulators.clear_ra_logins`."""

    def test_clear_blanks_credentials_after_emulator_rewrite_and_is_idempotent(
        self, flycast_env: dict[str, Path]
    ) -> None:
        """Scrub blanks credentials rewritten by Flycast at exit and leaves a second call a no-op."""
        emu_cfg = flycast_env["cfg"] / "emu.cfg"
        emu_cfg.write_bytes(
            (
                f"[config]\nDreamcast.Cable = 3\n"
                f"[achievements]\nUserName = {FAKE_USER}\nToken = {FAKE_TOKEN}\n"
            ).encode("utf-8")
        )

        flycast.Flycast.clear_ra_login()

        assert _ini_values(emu_cfg) == {"UserName": "", "Token": ""}
        assert FAKE_TOKEN.encode("utf-8") not in emu_cfg.read_bytes()
        assert b"Dreamcast.Cable = 3\n" in emu_cfg.read_bytes()
        assert emu_cfg.stat().st_mode & 0o777 == 0o600

        old_mtime = 1_700_000_000.0
        os.utime(emu_cfg, (old_mtime, old_mtime))
        flycast.Flycast.clear_ra_login()
        assert emu_cfg.stat().st_mtime == old_mtime

    def test_clear_removes_leftover_temp_files_from_killed_write(self, flycast_env: dict[str, Path]) -> None:
        """AC3: `.emu.cfg.*` temp files stranded beside `emu.cfg` are removed by teardown."""
        stale_tmp = flycast_env["cfg"] / ".emu.cfg.killed123"
        stale_tmp.write_text(f"[achievements]\nToken = {FAKE_TOKEN}\n", encoding="utf-8")
        unrelated = flycast_env["cfg"] / "mappings.cfg"
        unrelated.write_text("[input]\n", encoding="utf-8")

        flycast.Flycast.clear_ra_login()

        assert not stale_tmp.exists()
        assert unrelated.exists()

    def test_clear_missing_file_is_a_no_op(self, flycast_env: dict[str, Path]) -> None:
        """Scrubbing when `emu.cfg` does not exist never raises and never creates the file."""
        emu_cfg = flycast_env["cfg"] / "emu.cfg"
        assert not emu_cfg.exists()

        flycast.Flycast.clear_ra_login()

        assert not emu_cfg.exists()

    def test_clear_unreadable_or_unwritable_file_never_raises_and_logs_path_only(
        self,
        flycast_env: dict[str, Path],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """AC3, AC4 & AC6: I/O errors during clear are logged with the path only and never raise."""
        emu_cfg = flycast_env["cfg"] / "emu.cfg"
        emu_cfg.write_bytes(f"[achievements]\nUserName = {FAKE_USER}\nToken = {FAKE_TOKEN}\n".encode("utf-8"))

        def fail_write(*args: Any, **kwargs: Any) -> bool:
            raise OSError("disk full")

        monkeypatch.setattr(flycast, "set_ini_keys", fail_write)
        with caplog.at_level(logging.DEBUG):
            flycast.Flycast.clear_ra_login()

        assert str(emu_cfg) in caplog.text
        assert FAKE_TOKEN not in caplog.text
        assert FAKE_USER not in caplog.text

        caplog.clear()
        orig_read_bytes = Path.read_bytes

        def fail_read(self: Path) -> bytes:
            if self == emu_cfg:
                raise PermissionError("denied")
            return orig_read_bytes(self)

        monkeypatch.setattr(Path, "read_bytes", fail_read)
        with caplog.at_level(logging.DEBUG):
            flycast.Flycast.clear_ra_login()

        assert str(emu_cfg) in caplog.text
        assert FAKE_TOKEN not in caplog.text

    def test_clear_ra_logins_reaches_flycast(self, flycast_env: dict[str, Path]) -> None:
        """Broker startup and orphan reap clear Flycast's `emu.cfg` through `clear_ra_logins`."""
        emu_cfg = flycast_env["cfg"] / "emu.cfg"
        emu_cfg.write_bytes(f"[achievements]\nUserName = {FAKE_USER}\nToken = {FAKE_TOKEN}\n".encode("utf-8"))

        emulators.clear_ra_logins()

        assert _ini_values(emu_cfg) == {"UserName": "", "Token": ""}


class TestFlycastRaArchiveAndRoutes:
    """AC1-AC4 and AC7 end-to-end through activate, exit, and save-archive build."""

    def test_dump_excluded_paths_covers_all_container_files(self, flycast_env: dict[str, Path]) -> None:
        """`Flycast.dump_excluded_paths` lists `emu.cfg` and the BIOS pair under `DATA_DIR.name`."""
        emu = flycast.Flycast()
        assert emu.dump_excluded_paths == frozenset(
            {"flycast/emu.cfg", "flycast/dc_boot.bin", "flycast/dc_flash.bin"}
        )

    def test_pinned_session_exit_archive_holds_neither_emu_cfg_bios_nor_token(
        self,
        client: TestClient,
        broker_dirs: dict[str, Path],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """AC1, AC3, AC4, AC7: pinned session archive keeps saves and excludes container files and token.

        Runs with `CONFIG_DIR` pointed directly at `DATA_DIR` (the worst-case
        layout where `emu.cfg` sits inside the flat save subtree and its mtime
        moves past the launch baseline during pin and scrub) to prove both
        ordering and archive exclusion hold together.
        """
        data_dir = tmp_path / "data" / "flycast"
        data_dir.mkdir(parents=True)
        monkeypatch.setattr(flycast, "ROM_ROOT", broker_dirs["roms"])
        monkeypatch.setattr(flycast, "DATA_DIR", data_dir)
        monkeypatch.setattr(flycast, "CONFIG_DIR", data_dir)
        monkeypatch.setattr(flycast.Flycast, "save_root", data_dir.parent)
        monkeypatch.setattr(flycast.Flycast, "save_subtrees", (data_dir.name,))
        monkeypatch.setattr(settings, "DEV_MODE", True)
        _stub_spawn(monkeypatch)
        monkeypatch.setattr(flycast.Flycast, "alive", lambda self: False)

        # Pre-existing container files in DATA_DIR.
        (data_dir / "dc_boot.bin").write_bytes(b"dreamcast-boot-bios")
        (data_dir / "dc_flash.bin").write_bytes(b"dreamcast-flash-bios")
        emu_cfg = data_dir / "emu.cfg"
        emu_cfg.write_bytes(b"[config]\nDreamcast.Cable = 3\n")

        game = broker_dirs["roms"] / "CrazyTaxi.chd"
        game.write_bytes(b"rom")
        body = {
            "session_id": "sess-flycast-ra",
            "emulator": "flycast",
            "user": {"id": 7, "username": "player7", "display_name": "Player 7"},
            "rom": {"id": 99, "name": "Crazy Taxi", "platform": "dc", "path": str(game)},
            "retroachievements": {"username": FAKE_USER, "token": FAKE_TOKEN},
        }

        with caplog.at_level(logging.DEBUG):
            act = client.post(f"{PREFIX}/api/session/activate", json=body)
            assert act.status_code == 200
            assert _ini_values(emu_cfg) == {"UserName": FAKE_USER, "Token": FAKE_TOKEN}

            # Simulate mid-session save data and fresh mtimes on container files.
            fresh = time.time() + 10.0
            vmu = data_dir / "vmu_save_A1.bin"
            vmu.write_bytes(b"vmu-save-bytes")
            for p in (vmu, data_dir / "dc_boot.bin", data_dir / "dc_flash.bin", emu_cfg):
                os.utime(p, (fresh, fresh))

            status = client.get(f"{PREFIX}/api/session/status")
            assert status.status_code == 200
            exited = client.post(f"{PREFIX}/api/session/exit")
            assert exited.status_code == 200

        # Scrub ran: emu.cfg is blank on disk and preserves [config].
        assert _ini_values(emu_cfg) == {"UserName": "", "Token": ""}
        assert b"Dreamcast.Cable = 3\n" in emu_cfg.read_bytes()

        # Silence: token absent from logs, status, exit response, and LAST_EXIT.
        for text in (status.text, exited.text, caplog.text, repr(session.LAST_EXIT)):
            assert FAKE_TOKEN not in text

        # Exit archive exists, carries the VMU save, and holds no container file or token.
        archive_path = Path(exited.json()["upload"]["would_send"]["archive_path"])
        assert archive_path.is_file()
        with zipfile.ZipFile(archive_path) as zf:
            names = zf.namelist()
            assert "flycast/vmu_save_A1.bin" in names
            for forbidden in ("flycast/emu.cfg", "flycast/dc_boot.bin", "flycast/dc_flash.bin"):
                assert forbidden not in names
            for name in names:
                assert not name.endswith("emu.cfg")
                member_bytes = zf.read(name)
                assert FAKE_TOKEN.encode("utf-8") not in member_bytes
                assert FAKE_USER.encode("utf-8") not in member_bytes

    def test_pinned_session_separate_config_and_data_dirs_keeps_cfg_and_bios_out_of_archive(
        self,
        client: TestClient,
        broker_dirs: dict[str, Path],
        flycast_env: dict[str, Path],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """AC1, AC3, AC7: normal Linux XDG layout pins `CONFIG_DIR/emu.cfg` and excludes BIOS from archive."""
        monkeypatch.setattr(flycast, "ROM_ROOT", broker_dirs["roms"])
        monkeypatch.setattr(settings, "DEV_MODE", True)
        _stub_spawn(monkeypatch)
        monkeypatch.setattr(flycast.Flycast, "alive", lambda self: False)

        data_dir = flycast_env["data"]
        cfg_dir = flycast_env["cfg"]
        (data_dir / "dc_boot.bin").write_bytes(b"boot-bios")
        (data_dir / "dc_flash.bin").write_bytes(b"flash-bios")

        game = broker_dirs["roms"] / "PowerStone.chd"
        game.write_bytes(b"rom")
        body = {
            "session_id": "sess-flycast-xdg",
            "emulator": "flycast",
            "user": {"id": 9, "username": "player9", "display_name": "Player 9"},
            "rom": {"id": 101, "name": "Power Stone", "platform": "dc", "path": str(game)},
            "retroachievements": {"username": FAKE_USER, "token": FAKE_TOKEN},
        }

        assert client.post(f"{PREFIX}/api/session/activate", json=body).status_code == 200
        assert _ini_values(cfg_dir / "emu.cfg") == {"UserName": FAKE_USER, "Token": FAKE_TOKEN}
        assert not (data_dir / "emu.cfg").exists()

        fresh = time.time() + 10.0
        vmu = data_dir / "vmu_save_A1.bin"
        vmu.write_bytes(b"vmu-bytes")
        for p in (vmu, data_dir / "dc_boot.bin", data_dir / "dc_flash.bin"):
            os.utime(p, (fresh, fresh))

        exited = client.post(f"{PREFIX}/api/session/exit")
        assert exited.status_code == 200
        assert _ini_values(cfg_dir / "emu.cfg") == {"UserName": "", "Token": ""}

        archive_path = Path(exited.json()["upload"]["would_send"]["archive_path"])
        with zipfile.ZipFile(archive_path) as zf:
            names = zf.namelist()
            assert "flycast/vmu_save_A1.bin" in names
            assert "flycast/dc_boot.bin" not in names
            assert "flycast/dc_flash.bin" not in names
            assert "flycast/emu.cfg" not in names

    def test_exit_with_no_saves_and_touched_emu_cfg_ships_no_archive(
        self, flycast_env: dict[str, Path]
    ) -> None:
        """Touching only `emu.cfg` and BIOS files after baseline produces an empty dump, not an archive."""
        data_dir = flycast_env["data"]
        baseline = 1_700_000_000.0
        fresh = baseline + 60.0
        for name in flycast.CONTAINER_FILES:
            p = data_dir / name
            p.write_bytes(b"container-owned")
            os.utime(p, (fresh, fresh))

        emu = flycast.Flycast()
        report = saves.build_save_archive(
            emu.save_root,
            emu.save_subtrees,
            baseline=baseline,
            exclude=emu.dump_excluded_paths,
        )

        assert report["error"] is None
        assert report["files"] == []
        assert report["zip_bytes"] is None

    def test_failed_launch_clears_pinned_emu_cfg_via_api(
        self,
        client: TestClient,
        broker_dirs: dict[str, Path],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """AC3: if `_spawn` fails after `emu.cfg` was pinned, activate scrubs `emu.cfg` before returning."""
        cfg_dir = tmp_path / "config" / "flycast"
        data_dir = tmp_path / "data" / "flycast"
        cfg_dir.mkdir(parents=True)
        data_dir.mkdir(parents=True)
        monkeypatch.setattr(flycast, "ROM_ROOT", broker_dirs["roms"])
        monkeypatch.setattr(flycast, "CONFIG_DIR", cfg_dir)
        monkeypatch.setattr(flycast, "DATA_DIR", data_dir)
        monkeypatch.setattr(flycast.Flycast, "save_root", data_dir.parent)
        monkeypatch.setattr(flycast.Flycast, "save_subtrees", (data_dir.name,))
        monkeypatch.setattr(flycast.Flycast, "stop", lambda self: None)

        def explode_spawn(
            self: flycast.Flycast,
            cmd: list[str],
            env: dict[str, str],
            stdin_pipe: bool = False,
        ) -> None:
            raise OSError("AppRun missing")

        monkeypatch.setattr(flycast.Flycast, "_spawn", explode_spawn)
        game = broker_dirs["roms"] / "JetSetRadio.chd"
        game.write_bytes(b"rom")
        body = {
            "session_id": "sess-flycast-fail",
            "emulator": "flycast",
            "user": {"id": 8, "username": "player8", "display_name": "Player 8"},
            "rom": {"id": 100, "name": "Jet Set Radio", "platform": "dc", "path": str(game)},
            "retroachievements": {"username": FAKE_USER, "token": FAKE_TOKEN},
        }

        with caplog.at_level(logging.DEBUG):
            resp = client.post(f"{PREFIX}/api/session/activate", json=body)

        assert resp.status_code == 500
        emu_cfg = cfg_dir / "emu.cfg"
        assert emu_cfg.is_file()
        assert _ini_values(emu_cfg) == {"UserName": "", "Token": ""}
        assert FAKE_TOKEN not in resp.text
        assert FAKE_TOKEN not in caplog.text
