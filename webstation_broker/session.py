"""Single-session state and room fanout.

The container hosts exactly one play session at a time, so session and room
state are module globals.
"""

import asyncio
import hmac
import logging
import re
import secrets
import time
from typing import TYPE_CHECKING, Any, Optional, Union

from starlette.websockets import WebSocket

from . import selkies, settings

if TYPE_CHECKING:
    from .emulators.base import Emulator

log = logging.getLogger(__name__)

SESSION: Optional[dict[str, Any]] = None
"""The active room, or None.

A room outlives the games played in it: an in-session game swap ends one game
and launches the next under the same room, so the seats, invites and stream
tokens survive it. The room's fields sit at the top level and the running
game's under `game`, which is None between a swap-out and its swap-in.

Shape:

```
{
  "id", "active", "created_at", "user": {...}, "multiplayer": bool,
  "controller_token", "controller_public_id",
  "invites": {"participant": str, "readonly": str},
  "viewers": [{"token","public_id","user_id","anonymous","last_seen","slot",
               "mk_control","username","permission"}...],
  "controller_slot", "mk_owner_token", "designated_speaker",
  "phase": "playing" | "swapping", "game_seq": int,
  "game": {
    "game_id", "emulator": "pcsx2", "rom": {...}, "rom_file": str | None,
    "save": {...} | None, "callback": {...} | None,
    "save_baseline": float, "emulator_obj": Emulator,
  } | None,
}
```

`id` is the room id RomM assigned and never changes for the room's life.
`game_id` names one game in it: the first game's `game_id` is the room id,
and the n-th game swapped in after it is `<room id>-g<n>`.

`token` is each seat's bearer credential; `public_id` is a non-sensitive
stand-in safe to broadcast to the room in its place (see `broadcast_state`).
"""

PHASE_PLAYING = "playing"
"""A game is running in the room."""

PHASE_SWAPPING = "swapping"
"""The room's last game has been saved and stopped and the next is not up yet."""

LAST_EXIT: Optional[dict[str, Any]] = None
"""What is left of the game that just ended: `{"id", "rom", "emulator_obj"}`.

`id` is that game's `game_id`. RomM files the exit state in its library after
the teardown has answered, and pulls a swapped-out game's state before the
next one is swapped in, so the emulator that captured it has to outlive the
game for the read routes to find the file. Dropped at the next launch.
"""

LAST_OUTCOME: Optional[dict[str, Any]] = None
"""How the last exit of this broker process ended.

`{"session_id", "game_id", "ended_at", "duration_s", "state_saved",
"dump_error", "upload", "archive_path"}`, where `upload` is the exit report's
upload mode. A swap-out counts as an exit; an exit between two games of a
swap has no game to record and leaves this as the swap-out wrote it.

Unlike `LAST_EXIT` it survives the next activate, so a save archive that never
reached RomM stays visible on the status route until another exit replaces it.
None until the first exit of this broker process.
"""

SESSION_END_FLUSH_WAIT = 2.0
"""Seconds the `session_ended` notice gets to reach each member before its socket closes."""

KEYFRAME_REQUEST_GAP = 1.0
"""Minimum seconds between two keyframe requests to the same member."""

ROOM: dict[str, Any] = {"controller": None, "viewers": {}, "cooldowns": {}}
"""Live websocket connections for the room.

`controller` is the controller's connection info dict (or None while offline),
`viewers` maps each online viewer's token to its connection info dict, and
`cooldowns` tracks per-token rate limits.
"""

PUBLIC_ID_HEX_CHARS = 8
"""Fixed width, in ASCII characters, of every public id the broker mints.

The room's binary media frames carry the sender's id in a prefix of exactly
this width and read the frame type from the byte straight after it (see
`room.MEDIA_ID_BYTES`), so an id of any other length would put every frame's
type byte at the wrong offset for every recipient.
"""

SEAT_RECLAIM_GRACE_SECONDS = 60.0
"""How long a seat is protected from reclaim after its `last_seen` was stamped.

`last_seen` is stamped when the seat is minted and again when its socket
drops, so the same window covers the gap before a freshly invited browser has
finished loading and the gap a reload leaves behind. Without it a burst of
joins at the cap keeps reclaiming seats handed out seconds earlier, and every
arrival evicts the one before it instead of anybody getting in.
"""


def new_public_id() -> str:
    """Mint a broadcast-safe id at the width the room's media wire format assumes.

    Returns:
        A hex id exactly `PUBLIC_ID_HEX_CHARS` characters wide.
    """
    return secrets.token_hex(PUBLIC_ID_HEX_CHARS // 2)


def _session_id(raw: object) -> str:
    """Reduce a caller-supplied id to what is safe in the export filename.

    The exit archive is named after the session, and the export routes reject
    anything with path structure in it, so an id carrying a slash or a dot
    would produce an archive the parent could never fetch back.

    Args:
        raw: The `session_id` from the activate payload, of any type or None.

    Returns:
        `raw` stringified and stripped to `[A-Za-z0-9_-]`, at most 64
        characters, or a fresh random hex id when nothing is left.
    """
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "", str(raw or ""))[:64]
    return cleaned or secrets.token_hex(8)


def _game_id(room_id: str, seq: int) -> str:
    """Name the `seq`-th game of a room.

    Args:
        room_id: The room's id.
        seq: 0 for the game the room was opened with, then 1, 2, ... for each
            game swapped in after it.

    Returns:
        `room_id` itself for the first game, else `<room_id>-g<seq>`; both are
        safe in an export filename because `room_id` already is.
    """
    return room_id if seq == 0 else f"{room_id}-g{seq}"


def new_game(payload: dict[str, Any], emulator_obj: "Emulator", rom_file: Optional[str]) -> dict[str, Any]:
    """Put a fresh game into the active room, built from a launch payload.

    `LAST_EXIT` is dropped first, so the previous game's state is never served under this game's rom.

    Args:
        payload: The activate or swap-in request body; `emulator` is required,
            `rom`, `save` and `callback` are optional.
        emulator_obj: The emulator instance driving this game.
        rom_file: The resolved path of the ROM file being played, or None for a
            game with nothing to boot from.

    Returns:
        The new game dict, which is also stored in `SESSION["game"]`.
    """
    global LAST_EXIT
    LAST_EXIT = None
    seq = SESSION.get("game_seq", -1) + 1
    SESSION["game_seq"] = seq
    game = {
        "game_id": _game_id(SESSION["id"], seq),
        "emulator": payload["emulator"],
        "rom": payload.get("rom") or {},
        "rom_file": rom_file,
        "save": payload.get("save"),
        "callback": payload.get("callback"),
        "save_baseline": time.time(),
        "emulator_obj": emulator_obj,
    }
    SESSION["game"] = game
    SESSION["phase"] = PHASE_PLAYING
    return game


def new_session(
    payload: dict[str, Any], emulator_obj: "Emulator", rom_file: Optional[str]
) -> dict[str, Any]:
    """Replace the module-level session with a fresh room playing the activated game.

    The controller starts with gamepad 1 and mouse/keyboard control; the viewer
    list starts empty and the save baseline is the moment of creation.

    Args:
        payload: The activate request body; `emulator` is required, the rest
            (`session_id`, `user`, `rom`, `save`, `callback`, `multiplayer`) is
            optional.
        emulator_obj: The emulator instance driving the first game.
        rom_file: The resolved path of the ROM file being played, or None for a
            session with nothing to boot from (a resumed state, or an emulator
            launched without a ROM). Only ever read back out for the status
            routes to report.

    Returns:
        The new session dict, which is also stored in `SESSION`.
    """
    global SESSION
    SESSION = {
        "id": _session_id(payload.get("session_id")),
        "active": True,
        "created_at": time.time(),
        "user": payload.get("user") or {},
        "multiplayer": bool(payload.get("multiplayer")),
        "controller_token": secrets.token_urlsafe(16),
        "controller_public_id": new_public_id(),
        "viewers": [],
        # Reusable invite tokens by permission, minted on first request. One
        # link per role is what a host hands round; each arrival on it takes
        # its own seat.
        "invites": {},
        # The controller starts with gamepad 1.
        "controller_slot": 1,
        "mk_owner_token": None,
        "designated_speaker": None,
        "phase": PHASE_PLAYING,
        "game_seq": -1,
        "game": None,
    }
    new_game(payload, emulator_obj, rom_file)
    return SESSION


def current_game() -> Optional[dict[str, Any]]:
    """Return the game running in the active room.

    Returns:
        The game dict, or None when there is no active room or the room is
        between a swap-out and its swap-in.
    """
    if SESSION is None or not SESSION.get("active"):
        return None
    return SESSION.get("game")


def drop_game() -> None:
    """Take a game that never came up out of the room, leaving nothing to read back.

    For a swap-in whose launch failed: the room stays in the swapping phase so
    the host can pick again or exit, and there is no state of this game to serve.
    """
    if SESSION is not None:
        SESSION["game"] = None
        SESSION["phase"] = PHASE_SWAPPING


def is_swapping() -> bool:
    """Whether the active room is between a swap-out and its swap-in.

    Returns:
        True when a room is active, in the swapping phase and has no game.
    """
    return (
        SESSION is not None
        and bool(SESSION.get("active"))
        and SESSION.get("phase") == PHASE_SWAPPING
        and SESSION.get("game") is None
    )


def retire_game(swapping: bool = False) -> None:
    """End the room's game, keeping what the state routes still have to answer with.

    Exit and swap-out capture a state and then stop the emulator, but RomM only
    asks for that state once the teardown has replied, so the emulator is kept
    in `LAST_EXIT` for the read routes. Nothing here can be played, written to
    or resumed. The room itself stays.

    Args:
        swapping: Leave the room in the swapping phase, waiting for the next game.
    """
    global LAST_EXIT
    if SESSION is None:
        return
    if swapping:
        SESSION["phase"] = PHASE_SWAPPING
    game = SESSION.get("game")
    if game is not None:
        LAST_EXIT = {
            "id": game["game_id"],
            "rom": game.get("rom") or {},
            "emulator_obj": game["emulator_obj"],
        }
    SESSION["game"] = None


def retire_session() -> None:
    """End the room and its game, keeping what the state routes still have to answer with.

    See `retire_game` for what is kept of the game.
    """
    global SESSION
    retire_game()
    SESSION = None


def find_viewer(token: str) -> Optional[dict[str, Any]]:
    """Look up a viewer entry in the active session by its token.

    Args:
        token: The viewer's streaming token.

    Returns:
        The viewer dict, or None when there is no session or no viewer holds
        that token.
    """
    if SESSION is None:
        return None
    # Constant-time, like every other credential check here; bytes for the
    # same non-ASCII reason as `find_invite`.
    presented = token.encode("utf-8", "replace")
    return next(
        (
            v
            for v in SESSION.get("viewers", [])
            if hmac.compare_digest(v["token"].encode("utf-8"), presented)
        ),
        None,
    )


def public_id_for(token: str) -> Optional[str]:
    """Resolve a seat's real token to the non-sensitive id safe to broadcast for it.

    Args:
        token: A controller or viewer token already known to be valid.

    Returns:
        The matching public id, or None when there is no session or no seat
        holds that token.
    """
    if SESSION is None:
        return None
    if SESSION.get("controller_token") == token:
        return SESSION.get("controller_public_id")
    viewer = find_viewer(token)
    return viewer.get("public_id") if viewer else None


def resolve_public_id(public_id: Optional[str]) -> Optional[str]:
    """Resolve a broadcast-safe public id back to the seat's real token.

    The inverse of `public_id_for`, used to translate a room-management
    target (e.g. who a gamepad slot goes to) that a client can only name by
    its public id back into the token the rest of the session logic keys on.

    Args:
        public_id: The publicId a client sent to name a room member, or None.

    Returns:
        The matching seat token, or None when there is no session, no seat
        holds that public id, or `public_id` is None.
    """
    if SESSION is None or public_id is None:
        return None
    if SESSION.get("controller_public_id") == public_id:
        return SESSION["controller_token"]
    for v in SESSION.get("viewers", []):
        if v.get("public_id") == public_id:
            return v["token"]
    return None


def invite_token(permission: str) -> str:
    """Return the session's shareable invite token for a permission, minting it on first use.

    The token identifies the session and the permission, not a person: every
    arrival on it is seated separately by `add_viewer`, so the same link can go
    to any number of friends and stays valid until the session ends.

    Args:
        permission: The permission the link grants, `participant` or `readonly`.

    Returns:
        The invite token for that permission.
    """
    invites = SESSION.setdefault("invites", {})
    if permission not in invites:
        invites[permission] = secrets.token_urlsafe(16)
    return invites[permission]


def find_invite(token: str) -> Optional[str]:
    """Resolve an invite token to the permission it grants.

    Args:
        token: The `invite` query parameter from a landing URL.

    Returns:
        The permission, or None when no session is active or the token is unknown.
    """
    if SESSION is None:
        return None
    # Bytes, not str: compare_digest raises on a non-ASCII str, which would
    # turn a junk invite into a 500. Same comparison as `api._ct_eq`, which
    # this module can't import without a cycle.
    presented = token.encode("utf-8", "replace")
    for permission, minted in SESSION.get("invites", {}).items():
        if hmac.compare_digest(minted.encode("utf-8"), presented):
            return permission
    return None


def _release_seat(token: str) -> Optional[dict[str, Any]]:
    """Drop a removed seat's rate-limit cooldowns and role, and detach its live connection.

    Called for a seat leaving `SESSION["viewers"]` outside the normal disconnect
    path (a same-user rejoin replacing it, or the reclaim of a stale seat), both
    of which can happen while the seat still holds the speaker or MK role from
    the unvalidated set_designated_speaker/assign_mk actions, or a cooldowns
    entry, both cleared here. A rejoin can also evict a seat whose socket is
    still connected (a second tab, a reload racing the old tab's close): that
    connection is detached from `ROOM["viewers"]` here, synchronously, so
    nothing can look it up as the seat's connection anymore, but closing it is
    left to the caller. It must stay a synchronous pop rather than an awaited
    close here, since add_viewer's cap check right after this needs the whole
    admission decision to run without yielding control, or a concurrent join
    could interleave mid-decision and seat past the cap.

    Args:
        token: The removed seat's token.

    Returns:
        The token's live connection info, for the caller to close, or None if
        it had none.
    """
    ROOM["cooldowns"].pop(token, None)
    if SESSION.get("designated_speaker") == token:
        SESSION["designated_speaker"] = None
    if SESSION.get("mk_owner_token") == token:
        SESSION["mk_owner_token"] = None
    return ROOM["viewers"].pop(token, None)


async def add_viewer(permission: str, user: Optional[dict[str, Any]] = None) -> Optional[dict[str, Any]]:
    """Mint a viewer token and add the viewer to the active session.

    A re-join by the same user (matched by id, else username) replaces the old
    entry and invalidates its token. If that old seat still has a live room
    connection (a second tab, a reload racing the first tab's close), that
    connection is force-closed rather than left running on a token nothing
    recognizes anymore. The close is deferred until every seat has already
    been decided (see `_release_seat`), so it never interleaves with a
    concurrent join's own admission decision.

    Args:
        permission: The viewer's permission level, e.g. `readonly`.
        user: The joining user's details (`id`, `display_name`, `username`), or
            None for an anonymous viewer who gets a generated username.

    Returns:
        The new viewer dict: `{"token", "public_id", "user_id", "anonymous",
        "last_seen", "slot", "mk_control", "username", "permission"}`. None when the
        session is at `settings.MAX_ROOM_VIEWERS` seats and none of them can
        be reclaimed: every seat is either a named user, an anonymous seat
        that is still connected, or one whose `last_seen` is still inside
        `SEAT_RECLAIM_GRACE_SECONDS`.
    """
    import random

    user = user or {}
    username = user.get("display_name") or user.get("username")
    anonymous = user.get("id") is None and not username

    def _same_user(v: dict[str, Any]) -> bool:
        """Whether viewer entry `v` belongs to the user now joining."""
        if user.get("id") is not None and v.get("user_id") is not None:
            return v["user_id"] == user["id"]
        return bool(username) and v.get("username") == username

    to_close: list[dict[str, Any]] = []

    replaced = [v for v in SESSION.get("viewers", []) if _same_user(v)]
    SESSION["viewers"] = [v for v in SESSION.get("viewers", []) if not _same_user(v)]
    # A rejoining seat's old token is invalidated above but was never
    # disconnected, so it can still hold the speaker/MK role or a cooldowns
    # entry that would otherwise dangle on a token nothing can use anymore,
    # and its socket, if still open, is still relaying room traffic.
    for old in replaced:
        live = _release_seat(old["token"])
        if live is not None:
            to_close.append(live)

    if len(SESSION["viewers"]) >= settings.MAX_ROOM_VIEWERS:
        # A seat lives for the whole session by design (its invite link stays
        # valid after the tab closes), so an anonymous arrival never frees its
        # own slot on disconnect. Reclaim the anonymous seat idle longest
        # rather than treat every seat ever minted as permanent. "anonymous"
        # is fixed at creation from the same fields _same_user matches on, so
        # a later self-chosen nickname can't exempt a seat from reclaim.
        # A seat is only idle once it has been out of touch for the grace
        # window: a seat minted seconds ago has an unconnected browser still
        # loading behind it, and reclaiming that is indistinguishable from
        # reclaiming one whose user left an hour ago.
        online_tokens = set(ROOM.get("viewers", {}).keys())
        now = time.time()
        reclaimable = [
            v
            for v in SESSION["viewers"]
            if v.get("anonymous")
            and v["token"] not in online_tokens
            and now - v.get("last_seen", 0.0) >= SEAT_RECLAIM_GRACE_SECONDS
        ]
        stale = min(reclaimable, key=lambda v: v["last_seen"], default=None)
        if stale is None:
            log.warning(
                "session: refusing new viewer, room is at its %d-seat cap",
                settings.MAX_ROOM_VIEWERS,
            )
            return None
        log.info(
            "session: reclaiming disconnected anonymous seat %r for a new arrival",
            stale.get("username"),
        )
        SESSION["viewers"].remove(stale)
        # The reclaimable filter above already proved stale's token is offline,
        # so if it still holds the speaker or MK role that role has to be
        # cleared here. It never has a live connection to close.
        _release_seat(stale["token"])

    viewer = {
        "token": secrets.token_urlsafe(16),
        "public_id": new_public_id(),
        "user_id": user.get("id"),
        "anonymous": anonymous,
        "last_seen": time.time(),
        "slot": None,
        "mk_control": False,
        "username": username or f"User-{random.randint(100, 999)}",
        "permission": permission,
    }
    SESSION.setdefault("viewers", []).append(viewer)

    # Deferred until every seat's admission is fully decided above, so an
    # awaited close can't yield control mid-decision to a concurrent join.
    for conn in to_close:
        try:
            await conn["websocket"].close(code=1008)
        except Exception:
            log.debug("room socket for a released seat was already gone")

    return viewer


def _room_connections() -> list[dict[str, Any]]:
    """List every live room connection, the controller's first.

    Returns:
        The connection-info dicts currently registered in `ROOM`.
    """
    connections = []
    if ROOM.get("controller"):
        connections.append(ROOM["controller"])
    connections.extend(ROOM.get("viewers", {}).values())
    return connections


async def broadcast_to_room(payload: dict[str, Any]) -> None:
    """Queue a JSON message for every connected room member.

    Each member's outbox sends it on its own time, so a member whose
    connection is backed up delays nobody but itself (see `outbox`).

    Args:
        payload: The JSON-serializable message, normally carrying a `type` key.
    """
    for conn in _room_connections():
        conn["outbox"].send_json(payload)


async def broadcast_binary_to_room(payload: bytes, sender_ws: WebSocket) -> None:
    """Queue a binary media frame for every connected room member except its sender.

    Runs inline in the sender's receive loop, so it never waits on a recipient.

    Args:
        payload: The raw frame in the room's binary wire format.
        sender_ws: The websocket the frame arrived on; it is skipped.
    """
    for conn in _room_connections():
        if conn["websocket"] is not sender_ws:
            conn["outbox"].send_media(payload)


def request_keyframe(media_id: bytes) -> None:
    """Ask the member streaming under `media_id` to encode its next video frame as a keyframe.

    Called by a recipient's outbox after it dropped one of that member's video
    frames. Requests to one member are spaced `KEYFRAME_REQUEST_GAP` apart,
    since keyframes are the largest frames and would add to the congestion.

    Args:
        media_id: The sender's per-connection media id, as stamped on its frames.
    """
    now = time.monotonic()
    for conn in _room_connections():
        if conn.get("public_id", "").encode("ascii") != media_id:
            continue
        if now - conn.get("keyframe_requested_at", float("-inf")) < KEYFRAME_REQUEST_GAP:
            return
        conn["keyframe_requested_at"] = now
        conn["outbox"].send_json({"type": "keyframe_request"})
        return


def _media_state(conn: Optional[dict[str, Any]]) -> dict[str, bool]:
    """Read whether a member's microphone and camera are on.

    Args:
        conn: The member's room connection, or None while they are offline.

    Returns:
        The `mic` and `camera` flags for the member's `state_update` entry.
    """
    conn = conn or {}
    return {"mic": bool(conn.get("mic")), "camera": bool(conn.get("camera"))}


async def broadcast_state() -> None:
    """Broadcast a `state_update` describing every room member to the room.

    The controller is listed first, then each viewer with its online status
    and mouse/keyboard ownership. Members are identified by `publicId`, a
    non-sensitive stand-in for their seat token: broadcasting the real token
    would hand every room member, including anonymous viewers, the bearer
    credential needed to reconnect as (or impersonate) anyone else. While a
    member is connected its `mediaId`, the per-connection id its live socket
    tags binary media frames with, is included too, and `mic` and `camera`
    say whether it last reported them on. Does nothing when there is no
    session.

    Each entry is assembled field by field rather than copied from the seat:
    everyone in the room reads this, so a seat's RomM `user_id` and the
    bookkeeping the room has no use for stay on the server side.
    """
    if SESSION is None:
        return
    controller_name = (SESSION.get("user") or {}).get("display_name") or "Controller"
    controller_info = {
        "publicId": SESSION["controller_public_id"],
        "username": controller_name,
        "slot": SESSION.get("controller_slot"),
        "online": ROOM.get("controller") is not None,
        "has_mk": (SESSION.get("mk_owner_token") == SESSION["controller_token"])
        or (SESSION.get("mk_owner_token") is None),
        "permission": "controller",
        "mediaId": ROOM["controller"]["public_id"] if ROOM.get("controller") else None,
        **_media_state(ROOM.get("controller")),
    }
    users = [controller_info]
    for v in SESSION.get("viewers", []):
        conn = ROOM.get("viewers", {}).get(v["token"])
        users.append(
            {
                "publicId": v.get("public_id"),
                "username": v.get("username"),
                "slot": v.get("slot"),
                "permission": v.get("permission"),
                "has_mk": SESSION.get("mk_owner_token") == v["token"],
                "online": conn is not None,
                "mediaId": conn.get("public_id") if conn else None,
                **_media_state(conn),
            }
        )
    await broadcast_to_room(
        {
            "type": "state_update",
            "viewers": users,
            "designated_speaker": public_id_for(SESSION["designated_speaker"])
            if SESSION.get("designated_speaker")
            else None,
        }
    )


def held_slots(value: Any) -> list[int]:
    """List the gamepad slots a seat's `slot` holds.

    A seat holds none (None), one (a number), or several (a list), which
    selkies gives the seat's local pads in turn, the first pad the first slot.

    Args:
        value: A seat's `slot`, or the session's `controller_slot`.

    Returns:
        The slot numbers in order, empty for none.
    """
    items = value if isinstance(value, list) else [value]
    # bool is an int subclass, and True would otherwise read as gamepad 1.
    return [s for s in items if isinstance(s, int) and not isinstance(s, bool)]


def slot_value(slots: list[int]) -> Union[int, list[int], None]:
    """Shape `slots` the way a seat and the token map keep them.

    Args:
        slots: Slot numbers, as `held_slots` returns them.

    Returns:
        None for none, the number for one (what selkies has always read), and
        the list for several.
    """
    if not slots:
        return None
    return slots[0] if len(slots) == 1 else list(slots)


def gamepads_text(slots: list[int]) -> str:
    """Name slots for a room notice: "Gamepad 3", "Gamepads 3 and 4".

    Args:
        slots: One or more slot numbers.

    Returns:
        The phrase naming them.
    """
    if len(slots) == 1:
        return f"Gamepad {slots[0]}"
    return f"Gamepads {', '.join(str(s) for s in slots[:-1])} and {slots[-1]}"


def _slot_holders() -> list[tuple[dict[str, Any], str, str, str]]:
    """List every member that can hold gamepad slots.

    Returns:
        `(record, key, name, token)` for each: the controller's slots live
        under the session's `controller_slot`, a viewer's under its own
        `slot`. Empty when there is no session.
    """
    if SESSION is None:
        return []
    holders = [(SESSION, "controller_slot", "Controller", SESSION["controller_token"])]
    for v in SESSION.get("viewers", []):
        holders.append((v, "slot", v.get("username", "Unnamed"), v["token"]))
    return holders


def _take_slot(slot: int, keep: Optional[str] = None) -> list[str]:
    """Take a gamepad slot from whoever holds it, other than the member `keep`.

    Args:
        slot: The slot to free.
        keep: Token of a member to leave it with, or None.

    Returns:
        The room notices saying who lost it.
    """
    notices = []
    for record, key, name, token in _slot_holders():
        held = held_slots(record.get(key))
        if slot in held and token != keep:
            held.remove(slot)
            record[key] = slot_value(held)
            notices.append(f"{name} was unassigned from Gamepad {slot}.")
    return notices


async def _tell_room_slots(notices: list[str]) -> None:
    """Broadcast a `gamepad_change` notification for each change, then the state.

    The room is told even after a push selkies refused: the notification
    describes what the session now holds, and the next successful push carries
    the whole map, so nothing here is worth leaving the room's view of itself
    out of step with the broker's over.

    Args:
        notices: The messages to broadcast.
    """
    for msg in notices:
        await broadcast_to_room(
            {"type": "gamepad_change", "message": msg, "timestamp": int(time.time() * 1000)}
        )
    await broadcast_state()


async def handle_assign_slot(viewer_token: Optional[str], slot: Optional[int]) -> None:
    """Give a room member a gamepad slot beside those it holds, or take them all away.

    A slot can only be held by one member, so whoever held it before loses it
    first. A member holding several plays one with each of its local
    controllers, in slot order: selkies gives a token's list of slots to the
    page's pads in turn. The new token map is pushed to selkies and a
    `gamepad_change` notification is broadcast for every change made, followed
    by a state update. Unknown tokens are logged and ignored.

    Args:
        viewer_token: The token of the member to change; the controller's own
            token targets the controller.
        slot: The gamepad slot to add, or None to take every slot away.
    """
    target = next((h for h in _slot_holders() if h[3] == viewer_token), None)
    if target is None:
        if SESSION is not None:
            log.warning("assign_slot for unknown token")
        return
    record, key, name, _ = target
    held = held_slots(record.get(key))

    notices = []
    if slot is None:
        record[key] = None
        if held:
            notices.append(f"{name} was unassigned from {gamepads_text(held)}.")
    elif slot not in held:
        notices = _take_slot(slot, keep=viewer_token)
        record[key] = slot_value(sorted(held + [slot]))
        notices.append(f"Gamepad {slot} was assigned to {name}.")
    if not await selkies.push_tokens(SESSION):
        log.error(
            "session %s: selkies kept the old token map, gamepad slot %s for %r is not live yet",
            SESSION["id"],
            slot,
            name,
        )
    await _tell_room_slots(notices)


async def handle_release_slot(slot: int) -> None:
    """Return a gamepad slot to the tray from whoever holds it.

    Its holder keeps any other slot it has. Nothing is pushed when nobody held
    it.

    Args:
        slot: The slot to free.
    """
    notices = _take_slot(slot)
    if not notices:
        return
    if not await selkies.push_tokens(SESSION):
        log.error(
            "session %s: selkies kept the old token map, gamepad slot %s is still held",
            SESSION["id"],
            slot,
        )
    await _tell_room_slots(notices)


async def handle_assign_mk(target_token: Optional[str]) -> None:
    """Hand mouse and keyboard control to a room member.

    The controller's own token and None both mean control returns to the
    controller. A no-op when the target already holds it; otherwise the token
    map is pushed to selkies and an `mk_change` notification and a state update
    are broadcast. A push selkies refuses is logged, since input keeps routing
    by the map it already has until some later push lands.

    Args:
        target_token: The token of the viewer to receive control, or None (or
            the controller's token) to give it back to the controller.
    """
    if SESSION is None:
        return
    if target_token == SESSION["controller_token"]:
        target_token = None
    if SESSION.get("mk_owner_token") == target_token:
        return
    SESSION["mk_owner_token"] = target_token

    username = "Controller"
    if target_token:
        for v in SESSION.get("viewers", []):
            if v["token"] == target_token:
                username = v.get("username", "User")
                break

    if not await selkies.push_tokens(SESSION):
        log.error(
            "session %s: selkies kept the old token map, mouse and keyboard control "
            "is still routed to whoever held it before %r",
            SESSION["id"],
            username,
        )
    await broadcast_to_room(
        {
            "type": "mk_change",
            "message": f"Mouse & Keyboard control assigned to {username}.",
            "timestamp": int(time.time() * 1000),
        }
    )
    await broadcast_state()


async def notify_session_ended() -> None:
    """Tell the room the session has ended, then close and forget every connection.

    Forgetting a socket does not end it: the handler behind it stays parked in
    `receive()` forever, so every connection of every ended session would
    survive as a live socket and a running task. Each one is detached from
    `ROOM` first and closed after, which also means a handler waking on the
    close finds itself already replaced and skips its per-member cleanup: the
    seat, role and token-map releases it would do are moot against a session
    being torn down, and its departure notice would go to a room that has
    already been told the whole session ended. Broadcasts only queue, so the
    notice is given up to `SESSION_END_FLUSH_WAIT` to go out before the
    sockets close under it.
    """
    await broadcast_to_room({"type": "session_ended"})
    connections = _room_connections()
    ROOM["controller"] = None
    ROOM["viewers"] = {}
    ROOM["cooldowns"] = {}
    await asyncio.gather(
        *(conn["outbox"].flush(SESSION_END_FLUSH_WAIT) for conn in connections)
    )
    await asyncio.gather(*(_close_at_session_end(conn) for conn in connections))


async def _close_at_session_end(conn: dict[str, Any]) -> None:
    """Close one room socket, giving up after `outbox.CLOSE_WAIT` on one that cannot take it.

    Args:
        conn: The room connection to close.
    """
    from . import outbox

    try:
        await asyncio.wait_for(conn["websocket"].close(code=1000), outbox.CLOSE_WAIT)
    except TimeoutError:
        log.debug(
            "session: room socket for %r did not close within %gs at session end",
            conn.get("username"),
            outbox.CLOSE_WAIT,
        )
    except Exception as exc:
        log.debug(
            "session: room socket for %r was already gone at session end: %s",
            conn.get("username"),
            exc,
        )
