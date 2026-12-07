"""Connector Bridge #2: Free-Tier AI Workflow, Metadata & DSP Assistant Bridge.

Uses the active free-tier AI provider from FreeAIModelConnector to generate:
1. SHORTS hooks, captions, and silence/BGM parameter suggestions.
2. MOVIE CUT Audio DSP recommendations (clamped to real FFmpeg filter ranges).
3. Hardware-tier-aware visual variation plans (crop/mirror/flip/freeze/zoom/color).

Honesty & Fallback Guarantees:
- Explicitly separates AI planning/text assistance from local FFmpeg rendering.
- Never claims any AI preset or visual variation guarantees avoiding copyright
  strikes or achieving monetization.
- Falls back cleanly to deterministic local DSP/heuristics whenever offline,
  unconfigured, rate-limited (HTTP 429), or if remote output is malformed.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from app_config import (
    PerformanceTier,
    VIDEO_MAKER_TEMPLATES,
)
from ffmpeg_core import MediaInfo
from free_ai_model_connector import (
    FreeAIModelConnector,
    ProviderType,
    parse_retry_after_sec,
    validate_http_url,
)


@dataclass(frozen=True)
class ShortsWorkflowSuggestion:
    """Actionable SHORTS hook caption and silence/BGM balancing recommendation."""

    hook_caption: str
    alt_captions: List[str]
    recommended_silence_threshold_db: float
    recommended_min_silence_sec: float
    recommended_bgm_gain_db: float
    source: str
    used_fallback: bool
    notice: str


@dataclass(frozen=True)
class AudioDSPRecommendation:
    """Clamped FFmpeg audio DSP parameter recommendation for MOVIE CUT / SHORTS."""

    ai_voice_cut: bool
    background_music_remover: bool
    voice_clear_strength: float
    noise_reduction_mode: str
    loudness_normalize: bool
    explanation: str
    source: str
    used_fallback: bool
    notice: str


@dataclass(frozen=True)
class VisualVariationPlan:
    """Hardware-tier-safe visual framing, pacing, and colour grading suggestion."""

    template_name: str
    mirror: bool
    flip_every_sec: float
    play_for_sec: float
    freeze_for_sec: float
    subtle_zoom: float
    brightness: float
    contrast: float
    saturation: float
    temperature: float
    rationale: str
    source: str
    used_fallback: bool
    notice: str


_JSON_BLOCK_RE = re.compile(r"\{.*\}", re.DOTALL)


def _extract_json_object(text: str) -> Dict[str, Any]:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    match = _JSON_BLOCK_RE.search(cleaned)
    candidate = match.group(0) if match else cleaned
    parsed = json.loads(candidate)
    if not isinstance(parsed, dict):
        raise ValueError("AI response JSON was not an object.")
    return parsed


def _clamp_float(val: Any, low: float, high: float, default: float) -> float:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, num))


class FreeAIWorkflowBridge:
    """Executes free-tier AI text/parameter prompts with deterministic local fallbacks."""

    def __init__(self, connector: Optional[FreeAIModelConnector] = None) -> None:
        self._connector = connector or FreeAIModelConnector()

    @property
    def connector(self) -> FreeAIModelConnector:
        return self._connector

    def get_bridge_status(self) -> Dict[str, Any]:
        """Return unified active provider, model, catalog sync, and fallback state."""
        return self._connector.get_catalog_status_summary()

    def _invoke_remote_json(self, system_prompt: str, user_prompt: str) -> Tuple[Optional[Dict[str, Any]], str, str]:
        """Call active free-tier provider and return (json_dict_or_None, source_label, notice)."""
        prof = self._connector.get_provider()
        cfg = self._connector.get_config()
        model = cfg.active_model or prof.default_model
        api_key, _ = self._connector.resolve_api_key(prof.provider_id)

        try:
            endpoint = validate_http_url(
                self._connector.resolve_endpoint_url(prof.provider_id),
                allow_http_localhost=True,
            )
        except ValueError as exc:
            return (
                None,
                "local_fallback",
                f"Invalid endpoint URL for {prof.display_name} ({exc}). Applied deterministic local fallback.",
            )

        if prof.requires_api_key and not api_key:
            return (
                None,
                "local_fallback",
                f"No API key configured for {prof.display_name}. Applied local deterministic rules.",
            )

        allowed, quota_msg = self._connector.can_send_request(prof.provider_id)
        if not allowed:
            return None, "local_fallback", f"{quota_msg} Applied local fallback."

        try:
            if prof.provider_type == ProviderType.GEMINI_REST:
                url = (
                    f"{endpoint}/models/{urllib.parse.quote(model, safe='')}:generateContent"
                    f"?key={urllib.parse.quote(api_key, safe='')}"
                )
                body = {
                    "systemInstruction": {"parts": [{"text": system_prompt}]},
                    "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                    "generationConfig": {
                        "temperature": 0.4,
                        "maxOutputTokens": 450,
                        "responseMimeType": "application/json",
                    },
                }
                headers = {"Content-Type": "application/json"}
                raw_text = self._post_json(prof.provider_id, url, headers, body, cfg.timeout_sec)
                candidates = raw_text.get("candidates") or []
                parts = (candidates[0].get("content") or {}).get("parts") or [] if candidates else []
                text_out = "".join(str(p.get("text", "")) for p in parts)
            elif prof.provider_type == ProviderType.OPENAI_COMPATIBLE:
                url = f"{endpoint}/chat/completions"
                headers = {
                    "Content-Type": "application/json",
                    "User-Agent": "TRICK-A4IF-MediaSuite/1.0",
                }
                if api_key:
                    headers["Authorization"] = f"Bearer {api_key}"
                body = {
                    "model": model,
                    "temperature": 0.4,
                    "max_tokens": 450,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                }
                resp_json = self._post_json(prof.provider_id, url, headers, body, cfg.timeout_sec)
                choices = resp_json.get("choices") or []
                text_out = str((choices[0].get("message") or {}).get("content", "")) if choices else ""
            else:
                url = f"{endpoint}/models/{urllib.parse.quote(model, safe='/')}"
                headers = {
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {api_key}",
                }
                body = {
                    "inputs": f"{system_prompt}\n\nUser: {user_prompt}\nJSON:",
                    "parameters": {"max_new_tokens": 350, "temperature": 0.4, "return_full_text": False},
                }
                resp_json = self._post_json(prof.provider_id, url, headers, body, cfg.timeout_sec)
                if isinstance(resp_json, list) and resp_json:
                    text_out = str(resp_json[0].get("generated_text", ""))
                elif isinstance(resp_json, dict):
                    text_out = str(resp_json.get("generated_text", ""))
                else:
                    text_out = ""

            parsed = _extract_json_object(text_out)
            return parsed, f"ai:{prof.provider_id}/{model}", f"Generated via {prof.display_name} ({model})."
        except urllib.error.HTTPError as exc:
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
            self._connector.record_request_outcome(
                prof.provider_id,
                http_status=int(exc.code),
                retry_after_sec=parse_retry_after_sec(retry_after),
            )
            return (
                None,
                "local_fallback",
                f"Provider returned HTTP {exc.code}; applied local deterministic fallback.",
            )
        except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError, OSError) as exc:
            return (
                None,
                "local_fallback",
                f"Remote AI unavailable ({exc}); applied local deterministic fallback.",
            )

    def _post_json(
        self,
        provider_id: str,
        url: str,
        headers: Dict[str, str],
        payload: Dict[str, Any],
        timeout_sec: float,
    ) -> Any:
        data_bytes = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data_bytes, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            status = int(resp.status)
            rl_hdr = resp.headers.get("x-ratelimit-remaining-requests", "")
            raw_bytes = resp.read(512 * 1024 + 1)
            if len(raw_bytes) > 512 * 1024:
                self._connector.record_request_outcome(provider_id, http_status=status, rate_limit_header=rl_hdr)
                raise ValueError("AI provider response exceeded 512 KiB safety cap.")
            self._connector.record_request_outcome(
                provider_id,
                http_status=status,
                rate_limit_header=rl_hdr,
            )
            return json.loads(raw_bytes.decode("utf-8", errors="replace"))

    # ------------------------------------------------------------------
    # Workflow Assistant Actions (With Honest Deterministic Fallbacks)
    # ------------------------------------------------------------------

    def suggest_shorts_hooks_and_captions(
        self,
        *,
        topic_or_filename: str,
        duration_sec: float = 30.0,
        language: str = "en",
    ) -> ShortsWorkflowSuggestion:
        """Generate a short hook caption + silence/BGM mixing suggestions for SHORTS."""
        clean_topic = re.sub(r"[_\-]+", " ", topic_or_filename.strip()).strip() or "Video Highlight"
        sys_prompt = (
            "You are a concise video metadata assistant. Return ONLY valid JSON with keys: "
            "hook_caption (max 42 chars), alt_captions (array of 2 short strings), "
            "silence_threshold_db (number -55..-20), min_silence_sec (number 0.3..1.5), "
            "bgm_gain_db (number -24..-6). Never claim copyright immunity."
        )
        user_prompt = (
            f"Clip topic/filename: '{clean_topic}', duration: {duration_sec:.1f}s, "
            f"language hint: {language}. Suggest an engaging vertical SHORTS caption and audio pacing."
        )

        remote, source, notice = self._invoke_remote_json(sys_prompt, user_prompt)
        if remote is not None:
            hook = str(remote.get("hook_caption", "")).strip()[:52]
            alts = [str(x).strip()[:52] for x in (remote.get("alt_captions") or []) if str(x).strip()][:3]
            if hook:
                return ShortsWorkflowSuggestion(
                    hook_caption=hook,
                    alt_captions=alts,
                    recommended_silence_threshold_db=round(
                        _clamp_float(remote.get("silence_threshold_db"), -55.0, -15.0, -35.0), 1
                    ),
                    recommended_min_silence_sec=round(
                        _clamp_float(remote.get("min_silence_sec"), 0.25, 2.0, 0.55), 2
                    ),
                    recommended_bgm_gain_db=round(
                        _clamp_float(remote.get("bgm_gain_db"), -28.0, -4.0, -13.0), 1
                    ),
                    source=source,
                    used_fallback=False,
                    notice=notice,
                )

        short_label = clean_topic[:28]
        return ShortsWorkflowSuggestion(
            hook_caption=f"Watch This: {short_label}",
            alt_captions=[f"Key Moment ({int(max(1, duration_sec))}s)", f"Wait For The End: {short_label[:20]}"],
            recommended_silence_threshold_db=-34.0 if duration_sec <= 60.0 else -36.0,
            recommended_min_silence_sec=0.5 if duration_sec <= 45.0 else 0.65,
            recommended_bgm_gain_db=-14.0,
            source="local_deterministic",
            used_fallback=True,
            notice=notice,
        )

    def recommend_audio_dsp_settings(
        self,
        *,
        media_info: Optional[MediaInfo],
        goal: str = "voice_clarity",
    ) -> AudioDSPRecommendation:
        """Recommend safe FFmpeg audio DSP filters based on MediaInfo and optional AI."""
        normalized_goal = goal.strip().lower()
        ch = media_info.channels if media_info else None
        sr = media_info.sample_rate if media_info else None

        sys_prompt = (
            "You are an FFmpeg audio DSP engineer. Return ONLY valid JSON with keys: "
            "ai_voice_cut (bool), background_music_remover (bool), "
            "voice_clear_strength (number 0..1), noise_reduction_mode ('off'|'gentle'|'balanced'|'aggressive'), "
            "loudness_normalize (bool), explanation (short string <=140 chars)."
        )
        user_prompt = (
            f"Goal: {normalized_goal}. Audio channels={ch or 'unknown'}, sample_rate={sr or 'unknown'}. "
            "Recommend safe FFmpeg DSP settings (do not enable both voice cut and music remover at max strength)."
        )

        remote, source, notice = self._invoke_remote_json(sys_prompt, user_prompt)
        if remote is not None:
            nr = str(remote.get("noise_reduction_mode", "balanced")).strip().lower()
            if nr not in ("off", "gentle", "balanced", "aggressive"):
                nr = "balanced"
            return AudioDSPRecommendation(
                ai_voice_cut=bool(remote.get("ai_voice_cut", normalized_goal == "vocal_cut")),
                background_music_remover=bool(
                    remote.get("background_music_remover", normalized_goal == "voice_clarity")
                ),
                voice_clear_strength=round(
                    _clamp_float(remote.get("voice_clear_strength"), 0.0, 1.0, 0.55), 2
                ),
                noise_reduction_mode=nr,
                loudness_normalize=bool(remote.get("loudness_normalize", True)),
                explanation=str(remote.get("explanation", "FFmpeg DSP tuning recommendation.")).strip()[:160],
                source=source,
                used_fallback=False,
                notice=notice,
            )

        if normalized_goal == "vocal_cut":
            return AudioDSPRecommendation(
                ai_voice_cut=True,
                background_music_remover=False,
                voice_clear_strength=0.65,
                noise_reduction_mode="gentle",
                loudness_normalize=True,
                explanation=(
                    "Stereo vocal-band attenuation with gentle denoise and -16 LUFS loudnorm "
                    "(note: stereo phase reduction is strongest on stereo tracks)."
                ),
                source="local_deterministic",
                used_fallback=True,
                notice=notice,
            )

        return AudioDSPRecommendation(
            ai_voice_cut=False,
            background_music_remover=True,
            voice_clear_strength=0.55 if (ch or 2) >= 2 else 0.45,
            noise_reduction_mode="balanced",
            loudness_normalize=True,
            explanation=(
                "Speech bandpass (highpass/lowpass), afftdn noise floor cleanup, presence EQ, "
                "and -16 LUFS loudnorm for clear dialogue."
            ),
            source="local_deterministic",
            used_fallback=True,
            notice=notice,
        )

    def recommend_visual_variation_plan(
        self,
        *,
        media_info: Optional[MediaInfo],
        tier: PerformanceTier = PerformanceTier.MEDIUM,
        workflow: str = "movie_cut",
    ) -> VisualVariationPlan:
        """Suggest hardware-aware visual pacing and colour grading adjustments."""
        dur = media_info.duration_sec if media_info else 30.0
        res_label = f"{media_info.width}x{media_info.height}" if media_info else "unknown"

        sys_prompt = (
            "You are a video editing assistant. Return ONLY valid JSON with keys: "
            "template_name, mirror (bool), flip_every_sec (number 0..30), "
            "play_for_sec (number 2..20), freeze_for_sec (number 0..2.5), "
            "subtle_zoom (number 1.0..1.18), brightness (-0.15..0.15), "
            "contrast (0.9..1.25), saturation (0.9..1.3), temperature (-0.25..0.25), rationale (<=120 chars)."
        )
        user_prompt = (
            f"Workflow: {workflow}, hardware tier: {tier.value}, resolution: {res_label}, "
            f"duration: {dur:.1f}s. Keep LOW tier lightweight."
        )

        remote, source, notice = self._invoke_remote_json(sys_prompt, user_prompt)
        max_zoom = 1.10 if tier == PerformanceTier.LOW else 1.18
        if remote is not None:
            tpl = str(remote.get("template_name", "Clean Frame")).strip()
            if tpl not in VIDEO_MAKER_TEMPLATES:
                tpl = "Clean Frame"
            return VisualVariationPlan(
                template_name=tpl,
                mirror=bool(remote.get("mirror", False)),
                flip_every_sec=round(_clamp_float(remote.get("flip_every_sec"), 0.0, 30.0, 0.0), 1),
                play_for_sec=round(_clamp_float(remote.get("play_for_sec"), 2.0, 20.0, 5.0), 1),
                freeze_for_sec=round(_clamp_float(remote.get("freeze_for_sec"), 0.0, 2.5, 0.0), 1),
                subtle_zoom=round(_clamp_float(remote.get("subtle_zoom"), 1.0, max_zoom, 1.04), 2),
                brightness=round(_clamp_float(remote.get("brightness"), -0.15, 0.15, 0.02), 2),
                contrast=round(_clamp_float(remote.get("contrast"), 0.9, 1.25, 1.05), 2),
                saturation=round(_clamp_float(remote.get("saturation"), 0.9, 1.3, 1.06), 2),
                temperature=round(_clamp_float(remote.get("temperature"), -0.25, 0.25, 0.03), 2),
                rationale=str(remote.get("rationale", "Balanced visual framing and subtle grading.")).strip()[:140],
                source=source,
                used_fallback=False,
                notice=notice,
            )

        if tier == PerformanceTier.LOW:
            return VisualVariationPlan(
                template_name="Clean Frame",
                mirror=False,
                flip_every_sec=0.0,
                play_for_sec=6.0,
                freeze_for_sec=0.0,
                subtle_zoom=1.03,
                brightness=0.02,
                contrast=1.04,
                saturation=1.05,
                temperature=0.02,
                rationale="Low-tier safe preset: light 1.03x zoom + subtle contrast without heavy freeze segmentation.",
                source="local_deterministic",
                used_fallback=True,
                notice=notice,
            )

        return VisualVariationPlan(
            template_name="News Frame" if workflow == "video_maker" else "Clean Frame",
            mirror=False,
            flip_every_sec=8.0 if dur >= 16.0 else 0.0,
            play_for_sec=6.0,
            freeze_for_sec=0.8 if dur >= 10.0 else 0.0,
            subtle_zoom=1.06,
            brightness=0.02,
            contrast=1.06,
            saturation=1.08,
            temperature=0.04,
            rationale="Balanced framing variation with subtle 1.06x zoom, crisp contrast, and light pacing.",
            source="local_deterministic",
            used_fallback=True,
            notice=notice,
        )
