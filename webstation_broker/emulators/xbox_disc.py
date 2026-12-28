"""Original Xbox disc readers shared by the xemu and xbased launchers.

Stdlib only, and read only: nothing here writes to a disc or a folder.

- `xiso_root_dir` and `xiso_find_entry` walk an XISO's game partition to its
  root directory table and an entry in it.
- `disc_title_id` reads the title id from the disc's default.xbe certificate,
  formatted the way the dashboard names save directories.
- `read_xbe` reads the certificate fields a save re-sign needs: the title id,
  the certificate signature key, and the alternate title ids and their keys.
- `is_xbox_disc` tells an Xbox disc from anything else before an emulator is
  started on it: an XISO (volume descriptor), a CHD (header magic only, since
  the stdlib cannot decode CHD hunks), or an extracted folder holding a
  `default.xbe` with an XBE header.

Every reader takes the untrusted image's sizes and offsets with bounds checks,
so a corrupt or hostile file yields None rather than a huge read or a loop.
"""

import logging
import os
from pathlib import Path
from typing import IO, NamedTuple, Optional

log = logging.getLogger(__name__)

XISO_SECTOR = 2048
"""Sector size of an XISO, in bytes."""
XISO_MAGIC = b"MICROSOFT*XBOX*MEDIA"
"""The volume descriptor signature at sector 32 of the game partition."""
XISO_MAX_DIR_BYTES = 8 * 1024 * 1024
"""Ceiling on one XISO directory table read, in bytes.

The root table's size is a 32-bit field taken straight from an untrusted disc
image, so a corrupt or hostile ISO can ask for a 4 GiB allocation. A real Xbox
root table is a few kilobytes; megabytes of it is already past anything a disc
carries.
"""
XISO_BASES = (0, 0x18300000)
"""Game-partition offsets to probe.

0 for an extracted XISO, 0x18300000 for a full dump that still carries the
video partition up front.
"""
CHD_MAGIC = b"MComprHD"
"""The eight bytes a CHD (MAME compressed hunks of data) file opens with."""
XBE_MAGIC = b"XBEH"
"""The four bytes an XBE executable opens with."""
XBE_NAME = b"default.xbe"
"""The executable a disc or an extracted folder boots, lowercased."""

_XBE_HEADER_BYTES = 0x11C
"""XBE header bytes read: up to and including the certificate address."""
_XBE_BASE_ADDR = slice(0x104, 0x108)
"""Where the XBE header holds the image base address."""
_XBE_CERT_ADDR = slice(0x118, 0x11C)
"""Where the XBE header holds the certificate's virtual address."""

_CERT_TITLE_ID = slice(0x08, 0x0C)
"""The certificate's title id field."""
_CERT_ALT_TITLE_IDS = 0x5C
"""Offset of the certificate's 16 alternate title ids, 4 bytes each."""
_CERT_SIG_KEY = 0xC0
"""Offset of the certificate's 16-byte signature key."""
_CERT_ALT_SIG_KEYS = 0xD0
"""Offset of the certificate's 16 alternate signature keys, 16 bytes each."""
CERT_KEYS_BYTES = 0x1D0
"""Certificate bytes `read_xbe` needs: everything through the last alternate signature key."""
_ALT_COUNT = 16
"""How many alternate title ids and signature keys a certificate carries."""
_KEY_BYTES = 16
"""Bytes in one signature key."""


class XbeInfo(NamedTuple):
    """The certificate fields of a default.xbe that a save re-sign needs.

    Attributes:
        title_id: The title id, as the certificate stores it.
        sig_key: The certificate signature key, 16 bytes.
        alt_title_ids: The 16 alternate title ids, zero where unused.
        alt_sig_keys: The 16 alternate signature keys, 16 bytes each.
    """

    title_id: int
    sig_key: bytes
    alt_title_ids: tuple[int, ...]
    alt_sig_keys: tuple[bytes, ...]

    @property
    def title_id_hex(self) -> str:
        """The title id as eight uppercase hex digits, the save directory name."""
        return format_title_id(self.title_id)


def format_title_id(title_id: int) -> str:
    """Format a title id the way the Xbox dashboard names a save directory.

    Uppercase because that is how the dashboard names the directory it
    creates, and a directory this code creates has to match.

    Args:
        title_id: The title id as a number.

    Returns:
        Eight uppercase hex digits.
    """
    return f"{title_id:08X}"


def xiso_root_dir(fh: IO[bytes]) -> Optional[tuple[int, int, int]]:
    """Locate the root directory of the disc's game partition.

    Args:
        fh: The disc image, open for binary reading.

    Returns:
        A `(partition base, root dir file offset, root dir size)` tuple, or
        None when no XISO volume descriptor sits at any probed base.
    """
    for base in XISO_BASES:
        fh.seek(base + 32 * XISO_SECTOR)
        vd = fh.read(XISO_SECTOR)
        if len(vd) == XISO_SECTOR and vd[: len(XISO_MAGIC)] == XISO_MAGIC:
            sector = int.from_bytes(vd[20:24], "little")
            size = int.from_bytes(vd[24:28], "little")
            return base, base + sector * XISO_SECTOR, size
    return None


def xiso_find_entry(table: bytes, name: bytes) -> Optional[tuple[int, int]]:
    """Find `name` in one XISO directory table.

    Entries form a binary tree; left/right links are dword offsets into the
    table. The visited set and bounds checks make a corrupt or 0xFF-padded
    table terminate instead of looping.

    Args:
        table: The raw directory table bytes.
        name: The lowercased entry name to find.

    Returns:
        A `(start sector, file size)` tuple, or None when the entry is absent.
    """
    stack = [0]
    seen: set[int] = set()
    while stack:
        off = stack.pop() * 4
        if off in seen or off + 14 > len(table):
            continue
        seen.add(off)
        left = int.from_bytes(table[off:off + 2], "little")
        right = int.from_bytes(table[off + 2:off + 4], "little")
        name_len = table[off + 13]
        entry_name = table[off + 14:off + 14 + name_len]
        if 0 < name_len <= 42 and len(entry_name) == name_len:
            if entry_name.lower() == name:
                start = int.from_bytes(table[off + 4:off + 8], "little")
                size = int.from_bytes(table[off + 8:off + 12], "little")
                return start, size
            for branch in (left, right):
                if branch not in (0, 0xFFFF):
                    stack.append(branch)
    return None


def _xiso_xbe_span(fh: IO[bytes], rom_path: Path) -> Optional[tuple[int, int]]:
    """Locate default.xbe inside an open XISO.

    Args:
        fh: The disc image, open for binary reading.
        rom_path: The image's path, for log lines.

    Returns:
        A `(file offset, size)` pair for default.xbe, or None (logged) when the
        disc has no volume descriptor, an absurd root table, or no default.xbe.
    """
    root = xiso_root_dir(fh)
    if root is None:
        log.warning("%s: no XISO volume descriptor found", rom_path)
        return None
    base, dir_off, dir_size = root
    if not 0 < dir_size <= XISO_MAX_DIR_BYTES:
        log.warning("%s: root directory table claims %d bytes; not reading it",
                    rom_path, dir_size)
        return None
    fh.seek(dir_off)
    entry = xiso_find_entry(fh.read(dir_size), XBE_NAME)
    if entry is None:
        log.warning("%s: no default.xbe in the disc root", rom_path)
        return None
    xbe_sector, xbe_size = entry
    return base + xbe_sector * XISO_SECTOR, xbe_size


def _read_certificate(
    fh: IO[bytes], xbe_off: int, xbe_size: int, length: int, rom_path: Path
) -> Optional[bytes]:
    """Read the first `length` bytes of an XBE's certificate.

    Args:
        fh: The file holding the XBE, open for binary reading.
        xbe_off: Where the XBE starts in that file.
        xbe_size: The XBE's size, which the certificate must fit inside.
        length: How many certificate bytes to read.
        rom_path: The disc or folder, for log lines.

    Returns:
        The certificate bytes, or None (logged) when the XBE header is missing
        or the certificate does not fit inside the XBE.
    """
    fh.seek(xbe_off)
    header = fh.read(_XBE_HEADER_BYTES)
    if len(header) < _XBE_HEADER_BYTES or header[:4] != XBE_MAGIC:
        log.warning("%s: default.xbe has no XBE header", rom_path)
        return None
    base_addr = int.from_bytes(header[_XBE_BASE_ADDR], "little")
    cert_addr = int.from_bytes(header[_XBE_CERT_ADDR], "little")
    cert_off = cert_addr - base_addr
    if cert_off < 0 or cert_off + length > xbe_size:
        log.warning("%s: XBE certificate out of bounds", rom_path)
        return None
    fh.seek(xbe_off + cert_off)
    cert = fh.read(length)
    if len(cert) < length:
        return None
    return cert


def find_folder_xbe(folder: Path) -> Optional[Path]:
    """The `default.xbe` directly inside `folder`, matched whatever its case.

    Args:
        folder: An extracted game folder.

    Returns:
        The file's path, or None when the folder holds no such regular file
        or cannot be listed.
    """
    try:
        for entry in folder.iterdir():
            if entry.name.lower().encode() == XBE_NAME and entry.is_file():
                return entry
    except OSError as exc:
        log.debug("could not list %s for a default.xbe: %s", folder, exc)
    return None


def _certificate(rom_path: Path, length: int) -> Optional[bytes]:
    """Read `length` certificate bytes from the default.xbe of a disc or folder.

    Args:
        rom_path: An XISO, or an extracted folder holding default.xbe.
        length: How many certificate bytes to read.

    Returns:
        The certificate bytes, or None (logged) when they cannot be read.
    """
    try:
        if rom_path.is_dir():
            xbe = find_folder_xbe(rom_path)
            if xbe is None:
                log.warning("%s: no default.xbe in the folder", rom_path)
                return None
            with xbe.open("rb") as fh:
                return _read_certificate(fh, 0, os.fstat(fh.fileno()).st_size, length, rom_path)
        with rom_path.open("rb") as fh:
            span = _xiso_xbe_span(fh, rom_path)
            if span is None:
                return None
            return _read_certificate(fh, span[0], span[1], length, rom_path)
    except OSError as exc:
        log.warning("could not read %s for a title id: %s", rom_path, exc)
        return None


def disc_title_id(rom_path: Path) -> Optional[str]:
    """Title id from the default.xbe certificate of a disc or extracted folder.

    Formatted the way the Xbox names save dirs (`E:/UDATA/<id>`): eight
    uppercase hex digits.

    Args:
        rom_path: The XISO, or an extracted game folder, to read.

    Returns:
        The title id, or None when the disc, its default.xbe or the XBE
        certificate cannot be read. A CHD always yields None: its hunks are
        compressed with codecs the stdlib does not have.
    """
    cert = _certificate(rom_path, _CERT_TITLE_ID.stop)
    if cert is None:
        return None
    return format_title_id(int.from_bytes(cert[_CERT_TITLE_ID], "little"))


def read_xbe(rom_path: Path) -> Optional[XbeInfo]:
    """Read the certificate keys of a disc's or folder's default.xbe.

    Args:
        rom_path: The XISO, or an extracted game folder, to read.

    Returns:
        The title id, signature key and alternate ids and keys, or None when
        the certificate cannot be read in full (a truncated XBE, an XBE whose
        certificate runs past its end, a CHD, or not an Xbox disc at all).
    """
    cert = _certificate(rom_path, CERT_KEYS_BYTES)
    if cert is None:
        return None
    alt_ids = tuple(
        int.from_bytes(cert[_CERT_ALT_TITLE_IDS + 4 * i:_CERT_ALT_TITLE_IDS + 4 * i + 4], "little")
        for i in range(_ALT_COUNT)
    )
    alt_keys = tuple(
        bytes(cert[_CERT_ALT_SIG_KEYS + _KEY_BYTES * i:_CERT_ALT_SIG_KEYS + _KEY_BYTES * (i + 1)])
        for i in range(_ALT_COUNT)
    )
    return XbeInfo(
        title_id=int.from_bytes(cert[_CERT_TITLE_ID], "little"),
        sig_key=bytes(cert[_CERT_SIG_KEY:_CERT_SIG_KEY + _KEY_BYTES]),
        alt_title_ids=alt_ids,
        alt_sig_keys=alt_keys,
    )


def is_chd(path: Path) -> bool:
    """Whether a file opens with the CHD header magic.

    Args:
        path: The file to check.

    Returns:
        True for a CHD, False for anything else or an unreadable file.
    """
    try:
        with path.open("rb") as fh:
            return fh.read(len(CHD_MAGIC)) == CHD_MAGIC
    except OSError as exc:
        log.debug("could not read %s for a CHD header: %s", path, exc)
        return False


def is_xiso(path: Path) -> bool:
    """Whether a file carries an XISO volume descriptor at either partition base.

    Args:
        path: The file to check.

    Returns:
        True for an XISO, False for anything else or an unreadable file.
    """
    try:
        with path.open("rb") as fh:
            return xiso_root_dir(fh) is not None
    except OSError as exc:
        log.debug("could not read %s for an XISO volume descriptor: %s", path, exc)
        return False


def is_xbox_folder(path: Path) -> bool:
    """Whether a folder holds a `default.xbe` that opens with the XBE magic.

    Args:
        path: The folder to check.

    Returns:
        True for an extracted Xbox game folder.
    """
    xbe = find_folder_xbe(path)
    if xbe is None:
        return False
    try:
        with xbe.open("rb") as fh:
            return fh.read(len(XBE_MAGIC)) == XBE_MAGIC
    except OSError as exc:
        log.debug("could not read %s for an XBE header: %s", xbe, exc)
        return False


def is_xbox_disc(path: Path) -> bool:
    """Whether `path` is something an Xbox emulator can boot.

    For a CHD only the header is checked: its hunks cannot be decoded with
    the stdlib, so whether the CHD holds an Xbox disc rather than some other
    system's is unknown until the emulator opens it.

    Args:
        path: A disc image file or an extracted game folder.

    Returns:
        True for an XISO, a CHD, or a folder holding default.xbe; False for
        anything else, including a path that cannot be read.
    """
    try:
        if path.is_dir():
            return is_xbox_folder(path)
        if not path.is_file():
            return False
    except OSError as exc:
        log.debug("could not stat %s: %s", path, exc)
        return False
    return is_xiso(path) or is_chd(path)
