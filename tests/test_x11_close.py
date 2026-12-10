"""Tests for the x11_close WM_DELETE_WINDOW helper."""

import ctypes
from typing import Optional

import pytest

from webstation_broker.emulators import x11_close


class _FakeXlib:
    """Records the libX11 calls send_wm_delete makes and returns canned values."""

    def __init__(self, display: Optional[int] = 0xD15, sent: int = 1) -> None:
        self.display = display
        self.sent = sent
        self.atoms = {b"WM_PROTOCOLS": 301, b"WM_DELETE_WINDOW": 302}
        self.events: list[tuple[int, int, int, x11_close._ClientMessageEvent]] = []
        self.opened: list[Optional[bytes]] = []
        self.synced = False
        self.closed = False

    def XOpenDisplay(self, name: Optional[bytes]) -> Optional[int]:
        """Open the fake display."""
        self.opened.append(name)
        return self.display

    def XInternAtom(self, display: int, name: bytes, only_if_exists: int) -> int:
        """Return a fixed atom per name."""
        return self.atoms[name]

    def XSendEvent(self, display: int, window: int, propagate: int, mask: int, event: object) -> int:
        """Record a copy of the event."""
        ev = ctypes.cast(event, ctypes.POINTER(x11_close._XEvent)).contents
        copy = x11_close._ClientMessageEvent.from_buffer_copy(ev.client)
        self.events.append((window, propagate, mask, copy))
        return self.sent

    def XSync(self, display: int, discard: int) -> int:
        """Mark the display synced."""
        self.synced = True
        return 1

    def XCloseDisplay(self, display: int) -> int:
        """Mark the display closed."""
        self.closed = True
        return 0


def test_send_wm_delete_sends_a_wm_protocols_client_message(monkeypatch: pytest.MonkeyPatch) -> None:
    """The event is a 32-bit WM_PROTOCOLS ClientMessage carrying WM_DELETE_WINDOW, sent to the window."""
    fake = _FakeXlib()
    monkeypatch.setattr(x11_close, "_load_xlib", lambda: fake)

    assert x11_close.send_wm_delete(0x600007) is True

    window, propagate, mask, ev = fake.events[0]
    assert (window, propagate, mask) == (0x600007, 0, 0)
    assert ev.type == x11_close._CLIENT_MESSAGE
    assert ev.window == 0x600007
    assert ev.message_type == 301
    assert ev.format == 32
    assert ev.data[0] == 302
    assert ev.data[1] == 0
    assert fake.opened == [None]
    assert fake.synced and fake.closed


def test_send_wm_delete_opens_a_named_display(monkeypatch: pytest.MonkeyPatch) -> None:
    """A display name is passed through to XOpenDisplay."""
    fake = _FakeXlib()
    monkeypatch.setattr(x11_close, "_load_xlib", lambda: fake)

    x11_close.send_wm_delete(5, ":0")

    assert fake.opened == [b":0"]


def test_send_wm_delete_fails_without_a_display(monkeypatch: pytest.MonkeyPatch) -> None:
    """No display means no event and False."""
    fake = _FakeXlib(display=None)
    monkeypatch.setattr(x11_close, "_load_xlib", lambda: fake)

    assert x11_close.send_wm_delete(5) is False
    assert fake.events == []


def test_send_wm_delete_fails_when_the_send_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """A zero XSendEvent status is a failure, and the display is still closed."""
    fake = _FakeXlib(sent=0)
    monkeypatch.setattr(x11_close, "_load_xlib", lambda: fake)

    assert x11_close.send_wm_delete(5) is False
    assert fake.closed


def test_send_wm_delete_fails_without_libx11(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing libX11 is a failure, not an exception."""

    def missing() -> object:
        raise OSError("libX11.so.6: cannot open shared object file")

    monkeypatch.setattr(x11_close, "_load_xlib", missing)

    assert x11_close.send_wm_delete(5) is False


@pytest.mark.parametrize("arg", ["0x600007", "6291463"])
def test_main_accepts_hex_and_decimal_window_ids(monkeypatch: pytest.MonkeyPatch, arg: str) -> None:
    """Decimal ids (what xdotool prints) and hex ids are both accepted."""
    sent = []
    monkeypatch.setattr(x11_close, "send_wm_delete", lambda w: sent.append(w) or True)

    assert x11_close.main([arg]) == 0
    assert sent == [0x600007]


@pytest.mark.parametrize("argv", [[], ["1", "2"], ["window"], ["0"], ["-5"]])
def test_main_rejects_bad_usage(monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> None:
    """Missing, extra or non-positive ids exit 2 without sending anything."""
    monkeypatch.setattr(x11_close, "send_wm_delete", lambda w: pytest.fail("sent"))

    assert x11_close.main(argv) == 2


def test_main_reports_a_failed_send(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed send exits 1."""
    monkeypatch.setattr(x11_close, "send_wm_delete", lambda w: False)

    assert x11_close.main(["5"]) == 1
