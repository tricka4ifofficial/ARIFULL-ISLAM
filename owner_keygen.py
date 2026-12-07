"""Standalone owner-only license key generator & verifier for TRICK A4IF COPYRIGHT REMOVER.

SECURITY WARNING:
- Keep this utility strictly on the owner's private machine.
- NEVER bundle owner_keygen.py or your production TRICK_A4IF_LICENSE_SECRET into
  customer-facing Windows .exe or Android .apk distributions.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Sequence

from app_config import APP_NAME, APP_VERSION, LICENSE_HMAC_ENV_VAR
from trial_license_engine import (
    ALL_FEATURES,
    VALIDITY_PRESET_HOURS,
    format_device_id,
    get_device_fingerprint,
    get_signing_secret_source,
    inspect_license_key,
    issue_license_key,
    verify_license_key,
)


def _format_ts(epoch_sec: Optional[int]) -> str:
    if epoch_sec is None:
        return "Lifetime (no expiry)"
    return datetime.fromtimestamp(int(epoch_sec), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _resolve_secret_arg(cli_secret: Optional[str], secret_file: Optional[Path]) -> Optional[str]:
    if cli_secret and cli_secret.strip():
        return cli_secret.strip()
    if secret_file is not None:
        return secret_file.read_text(encoding="utf-8").strip()
    env_val = os.environ.get(LICENSE_HMAC_ENV_VAR, "").strip()
    return env_val or None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=f"Owner-only License Key CLI for {APP_NAME} v{APP_VERSION}. "
        f"Uses {LICENSE_HMAC_ENV_VAR} or --secret/--secret-file."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # generate
    gen = sub.add_parser("generate", help="Generate a signed TA4IF1.<payload>.<signature> key.")
    gen.add_argument("--plan", default="PRO", help="Plan name (e.g. PRO, STUDIO, TRIAL_EXT, LIFETIME).")
    gen.add_argument(
        "--validity",
        choices=tuple(VALIDITY_PRESET_HOURS.keys()),
        default="30d",
        help="Preset duration (ignored if --days, --hours, or --expires-utc is set).",
    )
    gen.add_argument("--days", type=float, default=None, help="Custom validity duration in days.")
    gen.add_argument("--hours", type=float, default=None, help="Custom validity duration in hours.")
    gen.add_argument("--expires-utc", type=int, default=None, help="Explicit UTC Unix expiration timestamp.")
    gen.add_argument(
        "--device-fingerprint",
        default=None,
        help="Optional 32-char Device Fingerprint from customer app for strict hardware binding.",
    )
    gen.add_argument(
        "--features",
        nargs="+",
        default=list(ALL_FEATURES),
        help="Allowed feature modules (video_maker shorts movie_cut).",
    )
    gen.add_argument("--max-exports", type=int, default=None, help="Optional export count cap.")
    gen.add_argument("--license-id", default=None, help="Optional custom license ID.")
    gen.add_argument("--note", default="", help="Optional owner note stored in signed payload.")
    gen.add_argument("--secret", default=None, help="Owner HMAC secret (prefer env or --secret-file).")
    gen.add_argument("--secret-file", type=Path, default=None, help="Path to file containing owner secret.")
    gen.add_argument("--json", action="store_true", help="Emit structured JSON output.")

    # inspect
    insp = sub.add_parser("inspect", help="Decode key payload fields without verifying signature.")
    insp.add_argument("license_key", help="Signed TA4IF1.<payload>.<signature> key.")

    # verify
    ver = sub.add_parser("verify", help="Cryptographically verify a key signature, expiry & optional DFP.")
    ver.add_argument("license_key", help="Signed TA4IF1.<payload>.<signature> key.")
    ver.add_argument("--device-fingerprint", default=None, help="Expected 32-char customer device fingerprint.")
    ver.add_argument("--secret", default=None, help="Owner HMAC secret (prefer env or --secret-file).")
    ver.add_argument("--secret-file", type=Path, default=None, help="Path to file containing owner secret.")

    # host-info
    sub.add_parser("host-info", help="Print local machine fingerprint & active signing secret source.")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "host-info":
        fp = get_device_fingerprint()
        src = get_signing_secret_source()
        print(
            json.dumps(
                {
                    "app": APP_NAME,
                    "version": APP_VERSION,
                    "local_device_id": format_device_id(fp),
                    "local_device_fingerprint": fp,
                    "signing_secret_source": src,
                    "warning": (
                        f"Using default local salt! Set {LICENSE_HMAC_ENV_VAR} before distributing production keys."
                        if src == "default_dev_salt"
                        else "Production owner secret active."
                    ),
                },
                indent=2,
            )
        )
        return 0

    if args.command == "inspect":
        ok, payload, msg = inspect_license_key(args.license_key)
        if not ok or payload is None:
            sys.stderr.write(f"[INVALID STRUCTURE] {msg}\n")
            return 1
        print(
            json.dumps(
                {
                    "structure_valid": True,
                    "license_id": payload.license_id,
                    "plan_name": payload.plan_name,
                    "issued_at_utc": _format_ts(payload.issued_at_utc),
                    "expires_at_utc": _format_ts(payload.expires_at_utc),
                    "device_fingerprint": payload.device_fingerprint,
                    "allowed_features": list(payload.allowed_features),
                    "max_exports": payload.max_exports,
                    "notes": payload.notes,
                },
                indent=2,
            )
        )
        return 0

    secret = _resolve_secret_arg(getattr(args, "secret", None), getattr(args, "secret_file", None))
    secret_src = get_signing_secret_source(secret)
    if secret_src == "default_dev_salt":
        sys.stderr.write(
            f"[SECURITY WARNING] {LICENSE_HMAC_ENV_VAR} not provided; using default local dev salt.\n"
        )

    if args.command == "generate":
        try:
            key = issue_license_key(
                owner_secret=secret,
                plan_name=args.plan,
                validity_preset=args.validity,
                duration_days=args.days,
                duration_hours=args.hours,
                expires_at_utc=args.expires_utc,
                device_fingerprint=args.device_fingerprint,
                allowed_features=args.features,
                max_exports=args.max_exports,
                license_id=args.license_id,
                notes=args.note,
            )
        except ValueError as exc:
            sys.stderr.write(f"[ERROR] {exc}\n")
            return 1

        _, payload, _ = inspect_license_key(key)
        if args.json:
            print(
                json.dumps(
                    {
                        "license_key": key,
                        "secret_source": secret_src,
                        "plan": payload.plan_name if payload else args.plan,
                        "expires": _format_ts(payload.expires_at_utc if payload else None),
                        "device_fingerprint": payload.device_fingerprint if payload else None,
                    },
                    indent=2,
                )
            )
        else:
            print(key)
        return 0

    if args.command == "verify":
        ok, payload, msg = verify_license_key(args.license_key, owner_secret=secret)
        if not ok or payload is None:
            sys.stderr.write(f"[VERIFY FAILED] {msg} (secret_source={secret_src})\n")
            return 1

        if args.device_fingerprint and payload.device_fingerprint:
            if args.device_fingerprint.strip().upper() != payload.device_fingerprint.upper():
                sys.stderr.write("[VERIFY FAILED] Device fingerprint mismatch.\n")
                return 1

        if payload.expires_at_utc is not None:
            now_utc = int(datetime.now(timezone.utc).timestamp())
            if now_utc >= payload.expires_at_utc:
                sys.stderr.write(
                    f"[VERIFY FAILED] Key expired at {_format_ts(payload.expires_at_utc)}.\n"
                )
                return 1

        print(
            json.dumps(
                {
                    "verified": True,
                    "secret_source": secret_src,
                    "license_id": payload.license_id,
                    "plan_name": payload.plan_name,
                    "expires_at_utc": _format_ts(payload.expires_at_utc),
                    "device_fingerprint": payload.device_fingerprint,
                    "allowed_features": list(payload.allowed_features),
                },
                indent=2,
            )
        )
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
