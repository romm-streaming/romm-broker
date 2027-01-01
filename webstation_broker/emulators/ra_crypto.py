"""Pure-Python AES-128-CBC encryption for RetroAchievements token stores.

DuckStation encrypts its RetroAchievements Connect token before writing it to
`settings.ini` (`[Cheevos] Token`), using AES-128-CBC with zero padding and a
key/IV stretched from the host's machine key and username. The broker stays
stdlib-only and never shells out to `openssl` at runtime, so this module
implements the encrypt-only AES-128-CBC primitive and DuckStation's exact key
derivation in pure Python.

Upstream reference copied from `stenzek/duckstation`,
`src/core/achievements.cpp` at commit
`d42f9713af27bf24ee545d262f568e284a7bf843`:

- `GetLoginEncryptionMachineKey()`: reads `/etc/machine-id` verbatim via
  `FileSystem::ReadFileToString` (binary read, trailing newline kept); when
  missing, unreadable or empty, falls back to POSIX `gethostid()` formatted as
  `{:08X}` (`long`).
- `GetLoginEncryptionKey(username)`: computes `SHA-256(machine_key + username)`
  (skipping `machine_key` only when empty), then applies `EXTRA_ROUNDS = 100`
  additional SHA-256 rounds to the 32-byte digest.
- `Achievements::EncryptLoginToken(token, username)`: uses the first 16 bytes
  of the derived digest as the AES-128 key and the last 16 bytes as the CBC IV,
  zero-pads the token with `Common::AlignUpPow2(len, 16)` (no extra block when
  already a multiple of 16), encrypts with AES-128-CBC, and encodes the
  ciphertext with standard RFC 4648 base64.
"""

import base64
import ctypes
import hashlib
import logging
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

AES_BLOCK_SIZE = 16
"""AES block size in bytes."""

AES128_KEY_SIZE = 16
"""AES-128 key size in bytes."""

DUCKSTATION_EXTRA_ROUNDS = 100
"""Extra SHA-256 rounds DuckStation runs after the initial digest (`EXTRA_ROUNDS`)."""

MACHINE_ID_PATH = Path("/etc/machine-id")
"""Linux machine-id file DuckStation reads for `GetLoginEncryptionMachineKey()`."""

# FIPS-197 Section 5.1.1 forward S-box.
_SBOX: tuple[int, ...] = (
    0x63, 0x7C, 0x77, 0x7B, 0xF2, 0x6B, 0x6F, 0xC5, 0x30, 0x01, 0x67, 0x2B, 0xFE, 0xD7, 0xAB, 0x76,
    0xCA, 0x82, 0xC9, 0x7D, 0xFA, 0x59, 0x47, 0xF0, 0xAD, 0xD4, 0xA2, 0xAF, 0x9C, 0xA4, 0x72, 0xC0,
    0xB7, 0xFD, 0x93, 0x26, 0x36, 0x3F, 0xF7, 0xCC, 0x34, 0xA5, 0xE5, 0xF1, 0x71, 0xD8, 0x31, 0x15,
    0x04, 0xC7, 0x23, 0xC3, 0x18, 0x96, 0x05, 0x9A, 0x07, 0x12, 0x80, 0xE2, 0xEB, 0x27, 0xB2, 0x75,
    0x09, 0x83, 0x2C, 0x1A, 0x1B, 0x6E, 0x5A, 0xA0, 0x52, 0x3B, 0xD6, 0xB3, 0x29, 0xE3, 0x2F, 0x84,
    0x53, 0xD1, 0x00, 0xED, 0x20, 0xFC, 0xB1, 0x5B, 0x6A, 0xCB, 0xBE, 0x39, 0x4A, 0x4C, 0x58, 0xCF,
    0xD0, 0xEF, 0xAA, 0xFB, 0x43, 0x4D, 0x33, 0x85, 0x45, 0xF9, 0x02, 0x7F, 0x50, 0x3C, 0x9F, 0xA8,
    0x51, 0xA3, 0x40, 0x8F, 0x92, 0x9D, 0x38, 0xF5, 0xBC, 0xB6, 0xDA, 0x21, 0x10, 0xFF, 0xF3, 0xD2,
    0xCD, 0x0C, 0x13, 0xEC, 0x5F, 0x97, 0x44, 0x17, 0xC4, 0xA7, 0x7E, 0x3D, 0x64, 0x5D, 0x19, 0x73,
    0x60, 0x81, 0x4F, 0xDC, 0x22, 0x2A, 0x90, 0x88, 0x46, 0xEE, 0xB8, 0x14, 0xDE, 0x5E, 0x0B, 0xDB,
    0xE0, 0x32, 0x3A, 0x0A, 0x49, 0x06, 0x24, 0x5C, 0xC2, 0xD3, 0xAC, 0x62, 0x91, 0x95, 0xE4, 0x79,
    0xE7, 0xC8, 0x37, 0x6D, 0x8D, 0xD5, 0x4E, 0xA9, 0x6C, 0x56, 0xF4, 0xEA, 0x65, 0x7A, 0xAE, 0x08,
    0xBA, 0x78, 0x25, 0x2E, 0x1C, 0xA6, 0xB4, 0xC6, 0xE8, 0xDD, 0x74, 0x1F, 0x4B, 0xBD, 0x8B, 0x8A,
    0x70, 0x3E, 0xB5, 0x66, 0x48, 0x03, 0xF6, 0x0E, 0x61, 0x35, 0x57, 0xB9, 0x86, 0xC1, 0x1D, 0x9E,
    0xE1, 0xF8, 0x98, 0x11, 0x69, 0xD9, 0x8E, 0x94, 0x9B, 0x1E, 0x87, 0xE9, 0xCE, 0x55, 0x28, 0xDF,
    0x8C, 0xA1, 0x89, 0x0D, 0xBF, 0xE6, 0x42, 0x68, 0x41, 0x99, 0x2D, 0x0F, 0xB0, 0x54, 0xBB, 0x16,
)

# FIPS-197 Section 5.2 round constants Rcon[1..10].
_RCON: tuple[int, ...] = (0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36)


def _xtime(byte: int) -> int:
    """Multiply a byte by `x` (2) in GF(2^8) modulo `x^8 + x^4 + x^3 + x + 1`.

    Args:
        byte: Input byte value in `[0, 255]`.

    Returns:
        Product in `[0, 255]`.
    """
    return ((byte << 1) ^ 0x1B) & 0xFF if (byte & 0x80) else (byte << 1)


def _expand_key_128(key: bytes) -> list[list[int]]:
    """Expand a 16-byte AES-128 key into 11 round keys of 16 bytes each (FIPS-197 Section 5.2).

    Args:
        key: 16-byte cipher key.

    Returns:
        List of 11 round keys, each a 16-int list.

    Raises:
        ValueError: When `key` is not 16 bytes long.
    """
    if len(key) != AES128_KEY_SIZE:
        raise ValueError(f"AES-128 key must be {AES128_KEY_SIZE} bytes")
    words: list[list[int]] = [list(key[i : i + 4]) for i in range(0, 16, 4)]
    for idx in range(4, 44):
        temp = list(words[idx - 1])
        if idx % 4 == 0:
            temp = [_SBOX[temp[1]], _SBOX[temp[2]], _SBOX[temp[3]], _SBOX[temp[0]]]
            temp[0] ^= _RCON[(idx // 4) - 1]
        prev = words[idx - 4]
        words.append([prev[j] ^ temp[j] for j in range(4)])
    return [
        words[4 * r] + words[4 * r + 1] + words[4 * r + 2] + words[4 * r + 3]
        for r in range(11)
    ]


def _encrypt_block_expanded(block: bytes, round_keys: list[list[int]]) -> bytes:
    """Encrypt one 16-byte block using pre-expanded AES-128 round keys (FIPS-197 Section 5.1).

    Args:
        block: 16-byte plaintext block.
        round_keys: 11 round keys from `_expand_key_128`.

    Returns:
        16-byte ciphertext block.
    """
    rk0 = round_keys[0]
    s = [block[i] ^ rk0[i] for i in range(16)]
    sbox = _SBOX

    for rnd in range(1, 10):
        # SubBytes + ShiftRows combined on the column-major 4x4 state.
        t = [
            sbox[s[0]], sbox[s[5]], sbox[s[10]], sbox[s[15]],
            sbox[s[4]], sbox[s[9]], sbox[s[14]], sbox[s[3]],
            sbox[s[8]], sbox[s[13]], sbox[s[2]], sbox[s[7]],
            sbox[s[12]], sbox[s[1]], sbox[s[6]], sbox[s[11]],
        ]
        # MixColumns + AddRoundKey.
        rk = round_keys[rnd]
        for c in range(0, 16, 4):
            a0, a1, a2, a3 = t[c], t[c + 1], t[c + 2], t[c + 3]
            xor_all = a0 ^ a1 ^ a2 ^ a3
            s[c] = a0 ^ xor_all ^ _xtime(a0 ^ a1) ^ rk[c]
            s[c + 1] = a1 ^ xor_all ^ _xtime(a1 ^ a2) ^ rk[c + 1]
            s[c + 2] = a2 ^ xor_all ^ _xtime(a2 ^ a3) ^ rk[c + 2]
            s[c + 3] = a3 ^ xor_all ^ _xtime(a3 ^ a0) ^ rk[c + 3]

    # Final round: SubBytes + ShiftRows + AddRoundKey (no MixColumns).
    rk10 = round_keys[10]
    return bytes(
        (
            sbox[s[0]] ^ rk10[0], sbox[s[5]] ^ rk10[1], sbox[s[10]] ^ rk10[2], sbox[s[15]] ^ rk10[3],
            sbox[s[4]] ^ rk10[4], sbox[s[9]] ^ rk10[5], sbox[s[14]] ^ rk10[6], sbox[s[3]] ^ rk10[7],
            sbox[s[8]] ^ rk10[8], sbox[s[13]] ^ rk10[9], sbox[s[2]] ^ rk10[10], sbox[s[7]] ^ rk10[11],
            sbox[s[12]] ^ rk10[12], sbox[s[1]] ^ rk10[13], sbox[s[6]] ^ rk10[14], sbox[s[11]] ^ rk10[15],
        )
    )


def aes128_encrypt_block(block: bytes, key: bytes) -> bytes:
    """Encrypt a single 16-byte block with AES-128 (FIPS-197).

    Args:
        block: Exactly 16 bytes of plaintext.
        key: Exactly 16 bytes of cipher key.

    Returns:
        16 bytes of ciphertext.

    Raises:
        ValueError: When `block` or `key` is not 16 bytes long.
    """
    if len(block) != AES_BLOCK_SIZE:
        raise ValueError(f"AES block must be {AES_BLOCK_SIZE} bytes")
    return _encrypt_block_expanded(block, _expand_key_128(key))


def aes128_cbc_encrypt(plaintext: bytes, key: bytes, iv: bytes) -> bytes:
    """Encrypt block-aligned plaintext with AES-128-CBC (NIST SP 800-38A).

    Caller supplies padding (DuckStation uses zero padding to 16 bytes without
    an extra full block).

    Args:
        plaintext: Input bytes whose length is a multiple of 16.
        key: 16-byte AES-128 key.
        iv: 16-byte initialization vector.

    Returns:
        Ciphertext bytes of the same length as `plaintext`.

    Raises:
        ValueError: When `key` or `iv` is not 16 bytes, or `plaintext` length
            is not a multiple of 16.
    """
    if len(iv) != AES_BLOCK_SIZE:
        raise ValueError(f"AES CBC IV must be {AES_BLOCK_SIZE} bytes")
    if len(plaintext) % AES_BLOCK_SIZE != 0:
        raise ValueError(f"AES CBC plaintext length must be a multiple of {AES_BLOCK_SIZE}")
    round_keys = _expand_key_128(key)
    out = bytearray()
    prev = iv
    for offset in range(0, len(plaintext), AES_BLOCK_SIZE):
        xored = bytes(plaintext[offset + i] ^ prev[i] for i in range(AES_BLOCK_SIZE))
        prev = _encrypt_block_expanded(xored, round_keys)
        out.extend(prev)
    return bytes(out)


def _posix_gethostid() -> int:
    """Call POSIX `gethostid(3)` via ctypes, matching DuckStation's Linux fallback.

    Returns:
        Signed `long` host identifier from libc.
    """
    libc = ctypes.CDLL(None)
    fn = libc.gethostid
    fn.argtypes = []
    fn.restype = ctypes.c_long
    return int(fn())


def duckstation_machine_key(machine_id_path: Optional[Path] = None) -> bytes:
    """Read the Linux machine key exactly as DuckStation's `GetLoginEncryptionMachineKey()`.

    Reads `/etc/machine-id` as raw bytes (preserving any trailing newline, just
    like `FileSystem::ReadFileToString`). When the file is missing, unreadable
    or empty, falls back to POSIX `gethostid()` formatted as `{:08X}`.

    Args:
        machine_id_path: Override path to read instead of `MACHINE_ID_PATH`.

    Returns:
        Machine key bytes, never logged.
    """
    path = MACHINE_ID_PATH if machine_id_path is None else machine_id_path
    try:
        data = path.read_bytes()
    except OSError:
        data = b""
    if data:
        return data
    log.warning("ra crypto: %s unavailable or empty, falling back to gethostid()", path)
    try:
        hostid = _posix_gethostid()
    except (OSError, AttributeError) as exc:
        log.warning("ra crypto: gethostid() fallback failed (%s); using empty machine key", exc)
        return b""
    return f"{hostid:08X}".encode("ascii")


def derive_duckstation_key(
    username: str,
    machine_key: Optional[bytes] = None,
) -> tuple[bytes, bytes]:
    """Derive DuckStation's AES-128 key and CBC IV for `username`.

    Matches `GetLoginEncryptionKey()` in `stenzek/duckstation`
    `src/core/achievements.cpp` (`d42f9713af27bf24ee545d262f568e284a7bf843`):
    `SHA-256(machine_key + username)` followed by 100 more SHA-256 rounds on
    the 32-byte digest. The first 16 bytes are the AES-128 key and the last 16
    bytes are the CBC IV.

    Args:
        username: RetroAchievements username (case-sensitive salt, as stored).
        machine_key: Explicit machine key bytes, or None to read via
            `duckstation_machine_key()`.

    Returns:
        Tuple of `(aes_key, iv)`, each 16 bytes.
    """
    mkey = duckstation_machine_key() if machine_key is None else machine_key
    digest = hashlib.sha256(mkey + username.encode("utf-8")).digest()
    for _ in range(DUCKSTATION_EXTRA_ROUNDS):
        digest = hashlib.sha256(digest).digest()
    return digest[:AES128_KEY_SIZE], digest[AES128_KEY_SIZE:]


def encrypt_duckstation_token(
    token: str,
    username: str,
    machine_key: Optional[bytes] = None,
) -> str:
    """Encrypt a RetroAchievements token the way DuckStation's `EncryptLoginToken()` does.

    Zero-pads the UTF-8 token to a multiple of 16 bytes (`AlignUpPow2` semantics:
    a 16- or 32-byte token receives no extra block), encrypts with AES-128-CBC
    under `derive_duckstation_key(username, machine_key)`, and base64-encodes
    the ciphertext.

    Args:
        token: Plaintext RetroAchievements Connect token.
        username: RetroAchievements username used as the key salt.
        machine_key: Explicit machine key bytes, or None to resolve from the host.

    Returns:
        Base64-encoded encrypted token, or `""` when `token` or `username` is empty.
    """
    if not token or not username:
        return ""
    raw = token.encode("utf-8")
    rem = len(raw) % AES_BLOCK_SIZE
    padded = raw if rem == 0 else raw + b"\x00" * (AES_BLOCK_SIZE - rem)
    aes_key, iv = derive_duckstation_key(username, machine_key=machine_key)
    ciphertext = aes128_cbc_encrypt(padded, aes_key, iv)
    return base64.b64encode(ciphertext).decode("ascii")
