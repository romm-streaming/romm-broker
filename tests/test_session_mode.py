"""Switching selkies between the desktop and the application alone, and the fallback without it."""

import os
import signal
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, Optional

import httpx
import pytest
from fastapi.testclient import TestClient

from webstation_broker import api, selkies, settings
from webstation_broker.emulators import base, desktop

from .conftest import PREFIX, SLEEPER_CMD, await_cmdline, await_gone

URLS = ["http://a/api/session", "http://b/api/session"]
"""The candidate endpoints."""

Reply = Callable[[str, str, Any], httpx.Response]
"""Answers a request from its method, URL and JSON body."""


@pytest.fixture
def selkies_replies(monkeypatch: pytest.MonkeyPatch) -> Callable[[Reply], None]:
    """Hand back a function that points the session mode requests at a stand-in.

    Args:
        monkeypatch: Pytest's attribute patcher, undone when the test ends.

    Returns:
        A function taking the stand-in.
    """

    def _install(reply: Reply) -> None:
        """Route every request to the stand-in.

        Args:
            reply: Answers each request.
        """

        def _request(method: str, url: str, **kwargs: Any) -> httpx.Response:
            """Check the credential and answer through the stand-in.

            Args:
                method: The HTTP method.
                url: The endpoint asked.
                kwargs: The rest of the request.

            Returns:
                The stand-in's response.
            """
            assert kwargs["headers"] == {"Authorization": "Bearer master"}
            return reply(method, url, kwargs.get("json"))

        monkeypatch.setattr(settings, "SELKIES_SESSION_URLS", URLS)
        monkeypatch.setattr(settings, "SELKIES_MASTER_TOKEN", "master")
        monkeypatch.setattr(selkies.httpx, "request", _request)

    return _install


class FakeSelkies:
    """The mode switch, with the desktop's state and the order it was asked in.

    Attributes:
        on: Whether the desktop is up.
        events: What happened, in order.
        error: Raised by a switch, when set.
    """

    def __init__(self) -> None:
        """Start on the application alone."""
        self.on = False
        self.events: list[str] = []
        self.error: Optional[Exception] = None

    def session_mode(self) -> dict[str, bool]:
        """Answer the current mode.

        Returns:
            The mode.
        """
        return {"desktop": self.on}

    def set_desktop_mode(self, on: bool) -> dict[str, bool]:
        """Switch the mode, or fail when told to.

        Args:
            on: The mode asked for.

        Returns:
            The mode after the switch.
        """
        if self.error is not None:
            raise self.error
        self.on = on
        self.events.append(f"desktop {on}")
        return self.session_mode()


@pytest.fixture
def fake_selkies(monkeypatch: pytest.MonkeyPatch) -> FakeSelkies:
    """Replace the mode functions with a FakeSelkies.

    Args:
        monkeypatch: Pytest's attribute patcher, undone when the test ends.

    Returns:
        The stand-in.
    """
    fake = FakeSelkies()
    monkeypatch.setattr(selkies, "session_mode", fake.session_mode)
    monkeypatch.setattr(selkies, "set_desktop_mode", fake.set_desktop_mode)
    monkeypatch.setattr(base, "session_apps", lambda: [])
    return fake


@pytest.fixture(
    params=[{base.SHELL_ID_ENV: "abc"}, {"XDG_CURRENT_DESKTOP": base.SESSION_DESKTOP}],
    ids=["shell", "menu"],
)
def shared_group(
    request: pytest.FixtureRequest,
) -> Iterator[tuple[subprocess.Popen[bytes], subprocess.Popen[bytes]]]:
    """Run a session app in an unmarked process's group.

    Args:
        request: Carries the variable that marks the app.

    Yields:
        The unmarked group leader, then the app.
    """
    plain = {k: v for k, v in os.environ.items() if k not in (base.SHELL_ID_ENV, "XDG_CURRENT_DESKTOP")}
    server = subprocess.Popen(SLEEPER_CMD, env=plain, process_group=0)
    app = subprocess.Popen(SLEEPER_CMD, env={**plain, **request.param}, process_group=server.pid)
    try:
        await_cmdline(server.pid, SLEEPER_CMD)
        await_cmdline(app.pid, SLEEPER_CMD)
        yield server, app
    finally:
        for proc in (app, server):
            if proc.poll() is None:
                proc.send_signal(signal.SIGKILL)
            proc.wait()


def test_a_switch_is_posted_and_marks_the_api_available(
    selkies_replies: Callable[[Reply], None],
) -> None:
    """A switch sends the mode and reports what selkies answered."""
    seen: list[tuple[str, Any]] = []

    def _reply(method: str, _url: str, body: Any) -> httpx.Response:
        """Record the request and grant it."""
        seen.append((method, body))
        return httpx.Response(200, json=body)

    selkies_replies(_reply)

    assert selkies.set_desktop_mode(True) == {"desktop": True}
    assert seen == [("POST", {"desktop": True})]
    assert selkies.session_api_available is True


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(404),
        httpx.Response(405),
        httpx.Response(200, text="<html>"),
        httpx.Response(200, json={}),
    ],
)
def test_a_server_without_the_api_is_reported_as_none(
    selkies_replies: Callable[[Reply], None],
    monkeypatch: pytest.MonkeyPatch,
    answer: httpx.Response,
) -> None:
    """A reachable server without the API is enough, even if another candidate is down.

    Args:
        selkies_replies: Installs the stand-in.
        monkeypatch: Pytest's attribute patcher, undone when the test ends.
        answer: What the reachable server answers with.
    """

    def _reply(_method: str, url: str, _body: Any) -> httpx.Response:
        """Refuse the first endpoint and answer on the second."""
        if url == URLS[0]:
            raise httpx.ConnectError("refused")
        return answer

    monkeypatch.setattr(selkies, "session_api_available", True)
    selkies_replies(_reply)

    assert selkies.session_mode() is None
    assert selkies.session_api_available is False


def test_an_unreachable_selkies_is_not_taken_for_an_older_one(
    selkies_replies: Callable[[Reply], None],
) -> None:
    """An unreachable selkies raises."""

    def _reply(_method: str, _url: str, _body: Any) -> httpx.Response:
        """Refuse every endpoint."""
        raise httpx.ConnectError("refused")

    selkies_replies(_reply)

    with pytest.raises(selkies.SessionModeError, match="refused"):
        selkies.session_mode()


@pytest.mark.parametrize("answer", [httpx.Response(409), httpx.Response(200, json={"desktop": False})])
def test_a_switch_that_did_not_happen_raises(
    selkies_replies: Callable[[Reply], None], answer: httpx.Response
) -> None:
    """A refused switch, or one that changed nothing, raises.

    Args:
        selkies_replies: Installs the stand-in.
        answer: What selkies answers the switch with.
    """
    selkies_replies(lambda _method, _url, _body: answer)

    with pytest.raises(selkies.SessionModeError):
        selkies.set_desktop_mode(True)


def test_the_desktop_is_switched_to_and_back(
    fake_selkies: FakeSelkies, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the API, a desktop session spawns nothing and stays up until stopped."""
    monkeypatch.setattr(desktop.Desktop, "_spawn", lambda *_args: pytest.fail("spawned a shell"))
    emu = desktop.Desktop()

    emu.launch(None, None)
    assert fake_selkies.on and emu.alive()

    emu.stop()
    assert not fake_selkies.on and not emu.alive()


def test_a_desktop_that_cannot_be_left_still_counts_as_up(fake_selkies: FakeSelkies) -> None:
    """A failed switch back is retried by the next stop."""
    emu = desktop.Desktop()
    emu.launch(None, None)
    fake_selkies.error = selkies.SessionModeError("refused")

    emu.stop()
    assert emu.alive()

    fake_selkies.error = None
    emu.stop()
    assert not emu.alive()


def test_leaving_skips_killing_when_mode_switch_fails(
    fake_selkies: FakeSelkies, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If selkies refuses to leave desktop mode, the shell is not killed into a respawn loop."""
    fake_selkies.on = True
    fake_selkies.error = selkies.SessionModeError("refused")
    killed: list[bool] = []
    monkeypatch.setattr(base, "session_apps", lambda: [(1, ["selkies-desktop"])])
    monkeypatch.setattr(
        base,
        "kill_processes",
        lambda *_args, **_kwargs: killed.append(True) or 1,
    )

    assert desktop.leave_desktop() is False
    assert killed == []


def test_dbus_activated_services_and_dbus_daemon_are_not_session_apps() -> None:
    """Session bus daemons inheriting XDG_CURRENT_DESKTOP=selkies are spared during teardown."""
    bus_env = {"XDG_CURRENT_DESKTOP": base.SESSION_DESKTOP}
    activated_env = {
        "XDG_CURRENT_DESKTOP": base.SESSION_DESKTOP,
        "DBUS_STARTER_BUS_TYPE": "session",
    }
    shell_app_env = {
        "XDG_CURRENT_DESKTOP": base.SESSION_DESKTOP,
        base.SHELL_ID_ENV: "abc123",
    }

    assert base._is_session_app(bus_env, ["/usr/bin/dbus-daemon", "--session"]) is False
    assert base._is_session_app(activated_env, ["/usr/libexec/gvfsd"]) is False
    assert base._is_session_app(bus_env, ["/usr/bin/foot"]) is True
    assert base._is_session_app(shell_app_env, ["/usr/bin/foot"]) is True


def test_leaving_switches_before_it_closes_anything(
    fake_selkies: FakeSelkies, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Apps are closed only after the switch, one process at a time."""
    fake_selkies.on = True
    snapshots = [[(1, ["app"])], [], []]
    monkeypatch.setattr(base, "session_apps", lambda: snapshots.pop(0))

    def _kill(
        _snapshot: list[tuple[int, list[str]]], _term: float, _kill: float, group: bool
    ) -> int:
        """Record the sweep and how it signals."""
        fake_selkies.events.append(f"kill group={group}")
        return 1

    monkeypatch.setattr(base, "kill_processes", _kill)

    assert desktop.leave_desktop() is True
    assert fake_selkies.events == ["desktop False", "kill group=False"]


def test_the_sweep_spares_what_shares_an_apps_group(
    shared_group: tuple[subprocess.Popen[bytes], subprocess.Popen[bytes]],
) -> None:
    """Closing an app leaves the rest of its process group running."""
    server, app = shared_group
    found = [entry for entry in base.session_apps() if entry[0] in (server.pid, app.pid)]
    assert found == [(app.pid, SLEEPER_CMD)]

    assert base.kill_processes(found, 5.0, 5.0, group=False) == 1

    assert await_gone(app.pid, SLEEPER_CMD)
    assert server.poll() is None


def test_what_autostart_started_is_not_a_session_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A program holding the autostart lock is left running."""
    lock = tmp_path / "autostart.lock"
    monkeypatch.setattr(base, "AUTOSTART_LOCK", lock)
    env = {**os.environ, "XDG_CURRENT_DESKTOP": base.SESSION_DESKTOP}
    with lock.open("w") as held:
        proc = subprocess.Popen(SLEEPER_CMD, env=env, pass_fds=(held.fileno(),))
    try:
        await_cmdline(proc.pid, SLEEPER_CMD)
        assert proc.pid not in [pid for pid, _cmd in base.session_apps()]
    finally:
        proc.kill()
        proc.wait()


def test_activate_leaves_a_desktop_nobody_holds(
    client: TestClient, fake_emulator: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Activate leaves the desktop before launching."""
    left: list[bool] = []
    monkeypatch.setattr(api, "leave_desktop", lambda: left.append(True))

    client.post(f"{PREFIX}/api/session/activate", json={"emulator": "fake"})

    assert left == [True]


def test_exit_leaves_the_desktop_before_the_saves_are_dumped(
    client: TestClient,
    broker_dirs: dict[str, Path],
    fake_emulator: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exit closes the session's apps before reading its saves."""
    rom = broker_dirs["roms"] / "game.bin"
    rom.write_bytes(b"rom")
    body = {"emulator": "fake", "rom": {"path": str(rom)}}
    assert client.post(f"{PREFIX}/api/session/activate", json=body).status_code == 200
    order: list[str] = []
    real_dump = api._dump_saves

    async def _dump(*args: Any) -> dict[str, Any]:
        """Record the dump and run it."""
        order.append("dump")
        return await real_dump(*args)

    monkeypatch.setattr(api, "leave_desktop", lambda: order.append("leave"))
    monkeypatch.setattr(api, "_dump_saves", _dump)

    assert client.post(f"{PREFIX}/api/session/exit", json={}).status_code == 200
    assert order == ["leave", "dump"]
