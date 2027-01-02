"""REST endpoints for the session lifecycle and the room frontend's bootstrap.

Covers activate, join, invite, exit and status, the save-state, disc-swap and
memory-card routes, the save archive import and export routes, and the context
endpoint the room frontend bootstraps from. All endpoints live under the
SUBFOLDER prefix; the RomM-facing ones require `X-Broker-Secret` when
`BROKER_SECRET` is set.
"""

import asyncio
import errno
import functools
import hmac
import logging
import os
import secrets
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Optional, Union
from urllib.parse import urlsplit

import anyio
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field, SecretStr, ValidationError, field_validator

from . import callback, compat, firmware, imports, memcard, saves, screenshot, selkies, session, settings
from .emulators import (
    REGISTRY,
    arcade_cores,
    clear_ra_logins,
    get_emulator,
    retroarch,
    retroarch_cores,
    rom_cache,
)
from .emulators.base import (
    RA_CREDENTIAL_RE,
    STATE_HEAD_BYTES,
    CoreRejectedError,
    Emulator,
    EmulatorNotInstalledError,
    EmulatorNotRunnableError,
    ImportPendingError,
    RetroAchievementsLogin,
    config_roots,
    reap_orphan,
)
from .emulators.desktop import leave_desktop

log = logging.getLogger(__name__)
router = APIRouter()
"""Routes with their own credential: health, and those the room frontend calls with a seat token."""


def _require_secret(x_broker_secret: Optional[str] = Header(default=None)) -> None:
    """Router-level dependency form of `_check_secret`, for `secret_router`.

    Args:
        x_broker_secret: The `X-Broker-Secret` header as received, or None when absent.
    """
    _check_secret(x_broker_secret)


secret_router = APIRouter(dependencies=[Depends(_require_secret)])
"""Every RomM-facing route. The secret is checked before any route's own
parameters are, so a new route here is gated without having to remember to be."""

TOKEN_CLEAR_GRACE_SECONDS = 1.5
"""Seconds the room gets between being told the session ended and losing its tokens.

Selkies errors on a connected client whose token vanished, so browsers are
given this long to tear the stream iframe down before the token set empties.
"""

_SESSION_LOCK = threading.Lock()
"""Held for the whole of any operation that touches the emulator or its save data.

Activate, exit, the state routes and the memory-card routes all work on the one
emulator, the one working slot and the one save tree, and every one of them
awaits part way through. Two of them in flight together is one archiving what
the other is still writing: an exit dumping the save tree while a save-state
rewrites it, a state push landing on the slot the exit just captured, or a
launch clearing the slot a card operation is reading. Taken without blocking, so
a second caller is told to come back rather than queued behind a launch or a
teardown that can take a minute.
"""


@contextmanager
def _session_operation(operation: str) -> Iterator[None]:
    """Run the caller's block under `_SESSION_LOCK`, refusing it if another op holds it.

    Args:
        operation: What the caller is doing, named in the refusal log.

    Yields:
        Nothing; the caller's block runs with the lock held.

    Raises:
        HTTPException: 409 when another session operation is already in flight.
    """
    if not _SESSION_LOCK.acquire(blocking=False):
        log.warning("%s refused: another session operation is in progress", operation)
        raise HTTPException(
            status_code=409, detail="another session operation is in progress"
        )
    try:
        yield
    finally:
        _SESSION_LOCK.release()


_SWAP_TIMER: Optional["asyncio.Task[None]"] = None
"""The pending `GAME_SWAP_TIMEOUT` watch of a room between two games, or None."""


def _refuse_while_swapping(op: str) -> None:
    """Refuse an operation on the running game while the room is between two games.

    Args:
        op: The operation's name for the refusal log.

    Raises:
        HTTPException: 409 when the active session is in the swapping phase.
    """
    if session.is_swapping():
        log.info("%s refused: session %s is between two games of a swap", op, session.SESSION["id"])
        raise HTTPException(status_code=409, detail="a game swap is in progress")


def _swap_keeps_state(emulator: Union[Emulator, type[Emulator]]) -> bool:
    """Whether swapping a game out of `emulator` saves a live state first.

    Shared by swap-out and the capabilities route so the two cannot drift.

    Args:
        emulator: The emulator, running or not, or its class.

    Returns:
        True when the emulator opts in to the state swap and can save states.
    """
    return bool(emulator.supports_game_swap and emulator.supports_states)


def _game_name(game: Optional[dict[str, Any]]) -> Optional[str]:
    """Name a game for the room: its rom's name, else its emulator's.

    Args:
        game: A game record, or None.

    Returns:
        The name, or None for no game.
    """
    if not game:
        return None
    return (game.get("rom") or {}).get("name") or game["emulator_obj"].display_name


def _incoming_name(body: "GameIn") -> Optional[str]:
    """Name the game a swap-in is about to launch, the way `_game_name` names a running one.

    Args:
        body: The swap-in request.

    Returns:
        The rom's name, else the requested emulator's display name, else None.
    """
    if body.rom is not None and body.rom.name:
        return body.rom.name
    cls = REGISTRY.get(body.emulator)
    return cls.display_name if cls is not None else None


async def _tell_room_swap(phase: str, rom_name: Optional[str], game_running: bool) -> None:
    """Broadcast one `game_swap` step to the whole room.

    The message reaches anonymous invite guests too, so it names the game and
    nothing else: no path, no id, no error text.

    Args:
        phase: `saving`, `launching`, `ready` or `failed`.
        rom_name: The game this step is about (see `/docs/api/swap#what-the-room-sees`).
        game_running: Whether a game is playing in the room once this step is
            done, i.e. whether the room should be showing a game rather than
            the switching-game overlay.
    """
    await session.broadcast_to_room(
        {"type": "game_swap", "phase": phase, "rom_name": rom_name, "game_running": game_running}
    )


def _cancel_swap_timeout() -> None:
    """Drop the pending swap timeout, if any, unless it is the caller itself."""
    global _SWAP_TIMER
    timer, _SWAP_TIMER = _SWAP_TIMER, None
    if timer is None or timer.done():
        return
    try:
        current = asyncio.current_task()
    except RuntimeError:
        # No running loop: called from synchronous code, which is never the timer.
        current = None
    if timer is current:
        return
    loop = timer.get_loop()
    if loop.is_closed():
        return
    # Thread-safe: the timer's loop is the app's, and a caller may not be on it.
    loop.call_soon_threadsafe(timer.cancel)


async def _swap_timeout(room_id: str, game_seq: int, timeout: float) -> None:
    """End a room that is still waiting for its next game after `timeout` seconds.

    Retries every second while another operation holds the session lock (a
    swap-in being launched), and leaves alone any room that has moved on: a
    different room, or the same room once a game has been swapped in.

    Args:
        room_id: The room the swap-out left waiting.
        game_seq: The room's game count at the swap-out.
        timeout: Seconds to wait.
    """
    await anyio.sleep(timeout)
    while True:
        sess = session.SESSION
        if (
            sess is None
            or sess["id"] != room_id
            or sess.get("game_seq") != game_seq
            or not session.is_swapping()
        ):
            return
        if _SESSION_LOCK.acquire(blocking=False):
            break
        await anyio.sleep(1.0)
    try:
        sess = session.SESSION
        if sess is None or sess["id"] != room_id or sess.get("game") is not None:
            return
        log.warning(
            "session %s: no game was swapped in within %.0fs of the swap-out, ending the room",
            room_id,
            timeout,
        )
        await _end_room()
    finally:
        _SESSION_LOCK.release()


def _arm_swap_timeout() -> None:
    """Start the `GAME_SWAP_TIMEOUT` watch for the room a swap-out just left waiting."""
    global _SWAP_TIMER
    _cancel_swap_timeout()
    sess = session.SESSION
    _SWAP_TIMER = asyncio.get_running_loop().create_task(
        _swap_timeout(sess["id"], sess["game_seq"], settings.GAME_SWAP_TIMEOUT)
    )


class SaveIn(BaseModel):
    """Save data to restore before launch, and how the memory card travels.

    Attributes:
        archive: Container path of the save archive to restore, if any.
        resume_slot: State slot to resume from after launch, if any.
        memory_card_synced: Whether the caller synced the whole memory card separately.
    """

    archive: Optional[str] = None
    """Container path of the save archive to restore before the emulator boots, if any."""
    resume_slot: Optional[int] = None
    """State slot to load once the emulator is up, if any."""
    memory_card_synced: bool = False
    """Set when the caller syncs the whole memory card on the memory-card routes.

    The card then travels as its own image, so it comes out of the archive on
    both the restore and the dump.
    """


KNOWN_SAVE_TARGET_LAYOUTS = frozenset(
    {"folder-exact", "folder-prefix", "file-exact", "file-prefix", "folder-split"}
)
"""The `save_target_layout` values RomM is known to send.

Any other value is logged and passed through: RomM may add layouts before
the broker learns them, and a launch must never fail over a hint.
"""


class RomIn(BaseModel):
    """The rom RomM resolved for the launch.

    Attributes:
        id: RomM's id for the rom, if known.
        name: The rom's display name, if known.
        platform: The platform slug, which general-purpose emulators use to pick a core.
        language: The rom's language, for emulators whose games ship several in one folder.
        title_id: RomM's game id for the rom (a serial, title id or game code), if it has one.
        save_target: RomM's name for where this game keeps its saves, if it has one.
        save_target_layout: How `save_target` names that place; see `KNOWN_SAVE_TARGET_LAYOUTS`.
        path: Absolute container path to the rom, validated against ROM_ROOT on activate.
        core: The libretro core to boot instead of the platform's default (RetroArch only).
        experimental_cores: RomM's opt-in to a core the broker lists as known broken.
    """

    id: Optional[int] = None
    name: Optional[str] = None
    platform: Optional[str] = None
    language: Optional[str] = None
    """The rom's language, for a launcher whose games ship several in one folder.

    ScummVM detects one target per language in a game folder and the target is
    what boots, so without this a multilingual game starts in whichever
    language sorts first. Unknown or absent values leave the emulator on its
    own default rather than failing the launch.
    """
    title_id: Optional[str] = None
    """RomM's game id for the rom (a serial, title id or game code), if it has one."""
    save_target: Optional[str] = None
    """RomM's name for where this game keeps its saves, if it has one (a PS2 card dir, say)."""
    save_target_layout: Optional[str] = None
    """How `save_target` names that place; see `KNOWN_SAVE_TARGET_LAYOUTS`."""
    path: str
    core: Optional[str] = None
    """The libretro core to boot instead of the platform's default (RetroArch only)."""
    experimental_cores: bool = False
    """RomM's opt-in to a core the broker lists as known broken."""

    @field_validator("save_target_layout")
    @classmethod
    def _log_unknown_layout(cls, value: Optional[str]) -> Optional[str]:
        """Log a layout this broker does not know, and keep it.

        Args:
            value: The layout RomM sent.

        Returns:
            The value, unchanged.
        """
        if value is not None and value not in KNOWN_SAVE_TARGET_LAYOUTS:
            log.warning("activate: unknown save_target_layout %r, passing it through", value)
        return value

    @field_validator("core")
    @classmethod
    def _check_core(cls, value: Optional[str]) -> Optional[str]:
        """Refuse a core name the buildbot could not have.

        Args:
            value: The core RomM sent.

        Returns:
            The value, unchanged.

        Raises:
            ValueError: When it does not match `^[a-z0-9_]+$`.
        """
        if value is not None and not retroarch_cores.CORE_NAME_RE.match(value):
            raise ValueError("core must match ^[a-z0-9_]+$")
        return value


class CallbackIn(BaseModel):
    """Where and how to push the exit save archive.

    Attributes:
        base_url: The parent's origin; derived from the request when omitted.
        token: The bearer token the parent expects on the push, if any.
    """

    base_url: Optional[str] = None
    token: Optional[str] = None


class RetroAchievementsIn(BaseModel):
    """The controlling player's RetroAchievements login, as RomM stores it for them.

    A refused value is kept out of the 422 reply by `app._validation_error`.

    Attributes:
        username: The RetroAchievements account name.
        token: The Connect token, a `SecretStr` so it stays out of `repr`.
    """

    username: str
    token: SecretStr

    @field_validator("username", "token")
    @classmethod
    def _check_charset(cls, value: Union[str, SecretStr]) -> Union[str, SecretStr]:
        """Refuse a value `RA_CREDENTIAL_RE` rejects, since it would be written into a config line.

        Args:
            value: The username, or the token as a `SecretStr`.

        Returns:
            The value, unchanged.

        Raises:
            ValueError: When it is empty, longer than 128 characters, or
                carries anything outside letters, digits, `_`, `.` and `-`.
                The message never quotes the value.
        """
        raw = value.get_secret_value() if isinstance(value, SecretStr) else value
        if not RA_CREDENTIAL_RE.match(raw):
            raise ValueError("must be 1 to 128 of A-Z, a-z, 0-9, '_', '.' or '-'")
        return value

    def login(self) -> RetroAchievementsLogin:
        """The login as the emulator hooks take it.

        Returns:
            The username and the unwrapped token.
        """
        return RetroAchievementsLogin(username=self.username, token=self.token.get_secret_value())


class FirmwareIn(BaseModel):
    """One firmware file RomM holds for the launched game's platform.

    Attributes:
        file_name: The file's name as uploaded to RomM.
        path: Absolute container path to the file, validated against ROM_ROOT on activate.
        size: The file's size in bytes, if RomM knows it.
        md5: The file's md5, if RomM knows it.
        sha1: The file's sha1, if RomM knows it.
    """

    file_name: str
    path: str
    size: Optional[int] = None
    md5: Optional[str] = None
    """The file's md5, which names it for the emulators and checks the copy."""
    sha1: Optional[str] = None


class JoinIn(BaseModel):
    """A user RomM is seating in the running session.

    Attributes:
        user: The RomM user record, if one is known.
        permission: Either `participant` or `readonly`.
    """

    user: Optional[dict[str, Any]] = None
    permission: str = "participant"


class InviteIn(BaseModel):
    """The permission an invite link grants to everyone who opens it.

    Attributes:
        permission: Either `participant` or `readonly`.
    """

    permission: str = "participant"


class StateIn(BaseModel):
    """The slot a save-state or load-state request names.

    Attributes:
        slot: The requested slot, resolved to the emulator's single working slot.
    """

    slot: int = Field(default=0, ge=-1, le=10)
    """The requested slot, which the emulator resolves to its working slot.

    RomM is the library of states, so the emulator works in a single slot and
    resolves whatever is asked for to it. The bound is kept only to reject
    obvious garbage, and 0 is the other brokers' "use your default slot". -1
    is RetroArch's auto slot, so a state RomM holds can carry it; it resolves
    like any other slot, on RetroArch and everywhere else.
    """


class DiscIn(BaseModel):
    """The disc a swap-disc request points at.

    Attributes:
        path: Absolute container path to the disc file.
    """

    path: str
    """Absolute container path to the disc file, which RomM builds from the RomFile it resolved.

    Validated against ROM_ROOT the same way activate validates its rom path.
    """


class GameIn(BaseModel):
    """The game half of a launch: what to boot and the save data that goes with it.

    The swap-in route takes exactly this; activate adds the room fields on top.

    Attributes:
        emulator: The emulator name to launch.
        rom: The rom to boot; optional for launch types without a game.
        gui_language: The player's interface language, for emulators with a translated UI.
        save: Save data to restore before launch, if any.
        callback: Where the exit save archive goes, if not derived from the request.
        firmware: The BIOS and firmware RomM holds for the rom's platform, if it sent any.
        retroachievements: The controlling player's RetroAchievements login, if RomM has one.
    """

    emulator: str
    rom: Optional[RomIn] = None
    """The rom to boot. Optional for launch types without a game (e.g. emulator "desktop")."""
    gui_language: Optional[str] = None
    """The player's own interface language, from their RomM UI locale.

    Describes the player rather than the rom, so it is sent for a launch with
    no rom at all. An emulator with a translated interface follows it (ScummVM
    pins it in scummvm.ini), and a multilingual game folder falls back to it
    when the rom itself carries no language: it is the only thing that says
    which of several detected variants this player wants. Unknown or absent
    values leave the emulator on its own default rather than failing the launch.
    """
    retroachievements: Optional[RetroAchievementsIn] = None
    """The controlling player's RetroAchievements login, if they linked one in RomM.

    Kept out of `user` and the session record, which `/session/status` echoes.
    """
    save: Optional[SaveIn] = None
    callback: Optional[CallbackIn] = None
    firmware: Optional[Any] = None
    """The BIOS and firmware uploaded to the rom's platform in RomM, placed before launch.

    Absent from an older RomM, which leaves firmware exactly as the player
    set it up. The list and each entry are checked against `FirmwareIn` on
    activate rather than here, so a malformed one is skipped instead of
    refusing the launch. See `firmware.place` for what is copied and what is
    kept.
    """


class ActivateIn(GameIn):
    """The launch request RomM sends to start a session: a room and its first game.

    Attributes:
        session_id: RomM's id for the session, if it assigns one.
        user: The RomM user taking the controller seat, if known.
        multiplayer: Whether RomM advertises the session for joining.
    """

    session_id: Optional[str] = None
    user: Optional[dict[str, Any]] = None
    multiplayer: bool = False
    """Whether the session is advertised for joining, decided once on RomM's launch screen.

    Fixed for the life of the session. It governs whether RomM advertises this
    session for joining and whether the room shows its comms surface while the
    host is alone. The invite route ignores it: a link always works.
    """


_FIRMWARE_GRACE_S = 10.0
"""Seconds past the placement budget activate waits for a read that does not return."""


async def _place_firmware(
    emulator: Emulator, sources: list[firmware.Source], budget: float
) -> dict[str, list[str]]:
    """Run `firmware.place` off the event loop, never past the shared budget.

    The budget stops every read between chunks. A single read that hangs on
    the library mount is not stopped by that, so activate stops waiting
    `_FIRMWARE_GRACE_S` later, sets the stop flag so the abandoned call
    starts and renames nothing more, and launches without the firmware.

    Args:
        emulator: The emulator about to launch.
        sources: The checked firmware sources.
        budget: Seconds this call has: `settings.FIRMWARE_PLACE_BUDGET` less
            what checking the list used, so the two share one budget.

    Returns:
        The report. On a crash or a hang every source is listed as failed.
    """
    stop = threading.Event()
    report: Optional[dict[str, list[str]]] = None
    left = max(0.0, budget)
    try:
        with anyio.move_on_after(left + _FIRMWARE_GRACE_S):
            report = await anyio.to_thread.run_sync(
                functools.partial(firmware.place, emulator, sources, stop, left), abandon_on_cancel=True
            )
        if report is None:
            log.error("activate: firmware placement did not finish in time, launching without it")
    except Exception:  # noqa: BLE001 - a missing BIOS shows in the emulator; a refused launch shows nothing
        log.exception("activate: firmware placement crashed, launching without it")
    finally:
        stop.set()
    if report is None:
        report = firmware.empty_report()
        report["failed"] = [s.name for s in sources]
    return report


async def _check_firmware(
    entries: Any, platform: Optional[str] = None
) -> tuple[list[firmware.Source], list[str]]:
    """Run `_firmware_sources` off the event loop, never past the shared budget.

    Resolving each path touches the library mount, which can hang as a read
    can. `_FIRMWARE_GRACE_S` past `settings.FIRMWARE_PLACE_BUDGET` activate
    stops waiting and launches without the firmware; whatever this takes is
    then taken off the placement's share of the budget.

    Args:
        entries: The raw `firmware` value from the activate body, or None to
            read the platform's folder from `settings.FIRMWARE_FALLBACK_DIRS`.
        platform: The rom's platform slug, for the fallback.

    Returns:
        What `_firmware_sources` returns; on a hang, no sources and every
        entry's name listed as refused.
    """

    def check() -> tuple[list[firmware.Source], list[str]]:
        return _firmware_sources(entries if entries is not None else _fallback_entries(platform))

    with anyio.move_on_after(settings.FIRMWARE_PLACE_BUDGET + _FIRMWARE_GRACE_S):
        return await anyio.to_thread.run_sync(check, abandon_on_cancel=True)
    log.error("activate: checking the firmware list did not finish in time, launching without it")
    if not isinstance(entries, list):
        return [], ["firmware"]
    return [], [_firmware_label(index, raw) for index, raw in enumerate(entries)]


_FALLBACK_MAX_FILES = 64
"""Most files the fallback takes from one folder, so a mistyped template cannot read a whole library."""


def _fallback_entries(platform: Optional[str]) -> list[dict[str, Any]]:
    """The platform's firmware folder in the library, listed as RomM would send it.

    The escape hatch for a RomM that sends no `firmware` list: the first
    `settings.FIRMWARE_FALLBACK_DIRS` template, `{platform}` filled in, that is
    a folder inside `ROM_ROOT`. Entries carry no hashes, so `firmware.place`
    hashes them, and `_firmware_sources` still checks each path. Runs in a
    worker thread.

    Args:
        platform: The rom's platform slug, or None.

    Returns:
        One entry per file, by name, at most `_FALLBACK_MAX_FILES`; none when
        there is no usable slug or no folder.
    """
    if retroarch_cores.safe_dir_name(platform) is None:
        log.info("activate: no firmware list and no usable platform slug %r to fall back on", platform)
        return []
    rom_root = settings.rom_root()
    for template in settings.FIRMWARE_FALLBACK_DIRS:
        # An absolute template stands as it is; a relative one is under ROM_ROOT.
        folder = rom_root / template.replace("{platform}", str(platform))
        try:
            if not folder.resolve().is_relative_to(rom_root) or not folder.is_dir():
                continue
            with os.scandir(folder) as entries:
                names = sorted(
                    entry.name for entry in entries if not entry.name.startswith(".") and entry.is_file()
                )
        except OSError as exc:
            log.warning("activate: cannot read the fallback firmware folder %s: %s", folder, exc)
            continue
        if len(names) > _FALLBACK_MAX_FILES:
            log.warning(
                "activate: %s holds %d files; only the first %d are taken as firmware",
                folder,
                len(names),
                _FALLBACK_MAX_FILES,
            )
            names = names[:_FALLBACK_MAX_FILES]
        log.info("activate: no firmware list from RomM; using %d file(s) from %s", len(names), folder)
        return [{"file_name": name, "path": str(folder / name)} for name in names]
    log.info("activate: no firmware list from RomM and no fallback folder for %s", platform)
    return []


def _firmware_label(index: int, raw: Any) -> str:
    """The name an activate `firmware` entry is reported under.

    Args:
        index: Its place in the list.
        raw: The entry as sent.

    Returns:
        Its string `file_name`, or `entry <index>` when it has none.
    """
    name = raw.get("file_name") if isinstance(raw, dict) else None
    return name if isinstance(name, str) else f"entry {index}"


def _firmware_sources(entries: Any) -> tuple[list[firmware.Source], list[str]]:
    """Check RomM's firmware list, entry by entry, without ever refusing the launch.

    Runs in a worker thread: resolving each path touches the library mount.

    Args:
        entries: The raw `firmware` value from the activate body.

    Returns:
        The sources to place, and the names of the entries skipped because
        they are malformed, badly named or outside ROM_ROOT. An entry without
        a string `file_name` is listed as `entry <index>`; a value that is not
        a list at all, as `firmware`.
    """
    sources: list[firmware.Source] = []
    refused: list[str] = []
    if not isinstance(entries, list):
        log.warning("activate: ignoring a firmware value that is not a list: %s", type(entries).__name__)
        return sources, ["firmware"]
    for index, raw in enumerate(entries):
        label = _firmware_label(index, raw)
        try:
            entry = FirmwareIn.model_validate(raw)
            sources.append(
                firmware.resolve_source(entry.file_name, entry.path, entry.md5, entry.sha1, entry.size)
            )
        except (ValidationError, ValueError) as exc:
            log.warning("activate: skipping firmware %r: %s", label, exc)
            refused.append(label)
        except Exception:  # noqa: BLE001 - a firmware entry must never refuse the launch
            log.exception("activate: skipping firmware %r", label)
            refused.append(label)
    return sources, refused


def _ct_eq(a: str, b: str) -> bool:
    """Compare two strings in constant time, tolerating non-ASCII input.

    Args:
        a: One side of the comparison.
        b: The other side.

    Returns:
        True when both sides encode to the same bytes.
    """
    return hmac.compare_digest(
        a.encode("utf-8", "replace"), b.encode("utf-8", "replace")
    )


def _check_secret(header_value: Optional[str]) -> None:
    """Reject the request unless it carries the configured broker secret.

    A no-op when `BROKER_SECRET` is unset.

    Args:
        header_value: The `X-Broker-Secret` header as received, or None when absent.

    Raises:
        HTTPException: 403 when a secret is configured and the header is missing or wrong.
    """
    if not settings.BROKER_SECRET:
        return
    if not header_value or not _ct_eq(header_value, settings.BROKER_SECRET):
        log.warning("rejected request: bad or missing broker secret")
        raise HTTPException(status_code=403, detail="bad broker secret")


def _check_controller_or_secret(token: Optional[str], header_value: Optional[str]) -> None:
    """Accept the live session's controller token, else require the broker secret.

    Args:
        token: The controller token from the query string, or None.
        header_value: The `X-Broker-Secret` header as received, or None when absent.

    Raises:
        HTTPException: 403 when the token does not match and the secret check fails.
    """
    sess = session.SESSION
    if sess and token and _ct_eq(token, sess["controller_token"]):
        return
    _check_secret(header_value)


def _landing_url(token: str) -> str:
    """Build the room landing URL that carries the given seat token.

    Args:
        token: The controller or viewer token to embed in the query string.

    Returns:
        The prefixed landing path with the token as its `token` query parameter.
    """
    return f"{settings.PREFIX}/?token={token}"


def _check_callback_scheme(base_url: str) -> None:
    """Reject anything but http(s) for a callback base_url.

    Defense in depth: this route already requires the caller to hold
    BROKER_SECRET, but the callback base_url itself is otherwise unrestricted
    (split-origin deployments need it to point anywhere), so without this a
    malicious base_url could turn the exit-save upload into a file:// read or
    point it at a non-HTTP internal service.

    Args:
        base_url: The callback base_url to validate.

    Raises:
        HTTPException: When the scheme is not http or https.
    """
    scheme = urlsplit(base_url).scheme.lower()
    if scheme not in ("http", "https"):
        log.warning(
            "activate: rejected callback.base_url with a non-http(s) scheme: %s",
            callback.redact_url(base_url),
        )
        raise HTTPException(
            status_code=422,
            detail=f"callback.base_url must be http(s): {callback.redact_url(base_url)!r}",
        )


def _resolve_callback(body_cb: Optional[CallbackIn], request: Request) -> dict[str, Any]:
    """Decide where the exit save archive goes.

    Same-origin deployments don't need to send a base_url: the broker sits
    under the parent's SUBFOLDER, so the origin that served the activate
    request IS the parent. An explicit base_url still wins for split-origin
    setups.

    Args:
        body_cb: The callback block from the activate body, if one was sent.
        request: The activate request, whose forwarded headers name the parent origin.

    Returns:
        A dict with `base_url`, `token` and `derived`, the last True when the
        origin was taken from the request rather than the body.
    """
    if body_cb and body_cb.base_url:
        _check_callback_scheme(body_cb.base_url)
        return {"base_url": body_cb.base_url, "token": body_cb.token, "derived": False}
    proto = (
        request.headers.get("x-forwarded-proto") or request.url.scheme
    ).split(",")[0].strip()
    host = (
        request.headers.get("x-forwarded-host")
        or request.headers.get("host")
        or request.url.netloc
    ).split(",")[0].strip()
    return {
        "base_url": f"{proto}://{host}",
        "token": body_cb.token if body_cb else None,
        "derived": True,
    }


def _archive_subtrees(
    emulator: Emulator, memory_card_synced: bool, *, restore: bool = False
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return the save subtrees this session ships, and the ones it leaves alone.

    With the whole card synced, leaving it in the archive too would have the
    restore and the card hydrate writing over each other, and a stale card
    inside an older archive would land on top of the one RomM just laid down.
    The excluded set is returned rather than simply dropped because archives
    RomM took before the card was synced still carry it, and a restore has to
    pass those members over instead of refusing the whole archive.

    Args:
        emulator: The emulator whose save layout is being consulted.
        memory_card_synced: Whether the caller synced the whole memory card separately.
        restore: Read `restore_subtrees` instead of `save_subtrees`: what an
            archive may restore into, as it stands before the working slot is cleared.

    Returns:
        A pair of tuples: the subtrees to include in the archive, and the ones
        to pass over on a restore and skip on a dump.
    """
    subtrees = emulator.restore_subtrees if restore else emulator.save_subtrees
    if not memory_card_synced or emulator.memory_card_subtree is None:
        return subtrees, ()
    card = emulator.memory_card_subtree
    return tuple(s for s in subtrees if s != card), (card,)


def _archive_identity(game: dict[str, Any], emulator: Emulator) -> dict[str, Any]:
    """Game identity for the dump archive's manifest.

    Args:
        game: The ending game's record (`session.SESSION["game"]`).
        emulator: The emulator that just exited.

    Returns:
        The emulator, its core (for a launcher that fronts many) with the
        core's tier and library name when the emulator identifies one, the
        platform, the ROM's RomM id, name and file, and the state slot the
        archive was taken in.
    """
    rom = game.get("rom") or {}
    return {
        "emulator": emulator.name,
        "core": emulator.archive_core(),
        **emulator.core_identity(),
        "platform": rom.get("platform"),
        "rom_id": rom.get("id"),
        "rom": rom.get("name"),
        "rom_file": game.get("rom_file"),
        "state_slot": emulator.state_slot if emulator.supports_states else None,
    }


async def _push_seat_tokens(sess: dict[str, Any], operation: str) -> bool:
    """Publish the session's seat tokens to selkies and say whether it took them.

    A dropped push is not cosmetic: a seat whose token selkies never learned
    cannot open the stream at all. The push itself already retries, so the job
    here is to name the session and the operation it was for, and to hand the
    outcome back for the route to report.

    Args:
        sess: The session whose token map is pushed.
        operation: What the push is for, e.g. `activate`, named in the failure log.

    Returns:
        True when selkies accepted the push.
    """
    if await selkies.push_tokens(sess):
        return True
    log.error(
        "selkies token push failed (%s, session %s): seats cannot reach the stream",
        operation,
        sess["id"],
    )
    return False


async def _clear_seat_tokens(session_id: str) -> bool:
    """Empty the selkies token set and say whether it took.

    A token set that survives its session keeps every seat's stream credential
    live against whatever runs next, so the outcome is logged and reported
    rather than dropped on the floor.

    Args:
        session_id: The session being retired, named in the failure log.

    Returns:
        True when selkies accepted the empty set.
    """
    if await selkies.clear_tokens():
        return True
    log.error(
        "selkies token clear failed (session %s): stream tokens may still be live",
        session_id,
    )
    return False


async def _send_to_controller(payload: dict[str, Any]) -> None:
    """Send a JSON message to the controller's room socket and no one else.

    The room fanout reaches anonymous invite guests too, so anything naming a
    container path, a callback URL or a raw error goes through here instead.

    Args:
        payload: The JSON-serializable message, normally carrying a `type` key.
    """
    conn = session.ROOM.get("controller")
    if not conn:
        return
    conn["outbox"].send_json(payload)


@router.get("/api/health")
async def health() -> dict[str, str]:
    """Report that the broker is up."""
    return {"status": "ok"}


@secret_router.post("/api/session/activate")
async def activate(
    body: ActivateIn,
    request: Request,
) -> dict[str, Any]:
    """Start a session: restore save data, launch the emulator and mint the controller seat.

    Serialized on `_SESSION_LOCK`, so a second caller arriving mid-launch is
    refused rather than left to start an emulator over the top of the first,
    and a launch never clears the working slot under an exit or a card
    operation that is still reading it.

    Args:
        body: The launch request: emulator, rom, save data, callback and the multiplayer flag.
        request: The incoming request, used to derive the callback origin.

    Returns:
        The launch report from `_start_session`.

    Raises:
        HTTPException: 403 on a bad secret; 409 when a session is already active
            or another session operation is still running; everything else
            `_start_session` raises.
    """
    with _session_operation("activate"):
        return await _start_session(body, request)


def _unknown_emulator(name: str) -> HTTPException:
    """Build the 422 for an emulator name no emulator answers to.

    A RomM release older than the `core:` config sends the shorthand
    `retroarch:bsnes` as the emulator name itself, so that case names the fix.

    Args:
        name: The emulator name as the request sent it.

    Returns:
        The exception to raise.
    """
    emulator, sep, core = name.partition(":")
    if sep and get_emulator(emulator) is not None:
        return HTTPException(
            status_code=422,
            detail=(
                f"unknown emulator: {name}; this RomM sent the core shorthand "
                f"{emulator}:{core} as the emulator name, which means it predates "
                f"core: support. Upgrade RomM past 5.3.1, or set the platform to "
                f"{emulator} to use its default core"
            ),
        )
    return HTTPException(status_code=422, detail=f"unknown emulator: {name}")


def _select_core(emulator: Emulator, route: str) -> None:
    """Resolve the emulator's requested core, answering 422 when it will not launch.

    Args:
        emulator: The emulator, with `platform`, `core` and `experimental_cores` set.
        route: The route name the refusal is logged under.

    Raises:
        HTTPException: 422 with the player-facing detail when the core is refused.
    """
    try:
        emulator.select_core()
    except CoreRejectedError as exc:
        log.warning("%s: %s", route, exc.detail)
        raise HTTPException(status_code=422, detail=exc.detail)


_SPACE_HINT = "free some space on that volume"
_UNWRITABLE_HINTS = {
    errno.EACCES: "check that the container's PUID/PGID own it",
    errno.EPERM: "check that the container's PUID/PGID own it",
    errno.EROFS: "that volume is mounted read-only",
    errno.ENOSPC: _SPACE_HINT,
    errno.EDQUOT: _SPACE_HINT,
}
"""OSError errnos that mean the emulator's config or data could not be read or written, with what to check."""

_PERMISSION_ERRNOS = frozenset({errno.EACCES, errno.EPERM})
"""Errnos a read or an exec can raise too, so they only count under a config root."""


def _unwritable_cause(exc: Exception) -> Optional[OSError]:
    """Find a config or data access error in `exc` or the `OSError` it was raised from.

    `RuntimeError(...) from exc` can hide the `OSError` one level down; EACCES/EPERM count
    only under `config_roots`, since reading a ROM or running a helper tool raises them too.

    Args:
        exc: What `launch` raised.

    Returns:
        The `OSError` that names an unwritable config or data path, or None.
    """
    for candidate in (exc, exc.__cause__):
        if not isinstance(candidate, OSError) or candidate.errno not in _UNWRITABLE_HINTS:
            continue
        if candidate.errno not in _PERMISSION_ERRNOS:
            return candidate
        if isinstance(candidate.filename, str) and any(
            Path(os.path.normpath(candidate.filename)).is_relative_to(root) for root in config_roots()
        ):
            return candidate
    return None


_IMPORT_PENDING_MESSAGE = (
    "Lichii has an unfinished profile import. In RomM, go to Administration > Streaming and click "
    "Open desktop for this container, start Lichii from the desktop, click Retry when it asks to "
    "recover the unfinished import, then choose Start fresh or Import. Then launch the game again."
)
"""The `emulator_import_pending` message, shown to the player as-is.

Only Lichii raises `ImportPendingError`. The labels are Lichii's own (its
"Recover unfinished import" question, then its "Bring your data along" prompt):
Lichii cannot start fresh while an import is pending, so Retry comes first.
`_import_pending_message` appends the manual delete command after these steps.
"""


def _import_pending_message(exc: ImportPendingError) -> str:
    """Build the `emulator_import_pending` message: the Lichii steps, then the delete command.

    Deleting `pending` and `journal` by hand is the other way out, but it throws
    away the journal Lichii recovers half-moved files from, so it is offered
    second and with that warning.

    Args:
        exc: The refusal, carrying the import record directory when known.

    Returns:
        The message shown to the player.
    """
    state_dir = exc.state_dir if exc.state_dir is not None else Path("/config/.local/share/lichii.migration")
    command = f"docker exec <container> rm -f {state_dir / 'pending'} {state_dir / 'journal'}"
    return (
        f"{_IMPORT_PENDING_MESSAGE} Or, if you do not need the old profile, delete the import record "
        f"instead: {command} (this discards the recovery journal), then launch the game again."
    )


def _launch_error(emulator: str, exc: Exception) -> HTTPException:
    """Map an exception from `Emulator.launch` to the coded error activate and swap-in raise.

    Args:
        emulator: The emulator the request named.
        exc: What `launch` raised.

    Returns:
        The HTTPException `_launch_game` raises.
    """
    detail: dict[str, Any] = {"emulator": emulator}
    if isinstance(exc, EmulatorNotInstalledError):
        detail.update(error="emulator_not_installed", binary=exc.binary, message=exc.message)
        return HTTPException(status_code=500, detail=detail)
    if isinstance(exc, EmulatorNotRunnableError):
        detail.update(
            error="emulator_not_runnable",
            binary=exc.binary,
            message=f"{emulator} could not be started ({exc.binary}: {exc.strerror})",
        )
        return HTTPException(status_code=500, detail=detail)
    if isinstance(exc, ImportPendingError):
        detail.update(
            error="emulator_import_pending",
            message=_import_pending_message(exc),
        )
        return HTTPException(status_code=409, detail=detail)
    cause = _unwritable_cause(exc)
    if cause is not None:
        where = f" at {cause.filename}" if cause.filename else ""
        detail.update(
            error="emulator_config_unwritable",
            path=cause.filename,
            message=(
                f"{emulator} could not access its config or data{where}: {cause.strerror}; "
                f"{_UNWRITABLE_HINTS[cause.errno]}"
            ),
        )
        return HTTPException(status_code=500, detail=detail)
    detail.update(error="emulator_launch_failed", message=f"{emulator} failed to launch; see the broker log")
    return HTTPException(status_code=500, detail=detail)


async def _detect_romm(base_url: str, request: Request) -> str:
    """Learn which RomM asked for this launch, without ever failing it.

    Args:
        base_url: The RomM origin the callback resolved to; its heartbeat is
            asked when the request names no version.
        request: The launch request, whose `X-RomM-Version` header wins.

    Returns:
        The version as RomM wrote it, or `unknown` when it could not be
        learned, in which case nothing is gated.
    """
    try:
        return str(await compat.romm_version(base_url, request.headers.get("x-romm-version")))
    except Exception:
        # Detection only ever switches a workaround on; a bug in it must not
        # cost the player their launch.
        log.exception("version probe: detection failed, reporting RomM as unknown and gating nothing")
        return str(compat.NEWEST)


def _romm_report(game: Optional[dict[str, Any]]) -> tuple[Optional[str], dict[str, bool]]:
    """Report the RomM version a game was launched by, and what it handles.

    Args:
        game: The session's game, or None or empty between the games of a swap.

    Returns:
        The version string recorded at launch (None when there is no game) and
        every `compat.FEATURES` name mapped to whether that RomM handles it.
    """
    version = (game or {}).get("romm_version")
    return version, compat.flags(compat.parse(version))


async def _start_session(body: ActivateIn, request: Request) -> dict[str, Any]:
    """Open a room and launch its first game, with the session lock already held.

    Args:
        body: The launch request: emulator, rom, save data, callback and the multiplayer flag.
        request: The incoming request, used to derive the callback origin.

    Returns:
        The launch report from `_launch_game`.

    Raises:
        HTTPException: 409 when a session is already active (including one
            between the games of a swap); everything else `_launch_game` raises.
    """
    if session.SESSION is not None and session.SESSION.get("active"):
        log.warning(
            "activate refused: session %s is already active", session.SESSION.get("id")
        )
        detail = "a session is already active; exit it before activating a new one"
        if session.is_swapping():
            detail = "a game swap is in progress in the active session; swap in or exit it"
        raise HTTPException(status_code=409, detail=detail)
    return await _launch_game(body, request, "activate")


async def _launch_game(body: GameIn, request: Request, route: str) -> dict[str, Any]:
    """Do the launch itself, with the session lock already held.

    Shared by activate, which opens a new room around the game, and swap-in,
    which puts the game into the room a swap-out left waiting. Any emulator
    left behind by an earlier broker process is reaped first. The
    save archive is located, read and checked member by member before the
    working slot is emptied, so a request naming an archive that is missing or
    would be refused leaves the slot as it found it. The restore is then
    written into the emptied slot before the emulator boots, so the restore
    rather than the previous session decides what is in it, and the seat
    tokens are pushed to selkies once the emulator is launching.

    Args:
        body: The launch request. An `ActivateIn` from activate, or the
            `GameIn` of a swap-in.
        request: The incoming request, used to derive the callback origin.
        route: `activate` or `swap-in`. Activate builds a new room and pushes
            its seat tokens; swap-in adds a game to the waiting room, whose seat
            tokens selkies already holds, and leaves the room waiting if the
            launch fails.

    Returns:
        A dict with `status`, `session_id`, `game_id`, `rom_file`, `save_restore` (the
        restore report, its `imported` a list of `{member, dest, sidecars}`
        for each placed import, or None when nothing was restored),
        `save_restore_skipped`, `selkies_tokens_pushed`, the controller's
        landing `url`, `core` (the resolved libretro core, for RetroArch),
        `core_tier` when the emulator identifies one, `core_rule` (which
        `arcade_cores` rule picked the core, RetroArch only), and `firmware` (the
        report from `firmware.place`, or None when RomM sent no firmware list
        and `FIRMWARE_FALLBACK_DIRS` is unset, or `FIRMWARE_SYNC_ENABLED` is off).

    Raises:
        HTTPException: 422 for an unknown emulator, a core the emulator will not take or launch, a missing
            rom on an emulator that needs one, no bootable file, or a failed
            restore; 422 with an `import_refused` body when an archive's
            declared imports cannot be placed; 500 with
            `import_preflight_failed` when placing them crashed; 400 for a rom
            path that cannot be resolved or lies outside ROM_ROOT; 404 for a
            rom path or save archive that does not exist. A firmware entry
            outside ROM_ROOT or not named by one file name never refuses the
            launch: it is skipped and listed under the report's `failed`.
            A failed `Emulator.launch` retires the session (on swap-in it
            drops the game and the room keeps waiting) and answers with the
            coded error from `_launch_error`.
    """
    started = time.monotonic()
    # No game is running, so any emulator still running was left behind by an
    # earlier broker process. Killing it here is the only way it ever gets
    # killed: nothing else holds a handle on it, and launching over the top
    # would leave two emulators sharing the screen and the audio sink.
    await anyio.to_thread.run_sync(reap_orphan)
    # Whatever the reaped emulator (or a broker killed mid-session) pinned
    # would otherwise still be on disk for the launch below to inherit.
    await anyio.to_thread.run_sync(clear_ra_logins)
    await anyio.to_thread.run_sync(leave_desktop)

    emulator = get_emulator(body.emulator)
    if emulator is None:
        log.debug("activate: unknown emulator: %s", body.emulator)
        raise _unknown_emulator(body.emulator)
    # General-purpose emulators (retroarch) pick their core from the platform,
    # and a multilingual folder (ScummVM) picks its target from the language.
    # gui_language describes the player, not the rom, so it is set for a launch
    # that carries no rom at all.
    emulator.gui_language = body.gui_language
    pick: Optional[arcade_cores.CorePick] = None
    if body.rom is not None:
        emulator.platform = body.rom.platform
        emulator.language = body.rom.language
        emulator.core = body.rom.core
        emulator.experimental_cores = body.rom.experimental_cores
        if body.emulator == "retroarch":
            # Off the path as sent, before it is resolved, so the cores and
            # import-spec routes answer the same core for the same path.
            pick = arcade_cores.pick_core(
                retroarch.PLATFORMS, body.rom.platform, body.rom.core, body.rom.path
            )
            emulator.core = pick.core
            emulator.core_pick = pick
    # Before resolve_rom_file and long before clear_working_slot: a core
    # that will not launch must leave the working slot as it was.
    _select_core(emulator, route)
    if pick is not None and pick.romset is not None:
        log.info(
            "%s: %s core %s for %s (rule %s)",
            route,
            (emulator.platform or "").lower(),
            pick.core,
            pick.romset,
            pick.rule,
        )

    rom_file = None
    rom_path: Optional[Path] = None
    if emulator.requires_rom:
        if body.rom is None:
            log.debug("activate: emulator %s requires a rom, none was given", body.emulator)
            raise HTTPException(
                status_code=422, detail=f"emulator {body.emulator} requires a rom"
            )
        try:
            rom_path = Path(body.rom.path).resolve()
        except OSError as exc:
            log.error("activate: could not resolve rom path %s: %s", body.rom.path, exc)
            raise HTTPException(status_code=400, detail="invalid rom path")
        rom_root = settings.rom_root()
        if not rom_path.is_relative_to(rom_root):
            log.warning("activate: rom path %s resolved outside %s", rom_path, rom_root)
            raise HTTPException(
                status_code=400, detail=f"rom path must live under {rom_root}"
            )
        if not rom_path.exists():
            # Almost always a mount mismatch rather than a deleted file: RomM
            # found the rom in its own container, so the path it sent only
            # misses here when this container mounts the library elsewhere.
            log.warning("activate: rom path does not exist: %s", rom_path)
            raise HTTPException(
                status_code=404,
                detail=(
                    f"rom not found at {body.rom.path}. Mount the ROM library in"
                    " this container at the same path as in RomM (normally"
                    " /romm/library), or set library_path for this container in"
                    " RomM's config.yml"
                ),
            )
        rom_file = await anyio.to_thread.run_sync(emulator.resolve_rom_file, rom_path)
        if rom_file is None:
            log.debug(
                "activate: no bootable file found under %s for %s", rom_path, body.emulator
            )
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "no bootable file found",
                    "extensions": list(emulator.rom_extensions),
                },
            )

    # Checked with the rom, before the slot is touched. An entry outside the
    # library (RomM can keep BIOS outside a narrowed ROM_ROOT) or with a bad
    # name is skipped and reported as failed, never read; the launch goes on.
    firmware_sources: Optional[list[firmware.Source]] = None
    firmware_refused: list[str] = []
    # One budget covers checking the list and placing it; the save restore
    # in between is not charged to it.
    firmware_budget = settings.FIRMWARE_PLACE_BUDGET
    # Until RomM sends the list, `FIRMWARE_FALLBACK_DIRS` can stand in for it.
    fallback = body.firmware is None and bool(settings.FIRMWARE_FALLBACK_DIRS) and body.rom is not None
    if (body.firmware is not None or fallback) and settings.FIRMWARE_SYNC_ENABLED:
        if firmware.places_firmware(emulator):
            checked_at = time.monotonic()
            firmware_sources, firmware_refused = await _check_firmware(
                body.firmware, body.rom.platform if body.rom is not None else None
            )
            firmware_budget -= time.monotonic() - checked_at
        else:
            # Nothing would be copied, so nothing is read or reported failed.
            firmware_sources = []

    save = body.save
    subtrees, excluded = _archive_subtrees(
        emulator, bool(save and save.memory_card_synced), restore=True
    )
    # Read before the working slot is emptied: an archive that is not there
    # has to fail with the slot still holding whatever it held.
    content = None
    restore_skipped = None
    archive_identity = None
    if save and save.archive:
        archive_path = Path(save.archive)
        if subtrees:
            if not archive_path.is_file():
                log.warning("activate: save archive not found: %s", save.archive)
                raise HTTPException(
                    status_code=404, detail=f"save archive not found: {save.archive}"
                )
            content = await anyio.to_thread.run_sync(archive_path.read_bytes)
            archive_identity = await anyio.to_thread.run_sync(
                saves.archive_session_identity, content
            )
            emulator.adopt_archive_identity(archive_identity)
        else:
            # Dropping the archive and still answering "launching" is how a
            # player ends up booting a fresh save with nothing to tell them.
            restore_skipped = (
                f"{emulator.name} ships its whole save tree on the memory-card routes"
                if excluded
                else f"{emulator.name} names no save subtree to restore into"
            )
            log.warning(
                "activate: save archive %s was not restored: %s",
                save.archive,
                restore_skipped,
            )
            skipped: Optional[saves.ArchiveView] = None
            try:
                if archive_path.is_file():
                    skipped = await anyio.to_thread.run_sync(
                        saves.read_archive, await anyio.to_thread.run_sync(archive_path.read_bytes)
                    )
            except Exception:
                # This read only looks for imports to refuse; failing it must
                # not turn the skip every older archive gets into a crash.
                log.warning(
                    "activate: could not read skipped save archive %s for imports",
                    save.archive,
                    exc_info=True,
                )
            if skipped is not None and skipped.imports:
                # Dropping a declared import is exactly the silent loss the
                # refusal list exists to prevent.
                reason = "memcard_synced_separately" if excluded else "kind_not_accepted"
                log.warning(
                    "activate: save archive %s refused: %d import member(s) are %s",
                    save.archive,
                    len(skipped.imports),
                    reason,
                )
                raise HTTPException(
                    status_code=422,
                    detail=imports.refusal_body(
                        imports.ImportRefusal(reason, i.filename, None, detail=restore_skipped)
                        for i in skipped.imports
                    ),
                )

    rom_ref = imports.RomRef.from_body(body.rom) if body.rom else None
    v1_plan: Optional[saves.V1Plan] = None
    preflight: Optional[imports.PreflightResult] = None
    if content is not None:
        view = await anyio.to_thread.run_sync(saves.read_archive, content)
        if view.error is None:
            v1_plan = await anyio.to_thread.run_sync(
                functools.partial(
                    saves.plan_v1,
                    view,
                    emulator.save_root,
                    subtrees,
                    # Older archives still carry retired subtrees; pass them over too.
                    (*excluded, *emulator.retired_subtrees),
                    link_roots=emulator.link_roots,
                )
            )
        if not view.imports:
            legacy_error = view.error or (v1_plan.error if v1_plan else None)
            if legacy_error or v1_plan is None:
                # Refused while the working slot still holds what it held: after
                # the clear, a bad archive would leave the player with neither.
                log.error(
                    "activate: save archive %s refused before the clear: %s",
                    save.archive,
                    legacy_error,
                )
                raise HTTPException(status_code=422, detail=f"save restore failed: {legacy_error}")
        else:
            folded = imports.fold_v1_problems(view.error, v1_plan)
            if view.error is not None:
                log.warning("activate: import archive %s refused: %s", save.archive, view.error)
                raise HTTPException(status_code=422, detail=imports.refusal_body(folded))
            try:
                preflight = await anyio.to_thread.run_sync(
                    functools.partial(
                        imports.preflight,
                        emulator,
                        view,
                        content,
                        rom_file=rom_file,
                        rom=rom_ref,
                        memory_card_synced=bool(save.memory_card_synced),
                        excluded=excluded,
                        resume_slot=save.resume_slot,
                        v1_refusals=folded,
                    )
                )
            except Exception:
                log.error("activate: import preflight for %s crashed", save.archive, exc_info=True)
                raise HTTPException(
                    status_code=500, detail={"error": "import_preflight_failed"}
                ) from None
            if preflight.refusals:
                log.warning(
                    "activate: import archive %s refused: %s",
                    save.archive,
                    ", ".join(f"{r.member}: {r.reason}" for r in preflight.refusals),
                )
                raise HTTPException(status_code=422, detail=imports.refusal_body(preflight.refusals))
    if content is not None and v1_plan is not None:
        # Corrupt data shows only once a member is decompressed, and the write
        # that would find it runs after the clear.
        placed_names = [p.member.name for p in preflight.placements] if preflight else []
        problems = await anyio.to_thread.run_sync(
            saves.verify_members, content, [*v1_plan.names, *placed_names]
        )
        if problems:
            if preflight is None:
                log.error(
                    "activate: save archive %s refused before the clear: %s", save.archive, problems[0][1]
                )
                raise HTTPException(status_code=422, detail=f"save restore failed: {problems[0][1]}")
            log.warning(
                "activate: import archive %s refused: %d member(s) failed the read check, first: %s",
                save.archive,
                len(problems),
                problems[0][1],
            )
            raise HTTPException(
                status_code=422, detail=imports.refusal_body(imports.fold_read_problems(problems))
            )
    if preflight is None:
        try:
            emulator.import_identity = await anyio.to_thread.run_sync(
                imports.resolve_activate_identity,
                emulator,
                rom_file,
                rom_ref,
            )
        except Exception:
            # Identity only informs imports; a launch never fails over it.
            log.warning("activate: could not resolve the session identity", exc_info=True)
            emulator.import_identity = imports.SessionIdentity(None, "none")

    await anyio.to_thread.run_sync(emulator.clear_working_slot, excluded)
    # Unconditional: the hook is where a subclass drops a stale save that would
    # otherwise be picked up as this session's own, and a session with no
    # archive is exactly the one where nothing else would overwrite it.
    await anyio.to_thread.run_sync(emulator.prepare_restore)
    restore_report = None
    placements = preflight.placements if preflight else ()
    if content is not None and v1_plan is not None:
        restore_report = await anyio.to_thread.run_sync(
            saves.write_save_archive,
            content,
            emulator.save_root,
            saves.ArchivePlan(
                v1_plan.names,
                v1_plan.excluded_count,
                tuple((p.member.name, p.dest) for p in placements),
                tuple(sc for p in placements for sc in p.sidecars),
                emulator.link_roots,
            ),
            emulator.always_restore,
        )
        if restore_report["error"]:
            log.error(
                "activate: save restore from %s failed: %s",
                save.archive,
                restore_report["error"],
            )
            raise HTTPException(
                status_code=422, detail=f"save restore failed: {restore_report['error']}"
            )
        # `error` only covers whole-archive problems; a member that fails to
        # write leaves `error` unset, and the exit dump only ships files this
        # session wrote, so a save the game recreates from scratch after a
        # failed restore ships back over the archive as if it were current.
        if restore_report["failed"] > 0:
            log.error(
                "activate: save restore from %s had %d member(s) fail to write",
                save.archive,
                restore_report["failed"],
            )
            raise HTTPException(
                status_code=422,
                detail=f"save restore failed: {restore_report['failed']} member(s) failed to write",
            )
        restore_report["imported"] = [
            {
                "member": p.member.name,
                "dest": p.dest.as_posix(),
                "sidecars": [d.as_posix() for d, _ in p.sidecars],
            }
            for p in placements
        ]
        log.info("save restore: %s", restore_report)

    if content is not None:
        await anyio.to_thread.run_sync(emulator.carry_save_across_cores, archive_identity, rom_file)

    firmware_report = None
    if firmware_sources is not None:
        firmware_report = await _place_firmware(emulator, firmware_sources, firmware_budget)
        for name in firmware_refused:
            if name not in firmware_report["failed"]:
                firmware_report["failed"].append(name)

    # The login is the emulator's alone; nothing the session keeps carries it.
    payload = body.model_dump(exclude={"retroachievements"})
    payload["callback"] = _resolve_callback(body.callback, request)
    romm = await _detect_romm(payload["callback"]["base_url"], request)
    new_room = route == "activate"
    if new_room:
        sess = session.new_session(payload, emulator, str(rom_file) if rom_file else None)
        game = sess["game"]
    else:
        sess = session.SESSION
        game = session.new_game(payload, emulator, str(rom_file) if rom_file else None)
    # The exit dump ships these even if the game never touches them, so a
    # placed import is never lost to the mtime baseline.
    game["import_paths"] = sorted(
        {p.dest.as_posix() for p in placements}
        | {d.as_posix() for p in placements for d, _ in p.sidecars}
    )
    identity = emulator.import_identity or imports.SessionIdentity(None, "none")
    game["import_identity"] = {"value": identity.value, "source": identity.source}
    game["romm_version"] = romm
    emulator.romm_version = romm

    log.info(
        "session %s %s: game %s, emulator=%s multiplayer=%s romm=%s",
        sess["id"],
        "started" if new_room else "swapped in a game",
        game["game_id"],
        body.emulator,
        sess["multiplayer"],
        romm,
    )

    resume_slot = save.resume_slot if save else None
    # Only launch sees the cached copy, so nothing persisted names a file the cache may evict.
    # After new_session, so /status can report a blocking copy's phase.
    boot_file = rom_file
    if rom_path is not None and rom_file is not None:
        boot_file = await anyio.to_thread.run_sync(rom_cache.boot_path, rom_path, rom_file, emulator)
    # On every launch, None included, so a launch without a login pins it empty.
    emulator.apply_ra_login(body.retroachievements.login() if body.retroachievements else None)
    try:
        await anyio.to_thread.run_sync(emulator.launch, boot_file, resume_slot)
    except Exception as exc:
        # Drop the held login and blank whatever launch already pinned, on
        # both branches: a failed swap-in leaves the room without a game.
        emulator.apply_ra_login(None)
        await anyio.to_thread.run_sync(_clear_ra_login, emulator)
        if new_room:
            # Otherwise the session stays marked active with no emulator behind
            # it, and every retry 409s instead of reaching launch again.
            log.error(
                "session %s: launch failed%s, retiring the session",
                sess["id"],
                emulator.boot_context(),
                exc_info=True,
            )
            session.retire_session()
        else:
            # The room and its seats stay; the host can pick another game or exit.
            log.error(
                "session %s: swap-in launch failed%s, the room keeps waiting",
                sess["id"],
                emulator.boot_context(),
                exc_info=True,
            )
            session.drop_game()
        raise _launch_error(body.emulator, exc) from exc
    # Baseline after launch: the exit dump only ships files this game wrote.
    game["save_baseline"] = time.time()

    # A swap-in keeps the room's seats, and selkies already holds their tokens.
    tokens_pushed = await _push_seat_tokens(sess, route) if new_room else None
    log.info(
        "%s: session %s launched %s in %.1fs (restored %d save file(s), tokens pushed: %s)",
        route,
        sess["id"],
        body.emulator,
        time.monotonic() - started,
        restore_report["written"] + len(restore_report["imported"]) if restore_report else 0,
        tokens_pushed,
    )

    # The library name is the folder every RetroArch client files the core's
    # saves and states under, so RomM files the session's there too.
    ident = emulator.core_identity()
    # Named, so a field core_identity() later adds for the manifest stays out of activate.
    reported = {
        "core_tier": ident.get("core_tier"),
        "library_name": _library_token(ident.get("library_name"), route),
    }
    return {
        "status": "launching",
        "session_id": sess["id"],
        "game_id": game["game_id"],
        "rom_file": str(rom_file) if rom_file else None,
        "save_restore": restore_report,
        "save_restore_skipped": restore_skipped,
        "selkies_tokens_pushed": tokens_pushed,
        "url": _landing_url(sess["controller_token"]),
        "core": emulator.archive_core(),
        **{key: value for key, value in reported.items() if value},
        **({"core_rule": pick.rule} if pick is not None else {}),
        "firmware": firmware_report,
        **emulator.activate_report(),
    }


async def _mint_viewer(
    permission: str, user: Optional[dict[str, Any]]
) -> tuple[dict[str, Any], bool]:
    """Add a seat to the running session and publish it to the control plane.

    Shared by the RomM-facing join route and the controller's invite route so
    token creation, the selkies push and the room broadcast stay in one place.

    Held under `_SESSION_LOCK` for the same reason the exit route is: an exit
    waits out `TOKEN_CLEAR_GRACE_SECONDS` before emptying the token set, and a
    seat minted inside that window would publish its token to selkies after the
    clear had already run, leaving a stream credential live against whatever
    launches next.

    Args:
        permission: Either `participant` or `readonly`.
        user: The RomM user taking the seat, or None for an anonymous invite.

    Returns:
        The viewer record, including its `token` and `username`, and whether
        selkies took the new token set. A seat selkies never learned about is
        still a seat, but it cannot open the stream until a later push lands.

    Raises:
        HTTPException: 409 when no session is active or another session
            operation is in flight; 422 for an unknown permission; 429 when the
            room is already at its seat cap.
    """
    with _session_operation(f"seat a {permission}"):
        sess = session.SESSION
        if sess is None or not sess.get("active"):
            log.debug("seat a %s refused: no active session", permission)
            raise HTTPException(status_code=409, detail="no active session to join")

        if permission not in ("participant", "readonly"):
            log.debug("seat a %s refused: unknown permission", permission)
            raise HTTPException(
                status_code=422, detail="permission must be participant or readonly"
            )

        viewer = await session.add_viewer(permission, user)
        if viewer is None:
            log.debug("seat a %s refused: room is full (session %s)", permission, sess["id"])
            raise HTTPException(status_code=429, detail="room is full")
        tokens_pushed = await _push_seat_tokens(sess, f"seat a {permission}")
        await session.broadcast_state()
        return viewer, tokens_pushed


@secret_router.post("/api/session/join")
async def join(body: JoinIn) -> dict[str, Any]:
    """Add a user to the running session.

    Membership policy belongs to the caller; whoever is sent gets a personal
    token and landing URL.

    Args:
        body: The user to seat and the permission they get.

    Returns:
        A dict with `status`, `session_id`, `permission`, `username`,
        `selkies_tokens_pushed` and the seat's landing `url`.

    Raises:
        HTTPException: 403 on a bad secret; 409 when no session is active or
            another session operation is in flight; 422 for an unknown
            permission; 429 when the room is already at its seat cap.
    """
    viewer, tokens_pushed = await _mint_viewer(body.permission, body.user)
    sess = session.SESSION
    log.info(
        "join: seated %s as %s (session %s)", viewer["username"], body.permission, sess["id"]
    )
    return {
        "status": "joined",
        "session_id": sess["id"],
        "permission": body.permission,
        "username": viewer["username"],
        "selkies_tokens_pushed": tokens_pushed,
        "url": _landing_url(viewer["token"]),
    }


@router.post("/api/session/invite")
async def invite(body: InviteIn, token: str = Query()) -> dict[str, Any]:
    """Return the session's shareable invite link for a permission.

    The link is the same on every call for the session and seats no one by
    itself: each person who opens it is given their own seat by the context
    route, so the host sends one link to everyone rather than juggling one per
    friend. The room frontend does not hold the broker secret, so this is
    gated on the controller token the same way the exit route is. The
    session's multiplayer flag is deliberately not consulted: a link the host
    went out of their way to copy should work whichever way they set the
    switch.

    Args:
        body: The permission everyone arriving on the link gets.
        token: The controller token, passed as a query parameter.

    Returns:
        A dict with `status`, `session_id`, `permission` and the link's `url`.

    Raises:
        HTTPException: 409 when no session is active; 403 when the token is not
            the controller's; 422 for an unknown permission.
    """
    sess = session.SESSION
    if sess is None or not sess.get("active"):
        log.debug("invite refused: no active session")
        raise HTTPException(status_code=409, detail="no active session")
    if not _ct_eq(token, sess["controller_token"]):
        log.warning("invite refused: bad controller token (session %s)", sess["id"])
        raise HTTPException(status_code=403, detail="controller token required")
    if body.permission not in ("participant", "readonly"):
        log.debug(
            "invite refused: unknown permission %s (session %s)", body.permission, sess["id"]
        )
        raise HTTPException(
            status_code=422, detail="permission must be participant or readonly"
        )

    log.info("invite: issued a %s link (session %s)", body.permission, sess["id"])
    return {
        "status": "invited",
        "session_id": sess["id"],
        "permission": body.permission,
        "url": f"{settings.PREFIX}/?invite={session.invite_token(body.permission)}",
    }


def _exit_outcomes(
    upload: dict[str, Any],
    archive_path: Optional[str],
    cb: Optional[dict[str, Any]],
    dump_error: Optional[str],
) -> tuple[str, Optional[str]]:
    """Describe what became of the save archive, once for the room and once for the controller.

    The room summary reaches everyone seated, anonymous invite guests included,
    so it names no container path, no callback URL and no raw error text. The
    controller runs the session and is the one who has to act on a failure, so
    those details go to that seat alone.

    Args:
        upload: The upload report block, whose `mode` decides the wording.
        archive_path: Where the archive was kept on the container, if it was.
        cb: The session's callback block, if it has one.
        dump_error: Why the save dump failed, or None when it did not.

    Returns:
        The phrase for the room, and the controller-only line, the latter None
        when there is nothing further to tell them.
    """
    if dump_error:
        public = "the save dump failed, so nothing was uploaded"
        detail = f"Save dump failed: {dump_error}."
    elif upload["mode"] == "report-only":
        public = "nothing was uploaded (dev mode)"
        detail = f"Dev mode: would have uploaded to {(cb or {}).get('base_url')}."
    elif upload["mode"] == "uploaded":
        public = "saves uploaded"
        detail = f"Uploaded to {upload['url']}."
    elif upload["mode"] == "skipped":
        public = "nothing to upload"
        detail = None
    else:
        public = "the save upload failed, the archive was kept on the container"
        detail = f"Upload failed: {upload.get('error')}."
    if archive_path:
        kept = f"Archive kept at {archive_path}."
        detail = f"{detail} {kept}" if detail else kept
    return public, detail


async def _stop_after_failed_exit(emulator: Emulator, session_id: str) -> None:
    """Put down an emulator that is still up once its exit has been asked for.

    The save dump that follows walks the tree the emulator writes its saves
    into, so a process still running through it would be dumped mid-write.

    Args:
        emulator: The emulator that failed to exit.
        session_id: The session being torn down, named in the failure log.
    """
    try:
        await anyio.to_thread.run_sync(emulator.stop)
    except Exception:
        log.error(
            "session %s: could not stop the emulator after a failed exit",
            session_id,
            exc_info=True,
        )


async def _confirm_stopped(emulator: Emulator, session_id: str) -> bool:
    """Establish that the emulator is really gone before its save tree is walked.

    `Emulator.stop` returns normally on a process that outlived SIGKILL or that
    refused the signal outright, so a teardown taking its return as proof would
    zip the save tree while the emulator is still writing into it, and file the
    half-written result in RomM over the save the player actually has. One more
    stop is tried first: a subclass exit drives its own control channel, and the
    signal path can still take down a process that channel could not.

    Args:
        emulator: The emulator whose exit has already been asked for.
        session_id: The session being torn down, named in the failure log.

    Returns:
        True once the process is confirmed gone, False when it is still running.
    """
    if not emulator.alive():
        return True
    log.warning(
        "session %s: %s is still running after its exit, stopping it again",
        session_id,
        emulator.name,
    )
    await _stop_after_failed_exit(emulator, session_id)
    if emulator.alive():
        log.error(
            "session %s: %s outlived its stop, so its save tree cannot be dumped",
            session_id,
            emulator.name,
        )
        return False
    return True


def _empty_dump(error: str) -> dict[str, Any]:
    """A dump report in `build_save_archive`'s shape carrying only why it is empty.

    Args:
        error: Why there is no archive, reported to the caller and the room.

    Returns:
        A report with no files, no bytes and no archive, and `error` set.
    """
    return {
        "files": [],
        "skipped": 0,
        "skipped_files": [],
        "total_bytes": 0,
        "zip_bytes": None,
        "error": error,
    }


async def _dump_saves(emulator: Emulator, game: dict[str, Any]) -> dict[str, Any]:
    """Zip this game's save delta, reporting rather than raising on failure.

    The dump runs with the emulator already stopped, so an exception escaping
    here would take the whole teardown with it: the session would stay marked
    active with its stream tokens live, nothing could exit it, and every later
    activate would be refused. A raise is turned into the same error report
    `build_save_archive` returns for the failures it does anticipate, so one
    path reports both.

    Args:
        emulator: The emulator whose save tree is dumped.
        game: The game being ended, for its baseline and its manifest.

    Returns:
        The dump report: `files`, `skipped`, `skipped_files`, `total_bytes`,
        `zip_bytes` and `error`.
    """
    try:
        dump_subtrees, _ = _archive_subtrees(
            emulator, bool((game.get("save") or {}).get("memory_card_synced"))
        )
        return await anyio.to_thread.run_sync(
            functools.partial(
                saves.build_save_archive,
                emulator.save_root,
                dump_subtrees,
                game["save_baseline"],
                _archive_identity(game, emulator),
                emulator.save_file_kind,
                always_include=frozenset(game.get("import_paths") or ()),
            )
        )
    except Exception as exc:
        log.error(
            "game %s: the save dump raised, reporting it as a failed dump",
            game.get("game_id"),
            exc_info=True,
        )
        return _empty_dump(str(exc) or exc.__class__.__name__)


async def _keep_archive(zip_bytes: bytes, name: str, session_id: str) -> Optional[str]:
    """Write the exit archive to EXPORT_DIR, reporting rather than raising on failure.

    The export is the fallback copy of the save data, so failing to write it
    must not take the rest of the teardown with it: an exit that raised here
    would leave the session marked active forever, with its stream tokens live
    and every later activate refused.

    Args:
        zip_bytes: The archive body.
        name: The filename to write it as.
        session_id: The session the archive belongs to, named in the failure log.

    Returns:
        The path written, or None when it could not be written.
    """
    try:
        return await anyio.to_thread.run_sync(saves.write_export, zip_bytes, name)
    except OSError as exc:
        log.error(
            "session %s: could not keep the save archive %s on disk: %s",
            session_id,
            name,
            exc,
        )
        return None


def _clear_ra_login(emulator: Emulator) -> None:
    """Run the emulator's `clear_ra_login`, logging rather than raising if it fails anyway.

    Args:
        emulator: The session's emulator.
    """
    try:
        emulator.clear_ra_login()
    except Exception:
        log.exception("%s: clearing the RetroAchievements login failed", emulator.name)


async def _end_game(
    save_slot: Optional[int],
    *,
    ending: str = "Session ended",
    state_report: Optional[dict[str, Any]] = None,
    swapping: bool = False,
) -> dict[str, Any]:
    """Save state, stop the room's game, dump its save delta, upload it, and report.

    A `save_slot` of None ends the game without writing a state (a swap-out
    passes None after its own live state, or on an emulator that keeps no
    state and writes none on exit). Otherwise the
    streamed desktop is captured first and, once the state is confirmed,
    kept on the emulator as the frame RomM fetches beside it. The save dump
    still runs: the game's own save data belongs to the player either way, so an
    emulator that failed outright on the state is stopped and dumped anyway
    rather than allowed to abort the teardown. The dump only goes ahead once
    the process is confirmed gone, and a dump that fails is reported rather
    than raised. In dev mode nothing is uploaded and the archive is written to
    EXPORT_DIR instead; a failed push also keeps the archive on disk so save
    data is never lost. The room is told the outcome in a broker chat message,
    and the controller gets a second one carrying the paths and errors the rest
    of the room has no business seeing. The game is then retired into
    `session.LAST_EXIT` for RomM's state pull, and the room is left as it is.

    Args:
        save_slot: The state slot to save into before stopping, or None to skip the state.
        ending: How the room's chat summary opens, e.g. `Session ended`.
        state_report: The state a swap-out already took with the emulator
            running, with `save_slot` None. It stands in for the state half of
            the exit report.
        swapping: Leave the room waiting for the next game (a swap-out).

    Returns:
        The exit report: `status`, `session_id`, `game_id`, `rom`, the
        emulator's own exit fields, a `save_dump` block, and an `upload` block
        describing what happened to the archive. `exit_error` is added when the
        emulator's own teardown raised.
    """
    started = time.monotonic()
    sess = session.SESSION
    game = sess["game"]
    emulator = game["emulator_obj"]
    frame = None
    if save_slot is not None:
        frame = await anyio.to_thread.run_sync(screenshot.capture_frame)
    try:
        exit_report = await anyio.to_thread.run_sync(emulator.save_and_exit, save_slot)
    except Exception as exc:
        log.error(
            "session %s: the emulator's exit failed, dumping its saves anyway",
            sess["id"],
            exc_info=True,
        )
        await _stop_after_failed_exit(emulator, sess["id"])
        exit_report = {
            "state_saved": False,
            "state_slot": None,
            "state_file": None,
            "exit_error": str(exc),
        }
    if state_report is not None:
        exit_report = {**exit_report, **state_report}
    elif exit_report.get("state_saved"):
        emulator.state_screenshot = frame

    stopped = await _confirm_stopped(emulator, sess["id"])
    # First thing once the emulator is down, before anything else that could
    # fail. Whether or not it went: one still running already read its login.
    await anyio.to_thread.run_sync(_clear_ra_login, emulator)
    # Before the dump, since an app the player opened may still be writing saves.
    await anyio.to_thread.run_sync(leave_desktop)
    if stopped:
        dump = await _dump_saves(emulator, game)
    else:
        dump = _empty_dump(
            f"{emulator.name} was still running, so its save tree was left alone"
        )
    cb = game.get("callback")
    archive_name = f"{game['game_id']}-{int(time.time())}.zip"
    archive_path = None
    if dump["error"]:
        # A dump that failed produced no archive, which is not the same thing as
        # a session that changed nothing: reporting it as a successful no-op is
        # what would have RomM record the session as saved and move on.
        log.error(
            "session %s: save dump failed (%s); nothing was uploaded",
            sess["id"],
            dump["error"],
        )
        upload = {
            "mode": "failed",
            "ok": False,
            "error": f"save dump failed: {dump['error']}",
        }
    elif settings.DEV_MODE:
        if dump.get("zip_bytes"):
            archive_path = await _keep_archive(dump["zip_bytes"], archive_name, sess["id"])
        upload = {
            "mode": "report-only",
            "note": "dev mode: nothing was uploaded",
            "callback": callback.public_view(cb),
            "would_send": {
                "files": len(dump["files"]),
                "total_bytes": dump["total_bytes"],
                "archive_path": archive_path,
            },
        }
    elif not dump.get("zip_bytes"):
        upload = {"mode": "skipped", "ok": True, "note": "no save changes to upload"}
    else:
        # Filed under the game, not the room: after a swap the room holds
        # several games and each archive has to land against its own rom.
        upload = await callback.push_save_archive(
            cb,
            dump["zip_bytes"],
            archive_name,
            {
                "id": game["game_id"],
                "room_id": sess["id"],
                "emulator": game["emulator"],
                "rom": game.get("rom"),
            },
        )
        if not upload["ok"]:
            # Keep the archive on disk so a failed push never loses save data.
            archive_path = await _keep_archive(dump["zip_bytes"], archive_name, sess["id"])
            upload["archive_path"] = archive_path

    report = {
        "status": "exited",
        "session_id": sess["id"],
        "game_id": game["game_id"],
        "rom": game.get("rom"),
        **exit_report,
        "save_dump": {
            "files": dump["files"],
            "skipped": dump["skipped"],
            "skipped_files": dump["skipped_files"],
            "total_bytes": dump["total_bytes"],
            "archive_path": archive_path,
            "error": dump["error"],
        },
        "upload": upload,
    }

    outcome, detail = _exit_outcomes(upload, archive_path, cb, dump["error"])
    if exit_report.get("sram_flushed") is False:
        # The dump above ships whatever was already on disk either way, so a
        # refused flush means it shipped stale save data even though the
        # upload itself went fine and would otherwise report success.
        stale_note = "The emulator refused to flush save data before exit; the upload may be stale."
        detail = f"{detail} {stale_note}" if detail else stale_note
    now_ms = int(time.time() * 1000)
    summary = (
        f"{ending}. Dumped {len(dump['files'])} save file(s), "
        f"{dump['total_bytes']} bytes; {outcome}"
        f". State saved: {exit_report.get('state_saved')}."
    )
    await session.broadcast_to_room(
        {
            "type": "chat_message",
            "sender": "Broker",
            "message": summary,
            "timestamp": now_ms,
            "messageId": f"broker-{now_ms}-summary",
        }
    )
    if detail:
        await _send_to_controller(
            {
                "type": "chat_message",
                "sender": "Broker",
                "message": detail,
                "timestamp": now_ms,
                "messageId": f"broker-{now_ms}-detail",
            }
        )
    session.retire_game(swapping=swapping)
    duration = time.monotonic() - started
    session.LAST_OUTCOME = {
        "session_id": sess["id"],
        "game_id": game["game_id"],
        "ended_at": time.time(),
        "duration_s": round(duration, 1),
        "state_saved": bool(exit_report.get("state_saved")),
        "dump_error": dump["error"],
        "upload": upload["mode"],
        "archive_path": archive_path,
    }
    # One fixed-shape line per game end, so an alert can match `upload=failed`
    # without parsing the report dict.
    log.log(
        logging.WARNING if upload["mode"] == "failed" else logging.INFO,
        "exit: session %s game %s done in %.1fs: state_saved=%s upload=%s kept=%s",
        sess["id"],
        game["game_id"],
        duration,
        session.LAST_OUTCOME["state_saved"],
        upload["mode"],
        archive_path or "-",
    )
    return report


async def _end_room() -> bool:
    """Tell the room the session ended, clear the seat tokens and retire the room.

    The room is told first and given `TOKEN_CLEAR_GRACE_SECONDS` to tear the
    stream down before its tokens go, since selkies errors on a connected
    client whose token vanished. Any game still in the room is retired with it.

    Returns:
        Whether selkies took the emptied token set.
    """
    sess = session.SESSION
    _cancel_swap_timeout()
    await session.notify_session_ended()
    await anyio.sleep(TOKEN_CLEAR_GRACE_SECONDS)
    cleared = await _clear_seat_tokens(sess["id"])
    session.retire_session()
    return cleared


async def _do_exit(save_slot: Optional[int]) -> dict[str, Any]:
    """End the session: end its game (see `_end_game`), then the room (see `_end_room`).

    Between a swap-out and its swap-in there is no game to save, so only the
    room is ended and the report says nothing was running.

    Args:
        save_slot: The state slot to save into before exiting, or None to skip the state.

    Returns:
        The exit report from `_end_game`, plus `selkies_tokens_cleared`. While
        swapping: `status`, `session_id`, `rom` None, nothing saved, no
        `save_dump`, an `upload` of mode `skipped`, and `selkies_tokens_cleared`.

    Raises:
        HTTPException: 409 when no session is active.
    """
    sess = session.SESSION
    if sess is None or not sess.get("active"):
        log.debug("exit refused: no active session")
        raise HTTPException(status_code=409, detail="no active session")

    if sess.get("game") is not None:
        report = await _end_game(save_slot)
    else:
        log.info("exit: session %s had no game running (mid swap), ending the room", sess["id"])
        report = {
            "status": "exited",
            "session_id": sess["id"],
            "game_id": None,
            "rom": None,
            "state_saved": False,
            "state_slot": None,
            "state_file": None,
            "save_dump": None,
            "upload": {"mode": "skipped", "ok": True, "note": "no game was running"},
        }
        now_ms = int(time.time() * 1000)
        await session.broadcast_to_room(
            {
                "type": "chat_message",
                "sender": "Broker",
                "message": "Session ended. No game was running.",
                "timestamp": now_ms,
                "messageId": f"broker-{now_ms}-summary",
            }
        )
    report["selkies_tokens_cleared"] = await _end_room()
    log.info("exit report: %s", report)
    return report


@router.post("/api/session/exit")
async def exit_session(
    request: Request,
    x_broker_secret: Optional[str] = Header(default=None),
    token: Optional[str] = Query(default=None),
    slot: int = Query(default=0, ge=-1, le=10),
    save: bool = Query(default=True),
) -> dict[str, Any]:
    """End the session, accepting either the broker secret or the controller token.

    `save=0` is the stop that writes no state. Slot 0 is a real slot on this
    broker, which is why the two are separate: there is no slot number left to
    spend on meaning "do not save". A caller with no opinion on the slot gets
    slot 0 too: every emulator here saves into its own working slot and echoes
    back the one it used, so any other default would just be a lie in the log.

    Args:
        request: The incoming request.
        x_broker_secret: The shared secret RomM sends; checked only when no controller token matches.
        token: The controller token, which lets the room frontend exit without the secret.
        slot: The state slot to save into; ignored when `save` is false.
        save: Whether to write a state before stopping.

    Returns:
        The exit report from `_do_exit`.

    Raises:
        HTTPException: 403 when neither credential is accepted; 409 when no
            session is active or another session operation is in flight.
    """
    _check_controller_or_secret(token, x_broker_secret)
    with _session_operation("exit"):
        return await _do_exit(slot if save else None)


@router.post("/api/session/menu")
async def toggle_menu(
    x_broker_secret: Optional[str] = Header(default=None),
    token: Optional[str] = Query(default=None),
) -> dict[str, str]:
    """Open or close the running emulator's own menu, for the controller or RomM.

    A player in the room may have no key or pad combo that reaches the menu (a
    phone has neither), so the room's button comes through here. Viewers are
    refused even with input permission: the menu changes the session for
    everyone in it.

    Args:
        x_broker_secret: The shared secret RomM sends; checked only when no controller token matches.
        token: The controller token, which lets the room toggle the menu without the secret.

    Returns:
        A dict with `status` `ok`.

    Raises:
        HTTPException: 403 when neither credential is accepted; 409 when no
            session is active, the emulator is not running, or another session
            operation is in flight; 400 when the emulator has no menu to reach;
            502 when the emulator did not take the toggle.
    """
    _check_controller_or_secret(token, x_broker_secret)
    with _session_operation("menu"):
        emulator = _menu_emulator()
        toggled = await anyio.to_thread.run_sync(emulator.toggle_menu)
    if not toggled:
        log.error("menu: %s did not take the toggle", emulator.display_name)
        raise HTTPException(status_code=502, detail="emulator did not take the menu toggle")
    log.info("menu toggled on %s", emulator.display_name)
    return {"status": "ok"}


@router.post("/api/retroarch/reset-options", status_code=202)
async def reset_core_options(
    x_broker_secret: Optional[str] = Header(default=None),
    token: Optional[str] = Query(default=None),
) -> dict[str, str]:
    """Ask for every core option to be reset to its default at the next launch.

    The room's reset button comes through here. The running game is not
    affected and the emulator does not have to be running: the request only
    leaves a marker the next launch consumes (`_pin_core_options`). Viewers are
    refused: the options are shared by everyone who plays on this broker.

    Args:
        x_broker_secret: The shared secret RomM sends; checked only when no controller token matches.
        token: The controller token, which lets the room ask without the secret.

    Returns:
        A dict with `status` `pending`.

    Raises:
        HTTPException: 403 when neither credential is accepted; 409 when no
            session is active, the room is between the games of a swap, or
            another session operation is in flight; 400 when the emulator has
            no core options to reset; 500 when the request could not be recorded.
    """
    _check_controller_or_secret(token, x_broker_secret)
    with _session_operation("reset-options"):
        sess = session.SESSION
        if sess is None or not sess.get("active"):
            log.debug("reset-options refused: no active session")
            raise HTTPException(status_code=409, detail="no active session")
        _refuse_while_swapping("reset-options")
        emulator: Emulator = sess["game"]["emulator_obj"]
        if not emulator.supports_settings_reset:
            log.warning("reset-options refused: %s has no core options to reset", emulator.display_name)
            raise HTTPException(status_code=400, detail="emulator has no core options to reset")
        try:
            await anyio.to_thread.run_sync(emulator.request_settings_reset)
        except OSError as exc:
            log.error("reset-options: could not record the reset on %s: %s", emulator.display_name, exc)
            raise HTTPException(status_code=500, detail="could not record the reset") from exc
    log.info("reset-options: %s core options reset at the next launch", emulator.display_name)
    return {"status": "pending"}


def _capable_emulator(
    op: str, capable: Optional[Callable[[Emulator], bool]] = None, lacks: str = ""
) -> Emulator:
    """Return the running emulator, if it is in a position to take `op`.

    Args:
        op: The operation's name for the refusal logs.
        capable: Whether the emulator supports the operation at all, or None
            for an operation every emulator supports.
        lacks: What the emulator is missing, for the 400 refusal.

    Returns:
        The live session's emulator.

    Raises:
        HTTPException: 409 when no session is active, a game swap is between
            its two games, or the emulator is not running; 400 when `capable`
            is given and false for the emulator.
    """
    sess = session.SESSION
    if sess is None or not sess.get("active"):
        log.debug("%s refused: no active session", op)
        raise HTTPException(status_code=409, detail="no active session")
    _refuse_while_swapping(op)
    emulator = sess["game"]["emulator_obj"]
    if capable is not None and not capable(emulator):
        log.debug("%s refused: %s %s", op, emulator.display_name, lacks)
        raise HTTPException(status_code=400, detail=f"{emulator.display_name} {lacks}")
    if not emulator.alive():
        log.warning("%s refused: %s is not running (session %s)", op, emulator.name, sess["id"])
        raise HTTPException(status_code=409, detail="emulator is not running")
    return emulator


def _menu_emulator() -> Emulator:
    """Return the running emulator, if it is in a position to toggle its menu.

    Returns:
        The live session's emulator.
    """
    return _capable_emulator("menu", lambda e: e.supports_menu, "has no menu to reach")


def _state_emulator() -> Emulator:
    """Return the running emulator, if it is in a position to take a state command.

    Returns:
        The live session's emulator.
    """
    return _capable_emulator("state operation", lambda e: e.supports_states, "has no save states")


def _swap_emulator() -> Emulator:
    """Return the running emulator, if it is in a position to change discs.

    Returns:
        The live session's emulator.
    """
    return _capable_emulator("swap-disc", lambda e: e.supports_disc_swap, "cannot swap discs")


def _readable_emulator() -> Emulator:
    """Return the emulator whose state files can be read right now.

    The live game's while one is up, otherwise the one that just ended (by an
    exit or a swap-out).
    Reading a state needs the file on disk and the emulator's naming rules, not
    a running process, and the exit state is the one RomM comes back for.

    Returns:
        The live session's emulator, or the retired one from the last exit.

    Raises:
        HTTPException: 404 when there is neither a live session nor a retired one,
            the same "nothing here" answer as an empty slot: nothing is in
            conflict, there is just no state to hand out.
    """
    game = session.current_game()
    if game is not None:
        return game["emulator_obj"]
    # Between a swap-out and its swap-in, the swapped-out game's state is the
    # one RomM pulls, so it reads from the retired game like after an exit.
    retired = session.LAST_EXIT
    if retired is None:
        log.debug("state read refused: no session to read a state from")
        raise HTTPException(status_code=404, detail="no session to read a state from")
    return retired["emulator_obj"]


@secret_router.post("/api/session/save-state")
async def save_state(body: StateIn) -> dict[str, Any]:
    """Save a state into the emulator's working slot.

    The requested slot is resolved to the single working slot and the reply
    reports the slot actually used. The streamed desktop is captured before
    the save is sent, so the frame is what the player saw at the moment of
    saving, and it is kept on the emulator only once the state is confirmed.
    A capture that fails leaves the state with no frame rather than the
    previous save's.

    Args:
        body: The requested slot.

    Returns:
        A dict with `status` (`saved` or `failed`), the `slot` used and a `saved` flag.

    Raises:
        HTTPException: 403 on a bad secret; 409 when no session is active, the
            emulator is not running, or another session operation is in flight;
            400 when the emulator has no save states.
    """
    with _session_operation("save-state"):
        emulator = _state_emulator()
        frame = await anyio.to_thread.run_sync(screenshot.capture_frame)
        saved = await anyio.to_thread.run_sync(emulator.save_state, body.slot)
        slot = emulator.state_slot
        if saved:
            emulator.state_screenshot = frame
    if saved:
        log.info("save state slot %d: ok", slot)
    else:
        log.error("save state slot %d: failed", slot)
    return {"status": "saved" if saved else "failed", "slot": slot, "saved": saved}


@secret_router.post("/api/session/load-state")
async def load_state(body: StateIn) -> dict[str, Any]:
    """Load the state in the emulator's working slot.

    The requested slot is resolved to the single working slot and the reply
    reports the slot actually used.

    Args:
        body: The requested slot.

    Returns:
        A dict with `status` (`loaded`, `unconfirmed`, or `failed`), the `slot`
        used and a `loaded` flag (`True` for `loaded` and `unconfirmed`, `False`
        for `failed`).

    Raises:
        HTTPException: 403 on a bad secret; 409 when no session is active, the
            emulator is not running, or another session operation is in flight;
            400 when the emulator has no save states.
    """
    with _session_operation("load-state"):
        emulator = _state_emulator()
        status = await anyio.to_thread.run_sync(emulator.load_state_status, body.slot)
        slot = emulator.state_slot
    loaded = status != "failed"
    if status == "loaded":
        log.info("load state slot %d: ok", slot)
    elif status == "unconfirmed":
        log.warning("load state slot %d: unconfirmed", slot)
    else:
        log.error("load state slot %d: failed", slot)
    return {
        "status": status,
        "slot": slot,
        "loaded": loaded,
    }


@secret_router.post("/api/session/swap-disc")
async def swap_disc(body: DiscIn) -> dict[str, str]:
    """Swap the running emulator's disc for the one at the given path.

    Args:
        body: The absolute container path of the new disc.

    Returns:
        A dict with `status` and the resolved disc `path`.

    Raises:
        HTTPException: 403 on a bad secret; 409 when no session is active, the
            emulator is not running, or another session operation is in flight;
            400 when the emulator cannot swap discs, the path cannot be resolved
            or it lies outside ROM_ROOT; 404 when the disc does not exist; 502
            when the emulator refuses the swap.
    """
    with _session_operation("swap-disc"):
        emulator = _swap_emulator()
        try:
            disc_path = Path(body.path).resolve()
        except OSError as exc:
            log.error("swap-disc: could not resolve disc path %s: %s", body.path, exc)
            raise HTTPException(status_code=400, detail="invalid disc path")
        rom_root = settings.rom_root()
        if not disc_path.is_relative_to(rom_root):
            log.warning("swap-disc: disc path %s resolved outside %s", disc_path, rom_root)
            raise HTTPException(
                status_code=400, detail=f"disc path must live under {rom_root}"
            )
        if not disc_path.exists():
            log.debug("swap-disc: disc path does not exist: %s", disc_path)
            raise HTTPException(status_code=404, detail="disc path does not exist")

        swapped = await anyio.to_thread.run_sync(emulator.swap_disc, disc_path)
    if not swapped:
        log.error("swap-disc: emulator refused the disc swap to %s", disc_path.name)
        raise HTTPException(status_code=502, detail="emulator refused the disc swap")
    log.info("disc swapped to %s", disc_path.name)
    return {"status": "ok", "path": str(disc_path)}


@secret_router.post("/api/session/swap-out")
async def swap_out(slot: int = Query(default=0, ge=-1, le=10)) -> dict[str, Any]:
    """Stop the room's game, keeping the room open for the next one.

    The first half of an in-session game swap. On an emulator that keeps a
    state (`_swap_keeps_state`) a state is saved first, with the emulator
    still running, and a state that does not save aborts the swap with the
    game left running and the room as it was: nothing is stopped before the
    save is confirmed. Any other emulator is swapped out without a live
    state. One that writes a resume state on its own graceful stop
    (`saves_state_on_exit`: DuckStation, RPCS3, Flycast) is stopped as on an
    exit with `slot`, so that exit state is confirmed and reported; the rest
    are stopped as on an exit with no slot. Then the game ends exactly as on an exit
    (`_end_game`): the emulator is stopped, the save delta dumped and
    uploaded under the game's own id, and the game kept in
    `session.LAST_EXIT` so RomM can pull its state. The room, its seats,
    invites and stream tokens stay, the session enters the `swapping` phase,
    and the room is ended if no game is swapped in within `GAME_SWAP_TIMEOUT`.

    Args:
        slot: The state slot to save into, resolved to the emulator's working
            slot. Passed to the exit of an emulator that saves on exit, and
            ignored by any other emulator that keeps no state.

    Returns:
        The exit report from `_end_game`, with `status` `swapped_out`,
        `phase`, and `state_kept`, whether a state of the game was kept.

    Raises:
        HTTPException: 403 on a bad secret; 409 when no session is active, a
            swap is already in progress, the emulator is not running, or
            another session operation is in flight; 502 when the state did
            not save on an emulator that keeps one (the game keeps running).
    """
    with _session_operation("swap-out"):
        emulator = _capable_emulator("swap-out")
        sess = session.SESSION
        outgoing = _game_name(sess["game"])
        await _tell_room_swap("saving", outgoing, False)
        if _swap_keeps_state(emulator):
            exit_slot = None
            state_report = await _swap_out_live_state(emulator, slot, outgoing)
        else:
            # No live state. An emulator that saves on exit gets the slot so
            # its exit state is confirmed and reported; the save dump runs
            # inside `_end_game` either way.
            exit_slot = slot if emulator.saves_state_on_exit else None
            state_report = None
        report = await _end_game(
            exit_slot, ending="Game swapped out", state_report=state_report, swapping=True
        )
        _arm_swap_timeout()
        report["status"] = "swapped_out"
        report["phase"] = session.PHASE_SWAPPING
        report["state_kept"] = bool(report.get("state_saved"))
        return report


async def _swap_out_live_state(emulator: Emulator, slot: int, outgoing: Optional[str]) -> dict[str, Any]:
    """Save a live state for swap-out, with the game still running.

    Args:
        emulator: The running emulator, one that keeps a state on swap.
        slot: The state slot to save into.
        outgoing: The outgoing game's name for the room's failure notice.

    Returns:
        The state half of the exit report: `state_saved`, `state_slot` and
        `state_file`, for `_end_game` to merge.

    Raises:
        HTTPException: 502 when the state did not save (the game keeps running).
    """
    sess = session.SESSION
    frame = await anyio.to_thread.run_sync(screenshot.capture_frame)
    try:
        saved = await anyio.to_thread.run_sync(emulator.save_state, slot)
    except Exception:
        log.error("swap-out: session %s: the state save raised", sess["id"], exc_info=True)
        saved = False
    state_file = None
    if saved:
        path = await anyio.to_thread.run_sync(emulator.state_path)
        try:
            st = path.stat() if path is not None else None
        except OSError as exc:
            log.warning("swap-out: could not stat saved state %s: %s", path, exc)
            st = None
        if st is None:
            saved = False
        else:
            state_file = {"path": str(path), "size": st.st_size, "mtime": st.st_mtime}
    if not saved:
        log.error(
            "swap-out: session %s: the state did not save, %s keeps running",
            sess["id"],
            emulator.name,
        )
        await _tell_room_swap("failed", outgoing, True)
        raise HTTPException(
            status_code=502, detail="the state did not save; the current game keeps running"
        )
    emulator.state_screenshot = frame
    return {"state_saved": True, "state_slot": emulator.state_slot, "state_file": state_file}


@secret_router.post("/api/session/swap-in")
async def swap_in(body: GameIn, request: Request) -> dict[str, Any]:
    """Launch the next game in the room a swap-out left waiting.

    The second half of an in-session game swap. The game launches exactly as
    on activate (save restore, firmware, resume slot), but into the existing
    room: seats, invites and stream tokens are kept. A launch that fails
    leaves the room waiting, so the host can pick another game or exit.

    Args:
        body: The game to launch: the activate body without the room fields.
        request: The incoming request, used to derive the callback origin.

    Returns:
        The launch report from `_launch_game`, with `phase`.

    Raises:
        HTTPException: 403 on a bad secret; 409 when no session is active, it
            is not between two games of a swap, the last game's emulator is
            still running, or another session operation is in flight;
            everything else `_launch_game` raises.
    """
    with _session_operation("swap-in"):
        sess = session.SESSION
        if sess is None or not sess.get("active"):
            log.debug("swap-in refused: no active session")
            raise HTTPException(status_code=409, detail="no active session")
        if not session.is_swapping():
            log.info("swap-in refused: session %s is not waiting for a game", sess["id"])
            raise HTTPException(status_code=409, detail="no game swap in progress; swap out first")
        if _retired_emulator_alive():
            log.error(
                "swap-in refused: session %s, the emulator of the swapped-out game outlived its stop",
                sess["id"],
            )
            raise HTTPException(
                status_code=409, detail="the last game's emulator is still running"
            )
        incoming = _incoming_name(body)
        await _tell_room_swap("launching", incoming, False)
        seq = sess["game_seq"]
        try:
            report = await _launch_game(body, request, "swap-in")
        except Exception:
            # A launch that got as far as new_game moved game_seq on, so the
            # swap-out's timer no longer matches this room and would never
            # fire; give it a fresh one. A swap-in refused before that leaves
            # game_seq and the swap-out's deadline as they were.
            if session.SESSION is sess and sess["game_seq"] != seq and session.is_swapping():
                _arm_swap_timeout()
            await _tell_room_swap("failed", incoming, False)
            raise
        _cancel_swap_timeout()
        await _tell_room_swap("ready", _game_name(sess["game"]), True)
        await session.broadcast_state()
    report["phase"] = session.PHASE_PLAYING
    return report


def _library_token(name: Optional[str], operation: str) -> Optional[str]:
    """`name` when RomM can file saves and states under it, else None.

    A name is left out rather than mangled, so RomM falls back to the core id
    instead of a folder no RetroArch client files under.

    Args:
        name: The library name, or None.
        operation: The route asking, e.g. `activate`, named in the warning.

    Returns:
        `name`, or None when it is missing or unfit to send.
    """
    if not name:
        return None
    if (
        retroarch_cores.safe_dir_name(name) is None
        or _header_token(name, "") != name
        or name != name.strip()
        or name.startswith(".")
    ):
        log.warning(
            "%s: library name %r is not a folder RomM can file under; "
            "RomM files under the core id instead",
            operation,
            name,
        )
        return None
    return name


def _header_token(value: str, fallback: str) -> str:
    """Reduce `value` to something safe to put in a response header.

    A Linux filename may hold CR, LF and any non-ASCII byte, all of which would
    either split the response or fail the header encoder, so anything outside
    printable ASCII is dropped rather than passed through.

    Args:
        value: The raw text, typically a filename.
        fallback: What to return when nothing printable survives.

    Returns:
        The printable-ASCII subset of `value`, or `fallback` when that is empty.
    """
    cleaned = "".join(c for c in value if 32 <= ord(c) < 127)
    return cleaned or fallback


@secret_router.get("/api/session/state-file")
async def get_state_file() -> Response:
    """Serve the working slot's state file so RomM can file it in the library.

    The slot is the emulator's own, not the caller's: `slot` is accepted for
    symmetry with the per-emulator brokers and ignored the same way the save
    routes ignore it. Served after exit as well as during the session, because
    the state exit captures is exactly the one RomM comes back for once the
    teardown has answered.

    Returns:
        The state file as an octet stream, with `X-State-Filename` and `X-State-Slot` headers,
        and for a launcher that fronts many cores `X-State-Core` and `X-State-Library`.

    Raises:
        HTTPException: 403 on a bad secret; 409 when another session operation
            is in flight; 404 when there is neither a live nor a retired session
            to read from, or the slot has no state file; 500 when the file cannot
            be read; 413 when it exceeds STATE_FILE_MAX_BYTES.
    """
    # Under the session lock so the read never starts on a slot an exit or a
    # push is part way through writing: half a state serves as a whole one, and
    # RomM would file it over the state the player actually has. The body is
    # read here rather than streamed: a FileResponse is only opened once the
    # lock is long gone, which is the same race one step later. The size check
    # above is what makes holding it in memory bounded.
    with _session_operation("state-file read"):
        emulator = _readable_emulator()
        path = await anyio.to_thread.run_sync(emulator.state_path)
        if path is None:
            log.debug("state-file: no state file for slot")
            raise HTTPException(status_code=404, detail="no state file for slot")
        try:
            size = path.stat().st_size
        except OSError as exc:
            log.error("state-file: could not stat %s: %s", path, exc)
            raise HTTPException(status_code=500, detail="could not read state file")
        if size > settings.STATE_FILE_MAX_BYTES:
            log.debug("state-file: %s exceeds size limit (%d bytes)", path, size)
            raise HTTPException(status_code=413, detail="state file exceeds size limit")
        # Before the read: the read itself is what moves the file's access
        # time, and a load's confirmation wait can sample that move the
        # instant it happens, before this line would otherwise run.
        emulator.note_state_handout()
        try:
            body = await anyio.to_thread.run_sync(path.read_bytes)
        except OSError as exc:
            log.error("state-file: could not read %s: %s", path, exc)
            raise HTTPException(status_code=500, detail="could not read state file")
        log.info("state-file: serving %s (%d bytes)", path.name, len(body))
        headers = {
            "X-State-Filename": _header_token(path.name, "state"),
            "X-State-Slot": str(emulator.state_slot),
        }
        core = emulator.archive_core()
        if core:
            headers["X-State-Core"] = core
        library = _library_token(emulator.state_library(path), "state-file")
        if library:
            headers["X-State-Library"] = library
        return Response(
            content=body,
            media_type="application/octet-stream",
            headers=headers,
        )


@secret_router.get("/api/session/state-screenshot")
async def get_state_screenshot() -> Response:
    """Serve the frame captured with the working slot's state.

    The frame is the streamed desktop as it was when the save was sent, held
    on the emulator by the save and exit routes, so it stays readable after
    exit on the same terms as the state itself. `slot` is accepted and
    ignored the same way the state-file routes ignore it.

    Returns:
        The frame as a PNG.

    Raises:
        HTTPException: 403 on a bad secret; 409 when another session operation
            is in flight; 404 when there is neither a live nor a retired session
            to read from, or the slot's state has no frame.
    """
    with _session_operation("state-screenshot read"):
        emulator = _readable_emulator()
        body = emulator.state_screenshot
        if body is None:
            log.debug("state-screenshot: no frame for slot")
            raise HTTPException(status_code=404, detail="no state screenshot for slot")
        log.info("state-screenshot: serving %d bytes", len(body))
        return Response(content=body, media_type="image/png")


def _unlink_best_effort(path: Path) -> None:
    """Remove a temp file without letting a failed cleanup mask the real error.

    tmp.unlink(missing_ok=True) still raises if the parent turned out not
    to be a directory at all; the cleanup itself must never crash a request
    that is already reporting the failure that led here.
    """
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        log.warning("could not remove temp file %s: %s", path, exc)


@secret_router.put("/api/session/state-file")
async def put_state_file(
    request: Request,
    filename: str = Query(...),
    x_state_core: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    """Write a state RomM is sending back into the working slot.

    The name has to be one the running emulator could have written for the
    loaded game, which is what state_target decides; anything else is refused
    rather than dropped somewhere in the save tree under a name nothing reads.
    The slot it was captured in does not have to match, since RomM holds the
    library, so the reply reports the name it was filed under.

    Args:
        request: The request whose raw body is the state file, streamed to disk.
        filename: The name RomM filed the state under; only its basename is used.
        x_state_core: The core that wrote the state, from X-State-Core header; when
            set and different from the running core, the push is refused.

    Returns:
        A dict with `status`, the `filename` it was stored under and the `slot`.

    Raises:
        HTTPException: 403 on a bad secret; 409 when no session is active, the
            emulator is not running, another session operation is in flight, or
            the sent state is from a different core; 400 when the emulator has
            no save states, the name is not one it would write, the body is
            empty, or the state opens as another game's; 413 when the body
            exceeds STATE_FILE_MAX_BYTES; 500 when the file cannot be written.
    """
    # Held across the upload, not just the rename: the slot this publishes into
    # is the one an exit captures and serves, so a push landing over the top of
    # a teardown hands RomM back a different state than the one it just took.
    with _session_operation("state-file push"):
        emulator = _state_emulator()
        running_core = emulator.archive_core()
        if (x_state_core is not None and running_core is not None
                and x_state_core != running_core):
            log.warning(
                "state-file push refused: state is from core %s, %s is running",
                x_state_core,
                running_core,
            )
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "state_core_mismatch",
                    "expected": running_core,
                    "got": x_state_core,
                },
            )
        name = Path(filename).name
        target = emulator.state_target(name)
        if target is None:
            log.debug(
                "state-file push refused: %s is not a state %s would write", name, emulator.name
            )
            raise HTTPException(status_code=400, detail="filename is not a state this emulator would write")

        # Unique per request: two pushes sharing one temp name interleave their
        # writes, and the os.replace below then publishes the mixture as a state.
        tmp = target.with_name(f".{target.name}.{secrets.token_hex(8)}.tmp")
        written = 0
        head = bytearray()
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            # Streamed to disk rather than buffered: a state runs to hundreds of
            # megabytes and holding one per request on the heap is the whole limit
            # multiplied by however many callers are pushing at once.
            with tmp.open("wb") as out:
                async for chunk in request.stream():
                    written += len(chunk)
                    if written > settings.STATE_FILE_MAX_BYTES:
                        log.debug("state-file push: %s exceeds size limit", target.name)
                        raise HTTPException(status_code=413, detail="state file exceeds size limit")
                    if len(head) < STATE_HEAD_BYTES:
                        head += chunk[: STATE_HEAD_BYTES - len(head)]
                    await anyio.to_thread.run_sync(out.write, chunk)
            if written == 0:
                log.debug("state-file push: empty request body for %s", target.name)
                raise HTTPException(status_code=400, detail="empty request body")
            if not emulator.check_state_bytes(bytes(head)):
                identity = emulator.import_identity or imports.SessionIdentity(None, "none")
                log.warning(
                    "state-file push refused: %s belongs to another game; session %s (from %s)%s",
                    target.name,
                    identity.value,
                    identity.source,
                    imports.override_hint(identity),
                )
                raise HTTPException(status_code=400, detail="state file belongs to another game")
            # Locked only for the rename: an in-flight resume or manual load
            # backdates and polls this same path to confirm its own read, and
            # a push landing mid-poll would be mistaken for that read's target
            # changing out from under it.
            if not await anyio.to_thread.run_sync(emulator.lock_for_state_write):
                log.warning("state-file push refused: another state operation is in progress")
                raise HTTPException(
                    status_code=409, detail="another state operation is in progress"
                )
            try:
                os.replace(tmp, target)
            finally:
                await anyio.to_thread.run_sync(emulator.unlock_state_write)
        except HTTPException:
            _unlink_best_effort(tmp)
            raise
        except OSError as exc:
            _unlink_best_effort(tmp)
            log.error("state-file: could not write %s: %s", target, exc)
            raise HTTPException(status_code=500, detail="could not write state file")

        emulator.note_broker_state_write(target)
        log.info("state-file: stored %s (%d bytes)", target.name, written)
        return {"status": "ok", "filename": target.name, "slot": emulator.state_slot}


def _scratch_file(label: str) -> Path:
    """Return a fresh path under IMPORT_DIR to stream a request body into.

    Bodies are staged here rather than beside whatever they are destined for:
    the memory card directory is scanned by the emulator, and a half-written
    upload sitting in it would be read as part of the card.

    Args:
        label: What is being staged, so a file left behind is traceable.

    Returns:
        A path that does not exist yet, in a directory that does.
    """
    settings.IMPORT_DIR.mkdir(parents=True, exist_ok=True)
    return settings.IMPORT_DIR / f".{label}.{secrets.token_hex(8)}.part"


def _retired_emulator_alive() -> bool:
    """Whether the emulator of the game that last ended is still running.

    A stop that did not take leaves the old emulator holding its card and
    display, so nothing that needs it gone may run until it is.

    Returns:
        True when `session.LAST_EXIT` holds an emulator that is still alive.
    """
    retired = session.LAST_EXIT
    return retired is not None and retired["emulator_obj"].alive()


def _refuse_while_game_running(action: str) -> None:
    """Refuse a whole-card operation while an emulator may still hold the card open.

    A card read out from under a running emulator is caught mid-write, and one
    written under it is corrupted outright. RomM hydrates before activate and
    evacuates after exit, and between the two games of a swap it evacuates the
    old game's card and lays down the next one's, so a room with no game is
    let through, unless the emulator of the game that just ended outlived its
    stop. Only checked with the session lock held, so no launch can turn this
    answer stale between the check and the card operation it clears.

    Args:
        action: The verb for the reply, e.g. `capture` or `replace`.

    Raises:
        HTTPException: 409 when a game is running, or the last game's emulator
            is still alive.
    """
    game = session.current_game()
    if game is not None:
        log.warning("memory-card: refused to %s while game %s is running", action, game["game_id"])
        raise HTTPException(
            status_code=409,
            detail=f"cannot {action} the memory card while a game is running",
        )
    if _retired_emulator_alive():
        log.error(
            "memory-card: refused to %s, the emulator of game %s outlived its stop",
            action,
            session.LAST_EXIT["id"],
        )
        raise HTTPException(
            status_code=409,
            detail=f"cannot {action} the memory card while the last game's emulator is still running",
        )


def _memory_card(name: str, platform: Optional[str]) -> tuple[Path, Optional[str], memcard.Arrange]:
    """Return the card the named emulator syncs, and the marker file it needs inside.

    Named rather than read off the session, because the card is container
    state, not session state: RomM lays one down before activate, when there is
    no session to resolve it through. `platform` disambiguates an emulator that
    only has a card on some of the platforms it serves (Dolphin: GC, not Wii).

    Args:
        name: The emulator name as RomM knows it.
        platform: The platform slug, when the emulator's card depends on it.

    Returns:
        The card's path, the marker filename (None when the emulator needs no
        marker), and the emulator's hook for placing a pushed card's members.

    Raises:
        HTTPException: 422 for an unknown emulator; 400 when it has no memory card to sync.
    """
    emulator = get_emulator(name)
    if emulator is None:
        log.debug("memory-card: unknown emulator: %s", name)
        raise _unknown_emulator(name)
    card = emulator.memory_card_path(platform)
    if card is None:
        log.debug("memory-card: %s has no memory card to sync", emulator.display_name)
        raise HTTPException(
            status_code=400,
            detail=f"{emulator.display_name} has no memory card to sync",
        )
    return card, emulator.memory_card_marker, emulator.arrange_card


@secret_router.get("/api/session/import-spec")
async def get_import_spec(
    emulator: str = Query(...),
    platform: Optional[str] = Query(default=None),
    core: Optional[str] = Query(default=None),
    experimental_cores: bool = Query(default=False),
    rom: Optional[str] = Query(default=None, max_length=arcade_cores.ROM_PATH_MAX),
) -> dict[str, Any]:
    """Tell RomM what an emulator accepts as a declared import, before it builds an archive.

    Args:
        emulator: The emulator's name.
        platform: The platform slug, for an emulator whose spec depends on it.
        core: The libretro core RomM would activate with (RetroArch only), so
            discovery and activate agree on whether it is offered.
        experimental_cores: RomM's opt-in to a core the broker lists as known
            broken, lifting the same block `rom.experimental_cores` lifts.
        rom: The ROM path RomM would activate with (RetroArch only). Without
            `core`, a platform with `core_rules` picks the core from it, the
            same way activate does. Read as a string; never opened.

    Returns:
        The API and manifest versions, the emulator's spec, its state slot
        (None when it takes no states, neither mid-session nor in the
        archive) and every refusal code. With `rom`, also `core` (the core
        activate would use; None only for an unmapped platform) and `rule`.

    Raises:
        HTTPException: 403 on a bad secret; 422 for an unknown emulator, a
            `core` that is not a core name (`^[a-z0-9_]+$`, as `RomIn.core`),
            or a core that emulator will not take or launch, and for RetroArch
            `rom` without `platform`.
    """
    # Checked here rather than with a Query pattern so a bad secret is still
    # answered 403 first, and before `core` is set on the shared instance.
    if core is not None and not retroarch_cores.CORE_NAME_RE.match(core):
        log.warning("import-spec: refusing core %r: not a core name", core)
        raise HTTPException(status_code=422, detail="core must match ^[a-z0-9_]+$")
    inst = get_emulator(emulator)
    if inst is None:
        log.debug("import-spec: unknown emulator: %s", emulator)
        raise _unknown_emulator(emulator)
    if rom is not None and platform is None and inst.name == "retroarch":
        log.debug("import-spec: refusing rom without platform")
        raise HTTPException(status_code=422, detail="rom needs platform")
    inst.platform = platform
    inst.core = core
    inst.experimental_cores = experimental_cores
    rule: Optional[str] = None
    if rom is not None and inst.name == "retroarch":
        pick = arcade_cores.pick_core(retroarch.PLATFORMS, platform, core, rom)
        inst.core, rule = pick.core, pick.rule
    _select_core(inst, "import-spec")
    picked = {"core": inst.archive_core(), "rule": rule} if rule is not None else {}
    spec = inst.import_spec()
    return {
        "import_api": 1,
        "manifest_version": 2,
        "emulator": inst.name,
        "platform": platform,
        **picked,
        **spec.as_dict(),
        # An archive state resumes through save.resume_slot, so RomM needs the
        # slot even from an emulator with no mid-session states.
        "state_slot": inst.state_slot if (inst.supports_states or spec.state_channel == "archive") else None,
        "reasons": sorted(imports.REASONS),
    }


@secret_router.get("/api/retroarch/cores")
def get_retroarch_cores(
    platform: Optional[str] = Query(default=None),
    rom: Optional[str] = Query(default=None, max_length=arcade_cores.ROM_PATH_MAX),
) -> dict[str, Any]:
    """List the libretro cores an operator may set with `core:`, by tier.

    `default` stays the platform's own core even when a ROM would boot on
    another: RomM matches core-less legacy states against it.

    Args:
        platform: One RomM platform slug, or None for every platform.
        rom: A ROM path, with `platform`: adds `rom_core` (the core activate
            picks for it when RomM sends no `core`) and `rule`. Read as a
            string; never opened.

    Returns:
        For one platform, its `default` core, `cores` rows and `per_rom`
        (whether the core can differ per ROM); for none, `platforms` mapping
        every slug to the same.

    Raises:
        HTTPException: 403 on a bad secret; 404 for a platform RetroArch does
            not serve; 422 for `rom` without `platform`.
    """
    if rom is not None and platform is None:
        log.debug("retroarch cores: refusing rom without platform")
        raise HTTPException(status_code=422, detail="rom needs platform")
    table, cat, tiers = retroarch.PLATFORMS, retroarch_cores.catalog(), retroarch_cores.TIERS

    def one(slug: str) -> dict[str, Any]:
        """One platform's default core and its cores list."""
        rows = retroarch_cores.cores_for_platform(table, slug, cat, tiers)
        # The same rule activate and the state GET apply, so RomM never sees
        # a name here that those two leave out for the same core.
        for row in rows:
            row["library_name"] = _library_token(row["library_name"], "retroarch cores")
        return {"default": table[slug]["core"], "cores": rows, "per_rom": "core_rules" in table[slug]}

    if platform is None:
        return {"platforms": {slug: one(slug) for slug in sorted(table)}}
    slug = platform.lower()
    if slug not in table:
        log.debug("retroarch cores: no core for platform %r", platform)
        raise HTTPException(status_code=404, detail=f"RetroArch has no core for platform {platform!r}")
    reply = {"platform": slug, **one(slug)}
    if rom is not None:
        pick = arcade_cores.pick_core(table, slug, None, rom)
        reply["rom_core"] = pick.core or table[slug]["core"]
        reply["rule"] = pick.rule
    return reply


@secret_router.get("/api/session/memory-card")
async def get_memory_card(
    emulator: str = Query(...),
    platform: Optional[str] = Query(default=None),
) -> Response:
    """Serve the whole Slot-1 card so RomM can file it against the player.

    A 404 carrying `X-Memory-Card: absent` is the broker confirming the slot is
    empty, which is what tells RomM the card is safe to wipe. Every other
    failure has to read as "could not be captured", or a card RomM never
    managed to read would be destroyed on the next claim.

    Args:
        emulator: The name of the emulator whose card to capture.
        platform: The platform slug, when the emulator's card depends on it.

    Returns:
        The card as a zip, with an `X-Memory-Card-Slot: 1` header.

    Raises:
        HTTPException: 403 on a bad secret; 422 for an unknown emulator; 400
            when it has no memory card; 409 when another card or session
            operation is in flight, a game is running, the last game's emulator
            is still running, or the card could not be captured; 404 with
            `X-Memory-Card: absent` when the slot is empty.
    """
    card, marker, _ = _memory_card(emulator, platform)
    # The session lock keeps an activate from launching over the capture, the
    # card lock keeps another card operation off the same staging paths.
    # Contention on either means the caller should come back rather than queue.
    with _session_operation("memory-card capture"):
        if not memcard.LOCK.acquire(blocking=False):
            log.warning(
                "memory-card capture refused: another memory card operation is in progress"
            )
            raise HTTPException(status_code=409, detail="a memory card operation is in progress")
        try:
            _refuse_while_game_running("capture")
            result = await anyio.to_thread.run_sync(memcard.build_archive, card, marker)
        finally:
            memcard.LOCK.release()
    if isinstance(result, str):
        log.warning("memory-card: could not capture slot 1 at %s: %s", card, result)
        raise HTTPException(status_code=409, detail=result)
    if result is None:
        log.debug("memory-card: no memory card in slot 1 at %s", card)
        raise HTTPException(
            status_code=404,
            detail="no memory card in slot 1",
            headers={"X-Memory-Card": "absent"},
        )
    log.info("memory-card: serving slot 1 (%d bytes)", len(result))
    return Response(
        content=result,
        media_type="application/zip",
        headers={"X-Memory-Card-Slot": "1"},
    )


@secret_router.put("/api/session/memory-card")
async def put_memory_card(
    request: Request,
    emulator: str = Query(...),
    platform: Optional[str] = Query(default=None),
) -> dict[str, Any]:
    """Wipe Slot 1 and lay down the card RomM is sending.

    Refused while a session is up: the emulator holds the card open for as long
    as the game runs, and swapping it underneath corrupts it. RomM hydrates
    before activate and evacuates after exit, so the card is only ever replaced
    with nothing running.

    Args:
        request: The request whose raw body is the card archive.
        emulator: The name of the emulator whose card to replace.
        platform: The platform slug, when the emulator's card depends on it.

    Returns:
        A dict with `status`, the number of files `written`, the members
        left `unread` (written where the emulator will not read them), and the
        `slot`.

    Raises:
        HTTPException: 403 on a bad secret; 422 for an unknown emulator; 400
            when it has no memory card, the body is empty or the archive is
            rejected; 413 when the body exceeds SAVE_FILE_MAX_BYTES; 409 when
            another card or session operation is in flight, a game is running
            or the last game's emulator is still running; 500 when the body
            cannot be staged on disk.
    """
    card, marker, arrange = _memory_card(emulator, platform)

    # Staged on disk rather than buffered: a card runs to the whole size limit,
    # and holding both the body and the copy handed to memcard.replace costs
    # twice that per caller pushing at once.
    tmp = _scratch_file("memory-card")
    written = 0
    try:
        with tmp.open("wb") as out:
            async for chunk in request.stream():
                written += len(chunk)
                if written > saves.SAVE_FILE_MAX_BYTES:
                    log.debug("memory-card: upload exceeds size limit")
                    raise HTTPException(status_code=413, detail="memory card exceeds size limit")
                await anyio.to_thread.run_sync(out.write, chunk)
        if written == 0:
            log.debug("memory-card: empty request body")
            raise HTTPException(status_code=400, detail="empty request body")

        # Taken only once the whole body is staged, so a slow upload never
        # holds the lock a launch or a teardown is waiting on.
        with _session_operation("memory-card replace"):
            if not memcard.LOCK.acquire(blocking=False):
                log.warning(
                    "memory-card replace refused: another memory card operation is in progress"
                )
                raise HTTPException(status_code=409, detail="a memory card operation is in progress")
            try:
                _refuse_while_game_running("replace")
                content = await anyio.to_thread.run_sync(tmp.read_bytes)
                result = await anyio.to_thread.run_sync(
                    memcard.replace, card, content, marker, arrange
                )
            finally:
                memcard.LOCK.release()
    except OSError as exc:
        log.error("memory-card: could not stage the upload at %s: %s", tmp, exc)
        raise HTTPException(status_code=500, detail="could not store the memory card")
    finally:
        _unlink_best_effort(tmp)
    if isinstance(result, str):
        log.error("memory-card: could not replace slot 1 at %s: %s", card, result)
        raise HTTPException(status_code=400, detail=result)
    log.info("memory-card: replaced slot 1, %d file(s), %d unread", result.written, len(result.unread))
    return {"status": "ok", "written": result.written, "unread": list(result.unread), "slot": 1}


def check_emulator_alive(reported: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Log once when the open session's emulator has exited on its own.

    Exit code 0 is a clean quit, usually the player leaving from the emulator's
    own menu or quitting the desktop, and is a WARNING. Anything else, a signal
    or an error code, is a crash and an ERROR. Either way the session is left
    with nothing playing.

    Nothing is torn down: the saves the emulator wrote before it went are still
    on disk, and exiting the session from RomM is what dumps and uploads them.
    Skipped while a session operation holds `_SESSION_LOCK`, because exit and
    the state routes stop or restart the emulator on purpose.

    Args:
        reported: The game record already logged, so one crash is one line.
            Matched by identity, not by id: RomM supplies the id and may reuse
            it, while every launch builds a new record.

    Returns:
        The game record logged so far: `reported`, or the current game
        when this call logged it.
    """
    sess = session.SESSION
    game = session.current_game()
    if game is None or game is reported or _SESSION_LOCK.locked():
        return reported
    emulator = game["emulator_obj"]
    if emulator.alive():
        return reported
    rom = game.get("rom") or {}
    log.log(
        logging.WARNING if emulator.exit_code == 0 else logging.ERROR,
        "emulator watch: session %s: %s exited while the session was open (exit code %s, rom %s)%s; "
        "exit the session from RomM to save and upload what it wrote",
        sess["id"],
        emulator.name,
        emulator.exit_code,
        rom.get("name") or game.get("rom_file") or "-",
        emulator.boot_context(),
    )
    return game


async def watch_emulator_forever(interval: float) -> None:
    """Run `check_emulator_alive` every `interval` seconds until cancelled.

    A check that raises is logged as an ERROR once, then at DEBUG until one
    succeeds again.

    Args:
        interval: Seconds between checks.
    """
    reported: Optional[dict[str, Any]] = None
    failing = False
    while True:
        await anyio.sleep(interval)
        try:
            reported = check_emulator_alive(reported)
        except Exception:
            # A watch that dies quietly is worse than none, so it keeps going;
            # a failure that repeats every tick is logged once, not every tick.
            if failing:
                log.debug("emulator watch: check still failing", exc_info=True)
            else:
                log.exception("emulator watch: check failed")
            failing = True
            continue
        if failing:
            log.info("emulator watch: check recovered")
            failing = False


@secret_router.get("/api/session/status")
async def status() -> dict[str, Any]:
    """Report the current session, or that there is none.

    Returns:
        `{"active": False, "last_exit": ...}` when no session exists. Otherwise the session's
        `active` flag, `session_id`, `phase` (`playing`, or `swapping` between
        the two games of a swap), `game_id`, `emulator`, `rom`, `rom_file` and
        `multiplayer` flag, whether the process is `emulator_alive`, the
        emulator's `boot_failed`, `extraction_phase`, `supports_states`,
        `supports_game_swap`, `swap_keeps_state` and `state_slot` signals, `started_at`, the
        controlling `user` and the seated `viewers`. While swapping there is no
        game, so the game fields are None and the flags False. Both shapes
        carry `last_exit`, how the most recent game end of this broker process
        went (an exit or a swap-out), or None before the first one. An active
        session also carries `romm_version` (what the RomM that launched the
        game reported, `unknown` when it could not be learned, None while
        swapping) and `features` (each `compat.FEATURES` name, True when that
        RomM handles it; all True while `romm_version` is None or `unknown`).

    Raises:
        HTTPException: 403 on a bad secret.
    """
    sess = session.SESSION
    if sess is None:
        return {"active": False, "last_exit": session.LAST_OUTCOME}
    game = sess.get("game") or {}
    emulator = game.get("emulator_obj")
    romm_version, features = _romm_report(game)
    return {
        "romm_version": romm_version,
        "features": features,
        "last_exit": session.LAST_OUTCOME,
        "active": sess.get("active", False),
        "session_id": sess["id"],
        "phase": sess.get("phase", session.PHASE_PLAYING),
        "game_id": game.get("game_id"),
        "emulator": game.get("emulator"),
        "rom": game.get("rom"),
        "rom_file": game.get("rom_file"),
        "multiplayer": bool(sess.get("multiplayer")),
        "emulator_alive": emulator.alive() if emulator else False,
        # Set only by emulators with their own boot-verification signal (PCSX2
        # and RPCS3, both via PINE). Passive: RomM decides what to do about it, this
        # route only reports it.
        "boot_failed": emulator.boot_failed if emulator else False,
        # Set while a slow pre-launch extraction (a shadPS4 pkg, or an
        # archive for shadPS4, RPCS3, PPSSPP or ScummVM) or a blocking ROM
        # cache copy (`copying_rom`) is running, else None. Same passive-signal shape as
        # boot_failed: RomM decides what to show, this route only reports it.
        "extraction_phase": emulator.extraction_phase if emulator else None,
        # The emulator class is the authority on what it can do, so RomM reads
        # this rather than keeping its own per-emulator table.
        "supports_states": emulator.supports_states if emulator else False,
        # Every running game can be swapped out for another in the same
        # room; False only while there is no game (the swapping phase).
        "supports_game_swap": emulator is not None,
        # Whether that swap saves a state first; False means the game starts fresh next time.
        "swap_keeps_state": _swap_keeps_state(emulator) if emulator else False,
        # The slot every state route resolves to. There is only one because
        # RomM holds the library of states.
        "state_slot": emulator.state_slot if emulator else None,
        "started_at": sess.get("created_at"),
        "user": sess.get("user"),
        "viewers": [
            {"username": v.get("username"), "user_id": v.get("user_id"),
             "permission": v.get("permission")}
            for v in sess.get("viewers", [])
        ],
    }


def _capability_flags(emulator: Union[Emulator, type[Emulator]]) -> dict[str, bool]:
    """Return the state flags RomM needs to label a game before it runs.

    Args:
        emulator: A launcher instance (no process is started), or a launcher
            class whose flags are plain class attributes.

    Returns:
        `supports_states` and `swap_keeps_state`.
    """
    return {
        "supports_states": bool(emulator.supports_states),
        "swap_keeps_state": _swap_keeps_state(emulator),
    }


@functools.lru_cache(maxsize=1)
def _capabilities() -> dict[str, Any]:
    """Build the capabilities table once; it is static per broker build.

    Returns:
        The `/api/capabilities` response body.
    """
    platforms = {}
    for slug in sorted(retroarch.PLATFORMS):
        inst = retroarch.Retroarch()
        inst.platform = slug
        platforms[slug] = _capability_flags(inst)
    # Every other launcher's flags are class attributes, so read them off the
    # class: constructing one can touch disk (Xemu reads its TOML config).
    # RetroArch's `supports_states` is a property, so it needs an instance.
    emulators = {
        name: _capability_flags(cls() if issubclass(cls, retroarch.Retroarch) else cls)
        for name, cls in REGISTRY.items()
    }
    return {
        "emulators": emulators,
        # RetroArch's state support follows the platform's core (jaguar opts out).
        "retroarch_platforms": platforms,
    }


@secret_router.get("/api/capabilities")
async def capabilities() -> dict[str, Any]:
    """Report what each emulator can do with states, whether or not it is running.

    RomM uses it to mark swap targets that start fresh. RetroArch is listed
    once under `emulators` and again per platform slug, since its state
    support depends on the platform's core.

    Returns:
        `{"emulators": {name: flags}, "retroarch_platforms": {slug: flags}}`,
        each `flags` holding `supports_states` and `swap_keeps_state`.

    Raises:
        HTTPException: 403 on a bad secret.
    """
    return _capabilities()


def _archive_name(name: str) -> str:
    """Return a safe zip basename, rejecting anything with path structure.

    Args:
        name: The archive name as the caller sent it.

    Returns:
        The name unchanged, once it is known to be a bare `.zip` basename.

    Raises:
        HTTPException: 400 when the name has path components, a leading dot or no `.zip` suffix.
    """
    safe = Path(name).name
    if safe != name or not safe.endswith(".zip") or safe.startswith("."):
        log.debug("rejected invalid archive name: %s", name)
        raise HTTPException(status_code=400, detail="invalid archive name")
    return safe


def _export_file(name: str) -> Path:
    """Resolve an archive name to a file inside EXPORT_DIR.

    Args:
        name: The archive's basename.

    Returns:
        The resolved path of the export.

    Raises:
        HTTPException: 400 when the name is unsafe or resolves outside
            EXPORT_DIR; 404 when no such export exists.
    """
    candidate = (settings.EXPORT_DIR / _archive_name(name)).resolve()
    if candidate.parent != settings.EXPORT_DIR.resolve():
        log.warning("export: name %s resolved outside %s", name, settings.EXPORT_DIR)
        raise HTTPException(status_code=400, detail="invalid export name")
    if not candidate.is_file():
        log.debug("export: no such export: %s", name)
        raise HTTPException(status_code=404, detail=f"no such export: {name}")
    return candidate


@secret_router.put("/api/session/imports/{name}")
async def upload_import(
    name: str, request: Request
) -> dict[str, Any]:
    """Take a save archive from the parent and return the path activate wants.

    Activate's save.archive is a container path, but the parent is a separate
    service with only bytes, so it uploads here first and passes back the
    path this returns. Body is the raw zip, matching the exit download.

    Args:
        name: The archive basename to store it under.
        request: The request whose raw body is the zip.

    Returns:
        A dict with `status`, the stored `name`, its container `path` and its `size` in bytes.

    Raises:
        HTTPException: 403 on a bad secret; 400 for an unsafe name; 413 when
            the body exceeds SAVE_FILE_MAX_BYTES; 422 when the body is not a
            zip; 500 when the archive cannot be written.
    """
    safe = _archive_name(name)

    settings.IMPORT_DIR.mkdir(parents=True, exist_ok=True)
    target = settings.IMPORT_DIR / safe
    # Streamed through a temp file rather than buffered: an archive runs to the
    # whole size limit, and the rename is what keeps a half-received upload from
    # ever being handed to activate as a restore source.
    tmp = _scratch_file(safe)
    total = 0
    header = b""
    try:
        with tmp.open("wb") as out:
            async for chunk in request.stream():
                if len(header) < 2:
                    header = (header + chunk)[:2]
                    # Refused on the first bytes, so a huge non-zip body is not
                    # written to disk in full before being rejected.
                    if not b"PK".startswith(header):
                        log.debug("import %s: not a zip", safe)
                        raise HTTPException(status_code=422, detail="archive is not a zip")
                total += len(chunk)
                if total > saves.SAVE_FILE_MAX_BYTES:
                    log.debug("import %s: exceeds size limit", safe)
                    raise HTTPException(status_code=413, detail="archive too large")
                await anyio.to_thread.run_sync(out.write, chunk)
        if header != b"PK":
            log.debug("import %s: not a zip", safe)
            raise HTTPException(status_code=422, detail="archive is not a zip")
        os.replace(tmp, target)
    except HTTPException:
        _unlink_best_effort(tmp)
        raise
    except OSError as exc:
        _unlink_best_effort(tmp)
        log.error("import: could not store %s: %s", safe, exc)
        raise HTTPException(status_code=500, detail="could not store the archive")

    log.info("import stored: %s (%d bytes)", safe, total)
    return {"status": "stored", "name": safe, "path": str(target), "size": total}


@secret_router.get("/api/session/exports")
async def list_exports() -> dict[str, Any]:
    """List the save archives sitting on disk, newest first.

    Returns:
        A dict with `exports`, a list of entries each carrying `name`, `size` and `mtime`.

    Raises:
        HTTPException: 403 on a bad secret.
    """
    if not settings.EXPORT_DIR.is_dir():
        return {"exports": []}
    items = []
    for p in settings.EXPORT_DIR.glob("*.zip"):
        try:
            st = p.stat()
        except OSError as exc:
            log.debug("list_exports: skipping %s, could not stat: %s", p, exc)
            continue
        items.append({"name": p.name, "size": st.st_size, "mtime": st.st_mtime})
    items.sort(key=lambda i: i["mtime"], reverse=True)
    return {"exports": items}


@secret_router.get("/api/session/exports/{name}")
async def download_export(
    name: str
) -> FileResponse:
    """Hand an archive to the parent on request.

    Pulling covers the two cases the exit push cannot: dev mode, where the
    upload is disabled and the archive only ever lands here, and a failed
    upload, where it is the sole remaining copy of the save data.

    Args:
        name: The archive basename.

    Returns:
        The archive as a zip download.

    Raises:
        HTTPException: 403 on a bad secret; 400 for an unsafe name; 404 when no such export exists.
    """
    path = _export_file(name)
    return FileResponse(path, media_type="application/zip", filename=path.name)


@secret_router.delete("/api/session/exports/{name}")
async def delete_export(
    name: str
) -> dict[str, str]:
    """Drop an archive once the parent has stored it.

    Args:
        name: The archive basename.

    Returns:
        A dict with `status` and the deleted `name`.

    Raises:
        HTTPException: 403 on a bad secret; 400 for an unsafe name; 404 when no such export exists.
    """
    path = _export_file(name)
    await anyio.to_thread.run_sync(path.unlink)
    log.info("export collected and removed: %s", path.name)
    return {"status": "deleted", "name": path.name}


@router.get("/api/session/context")
async def context(
    token: Optional[str] = Query(default=None),
    invite: Optional[str] = Query(default=None),
) -> dict[str, Any]:
    """Resolve an arriving token into the caller's role, for the frontend bootstrap.

    A seat token identifies someone already in the session. An invite token
    identifies a shareable link instead: the arrival is seated on the spot and
    handed the new seat's token as `userToken`, which is what the room keeps
    for the rest of its stay (and across its own reloads) so one person does
    not take a seat per visit.

    Args:
        token: The seat token from the landing URL, if the caller has one.
        invite: The invite token from a shared link, used when `token` is absent.

    Returns:
        The room's bootstrap context: `sessionId`, `userRole` (`controller` or
        `viewer`), `userToken`, `userPublicId` (the caller's own non-sensitive
        id, for cross-referencing itself in `state_update` broadcasts),
        `userPermission`, `username`, `gameName`, `controllerName`,
        `multiplayer`, `emulator` (the running emulator's name, None between
        the games of a swap; the room shows its menu button for `retroarch`
        only), `phase` (`playing` or `swapping`), `supportsSettingsReset`
        (whether the emulator has core options the room can reset; False
        between games), `settingsResetPending` (whether a reset is waiting for
        the next launch), `rommVersion` and `features` (as `romm_version` and
        `features` on status) and the stream `iframeSrc`.

    Raises:
        HTTPException: 409 when no session is active, or when an invite arrival
            lands while another session operation is in flight; 401 when
            neither token is given or the one given is unknown; 429 when an
            invite arrival finds the room already at its seat cap.
    """
    sess = session.SESSION
    if sess is None or not sess.get("active"):
        log.debug("context refused: no active session")
        raise HTTPException(status_code=409, detail="no active session")
    if not token and invite:
        permission = session.find_invite(invite)
        if permission is None:
            log.warning("context: invalid or expired invite token")
            raise HTTPException(status_code=401, detail="invalid invite")
        viewer, _ = await _mint_viewer(permission, None)
        token = viewer["token"]
        log.info("seated an arrival from the %s invite link", permission)
    if not token:
        log.warning("context: request carried neither a token nor an invite")
        raise HTTPException(status_code=401, detail="missing token")

    role = None
    permission = "participant"
    username = None

    if _ct_eq(token, sess["controller_token"]):
        role = "controller"
        username = (sess.get("user") or {}).get("display_name") or (
            sess.get("user") or {}
        ).get("username")
    else:
        viewer = session.find_viewer(token)
        if viewer is not None:
            role = "viewer"
            permission = viewer.get("permission", "participant")
            username = viewer.get("username")

    if role is None:
        log.warning("context: unknown token presented (session %s)", sess["id"])
        raise HTTPException(status_code=401, detail="invalid token")

    log.debug("context: resolved %s as %s (session %s)", role, username, sess["id"])
    game = sess.get("game")
    emulator: Optional[Emulator] = game["emulator_obj"] if game else None
    romm_version, features = _romm_report(sess.get("game"))
    supports_reset = bool(emulator is not None and emulator.supports_settings_reset)
    reset_pending = supports_reset and await anyio.to_thread.run_sync(
        emulator.settings_reset_pending
    )
    return {
        "sessionId": sess["id"],
        "userRole": role,
        "userToken": token,
        "userPublicId": session.public_id_for(token),
        "userPermission": permission if role == "viewer" else "participant",
        "username": username,
        "gameName": _game_name(sess.get("game")),
        "controllerName": (sess.get("user") or {}).get("display_name") or "Controller",
        "multiplayer": bool(sess.get("multiplayer")),
        "emulator": emulator.name if emulator is not None else None,
        "phase": sess.get("phase", session.PHASE_PLAYING),
        "supportsSettingsReset": supports_reset,
        "rommVersion": romm_version,
        "features": features,
        "settingsResetPending": bool(reset_pending),
        # Relative to the page base; the token rides the fragment, which the
        # selkies client reads and no request line carries.
        "iframeSrc": f"stream/#token={token}",
    }
