"""Re-sign xemu's original Xbox saves for xbased, on the first restore into xbased.

Ported from xbased's `native/app/ui/xemu_import.c` (the re-sign path: the key
derivation, `find_sig`, `find_sig_wide`, `find_header_sigs`, `resign_content`
and `resign`), https://github.com/crazyriddler/xbased at commit ae8bc55.
Copyright (C) the xbased authors (crazyriddler), GPL-3.0-or-later. The broker
is AGPL-3.0, which GPL-3.0 section 13 allows this port to be combined with.

Games sign their saves with XAPI's XCalculateSignature:

- roamable = HMAC-SHA1(title key, data), the title key being
  HMAC-SHA1(certificate key, the XBE certificate's signature key)[0:16];
- locked to the console = HMAC-SHA1(HD key, roamable);
- a download's ContentMeta.xbx = HMAC-SHA1(HMAC-SHA1(HD key, title id), its
  header).

xbased signs as a console whose title keys are all zero and whose HD key is
its EEPROM's. So a save xemu wrote carries signatures xbased reports as
damaged until they are recomputed. A signature is looked for where games put
it (the start, offset 4, the end, the end before padding, a `.sig` file beside
it, a header signature, then a wider scan) and replaced only when it verifies
under xemu's keys; anything else is left as it was and counted.

xemu's keys come from its own files, named by xemu.toml's `[sys.files]`: the
HD key from the EEPROM's encrypted section, and the certificate key from the
flash BIOS's 2BL (RC4 under the MCPX boot ROM's key at 0x1A5; the 24 KiB below
the flash's last 512 bytes), found just after the EEPROM key, which is
recognised by its HMAC midstates. The keys stay in memory for the one call:
they are never written, logged or returned in a report.

Stdlib only. hashlib cannot start SHA-1 from a midstate, so `Sha1` and `rc4`
are pure Python; the regular HMACs use `hmac`.
"""

import hmac
import logging
import os
import re
import struct
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from hashlib import sha1
from pathlib import Path
from typing import Any, NamedTuple, Optional

from . import xbox_disc

log = logging.getLogger(__name__)

Midstate = tuple[int, int, int, int, int]
"""A SHA-1 chaining value: five 32-bit words."""

EEPROM_KEYS: tuple[tuple[Midstate, Midstate], ...] = (
    ((0x72127625, 0x336472B9, 0xBE609BEA, 0xF55E226B, 0x99958DAC),
     (0x76441D41, 0x4DE82659, 0x2E8EF85E, 0xB256FACA, 0xC4FE2DE8)),
    ((0x39B06E79, 0xC9BD25E8, 0xDBC6B498, 0x40B4389D, 0x86BBD7ED),
     (0x9B49BED3, 0x84B430FC, 0x6B8749CD, 0xEBFE5FE5, 0xD96E7393)),
    ((0x8058763A, 0xF97D4E0E, 0x865A9762, 0x8A3D920D, 0x08995B2C),
     (0x01075307, 0xA2F1E037, 0x1186EEEA, 0x88DA9992, 0x168A5609)),
    ((0x85F9E51A, 0xE04613D2, 0x6D86A50C, 0x77C32E3C, 0x4BD717A4),
     (0x5D7A9C6B, 0xE1922BEB, 0xB82CCDBC, 0x3137AB34, 0x486B52B3)),
)
"""The retail and debug kernels' EEPROM keys as HMAC-SHA1 (inner, outer) midstates.

As xemu's hw/xbox/eeprom_generation.c and xbased's xemu_import.c give them.
Read at call time, so tests swap in a table built from a synthetic key.
"""

NATIVE_DEFAULT_HD_KEY = b"0000000001" + bytes((0x00, 0x50, 0xF2, 0x00, 0x00, 0x01))
"""The HD key xbased's kernel makes its first EEPROM with (xemu_import.c `native_hd_key`)."""

_ZERO_KEY = bytes(16)
"""xbased's title key for every title."""

_MASK = 0xFFFFFFFF
_SHA1_IV: Midstate = (0x67452301, 0xEFCDAB89, 0x98BADCFE, 0x10325476, 0xC3D2E1F0)
_FINAL_BLOCK_64 = b"\x80" + bytes(55) + struct.pack(">Q", 64 * 8)
"""SHA-1's padding block for a message of exactly 64 bytes."""

_EEPROM_MIN = 0x30
"""EEPROM bytes the HD key derivation reads: the 20-byte hash and the 0x1C encrypted bytes."""
_EEPROM_NATIVE_MIN = 0x46
"""Shortest xbased EEPROM `native_hd_key` reads a key from (it falls back to bytes 0x36-0x45)."""
_MCPX_SIZE = 512
_MCPX_RC4_AT = 0x1A5
_FLASH_MIN = 0x40000
_BL_SIZE = 0x6000
_BL_END = 0x200
_MAX_FLASH = 16 << 20
"""Largest flash image read; real ones are 256 KiB or 1 MiB."""
_MAX_FILE = 128 << 20
"""Largest save file looked at (MAX_FILE in the C)."""
_MAX_WIDE = 1 << 20
"""Largest file the wide scan runs over."""
_MAX_SIG_FILE = 4096
"""Largest sibling file searched for another file's signature."""

_ROAM, _NOROAM = 0, 1
_META_NAMES = frozenset({"titlemeta.xbx", "titleimage.xbx", "savemeta.xbx", "saveimage.xbx"})
"""Dashboard metadata files: unsigned, so never searched."""
_CONTENT_META = "contentmeta.xbx"
_TID_DIR = re.compile(r"[0-9A-Fa-f]{8}", re.ASCII)
_AREAS = ("UDATA", "TDATA")


# -- SHA-1 with a settable midstate, and RC4 --


def _rotl(x: int, n: int) -> int:
    return ((x << n) | (x >> (32 - n))) & _MASK


def sha1_compress(state: Sequence[int], block: bytes) -> Midstate:
    """Run one SHA-1 compression over a 64-byte block.

    Args:
        state: The chaining value going in.
        block: Exactly 64 bytes.

    Returns:
        The chaining value coming out.
    """
    w = list(struct.unpack(">16I", block))
    for i in range(16, 80):
        x = w[i - 3] ^ w[i - 8] ^ w[i - 14] ^ w[i - 16]
        w.append(((x << 1) | (x >> 31)) & _MASK)
    a, b, c, d, e = state
    for i in range(80):
        if i < 20:
            f, k = (b & c) | (~b & d), 0x5A827999
        elif i < 40:
            f, k = b ^ c ^ d, 0x6ED9EBA1
        elif i < 60:
            f, k = (b & c) | (b & d) | (c & d), 0x8F1BBCDC
        else:
            f, k = b ^ c ^ d, 0xCA62C1D6
        a, b, c, d, e = (_rotl(a, 5) + f + e + k + w[i]) & _MASK, a, _rotl(b, 30), c, d
    return (
        (state[0] + a) & _MASK,
        (state[1] + b) & _MASK,
        (state[2] + c) & _MASK,
        (state[3] + d) & _MASK,
        (state[4] + e) & _MASK,
    )


class Sha1:
    """SHA-1 that can start from a midstate, which hashlib cannot."""

    def __init__(self, state: Sequence[int] = _SHA1_IV, length: int = 0) -> None:
        """Start a hash.

        Args:
            state: The chaining value to start from (the IV for a fresh hash).
            length: Bytes already hashed into `state`, a multiple of 64.
        """
        self.state: tuple[int, ...] = tuple(state)
        self.length = length
        self._buf = b""

    def update(self, data: bytes) -> None:
        """Hash more bytes.

        Args:
            data: The bytes.
        """
        self.length += len(data)
        buf = self._buf + bytes(data)
        full = len(buf) - len(buf) % 64
        state = self.state
        for off in range(0, full, 64):
            state = sha1_compress(state, buf[off:off + 64])
        self.state = state
        self._buf = buf[full:]

    def digest(self) -> bytes:
        """The digest, leaving this hash as it was.

        Returns:
            20 bytes.
        """
        tail = self._buf + b"\x80" + bytes((55 - len(self._buf)) % 64) + struct.pack(">Q", self.length * 8)
        state = self.state
        for off in range(0, len(tail), 64):
            state = sha1_compress(state, tail[off:off + 64])
        return struct.pack(">5I", *state)


def rc4(key: bytes, data: bytes) -> bytes:
    """RC4 en- or decrypt.

    Args:
        key: The key, 1 to 256 bytes.
        data: The bytes to transform.

    Returns:
        The transformed bytes.
    """
    s = list(range(256))
    j = 0
    klen = len(key)
    for i in range(256):
        j = (j + s[i] + key[i % klen]) & 0xFF
        s[i], s[j] = s[j], s[i]
    out = bytearray(len(data))
    i = j = 0
    for n, byte in enumerate(data):
        i = (i + 1) & 0xFF
        j = (j + s[i]) & 0xFF
        s[i], s[j] = s[j], s[i]
        out[n] = byte ^ s[(s[i] + s[j]) & 0xFF]
    return bytes(out)


def _hmac(key: bytes, data: bytes) -> bytes:
    return hmac.new(key, data, sha1).digest()


def _hmac_mid(index: int, data: bytes) -> bytes:
    """HMAC-SHA1 under EEPROM key `index`, from its midstates.

    Args:
        index: The key's row in `EEPROM_KEYS`.
        data: The message.

    Returns:
        The 20-byte MAC.
    """
    inner_state, outer_state = EEPROM_KEYS[index]
    inner = Sha1(inner_state, 64)
    inner.update(data)
    outer = Sha1(outer_state, 64)
    outer.update(inner.digest())
    return outer.digest()


# -- The keys --


def eeprom_hd_key(eeprom: bytes) -> Optional[bytes]:
    """The HD key in an EEPROM image's encrypted section.

    Args:
        eeprom: The EEPROM image (at least 0x30 bytes).

    Returns:
        The 16-byte HD key, or None when the section verifies under none of
        the EEPROM keys (or the image is too short).
    """
    if len(eeprom) < _EEPROM_MIN:
        return None
    for index in range(len(EEPROM_KEYS)):
        seed = _hmac_mid(index, eeprom[:20])
        plain = rc4(seed, eeprom[20:_EEPROM_MIN])
        if hmac.compare_digest(_hmac_mid(index, plain), eeprom[:20]):
            return plain[8:24]
    return None


def bios_cert_key(mcpx: bytes, flash: bytes) -> Optional[bytes]:
    """The certificate key in a flash BIOS for the MCPX 1.0 boot ROM.

    The 2BL (the 24 KiB below the flash's last 512 bytes) is decrypted with
    RC4 under the boot ROM's key at 0x1A5, then searched for the EEPROM key:
    a 16-byte run whose HMAC inner pad hashes to a known midstate. The
    certificate key is the 16 bytes after it.

    Args:
        mcpx: The MCPX boot ROM, exactly 512 bytes.
        flash: The flash BIOS, at least 256 KiB.

    Returns:
        The 16-byte certificate key, or None when the images do not fit or
        hold no EEPROM key.
    """
    if len(mcpx) != _MCPX_SIZE or len(flash) < _FLASH_MIN:
        return None
    start = len(flash) - _BL_END - _BL_SIZE
    bl = rc4(mcpx[_MCPX_RC4_AT:_MCPX_RC4_AT + 16], flash[start:start + _BL_SIZE])
    # The C compares the midstate after the one pad block. hashlib gives no
    # midstate, but a 64-byte message's digest is that midstate run through
    # one fixed final block, so the targets become digests and hashlib scans.
    targets = {struct.pack(">5I", *sha1_compress(k[0], _FINAL_BLOCK_64)) for k in EEPROM_KEYS}
    tail = b"\x36" * 48
    for off in range(0, _BL_SIZE - 48 + 1):
        pad = bytes(x ^ 0x36 for x in bl[off:off + 16]) + tail
        if sha1(pad).digest() in targets:
            return bl[off + 16:off + 32]
    return None


def title_auth_key(cert_key: bytes, sig_key: bytes) -> bytes:
    """A title's signing key: HMAC-SHA1(certificate key, XBE signature key)[0:16].

    Args:
        cert_key: The BIOS certificate key.
        sig_key: The XBE certificate's signature key (or an alternate's).

    Returns:
        16 bytes.
    """
    return _hmac(cert_key, sig_key)[:16]


def native_hd_key(hdd_dir: Path) -> bytes:
    """The HD key xbased uses for the EEPROM it keeps as `<hdd>/eeprom.bin`.

    Args:
        hdd_dir: xbased's hard disk folder.

    Returns:
        The encrypted section's key; for an image that keeps the section in
        the clear, its bytes 0x36-0x45; with no usable file (xbased has not
        run yet), the key xbased will make its EEPROM with.
    """
    try:
        with (hdd_dir / "eeprom.bin").open("rb") as fh:
            eeprom = fh.read(4096)
    except OSError:
        return NATIVE_DEFAULT_HD_KEY
    if len(eeprom) < _EEPROM_NATIVE_MIN:
        return NATIVE_DEFAULT_HD_KEY
    key = eeprom_hd_key(eeprom)
    return key if key is not None else eeprom[0x36:0x46]


def title_keys(cert_key: bytes, xbe: xbox_disc.XbeInfo) -> dict[int, bytes]:
    """The auth keys the disc gives: its own title's, then its alternates' as a fallback.

    Args:
        cert_key: The BIOS certificate key.
        xbe: The disc's certificate keys.

    Returns:
        Title id to its 16-byte auth key. The disc's own title wins over an
        alternate naming the same id; among alternates the first wins.
    """
    keys: dict[int, bytes] = {}
    for alt_id, alt_key in zip(xbe.alt_title_ids, xbe.alt_sig_keys):
        if alt_id and alt_id not in keys:
            keys[alt_id] = title_auth_key(cert_key, alt_key)
    keys[xbe.title_id] = title_auth_key(cert_key, xbe.sig_key)
    return keys


# -- Finding signatures --


class Hit(NamedTuple):
    """One signature found.

    Attributes:
        file: The signed file's index in the file list.
        a: Start of the data it covers.
        b: End of the data it covers.
        kind: `_ROAM` or `_NOROAM`.
        holder: -1 when the signature is in the file itself, else the index
            of the file holding it.
        off: Where the signature sits in its holder.
    """

    file: int
    a: int
    b: int
    kind: int
    holder: int
    off: int


def _unpadded(d: bytes, n: int, pad: int) -> int:
    while n > 0 and d[n - 1] == pad:
        n -= 1
    return n


def _sigs(auth: bytes, hd: bytes, data: bytes) -> tuple[bytes, bytes]:
    roam = _hmac(auth, data)
    return roam, _hmac(hd, roam)


def _find_sig(
    files: Sequence[str], root: Path, fi: int, d: bytes, auth: bytes, hd: bytes
) -> Optional[Hit]:
    """Where file `fi`'s signature is, under `auth` and the source HD key (`find_sig`).

    Args:
        files: Every file, relative to Partition1.
        root: Partition1.
        fi: The file's index.
        d: Its bytes.
        auth: The title's auth key.
        hd: The source HD key.

    Returns:
        The hit, or None.
    """
    n = len(d)
    ms = (n, _unpadded(d, n, 0), _unpadded(d, n, 0x20))
    for mi, m in enumerate(ms):
        if m <= 20 or (mi >= 1 and m == ms[0]) or (mi == 2 and m == ms[1]):
            continue
        ends = (m - 24, m - 20, m - 4, m)
        for a in (0, 4, 20, 24):
            for b in ends:
                if b <= a:
                    continue
                sig = _sigs(auth, hd, d[a:b])
                for p in (0, 4, m - 24, m - 20):
                    if p < 0 or p + 20 > m or (p + 20 > a and p < b):
                        continue
                    for kind in (_ROAM, _NOROAM):
                        if d[p:p + 20] == sig[kind]:
                            return Hit(fi, a, b, kind, -1, p)
                if a == 0 and b == n:
                    hit = _find_in_sibling(files, root, fi, a, b, sig)
                    if hit is not None:
                        return hit
    return None


def _find_in_sibling(
    files: Sequence[str], root: Path, fi: int, a: int, b: int, sig: tuple[bytes, bytes]
) -> Optional[Hit]:
    """A whole-file signature in a small file beside it (a `.sig` file).

    Args:
        files: Every file, relative to Partition1.
        root: Partition1.
        fi: The signed file's index.
        a: Start of the signed data (0).
        b: End of the signed data (the file's length).
        sig: The roamable and console signatures to look for.

    Returns:
        The hit, holder set to the sibling, or None.
    """
    folder = files[fi].rpartition("/")[0]
    for s, rel in enumerate(files):
        if s == fi or rel.rpartition("/")[0] != folder:
            continue
        sd = _read(root / rel, _MAX_SIG_FILE)
        if sd is None or len(sd) < 20:
            continue
        for kind in (_ROAM, _NOROAM):
            q = sd.find(sig[kind])
            if q >= 0:
                return Hit(fi, a, b, kind, s, q)
    return None


def _find_sig_wide(fi: int, d: bytes, auth: bytes, hd: bytes) -> Optional[Hit]:
    """The wider look when `_find_sig`'s places miss (`find_sig_wide`).

    A signature at any 4-byte step of the first or last 512 bytes, over what
    follows it to the end or what comes before it from the start (each end
    as the file has it, or before its padding). Files up to 1 MiB.

    Args:
        fi: The file's index.
        d: Its bytes.
        auth: The title's auth key.
        hd: The source HD key.

    Returns:
        The hit, or None.
    """
    n = len(d)
    if n > _MAX_WIDE:
        return None
    ends = (n, _unpadded(d, n, 0), _unpadded(d, n, 0x20))
    for ei, m in enumerate(ends):
        if m <= 40 or (ei >= 1 and m == ends[0]) or (ei == 2 and m == ends[1]):
            continue
        for side in (0, 1):
            for k in range(0, 513, 4):
                p = k if side == 0 else m - 20 - k
                if p < 0 or p + 20 > m:
                    break
                a, b = (p + 20, m) if side == 0 else (0, p)
                if b <= a + 4:
                    continue
                sig = _sigs(auth, hd, d[a:b])
                for kind in (_ROAM, _NOROAM):
                    if d[p:p + 20] == sig[kind]:
                        return Hit(fi, a, b, kind, -1, p)
    return None


def _find_header_sigs(fi: int, d: bytes, auth: bytes, hd: bytes, primary: Optional[Hit]) -> list[Hit]:
    """Signatures over a file's header, right after it: [0, p) at p, p up to 64.

    Conker: Live & Reloaded signs its first 12 bytes at 12, then the whole
    file, that signature included, at the end. At most two are taken.

    Args:
        fi: The file's index.
        d: Its bytes.
        auth: The title's auth key.
        hd: The source HD key.
        primary: The file's main hit, whose own place is skipped.

    Returns:
        The header hits.
    """
    hits: list[Hit] = []
    n = len(d)
    p = 4
    while p <= 64 and p + 20 <= n:
        if primary is not None and primary.holder < 0 and p + 20 > primary.off and p < primary.off + 20:
            p += 4
            continue
        sig = _sigs(auth, hd, d[:p])
        for kind in (_ROAM, _NOROAM):
            if d[p:p + 20] == sig[kind]:
                hits.append(Hit(fi, 0, p, kind, -1, p))
                break
        if len(hits) == 2:
            break
        p += 4
    return hits


# -- Re-signing a tree --


@dataclass
class ResignReport:
    """What a re-sign did; counts only, never a key.

    Attributes:
        files: Files under UDATA and TDATA.
        resigned: Signatures replaced.
        unverified: Files with a signature that verified under none of xemu's
            keys, left unchanged (already xbased's, another console's, or not
            signed where games put it).
        no_key: Files of titles the disc gives no key for, left unchanged.
        skipped_reason: Why nothing was re-signed, or None when it ran.
    """

    files: int = 0
    resigned: int = 0
    unverified: int = 0
    no_key: int = 0
    skipped_reason: Optional[str] = None

    def as_dict(self) -> dict[str, Any]:
        """The report as the activate response carries it.

        Returns:
            The fields as a dict.
        """
        return asdict(self)


def _read(path: Path, limit: int = _MAX_FILE) -> Optional[bytes]:
    """A file's bytes, or None when it is unreadable or larger than `limit`.

    Args:
        path: The file.
        limit: The most bytes accepted.

    Returns:
        The bytes, or None.
    """
    try:
        with path.open("rb") as fh:
            data = fh.read(limit + 1)
    except OSError as exc:
        log.debug("xbox re-sign: could not read %s: %s", path, exc)
        return None
    return data if len(data) <= limit else None


def _write_at(path: Path, off: int, sig: bytes) -> bool:
    """Overwrite 20 bytes in place, keeping the file's times.

    Args:
        path: The file.
        off: Where.
        sig: The signature.

    Returns:
        True once written, False (logged) when it could not be.
    """
    try:
        st = path.stat()
        with path.open("r+b") as fh:
            fh.seek(off)
            fh.write(sig)
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    except OSError as exc:
        log.warning("xbox re-sign: could not write %s: %s", path, exc)
        return False
    return True


def _list_files(partition1: Path) -> list[str]:
    """Every regular file under Partition1's UDATA and TDATA, relative to it, sorted.

    Args:
        partition1: The E: drive folder.

    Returns:
        Posix paths like `UDATA/4d530064/...`.
    """
    out: list[str] = []
    for area in _AREAS:
        top = partition1 / area
        if not top.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(top):
            dirnames.sort()
            for name in filenames:
                p = Path(dirpath) / name
                if p.is_file() and not p.is_symlink():
                    out.append(p.relative_to(partition1).as_posix())
    return sorted(out)


def _resign_content(path: Path, d: bytes, src_hd: bytes, dst_hd: bytes) -> bool:
    """Re-sign a ContentMeta.xbx: its header [0x14, size) signed at 0 (`resign_content`).

    Args:
        path: The file.
        d: Its bytes.
        src_hd: xemu's HD key.
        dst_hd: xbased's HD key.

    Returns:
        True when its signature verified under `src_hd` and was replaced.
    """
    if len(d) < 0x28:
        return False
    size = int.from_bytes(d[0x18:0x1C], "little")
    if size <= 0x14 or size > len(d):
        return False
    tid = d[0x24:0x28]
    header = d[0x14:size]
    if d[:20] != _hmac(_hmac(src_hd, tid), header):
        return False
    return _write_at(path, 0, _hmac(_hmac(dst_hd, tid), header))


def resign_tree(
    partition1: Path, keys: Mapping[int, bytes], src_hd: bytes, dst_hd: bytes
) -> ResignReport:
    """Re-sign xemu-signed saves under Partition1 for xbased (`resign`, to_xemu false).

    Args:
        partition1: The E: drive folder holding UDATA and TDATA.
        keys: Title id to its xemu auth key.
        src_hd: xemu's HD key.
        dst_hd: xbased's HD key.

    Returns:
        The counts.
    """
    files = _list_files(partition1)
    report = ResignReport(files=len(files))
    hits: list[Hit] = []
    for fi, rel in enumerate(files):
        parts = rel.split("/")
        if len(parts) < 3 or not _TID_DIR.fullmatch(parts[1]) or parts[-1].lower() in _META_NAMES:
            continue
        path = partition1 / rel
        d = _read(path)
        if d is None or len(d) <= 20:
            continue
        if parts[-1].lower() == _CONTENT_META:
            if _resign_content(path, d, src_hd, dst_hd):
                report.resigned += 1
                log.debug("xbox re-sign: %s: content signature replaced", rel)
            else:
                report.unverified += 1
                log.debug("xbox re-sign: %s: content signature not found", rel)
            continue
        auth = keys.get(int(parts[1], 16))
        if auth is None:
            report.no_key += 1
            log.debug("xbox re-sign: %s: no key for its title", rel)
            continue
        hit = _find_sig(files, partition1, fi, d, auth, src_hd)
        head = _find_header_sigs(fi, d, auth, src_hd, hit)
        hits.extend(head)
        if hit is None and not head:
            hit = _find_sig_wide(fi, d, auth, src_hd)
        if hit is not None:
            hits.append(hit)
            log.debug("xbox re-sign: %s: %s signature of [%d, %d) at %s+%d", rel,
                      "console" if hit.kind == _NOROAM else "roaming", hit.a, hit.b,
                      files[hit.holder] if hit.holder >= 0 else "itself", hit.off)
        elif not head:
            report.unverified += 1
            log.debug("xbox re-sign: %s: no signature found (%d bytes)", rel, len(d))
    # Narrower spans first, so a signature over another one's place is made
    # after it; a file holding others' signatures signs itself last.
    hits.sort(key=lambda h: h.b - h.a)
    holders = {h.holder for h in hits if h.holder >= 0}
    for last in (False, True):
        for h in hits:
            if (h.holder < 0 and h.file in holders) != last:
                continue
            d = _read(partition1 / files[h.file])
            if d is None or h.b > len(d):
                continue
            sig = _hmac(_ZERO_KEY, d[h.a:h.b])
            if h.kind == _NOROAM:
                sig = _hmac(dst_hd, sig)
            target = files[h.holder] if h.holder >= 0 else files[h.file]
            if _write_at(partition1 / target, h.off, sig):
                report.resigned += 1
    return report


# -- Inputs --


def _toml_files(toml_path: Path) -> Optional[dict[str, Any]]:
    try:
        with toml_path.open("rb") as fh:
            cfg = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        log.info("xbox re-sign: could not read %s: %s", toml_path, exc)
        return None
    files = cfg.get("sys", {}).get("files", {})
    return files if isinstance(files, dict) else {}


def _toml_path(toml_path: Path, files: Mapping[str, Any], key: str) -> Optional[Path]:
    raw = files.get(key)
    if not isinstance(raw, str) or not raw:
        return None
    p = Path(raw).expanduser()
    return p if p.is_absolute() else toml_path.parent / p


def resign_xemu_saves(partition1: Path, rom_path: Path, hdd_dir: Path, toml_path: Path) -> ResignReport:
    """Re-sign the xemu saves just restored into Partition1, for the disc booting.

    Every failure to get a key is a `skipped_reason`, never an exception, and
    leaves the files as they are.

    Args:
        partition1: The E: drive folder holding the moved UDATA and TDATA.
        rom_path: The disc booting: its default.xbe gives the title keys.
        hdd_dir: xbased's hard disk folder, whose eeprom.bin gives the new HD key.
        toml_path: xemu.toml, naming xemu's EEPROM, boot ROM and flash.

    Returns:
        The report.
    """
    try:
        return _resign_xemu_saves(partition1, rom_path, hdd_dir, toml_path)
    except Exception:
        log.error("xbox re-sign failed; the saves are left as they are", exc_info=True)
        files = len(_list_files(partition1))
        return ResignReport(files=files, skipped_reason="re-sign failed, see the broker log")


def _skip(report: ResignReport, reason: str) -> ResignReport:
    report.skipped_reason = reason
    log.warning("xbox re-sign skipped for %d file(s): %s", report.files, reason)
    return report


def _resign_xemu_saves(partition1: Path, rom_path: Path, hdd_dir: Path, toml_path: Path) -> ResignReport:
    report = ResignReport(files=len(_list_files(partition1)))
    if not report.files:
        return report
    try:
        is_chd = rom_path.is_file() and xbox_disc.is_chd(rom_path)
    except OSError:
        is_chd = False
    if is_chd:
        return _skip(report, "the disc is a CHD, so its title keys cannot be read before launch")
    files = _toml_files(toml_path)
    if files is None:
        return _skip(report, f"xemu.toml not found or unreadable at {toml_path}")
    eeprom_path = _toml_path(toml_path, files, "eeprom_path") or toml_path.parent / "eeprom.bin"
    eeprom = _read(eeprom_path, 4096)
    src_hd = eeprom_hd_key(eeprom) if eeprom is not None else None
    if src_hd is None:
        return _skip(report, f"xemu's EEPROM is missing or unreadable at {eeprom_path}")
    mcpx_path = _toml_path(toml_path, files, "bootrom_path")
    flash_path = _toml_path(toml_path, files, "flashrom_path")
    if mcpx_path is None or flash_path is None:
        return _skip(report, "xemu.toml names no bootrom_path or flashrom_path")
    mcpx = _read(mcpx_path, 4096)
    flash = _read(flash_path, _MAX_FLASH)
    if mcpx is None or flash is None:
        return _skip(report, f"xemu's boot ROM or BIOS is missing or unreadable ({mcpx_path}, {flash_path})")
    cert = bios_cert_key(mcpx, flash)
    if cert is None:
        return _skip(report, "no certificate key found in xemu's BIOS for its boot ROM")
    xbe = xbox_disc.read_xbe(rom_path)
    if xbe is None:
        return _skip(report, f"the certificate keys of {rom_path} cannot be read")
    report = resign_tree(partition1, title_keys(cert, xbe), src_hd, native_hd_key(hdd_dir))
    log.info("xbox re-sign: %d file(s), %d signature(s) replaced, %d unverified, %d without a key",
             report.files, report.resigned, report.unverified, report.no_key)
    return report
