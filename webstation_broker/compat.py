"""RomM version detection and the features gated on it.

The image tracks the broker's head while RomM installs trail behind, so the
broker has to keep working for a RomM older than itself. It learns which RomM
it is talking to here, and every behaviour an older RomM would mishandle is
listed in `FEATURES` with the first version that copes with it.

Ask `supports`; never compare versions inline. One table is what makes it
possible to see everything the broker does differently for an old RomM, and to
delete an entry once that RomM is no longer supported.
"""

import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Optional

import anyio
import httpx

from . import settings
from .callback import redact_url

log = logging.getLogger(__name__)

_SEMVER = re.compile(
    r"v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+[0-9A-Za-z.-]+)?"
)
"""`MAJOR.MINOR.PATCH`, an optional pre-release and optional build metadata."""

_PreId = tuple[int, int, str]
"""One pre-release identifier as a sort key: numeric ones first, by value."""


@dataclass(frozen=True, order=True)
class Version:
    """A RomM version, ordered the way semver orders them.

    The field order is the comparison order, so do not rearrange it.
    """

    newest: bool = False
    """Set only on `NEWEST`, which outranks every version RomM can report."""
    major: int = 0
    minor: int = 0
    patch: int = 0
    release: bool = True
    """False for a pre-release, which sorts before the release it leads up to."""
    pre: tuple[_PreId, ...] = ()
    """The pre-release identifiers, e.g. `beta.1`."""
    raw: str = field(default="unknown", compare=False)
    """The version as RomM wrote it."""

    def __str__(self) -> str:
        """Return the version as RomM wrote it, or `unknown` for `NEWEST`."""
        return self.raw


NEWEST = Version(newest=True)
"""Stands in for a RomM whose version is not known, and compares above any real one.

An unknown RomM gets every feature: a development build is ahead of every
release, and a RomM that cannot be asked is more likely current than old.
"""


def _pre_id(identifier: str) -> _PreId:
    """Turn one pre-release identifier into its sort key.

    Args:
        identifier: A dot-separated part of the pre-release, e.g. `beta` or `1`.

    Returns:
        A key that sorts numeric identifiers before alphanumeric ones, numeric
        ones by value and the rest as text.
    """
    if identifier.isdigit():
        return (0, int(identifier), "")
    return (1, 0, identifier)


def parse(raw: Optional[str]) -> Version:
    """Read a version string RomM reported.

    Args:
        raw: The version, e.g. `5.4.1` or `5.5.0-beta.1`. A leading `v` and
            any build metadata after `+` are ignored.

    Returns:
        The version, or `NEWEST` when there is none to read: nothing was sent,
        RomM runs from source and says `development`, or the value is not
        `MAJOR.MINOR.PATCH`.
    """
    if not isinstance(raw, str):
        return NEWEST
    text = raw.strip()
    match = _SEMVER.fullmatch(text)
    if match is None:
        return NEWEST
    major, minor, patch, pre = match.groups()
    return Version(
        major=int(major),
        minor=int(minor),
        patch=int(patch),
        release=pre is None,
        pre=tuple(_pre_id(part) for part in pre.split(".")) if pre else (),
        raw=text,
    )


FEATURES: dict[str, Version] = {
    # RomM lays an exit's delta over the archive the launch restored, so the
    # delta can leave out what the session did not change.
    "merges_exit_delta": parse("5.5.0"),
}
"""Each gated behaviour, with the first RomM version that handles it."""


def supports(feature: str, version: Version) -> bool:
    """Tell whether a RomM of this version handles a gated behaviour.

    Args:
        feature: A name registered in `FEATURES`.
        version: The RomM version, from `romm_version`.

    Returns:
        True when the version is at or above the feature's floor.

    Raises:
        KeyError: The feature is not registered. A misspelt name must not pass
            for a feature that gates nothing.
    """
    return version >= FEATURES[feature]


def flags(version: Version) -> dict[str, bool]:
    """Map every registered feature to whether this RomM handles it.

    Args:
        version: The RomM version, from `romm_version`.

    Returns:
        One entry per name in `FEATURES`.
    """
    return {name: supports(name, version) for name in FEATURES}


_cache: dict[str, tuple[float, Version]] = {}
"""Probe result per RomM base URL, with the `time.monotonic()` it expires at."""

_unreachable: set[str] = set()
"""Base URLs already warned about, so a RomM that stays down is reported once."""


def forget() -> None:
    """Drop every cached probe result, so the next call asks RomM again."""
    _cache.clear()
    _unreachable.clear()


_transport: Optional[httpx.AsyncBaseTransport] = None
"""Transport the probe's client uses; None is the network. Tests put a mock here."""


def _client() -> httpx.AsyncClient:
    """Build the HTTP client the probe uses.

    Returns:
        A client that gives up after `ROMM_PROBE_TIMEOUT` seconds.
    """
    return httpx.AsyncClient(timeout=settings.ROMM_PROBE_TIMEOUT, transport=_transport)


def _loggable(base_url: str) -> str:
    """Make a RomM origin safe to log.

    Args:
        base_url: The origin as RomM gave it.

    Returns:
        The origin with any credentials redacted, or a placeholder when it
        cannot be parsed far enough to find them.
    """
    try:
        return redact_url(base_url)
    except ValueError:
        return "an unreadable origin"


async def _probe(base_url: str) -> str:
    """Ask a RomM for its version over its heartbeat.

    Args:
        base_url: The RomM origin, without a trailing slash.

    Returns:
        The reported version string.

    Raises:
        httpx.HTTPError: RomM could not be reached or answered with an error.
        httpx.InvalidURL: The origin is not a URL at all.
        TimeoutError: The whole exchange outlasted `ROMM_PROBE_TIMEOUT`.
        ValueError: The answer is not a heartbeat carrying a version string.
    """
    # httpx applies its timeout to each phase (connect, write, read), so a
    # RomM that trickles its answer could hold a launch for several of them.
    with anyio.fail_after(settings.ROMM_PROBE_TIMEOUT):
        async with _client() as client:
            response = await client.get(f"{base_url}/api/heartbeat")
            response.raise_for_status()
            body: Any = response.json()
    system = body.get("SYSTEM") if isinstance(body, dict) else None
    version = system.get("VERSION") if isinstance(system, dict) else None
    if not isinstance(version, str):
        raise ValueError("heartbeat carries no SYSTEM.VERSION string")
    return version


async def romm_version(base_url: str, header: Optional[str] = None) -> Version:
    """Find out which RomM the broker is talking to.

    Never raises: a RomM that cannot be asked is `NEWEST`, so detection can
    only ever switch a workaround on, never block a launch.

    Args:
        base_url: The RomM origin, as given in the launch callback. Its
            heartbeat is asked when there is no header.
        header: The version RomM sent with the request, when it sent one.
            Used without asking when it reads as a version.

    Returns:
        The version, or `NEWEST` when it could not be learned. A heartbeat
        answer is kept for `ROMM_PROBE_TTL` seconds and a failed probe for
        `ROMM_PROBE_RETRY`, so a RomM that is down is not asked on every
        launch and one that was still starting is asked again soon.
    """
    if header is not None:
        sent = parse(header)
        if sent is not NEWEST:
            return sent

    base = base_url.rstrip("/")
    now = time.monotonic()
    cached = _cache.get(base)
    if cached is not None and now < cached[0]:
        return cached[1]

    keep = settings.ROMM_PROBE_TTL
    try:
        version = parse(await _probe(base))
    except Exception as exc:
        # Everything, not just the errors `_probe` names: a failure here must
        # cost a probe, never a launch.
        version = NEWEST
        keep = settings.ROMM_PROBE_RETRY
        if base not in _unreachable:
            _unreachable.add(base)
            # The exception's own text is left out: httpx writes the full
            # request URL into it, credentials included.
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            log.warning(
                "version probe: could not read the RomM version from %s (%s%s), "
                "reporting it as unknown and gating nothing",
                _loggable(base),
                type(exc).__name__,
                f" {status}" if status is not None else "",
            )
    else:
        _unreachable.discard(base)
        log.debug("version probe: %s reports %s", _loggable(base), version)

    # Keys come from the launch callback, so origins no longer in use must
    # not stay for the life of the process.
    for stale in [key for key, (expires, _) in _cache.items() if expires <= now]:
        del _cache[stale]
    _cache[base] = (now + keep, version)
    return version
