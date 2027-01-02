"""Bundle Rivals Live into `dist/` with an embedded app icon, Windows metadata, and installer.

Defaults to PyInstaller `--onedir` (`dist/Rivals Live/Rivals Live.exe`), which launches
significantly faster than `--onefile` by avoiding temp-folder extraction and antivirus
re-scanning on every startup, while preserving user `config.json` and `cache/` across rebuilds.

Usage:
    python scripts/build_exe.py                  # Build fast --onedir bundle in dist/Rivals Live/
    python scripts/build_exe.py --zip            # Also package dist/Rivals Live-win64.zip
    python scripts/build_exe.py --installer      # Also compile dist/Rivals Live-Setup-win64.exe (Inno Setup 6)
    python scripts/build_exe.py --installer-only # Compile installer from existing dist/Rivals Live/
    python scripts/build_exe.py --onefile        # Build a single-file dist/Rivals Live.exe
    python scripts/build_exe.py --all            # Build --onedir, --zip, --installer, and --onefile
"""

from __future__ import annotations

import argparse
import ctypes
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.constants import APP_VERSION  # noqa: E402

ENTRY_SCRIPT = ROOT_DIR / "Rivals Live.pyw"
ASSETS_DIR = ROOT_DIR / "assets"
ICON_FILE = ASSETS_DIR / "app_icon.ico"
INSTALLER_SCRIPT = ROOT_DIR / "scripts" / "installer.iss"
DIST_DIR = ROOT_DIR / "dist"
APP_NAME = "Rivals Live"
INSTALLER_BASENAME = f"{APP_NAME}-Setup-win64"


def _version_quad(version_str: str) -> tuple[int, int, int, int]:
    parts = [int(p) for p in version_str.lstrip("vV").split("-")[0].split(".") if p.isdigit()]
    while len(parts) < 4:
        parts.append(0)
    return (parts[0], parts[1], parts[2], parts[3])


def _render_version_info(version_str: str = APP_VERSION) -> str:
    quad = _version_quad(version_str)
    ver_dot = ".".join(str(x) for x in quad)
    return f"""# UTF-8
VSVersionInfo(
  ffi=FixedFileInfo(
    filevers={quad},
    prodvers={quad},
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo([
      StringTable(
        '040904B0',
        [
          StringStruct('CompanyName', 'Rivals Live'),
          StringStruct('FileDescription', 'Rivals Live'),
          StringStruct('FileVersion', '{ver_dot}'),
          StringStruct('InternalName', 'Rivals Live'),
          StringStruct('OriginalFilename', 'Rivals Live.exe'),
          StringStruct('ProductName', 'Rivals Live'),
          StringStruct('ProductVersion', '{ver_dot}'),
        ]
      )
    ]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
"""

# Heavy / unrelated modules commonly present in global Python environments
EXCLUDED_MODULES = (
    "numpy",
    "scipy",
    "pandas",
    "matplotlib",
    "rdkit",
    "trimesh",
    "pdfplumber",
    "pdfminer",
    "pypdf",
    "pypdfium2",
    "cryptography",
    "imageio_ffmpeg",
    "cffi",
    "pycparser",
    "pytest",
    "unittest",
    "doctest",
    "pydoc",
    "lib2to3",
    "tkinter.test",
    "test",
    "pip",
    "wheel",
    "setuptools",
)


def _verify_embedded_icon(exe_path: Path) -> int:
    """Return number of icon groups embedded in exe_path (Windows only)."""
    if sys.platform != "win32":
        return 0
    shell32 = ctypes.windll.shell32
    shell32.ExtractIconExW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint,
    ]
    shell32.ExtractIconExW.restype = ctypes.c_uint
    return int(shell32.ExtractIconExW(str(exe_path), -1, None, None, 0))


def _dir_size_bytes(path: Path) -> int:
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def _sync_onedir_output(built_dir: Path, target_dir: Path) -> Path:
    """Copy freshly built --onedir bundle into target_dir while preserving config.json and cache/."""
    target_dir.mkdir(parents=True, exist_ok=True)

    # Replace _internal cleanly so stale libraries from previous builds do not accumulate
    built_internal = built_dir / "_internal"
    target_internal = target_dir / "_internal"
    if built_internal.is_dir():
        if target_internal.exists():
            shutil.rmtree(target_internal)
        shutil.copytree(built_internal, target_internal)

    # Replace top-level files from the build (notably `Rivals Live.exe`) atomically
    for item in built_dir.iterdir():
        if item.name == "_internal":
            continue
        dest = target_dir / item.name
        if item.is_dir():
            if dest.exists():
                shutil.rmtree(dest)
            shutil.copytree(item, dest)
        else:
            staged = target_dir / f"{item.name}.new"
            shutil.copy2(item, staged)
            staged.replace(dest)

    return target_dir / f"{APP_NAME}.exe"


def _package_zip(source_dir: Path, zip_path: Path) -> Path:
    """Package the bundled directory (excluding user config/cache) into a portable zip."""
    staged = zip_path.with_suffix(".zip.new")
    with zipfile.ZipFile(staged, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for file_path in sorted(source_dir.rglob("*")):
            if not file_path.is_file():
                continue
            rel = file_path.relative_to(source_dir)
            if rel.parts[0] in ("cache", "config.json"):
                continue
            zf.write(file_path, arcname=str(Path(APP_NAME) / rel))
    staged.replace(zip_path)
    return zip_path


def find_inno_setup_compiler() -> Path | None:
    """Locate Inno Setup 6's `ISCC.exe` compiler on Windows."""
    env_override = os.environ.get("ISCC_PATH", "").strip()
    if env_override:
        cand = Path(env_override)
        if cand.is_file():
            return cand

    for name in ("ISCC", "ISCC.exe", "iscc"):
        found = shutil.which(name)
        if found:
            return Path(found)

    candidates: list[Path] = []
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        candidates.append(Path(local_app_data) / "Programs" / "Inno Setup 6" / "ISCC.exe")
    for base in (
        os.environ.get("ProgramFiles(x86)"),
        os.environ.get("ProgramFiles"),
        r"C:\Program Files (x86)",
        r"C:\Program Files",
    ):
        if base:
            candidates.append(Path(base) / "Inno Setup 6" / "ISCC.exe")

    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _installer_command(
    iscc_path: Path,
    source_dir: Path,
    output_dir: Path = DIST_DIR,
    version_str: str = APP_VERSION,
    basename: str = INSTALLER_BASENAME,
) -> list[str]:
    quad_str = ".".join(str(x) for x in _version_quad(version_str))
    clean_ver = version_str.strip().lstrip("vV")
    return [
        str(iscc_path),
        f"/DAppVersion={clean_ver}",
        f"/DAppVersionQuad={quad_str}",
        f"/DRepoRoot={ROOT_DIR}",
        f"/DSourceDir={source_dir}",
        f"/DOutputDir={output_dir}",
        f"/DOutputBaseFilename={basename}",
        str(INSTALLER_SCRIPT),
    ]


def build_installer(
    source_dir: Path | None = None,
    output_dir: Path = DIST_DIR,
    version_str: str = APP_VERSION,
    basename: str = INSTALLER_BASENAME,
) -> Path:
    """Compile the Windows Setup executable from an existing `--onedir` bundle via Inno Setup 6."""
    if sys.platform != "win32":
        raise RuntimeError("Windows installer builds require Windows with Inno Setup 6 installed.")
    if not INSTALLER_SCRIPT.is_file():
        raise FileNotFoundError(f"Installer script missing: {INSTALLER_SCRIPT}")

    resolved_source = source_dir if source_dir is not None else (DIST_DIR / APP_NAME)
    if not (resolved_source / f"{APP_NAME}.exe").is_file():
        raise FileNotFoundError(
            f"Built bundle not found at {resolved_source / f'{APP_NAME}.exe'}. "
            "Run `python scripts/build_exe.py` first or pass `--installer` without `--installer-only`."
        )

    iscc = find_inno_setup_compiler()
    if iscc is None:
        raise FileNotFoundError(
            "Inno Setup 6 compiler (ISCC.exe) not found. Install Inno Setup 6 "
            "(https://jrsoftware.org/isinfo.php or `winget install JRSoftware.InnoSetup`) "
            "or set ISCC_PATH to ISCC.exe."
        )

    output_dir.mkdir(parents=True, exist_ok=True)
    cmd = _installer_command(
        iscc_path=iscc,
        source_dir=resolved_source,
        output_dir=output_dir,
        version_str=version_str,
        basename=basename,
    )
    print(f"Running Inno Setup ({iscc})...")
    subprocess.run(cmd, cwd=str(ROOT_DIR), check=True)

    installer_exe = output_dir / f"{basename}.exe"
    if not installer_exe.is_file():
        raise RuntimeError(f"Expected installer executable not found at {installer_exe}")

    icon_count = _verify_embedded_icon(installer_exe)
    size_mb = installer_exe.stat().st_size / (1024.0 * 1024.0)
    print(f"Built {installer_exe} ({size_mb:.2f} MB, embedded icon groups: {icon_count})")
    if icon_count < 1:
        raise RuntimeError(f"No embedded icon found in {installer_exe}")
    return installer_exe


def build_bundle(onefile: bool = False, make_zip: bool = False, make_installer: bool = False) -> Path:
    if not ENTRY_SCRIPT.is_file():
        raise FileNotFoundError(f"Entry script missing: {ENTRY_SCRIPT}")
    if not ICON_FILE.is_file():
        raise FileNotFoundError(f"App icon missing: {ICON_FILE}")
    if not ASSETS_DIR.is_dir():
        raise FileNotFoundError(f"Assets directory missing: {ASSETS_DIR}")

    DIST_DIR.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="rivals_live_build_", ignore_cleanup_errors=True) as tmp:
        tmp_path = Path(tmp)
        work_dir = tmp_path / "work"
        tmp_dist = tmp_path / "dist"
        spec_dir = tmp_path / "spec"
        version_file = tmp_path / "version_info.txt"
        version_file.write_text(_render_version_info(APP_VERSION), encoding="utf-8")

        sep = ";" if os.name == "nt" else ":"
        cmd = [
            sys.executable,
            "-m",
            "PyInstaller",
            "--noconfirm",
            "--clean",
            "--onefile" if onefile else "--onedir",
            "--windowed",
            "--name",
            APP_NAME,
            "--icon",
            str(ICON_FILE),
            "--version-file",
            str(version_file),
            "--add-data",
            f"{ASSETS_DIR}{sep}assets",
            "--distpath",
            str(tmp_dist),
            "--workpath",
            str(work_dir),
            "--specpath",
            str(spec_dir),
        ]
        for mod in EXCLUDED_MODULES:
            cmd.extend(["--exclude-module", mod])
        cmd.append(str(ENTRY_SCRIPT))

        mode_label = "onefile" if onefile else "onedir"
        print(f"Running PyInstaller ({mode_label})...")
        subprocess.run(cmd, cwd=str(ROOT_DIR), check=True)

        if onefile:
            built_exe = tmp_dist / f"{APP_NAME}.exe"
            if not built_exe.is_file():
                raise RuntimeError(f"Expected executable not found at {built_exe}")
            output_exe = DIST_DIR / f"{APP_NAME}.exe"
            staged = DIST_DIR / f"{APP_NAME}.exe.new"
            shutil.copy2(built_exe, staged)
            try:
                staged.replace(output_exe)
            except PermissionError:
                # On Windows/NTFS, a running .exe cannot be deleted in-place, but CAN be moved aside
                # on the same volume so the freshly built executable takes its exact path immediately.
                if sys.platform == "win32" and output_exe.exists():
                    prev_dir = Path(tempfile.gettempdir()) / "rivals_live_replaced_exes"
                    prev_dir.mkdir(parents=True, exist_ok=True)
                    moved_old = prev_dir / f"{APP_NAME}.{os.getpid()}.old.exe"
                    output_exe.rename(moved_old)
                    staged.replace(output_exe)
                else:
                    raise
        else:
            built_dir = tmp_dist / APP_NAME
            if not built_dir.is_dir():
                raise RuntimeError(f"Expected bundle directory not found at {built_dir}")
            target_dir = DIST_DIR / APP_NAME
            output_exe = _sync_onedir_output(built_dir, target_dir)

    icon_count = _verify_embedded_icon(output_exe)
    if onefile:
        size_mb = output_exe.stat().st_size / (1024.0 * 1024.0)
        print(f"Built {output_exe} ({size_mb:.2f} MB, embedded icon groups: {icon_count})")
    else:
        total_mb = _dir_size_bytes(output_exe.parent) / (1024.0 * 1024.0)
        print(f"Built {output_exe} (bundle total {total_mb:.2f} MB, embedded icon groups: {icon_count})")
        if make_zip:
            zip_out = _package_zip(output_exe.parent, DIST_DIR / f"{APP_NAME}-win64.zip")
            zip_mb = zip_out.stat().st_size / (1024.0 * 1024.0)
            print(f"Packaged {zip_out} ({zip_mb:.2f} MB)")
        if make_installer:
            build_installer(source_dir=output_exe.parent, output_dir=DIST_DIR, version_str=APP_VERSION)

    if sys.platform == "win32" and icon_count < 1:
        raise RuntimeError(f"No embedded icon found in {output_exe}")
    return output_exe


def main() -> int:
    parser = argparse.ArgumentParser(description="Bundle Rivals Live into dist/.")
    parser.add_argument(
        "--onefile",
        action="store_true",
        help="Build a single-file dist/Rivals Live.exe instead of the faster dist/Rivals Live/ folder bundle.",
    )
    parser.add_argument(
        "--zip",
        action="store_true",
        dest="make_zip",
        help="Also create dist/Rivals Live-win64.zip (only applies to default --onedir mode).",
    )
    parser.add_argument(
        "--installer",
        action="store_true",
        dest="make_installer",
        help="Also compile the Windows installer at dist/Rivals Live-Setup-win64.exe via Inno Setup 6.",
    )
    parser.add_argument(
        "--installer-only",
        action="store_true",
        dest="installer_only",
        help="Compile dist/Rivals Live-Setup-win64.exe from an existing dist/Rivals Live/ bundle without running PyInstaller.",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        dest="build_all",
        help="Build all release artifacts: --onedir bundle, portable --zip, Windows --installer, and standalone --onefile exe.",
    )
    args = parser.parse_args()
    if args.build_all:
        build_bundle(onefile=False, make_zip=True, make_installer=True)
        build_bundle(onefile=True, make_zip=False, make_installer=False)
        return 0
    if args.installer_only:
        build_installer(source_dir=DIST_DIR / APP_NAME, output_dir=DIST_DIR, version_str=APP_VERSION)
        return 0
    build_bundle(onefile=args.onefile, make_zip=args.make_zip, make_installer=args.make_installer)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
