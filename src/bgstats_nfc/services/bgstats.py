"""BG Stats deep-link builders and BGG URL helpers."""

from __future__ import annotations

import json
from urllib.parse import quote, urlencode

from pydantic import BaseModel, Field


class BgStatsGame(BaseModel):
    """Game payload nested inside BG Stats createPlay JSON."""

    name: str
    sourceGameId: str
    bggId: int | None = None
    highestWins: bool = True
    noPoints: bool = False


class BgStatsPlayer(BaseModel):
    """Player score entry nested inside BG Stats createPlay JSON."""

    name: str
    sourcePlayerId: str
    startPlayer: bool = False
    winner: bool = False
    score: int | float | None = None
    rank: int | None = None
    role: str = ""
    team: str | None = None


class BgStatsPlayPayload(BaseModel):
    """Top-level payload for BG Stats `createPlay.html?data=...` deep links."""

    sourceName: str = "bgstats-nfc-control"
    sourcePlayId: str
    playDate: str
    durationMin: int | None = None
    comments: str = ""
    board: str = ""
    location: str = "Home"
    game: BgStatsGame
    players: list[BgStatsPlayer] = Field(default_factory=list)


def build_add_play_url(
    bgg_id: int | None = None,
    location: str | None = None,
    use_custom_scheme: bool = False,
) -> str:
    """Build a BG Stats `addPlay.html` deep link."""
    scheme = "bgstats" if use_custom_scheme else "https"
    base = f"{scheme}://app.bgstatsapp.com/addPlay.html"
    params: dict[str, str | int] = {}
    if bgg_id is not None:
        params["gameId"] = bgg_id
    if location:
        params["location"] = location
    if not params:
        return base
    return f"{base}?{urlencode(params)}"


def build_create_play_url(
    payload: BgStatsPlayPayload,
    use_custom_scheme: bool = False,
) -> str:
    """Build a BG Stats `createPlay.html?data=...` deep link with compact URL-encoded JSON."""
    scheme = "bgstats" if use_custom_scheme else "https"
    base = f"{scheme}://app.bgstatsapp.com/createPlay.html"
    raw = payload.model_dump(exclude_none=True)
    compact_json = json.dumps(raw, separators=(",", ":"), ensure_ascii=False)
    return f"{base}?data={quote(compact_json, safe='')}"


def build_bgg_game_url(bgg_id: int) -> str:
    """Return the canonical BoardGameGeek page URL for a game ID."""
    return f"https://boardgamegeek.com/boardgame/{bgg_id}"
