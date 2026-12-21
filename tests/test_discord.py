"""Tests for Twitch live-stream checks, Discord bot notifications, and session hooks."""

from __future__ import annotations

from unittest.mock import MagicMock

import requests
from fastapi.testclient import TestClient

from bgstats_nfc.config import SecretResolver, Settings
from bgstats_nfc.handlers.title_worker_handler import handler as title_worker_handler
from bgstats_nfc.models import PlaySession, SessionPlayer, SuggestedStreamTitle
from bgstats_nfc.repo import NfcRepository
from bgstats_nfc.services.ai_titles import StreamTitleGenerator, TitleTaskDispatcher
from bgstats_nfc.services.bgg import BggClient, BggGameArtwork
from bgstats_nfc.services.discord import (
    _COLOR_PLAY_END,
    _COLOR_PLAY_LIVE,
    _COLOR_PLAY_START,
    DISCORD_API_BASE,
    DiscordNotifier,
)
from bgstats_nfc.services.session_service import SessionService
from bgstats_nfc.services.sheets_sync import SheetsSyncService
from bgstats_nfc.services.twitch import (
    TwitchClient,
    TwitchStreamInfo,
    normalize_twitch_channel,
)
from bgstats_nfc.web.app import create_app


def _mock_response(status_code: int, json_body: object | None = None) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    if json_body is None:
        resp.json.side_effect = ValueError("No JSON")
    else:
        resp.json.return_value = json_body
    return resp


def test_normalize_twitch_channel() -> None:
    assert normalize_twitch_channel(None) is None
    assert normalize_twitch_channel("   ") is None
    assert normalize_twitch_channel("TabletopLive") == "tabletoplive"
    assert normalize_twitch_channel("@Tabletop_Live") == "tabletop_live"
    assert normalize_twitch_channel("https://www.twitch.tv/TabletopLive/") == "tabletoplive"
    assert normalize_twitch_channel("twitch.tv/tabletoplive/videos") == "tabletoplive"
    assert normalize_twitch_channel("https://example.com/tabletoplive") is None
    assert normalize_twitch_channel("a") is None


def test_twitch_client_unconfigured_makes_no_http_calls() -> None:
    http = MagicMock(spec=requests.Session)
    client = TwitchClient(
        channel_provider=lambda: None,
        client_id_provider=lambda: "cid",
        client_secret_provider=lambda: "csecret",
        session=http,
    )
    assert client.get_live_stream() is None
    http.get.assert_not_called()


def test_twitch_client_token_cache_live_offline_and_401_retry() -> None:
    now = 100.0
    http = MagicMock(spec=requests.Session)
    http.post.side_effect = [
        _mock_response(200, {"access_token": "tok-1", "expires_in": 3600}),
        _mock_response(200, {"access_token": "tok-2", "expires_in": 3600}),
    ]
    http.get.side_effect = [
        _mock_response(
            200,
            {
                "data": [
                    {
                        "type": "live",
                        "user_login": "boardgamecrew",
                        "title": "Friday Game Night!",
                        "game_name": "Board Games",
                        "viewer_count": 42,
                    }
                ]
            },
        ),
        _mock_response(200, {"data": []}),
        _mock_response(401, {"error": "Unauthorized"}),
        _mock_response(
            200,
            {
                "data": [
                    {
                        "type": "live",
                        "user_login": "boardgamecrew",
                        "title": "Back Online",
                    }
                ]
            },
        ),
    ]

    client = TwitchClient(
        channel_provider=lambda: "https://twitch.tv/BoardGameCrew",
        client_id_provider=lambda: "cid-1",
        client_secret_provider=lambda: "secret-1",
        session=http,
        clock=lambda: now,
    )

    live = client.get_live_stream()
    assert live == TwitchStreamInfo(
        channel="boardgamecrew",
        url="https://twitch.tv/boardgamecrew",
        title="Friday Game Night!",
        game_name="Board Games",
        viewer_count=42,
    )
    # Offline uses cached token (no second POST)
    assert client.get_live_stream() is None

    # 401 clears cached token, fetches tok-2 once, and retries GET
    live_after_refresh = client.get_live_stream()
    assert live_after_refresh is not None
    assert live_after_refresh.title == "Back Online"
    assert http.post.call_count == 2
    assert http.get.call_count == 4


def test_twitch_client_handles_errors_gracefully() -> None:
    http = MagicMock(spec=requests.Session)
    http.post.return_value = _mock_response(200, {"access_token": "tok-1", "expires_in": 3600})
    http.get.side_effect = requests.ConnectionError("boom")

    client = TwitchClient(
        channel_provider=lambda: "mychannel",
        client_id_provider=lambda: "cid",
        client_secret_provider=lambda: "csecret",
        session=http,
    )
    assert client.get_live_stream() is None


def test_twitch_client_get_recent_stream_titles() -> None:
    http = MagicMock(spec=requests.Session)
    # Unconfigured returns [] with no HTTP calls
    unconf = TwitchClient(
        channel_provider=lambda: None,
        client_id_provider=lambda: "cid",
        client_secret_provider=lambda: "csecret",
        session=http,
    )
    assert unconf.get_recent_stream_titles() == []
    http.post.assert_not_called()
    http.get.assert_not_called()

    # Configured: fetches token, user ID, archives (< 5 triggers fallback), dedupes, caches
    http.post.return_value = _mock_response(200, {"access_token": "tok-1", "expires_in": 3600})
    http.get.side_effect = [
        _mock_response(200, {"data": [{"id": "4242"}]}),
        _mock_response(
            200,
            {
                "data": [
                    {"title": "Friday Cascadia | !bgg"},
                    {"title": "friday cascadia | !bgg"},
                    {"title": "   "},
                ]
            },
        ),
        _mock_response(
            200,
            {
                "data": [
                    {"title": "Friday Cascadia | !bgg"},
                    {"title": "Root Highlight | !bgg"},
                    {"title": "Wingspan Night"},
                ]
            },
        ),
    ]

    client = TwitchClient(
        channel_provider=lambda: "BoardGameCrew",
        client_id_provider=lambda: "cid",
        client_secret_provider=lambda: "csecret",
        session=http,
        clock=lambda: 100.0,
    )
    titles = client.get_recent_stream_titles(limit=5)
    assert titles == [
        "Friday Cascadia | !bgg",
        "Root Highlight | !bgg",
        "Wingspan Night",
    ]
    assert http.get.call_count == 3
    # Cached on second call
    assert client.get_recent_stream_titles(limit=2) == [
        "Friday Cascadia | !bgg",
        "Root Highlight | !bgg",
    ]
    assert http.get.call_count == 3

    # Error resilience when video fetch fails
    http.get.side_effect = requests.ConnectionError("offline")
    fresh = TwitchClient(
        channel_provider=lambda: "OtherChannel",
        client_id_provider=lambda: "cid",
        client_secret_provider=lambda: "csecret",
        session=http,
    )
    assert fresh.get_recent_stream_titles() == []


def test_discord_embeds_show_suggested_stream_titles_field() -> None:
    notifier = DiscordNotifier(
        bot_token_provider=lambda: "tok",
        channel_id_provider=lambda: "chan",
    )
    # Single suggestion uses singular field name without provider prefix
    single_session = PlaySession(
        session_id="s-one",
        game_name="Cascadia",
        source_game_id="src-1",
        suggested_stream_titles=[
            SuggestedStreamTitle(title="Cozy Tiles Night"),
        ],
    )
    start_single = notifier.build_play_started_payload(single_session)["embeds"][0]
    assert start_single["title"] == "Cascadia"
    single_fields = {f["name"]: f["value"] for f in start_single["fields"]}
    assert single_fields["Suggested Stream Title"] == "Cozy Tiles Night"

    # Multiple suggestions use plural bullet list without provider prefixes
    multi_session = PlaySession(
        session_id="s-multi",
        game_name="Cascadia",
        source_game_id="src-2",
        suggested_stream_titles=[
            SuggestedStreamTitle(title="First Title"),
            SuggestedStreamTitle(title="Second Title"),
        ],
    )
    start_multi = notifier.build_play_started_payload(multi_session)["embeds"][0]
    assert start_multi["title"] == "Cascadia"
    start_fields = {f["name"]: f["value"] for f in start_multi["fields"]}
    assert start_fields["Suggested Stream Titles"] == "- First Title\n- Second Title"
    end_multi = notifier.build_play_ended_payload(multi_session)["embeds"][0]
    assert end_multi["title"] == "Cascadia"
    end_fields = {f["name"]: f["value"] for f in end_multi["fields"]}
    assert end_fields["Suggested Stream Titles"] == start_fields["Suggested Stream Titles"]


def test_session_service_runs_title_generator_only_when_discord_configured(
    repo: NfcRepository,
) -> None:
    notifier = MagicMock(spec=DiscordNotifier)
    notifier.is_configured.return_value = True
    notifier.notify_play_started.return_value = "msg-ai-1"
    notifier.update_play_message.return_value = "msg-ai-1"
    title_gen = MagicMock(spec=StreamTitleGenerator)
    title_gen.generate_titles.return_value = [
        SuggestedStreamTitle(title="First Night"),
        SuggestedStreamTitle(title="Second Night"),
    ]

    # Inline fallback (no dispatcher): posts Discord first, then populates titles & edits message
    svc = SessionService(repo, notifier=notifier, title_generator=title_gen)
    started = svc.create_adhoc_session("owner", game_name="Cascadia", mode="start")
    assert len(started.suggested_stream_titles) == 2
    assert title_gen.generate_titles.call_count == 1
    assert notifier.notify_play_started.call_args.args[0].suggested_stream_titles == []
    notifier.update_play_message.assert_called_once()
    assert len(notifier.update_play_message.call_args.args[0].suggested_stream_titles) == 2

    # Pause + Resume does NOT re-run title generator
    svc.pause_session(started.session_id)
    svc.handle_table_start("owner")
    assert title_gen.generate_titles.call_count == 1

    # With dispatcher: posts immediately and dispatches background task without blocking
    notifier.reset_mock()
    title_gen.reset_mock()
    dispatcher = MagicMock(spec=TitleTaskDispatcher)
    svc_async = SessionService(
        repo,
        notifier=notifier,
        title_generator=title_gen,
        title_dispatcher=dispatcher,
    )
    async_started = svc_async.create_adhoc_session("owner", game_name="Wingspan", mode="start")
    assert async_started.suggested_stream_titles == []
    notifier.notify_play_started.assert_called_once()
    title_gen.generate_titles.assert_not_called()
    dispatcher.dispatch.assert_called_once_with(async_started.session_id)

    # Worker handler populates titles atomically & edits Discord (preserves concurrent changes)
    repo.put_session(async_started.model_copy(update={"status": "COMPLETED", "duration_min": 42}))
    worker_result = title_worker_handler(
        {"session_id": async_started.session_id},
        None,
        session_service=svc_async,
    )
    assert worker_result == {"updated": True, "session_id": async_started.session_id, "count": 2}
    reloaded = repo.get_session(async_started.session_id)
    assert reloaded is not None
    assert reloaded.status == "COMPLETED"
    assert reloaded.duration_min == 42
    assert len(reloaded.suggested_stream_titles) == 2
    notifier.update_play_message.assert_called_once()
    assert title_worker_handler({}, None, session_service=svc_async) == {
        "updated": False,
        "reason": "missing_session_id",
    }

    # Unconfigured Discord skips title generator and dispatcher completely
    notifier.is_configured.return_value = False
    notifier.reset_mock()
    title_gen.reset_mock()
    dispatcher.reset_mock()
    svc_async.create_adhoc_session("owner", game_name="Azul", mode="start")
    title_gen.generate_titles.assert_not_called()
    dispatcher.dispatch.assert_not_called()
    notifier.notify_play_started.assert_not_called()

    # Title generator exception never breaks Discord notification
    notifier.is_configured.return_value = True
    notifier.notify_play_started.return_value = "msg-ai-2"
    title_gen.generate_titles.side_effect = RuntimeError("ai down")
    resilient = svc.create_adhoc_session("owner", game_name="Scout", mode="start")
    assert resilient.discord_message_id == "msg-ai-2"
    assert resilient.suggested_stream_titles == []


def test_discord_update_play_message() -> None:
    http = MagicMock(spec=requests.Session)
    http.patch.return_value = _mock_response(200, {"id": "msg-edit-1"})
    twitch = MagicMock(spec=TwitchClient)
    twitch.get_live_stream.return_value = TwitchStreamInfo(
        channel="tabletoplive",
        url="https://twitch.tv/tabletoplive",
        title="Live stream!",
    )
    notifier = DiscordNotifier(
        bot_token_provider=lambda: "bot-tok",
        channel_id_provider=lambda: "chan-1",
        twitch_client=twitch,
        session=http,
    )
    # Missing message ID is a noop
    assert (
        notifier.update_play_message(
            PlaySession(session_id="s0", game_name="Azul", source_game_id="src-0")
        )
        is None
    )
    http.patch.assert_not_called()

    # RUNNING session edits with NOW PLAYING + Twitch live banner + Suggested Stream Titles
    running = PlaySession(
        session_id="s1",
        game_name="Cascadia",
        source_game_id="src-1",
        status="RUNNING",
        discord_message_id="msg-edit-1",
        suggested_stream_titles=[
            SuggestedStreamTitle(title="Cozy Tiles | !bgg"),
        ],
    )
    assert notifier.update_play_message(running) == "msg-edit-1"
    start_embed = http.patch.call_args.kwargs["json"]["embeds"][0]
    assert start_embed["author"]["name"] == "🔴 LIVE · NOW PLAYING"
    fields = {f["name"]: f["value"] for f in start_embed["fields"]}
    assert fields["Suggested Stream Title"] == "Cozy Tiles | !bgg"

    # COMPLETED session edits with FINAL RESULTS + Suggested Stream Titles
    completed = running.model_copy(update={"status": "COMPLETED", "duration_min": 50})
    assert notifier.update_play_message(completed) == "msg-edit-1"
    end_embed = http.patch.call_args.kwargs["json"]["embeds"][0]
    assert end_embed["author"]["name"] == "🏆 FINAL RESULTS"
    end_fields = {f["name"]: f["value"] for f in end_embed["fields"]}
    assert end_fields["Suggested Stream Title"] == "Cozy Tiles | !bgg"


def test_populate_suggested_titles_updates_game_recent_titles(repo: NfcRepository) -> None:
    from bgstats_nfc.models import GameRecord

    game = repo.put_game(
        GameRecord(
            game_id="gm-track-1",
            name="Cascadia",
            source_game_id="src-track-1",
            recent_stream_titles=["Previous Night"],
        )
    )
    notifier = MagicMock(spec=DiscordNotifier)
    notifier.is_configured.return_value = True
    notifier.notify_play_started.return_value = "msg-gm-1"
    notifier.update_play_message.return_value = "msg-gm-1"
    title_gen = MagicMock(spec=StreamTitleGenerator)
    title_gen.generate_titles.return_value = [
        SuggestedStreamTitle(title="First Fresh"),
        SuggestedStreamTitle(title="Second Fresh"),
    ]

    svc = SessionService(repo, notifier=notifier, title_generator=title_gen)
    svc.create_session_for_game("owner", game, mode="start")

    reloaded = repo.get_game(game.game_id)
    assert reloaded is not None
    assert reloaded.recent_stream_titles == [
        "First Fresh",
        "Second Fresh",
        "Previous Night",
    ]


def test_discord_notifier_unconfigured_is_noop() -> None:
    http = MagicMock(spec=requests.Session)
    twitch = MagicMock(spec=TwitchClient)
    notifier = DiscordNotifier(
        bot_token_provider=lambda: None,
        channel_id_provider=lambda: "1234567890",
        twitch_client=twitch,
        session=http,
    )
    session = PlaySession(
        session_id="s1",
        game_name="Cascadia",
        bgg_id=295947,
        source_game_id="src-1",
    )
    assert notifier.notify_play_started(session) is None
    assert notifier.notify_play_ended(session) is None
    twitch.get_live_stream.assert_not_called()
    http.post.assert_not_called()
    http.patch.assert_not_called()


def test_discord_bot_posts_start_and_edits_end_in_place() -> None:
    http = MagicMock(spec=requests.Session)
    http.post.return_value = _mock_response(200, {"id": "msg-1001"})
    http.patch.return_value = _mock_response(200, {"id": "msg-1001"})
    twitch = MagicMock(spec=TwitchClient)
    twitch.get_live_stream.return_value = TwitchStreamInfo(
        channel="tabletoplive",
        url="https://twitch.tv/tabletoplive",
        title="Playing Cascadia live!",
    )

    bgg_mock = MagicMock(spec=BggClient)
    bgg_mock.get_game_artwork.return_value = BggGameArtwork(
        bgg_id=295947,
        image_url="https://cf.geekdo-images.com/cover.jpg",
        thumbnail_url="https://cf.geekdo-images.com/thumb-fallback.jpg",
    )

    notifier = DiscordNotifier(
        bot_token_provider=lambda: "secret-bot-token",
        channel_id_provider=lambda: "987654321",
        twitch_client=twitch,
        bgg_client=bgg_mock,
        session=http,
    )
    session = PlaySession(
        session_id="s1",
        game_name="Cascadia",
        bgg_id=295947,
        source_game_id="src-1",
        location="Game Room",
        board="Base",
        started_at=1_700_000_000,
        duration_min=45,
        players=[
            SessionPlayer(name="Bob", source_player_id="p2", score=72.5, rank=2),
            SessionPlayer(name="Dan", source_player_id="p1", score=88.0, rank=1, winner=True),
            SessionPlayer(name="Sue", source_player_id="p3", score=61.0, rank=3),
            SessionPlayer(name="Lee", source_player_id="p4", score=50.0, rank=4),
        ],
    )

    # Start posts via bot endpoint, fetches BGG thumbnail fallback, and includes link buttons
    msg_id = notifier.notify_play_started(session)
    assert msg_id == "msg-1001"
    bgg_mock.get_game_artwork.assert_called_once_with(295947)
    post_call = http.post.call_args_list[0]
    assert post_call.args[0] == f"{DISCORD_API_BASE}/channels/987654321/messages"
    assert post_call.kwargs["headers"]["Authorization"] == "Bot secret-bot-token"
    start_payload = post_call.kwargs["json"]
    assert "username" not in start_payload
    start_embed = start_payload["embeds"][0]
    assert start_embed["author"]["name"] == "🔴 LIVE · NOW PLAYING"
    assert start_embed["title"] == "Cascadia"
    assert start_embed["color"] == _COLOR_PLAY_LIVE
    assert start_embed["url"] == "https://boardgamegeek.com/boardgame/295947"
    assert start_embed["thumbnail"] == {"url": "https://cf.geekdo-images.com/thumb-fallback.jpg"}
    assert "https://twitch.tv/tabletoplive" in start_embed["description"]
    assert "Playing Cascadia live!" in start_embed["description"]
    assert "Started <t:1700000000:R>" in start_embed["description"]
    start_fields = {f["name"]: f["value"] for f in start_embed["fields"]}
    assert "Bob • Dan • Sue • Lee" in start_fields["👥 Players (4)"]
    assert start_embed["footer"] == {"text": "📍 Game Room • 🗺️ Base"}
    assert "timestamp" in start_embed
    start_buttons = start_payload["components"][0]["components"]
    assert [b["label"] for b in start_buttons] == ["Watch Live on Twitch", "BoardGameGeek"]
    assert start_buttons[0]["url"] == "https://twitch.tv/tabletoplive"
    assert start_buttons[1]["url"] == "https://boardgamegeek.com/boardgame/295947"

    # Offline Twitch uses cyan accent, no live banner, and omits Twitch button
    offline_session = PlaySession(
        session_id="s2",
        game_name="House Game",
        source_game_id="src-2",
    )
    offline_payload = notifier.build_play_started_payload(offline_session, live_stream=None)
    offline_embed = offline_payload["embeds"][0]
    assert offline_embed["author"]["name"] == "🎲 NOW PLAYING"
    assert offline_embed["color"] == _COLOR_PLAY_START
    assert "description" not in offline_embed
    offline_fields = {f["name"]: f["value"] for f in offline_embed["fields"]}
    assert offline_fields["👥 Players"] == "Solo / Unspecified"
    assert "url" not in offline_embed
    assert offline_payload["components"] == []

    # End edits the existing message in place with medals, Game Length, and clears Twitch button
    ended_session = session.model_copy(
        update={
            "discord_message_id": msg_id,
            "thumbnail_url": "https://cf.geekdo-images.com/thumb.jpg",
        }
    )
    edited_id = notifier.notify_play_ended(ended_session)
    assert edited_id == "msg-1001"
    assert http.post.call_count == 1
    patch_call = http.patch.call_args_list[0]
    assert patch_call.args[0] == f"{DISCORD_API_BASE}/channels/987654321/messages/msg-1001"
    assert patch_call.kwargs["headers"]["Authorization"] == "Bot secret-bot-token"
    end_payload = patch_call.kwargs["json"]
    assert "username" not in end_payload
    end_embed = end_payload["embeds"][0]
    assert end_embed["author"]["name"] == "🏆 FINAL RESULTS"
    assert end_embed["title"] == "Cascadia"
    assert end_embed["color"] == _COLOR_PLAY_END
    assert end_embed["url"] == "https://boardgamegeek.com/boardgame/295947"
    assert end_embed["thumbnail"] == {"url": "https://cf.geekdo-images.com/thumb.jpg"}
    assert "👑 **Winner:** Dan" in end_embed["description"]
    end_fields = {f["name"]: f["value"] for f in end_embed["fields"]}
    lines = end_fields["📊 Final Scores"].splitlines()
    assert lines == [
        "🥇 **Dan** — `88`",
        "🥈 **Bob** — `72.5`",
        "🥉 **Sue** — `61`",
        "`#4` **Lee** — `50`",
    ]
    assert end_fields["⏱️ Game Length"] == "45 min"
    end_buttons = end_payload["components"][0]["components"]
    assert [b["label"] for b in end_buttons] == ["BoardGameGeek"]

    # Win/loss no_points game
    coop_session = PlaySession(
        session_id="s3",
        game_name="Pandemic",
        source_game_id="src-3",
        no_points=True,
        players=[SessionPlayer(name="Dan", source_player_id="p1", winner=True)],
    )
    coop_embed = notifier.build_play_ended_payload(coop_session)["embeds"][0]
    coop_fields = {f["name"]: f["value"] for f in coop_embed["fields"]}
    assert coop_fields["📊 Final Scores"] == "🏆 **Dan** — Winner"


def test_discord_bot_end_fallbacks_and_errors() -> None:
    # 404 on PATCH (deleted start message) falls back to POSTing a new message
    http = MagicMock(spec=requests.Session)
    http.patch.return_value = _mock_response(404, {"message": "Unknown Message"})
    http.post.return_value = _mock_response(200, {"id": "msg-new"})
    notifier = DiscordNotifier(
        bot_token_provider=lambda: "bot-tok",
        channel_id_provider=lambda: "chan-1",
        session=http,
    )
    session = PlaySession(
        session_id="s1",
        game_name="Azul",
        source_game_id="src-1",
        discord_message_id="msg-deleted",
    )
    assert notifier.notify_play_ended(session) == "msg-new"
    assert http.patch.call_count == 1
    assert http.post.call_count == 1

    # No discord_message_id on end posts directly via POST
    http.reset_mock()
    http.post.return_value = _mock_response(200, {"id": "msg-direct"})
    session_no_msg = PlaySession(session_id="s2", game_name="Scout", source_game_id="src-2")
    assert notifier.notify_play_ended(session_no_msg) == "msg-direct"
    http.patch.assert_not_called()
    assert http.post.call_count == 1

    # Non-404 error on PATCH returns None without posting a duplicate
    http.reset_mock()
    http.patch.return_value = _mock_response(500, {"message": "server error"})
    assert notifier.notify_play_ended(session) is None
    http.post.assert_not_called()


def test_discord_bot_delete_play_message(repo: NfcRepository) -> None:
    http = MagicMock(spec=requests.Session)
    http.delete.side_effect = [
        _mock_response(204, None),
        _mock_response(404, {"message": "Unknown Message"}),
        _mock_response(500, {"message": "error"}),
    ]
    notifier = DiscordNotifier(
        bot_token_provider=lambda: "bot-tok",
        channel_id_provider=lambda: "chan-1",
        session=http,
    )
    session = PlaySession(
        session_id="s-del",
        game_name="Cascadia",
        source_game_id="src-del",
        discord_message_id="msg-del-1",
    )
    assert notifier.delete_play_message(session) is True
    assert (
        http.delete.call_args_list[0].args[0]
        == f"{DISCORD_API_BASE}/channels/chan-1/messages/msg-del-1"
    )
    assert notifier.delete_play_message(session) is True
    assert notifier.delete_play_message(session) is False
    assert (
        notifier.delete_play_message(session.model_copy(update={"discord_message_id": None}))
        is False
    )

    # SessionService.delete_session invokes notifier.delete_play_message best-effort
    mock_notifier = MagicMock(spec=DiscordNotifier)
    mock_notifier.notify_play_ended.return_value = "msg-del-2"
    mock_notifier.delete_play_message.side_effect = RuntimeError("discord unavailable")
    svc = SessionService(repo, notifier=mock_notifier)
    s = svc.create_adhoc_session("owner", game_name="Azul", mode="scorecard")
    done = svc.complete_session(s.session_id, "owner", player_entries=[], duration_min=20)
    assert done.discord_message_id == "msg-del-2"
    deleted = svc.delete_session(done.session_id, "owner")
    assert deleted is not None
    assert repo.get_session(done.session_id) is None
    mock_notifier.delete_play_message.assert_called_once()


def test_session_service_discord_lifecycle_and_idempotency(repo: NfcRepository) -> None:
    now = 1_700_000_000
    notifier = MagicMock(spec=DiscordNotifier)
    notifier.notify_play_started.return_value = "msg-42"
    notifier.notify_play_ended.return_value = "msg-42"

    svc = SessionService(repo, clock=lambda: now, notifier=notifier)
    p1 = svc.create_player("Dan", is_default=True)
    p2 = svc.create_player("Alex")

    # Stage does NOT post
    staged = svc.create_adhoc_session(
        "owner",
        game_name="Root",
        bgg_id=237182,
        player_ids=[p1.player_id, p2.player_id],
        mode="stage",
    )
    notifier.notify_play_started.assert_not_called()

    # Table Start posts play started once and stores discord_message_id
    event, started = svc.handle_table_start("owner")
    assert event == "STARTED"
    assert started is not None
    assert started.discord_message_id == "msg-42"
    assert started.discord_start_posted_at is not None
    assert notifier.notify_play_started.call_count == 1

    # Pause + Resume does NOT double-post
    svc.pause_session(staged.session_id)
    event2, resumed = svc.handle_table_start("owner")
    assert event2 == "RESUMED"
    assert resumed is not None and resumed.discord_message_id == "msg-42"
    assert notifier.notify_play_started.call_count == 1

    # Complete passes the session WITH discord_message_id so bot edits it in place
    completed = svc.complete_session(
        staged.session_id,
        "owner",
        player_entries=[
            SessionPlayer(
                player_id=p1.player_id,
                name=p1.name,
                source_player_id=p1.source_player_id,
                score=30,
            ),
            SessionPlayer(
                player_id=p2.player_id,
                name=p2.name,
                source_player_id=p2.source_player_id,
                score=24,
            ),
        ],
        duration_min=55,
    )
    assert completed.discord_message_id == "msg-42"
    assert completed.discord_end_posted_at is not None
    assert notifier.notify_play_ended.call_count == 1
    end_arg = notifier.notify_play_ended.call_args.args[0]
    assert end_arg.discord_message_id == "msg-42"

    # Re-saving completed session does NOT double-post/edit
    svc.complete_session(
        staged.session_id,
        "owner",
        player_entries=completed.players,
        duration_min=55,
    )
    assert notifier.notify_play_ended.call_count == 1

    # Direct-to-scorecard posts ONLY play ended (never play started)
    notifier.reset_mock()
    notifier.notify_play_ended.return_value = "msg-99"
    direct = svc.create_adhoc_session(
        "owner",
        game_name="Scout",
        player_ids=[p1.player_id],
        mode="scorecard",
    )
    notifier.notify_play_started.assert_not_called()
    done_direct = svc.complete_session(
        direct.session_id,
        "owner",
        player_entries=direct.players,
        duration_min=15,
    )
    notifier.notify_play_started.assert_not_called()
    assert notifier.notify_play_ended.call_count == 1
    assert done_direct.discord_message_id == "msg-99"

    # Notifier exception never breaks session start
    notifier.reset_mock()
    notifier.notify_play_started.side_effect = RuntimeError("discord down")
    resilient = svc.create_adhoc_session("owner", game_name="Azul", mode="start")
    assert resilient.status == "RUNNING"
    assert resilient.discord_start_posted_at is None
    assert resilient.discord_message_id is None


def test_web_app_wires_discord_notifier_and_config_ssm(repo: NfcRepository) -> None:
    mock_ssm = MagicMock()
    mock_ssm.get_parameter.side_effect = [
        {"Parameter": {"Value": "secret-bot-tok"}},
        {"Parameter": {"Value": "123456789012345678"}},
        {"Parameter": {"Value": "mychannel"}},
        {"Parameter": {"Value": "tw-cid"}},
        {"Parameter": {"Value": "tw-secret"}},
    ]
    resolver = SecretResolver(ssm_client=mock_ssm)
    cfg = Settings(
        table_name="unused",
        owner_api_token="test-token",
        ssm_prefix="/bgstats-nfc",
        cookie_secure=False,
    )
    assert cfg.get_discord_bot_token(resolver) == "secret-bot-tok"
    assert cfg.get_discord_channel_id(resolver) == "123456789012345678"
    assert cfg.get_twitch_channel(resolver) == "mychannel"
    assert cfg.get_twitch_client_id(resolver) == "tw-cid"
    assert cfg.get_twitch_client_secret(resolver) == "tw-secret"

    notifier = MagicMock(spec=DiscordNotifier)
    notifier.notify_play_started.return_value = "msg-web-1"
    notifier.notify_play_ended.return_value = "msg-web-1"

    mock_bgg = MagicMock()
    mock_bgg.get_game_artwork.return_value = None

    app = create_app(
        settings=cfg,
        repo=repo,
        sheets_sync=SheetsSyncService(repo=repo),
        secret_resolver=resolver,
        bgg_client=mock_bgg,
        discord_notifier=notifier,
    )
    client = TestClient(app)
    assert client.get("/auth/setup?token=test-token").status_code == 200

    r_start = client.post(
        "/plays/new",
        data={
            "source_mode": "adhoc",
            "name": "Harmonies",
            "bgg_id": "414317",
            "inline_player_name": "Dan",
            "action": "start",
        },
        follow_redirects=False,
    )
    assert r_start.status_code == 303
    assert notifier.notify_play_started.call_count == 1
    sid = r_start.headers["location"].split("/")[-1]
    assert repo.get_session(sid).discord_message_id == "msg-web-1"  # type: ignore[union-attr]

    r_end = client.post(
        f"/sessions/{sid}/complete",
        data={
            "duration_min": "35",
            "player_name": ["Dan"],
            "score": ["112"],
        },
        follow_redirects=False,
    )
    assert r_end.status_code == 303
    assert notifier.notify_play_ended.call_count == 1
    assert notifier.notify_play_ended.call_args.args[0].discord_message_id == "msg-web-1"
