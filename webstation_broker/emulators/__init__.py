"""Emulator launchers and the registry the broker picks them from.

Every launcher subclasses `Emulator` from `base` and is keyed by its `name` in
`REGISTRY`; `get_emulator` is how the rest of the broker turns a name from the
activate payload into a fresh instance.
"""

import logging
from typing import Optional

from .azahar import Azahar
from .base import Emulator
from .cemu import Cemu
from .desktop import Desktop
from .dolphin import Dolphin
from .duckstation import Duckstation
from .eden import Eden
from .flycast import Flycast
from .lichii import Lichii
from .pcsx2 import Pcsx2
from .ppsspp import Ppsspp
from .retroarch import Retroarch
from .rpcs3 import Rpcs3
from .scummvm import Scummvm
from .shadps4 import Shadps4
from .supermodel import Supermodel
from .xbased import Xbased
from .xemu import Xemu
from .xenia import Xenia

log = logging.getLogger(__name__)

REGISTRY: dict[str, type[Emulator]] = {
    "pcsx2": Pcsx2,
    "duckstation": Duckstation,
    "dolphin": Dolphin,
    "flycast": Flycast,
    "supermodel": Supermodel,
    "cemu": Cemu,
    "azahar": Azahar,
    "eden": Eden,
    "lichii": Lichii,
    "shadps4": Shadps4,
    "retroarch": Retroarch,
    "rpcs3": Rpcs3,
    "xemu": Xemu,
    "xbased": Xbased,
    "xenia": Xenia,
    "ppsspp": Ppsspp,
    "scummvm": Scummvm,
    "desktop": Desktop,
}
"""Emulator name to launcher class, the names the activate payload may ask for."""


def get_emulator(name: str) -> Optional[Emulator]:
    """Instantiate the launcher registered under `name`.

    Args:
        name: An emulator name as it appears in `REGISTRY`.

    Returns:
        A new launcher instance, or None when the name is not registered.
    """
    cls = REGISTRY.get(name)
    return cls() if cls else None


def clear_ra_logins() -> None:
    """Take every emulator's pinned RetroAchievements login off disk.

    For the teardown paths that have no emulator object to ask: broker
    startup and the orphan reap at activate. Each hook is meant never to
    raise; one that does is logged and the rest still run.
    """
    for cls in REGISTRY.values():
        try:
            cls.clear_ra_login()
        except Exception:
            log.exception("%s: clearing the RetroAchievements login failed", cls.name)
