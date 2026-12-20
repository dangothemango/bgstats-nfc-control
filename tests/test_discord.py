"""Tests for Twitch live-stream checks, Discord bot notifications, and session hooks."""

from __future__ import annotations

from unittest.mock import MagicMock

import requests
from fastapi.testclient import TestClient

from bgstats_nfc.config import SecretResolver, Settings
from bgstats_nfc.models import PlaySession, SessionPlayer
from bgstats_nfc.repo import NfcRepository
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
    http.post.assert_not_called()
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
    assert http.post.call_count == 1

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
