"""Tests for RomM version detection and feature gating."""

import logging
import time
from collections.abc import Iterator
from typing import Callable

import anyio
import httpx
import pytest

from webstation_broker import compat, settings
from webstation_broker.compat import NEWEST, parse

BASE = "http://romm.test"
"""RomM origin the probe tests ask."""

Handler = Callable[[httpx.Request], httpx.Response]
"""A mock transport handler."""


@pytest.fixture(autouse=True)
def _reset_cache() -> Iterator[None]:
    """Drop cached probe results on both sides of every test.

    Yields:
        Nothing; the cache is cleared before and after.
    """
    compat.forget()
    yield
    compat.forget()


def _serve(monkeypatch: pytest.MonkeyPatch, handler: Handler) -> list[httpx.Request]:
    """Answer the probe's HTTP calls with a handler.

    Args:
        monkeypatch: The test's monkeypatch.
        handler: Builds the response, or raises the transport error to simulate.

    Returns:
        The requests the probe made, appended to as they arrive.
    """
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    monkeypatch.setattr(compat, "_transport", httpx.MockTransport(record))
    return seen


def _heartbeat(version: str) -> Handler:
    """A handler answering every request with a RomM heartbeat.

    Args:
        version: The version RomM reports.

    Returns:
        The handler.
    """
    return lambda request: httpx.Response(200, json={"SYSTEM": {"VERSION": version}})


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Return the warnings the compat module logged.

    Args:
        caplog: The test's log capture.

    Returns:
        Their formatted messages, in order.
    """
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == "webstation_broker.compat" and r.levelno == logging.WARNING
    ]


def test_versions_order_by_number() -> None:
    """A higher patch, minor or major is newer, compared as numbers."""
    assert parse("5.4.1") < parse("5.5.0")
    assert parse("5.4.9") < parse("5.4.10")
    assert parse("5.9.0") < parse("6.0.0")
    assert parse("5.4.1") == parse("v5.4.1")


def test_a_pre_release_is_older_than_its_release() -> None:
    """Pre-releases sort before the release, and among themselves by identifier."""
    assert parse("5.4.0-beta.1") < parse("5.4.0")
    assert parse("5.4.0-alpha.2") < parse("5.4.0-beta.1")
    assert parse("5.4.0-beta.2") < parse("5.4.0-beta.10")
    assert parse("5.3.9") < parse("5.4.0-alpha.1")


def test_build_metadata_does_not_change_the_order() -> None:
    """Whatever follows a `+` is ignored."""
    assert parse("5.4.1+abc123") == parse("5.4.1")


@pytest.mark.parametrize("raw", [None, "", "  ", "development", "not-a-version", "5.4", "5.x.1"])
def test_an_unreadable_version_is_the_newest(raw: object) -> None:
    """A dev build, a missing value and garbage are all treated as newest.

    Args:
        raw: The value RomM sent.
    """
    assert parse(raw) is NEWEST  # type: ignore[arg-type]


def test_newest_is_above_any_real_version() -> None:
    """Nothing RomM can report outranks the sentinel."""
    assert parse("999999.0.0") < NEWEST
    assert not NEWEST < NEWEST


def test_a_version_prints_as_romm_wrote_it() -> None:
    """The string form is what RomM reported, and `unknown` for the sentinel."""
    assert str(parse("5.4.0-beta.1")) == "5.4.0-beta.1"
    assert str(NEWEST) == "unknown"


async def test_the_header_wins_and_nothing_is_fetched(monkeypatch: pytest.MonkeyPatch) -> None:
    """A version RomM sent with the request is used as is.

    Args:
        monkeypatch: The test's monkeypatch.
    """
    seen = _serve(monkeypatch, _heartbeat("9.9.9"))

    assert await compat.romm_version(BASE, "5.4.0") == parse("5.4.0")
    assert seen == []


async def test_the_heartbeat_is_asked_once_per_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a header the heartbeat answers, and the answer is kept.

    Args:
        monkeypatch: The test's monkeypatch.
    """
    seen = _serve(monkeypatch, _heartbeat("5.4.1"))

    assert await compat.romm_version(BASE) == parse("5.4.1")
    assert await compat.romm_version(BASE + "/") == parse("5.4.1")

    assert [str(r.url) for r in seen] == [f"{BASE}/api/heartbeat"]


async def test_the_heartbeat_is_asked_again_after_the_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An answer older than the TTL is fetched again, so a RomM upgrade is noticed.

    Args:
        monkeypatch: The test's monkeypatch.
    """
    now = [1000.0]
    monkeypatch.setattr(compat.time, "monotonic", lambda: now[0])
    seen = _serve(monkeypatch, _heartbeat("5.4.1"))

    await compat.romm_version(BASE)
    now[0] += compat.settings.ROMM_PROBE_TTL + 1
    await compat.romm_version(BASE)

    assert len(seen) == 2


async def test_each_romm_is_cached_on_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two origins never share an answer.

    Args:
        monkeypatch: The test's monkeypatch.
    """
    seen = _serve(
        monkeypatch,
        lambda request: httpx.Response(
            200, json={"SYSTEM": {"VERSION": "5.4.0" if request.url.host == "a.test" else "5.5.0"}}
        ),
    )

    assert await compat.romm_version("http://a.test") == parse("5.4.0")
    assert await compat.romm_version("http://b.test") == parse("5.5.0")
    assert len(seen) == 2


def _timeout(request: httpx.Request) -> httpx.Response:
    """Fail like a RomM that never answers.

    Args:
        request: The probe.

    Raises:
        httpx.ReadTimeout: Always.
    """
    raise httpx.ReadTimeout("timed out", request=request)


def _refused(request: httpx.Request) -> httpx.Response:
    """Fail like a RomM that is not listening.

    Args:
        request: The probe.

    Raises:
        httpx.ConnectError: Always.
    """
    raise httpx.ConnectError("refused", request=request)


@pytest.mark.parametrize(
    "handler",
    [
        _timeout,
        _refused,
        lambda request: httpx.Response(500, text="boom"),
        lambda request: httpx.Response(200, text="<html>not json</html>"),
        lambda request: httpx.Response(200, json={"SYSTEM": {}}),
        lambda request: httpx.Response(200, json={"SYSTEM": "nope"}),
        lambda request: httpx.Response(200, json=["a list"]),
        lambda request: httpx.Response(200, json={"SYSTEM": {"VERSION": 5}}),
    ],
    ids=[
        "timeout",
        "refused",
        "http-500",
        "not-json",
        "no-version",
        "system-not-object",
        "body-not-object",
        "version-not-string",
    ],
)
async def test_a_failed_probe_is_newest_warned_once_and_cached(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, handler: Handler
) -> None:
    """A RomM that cannot be asked costs one probe and one warning, and gates nothing.

    Args:
        monkeypatch: The test's monkeypatch.
        caplog: The test's log capture.
        handler: The failure to simulate.
    """
    seen = _serve(monkeypatch, handler)

    with caplog.at_level(logging.WARNING, logger="webstation_broker.compat"):
        first = await compat.romm_version(BASE)
        second = await compat.romm_version(BASE)

    assert first is NEWEST
    assert second is NEWEST
    assert len(seen) == 1
    assert len(_warnings(caplog)) == 1


async def test_a_romm_that_stays_down_is_warned_about_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Probing again after the TTL does not repeat the warning until RomM answers.

    Args:
        monkeypatch: The test's monkeypatch.
        caplog: The test's log capture.
    """
    now = [1000.0]
    monkeypatch.setattr(compat.time, "monotonic", lambda: now[0])
    seen = _serve(monkeypatch, _refused)

    with caplog.at_level(logging.WARNING, logger="webstation_broker.compat"):
        await compat.romm_version(BASE)
        now[0] += compat.settings.ROMM_PROBE_TTL + 1
        await compat.romm_version(BASE)

    assert len(seen) == 2
    assert len(_warnings(caplog)) == 1


async def test_a_development_build_is_newest_without_a_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """RomM run from source answers `development`: newest, and nothing to warn about.

    Args:
        monkeypatch: The test's monkeypatch.
        caplog: The test's log capture.
    """
    _serve(monkeypatch, _heartbeat("development"))

    with caplog.at_level(logging.WARNING, logger="webstation_broker.compat"):
        assert await compat.romm_version(BASE) is NEWEST

    assert _warnings(caplog) == []


async def test_credentials_in_the_base_url_stay_out_of_the_log(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A split-origin base URL with userinfo is redacted in the warning.

    Args:
        monkeypatch: The test's monkeypatch.
        caplog: The test's log capture.
    """
    _serve(monkeypatch, _refused)

    with caplog.at_level(logging.DEBUG, logger="webstation_broker.compat"):
        await compat.romm_version("http://admin:hunter2@romm.test")

    assert "romm.test" in caplog.text
    assert "hunter2" not in caplog.text
    assert "admin" not in caplog.text


async def test_the_probe_uses_the_configured_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """The client the probe builds carries `ROMM_PROBE_TIMEOUT`.

    Args:
        monkeypatch: The test's monkeypatch.
    """
    monkeypatch.setattr(compat.settings, "ROMM_PROBE_TIMEOUT", 0.25)

    async with compat._client() as client:
        assert client.timeout == httpx.Timeout(0.25)


def test_supports_compares_against_the_feature_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    """A feature is on from its minimum version up, pre-releases of it excluded.

    Args:
        monkeypatch: The test's monkeypatch.
    """
    monkeypatch.setattr(compat, "FEATURES", {"thing": parse("5.5.0")})

    assert not compat.supports("thing", parse("5.4.1"))
    assert not compat.supports("thing", parse("5.5.0-beta.1"))
    assert compat.supports("thing", parse("5.5.0"))
    assert compat.supports("thing", parse("6.0.0"))
    assert compat.supports("thing", NEWEST)


def test_an_unregistered_feature_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """A misspelt feature name raises instead of quietly gating nothing.

    Args:
        monkeypatch: The test's monkeypatch.
    """
    monkeypatch.setattr(compat, "FEATURES", {"thing": parse("5.5.0")})

    with pytest.raises(KeyError):
        compat.supports("thnig", NEWEST)


def test_flags_maps_every_feature(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every registered feature appears, on or off for the version asked about.

    Args:
        monkeypatch: The test's monkeypatch.
    """
    monkeypatch.setattr(compat, "FEATURES", {"old": parse("5.4.0"), "new": parse("5.5.0")})

    assert compat.flags(parse("5.4.1")) == {"old": True, "new": False}
    assert compat.flags(NEWEST) == {"old": True, "new": True}


def test_every_registered_floor_is_a_real_version() -> None:
    """A floor of `NEWEST` would switch a feature off for every released RomM."""
    for name, floor in compat.FEATURES.items():
        assert floor is not NEWEST, name


async def test_a_failed_probe_keeps_the_origins_password_out_of_the_log(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An error reply's own text names the full URL; none of it reaches the log."""
    _serve(monkeypatch, lambda request: httpx.Response(500))

    with caplog.at_level(logging.DEBUG, logger="webstation_broker.compat"):
        await compat.romm_version("http://romm:hunter2@romm.internal:8080")

    assert "hunter2" not in caplog.text
    assert "500" in caplog.text


async def test_an_origin_that_is_not_a_url_is_newest_and_asked_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A base URL httpx cannot even parse is one more unknown RomM, not an error."""
    seen = _serve(monkeypatch, _heartbeat("5.4.1"))

    with caplog.at_level(logging.WARNING, logger="webstation_broker.compat"):
        first = await compat.romm_version("http://[::1")
        second = await compat.romm_version("http://[::1")

    assert first is compat.NEWEST
    assert second is compat.NEWEST
    assert seen == []
    assert len(_warnings(caplog)) == 1


async def test_a_romm_that_trickles_its_answer_is_cut_off_at_the_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The timeout bounds the whole probe, not each phase of it."""

    async def stall(request: httpx.Request) -> httpx.Response:
        """Answer long after the deadline.

        Args:
            request: The probe.

        Returns:
            A heartbeat, too late to count.
        """
        await anyio.sleep(30)
        return httpx.Response(200, json={"SYSTEM": {"VERSION": "5.4.1"}})

    monkeypatch.setattr(compat, "_transport", httpx.MockTransport(stall))
    monkeypatch.setattr(settings, "ROMM_PROBE_TIMEOUT", 0.05)
    started = time.monotonic()

    version = await compat.romm_version("http://romm.internal:8080")

    assert version is compat.NEWEST
    assert time.monotonic() - started < 5


async def test_a_failed_probe_is_asked_again_sooner_than_a_good_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A RomM that was still starting is not read as newest for the whole TTL.

    Args:
        monkeypatch: The test's monkeypatch.
    """
    now = [1000.0]
    monkeypatch.setattr(compat.time, "monotonic", lambda: now[0])
    answers: list[Handler] = [_refused, _heartbeat("5.4.1"), _heartbeat("9.9.9")]
    seen = _serve(monkeypatch, lambda request: answers[len(seen) - 1](request))

    assert await compat.romm_version(BASE) is NEWEST
    now[0] += settings.ROMM_PROBE_RETRY - 1
    assert await compat.romm_version(BASE) is NEWEST
    assert len(seen) == 1

    now[0] += 2
    assert await compat.romm_version(BASE) == parse("5.4.1")
    now[0] += settings.ROMM_PROBE_RETRY + 1
    assert await compat.romm_version(BASE) == parse("5.4.1")
    assert len(seen) == 2


async def test_expired_answers_are_dropped_when_a_new_one_is_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cache is keyed by callback origin, so stale origins must not pile up.

    Args:
        monkeypatch: The test's monkeypatch.
    """
    now = [1000.0]
    monkeypatch.setattr(compat.time, "monotonic", lambda: now[0])
    _serve(monkeypatch, _heartbeat("5.4.1"))

    await compat.romm_version("http://one.test")
    await compat.romm_version("http://two.test")
    now[0] += settings.ROMM_PROBE_TTL + 1
    await compat.romm_version("http://three.test")

    assert set(compat._cache) == {"http://three.test"}


@pytest.mark.parametrize("header", ["latest", "5.4", "v", "development"])
async def test_a_header_that_is_not_a_version_falls_back_to_the_heartbeat(
    monkeypatch: pytest.MonkeyPatch, header: str
) -> None:
    """A header the broker cannot read must not switch every workaround off.

    Args:
        monkeypatch: The test's monkeypatch.
        header: The unreadable value RomM sent.
    """
    seen = _serve(monkeypatch, _heartbeat("5.4.1"))

    assert await compat.romm_version(BASE, header) == parse("5.4.1")
    assert len(seen) == 1
