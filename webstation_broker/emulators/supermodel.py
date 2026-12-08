"""Supermodel (Sega Model 3) launcher: per-set NVRAM and manual save states.

Supermodel reads `Config/`, `NVRAM/` and `Saves/` relative to its working
directory, so it is started in its data root, where the image's startup
links the release's `Games.xml`, `Music.xml` and `Assets`. A split clone
loads its parent ZIP from the same folder, as in MAME.

SDL2 turns SIGTERM into a quit event, and Supermodel writes NVRAM as its main
loop ends. The broker has no key-injection path under native Wayland, so save
states stay on Supermodel's own F5 (save), F6 (slot) and F7 (load); the
session archive carries whatever states the player made.
"""

import logging
import os
import subprocess
import time
from pathlib import Path
from typing import Any, Optional

from .. import saves, settings
from .base import Emulator, base_launch_env, xdg_data_dir

log = logging.getLogger(__name__)

DATA_DIR = xdg_data_dir("supermodel")
"""Supermodel's working directory, holding `Config`, `NVRAM` and `Saves`."""
SUPERMODEL_BIN = os.environ.get("SUPERMODEL_BIN", "/opt/supermodel/supermodel")
"""The Supermodel binary (env `SUPERMODEL_BIN`, default `/opt/supermodel/supermodel`)."""
SUPERMODEL_LOG_PATH = Path(os.environ.get("SUPERMODEL_LOG_PATH", "/config/supermodel.log"))
"""Log file the broker tails (env `SUPERMODEL_LOG_PATH`, default `/config/supermodel.log`)."""


def _display_size(env: dict[str, str]) -> Optional[str]:
    """Read the desktop's size as Supermodel's `-res` value.

    Supermodel opens its window at its configured resolution, 496x384 unless
    set, so the desktop's size is passed in as a starting size; the image's
    window rule then maximizes it to the display. xdotool measures the X
    display the way the ScummVM launcher does: Xwayland follows the Wayland
    output, and an X11-only session is the display itself.

    Args:
        env: The session environment the emulator is launched into.

    Returns:
        `width,height`, or None to keep the INI's resolution.
    """
    try:
        result = subprocess.run(
            ["xdotool", "getdisplaygeometry"], env=env, capture_output=True, text=True, check=True, timeout=3
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("read display size failed: %s", exc)
        return None
    parts = result.stdout.split()
    if len(parts) != 2 or not all(p.isdigit() and int(p) > 0 for p in parts):
        log.warning("read display size: unexpected answer %r", result.stdout[:40])
        return None
    return f"{parts[0]},{parts[1]}"


class Supermodel(Emulator):
    """Launch a Model 3 set ZIP and archive its NVRAM and save states."""

    name = "supermodel"
    display_name = "Supermodel"
    save_root = DATA_DIR
    save_subtrees = ("NVRAM", "Saves")
    state_subtrees = ("Saves",)
    rom_extensions = (".zip",)
    clears_stale_saves = True
    log_path = SUPERMODEL_LOG_PATH
    term_timeout = float(os.environ.get("SUPERMODEL_STOP_WAIT", "15"))
    _session_start = float("inf")

    def clear_working_slot(self, excluded: tuple[str, ...] = ()) -> None:
        """Drop the previous player's NVRAM and states before the restore.

        Args:
            excluded: Subtrees carried separately by the broker.
        """
        self._clear_save_subtrees(excluded)

    def resolve_rom_file(self, path: Path) -> Optional[Path]:
        """Return the set's ZIP, or the one ZIP in a folder, preferring one named after it.

        Args:
            path: ROM file or folder named by the activate payload.

        Returns:
            The ZIP inside ROM_ROOT, or None.
        """
        real = path.resolve()
        if not real.is_relative_to(settings.rom_root()):
            log.warning("refuse ROM outside ROM_ROOT: %s", path)
            return None
        if real.is_dir():
            try:
                zips = [
                    e
                    for e in real.iterdir()
                    if not e.name.startswith(".") and e.is_file() and e.suffix.lower() == ".zip"
                ]
            except OSError as exc:
                log.warning("list %s failed: %s", path, exc)
                return None
            zips = [e for e in zips if e.stem.lower() == real.name.lower()] or zips
            if len(zips) != 1:
                log.warning("pick one ZIP in %s: found %d", path, len(zips))
                return None
            return self.resolve_rom_file(zips[0])
        if real.is_file() and real.suffix.lower() == ".zip":
            return real
        log.warning("no ZIP at %s", path)
        return None

    def launch(self, rom_path: Path, resume_slot: Optional[int]) -> None:
        """Stop any running instance and start the set at the desktop's size.

        Args:
            rom_path: The set ZIP `resolve_rom_file` returned.
            resume_slot: Unused; a restored state is loaded with F7.
        """
        self.stop()
        env = base_launch_env()
        # Prefer native Wayland, falling back to X11 if it can't connect; an
        # X11-only session has no WAYLAND_DISPLAY.
        env["SDL_VIDEODRIVER"] = "wayland,x11" if env.get("WAYLAND_DISPLAY") else "x11"
        # Windowed, overriding the INI: fullscreen Supermodel keeps its launch size
        # when the display resizes, as it does whenever the player resizes their
        # browser, while a window's game follows the window, which the image's
        # window rule maximizes. Borderless keeps a title bar off the stream; the
        # rule leaves one on for desktop launches.
        # An absolute path can never be read as an option; Supermodel rejects `--`.
        cmd = [SUPERMODEL_BIN, str(rom_path), "-window", "-borderless"]
        size = _display_size(env)
        if size is not None:
            cmd.append(f"-res={size}")
        log.info("launching supermodel (rom=%s)", rom_path)
        self._session_start = time.time()
        self._spawn(cmd, env, cwd=self.save_root)

    def save_and_exit(self, slot: Optional[int]) -> dict[str, Any]:
        """Stop Supermodel and, if it wrote anything, restamp all its NVRAM and states.

        The dump ships only files newer than the launch and the next launch
        clears both subtrees, so a restored state the player did not re-save
        would otherwise be lost.

        Args:
            slot: Ignored; states are saved with Supermodel's own F5.

        Returns:
            `state_saved`, `state_slot`, `state_file` and `sram_flushed`, all None.
        """
        self.stop()
        files = [p for sub in self.save_subtrees for p in (self.save_root / sub).rglob("*") if p.is_file()]
        # The dump's own slack: a volume with coarse timestamps can stamp a write before the launch time.
        cutoff = self._session_start - saves._BASELINE_MTIME_SLACK
        try:
            wrote = any(p.stat().st_mtime >= cutoff for p in files)
        except OSError as exc:
            log.warning("could not check saves for changes, restamping them all: %s", exc)
            wrote = True
        if wrote:
            now = time.time()
            for p in files:
                try:
                    os.utime(p, (now, now))
                except OSError as exc:
                    log.warning("could not restamp %s, may be dropped from the dump: %s", p, exc)
        return {"state_saved": None, "state_slot": None, "state_file": None, "sram_flushed": None}
