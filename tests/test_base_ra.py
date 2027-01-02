"""Shared RetroAchievements file and INI helpers in `emulators.base`.

Covers `write_private_file`, `remove_stale_temp`, and `set_ini_keys` across
atomic owner-only creation, leftover temp cleanup, byte-for-byte preservation,
case-insensitive section and key matching, missing files and sections,
unwritable targets, and control-character refusal without leaking values.
"""

import logging
import os
from pathlib import Path
from typing import Any

import pytest

from webstation_broker.emulators import base, retroarch

FAKE_TOKEN = "fake_ra_token_0000000000000000"
"""Obvious synthetic token value used across assertions that secrets never leak."""


class TestWritePrivateFile:
    """Atomic owner-only writes via `base.write_private_file`."""

    def test_retroarch_imports_the_shared_helper(self) -> None:
        """RetroArch uses `base.write_private_file` rather than a private copy."""
        assert retroarch.write_private_file is base.write_private_file

    def test_creates_file_at_0600_from_first_byte_under_wider_umask(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Temp file is 0600 before replace, default mode is 0600, and no temp file remains."""
        target = tmp_path / "secrets.ini"
        observed_modes: list[int] = []
        real_replace = os.replace

        def spy_replace(src: Any, dst: Any) -> None:
            """Record the temp file's permission bits right before `os.replace`.

            Args:
                src: Temporary file path.
                dst: Destination path.
            """
            observed_modes.append(os.stat(src).st_mode & 0o777)
            real_replace(src, dst)

        monkeypatch.setattr(base.os, "replace", spy_replace)
        old_umask = os.umask(0o022)
        try:
            base.write_private_file(target, b"payload\n")
        finally:
            os.umask(old_umask)

        assert target.read_bytes() == b"payload\n"
        assert observed_modes == [0o600]
        assert target.stat().st_mode & 0o777 == 0o600
        assert [p.name for p in tmp_path.iterdir()] == ["secrets.ini"]

    def test_replaces_existing_file_and_applies_explicit_mode(self, tmp_path: Path) -> None:
        """Replacing an existing wider-mode file tightens permissions to `mode`."""
        target = tmp_path / "config.ini"
        target.write_bytes(b"old\n")
        os.chmod(target, 0o644)

        base.write_private_file(target, b"new\n", mode=0o640)

        assert target.read_bytes() == b"new\n"
        assert target.stat().st_mode & 0o777 == 0o640

    def test_failed_replace_removes_temp_file_and_keeps_existing_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An `OSError` during replace unlinks the secret-bearing temp file and leaves the original."""
        target = tmp_path / "secrets.ini"
        target.write_bytes(b"keep = 1\n")

        def refuse_replace(src: Any, dst: Any) -> None:
            """Simulate a failing atomic rename.

            Args:
                src: Temporary file path.
                dst: Destination path.

            Raises:
                OSError: Always.
            """
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(base.os, "replace", refuse_replace)

        with pytest.raises(OSError):
            base.write_private_file(target, f"Token = {FAKE_TOKEN}\n".encode("utf-8"))

        assert target.read_bytes() == b"keep = 1\n"
        assert [p.name for p in tmp_path.iterdir()] == ["secrets.ini"]


class TestRemoveStaleTemp:
    """Cleanup of `.{name}.*` temp files left by a killed process."""

    def test_deletes_matching_temp_files_only(self, tmp_path: Path) -> None:
        """Removes `.{name}.*` siblings while sparing the target, `.{name}`, and other files' temps."""
        target = tmp_path / "settings.ini"
        target.write_text("[Main]\n")
        first_stale = tmp_path / ".settings.ini.abc123"
        second_stale = tmp_path / ".settings.ini.xyz789"
        dot_without_suffix = tmp_path / ".settings.ini"
        other_temp = tmp_path / ".other.ini.abc123"
        for path in (first_stale, second_stale, dot_without_suffix, other_temp):
            path.write_text(f"Token = {FAKE_TOKEN}\n")

        base.remove_stale_temp(target)

        assert sorted(p.name for p in tmp_path.iterdir()) == [
            ".other.ini.abc123",
            ".settings.ini",
            "settings.ini",
        ]

    def test_treats_glob_characters_in_filename_literally(self, tmp_path: Path) -> None:
        """Brackets in `path.name` do not act as a character class matching unrelated files."""
        target = tmp_path / "slot[1].ini"
        matching = tmp_path / ".slot[1].ini.dead"
        non_matching = tmp_path / ".slot1.ini.keep"
        matching.write_text("stale\n")
        non_matching.write_text("keep\n")

        base.remove_stale_temp(target)

        assert not matching.exists()
        assert non_matching.exists()

    def test_missing_parent_directory_is_quiet_noop(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A non-existent parent directory returns quietly without raising or logging."""
        with caplog.at_level(logging.DEBUG):
            base.remove_stale_temp(tmp_path / "missing_dir" / "settings.ini")

        assert caplog.text == ""

    def test_unlink_failure_never_raises_continues_and_never_logs_token(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """An unremovable leftover logs only its path, never raises, and still deletes siblings."""
        target = tmp_path / "settings.ini"
        stuck = tmp_path / ".settings.ini.stuck"
        removable = tmp_path / ".settings.ini.gone"
        stuck.write_text(f"Token = {FAKE_TOKEN}\n")
        removable.write_text(f"Token = {FAKE_TOKEN}\n")
        real_unlink = os.unlink

        def selective_unlink(path: Any) -> None:
            """Refuse to unlink `stuck` while unlinking everything else.

            Args:
                path: Path passed to `os.unlink`.

            Raises:
                PermissionError: When `path` is `stuck`.
            """
            if Path(path) == stuck:
                raise PermissionError(13, "Permission denied", str(path))
            real_unlink(path)

        monkeypatch.setattr(base.os, "unlink", selective_unlink)
        with caplog.at_level(logging.DEBUG):
            base.remove_stale_temp(target)

        assert stuck.exists()
        assert not removable.exists()
        assert str(stuck) in caplog.text
        assert FAKE_TOKEN not in caplog.text

    def test_scandir_failure_never_raises(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A non-ENOENT directory scan error logs the directory path and returns without raising."""

        def refuse_scandir(path: Any) -> Any:
            """Raise PermissionError on directory scan.

            Args:
                path: Directory path.

            Raises:
                PermissionError: Always.
            """
            raise PermissionError(13, "Permission denied", str(path))

        monkeypatch.setattr(base.os, "scandir", refuse_scandir)
        with caplog.at_level(logging.DEBUG):
            base.remove_stale_temp(tmp_path / "settings.ini")

        assert str(tmp_path) in caplog.text


class TestSetIniKeys:
    """Targeted INI editing via `base.set_ini_keys`."""

    def test_missing_file_is_not_created_when_all_values_are_none_or_empty_map(
        self, tmp_path: Path
    ) -> None:
        """Removing keys from a missing file leaves neither the file nor its parent created."""
        nested = tmp_path / "inis" / "secrets.ini"

        assert base.set_ini_keys(nested, "Achievements", {"Token": None, "Username": None}) is False
        assert base.set_ini_keys(nested, "Achievements", {}) is False
        assert not nested.exists()
        assert not nested.parent.exists()

    def test_missing_file_is_created_at_mode_when_setting_non_none_value(self, tmp_path: Path) -> None:
        """A missing file is created via `write_private_file` with non-None keys only."""
        nested = tmp_path / "inis" / "secrets.ini"

        wrote = base.set_ini_keys(
            nested,
            "Achievements",
            {"Username": "ana_ra", "Token": FAKE_TOKEN, "AvatarURL": None},
            mode=0o600,
        )

        assert wrote is True
        assert nested.read_bytes() == (
            f"[Achievements]\nUsername = ana_ra\nToken = {FAKE_TOKEN}\n".encode("utf-8")
        )
        assert nested.stat().st_mode & 0o777 == 0o600

    def test_missing_file_is_created_when_setting_empty_string_value(self, tmp_path: Path) -> None:
        """An empty string is a non-None value and creates `[Section]` with `Key = `."""
        path = tmp_path / "RetroAchievements.ini"

        assert base.set_ini_keys(path, "Achievements", {"Username": "", "ApiToken": ""}) is True
        assert path.read_bytes() == b"[Achievements]\nUsername = \nApiToken = \n"
        assert path.stat().st_mode & 0o777 == 0o600

    def test_matches_keys_case_insensitively_with_optional_spaces_and_removes_none(
        self, tmp_path: Path
    ) -> None:
        """Existing keys match regardless of case or spaces around `=`, output `Key = Value`, None removes."""
        path = tmp_path / "settings.ini"
        path.write_text(
            "[Cheevos]\n"
            "Enabled = true\n"
            "username=old_user\n"
            "  TOKEN  =  old_token==  \n"
            "\tlogintimestamp\t=\t1700000000\n"
            "SoundEffects = true\n"
        )

        base.set_ini_keys(
            path,
            "Cheevos",
            {
                "Username": "ana_ra",
                "Token": "aGVsbG9fd29ybGQ==",
                "LoginTimestamp": None,
                "ChallengeMode": "false",
            },
        )

        assert path.read_text() == (
            "[Cheevos]\n"
            "Enabled = true\n"
            "Username = ana_ra\n"
            "Token = aGVsbG9fd29ybGQ==\n"
            "SoundEffects = true\n"
            "ChallengeMode = false\n"
        )

    def test_collapses_duplicate_keys_in_section(self, tmp_path: Path) -> None:
        """Duplicate occurrences of a key in the target section never leave a second stale token."""
        path = tmp_path / "secrets.ini"
        path.write_text(
            "[Achievements]\n"
            f"Token = {FAKE_TOKEN}\n"
            f"token={FAKE_TOKEN}\n"
        )

        base.set_ini_keys(path, "Achievements", {"Token": "replacement"})
        assert path.read_text() == "[Achievements]\nToken = replacement\n"

        base.set_ini_keys(path, "Achievements", {"Token": None})
        assert path.read_text() == "[Achievements]\n"

    def test_matches_section_case_insensitively_on_set_without_adding_section(
        self, tmp_path: Path
    ) -> None:
        """Setting keys for `Achievements` updates an existing `[achievements]` section in place."""
        path = tmp_path / "emu.cfg"
        path.write_text("[achievements]\nEnabled = true\nToken = old_token\n")

        wrote = base.set_ini_keys(
            path,
            "Achievements",
            {"Token": FAKE_TOKEN, "Username": "ana_ra"},
        )

        assert wrote is True
        assert path.read_text() == (
            f"[achievements]\nEnabled = true\nToken = {FAKE_TOKEN}\nUsername = ana_ra\n"
        )

        repeated = tmp_path / "repeated.cfg"
        repeated.write_text("[achievements]\nToken = old_one\n\n[Achievements]\nToken = old_two\n")
        assert base.set_ini_keys(repeated, "Achievements", {"Token": FAKE_TOKEN}) is True
        assert repeated.read_text() == f"[achievements]\nToken = {FAKE_TOKEN}\n\n[Achievements]\n"

    def test_matches_section_case_insensitively_on_none_clear(self, tmp_path: Path) -> None:
        """Clearing keys for `Achievements` scrubs tokens from `[achievements]` and `[ACHIEVEMENTS]`."""
        path = tmp_path / "emu.cfg"
        path.write_text(
            f"[achievements]\nEnabled = true\nToken = {FAKE_TOKEN}\n\n"
            f"[ACHIEVEMENTS]\nToken = {FAKE_TOKEN}\n"
        )

        assert base.set_ini_keys(path, "Achievements", {"Token": None}) is True
        assert path.read_text() == "[achievements]\nEnabled = true\n\n[ACHIEVEMENTS]\n"
        assert FAKE_TOKEN not in path.read_text()
        assert base.set_ini_keys(path, "Achievements", {"Token": None}) is False

    def test_non_none_set_with_identical_bytes_still_rewrites_to_enforce_mode(
        self, tmp_path: Path
    ) -> None:
        """Setting an unchanged non-None value still rewrites `path` at `mode` and returns True."""
        path = tmp_path / "secrets.ini"
        content = f"[Achievements]\nToken = {FAKE_TOKEN}\n".encode("utf-8")
        path.write_bytes(content)
        os.chmod(path, 0o644)

        assert base.set_ini_keys(path, "Achievements", {"Token": FAKE_TOKEN}, mode=0o600) is True
        assert path.read_bytes() == content
        assert path.stat().st_mode & 0o777 == 0o600

    def test_leaves_same_named_keys_in_other_sections_and_root_untouched(self, tmp_path: Path) -> None:
        """Keys outside `section` with the same names stay intact."""
        path = tmp_path / "emu.cfg"
        original_prefix = (
            "Token = root_value\n"
            "\n"
            "[NetPlay]\n"
            "UserName = netplay_player\n"
            "\n"
            "[AchievementsExtra]\n"
            "UserName = extra_section\n"
            "\n"
        )
        original_suffix = (
            "\n"
            "[Discord]\n"
            "Token = discord_value\n"
        )
        path.write_text(
            original_prefix
            + "[achievements]\n"
            + "Enabled = yes\n"
            + "username = old_user\n"
            + original_suffix
        )

        base.set_ini_keys(
            path,
            "achievements",
            {"UserName": "ana_ra", "Token": FAKE_TOKEN},
        )

        assert path.read_text() == (
            original_prefix
            + "[achievements]\n"
            + "Enabled = yes\n"
            + "UserName = ana_ra\n"
            + f"Token = {FAKE_TOKEN}\n"
            + original_suffix
        )

    def test_preserves_every_other_line_byte_for_byte(self, tmp_path: Path) -> None:
        """Untouched lines keep CRLF, comments, bare CR, trailing spaces, and non-UTF-8 bytes verbatim."""
        path = tmp_path / "PCSX2.ini"
        before_section = (
            b"# Header comment with raw bytes \xff\xfe and trailing spaces   \r\n"
            b"[Pad1]\r\n"
            b"Label = Pad\xe9\rwith_bare_cr\r\n"
            b"\r\n"
        )
        comment_in_section = b"; Token = comment_not_a_key  \r\n"
        keep_in_section = b"CustomPath = /mnt/\x80\xfe/data   \r\n"
        after_section = (
            b"\r\n"
            b"# Next section comment\n"
            b"[Filenames]\n"
            b"BIOS = scph39001.bin"
        )
        path.write_bytes(
            before_section
            + b"[Achievements]\r\n"
            + comment_in_section
            + b"Username = old\r\n"
            + keep_in_section
            + b"LoginTimestamp = 123\r\n"
            + after_section
        )

        base.set_ini_keys(
            path,
            "Achievements",
            {"Username": "ana_ra", "LoginTimestamp": None, "Enabled": "true"},
        )

        assert path.read_bytes() == (
            before_section
            + b"[Achievements]\r\n"
            + comment_in_section
            + b"Username = ana_ra\n"
            + keep_in_section
            + b"Enabled = true\n"
            + after_section
        )

    def test_preserves_utf8_bom_and_matches_first_line_section_header(self, tmp_path: Path) -> None:
        """A leading UTF-8 BOM on line 0 (PPSSPP `ppsspp.ini`) still matches `[Achievements]` and stays."""
        path = tmp_path / "ppsspp.ini"
        path.write_bytes(
            b"\xef\xbb\xbf[Achievements]\n"
            b"AchievementsEnable = True\n"
            b"AchievementsUserName = old_user\n"
        )

        base.set_ini_keys(path, "Achievements", {"AchievementsUserName": "ana_ra"})

        assert path.read_bytes() == (
            b"\xef\xbb\xbf[Achievements]\n"
            b"AchievementsEnable = True\n"
            b"AchievementsUserName = ana_ra\n"
        )

    def test_adds_missing_section_when_setting_non_none_values(self, tmp_path: Path) -> None:
        """Appends a separated `[section]` when absent, and handles empty or BOM-only files cleanly."""
        path = tmp_path / "PCSX2.ini"
        path.write_bytes(b"[UI]\nSettingsVersion = 1")

        base.set_ini_keys(
            path,
            "Achievements",
            {"Username": "ana_ra", "Token": None},
        )

        assert path.read_bytes() == b"[UI]\nSettingsVersion = 1\n\n[Achievements]\nUsername = ana_ra\n"

        bom_only = tmp_path / "bom.ini"
        bom_only.write_bytes(b"\xef\xbb\xbf")
        base.set_ini_keys(bom_only, "Achievements", {"AchievementsUserName": "ana_ra"})
        assert bom_only.read_bytes() == b"\xef\xbb\xbf[Achievements]\nAchievementsUserName = ana_ra\n"

    def test_missing_section_with_only_none_values_leaves_file_untouched(self, tmp_path: Path) -> None:
        """Removing absent keys does not append an empty `[section]` or bump `mtime`."""
        path = tmp_path / "PCSX2.ini"
        path.write_bytes(b"[UI]\nSettingsVersion = 1\n")
        os.chmod(path, 0o644)
        before = (path.stat().st_mtime_ns, path.read_bytes(), path.stat().st_mode & 0o777)

        wrote = base.set_ini_keys(path, "Achievements", {"Username": None, "Token": None})

        assert wrote is False
        assert (path.stat().st_mtime_ns, path.read_bytes(), path.stat().st_mode & 0o777) == before

    def test_inserts_into_empty_existing_section_and_terminates_unterminated_last_line(
        self, tmp_path: Path
    ) -> None:
        """An empty `[section]` or an EOF key lacking LF still places new keys cleanly on their own lines."""
        empty_sec = tmp_path / "empty.ini"
        empty_sec.write_bytes(b"[Cheevos]\n\n[Main]\nFast = true\n")
        base.set_ini_keys(empty_sec, "Cheevos", {"Username": "ana_ra"})
        assert empty_sec.read_bytes() == b"[Cheevos]\nUsername = ana_ra\n\n[Main]\nFast = true\n"

        no_lf = tmp_path / "nolf.ini"
        no_lf.write_bytes(b"[Cheevos]\nEnabled = true")
        base.set_ini_keys(no_lf, "Cheevos", {"Username": "ana_ra"})
        assert no_lf.read_bytes() == b"[Cheevos]\nEnabled = true\nUsername = ana_ra\n"

    def test_writes_through_write_private_file_with_requested_mode(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`set_ini_keys` delegates the write and `mode` to `base.write_private_file`."""
        calls: list[tuple[Path, int]] = []
        real_writer = base.write_private_file

        def spy_writer(path: Path, data: bytes, mode: int = 0o600) -> None:
            """Record calls to `write_private_file` and forward them.

            Args:
                path: Destination path.
                data: Bytes to write.
                mode: File permission mode.
            """
            calls.append((path, mode))
            real_writer(path, data, mode)

        monkeypatch.setattr(base, "write_private_file", spy_writer)
        path = tmp_path / "emu.cfg"
        path.write_text("[achievements]\nEnabled = yes\n")
        os.chmod(path, 0o644)

        base.set_ini_keys(path, "achievements", {"UserName": "ana_ra"}, mode=0o600)

        assert calls == [(path, 0o600)]
        assert path.stat().st_mode & 0o777 == 0o600

    def test_unwritable_destination_leaves_existing_file_and_logs_no_secret(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A write error propagates `OSError`, leaves the file untouched, and never leaks the token."""
        path = tmp_path / "settings.ini"
        original = b"[Cheevos]\nEnabled = true\n"
        path.write_bytes(original)

        def refuse_replace(src: Any, dst: Any) -> None:
            """Fail `os.replace` with EROFS.

            Args:
                src: Temp file path.
                dst: Target path.

            Raises:
                OSError: Always.
            """
            raise OSError(30, "Read-only file system")

        monkeypatch.setattr(base.os, "replace", refuse_replace)

        with caplog.at_level(logging.DEBUG), pytest.raises(OSError) as exc_info:
            base.set_ini_keys(path, "Cheevos", {"Token": FAKE_TOKEN})

        assert path.read_bytes() == original
        assert [p.name for p in tmp_path.iterdir()] == ["settings.ini"]
        assert FAKE_TOKEN not in str(exc_info.value)
        assert FAKE_TOKEN not in repr(exc_info.value)
        assert FAKE_TOKEN not in caplog.text

    @pytest.mark.parametrize(
        "bad_value",
        [
            f"{FAKE_TOKEN}\nInjected = true",
            f"{FAKE_TOKEN}\rInjected = true",
            f"{FAKE_TOKEN}\x00truncated",
            "\n",
            "\r",
            "\x00",
        ],
    )
    def test_refuses_cr_lf_and_nul_in_values_without_echoing_value(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        bad_value: str,
    ) -> None:
        """CR, LF, and NUL in any value raise `ValueError` before touching disk and never echo the secret."""
        existing = tmp_path / "settings.ini"
        existing.write_bytes(b"[Cheevos]\nEnabled = true\n")
        missing = tmp_path / "missing.ini"

        with caplog.at_level(logging.DEBUG):
            for target in (existing, missing):
                with pytest.raises(ValueError) as exc_info:
                    base.set_ini_keys(target, "Cheevos", {"Token": bad_value})
                assert FAKE_TOKEN not in str(exc_info.value)
                assert FAKE_TOKEN not in repr(exc_info.value)

        assert existing.read_bytes() == b"[Cheevos]\nEnabled = true\n"
        assert not missing.exists()
        assert FAKE_TOKEN not in caplog.text

    @pytest.mark.parametrize(
        ("section", "values"),
        [
            ("", {"Key": "1"}),
            ("Bad]Section", {"Key": "1"}),
            ("Bad[Section", {"Key": "1"}),
            ("Bad\nSection", {"Key": "1"}),
            ("Bad\rSection", {"Key": "1"}),
            ("Bad\x00Section", {"Key": "1"}),
            ("Cheevos", {"": "1"}),
            ("Cheevos", {" Key": "1"}),
            ("Cheevos", {"Key=2": "1"}),
            ("Cheevos", {"#Key": "1"}),
            ("Cheevos", {";Key": "1"}),
            ("Cheevos", {"[Key]": "1"}),
            ("Cheevos", {"Key\nTwo": "1"}),
            ("Cheevos", {"Token": "a", "token": "b"}),
        ],
    )
    def test_refuses_malformed_section_or_key_names(
        self,
        tmp_path: Path,
        section: str,
        values: dict[str, str],
    ) -> None:
        """Invalid section names, malformed keys, and duplicate case-folded keys raise `ValueError`."""
        target = tmp_path / "settings.ini"

        with pytest.raises(ValueError):
            base.set_ini_keys(target, section, values)

        assert not target.exists()
