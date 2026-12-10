"""Google Sheets one-way mirror synchronization from DynamoDB catalog records."""

from __future__ import annotations

import json
import logging
from typing import Any

import gspread

from bgstats_nfc.repo import NfcRepository

logger = logging.getLogger(__name__)

GAMES_HEADERS = [
    "Game",
    "BGG ID",
    "Shelf",
    "Room",
    "In BGG Collection",
    "Play Count",
    "Last Played",
    "Tag ID",
    "Game ID",
    "Updated At",
]

SHELVES_HEADERS = [
    "Shelf",
    "Room",
    "Game Count",
    "Notes",
    "Tag ID",
    "Shelf ID",
    "Updated At",
]

PLAYS_HEADERS = [
    "Date",
    "Game",
    "Players",
    "Duration (min)",
    "Winners",
    "Scores",
    "Location",
    "Sent to BG Stats",
]

_SYNC_PK_PREFIXES = ("GAME#", "SHELF#", "TAG#")


def _extract_record_pk(record: dict[str, Any]) -> str | None:
    ddb = record.get("dynamodb", {})
    for container_key in ("Keys", "NewImage", "OldImage"):
        container = ddb.get(container_key)
        if isinstance(container, dict):
            pk_attr = container.get("PK")
            if isinstance(pk_attr, dict) and isinstance(pk_attr.get("S"), str):
                return pk_attr["S"]
    return None


class SheetsSyncService:
    """Mirrors DynamoDB catalog entities into a read-only Google Sheet."""

    def __init__(
        self,
        repo: NfcRepository,
        sheet_id: str | None = None,
        service_account_json: str | None = None,
        gspread_client: Any = None,
    ) -> None:
        self.repo = repo
        self.sheet_id = sheet_id
        self.service_account_json = service_account_json
        self._gspread_client = gspread_client

    @staticmethod
    def should_sync_stream_records(records: list[dict[str, Any]]) -> bool:
        """Return True iff at least one DynamoDB Stream record affects catalog data."""
        for record in records:
            pk = _extract_record_pk(record)
            if pk and pk.startswith(_SYNC_PK_PREFIXES):
                return True
        return False

    def _get_client(self) -> Any:
        if self._gspread_client is not None:
            return self._gspread_client
        if not self.service_account_json:
            return None
        info = json.loads(self.service_account_json)
        self._gspread_client = gspread.service_account_from_dict(info)
        return self._gspread_client

    @staticmethod
    def _get_or_create_worksheet(spreadsheet: Any, title: str, cols: int) -> Any:
        try:
            return spreadsheet.worksheet(title)
        except gspread.WorksheetNotFound:
            return spreadsheet.add_worksheet(title=title, rows=200, cols=cols)

    def sync_all(self) -> dict[str, Any]:
        """Write full Games and Shelves tabs (and ensure Plays header tab exists)."""
        if not self.sheet_id or (self._gspread_client is None and not self.service_account_json):
            logger.warning("Google Sheets sync skipped: sheet_id or credentials not configured.")
            return {"synced": False, "reason": "sheets_not_configured"}

        client = self._get_client()
        if client is None:
            logger.warning("Google Sheets sync skipped: client unavailable.")
            return {"synced": False, "reason": "sheets_not_configured"}

        spreadsheet = client.open_by_key(self.sheet_id)
        games = self.repo.list_games()
        shelves = self.repo.list_shelves()

        shelf_counts: dict[str, int] = {}
        for game in games:
            if game.shelf_id:
                shelf_counts[game.shelf_id] = shelf_counts.get(game.shelf_id, 0) + 1

        game_rows: list[list[Any]] = [GAMES_HEADERS]
        for g in games:
            if g.in_bgg_collection is True:
                in_bgg = "Yes"
            elif g.in_bgg_collection is False:
                in_bgg = "No"
            else:
                in_bgg = "Unknown"
            game_rows.append(
                [
                    g.name,
                    g.bgg_id if g.bgg_id is not None else "",
                    g.shelf_name or "",
                    g.room or "",
                    in_bgg,
                    g.play_count,
                    g.last_played_at or "",
                    g.tag_id or "",
                    g.game_id,
                    g.updated_at,
                ]
            )

        shelf_rows: list[list[Any]] = [SHELVES_HEADERS]
        for s in shelves:
            shelf_rows.append(
                [
                    s.name,
                    s.room,
                    shelf_counts.get(s.shelf_id, 0),
                    s.notes,
                    s.tag_id or "",
                    s.shelf_id,
                    s.updated_at,
                ]
            )

        games_ws = self._get_or_create_worksheet(spreadsheet, "Games", len(GAMES_HEADERS))
        games_ws.clear()
        games_ws.update(game_rows, value_input_option="RAW")

        shelves_ws = self._get_or_create_worksheet(spreadsheet, "Shelves", len(SHELVES_HEADERS))
        shelves_ws.clear()
        shelves_ws.update(shelf_rows, value_input_option="RAW")

        try:
            spreadsheet.worksheet("Plays")
        except gspread.WorksheetNotFound:
            plays_ws = spreadsheet.add_worksheet(title="Plays", rows=200, cols=len(PLAYS_HEADERS))
            plays_ws.update([PLAYS_HEADERS], value_input_option="RAW")

        return {"synced": True, "games": len(games), "shelves": len(shelves)}
