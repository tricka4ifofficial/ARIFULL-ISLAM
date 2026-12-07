"""Real PyInstaller build and validation script for TRICK A4IF COPYRIGHT REMOVER (Windows EXE).

Packages desktop_main.py and its modular feature/core dependencies into a
Windows executable (--onedir or --onefile) with explicit pre-build dependency
checks, optional FFmpeg/FFprobe binary bundling, optional OpenCV data
collection, --dry-run command inspection, and real artifact verification.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from app_config import APP_NAME, APP_VERSION, LICENSE_HMAC_ENV_VAR
from ffmpeg_core import check_binaries
from free_ai_model_connector import validate_catalog_payload


PROJECT_MODULES: Tuple[str, ...] = (
    "app_config.py",
    "trial_license_engine.py",
    "ffmpeg_core.py",
    "free_ai_model_connector.py",
    "free_ai_workflow_bridge.py",
    "video_maker_feature.py",
    "shorts_reframe_feature.py",
    "movie_cut_feature.py",
    "preview_widgets.py",
    "desktop_main.py",
)

PROJECT_DATA_FILES: Tuple[str, ...] = (
    "free_ai_catalog.json",
)

HIDDEN_IMPORTS: Tuple[str, ...] = (
    "app_config",
    "trial_license_engine",
    "ffmpeg_core",
    "free_ai_model_connector",
    "free_ai_workflow_bridge",
    "video_maker_feature",
    "shorts_reframe_feature",
    "movie_cut_feature",
    "preview_widgets",
)

EXCLUDED_MODULES: Tuple[str, ...] = (
    "tkinter",
    "owner_keygen",
)


@dataclass(frozen=True)
class WindowsBuildConfig:
    """Configuration for building the Windows executable via PyInstaller."""

    project_root: Path
    output_name: str = APP_NAME
    onefile: bool = False
    windowed: bool = True
    clean: bool = True
    bundle_ffmpeg: bool = False
    ffmpeg_dir: Optional[Path] = None
    icon_path: Optional[Path] = None
    dist_dir: Path = Path("dist")
    work_dir: Path = Path("build")
    spec_dir: Optional[Path] = None
    dry_run: bool = False
    license_secret: Optional[str] = None
    inject_env_secret: bool = False


@dataclass(frozen=True)
class BuildPreflightReport:
    """Pre-build verification snapshot of Python modules, tools, and binaries."""

    ok: bool
    host_os: str
    is_windows_host: bool
    pyinstaller_command: Optional[List[str]]
    pyside6_installed: bool
    opencv_installed: bool
    numpy_installed: bool
    license_secret_source: str = "default_dev_salt"
    catalog_bundled: bool = False
    catalog_providers_count: int = 0
    missing_sources: List[str] = field(default_factory=list)
    ffmpeg_binary: Optional[Path] = None
    ffprobe_binary: Optional[Path] = None
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class WindowsBuildResult:
    """Final result of a Windows PyInstaller build invocation."""

    success: bool
    dry_run: bool
    returncode: int
    command: List[str]
    expected_artifact: Optional[Path]
    artifact_size_bytes: int = 0
    license_secret_source: str = "default_dev_salt"
    catalog_bundled: bool = False
    catalog_providers_count: int = 0
    ffmpeg_bundled: bool = False
    error_message: Optional[str] = None
    warnings: List[str] = field(default_factory=list)


def _resolve_build_license_secret(config: WindowsBuildConfig) -> Tuple[Optional[str], str]:
    """Resolve optional owner secret for build-time embedding without logging raw secrets."""
    if config.license_secret and config.license_secret.strip():
        return config.license_secret.strip(), "cli_arg"
    env_secret = os.environ.get(LICENSE_HMAC_ENV_VAR, "").strip()
    if config.inject_env_secret:
        return (env_secret or None), ("env_var" if env_secret else "missing_env_var")
    return None, "default_dev_salt"


def _is_module_installed(module_name: str) -> bool:
    return importlib.util.find_spec(module_name) is not None


def _resolve_pyinstaller_prefix() -> Optional[List[str]]:
    if _is_module_installed("PyInstaller"):
        return [sys.executable, "-m", "PyInstaller"]
    cli = shutil.which("pyinstaller")
    if cli:
        return [cli]
    return None


def _find_ffmpeg_pair(ffmpeg_dir: Optional[Path]) -> Tuple[Optional[Path], Optional[Path]]:
    if ffmpeg_dir is not None:
        resolved = ffmpeg_dir.resolve()
        if not resolved.is_dir():
            return None, None
        ff_names = ("ffmpeg.exe", "ffmpeg") if platform.system().lower() == "windows" else ("ffmpeg", "ffmpeg.exe")
        fp_names = ("ffprobe.exe", "ffprobe") if platform.system().lower() == "windows" else ("ffprobe", "ffprobe.exe")
        ff_path = next((resolved / n for n in ff_names if (resolved / n).is_file() and (resolved / n).stat().st_size > 0), None)
        fp_path = next((resolved / n for n in fp_names if (resolved / n).is_file() and (resolved / n).stat().st_size > 0), None)
        return ff_path, fp_path

    locs = check_binaries()
    return locs.ffmpeg_path, locs.ffprobe_path


def run_preflight_checks(config: WindowsBuildConfig) -> BuildPreflightReport:
    """Validate source modules, PyInstaller/PySide6 availability, and FFmpeg binaries."""
    root = config.project_root.resolve()
    host_os = platform.system()
    is_win = host_os.lower() == "windows"

    missing_sources = [rel for rel in PROJECT_MODULES if not (root / rel).is_file()]
    pyinstaller_prefix = _resolve_pyinstaller_prefix()
    pyside6_ok = _is_module_installed("PySide6")
    opencv_ok = _is_module_installed("cv2")
    numpy_ok = _is_module_installed("numpy")

    errors: List[str] = []
    warnings: List[str] = []

    if missing_sources:
        errors.append(f"Missing required project source files: {', '.join(missing_sources)}")

    if not is_win:
        msg = (
            f"Current host OS is '{host_os}'. PyInstaller builds native executables for the host OS "
            "and cannot cross-compile a native Windows .exe from non-Windows systems."
        )
        if config.dry_run:
            warnings.append(msg)
        else:
            errors.append(msg)

    if pyinstaller_prefix is None:
        msg = "PyInstaller is not installed. Install with: pip install pyinstaller"
        if config.dry_run:
            warnings.append(msg)
        else:
            errors.append(msg)

    if not pyside6_ok:
        msg = "PySide6 is not installed. Install with: pip install PySide6"
        if config.dry_run:
            warnings.append(msg)
        else:
            errors.append(msg)

    if not opencv_ok or not numpy_ok:
        warnings.append(
            "opencv-python / numpy not detected in this environment; SHORTS AUTO crop will "
            "use center-crop fallback unless installed before building."
        )

    if config.icon_path is not None:
        icon_resolved = config.icon_path if config.icon_path.is_absolute() else (root / config.icon_path)
        if not icon_resolved.is_file():
            errors.append(f"Icon file not found: {icon_resolved}")
        elif icon_resolved.suffix.lower() != ".ico":
            warnings.append(f"Windows builds normally require a .ico icon file (got '{icon_resolved.name}').")

    catalog_bundled = False
    catalog_providers = 0
    for data_rel in PROJECT_DATA_FILES:
        data_path = root / data_rel
        if data_path.is_file():
            try:
                raw_cat = json.loads(data_path.read_text(encoding="utf-8"))
                profs, cat_warns = validate_catalog_payload(raw_cat)
                catalog_bundled = True
                catalog_providers = len(profs)
                warnings.extend(f"[{data_rel}] {w}" for w in cat_warns)
            except (OSError, json.JSONDecodeError, ValueError) as exc:
                errors.append(f"Invalid catalog file '{data_rel}': {exc}")
        else:
            warnings.append(
                f"Optional AI catalog file '{data_rel}' not found in project root; "
                "packaged app will start with built-in provider defaults."
            )

    ff_bin: Optional[Path] = None
    fp_bin: Optional[Path] = None
    should_bundle = config.bundle_ffmpeg or config.ffmpeg_dir is not None
    if should_bundle:
        ff_bin, fp_bin = _find_ffmpeg_pair(config.ffmpeg_dir)
        if ff_bin is None or fp_bin is None:
            missing_bins = []
            if ff_bin is None:
                missing_bins.append("ffmpeg.exe" if is_win else "ffmpeg")
            if fp_bin is None:
                missing_bins.append("ffprobe.exe" if is_win else "ffprobe")
            errors.append(
                f"FFmpeg bundling requested, but missing: {', '.join(missing_bins)}. "
                "Place Windows release binaries (ffmpeg.exe & ffprobe.exe) in a folder and pass "
                "--ffmpeg-dir <folder>, or add them to system PATH."
            )
    else:
        warnings.append(
            "FFmpeg binaries are NOT bundled (--bundle-ffmpeg not set). Target Windows PCs must "
            "have ffmpeg.exe & ffprobe.exe on PATH or placed inside the app 'bin' directory."
        )

    _, secret_source = _resolve_build_license_secret(config)
    if secret_source == "missing_env_var":
        errors.append(
            f"--inject-env-secret was specified, but {LICENSE_HMAC_ENV_VAR} is unset or empty."
        )
    elif secret_source == "default_dev_salt":
        warnings.append(
            f"No build-time owner secret injected (--license-secret / --inject-env-secret). "
            f"Packaged app will use default_dev_salt unless {LICENSE_HMAC_ENV_VAR} is set at runtime."
        )

    return BuildPreflightReport(
        ok=len(errors) == 0,
        host_os=host_os,
        is_windows_host=is_win,
        pyinstaller_command=pyinstaller_prefix,
        pyside6_installed=pyside6_ok,
        opencv_installed=opencv_ok,
        numpy_installed=numpy_ok,
        license_secret_source=secret_source,
        catalog_bundled=catalog_bundled,
        catalog_providers_count=catalog_providers,
        missing_sources=missing_sources,
        ffmpeg_binary=ff_bin,
        ffprobe_binary=fp_bin,
        errors=errors,
        warnings=warnings,
    )


def build_pyinstaller_command(
    config: WindowsBuildConfig,
    preflight: BuildPreflightReport,
    secret_module_dir: Optional[Path] = None,
) -> List[str]:
    """Construct the exact PyInstaller CLI invocation list."""
    root = config.project_root.resolve()
    prefix = preflight.pyinstaller_command or [sys.executable, "-m", "PyInstaller"]
    dist_path = config.dist_dir if config.dist_dir.is_absolute() else (root / config.dist_dir)
    work_path = config.work_dir if config.work_dir.is_absolute() else (root / config.work_dir)
    spec_path = (
        (config.spec_dir if config.spec_dir.is_absolute() else (root / config.spec_dir))
        if config.spec_dir is not None
        else root
    )

    cmd: List[str] = [
        *prefix,
        "--noconfirm",
        "--name",
        config.output_name,
        "--distpath",
        str(dist_path),
        "--workpath",
        str(work_path),
        "--specpath",
        str(spec_path),
        "--paths",
        str(root),
        "--onefile" if config.onefile else "--onedir",
        "--windowed" if config.windowed else "--console",
    ]

    for excl in EXCLUDED_MODULES:
        cmd.extend(["--exclude-module", excl])

    if config.clean:
        cmd.append("--clean")

    if config.icon_path is not None:
        icon_resolved = config.icon_path if config.icon_path.is_absolute() else (root / config.icon_path)
        cmd.extend(["--icon", str(icon_resolved)])

    for mod in HIDDEN_IMPORTS:
        cmd.extend(["--hidden-import", mod])

    if preflight.catalog_bundled:
        for data_rel in PROJECT_DATA_FILES:
            data_path = root / data_rel
            if data_path.is_file():
                cmd.extend(["--add-data", f"{data_path}{os.pathsep}."])

    if secret_module_dir is not None:
        cmd.extend(["--paths", str(secret_module_dir), "--hidden-import", "_build_secrets"])
    elif preflight.license_secret_source in ("cli_arg", "env_var"):
        cmd.extend(["--paths", "<temp_build_secrets_dir>", "--hidden-import", "_build_secrets"])

    if preflight.opencv_installed:
        cmd.extend(["--collect-data", "cv2"])

    if preflight.ffmpeg_binary is not None:
        cmd.extend(["--add-binary", f"{preflight.ffmpeg_binary}{os.pathsep}bin"])
    if preflight.ffprobe_binary is not None:
        cmd.extend(["--add-binary", f"{preflight.ffprobe_binary}{os.pathsep}bin"])

    cmd.append(str(root / "desktop_main.py"))
    return cmd


def expected_exe_path(config: WindowsBuildConfig) -> Path:
    """Compute the expected Windows .exe path produced by PyInstaller."""
    root = config.project_root.resolve()
    dist_path = config.dist_dir if config.dist_dir.is_absolute() else (root / config.dist_dir)
    exe_name = f"{config.output_name}.exe"
    if config.onefile:
        return dist_path / exe_name
    return dist_path / config.output_name / exe_name


def build_windows_executable(config: WindowsBuildConfig) -> WindowsBuildResult:
    """Validate environment, run PyInstaller (unless dry_run), and verify .exe artifact."""
    preflight = run_preflight_checks(config)
    resolved_secret, secret_source = _resolve_build_license_secret(config)
    cmd = build_pyinstaller_command(config, preflight)
    artifact = expected_exe_path(config)

    ff_bundled = preflight.ffmpeg_binary is not None and preflight.ffprobe_binary is not None

    if not preflight.ok:
        return WindowsBuildResult(
            success=False,
            dry_run=config.dry_run,
            returncode=1,
            command=cmd,
            expected_artifact=artifact,
            license_secret_source=secret_source,
            catalog_bundled=preflight.catalog_bundled,
            catalog_providers_count=preflight.catalog_providers_count,
            ffmpeg_bundled=ff_bundled,
            error_message="\n".join(preflight.errors),
            warnings=preflight.warnings,
        )

    if config.dry_run:
        return WindowsBuildResult(
            success=True,
            dry_run=True,
            returncode=0,
            command=cmd,
            expected_artifact=artifact,
            license_secret_source=secret_source,
            catalog_bundled=preflight.catalog_bundled,
            catalog_providers_count=preflight.catalog_providers_count,
            ffmpeg_bundled=ff_bundled,
            warnings=preflight.warnings,
        )

    if resolved_secret:
        with tempfile.TemporaryDirectory(prefix="ta4if_build_secret_") as tmp_dir:
            secret_dir = Path(tmp_dir)
            secret_file = secret_dir / "_build_secrets.py"
            secret_file.write_text(
                f"# Auto-generated ephemeral build secret\nOWNER_LICENSE_SECRET = {resolved_secret!r}\n",
                encoding="utf-8",
            )
            cmd = build_pyinstaller_command(config, preflight, secret_module_dir=secret_dir)
            proc = subprocess.run(cmd, cwd=str(config.project_root.resolve()))
    else:
        proc = subprocess.run(cmd, cwd=str(config.project_root.resolve()))

    if proc.returncode != 0:
        return WindowsBuildResult(
            success=False,
            dry_run=False,
            returncode=proc.returncode,
            command=cmd,
            expected_artifact=artifact,
            license_secret_source=secret_source,
            catalog_bundled=preflight.catalog_bundled,
            catalog_providers_count=preflight.catalog_providers_count,
            ffmpeg_bundled=ff_bundled,
            error_message=f"PyInstaller exited with code {proc.returncode}.",
            warnings=preflight.warnings,
        )

    if not artifact.is_file() or artifact.stat().st_size <= 0:
        return WindowsBuildResult(
            success=False,
            dry_run=False,
            returncode=1,
            command=cmd,
            expected_artifact=artifact,
            license_secret_source=secret_source,
            catalog_bundled=preflight.catalog_bundled,
            catalog_providers_count=preflight.catalog_providers_count,
            ffmpeg_bundled=ff_bundled,
            error_message=f"PyInstaller finished, but expected executable was not found at: {artifact}",
            warnings=preflight.warnings,
        )

    return WindowsBuildResult(
        success=True,
        dry_run=False,
        returncode=0,
        command=cmd,
        expected_artifact=artifact,
        artifact_size_bytes=artifact.stat().st_size,
        license_secret_source=secret_source,
        catalog_bundled=preflight.catalog_bundled,
        catalog_providers_count=preflight.catalog_providers_count,
        ffmpeg_bundled=ff_bundled,
        warnings=preflight.warnings,
    )


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=f"Build Windows EXE package for {APP_NAME} v{APP_VERSION} using PyInstaller."
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--onedir",
        action="store_true",
        help="Package as a folder with executable + DLLs (default, faster startup on low-end PCs).",
    )
    mode_group.add_argument(
        "--onefile",
        action="store_true",
        help="Package into a single portable .exe file.",
    )

    ui_group = parser.add_mutually_exclusive_group()
    ui_group.add_argument(
        "--windowed",
        action="store_true",
        help="Build GUI app without console window (default).",
    )
    ui_group.add_argument(
        "--console",
        action="store_true",
        help="Attach a console window for diagnostic logging.",
    )

    parser.add_argument("--no-clean", action="store_true", help="Skip PyInstaller cache cleanup.")
    parser.add_argument(
        "--bundle-ffmpeg",
        action="store_true",
        help="Bundle ffmpeg and ffprobe executables into the build's bin/ folder.",
    )
    parser.add_argument(
        "--ffmpeg-dir",
        type=Path,
        default=None,
        help="Directory containing ffmpeg.exe and ffprobe.exe to bundle.",
    )
    parser.add_argument(
        "--icon",
        type=Path,
        default=None,
        help="Optional .ico icon file path for the Windows executable.",
    )
    parser.add_argument("--name", type=str, default=APP_NAME, help="Executable output name.")
    parser.add_argument("--dist-dir", type=Path, default=Path("dist"), help="Output dist folder.")
    parser.add_argument("--work-dir", type=Path, default=Path("build"), help="PyInstaller work folder.")
    parser.add_argument(
        "--license-secret",
        type=str,
        default=None,
        help="Owner HMAC secret injected ephemerally via _build_secrets.py during packaging.",
    )
    parser.add_argument(
        "--inject-env-secret",
        action="store_true",
        help=f"Read {LICENSE_HMAC_ENV_VAR} from environment and inject ephemerally during packaging.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate project files and print the PyInstaller command without building.",
    )
    parser.add_argument(
        "--smoke-checklist",
        action="store_true",
        help="Print Windows 11 release build instructions and LOW/MEDIUM/HIGH smoke-test checklist.",
    )
    return parser.parse_args(argv)


def format_windows_smoke_checklist() -> str:
    """Return an honest, actionable Windows 11 build & LOW/MEDIUM/HIGH verification checklist."""
    return "\n".join(
        [
            "=== Windows 11 Release Build & Smoke-Test Checklist ===",
            "1. Target Build Host Prerequisites (Windows 10/11 x64):",
            "   - pip install PySide6 pyinstaller opencv-python numpy",
            "   - Obtain real ffmpeg.exe & ffprobe.exe (e.g. C:\\ffmpeg\\bin)",
            "2. One-Command Production Release Build (CMD / PowerShell):",
            "   set TRICK_A4IF_LICENSE_SECRET=<YOUR_PRIVATE_OWNER_SECRET>",
            "   python build_windows_exe.py --onedir --windowed --bundle-ffmpeg --ffmpeg-dir C:\\ffmpeg\\bin --inject-env-secret",
            "   (For single portable binary, swap --onedir with --onefile.)",
            "3. Included vs Excluded Verification:",
            f"   - Included: {', '.join(PROJECT_MODULES)} + {', '.join(PROJECT_DATA_FILES)}",
            f"   - Excluded: {', '.join(EXCLUDED_MODULES)} (owner_keygen.py never leaves owner PC)",
            "4. Hardware Tier Smoke-Test on Windows 11:",
            "   - LOW tier (4 GB RAM / Celeron-i3): Verify Video Maker & SHORTS render at max 720p, ultrafast, CRF 26, threads=2 without OOM.",
            "   - MEDIUM tier (8 GB RAM / Ryzen 5-i5): Verify 1080p veryfast CRF 22, MOVIE CUT trim/crop/colour grading, and AI Voice/BGM DSP.",
            "   - HIGH tier (16+ GB RAM / i7-Ryzen 7): Verify up to 4K medium CRF 18, Mirror/Flip/Freeze pacing, and Audio DSP loudnorm.",
            "5. Trial/License & AI Bridges Smoke-Test:",
            "   - Confirm Trial banner counts down days/exports; activate a TA4IF1 key issued by owner_keygen.py using matching TRICK_A4IF_LICENSE_SECRET.",
            "   - Open AI Bridges dialog: verify offline local deterministic fallback works cleanly and HTTPS catalog sync validates free_ai_catalog.json.",
        ]
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    config = WindowsBuildConfig(
        project_root=Path(__file__).resolve().parent,
        output_name=args.name,
        onefile=bool(args.onefile),
        windowed=not bool(args.console),
        clean=not bool(args.no_clean),
        bundle_ffmpeg=bool(args.bundle_ffmpeg),
        ffmpeg_dir=args.ffmpeg_dir,
        icon_path=args.icon,
        dist_dir=args.dist_dir,
        work_dir=args.work_dir,
        dry_run=bool(args.dry_run),
        license_secret=args.license_secret,
        inject_env_secret=bool(args.inject_env_secret),
    )

    result = build_windows_executable(config)
    for warn in result.warnings:
        print(f"[WARNING] {warn}")

    print(f"Included modules ({len(PROJECT_MODULES)}): {', '.join(PROJECT_MODULES)}")
    print(f"Excluded modules ({len(EXCLUDED_MODULES)}): {', '.join(EXCLUDED_MODULES)}")
    print(
        f"AI Catalog bundled: {'yes (' + str(result.catalog_providers_count) + ' providers)' if result.catalog_bundled else 'no'}"
    )
    print(f"FFmpeg/FFprobe bundled: {'yes' if result.ffmpeg_bundled else 'no'}")
    print(f"License secret source: {result.license_secret_source}")
    print("PyInstaller command:")
    print("  " + " ".join(f'"{part}"' if " " in part else part for part in result.command))

    if args.smoke_checklist or (result.dry_run and result.success):
        print()
        print(format_windows_smoke_checklist())

    if result.dry_run and result.success:
        print(f"\n[DRY-RUN OK] Expected Windows artifact path: {result.expected_artifact}")
        return 0

    if not result.success:
        sys.stderr.write(f"[BUILD FAILED] {result.error_message}\n")
        return result.returncode or 1

    size_mb = result.artifact_size_bytes / (1024.0 * 1024.0)
    print(f"[BUILD SUCCESS] Created: {result.expected_artifact} ({size_mb:.2f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
