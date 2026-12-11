"""Tests for DynamoDB Stream filtering and Google Sheets one-way mirror sync."""

from __future__ import annotations

from unittest.mock import MagicMock

import gspread

from bgstats_nfc.handlers.stream_handler import handler as stream_handler
from bgstats_nfc.models import SessionPlayer
from bgstats_nfc.repo import NfcRepository
from bgstats_nfc.services.registration import RegistrationService
from bgstats_nfc.services.session_service import SessionService
from bgstats_nfc.services.sheets_sync import (
    GAMES_HEADERS,
    PLAYS_HEADERS,
    SHELVES_HEADERS,
    SheetsSyncService,
)


def test_should_sync_stream_records_filtering() -> None:
    state_only_event = [
        {"dynamodb": {"Keys": {"PK": {"S": "STATE#owner"}, "SK": {"S": "SHELF_MODE"}}}}
    ]
    assert SheetsSyncService.should_sync_stream_records(state_only_event) is False

    active_session_state_event = [
        {"dynamodb": {"Keys": {"PK": {"S": "STATE#owner"}, "SK": {"S": "ACTIVE_SESSION"}}}}
    ]
    assert SheetsSyncService.should_sync_stream_records(active_session_state_event) is False

    non_completed_session_event = [
        {
            "dynamodb": {
                "Keys": {"PK": {"S": "SESSION#s1"}, "SK": {"S": "META"}},
                "NewImage": {"PK": {"S": "SESSION#s1"}, "status": {"S": "RUNNING"}},
            }
        }
    ]
    assert SheetsSyncService.should_sync_stream_records(non_completed_session_event) is False

    completed_session_event = [
        {
            "dynamodb": {
                "Keys": {"PK": {"S": "SESSION#s1"}, "SK": {"S": "META"}},
                "NewImage": {"PK": {"S": "SESSION#s1"}, "status": {"S": "COMPLETED"}},
            }
        }
    ]
    assert SheetsSyncService.should_sync_stream_records(completed_session_event) is True

    game_event = [
        {"dynamodb": {"Keys": {"PK": {"S": "STATE#owner"}, "SK": {"S": "SHELF_MODE"}}}},
        {"dynamodb": {"Keys": {"PK": {"S": "GAME#123"}, "SK": {"S": "META"}}}},
    ]
    assert SheetsSyncService.should_sync_stream_records(game_event) is True

    shelf_event = [{"dynamodb": {"NewImage": {"PK": {"S": "SHELF#sh1"}}}}]
    assert SheetsSyncService.should_sync_stream_records(shelf_event) is True


def test_sync_skips_gracefully_when_unconfigured(repo: NfcRepository) -> None:
    service = SheetsSyncService(repo=repo, sheet_id=None, service_account_json=None)
    result = service.sync_all()
    assert result == {"synced": False, "reason": "sheets_not_configured"}


def test_sync_writes_games_shelves_and_plays_rows(repo: NfcRepository) -> None:
    reg = RegistrationService(repo)
    sessions = SessionService(repo)
    shelf = reg.register_shelf_tag("sh000001", name="Kallax A1", room="Game Room")
    game = reg.register_game_tag(
        "gm000001", name="Cascadia", bgg_id=295947, shelf_id=shelf.shelf_id
    )

    # Create one RUNNING session (ignored) and one COMPLETED session (mirrored)
    sessions.create_session_for_game("owner", game, mode="start")
    s_done = sessions.create_session_for_game("owner", game, mode="scorecard")
    sessions.complete_session(
        s_done.session_id,
        "owner",
        player_entries=[
            SessionPlayer(name="Dan", source_player_id="p1", score=92.5),
            SessionPlayer(name="Alex", source_player_id="p2", score=88.0),
        ],
        duration_min=35,
        location="Home",
    )
    sessions.mark_bgstats_pushed(s_done.session_id)

    games_ws = MagicMock()
    shelves_ws = MagicMock()
    plays_ws = MagicMock()
    spreadsheet = MagicMock()

    def get_worksheet(title: str) -> MagicMock:
        if title == "Games":
            return games_ws
        if title == "Shelves":
            return shelves_ws
        raise gspread.WorksheetNotFound(title)

    spreadsheet.worksheet.side_effect = get_worksheet
    spreadsheet.add_worksheet.return_value = plays_ws

    client = MagicMock()
    client.open_by_key.return_value = spreadsheet

    service = SheetsSyncService(
        repo=repo,
        sheet_id="sheet-123",
        gspread_client=client,
    )

    event = {
        "Records": [
            {
                "dynamodb": {
                    "Keys": {"PK": {"S": f"SESSION#{s_done.session_id}"}, "SK": {"S": "META"}},
                    "NewImage": {"status": {"S": "COMPLETED"}},
                }
            }
        ]
    }
    res = stream_handler(event, None, sync_service=service)
    assert res == {"synced": True, "games": 1, "shelves": 1, "plays": 1}

    games_rows = games_ws.update.call_args[0][0]
    assert games_rows[0] == GAMES_HEADERS
    assert games_rows[1][0] == "Cascadia"
    assert games_rows[1][1] == 295947
    assert games_rows[1][2] == "Kallax A1"
    assert games_rows[1][3] == "Game Room"
    assert games_rows[1][5] == 1  # play_count

    shelves_rows = shelves_ws.update.call_args[0][0]
    assert shelves_rows[0] == SHELVES_HEADERS
    assert shelves_rows[1][0] == "Kallax A1"
    assert shelves_rows[1][2] == 1

    plays_rows = plays_ws.update.call_args[0][0]
    assert plays_rows[0] == PLAYS_HEADERS
    assert len(plays_rows) == 2
    assert plays_rows[1][1] == "Cascadia"
    assert plays_rows[1][2] == "Dan, Alex"
    assert plays_rows[1][3] == 35
    assert plays_rows[1][4] == "Dan"
    assert plays_rows[1][5] == "Dan: 92.5, Alex: 88"
    assert plays_rows[1][6] == "Home"
    assert plays_rows[1][7] == "Yes"


def test_stream_handler_ignores_state_only_events(repo: NfcRepository) -> None:
    service = MagicMock()
    event = {"Records": [{"dynamodb": {"Keys": {"PK": {"S": "STATE#owner"}}}}]}
    res = stream_handler(event, None, sync_service=service)
    assert res == {"synced": False, "reason": "no_catalog_changes"}
    service.sync_all.assert_not_called()
