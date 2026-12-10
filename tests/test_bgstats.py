"""Tests for BG Stats deep-link builders and BGG links."""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlparse

from bgstats_nfc.services.bgstats import (
    BgStatsGame,
    BgStatsPlayer,
    BgStatsPlayPayload,
    build_add_play_url,
    build_bgg_game_url,
    build_create_play_url,
)


def test_build_add_play_url() -> None:
    url = build_add_play_url(bgg_id=36218, location="Home")
    assert url == "https://app.bgstatsapp.com/addPlay.html?gameId=36218&location=Home"

    scheme_url = build_add_play_url(bgg_id=295947, location="Game Room", use_custom_scheme=True)
    assert (
        scheme_url == "bgstats://app.bgstatsapp.com/addPlay.html?gameId=295947&location=Game+Room"
    )

    bare_url = build_add_play_url()
    assert bare_url == "https://app.bgstatsapp.com/addPlay.html"


def test_build_create_play_url_round_trip() -> None:
    payload = BgStatsPlayPayload(
        sourcePlayId="play-001",
        playDate="2026-12-10 19:30:00",
        durationMin=45,
        comments="Great match",
        location="Home",
        game=BgStatsGame(
            name="Cascadia",
            sourceGameId="game-uuid-1",
            bggId=295947,
            highestWins=True,
            noPoints=False,
        ),
        players=[
            BgStatsPlayer(
                name="Dan",
                sourcePlayerId="player-1",
                startPlayer=True,
                winner=True,
                score=98,
                rank=1,
            ),
            BgStatsPlayer(
                name="Alex",
                sourcePlayerId="player-2",
                startPlayer=False,
                winner=False,
                score=89,
                rank=2,
            ),
        ],
    )

    url = build_create_play_url(payload)
    parsed = urlparse(url)
    assert parsed.scheme == "https"
    assert parsed.netloc == "app.bgstatsapp.com"
    assert parsed.path == "/createPlay.html"

    query = parse_qs(parsed.query)
    decoded = json.loads(query["data"][0])
    assert decoded["sourceName"] == "bgstats-nfc-control"
    assert decoded["durationMin"] == 45
    assert decoded["game"]["bggId"] == 295947
    assert decoded["players"][0]["name"] == "Dan"
    assert decoded["players"][0]["score"] == 98

    scheme_url = build_create_play_url(payload, use_custom_scheme=True)
    assert scheme_url.startswith("bgstats://app.bgstatsapp.com/createPlay.html?data=")


def test_build_bgg_game_url() -> None:
    assert build_bgg_game_url(295947) == "https://boardgamegeek.com/boardgame/295947"
