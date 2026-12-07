"""Dedicated Video Maker workflow module for TRICK A4IF COPYRIGHT REMOVER.

Handles main video framing, visual templates, optional personal reaction/PIP
video with timeline placement, optional Start/Middle/End blocker video
insertion, optional frame text overlay, Trial/License gating, and real FFmpeg
filter-graph rendering with live progress and cancellation support.
"""

from __future__ import annotations

import platform
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from app_config import (
    AppPaths,
    BLOCKER_PLACEMENTS,
    DEFAULT_BLOCKER_PLACEMENT,
    DEFAULT_PERSONAL_VIDEO_SCALE,
    DEFAULT_VIDEO_MAKER_TEMPLATE,
    PerformanceProfile,
    PerformanceTier,
    VIDEO_MAKER_TEMPLATES,
    ensure_directories,
    get_app_paths,
    get_performance_profile,
    sanitize_filename,
)
from ffmpeg_core import (
    CancellationToken,
    FFmpegCoreError,
    FFmpegProgress,
    FFmpegRunResult,
    MediaInfo,
    ProgressCallback,
    build_encoding_args,
    clamp_dimensions_to_profile,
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


PERSONAL_VIDEO_POSITIONS: Tuple[str, ...] = (
    "top_left",
    "top_right",
    "bottom_left",
    "bottom_right",
    "center",
)

BLOCKER_AUDIO_MODES: Tuple[str, ...] = (
    "replace",
    "mix",
    "mute_blocker",
)


@dataclass(frozen=True)
class VideoMakerConfig:
    """Configuration parameters for a Video Maker render job."""

    main_video_path: Path
    output_dir: Optional[Path] = None
    output_path: Optional[Path] = None
    output_filename: Optional[str] = None
    template_name: str = DEFAULT_VIDEO_MAKER_TEMPLATE

    # Personal reaction / picture-in-picture overlay
    personal_video_path: Optional[Path] = None
    personal_scale: float = DEFAULT_PERSONAL_VIDEO_SCALE
    personal_position: str = "bottom_right"
    personal_start_sec: float = 0.0
    personal_duration_sec: Optional[float] = None
    personal_audio_mix: bool = False

    # Blocker video placement (Start / Middle / End)
    blocker_video_path: Optional[Path] = None
    blocker_placement: str = DEFAULT_BLOCKER_PLACEMENT
    blocker_audio_mode: str = "replace"

    # Optional frame text overlay
    frame_text: str = ""
    frame_text_position: str = "top"

    # Optional explicit output resolution (clamped to PerformanceProfile limits)
    target_width: Optional[int] = None
    target_height: Optional[int] = None
    performance_tier: PerformanceTier = PerformanceTier.MEDIUM


@dataclass(frozen=True)
class VideoMakerPlan:
    """Validated media probes and clamped timeline timings before FFmpeg execution."""

    main_info: MediaInfo
    personal_info: Optional[MediaInfo]
    blocker_info: Optional[MediaInfo]
    output_path: Path
    canvas_width: int
    canvas_height: int
    template_name: str
    personal_start_sec: float
    personal_end_sec: float
    blocker_start_sec: float
    blocker_end_sec: float
    profile: PerformanceProfile
    warnings: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class VideoMakerResult:
    """Final outcome of a Video Maker workflow execution."""

    success: bool
    output_path: Optional[Path]
    duration_sec: float
    width: int
    height: int
    template_used: str
    cancelled: bool = False
    error_message: Optional[str] = None
    license_decision: Optional[AccessDecision] = None
    ffmpeg_result: Optional[FFmpegRunResult] = None
    warnings: List[str] = field(default_factory=list)


def _find_system_font_path() -> Optional[Path]:
    """Locate an existing TrueType font file for reliable cross-platform drawtext."""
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


def _resolve_output_path(config: VideoMakerConfig, paths: AppPaths) -> Path:
    if config.output_path is not None:
        return Path(config.output_path).resolve()

    out_dir = Path(config.output_dir).resolve() if config.output_dir else paths.output_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    if config.output_filename and config.output_filename.strip():
        raw_name = Path(config.output_filename.strip())
        stem = sanitize_filename(raw_name.stem, fallback="video_maker_output")
        ext = raw_name.suffix.lower() if raw_name.suffix.lower() in (".mp4", ".mkv", ".mov") else ".mp4"
    else:
        main_stem = sanitize_filename(Path(config.main_video_path).stem, fallback="video")
        stem = f"{main_stem}_videomaker"
        ext = ".mp4"

    candidate = out_dir / f"{stem}{ext}"
    counter = 1
    while candidate.exists():
        candidate = out_dir / f"{stem}_{counter}{ext}"
        counter += 1
    return candidate


def _compute_blocker_window(
    main_duration: float,
    blocker_duration: float,
    placement: str,
) -> Tuple[float, float, Optional[str]]:
    """Compute safe [start, end] timestamps clamped within [0, main_duration]."""
    warning: Optional[str] = None
    seg_dur = min(blocker_duration, main_duration)
    if blocker_duration > main_duration:
        warning = (
            f"Blocker video ({blocker_duration:.1f}s) is longer than main video "
            f"({main_duration:.1f}s); trimmed to {seg_dur:.1f}s to fit safely."
        )

    normalized = placement.strip().lower()
    if normalized == "start":
        start_t = 0.0
        end_t = seg_dur
    elif normalized == "end":
        start_t = max(0.0, main_duration - seg_dur)
        end_t = main_duration
    else:  # Middle
        start_t = max(0.0, (main_duration - seg_dur) / 2.0)
        end_t = min(main_duration, start_t + seg_dur)

    return round(start_t, 3), round(end_t, 3), warning


def _compute_personal_window(
    main_duration: float,
    personal_duration: float,
    requested_start_sec: float,
    requested_duration_sec: Optional[float],
) -> Tuple[float, float, Optional[str]]:
    """Compute safe [start, end] timestamps for personal video placement on main timeline."""
    warning: Optional[str] = None
    start_t = max(0.0, float(requested_start_sec))
    if start_t >= main_duration:
        clamped_start = max(0.0, main_duration - min(personal_duration, main_duration))
        warning = (
            f"Personal video start ({start_t:.1f}s) exceeded main duration ({main_duration:.1f}s); "
            f"clamped to {clamped_start:.1f}s."
        )
        start_t = clamped_start

    available = max(0.0, main_duration - start_t)
    target_dur = personal_duration
    if requested_duration_sec is not None and requested_duration_sec > 0:
        target_dur = min(target_dur, float(requested_duration_sec))
    actual_dur = min(available, target_dur)
    end_t = min(main_duration, start_t + actual_dur)
    return round(start_t, 3), round(end_t, 3), warning


def prepare_video_maker_plan(
    config: VideoMakerConfig,
    *,
    paths: Optional[AppPaths] = None,
) -> VideoMakerPlan:
    """Validate inputs, inspect media files via ffprobe, and compute clamped timelines."""
    resolved_paths = ensure_directories(paths or get_app_paths())
    require_ffmpeg(paths=resolved_paths)
    require_ffprobe(paths=resolved_paths)

    template = config.template_name if config.template_name in VIDEO_MAKER_TEMPLATES else DEFAULT_VIDEO_MAKER_TEMPLATE
    blocker_place = config.blocker_placement if config.blocker_placement in BLOCKER_PLACEMENTS else DEFAULT_BLOCKER_PLACEMENT

    warnings: List[str] = []
    if config.template_name not in VIDEO_MAKER_TEMPLATES:
        warnings.append(f"Unknown template '{config.template_name}'; falling back to '{template}'.")

    main_info = probe_media(config.main_video_path, paths=resolved_paths)
    if not main_info.has_video or main_info.width <= 0 or main_info.height <= 0:
        raise ValueError(f"Main file '{main_info.path.name}' does not contain a valid video stream.")
    if main_info.duration_sec <= 0.0:
        raise ValueError(f"Main video '{main_info.path.name}' has zero or unreadable duration.")

    personal_info: Optional[MediaInfo] = None
    if config.personal_video_path is not None:
        personal_info = probe_media(config.personal_video_path, paths=resolved_paths)
        if not personal_info.has_video:
            raise ValueError(f"Personal file '{personal_info.path.name}' has no video stream.")
        if personal_info.duration_sec <= 0.0:
            raise ValueError(f"Personal video '{personal_info.path.name}' has zero duration.")

    blocker_info: Optional[MediaInfo] = None
    if config.blocker_video_path is not None:
        blocker_info = probe_media(config.blocker_video_path, paths=resolved_paths)
        if not blocker_info.has_video:
            raise ValueError(f"Blocker file '{blocker_info.path.name}' has no video stream.")
        if blocker_info.duration_sec <= 0.0:
            raise ValueError(f"Blocker video '{blocker_info.path.name}' has zero duration.")

    profile = get_performance_profile(config.performance_tier)
    raw_w = config.target_width or main_info.width
    raw_h = config.target_height or main_info.height
    canvas_w, canvas_h = clamp_dimensions_to_profile(raw_w, raw_h, profile)

    if (canvas_w, canvas_h) != (make_even(raw_w), make_even(raw_h)):
        warnings.append(
            f"Output scaled to {canvas_w}x{canvas_h} to stay within '{profile.label}' hardware limits."
        )

    p_start, p_end = 0.0, 0.0
    if personal_info is not None:
        p_start, p_end, p_warn = _compute_personal_window(
            main_info.duration_sec,
            personal_info.duration_sec,
            config.personal_start_sec,
            config.personal_duration_sec,
        )
        if p_warn:
            warnings.append(p_warn)

    b_start, b_end = 0.0, 0.0
    if blocker_info is not None:
        b_start, b_end, b_warn = _compute_blocker_window(
            main_info.duration_sec,
            blocker_info.duration_sec,
            blocker_place,
        )
        if b_warn:
            warnings.append(b_warn)

    out_path = _resolve_output_path(config, resolved_paths)
    return VideoMakerPlan(
        main_info=main_info,
        personal_info=personal_info,
        blocker_info=blocker_info,
        output_path=out_path,
        canvas_width=canvas_w,
        canvas_height=canvas_h,
        template_name=template,
        personal_start_sec=p_start,
        personal_end_sec=p_end,
        blocker_start_sec=b_start,
        blocker_end_sec=b_end,
        profile=profile,
        warnings=warnings,
    )


def _overlay_coordinates(
    position: str,
    canvas_w: int,
    canvas_h: int,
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


def _build_template_base_chain(
    input_label: str,
    out_label: str,
    template_name: str,
    w: int,
    h: int,
) -> str:
    """Build the main video framing + visual template filter chain."""
    if template_name == "News Frame":
        top_bar = max(40, int(h * 0.09))
        bot_bar = max(44, int(h * 0.10))
        inner_h = make_even(max(64, h - top_bar - bot_bar))
        return (
            f"[{input_label}]scale={w}:{inner_h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:{top_bar}+(({inner_h}-ih)/2):color=0x0D1B2A,"
            f"drawbox=x=0:y=0:w={w}:h={top_bar}:color=0x111827@0.95:t=fill,"
            f"drawbox=x=0:y={top_bar - 4}:w={w}:h=4:color=0xDC2626@1.0:t=fill,"
            f"drawbox=x=0:y={h - bot_bar}:w={w}:h={bot_bar}:color=0x0F172A@0.95:t=fill,"
            f"drawbox=x=0:y={h - bot_bar}:w={w}:h=4:color=0xF59E0B@1.0:t=fill,"
            f"setsar=1[{out_label}]"
        )

    if template_name == "Cinematic Pillar":
        bar_h = max(32, int(h * 0.08))
        inner_h = make_even(max(64, h - 2 * bar_h))
        return (
            f"[{input_label}]scale={w}:{inner_h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=0x080A0F,"
            f"drawbox=x=0:y={bar_h}:w={w}:h=2:color=0x38BDF8@0.65:t=fill,"
            f"drawbox=x=0:y={h - bar_h - 2}:w={w}:h=2:color=0x38BDF8@0.65:t=fill,"
            f"setsar=1[{out_label}]"
        )

    if template_name == "Split Reaction":
        left_w = make_even(int(w * 0.68))
        right_x = left_w
        panel_w = max(4, w - left_w)
        return (
            f"[{input_label}]scale={left_w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:({left_w}-iw)/2:(oh-ih)/2:color=0x0F172A,"
            f"drawbox=x={right_x}:y=0:w={panel_w}:h={h}:color=0x161E2E@1.0:t=fill,"
            f"drawbox=x={right_x}:y=0:w=3:h={h}:color=0x3B82F6@0.8:t=fill,"
            f"setsar=1[{out_label}]"
        )

    if template_name == "Minimal Border":
        border = 6
        inner_w = make_even(max(64, w - 2 * border))
        inner_h = make_even(max(64, h - 2 * border))
        return (
            f"[{input_label}]scale={inner_w}:{inner_h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=0x1E293B,"
            f"drawbox=x=0:y=0:w={w}:h={h}:color=0x475569@0.9:t=4,"
            f"setsar=1[{out_label}]"
        )

    # Default: Clean Frame
    margin = max(12, int(min(w, h) * 0.025))
    inner_w = make_even(max(64, w - 2 * margin))
    inner_h = make_even(max(64, h - 2 * margin))
    return (
        f"[{input_label}]scale={inner_w}:{inner_h}:force_original_aspect_ratio=decrease,"
        f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=0x10141D,setsar=1[{out_label}]"
    )


def build_video_maker_ffmpeg_args(
    config: VideoMakerConfig,
    plan: VideoMakerPlan,
) -> Tuple[List[str], bool]:
    """Construct complete FFmpeg CLI arguments and indicate whether output includes audio."""
    args: List[str] = ["-i", str(plan.main_info.path)]
    next_idx = 1

    personal_idx: Optional[int] = None
    if plan.personal_info is not None and plan.personal_end_sec > plan.personal_start_sec:
        personal_idx = next_idx
        args.extend(["-i", str(plan.personal_info.path)])
        next_idx += 1

    blocker_idx: Optional[int] = None
    if plan.blocker_info is not None and plan.blocker_end_sec > plan.blocker_start_sec:
        blocker_idx = next_idx
        args.extend(["-i", str(plan.blocker_info.path)])
        next_idx += 1

    w, h = plan.canvas_width, plan.canvas_height
    filters: List[str] = []
    current_v = "v_base"
    filters.append(_build_template_base_chain("0:v", "v_tpl", plan.template_name, w, h))
    filters.append("[v_tpl]format=yuv420p[v_base]")

    # 1. Personal video PIP / Split Reaction overlay
    if personal_idx is not None and plan.personal_info is not None:
        p_dur = max(0.1, plan.personal_end_sec - plan.personal_start_sec)
        clamped_scale = max(0.12, min(0.55, float(config.personal_scale)))
        if plan.template_name == "Split Reaction":
            pip_w = make_even(max(64, int(w * 0.28)))
            ox = str(make_even(int(w * 0.68)) + max(8, (int(w * 0.32) - pip_w) // 2))
            oy = "(H-h)/2"
        else:
            pip_w = make_even(max(64, int(w * clamped_scale)))
            ox, oy = _overlay_coordinates(config.personal_position, w, h)

        filters.append(
            f"[{personal_idx}:v]trim=duration={p_dur:.3f},"
            f"setpts=PTS-STARTPTS+{plan.personal_start_sec:.3f}/TB,"
            f"scale={pip_w}:-2,setsar=1,format=yuv420p[v_pers]"
        )
        next_v = "v_after_pers"
        filters.append(
            f"[{current_v}][v_pers]overlay={ox}:{oy}:"
            f"enable='between(t,{plan.personal_start_sec:.3f},{plan.personal_end_sec:.3f})':"
            f"eof_action=pass[{next_v}]"
        )
        current_v = next_v

    # 2. Blocker video cutaway overlay (Start / Middle / End)
    if blocker_idx is not None and plan.blocker_info is not None:
        b_dur = max(0.1, plan.blocker_end_sec - plan.blocker_start_sec)
        filters.append(
            f"[{blocker_idx}:v]trim=duration={b_dur:.3f},"
            f"setpts=PTS-STARTPTS+{plan.blocker_start_sec:.3f}/TB,"
            f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,format=yuv420p[v_block]"
        )
        next_v = "v_after_block"
        filters.append(
            f"[{current_v}][v_block]overlay=0:0:"
            f"enable='between(t,{plan.blocker_start_sec:.3f},{plan.blocker_end_sec:.3f})':"
            f"eof_action=pass[{next_v}]"
        )
        current_v = next_v

    # 3. Optional frame text overlay
    cleaned_text = config.frame_text.strip()
    if cleaned_text:
        font_path = _find_system_font_path()
        font_part = f":fontfile='{escape_filter_path(font_path)}'" if font_path else ""
        font_size = max(18, min(52, int(h * 0.038)))
        y_expr = "20" if config.frame_text_position.strip().lower() == "top" else f"h-th-24"
        next_v = "v_after_text"
        filters.append(
            f"[{current_v}]drawtext=text='{escape_drawtext(cleaned_text)}'"
            f"{font_part}:fontsize={font_size}:fontcolor=white:"
            f"box=1:boxcolor=black@0.60:boxborderw=10:"
            f"x=(w-text_w)/2:y={y_expr}[{next_v}]"
        )
        current_v = next_v

    # 4. Audio stream assembly (handles silent clips and mismatched mono/stereo safely)
    audio_sources: List[str] = []
    main_has_audio = plan.main_info.has_audio
    afmt = "aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo"
    blocker_audio_mode = (
        config.blocker_audio_mode.strip().lower()
        if config.blocker_audio_mode in BLOCKER_AUDIO_MODES
        else "replace"
    )

    if main_has_audio:
        if (
            blocker_idx is not None
            and blocker_audio_mode == "replace"
            and plan.blocker_end_sec > plan.blocker_start_sec
        ):
            filters.append(
                f"[0:a]aresample=async=1:first_pts=0,{afmt},"
                f"volume=0:enable='between(t,{plan.blocker_start_sec:.3f},{plan.blocker_end_sec:.3f})'[a_main]"
            )
        else:
            filters.append(f"[0:a]aresample=async=1:first_pts=0,{afmt}[a_main]")
        audio_sources.append("[a_main]")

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

    if (
        blocker_idx is not None
        and blocker_audio_mode != "mute_blocker"
        and plan.blocker_info is not None
        and plan.blocker_info.has_audio
    ):
        b_dur = max(0.1, plan.blocker_end_sec - plan.blocker_start_sec)
        b_delay_ms = int(round(plan.blocker_start_sec * 1000.0))
        filters.append(
            f"[{blocker_idx}:a]atrim=duration={b_dur:.3f},asetpts=PTS-STARTPTS,"
            f"aresample=async=1,{afmt},adelay={b_delay_ms}|{b_delay_ms}[a_block]"
        )
        audio_sources.append("[a_block]")

    include_audio = len(audio_sources) > 0
    if len(audio_sources) == 1:
        single_label = audio_sources[0].strip("[]")
        if single_label != "a_out":
            filters.append(f"[{single_label}]apad=whole_dur={plan.main_info.duration_sec:.3f}[a_out]")
    elif len(audio_sources) > 1:
        inputs_str = "".join(audio_sources)
        filters.append(
            f"{inputs_str}amix=inputs={len(audio_sources)}:duration=longest:normalize=0,"
            f"{afmt},atrim=duration={plan.main_info.duration_sec:.3f}[a_out]"
        )

    filter_complex = ";".join(filters)
    args.extend(["-filter_complex", filter_complex, "-map", f"[{current_v}]"])
    if include_audio:
        args.extend(["-map", "[a_out]"])

    args.extend(["-t", f"{plan.main_info.duration_sec:.3f}"])
    args.extend(build_encoding_args(plan.profile, include_audio=include_audio))
    args.append(str(plan.output_path))
    return args, include_audio


def execute_video_maker(
    config: VideoMakerConfig,
    *,
    license_engine: Optional[TrialLicenseEngine] = None,
    paths: Optional[AppPaths] = None,
    progress_callback: Optional[ProgressCallback] = None,
    cancel_token: Optional[CancellationToken] = None,
) -> VideoMakerResult:
    """Validate license/inputs, render a Video Maker project via FFmpeg, and record export usage."""
    resolved_paths = ensure_directories(paths or get_app_paths())
    engine = license_engine or TrialLicenseEngine(paths=resolved_paths)

    access = engine.check_feature_access(FeatureModule.VIDEO_MAKER)
    if not access.allowed:
        return VideoMakerResult(
            success=False,
            output_path=None,
            duration_sec=0.0,
            width=0,
            height=0,
            template_used=config.template_name,
            error_message=access.reason,
            license_decision=access,
        )

    try:
        plan = prepare_video_maker_plan(config, paths=resolved_paths)
    except (FileNotFoundError, ValueError, FFmpegCoreError) as exc:
        return VideoMakerResult(
            success=False,
            output_path=None,
            duration_sec=0.0,
            width=0,
            height=0,
            template_used=config.template_name,
            error_message=str(exc),
            license_decision=access,
        )

    ffmpeg_args, _ = build_video_maker_ffmpeg_args(config, plan)
    run_res = run_ffmpeg_command(
        ffmpeg_args,
        total_duration_sec=plan.main_info.duration_sec,
        output_path=plan.output_path,
        progress_callback=progress_callback,
        cancel_token=cancel_token,
        cleanup_partial_output=True,
        paths=resolved_paths,
        check=False,
    )

    if run_res.cancelled:
        return VideoMakerResult(
            success=False,
            output_path=None,
            duration_sec=plan.main_info.duration_sec,
            width=plan.canvas_width,
            height=plan.canvas_height,
            template_used=plan.template_name,
            cancelled=True,
            error_message=run_res.error_message or "Video Maker render cancelled.",
            license_decision=access,
            ffmpeg_result=run_res,
            warnings=plan.warnings,
        )

    if not run_res.success or not plan.output_path.is_file() or plan.output_path.stat().st_size <= 0:
        return VideoMakerResult(
            success=False,
            output_path=None,
            duration_sec=plan.main_info.duration_sec,
            width=plan.canvas_width,
            height=plan.canvas_height,
            template_used=plan.template_name,
            cancelled=False,
            error_message=run_res.error_message or "FFmpeg completed without producing a valid output file.",
            license_decision=access,
            ffmpeg_result=run_res,
            warnings=plan.warnings,
        )

    # Record quota usage only after verified successful export
    updated_decision = engine.record_export_usage(FeatureModule.VIDEO_MAKER)
    return VideoMakerResult(
        success=True,
        output_path=plan.output_path,
        duration_sec=plan.main_info.duration_sec,
        width=plan.canvas_width,
        height=plan.canvas_height,
        template_used=plan.template_name,
        cancelled=False,
        error_message=None,
        license_decision=updated_decision,
        ffmpeg_result=run_res,
        warnings=plan.warnings,
    )
