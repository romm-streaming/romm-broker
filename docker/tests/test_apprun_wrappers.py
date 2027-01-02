"""Check that /usr/bin/azahar and /usr/bin/rpcs3 are wrapper scripts, not symlinks to AppRun.

linuxdeploy's AppRun resolves its root directory from dirname "$0". A symlink
at /usr/bin/<emu> -> /opt/<emu>/AppRun makes AppRun look for
/usr/bin/apprun-hooks/linuxdeploy-plugin-checkrt.sh and fail to start (#222).
"""

from __future__ import annotations

import re
import shlex
import subprocess
from pathlib import Path

import pytest

DOCKER_DIR = Path(__file__).resolve().parents[1]
WRAPPED_EMULATORS = ("azahar", "rpcs3")


@pytest.mark.parametrize("emulator", WRAPPED_EMULATORS)
def test_overlay_wrapper_is_executable_script(emulator: str) -> None:
    """Each overlay wrapper is a readable, executable /bin/sh script invoking /opt/<emu>/AppRun."""
    wrapper = DOCKER_DIR / "root/usr/bin" / emulator
    assert wrapper.is_file(), f"missing wrapper script {wrapper}"
    assert not wrapper.is_symlink(), f"{wrapper} must be a wrapper script, not a symlink"
    assert wrapper.stat().st_mode & 0o555 == 0o555, f"{wrapper} must be readable and executable by all users"

    lines = wrapper.read_text(encoding="utf-8").splitlines()
    assert lines and lines[0] == "#!/bin/sh", f"{wrapper} must start with #!/bin/sh"
    assert f'exec /opt/{emulator}/AppRun "$@"' in lines


@pytest.mark.parametrize("emulator", WRAPPED_EMULATORS)
def test_wrapper_resolves_apprun_dir_and_forwards_args(tmp_path: Path, emulator: str) -> None:
    """Executing the wrapper resolves AppRun's $this_dir to /opt/<emu>, unlike a symlink."""
    opt_dir = tmp_path / "opt" / emulator
    hooks_dir = opt_dir / "apprun-hooks"
    hooks_dir.mkdir(parents=True)
    (hooks_dir / "linuxdeploy-plugin-checkrt.sh").write_text("# hook\n", encoding="utf-8")

    apprun = opt_dir / "AppRun"
    apprun.write_text(
        "#!/bin/sh\n"
        'this_dir="$(readlink -f "$(dirname "$0")")"\n'
        'test -f "$this_dir/apprun-hooks/linuxdeploy-plugin-checkrt.sh" || exit 127\n'
        'printf "%s\\n" "$this_dir" "$@"\n',
        encoding="utf-8",
    )
    apprun.chmod(0o755)

    bin_dir = tmp_path / "usr/bin"
    bin_dir.mkdir(parents=True)

    symlink = bin_dir / f"{emulator}-symlink"
    symlink.symlink_to(apprun)
    broken = subprocess.run([str(symlink)], capture_output=True, text=True, check=False)
    assert broken.returncode == 127

    wrapper = bin_dir / emulator
    target = f"/opt/{emulator}/AppRun"
    source = (DOCKER_DIR / "root/usr/bin" / emulator).read_text(encoding="utf-8")
    assert target in source
    wrapper.write_text(source.replace(target, shlex.quote(str(apprun))), encoding="utf-8")
    wrapper.chmod(0o755)

    result = subprocess.run(
        [str(wrapper), "--fullscreen", "/roms/My Game (USA).bin"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        str(opt_dir.resolve()),
        "--fullscreen",
        "/roms/My Game (USA).bin",
    ]


@pytest.mark.parametrize("emulator", WRAPPED_EMULATORS)
def test_dockerfile_does_not_symlink_apprun(emulator: str) -> None:
    """The Dockerfile must not create /usr/bin/<emu> as a symlink to /opt/<emu>/AppRun."""
    lines = (DOCKER_DIR / "Dockerfile").read_text(encoding="utf-8").splitlines()
    active = "\n".join(line for line in lines if not line.lstrip().startswith("#"))
    normalized = re.sub(r"\\\n\s*", " ", active)
    pattern = (
        r"\bln\s+(?:-\S+\s+)*(?:-[a-zA-Z]*s[a-zA-Z]*|--symbolic)\s+(?:-\S+\s+)*"
        rf"""['"]?/opt/{emulator}/AppRun['"]?\s+['"]?/usr/bin/{emulator}['"]?(?:\s|&&|;|$)"""
    )
    assert not re.search(pattern, normalized), f"Dockerfile still symlinks /usr/bin/{emulator}"
