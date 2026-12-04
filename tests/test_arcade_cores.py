"""Tests for the per-ROM arcade core pick (romm-broker#125)."""

import copy
import importlib.util
import json
import logging
import types
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from webstation_broker.emulators import arcade_cores, retroarch
from webstation_broker.emulators import retroarch_cores as rc

from .conftest import PREFIX

_ROOT = Path(__file__).resolve().parent.parent
PAIRS = json.loads((_ROOT / "tests" / "fixtures" / "arcade_core_pairs.json").read_text())
MAME_ONLY = "tekken"
"""A set absent from FBNeo's arcade DAT: Namco System 11 has no FBNeo driver."""


def _pick(rom: Any, core: Any = None, platform: str = "arcade") -> arcade_cores.CorePick:
    """Run `pick_core` against the real platform table.

    Args:
        rom: The ROM path.
        core: The core RomM sent.
        platform: The platform slug.

    Returns:
        The pick.
    """
    return arcade_cores.pick_core(retroarch.PLATFORMS, platform, core, rom)


# --- set list ---------------------------------------------------------------


def test_set_list_loads_sorted_and_knows_the_spec_sets() -> None:
    """The shipped list parses, is sorted and lowercase, and covers the spec's examples."""
    raw = json.loads((_ROOT / "webstation_broker/emulators/fbneo_sets.json").read_text())
    assert raw == sorted(raw) and raw == [s.lower() for s in raw]
    assert len(raw) > 5000
    sets = arcade_cores.load_set_list("fbneo_sets.json")
    assert {"mslug", "sf2", "sf2ce", "neogeo"} <= sets
    assert MAME_ONLY not in sets


def test_set_list_source_records_a_pinned_commit() -> None:
    """The source file names the FBNeo commit and the count matches the list."""
    source = json.loads((_ROOT / "webstation_broker/emulators/fbneo_sets.source.json").read_text())
    assert set(source) == {"repo", "path", "commit", "sha256", "sets", "date"}
    assert source["repo"] == "libretro/FBNeo" and len(source["commit"]) == 40
    assert source["sets"] == len(arcade_cores.load_set_list("fbneo_sets.json"))


@pytest.mark.parametrize("name", ["../fbneo_sets.json", "/etc/passwd", ".hidden", "missing.json"])
def test_set_list_refuses_anything_but_a_file_beside_the_table(name: str) -> None:
    """A path, a dotfile or a missing file is a table error."""
    with pytest.raises(ValueError):
        arcade_cores.load_set_list(name)


def _sync_module() -> types.ModuleType:
    """Load scripts/sync_fbneo_sets.py as a module.

    Returns:
        The loaded module.
    """
    spec = importlib.util.spec_from_file_location("sync_fbneo_sets", _ROOT / "scripts" / "sync_fbneo_sets.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_sync_script_parses_a_dat() -> None:
    """Every game name, lowercased, deduped and sorted; no network."""
    dat = (
        b'<?xml version="1.0"?><datafile><header><name>x</name></header>'
        b'<game name="sf2"><rom name="a"/></game><game name="MSlug" cloneof="x"/>'
        b'<game name="sf2"/></datafile>'
    )
    assert _sync_module().parse_sets(dat) == ["mslug", "sf2"]


def test_sync_script_refuses_an_empty_dat() -> None:
    """A DAT with no games never overwrites the list."""
    with pytest.raises(ValueError):
        _sync_module().parse_sets(b"<datafile></datafile>")


# --- romset -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("rom", "romset"),
    [
        ("/romm/arcade/mslug.zip", "mslug"),
        ("/romm/arcade/SF2.ZIP", "sf2"),
        ("/romm/arcade/gauntleg/gauntleg.chd", "gauntleg"),
        ("/romm/arcade/mslug", "mslug"),
        ("mslug.7z", "mslug"),
        ("", None),
        ("   ", None),
        ("/", None),
        ("bad\x00path.zip", None),
        ("/x/" + "a" * 5000 + ".zip", None),
        (None, None),
        (42, None),
    ],
)
def test_romset_of(rom: Any, romset: Any) -> None:
    """Base name minus its last suffix, lowercased; anything unusable is None."""
    assert arcade_cores.romset_of(rom) == romset


# --- precedence -------------------------------------------------------------


@pytest.mark.parametrize("pair", PAIRS["pairs"], ids=lambda p: p["rom"] or "<empty>")
def test_paired_fixture(pair: dict[str, str]) -> None:
    """AC10: the shared fixture is what pick_core answers (None means the default, fbneo)."""
    pick = _pick(pair["rom"])
    assert ((pick.core or "fbneo"), pick.rule) == (pair["core"], pair["rule"])


def test_mame_only_set_falls_back_to_mame() -> None:
    """AC1."""
    assert _pick(f"/r/{MAME_ONLY}.zip") == arcade_cores.CorePick("mame", "fallback", MAME_ONLY)


def test_listed_set_picks_the_platform_core() -> None:
    """AC2: a listed set gets the platform's own core, so its profile stays tier default."""
    assert _pick("/r/mslug.zip") == arcade_cores.CorePick("fbneo", "fbneo_list", "mslug")


def test_requested_core_beats_the_rules() -> None:
    """AC4: a core from RomM (its platform `core` or a `core_overrides` entry) wins over the list."""
    assert _pick("/r/mslug.zip", core="mame") == arcade_cores.CorePick("mame", "requested", "mslug")
    assert _pick(f"/r/{MAME_ONLY}.zip", core="mame2003_plus") == arcade_cores.CorePick(
        "mame2003_plus", "requested", MAME_ONLY
    )


def test_rules_are_only_the_four() -> None:
    """The broker has no override file or fallback setting; RomM config.yml carries per-set choices."""
    assert arcade_cores.RULES == ("requested", "fbneo_list", "fallback", "platform_default")


@pytest.mark.parametrize("platform", ["snes", "cps2", "neogeomvs", "mame", "fbneo", "fba", "nope", None])
def test_other_platforms_are_untouched(platform: Any) -> None:
    """AC11: no core_rules, no pick; a requested core passes through."""
    assert _pick(f"/r/{MAME_ONLY}.zip", platform=platform) == arcade_cores.CorePick(None, "platform_default")
    assert _pick("/r/x.zip", core="bsnes", platform=platform).rule == "requested"


@pytest.mark.parametrize("rom", [None, "", "/"])
def test_no_romset_keeps_the_platform_default(rom: Any) -> None:
    """AC11: a missing or unusable arcade path launches as before."""
    assert _pick(rom) == arcade_cores.CorePick(None, "platform_default")


# --- table validation -------------------------------------------------------


def _arcade() -> dict[str, Any]:
    """A deep copy of the arcade entry as the JSON holds it (lists, not tuples).

    Returns:
        The entry.
    """
    raw = json.loads(retroarch._PLATFORMS_FILE.read_text())
    return copy.deepcopy(raw["arcade"])


def test_the_table_carries_core_rules_on_arcade_only() -> None:
    """R5: only arcade opts in; the cps and neogeo entries are unchanged."""
    with_rules = {slug for slug, info in retroarch.PLATFORMS.items() if "core_rules" in info}
    assert with_rules == {"arcade"}
    assert retroarch.PLATFORMS["arcade"]["alternates"]["mame"]["library_name"] == "MAME"
    for slug in ("cps1", "cps2", "cps3", "neogeomvs"):
        assert "alternates" not in retroarch.PLATFORMS[slug]


@pytest.mark.parametrize(("slug", "core", "library"), [
    ("mame", "mame", "MAME"),
    ("fbneo", "fbneo", "FinalBurn Neo"),
    ("fba", "fbneo", "FinalBurn Neo"),
])
def test_romm_55_arcade_slugs_have_an_entry(slug: str, core: str, library: str) -> None:
    """AC13: RomM 5.5 split arcade into mame, fbneo and fba; each boots one core, no per-ROM pick."""
    info = retroarch.PLATFORMS[slug]
    assert (info["core"], info["library_name"], info["save_ram"]) == (core, library, False)
    assert set(info["extensions"]) == {".zip", ".7z", ".chd"}
    assert "core_rules" not in info and "alternates" not in info


def test_mame_is_default_on_mame_and_vetted_on_arcade() -> None:
    """One core, two tiers: the tier is per platform, so both hold."""
    cat = rc.load_bundled_catalog()
    assert rc.tier_of(retroarch.PLATFORMS, "mame", "mame", cat, rc.TIERS) == "default"
    assert rc.tier_of(retroarch.PLATFORMS, "arcade", "mame", cat, rc.TIERS) == "vetted"
    assert rc.tier_of(retroarch.PLATFORMS, "mame", "mame2003_plus", cat, rc.TIERS) == "untested"
    assert rc.tier_of(retroarch.PLATFORMS, "fba", "fbalpha2012", cat, rc.TIERS) == "untested"


def test_mame_library_name_is_the_core_info_corename() -> None:
    """Checked against the bundled core-info, not from memory."""
    assert rc.load_bundled_catalog().cores["mame"].corename == "MAME"


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda e: e["core_rules"].pop("fallback"), "needs exactly"),
        (lambda e: e["core_rules"].update(extra=1), "needs exactly"),
        (lambda e: e.update(core_rules=["fbneo"]), "needs exactly"),
        (lambda e: e["core_rules"].update(listed_core="mame"), "listed_core"),
        (lambda e: e["core_rules"].update(set_list="../x.json"), "set list"),
        (lambda e: e["core_rules"].update(set_list="nope.json"), "set list"),
        (lambda e: e["core_rules"].update(fallback="Bad Core"), "not a core name"),
        (lambda e: e["core_rules"].update(fallback="mame2003_plus"), "core or an alternate"),
    ],
)
def test_validate_entry_refuses_bad_core_rules(change: Any, message: str) -> None:
    """Each malformed core_rules is a load-time error naming the problem."""
    entry = _arcade()
    change(entry)
    with pytest.raises(ValueError, match=message):
        retroarch._validate_entry("arcade", entry, alternate=False)


def test_an_alternate_may_not_carry_core_rules() -> None:
    """core_rules belongs to the platform."""
    with pytest.raises(ValueError, match="unknown key"):
        retroarch._validate_entry(
            "arcade/mame",
            {"library_name": "MAME", "save_ram": False, "core_rules": {}},
            alternate=True,
        )


# --- routes -----------------------------------------------------------------


def test_cores_route_answers_the_rom_core(client: TestClient) -> None:
    """AC6: with rom, rom_core and rule; default stays fbneo."""
    url = f"{PREFIX}/api/retroarch/cores"
    body = client.get(url, params={"platform": "arcade", "rom": f"/r/{MAME_ONLY}.zip"}).json()
    assert (body["default"], body["rom_core"], body["rule"], body["per_rom"]) == (
        "fbneo", "mame", "fallback", True,
    )
    body = client.get(url, params={"platform": "arcade", "rom": "/r/mslug.zip"}).json()
    assert (body["rom_core"], body["rule"]) == ("fbneo", "fbneo_list")
    rows = {row["core"]: row["tier"] for row in body["cores"]}
    assert (rows["fbneo"], rows["mame"]) == ("default", "vetted")


def test_cores_route_without_rom_is_unchanged(client: TestClient) -> None:
    """AC6: no rom, no rom_core; per_rom says whether a rom would matter."""
    url = f"{PREFIX}/api/retroarch/cores"
    body = client.get(url, params={"platform": "arcade"}).json()
    assert "rom_core" not in body and "rule" not in body and body["default"] == "fbneo"
    every = client.get(url).json()["platforms"]
    assert every["arcade"]["per_rom"] is True and every["snes"]["per_rom"] is False


def test_cores_route_rom_on_a_plain_platform(client: TestClient) -> None:
    """A rom on a platform without core_rules answers its default."""
    body = client.get(f"{PREFIX}/api/retroarch/cores", params={"platform": "snes", "rom": "/r/x.sfc"}).json()
    assert (body["rom_core"], body["rule"]) == ("snes9x", "platform_default")


@pytest.mark.parametrize(("slug", "core"), [("mame", "mame"), ("fbneo", "fbneo"), ("fba", "fbneo")])
def test_cores_route_serves_the_romm_55_slugs(client: TestClient, slug: str, core: str) -> None:
    """AC13: no 404; the default is the slug's core and per_rom is false."""
    body = client.get(f"{PREFIX}/api/retroarch/cores", params={"platform": slug, "rom": "/r/sf2.zip"})
    assert body.status_code == 200, body.text
    data = body.json()
    assert (data["default"], data["per_rom"], data["rom_core"], data["rule"]) == (
        core, False, core, "platform_default",
    )


def test_cores_route_caps_the_rom_length(client: TestClient) -> None:
    """A rom over ROM_PATH_MAX is refused."""
    long = "/" + "a" * arcade_cores.ROM_PATH_MAX
    params = {"platform": "arcade", "rom": long}
    assert client.get(f"{PREFIX}/api/retroarch/cores", params=params).status_code == 422


def test_import_spec_picks_the_rom_core(client: TestClient) -> None:
    """AC6: core and rule in the reply, from the same pick activate makes."""
    url = f"{PREFIX}/api/session/import-spec"
    base = {"emulator": "retroarch", "platform": "arcade"}
    body = client.get(url, params={**base, "rom": f"/r/{MAME_ONLY}.zip"}).json()
    assert (body["core"], body["rule"]) == ("mame", "fallback")
    body = client.get(url, params={**base, "rom": "/r/mslug.zip"}).json()
    assert (body["core"], body["rule"]) == ("fbneo", "fbneo_list")
    body = client.get(url, params={**base, "rom": "/r/mslug.zip", "core": "mame"}).json()
    assert (body["core"], body["rule"]) == ("mame", "requested")
    body = client.get(url, params=base).json()
    assert "core" not in body and "rule" not in body


def test_import_spec_ignores_rom_for_other_emulators(client: TestClient) -> None:
    """Only RetroArch picks cores."""
    params = {"emulator": "pcsx2", "platform": "ps2", "rom": "/r/x.iso"}
    body = client.get(f"{PREFIX}/api/session/import-spec", params=params).json()
    assert "rule" not in body


@pytest.mark.parametrize("route", ["/api/retroarch/cores", "/api/session/import-spec"])
def test_rom_routes_need_the_secret(secret_client: TestClient, route: str) -> None:
    """AC6: still auth-gated with rom."""
    params = {"platform": "arcade", "rom": "/r/mslug.zip", "emulator": "retroarch"}
    assert secret_client.get(f"{PREFIX}{route}", params=params).status_code == 403


@pytest.mark.parametrize("pair", PAIRS["pairs"][:8], ids=lambda p: p["rom"])
def test_paired_routes_agree_with_pick(client: TestClient, pair: dict[str, str]) -> None:
    """AC10: cores and import-spec answer the fixture's core for each path."""
    params = {"platform": "arcade", "rom": pair["rom"]}
    cores = client.get(f"{PREFIX}/api/retroarch/cores", params=params).json()
    spec = client.get(
        f"{PREFIX}/api/session/import-spec",
        params={"emulator": "retroarch", "platform": "arcade", "rom": pair["rom"]},
    ).json()
    assert cores["rom_core"] == spec["core"] == pair["core"]


# --- activate ---------------------------------------------------------------


@pytest.fixture
def arcade_launch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, broker_dirs: dict[str, Path]
) -> Iterator[list[retroarch.Retroarch]]:
    """Stub RetroArch's launch and point its dirs into tmp_path.

    Args:
        monkeypatch: Pytest's attribute patcher.
        tmp_path: The per-test temporary directory.
        broker_dirs: The redirected ROM root and archive directories.

    Yields:
        The instances launched.
    """
    monkeypatch.setattr(retroarch, "RA_DATA_DIR", tmp_path)
    monkeypatch.setattr(retroarch, "STATE_DIR", tmp_path / "states")
    monkeypatch.setattr(retroarch, "SAVE_DIR", tmp_path / "saves")
    monkeypatch.setattr(retroarch.Retroarch, "save_root", tmp_path)
    monkeypatch.setattr(retroarch, "ROM_ROOT", broker_dirs["roms"])
    launched: list[retroarch.Retroarch] = []
    monkeypatch.setattr(retroarch.Retroarch, "launch", lambda self, rom, slot: launched.append(self))
    yield launched


def _activate(client: TestClient, roms: Path, name: str, **rom: object) -> Any:
    """Activate retroarch on arcade for `<name>.zip`.

    Args:
        client: The app client.
        roms: The ROM root.
        name: The romset.
        **rom: Extra rom fields.

    Returns:
        The response.
    """
    game = roms / f"{name}.zip"
    game.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    body = {
        "session_id": "sess-1", "emulator": "retroarch",
        "user": {"id": 1, "username": "ana", "display_name": "Ana"},
        "rom": {"id": 5, "name": name, "platform": "arcade", "path": str(game), **rom},
    }
    return client.post(f"{PREFIX}/api/session/activate", json=body)


def test_activate_routes_a_mame_only_set_to_mame(
    client: TestClient, broker_dirs: dict[str, Path], arcade_launch: list, caplog: pytest.LogCaptureFixture
) -> None:
    """AC1/R8: core mame, rule fallback in the reply and the log."""
    with caplog.at_level(logging.INFO):
        r = _activate(client, broker_dirs["roms"], MAME_ONLY)
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["core"], body["core_tier"], body["core_rule"], body["library_name"]) == (
        "mame", "vetted", "fallback", "MAME",
    )
    assert arcade_launch[0].archive_core() == "mame"
    assert f"arcade core mame for {MAME_ONLY} (rule fallback)" in caplog.text


def test_activate_keeps_a_listed_set_on_fbneo_default(
    client: TestClient, broker_dirs: dict[str, Path], arcade_launch: list
) -> None:
    """AC2: tier default, so core-less fbneo states keep matching."""
    body = _activate(client, broker_dirs["roms"], "mslug").json()
    assert (body["core"], body["core_tier"], body["core_rule"]) == ("fbneo", "default", "fbneo_list")


def test_activate_requested_core_wins(
    client: TestClient, broker_dirs: dict[str, Path], arcade_launch: list
) -> None:
    """AC4 through the route: RomM's core (from config.yml) beats the list."""
    body = _activate(client, broker_dirs["roms"], "mslug", core="mame").json()
    assert (body["core"], body["core_tier"], body["core_rule"]) == ("mame", "vetted", "requested")


def test_activate_requested_core_arcade_refuses_is_a_422(
    client: TestClient, broker_dirs: dict[str, Path], arcade_launch: list
) -> None:
    """AC7: a valid name the platform will not take is the normal refusal, naming the core."""
    r = _activate(client, broker_dirs["roms"], "mslug", core="snes9x")
    assert r.status_code == 422 and "snes9x" in r.json()["detail"]
    assert arcade_launch == []


@pytest.mark.parametrize(
    ("slug", "core", "requested", "tier"),
    [
        ("mame", "mame", None, "default"),
        ("mame", "mame2003_plus", "mame2003_plus", "untested"),
        ("fbneo", "fbneo", None, "default"),
        ("fba", "fbneo", None, "default"),
    ],
)
def test_activate_on_the_romm_55_slugs(
    client: TestClient,
    broker_dirs: dict[str, Path],
    arcade_launch: list,
    slug: str,
    core: str,
    requested: Any,
    tier: str,
) -> None:
    """AC7/AC13: a mame/ folder boots mame (or RomM's whole-platform core), fbneo/ and fba/ boot fbneo."""
    game = broker_dirs["roms"] / "sf2.zip"
    game.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    rom: dict[str, Any] = {"id": 5, "name": "sf2", "platform": slug, "path": str(game)}
    if requested is not None:
        rom["core"] = requested
    r = client.post(f"{PREFIX}/api/session/activate", json={
        "session_id": "sess-1", "emulator": "retroarch",
        "user": {"id": 1, "username": "ana", "display_name": "Ana"},
        "rom": rom,
    })
    assert r.status_code == 200, r.text
    body = r.json()
    rule = "platform_default" if requested is None else "requested"
    assert (body["core"], body["core_tier"], body["core_rule"]) == (core, tier, rule)
    assert arcade_launch[0].archive_core() == core


def test_activate_on_a_plain_platform_has_rule_platform_default(
    client: TestClient, broker_dirs: dict[str, Path], arcade_launch: list
) -> None:
    """AC11: snes launches exactly as before; the rule is reported."""
    game = broker_dirs["roms"] / "Game.sfc"
    game.write_bytes(b"rom")
    body = client.post(f"{PREFIX}/api/session/activate", json={
        "session_id": "sess-1", "emulator": "retroarch",
        "user": {"id": 1, "username": "ana", "display_name": "Ana"},
        "rom": {"id": 5, "name": "Game", "platform": "snes", "path": str(game)},
    }).json()
    assert (body["core"], body["core_rule"]) == ("snes9x", "platform_default")
    assert arcade_launch[0].boot_context() == ""


# --- boot failure -----------------------------------------------------------


def test_boot_context_names_set_core_and_rule() -> None:
    """AC9: the words the launch-failure and early-exit lines carry."""
    emu = retroarch.Retroarch()
    emu.platform = "arcade"
    emu.core = "mame"
    emu.core_pick = arcade_cores.CorePick("mame", "fallback", MAME_ONLY)
    assert emu.boot_context() == f" (set {MAME_ONLY}, core mame, picked by fallback)"


def test_launch_failure_log_names_the_set(
    client: TestClient,
    broker_dirs: dict[str, Path],
    arcade_launch: list,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """AC9: a launch that raises logs set, core and rule."""

    def boom(self: retroarch.Retroarch, rom: Path, slot: Any) -> None:
        """Fail like a core that will not load."""
        raise RuntimeError("core failed to load content")

    monkeypatch.setattr(retroarch.Retroarch, "launch", boom)
    with caplog.at_level(logging.ERROR), pytest.raises(RuntimeError):
        _activate(client, broker_dirs["roms"], MAME_ONLY)
    assert f"launch failed (set {MAME_ONLY}, core mame, picked by fallback)" in caplog.text


def test_emulator_watch_names_the_set(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC9: a core that exits on its own is reported with set, core and rule."""
    from webstation_broker import api, session

    emu = retroarch.Retroarch()
    emu.platform = "arcade"
    emu.core = "mame"
    emu.core_pick = arcade_cores.CorePick("mame", "fallback", MAME_ONLY)
    monkeypatch.setattr(emu, "alive", lambda: False)
    monkeypatch.setattr(session, "SESSION", {"id": "s", "active": True, "emulator_obj": emu, "rom": {}})
    with caplog.at_level(logging.ERROR):
        api.check_emulator_alive(None)
    assert f"(set {MAME_ONLY}, core mame, picked by fallback)" in caplog.text
