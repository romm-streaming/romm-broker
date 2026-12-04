"""Pick the libretro core for one ROM on a platform whose entry has `core_rules`.

Only `arcade` opts in today. A romset boots on FBNeo when FBNeo knows the set
and on MAME otherwise, since a set FBNeo does not emulate never boots there.
`pick_core` settles it per launch, first match wins:

1. `requested`: the `core` RomM sent. RomM sends one when its config.yml
   names a core for the platform or, through `core_overrides`, for this set.
2. `fbneo_list`: the romset is in the platform's shipped set list, so the
   platform's own core (`listed_core`) runs it.
3. `fallback`: everything else boots on the table's `fallback`.

A platform without `core_rules`, or a ROM path no romset can be read from,
answers `platform_default` (or `requested` when RomM sent a core), which is
exactly what the launch did before this module existed.

The romset is the ROM path's base name minus its last suffix, lowercased. It
is read from the string alone and never touches the filesystem, so the cores
and import-spec routes can ask before the ROM is mounted anywhere.
"""

import dataclasses
import json
import logging
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any, Optional

from . import retroarch_cores

log = logging.getLogger(__name__)

RULES = ("requested", "fbneo_list", "fallback", "platform_default")
"""Every rule `pick_core` can answer with, in precedence order."""

CORE_RULES_KEYS = frozenset({"listed_core", "set_list", "fallback"})
"""The keys a platform entry's `core_rules` must carry, no more and no fewer."""

ROM_PATH_MAX = 4096
"""Longest ROM path the cores and import-spec routes take."""

_HERE = Path(__file__).parent

_SET_LISTS: dict[str, frozenset[str]] = {}
"""Set list file name to its romsets, filled by `load_set_list` when the platform table loads."""


@dataclasses.dataclass(frozen=True)
class CorePick:
    """The core one launch uses and why.

    Attributes:
        core: The core to request, or None for the platform's default.
        rule: Which rule decided it, one of `RULES`.
        romset: The romset read from the ROM path, or None when there was none.
    """

    core: Optional[str]
    rule: str
    romset: Optional[str] = None


def load_set_list(name: str) -> frozenset[str]:
    """Load a shipped set list beside this module, once, and remember it by name.

    Args:
        name: The file name, as the platform table's `set_list` gives it.

    Returns:
        Its romsets, lowercased.

    Raises:
        ValueError: When the name is not a bare file name, the file is
            missing, or it is not a non-empty JSON list of strings.
    """
    cached = _SET_LISTS.get(name)
    if cached is not None:
        return cached
    if not isinstance(name, str) or PurePosixPath(name).name != name or name.startswith("."):
        raise ValueError(f"set list {name!r} is not a file name beside the platform table")
    path = _HERE / name
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise ValueError(f"set list {name}: {exc}") from exc
    if not isinstance(raw, list) or not raw or not all(isinstance(s, str) and s for s in raw):
        raise ValueError(f"set list {name}: want a non-empty JSON list of romset names")
    sets = frozenset(s.lower() for s in raw)
    _SET_LISTS[name] = sets
    return sets


def validate_core_rules(slug: str, info: Mapping[str, Any]) -> None:
    """Check a platform entry's `core_rules` and load its set list.

    Args:
        slug: The platform, for the message.
        info: The whole platform entry.

    Raises:
        ValueError: When `core_rules` is not a dict of exactly
            `CORE_RULES_KEYS`, `listed_core` is not the entry's `core`, the set
            list will not load, or `fallback` is neither the entry's core nor
            one of its alternates.
    """
    rules = info["core_rules"]
    where = f"{slug} core_rules"
    if not isinstance(rules, dict) or set(rules) != CORE_RULES_KEYS:
        raise ValueError(f"{where} needs exactly {sorted(CORE_RULES_KEYS)}")
    if rules["listed_core"] != info.get("core"):
        raise ValueError(f"{where}: listed_core must be the platform's core {info.get('core')!r}")
    fallback = rules["fallback"]
    if not isinstance(fallback, str) or not retroarch_cores.CORE_NAME_RE.match(fallback):
        raise ValueError(f"{where}: fallback {fallback!r} is not a core name")
    if fallback != info.get("core") and fallback not in info.get("alternates", {}):
        raise ValueError(f"{where}: fallback {fallback!r} must be the platform's core or an alternate")
    try:
        load_set_list(rules["set_list"])
    except ValueError as exc:
        raise ValueError(f"{where}: {exc}") from exc


def romset_of(rom_path: object) -> Optional[str]:
    """The romset a ROM path names: its base name minus the last suffix, lowercased.

    Args:
        rom_path: The ROM path as RomM sent it.

    Returns:
        The romset, or None for a missing, empty or unparsable path.
    """
    if not isinstance(rom_path, str) or not rom_path.strip() or "\x00" in rom_path:
        return None
    if len(rom_path) > ROM_PATH_MAX:
        return None
    name = PurePosixPath(rom_path.strip()).name
    stem = PurePosixPath(name).stem if name not in ("", ".", "..") else ""
    stem = stem.strip().lower()
    return stem or None


def pick_core(
    platforms: Mapping[str, Mapping[str, Any]],
    platform: Optional[str],
    requested_core: Optional[str],
    rom_path: Optional[str],
) -> CorePick:
    """Decide the core one ROM launches on.

    Args:
        platforms: The platform table (`retroarch.PLATFORMS`).
        platform: The RomM platform slug.
        requested_core: The `core` RomM sent, or None.
        rom_path: The ROM path RomM sent, or None.

    Returns:
        The pick. `core` None means the platform's default core.
    """
    slug = (platform or "").lower()
    entry = platforms.get(slug)
    rules = entry.get("core_rules") if entry else None
    romset = romset_of(rom_path) if rules else None
    if requested_core is not None:
        return CorePick(requested_core, "requested", romset)
    if not rules:
        return CorePick(None, "platform_default")
    if romset is None:
        log.debug("core pick: %s: no romset in rom path %r, using the platform default", slug, rom_path)
        return CorePick(None, "platform_default")
    if romset in load_set_list(rules["set_list"]):
        return CorePick(str(rules["listed_core"]), "fbneo_list", romset)
    return CorePick(str(rules["fallback"]), "fallback", romset)
