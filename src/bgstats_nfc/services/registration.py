"""Tag registration service for binding NFC tags to games, shelves, or actions."""

from __future__ import annotations

import uuid

from bgstats_nfc.models import (
    ActionType,
    GameRecord,
    ShelfRecord,
    TagRecord,
    normalize_tag_id,
    utc_now_iso,
)
from bgstats_nfc.repo import NfcRepository


class RegistrationService:
    """Binds NFC stickers to catalog entities or action triggers."""

    def __init__(self, repo: NfcRepository) -> None:
        self.repo = repo

    def create_game(
        self,
        *,
        name: str,
        bgg_id: int | None = None,
        shelf_id: str | None = None,
        highest_wins: bool = True,
        no_points: bool = False,
    ) -> GameRecord:
        """Create a tagless GameRecord in the catalog (without binding an NFC tag)."""
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("Game name is required.")
        shelf = self.repo.get_shelf(shelf_id) if shelf_id else None
        now = utc_now_iso()
        game_id = uuid.uuid4().hex[:12]
        return self.repo.put_game(
            GameRecord(
                game_id=game_id,
                name=clean_name,
                tag_id=None,
                bgg_id=bgg_id,
                shelf_id=shelf.shelf_id if shelf else None,
                shelf_name=shelf.name if shelf else None,
                room=shelf.room if shelf else None,
                highest_wins=highest_wins,
                no_points=no_points,
                source_game_id=str(uuid.uuid4()),
                created_at=now,
                updated_at=now,
            )
        )

    def register_game_tag(
        self,
        raw_tag_id: str,
        *,
        name: str = "",
        bgg_id: int | None = None,
        shelf_id: str | None = None,
        existing_game_id: str | None = None,
        highest_wins: bool = True,
        no_points: bool = False,
    ) -> GameRecord:
        """Bind a tag to a new or existing GameRecord."""
        tag_id = normalize_tag_id(raw_tag_id)
        existing_tag = self.repo.get_tag(tag_id)
        now = utc_now_iso()

        if existing_game_id:
            game = self.repo.get_game(existing_game_id)
            if game is None:
                raise ValueError(f"Game not found: {existing_game_id}")
            updates: dict[str, object] = {"tag_id": tag_id}
            if game.shelf_id is None and shelf_id:
                shelf = self.repo.get_shelf(shelf_id)
                if shelf is not None:
                    updates["shelf_id"] = shelf.shelf_id
                    updates["shelf_name"] = shelf.name
                    updates["room"] = shelf.room
            game = self.repo.put_game(game.model_copy(update=updates))
        else:
            clean_name = name.strip()
            if not clean_name:
                raise ValueError("Game name is required.")
            shelf = self.repo.get_shelf(shelf_id) if shelf_id else None
            game_id = uuid.uuid4().hex[:12]
            game = self.repo.put_game(
                GameRecord(
                    game_id=game_id,
                    name=clean_name,
                    tag_id=tag_id,
                    bgg_id=bgg_id,
                    shelf_id=shelf.shelf_id if shelf else None,
                    shelf_name=shelf.name if shelf else None,
                    room=shelf.room if shelf else None,
                    highest_wins=highest_wins,
                    no_points=no_points,
                    source_game_id=str(uuid.uuid4()),
                    created_at=now,
                    updated_at=now,
                )
            )

        self.repo.upsert_tag(
            TagRecord(
                tag_id=tag_id,
                status="REGISTERED",
                tag_type="GAME",
                entity_id=game.game_id,
                batch_id=existing_tag.batch_id if existing_tag else None,
                created_at=existing_tag.created_at if existing_tag else now,
                updated_at=now,
            )
        )
        return game

    def register_shelf_tag(
        self,
        raw_tag_id: str,
        *,
        name: str = "",
        room: str = "",
        notes: str = "",
        existing_shelf_id: str | None = None,
    ) -> ShelfRecord:
        """Bind a tag to a new or existing ShelfRecord."""
        tag_id = normalize_tag_id(raw_tag_id)
        existing_tag = self.repo.get_tag(tag_id)
        now = utc_now_iso()

        if existing_shelf_id:
            shelf = self.repo.get_shelf(existing_shelf_id)
            if shelf is None:
                raise ValueError(f"Shelf not found: {existing_shelf_id}")
            shelf = self.repo.put_shelf(shelf.model_copy(update={"tag_id": tag_id}))
        else:
            clean_name = name.strip()
            if not clean_name:
                raise ValueError("Shelf name is required.")
            shelf_id = uuid.uuid4().hex[:12]
            shelf = self.repo.put_shelf(
                ShelfRecord(
                    shelf_id=shelf_id,
                    name=clean_name,
                    tag_id=tag_id,
                    room=room.strip(),
                    notes=notes.strip(),
                    created_at=now,
                    updated_at=now,
                )
            )

        self.repo.upsert_tag(
            TagRecord(
                tag_id=tag_id,
                status="REGISTERED",
                tag_type="SHELF",
                entity_id=shelf.shelf_id,
                batch_id=existing_tag.batch_id if existing_tag else None,
                created_at=existing_tag.created_at if existing_tag else now,
                updated_at=now,
            )
        )
        return shelf

    def register_action_tag(
        self,
        raw_tag_id: str,
        *,
        action_type: ActionType,
    ) -> TagRecord:
        """Bind a tag to a table action trigger (START_TIMER / END_TIMER)."""
        tag_id = normalize_tag_id(raw_tag_id)
        existing_tag = self.repo.get_tag(tag_id)
        now = utc_now_iso()
        return self.repo.upsert_tag(
            TagRecord(
                tag_id=tag_id,
                status="REGISTERED",
                tag_type="ACTION",
                action_type=action_type,
                batch_id=existing_tag.batch_id if existing_tag else None,
                created_at=existing_tag.created_at if existing_tag else now,
                updated_at=now,
            )
        )
