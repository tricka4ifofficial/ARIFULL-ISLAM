"""Connector Bridge #1: Free-Tier AI Model & Endpoint Loader/Collector.

Manages user-configured free-tier AI providers (Gemini REST, Groq, OpenRouter,
HuggingFace Inference, or custom OpenAI-compatible endpoints), fetches/syncs
remote JSON model catalogs and live provider model lists over HTTPS with
timeout/retry/local caching, and tracks local RPM/RPD quota & cooldown state.

Honesty & Security Guarantees:
- Never hardcodes or scrapes third-party API keys.
- Users supply their own free-tier keys/URLs or OS environment variables.
- Gracefully falls back to cached/built-in provider definitions when offline.
"""

from __future__ import annotations

import email.utils
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app_config import AppPaths, ensure_directories, get_app_paths


MAX_REMOTE_CATALOG_BYTES = 1024 * 1024  # 1 MiB safety cap
DEFAULT_REQUEST_TIMEOUT_SEC = 15.0
_PROVIDER_ID_RE = re.compile(r"^[a-zA-Z0-9_\-]{2,64}$")


class ProviderType(str, Enum):
    """Supported free-tier AI REST protocol adapters."""

    GEMINI_REST = "gemini_rest"
    OPENAI_COMPATIBLE = "openai_compatible"
    HUGGINGFACE_INFERENCE = "huggingface_inference"


@dataclass
class AIProviderProfile:
    """Descriptor for a free-tier AI provider and its known models/limits."""

    provider_id: str
    display_name: str
    provider_type: ProviderType
    base_url: str
    default_model: str
    models: List[str] = field(default_factory=list)
    free_tier_rpm_limit: Optional[int] = None
    free_tier_rpd_limit: Optional[int] = None
    requires_api_key: bool = True
    env_var_name: str = ""
    docs_url: str = ""
    notes: str = ""

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["provider_type"] = self.provider_type.value
        return data

    @classmethod
    def from_dict(cls, raw: Dict[str, Any], *, strict_url: bool = False) -> "AIProviderProfile":
        if not isinstance(raw, dict):
            raise ValueError("Provider entry must be a JSON object.")

        pid = str(raw.get("provider_id", "")).strip()
        if not pid or not _PROVIDER_ID_RE.fullmatch(pid):
            raise ValueError(f"Invalid provider_id '{pid}'.")

        ptype_str = str(raw.get("provider_type", ProviderType.OPENAI_COMPATIBLE.value)).strip().lower()
        try:
            ptype = ProviderType(ptype_str)
        except ValueError:
            ptype = ProviderType.OPENAI_COMPATIBLE

        raw_base_url = str(raw.get("base_url", "")).strip().rstrip("/")
        if strict_url or raw_base_url:
            raw_base_url = validate_http_url(raw_base_url, allow_http_localhost=True)

        models_raw = raw.get("models")
        if models_raw is None:
            models_raw = []
        if not isinstance(models_raw, list):
            raise ValueError(f"Provider '{pid}' field 'models' must be a JSON array.")
        models = list(dict.fromkeys(str(m).strip() for m in models_raw if str(m).strip()))[:80]
        default_model = str(raw.get("default_model", "")).strip() or (models[0] if models else "")
        if default_model and default_model not in models:
            models.insert(0, default_model)
        if not models:
            raise ValueError(f"Provider '{pid}' must declare at least one model.")

        return cls(
            provider_id=pid,
            display_name=str(raw.get("display_name", pid)).strip() or pid,
            provider_type=ptype,
            base_url=raw_base_url,
            default_model=default_model,
            models=models,
            free_tier_rpm_limit=_parse_positive_int(raw.get("free_tier_rpm_limit")),
            free_tier_rpd_limit=_parse_positive_int(raw.get("free_tier_rpd_limit")),
            requires_api_key=bool(raw.get("requires_api_key", True)),
            env_var_name=str(raw.get("env_var_name", "")).strip(),
            docs_url=str(raw.get("docs_url", "")).strip(),
            notes=str(raw.get("notes", "")).strip(),
        )


@dataclass
class QuotaTrackerState:
    """Local client-side rate-limit and cooldown telemetry for a provider."""

    minute_window_start: float = 0.0
    requests_in_minute: int = 0
    day_key_utc: str = ""
    requests_today: int = 0
    cooldown_until_epoch: float = 0.0
    last_http_status: Optional[int] = None
    last_rate_limit_header: str = ""


@dataclass
class AIConnectorConfig:
    """Persisted user configuration for Connector Bridge #1."""

    active_provider_id: str = "gemini_free"
    active_model: str = "gemini-2.5-flash"
    custom_endpoint_url: str = ""
    remote_catalog_url: str = ""
    timeout_sec: float = DEFAULT_REQUEST_TIMEOUT_SEC
    enable_remote_sync: bool = True
    api_keys: Dict[str, str] = field(default_factory=dict)
    quota_state: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    last_catalog_sync_iso: Optional[str] = None
    last_sync_source: str = "builtin_defaults"
    last_sync_error: str = ""


@dataclass(frozen=True)
class CatalogSyncResult:
    """Outcome of syncing a remote catalog or querying live provider models."""

    success: bool
    source: str
    models_loaded: int
    providers_count: int
    fetched_at_iso: str
    models: List[str] = field(default_factory=list)
    error_message: Optional[str] = None
    warnings: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class ConnectionTestResult:
    """Result of validating a free-tier AI provider endpoint over HTTPS."""

    success: bool
    provider_id: str
    model_used: str
    http_status: Optional[int]
    latency_ms: float
    message: str
    rate_limit_info: str = ""


def builtin_free_tier_providers() -> Dict[str, AIProviderProfile]:
    """Return built-in metadata templates for common free-tier AI providers."""
    items = [
        AIProviderProfile(
            provider_id="gemini_free",
            display_name="Gemini API (Free Tier REST)",
            provider_type=ProviderType.GEMINI_REST,
            base_url="https://generativelanguage.googleapis.com/v1beta",
            default_model="gemini-2.5-flash",
            models=["gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.0-flash"],
            free_tier_rpm_limit=15,
            free_tier_rpd_limit=1000,
            requires_api_key=True,
            env_var_name="GEMINI_API_KEY",
            docs_url="https://ai.google.dev/gemini-api/docs/rate-limits",
            notes="Requires user's own free-tier Gemini API key. Subject to Google RPM/RPD limits.",
        ),
        AIProviderProfile(
            provider_id="groq_free",
            display_name="Groq Cloud (Free Tier)",
            provider_type=ProviderType.OPENAI_COMPATIBLE,
            base_url="https://api.groq.com/openai/v1",
            default_model="llama-3.1-8b-instant",
            models=[
                "llama-3.1-8b-instant",
                "llama-3.3-70b-versatile",
                "gemma2-9b-it",
            ],
            free_tier_rpm_limit=30,
            free_tier_rpd_limit=14400,
            requires_api_key=True,
            env_var_name="GROQ_API_KEY",
            docs_url="https://console.groq.com/docs/rate-limits",
            notes="OpenAI-compatible REST endpoint. Fast inference with free-tier token/RPM caps.",
        ),
        AIProviderProfile(
            provider_id="openrouter_free",
            display_name="OpenRouter (:free Models)",
            provider_type=ProviderType.OPENAI_COMPATIBLE,
            base_url="https://openrouter.ai/api/v1",
            default_model="meta-llama/llama-3.2-3b-instruct:free",
            models=[
                "meta-llama/llama-3.2-3b-instruct:free",
                "google/gemma-2-9b-it:free",
                "mistralai/mistral-7b-instruct:free",
            ],
            free_tier_rpm_limit=20,
            free_tier_rpd_limit=200,
            requires_api_key=True,
            env_var_name="OPENROUTER_API_KEY",
            docs_url="https://openrouter.ai/docs/limits",
            notes="Uses :free tagged models. Public /models catalog can be fetched dynamically.",
        ),
        AIProviderProfile(
            provider_id="huggingface_free",
            display_name="Hugging Face Inference API",
            provider_type=ProviderType.HUGGINGFACE_INFERENCE,
            base_url="https://api-inference.huggingface.co",
            default_model="Qwen/Qwen2.5-7B-Instruct",
            models=[
                "Qwen/Qwen2.5-7B-Instruct",
                "mistralai/Mistral-7B-Instruct-v0.3",
            ],
            free_tier_rpm_limit=15,
            free_tier_rpd_limit=None,
            requires_api_key=True,
            env_var_name="HF_TOKEN",
            docs_url="https://huggingface.co/docs/api-inference/rate-limits",
            notes="Free serverless inference is rate-limited and cold models may return HTTP 503.",
        ),
        AIProviderProfile(
            provider_id="custom_openai",
            display_name="Custom OpenAI-Compatible / Local",
            provider_type=ProviderType.OPENAI_COMPATIBLE,
            base_url="http://127.0.0.1:11434/v1",
            default_model="llama3.2",
            models=["llama3.2", "qwen2.5:7b"],
            free_tier_rpm_limit=None,
            free_tier_rpd_limit=None,
            requires_api_key=False,
            env_var_name="CUSTOM_AI_API_KEY",
            docs_url="",
            notes="Works with user-supplied OpenAI-compatible endpoints or local Ollama/LM Studio.",
        ),
    ]
    return {p.provider_id: p for p in items}


def mask_secret_key(secret: str) -> str:
    """Return a masked preview of an API key for UI/logging."""
    cleaned = secret.strip()
    if not cleaned:
        return "(not set)"
    if len(cleaned) <= 8:
        return "*" * len(cleaned)
    return f"{cleaned[:4]}...{cleaned[-4:]}"


def _utc_day_key() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _utc_iso_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_positive_int(raw: Any) -> Optional[int]:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = int(raw)
        return val if val > 0 else None
    except (TypeError, ValueError):
        return None


def parse_retry_after_sec(header_val: Optional[str], *, min_sec: float = 15.0, max_sec: float = 600.0) -> Optional[float]:
    """Parse HTTP Retry-After header (seconds or HTTP-date) safely."""
    if not header_val:
        return None
    cleaned = header_val.strip()
    if not cleaned:
        return None
    try:
        secs = float(cleaned)
        return max(min_sec, min(max_sec, secs))
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        return max(min_sec, min(max_sec, delta))
    except (TypeError, ValueError):
        return None


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    serialized = json.dumps(payload, indent=2)
    with open(tmp_path, "w", encoding="utf-8") as handle:
        handle.write(serialized)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp_path, path)


def validate_http_url(url: str, *, allow_http_localhost: bool = True) -> str:
    """Validate and normalize an HTTP(S) URL for safe network requests."""
    cleaned = url.strip()
    if not cleaned:
        raise ValueError("URL cannot be empty.")
    parsed = urllib.parse.urlparse(cleaned)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError("URL must include a valid hostname.")
    if scheme == "https":
        return cleaned.rstrip("/")
    if scheme == "http" and allow_http_localhost and host in ("127.0.0.1", "localhost", "::1"):
        return cleaned.rstrip("/")
    raise ValueError(
        "Only HTTPS URLs (or http://localhost / http://127.0.0.1 for local endpoints) are permitted."
    )


def validate_catalog_payload(payload: Any) -> Tuple[List[AIProviderProfile], List[str]]:
    """Validate remote or local JSON catalog schema and extract verified provider entries."""
    warnings: List[str] = []
    if isinstance(payload, dict):
        if "schema_version" in payload:
            try:
                ver = int(payload["schema_version"])
                if ver < 1 or ver > 2:
                    warnings.append(f"Unsupported catalog schema_version={ver}; attempting best-effort parse.")
            except (TypeError, ValueError):
                warnings.append("Malformed catalog schema_version; expected integer.")
        raw_providers = payload.get("providers")
    else:
        raw_providers = payload

    if not isinstance(raw_providers, list) or not raw_providers:
        raise ValueError("Catalog JSON must be a non-empty array or {'providers': [...]} object.")

    valid_profiles: List[AIProviderProfile] = []
    for idx, item in enumerate(raw_providers):
        if not isinstance(item, dict):
            warnings.append(f"Skipped non-object provider entry at index {idx}.")
            continue
        if any(k in item for k in ("api_key", "apiKey", "secret", "token")):
            warnings.append(f"Ignored unexpected secret/api_key field in catalog entry '{item.get('provider_id', idx)}'.")
        try:
            prof = AIProviderProfile.from_dict(item, strict_url=True)
            valid_profiles.append(prof)
        except ValueError as exc:
            warnings.append(f"Skipped invalid catalog entry at index {idx}: {exc}")

    if not valid_profiles:
        raise ValueError("Catalog JSON contained zero valid provider entries.")
    return valid_profiles, warnings


class FreeAIModelConnector:
    """Manages free-tier AI provider catalogs, user API keys, remote sync, and quotas."""

    def __init__(self, paths: Optional[AppPaths] = None) -> None:
        self._paths = ensure_directories(paths or get_app_paths())
        self._lock = threading.RLock()
        self._config_file = self._paths.data_dir / "ai_connector_config.json"
        self._cache_file = self._paths.data_dir / "ai_models_cache.json"
        self._providers: Dict[str, AIProviderProfile] = builtin_free_tier_providers()
        self._config = AIConnectorConfig()
        self._load_state()

    @property
    def config_file(self) -> Path:
        return self._config_file

    @property
    def cache_file(self) -> Path:
        return self._cache_file

    def _load_state(self) -> None:
        with self._lock:
            cache_source = ""
            if self._cache_file.is_file():
                try:
                    cached = json.loads(self._cache_file.read_text(encoding="utf-8"))
                    cache_source = str(cached.get("source", "local_cache"))
                    for raw_prov in cached.get("providers", []):
                        try:
                            prof = AIProviderProfile.from_dict(raw_prov, strict_url=False)
                            self._providers[prof.provider_id] = prof
                        except ValueError:
                            continue
                except (OSError, json.JSONDecodeError, TypeError, ValueError):
                    pass

            if self._config_file.is_file():
                try:
                    raw = json.loads(self._config_file.read_text(encoding="utf-8"))
                    self._config = AIConnectorConfig(
                        active_provider_id=str(raw.get("active_provider_id", "gemini_free")),
                        active_model=str(raw.get("active_model", "gemini-2.5-flash")),
                        custom_endpoint_url=str(raw.get("custom_endpoint_url", "")),
                        remote_catalog_url=str(raw.get("remote_catalog_url", "")),
                        timeout_sec=max(3.0, min(60.0, float(raw.get("timeout_sec", DEFAULT_REQUEST_TIMEOUT_SEC)))),
                        enable_remote_sync=bool(raw.get("enable_remote_sync", True)),
                        api_keys={
                            str(k): str(v)
                            for k, v in (raw.get("api_keys") or {}).items()
                            if str(v).strip()
                        },
                        quota_state=dict(raw.get("quota_state") or {}),
                        last_catalog_sync_iso=raw.get("last_catalog_sync_iso"),
                        last_sync_source=str(raw.get("last_sync_source") or (cache_source or "builtin_defaults")),
                        last_sync_error=str(raw.get("last_sync_error") or ""),
                    )
                except (OSError, json.JSONDecodeError, TypeError, ValueError):
                    self._config = AIConnectorConfig()
            elif cache_source:
                self._config.last_sync_source = cache_source

    def save_config(self) -> None:
        """Persist current AI connector settings and quota telemetry safely."""
        with self._lock:
            ensure_directories(self._paths)
            payload = asdict(self._config)
            _atomic_write_json(self._config_file, payload)

    def _save_catalog_cache(self, source: str) -> None:
        with self._lock:
            ensure_directories(self._paths)
            payload = {
                "cached_at_iso": _utc_iso_now(),
                "source": source,
                "providers": [p.to_dict() for p in self._providers.values()],
            }
            _atomic_write_json(self._cache_file, payload)

    def list_providers(self) -> List[AIProviderProfile]:
        with self._lock:
            return list(self._providers.values())

    def get_provider(self, provider_id: Optional[str] = None) -> AIProviderProfile:
        with self._lock:
            pid = provider_id or self._config.active_provider_id
            if pid in self._providers:
                return self._providers[pid]
            return next(iter(self._providers.values()))

    def get_config(self) -> AIConnectorConfig:
        with self._lock:
            return AIConnectorConfig(
                active_provider_id=self._config.active_provider_id,
                active_model=self._config.active_model,
                custom_endpoint_url=self._config.custom_endpoint_url,
                remote_catalog_url=self._config.remote_catalog_url,
                timeout_sec=self._config.timeout_sec,
                enable_remote_sync=self._config.enable_remote_sync,
                api_keys=dict(self._config.api_keys),
                quota_state=dict(self._config.quota_state),
                last_catalog_sync_iso=self._config.last_catalog_sync_iso,
                last_sync_source=self._config.last_sync_source,
                last_sync_error=self._config.last_sync_error,
            )

    def get_catalog_status_summary(self) -> Dict[str, Any]:
        """Return a structured status snapshot of active provider, catalog sync, key & cooldown."""
        with self._lock:
            prof = self.get_provider()
            key, key_src = self.resolve_api_key(prof.provider_id)
            snap = self.get_quota_snapshot(prof.provider_id)
            now = time.time()
            cooldown_rem = int(max(0, round(snap.cooldown_until_epoch - now))) if snap.cooldown_until_epoch > now else 0
            fallback_reasons: List[str] = []
            if prof.requires_api_key and not key:
                fallback_reasons.append("API key missing")
            if cooldown_rem > 0:
                fallback_reasons.append(f"HTTP 429 cooldown ({cooldown_rem}s)")
            if self._config.last_sync_error:
                fallback_reasons.append("catalog sync fallback active")
            return {
                "active_provider_id": prof.provider_id,
                "active_provider_name": prof.display_name,
                "active_model": self._config.active_model or prof.default_model,
                "remote_catalog_url": self._config.remote_catalog_url,
                "enable_remote_sync": self._config.enable_remote_sync,
                "last_sync_source": self._config.last_sync_source or "builtin_defaults",
                "last_catalog_sync_iso": self._config.last_catalog_sync_iso,
                "last_sync_error": self._config.last_sync_error,
                "providers_count": len(self._providers),
                "models_count": len(prof.models),
                "has_api_key": bool(key),
                "api_key_source": key_src,
                "cooldown_remaining_sec": cooldown_rem,
                "offline_fallback_active": bool(fallback_reasons),
                "fallback_reason": "; ".join(fallback_reasons),
            }

    def resolve_api_key(self, provider_id: Optional[str] = None) -> Tuple[str, str]:
        """Return (api_key, source) from user config first, then OS environment."""
        with self._lock:
            prof = self.get_provider(provider_id)
            stored = self._config.api_keys.get(prof.provider_id, "").strip()
            if stored:
                return stored, "user_config"
            if prof.env_var_name:
                env_val = os.environ.get(prof.env_var_name, "").strip()
                if env_val:
                    return env_val, f"env:{prof.env_var_name}"
            return "", "none"

    def resolve_endpoint_url(self, provider_id: Optional[str] = None) -> str:
        with self._lock:
            prof = self.get_provider(provider_id)
            if prof.provider_id == "custom_openai" and self._config.custom_endpoint_url.strip():
                return self._config.custom_endpoint_url.strip().rstrip("/")
            return prof.base_url.rstrip("/")

    def update_settings(
        self,
        *,
        active_provider_id: Optional[str] = None,
        active_model: Optional[str] = None,
        api_key: Optional[str] = None,
        clear_api_key: bool = False,
        custom_endpoint_url: Optional[str] = None,
        remote_catalog_url: Optional[str] = None,
        timeout_sec: Optional[float] = None,
        enable_remote_sync: Optional[bool] = None,
    ) -> AIConnectorConfig:
        """Update and persist user-configured free-tier AI provider settings."""
        with self._lock:
            if active_provider_id is not None and active_provider_id in self._providers:
                self._config.active_provider_id = active_provider_id
                prof = self._providers[active_provider_id]
                if active_model is None and self._config.active_model not in prof.models:
                    self._config.active_model = prof.default_model

            if active_model is not None and active_model.strip():
                cleaned_model = active_model.strip()
                self._config.active_model = cleaned_model
                prof = self.get_provider()
                if cleaned_model not in prof.models:
                    prof.models.append(cleaned_model)

            target_pid = self._config.active_provider_id
            if clear_api_key:
                self._config.api_keys.pop(target_pid, None)
            elif api_key is not None and api_key.strip():
                self._config.api_keys[target_pid] = api_key.strip()

            if custom_endpoint_url is not None:
                cleaned_ep = custom_endpoint_url.strip()
                if cleaned_ep:
                    validate_http_url(cleaned_ep, allow_http_localhost=True)
                self._config.custom_endpoint_url = cleaned_ep.rstrip("/")

            if remote_catalog_url is not None:
                cleaned_cat = remote_catalog_url.strip()
                if cleaned_cat:
                    validate_http_url(cleaned_cat, allow_http_localhost=True)
                self._config.remote_catalog_url = cleaned_cat

            if timeout_sec is not None:
                self._config.timeout_sec = max(3.0, min(60.0, float(timeout_sec)))

            if enable_remote_sync is not None:
                self._config.enable_remote_sync = bool(enable_remote_sync)

            self.save_config()
            return self.get_config()

    # ------------------------------------------------------------------
    # Rate-Limit / Quota Tracking
    # ------------------------------------------------------------------

    def get_quota_snapshot(self, provider_id: Optional[str] = None) -> QuotaTrackerState:
        with self._lock:
            prof = self.get_provider(provider_id)
            raw = self._config.quota_state.get(prof.provider_id) or {}
            now = time.time()
            day_key = _utc_day_key()
            min_start = float(raw.get("minute_window_start", 0.0))
            req_min = int(raw.get("requests_in_minute", 0)) if (now - min_start) < 60.0 else 0
            req_day = int(raw.get("requests_today", 0)) if raw.get("day_key_utc") == day_key else 0
            return QuotaTrackerState(
                minute_window_start=min_start if (now - min_start) < 60.0 else now,
                requests_in_minute=req_min,
                day_key_utc=day_key,
                requests_today=req_day,
                cooldown_until_epoch=float(raw.get("cooldown_until_epoch", 0.0)),
                last_http_status=raw.get("last_http_status"),
                last_rate_limit_header=str(raw.get("last_rate_limit_header", "")),
            )

    def can_send_request(self, provider_id: Optional[str] = None) -> Tuple[bool, str]:
        """Check local quota/cooldown window before making an external AI request."""
        with self._lock:
            prof = self.get_provider(provider_id)
            snap = self.get_quota_snapshot(prof.provider_id)
            now = time.time()
            if snap.cooldown_until_epoch > now:
                wait_s = int(max(1, round(snap.cooldown_until_epoch - now)))
                return False, f"{prof.display_name} is in rate-limit cooldown ({wait_s}s remaining)."
            if prof.free_tier_rpm_limit is not None and snap.requests_in_minute >= prof.free_tier_rpm_limit:
                return (
                    False,
                    f"Local free-tier RPM limit reached ({snap.requests_in_minute}/{prof.free_tier_rpm_limit}/min).",
                )
            if prof.free_tier_rpd_limit is not None and snap.requests_today >= prof.free_tier_rpd_limit:
                return (
                    False,
                    f"Local free-tier daily quota reached ({snap.requests_today}/{prof.free_tier_rpd_limit}/day).",
                )
            return True, "Quota available."

    def record_request_outcome(
        self,
        provider_id: str,
        *,
        http_status: Optional[int],
        retry_after_sec: Optional[float] = None,
        rate_limit_header: str = "",
    ) -> QuotaTrackerState:
        """Record an outgoing request and any HTTP 429 cooldown from the provider."""
        with self._lock:
            now = time.time()
            snap = self.get_quota_snapshot(provider_id)
            if (now - snap.minute_window_start) >= 60.0:
                snap.minute_window_start = now
                snap.requests_in_minute = 0
            snap.requests_in_minute += 1
            snap.requests_today += 1
            snap.last_http_status = http_status
            if rate_limit_header:
                snap.last_rate_limit_header = rate_limit_header

            if http_status == 429:
                wait_s = max(15.0, float(retry_after_sec or 30.0))
                snap.cooldown_until_epoch = now + wait_s

            self._config.quota_state[provider_id] = asdict(snap)
            self.save_config()
            return snap

    # ------------------------------------------------------------------
    # HTTPS Fetching with Timeout, Retry, and Offline Fallback
    # ------------------------------------------------------------------

    def _http_get_json(
        self,
        url: str,
        *,
        headers: Optional[Dict[str, str]] = None,
        timeout_sec: Optional[float] = None,
        retries: int = 1,
    ) -> Tuple[int, Dict[str, str], Any]:
        req_headers = {
            "Accept": "application/json",
            "User-Agent": "TRICK-A4IF-MediaSuite/1.0",
        }
        if headers:
            req_headers.update(headers)

        timeout = timeout_sec or self._config.timeout_sec
        last_exc: Optional[Exception] = None
        for attempt in range(retries + 1):
            req = urllib.request.Request(url, headers=req_headers, method="GET")
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw_bytes = resp.read(MAX_REMOTE_CATALOG_BYTES + 1)
                    if len(raw_bytes) > MAX_REMOTE_CATALOG_BYTES:
                        raise ValueError("Remote JSON response exceeded 1 MiB safety limit.")
                    resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                    return int(resp.status), resp_headers, json.loads(raw_bytes.decode("utf-8"))
            except urllib.error.HTTPError as exc:
                status = int(exc.code)
                if status in (500, 502, 503, 504) and attempt < retries:
                    time.sleep(0.6)
                    last_exc = exc
                    continue
                raise
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_exc = exc
                if attempt < retries:
                    time.sleep(0.5)
                    continue
                raise
        raise RuntimeError(str(last_exc or "Unknown HTTP error"))

    def load_catalog_from_file(self, catalog_path: Path) -> CatalogSyncResult:
        """Load and validate a local JSON catalog file (e.g. bundled free_ai_catalog.json)."""
        resolved = Path(catalog_path).resolve()
        try:
            payload = json.loads(resolved.read_text(encoding="utf-8"))
            profiles, warnings = validate_catalog_payload(payload)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            models = list(self.get_provider().models)
            with self._lock:
                self._config.last_sync_error = str(exc)
                self.save_config()
            return CatalogSyncResult(
                success=False,
                source="builtin_cache",
                models_loaded=len(models),
                providers_count=len(self._providers),
                fetched_at_iso=_utc_iso_now(),
                models=models,
                error_message=f"Local catalog load failed ({exc}). Using existing profiles.",
            )

        loaded_count = 0
        with self._lock:
            for prof in profiles:
                self._providers[prof.provider_id] = prof
                loaded_count += len(prof.models)
            self._config.last_catalog_sync_iso = _utc_iso_now()
            self._config.last_sync_source = "local_file"
            self._config.last_sync_error = ""
            self.save_config()
            self._save_catalog_cache("local_file")
            active_models = list(self.get_provider().models)

        return CatalogSyncResult(
            success=True,
            source="local_file",
            models_loaded=loaded_count,
            providers_count=len(self._providers),
            fetched_at_iso=_utc_iso_now(),
            models=active_models,
            warnings=warnings,
        )

    def sync_remote_catalog(self, catalog_url: Optional[str] = None) -> CatalogSyncResult:
        """Fetch a user-provided JSON provider/model catalog over HTTPS with cache fallback."""
        with self._lock:
            explicit_url = catalog_url is not None and bool(catalog_url.strip())
            if not explicit_url and not self._config.enable_remote_sync:
                models = list(self.get_provider().models)
                return CatalogSyncResult(
                    success=False,
                    source="builtin_cache",
                    models_loaded=len(models),
                    providers_count=len(self._providers),
                    fetched_at_iso=_utc_iso_now(),
                    models=models,
                    error_message="Remote catalog sync is disabled. Using local cached/built-in profiles.",
                )
            target_url = (catalog_url if catalog_url is not None else self._config.remote_catalog_url).strip()

        if not target_url:
            models = list(self.get_provider().models)
            msg = "No remote catalog JSON URL configured. Using local cached/built-in profiles."
            with self._lock:
                self._config.last_sync_error = ""
                if self._config.last_sync_source == "remote_url":
                    self._config.last_sync_source = "local_cache"
                self.save_config()
            return CatalogSyncResult(
                success=False,
                source="builtin_cache",
                models_loaded=len(models),
                providers_count=len(self._providers),
                fetched_at_iso=_utc_iso_now(),
                models=models,
                error_message=msg,
            )

        try:
            safe_url = validate_http_url(target_url, allow_http_localhost=True)
            _, _, payload = self._http_get_json(safe_url, retries=1)
            valid_profiles, warnings = validate_catalog_payload(payload)
        except urllib.error.HTTPError as exc:
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
            wait_sec = parse_retry_after_sec(retry_after) if int(exc.code) == 429 else None
            err_detail = f"HTTP {exc.code}" + (f" (retry after {int(wait_sec)}s)" if wait_sec else "")
            with self._lock:
                self._config.last_sync_error = err_detail
                self.save_config()
            models = list(self.get_provider().models)
            return CatalogSyncResult(
                success=False,
                source="builtin_cache",
                models_loaded=len(models),
                providers_count=len(self._providers),
                fetched_at_iso=_utc_iso_now(),
                models=models,
                error_message=f"Remote catalog sync failed ({err_detail}). Falling back to local cache.",
            )
        except (ValueError, urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
            with self._lock:
                self._config.last_sync_error = str(exc)
                self.save_config()
            models = list(self.get_provider().models)
            return CatalogSyncResult(
                success=False,
                source="builtin_cache",
                models_loaded=len(models),
                providers_count=len(self._providers),
                fetched_at_iso=_utc_iso_now(),
                models=models,
                error_message=f"Remote catalog sync failed ({exc}). Falling back to local cache.",
            )

        loaded_count = 0
        with self._lock:
            for prof in valid_profiles:
                self._providers[prof.provider_id] = prof
                loaded_count += len(prof.models)
            active_prof = self.get_provider()
            if self._config.active_model not in active_prof.models:
                self._config.active_model = active_prof.default_model
            self._config.remote_catalog_url = safe_url
            self._config.last_catalog_sync_iso = _utc_iso_now()
            self._config.last_sync_source = "remote_url"
            self._config.last_sync_error = ""
            self.save_config()
            self._save_catalog_cache("remote_url")
            active_models = list(active_prof.models)

        return CatalogSyncResult(
            success=True,
            source="remote_url",
            models_loaded=loaded_count,
            providers_count=len(self._providers),
            fetched_at_iso=_utc_iso_now(),
            models=active_models,
            warnings=warnings,
        )

    def fetch_live_models_for_provider(
        self,
        provider_id: Optional[str] = None,
        *,
        api_key_override: Optional[str] = None,
    ) -> CatalogSyncResult:
        """Query the active provider's live HTTP models listing endpoint."""
        prof = self.get_provider(provider_id)
        endpoint = self.resolve_endpoint_url(prof.provider_id)
        key, _ = self.resolve_api_key(prof.provider_id)
        if api_key_override is not None and api_key_override.strip():
            key = api_key_override.strip()

        if prof.requires_api_key and not key and prof.provider_id != "openrouter_free":
            return CatalogSyncResult(
                success=False,
                source="builtin_cache",
                models_loaded=len(prof.models),
                providers_count=len(self._providers),
                fetched_at_iso=_utc_iso_now(),
                models=list(prof.models),
                error_message=f"API key required to fetch live models from {prof.display_name}.",
            )

        discovered: List[str] = []
        try:
            if prof.provider_type == ProviderType.GEMINI_REST:
                url = f"{endpoint}/models?key={urllib.parse.quote(key, safe='')}"
                status, hdrs, data = self._http_get_json(url, retries=1)
                self.record_request_outcome(prof.provider_id, http_status=status)
                for m in data.get("models", []):
                    methods = m.get("supportedGenerationMethods") or []
                    if "generateContent" in methods:
                        name = str(m.get("name", "")).removeprefix("models/").strip()
                        if name:
                            discovered.append(name)
            elif prof.provider_type == ProviderType.OPENAI_COMPATIBLE:
                url = f"{endpoint}/models"
                hdr_in = {"Authorization": f"Bearer {key}"} if key else {}
                status, hdrs, data = self._http_get_json(url, headers=hdr_in, retries=1)
                self.record_request_outcome(prof.provider_id, http_status=status)
                for m in data.get("data", []):
                    mid = str(m.get("id", "")).strip()
                    if not mid:
                        continue
                    if prof.provider_id == "openrouter_free" and ":free" not in mid:
                        continue
                    discovered.append(mid)
            else:
                url = "https://huggingface.co/api/models?pipeline_tag=text-generation&sort=downloads&limit=15"
                hdr_in = {"Authorization": f"Bearer {key}"} if key else {}
                status, _, data = self._http_get_json(url, headers=hdr_in, retries=1)
                self.record_request_outcome(prof.provider_id, http_status=status)
                if isinstance(data, list):
                    for m in data:
                        mid = str(m.get("id", "")).strip()
                        if mid:
                            discovered.append(mid)
        except urllib.error.HTTPError as exc:
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
            self.record_request_outcome(
                prof.provider_id,
                http_status=int(exc.code),
                retry_after_sec=parse_retry_after_sec(retry_after),
            )
            return CatalogSyncResult(
                success=False,
                source="builtin_cache",
                models_loaded=len(prof.models),
                providers_count=len(self._providers),
                fetched_at_iso=_utc_iso_now(),
                models=list(prof.models),
                error_message=f"HTTP {exc.code} from {prof.display_name}. Using cached models.",
            )
        except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError, OSError) as exc:
            return CatalogSyncResult(
                success=False,
                source="builtin_cache",
                models_loaded=len(prof.models),
                providers_count=len(self._providers),
                fetched_at_iso=_utc_iso_now(),
                models=list(prof.models),
                error_message=f"Network error contacting {prof.display_name}: {exc}",
            )

        if not discovered:
            return CatalogSyncResult(
                success=False,
                source="builtin_cache",
                models_loaded=len(prof.models),
                providers_count=len(self._providers),
                fetched_at_iso=_utc_iso_now(),
                models=list(prof.models),
                error_message=f"No compatible free-tier models returned by {prof.display_name}.",
            )

        deduped = list(dict.fromkeys(discovered))[:40]
        with self._lock:
            prof.models = deduped
            if self._config.active_provider_id == prof.provider_id and self._config.active_model not in deduped:
                self._config.active_model = deduped[0]
            self._config.last_catalog_sync_iso = _utc_iso_now()
            self._config.last_sync_source = "provider_live_models"
            self._config.last_sync_error = ""
            self.save_config()
            self._save_catalog_cache("provider_live_models")

        return CatalogSyncResult(
            success=True,
            source="provider_live_models",
            models_loaded=len(deduped),
            providers_count=len(self._providers),
            fetched_at_iso=_utc_iso_now(),
            models=deduped,
        )

    def test_provider_connection(self, provider_id: Optional[str] = None) -> ConnectionTestResult:
        """Run a lightweight HTTPS connectivity and quota check on the active provider."""
        prof = self.get_provider(provider_id)
        model = self._config.active_model or prof.default_model
        allowed, quota_msg = self.can_send_request(prof.provider_id)
        if not allowed:
            return ConnectionTestResult(
                success=False,
                provider_id=prof.provider_id,
                model_used=model,
                http_status=429,
                latency_ms=0.0,
                message=quota_msg,
                rate_limit_info=quota_msg,
            )

        t0 = time.monotonic()
        sync_res = self.fetch_live_models_for_provider(prof.provider_id)
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
        snap = self.get_quota_snapshot(prof.provider_id)
        rl_info = (
            f"RPM {snap.requests_in_minute}/{prof.free_tier_rpm_limit or 'unlim'} | "
            f"RPD {snap.requests_today}/{prof.free_tier_rpd_limit or 'unlim'}"
        )
        if sync_res.success:
            return ConnectionTestResult(
                success=True,
                provider_id=prof.provider_id,
                model_used=model,
                http_status=snap.last_http_status or 200,
                latency_ms=elapsed_ms,
                message=f"Connected to {prof.display_name} ({sync_res.models_loaded} models reachable).",
                rate_limit_info=rl_info,
            )
        return ConnectionTestResult(
            success=False,
            provider_id=prof.provider_id,
            model_used=model,
            http_status=snap.last_http_status,
            latency_ms=elapsed_ms,
            message=sync_res.error_message or "Connection test failed.",
            rate_limit_info=rl_info,
        )
