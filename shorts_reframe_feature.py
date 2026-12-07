"""Dedicated SHORTS workflow module for TRICK A4IF COPYRIGHT REMOVER.

Handles 9:16 vertical reframing (default 720x1280), AUTO/MANUAL/CENTER crop
with optional OpenCV + NumPy face/motion subject tracking (with safe center
fallback when unavailable), real FFmpeg silencedetect gap removal, voice/BGM
mixing with optional ducking, optional caption text, Trial/License gating, and
real FFmpeg execution with live progress and cancellation.
"""

from __future__ import annotations

import platform
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from app_config import (
    AppPaths,
    DEFAULT_SHORTS_CROP_MODE,
    DEFAULT_SHORTS_HEIGHT,
    DEFAULT_SHORTS_MIN_SILENCE_SEC,
    DEFAULT_SHORTS_SILENCE_THRESHOLD_DB,
    DEFAULT_SHORTS_WIDTH,
    PerformanceProfile,
    PerformanceTier,
    ensure_directories,
    get_app_paths,
    get_performance_profile,
    sanitize_filename,
)
from ffmpeg_core import (
    CancellationToken,
    FFmpegCoreError,
    FFmpegRunResult,
    MediaInfo,
    ProgressCallback,
    build_audio_voice_filter,
    build_encoding_args,
    escape_drawtext,
    escape_filter_path,
    make_even,
    probe_media,
    require_ffmpeg,
    require_ffprobe,
    run_ffmpeg_command,
)
from trial_license_engine import (
    AccessDecision,
    FeatureModule,
    TrialLicenseEngine,
)

try:
    import cv2  # type: ignore
    import numpy as np  # type: ignore

    _OPENCV_AVAILABLE = True
except ImportError:
    cv2 = None  # type: ignore
    np = None  # type: ignore
    _OPENCV_AVAILABLE = False


SHORTS_CROP_MODES: Tuple[str, ...] = ("AUTO", "MANUAL", "CENTER")
SHORTS_FRAMING_STYLES: Tuple[str, ...] = ("crop", "blur_pillar")
MAX_SILENCE_KEEP_SEGMENTS = 50


@dataclass(frozen=True)
class ShortsConfig:
    """Configuration parameters for a SHORTS 9:16 vertical reframe job."""

    input_video_path: Path
    output_dir: Optional[Path] = None
    output_path: Optional[Path] = None
    output_filename: Optional[str] = None

    target_width: int = DEFAULT_SHORTS_WIDTH
    target_height: int = DEFAULT_SHORTS_HEIGHT
    crop_mode: str = DEFAULT_SHORTS_CROP_MODE.upper()
    framing_style: str = "crop"
    x_offset_ratio: float = 0.5
    y_offset_ratio: float = 0.5

    # Audio balance & background music
    bgm_audio_path: Optional[Path] = None
    voice_gain_db: float = 0.0
    bgm_gain_db: float = -12.0
    bgm_ducking: bool = True
    voice_clean_strength: float = 0.0
    loudness_normalize: bool = False

    # Silence / gap cutting
    remove_silence: bool = False
    silence_threshold_db: float = DEFAULT_SHORTS_SILENCE_THRESHOLD_DB
    min_silence_sec: float = DEFAULT_SHORTS_MIN_SILENCE_SEC

    # Optional caption overlay
    caption_text: str = ""
    caption_position: str = "bottom"

    performance_tier: PerformanceTier = PerformanceTier.MEDIUM


@dataclass(frozen=True)
class FocalSample:
    """Sampled subject focal center in normalized [0.0, 1.0] coordinates."""

    time_sec: float
    cx_ratio: float
    cy_ratio: float
    source: str


@dataclass(frozen=True)
class KeepSegment:
    """Non-silent time interval [start_sec, end_sec] retained in output."""

    start_sec: float
    end_sec: float


@dataclass(frozen=True)
class ShortsPlan:
    """Validated media inspection, tracking samples, and cut segments."""

    input_info: MediaInfo
    bgm_info: Optional[MediaInfo]
    output_path: Path
    target_width: int
    target_height: int
    crop_mode: str
    framing_style: str
    crop_width: int
    crop_height: int
    focal_x_ratio: float
    focal_y_ratio: float
    focal_timeline: List[FocalSample]
    tracking_backend: str
    keep_segments: List[KeepSegment]
    effective_duration_sec: float
    profile: PerformanceProfile
    warnings: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class ShortsResult:
    """Final outcome of a SHORTS reframe render."""

    success: bool
    output_path: Optional[Path]
    duration_sec: float
    width: int
    height: int
    tracking_backend: str
    segments_kept: int
    cancelled: bool = False
    error_message: Optional[str] = None
    license_decision: Optional[AccessDecision] = None
    ffmpeg_result: Optional[FFmpegRunResult] = None
    warnings: List[str] = field(default_factory=list)


_SILENCE_START_RE = re.compile(r"silence_start:\s*(-?\d+(?:\.\d+)?)")
_SILENCE_END_RE = re.compile(r"silence_end:\s*(-?\d+(?:\.\d+)?)")


def is_opencv_tracking_available() -> bool:
    """Return True if both OpenCV (cv2) and NumPy are importable at runtime."""
    return _OPENCV_AVAILABLE


def _windows_no_window_flags() -> int:
    if sys.platform == "win32" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        return int(subprocess.CREATE_NO_WINDOW)
    return 0


def _find_system_font_path() -> Optional[Path]:
    candidates: List[Path] = []
    system_name = platform.system().lower()
    if system_name == "windows":
        candidates.extend(
            [
                Path("C:/Windows/Fonts/segoeui.ttf"),
                Path("C:/Windows/Fonts/arial.ttf"),
                Path("C:/Windows/Fonts/calibrib.ttf"),
            ]
        )
    elif system_name == "darwin":
        candidates.extend(
            [
                Path("/System/Library/Fonts/Helvetica.ttc"),
                Path("/Library/Fonts/Arial.ttf"),
            ]
        )
    else:
        candidates.extend(
            [
                Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
                Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
                Path("/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf"),
            ]
        )
    for font_path in candidates:
        if font_path.is_file():
            return font_path
    return None


def _clamp_portrait_dimensions(
    width: int,
    height: int,
    profile: PerformanceProfile,
) -> Tuple[int, int]:
    """Clamp target dimensions cleanly while respecting portrait (9:16) orientation."""
    req_w = make_even(max(120, width))
    req_h = make_even(max(120, height))
    if req_h >= req_w:
        max_w = min(profile.max_output_width, profile.max_output_height)
        max_h = max(profile.max_output_width, profile.max_output_height)
    else:
        max_w = max(profile.max_output_width, profile.max_output_height)
        max_h = min(profile.max_output_width, profile.max_output_height)

    ratio = min(1.0, max_w / float(req_w), max_h / float(req_h))
    return make_even(int(round(req_w * ratio))), make_even(int(round(req_h * ratio)))


def _compute_crop_box_size(
    src_w: int,
    src_h: int,
    target_w: int,
    target_h: int,
) -> Tuple[int, int]:
    """Compute the largest even crop box inside (src_w, src_h) matching target aspect ratio."""
    target_ar = target_w / float(target_h)
    src_ar = src_w / float(src_h)

    if src_ar > target_ar:
        crop_h = make_even(src_h)
        crop_w = make_even(min(src_w, int(round(crop_h * target_ar))))
    else:
        crop_w = make_even(src_w)
        crop_h = make_even(min(src_h, int(round(crop_w / target_ar))))
    return min(src_w, crop_w), min(src_h, crop_h)


def _resolve_output_path(config: ShortsConfig, paths: AppPaths) -> Path:
    if config.output_path is not None:
        return Path(config.output_path).resolve()

    out_dir = Path(config.output_dir).resolve() if config.output_dir else paths.output_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    if config.output_filename and config.output_filename.strip():
        raw_name = Path(config.output_filename.strip())
        stem = sanitize_filename(raw_name.stem, fallback="shorts_output")
        ext = raw_name.suffix.lower() if raw_name.suffix.lower() in (".mp4", ".mkv", ".mov") else ".mp4"
    else:
        in_stem = sanitize_filename(Path(config.input_video_path).stem, fallback="shorts")
        stem = f"{in_stem}_shorts_9x16"
        ext = ".mp4"

    candidate = out_dir / f"{stem}{ext}"
    counter = 1
    while candidate.exists():
        candidate = out_dir / f"{stem}_{counter}{ext}"
        counter += 1
    return candidate


def analyze_subject_focal_points(
    video_path: Path,
    duration_sec: float,
    profile: PerformanceProfile,
    *,
    cancel_token: Optional[CancellationToken] = None,
) -> Tuple[float, float, List[FocalSample], str, Optional[str]]:
    """Sample frames using OpenCV + NumPy to detect face/motion focal coordinates.

    Falls back cleanly to deterministic center (0.5, 0.5) if OpenCV or NumPy is
    unavailable or if video frames cannot be decoded.
    """
    if not _OPENCV_AVAILABLE:
        return (
            0.5,
            0.5,
            [FocalSample(0.0, 0.5, 0.5, "center")],
            "center_fallback",
            "OpenCV/NumPy not installed; using deterministic center crop fallback.",
        )

    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        return (
            0.5,
            0.5,
            [FocalSample(0.0, 0.5, 0.5, "center")],
            "center_fallback",
            "OpenCV could not open video stream; using center crop fallback.",
        )

    samples: List[FocalSample] = []
    warning: Optional[str] = None
    try:
        native_fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
        if native_fps <= 0.0:
            native_fps = 30.0
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if total_frames <= 0 and duration_sec > 0:
            total_frames = int(duration_sec * native_fps)

        # Bound total sampled frames to keep low-end CPUs responsive
        max_samples = 90 if profile.tier == PerformanceTier.LOW else (160 if profile.tier == PerformanceTier.MEDIUM else 240)
        desired_samples = max(1, int(max(1.0, duration_sec) * profile.analysis_sample_fps))
        target_samples = min(max_samples, desired_samples)
        frame_step = max(1, total_frames // target_samples) if total_frames > 0 else max(1, int(native_fps / profile.analysis_sample_fps))

        cascade_path = Path(cv2.data.haarcascades) / "haarcascade_frontalface_default.xml"
        face_cascade = cv2.CascadeClassifier(str(cascade_path)) if cascade_path.is_file() else None
        if face_cascade is not None and face_cascade.empty():
            face_cascade = None

        prev_gray = None
        ema_x = 0.5
        ema_y = 0.5
        alpha = 0.35
        frame_idx = 0

        while frame_idx < max(1, total_frames) and len(samples) < max_samples:
            if cancel_token and cancel_token.is_cancelled():
                break
            cap.set(cv2.CAP_PROP_POS_FRAMES, frame_idx)
            ok, frame = cap.read()
            if not ok or frame is None:
                break

            h, w = frame.shape[:2]
            if w <= 0 or h <= 0:
                frame_idx += frame_step
                continue

            scale = min(1.0, profile.analysis_max_width / float(w))
            if scale < 1.0:
                small = cv2.resize(frame, (max(32, int(w * scale)), max(32, int(h * scale))))
            else:
                small = frame

            sh, sw = small.shape[:2]
            gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
            gray_blur = cv2.GaussianBlur(gray, (5, 5), 0)

            cx_raw: Optional[float] = None
            cy_raw: Optional[float] = None
            source_kind = "center"

            if face_cascade is not None:
                faces = face_cascade.detectMultiScale(
                    gray,
                    scaleFactor=1.15,
                    minNeighbors=4,
                    minSize=(max(18, sw // 14), max(18, sh // 14)),
                )
                if len(faces) > 0:
                    fx, fy, fw, fh = max(faces, key=lambda box: int(box[2]) * int(box[3]))
                    cx_raw = (fx + fw * 0.5) / float(sw)
                    cy_raw = (fy + fh * 0.45) / float(sh)
                    source_kind = "face"

            if cx_raw is None and prev_gray is not None:
                diff = cv2.absdiff(prev_gray, gray_blur)
                _, thresh = cv2.threshold(diff, 22, 255, cv2.THRESH_BINARY)
                ys, xs = np.where(thresh > 0)
                if len(xs) >= max(20, (sw * sh) // 250):
                    cx_raw = float(np.mean(xs)) / float(sw)
                    cy_raw = float(np.mean(ys)) / float(sh)
                    source_kind = "motion"

            prev_gray = gray_blur

            if cx_raw is not None and cy_raw is not None:
                cx_clamped = max(0.0, min(1.0, cx_raw))
                cy_clamped = max(0.0, min(1.0, cy_raw))
                ema_x = (1.0 - alpha) * ema_x + alpha * cx_clamped
                ema_y = (1.0 - alpha) * ema_y + alpha * cy_clamped
                t_sec = round(frame_idx / native_fps, 3)
                samples.append(FocalSample(t_sec, round(ema_x, 4), round(ema_y, 4), source_kind))
            elif not samples:
                t_sec = round(frame_idx / native_fps, 3)
                samples.append(FocalSample(t_sec, 0.5, 0.5, "center"))

            frame_idx += frame_step
    finally:
        cap.release()

    if not samples:
        return (
            0.5,
            0.5,
            [FocalSample(0.0, 0.5, 0.5, "center")],
            "center_fallback",
            "No frames analyzed; using center crop fallback.",
        )

    face_or_motion = [s for s in samples if s.source in ("face", "motion")]
    pool = face_or_motion or samples
    avg_x = sum(s.cx_ratio for s in pool) / float(len(pool))
    avg_y = sum(s.cy_ratio for s in pool) / float(len(pool))
    backend = "opencv_face_motion" if face_or_motion else "center_fallback"
    if not face_or_motion:
        warning = "No clear face or dominant motion detected; centered crop selected."
    return round(avg_x, 4), round(avg_y, 4), samples, backend, warning


def detect_non_silent_segments(
    video_path: Path,
    duration_sec: float,
    threshold_db: float,
    min_silence_sec: float,
    *,
    paths: Optional[AppPaths] = None,
) -> Tuple[List[KeepSegment], Optional[str]]:
    """Use FFmpeg silencedetect to identify active non-silent segments to keep."""
    if duration_sec <= 0.0:
        return [], None

    ffmpeg_bin = require_ffmpeg(paths=paths)
    clamped_thresh = max(-70.0, min(-5.0, float(threshold_db)))
    clamped_min_sil = max(0.15, min(10.0, float(min_silence_sec)))

    cmd = [
        str(ffmpeg_bin),
        "-hide_banner",
        "-nostdin",
        "-i",
        str(video_path),
        "-vn",
        "-af",
        f"silencedetect=noise={clamped_thresh:.1f}dB:d={clamped_min_sil:.2f}",
        "-f",
        "null",
        "-",
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=_windows_no_window_flags(),
    )

    silences: List[Tuple[float, float]] = []
    open_start: Optional[float] = None
    for line in (proc.stderr or "").splitlines():
        m_start = _SILENCE_START_RE.search(line)
        if m_start:
            open_start = max(0.0, float(m_start.group(1)))
            continue
        m_end = _SILENCE_END_RE.search(line)
        if m_end and open_start is not None:
            end_val = min(duration_sec, float(m_end.group(1)))
            if end_val > open_start:
                silences.append((open_start, end_val))
            open_start = None

    if open_start is not None and open_start < duration_sec:
        silences.append((open_start, duration_sec))

    if not silences:
        return [KeepSegment(0.0, round(duration_sec, 3))], None

    # Invert silent gaps into kept active segments with tiny 0.06s safety padding
    pad = 0.06
    keep: List[KeepSegment] = []
    cursor = 0.0
    for s_start, s_end in silences:
        seg_end = min(duration_sec, s_start + pad)
        if seg_end - cursor >= 0.18:
            keep.append(KeepSegment(round(cursor, 3), round(seg_end, 3)))
        cursor = max(cursor, s_end - pad)

    if duration_sec - cursor >= 0.18:
        keep.append(KeepSegment(round(cursor, 3), round(duration_sec, 3)))

    if not keep:
        return (
            [KeepSegment(0.0, round(duration_sec, 3))],
            "Silence detection flagged almost the entire track; keeping full clip to prevent empty output.",
        )

    # Cap segment count safely so filter_complex stays fast and within OS limits
    warning: Optional[str] = None
    while len(keep) > MAX_SILENCE_KEEP_SEGMENTS:
        # Merge the pair with the smallest gap between them
        best_idx = 0
        best_gap = float("inf")
        for idx in range(len(keep) - 1):
            gap = keep[idx + 1].start_sec - keep[idx].end_sec
            if gap < best_gap:
                best_gap = gap
                best_idx = idx
        merged = KeepSegment(keep[best_idx].start_sec, keep[best_idx + 1].end_sec)
        keep[best_idx : best_idx + 2] = [merged]
        warning = f"Merged closely spaced silence cuts to stay within {MAX_SILENCE_KEEP_SEGMENTS} segments."

    return keep, warning


def _downsample_focal_keyframes(
    samples: Sequence[FocalSample],
    max_keyframes: int = 12,
) -> List[FocalSample]:
    if len(samples) <= max_keyframes:
        return list(samples)
    step = (len(samples) - 1) / float(max_keyframes - 1)
    return [samples[int(round(i * step))] for i in range(max_keyframes)]


def _build_dynamic_crop_expression(
    samples: Sequence[FocalSample],
    src_dim: int,
    crop_dim: int,
    axis: str,
) -> str:
    """Build an FFmpeg piecewise crop offset expression from sampled focal ratios."""
    max_offset = max(0, src_dim - crop_dim)
    if max_offset == 0:
        return "0"

    vals = [s.cx_ratio if axis == "x" else s.cy_ratio for s in samples]
    if not vals or (max(vals) - min(vals) < 0.06):
        avg_ratio = sum(vals) / float(len(vals)) if vals else 0.5
        return str(max(0, min(max_offset, int(round(avg_ratio * max_offset)))))

    keyframes = _downsample_focal_keyframes(samples, max_keyframes=12)
    coords = [
        max(0, min(max_offset, int(round((kf.cx_ratio if axis == "x" else kf.cy_ratio) * max_offset))))
        for kf in keyframes
    ]

    expr = str(coords[-1])
    for idx in range(len(keyframes) - 2, -1, -1):
        t_next = keyframes[idx + 1].time_sec
        expr = f"if(lt(t\\,{t_next:.3f})\\,{coords[idx]}\\,{expr})"
    return expr


def prepare_shorts_plan(
    config: ShortsConfig,
    *,
    paths: Optional[AppPaths] = None,
    cancel_token: Optional[CancellationToken] = None,
) -> ShortsPlan:
    """Validate inputs, inspect streams, analyze subject focal crop, and detect silence."""
    resolved_paths = ensure_directories(paths or get_app_paths())
    require_ffmpeg(paths=resolved_paths)
    require_ffprobe(paths=resolved_paths)

    warnings: List[str] = []
    crop_mode = config.crop_mode.strip().upper()
    if crop_mode not in SHORTS_CROP_MODES:
        warnings.append(f"Unknown crop_mode '{config.crop_mode}'; defaulting to 'AUTO'.")
        crop_mode = "AUTO"

    framing_style = config.framing_style.strip().lower()
    if framing_style not in SHORTS_FRAMING_STYLES:
        warnings.append(f"Unknown framing_style '{config.framing_style}'; defaulting to 'crop'.")
        framing_style = "crop"

    input_info = probe_media(config.input_video_path, paths=resolved_paths)
    if not input_info.has_video or input_info.width <= 0 or input_info.height <= 0:
        raise ValueError(f"Input file '{input_info.path.name}' has no valid video stream.")
    if input_info.duration_sec <= 0.0:
        raise ValueError(f"Input video '{input_info.path.name}' has zero or unreadable duration.")

    bgm_info: Optional[MediaInfo] = None
    if config.bgm_audio_path is not None:
        bgm_info = probe_media(config.bgm_audio_path, paths=resolved_paths)
        if not bgm_info.has_audio:
            raise ValueError(f"BGM file '{bgm_info.path.name}' does not contain an audio stream.")

    profile = get_performance_profile(config.performance_tier)
    target_w, target_h = _clamp_portrait_dimensions(config.target_width, config.target_height, profile)
    if (target_w, target_h) != (make_even(config.target_width), make_even(config.target_height)):
        warnings.append(
            f"Target resolution adjusted to {target_w}x{target_h} for '{profile.label}' profile."
        )

    crop_w, crop_h = _compute_crop_box_size(input_info.width, input_info.height, target_w, target_h)

    if crop_mode == "MANUAL":
        focal_x = max(0.0, min(1.0, float(config.x_offset_ratio)))
        focal_y = max(0.0, min(1.0, float(config.y_offset_ratio)))
        focal_timeline = [FocalSample(0.0, focal_x, focal_y, "manual")]
        tracking_backend = "manual"
    elif crop_mode == "CENTER" or framing_style == "blur_pillar":
        focal_x, focal_y = 0.5, 0.5
        focal_timeline = [FocalSample(0.0, 0.5, 0.5, "center")]
        tracking_backend = "center_fallback"
    else:
        focal_x, focal_y, focal_timeline, tracking_backend, track_warn = analyze_subject_focal_points(
            input_info.path,
            input_info.duration_sec,
            profile,
            cancel_token=cancel_token,
        )
        if track_warn:
            warnings.append(track_warn)

    if config.remove_silence:
        if input_info.has_audio:
            keep_segments, sil_warn = detect_non_silent_segments(
                input_info.path,
                input_info.duration_sec,
                config.silence_threshold_db,
                config.min_silence_sec,
                paths=resolved_paths,
            )
            if sil_warn:
                warnings.append(sil_warn)
        else:
            keep_segments = [KeepSegment(0.0, round(input_info.duration_sec, 3))]
            warnings.append("Silence removal skipped because input video has no audio stream.")
    else:
        keep_segments = [KeepSegment(0.0, round(input_info.duration_sec, 3))]

    effective_duration = sum(max(0.0, seg.end_sec - seg.start_sec) for seg in keep_segments)
    out_path = _resolve_output_path(config, resolved_paths)

    return ShortsPlan(
        input_info=input_info,
        bgm_info=bgm_info,
        output_path=out_path,
        target_width=target_w,
        target_height=target_h,
        crop_mode=crop_mode,
        framing_style=framing_style,
        crop_width=crop_w,
        crop_height=crop_h,
        focal_x_ratio=focal_x,
        focal_y_ratio=focal_y,
        focal_timeline=focal_timeline,
        tracking_backend=tracking_backend,
        keep_segments=keep_segments,
        effective_duration_sec=round(effective_duration, 3),
        profile=profile,
        warnings=warnings,
    )


def build_shorts_ffmpeg_args(
    config: ShortsConfig,
    plan: ShortsPlan,
) -> Tuple[List[str], bool]:
    """Build complete FFmpeg CLI args for 9:16 reframing, silence cut, and audio mixing."""
    args: List[str] = ["-i", str(plan.input_info.path)]
    bgm_idx: Optional[int] = None
    if plan.bgm_info is not None:
        bgm_idx = 1
        args.extend(["-stream_loop", "-1", "-i", str(plan.bgm_info.path)])

    filters: List[str] = []
    has_main_audio = plan.input_info.has_audio
    segments = plan.keep_segments
    is_full_single = (
        len(segments) == 1
        and segments[0].start_sec <= 0.01
        and abs(segments[0].end_sec - plan.input_info.duration_sec) <= 0.05
    )

    # 1. Trim/concat segments if silence removal shortened the timeline
    if is_full_single:
        v_src_label = "0:v"
        a_src_label = "0:a" if has_main_audio else None
    elif len(segments) == 1:
        seg = segments[0]
        filters.append(f"[0:v]trim=start={seg.start_sec:.3f}:end={seg.end_sec:.3f},setpts=PTS-STARTPTS[v_trim]")
        v_src_label = "v_trim"
        if has_main_audio:
            filters.append(f"[0:a]atrim=start={seg.start_sec:.3f}:end={seg.end_sec:.3f},asetpts=PTS-STARTPTS[a_trim]")
            a_src_label = "a_trim"
        else:
            a_src_label = None
    else:
        concat_inputs: List[str] = []
        for idx, seg in enumerate(segments):
            filters.append(
                f"[0:v]trim=start={seg.start_sec:.3f}:end={seg.end_sec:.3f},setpts=PTS-STARTPTS[v_s{idx}]"
            )
            concat_inputs.append(f"[v_s{idx}]")
            if has_main_audio:
                filters.append(
                    f"[0:a]atrim=start={seg.start_sec:.3f}:end={seg.end_sec:.3f},asetpts=PTS-STARTPTS[a_s{idx}]"
                )
                concat_inputs.append(f"[a_s{idx}]")
        if has_main_audio:
            filters.append(
                f"{''.join(concat_inputs)}concat=n={len(segments)}:v=1:a=1[v_trim][a_trim]"
            )
            a_src_label = "a_trim"
        else:
            filters.append(
                f"{''.join(concat_inputs)}concat=n={len(segments)}:v=1:a=0[v_trim]"
            )
            a_src_label = None
        v_src_label = "v_trim"

    # 2. Vertical 9:16 reframing (crop vs blur_pillar)
    tw, th = plan.target_width, plan.target_height
    if plan.framing_style == "blur_pillar":
        filters.append(f"[{v_src_label}]split=2[v_bg_in][v_fg_in]")
        filters.append(
            f"[v_bg_in]scale={tw}:{th}:force_original_aspect_ratio=increase,"
            f"crop={tw}:{th},boxblur=18:2[v_bg]"
        )
        filters.append(
            f"[v_fg_in]scale={tw}:{th}:force_original_aspect_ratio=decrease[v_fg]"
        )
        filters.append("[v_bg][v_fg]overlay=(W-w)/2:(H-h)/2,setsar=1,format=yuv420p[v_reframed]")
        current_v = "v_reframed"
    else:
        cw, ch = plan.crop_width, plan.crop_height
        if plan.crop_mode == "AUTO" and is_full_single and len(plan.focal_timeline) > 1:
            x_expr = _build_dynamic_crop_expression(plan.focal_timeline, plan.input_info.width, cw, "x")
            y_expr = _build_dynamic_crop_expression(plan.focal_timeline, plan.input_info.height, ch, "y")
            crop_expr = f"crop={cw}:{ch}:{x_expr}:{y_expr}"
        else:
            max_x = max(0, plan.input_info.width - cw)
            max_y = max(0, plan.input_info.height - ch)
            cx = max(0, min(max_x, int(round(plan.focal_x_ratio * max_x))))
            cy = max(0, min(max_y, int(round(plan.focal_y_ratio * max_y))))
            crop_expr = f"crop={cw}:{ch}:{cx}:{cy}"

        filters.append(f"[{v_src_label}]{crop_expr},scale={tw}:{th},setsar=1,format=yuv420p[v_reframed]")
        current_v = "v_reframed"

    # 3. Optional caption overlay
    cleaned_caption = config.caption_text.strip()
    if cleaned_caption:
        font_path = _find_system_font_path()
        font_part = f":fontfile='{escape_filter_path(font_path)}'" if font_path else ""
        font_size = max(22, min(54, int(tw * 0.055)))
        pos = config.caption_position.strip().lower()
        if pos == "top":
            y_expr = "48"
        elif pos == "center":
            y_expr = "(h-text_h)/2"
        else:
            y_expr = "h-th-96"
        filters.append(
            f"[{current_v}]drawtext=text='{escape_drawtext(cleaned_caption)}'"
            f"{font_part}:fontsize={font_size}:fontcolor=white:"
            f"box=1:boxcolor=black@0.62:boxborderw=12:"
            f"x=(w-text_w)/2:y={y_expr}[v_out]"
        )
        current_v = "v_out"

    # 4. Audio voice/BGM mixing, optional DSP clarity/loudnorm, & sidechain ducking
    include_audio = False
    voice_db = max(-30.0, min(18.0, float(config.voice_gain_db)))
    bgm_db = max(-42.0, min(12.0, float(config.bgm_gain_db)))
    eff_dur = max(0.2, plan.effective_duration_sec)
    afmt = "aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo"
    voice_dsp = build_audio_voice_filter(
        voice_clear_strength=max(0.0, min(1.0, float(config.voice_clean_strength))),
        normalize=bool(config.loudness_normalize),
        noise_reduction_mode="gentle" if plan.profile.tier == PerformanceTier.LOW else "balanced",
    )
    voice_dsp_part = f",{voice_dsp}" if voice_dsp else ""

    if a_src_label is not None and bgm_idx is not None:
        include_audio = True
        filters.append(
            f"[{a_src_label}]aresample=async=1:first_pts=0,{afmt},highpass=f=80"
            f"{voice_dsp_part},volume={voice_db:.2f}dB,{afmt}[a_voice]"
        )
        filters.append(
            f"[{bgm_idx}:a]atrim=duration={eff_dur:.3f},asetpts=PTS-STARTPTS,"
            f"aresample=async=1,{afmt},volume={bgm_db:.2f}dB[a_bgm]"
        )
        if config.bgm_ducking:
            filters.append("[a_voice]asplit=2[a_v_mix][a_v_sc]")
            filters.append(
                f"[a_bgm][a_v_sc]sidechaincompress=threshold=0.03:ratio=4:attack=25:release=250,{afmt}[a_bgm_duck]"
            )
            filters.append(
                f"[a_v_mix][a_bgm_duck]amix=inputs=2:duration=first:normalize=0,{afmt}[a_out]"
            )
        else:
            filters.append(
                f"[a_voice][a_bgm]amix=inputs=2:duration=first:normalize=0,{afmt}[a_out]"
            )
    elif a_src_label is not None:
        include_audio = True
        filters.append(
            f"[{a_src_label}]aresample=async=1:first_pts=0,{afmt}"
            f"{voice_dsp_part},volume={voice_db:.2f}dB,{afmt}[a_out]"
        )
    elif bgm_idx is not None:
        include_audio = True
        filters.append(
            f"[{bgm_idx}:a]atrim=duration={eff_dur:.3f},asetpts=PTS-STARTPTS,"
            f"aresample=async=1,{afmt},volume={bgm_db:.2f}dB[a_out]"
        )

    args.extend(["-filter_complex", ";".join(filters), "-map", f"[{current_v}]"])
    if include_audio:
        args.extend(["-map", "[a_out]"])
    args.extend(["-t", f"{eff_dur:.3f}"])
    args.extend(build_encoding_args(plan.profile, include_audio=include_audio))
    args.append(str(plan.output_path))
    return args, include_audio


def execute_shorts_reframe(
    config: ShortsConfig,
    *,
    license_engine: Optional[TrialLicenseEngine] = None,
    paths: Optional[AppPaths] = None,
    progress_callback: Optional[ProgressCallback] = None,
    cancel_token: Optional[CancellationToken] = None,
) -> ShortsResult:
    """Validate license/inputs, reframe to 9:16 SHORTS via FFmpeg, and record export usage."""
    resolved_paths = ensure_directories(paths or get_app_paths())
    engine = license_engine or TrialLicenseEngine(paths=resolved_paths)

    access = engine.check_feature_access(FeatureModule.SHORTS)
    if not access.allowed:
        return ShortsResult(
            success=False,
            output_path=None,
            duration_sec=0.0,
            width=0,
            height=0,
            tracking_backend="none",
            segments_kept=0,
            error_message=access.reason,
            license_decision=access,
        )

    try:
        plan = prepare_shorts_plan(config, paths=resolved_paths, cancel_token=cancel_token)
    except (FileNotFoundError, ValueError, FFmpegCoreError) as exc:
        return ShortsResult(
            success=False,
            output_path=None,
            duration_sec=0.0,
            width=0,
            height=0,
            tracking_backend="none",
            segments_kept=0,
            error_message=str(exc),
            license_decision=access,
        )

    if cancel_token and cancel_token.is_cancelled():
        return ShortsResult(
            success=False,
            output_path=None,
            duration_sec=plan.effective_duration_sec,
            width=plan.target_width,
            height=plan.target_height,
            tracking_backend=plan.tracking_backend,
            segments_kept=len(plan.keep_segments),
            cancelled=True,
            error_message="SHORTS render cancelled during analysis.",
            license_decision=access,
            warnings=plan.warnings,
        )

    ffmpeg_args, _ = build_shorts_ffmpeg_args(config, plan)
    run_res = run_ffmpeg_command(
        ffmpeg_args,
        total_duration_sec=plan.effective_duration_sec,
        output_path=plan.output_path,
        progress_callback=progress_callback,
        cancel_token=cancel_token,
        cleanup_partial_output=True,
        paths=resolved_paths,
        check=False,
    )

    if run_res.cancelled:
        return ShortsResult(
            success=False,
            output_path=None,
            duration_sec=plan.effective_duration_sec,
            width=plan.target_width,
            height=plan.target_height,
            tracking_backend=plan.tracking_backend,
            segments_kept=len(plan.keep_segments),
            cancelled=True,
            error_message=run_res.error_message or "SHORTS render cancelled.",
            license_decision=access,
            ffmpeg_result=run_res,
            warnings=plan.warnings,
        )

    if not run_res.success or not plan.output_path.is_file() or plan.output_path.stat().st_size <= 0:
        return ShortsResult(
            success=False,
            output_path=None,
            duration_sec=plan.effective_duration_sec,
            width=plan.target_width,
            height=plan.target_height,
            tracking_backend=plan.tracking_backend,
            segments_kept=len(plan.keep_segments),
            cancelled=False,
            error_message=run_res.error_message or "FFmpeg failed to produce a valid SHORTS output.",
            license_decision=access,
            ffmpeg_result=run_res,
            warnings=plan.warnings,
        )

    updated_decision = engine.record_export_usage(FeatureModule.SHORTS)
    return ShortsResult(
        success=True,
        output_path=plan.output_path,
        duration_sec=plan.effective_duration_sec,
        width=plan.target_width,
        height=plan.target_height,
        tracking_backend=plan.tracking_backend,
        segments_kept=len(plan.keep_segments),
        cancelled=False,
        error_message=None,
        license_decision=updated_decision,
        ffmpeg_result=run_res,
        warnings=plan.warnings,
    )
