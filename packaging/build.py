"""Build the prebuilt agent-hopper for this machine: dist/agent-hopper-<os>-<arch>.tar.gz

    UV_PYTHON_PREFERENCE=only-managed uvx --python 3.13 --from pyinstaller python packaging/build.py

The archive holds one folder, agent-hopper/, with the executable and the Python
it runs on, so users need neither Python nor uv (see install.sh). PyInstaller
is only a build tool; agent-hopper itself stays standard library only.
"""

from __future__ import annotations

import platform
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_hopper import __version__  # noqa: E402
from agent_hopper.registry import _BUILTINS  # noqa: E402


def target() -> str:
    system = {"Darwin": "macos", "Linux": "linux"}.get(platform.system())
    machine = {"x86_64": "x86_64", "amd64": "x86_64", "arm64": "arm64", "aarch64": "arm64"}.get(
        platform.machine().lower())
    if not system or not machine:
        raise SystemExit(f"unsupported platform: {platform.system()} {platform.machine()}")
    return f"{system}-{machine}"


def main() -> int:
    build = ROOT / "build" / "pyinstaller"
    dist = ROOT / "dist"
    shutil.rmtree(build, ignore_errors=True)
    # Built-in providers are imported by name at run time (registry._BUILTINS),
    # which PyInstaller cannot see; list them, and every other module, explicitly.
    modules = {t.partition(":")[0] for t in _BUILTINS.values()}
    modules |= {f"agent_hopper.{p.stem}" for p in (ROOT / "src" / "agent_hopper").glob("*.py")
                if not p.stem.startswith("__")}
    hidden = [arg for m in sorted(modules) for arg in ("--hidden-import", m)]
    subprocess.run([sys.executable, "-m", "PyInstaller", str(ROOT / "packaging" / "entry.py"),
                    "--name", "agent-hopper", "--onedir", "--noconfirm", "--clean",
                    "--paths", str(ROOT / "src"), *hidden,
                    "--distpath", str(build / "dist"), "--workpath", str(build / "work"),
                    "--specpath", str(build)], check=True)
    folder = build / "dist" / "agent-hopper"
    out = subprocess.run([str(folder / "agent-hopper"), "--version"], capture_output=True, text=True, check=True)
    if out.stdout.strip() != f"agent-hopper {__version__}":
        raise SystemExit(f"the build says {out.stdout.strip()!r}, expected version {__version__}")
    providers = subprocess.run([str(folder / "agent-hopper"), "providers"], capture_output=True, text=True)
    if "skipping provider" in providers.stderr:
        raise SystemExit("the build is missing a provider:\n" + providers.stderr)
    dist.mkdir(exist_ok=True)
    archive = dist / f"agent-hopper-{target()}.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(folder, arcname="agent-hopper")
    print(archive)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
