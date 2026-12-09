"""Test Hookshot's launch through the same broker endpoint as other games."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from webstation_broker import settings
from webstation_broker.emulators.hookshot import Hookshot

from .conftest import PREFIX


@pytest.fixture
def game(broker_dirs: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Make an inert build and bind it to one library entry."""
    source = broker_dirs["roms"] / "Ocarina of Time.nup"
    source.touch()
    build = tmp_path / "installed game"
    (build / "bin").mkdir(parents=True)
    (build / "bin" / "hookshot").touch()
    (build / "image.bin").touch()
    (build / "romfs").mkdir()
    monkeypatch.setattr(settings, "HOOKSHOT_ROM_PATH", str(source))
    monkeypatch.setattr(settings, "HOOKSHOT_GAME_DIR", build)
    monkeypatch.setattr(Hookshot, "save_root", tmp_path / "session data")
    return source


def test_resolve_only_the_configured_nup(game: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Decline unrelated entries and an out-of-library deployment setting."""
    other = game.with_name("Other Game.nup")
    other.touch()
    launcher = Hookshot()
    assert launcher.resolve_rom_file(game) == game.resolve()
    assert launcher.resolve_rom_file(other) is None
    assert launcher.resolve_rom_file(game.parent) is None

    outside = game.parent.parent / game.name
    outside.touch()
    monkeypatch.setattr(settings, "HOOKSHOT_ROM_PATH", str(outside))
    assert launcher.resolve_rom_file(outside) is None


def test_activate_creates_a_stream_room(
    client: TestClient, game: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Send the built game's absolute arguments to the inherited session runner."""
    commands: list[list[str]] = []

    def spawn(self: Hookshot, argv: list[str], env: dict[str, str]) -> None:
        assert self.name == "hookshot"
        assert "BROKER_SECRET" not in env
        commands.append(argv)

    monkeypatch.setattr(Hookshot, "_spawn", spawn)
    response = client.post(
        f"{PREFIX}/api/session/activate",
        json={
            "session_id": "hookshot-session",
            "emulator": "hookshot",
            "user": {"id": 1, "username": "player", "display_name": "Player"},
            "rom": {"id": 5, "name": "Ocarina of Time", "platform": "hookshot", "path": str(game)},
        },
    )
    assert response.status_code == 200
    assert response.json()["url"].startswith(f"{PREFIX}/?token=")
    build = settings.HOOKSHOT_GAME_DIR.resolve()
    assert commands == [
        [
            str(build / "bin" / "hookshot"),
            str(build / "image.bin"),
            "--romfs",
            str(build / "romfs"),
            "--user",
            str(Hookshot.save_root.resolve()),
        ]
    ]


def test_clear_removes_other_players_data_without_following_symlinks(game: Path) -> None:
    """Clear working data and keep unrelated host files out of the save archive."""
    launcher = Hookshot()
    root = launcher.save_root
    for name in ("save", "cache", "temp"):
        (root / name).mkdir(parents=True)
        (root / name / "old-player").touch()
    unrelated = root.parent / "outside"
    unrelated.mkdir()
    (unrelated / "keep").touch()
    (root / "save-backups").symlink_to(unrelated, target_is_directory=True)

    launcher.clear_working_slot()

    assert list(root.iterdir()) == []
    assert (unrelated / "keep").is_file()
    assert game.is_file()
    assert launcher.save_subtrees == ("save",)
