"""Send one X11 window a WM_DELETE_WINDOW close request.

This is what a window manager's Close action does: a `WM_PROTOCOLS`
ClientMessage carrying `WM_DELETE_WINDOW`, sent straight to the client window.
SDL turns it into SDL_QUIT. xdotool cannot send it (`windowclose` is a raw
XDestroyWindow, `windowquit` asks the window manager through
`_NET_CLOSE_WINDOW`, which selkies-wm does not handle), so it is done here with
libX11 through ctypes, stdlib only.

Run it as a script, not in the broker's own process: `python -I x11_close.py
<window id>` with DISPLAY set. Xlib's default error handler exits the process
on an X error such as BadWindow, and that has to end this child, not the broker.
Exit status 0 means the event was sent and flushed.
"""

import ctypes
import ctypes.util
import sys
from typing import Optional

_CLIENT_MESSAGE = 33
"""The X11 ClientMessage event type."""


class _ClientMessageEvent(ctypes.Structure):
    """Xlib's XClientMessageEvent, with the 32-bit data format."""

    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong),
        ("message_type", ctypes.c_ulong),
        ("format", ctypes.c_int),
        ("data", ctypes.c_long * 5),
    ]


class _XEvent(ctypes.Union):
    """Xlib's XEvent union, padded to its full 24-long size."""

    _fields_ = [("client", _ClientMessageEvent), ("pad", ctypes.c_long * 24)]


def _load_xlib() -> ctypes.CDLL:
    """Load libX11 and declare the few calls used here.

    Returns:
        The loaded library.

    Raises:
        OSError: When libX11 cannot be loaded.
    """
    xlib = ctypes.CDLL(ctypes.util.find_library("X11") or "libX11.so.6")
    xlib.XOpenDisplay.argtypes = [ctypes.c_char_p]
    xlib.XOpenDisplay.restype = ctypes.c_void_p
    xlib.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
    xlib.XInternAtom.restype = ctypes.c_ulong
    xlib.XSendEvent.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.c_int,
        ctypes.c_long,
        ctypes.c_void_p,
    ]
    xlib.XSendEvent.restype = ctypes.c_int
    xlib.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
    xlib.XCloseDisplay.argtypes = [ctypes.c_void_p]
    return xlib


def send_wm_delete(window: int, display_name: Optional[str] = None) -> bool:
    """Send WM_DELETE_WINDOW to one window.

    Args:
        window: The X window id.
        display_name: The X display to open, or None for DISPLAY.

    Returns:
        True when the display opened and XSendEvent accepted the event.
    """
    try:
        xlib = _load_xlib()
    except OSError as exc:
        print(f"cannot load libX11: {exc}", file=sys.stderr)
        return False
    display = xlib.XOpenDisplay(display_name.encode() if display_name else None)
    if not display:
        print("cannot open the X display", file=sys.stderr)
        return False
    try:
        event = _XEvent()
        event.client.type = _CLIENT_MESSAGE
        event.client.window = window
        event.client.message_type = xlib.XInternAtom(display, b"WM_PROTOCOLS", 0)
        event.client.format = 32
        event.client.data[0] = xlib.XInternAtom(display, b"WM_DELETE_WINDOW", 0)
        event.client.data[1] = 0  # CurrentTime
        sent = xlib.XSendEvent(display, window, 0, 0, ctypes.byref(event))
        # XSync, not XFlush: a BadWindow surfaces here, inside this child.
        xlib.XSync(display, 0)
        return sent != 0
    finally:
        xlib.XCloseDisplay(display)


def main(argv: list[str]) -> int:
    """Parse a window id and send it the close request.

    Args:
        argv: The command line arguments after the script name.

    Returns:
        The process exit status: 0 sent, 1 failed, 2 bad usage.
    """
    if len(argv) != 1:
        print("usage: x11_close.py <window id>", file=sys.stderr)
        return 2
    try:
        window = int(argv[0], 0)
    except ValueError:
        print(f"not a window id: {argv[0]!r}", file=sys.stderr)
        return 2
    if window <= 0:
        print(f"not a window id: {argv[0]!r}", file=sys.stderr)
        return 2
    return 0 if send_wm_delete(window) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
