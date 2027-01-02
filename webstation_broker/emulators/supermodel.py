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

from .. import compat, saves, settings
from .base import Emulator, base_launch_env, xdg_data_dir

log = logging.getLogger(__name__)

DATA_DIR = xdg_data_dir("supermodel")
"""Supermodel's working directory, holding `Config`, `NVRAM` and `Saves`."""
SUPERMODEL_BIN = os.environ.get("SUPERMODEL_BIN", "/opt/supermodel/supermodel")
"""The Supermodel binary (env `SUPERMODEL_BIN`, default `/opt/supermodel/supermodel`)."""
SUPERMODEL_LOG_PATH = Path(os.environ.get("SUPERMODEL_LOG_PATH", "/config/supermodel.log"))
"""Log file the broker tails (env `SUPERMODEL_LOG_PATH`, default `/config/supermodel.log`)."""
_MANIFEST_ROOM = 64 * 1024
"""Bytes the exit restamp leaves under `SAVE_FILE_MAX_BYTES` for the archive's manifest."""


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
        """Stop Supermodel; for an older RomM, also restamp what the exit has to carry.

        The dump ships only files newer than the launch. A RomM that merges the
        exit over the archive it restored keeps the rest, so only what the
        session wrote goes up. An older one files the exit alone and the next
        launch clears both subtrees, so a restored state the player did not
        re-save would be lost: `_restamp_restored` carries those along.

        Args:
            slot: Ignored; states are saved with Supermodel's own F5.

        Returns:
            `state_saved`, `state_slot`, `state_file` and `sram_flushed`, all None.
        """
        self.stop()
        if not compat.supports("merges_exit_delta", compat.parse(self.romm_version)):
            self._restamp_restored()
        return {"state_saved": None, "state_slot": None, "state_file": None, "sram_flushed": None}

    def _restamp_restored(self) -> None:
        """Restamp the NVRAM and states the exit has to carry, if the session wrote anything.

        The dump refuses the whole exit past `SAVE_FILE_MAX_BYTES`, and a state
        is about 30 MB, so the restamp stops short of that: what the session
        wrote first, then restored NVRAM, then restored states newest first. A
        state left out is still in the RomM save it was restored from, but the
        next launch restores this exit's save instead.
        """
        # The dump's own slack: a volume with coarse timestamps can stamp a write before the launch time.
        cutoff = self._session_start - saves._BASELINE_MTIME_SLACK
        wrote = False
        written: list[Path] = []
        restored: list[tuple[Path, os.stat_result]] = []
        total = 0
        for p in saves._iter_save_files(self.save_root, self.save_subtrees):
            try:
                st = p.stat()
            except OSError as exc:
                log.warning("could not stat %s, counting it as written: %s", p, exc)
                wrote = True
                continue
            if st.st_mtime >= cutoff:
                wrote = True
                written.append(p)
                total += st.st_size
            else:
                restored.append((p, st))
        if not wrote:
            return
        # The restore counts the manifest against the limit too.
        budget = saves.SAVE_FILE_MAX_BYTES - _MANIFEST_ROOM
        # Ties broken by path: restamped files come back from the zip with one shared mtime.
        nvram = self.save_root / "NVRAM"
        restored.sort(key=lambda e: (not e[0].is_relative_to(nvram), -e[1].st_mtime, e[0]))
        chosen = list(written)
        for p, st in restored:
            if total + st.st_size > budget:
                log.warning("leaving %s out of the dump, which would pass SAVE_FILE_MAX_BYTES", p)
                continue
            chosen.append(p)
            total += st.st_size
        # Written files too: the dump's baseline is taken after the launch, a little later than ours.
        now = time.time()
        for p in chosen:
            try:
                os.utime(p, (now, now))
            except OSError as exc:
                log.warning("could not restamp %s, may be dropped from the dump: %s", p, exc)
