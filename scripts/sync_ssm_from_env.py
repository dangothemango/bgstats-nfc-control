"""Push known keys from a local .env file to AWS SSM Parameter Store without exposing values."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from dotenv import dotenv_values

ENV_TO_SSM: tuple[tuple[str, str, str], ...] = (
    ("OWNER_API_TOKEN", "owner-token", "SecureString"),
    ("BGG_API_TOKEN", "bgg-api-token", "SecureString"),
    ("GOOGLE_SHEET_ID", "google-sheet-id", "String"),
    ("GOOGLE_SERVICE_ACCOUNT_JSON", "google-service-account-json", "SecureString"),
    ("DISCORD_BOT_TOKEN", "discord-bot-token", "SecureString"),
    ("DISCORD_CHANNEL_ID", "discord-channel-id", "String"),
    ("TWITCH_CHANNEL", "twitch-channel", "String"),
    ("TWITCH_CLIENT_ID", "twitch-client-id", "SecureString"),
    ("TWITCH_CLIENT_SECRET", "twitch-client-secret", "SecureString"),
    ("PUBLIC_BGG_TOKEN", "public-bgg-token", "SecureString"),
    ("GEMINI_API_KEY", "gemini-api-key", "SecureString"),
    ("GEMINI_MODEL_ID", "gemini-model-id", "String"),
    ("GEMINI_COACH_MODEL_ID", "gemini-coach-model-id", "String"),
)


def list_existing_parameters(region: str, prefix: str) -> set[str]:
    """Return all SSM parameter names beginning with the normalized prefix."""
    clean_prefix = "/" + prefix.strip("/")
    cmd = [
        "aws",
        "ssm",
        "describe-parameters",
        "--region",
        region,
        "--parameter-filters",
        f"Key=Name,Option=BeginsWith,Values={clean_prefix}/",
        "--query",
        "Parameters[].Name",
        "--output",
        "json",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        err = (proc.stderr or "aws ssm describe-parameters failed").strip()
        raise RuntimeError(err)

    payload = json.loads(proc.stdout or "[]")
    if not isinstance(payload, list):
        return set()
    return {name for name in payload if isinstance(name, str)}


def _put_ssm_parameter(
    region: str,
    name: str,
    value: str,
    ssm_type: str,
    *,
    overwrite: bool,
) -> str:
    """Write a parameter via --cli-input-json file so secrets never appear in argv or stdout."""
    fd, tmp_path = tempfile.mkstemp(prefix="ssm-param-", suffix=".json")
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "Name": name,
                    "Value": value,
                    "Type": ssm_type,
                    "Overwrite": overwrite,
                },
                fh,
            )
        cmd = [
            "aws",
            "ssm",
            "put-parameter",
            "--region",
            region,
            "--cli-input-json",
            f"file://{tmp_path}",
            "--output",
            "json",
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True)
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass

    if proc.returncode != 0:
        stderr = (proc.stderr or "").strip()
        if "ParameterAlreadyExists" in stderr:
            return "skipped (already exists)"
        raise RuntimeError(f"Failed to write {name}: {stderr or 'aws ssm put-parameter failed'}")
    return "updated" if overwrite else "created"


def sync_env_to_ssm(
    env_path: Path,
    *,
    region: str = "us-east-1",
    prefix: str = "/bgstats-nfc",
    overwrite: bool = False,
    dry_run: bool = False,
    only: set[str] | None = None,
) -> list[tuple[str, str, str]]:
    """Sync selected .env entries to SSM Parameter Store.

    Returns a list of (parameter_name, parameter_type, action) tuples.
    Secret values are never printed, logged, or returned.
    """
    if not env_path.is_file():
        raise FileNotFoundError(f"Env file not found: {env_path}")

    clean_prefix = "/" + prefix.strip("/")
    raw_values = dotenv_values(env_path)
    existing = list_existing_parameters(region, clean_prefix)
    results: list[tuple[str, str, str]] = []

    for env_key, suffix, ssm_type in ENV_TO_SSM:
        if only is not None and env_key not in only:
            continue
        raw_val = raw_values.get(env_key)
        clean_val = raw_val.strip() if isinstance(raw_val, str) else ""
        if not clean_val:
            continue

        param_name = f"{clean_prefix}/{suffix}"
        already_exists = param_name in existing

        if already_exists and not overwrite:
            results.append((param_name, ssm_type, "skipped (already exists)"))
            continue

        if dry_run:
            action = "would update" if already_exists else "would create"
            results.append((param_name, ssm_type, action))
            continue

        action = _put_ssm_parameter(
            region,
            param_name,
            clean_val,
            ssm_type,
            overwrite=overwrite,
        )
        results.append((param_name, ssm_type, action))

    return results


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Push known keys from a .env file to AWS SSM Parameter Store."
    )
    parser.add_argument("--env-file", default=".env", help="Path to the .env file (default: .env)")
    parser.add_argument(
        "--region",
        default="us-east-1",
        help="AWS region for SSM Parameter Store (default: us-east-1)",
    )
    parser.add_argument(
        "--prefix",
        default="/bgstats-nfc",
        help="SSM parameter prefix (default: /bgstats-nfc)",
    )
    parser.add_argument(
        "--only",
        default=None,
        help="Comma-separated list of .env variable names to sync",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite existing SSM parameters (default: skip existing)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show which parameter names would be created/updated without writing to SSM",
    )
    args = parser.parse_args()

    only: set[str] | None = None
    if args.only:
        only = {item.strip() for item in args.only.split(",") if item.strip()}

    try:
        results = sync_env_to_ssm(
            Path(args.env_file),
            region=args.region,
            prefix=args.prefix,
            overwrite=args.overwrite,
            dry_run=args.dry_run,
            only=only,
        )
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if not results:
        print("No matching non-empty parameters found to sync.")
        return 0

    for param_name, ssm_type, action in results:
        print(f"{action}: {param_name} ({ssm_type})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
