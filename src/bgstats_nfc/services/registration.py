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

_UNSET = object()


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
        bgg_id: int | None | object = _UNSET,
        shelf_id: str | None | object = _UNSET,
        existing_game_id: str | None = None,
        highest_wins: bool = True,
        no_points: bool = False,
        update_scoring_flags: bool = False,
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
            clean_name = name.strip()
            if clean_name:
                updates["name"] = clean_name
            if bgg_id is not _UNSET:
                updates["bgg_id"] = bgg_id
                if bgg_id != game.bgg_id:
                    updates["image_url"] = None
                    updates["thumbnail_url"] = None
            if shelf_id is not _UNSET:
                if isinstance(shelf_id, str) and shelf_id:
                    shelf = self.repo.get_shelf(shelf_id)
                    if shelf is not None:
                        updates["shelf_id"] = shelf.shelf_id
                        updates["shelf_name"] = shelf.name
                        updates["room"] = shelf.room
                else:
                    updates["shelf_id"] = None
                    updates["shelf_name"] = None
                    updates["room"] = None
            if update_scoring_flags:
                updates["highest_wins"] = highest_wins
                updates["no_points"] = no_points
            game = self.repo.put_game(game.model_copy(update=updates))
        else:
            clean_name = name.strip()
            if not clean_name:
                raise ValueError("Game name is required.")
            resolved_bgg_id = None if bgg_id is _UNSET else bgg_id
            resolved_shelf_id = shelf_id if isinstance(shelf_id, str) and shelf_id else None
            shelf = self.repo.get_shelf(resolved_shelf_id) if resolved_shelf_id else None
            game_id = uuid.uuid4().hex[:12]
            game = self.repo.put_game(
                GameRecord(
                    game_id=game_id,
                    name=clean_name,
                    tag_id=tag_id,
                    bgg_id=resolved_bgg_id if isinstance(resolved_bgg_id, int) else None,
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
        location: str | None = None,
    ) -> TagRecord:
        """Bind a tag to a table action trigger (START_TIMER / END_TIMER)."""
        tag_id = normalize_tag_id(raw_tag_id)
        existing_tag = self.repo.get_tag(tag_id)
        now = utc_now_iso()
        clean_location = (
            (location.strip() or None)
            if (action_type == "START_TIMER" and location is not None)
            else None
        )
        return self.repo.upsert_tag(
            TagRecord(
                tag_id=tag_id,
                status="REGISTERED",
                tag_type="ACTION",
                action_type=action_type,
                location=clean_location,
                batch_id=existing_tag.batch_id if existing_tag else None,
                created_at=existing_tag.created_at if existing_tag else now,
                updated_at=now,
            )
        )

    def update_action_tag_location(
        self,
        raw_tag_id: str,
        *,
        location: str | None,
    ) -> TagRecord | None:
        """Update or clear the play location assigned to a registered START_TIMER tag."""
        tag_id = normalize_tag_id(raw_tag_id)
        tag = self.repo.get_tag(tag_id)
        if tag is None:
            return None
        if (
            tag.status != "REGISTERED"
            or tag.tag_type != "ACTION"
            or tag.action_type != "START_TIMER"
        ):
            raise ValueError("Only registered Table Start Timer tags support a play location.")
        clean_location = (location.strip() or None) if location is not None else None
        return self.repo.upsert_tag(tag.model_copy(update={"location": clean_location}))

    def unregister_tag(self, raw_tag_id: str) -> TagRecord | None:
        """Delete a tag record and unlink tag_id from its bound game or shelf, if any."""
        tag_id = normalize_tag_id(raw_tag_id)
        tag = self.repo.get_tag(tag_id)
        if tag is None:
            return None

        if tag.status == "REGISTERED" and tag.entity_id:
            if tag.tag_type == "GAME":
                game = self.repo.get_game(tag.entity_id)
                if game is not None and game.tag_id == tag.tag_id:
                    self.repo.put_game(game.model_copy(update={"tag_id": None}))
            elif tag.tag_type == "SHELF":
                shelf = self.repo.get_shelf(tag.entity_id)
                if shelf is not None and shelf.tag_id == tag.tag_id:
                    self.repo.put_shelf(shelf.model_copy(update={"tag_id": None}))

        self.repo.delete_tag(tag.tag_id)
        return tag

    def delete_game(self, game_id: str) -> GameRecord | None:
        """Delete a game record and any GAME tag(s) bound to it."""
        game = self.repo.get_game(game_id)
        if game is None:
            return None

        bound_tag_ids: set[str] = set()
        if game.tag_id:
            try:
                bound_tag_ids.add(normalize_tag_id(game.tag_id))
            except ValueError:
                pass
        for tag in self.repo.list_tags():
            if tag.tag_type == "GAME" and tag.entity_id == game_id:
                bound_tag_ids.add(tag.tag_id)

        for tid in bound_tag_ids:
            self.repo.delete_tag(tid)
        self.repo.delete_game(game_id)
        return game

    def delete_shelf(
        self,
        shelf_id: str,
        *,
        user_id: str | None = None,
    ) -> ShelfRecord | None:
        """Delete a shelf record, unassign its games, clear shelf mode, and delete bound tags."""
        shelf = self.repo.get_shelf(shelf_id)
        if shelf is None:
            return None

        for game in self.repo.list_games():
            if game.shelf_id == shelf_id:
                self.repo.update_game_shelf(
                    game_id=game.game_id,
                    shelf_id=None,
                    shelf_name=None,
                    room=None,
                )

        if user_id:
            active = self.repo.get_shelf_mode(user_id)
            if active is not None and active.active_shelf_id == shelf_id:
                self.repo.clear_shelf_mode(user_id)

        bound_tag_ids: set[str] = set()
        if shelf.tag_id:
            try:
                bound_tag_ids.add(normalize_tag_id(shelf.tag_id))
            except ValueError:
                pass
        for tag in self.repo.list_tags():
            if tag.tag_type == "SHELF" and tag.entity_id == shelf_id:
                bound_tag_ids.add(tag.tag_id)

        for tid in bound_tag_ids:
            self.repo.delete_tag(tid)
        self.repo.delete_shelf(shelf_id)
        return shelf
