"""Core FFmpeg and FFprobe discovery, media inspection, filter builders, and process execution.

Provides real subprocess execution, live stderr progress parsing, cancellation
support, low-to-high PerformanceProfile encoding mapping, and reusable filter
primitives for downstream video editing modules.
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Deque, Dict, Iterable, List, Optional, Sequence, Tuple

from app_config import (
    AppPaths,
    PerformanceProfile,
    get_app_paths,
)


class FFmpegCoreError(RuntimeError):
    """Base exception raised by FFmpeg/FFprobe core operations."""


class FFmpegNotFoundError(FFmpegCoreError):
    """Raised when ffmpeg or ffprobe executable cannot be located."""


class MediaProbeError(FFmpegCoreError):
    """Raised when ffprobe fails to inspect a media file."""


class FFmpegExecutionError(FFmpegCoreError):
    """Raised when ffmpeg exits with a non-zero status code."""


class FFmpegCancelledError(FFmpegCoreError):
    """Raised when an active ffmpeg execution is cancelled by caller."""


@dataclass(frozen=True)
class BinaryLocations:
    """Resolved paths and availability status for ffmpeg and ffprobe."""

    ffmpeg_path: Optional[Path]
    ffprobe_path: Optional[Path]
    ffmpeg_available: bool
    ffprobe_available: bool
    search_locations: Tuple[str, ...]
    missing_message: Optional[str] = None


@dataclass(frozen=True)
class MediaInfo:
    """Structured metadata extracted via ffprobe JSON output."""

    path: Path
    duration_sec: float
    width: int
    height: int
    fps: float
    video_codec: Optional[str]
    audio_codec: Optional[str]
    has_video: bool
    has_audio: bool
    sample_rate: Optional[int]
    channels: Optional[int]
    bit_rate: Optional[int] = None
    format_name: Optional[str] = None


@dataclass(frozen=True)
class FFmpegProgress:
    """Live progress snapshot parsed from FFmpeg stderr output."""

    percent: float
    elapsed_media_sec: float
    total_duration_sec: float
    fps: Optional[float]
    speed: Optional[float]
    raw_line: str


@dataclass(frozen=True)
class FFmpegRunResult:
    """Final execution summary for a real FFmpeg subprocess run."""

    success: bool
    returncode: int
    command: List[str]
    output_path: Optional[Path]
    stderr_tail: List[str] = field(default_factory=list)
    cancelled: bool = False
    error_message: Optional[str] = None
    elapsed_wall_sec: float = 0.0


ProgressCallback = Callable[[FFmpegProgress], None]


class CancellationToken:
    """Thread-safe cancellation signal for long-running FFmpeg subprocesses."""

    def __init__(self) -> None:
        self._event = threading.Event()

    def cancel(self) -> None:
        """Signal cancellation to any active runner watching this token."""
        self._event.set()

    def reset(self) -> None:
        """Clear the cancellation flag before starting a new job."""
        self._event.clear()

    def is_cancelled(self) -> bool:
        """Return True if cancellation has been requested."""
        return self._event.is_set()


_TIME_RE = re.compile(r"time=\s*(-?\d+):(\d{2}):(\d{2}(?:\.\d+)?)")
_OUT_TIME_US_RE = re.compile(r"out_time_(?:us|ms)=\s*(-?\d+)")
_FPS_RE = re.compile(r"fps=\s*(\d+(?:\.\d+)?)")
_SPEED_RE = re.compile(r"speed=\s*(\d+(?:\.\d+)?)x")


def _windows_no_window_flags() -> int:
    """Return CREATE_NO_WINDOW on Windows so GUI builds do not flash console windows."""
    if sys.platform == "win32" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        return int(subprocess.CREATE_NO_WINDOW)
    return 0


def _binary_filenames(stem: str) -> Tuple[str, ...]:
    if platform.system().lower() == "windows":
        return (f"{stem}.exe", stem)
    return (stem,)


def _candidate_search_dirs(paths: Optional[AppPaths] = None) -> List[Path]:
    resolved_paths = paths or get_app_paths()
    candidates: List[Path] = [
        resolved_paths.base_dir,
        resolved_paths.base_dir / "bin",
        resolved_paths.base_dir.parent / "bin",
        resolved_paths.base_dir / "ffmpeg" / "bin",
        resolved_paths.data_dir / "bin",
    ]
    exe_dir = Path(sys.executable).resolve().parent
    candidates.extend([exe_dir, exe_dir / "bin"])

    deduped: List[Path] = []
    seen: set[str] = set()
    for folder in candidates:
        key = str(folder)
        if key not in seen:
            seen.add(key)
            deduped.append(folder)
    return deduped


def find_binary(
    stem: str,
    *,
    env_var: Optional[str] = None,
    paths: Optional[AppPaths] = None,
) -> Optional[Path]:
    """Locate an executable binary via env override, app folders, or system PATH."""
    if env_var:
        override = os.environ.get(env_var, "").strip()
        if override:
            override_path = Path(override).expanduser()
            if override_path.is_file():
                return override_path.resolve()

    filenames = _binary_filenames(stem)
    for folder in _candidate_search_dirs(paths):
        for fname in filenames:
            candidate = folder / fname
            if candidate.is_file():
                return candidate.resolve()

    for fname in filenames:
        located = shutil.which(fname)
        if located:
            return Path(located).resolve()

    return None


def check_binaries(paths: Optional[AppPaths] = None) -> BinaryLocations:
    """Inspect whether both ffmpeg and ffprobe are available at runtime."""
    search_dirs = tuple(str(p) for p in _candidate_search_dirs(paths))
    ffmpeg_path = find_binary("ffmpeg", env_var="FFMPEG_BINARY", paths=paths)
    ffprobe_path = find_binary("ffprobe", env_var="FFPROBE_BINARY", paths=paths)

    missing: List[str] = []
    if ffmpeg_path is None:
        missing.append("ffmpeg")
    if ffprobe_path is None:
        missing.append("ffprobe")

    missing_msg: Optional[str] = None
    if missing:
        missing_msg = (
            f"Missing required runtime binary: {', '.join(missing)}. "
            "Install FFmpeg/FFprobe on system PATH, set FFMPEG_BINARY / FFPROBE_BINARY, "
            "or place the binaries inside the application 'bin' folder."
        )

    return BinaryLocations(
        ffmpeg_path=ffmpeg_path,
        ffprobe_path=ffprobe_path,
        ffmpeg_available=ffmpeg_path is not None,
        ffprobe_available=ffprobe_path is not None,
        search_locations=search_dirs,
        missing_message=missing_msg,
    )


def require_ffmpeg(paths: Optional[AppPaths] = None) -> Path:
    """Return resolved ffmpeg Path or raise FFmpegNotFoundError."""
    binary = find_binary("ffmpeg", env_var="FFMPEG_BINARY", paths=paths)
    if binary is None:
        raise FFmpegNotFoundError(
            "FFmpeg executable not found. Place ffmpeg in the app 'bin' directory, "
            "add it to system PATH, or set the FFMPEG_BINARY environment variable."
        )
    return binary


def require_ffprobe(paths: Optional[AppPaths] = None) -> Path:
    """Return resolved ffprobe Path or raise FFmpegNotFoundError."""
    binary = find_binary("ffprobe", env_var="FFPROBE_BINARY", paths=paths)
    if binary is None:
        raise FFmpegNotFoundError(
            "FFprobe executable not found. Place ffprobe in the app 'bin' directory, "
            "add it to system PATH, or set the FFPROBE_BINARY environment variable."
        )
    return binary


def _parse_rate_fraction(rate_str: Optional[str]) -> float:
    if not rate_str or rate_str in ("0/0", "N/A"):
        return 0.0
    if "/" in rate_str:
        num_s, den_s = rate_str.split("/", 1)
        try:
            num = float(num_s)
            den = float(den_s)
            return (num / den) if den > 0 else 0.0
        except ValueError:
            return 0.0
    try:
        return max(0.0, float(rate_str))
    except ValueError:
        return 0.0


def _safe_float(value: object, default: float = 0.0) -> float:
    if value is None or value == "N/A":
        return default
    try:
        return float(str(value))
    except ValueError:
        return default


def _safe_int(value: object) -> Optional[int]:
    if value is None or value == "N/A":
        return None
    try:
        return int(float(str(value)))
    except ValueError:
        return None


def probe_media(
    media_path: str | Path,
    *,
    paths: Optional[AppPaths] = None,
    timeout_sec: float = 30.0,
) -> MediaInfo:
    """Inspect a media file using ffprobe JSON output and return MediaInfo."""
    target = Path(media_path)
    if not target.is_file():
        raise FileNotFoundError(f"Media file does not exist: {target}")

    ffprobe_bin = require_ffprobe(paths=paths)
    cmd = [
        str(ffprobe_bin),
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(target),
    ]

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            creationflags=_windows_no_window_flags(),
        )
    except subprocess.TimeoutExpired as exc:
        raise MediaProbeError(f"ffprobe timed out inspecting '{target.name}'.") from exc
    except OSError as exc:
        raise MediaProbeError(f"Failed to execute ffprobe: {exc}") from exc

    if proc.returncode != 0:
        err_detail = proc.stderr.strip() or f"exit code {proc.returncode}"
        raise MediaProbeError(f"ffprobe failed on '{target.name}': {err_detail}")

    try:
        payload = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise MediaProbeError(f"Invalid JSON returned by ffprobe for '{target.name}': {exc}") from exc

    streams = payload.get("streams") or []
    fmt = payload.get("format") or {}

    video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    has_video = video_stream is not None
    has_audio = audio_stream is not None

    width = int(_safe_int(video_stream.get("width")) or 0) if video_stream else 0
    height = int(_safe_int(video_stream.get("height")) or 0) if video_stream else 0

    fps = 0.0
    if video_stream:
        fps = _parse_rate_fraction(video_stream.get("avg_frame_rate"))
        if fps <= 0.0:
            fps = _parse_rate_fraction(video_stream.get("r_frame_rate"))

    duration_sec = _safe_float(fmt.get("duration"), 0.0)
    if duration_sec <= 0.0 and video_stream:
        duration_sec = _safe_float(video_stream.get("duration"), 0.0)
    if duration_sec <= 0.0 and audio_stream:
        duration_sec = _safe_float(audio_stream.get("duration"), 0.0)

    return MediaInfo(
        path=target.resolve(),
        duration_sec=max(0.0, duration_sec),
        width=max(0, width),
        height=max(0, height),
        fps=round(fps, 3) if fps > 0.0 else 0.0,
        video_codec=str(video_stream.get("codec_name")) if video_stream and video_stream.get("codec_name") else None,
        audio_codec=str(audio_stream.get("codec_name")) if audio_stream and audio_stream.get("codec_name") else None,
        has_video=has_video,
        has_audio=has_audio,
        sample_rate=_safe_int(audio_stream.get("sample_rate")) if audio_stream else None,
        channels=_safe_int(audio_stream.get("channels")) if audio_stream else None,
        bit_rate=_safe_int(fmt.get("bit_rate")),
        format_name=str(fmt.get("format_name")) if fmt.get("format_name") else None,
    )


def make_even(value: int, minimum: int = 2) -> int:
    """Round an integer dimension down to the nearest even number >= minimum."""
    clamped = max(minimum, int(value))
    return clamped if clamped % 2 == 0 else max(minimum, clamped - 1)


def clamp_dimensions_to_profile(
    width: int,
    height: int,
    profile: PerformanceProfile,
) -> Tuple[int, int]:
    """Scale target dimensions down proportionally if they exceed profile limits."""
    if width <= 0 or height <= 0:
        return make_even(profile.max_output_width), make_even(profile.max_output_height)

    scale_w = profile.max_output_width / float(width)
    scale_h = profile.max_output_height / float(height)
    ratio = min(1.0, scale_w, scale_h)
    return make_even(int(round(width * ratio))), make_even(int(round(height * ratio)))


def build_encoding_args(
    profile: PerformanceProfile,
    *,
    include_audio: bool = True,
    pix_fmt: str = "yuv420p",
    faststart: bool = True,
) -> List[str]:
    """Map a PerformanceProfile to standard x264/AAC FFmpeg encoding flags."""
    args: List[str] = []
    if profile.ffmpeg_threads > 0:
        args.extend(["-threads", str(profile.ffmpeg_threads)])
    args.extend(
        [
            "-c:v",
            "libx264",
            "-preset",
            profile.x264_preset,
            "-crf",
            str(profile.crf),
            "-pix_fmt",
            pix_fmt,
        ]
    )
    if include_audio:
        args.extend(["-c:a", "aac", "-b:a", profile.audio_bitrate])
    else:
        args.append("-an")
    if faststart:
        args.extend(["-movflags", "+faststart"])
    return args


def escape_drawtext(text: str) -> str:
    """Escape text safely for FFmpeg's drawtext filter expression."""
    escaped = text.replace("\\", "\\\\\\\\")
    escaped = escaped.replace(":", "\\:")
    escaped = escaped.replace("'", "\u2019")
    escaped = escaped.replace("%", "\\%")
    escaped = escaped.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\\n")
    return escaped


def escape_filter_path(path: str | Path) -> str:
    """Escape a filesystem path for use inside FFmpeg filter arguments."""
    posix = Path(path).resolve().as_posix()
    posix = posix.replace("\\", "/")
    posix = posix.replace(":", "\\:")
    posix = posix.replace("'", "\\'")
    return posix


def build_scale_pad_filter(
    target_w: int,
    target_h: int,
    *,
    fit_mode: str = "Fit - no stretch",
    bg_color: str = "black",
) -> str:
    """Build a scale/pad or stretch filter targeting exact even dimensions."""
    w = make_even(target_w)
    h = make_even(target_h)
    normalized = fit_mode.strip().lower()
    if normalized in ("fit", "stretch"):
        return f"scale={w}:{h},setsar=1"
    if normalized in ("cover", "fill", "crop"):
        return (
            f"scale={w}:{h}:force_original_aspect_ratio=increase,"
            f"crop={w}:{h},setsar=1"
        )
    return (
        f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
        f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color={bg_color},setsar=1"
    )


def build_crop_filter(x: int, y: int, width: int, height: int) -> str:
    """Build a safe even-dimension FFmpeg crop filter."""
    cw = make_even(width)
    ch = make_even(height)
    cx = max(0, int(x))
    cy = max(0, int(y))
    return f"crop={cw}:{ch}:{cx}:{cy}"


def build_eq_color_filter(
    *,
    brightness: float = 0.0,
    contrast: float = 1.0,
    saturation: float = 1.0,
    gamma: float = 1.0,
    hue: float = 0.0,
    temperature: float = 0.0,
) -> str:
    """Build an FFmpeg color-grading filter chain, returning '' when all values are neutral."""
    filters: List[str] = []

    b = max(-1.0, min(1.0, float(brightness)))
    c = max(0.0, min(3.0, float(contrast)))
    s = max(0.0, min(3.0, float(saturation)))
    g = max(0.1, min(10.0, float(gamma)))

    if (
        abs(b) > 1e-4
        or abs(c - 1.0) > 1e-4
        or abs(s - 1.0) > 1e-4
        or abs(g - 1.0) > 1e-4
    ):
        filters.append(f"eq=brightness={b:.3f}:contrast={c:.3f}:saturation={s:.3f}:gamma={g:.3f}")

    h = max(-180.0, min(180.0, float(hue)))
    if abs(h) > 1e-3:
        filters.append(f"hue=h={h:.2f}")

    temp = max(-1.0, min(1.0, float(temperature)))
    if abs(temp) > 1e-4:
        # Warm shifts red up and blue down; cool shifts blue up and red down
        rs = max(-0.5, min(0.5, temp * 0.35))
        bs = max(-0.5, min(0.5, -temp * 0.35))
        filters.append(f"colorbalance=rs={rs:.3f}:rm={rs * 0.6:.3f}:bs={bs:.3f}:bm={bs * 0.6:.3f}")

    return ",".join(filters)


def build_subtle_zoom_filter(
    zoom_factor: float,
    target_w: int,
    target_h: int,
    *,
    max_zoom: float = 1.25,
) -> str:
    """Build a lightweight center-zoom filter bounded for low-RAM hardware."""
    z = max(1.0, min(max_zoom, float(zoom_factor)))
    if z <= 1.005:
        return ""
    w = make_even(target_w)
    h = make_even(target_h)
    zw = make_even(int(round(w * z)))
    zh = make_even(int(round(h * z)))
    return f"scale={zw}:{zh}:flags=bilinear,crop={w}:{h}:(iw-{w})/2:(ih-{h})/2,setsar=1"


def build_audio_voice_filter(
    *,
    voice_clear_strength: float = 0.0,
    voice_gain: float = 1.0,
    normalize: bool = False,
    noise_reduction_mode: str = "balanced",
) -> str:
    """Build a reusable audio DSP filter chain for voice clarity, denoise, and loudness."""
    filters: List[str] = []
    strength = max(0.0, min(1.0, float(voice_clear_strength)))
    nr_mode = str(noise_reduction_mode or "balanced").strip().lower()
    if nr_mode not in ("off", "gentle", "balanced", "aggressive"):
        nr_mode = "balanced"

    if strength > 1e-3 and nr_mode != "off":
        nr_scale = {"gentle": 0.65, "balanced": 1.0, "aggressive": 1.35}[nr_mode]
        eff = min(1.0, strength * nr_scale)
        hp_freq = int(85 + eff * 115)
        lp_freq = int(9500 - eff * 2500)
        noise_floor = -30.0 + eff * 10.0
        filters.append(f"highpass=f={hp_freq}")
        filters.append(f"lowpass=f={lp_freq}")
        filters.append(f"afftdn=nf={noise_floor:.1f}")
        presence_db = 1.2 + eff * 3.6
        filters.append(f"equalizer=f=2400:t=q:w=1.2:g={presence_db:.2f}")

    gain = max(0.0, min(4.0, float(voice_gain)))
    if abs(gain - 1.0) > 1e-3:
        filters.append(f"volume={gain:.3f}")

    if normalize:
        filters.append("loudnorm=I=-16:TP=-1.5:LRA=11")

    return ",".join(filters)


def _parse_progress_line(
    line: str,
    total_duration_sec: float,
) -> Optional[FFmpegProgress]:
    elapsed_sec: Optional[float] = None

    time_match = _TIME_RE.search(line)
    if time_match:
        hours = int(time_match.group(1))
        minutes = int(time_match.group(2))
        seconds = float(time_match.group(3))
        if hours >= 0:
            elapsed_sec = hours * 3600.0 + minutes * 60.0 + seconds
    else:
        us_match = _OUT_TIME_US_RE.search(line)
        if us_match:
            val = int(us_match.group(1))
            if val >= 0:
                elapsed_sec = val / 1_000_000.0

    if elapsed_sec is None:
        return None

    fps_match = _FPS_RE.search(line)
    speed_match = _SPEED_RE.search(line)
    fps_val = float(fps_match.group(1)) if fps_match else None
    speed_val = float(speed_match.group(1)) if speed_match else None

    if total_duration_sec > 0.0:
        pct = max(0.0, min(99.9, (elapsed_sec / total_duration_sec) * 100.0))
    else:
        pct = 0.0

    return FFmpegProgress(
        percent=round(pct, 2),
        elapsed_media_sec=round(elapsed_sec, 3),
        total_duration_sec=total_duration_sec,
        fps=fps_val,
        speed=speed_val,
        raw_line=line.strip(),
    )


def _iter_cr_lf_lines(stream) -> Iterable[str]:
    """Read text lines delimited by either CR or LF so FFmpeg stderr streams live."""
    buffer: List[str] = []
    while True:
        chunk = stream.read(256)
        if not chunk:
            if buffer:
                yield "".join(buffer)
            break
        for ch in chunk:
            if ch in ("\r", "\n"):
                if buffer:
                    yield "".join(buffer)
                    buffer.clear()
            else:
                buffer.append(ch)


def _terminate_process(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=3.0)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=3.0)
    except OSError:
        pass


def _safe_remove_partial_output(output_path: Optional[Path]) -> None:
    if output_path is None:
        return
    try:
        if output_path.is_file():
            output_path.unlink()
    except OSError:
        pass


def run_ffmpeg_command(
    ffmpeg_args: Sequence[str],
    *,
    total_duration_sec: float = 0.0,
    output_path: Optional[str | Path] = None,
    progress_callback: Optional[ProgressCallback] = None,
    cancel_token: Optional[CancellationToken] = None,
    cleanup_partial_output: bool = True,
    paths: Optional[AppPaths] = None,
    overwrite: bool = True,
    check: bool = False,
) -> FFmpegRunResult:
    """Execute a real FFmpeg command with live stderr progress parsing and cancellation."""
    ffmpeg_bin = require_ffmpeg(paths=paths)
    resolved_output = Path(output_path).resolve() if output_path is not None else None
    if resolved_output is not None:
        resolved_output.parent.mkdir(parents=True, exist_ok=True)

    cmd: List[str] = [str(ffmpeg_bin), "-hide_banner", "-nostdin"]
    if overwrite and "-y" not in ffmpeg_args and "-n" not in ffmpeg_args:
        cmd.append("-y")
    cmd.extend(str(arg) for arg in ffmpeg_args)

    if cancel_token and cancel_token.is_cancelled():
        if check:
            raise FFmpegCancelledError("FFmpeg operation was cancelled before start.")
        return FFmpegRunResult(
            success=False,
            returncode=-1,
            command=cmd,
            output_path=resolved_output,
            cancelled=True,
            error_message="Operation cancelled before start.",
        )

    start_wall = time.monotonic()
    stderr_tail: Deque[str] = deque(maxlen=150)

    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=_windows_no_window_flags(),
        )
    except OSError as exc:
        if check:
            raise FFmpegExecutionError(f"Failed to launch FFmpeg: {exc}") from exc
        return FFmpegRunResult(
            success=False,
            returncode=-1,
            command=cmd,
            output_path=resolved_output,
            error_message=f"Failed to launch FFmpeg: {exc}",
        )

    cancelled = False
    watcher_stop = threading.Event()
    watcher_thread: Optional[threading.Thread] = None

    if cancel_token is not None:
        def _watch_cancel() -> None:
            while not watcher_stop.is_set():
                if cancel_token.is_cancelled():
                    _terminate_process(proc)
                    return
                watcher_stop.wait(0.15)

        watcher_thread = threading.Thread(target=_watch_cancel, daemon=True)
        watcher_thread.start()

    try:
        if proc.stderr is not None:
            for line in _iter_cr_lf_lines(proc.stderr):
                cleaned = line.strip()
                if not cleaned:
                    continue
                stderr_tail.append(cleaned)
                if cancel_token and cancel_token.is_cancelled():
                    cancelled = True
                    _terminate_process(proc)
                    break
                if progress_callback is not None:
                    progress = _parse_progress_line(cleaned, total_duration_sec)
                    if progress is not None:
                        progress_callback(progress)

        returncode = proc.wait()
    finally:
        watcher_stop.set()
        if watcher_thread is not None:
            watcher_thread.join(timeout=1.0)
        if proc.stderr is not None:
            try:
                proc.stderr.close()
            except OSError:
                pass

    if cancel_token and cancel_token.is_cancelled():
        cancelled = True

    elapsed_wall = round(time.monotonic() - start_wall, 3)

    if cancelled:
        if cleanup_partial_output:
            _safe_remove_partial_output(resolved_output)
        if check:
            raise FFmpegCancelledError("FFmpeg render cancelled by user.")
        return FFmpegRunResult(
            success=False,
            returncode=returncode,
            command=cmd,
            output_path=resolved_output,
            stderr_tail=list(stderr_tail),
            cancelled=True,
            error_message="FFmpeg execution cancelled by user.",
            elapsed_wall_sec=elapsed_wall,
        )

    if returncode != 0:
        if cleanup_partial_output:
            _safe_remove_partial_output(resolved_output)
        tail_msg = "\n".join(list(stderr_tail)[-8:])
        err_msg = f"FFmpeg failed with exit code {returncode}."
        if tail_msg:
            err_msg = f"{err_msg}\n{tail_msg}"
        if check:
            raise FFmpegExecutionError(err_msg)
        return FFmpegRunResult(
            success=False,
            returncode=returncode,
            command=cmd,
            output_path=resolved_output,
            stderr_tail=list(stderr_tail),
            cancelled=False,
            error_message=err_msg,
            elapsed_wall_sec=elapsed_wall,
        )

    if progress_callback is not None:
        progress_callback(
            FFmpegProgress(
                percent=100.0,
                elapsed_media_sec=total_duration_sec,
                total_duration_sec=total_duration_sec,
                fps=None,
                speed=None,
                raw_line="Completed",
            )
        )

    return FFmpegRunResult(
        success=True,
        returncode=0,
        command=cmd,
        output_path=resolved_output,
        stderr_tail=list(stderr_tail),
        cancelled=False,
        error_message=None,
        elapsed_wall_sec=elapsed_wall,
    )
