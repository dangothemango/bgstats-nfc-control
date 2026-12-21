"""Twitch Helix API client for checking whether a channel is currently live."""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import requests

logger = logging.getLogger(__name__)

TWITCH_TOKEN_URL = "https://id.twitch.tv/oauth2/token"
TWITCH_STREAMS_URL = "https://api.twitch.tv/helix/streams"
TWITCH_USERS_URL = "https://api.twitch.tv/helix/users"
TWITCH_VIDEOS_URL = "https://api.twitch.tv/helix/videos"
_TOKEN_EXPIRY_MARGIN_SECONDS = 60.0
_USER_ID_CACHE_TTL_SECONDS = 86400.0
_TITLES_CACHE_TTL_SECONDS = 3600.0
_LOGIN_RE = re.compile(r"^[a-z0-9_]{2,25}$")


@dataclass(frozen=True)
class TwitchStreamInfo:
    """Metadata describing an active live Twitch stream."""

    channel: str
    url: str
    title: str = ""
    game_name: str = ""
    viewer_count: int | None = None


def normalize_twitch_channel(raw: str | None) -> str | None:
    """Normalize a Twitch handle or channel URL into a lowercase user_login."""
    if not raw:
        return None
    value = raw.strip()
    if not value:
        return None
    if value.startswith("@"):
        value = value[1:]
    if "://" in value or value.lower().startswith(("twitch.tv/", "www.twitch.tv/")):
        parsed = urlparse(value if "://" in value else f"https://{value}")
        host = (parsed.hostname or "").lower()
        if host in {"twitch.tv", "www.twitch.tv", "m.twitch.tv"}:
            segments = [seg for seg in parsed.path.split("/") if seg]
            if not segments:
                return None
            value = segments[0]
    value = value.strip().strip("/").lower()
    if not value or not _LOGIN_RE.match(value):
        return None
    return value


class TwitchClient:
    """Minimal Twitch Helix client using OAuth2 client-credentials app access tokens."""

    def __init__(
        self,
        *,
        channel_provider: Callable[[], str | None],
        client_id_provider: Callable[[], str | None],
        client_secret_provider: Callable[[], str | None],
        session: requests.Session | None = None,
        timeout: float = 3.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._channel_provider = channel_provider
        self._client_id_provider = client_id_provider
        self._client_secret_provider = client_secret_provider
        self._session = session or requests.Session()
        self._timeout = timeout
        self._clock = clock or time.monotonic
        self._cached_token: tuple[str, float, str] | None = None
        self._cached_user_id: tuple[str, float, str] | None = None
        self._cached_recent_titles: tuple[list[str], float, str] | None = None

    def _get_app_access_token(self, client_id: str, client_secret: str) -> str | None:
        now = self._clock()
        if self._cached_token is not None:
            token, expires_at, cached_client_id = self._cached_token
            if cached_client_id == client_id and now < expires_at:
                return token

        try:
            resp = self._session.post(
                TWITCH_TOKEN_URL,
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "grant_type": "client_credentials",
                },
                timeout=self._timeout,
            )
            if not (200 <= resp.status_code < 300):
                logger.warning("Twitch token request failed with HTTP %s", resp.status_code)
                return None
            payload: Any = resp.json()
        except (requests.RequestException, ValueError) as exc:
            logger.warning("Twitch token request error: %s", type(exc).__name__)
            return None

        if not isinstance(payload, dict):
            return None
        access_token = payload.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            return None
        raw_expires = payload.get("expires_in", 3600)
        try:
            expires_in = float(raw_expires)
        except (TypeError, ValueError):
            expires_in = 3600.0
        ttl = max(0.0, expires_in - _TOKEN_EXPIRY_MARGIN_SECONDS)
        self._cached_token = (access_token, now + ttl, client_id)
        return access_token

    def _helix_get(
        self,
        url: str,
        params: dict[str, Any],
        client_id: str,
        client_secret: str,
    ) -> dict[str, Any] | None:
        for attempt in range(2):
            token = self._get_app_access_token(client_id, client_secret)
            if not token:
                return None
            try:
                resp = self._session.get(
                    url,
                    params=params,
                    headers={
                        "Client-ID": client_id,
                        "Authorization": f"Bearer {token}",
                    },
                    timeout=self._timeout,
                )
            except requests.RequestException as exc:
                logger.warning("Twitch Helix request error: %s", type(exc).__name__)
                return None

            if resp.status_code == 401 and attempt == 0:
                self._cached_token = None
                continue

            if not (200 <= resp.status_code < 300):
                logger.warning("Twitch Helix request failed with HTTP %s", resp.status_code)
                return None

            try:
                payload: Any = resp.json()
            except ValueError:
                logger.warning("Twitch Helix response was not valid JSON")
                return None

            if not isinstance(payload, dict):
                return None
            return payload

        return None

    def _resolve_credentials(self) -> tuple[str, str, str] | None:
        channel = normalize_twitch_channel(self._channel_provider())
        client_id = (self._client_id_provider() or "").strip()
        client_secret = (self._client_secret_provider() or "").strip()
        if not channel or not client_id or not client_secret:
            return None
        return channel, client_id, client_secret

    def _get_user_id(self, channel: str, client_id: str, client_secret: str) -> str | None:
        now = self._clock()
        if self._cached_user_id is not None:
            cached_id, expires_at, cached_channel = self._cached_user_id
            if cached_channel == channel and now < expires_at:
                return cached_id

        payload = self._helix_get(
            TWITCH_USERS_URL,
            {"login": channel},
            client_id,
            client_secret,
        )
        data = payload.get("data") if payload is not None else None
        if not isinstance(data, list) or not data:
            return None
        entry = data[0]
        if not isinstance(entry, dict):
            return None
        user_id = str(entry.get("id") or "").strip()
        if not user_id:
            return None
        self._cached_user_id = (user_id, now + _USER_ID_CACHE_TTL_SECONDS, channel)
        return user_id

    @staticmethod
    def _collect_unique_titles(
        payload: dict[str, Any],
        target: list[str],
        seen: set[str],
        limit: int,
    ) -> None:
        data = payload.get("data")
        if not isinstance(data, list):
            return
        for entry in data:
            if len(target) >= limit:
                break
            if not isinstance(entry, dict):
                continue
            raw_title = entry.get("title")
            if not isinstance(raw_title, str):
                continue
            clean = raw_title.strip()
            if not clean:
                continue
            key = clean.lower()
            if key in seen:
                continue
            seen.add(key)
            target.append(clean)

    def get_recent_stream_titles(self, limit: int = 10) -> list[str]:
        """Return deduplicated titles from recent Twitch archives (plus highlights if needed)."""
        clamped_limit = max(1, min(int(limit), 20))
        creds = self._resolve_credentials()
        if creds is None:
            return []
        channel, client_id, client_secret = creds

        now = self._clock()
        if self._cached_recent_titles is not None:
            cached_titles, expires_at, cached_channel = self._cached_recent_titles
            if cached_channel == channel and now < expires_at:
                return list(cached_titles[:clamped_limit])

        user_id = self._get_user_id(channel, client_id, client_secret)
        if not user_id:
            return []

        titles: list[str] = []
        seen: set[str] = set()
        succeeded = False

        archive_payload = self._helix_get(
            TWITCH_VIDEOS_URL,
            {"user_id": user_id, "type": "archive", "first": clamped_limit},
            client_id,
            client_secret,
        )
        if archive_payload is not None:
            succeeded = True
            self._collect_unique_titles(archive_payload, titles, seen, clamped_limit)

        if len(titles) < min(5, clamped_limit):
            all_payload = self._helix_get(
                TWITCH_VIDEOS_URL,
                {"user_id": user_id, "first": clamped_limit},
                client_id,
                client_secret,
            )
            if all_payload is not None:
                succeeded = True
                self._collect_unique_titles(all_payload, titles, seen, clamped_limit)

        if not succeeded:
            return []

        self._cached_recent_titles = (list(titles), now + _TITLES_CACHE_TTL_SECONDS, channel)
        return titles

    def get_live_stream(self) -> TwitchStreamInfo | None:
        """Return TwitchStreamInfo if the configured channel is currently live, else None."""
        creds = self._resolve_credentials()
        if creds is None:
            return None
        channel, client_id, client_secret = creds

        payload = self._helix_get(
            TWITCH_STREAMS_URL,
            {"user_login": channel},
            client_id,
            client_secret,
        )
        if payload is None:
            return None

        data = payload.get("data")
        if not isinstance(data, list) or not data:
            return None

        entry = data[0]
        if not isinstance(entry, dict):
            return None
        stream_type = entry.get("type")
        if stream_type is not None and str(stream_type).lower() != "live":
            return None

        login = str(entry.get("user_login") or channel).strip().lower() or channel
        title = str(entry.get("title") or "").strip()
        game_name = str(entry.get("game_name") or "").strip()
        viewer_raw = entry.get("viewer_count")
        viewer_count = int(viewer_raw) if isinstance(viewer_raw, int) else None
        return TwitchStreamInfo(
            channel=login,
            url=f"https://twitch.tv/{login}",
            title=title,
            game_name=game_name,
            viewer_count=viewer_count,
        )
