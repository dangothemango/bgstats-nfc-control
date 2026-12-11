"""Unit and integration tests for Phase 2 players, play sessions, timers, and scoring."""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlparse

import pytest

from bgstats_nfc.models import SessionPlayer
from bgstats_nfc.repo import NfcRepository
from bgstats_nfc.services.registration import RegistrationService
from bgstats_nfc.services.session_service import SessionService


class FakeClock:
    def __init__(self, initial: int = 1_765_000_000) -> None:
        self.now = initial

    def __call__(self) -> int:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += seconds


def test_player_crud_dedup_reactivate_and_sorting(repo: NfcRepository) -> None:
    svc = SessionService(repo)

    p_sam = svc.create_player("Sam")
    p_alex = svc.create_player("Alex", is_default=True)
    p_dan = svc.create_player("Dan", is_default=True)
    p_zoe = svc.create_player("Zoe")

    # Case-insensitive dedup returns existing active player
    assert svc.create_player("  dan ").player_id == p_dan.player_id

    # Archive and reactivate restores existing player
    svc.update_player(p_zoe.player_id, active=False)
    assert [p.player_id for p in repo.list_players()] == [
        p_alex.player_id,
        p_dan.player_id,
        p_sam.player_id,
    ]
    restored = svc.create_player("ZOE", is_default=False)
    assert restored.player_id == p_zoe.player_id
    assert restored.active is True

    # Bump play_count on Sam and Dan so sorting reflects defaults first, then frequency/recency
    repo.increment_player_play_stats(p_dan.player_id, "2026-12-10T20:00:00+00:00")
    repo.increment_player_play_stats(p_sam.player_id, "2026-12-10T20:00:00+00:00")
    repo.increment_player_play_stats(p_sam.player_id, "2026-12-10T21:00:00+00:00")

    ordered = [p.name for p in repo.list_players()]
    # Defaults first (Dan 1 play, Alex 0 plays), then non-defaults (Sam 2 plays, Zoe 0 plays)
    assert ordered == ["Dan", "Alex", "Sam", "Zoe"]


def test_duration_rounding_rules() -> None:
    assert SessionService.compute_duration_minutes(0) == 0
    assert SessionService.compute_duration_minutes(20) == 1
    assert SessionService.compute_duration_minutes(149) == 2
    assert SessionService.compute_duration_minutes(150) == 3


def test_session_timer_lifecycle_pause_resume_and_decimal_completion(repo: NfcRepository) -> None:
    clock = FakeClock(initial=1_765_000_000)
    reg = RegistrationService(repo)
    svc = SessionService(repo, clock=clock)

    game = reg.register_game_tag("game0001", name="Cascadia", bgg_id=295947)
    p_dan = svc.create_player("Dan", is_default=True)
    p_alex = svc.create_player("Alex", is_default=True)

    # Stage with default players (sorted alphabetically when play counts tie)
    session = svc.create_session_for_game("owner", game, location="Home", mode="stage")
    assert session.status == "STAGED"
    assert [p.name for p in session.players] == ["Alex", "Dan"]
    assert repo.get_active_session("owner").session_id == session.session_id  # type: ignore[union-attr]

    # Table Start -> RUNNING
    ev, started = svc.handle_table_start("owner")
    assert ev == "STARTED"
    assert started is not None and started.status == "RUNNING"
    assert started.started_at == 1_765_000_000

    # Idempotent Table Start while RUNNING does not overwrite started_at
    clock.advance(40)
    ev2, still_running = svc.handle_table_start("owner")
    assert ev2 == "ALREADY_RUNNING"
    assert still_running is not None and still_running.started_at == 1_765_000_000

    # Pause for 60 seconds (elapsed play so far: 40s)
    paused = svc.pause_session(session.session_id)
    assert paused.status == "PAUSED"
    clock.advance(60)
    assert svc.compute_elapsed_seconds(paused, clock()) == 40

    # Resume via Table Start for 110 more seconds (total active play: 40 + 110 = 150s -> 3 min)
    ev3, resumed = svc.handle_table_start("owner")
    assert ev3 == "RESUMED"
    assert resumed is not None and resumed.paused_seconds == 60
    clock.advance(110)

    # Stop via Table End -> SCORING
    ev4, stopped = svc.handle_table_end("owner")
    assert ev4 == "STOPPED"
    assert stopped is not None
    assert stopped.status == "SCORING"
    assert stopped.duration_min == 3

    # Resume from SCORING after 45s on scorecard -> adds 45s to paused_seconds
    clock.advance(45)
    resumed_from_score = svc.resume_session(session.session_id)
    assert resumed_from_score.status == "RUNNING"
    assert resumed_from_score.paused_seconds == 105
    clock.advance(60)  # +60s active -> 210s total = 4 min (210 + 30) // 60 = 4

    ev5, stopped_again = svc.handle_table_end("owner")
    assert ev5 == "STOPPED"
    assert stopped_again is not None and stopped_again.duration_min == 4

    # Idempotent Table End while SCORING
    ev6, already_scoring = svc.handle_table_end("owner")
    assert ev6 == "ALREADY_SCORING"
    assert already_scoring is not None

    # Complete with decimal scores -> persists without DynamoDB float errors & builds BG Stats URL
    entries = [
        SessionPlayer(
            player_id=p_dan.player_id,
            name="Dan",
            source_player_id=p_dan.source_player_id,
            start_player=True,
            score=47.5,
        ),
        SessionPlayer(
            player_id=p_alex.player_id,
            name="Alex",
            source_player_id=p_alex.source_player_id,
            score=38.0,
        ),
    ]
    completed = svc.complete_session(
        session.session_id,
        "owner",
        player_entries=entries,
        duration_min=4,
        location="Game Room",
        comments="Close tiebreaker",
    )
    assert completed.status == "COMPLETED"
    assert completed.players[0].score == 47.5
    assert completed.players[0].rank == 1
    assert completed.players[0].winner is True
    assert completed.players[1].rank == 2
    assert completed.players[1].winner is False

    # Reload from DynamoDB to confirm Decimal -> float/int round-trip
    reloaded = repo.get_session(session.session_id)
    assert reloaded is not None
    assert reloaded.players[0].score == 47.5
    assert reloaded.players[1].score == 38

    # Active session cleared and play counts incremented exactly once
    assert repo.get_active_session("owner") is None
    assert repo.get_game(game.game_id).play_count == 1  # type: ignore[union-attr]
    assert repo.get_player(p_dan.player_id).play_count == 1  # type: ignore[union-attr]
    assert repo.get_player(p_alex.player_id).play_count == 1  # type: ignore[union-attr]

    # Verify BG Stats createPlay URL schema
    universal_url, scheme_url = svc.build_bgstats_urls(completed)
    assert scheme_url.startswith("bgstats://app.bgstatsapp.com/createPlay.html?data=")
    parsed = urlparse(universal_url)
    payload = json.loads(parse_qs(parsed.query)["data"][0])
    assert payload["sourcePlayId"] == session.session_id
    assert payload["durationMin"] == 4
    assert payload["location"] == "Game Room"
    assert payload["game"]["bggId"] == 295947
    assert payload["game"]["sourceGameId"] == game.source_game_id
    assert payload["players"][0]["score"] == 47.5
    assert payload["players"][0]["winner"] is True
    assert payload["players"][0]["startPlayer"] is True
    assert payload["players"][1]["score"] == 38


def test_ranking_lowest_wins_ties_manual_winner_and_no_points(repo: NfcRepository) -> None:
    svc = SessionService(repo)
    g_low = RegistrationService(repo).create_game(name="Golf", highest_wins=False)
    s_low = svc.create_session_for_game("owner", g_low, player_ids=[], mode="scorecard")

    done_low = svc.complete_session(
        s_low.session_id,
        "owner",
        player_entries=[
            SessionPlayer(name="A", source_player_id="a", score=20),
            SessionPlayer(name="B", source_player_id="b", score=12),
            SessionPlayer(name="C", source_player_id="c", score=12),
            SessionPlayer(name="D", source_player_id="d", score=30),
        ],
    )
    assert [p.rank for p in done_low.players] == [3, 1, 1, 4]
    assert [p.winner for p in done_low.players] == [False, True, True, False]

    # Manual winner override stays respected
    g_high = RegistrationService(repo).create_game(name="Coop", highest_wins=True)
    s_override = svc.create_session_for_game("owner", g_high, player_ids=[], mode="scorecard")
    done_override = svc.complete_session(
        s_override.session_id,
        "owner",
        player_entries=[
            SessionPlayer(name="A", source_player_id="a", score=10, winner=True),
            SessionPlayer(name="B", source_player_id="b", score=25, winner=False),
        ],
    )
    assert [p.rank for p in done_override.players] == [2, 1]
    assert [p.winner for p in done_override.players] == [True, False]

    # No-points mode clears numeric scores & rank while keeping explicit winners
    g_np = RegistrationService(repo).create_game(name="Pandemic", no_points=True)
    s_np = svc.create_session_for_game("owner", g_np, player_ids=[], mode="scorecard")
    done_np = svc.complete_session(
        s_np.session_id,
        "owner",
        player_entries=[
            SessionPlayer(name="A", source_player_id="a", score=99, winner=True),
            SessionPlayer(name="B", source_player_id="b", score=50, winner=True),
        ],
    )
    assert all(p.score is None and p.rank is None for p in done_np.players)
    assert all(p.winner is True for p in done_np.players)


def test_adhoc_unowned_play_and_cancel_and_edge_cases(repo: NfcRepository) -> None:
    clock = FakeClock(initial=5_000)
    svc = SessionService(repo, clock=clock)

    assert svc.handle_table_start("owner") == ("NO_SESSION", None)
    assert svc.handle_table_end("owner") == ("NO_SESSION", None)

    # Ad-hoc play NOT saved to library leaves repo.list_games() empty
    s_unowned = svc.create_adhoc_session(
        "owner",
        game_name="Scout",
        bgg_id=291453,
        add_to_library=False,
        mode="stage",
    )
    assert s_unowned.game_id is None
    assert s_unowned.source_game_id == "bgg-291453"
    assert repo.list_games() == []

    # Table end on staged without start -> STOPPED_WITHOUT_START, duration 0
    ev, scoring = svc.handle_table_end("owner")
    assert ev == "STOPPED_WITHOUT_START"
    assert scoring is not None and scoring.duration_min == 0

    # Cancel clears active session
    cancelled = svc.cancel_session(s_unowned.session_id, "owner")
    assert cancelled.status == "CANCELLED"
    assert repo.get_active_session("owner") is None

    # Ad-hoc play WITH add_to_library=True creates tagless game and bumps play_count
    s_saved = svc.create_adhoc_session(
        "owner",
        game_name="Heat",
        bgg_id=366013,
        add_to_library=True,
        mode="scorecard",
    )
    assert s_saved.game_id is not None
    games = repo.list_games()
    assert len(games) == 1
    assert games[0].tag_id is None
    svc.complete_session(
        s_saved.session_id,
        "owner",
        player_entries=[SessionPlayer(name="Dan", source_player_id="p1", score=40)],
        duration_min=55,
    )
    assert repo.get_game(s_saved.game_id).play_count == 1  # type: ignore[union-attr]

    with pytest.raises(ValueError, match="negative"):
        svc.complete_session(
            svc.create_adhoc_session("owner", game_name="Test", mode="scorecard").session_id,
            "owner",
            player_entries=[],
            duration_min=-5,
        )
