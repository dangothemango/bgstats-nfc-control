"""Discord Bot REST API v10 notifier for play start and edit-in-place completion embeds."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import requests

from bgstats_nfc.models import PlaySession
from bgstats_nfc.services.bgg import BggClient
from bgstats_nfc.services.bgstats import build_bgg_game_url
from bgstats_nfc.services.twitch import TwitchClient, TwitchStreamInfo

logger = logging.getLogger(__name__)

DISCORD_API_BASE = "https://discord.com/api/v10"
_USER_AGENT = "DiscordBot (https://example.com/bgstats-nfc-control, 1.0)"
_COLOR_PLAY_START = 0x00F0FF
_COLOR_PLAY_LIVE = 0x9146FF
_COLOR_PLAY_END = 0xF59E0B


def _format_score(score: int | float) -> str:
    if isinstance(score, float) and score.is_integer():
        return str(int(score))
    return str(score)


def _rank_badge(rank: int | None, *, winner: bool) -> str:
    if rank == 1:
        return "🥇"
    if rank == 2:
        return "🥈"
    if rank == 3:
        return "🥉"
    if rank is not None:
        return f"`#{rank}`"
    return "🏆" if winner else "•"


def _build_link_buttons(
    *,
    bgg_url: str | None = None,
    live_stream: TwitchStreamInfo | None = None,
) -> list[dict[str, Any]]:
    buttons: list[dict[str, Any]] = []
    if live_stream is not None:
        buttons.append(
            {
                "type": 2,
                "style": 5,
                "label": "Watch Live on Twitch",
                "url": live_stream.url,
                "emoji": {"name": "🔴"},
            }
        )
    if bgg_url:
        buttons.append(
            {
                "type": 2,
                "style": 5,
                "label": "BoardGameGeek",
                "url": bgg_url,
                "emoji": {"name": "🎲"},
            }
        )
    if not buttons:
        return []
    return [{"type": 1, "components": buttons}]


def _build_footer(session: PlaySession) -> dict[str, str] | None:
    parts: list[str] = []
    if session.location.strip():
        parts.append(f"📍 {session.location.strip()}")
    if session.board.strip():
        parts.append(f"🗺️ {session.board.strip()}")
    if not parts:
        return None
    return {"text": " • ".join(parts)}


def _build_suggested_titles_field(session: PlaySession) -> dict[str, Any] | None:
    entries = [t.title.strip() for t in session.suggested_stream_titles if t.title.strip()]
    if not entries:
        return None
    if len(entries) == 1:
        field_name = "Suggested Stream Title"
        value = entries[0]
    else:
        field_name = "Suggested Stream Titles"
        value = "\n".join(f"- {title}" for title in entries)
    if len(value) > 1024:
        value = value[:1021].rstrip() + "..."
    return {"name": field_name, "value": value, "inline": False}


def _epoch_to_iso(epoch: int | None) -> str | None:
    if not epoch:
        return None
    return datetime.fromtimestamp(epoch, UTC).isoformat()


class DiscordNotifier:
    """Posts a Discord bot message on play start and edits it in place on play end."""

    def __init__(
        self,
        *,
        bot_token_provider: Callable[[], str | None],
        channel_id_provider: Callable[[], str | None],
        twitch_client: TwitchClient | None = None,
        bgg_client: BggClient | None = None,
        session: requests.Session | None = None,
        timeout: float = 3.0,
    ) -> None:
        self._bot_token_provider = bot_token_provider
        self._channel_id_provider = channel_id_provider
        self._twitch_client = twitch_client
        self._bgg_client = bgg_client
        self._session = session or requests.Session()
        self._timeout = timeout

    def _resolve_credentials(self) -> tuple[str, str] | None:
        bot_token = (self._bot_token_provider() or "").strip()
        channel_id = (self._channel_id_provider() or "").strip()
        if not bot_token or not channel_id:
            return None
        return bot_token, channel_id

    def is_configured(self) -> bool:
        """Return True when both Discord bot token and channel ID are available."""
        return self._resolve_credentials() is not None

    def _resolve_thumbnail(self, session: PlaySession) -> str | None:
        existing = session.thumbnail_url or session.image_url
        if existing:
            return existing
        if session.bgg_id and self._bgg_client is not None:
            try:
                artwork = self._bgg_client.get_game_artwork(session.bgg_id)
            except Exception as exc:  # pragma: no cover - defensive guard
                logger.warning(
                    "BGG artwork lookup failed for Discord embed: %s",
                    type(exc).__name__,
                )
                return None
            if artwork is not None:
                return artwork.thumbnail_url or artwork.image_url
        return None

    @staticmethod
    def _headers(bot_token: str) -> dict[str, str]:
        return {
            "Authorization": f"Bot {bot_token}",
            "User-Agent": _USER_AGENT,
        }

    def _create_message(
        self,
        bot_token: str,
        channel_id: str,
        payload: dict[str, Any],
    ) -> str | None:
        url = f"{DISCORD_API_BASE}/channels/{channel_id}/messages"
        try:
            resp = self._session.post(
                url,
                headers=self._headers(bot_token),
                json=payload,
                timeout=self._timeout,
            )
            if not (200 <= resp.status_code < 300):
                logger.warning("Discord create message failed with HTTP %s", resp.status_code)
                return None
            data: Any = resp.json()
        except (requests.RequestException, ValueError) as exc:
            logger.warning("Discord create message error: %s", type(exc).__name__)
            return None

        if isinstance(data, dict) and data.get("id"):
            return str(data["id"])
        return None

    def _edit_message(
        self,
        bot_token: str,
        channel_id: str,
        message_id: str,
        payload: dict[str, Any],
    ) -> tuple[str | None, bool]:
        """Edit an existing message. Returns (message_id, not_found)."""
        url = f"{DISCORD_API_BASE}/channels/{channel_id}/messages/{message_id}"
        try:
            resp = self._session.patch(
                url,
                headers=self._headers(bot_token),
                json=payload,
                timeout=self._timeout,
            )
            if resp.status_code == 404:
                return (None, True)
            if not (200 <= resp.status_code < 300):
                logger.warning("Discord edit message failed with HTTP %s", resp.status_code)
                return (None, False)
            try:
                data: Any = resp.json()
            except ValueError:
                return (message_id, False)
        except requests.RequestException as exc:
            logger.warning("Discord edit message error: %s", type(exc).__name__)
            return (None, False)

        if isinstance(data, dict) and data.get("id"):
            return (str(data["id"]), False)
        return (message_id, False)

    def build_play_started_payload(
        self,
        session: PlaySession,
        live_stream: TwitchStreamInfo | None = None,
        thumbnail_url: str | None = None,
    ) -> dict[str, Any]:
        bgg_url = build_bgg_game_url(session.bgg_id) if session.bgg_id else None
        player_names = [p.name.strip() for p in session.players if p.name.strip()]
        players_label = f"👥 Players ({len(player_names)})" if player_names else "👥 Players"
        players_text = " • ".join(player_names) if player_names else "Solo / Unspecified"

        desc_lines: list[str] = []
        if live_stream is not None:
            desc_lines.append(f"🟣 **Streaming live on Twitch** — [Watch now]({live_stream.url})")
            if live_stream.title:
                desc_lines.append(f"> *{live_stream.title}*")
        if session.started_at:
            desc_lines.append(f"⏱️ Started <t:{session.started_at}:R>")

        fields: list[dict[str, Any]] = [
            {"name": players_label, "value": players_text, "inline": False},
        ]
        suggested_field = _build_suggested_titles_field(session)
        if suggested_field is not None:
            fields.append(suggested_field)

        embed: dict[str, Any] = {
            "author": {
                "name": "🔴 LIVE · NOW PLAYING" if live_stream is not None else "🎲 NOW PLAYING"
            },
            "title": session.game_name,
            "color": _COLOR_PLAY_LIVE if live_stream is not None else _COLOR_PLAY_START,
            "fields": fields,
        }
        if desc_lines:
            embed["description"] = "\n".join(desc_lines)
        if bgg_url:
            embed["url"] = bgg_url
        thumb = thumbnail_url or session.thumbnail_url or session.image_url
        if thumb:
            embed["thumbnail"] = {"url": thumb}
        footer = _build_footer(session)
        if footer:
            embed["footer"] = footer
        started_iso = _epoch_to_iso(session.started_at)
        if started_iso:
            embed["timestamp"] = started_iso

        return {
            "embeds": [embed],
            "components": _build_link_buttons(bgg_url=bgg_url, live_stream=live_stream),
        }

    def build_play_ended_payload(
        self,
        session: PlaySession,
        thumbnail_url: str | None = None,
    ) -> dict[str, Any]:
        bgg_url = build_bgg_game_url(session.bgg_id) if session.bgg_id else None

        ordered = sorted(
            session.players,
            key=lambda p: (p.rank is None, p.rank if p.rank is not None else 9999, not p.winner),
        )
        winner_names = [p.name.strip() for p in ordered if p.winner and p.name.strip()]
        active_players = [p for p in ordered if p.name.strip()]

        desc_lines: list[str] = []
        if winner_names:
            label = "Winner" if len(winner_names) == 1 else "Winners"
            desc_lines.append(f"👑 **{label}:** {', '.join(winner_names)}")
        meta_parts: list[str] = []
        if session.duration_min and session.duration_min > 0:
            meta_parts.append(f"⏱️ {session.duration_min} min")
        if active_players:
            noun = "player" if len(active_players) == 1 else "players"
            meta_parts.append(f"👥 {len(active_players)} {noun}")
        if meta_parts:
            desc_lines.append(" • ".join(meta_parts))

        score_lines: list[str] = []
        for p in active_players:
            name = p.name.strip()
            badge = _rank_badge(p.rank, winner=p.winner)
            if session.no_points or p.score is None:
                suffix = " — Winner" if p.winner else ""
                score_lines.append(f"{badge} **{name}**{suffix}")
            else:
                score_lines.append(f"{badge} **{name}** — `{_format_score(p.score)}`")

        scores_text = "\n".join(score_lines) if score_lines else "No players recorded"
        fields: list[dict[str, Any]] = [
            {"name": "📊 Final Scores", "value": scores_text, "inline": False},
        ]
        if session.duration_min and session.duration_min > 0:
            fields.append(
                {
                    "name": "⏱️ Game Length",
                    "value": f"{session.duration_min} min",
                    "inline": True,
                }
            )
        suggested_field = _build_suggested_titles_field(session)
        if suggested_field is not None:
            fields.append(suggested_field)

        embed: dict[str, Any] = {
            "author": {"name": "🏆 FINAL RESULTS"},
            "title": session.game_name,
            "color": _COLOR_PLAY_END,
            "fields": fields,
        }
        if desc_lines:
            embed["description"] = "\n".join(desc_lines)
        if bgg_url:
            embed["url"] = bgg_url
        thumb = thumbnail_url or session.thumbnail_url or session.image_url
        if thumb:
            embed["thumbnail"] = {"url": thumb}
        footer = _build_footer(session)
        if footer:
            embed["footer"] = footer
        if session.completed_at:
            embed["timestamp"] = session.completed_at

        return {
            "embeds": [embed],
            "components": _build_link_buttons(bgg_url=bgg_url, live_stream=None),
        }

    def notify_play_started(self, session: PlaySession) -> str | None:
        """Post a play-started message to Discord and return its message ID, or None."""
        creds = self._resolve_credentials()
        if creds is None:
            return None
        bot_token, channel_id = creds

        live_stream: TwitchStreamInfo | None = None
        if self._twitch_client is not None:
            try:
                live_stream = self._twitch_client.get_live_stream()
            except Exception as exc:  # pragma: no cover - defensive guard
                logger.warning("Twitch live check failed: %s", type(exc).__name__)
                live_stream = None

        thumbnail_url = self._resolve_thumbnail(session)
        payload = self.build_play_started_payload(
            session,
            live_stream=live_stream,
            thumbnail_url=thumbnail_url,
        )
        return self._create_message(bot_token, channel_id, payload)

    def notify_play_ended(self, session: PlaySession) -> str | None:
        """Edit the start message with final scores and game length (or post a new message)."""
        creds = self._resolve_credentials()
        if creds is None:
            return None
        bot_token, channel_id = creds

        thumbnail_url = self._resolve_thumbnail(session)
        payload = self.build_play_ended_payload(session, thumbnail_url=thumbnail_url)
        if session.discord_message_id:
            edited_id, not_found = self._edit_message(
                bot_token,
                channel_id,
                session.discord_message_id,
                payload,
            )
            if edited_id:
                return edited_id
            if not not_found:
                return None

        return self._create_message(bot_token, channel_id, payload)

    def update_play_message(self, session: PlaySession) -> str | None:
        """Edit an existing Discord play message in place (used for background AI titles)."""
        if not session.discord_message_id:
            return None
        creds = self._resolve_credentials()
        if creds is None:
            return None
        bot_token, channel_id = creds

        thumbnail_url = self._resolve_thumbnail(session)
        if session.status == "COMPLETED":
            payload = self.build_play_ended_payload(session, thumbnail_url=thumbnail_url)
        else:
            live_stream: TwitchStreamInfo | None = None
            if self._twitch_client is not None:
                try:
                    live_stream = self._twitch_client.get_live_stream()
                except Exception as exc:  # pragma: no cover - defensive guard
                    logger.warning("Twitch live check failed: %s", type(exc).__name__)
                    live_stream = None
            payload = self.build_play_started_payload(
                session,
                live_stream=live_stream,
                thumbnail_url=thumbnail_url,
            )

        edited_id, _not_found = self._edit_message(
            bot_token,
            channel_id,
            session.discord_message_id,
            payload,
        )
        return edited_id

    def delete_play_message(self, session: PlaySession) -> bool:
        """Best-effort delete of the Discord bot message linked to a play session."""
        if not session.discord_message_id:
            return False
        creds = self._resolve_credentials()
        if creds is None:
            return False
        bot_token, channel_id = creds
        url = f"{DISCORD_API_BASE}/channels/{channel_id}/messages/{session.discord_message_id}"
        try:
            resp = self._session.delete(
                url,
                headers=self._headers(bot_token),
                timeout=self._timeout,
            )
            if 200 <= resp.status_code < 300 or resp.status_code == 404:
                return True
            logger.warning("Discord delete message failed with HTTP %s", resp.status_code)
            return False
        except requests.RequestException as exc:
            logger.warning("Discord delete message error: %s", type(exc).__name__)
            return False
