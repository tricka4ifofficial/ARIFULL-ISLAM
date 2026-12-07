"""Application configuration, safe path management, performance profiles, and media format definitions."""

from __future__ import annotations

import ctypes
import os
import platform
import re
import sys
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Dict, Optional, Tuple


APP_NAME = "TRICK A4IF COPYRIGHT REMOVER"
APP_SLUG = "trick_a4if_copyright_remover"
APP_VERSION = "1.0.0"

SUPPORTED_VIDEO_EXTENSIONS: Tuple[str, ...] = (
    ".mp4",
    ".mkv",
    ".mov",
    ".avi",
    ".webm",
    ".m4v",
    ".ts",
    ".flv",
    ".wmv",
)

SUPPORTED_AUDIO_EXTENSIONS: Tuple[str, ...] = (
    ".mp3",
    ".wav",
    ".aac",
    ".m4a",
    ".flac",
    ".ogg",
    ".opus",
)

SUPPORTED_IMAGE_EXTENSIONS: Tuple[str, ...] = (
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".bmp",
)

# Free Trial & Owner-Controlled License Activation defaults
DEFAULT_TRIAL_DAYS = 7
DEFAULT_TRIAL_MAX_EXPORTS = 15
DEFAULT_TRIAL_CLOCK_SKEW_TOLERANCE_SEC = 300
LICENSE_KEY_PREFIX = "TA4IF"
LICENSE_KEY_FORMAT_HINT = "TA4IF-XXXX-XXXX-XXXX-XXXX"
LICENSE_HMAC_ENV_VAR = "TRICK_A4IF_LICENSE_SECRET"
LICENSE_DEFAULT_SIGNING_SALT = "trick_a4if_owner_license_v1"

# Video Maker workflow defaults
VIDEO_MAKER_TEMPLATES: Tuple[str, ...] = (
    "Clean Frame",
    "News Frame",
    "Cinematic Pillar",
    "Split Reaction",
    "Minimal Border",
)
BLOCKER_PLACEMENTS: Tuple[str, ...] = ("Start", "Middle", "End")
DEFAULT_VIDEO_MAKER_TEMPLATE = "Clean Frame"
DEFAULT_BLOCKER_PLACEMENT = "Middle"
DEFAULT_PERSONAL_VIDEO_SCALE = 0.28

# SHORTS workflow defaults
DEFAULT_SHORTS_WIDTH = 720
DEFAULT_SHORTS_HEIGHT = 1280
DEFAULT_SHORTS_ASPECT_RATIO = "9:16"
DEFAULT_SHORTS_FPS = 30
DEFAULT_SHORTS_CROP_MODE = "auto"
DEFAULT_SHORTS_SILENCE_THRESHOLD_DB = -35.0
DEFAULT_SHORTS_MIN_SILENCE_SEC = 0.6
DEFAULT_SHORTS_VOICE_GAIN = 1.0
DEFAULT_SHORTS_BGM_GAIN = 0.35

# MOVIE CUT workflow defaults
MOVIE_CUT_CROP_MODES: Tuple[str, ...] = ("AUTO", "MANUAL")
MOVIE_CUT_FIT_MODES: Tuple[str, ...] = ("Fit", "Fit - no stretch")
DEFAULT_MOVIE_CUT_CROP_MODE = "AUTO"
DEFAULT_MOVIE_CUT_FIT_MODE = "Fit - no stretch"
DEFAULT_MOVIE_CUT_MIRROR = False
DEFAULT_MOVIE_CUT_FLIP_EVERY_SEC = 0.0
DEFAULT_MOVIE_CUT_PLAY_FOR_SEC = 5.0
DEFAULT_MOVIE_CUT_FREEZE_FOR_SEC = 0.0
DEFAULT_VOICE_CLEAR_STRENGTH = 0.5
DEFAULT_COLOUR_GRADING: Dict[str, float] = {
    "brightness": 0.0,
    "contrast": 1.0,
    "saturation": 1.0,
    "gamma": 1.0,
    "hue": 0.0,
    "temperature": 0.0,
}


class PerformanceTier(str, Enum):
    """Device performance tier for encoding and frame-analysis workloads."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


@dataclass(frozen=True)
class PerformanceProfile:
    """Resource-bounded encoding and OpenCV analysis parameters for a device tier."""

    tier: PerformanceTier
    label: str
    description: str
    x264_preset: str
    crf: int
    audio_bitrate: str
    ffmpeg_threads: int
    max_output_width: int
    max_output_height: int
    analysis_sample_fps: float
    analysis_max_width: int
    preview_max_width: int
    chunk_duration_sec: int
    low_memory_warning_mb: int


@dataclass(frozen=True)
class AppPaths:
    """Resolved filesystem paths used by the application."""

    base_dir: Path
    data_dir: Path
    output_dir: Path
    temp_dir: Path
    logs_dir: Path
    presets_dir: Path
    license_file: Path
    trial_file: Path
    settings_file: Path


def get_runtime_base_dir() -> Path:
    """Return the application root directory, supporting PyInstaller frozen builds."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(getattr(sys, "_MEIPASS")).resolve()
    return Path(__file__).resolve().parent


def get_user_data_root() -> Path:
    """Return an OS-appropriate writable directory for persistent user app data."""
    system_name = platform.system().lower()
    if system_name == "windows":
        local_app_data = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        if local_app_data:
            return Path(local_app_data) / APP_NAME
        return Path.home() / "AppData" / "Local" / APP_NAME
    if system_name == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_NAME
    xdg_data = os.environ.get("XDG_DATA_HOME")
    if xdg_data:
        return Path(xdg_data) / APP_SLUG
    return Path.home() / ".local" / "share" / APP_SLUG


def get_default_output_root() -> Path:
    """Return the default folder where rendered videos are saved."""
    videos_dir = Path.home() / "Videos"
    if videos_dir.exists() and videos_dir.is_dir():
        return videos_dir / APP_NAME
    return get_user_data_root() / "outputs"


def get_app_paths(custom_data_dir: Optional[Path] = None) -> AppPaths:
    """Construct and return all application paths without performing destructive writes."""
    base_dir = get_runtime_base_dir()
    data_dir = Path(custom_data_dir).resolve() if custom_data_dir else get_user_data_root()
    output_dir = get_default_output_root()
    temp_dir = data_dir / "temp"
    logs_dir = data_dir / "logs"
    presets_dir = data_dir / "presets"
    return AppPaths(
        base_dir=base_dir,
        data_dir=data_dir,
        output_dir=output_dir,
        temp_dir=temp_dir,
        logs_dir=logs_dir,
        presets_dir=presets_dir,
        license_file=data_dir / "license_state.json",
        trial_file=data_dir / "trial_state.json",
        settings_file=data_dir / "user_settings.json",
    )


def ensure_directories(paths: Optional[AppPaths] = None) -> AppPaths:
    """Safely create all required runtime directories and return the resolved AppPaths."""
    resolved = paths or get_app_paths()
    for directory in (
        resolved.data_dir,
        resolved.output_dir,
        resolved.temp_dir,
        resolved.logs_dir,
        resolved.presets_dir,
    ):
        directory.mkdir(parents=True, exist_ok=True)
    return resolved


def get_system_ram_mb() -> Optional[int]:
    """Query total physical system memory in megabytes, or None if unavailable."""
    system_name = platform.system().lower()
    try:
        if system_name == "windows":
            class _MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MemoryStatusEx()
            stat.dwLength = ctypes.sizeof(_MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):  # type: ignore[attr-defined]
                return int(stat.ullTotalPhys // (1024 * 1024))
        elif Path("/proc/meminfo").exists():
            with open("/proc/meminfo", "r", encoding="utf-8") as handle:
                for line in handle:
                    if line.startswith("MemTotal:"):
                        parts = line.split()
                        if len(parts) >= 2:
                            return int(parts[1]) // 1024
    except (OSError, ValueError, AttributeError):
        return None
    return None


def build_performance_profiles() -> Dict[PerformanceTier, PerformanceProfile]:
    """Build hardware-aware Low, Medium, and High performance profiles."""
    cpu_count = os.cpu_count() or 2
    low_threads = min(2, cpu_count)
    medium_threads = max(2, min(4, cpu_count // 2 or 2))
    high_threads = 0  # 0 tells FFmpeg to use optimal auto-threading

    return {
        PerformanceTier.LOW: PerformanceProfile(
            tier=PerformanceTier.LOW,
            label="Low (Lite / Low-RAM)",
            description="Safe memory limits, ultrafast preset, 720p cap, and lightweight frame analysis.",
            x264_preset="ultrafast",
            crf=26,
            audio_bitrate="96k",
            ffmpeg_threads=low_threads,
            max_output_width=1280,
            max_output_height=720,
            analysis_sample_fps=2.0,
            analysis_max_width=320,
            preview_max_width=480,
            chunk_duration_sec=180,
            low_memory_warning_mb=4096,
        ),
        PerformanceTier.MEDIUM: PerformanceProfile(
            tier=PerformanceTier.MEDIUM,
            label="Medium (Balanced)",
            description="Balanced speed and clarity, veryfast preset, up to 1080p output.",
            x264_preset="veryfast",
            crf=22,
            audio_bitrate="128k",
            ffmpeg_threads=medium_threads,
            max_output_width=1920,
            max_output_height=1080,
            analysis_sample_fps=5.0,
            analysis_max_width=480,
            preview_max_width=720,
            chunk_duration_sec=600,
            low_memory_warning_mb=8192,
        ),
        PerformanceTier.HIGH: PerformanceProfile(
            tier=PerformanceTier.HIGH,
            label="High (Studio Quality)",
            description="Highest quality preset, up to 4K output, and dense subject tracking.",
            x264_preset="medium",
            crf=18,
            audio_bitrate="192k",
            ffmpeg_threads=high_threads,
            max_output_width=3840,
            max_output_height=2160,
            analysis_sample_fps=10.0,
            analysis_max_width=640,
            preview_max_width=960,
            chunk_duration_sec=0,
            low_memory_warning_mb=16384,
        ),
    }


PERFORMANCE_PROFILES: Dict[PerformanceTier, PerformanceProfile] = build_performance_profiles()


def get_performance_profile(tier: PerformanceTier | str) -> PerformanceProfile:
    """Return the PerformanceProfile matching a tier enum or string value."""
    if isinstance(tier, PerformanceTier):
        return PERFORMANCE_PROFILES[tier]
    normalized = str(tier).strip().lower()
    for item in PerformanceTier:
        if item.value == normalized:
            return PERFORMANCE_PROFILES[item]
    return PERFORMANCE_PROFILES[PerformanceTier.MEDIUM]


def detect_recommended_tier() -> PerformanceTier:
    """Recommend a safe default performance tier from CPU count and system RAM."""
    cpu_count = os.cpu_count() or 2
    ram_mb = get_system_ram_mb()

    if ram_mb is not None:
        if ram_mb <= 4500 or cpu_count <= 2:
            return PerformanceTier.LOW
        if ram_mb <= 10000 or cpu_count <= 6:
            return PerformanceTier.MEDIUM
        return PerformanceTier.HIGH

    if cpu_count <= 2:
        return PerformanceTier.LOW
    if cpu_count <= 6:
        return PerformanceTier.MEDIUM
    return PerformanceTier.HIGH


def get_device_capability_warning(selected_tier: PerformanceTier) -> Optional[str]:
    """Return a clear advisory warning if the selected tier exceeds detected hardware."""
    ram_mb = get_system_ram_mb()
    cpu_count = os.cpu_count() or 2
    profile = get_performance_profile(selected_tier)
    if ram_mb is not None and ram_mb < profile.low_memory_warning_mb and selected_tier != PerformanceTier.LOW:
        return (
            f"Detected {ram_mb} MB RAM and {cpu_count} CPU threads. "
            f"'{profile.label}' may run slowly or hit memory pressure; consider 'Low' mode."
        )
    if cpu_count <= 2 and selected_tier == PerformanceTier.HIGH:
        return (
            f"Detected only {cpu_count} CPU threads. "
            "High quality encoding may take significantly longer."
        )
    return None


def is_supported_video(path: str | Path) -> bool:
    """Return True if the file path has a supported video extension."""
    return Path(path).suffix.lower() in SUPPORTED_VIDEO_EXTENSIONS


def is_supported_audio(path: str | Path) -> bool:
    """Return True if the file path has a supported audio extension."""
    return Path(path).suffix.lower() in SUPPORTED_AUDIO_EXTENSIONS


def is_supported_image(path: str | Path) -> bool:
    """Return True if the file path has a supported image extension."""
    return Path(path).suffix.lower() in SUPPORTED_IMAGE_EXTENSIONS


def sanitize_filename(name: str, fallback: str = "output") -> str:
    """Strip unsafe filesystem characters from an output filename stem."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", name).strip(" .")
    return cleaned or fallback
