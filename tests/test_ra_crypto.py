"""Tests for pure-Python AES-128-CBC and DuckStation RetroAchievements token encryption."""

import base64
import hashlib
import logging
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from webstation_broker.emulators import ra_crypto

OPENSSL_BIN = shutil.which("openssl")
"""Path to `openssl` for test-only round-trip verification, or None when absent."""


def _openssl_decrypt_cbc_nopad(ciphertext: bytes, key: bytes, iv: bytes) -> bytes:
    """Decrypt raw AES-128-CBC bytes with `openssl enc` (no padding) as an independent oracle.

    Args:
        ciphertext: Block-aligned ciphertext bytes.
        key: 16-byte AES-128 key.
        iv: 16-byte CBC initialization vector.

    Returns:
        Raw decrypted bytes (including any trailing zero padding).
    """
    assert OPENSSL_BIN is not None
    proc = subprocess.run(
        [
            OPENSSL_BIN,
            "enc",
            "-d",
            "-aes-128-cbc",
            "-nopad",
            "-K",
            key.hex(),
            "-iv",
            iv.hex(),
        ],
        input=ciphertext,
        capture_output=True,
        check=True,
    )
    return proc.stdout


def _openssl_encrypt_cbc_nopad(plaintext: bytes, key: bytes, iv: bytes) -> bytes:
    """Encrypt block-aligned plaintext with `openssl enc` (no padding) as an independent oracle.

    Args:
        plaintext: Block-aligned plaintext bytes.
        key: 16-byte AES-128 key.
        iv: 16-byte CBC initialization vector.

    Returns:
        Raw ciphertext bytes.
    """
    assert OPENSSL_BIN is not None
    proc = subprocess.run(
        [
            OPENSSL_BIN,
            "enc",
            "-e",
            "-aes-128-cbc",
            "-nopad",
            "-K",
            key.hex(),
            "-iv",
            iv.hex(),
        ],
        input=plaintext,
        capture_output=True,
        check=True,
    )
    return proc.stdout


class TestAes128KnownAnswers:
    """Known-answer vectors from FIPS-197 and NIST SP 800-38A."""

    def test_fips_197_appendix_b(self) -> None:
        """FIPS-197 Appendix B cipher example (AES-128 single block)."""
        key = bytes.fromhex("2b7e151628aed2a6abf7158809cf4f3c")
        plaintext = bytes.fromhex("3243f6a8885a308d313198a2e0370734")
        expected = bytes.fromhex("3925841d02dc09fbdc118597196a0b32")

        assert ra_crypto.aes128_encrypt_block(plaintext, key) == expected

    def test_fips_197_appendix_c1(self) -> None:
        """FIPS-197 Appendix C.1 AES-128 example vector."""
        key = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
        plaintext = bytes.fromhex("00112233445566778899aabbccddeeff")
        expected = bytes.fromhex("69c4e0d86a7b0430d8cdb78070b4c55a")

        assert ra_crypto.aes128_encrypt_block(plaintext, key) == expected

    def test_sp_800_38a_f21_cbc_aes128_encrypt(self) -> None:
        """NIST SP 800-38A Appendix F.2.1 CBC-AES128.Encrypt 4-block vector."""
        key = bytes.fromhex("2b7e151628aed2a6abf7158809cf4f3c")
        iv = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
        plaintext = bytes.fromhex(
            "6bc1bee22e409f96e93d7e117393172a"
            "ae2d8a571e03ac9c9eb76fac45af8e51"
            "30c81c46a35ce411e5fbc1191a0a52ef"
            "f69f2445df4f9b17ad2b417be66c3710"
        )
        expected = bytes.fromhex(
            "7649abac8119b246cee98e9b12e9197d"
            "5086cb9b507219ee95db113a917678b2"
            "73bed6b8e3c1743b7116e69e22229516"
            "3ff1caa1681fac09120eca307586e1a7"
        )

        assert ra_crypto.aes128_cbc_encrypt(plaintext, key, iv) == expected

    def test_cbc_empty_plaintext_returns_empty(self) -> None:
        """Zero blocks in yields zero bytes out."""
        key = b"\x00" * 16
        iv = b"\x11" * 16

        assert ra_crypto.aes128_cbc_encrypt(b"", key, iv) == b""

    def test_length_validation_never_echoes_secret_bytes(self) -> None:
        """Invalid key, block, IV or alignment raises ValueError with no secret bytes echoed."""
        secret = b"SuperSecret1234"
        with pytest.raises(ValueError) as exc_key:
            ra_crypto.aes128_encrypt_block(b"\x00" * 16, secret)
        assert "SuperSecret" not in str(exc_key.value)

        with pytest.raises(ValueError) as exc_blk:
            ra_crypto.aes128_encrypt_block(secret, b"\x00" * 16)
        assert "SuperSecret" not in str(exc_blk.value)

        with pytest.raises(ValueError) as exc_iv:
            ra_crypto.aes128_cbc_encrypt(b"\x00" * 16, b"\x00" * 16, secret)
        assert "SuperSecret" not in str(exc_iv.value)

        with pytest.raises(ValueError) as exc_pt:
            ra_crypto.aes128_cbc_encrypt(secret, b"\x00" * 16, b"\x00" * 16)
        assert "SuperSecret" not in str(exc_pt.value)


class TestDuckstationKeyDerivation:
    """Machine key resolution and 101-round SHA-256 stretching matching `achievements.cpp`."""

    def test_machine_key_reads_machine_id_verbatim_including_newline(self, tmp_path: Path) -> None:
        """`/etc/machine-id` is read as raw bytes without stripping the trailing newline."""
        mid = tmp_path / "machine-id"
        raw = b"0123456789abcdef0123456789abcdef\n"
        mid.write_bytes(raw)

        assert ra_crypto.duckstation_machine_key(mid) == raw
        with_nl = ra_crypto.derive_duckstation_key("Ana_RA", machine_key=raw)
        without_nl = ra_crypto.derive_duckstation_key("Ana_RA", machine_key=raw.rstrip(b"\n"))
        assert with_nl != without_nl

    @pytest.mark.parametrize(
        ("hostid", "expected"),
        [
            (0x007F0101, b"007F0101"),
            (0x00000042, b"00000042"),
            (0x1234ABCD, b"1234ABCD"),
        ],
    )
    def test_machine_key_falls_back_to_gethostid_when_missing(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        hostid: int,
        expected: bytes,
    ) -> None:
        """Missing `/etc/machine-id` falls back to `gethostid()` formatted `{:08X}`."""
        monkeypatch.setattr(ra_crypto, "_posix_gethostid", lambda: hostid)

        assert ra_crypto.duckstation_machine_key(tmp_path / "missing") == expected

    def test_machine_key_falls_back_to_gethostid_when_empty_or_unreadable(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Empty or unreadable `/etc/machine-id` triggers the `gethostid()` fallback."""
        empty = tmp_path / "empty-id"
        empty.write_bytes(b"")
        monkeypatch.setattr(ra_crypto, "_posix_gethostid", lambda: 0x0A0B0C0D)

        with caplog.at_level(logging.WARNING):
            assert ra_crypto.duckstation_machine_key(empty) == b"0A0B0C0D"

        unreadable = tmp_path / "unreadable-id"
        unreadable.write_bytes(b"should-not-be-read\n")
        real_read_bytes = Path.read_bytes

        def fail_read(self: Path) -> bytes:
            if self == unreadable:
                raise PermissionError(13, "denied")
            return real_read_bytes(self)

        monkeypatch.setattr(Path, "read_bytes", fail_read)
        assert ra_crypto.duckstation_machine_key(unreadable) == b"0A0B0C0D"

    def test_posix_gethostid_callable_via_ctypes(self) -> None:
        """Smoke-test the real ctypes libc `gethostid()` call returns an int."""
        assert isinstance(ra_crypto._posix_gethostid(), int)

    def test_gethostid_error_falls_back_to_empty_machine_key(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """If both `/etc/machine-id` and `gethostid()` fail, an empty machine key is returned."""

        def boom() -> int:
            raise OSError("no libc")

        monkeypatch.setattr(ra_crypto, "_posix_gethostid", boom)
        assert ra_crypto.duckstation_machine_key(tmp_path / "missing") == b""

    def test_key_derivation_matches_initial_sha256_plus_100_rounds(self) -> None:
        """Derived key/IV matches SHA-256(machine_key + username) plus 100 SHA-256 rounds."""
        mkey = b"a1b2c3d4e5f60718293a4b5c6d7e8f90\n"
        username = "MixedCase_User"

        expected = hashlib.sha256(mkey + username.encode("utf-8")).digest()
        for _ in range(100):
            expected = hashlib.sha256(expected).digest()

        aes_key, iv = ra_crypto.derive_duckstation_key(username, machine_key=mkey)
        assert aes_key == expected[:16]
        assert iv == expected[16:]
        assert ra_crypto.derive_duckstation_key(username.lower(), machine_key=mkey) != (aes_key, iv)


class TestEncryptDuckstationToken:
    """Padding, edge cases, no-subprocess guarantee, and `openssl enc` round-trip oracle."""

    def test_empty_token_or_username_returns_empty_string(self) -> None:
        """Matches DuckStation's `if (token.empty() || username.empty()) return ret;`."""
        assert ra_crypto.encrypt_duckstation_token("", "ana_ra", machine_key=b"id\n") == ""
        assert ra_crypto.encrypt_duckstation_token("FakeTok3n", "", machine_key=b"id\n") == ""

    @pytest.mark.parametrize(
        ("token_len", "expected_ct_len"),
        [
            (1, 16),
            (15, 16),
            (16, 16),
            (17, 32),
            (31, 32),
            (32, 32),
            (33, 48),
        ],
    )
    def test_zero_padding_aligns_up_without_extra_block_on_multiples(
        self, token_len: int, expected_ct_len: int
    ) -> None:
        """Zero padding follows `AlignUpPow2(len, 16)`: exact multiples get no extra block."""
        token = "A" * token_len
        encoded = ra_crypto.encrypt_duckstation_token(token, "ana_ra", machine_key=b"mid\n")
        raw_ct = base64.b64decode(encoded)

        assert len(raw_ct) == expected_ct_len

    def test_runtime_uses_no_subprocess_or_openssl(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Encryption is pure Python and never spawns `openssl` or any subprocess."""

        def forbid_popen(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("ra_crypto must not invoke subprocess at runtime")

        monkeypatch.setattr(subprocess, "Popen", forbid_popen)
        monkeypatch.setattr(subprocess, "run", forbid_popen)
        monkeypatch.setenv("PATH", "")

        out = ra_crypto.encrypt_duckstation_token(
            "FakeDuckTok3n0123456789abcdefXYZ",
            "Ana_RA",
            machine_key=b"0123456789abcdef0123456789abcdef\n",
        )
        assert len(base64.b64decode(out)) == 32

    @pytest.mark.skipif(OPENSSL_BIN is None, reason="openssl binary not installed")
    @pytest.mark.parametrize(
        ("username", "token", "machine_key"),
        [
            ("ana_ra", "X", b"0123456789abcdef0123456789abcdef\n"),
            ("MixedCase_User", "FakeTok15bytes!", b"0123456789abcdef0123456789abcdef\n"),
            ("MixedCase_User", "Exact16ByteTok3n", b"0123456789abcdef0123456789abcdef\n"),
            ("player-one", "SeventeenByteTok!", b"007F0101"),
            ("RetroPlayer_99", "Fake32ByteConnectToken0123456789", b"0123456789abcdef0123456789abcdef\n"),
            ("RetroPlayer_99", "Fake33ByteConnectToken0123456789Z", b"DEADBEEF"),
            ("long_token_user", "FakeToken_" + "0123456789abcdef" * 3, b"fedcba9876543210\n"),
        ],
    )
    def test_openssl_enc_round_trip_matches_byte_for_byte(
        self, username: str, token: str, machine_key: bytes
    ) -> None:
        """Encrypted output decrypts via `openssl enc -d -aes-128-cbc -nopad` and matches encrypt."""
        encoded = ra_crypto.encrypt_duckstation_token(token, username, machine_key=machine_key)
        ciphertext = base64.b64decode(encoded)
        key, iv = ra_crypto.derive_duckstation_key(username, machine_key=machine_key)

        decrypted = _openssl_decrypt_cbc_nopad(ciphertext, key, iv)
        assert decrypted.rstrip(b"\x00") == token.encode("utf-8")

        raw = token.encode("utf-8")
        rem = len(raw) % 16
        padded = raw if rem == 0 else raw + b"\x00" * (16 - rem)
        oracle_ct = _openssl_encrypt_cbc_nopad(padded, key, iv)
        assert encoded == base64.b64encode(oracle_ct).decode("ascii")
