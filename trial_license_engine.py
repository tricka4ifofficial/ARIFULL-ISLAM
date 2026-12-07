"""Customizable Free Trial and Owner-Controlled Subscription/License engine.

Provides hardware-bound trial tracking, clock-rollback and state-tampering
detection, HMAC-SHA256 signed subscription/lifetime license verification, and
clean access-control hooks for Video Maker, SHORTS, MOVIE CUT, and UI shells.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import platform
import secrets
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from app_config import (
    APP_SLUG,
    AppPaths,
    DEFAULT_TRIAL_CLOCK_SKEW_TOLERANCE_SEC,
    DEFAULT_TRIAL_DAYS,
    DEFAULT_TRIAL_MAX_EXPORTS,
    LICENSE_DEFAULT_SIGNING_SALT,
    LICENSE_HMAC_ENV_VAR,
    LICENSE_KEY_PREFIX,
    ensure_directories,
    get_app_paths,
)


class FeatureModule(str, Enum):
    """Supported workflow modules gated by trial/subscription status."""

    VIDEO_MAKER = "video_maker"
    SHORTS = "shorts"
    MOVIE_CUT = "movie_cut"


ALL_FEATURES: Tuple[str, ...] = (
    FeatureModule.VIDEO_MAKER.value,
    FeatureModule.SHORTS.value,
    FeatureModule.MOVIE_CUT.value,
)

VALIDITY_PRESET_HOURS: Dict[str, Optional[float]] = {
    "trial_ext": 72.0,
    "7d": 7.0 * 24.0,
    "30d": 30.0 * 24.0,
    "90d": 90.0 * 24.0,
    "365d": 365.0 * 24.0,
    "lifetime": None,
}


class AccessMode(str, Enum):
    """Current licensing/trial resolution state."""

    TRIAL = "trial"
    SUBSCRIPTION = "subscription"
    LIFETIME = "lifetime"
    EXPIRED = "expired"
    QUOTA_EXCEEDED = "quota_exceeded"
    TAMPERED = "tampered"
    REVOKED = "revoked"
    DEVICE_MISMATCH = "device_mismatch"
    FEATURE_RESTRICTED = "feature_restricted"
    INVALID = "invalid"


@dataclass(frozen=True)
class TrialPolicy:
    """Owner-configurable Free Trial duration, export quota, and feature scope."""

    duration_hours: float = float(DEFAULT_TRIAL_DAYS) * 24.0
    max_exports: int = DEFAULT_TRIAL_MAX_EXPORTS
    allowed_features: Tuple[str, ...] = ALL_FEATURES
    clock_skew_tolerance_sec: int = DEFAULT_TRIAL_CLOCK_SKEW_TOLERANCE_SEC

    def __post_init__(self) -> None:
        if self.duration_hours < 0:
            raise ValueError("Trial duration_hours cannot be negative.")
        if self.clock_skew_tolerance_sec < 0:
            raise ValueError("clock_skew_tolerance_sec cannot be negative.")


@dataclass(frozen=True)
class LicensePayload:
    """Structured payload encoded inside an owner-issued signed license key."""

    license_id: str
    plan_name: str
    issued_at_utc: int
    expires_at_utc: Optional[int]
    device_fingerprint: Optional[str] = None
    allowed_features: Tuple[str, ...] = ALL_FEATURES
    max_exports: Optional[int] = None
    notes: str = ""

    def to_compact_dict(self) -> Dict[str, Any]:
        """Serialize into a compact deterministic dictionary for signing."""
        return {
            "v": 1,
            "lid": self.license_id,
            "plan": self.plan_name,
            "iat": int(self.issued_at_utc),
            "exp": int(self.expires_at_utc) if self.expires_at_utc is not None else None,
            "dfp": self.device_fingerprint or None,
            "feat": list(self.allowed_features),
            "max": int(self.max_exports) if self.max_exports is not None else None,
            "note": self.notes,
        }

    @classmethod
    def from_compact_dict(cls, raw: Dict[str, Any]) -> "LicensePayload":
        """Reconstruct LicensePayload from a verified compact dictionary."""
        if not isinstance(raw, dict):
            raise ValueError("License payload must be a JSON object.")
        if raw.get("v") != 1:
            raise ValueError("Unsupported license payload version.")
        license_id = str(raw.get("lid", "")).strip()
        plan_name = str(raw.get("plan", "")).strip()
        if not license_id or not plan_name:
            raise ValueError("License payload missing license_id or plan_name.")
        issued_at = int(raw["iat"])
        exp_raw = raw.get("exp")
        expires_at = int(exp_raw) if exp_raw is not None else None
        dfp_raw = raw.get("dfp")
        device_fp = str(dfp_raw).strip().upper() if dfp_raw else None
        feat_raw = raw.get("feat") or list(ALL_FEATURES)
        features = tuple(str(item).strip().lower() for item in feat_raw if str(item).strip())
        max_raw = raw.get("max")
        max_exports = int(max_raw) if max_raw is not None else None
        notes = str(raw.get("note", ""))
        return cls(
            license_id=license_id,
            plan_name=plan_name,
            issued_at_utc=issued_at,
            expires_at_utc=expires_at,
            device_fingerprint=device_fp,
            allowed_features=features or ALL_FEATURES,
            max_exports=max_exports,
            notes=notes,
        )


@dataclass(frozen=True)
class AccessDecision:
    """Result returned when checking or consuming export/feature permission."""

    allowed: bool
    mode: AccessMode
    reason: str
    plan_name: str
    device_id: str
    remaining_days: Optional[float]
    remaining_hours: Optional[float]
    remaining_exports: Optional[int]
    expires_at_iso: Optional[str]
    is_lifetime: bool


@dataclass(frozen=True)
class LicenseStatus:
    """Complete snapshot of current trial or subscription state for UI display."""

    is_active: bool
    is_licensed: bool
    mode: AccessMode
    plan_name: str
    status_message: str
    device_id: str
    device_fingerprint: str
    trial_started_iso: Optional[str]
    trial_expires_iso: Optional[str]
    trial_exports_used: int
    trial_exports_limit: Optional[int]
    license_id: Optional[str]
    license_expires_iso: Optional[str]
    license_exports_used: int
    license_exports_limit: Optional[int]
    is_lifetime: bool
    remaining_days: Optional[float]
    remaining_hours: Optional[float]
    remaining_exports: Optional[int]
    allowed_features: Tuple[str, ...]
    tamper_warning: Optional[str] = None
    using_default_secret: bool = False


RemoteLicenseVerifier = Callable[[LicensePayload, str], Tuple[bool, str]]


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64url_decode(token: str) -> bytes:
    padding = "=" * (-len(token) % 4)
    return base64.urlsafe_b64decode((token + padding).encode("ascii"))


def _canonical_json(data: Dict[str, Any]) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def _format_utc_iso(epoch_sec: Optional[float]) -> Optional[str]:
    if epoch_sec is None:
        return None
    return datetime.fromtimestamp(float(epoch_sec), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    serialized = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True)
    with open(tmp_path, "w", encoding="utf-8") as handle:
        handle.write(serialized)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp_path, path)


def _read_machine_id_signals() -> List[str]:
    signals: List[str] = [
        platform.system(),
        platform.machine(),
        platform.node(),
        str(uuid.getnode()),
    ]
    system_name = platform.system().lower()
    if system_name == "windows":
        try:
            import winreg  # type: ignore

            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"SOFTWARE\Microsoft\Cryptography",
            ) as reg_key:
                machine_guid, _ = winreg.QueryValueEx(reg_key, "MachineGuid")
                if machine_guid:
                    signals.append(str(machine_guid))
        except OSError:
            pass
    else:
        for candidate in (Path("/etc/machine-id"), Path("/var/lib/dbus/machine-id")):
            try:
                if candidate.exists():
                    text = candidate.read_text(encoding="utf-8").strip()
                    if text:
                        signals.append(text)
                        break
            except OSError:
                continue
    return signals


def get_device_fingerprint() -> str:
    """Compute a deterministic 32-char uppercase SHA-256 hardware/OS fingerprint."""
    raw = "|".join(_read_machine_id_signals() + [APP_SLUG])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32].upper()


def format_device_id(fingerprint: Optional[str] = None) -> str:
    """Format a compact readable Device ID for support and owner key binding."""
    fp = (fingerprint or get_device_fingerprint()).upper()
    return f"{LICENSE_KEY_PREFIX}-DEV-{fp[0:4]}-{fp[4:8]}-{fp[8:12]}"


def _load_build_time_secret() -> str:
    """Read optional owner secret injected during packaged EXE builds."""
    try:
        import _build_secrets  # type: ignore

        val = getattr(_build_secrets, "OWNER_LICENSE_SECRET", "")
        return str(val).strip() if val else ""
    except ImportError:
        return ""


def get_signing_secret_source(explicit_secret: Optional[str] = None) -> str:
    """Return active secret source: explicit, env, build_time, or default_dev_salt."""
    if explicit_secret and explicit_secret.strip():
        return "explicit"
    if os.environ.get(LICENSE_HMAC_ENV_VAR, "").strip():
        return "env"
    if _load_build_time_secret():
        return "build_time"
    return "default_dev_salt"


def is_using_default_signing_secret(explicit_secret: Optional[str] = None) -> bool:
    """Return True if no private owner secret was supplied via argument, env, or build."""
    return get_signing_secret_source(explicit_secret) == "default_dev_salt"


def _resolve_signing_secret(explicit_secret: Optional[str] = None) -> bytes:
    """Derive the HMAC-SHA256 signing key from explicit secret, env, build-time module, or dev salt."""
    secret_str = (
        (explicit_secret.strip() if explicit_secret else "")
        or os.environ.get(LICENSE_HMAC_ENV_VAR, "").strip()
        or _load_build_time_secret()
        or LICENSE_DEFAULT_SIGNING_SALT
    )
    return hashlib.sha256(f"{APP_SLUG}:{secret_str}".encode("utf-8")).digest()


def _sign_bytes(data: bytes, secret: bytes) -> str:
    digest = hmac.new(secret, data, hashlib.sha256).digest()
    return _b64url_encode(digest)


def issue_license_key(
    *,
    owner_secret: Optional[str] = None,
    plan_name: str = "PRO",
    validity_preset: Optional[str] = "30d",
    duration_days: Optional[float] = None,
    duration_hours: Optional[float] = None,
    expires_at_utc: Optional[int] = None,
    device_fingerprint: Optional[str] = None,
    allowed_features: Sequence[str] = ALL_FEATURES,
    max_exports: Optional[int] = None,
    license_id: Optional[str] = None,
    notes: str = "",
    issued_at_utc: Optional[int] = None,
) -> str:
    """Generate a real HMAC-SHA256 signed license key for owner distribution.

    Validity precedence:
      1. Explicit `expires_at_utc`
      2. Explicit `duration_hours` or `duration_days`
      3. `validity_preset` ('trial_ext', '7d', '30d', '90d', '365d', 'lifetime')
    """
    now_epoch = int(issued_at_utc if issued_at_utc is not None else time.time())
    computed_exp: Optional[int]

    if expires_at_utc is not None:
        computed_exp = int(expires_at_utc)
    elif duration_hours is not None:
        if duration_hours <= 0:
            raise ValueError("duration_hours must be positive.")
        computed_exp = now_epoch + int(duration_hours * 3600)
    elif duration_days is not None:
        if duration_days <= 0:
            raise ValueError("duration_days must be positive.")
        computed_exp = now_epoch + int(duration_days * 86400)
    else:
        preset_key = (validity_preset or "30d").strip().lower()
        if preset_key not in VALIDITY_PRESET_HOURS:
            raise ValueError(
                f"Unknown validity_preset '{validity_preset}'. "
                f"Supported: {', '.join(VALIDITY_PRESET_HOURS.keys())}"
            )
        preset_hours = VALIDITY_PRESET_HOURS[preset_key]
        computed_exp = None if preset_hours is None else now_epoch + int(preset_hours * 3600)

    normalized_features = tuple(
        str(item).strip().lower() for item in allowed_features if str(item).strip()
    ) or ALL_FEATURES

    normalized_fp = device_fingerprint.strip().upper() if device_fingerprint else None
    if normalized_fp and normalized_fp.startswith(f"{LICENSE_KEY_PREFIX}-DEV-"):
        raise ValueError(
            "Pass the full 32-char device_fingerprint (not the shortened display Device ID) "
            "for strict hardware binding."
        )

    payload = LicensePayload(
        license_id=license_id or f"LIC-{secrets.token_hex(5).upper()}",
        plan_name=plan_name.strip().upper() or "PRO",
        issued_at_utc=now_epoch,
        expires_at_utc=computed_exp,
        device_fingerprint=normalized_fp,
        allowed_features=normalized_features,
        max_exports=max_exports,
        notes=notes.strip(),
    )
    payload_bytes = _canonical_json(payload.to_compact_dict())
    payload_b64 = _b64url_encode(payload_bytes)
    secret = _resolve_signing_secret(owner_secret)
    sig_b64 = _sign_bytes(payload_bytes, secret)
    return f"{LICENSE_KEY_PREFIX}1.{payload_b64}.{sig_b64}"


def inspect_license_key(license_key: str) -> Tuple[bool, Optional[LicensePayload], str]:
    """Decode and validate structural fields of a license key without trusting its signature."""
    cleaned = "".join(license_key.strip().split())
    if not cleaned:
        return False, None, "License key is empty."

    parts = cleaned.split(".")
    if len(parts) != 3 or parts[0] != f"{LICENSE_KEY_PREFIX}1":
        return (
            False,
            None,
            f"Invalid key format. Expected a signed {LICENSE_KEY_PREFIX}1.<payload>.<signature> key.",
        )

    try:
        payload_bytes = _b64url_decode(parts[1])
        raw_dict = json.loads(payload_bytes.decode("utf-8"))
        payload = LicensePayload.from_compact_dict(raw_dict)
        return True, payload, "Decoded payload structure."
    except Exception as exc:
        return False, None, f"Malformed license payload: {exc}"


def verify_license_key(
    license_key: str,
    *,
    owner_secret: Optional[str] = None,
) -> Tuple[bool, Optional[LicensePayload], str]:
    """Verify the structural integrity and HMAC-SHA256 signature of a license key."""
    cleaned = "".join(license_key.strip().split())
    if not cleaned:
        return False, None, "License key is empty."

    parts = cleaned.split(".")
    if len(parts) != 3 or parts[0] != f"{LICENSE_KEY_PREFIX}1":
        return (
            False,
            None,
            f"Invalid key format. Expected a signed {LICENSE_KEY_PREFIX}1.<payload>.<signature> key.",
        )

    _, payload_b64, sig_b64 = parts
    try:
        payload_bytes = _b64url_decode(payload_b64)
        raw_dict = json.loads(payload_bytes.decode("utf-8"))
        payload = LicensePayload.from_compact_dict(raw_dict)
    except Exception as exc:
        return False, None, f"Malformed license payload: {exc}"

    secret = _resolve_signing_secret(owner_secret)
    expected_sig = _sign_bytes(payload_bytes, secret)
    if not hmac.compare_digest(sig_b64, expected_sig):
        return False, None, "License signature verification failed."

    return True, payload, "Valid license signature."


class TrialLicenseEngine:
    """Stateful manager for customizable Free Trial and Owner-Controlled Licenses.

    Security note:
        Local trial and license files are sealed with HMAC-SHA256 bound to the
        device fingerprint. For production distribution, configure a private
        signing secret via ``LICENSE_HMAC_ENV_VAR`` (``TRICK_A4IF_LICENSE_SECRET``)
        and optionally attach a ``remote_verifier`` callback for server-side /
        Firebase verification without embedding fake network stubs.
    """

    def __init__(
        self,
        paths: Optional[AppPaths] = None,
        trial_policy: Optional[TrialPolicy] = None,
        owner_secret: Optional[str] = None,
        revoked_license_ids: Optional[Iterable[str]] = None,
        remote_verifier: Optional[RemoteLicenseVerifier] = None,
    ) -> None:
        self.paths = ensure_directories(paths or get_app_paths())
        self.trial_policy = trial_policy or TrialPolicy()
        self._owner_secret = owner_secret
        self._using_default_secret = is_using_default_signing_secret(owner_secret)
        self._signing_secret = _resolve_signing_secret(owner_secret)
        self._revoked_ids = {item.strip().upper() for item in (revoked_license_ids or []) if item.strip()}
        self._remote_verifier = remote_verifier
        self.device_fingerprint = get_device_fingerprint()
        self.device_id = format_device_id(self.device_fingerprint)

    # ------------------------------------------------------------------
    # Internal HMAC state sealing & persistence
    # ------------------------------------------------------------------

    def _compute_state_hmac(self, state_body: Dict[str, Any]) -> str:
        envelope = {
            "dfp": self.device_fingerprint,
            "body": state_body,
        }
        return _sign_bytes(_canonical_json(envelope), self._signing_secret)

    def _write_sealed_state(self, path: Path, body: Dict[str, Any]) -> None:
        record = {
            "body": body,
            "hmac": self._compute_state_hmac(body),
        }
        _atomic_write_json(path, record)

    def _read_sealed_state(self, path: Path) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        if not path.exists():
            return None, None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict) or "body" not in raw or "hmac" not in raw:
                return None, "State file structure is invalid or corrupted."
            body = raw["body"]
            sig = str(raw["hmac"])
            if not isinstance(body, dict):
                return None, "State body is malformed."
            expected = self._compute_state_hmac(body)
            if not hmac.compare_digest(sig, expected):
                return None, "State integrity check failed (possible external modification or device mismatch)."
            return body, None
        except Exception as exc:
            return None, f"Failed to read state file: {exc}"

    def _ensure_trial_state(
        self,
        now_epoch: float,
        *,
        persist_last_seen: bool = True,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        body, err = self._read_sealed_state(self.paths.trial_file)
        if err:
            return None, err

        if body is None:
            fresh_body: Dict[str, Any] = {
                "started_utc": int(now_epoch),
                "last_seen_utc": int(now_epoch),
                "exports_used": 0,
                "clock_tampered": False,
                "policy": asdict(self.trial_policy),
            }
            if persist_last_seen:
                self._write_sealed_state(self.paths.trial_file, fresh_body)
            return fresh_body, None

        last_seen = float(body.get("last_seen_utc", 0))
        tolerance = int(self.trial_policy.clock_skew_tolerance_sec)
        if now_epoch + tolerance < last_seen:
            body["clock_tampered"] = True
            if persist_last_seen:
                self._write_sealed_state(self.paths.trial_file, body)
            return body, (
                "System clock appears to have moved backwards compared to the last recorded session."
            )

        if body.get("clock_tampered"):
            return body, "Trial locked due to earlier system clock rollback."

        # Throttle routine last_seen_utc disk writes to avoid needless I/O during status polling
        if persist_last_seen and int(now_epoch) - int(last_seen) >= 60:
            body["last_seen_utc"] = int(now_epoch)
            self._write_sealed_state(self.paths.trial_file, body)

        return body, None

    # ------------------------------------------------------------------
    # Owner customization, authorization & revocation helpers
    # ------------------------------------------------------------------

    def verify_owner_authorization(self, owner_secret: str) -> bool:
        """Verify an owner-supplied secret against the active signing secret.

        Returns False if ``owner_secret`` is empty or if only the unconfigured
        default salt is active without an explicit owner secret set.
        """
        cleaned = (owner_secret or "").strip()
        if not cleaned or self._using_default_secret:
            return False
        candidate_key = _resolve_signing_secret(cleaned)
        return hmac.compare_digest(candidate_key, self._signing_secret)

    def owner_clear_clock_tamper(
        self,
        *,
        owner_secret: str,
        clear_trial: bool = True,
        clear_license: bool = True,
        now_utc: Optional[float] = None,
    ) -> LicenseStatus:
        """Clear a stored ``clock_tampered`` flag after verified owner authorization.

        Raises ``PermissionError`` if owner authorization fails.
        """
        if not self.verify_owner_authorization(owner_secret):
            raise PermissionError(
                "Owner authorization failed. Configure a private secret via "
                f"{LICENSE_HMAC_ENV_VAR} (or owner_secret) and provide the matching secret."
            )

        now_epoch = float(now_utc if now_utc is not None else time.time())
        if clear_trial and self.paths.trial_file.exists():
            trial_body, trial_err = self._read_sealed_state(self.paths.trial_file)
            if trial_err or trial_body is None:
                raise ValueError(trial_err or "Trial state cannot be unlocked because it is corrupted.")
            trial_body["clock_tampered"] = False
            trial_body["last_seen_utc"] = int(now_epoch)
            self._write_sealed_state(self.paths.trial_file, trial_body)

        if clear_license and self.paths.license_file.exists():
            lic_body, lic_err = self._read_sealed_state(self.paths.license_file)
            if lic_err or lic_body is None:
                raise ValueError(lic_err or "License state cannot be unlocked because it is corrupted.")
            lic_body["clock_tampered"] = False
            lic_body["last_seen_utc"] = int(now_epoch)
            self._write_sealed_state(self.paths.license_file, lic_body)

        return self.get_status(now_utc=now_epoch, persist_last_seen=False)

    def owner_reset_trial(
        self,
        *,
        owner_secret: str,
        policy: Optional[TrialPolicy] = None,
        now_utc: Optional[float] = None,
    ) -> LicenseStatus:
        """Intentionally reset Free Trial state after verified owner authorization.

        Raises ``PermissionError`` if owner authorization fails.
        """
        if not self.verify_owner_authorization(owner_secret):
            raise PermissionError(
                "Owner authorization failed. Configure a private secret via "
                f"{LICENSE_HMAC_ENV_VAR} (or owner_secret) and provide the matching secret."
            )

        effective_policy = policy or self.trial_policy
        return self.configure_trial_policy(
            effective_policy,
            reset_usage=True,
            now_utc=now_utc,
        )

    def configure_trial_policy(
        self,
        policy: TrialPolicy,
        *,
        reset_usage: bool = False,
        now_utc: Optional[float] = None,
    ) -> LicenseStatus:
        """Apply an owner-customized Free Trial policy cleanly."""
        self.trial_policy = policy
        now_epoch = float(now_utc if now_utc is not None else time.time())
        body, err = self._read_sealed_state(self.paths.trial_file)
        if err or body is None or reset_usage:
            updated = {
                "started_utc": int(now_epoch),
                "last_seen_utc": int(now_epoch),
                "exports_used": 0,
                "clock_tampered": False,
                "policy": asdict(policy),
            }
        else:
            updated = dict(body)
            updated["policy"] = asdict(policy)
            updated["last_seen_utc"] = max(int(now_epoch), int(updated.get("last_seen_utc", 0)))
        self._write_sealed_state(self.paths.trial_file, updated)
        return self.get_status(now_utc=now_epoch, persist_last_seen=False)

    def revoke_license_ids(self, license_ids: Iterable[str]) -> None:
        """Register revoked license IDs so they are blocked immediately."""
        for item in license_ids:
            cleaned = item.strip().upper()
            if cleaned:
                self._revoked_ids.add(cleaned)

    # ------------------------------------------------------------------
    # License activation & deactivation
    # ------------------------------------------------------------------

    def activate_license(
        self,
        license_key: str,
        *,
        now_utc: Optional[float] = None,
    ) -> AccessDecision:
        """Validate and persist an owner-issued subscription or lifetime license key."""
        now_epoch = float(now_utc if now_utc is not None else time.time())
        valid, payload, msg = verify_license_key(license_key, owner_secret=self._owner_secret)
        if not valid or payload is None:
            return AccessDecision(
                allowed=False,
                mode=AccessMode.INVALID,
                reason=msg,
                plan_name="NONE",
                device_id=self.device_id,
                remaining_days=None,
                remaining_hours=None,
                remaining_exports=None,
                expires_at_iso=None,
                is_lifetime=False,
            )

        if payload.license_id.upper() in self._revoked_ids:
            return AccessDecision(
                allowed=False,
                mode=AccessMode.REVOKED,
                reason=f"License '{payload.license_id}' has been revoked.",
                plan_name=payload.plan_name,
                device_id=self.device_id,
                remaining_days=0.0,
                remaining_hours=0.0,
                remaining_exports=0,
                expires_at_iso=_format_utc_iso(payload.expires_at_utc),
                is_lifetime=payload.expires_at_utc is None,
            )

        if payload.device_fingerprint and payload.device_fingerprint != self.device_fingerprint:
            return AccessDecision(
                allowed=False,
                mode=AccessMode.DEVICE_MISMATCH,
                reason="This license key is bound to a different device fingerprint.",
                plan_name=payload.plan_name,
                device_id=self.device_id,
                remaining_days=None,
                remaining_hours=None,
                remaining_exports=None,
                expires_at_iso=_format_utc_iso(payload.expires_at_utc),
                is_lifetime=payload.expires_at_utc is None,
            )

        if payload.expires_at_utc is not None and now_epoch >= payload.expires_at_utc:
            return AccessDecision(
                allowed=False,
                mode=AccessMode.EXPIRED,
                reason=f"License expired on {_format_utc_iso(payload.expires_at_utc)}.",
                plan_name=payload.plan_name,
                device_id=self.device_id,
                remaining_days=0.0,
                remaining_hours=0.0,
                remaining_exports=0,
                expires_at_iso=_format_utc_iso(payload.expires_at_utc),
                is_lifetime=False,
            )

        # Preserve prior export counter if re-activating the exact same license_id
        prior_body, _ = self._read_sealed_state(self.paths.license_file)
        prior_used = 0
        if prior_body and prior_body.get("license_id") == payload.license_id:
            prior_used = int(prior_body.get("exports_used", 0))

        license_body: Dict[str, Any] = {
            "license_key": "".join(license_key.strip().split()),
            "license_id": payload.license_id,
            "plan_name": payload.plan_name,
            "activated_utc": int(now_epoch),
            "last_seen_utc": int(now_epoch),
            "exports_used": prior_used,
            "clock_tampered": False,
        }
        self._write_sealed_state(self.paths.license_file, license_body)

        is_lifetime = payload.expires_at_utc is None
        rem_hours = None if is_lifetime else max(0.0, (payload.expires_at_utc - now_epoch) / 3600.0)
        rem_days = None if rem_hours is None else rem_hours / 24.0
        rem_exports = (
            None if payload.max_exports is None else max(0, payload.max_exports - prior_used)
        )

        return AccessDecision(
            allowed=True,
            mode=AccessMode.LIFETIME if is_lifetime else AccessMode.SUBSCRIPTION,
            reason=f"License '{payload.plan_name}' activated successfully.",
            plan_name=payload.plan_name,
            device_id=self.device_id,
            remaining_days=rem_days,
            remaining_hours=rem_hours,
            remaining_exports=rem_exports,
            expires_at_iso=_format_utc_iso(payload.expires_at_utc),
            is_lifetime=is_lifetime,
        )

    def deactivate_license(self, now_utc: Optional[float] = None) -> LicenseStatus:
        """Remove the locally stored license activation and return updated status."""
        if self.paths.license_file.exists():
            self.paths.license_file.unlink()
        return self.get_status(now_utc=now_utc)

    # ------------------------------------------------------------------
    # Status evaluation & workflow gating hooks
    # ------------------------------------------------------------------

    def _evaluate_license(
        self,
        now_epoch: float,
        *,
        persist_last_seen: bool = True,
    ) -> Optional[Tuple[LicensePayload, Dict[str, Any], Optional[AccessMode], Optional[str]]]:
        if not self.paths.license_file.exists():
            return None

        body, err = self._read_sealed_state(self.paths.license_file)
        if err or body is None:
            dummy_payload = LicensePayload(
                license_id="CORRUPTED",
                plan_name="UNKNOWN",
                issued_at_utc=0,
                expires_at_utc=0,
            )
            return dummy_payload, {}, AccessMode.TAMPERED, err or "License state corrupted."

        key = str(body.get("license_key", ""))
        valid, payload, verify_msg = verify_license_key(key, owner_secret=self._owner_secret)
        if not valid or payload is None:
            dummy_payload = LicensePayload(
                license_id=str(body.get("license_id", "INVALID")),
                plan_name=str(body.get("plan_name", "UNKNOWN")),
                issued_at_utc=0,
                expires_at_utc=0,
            )
            return dummy_payload, body, AccessMode.INVALID, verify_msg

        if payload.license_id.upper() in self._revoked_ids:
            return payload, body, AccessMode.REVOKED, f"License '{payload.license_id}' has been revoked."

        if payload.device_fingerprint and payload.device_fingerprint != self.device_fingerprint:
            return (
                payload,
                body,
                AccessMode.DEVICE_MISMATCH,
                "Stored license does not match this device's hardware fingerprint.",
            )

        if self._remote_verifier is not None:
            remote_ok, remote_reason = self._remote_verifier(payload, self.device_fingerprint)
            if not remote_ok:
                return (
                    payload,
                    body,
                    AccessMode.REVOKED,
                    remote_reason or "Remote license verification rejected this license.",
                )

        last_seen = float(body.get("last_seen_utc", 0))
        tolerance = int(self.trial_policy.clock_skew_tolerance_sec)
        if now_epoch + tolerance < last_seen or body.get("clock_tampered"):
            body["clock_tampered"] = True
            if persist_last_seen:
                self._write_sealed_state(self.paths.license_file, body)
            return (
                payload,
                body,
                AccessMode.TAMPERED,
                "Subscription locked due to system clock rollback detection.",
            )

        if persist_last_seen and int(now_epoch) - int(last_seen) >= 60:
            body["last_seen_utc"] = int(now_epoch)
            self._write_sealed_state(self.paths.license_file, body)

        if payload.expires_at_utc is not None and now_epoch >= payload.expires_at_utc:
            return (
                payload,
                body,
                AccessMode.EXPIRED,
                f"Subscription expired on {_format_utc_iso(payload.expires_at_utc)}.",
            )

        exports_used = int(body.get("exports_used", 0))
        if payload.max_exports is not None and exports_used >= payload.max_exports:
            return (
                payload,
                body,
                AccessMode.QUOTA_EXCEEDED,
                f"License export quota reached ({exports_used}/{payload.max_exports}).",
            )

        return payload, body, None, None

    def get_status(
        self,
        now_utc: Optional[float] = None,
        *,
        persist_last_seen: bool = True,
    ) -> LicenseStatus:
        """Return a complete, honest snapshot of current Trial or License status.

        Set ``persist_last_seen=False`` for read-only UI polling or diagnostics
        without writing timestamp updates to disk.
        """
        now_epoch = float(now_utc if now_utc is not None else time.time())

        # 1. Check active / stored License first
        lic_eval = self._evaluate_license(now_epoch, persist_last_seen=persist_last_seen)
        if lic_eval is not None:
            payload, body, block_mode, block_reason = lic_eval
            exports_used = int(body.get("exports_used", 0))
            is_lifetime = payload.expires_at_utc is None
            rem_hours = (
                None
                if is_lifetime
                else max(0.0, (payload.expires_at_utc - now_epoch) / 3600.0)
            )
            rem_days = None if rem_hours is None else rem_hours / 24.0
            rem_exports = (
                None if payload.max_exports is None else max(0, payload.max_exports - exports_used)
            )

            if block_mode is None:
                mode = AccessMode.LIFETIME if is_lifetime else AccessMode.SUBSCRIPTION
                msg = (
                    f"{payload.plan_name} Lifetime License active."
                    if is_lifetime
                    else f"{payload.plan_name} Subscription active ({rem_days:.1f} days remaining)."
                )
                return LicenseStatus(
                    is_active=True,
                    is_licensed=True,
                    mode=mode,
                    plan_name=payload.plan_name,
                    status_message=msg,
                    device_id=self.device_id,
                    device_fingerprint=self.device_fingerprint,
                    trial_started_iso=None,
                    trial_expires_iso=None,
                    trial_exports_used=0,
                    trial_exports_limit=None,
                    license_id=payload.license_id,
                    license_expires_iso=_format_utc_iso(payload.expires_at_utc),
                    license_exports_used=exports_used,
                    license_exports_limit=payload.max_exports,
                    is_lifetime=is_lifetime,
                    remaining_days=rem_days,
                    remaining_hours=rem_hours,
                    remaining_exports=rem_exports,
                    allowed_features=payload.allowed_features,
                    tamper_warning=None,
                    using_default_secret=self._using_default_secret,
                )

            return LicenseStatus(
                is_active=False,
                is_licensed=True,
                mode=block_mode,
                plan_name=payload.plan_name,
                status_message=block_reason or "License is not active.",
                device_id=self.device_id,
                device_fingerprint=self.device_fingerprint,
                trial_started_iso=None,
                trial_expires_iso=None,
                trial_exports_used=0,
                trial_exports_limit=None,
                license_id=payload.license_id,
                license_expires_iso=_format_utc_iso(payload.expires_at_utc),
                license_exports_used=exports_used,
                license_exports_limit=payload.max_exports,
                is_lifetime=is_lifetime,
                remaining_days=0.0 if not is_lifetime else None,
                remaining_hours=0.0 if not is_lifetime else None,
                remaining_exports=rem_exports,
                allowed_features=payload.allowed_features,
                tamper_warning=block_reason if block_mode == AccessMode.TAMPERED else None,
                using_default_secret=self._using_default_secret,
            )

        # 2. Evaluate Free Trial state
        trial_body, trial_err = self._ensure_trial_state(
            now_epoch,
            persist_last_seen=persist_last_seen,
        )
        if trial_err or trial_body is None:
            return LicenseStatus(
                is_active=False,
                is_licensed=False,
                mode=AccessMode.TAMPERED,
                plan_name="FREE TRIAL",
                status_message=trial_err or "Trial state integrity failure.",
                device_id=self.device_id,
                device_fingerprint=self.device_fingerprint,
                trial_started_iso=None,
                trial_expires_iso=None,
                trial_exports_used=0,
                trial_exports_limit=self.trial_policy.max_exports,
                license_id=None,
                license_expires_iso=None,
                license_exports_used=0,
                license_exports_limit=None,
                is_lifetime=False,
                remaining_days=0.0,
                remaining_hours=0.0,
                remaining_exports=0,
                allowed_features=(),
                tamper_warning=trial_err,
                using_default_secret=self._using_default_secret,
            )

        started_utc = int(trial_body["started_utc"])
        exports_used = int(trial_body.get("exports_used", 0))
        stored_policy = trial_body.get("policy") or {}
        duration_hours = float(stored_policy.get("duration_hours", self.trial_policy.duration_hours))
        max_exports = int(stored_policy.get("max_exports", self.trial_policy.max_exports))
        allowed_features = tuple(
            stored_policy.get("allowed_features") or self.trial_policy.allowed_features
        )

        trial_expires_utc = started_utc + duration_hours * 3600.0
        rem_hours = max(0.0, (trial_expires_utc - now_epoch) / 3600.0)
        rem_days = rem_hours / 24.0
        exports_limit_opt = max_exports if max_exports > 0 else None
        rem_exports = None if exports_limit_opt is None else max(0, exports_limit_opt - exports_used)

        if duration_hours > 0 and now_epoch >= trial_expires_utc:
            return LicenseStatus(
                is_active=False,
                is_licensed=False,
                mode=AccessMode.EXPIRED,
                plan_name="FREE TRIAL",
                status_message=(
                    f"Free Trial expired on {_format_utc_iso(trial_expires_utc)}. "
                    "Activate an owner-issued License Key to continue."
                ),
                device_id=self.device_id,
                device_fingerprint=self.device_fingerprint,
                trial_started_iso=_format_utc_iso(started_utc),
                trial_expires_iso=_format_utc_iso(trial_expires_utc),
                trial_exports_used=exports_used,
                trial_exports_limit=exports_limit_opt,
                license_id=None,
                license_expires_iso=None,
                license_exports_used=0,
                license_exports_limit=None,
                is_lifetime=False,
                remaining_days=0.0,
                remaining_hours=0.0,
                remaining_exports=rem_exports,
                allowed_features=allowed_features,
                using_default_secret=self._using_default_secret,
            )

        if exports_limit_opt is not None and exports_used >= exports_limit_opt:
            return LicenseStatus(
                is_active=False,
                is_licensed=False,
                mode=AccessMode.QUOTA_EXCEEDED,
                plan_name="FREE TRIAL",
                status_message=(
                    f"Free Trial export quota reached ({exports_used}/{exports_limit_opt}). "
                    "Activate an owner-issued License Key for more exports."
                ),
                device_id=self.device_id,
                device_fingerprint=self.device_fingerprint,
                trial_started_iso=_format_utc_iso(started_utc),
                trial_expires_iso=_format_utc_iso(trial_expires_utc),
                trial_exports_used=exports_used,
                trial_exports_limit=exports_limit_opt,
                license_id=None,
                license_expires_iso=None,
                license_exports_used=0,
                license_exports_limit=None,
                is_lifetime=False,
                remaining_days=rem_days,
                remaining_hours=rem_hours,
                remaining_exports=0,
                allowed_features=allowed_features,
                using_default_secret=self._using_default_secret,
            )

        quota_desc = (
            f"{rem_exports} exports left"
            if rem_exports is not None
            else "unlimited trial exports"
        )
        return LicenseStatus(
            is_active=True,
            is_licensed=False,
            mode=AccessMode.TRIAL,
            plan_name="FREE TRIAL",
            status_message=f"Free Trial active: {rem_days:.1f} days ({rem_hours:.1f}h) and {quota_desc}.",
            device_id=self.device_id,
            device_fingerprint=self.device_fingerprint,
            trial_started_iso=_format_utc_iso(started_utc),
            trial_expires_iso=_format_utc_iso(trial_expires_utc),
            trial_exports_used=exports_used,
            trial_exports_limit=exports_limit_opt,
            license_id=None,
            license_expires_iso=None,
            license_exports_used=0,
            license_exports_limit=None,
            is_lifetime=False,
            remaining_days=rem_days,
            remaining_hours=rem_hours,
            remaining_exports=rem_exports,
            allowed_features=allowed_features,
            using_default_secret=self._using_default_secret,
        )

    def check_feature_access(
        self,
        feature: FeatureModule | str,
        *,
        now_utc: Optional[float] = None,
        persist_last_seen: bool = True,
    ) -> AccessDecision:
        """Check whether a workflow module is currently permitted to run/export."""
        feature_name = feature.value if isinstance(feature, FeatureModule) else str(feature).strip().lower()
        status = self.get_status(now_utc=now_utc, persist_last_seen=persist_last_seen)
        expires_iso = status.license_expires_iso if status.is_licensed else status.trial_expires_iso

        if not status.is_active:
            return AccessDecision(
                allowed=False,
                mode=status.mode,
                reason=status.status_message,
                plan_name=status.plan_name,
                device_id=status.device_id,
                remaining_days=status.remaining_days,
                remaining_hours=status.remaining_hours,
                remaining_exports=status.remaining_exports,
                expires_at_iso=expires_iso,
                is_lifetime=status.is_lifetime,
            )

        if feature_name not in status.allowed_features:
            return AccessDecision(
                allowed=False,
                mode=AccessMode.FEATURE_RESTRICTED,
                reason=f"Feature '{feature_name}' is not included in your '{status.plan_name}' plan.",
                plan_name=status.plan_name,
                device_id=status.device_id,
                remaining_days=status.remaining_days,
                remaining_hours=status.remaining_hours,
                remaining_exports=status.remaining_exports,
                expires_at_iso=expires_iso,
                is_lifetime=status.is_lifetime,
            )

        return AccessDecision(
            allowed=True,
            mode=status.mode,
            reason=status.status_message,
            plan_name=status.plan_name,
            device_id=status.device_id,
            remaining_days=status.remaining_days,
            remaining_hours=status.remaining_hours,
            remaining_exports=status.remaining_exports,
            expires_at_iso=expires_iso,
            is_lifetime=status.is_lifetime,
        )

    def record_export_usage(
        self,
        feature: FeatureModule | str,
        *,
        now_utc: Optional[float] = None,
    ) -> AccessDecision:
        """Verify access and atomically increment real export count for Trial or capped License."""
        now_epoch = float(now_utc if now_utc is not None else time.time())
        decision = self.check_feature_access(feature, now_utc=now_epoch)
        if not decision.allowed:
            return decision

        if decision.mode in (AccessMode.SUBSCRIPTION, AccessMode.LIFETIME):
            body, err = self._read_sealed_state(self.paths.license_file)
            if err or body is None:
                return AccessDecision(
                    allowed=False,
                    mode=AccessMode.TAMPERED,
                    reason=err or "License state became unreadable before export commit.",
                    plan_name=decision.plan_name,
                    device_id=self.device_id,
                    remaining_days=0.0,
                    remaining_hours=0.0,
                    remaining_exports=0,
                    expires_at_iso=decision.expires_at_iso,
                    is_lifetime=decision.is_lifetime,
                )
            body["exports_used"] = int(body.get("exports_used", 0)) + 1
            body["last_seen_utc"] = max(int(now_epoch), int(body.get("last_seen_utc", 0)))
            self._write_sealed_state(self.paths.license_file, body)
            return self.check_feature_access(feature, now_utc=now_epoch)

        # Trial usage update
        trial_body, trial_err = self._ensure_trial_state(now_epoch)
        if trial_err or trial_body is None:
            return AccessDecision(
                allowed=False,
                mode=AccessMode.TAMPERED,
                reason=trial_err or "Trial state became unreadable before export commit.",
                plan_name="FREE TRIAL",
                device_id=self.device_id,
                remaining_days=0.0,
                remaining_hours=0.0,
                remaining_exports=0,
                expires_at_iso=decision.expires_at_iso,
                is_lifetime=False,
            )
        trial_body["exports_used"] = int(trial_body.get("exports_used", 0)) + 1
        trial_body["last_seen_utc"] = max(int(now_epoch), int(trial_body.get("last_seen_utc", 0)))
        self._write_sealed_state(self.paths.trial_file, trial_body)
        return self.check_feature_access(feature, now_utc=now_epoch)
