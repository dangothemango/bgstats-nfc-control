"""AWS Lambda handler for asynchronous AI stream title generation and Discord edit."""

from __future__ import annotations

from typing import Any

from bgstats_nfc.config import SecretResolver, Settings
from bgstats_nfc.repo import NfcRepository
from bgstats_nfc.services.ai_titles import StreamTitleGenerator
from bgstats_nfc.services.bgg import BggClient
from bgstats_nfc.services.discord import DiscordNotifier
from bgstats_nfc.services.session_service import SessionService
from bgstats_nfc.services.twitch import TwitchClient

_session_service: SessionService | None = None


def get_session_service() -> SessionService:
    """Lazily construct SessionService for background title generation once per cold start."""
    global _session_service
    if _session_service is None:
        settings = Settings()
        resolver = SecretResolver(region=settings.aws_region)
        repo = NfcRepository.from_table_name(settings.table_name, region=settings.aws_region)
        bgg = BggClient(token_provider=lambda: settings.get_bgg_api_token(resolver))
        twitch = TwitchClient(
            channel_provider=lambda: settings.get_twitch_channel(resolver),
            client_id_provider=lambda: settings.get_twitch_client_id(resolver),
            client_secret_provider=lambda: settings.get_twitch_client_secret(resolver),
        )
        notifier = DiscordNotifier(
            bot_token_provider=lambda: settings.get_discord_bot_token(resolver),
            channel_id_provider=lambda: settings.get_discord_channel_id(resolver),
            twitch_client=twitch,
            bgg_client=bgg,
        )
        title_generator = StreamTitleGenerator(
            enabled_provider=lambda: settings.ai_titles_enabled,
            gemini_api_key_provider=lambda: settings.get_gemini_api_key(resolver),
            gemini_model_provider=lambda: settings.get_gemini_model_id(resolver),
            region=settings.aws_region,
            twitch_client=twitch,
            bgg_client=bgg,
            style_guide_provider=repo.get_style_guide,
            recent_ai_titles_provider=lambda: repo.list_recent_ai_titles(limit=20),
            game_recent_titles_provider=lambda s: repo.list_game_recent_titles(
                game_id=s.game_id,
                game_name=s.game_name,
                limit=10,
            ),
            http_timeout=25.0,
        )
        _session_service = SessionService(
            repo=repo,
            notifier=notifier,
            title_generator=title_generator,
        )
    return _session_service


def handler(
    event: dict[str, Any],
    context: Any,
    session_service: SessionService | None = None,
) -> dict[str, Any]:
    """Generate suggested AI titles for a session and update its Discord embed in place."""
    session_id = str(event.get("session_id") or "").strip()
    if not session_id:
        return {"updated": False, "reason": "missing_session_id"}

    service = session_service or get_session_service()
    updated = service.populate_suggested_titles(session_id)
    count = len(updated.suggested_stream_titles) if updated else 0
    return {
        "updated": count > 0,
        "session_id": session_id,
        "count": count,
    }
