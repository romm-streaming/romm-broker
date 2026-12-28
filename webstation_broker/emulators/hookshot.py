"""Launch an operator-installed Hookshot build in the Webstation session."""

import logging
import shutil
from pathlib import Path
from typing import Optional

from .. import settings
from .base import Emulator, EmulatorNotInstalledError, base_launch_env

log = logging.getLogger(__name__)


class Hookshot(Emulator):
    """Launch the native recompilation for the one library entry it was built from."""

    name = "hookshot"
    display_name = "Hookshot"
    rom_extensions = (".nup",)
    save_root = settings.HOOKSHOT_DATA_DIR
    save_subtrees = ("save",)
    clears_stale_saves = True
    log_path = Path("/config/hookshot.log")
    term_timeout = 15.0

    def resolve_rom_file(self, path: Path) -> Optional[Path]:
        """Accept only the configured source NUP inside the library."""
        configured = Path(settings.HOOKSHOT_ROM_PATH)
        if not configured.is_absolute() or configured.suffix.lower() not in self.rom_extensions:
            log.warning("activate: Hookshot requires an absolute HOOKSHOT_ROM_PATH to the source NUP")
            return None
        source = configured.resolve()
        if source.is_relative_to(settings.rom_root()) and path.resolve() == source and source.is_file():
            return source
        log.warning("activate: %s does not match the configured Hookshot source NUP", path)
        return None

    def clear_working_slot(self, excluded: tuple[str, ...] = ()) -> None:
        """Clear the prior player's saves and local recovery copies before restore."""
        for subtree in (*self.save_subtrees, "save-backups", "cache", "temp"):
            if subtree in excluded:
                continue
            target = self.save_root / subtree
            if target.is_symlink():
                target.unlink()
            elif target.exists():
                shutil.rmtree(target)

    def launch(self, rom_path: Optional[Path], resume_slot: Optional[int]) -> None:
        """Start the installed game with its asset paths and writable session directory."""
        if rom_path is None or self.resolve_rom_file(rom_path) is None:
            raise ValueError("Hookshot can only start from the NUP used to build it")

        build = settings.HOOKSHOT_GAME_DIR.resolve()
        binary = build / "bin" / "hookshot"
        image = build / "image.bin"
        romfs = build / "romfs"
        if not binary.is_file() or not image.is_file() or not romfs.is_dir():
            raise EmulatorNotInstalledError(
                self.name,
                str(binary),
                "Install a built Hookshot game with bin/hookshot, image.bin and romfs in HOOKSHOT_GAME_DIR.",
            )

        self.stop()
        self.save_root.mkdir(parents=True, exist_ok=True)
        self._spawn(
            [str(binary), str(image), "--romfs", str(romfs), "--user", str(self.save_root.resolve())],
            base_launch_env(),
        )
