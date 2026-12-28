"""Re-signing xemu's Xbox saves for xbased, against synthetic keys only.

No real BIOS, boot ROM, EEPROM or save is used: the EEPROM key table is
swapped for one built from a made-up key, and the EEPROM, 2BL and saves are
built from it here.
"""

import hashlib
import hmac
import logging
import os
import struct
import time
import zipfile
from pathlib import Path
from typing import Optional

import pytest
from fastapi.testclient import TestClient

from webstation_broker.emulators import xbased, xbox_disc, xbox_resign, xemu

from .conftest import PREFIX, xiso

_EEPROM_KEY = bytes(range(0x40, 0x50))
"""The synthetic EEPROM key the test key table is built from."""
_CERT_KEY = bytes(range(0x60, 0x70))
"""The synthetic BIOS certificate key hidden in the synthetic 2BL."""
_MCPX_KEY = bytes(range(0x80, 0x90))
"""The synthetic boot ROM RC4 key, at 0x1A5 in the synthetic MCPX."""
_XEMU_HD = bytes(range(0xA0, 0xB0))
"""xemu's synthetic console HD key, sealed into its synthetic EEPROM."""
_XBASED_HD = bytes(range(0xC0, 0xD0))
"""xbased's synthetic console HD key."""
_SIG_KEY = bytes(range(0x10, 0x20))
"""The disc's synthetic XBE signature key."""
_ALT_ID = 0x4D5300AA
"""An alternate title id the disc carries a key for."""
_ALT_KEY = bytes([0x33]) * 16
"""That alternate title's synthetic signature key."""
_TID = 0x4D530064
_TITLE = "4d530064"


def _midstate(key: bytes, pad: int) -> tuple[int, ...]:
    block = bytes(b ^ pad for b in key.ljust(64, b"\0"))
    return xbox_resign.sha1_compress(xbox_resign._SHA1_IV, block)


def _mac(key: bytes, data: bytes) -> bytes:
    return hmac.new(key, data, hashlib.sha1).digest()


@pytest.fixture(autouse=True)
def test_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """Swap the EEPROM key table for one row made from `_EEPROM_KEY`.

    Args:
        monkeypatch: Pytest's attribute patcher.
    """
    row = (_midstate(_EEPROM_KEY, 0x36), _midstate(_EEPROM_KEY, 0x5C))
    monkeypatch.setattr(xbox_resign, "EEPROM_KEYS", (row,))


def _eeprom(hd_key: bytes, key: bytes = _EEPROM_KEY) -> bytes:
    """Seal an HD key into a 256-byte EEPROM image the way the kernel does.

    Args:
        hd_key: The HD key.
        key: The EEPROM key to seal it under.

    Returns:
        The image.
    """
    plain = bytes(range(8)) + hd_key + b"\x01\x00\x00\x00"
    digest = _mac(key, plain)
    enc = xbox_resign.rc4(_mac(key, digest), plain)
    return (digest + enc).ljust(256, b"\xEE")


def _bios(at: int = 0x1234) -> tuple[bytes, bytes]:
    """A synthetic MCPX and flash whose 2BL holds the EEPROM key then the cert key.

    Args:
        at: Where in the 2BL the EEPROM key sits.

    Returns:
        (mcpx, flash).
    """
    mcpx = bytearray(b"\x5A" * 512)
    mcpx[0x1A5:0x1B5] = _MCPX_KEY
    bl = bytearray((i * 7 + 3) & 0xFF for i in range(0x6000))
    bl[at:at + 16] = _EEPROM_KEY
    bl[at + 16:at + 32] = _CERT_KEY
    flash = bytearray(b"\xFF" * 0x40000)
    start = len(flash) - 0x200 - 0x6000
    flash[start:start + 0x6000] = xbox_resign.rc4(_MCPX_KEY, bytes(bl))
    return bytes(mcpx), bytes(flash)


def _auth(sig_key: bytes = _SIG_KEY) -> bytes:
    return _mac(_CERT_KEY, sig_key)[:16]


def _roam(data: bytes, auth: Optional[bytes] = None) -> bytes:
    return _mac(_auth() if auth is None else auth, data)


def _console(data: bytes, auth: Optional[bytes] = None, hd: bytes = _XEMU_HD) -> bytes:
    return _mac(hd, _roam(data, auth))


def _new_roam(data: bytes) -> bytes:
    return _mac(bytes(16), data)


def _new_console(data: bytes) -> bytes:
    return _mac(_XBASED_HD, _new_roam(data))


def _body(n: int, seed: int = 1) -> bytes:
    return bytes((i * 31 + seed) & 0xFF for i in range(n))


def _put(root: Path, rel: str, data: bytes) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _resign(p1: Path, keys: Optional[dict[int, bytes]] = None) -> xbox_resign.ResignReport:
    return xbox_resign.resign_tree(p1, {_TID: _auth()} if keys is None else keys, _XEMU_HD, _XBASED_HD)


# -- SHA-1 midstate and RC4 --


@pytest.mark.parametrize("size", [0, 1, 55, 56, 63, 64, 65, 128, 1000])
def test_sha1_equals_hashlib(size: int) -> None:
    """From the IV, the pure-Python SHA-1 matches hashlib at every padding boundary."""
    data = _body(size)
    h = xbox_resign.Sha1()
    h.update(data[:size // 3])
    h.update(data[size // 3:])

    assert h.digest() == hashlib.sha1(data).digest()


def test_sha1_from_a_midstate_equals_hashlib_on_full_blocks() -> None:
    """Resuming from the midstate after whole blocks gives hashlib's digest of the whole message."""
    head, tail = _body(128), _body(77, 9)
    state = xbox_resign._SHA1_IV
    for off in range(0, 128, 64):
        state = xbox_resign.sha1_compress(state, head[off:off + 64])
    h = xbox_resign.Sha1(state, 128)
    h.update(tail)

    assert h.digest() == hashlib.sha1(head + tail).digest()


def test_hmac_from_the_key_tables_midstates_equals_hmac() -> None:
    """The midstate HMAC equals the stdlib HMAC under the key the midstates came from."""
    assert xbox_resign._hmac_mid(0, b"some data") == _mac(_EEPROM_KEY, b"some data")


@pytest.mark.parametrize(
    ("key", "plain", "cipher"),
    [
        (b"Key", b"Plaintext", "bbf316e8d940af0ad3"),
        (b"Wiki", b"pedia", "1021bf0420"),
        (b"Secret", b"Attack at dawn", "45a01f645fc35b383552544b9bf5"),
    ],
)
def test_rc4_vectors(key: bytes, plain: bytes, cipher: str) -> None:
    """RC4 matches the published test vectors both ways."""
    assert xbox_resign.rc4(key, plain).hex() == cipher
    assert xbox_resign.rc4(key, bytes.fromhex(cipher)) == plain


def test_the_shipped_key_table_holds_the_four_kernel_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real table is four rows of two five-word midstates (values from xemu_import.c)."""
    monkeypatch.undo()
    assert len(xbox_resign.EEPROM_KEYS) == 4
    assert all(len(row) == 2 and all(len(m) == 5 for m in row) for row in xbox_resign.EEPROM_KEYS)
    assert xbox_resign.EEPROM_KEYS[0][0][0] == 0x72127625


# -- Keys --


def test_the_eeprom_hd_key_round_trips() -> None:
    """An HD key sealed under the table's key comes back out."""
    assert xbox_resign.eeprom_hd_key(_eeprom(_XEMU_HD)) == _XEMU_HD


def test_an_eeprom_under_another_key_or_too_short_gives_no_key() -> None:
    """A section that verifies under no table key, or a truncated image, is None."""
    assert xbox_resign.eeprom_hd_key(_eeprom(_XEMU_HD, key=b"\x01" * 16)) is None
    assert xbox_resign.eeprom_hd_key(_eeprom(_XEMU_HD)[:0x2F]) is None


@pytest.mark.parametrize("at", [0, 0x1234, 0x6000 - 48])
def test_the_bios_cert_key_is_found_after_the_eeprom_key(at: int) -> None:
    """The cert key is the 16 bytes after the EEPROM key in the decrypted 2BL, at either edge."""
    mcpx, flash = _bios(at)

    assert xbox_resign.bios_cert_key(mcpx, flash) == _CERT_KEY


def test_a_bigger_flash_takes_the_2bl_below_its_last_512_bytes() -> None:
    """A 1 MiB flash is read at its own end, not at 256 KiB."""
    mcpx, flash = _bios()

    assert xbox_resign.bios_cert_key(mcpx, b"\xFF" * (0x100000 - len(flash)) + flash) == _CERT_KEY


def test_a_bios_without_the_key_or_of_the_wrong_size_gives_none() -> None:
    """The wrong boot ROM key, a short MCPX or a short flash yield no cert key."""
    mcpx, flash = _bios()
    wrong = bytearray(mcpx)
    wrong[0x1A5] ^= 1

    assert xbox_resign.bios_cert_key(bytes(wrong), flash) is None
    assert xbox_resign.bios_cert_key(mcpx[:511], flash) is None
    assert xbox_resign.bios_cert_key(mcpx, flash[:0x3FFFF]) is None


def test_the_title_auth_key_is_the_cert_hmac_of_the_signature_key() -> None:
    """The auth key is HMAC-SHA1(cert key, XBE signature key)[0:16]."""
    assert xbox_resign.title_auth_key(_CERT_KEY, _SIG_KEY) == _mac(_CERT_KEY, _SIG_KEY)[:16]


def test_title_keys_add_alternates_but_the_own_title_wins() -> None:
    """Alternate ids get their keys, and the disc's own id keeps its own even when an alternate names it."""
    alt_ids = (_ALT_ID, _TID) + (0,) * 14
    alt_keys = (_ALT_KEY, b"\x44" * 16) + (b"\x55" * 16,) * 14
    xbe = xbox_disc.XbeInfo(_TID, _SIG_KEY, alt_ids, alt_keys)

    keys = xbox_resign.title_keys(_CERT_KEY, xbe)

    assert keys == {_TID: _auth(), _ALT_ID: _auth(_ALT_KEY)}


def test_native_hd_key_reads_the_eeprom_or_falls_back(tmp_path: Path) -> None:
    """A sealed EEPROM gives its key, a clear one bytes 0x36-0x45, none xbased's first-run key."""
    assert xbox_resign.native_hd_key(tmp_path) == xbox_resign.NATIVE_DEFAULT_HD_KEY
    assert xbox_resign.NATIVE_DEFAULT_HD_KEY == bytes.fromhex("303030303030303030310050f2000001")
    (tmp_path / "eeprom.bin").write_bytes(_eeprom(_XBASED_HD))
    assert xbox_resign.native_hd_key(tmp_path) == _XBASED_HD
    clear = _body(256)
    (tmp_path / "eeprom.bin").write_bytes(clear)
    assert xbox_resign.native_hd_key(tmp_path) == clear[0x36:0x46]
    (tmp_path / "eeprom.bin").write_bytes(clear[:0x45])
    assert xbox_resign.native_hd_key(tmp_path) == xbox_resign.NATIVE_DEFAULT_HD_KEY


# -- Signature placements --


def test_a_roamable_signature_at_the_end_is_replaced(tmp_path: Path) -> None:
    """[0, n-20) signed at n-20 under the title key becomes xbased's zero-key signature."""
    data = _body(200)
    f = _put(tmp_path, f"UDATA/{_TITLE}/000000000001/save.dat", data + _roam(data))

    report = _resign(tmp_path)

    assert f.read_bytes() == data + _new_roam(data)
    assert (report.files, report.resigned, report.unverified, report.no_key) == (1, 1, 0, 0)


def test_a_console_signature_at_the_start_is_replaced(tmp_path: Path) -> None:
    """[20, n) signed at 0, console-locked, becomes HMAC(xbased HD, zero-key roamable)."""
    data = _body(150)
    f = _put(tmp_path, f"UDATA/{_TITLE}/000000000001/save.dat", _console(data) + data)

    assert _resign(tmp_path).resigned == 1
    assert f.read_bytes() == _new_console(data) + data


def test_a_signature_at_offset_four_is_replaced(tmp_path: Path) -> None:
    """A 4-byte magic, then the signature over [24, n)."""
    data = _body(96)
    f = _put(tmp_path, f"UDATA/{_TITLE}/000000000001/save.dat", b"MAGC" + _roam(data) + data)

    assert _resign(tmp_path).resigned == 1
    assert f.read_bytes() == b"MAGC" + _new_roam(data) + data


@pytest.mark.parametrize("pad", [b"\x00", b"\x20"])
def test_a_signature_before_padding_is_replaced(tmp_path: Path, pad: bytes) -> None:
    """Zero or space padding after the signature is skipped when finding the end."""
    data = _body(120, 5) + b"\x01"
    f = _put(tmp_path, f"UDATA/{_TITLE}/000000000001/save.dat", data + _roam(data) + pad * 64)

    assert _resign(tmp_path).resigned == 1
    assert f.read_bytes() == data + _new_roam(data) + pad * 64


def test_a_signature_in_a_sig_file_beside_it_is_replaced(tmp_path: Path) -> None:
    """A whole-file signature kept in a small file in the same folder."""
    data = _body(300)
    folder = f"UDATA/{_TITLE}/000000000001"
    _put(tmp_path, f"{folder}/save.dat", data)
    sig = _put(tmp_path, f"{folder}/save.sig", b"HEAD" + _console(data) + b"TAIL")

    assert _resign(tmp_path).resigned == 1
    assert sig.read_bytes() == b"HEAD" + _new_console(data) + b"TAIL"
    assert (tmp_path / folder / "save.dat").read_bytes() == data


def test_a_sig_file_in_another_folder_is_not_used(tmp_path: Path) -> None:
    """Only a file in the same folder can hold another file's signature."""
    data = _body(300)
    _put(tmp_path, f"UDATA/{_TITLE}/000000000001/save.dat", data)
    other = _put(tmp_path, f"UDATA/{_TITLE}/000000000002/save.sig", _roam(data))

    report = _resign(tmp_path)

    assert report.resigned == 0 and report.unverified == 1
    assert other.read_bytes() == _roam(data)


def test_a_holder_that_signs_itself_is_signed_after_what_it_holds(tmp_path: Path) -> None:
    """A file holding another's signature and its own re-signs itself over the new one."""
    data = _body(300)
    folder = f"UDATA/{_TITLE}/000000000001"
    _put(tmp_path, f"{folder}/save.dat", data)
    head = _roam(data) + _body(24, 3)
    holder = _put(tmp_path, f"{folder}/sig.bin", head + _roam(head))

    assert _resign(tmp_path).resigned == 2
    new_head = _new_roam(data) + _body(24, 3)
    assert holder.read_bytes() == new_head + _new_roam(new_head)


def test_a_header_signature_is_replaced_before_the_whole_file_one(tmp_path: Path) -> None:
    """Conker: [0, 12) signed at 12, then the whole file, that signature in it, at the end."""
    head = _body(12, 7)
    rest = _body(100, 8)
    first = head + _roam(head) + rest
    f = _put(tmp_path, f"UDATA/{_TITLE}/000000000001/save.dat", first + _console(first))

    assert _resign(tmp_path).resigned == 2
    new_first = head + _new_roam(head) + rest
    assert f.read_bytes() == new_first + _new_console(new_first)


def test_the_wide_scan_finds_a_signature_deeper_in(tmp_path: Path) -> None:
    """A signature at 40 over [60, n), out of `find_sig`'s places, is found by the wide scan."""
    data = _body(400)
    lead = _body(40, 2)
    f = _put(tmp_path, f"UDATA/{_TITLE}/000000000001/save.dat", lead + _roam(data) + data)

    assert _resign(tmp_path).resigned == 1
    assert f.read_bytes() == lead + _new_roam(data) + data


def _content_meta(hd: bytes) -> bytes:
    """A ContentMeta.xbx whose header [0x14, 0x40) is signed at 0 under `hd`.

    Args:
        hd: The console HD key.

    Returns:
        The file.
    """
    body = bytearray(0x60)
    body[0x18:0x1C] = struct.pack("<I", 0x40)
    body[0x24:0x28] = struct.pack("<I", _TID)
    body[0x28:0x60] = _body(0x38)
    body[0:20] = _mac(_mac(hd, bytes(body[0x24:0x28])), bytes(body[0x14:0x40]))
    return bytes(body)


def test_content_meta_is_re_signed_for_the_new_console(tmp_path: Path) -> None:
    """ContentMeta.xbx's header signature moves from xemu's HD key to xbased's."""
    f = _put(tmp_path, f"TDATA/{_TITLE}/$c/0001/ContentMeta.xbx", _content_meta(_XEMU_HD))

    assert _resign(tmp_path).resigned == 1
    assert f.read_bytes() == _content_meta(_XBASED_HD)


def test_content_meta_under_another_console_is_left_and_counted(tmp_path: Path) -> None:
    """A ContentMeta.xbx that does not verify under xemu's HD key stays as it is."""
    original = _content_meta(b"\x09" * 16)
    f = _put(tmp_path, f"TDATA/{_TITLE}/$c/0001/ContentMeta.xbx", original)

    report = _resign(tmp_path)

    assert (report.resigned, report.unverified) == (0, 1)
    assert f.read_bytes() == original


def test_a_file_under_another_key_is_left_unchanged_and_counted(tmp_path: Path) -> None:
    """A signature that verifies under no xemu key (another console's, or none) is not touched."""
    data = _body(200)
    foreign = data + _console(data, hd=b"\x09" * 16)
    f = _put(tmp_path, f"UDATA/{_TITLE}/000000000001/save.dat", foreign)

    report = _resign(tmp_path)

    assert (report.files, report.resigned, report.unverified) == (1, 0, 1)
    assert f.read_bytes() == foreign


def test_meta_files_and_titles_without_a_key_are_left(tmp_path: Path) -> None:
    """Dashboard metadata is never signed; a title the disc has no key for is counted, not touched."""
    meta = _put(tmp_path, f"UDATA/{_TITLE}/TitleMeta.xbx", _body(64))
    data = _body(100)
    other = _put(tmp_path, "UDATA/4d5300ff/000000000001/save.dat", data + _roam(data))

    report = _resign(tmp_path)

    assert (report.files, report.resigned, report.unverified, report.no_key) == (2, 0, 0, 1)
    assert meta.read_bytes() == _body(64)
    assert other.read_bytes() == data + _roam(data)


def test_an_alternate_titles_save_is_re_signed_with_its_key(tmp_path: Path) -> None:
    """A save under an alternate title id verifies under that title's own key."""
    data = _body(100)
    f = _put(tmp_path, "UDATA/4d5300aa/000000000001/save.dat", data + _roam(data, _auth(_ALT_KEY)))

    assert _resign(tmp_path, {_TID: _auth(), _ALT_ID: _auth(_ALT_KEY)}).resigned == 1
    assert f.read_bytes() == data + _new_roam(data)


def test_re_signing_keeps_file_times(tmp_path: Path) -> None:
    """The write keeps the mtime, as the C's write_at does."""
    data = _body(200)
    f = _put(tmp_path, f"UDATA/{_TITLE}/000000000001/save.dat", data + _roam(data))
    old = time.time() - 3600
    os.utime(f, (old, old))

    _resign(tmp_path)

    assert abs(f.stat().st_mtime - old) < 1


def _tree(p1: Path) -> dict[str, bytes]:
    return {p.relative_to(p1).as_posix(): p.read_bytes() for p in sorted(p1.rglob("*")) if p.is_file()}


def test_a_second_run_changes_nothing(tmp_path: Path) -> None:
    """Every placement re-signed once; running again finds nothing of xemu's and writes nothing."""
    folder = f"UDATA/{_TITLE}/000000000001"
    data = _body(200)
    _put(tmp_path, f"{folder}/end.dat", data + _roam(data))
    _put(tmp_path, f"{folder}/start.dat", _console(data) + data)
    _put(tmp_path, f"UDATA/{_TITLE}/000000000002/save.dat", data)
    _put(tmp_path, f"UDATA/{_TITLE}/000000000002/save.sig", _roam(data))
    _put(tmp_path, f"TDATA/{_TITLE}/$c/0001/ContentMeta.xbx", _content_meta(_XEMU_HD))
    first = _resign(tmp_path)
    once = _tree(tmp_path)

    second = _resign(tmp_path)

    assert first.resigned == 4
    assert second.resigned == 0
    assert _tree(tmp_path) == once


# -- Inputs: xemu.toml, EEPROM, BIOS, disc --


def _folder_disc(path: Path) -> Path:
    """An extracted game folder whose default.xbe carries the synthetic keys.

    Args:
        path: The folder.

    Returns:
        The folder.
    """
    cert_off = 0x200
    xbe = bytearray(cert_off + xbox_disc.CERT_KEYS_BYTES)
    xbe[0:4] = b"XBEH"
    xbe[0x104:0x108] = struct.pack("<I", 0x10000)
    xbe[0x118:0x11C] = struct.pack("<I", 0x10000 + cert_off)
    xbe[cert_off + 0x08:cert_off + 0x0C] = struct.pack("<I", _TID)
    xbe[cert_off + 0x5C:cert_off + 0x60] = struct.pack("<I", _ALT_ID)
    xbe[cert_off + 0xC0:cert_off + 0xD0] = _SIG_KEY
    xbe[cert_off + 0xD0:cert_off + 0xE0] = _ALT_KEY
    path.mkdir(parents=True, exist_ok=True)
    (path / "default.xbe").write_bytes(bytes(xbe))
    return path


def _xemu_files(root: Path, *, eeprom: bool = True, bios: bool = True, eeprom_key: bool = False) -> Path:
    """Write xemu.toml and the synthetic files it names.

    Args:
        root: The xemu config folder.
        eeprom: Whether to write the EEPROM (at the default place beside xemu.toml).
        bios: Whether to name and write the boot ROM and flash.
        eeprom_key: Whether to name the EEPROM through `eeprom_path`.

    Returns:
        The xemu.toml path.
    """
    root.mkdir(parents=True, exist_ok=True)
    lines = ["[sys.files]", f"hdd_path = '{root / 'xbox_hdd.qcow2'}'"]
    eeprom_path = root / ("custom.bin" if eeprom_key else "eeprom.bin")
    if eeprom_key:
        lines.append(f"eeprom_path = '{eeprom_path}'")
    if eeprom:
        eeprom_path.write_bytes(_eeprom(_XEMU_HD))
    if bios:
        mcpx, flash = _bios()
        (root / "mcpx.bin").write_bytes(mcpx)
        (root / "bios.bin").write_bytes(flash)
        lines += ["bootrom_path = 'mcpx.bin'", f"flashrom_path = \"{root / 'bios.bin'}\""]
    toml = root / "xemu.toml"
    toml.write_text("\n".join(lines) + "\n")
    return toml


def _xemu_save(p1: Path) -> tuple[Path, bytes]:
    data = _body(200)
    return _put(p1, f"UDATA/{_TITLE}/000000000001/save.dat", data + _console(data)), data


@pytest.mark.parametrize("eeprom_key", [False, True], ids=["default-eeprom", "eeprom_path"])
def test_resign_xemu_saves_reads_every_key_from_xemus_files(tmp_path: Path, eeprom_key: bool) -> None:
    """xemu.toml's files give xemu's keys, the disc the title key and hdd/eeprom.bin xbased's HD key."""
    toml = _xemu_files(tmp_path / "xemu", eeprom_key=eeprom_key)
    hdd = tmp_path / "hdd"
    _put(hdd, "eeprom.bin", _eeprom(_XBASED_HD))
    f, data = _xemu_save(hdd / "Partition1")

    report = xbox_resign.resign_xemu_saves(hdd / "Partition1", _folder_disc(tmp_path / "Game"), hdd, toml)

    assert report.as_dict() == {
        "files": 1, "resigned": 1, "unverified": 0, "no_key": 0, "skipped_reason": None
    }
    assert f.read_bytes() == data + _new_console(data)


def test_with_no_xbased_eeprom_the_first_run_key_is_the_target(tmp_path: Path) -> None:
    """Before xbased has made its EEPROM, console signatures take its fixed first-run HD key."""
    toml = _xemu_files(tmp_path / "xemu")
    hdd = tmp_path / "hdd"
    f, data = _xemu_save(hdd / "Partition1")

    xbox_resign.resign_xemu_saves(hdd / "Partition1", _folder_disc(tmp_path / "Game"), hdd, toml)

    assert f.read_bytes() == data + _mac(xbox_resign.NATIVE_DEFAULT_HD_KEY, _new_roam(data))


def _skipped(tmp_path: Path, toml: Path, disc: Optional[Path] = None) -> str:
    hdd = tmp_path / "hdd"
    f, data = _xemu_save(hdd / "Partition1")
    before = f.read_bytes()
    disc = disc or _folder_disc(tmp_path / "Game")
    report = xbox_resign.resign_xemu_saves(hdd / "Partition1", disc, hdd, toml)
    assert f.read_bytes() == before
    assert report.files == 1 and report.resigned == 0
    assert report.skipped_reason is not None
    return report.skipped_reason


def test_a_missing_xemu_toml_skips_with_a_reason(tmp_path: Path) -> None:
    """No xemu.toml: nothing changes, and the reason names it."""
    assert "xemu.toml" in _skipped(tmp_path, tmp_path / "nope.toml"
)

def test_a_missing_xemu_eeprom_skips_with_a_reason(tmp_path: Path) -> None:
    """No EEPROM beside xemu.toml: nothing changes."""
    assert "EEPROM" in _skipped(tmp_path, _xemu_files(tmp_path / "xemu", eeprom=False)
)

def test_a_missing_bios_skips_with_a_reason(tmp_path: Path) -> None:
    """No boot ROM or flash named: nothing changes."""
    assert "bootrom_path" in _skipped(tmp_path, _xemu_files(tmp_path / "xemu", bios=False)
)

def test_a_bios_named_but_gone_skips_with_a_reason(tmp_path: Path) -> None:
    """The flash xemu.toml names is not there: nothing changes."""
    toml = _xemu_files(tmp_path / "xemu")
    (tmp_path / "xemu/bios.bin").unlink()

    assert "BIOS" in _skipped(tmp_path, toml
)

def test_a_chd_disc_skips_with_a_reason(tmp_path: Path) -> None:
    """A CHD's XBE cannot be read before launch, so there are no title keys."""
    chd = tmp_path / "Game.chd"
    chd.write_bytes(b"MComprHD" + bytes(120))

    assert "CHD" in _skipped(tmp_path, _xemu_files(tmp_path / "xemu"), chd
)

def test_a_disc_without_its_keys_skips_with_a_reason(tmp_path: Path) -> None:
    """An XBE whose certificate stops short of the keys gives no title key."""
    disc = xiso(tmp_path / "Game.iso")

    assert "certificate keys" in _skipped(tmp_path, _xemu_files(tmp_path / "xemu"), disc
)

def test_an_unexpected_error_is_a_reason_not_an_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bug in the re-sign never fails the launch."""

    def boom(*args: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(xbox_resign, "resign_tree", boom)

    assert "failed" in _skipped(tmp_path, _xemu_files(tmp_path / "xemu")
)

def test_no_files_is_not_a_skip(tmp_path: Path) -> None:
    """An xemu archive with nothing under UDATA or TDATA reports zero files and no reason."""
    report = xbox_resign.resign_xemu_saves(tmp_path / "p1", tmp_path / "Game", tmp_path, tmp_path / "x.toml")

    assert report.as_dict() == {
        "files": 0, "resigned": 0, "unverified": 0, "no_key": 0, "skipped_reason": None
    }


def test_keys_never_reach_the_log_or_the_report(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """No key, in hex or raw, shows up in a log line or in the report."""
    caplog.set_level(logging.DEBUG)
    toml = _xemu_files(tmp_path / "xemu")
    hdd = tmp_path / "hdd"
    _put(hdd, "eeprom.bin", _eeprom(_XBASED_HD))
    _xemu_save(hdd / "Partition1")

    report = xbox_resign.resign_xemu_saves(hdd / "Partition1", _folder_disc(tmp_path / "Game"), hdd, toml)

    text = caplog.text + repr(report.as_dict())
    for key in (_XEMU_HD, _XBASED_HD, _CERT_KEY, _EEPROM_KEY, _auth()):
        assert key.hex() not in text.lower()
        assert repr(key) not in text


# -- Wired into the xbased launch --


def test_an_xemu_restore_is_re_signed_before_xbased_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The launch moves the xemu saves, re-signs them against the session EEPROM, then spawns."""
    data_dir = tmp_path / "xbased"
    monkeypatch.setattr(xbased, "XBASED_DATA_DIR", data_dir)
    monkeypatch.setattr(xbased, "XBASED_HDD_DIR", data_dir / "hdd")
    monkeypatch.setattr(xbased, "XBASED_CONFIG", data_dir / "xbased.ini")
    monkeypatch.setattr(xemu, "XEMU_TOML", _xemu_files(tmp_path / "xemu"))
    monkeypatch.setattr(xbased, "_reap_strays", lambda exclude=(): None)
    monkeypatch.setattr(xbased.Xbased, "stop", lambda self: None)
    seen: list[bytes] = []
    emulator = xbased.Xbased()
    save = data_dir / "hdd/Partition1/UDATA/4d530064/000000000001/save.dat"
    monkeypatch.setattr(xbased.Xbased, "_spawn", lambda self, cmd, env: seen.append(save.read_bytes()))
    data = _body(200)
    _put(data_dir, "saves/UDATA/4D530064/000000000001/save.dat", data + _console(data))
    _put(data_dir, "console/eeprom.bin", _eeprom(_XBASED_HD))
    emulator.adopt_archive_identity({"emulator": "xemu"})

    emulator.launch(_folder_disc(tmp_path / "romm/Game"), None)

    assert seen == [data + _new_console(data)]
    assert emulator.activate_report() == {
        "xbox_resign": {"files": 1, "resigned": 1, "unverified": 0, "no_key": 0, "skipped_reason": None}
    }


def test_a_native_restore_is_not_re_signed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An xbased archive is never touched and the activate response has no `xbox_resign`."""
    data_dir = tmp_path / "xbased"
    monkeypatch.setattr(xbased, "XBASED_DATA_DIR", data_dir)
    monkeypatch.setattr(xbased, "XBASED_HDD_DIR", data_dir / "hdd")
    monkeypatch.setattr(xbased, "XBASED_CONFIG", data_dir / "xbased.ini")
    monkeypatch.setattr(xemu, "XEMU_TOML", _xemu_files(tmp_path / "xemu"))
    monkeypatch.setattr(xbased, "_reap_strays", lambda exclude=(): None)
    monkeypatch.setattr(xbased.Xbased, "stop", lambda self: None)
    monkeypatch.setattr(xbased.Xbased, "_spawn", lambda self, cmd, env: None)
    emulator = xbased.Xbased()
    data = _body(200)
    f = _put(data_dir, "hdd/Partition1/UDATA/4d530064/000000000001/save.dat", data + _console(data))
    emulator.adopt_archive_identity({"emulator": "xbased"})

    emulator.launch(_folder_disc(tmp_path / "romm/Game"), None)

    assert f.read_bytes() == data + _console(data)
    assert emulator.activate_report() == {}


def test_activate_reports_the_re_sign_of_an_xemu_archive(
    client: TestClient, broker_dirs: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An xemu archive restored through activate is re-signed, and the response carries `xbox_resign`."""
    data_dir = tmp_path / "xbased"
    monkeypatch.setattr(xbased, "XBASED_DATA_DIR", data_dir)
    monkeypatch.setattr(xbased, "XBASED_HDD_DIR", data_dir / "hdd")
    monkeypatch.setattr(xbased, "XBASED_CONFIG", data_dir / "xbased.ini")
    monkeypatch.setattr(xemu, "XEMU_TOML", _xemu_files(tmp_path / "xemu"))
    monkeypatch.setattr(xbased, "_reap_strays", lambda exclude=(): None)
    monkeypatch.setattr(xbased.Xbased, "stop", lambda self: None)
    monkeypatch.setattr(xbased.Xbased, "_spawn", lambda self, cmd, env: None)
    data = _body(200)
    archive = broker_dirs["imports"] / "xemu.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("saves/UDATA/4D530064/000000000001/save.dat", data + _console(data))
    disc = _folder_disc(broker_dirs["roms"] / "Game")

    response = client.post(
        f"{PREFIX}/api/session/activate",
        json={
            "session_id": "sess-1",
            "emulator": "xbased",
            "user": {"id": 1, "username": "ana", "display_name": "Ana"},
            "rom": {"id": 5, "name": "Game", "platform": "xbox", "path": str(disc)},
            "save": {"archive": str(archive)},
        },
    )

    assert response.status_code == 200, response.text
    assert response.json()["xbox_resign"] == {
        "files": 1, "resigned": 1, "unverified": 0, "no_key": 0, "skipped_reason": None
    }
    save = data_dir / "hdd/Partition1/UDATA/4d530064/000000000001/save.dat"
    assert save.read_bytes() == data + _mac(xbox_resign.NATIVE_DEFAULT_HD_KEY, _new_roam(data))


def test_activate_without_an_xemu_archive_has_no_xbox_resign(
    client: TestClient, broker_dirs: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session with no archive answers without the field."""
    data_dir = tmp_path / "xbased"
    monkeypatch.setattr(xbased, "XBASED_DATA_DIR", data_dir)
    monkeypatch.setattr(xbased, "XBASED_HDD_DIR", data_dir / "hdd")
    monkeypatch.setattr(xbased, "XBASED_CONFIG", data_dir / "xbased.ini")
    monkeypatch.setattr(xbased, "_reap_strays", lambda exclude=(): None)
    monkeypatch.setattr(xbased.Xbased, "stop", lambda self: None)
    monkeypatch.setattr(xbased.Xbased, "_spawn", lambda self, cmd, env: None)
    disc = _folder_disc(broker_dirs["roms"] / "Game")

    response = client.post(
        f"{PREFIX}/api/session/activate",
        json={
            "session_id": "sess-1",
            "emulator": "xbased",
            "user": {"id": 1, "username": "ana", "display_name": "Ana"},
            "rom": {"id": 5, "name": "Game", "platform": "xbox", "path": str(disc)},
        },
    )

    assert response.status_code == 200, response.text
    assert "xbox_resign" not in response.json()
