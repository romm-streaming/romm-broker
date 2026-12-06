#!/usr/bin/env python3
"""Regenerate the bundled FBNeo arcade set list from FBNeo's own DAT (dev only).

--write [--ref SHA]   download the arcade DAT at the pinned commit (or SHA), write
                      fbneo_sets.json and record the source in fbneo_sets.source.json
--check               compare the bundled list with the DAT at the pinned commit

The DAT lists every set FBNeo emulates, clones by their own name, so a clone of
a supported parent is supported without a parent lookup. The broker reads the
list to pick FBNeo for a listed set and the fallback core for the rest.
"""

import argparse
import datetime
import hashlib
import io
import json
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent
SETS_FILE = ROOT / "webstation_broker/emulators/fbneo_sets.json"
"""The bundled set list the broker loads."""
SOURCE_FILE = ROOT / "webstation_broker/emulators/fbneo_sets.source.json"
"""Where the list came from: repo, DAT path, commit, sha256 and date."""

REPO = "libretro/FBNeo"
DAT_PATH = "dats/FinalBurn Neo (ClrMame Pro XML, Arcade only).dat"
RAW_URL = "https://raw.githubusercontent.com/{repo}/{ref}/{path}"
COMMITS_URL = "https://api.github.com/repos/{repo}/commits/master"
DAT_CAP = 64 * 1024 * 1024
"""Largest DAT accepted; the real one is about 15 MB."""
TIMEOUT = 120


def fetch(url: str, cap: int = DAT_CAP) -> bytes:
    """Download `url`, refusing a body over `cap` bytes.

    Args:
        url: What to fetch.
        cap: Size limit in bytes.

    Returns:
        The body.

    Raises:
        RuntimeError: When the body is larger than `cap`.
    """
    with urllib.request.urlopen(url, timeout=TIMEOUT) as resp:  # noqa: S310 (fixed https hosts)
        data = resp.read(cap + 1)
    if len(data) > cap:
        raise RuntimeError(f"{url}: larger than {cap} bytes")
    return data


def dat_url(ref: str) -> str:
    """The raw URL of the arcade DAT at `ref`.

    Args:
        ref: A commit SHA or branch.

    Returns:
        The URL.
    """
    return RAW_URL.format(repo=REPO, ref=ref, path=urllib.parse.quote(DAT_PATH))


def parse_sets(dat: bytes) -> list[str]:
    """Every `<game name>` in a ClrMame Pro XML DAT, lowercased and sorted.

    Args:
        dat: The DAT bytes.

    Returns:
        The set names.

    Raises:
        ValueError: When the DAT holds no games.
    """
    names = set()
    for _, elem in ET.iterparse(io.BytesIO(dat), events=("end",)):
        if elem.tag in ("game", "machine"):
            name = elem.get("name")
            if name:
                names.add(name.strip().lower())
            elem.clear()
    if not names:
        raise ValueError("the DAT lists no games")
    return sorted(names)


def pinned_ref() -> str:
    """The commit the bundled list was generated from.

    Returns:
        The commit SHA recorded in the source file.
    """
    return str(json.loads(SOURCE_FILE.read_text())["commit"])


def write(ref: Optional[str]) -> int:
    """Download the DAT and rewrite the set list and its source file.

    Args:
        ref: The commit to use; None for the current pin, `master` for the newest.

    Returns:
        The process exit code.
    """
    if ref is None:
        ref = pinned_ref()
    if ref == "master":
        ref = json.loads(fetch(COMMITS_URL.format(repo=REPO), 1024 * 1024))["sha"]
    dat = fetch(dat_url(ref))
    sets = parse_sets(dat)
    SETS_FILE.write_text(json.dumps(sets, indent=0) + "\n")
    SOURCE_FILE.write_text(
        json.dumps(
            {
                "repo": REPO,
                "path": DAT_PATH,
                "commit": ref,
                "sha256": hashlib.sha256(dat).hexdigest(),
                "sets": len(sets),
                "date": datetime.date.today().isoformat(),
            },
            indent=2,
        )
        + "\n"
    )
    print(f"wrote {len(sets)} sets from {REPO}@{ref}")
    return 0


def check() -> int:
    """Compare the bundled list and the recorded sha256 with the DAT at the pinned commit.

    Returns:
        0 when they agree, 1 otherwise.
    """
    dat = fetch(dat_url(pinned_ref()))
    recorded = json.loads(SOURCE_FILE.read_text())["sha256"]
    if hashlib.sha256(dat).hexdigest() != recorded:
        print(f"differs: the DAT at the pinned commit does not hash to the recorded {recorded}")
        return 1
    sets = parse_sets(dat)
    bundled = json.loads(SETS_FILE.read_text())
    if sets == bundled:
        print(f"ok: {len(sets)} sets")
        return 0
    print(f"differs: DAT {len(sets)} sets, bundle {len(bundled)}; run --write")
    return 1


def main() -> int:
    """Parse arguments and run the chosen mode.

    Returns:
        The process exit code.
    """
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true")
    mode.add_argument("--check", action="store_true")
    parser.add_argument("--ref", default=None, help="With --write: a commit SHA, or master for the newest.")
    args = parser.parse_args()
    if args.check and args.ref is not None:
        parser.error("--ref only applies to --write; --check uses the pinned commit")
    return write(args.ref) if args.write else check()


if __name__ == "__main__":
    sys.exit(main())
