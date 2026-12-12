"""The shared original Xbox disc readers: XISO, CHD header, extracted folders and XBE certificates."""

import struct
from pathlib import Path

import pytest

from webstation_broker.emulators import xbox_disc

from .conftest import SECTOR, xiso

_SIG_KEY = bytes(range(0x10, 0x20))
"""A recognisable certificate signature key."""
_ALT_IDS = (0x4D530001, 0x4D530002) + (0,) * 14
"""Two alternate title ids, the rest unused."""
_ALT_KEYS = tuple(bytes([0xA0 + i]) * 16 for i in range(16))
"""Sixteen distinct alternate signature keys."""


def _xbe(title_id: int = 0x4D530064, *, cert_bytes: int = xbox_disc.CERT_KEYS_BYTES) -> bytes:
    """Build a minimal XBE whose certificate carries a title id and a full key set.

    Args:
        title_id: The certificate title id.
        cert_bytes: How much of the certificate fits before the XBE ends.

    Returns:
        The XBE bytes.
    """
    cert_off = 0x200
    xbe = bytearray(cert_off + xbox_disc.CERT_KEYS_BYTES)
    xbe[0:4] = b"XBEH"
    xbe[0x104:0x108] = struct.pack("<I", 0x10000)
    xbe[0x118:0x11C] = struct.pack("<I", 0x10000 + cert_off)
    cert = bytearray(xbox_disc.CERT_KEYS_BYTES)
    cert[0x08:0x0C] = struct.pack("<I", title_id)
    for i, alt in enumerate(_ALT_IDS):
        cert[0x5C + 4 * i:0x60 + 4 * i] = struct.pack("<I", alt)
    cert[0xC0:0xD0] = _SIG_KEY
    for i, key in enumerate(_ALT_KEYS):
        cert[0xD0 + 16 * i:0xE0 + 16 * i] = key
    xbe[cert_off:] = cert
    return bytes(xbe[: cert_off + cert_bytes])


def _xiso_with(path: Path, xbe: bytes, *, partition_at: int = 0) -> Path:
    """Write an XISO whose root holds one default.xbe with the given bytes.

    Args:
        path: Where the image goes.
        xbe: The XBE bytes.
        partition_at: Byte offset of the game partition.

    Returns:
        The image path.
    """
    root_sector, xbe_sector = 33, 34
    sectors = xbe_sector + (len(xbe) + SECTOR - 1) // SECTOR
    image = bytearray(sectors * SECTOR)
    vd = bytearray(SECTOR)
    vd[: len(xbox_disc.XISO_MAGIC)] = xbox_disc.XISO_MAGIC
    vd[20:24] = struct.pack("<I", root_sector)
    vd[24:28] = struct.pack("<I", SECTOR)
    image[32 * SECTOR:33 * SECTOR] = vd
    entry = bytearray(SECTOR)
    entry[4:8] = struct.pack("<I", xbe_sector)
    entry[8:12] = struct.pack("<I", len(xbe))
    entry[13] = len(b"default.xbe")
    entry[14:25] = b"default.xbe"
    image[root_sector * SECTOR:(root_sector + 1) * SECTOR] = entry
    image[xbe_sector * SECTOR:xbe_sector * SECTOR + len(xbe)] = xbe
    with open(path, "wb") as fh:
        fh.seek(partition_at)
        fh.write(image)
    return path


# -- is_xbox_disc --


@pytest.mark.parametrize("partition_at", [0, 0x18300000])
def test_an_xiso_at_either_base_is_an_xbox_disc(tmp_path: Path, partition_at: int) -> None:
    """An XISO is recognised with its game partition at 0 or behind the video partition."""
    assert xbox_disc.is_xbox_disc(xiso(tmp_path / "g.iso", partition_at=partition_at))


def test_a_chd_is_an_xbox_disc_by_its_header(tmp_path: Path) -> None:
    """A CHD is recognised by its header magic alone."""
    chd = tmp_path / "g.chd"
    chd.write_bytes(b"MComprHD" + bytes(120))

    assert xbox_disc.is_xbox_disc(chd)
    assert xbox_disc.is_chd(chd)


def test_a_folder_with_default_xbe_is_an_xbox_disc(tmp_path: Path) -> None:
    """An extracted folder holding default.xbe (any case) with an XBE header is bootable."""
    folder = tmp_path / "Game"
    folder.mkdir()
    (folder / "Default.XBE").write_bytes(_xbe())

    assert xbox_disc.is_xbox_disc(folder)


def test_a_folder_whose_default_xbe_is_not_an_xbe_is_refused(tmp_path: Path) -> None:
    """A default.xbe without the XBEH magic does not make a folder an Xbox game."""
    folder = tmp_path / "Game"
    folder.mkdir()
    (folder / "default.xbe").write_bytes(b"MZ" + bytes(100))

    assert not xbox_disc.is_xbox_disc(folder)


def test_a_folder_without_default_xbe_is_refused(tmp_path: Path) -> None:
    """A folder holding only other files is not an Xbox game."""
    folder = tmp_path / "Game"
    folder.mkdir()
    (folder / "readme.txt").write_text("hi")

    assert not xbox_disc.is_xbox_disc(folder)


def test_a_non_xbox_iso_is_refused(tmp_path: Path) -> None:
    """An ISO 9660 image of another system has no XISO descriptor and is refused."""
    iso = tmp_path / "ps2.iso"
    image = bytearray(40 * SECTOR)
    image[16 * SECTOR + 1:16 * SECTOR + 6] = b"CD001"
    iso.write_bytes(bytes(image))

    assert not xbox_disc.is_xbox_disc(iso)


def test_a_missing_path_is_not_an_xbox_disc(tmp_path: Path) -> None:
    """A path that does not exist is not a disc."""
    assert not xbox_disc.is_xbox_disc(tmp_path / "gone.iso")


def test_an_empty_file_is_not_an_xbox_disc(tmp_path: Path) -> None:
    """A zero-byte file is neither an XISO nor a CHD."""
    empty = tmp_path / "empty.iso"
    empty.write_bytes(b"")

    assert not xbox_disc.is_xbox_disc(empty)


# -- disc_title_id --


def test_the_title_id_is_read_from_an_xiso(tmp_path: Path) -> None:
    """The title id comes off the XBE certificate, uppercase."""
    assert xbox_disc.disc_title_id(xiso(tmp_path / "g.iso", 0x0000ABCD)) == "0000ABCD"


def test_the_title_id_is_read_from_a_folder(tmp_path: Path) -> None:
    """An extracted folder yields the title id of its default.xbe."""
    folder = tmp_path / "Game"
    folder.mkdir()
    (folder / "default.xbe").write_bytes(_xbe(0x4D530017))

    assert xbox_disc.disc_title_id(folder) == "4D530017"


def test_a_chd_yields_no_title_id(tmp_path: Path) -> None:
    """A CHD cannot be decoded with the stdlib, so it gives no title id."""
    chd = tmp_path / "g.chd"
    chd.write_bytes(b"MComprHD" + bytes(0x20000))

    assert xbox_disc.disc_title_id(chd) is None


# -- read_xbe --


@pytest.mark.parametrize("partition_at", [0, 0x18300000])
def test_read_xbe_returns_the_certificate_keys_from_an_xiso(tmp_path: Path, partition_at: int) -> None:
    """The title id, signature key and alternate ids and keys come back as stored."""
    disc = _xiso_with(tmp_path / "g.iso", _xbe(0x4D530064), partition_at=partition_at)

    info = xbox_disc.read_xbe(disc)

    assert info is not None
    assert info.title_id == 0x4D530064
    assert info.title_id_hex == "4D530064"
    assert info.sig_key == _SIG_KEY
    assert info.alt_title_ids == _ALT_IDS
    assert info.alt_sig_keys == _ALT_KEYS


def test_read_xbe_reads_a_folder(tmp_path: Path) -> None:
    """An extracted folder's default.xbe gives the same keys."""
    folder = tmp_path / "Game"
    folder.mkdir()
    (folder / "default.xbe").write_bytes(_xbe(0x4D530017))

    info = xbox_disc.read_xbe(folder)

    assert info is not None
    assert info.title_id == 0x4D530017
    assert info.sig_key == _SIG_KEY


def test_read_xbe_refuses_a_truncated_certificate(tmp_path: Path) -> None:
    """An XBE that ends before the last alternate key gives no keys, but still a title id."""
    xbe = _xbe(cert_bytes=0xC8)
    disc = _xiso_with(tmp_path / "g.iso", xbe)
    folder = tmp_path / "Game"
    folder.mkdir()
    (folder / "default.xbe").write_bytes(xbe)

    assert xbox_disc.read_xbe(disc) is None
    assert xbox_disc.read_xbe(folder) is None
    assert xbox_disc.disc_title_id(disc) == "4D530064"


def test_read_xbe_refuses_a_file_without_an_xbe_header(tmp_path: Path) -> None:
    """A default.xbe that is not an XBE yields nothing."""
    folder = tmp_path / "Game"
    folder.mkdir()
    (folder / "default.xbe").write_bytes(b"nope" + bytes(0x400))

    assert xbox_disc.read_xbe(folder) is None


def test_read_xbe_refuses_a_certificate_before_the_image_base(tmp_path: Path) -> None:
    """A certificate address below the image base is out of bounds, not a negative seek."""
    xbe = bytearray(_xbe())
    xbe[0x118:0x11C] = struct.pack("<I", 0x100)
    folder = tmp_path / "Game"
    folder.mkdir()
    (folder / "default.xbe").write_bytes(bytes(xbe))

    assert xbox_disc.read_xbe(folder) is None


def test_read_xbe_on_a_non_disc_is_none(tmp_path: Path) -> None:
    """Junk and missing files give no keys."""
    junk = tmp_path / "junk.iso"
    junk.write_bytes(bytes(40 * SECTOR))

    assert xbox_disc.read_xbe(junk) is None
    assert xbox_disc.read_xbe(tmp_path / "gone.iso") is None


def test_xemu_still_reads_through_the_shared_module() -> None:
    """The xemu readers are the shared ones, so the two launchers cannot drift apart."""
    from webstation_broker.emulators import xemu

    assert xemu._disc_title_id is xbox_disc.disc_title_id
    assert xemu._xiso_root_dir is xbox_disc.xiso_root_dir
    assert xemu._XISO_MAGIC == xbox_disc.XISO_MAGIC
