"""Domain models and validation helpers for bgstats-nfc-control."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, Field

TagStatus = Literal["UNREGISTERED", "REGISTERED"]
TagType = Literal["GAME", "SHELF", "ACTION"]
ActionType = Literal["START_TIMER", "END_TIMER"]
SessionStatus = Literal["STAGED", "RUNNING", "PAUSED", "SCORING", "COMPLETED", "CANCELLED"]

TAG_ID_LENGTH = 8
_TAG_ID_PATTERN = re.compile(rf"^[a-z0-9]{{{TAG_ID_LENGTH}}}$")


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(UTC).isoformat()


def normalize_tag_id(raw: str) -> str:
    """Normalize and validate an NFC tag identifier."""
    normalized = raw.strip().lower()
    if not _TAG_ID_PATTERN.match(normalized):
        raise ValueError("Invalid tag ID: must be exactly 8 lowercase alphanumeric characters.")
    return normalized


class TagRecord(BaseModel):
    """Represents a physical NFC sticker provisioned or tapped in the system."""

    tag_id: str
    status: TagStatus = "UNREGISTERED"
    tag_type: TagType | None = None
    entity_id: str | None = None
    action_type: ActionType | None = None
    location: str | None = None
    batch_id: str | None = None
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)


class GameRecord(BaseModel):
    """Represents a board game tracked in the collection."""

    game_id: str
    name: str
    tag_id: str | None = None
    bgg_id: int | None = None
    shelf_id: str | None = None
    shelf_name: str | None = None
    room: str | None = None
    image_url: str | None = None
    thumbnail_url: str | None = None
    highest_wins: bool = True
    no_points: bool = False
    in_bgg_collection: bool | None = None
    bgg_checked_at: str | None = None
    source_game_id: str
    play_count: int = 0
    last_played_at: str | None = None
    recent_stream_titles: list[str] = Field(default_factory=list)
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)


class ShelfRecord(BaseModel):
    """Represents a physical shelf/storage location."""

    shelf_id: str
    name: str
    tag_id: str | None = None
    room: str = ""
    notes: str = ""
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)


class ShelfModeState(BaseModel):
    """Ephemeral per-user state for active multi-game shelf assignment."""

    user_id: str
    active_shelf_id: str
    active_shelf_name: str
    assigned_count: int = 0
    assigned_game_ids: list[str] = Field(default_factory=list)
    assigned_game_names: list[str] = Field(default_factory=list)
    last_assigned_game_id: str | None = None
    last_assigned_at: int = 0
    started_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)
    expires_at: int


class PlayerRecord(BaseModel):
    """Represents a frequent player available for quick selection on plays."""

    player_id: str
    name: str
    source_player_id: str
    is_default: bool = False
    active: bool = True
    play_count: int = 0
    last_played_at: str | None = None
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)


class SessionPlayer(BaseModel):
    """Represents one player participating in a PlaySession."""

    player_id: str | None = None
    name: str
    source_player_id: str
    start_player: bool = False
    winner: bool = False
    score: int | float | None = None
    rank: int | None = None
    role: str = ""
    team: str | None = None


class SuggestedStreamTitle(BaseModel):
    """Single AI-generated stream title candidate."""

    provider: str = ""
    title: str


class StreamTitleStyleGuide(BaseModel):
    """Curated human-maintained style anchor for AI stream title generation."""

    voice_rules: str = ""
    example_titles: list[str] = Field(default_factory=list)
    avoid_phrases: list[str] = Field(default_factory=list)
    use_twitch_history: bool = False
    avoid_recent_ai_repeats: bool = True
    updated_at: str = Field(default_factory=utc_now_iso)


class StyleGuideRefinement(BaseModel):
    """Structured style guide update returned by the AI assistant."""

    voice_rules: str = ""
    example_titles: list[str] = Field(default_factory=list)
    avoid_phrases: list[str] = Field(default_factory=list)
    summary: str = ""


class PlaySession(BaseModel):
    """Represents a staged, running, paused, scoring, or completed game play session."""

    session_id: str
    user_id: str = "owner"
    game_id: str | None = None
    game_name: str
    bgg_id: int | None = None
    source_game_id: str
    image_url: str | None = None
    thumbnail_url: str | None = None
    highest_wins: bool = True
    no_points: bool = False
    location: str = "Home"
    board: str = ""
    comments: str = ""
    players: list[SessionPlayer] = Field(default_factory=list)
    status: SessionStatus = "STAGED"
    started_at: int | None = None
    paused_at: int | None = None
    paused_seconds: int = 0
    ended_at: int | None = None
    duration_min: int | None = None
    play_date: str | None = None
    completed_at: str | None = None
    bgstats_pushed_at: str | None = None
    discord_message_id: str | None = None
    discord_start_posted_at: str | None = None
    discord_end_posted_at: str | None = None
    suggested_stream_titles: list[SuggestedStreamTitle] = Field(default_factory=list)
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)


class ActiveSessionPointer(BaseModel):
    """Pointer mapping a user to their current active PlaySession."""

    user_id: str
    session_id: str
    updated_at: str = Field(default_factory=utc_now_iso)
