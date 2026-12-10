"""Application configuration and AWS SSM Parameter Store secret resolution."""

from __future__ import annotations

import logging
from typing import Any

import boto3
from botocore.exceptions import ClientError
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)


class SecretResolver:
    """Lazy, cold-start-cached resolver for SSM Parameter Store values."""

    def __init__(self, ssm_client: Any = None, region: str = "us-east-1") -> None:
        self._ssm_client = ssm_client
        self._region = region
        self._cache: dict[str, str | None] = {}

    def _client(self) -> Any:
        if self._ssm_client is None:
            self._ssm_client = boto3.client("ssm", region_name=self._region)
        return self._ssm_client

    def get_parameter(self, name: str) -> str | None:
        """Fetch an SSM parameter once per cold start; return None if missing."""
        if name in self._cache:
            return self._cache[name]
        try:
            resp = self._client().get_parameter(Name=name, WithDecryption=True)
            value = resp.get("Parameter", {}).get("Value")
            self._cache[name] = value
            return value
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in {"ParameterNotFound", "AccessDeniedException"}:
                logger.info("Optional SSM parameter unavailable (%s): %s", code, name)
                self._cache[name] = None
                return None
            raise


class Settings(BaseSettings):
    """Runtime settings sourced from environment variables and optional SSM parameters."""

    model_config = SettingsConfigDict(
        env_prefix="",
        case_sensitive=False,
        extra="ignore",
    )

    table_name: str = "bgstats-nfc-control"
    aws_region: str = "us-east-1"
    base_url: str = "https://nfc.dangorman.io"
    default_user_id: str = "owner"
    default_play_location: str = "Home"
    shelf_mode_timeout_seconds: int = 300

    ssm_prefix: str | None = None
    owner_api_token: str | None = None
    google_sheet_id: str | None = None
    google_service_account_json: str | None = None
    bgg_api_token: str | None = None

    auth_disabled: bool = False
    cookie_secure: bool = True

    def resolve_secret(
        self,
        direct_value: str | None,
        ssm_suffix: str,
        resolver: SecretResolver | None = None,
    ) -> str | None:
        """Return direct env value if set, else look up SSM `{ssm_prefix}/{ssm_suffix}`."""
        if direct_value:
            return direct_value
        if not self.ssm_prefix:
            return None
        prefix = self.ssm_prefix.rstrip("/")
        active_resolver = resolver or SecretResolver(region=self.aws_region)
        return active_resolver.get_parameter(f"{prefix}/{ssm_suffix}")

    def get_owner_api_token(self, resolver: SecretResolver | None = None) -> str | None:
        return self.resolve_secret(self.owner_api_token, "owner-token", resolver)

    def get_google_sheet_id(self, resolver: SecretResolver | None = None) -> str | None:
        return self.resolve_secret(self.google_sheet_id, "google-sheet-id", resolver)

    def get_google_service_account_json(self, resolver: SecretResolver | None = None) -> str | None:
        return self.resolve_secret(
            self.google_service_account_json,
            "google-service-account-json",
            resolver,
        )

    def get_bgg_api_token(self, resolver: SecretResolver | None = None) -> str | None:
        return self.resolve_secret(self.bgg_api_token, "bgg-api-token", resolver)
