"""Dedicated MOVIE CUT workflow module for TRICK A4IF COPYRIGHT REMOVER.

Handles timeline trim clamping, optional personal video overlay/clear,
AUTO/MANUAL crop and Fit/Fit - no stretch scaling, transparent FFmpeg audio DSP
(voice-band reduction and background music attenuation via Voice Clear
Strength), Mirror and periodic Flip-every intervals, FREEZE (Play for / Freeze
for) segment holds, COLOUR GRADING (with reset defaults), Trial/License gating,
and real FFmpeg filter-graph execution with live progress and cancellation.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple

from app_config import (
    AppPaths,
    DEFAULT_COLOUR_GRADING,
    DEFAULT_MOVIE_CUT_CROP_MODE,
    DEFAULT_MOVIE_CUT_FIT_MODE,
    DEFAULT_MOVIE_CUT_FLIP_EVERY_SEC,
    DEFAULT_MOVIE_CUT_FREEZE_FOR_SEC,
    DEFAULT_MOVIE_CUT_MIRROR,
    DEFAULT_MOVIE_CUT_PLAY_FOR_SEC,
    DEFAULT_PERSONAL_VIDEO_SCALE,
    DEFAULT_VOICE_CLEAR_STRENGTH,
    MOVIE_CUT_CROP_MODES,
    MOVIE_CUT_FIT_MODES,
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
    build_crop_filter,
    build_encoding_args,
    build_eq_color_filter,
    build_scale_pad_filter,
    build_subtle_zoom_filter,
    clamp_dimensions_to_profile,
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


MAX_FREEZE_CYCLES = 24
PERSONAL_POSITIONS: Tuple[str, ...] = (
    "top_left",
    "top_right",
    "bottom_left",
    "bottom_right",
    "center",
)


@dataclass(frozen=True)
class ManualCropRect:
    """Normalized [0.0, 1.0] crop rectangle for interactive or manual cropping."""

    x_ratio: float = 0.0
    y_ratio: float = 0.0
    width_ratio: float = 1.0
    height_ratio: float = 1.0


@dataclass(frozen=True)
class ColourGradingSettings:
    """Colour grading adjustments matching FFmpeg eq, hue, and colorbalance filters."""

    brightness: float = float(DEFAULT_COLOUR_GRADING["brightness"])
    contrast: float = float(DEFAULT_COLOUR_GRADING["contrast"])
    saturation: float = float(DEFAULT_COLOUR_GRADING["saturation"])
    gamma: float = float(DEFAULT_COLOUR_GRADING["gamma"])
    hue: float = float(DEFAULT_COLOUR_GRADING["hue"])
    temperature: float = float(DEFAULT_COLOUR_GRADING["temperature"])

    @classmethod
    def reset_defaults(cls) -> "ColourGradingSettings":
        """Return neutral colour grading defaults."""
        return cls()


@dataclass(frozen=True)
class MovieCutConfig:
    """Configuration parameters for a MOVIE CUT render job."""

    input_video_path: Path
    output_dir: Optional[Path] = None
    output_path: Optional[Path] = None
    output_filename: Optional[str] = None

    # Timeline trim
    start_sec: float = 0.0
    end_sec: Optional[float] = None

    # Personal video overlay (pass None to clear/disable)
    personal_video_path: Optional[Path] = None
    personal_scale: float = DEFAULT_PERSONAL_VIDEO_SCALE
    personal_position: str = "bottom_right"
    personal_start_sec: float = 0.0
    personal_audio_mix: bool = False

    # Crop & Fit
    crop_mode: str = DEFAULT_MOVIE_CUT_CROP_MODE
    fit_mode: str = DEFAULT_MOVIE_CUT_FIT_MODE
    manual_crop: Optional[ManualCropRect] = None
    target_width: Optional[int] = None
    target_height: Optional[int] = None

    # Transparent FFmpeg DSP audio processing
    ai_voice_cut: bool = False
    background_music_remover: bool = False
    voice_clear_strength: float = DEFAULT_VOICE_CLEAR_STRENGTH
    noise_reduction_mode: str = "balanced"
    loudness_normalize: bool = False

    # Mirror, subtle zoom & periodic Flip
    mirror: bool = DEFAULT_MOVIE_CUT_MIRROR
    flip_every_sec: float = DEFAULT_MOVIE_CUT_FLIP_EVERY_SEC
    subtle_zoom: float = 1.0

    # Freeze interval (Play for X sec, Freeze last frame for Y sec)
    play_for_sec: float = DEFAULT_MOVIE_CUT_PLAY_FOR_SEC
    freeze_for_sec: float = DEFAULT_MOVIE_CUT_FREEZE_FOR_SEC

    # Colour grading
    colour_grading: ColourGradingSettings = field(default_factory=ColourGradingSettings)

    performance_tier: PerformanceTier = PerformanceTier.MEDIUM


@dataclass(frozen=True)
class FreezeCycleSegment:
    """A single play-plus-freeze segment in the trimmed timeline."""

    src_start_sec: float
    src_end_sec: float
    freeze_sec: float


@dataclass(frozen=True)
class MovieCutPlan:
    """Validated media inspection, clamped intervals, and crop/output geometry."""

    input_info: MediaInfo
    personal_info: Optional[MediaInfo]
    output_path: Path
    trim_start_sec: float
    trim_end_sec: float
    trimmed_duration_sec: float
    expected_output_duration_sec: float
    crop_mode: str
    fit_mode: str
    crop_x: int
    crop_y: int
    crop_w: int
    crop_h: int
    output_width: int
    output_height: int
    flip_every_sec: float
    play_for_sec: float
    freeze_for_sec: float
    freeze_cycles: List[FreezeCycleSegment]
    personal_start_sec: float
    personal_end_sec: float
    profile: PerformanceProfile
    warnings: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class MovieCutResult:
    """Final outcome of a MOVIE CUT workflow execution."""

    success: bool
    output_path: Optional[Path]
    duration_sec: float
    width: int
    height: int
    cancelled: bool = False
    error_message: Optional[str] = None
    license_decision: Optional[AccessDecision] = None
    ffmpeg_result: Optional[FFmpegRunResult] = None
    warnings: List[str] = field(default_factory=list)


def _resolve_output_path(config: MovieCutConfig, paths: AppPaths) -> Path:
    if config.output_path is not None:
        return Path(config.output_path).resolve()

    out_dir = Path(config.output_dir).resolve() if config.output_dir else paths.output_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    if config.output_filename and config.output_filename.strip():
        raw_name = Path(config.output_filename.strip())
        stem = sanitize_filename(raw_name.stem, fallback="movie_cut_output")
        ext = raw_name.suffix.lower() if raw_name.suffix.lower() in (".mp4", ".mkv", ".mov") else ".mp4"
    else:
        in_stem = sanitize_filename(Path(config.input_video_path).stem, fallback="movie")
        stem = f"{in_stem}_moviecut"
        ext = ".mp4"

    candidate = out_dir / f"{stem}{ext}"
    counter = 1
    while candidate.exists():
        candidate = out_dir / f"{stem}_{counter}{ext}"
        counter += 1
    return candidate


def _compute_manual_crop_pixels(
    rect: Optional[ManualCropRect],
    src_w: int,
    src_h: int,
) -> Tuple[int, int, int, int]:
    if rect is None:
        return 0, 0, make_even(src_w), make_even(src_h)

    xr = max(0.0, min(0.95, float(rect.x_ratio)))
    yr = max(0.0, min(0.95, float(rect.y_ratio)))
    wr = max(0.05, min(1.0 - xr, float(rect.width_ratio)))
    hr = max(0.05, min(1.0 - yr, float(rect.height_ratio)))

    cw = make_even(max(16, int(round(src_w * wr))))
    ch = make_even(max(16, int(round(src_h * hr))))
    cx = max(0, min(src_w - cw, int(round(src_w * xr))))
    cy = max(0, min(src_h - ch, int(round(src_h * yr))))
    return cx, cy, cw, ch


def _detect_auto_content_crop(
    video_path: Path,
    src_w: int,
    src_h: int,
    start_sec: float,
    end_sec: float,
) -> Tuple[int, int, int, int, Optional[str]]:
    """Detect persistent dark letterbox/pillarbox borders using OpenCV if installed."""
    if not _OPENCV_AVAILABLE:
        return (
            0,
            0,
            make_even(src_w),
            make_even(src_h),
            "OpenCV/NumPy not installed; AUTO crop kept the full source frame safely.",
        )

    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        return (
            0,
            0,
            make_even(src_w),
            make_even(src_h),
            "OpenCV could not inspect frame borders; keeping full source frame.",
        )

    try:
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 30.0)
        if fps <= 0.0:
            fps = 30.0
        span = max(0.1, end_sec - start_sec)
        sample_times = [start_sec + span * frac for frac in (0.15, 0.35, 0.55, 0.75, 0.9)]
        max_acc = None

        for t_sec in sample_times:
            cap.set(cv2.CAP_PROP_POS_FRAMES, int(t_sec * fps))
            ok, frame = cap.read()
            if not ok or frame is None:
                continue
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            if max_acc is None:
                max_acc = gray
            else:
                max_acc = np.maximum(max_acc, gray)

        if max_acc is None:
            return 0, 0, make_even(src_w), make_even(src_h), None

        row_means = np.mean(max_acc, axis=1)
        col_means = np.mean(max_acc, axis=0)
        non_black_rows = np.where(row_means > 16.0)[0]
        non_black_cols = np.where(col_means > 16.0)[0]

        if len(non_black_rows) == 0 or len(non_black_cols) == 0:
            return 0, 0, make_even(src_w), make_even(src_h), None

        y1 = int(non_black_rows[0])
        y2 = int(non_black_rows[-1]) + 1
        x1 = int(non_black_cols[0])
        x2 = int(non_black_cols[-1]) + 1

        # Guard against overly aggressive cropping on dark scenes
        if (x2 - x1) < int(src_w * 0.55) or (y2 - y1) < int(src_h * 0.55):
            return 0, 0, make_even(src_w), make_even(src_h), None

        # Only apply crop if noticeable letterbox/pillarbox bars (>= 8px) exist
        if x1 < 8 and (src_w - x2) < 8 and y1 < 8 and (src_h - y2) < 8:
            return 0, 0, make_even(src_w), make_even(src_h), None

        cw = make_even(x2 - x1)
        ch = make_even(y2 - y1)
        cx = max(0, min(src_w - cw, x1))
        cy = max(0, min(src_h - ch, y1))
        return cx, cy, cw, ch, None
    finally:
        cap.release()


def _overlay_coordinates(
    position: str,
    margin: int = 24,
) -> Tuple[str, str]:
    pos = position.strip().lower()
    if pos == "top_left":
        return str(margin), str(margin)
    if pos == "top_right":
        return f"W-w-{margin}", str(margin)
    if pos == "bottom_left":
        return str(margin), f"H-h-{margin}"
    if pos == "center":
        return "(W-w)/2", "(H-h)/2"
    return f"W-w-{margin}", f"H-h-{margin}"


def _build_freeze_cycles(
    trimmed_duration: float,
    play_for_sec: float,
    freeze_for_sec: float,
) -> Tuple[List[FreezeCycleSegment], float, Optional[str]]:
    """Build play/freeze timeline segments safely clamped within MAX_FREEZE_CYCLES."""
    if freeze_for_sec <= 0.0 or play_for_sec <= 0.0:
        return [FreezeCycleSegment(0.0, round(trimmed_duration, 3), 0.0)], play_for_sec, None

    effective_play = max(0.5, float(play_for_sec))
    effective_freeze = min(15.0, float(freeze_for_sec))
    warning: Optional[str] = None

    estimated_cycles = int(trimmed_duration / effective_play) + 1
    if estimated_cycles > MAX_FREEZE_CYCLES:
        effective_play = round(trimmed_duration / float(MAX_FREEZE_CYCLES), 2)
        warning = (
            f"Freeze 'Play for' interval increased to {effective_play:.2f}s to keep "
            f"segment count within {MAX_FREEZE_CYCLES} cycles for memory stability."
        )

    cycles: List[FreezeCycleSegment] = []
    cursor = 0.0
    while cursor < trimmed_duration - 0.05 and len(cycles) < MAX_FREEZE_CYCLES:
        seg_end = min(trimmed_duration, cursor + effective_play)
        # Apply freeze after full play intervals; keep final partial tail clean if tiny
        apply_freeze = effective_freeze if (seg_end - cursor) >= min(0.5, effective_play * 0.4) else 0.0
        cycles.append(
            FreezeCycleSegment(
                src_start_sec=round(cursor, 3),
                src_end_sec=round(seg_end, 3),
                freeze_sec=round(apply_freeze, 3),
            )
        )
        cursor = seg_end

    if not cycles:
        cycles = [FreezeCycleSegment(0.0, round(trimmed_duration, 3), 0.0)]

    return cycles, effective_play, warning


def prepare_movie_cut_plan(
    config: MovieCutConfig,
    *,
    paths: Optional[AppPaths] = None,
) -> MovieCutPlan:
    """Validate inputs, inspect streams, clamp intervals, and compute output geometry."""
    resolved_paths = ensure_directories(paths or get_app_paths())
    require_ffmpeg(paths=resolved_paths)
    require_ffprobe(paths=resolved_paths)

    warnings: List[str] = []
    crop_mode = config.crop_mode.strip().upper()
    if crop_mode not in MOVIE_CUT_CROP_MODES:
        warnings.append(f"Unknown crop_mode '{config.crop_mode}'; defaulting to 'AUTO'.")
        crop_mode = "AUTO"

    fit_mode = config.fit_mode if config.fit_mode in MOVIE_CUT_FIT_MODES else DEFAULT_MOVIE_CUT_FIT_MODE
    if config.fit_mode not in MOVIE_CUT_FIT_MODES:
        warnings.append(f"Unknown fit_mode '{config.fit_mode}'; defaulting to '{fit_mode}'.")

    input_info = probe_media(config.input_video_path, paths=resolved_paths)
    if not input_info.has_video or input_info.width <= 0 or input_info.height <= 0:
        raise ValueError(f"Input file '{input_info.path.name}' does not contain a valid video stream.")
    if input_info.duration_sec <= 0.0:
        raise ValueError(f"Input video '{input_info.path.name}' has zero or unreadable duration.")

    # Clamp trim bounds safely
    raw_start = max(0.0, float(config.start_sec))
    if raw_start >= input_info.duration_sec - 0.1:
        raw_start = max(0.0, input_info.duration_sec - 1.0)
        warnings.append(
            f"Trim start ({config.start_sec:.2f}s) exceeded clip duration; clamped to {raw_start:.2f}s."
        )

    raw_end = float(config.end_sec) if config.end_sec is not None else input_info.duration_sec
    if raw_end > input_info.duration_sec:
        warnings.append(
            f"Trim end ({raw_end:.2f}s) exceeded clip duration ({input_info.duration_sec:.2f}s); clamped."
        )
        raw_end = input_info.duration_sec

    if raw_end <= raw_start + 0.1:
        raw_end = min(input_info.duration_sec, raw_start + max(0.5, input_info.duration_sec - raw_start))
        warnings.append("Trim end was <= trim start; adjusted to preserve a valid non-empty range.")

    trimmed_dur = round(raw_end - raw_start, 3)

    # Crop computation
    if crop_mode == "MANUAL":
        cx, cy, cw, ch = _compute_manual_crop_pixels(config.manual_crop, input_info.width, input_info.height)
    else:
        cx, cy, cw, ch, crop_warn = _detect_auto_content_crop(
            input_info.path,
            input_info.width,
            input_info.height,
            raw_start,
            raw_end,
        )
        if crop_warn:
            warnings.append(crop_warn)

    profile = get_performance_profile(config.performance_tier)
    req_w = config.target_width or cw
    req_h = config.target_height or ch
    out_w, out_h = clamp_dimensions_to_profile(req_w, req_h, profile)
    if (out_w, out_h) != (make_even(req_w), make_even(req_h)):
        warnings.append(
            f"Output scaled to {out_w}x{out_h} to stay within '{profile.label}' hardware limits."
        )

    # Clamp Flip-every and Freeze intervals
    flip_every = max(0.0, float(config.flip_every_sec))
    if flip_every > trimmed_dur:
        warnings.append(
            f"Flip every interval ({flip_every:.1f}s) exceeds trimmed duration ({trimmed_dur:.1f}s); no flip boundary reached."
        )

    freeze_cycles, eff_play, freeze_warn = _build_freeze_cycles(
        trimmed_dur,
        config.play_for_sec,
        config.freeze_for_sec,
    )
    if freeze_warn:
        warnings.append(freeze_warn)

    expected_out_dur = sum(
        (seg.src_end_sec - seg.src_start_sec) + seg.freeze_sec for seg in freeze_cycles
    )

    # Transparent DSP advisories
    if config.ai_voice_cut and config.background_music_remover:
        warnings.append(
            "Both 'AI Voice Cut' and 'Background Music Remover' are enabled: using balanced FFmpeg "
            "DSP bandpass/spectral filtering so audio is not cancelled to silence."
        )
    elif config.ai_voice_cut:
        warnings.append(
            "'AI Voice Cut' applies FFmpeg stereo vocal-band attenuation / center-channel reduction "
            "(DSP filter, not an external neural separation model)."
        )
    elif config.background_music_remover:
        warnings.append(
            "'Background Music Remover' applies FFmpeg highpass/lowpass/afftdn/presence-EQ speech "
            "emphasis scaled by Voice Clear Strength (DSP filter, not external neural separation)."
        )

    if not input_info.has_audio and (config.ai_voice_cut or config.background_music_remover):
        warnings.append("Input video has no audio stream; audio DSP filters will be skipped.")

    # Personal video overlay probe & clamp
    personal_info: Optional[MediaInfo] = None
    p_start = 0.0
    p_end = 0.0
    if config.personal_video_path is not None:
        personal_info = probe_media(config.personal_video_path, paths=resolved_paths)
        if not personal_info.has_video or personal_info.duration_sec <= 0.0:
            raise ValueError(f"Personal video '{personal_info.path.name}' has no valid video stream.")
        p_start = max(0.0, float(config.personal_start_sec))
        if p_start >= expected_out_dur:
            p_start = max(0.0, expected_out_dur - min(personal_info.duration_sec, expected_out_dur))
            warnings.append(
                f"Personal video start exceeded output duration; clamped to {p_start:.2f}s."
            )
        p_end = min(expected_out_dur, p_start + personal_info.duration_sec)

    out_path = _resolve_output_path(config, resolved_paths)
    return MovieCutPlan(
        input_info=input_info,
        personal_info=personal_info,
        output_path=out_path,
        trim_start_sec=round(raw_start, 3),
        trim_end_sec=round(raw_end, 3),
        trimmed_duration_sec=trimmed_dur,
        expected_output_duration_sec=round(expected_out_dur, 3),
        crop_mode=crop_mode,
        fit_mode=fit_mode,
        crop_x=cx,
        crop_y=cy,
        crop_w=cw,
        crop_h=ch,
        output_width=out_w,
        output_height=out_h,
        flip_every_sec=round(flip_every, 3),
        play_for_sec=round(eff_play, 3),
        freeze_for_sec=round(max(0.0, config.freeze_for_sec), 3),
        freeze_cycles=freeze_cycles,
        personal_start_sec=round(p_start, 3),
        personal_end_sec=round(p_end, 3),
        profile=profile,
        warnings=warnings,
    )


def _build_movie_cut_audio_dsp(config: MovieCutConfig, channels: Optional[int]) -> str:
    """Build transparent FFmpeg audio DSP chain for voice cut, music cleanup, or loudness."""
    strength = max(0.0, min(1.0, float(config.voice_clear_strength)))
    nr_mode = str(config.noise_reduction_mode or "balanced").strip().lower()
    filters: List[str] = ["aresample=async=1:first_pts=0"]

    if config.ai_voice_cut and not config.background_music_remover:
        if channels is not None and channels >= 2:
            # Reduce center-panned vocal energy via stereo phase cancellation + vocal mid dip
            cancel_amt = 0.65 + 0.25 * strength
            filters.append(f"pan=stereo|c0=c0-{cancel_amt:.2f}*c1|c1=c1-{cancel_amt:.2f}*c0")
        filters.append(f"equalizer=f=1100:t=q:w=1.0:g={-(6.0 + 8.0 * strength):.2f}")
        filters.append(f"equalizer=f=2600:t=q:w=1.1:g={-(5.0 + 7.0 * strength):.2f}")
        if nr_mode != "off":
            filters.append("afftdn=nf=-26.0")
        if config.loudness_normalize:
            filters.append("loudnorm=I=-16:TP=-1.5:LRA=11")
    elif config.background_music_remover and not config.ai_voice_cut:
        if channels is not None and channels >= 2 and strength >= 0.45:
            # Collapse wide stereo music sides slightly toward center speech
            side_weight = max(0.15, 0.5 - (strength - 0.45) * 0.5)
            main_weight = 1.0 - side_weight
            filters.append(
                f"pan=stereo|c0={main_weight:.2f}*c0+{side_weight:.2f}*c1|"
                f"c1={side_weight:.2f}*c0+{main_weight:.2f}*c1"
            )
        voice_chain = build_audio_voice_filter(
            voice_clear_strength=max(0.2, strength),
            voice_gain=1.0 + 0.25 * strength,
            normalize=bool(config.loudness_normalize),
            noise_reduction_mode=nr_mode,
        )
        if voice_chain:
            filters.append(voice_chain)
    elif config.ai_voice_cut and config.background_music_remover:
        # Balanced mode: gentle noise cleanup + mild mid-band attenuation
        voice_chain = build_audio_voice_filter(
            voice_clear_strength=max(0.15, strength * 0.6),
            voice_gain=1.0,
            normalize=bool(config.loudness_normalize),
            noise_reduction_mode=nr_mode,
        )
        if voice_chain:
            filters.append(voice_chain)
        filters.append("equalizer=f=1500:t=q:w=1.2:g=-4.0")
    elif config.loudness_normalize:
        filters.append("loudnorm=I=-16:TP=-1.5:LRA=11")

    filters.append("aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo")
    return ",".join(filters)


def build_movie_cut_ffmpeg_args(
    config: MovieCutConfig,
    plan: MovieCutPlan,
) -> Tuple[List[str], bool]:
    """Construct complete FFmpeg CLI args for MOVIE CUT and return (args, include_audio)."""
    args: List[str] = []
    if plan.trim_start_sec > 0.0:
        args.extend(["-ss", f"{plan.trim_start_sec:.3f}"])
    args.extend(["-i", str(plan.input_info.path)])

    personal_idx: Optional[int] = None
    if plan.personal_info is not None and plan.personal_end_sec > plan.personal_start_sec:
        personal_idx = 1
        args.extend(["-i", str(plan.personal_info.path)])

    filters: List[str] = []
    has_main_audio = plan.input_info.has_audio

    # 1. Trim + optional FREEZE (Play for / Freeze for) segments
    has_freeze = any(seg.freeze_sec > 0.0 for seg in plan.freeze_cycles)
    if not has_freeze:
        filters.append(f"[0:v]trim=duration={plan.trimmed_duration_sec:.3f},setpts=PTS-STARTPTS[v_base]")
        v_cur = "v_base"
        if has_main_audio:
            filters.append(f"[0:a]atrim=duration={plan.trimmed_duration_sec:.3f},asetpts=PTS-STARTPTS[a_base]")
            a_cur: Optional[str] = "a_base"
        else:
            a_cur = None
    else:
        concat_parts: List[str] = []
        for idx, seg in enumerate(plan.freeze_cycles):
            v_seg = f"v_fz{idx}"
            if seg.freeze_sec > 0.0:
                filters.append(
                    f"[0:v]trim=start={seg.src_start_sec:.3f}:end={seg.src_end_sec:.3f},"
                    f"setpts=PTS-STARTPTS,tpad=stop_duration={seg.freeze_sec:.3f}:stop_mode=clone[{v_seg}]"
                )
            else:
                filters.append(
                    f"[0:v]trim=start={seg.src_start_sec:.3f}:end={seg.src_end_sec:.3f},"
                    f"setpts=PTS-STARTPTS[{v_seg}]"
                )
            concat_parts.append(f"[{v_seg}]")

            if has_main_audio:
                a_seg = f"a_fz{idx}"
                if seg.freeze_sec > 0.0:
                    filters.append(
                        f"[0:a]atrim=start={seg.src_start_sec:.3f}:end={seg.src_end_sec:.3f},"
                        f"asetpts=PTS-STARTPTS,apad=pad_dur={seg.freeze_sec:.3f}[{a_seg}]"
                    )
                else:
                    filters.append(
                        f"[0:a]atrim=start={seg.src_start_sec:.3f}:end={seg.src_end_sec:.3f},"
                        f"asetpts=PTS-STARTPTS[{a_seg}]"
                    )
                concat_parts.append(f"[{a_seg}]")

        if has_main_audio:
            filters.append(
                f"{''.join(concat_parts)}concat=n={len(plan.freeze_cycles)}:v=1:a=1[v_base][a_base]"
            )
            a_cur = "a_base"
        else:
            filters.append(
                f"{''.join(concat_parts)}concat=n={len(plan.freeze_cycles)}:v=1:a=0[v_base]"
            )
            a_cur = None
        v_cur = "v_base"

    # 2. Crop, Fit / Fit - no stretch, Mirror / Flip every, and Colour Grading
    video_chain: List[str] = []
    if (
        plan.crop_x != 0
        or plan.crop_y != 0
        or plan.crop_w != plan.input_info.width
        or plan.crop_h != plan.input_info.height
    ):
        video_chain.append(build_crop_filter(plan.crop_x, plan.crop_y, plan.crop_w, plan.crop_h))

    video_chain.append(
        build_scale_pad_filter(
            plan.output_width,
            plan.output_height,
            fit_mode=plan.fit_mode,
            bg_color="black",
        )
    )

    max_zoom = 1.12 if plan.profile.tier == PerformanceTier.LOW else 1.25
    zoom_expr = build_subtle_zoom_filter(
        config.subtle_zoom,
        plan.output_width,
        plan.output_height,
        max_zoom=max_zoom,
    )
    if zoom_expr:
        video_chain.append(zoom_expr)

    if plan.flip_every_sec > 0.0:
        period = plan.flip_every_sec * 2.0
        if config.mirror:
            video_chain.append(
                f"hflip=enable='lt(mod(t\\,{period:.3f})\\,{plan.flip_every_sec:.3f})'"
            )
        else:
            video_chain.append(
                f"hflip=enable='gte(mod(t\\,{period:.3f})\\,{plan.flip_every_sec:.3f})'"
            )
    elif config.mirror:
        video_chain.append("hflip")

    cg = config.colour_grading
    color_filter = build_eq_color_filter(
        brightness=cg.brightness,
        contrast=cg.contrast,
        saturation=cg.saturation,
        gamma=cg.gamma,
        hue=cg.hue,
        temperature=cg.temperature,
    )
    if color_filter:
        video_chain.append(color_filter)

    video_chain.append("format=yuv420p")
    filters.append(f"[{v_cur}]{','.join(video_chain)}[v_styled]")
    v_cur = "v_styled"

    # 3. Optional Personal Video overlay
    if personal_idx is not None and plan.personal_info is not None:
        p_dur = max(0.1, plan.personal_end_sec - plan.personal_start_sec)
        clamped_scale = max(0.12, min(0.55, float(config.personal_scale)))
        pip_w = make_even(max(64, int(plan.output_width * clamped_scale)))
        ox, oy = _overlay_coordinates(config.personal_position)
        filters.append(
            f"[{personal_idx}:v]trim=duration={p_dur:.3f},"
            f"setpts=PTS-STARTPTS+{plan.personal_start_sec:.3f}/TB,"
            f"scale={pip_w}:-2,setsar=1,format=yuv420p[v_pers]"
        )
        filters.append(
            f"[{v_cur}][v_pers]overlay={ox}:{oy}:"
            f"enable='between(t,{plan.personal_start_sec:.3f},{plan.personal_end_sec:.3f})':"
            f"eof_action=pass[v_out]"
        )
        v_cur = "v_out"

    # 4. Audio DSP + optional personal audio mix
    audio_sources: List[str] = []
    afmt = "aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo"
    if a_cur is not None:
        dsp_chain = _build_movie_cut_audio_dsp(config, plan.input_info.channels)
        filters.append(f"[{a_cur}]{dsp_chain}[a_main_dsp]")
        audio_sources.append("[a_main_dsp]")

    if (
        personal_idx is not None
        and config.personal_audio_mix
        and plan.personal_info is not None
        and plan.personal_info.has_audio
    ):
        p_dur = max(0.1, plan.personal_end_sec - plan.personal_start_sec)
        p_delay_ms = int(round(plan.personal_start_sec * 1000.0))
        filters.append(
            f"[{personal_idx}:a]atrim=duration={p_dur:.3f},asetpts=PTS-STARTPTS,"
            f"aresample=async=1,{afmt},adelay={p_delay_ms}|{p_delay_ms}[a_pers]"
        )
        audio_sources.append("[a_pers]")

    include_audio = len(audio_sources) > 0
    if len(audio_sources) == 1:
        filters.append(
            f"{audio_sources[0]}atrim=duration={plan.expected_output_duration_sec:.3f}[a_out]"
        )
    elif len(audio_sources) > 1:
        filters.append(
            f"{''.join(audio_sources)}amix=inputs={len(audio_sources)}:duration=longest:normalize=0,"
            f"{afmt},atrim=duration={plan.expected_output_duration_sec:.3f}[a_out]"
        )

    args.extend(["-filter_complex", ";".join(filters), "-map", f"[{v_cur}]"])
    if include_audio:
        args.extend(["-map", "[a_out]"])

    args.extend(["-t", f"{plan.expected_output_duration_sec:.3f}"])
    args.extend(build_encoding_args(plan.profile, include_audio=include_audio))
    args.append(str(plan.output_path))
    return args, include_audio


def execute_movie_cut(
    config: MovieCutConfig,
    *,
    license_engine: Optional[TrialLicenseEngine] = None,
    paths: Optional[AppPaths] = None,
    progress_callback: Optional[ProgressCallback] = None,
    cancel_token: Optional[CancellationToken] = None,
) -> MovieCutResult:
    """Validate license/inputs, run MOVIE CUT FFmpeg pipeline, and record export usage."""
    resolved_paths = ensure_directories(paths or get_app_paths())
    engine = license_engine or TrialLicenseEngine(paths=resolved_paths)

    access = engine.check_feature_access(FeatureModule.MOVIE_CUT)
    if not access.allowed:
        return MovieCutResult(
            success=False,
            output_path=None,
            duration_sec=0.0,
            width=0,
            height=0,
            error_message=access.reason,
            license_decision=access,
        )

    try:
        plan = prepare_movie_cut_plan(config, paths=resolved_paths)
    except (FileNotFoundError, ValueError, FFmpegCoreError) as exc:
        return MovieCutResult(
            success=False,
            output_path=None,
            duration_sec=0.0,
            width=0,
            height=0,
            error_message=str(exc),
            license_decision=access,
        )

    ffmpeg_args, _ = build_movie_cut_ffmpeg_args(config, plan)
    run_res = run_ffmpeg_command(
        ffmpeg_args,
        total_duration_sec=plan.expected_output_duration_sec,
        output_path=plan.output_path,
        progress_callback=progress_callback,
        cancel_token=cancel_token,
        cleanup_partial_output=True,
        paths=resolved_paths,
        check=False,
    )

    if run_res.cancelled:
        return MovieCutResult(
            success=False,
            output_path=None,
            duration_sec=plan.expected_output_duration_sec,
            width=plan.output_width,
            height=plan.output_height,
            cancelled=True,
            error_message=run_res.error_message or "MOVIE CUT render cancelled.",
            license_decision=access,
            ffmpeg_result=run_res,
            warnings=plan.warnings,
        )

    if not run_res.success or not plan.output_path.is_file() or plan.output_path.stat().st_size <= 0:
        return MovieCutResult(
            success=False,
            output_path=None,
            duration_sec=plan.expected_output_duration_sec,
            width=plan.output_width,
            height=plan.output_height,
            cancelled=False,
            error_message=run_res.error_message or "FFmpeg failed to produce a valid MOVIE CUT output.",
            license_decision=access,
            ffmpeg_result=run_res,
            warnings=plan.warnings,
        )

    updated_decision = engine.record_export_usage(FeatureModule.MOVIE_CUT)
    return MovieCutResult(
        success=True,
        output_path=plan.output_path,
        duration_sec=plan.expected_output_duration_sec,
        width=plan.output_width,
        height=plan.output_height,
        cancelled=False,
        error_message=None,
        license_decision=updated_decision,
        ffmpeg_result=run_res,
        warnings=plan.warnings,
    )
