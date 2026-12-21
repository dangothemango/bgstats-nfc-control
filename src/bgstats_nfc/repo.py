"""DynamoDB single-table repository for tags, games, shelves, and ephemeral state."""

from __future__ import annotations

import secrets
import time
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from bgstats_nfc.models import (
    TAG_ID_LENGTH,
    GameRecord,
    PlayerRecord,
    PlaySession,
    SessionStatus,
    ShelfModeState,
    ShelfRecord,
    StreamTitleStyleGuide,
    SuggestedStreamTitle,
    TagRecord,
    normalize_tag_id,
    utc_now_iso,
)

TAG_ID_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
MAX_COLLISION_RETRIES = 25

_DDB_KEY_FIELDS = {"PK", "SK", "GSI1PK", "GSI1SK"}


def _from_ddb(value: Any) -> Any:
    """Recursively convert DynamoDB Decimal instances into int or float."""
    if isinstance(value, Decimal):
        if value % 1 == 0:
            return int(value)
        return float(value)
    if isinstance(value, list):
        return [_from_ddb(v) for v in value]
    if isinstance(value, dict):
        return {k: _from_ddb(v) for k, v in value.items()}
    return value


def _to_ddb(value: Any) -> Any:
    """Recursively convert native Python floats into Decimal for DynamoDB writes."""
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, list):
        return [_to_ddb(v) for v in value]
    if isinstance(value, dict):
        return {k: _to_ddb(v) for k, v in value.items()}
    return value


def _strip_keys(item: dict[str, Any]) -> dict[str, Any]:
    clean = {k: v for k, v in item.items() if k not in _DDB_KEY_FIELDS}
    return _from_ddb(clean)


def generate_random_tag_id() -> str:
    """Generate an 8-character unambiguous random tag identifier."""
    return "".join(secrets.choice(TAG_ID_ALPHABET) for _ in range(TAG_ID_LENGTH))


class NfcRepository:
    """Single-table DynamoDB repository."""

    def __init__(self, table: Any) -> None:
        self.table = table

    @classmethod
    def from_table_name(cls, table_name: str, region: str = "us-east-1") -> NfcRepository:
        ddb = boto3.resource("dynamodb", region_name=region)
        return cls(ddb.Table(table_name))

    def _query_gsi1(self, gsi1pk: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        kwargs: dict[str, Any] = {
            "IndexName": "GSI1",
            "KeyConditionExpression": Key("GSI1PK").eq(gsi1pk),
        }
        while True:
            resp = self.table.query(**kwargs)
            items.extend(_strip_keys(it) for it in resp.get("Items", []))
            last_key = resp.get("LastEvaluatedKey")
            if not last_key:
                break
            kwargs["ExclusiveStartKey"] = last_key
        return items

    # ------------------------------------------------------------------
    # Tags
    # ------------------------------------------------------------------

    def get_tag(self, tag_id: str) -> TagRecord | None:
        normalized = normalize_tag_id(tag_id)
        resp = self.table.get_item(Key={"PK": f"TAG#{normalized}", "SK": "META"})
        item = resp.get("Item")
        if not item:
            return None
        return TagRecord.model_validate(_strip_keys(item))

    def upsert_tag(self, tag: TagRecord) -> TagRecord:
        normalized = normalize_tag_id(tag.tag_id)
        now = utc_now_iso()
        stored = tag.model_copy(
            update={
                "tag_id": normalized,
                "created_at": tag.created_at or now,
                "updated_at": now,
            }
        )
        item = stored.model_dump()
        item["PK"] = f"TAG#{normalized}"
        item["SK"] = "META"
        item["GSI1PK"] = "ENTITY#TAG"
        item["GSI1SK"] = f"{stored.created_at}#{normalized}"
        self.table.put_item(Item=item)
        return stored

    def list_tags(self, batch_id: str | None = None) -> list[TagRecord]:
        raw_items = self._query_gsi1("ENTITY#TAG")
        tags = [TagRecord.model_validate(it) for it in raw_items]
        if batch_id is not None:
            tags = [t for t in tags if t.batch_id == batch_id]
        tags.sort(key=lambda t: (t.created_at, t.tag_id), reverse=True)
        return tags

    def generate_tag_ids(
        self,
        count: int,
        batch_id: str | None = None,
        id_generator: Callable[[], str] | None = None,
    ) -> list[TagRecord]:
        """Generate collision-free tag IDs in memory without writing to DynamoDB."""
        if count < 1 or count > 500:
            raise ValueError("count must be between 1 and 500")
        gen = id_generator or generate_random_tag_id
        batch = batch_id or f"batch-{int(time.time())}-{secrets.token_hex(2)}"
        existing_ids = {t.tag_id for t in self.list_tags()}
        seen_in_batch: set[str] = set()
        generated: list[TagRecord] = []

        for _ in range(count):
            chosen: TagRecord | None = None
            for _attempt in range(MAX_COLLISION_RETRIES):
                candidate = normalize_tag_id(gen())
                if candidate in existing_ids or candidate in seen_in_batch:
                    continue
                seen_in_batch.add(candidate)
                now = utc_now_iso()
                chosen = TagRecord(
                    tag_id=candidate,
                    status="UNREGISTERED",
                    batch_id=batch,
                    created_at=now,
                    updated_at=now,
                )
                break

            if chosen is None:
                raise RuntimeError(
                    f"Exhausted {MAX_COLLISION_RETRIES} collision retries while generating tag ID"
                )
            generated.append(chosen)

        return generated

    def provision_tags(
        self,
        count: int,
        batch_id: str | None = None,
        id_generator: Callable[[], str] | None = None,
    ) -> list[TagRecord]:
        """Generate collision-free tag IDs (persisted lazily on first tap/access)."""
        return self.generate_tag_ids(count=count, batch_id=batch_id, id_generator=id_generator)

    def ensure_tag_provisioned(
        self,
        tag_id: str,
        batch_id: str | None = None,
    ) -> TagRecord:
        """Create an UNREGISTERED TagRecord if none exists yet; return existing otherwise."""
        normalized = normalize_tag_id(tag_id)
        now = utc_now_iso()
        record = TagRecord(
            tag_id=normalized,
            status="UNREGISTERED",
            batch_id=batch_id,
            created_at=now,
            updated_at=now,
        )
        item = record.model_dump()
        item["PK"] = f"TAG#{normalized}"
        item["SK"] = "META"
        item["GSI1PK"] = "ENTITY#TAG"
        item["GSI1SK"] = f"{now}#{normalized}"
        try:
            self.table.put_item(
                Item=item,
                ConditionExpression="attribute_not_exists(PK)",
            )
            return record
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code == "ConditionalCheckFailedException":
                existing = self.get_tag(normalized)
                if existing is not None:
                    return existing
            raise

    def delete_unregistered_tags(self, batch_id: str | None = None) -> int:
        """Conditionally delete UNREGISTERED tags (optionally scoped to a batch)."""
        tags = self.list_tags(batch_id=batch_id)
        unregistered = [t for t in tags if t.status == "UNREGISTERED"]
        deleted = 0
        for tag in unregistered:
            try:
                self.table.delete_item(
                    Key={"PK": f"TAG#{tag.tag_id}", "SK": "META"},
                    ConditionExpression="attribute_exists(PK) AND #st = :unreg",
                    ExpressionAttributeNames={"#st": "status"},
                    ExpressionAttributeValues={":unreg": "UNREGISTERED"},
                )
                deleted += 1
            except ClientError as exc:
                code = exc.response.get("Error", {}).get("Code", "")
                if code == "ConditionalCheckFailedException":
                    continue
                raise
        return deleted

    def delete_tag(self, tag_id: str) -> TagRecord | None:
        """Delete a tag record by ID and return the prior record if it existed."""
        normalized = normalize_tag_id(tag_id)
        existing = self.get_tag(normalized)
        if existing is None:
            return None
        self.table.delete_item(Key={"PK": f"TAG#{normalized}", "SK": "META"})
        return existing

    # ------------------------------------------------------------------
    # Games
    # ------------------------------------------------------------------

    def get_game(self, game_id: str) -> GameRecord | None:
        resp = self.table.get_item(Key={"PK": f"GAME#{game_id}", "SK": "META"})
        item = resp.get("Item")
        if not item:
            return None
        return GameRecord.model_validate(_strip_keys(item))

    def put_game(self, game: GameRecord) -> GameRecord:
        now = utc_now_iso()
        stored = game.model_copy(
            update={
                "created_at": game.created_at or now,
                "updated_at": now,
            }
        )
        item = stored.model_dump()
        item["PK"] = f"GAME#{stored.game_id}"
        item["SK"] = "META"
        item["GSI1PK"] = "ENTITY#GAME"
        item["GSI1SK"] = f"{stored.name.lower()}#{stored.game_id}"
        self.table.put_item(Item=item)
        return stored

    def list_games(self) -> list[GameRecord]:
        raw_items = self._query_gsi1("ENTITY#GAME")
        games = [GameRecord.model_validate(it) for it in raw_items]
        games.sort(key=lambda g: g.name.lower())
        return games

    def update_game_shelf(
        self,
        game_id: str,
        shelf_id: str | None,
        shelf_name: str | None,
        room: str | None,
    ) -> GameRecord:
        now = utc_now_iso()
        resp = self.table.update_item(
            Key={"PK": f"GAME#{game_id}", "SK": "META"},
            UpdateExpression=(
                "SET shelf_id = :sid, shelf_name = :sname, room = :room, updated_at = :u"
            ),
            ConditionExpression="attribute_exists(PK)",
            ExpressionAttributeValues={
                ":sid": shelf_id,
                ":sname": shelf_name,
                ":room": room,
                ":u": now,
            },
            ReturnValues="ALL_NEW",
        )
        return GameRecord.model_validate(_strip_keys(resp["Attributes"]))

    def delete_game(self, game_id: str) -> GameRecord | None:
        """Delete a game record by ID and return the prior record if it existed."""
        existing = self.get_game(game_id)
        if existing is None:
            return None
        self.table.delete_item(Key={"PK": f"GAME#{game_id}", "SK": "META"})
        return existing

    def append_game_recent_titles(
        self,
        game_id: str,
        titles: list[str],
        *,
        max_items: int = 10,
    ) -> GameRecord | None:
        """Prepend new titles to a game's rolling deduped recent_stream_titles list."""
        game = self.get_game(game_id)
        if game is None:
            return None

        cap = max(1, int(max_items))
        merged: list[str] = []
        seen: set[str] = set()
        for raw in [*titles, *game.recent_stream_titles]:
            clean = (raw or "").strip()
            if not clean:
                continue
            key = clean.lower()
            if key in seen:
                continue
            seen.add(key)
            merged.append(clean)
            if len(merged) >= cap:
                break

        try:
            resp = self.table.update_item(
                Key={"PK": f"GAME#{game_id}", "SK": "META"},
                UpdateExpression="SET recent_stream_titles = :titles, updated_at = :u",
                ConditionExpression="attribute_exists(PK)",
                ExpressionAttributeValues={
                    ":titles": merged,
                    ":u": utc_now_iso(),
                },
                ReturnValues="ALL_NEW",
            )
            return GameRecord.model_validate(_strip_keys(resp["Attributes"]))
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code == "ConditionalCheckFailedException":
                return None
            raise

    def list_game_recent_titles(
        self,
        *,
        game_id: str | None = None,
        game_name: str | None = None,
        limit: int = 10,
    ) -> list[str]:
        """Return up to `limit` recent AI titles for a game (with ad-hoc name fallback)."""
        if limit <= 0:
            return []

        titles: list[str] = []
        seen: set[str] = set()

        def _add(raw: str) -> bool:
            clean = (raw or "").strip()
            if not clean:
                return False
            key = clean.lower()
            if key in seen:
                return False
            seen.add(key)
            titles.append(clean)
            return len(titles) >= limit

        if game_id:
            game = self.get_game(game_id)
            if game is not None:
                for title in game.recent_stream_titles:
                    if _add(title):
                        return titles

        target_name = (game_name or "").strip().lower()
        if game_id or target_name:
            for session in self.list_sessions(limit=50):
                matches_id = bool(game_id and session.game_id == game_id)
                matches_name = bool(
                    target_name and session.game_name.strip().lower() == target_name
                )
                if not (matches_id or matches_name):
                    continue
                for entry in session.suggested_stream_titles:
                    if _add(entry.title):
                        return titles

        return titles

    # ------------------------------------------------------------------
    # Shelves
    # ------------------------------------------------------------------

    def get_shelf(self, shelf_id: str) -> ShelfRecord | None:
        resp = self.table.get_item(Key={"PK": f"SHELF#{shelf_id}", "SK": "META"})
        item = resp.get("Item")
        if not item:
            return None
        return ShelfRecord.model_validate(_strip_keys(item))

    def put_shelf(self, shelf: ShelfRecord) -> ShelfRecord:
        now = utc_now_iso()
        stored = shelf.model_copy(
            update={
                "created_at": shelf.created_at or now,
                "updated_at": now,
            }
        )
        item = stored.model_dump()
        item["PK"] = f"SHELF#{stored.shelf_id}"
        item["SK"] = "META"
        item["GSI1PK"] = "ENTITY#SHELF"
        item["GSI1SK"] = f"{stored.name.lower()}#{stored.shelf_id}"
        self.table.put_item(Item=item)
        return stored

    def list_shelves(self) -> list[ShelfRecord]:
        raw_items = self._query_gsi1("ENTITY#SHELF")
        shelves = [ShelfRecord.model_validate(it) for it in raw_items]
        shelves.sort(key=lambda s: s.name.lower())
        return shelves

    def delete_shelf(self, shelf_id: str) -> ShelfRecord | None:
        """Delete a shelf record by ID and return the prior record if it existed."""
        existing = self.get_shelf(shelf_id)
        if existing is None:
            return None
        self.table.delete_item(Key={"PK": f"SHELF#{shelf_id}", "SK": "META"})
        return existing

    # ------------------------------------------------------------------
    # Ephemeral Shelf Mode State
    # ------------------------------------------------------------------

    def get_shelf_mode(self, user_id: str, now_epoch: int | None = None) -> ShelfModeState | None:
        resp = self.table.get_item(Key={"PK": f"STATE#{user_id}", "SK": "SHELF_MODE"})
        item = resp.get("Item")
        if not item:
            return None
        state = ShelfModeState.model_validate(_strip_keys(item))
        now = int(time.time()) if now_epoch is None else now_epoch
        if state.expires_at <= now:
            return None
        return state

    def set_shelf_mode(self, state: ShelfModeState) -> ShelfModeState:
        item = state.model_dump()
        item["PK"] = f"STATE#{state.user_id}"
        item["SK"] = "SHELF_MODE"
        self.table.put_item(Item=item)
        return state

    def refresh_shelf_mode(
        self,
        user_id: str,
        timeout_seconds: int,
        *,
        assigned_game: GameRecord | None = None,
        now_epoch: int | None = None,
    ) -> ShelfModeState | None:
        """Extend an active Shelf Mode sliding timeout and optionally record a shelved game."""
        now = int(time.time()) if now_epoch is None else now_epoch
        active = self.get_shelf_mode(user_id, now_epoch=now)
        if active is None:
            return None

        updates: dict[str, Any] = {
            "updated_at": utc_now_iso(),
            "expires_at": now + timeout_seconds,
        }
        if assigned_game is not None and assigned_game.shelf_id == active.active_shelf_id:
            updates["assigned_count"] = active.assigned_count + 1
            updates["assigned_game_ids"] = [*active.assigned_game_ids, assigned_game.game_id]
            updates["assigned_game_names"] = [*active.assigned_game_names, assigned_game.name]
            updates["last_assigned_game_id"] = assigned_game.game_id
            updates["last_assigned_at"] = now

        return self.set_shelf_mode(active.model_copy(update=updates))

    def clear_shelf_mode(self, user_id: str) -> None:
        self.table.delete_item(Key={"PK": f"STATE#{user_id}", "SK": "SHELF_MODE"})

    # ------------------------------------------------------------------
    # Session Version (for Log Out All Devices)
    # ------------------------------------------------------------------

    def get_session_version(self) -> str:
        """Return current session signing version, or empty string if never rotated."""
        resp = self.table.get_item(Key={"PK": "STATE#auth", "SK": "SESSION_VERSION"})
        item = resp.get("Item")
        if not item:
            return ""
        val = item.get("version")
        return str(val) if val else ""

    def rotate_session_version(self) -> str:
        """Generate and persist a new session signing version, invalidating prior cookies."""
        new_version = secrets.token_hex(16)
        self.table.put_item(
            Item={
                "PK": "STATE#auth",
                "SK": "SESSION_VERSION",
                "version": new_version,
                "updated_at": utc_now_iso(),
            }
        )
        return new_version

    # ------------------------------------------------------------------
    # Stream Title Style Guide
    # ------------------------------------------------------------------

    def get_style_guide(self) -> StreamTitleStyleGuide | None:
        """Return the saved StreamTitleStyleGuide, or None if not yet configured."""
        resp = self.table.get_item(Key={"PK": "STATE#config", "SK": "STREAM_TITLE_STYLE"})
        item = resp.get("Item")
        if not item:
            return None
        return StreamTitleStyleGuide.model_validate(_strip_keys(item))

    def put_style_guide(self, guide: StreamTitleStyleGuide) -> StreamTitleStyleGuide:
        """Persist the StreamTitleStyleGuide in DynamoDB."""
        stored = guide.model_copy(update={"updated_at": utc_now_iso()})
        item = _to_ddb(stored.model_dump())
        item["PK"] = "STATE#config"
        item["SK"] = "STREAM_TITLE_STYLE"
        self.table.put_item(Item=item)
        return stored

    def list_recent_ai_titles(self, limit: int = 20) -> list[str]:
        """Return deduplicated AI-generated titles from the most recent play sessions."""
        if limit <= 0:
            return []
        sessions = self.list_sessions(limit=25)
        titles: list[str] = []
        seen: set[str] = set()
        for session in sessions:
            for entry in session.suggested_stream_titles:
                clean = entry.title.strip()
                if not clean:
                    continue
                key = clean.lower()
                if key in seen:
                    continue
                seen.add(key)
                titles.append(clean)
                if len(titles) >= limit:
                    return titles
        return titles

    # ------------------------------------------------------------------
    # Game Play Stats
    # ------------------------------------------------------------------

    def increment_game_play_stats(self, game_id: str, played_at: str) -> GameRecord | None:
        """Increment play_count and update last_played_at if the game exists."""
        try:
            resp = self.table.update_item(
                Key={"PK": f"GAME#{game_id}", "SK": "META"},
                UpdateExpression=(
                    "ADD play_count :one SET last_played_at = :played_at, updated_at = :u"
                ),
                ConditionExpression="attribute_exists(PK)",
                ExpressionAttributeValues={
                    ":one": 1,
                    ":played_at": played_at,
                    ":u": utc_now_iso(),
                },
                ReturnValues="ALL_NEW",
            )
            return GameRecord.model_validate(_strip_keys(resp["Attributes"]))
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code == "ConditionalCheckFailedException":
                return None
            raise

    # ------------------------------------------------------------------
    # Players
    # ------------------------------------------------------------------

    def get_player(self, player_id: str) -> PlayerRecord | None:
        resp = self.table.get_item(Key={"PK": f"PLAYER#{player_id}", "SK": "META"})
        item = resp.get("Item")
        if not item:
            return None
        return PlayerRecord.model_validate(_strip_keys(item))

    def put_player(self, player: PlayerRecord) -> PlayerRecord:
        now = utc_now_iso()
        stored = player.model_copy(
            update={
                "created_at": player.created_at or now,
                "updated_at": now,
            }
        )
        item = _to_ddb(stored.model_dump())
        item["PK"] = f"PLAYER#{stored.player_id}"
        item["SK"] = "META"
        item["GSI1PK"] = "ENTITY#PLAYER"
        item["GSI1SK"] = f"{stored.name.lower()}#{stored.player_id}"
        self.table.put_item(Item=item)
        return stored

    def list_players(self, include_inactive: bool = False) -> list[PlayerRecord]:
        raw_items = self._query_gsi1("ENTITY#PLAYER")
        players = [PlayerRecord.model_validate(it) for it in raw_items]
        if not include_inactive:
            players = [p for p in players if p.active]
        players.sort(key=lambda p: p.name.lower())
        players.sort(key=lambda p: p.last_played_at or "", reverse=True)
        players.sort(key=lambda p: p.play_count, reverse=True)
        players.sort(key=lambda p: p.is_default, reverse=True)
        return players

    def increment_player_play_stats(self, player_id: str, played_at: str) -> PlayerRecord | None:
        """Increment play_count and update last_played_at if the player exists."""
        try:
            resp = self.table.update_item(
                Key={"PK": f"PLAYER#{player_id}", "SK": "META"},
                UpdateExpression=(
                    "ADD play_count :one SET last_played_at = :played_at, updated_at = :u"
                ),
                ConditionExpression="attribute_exists(PK)",
                ExpressionAttributeValues={
                    ":one": 1,
                    ":played_at": played_at,
                    ":u": utc_now_iso(),
                },
                ReturnValues="ALL_NEW",
            )
            return PlayerRecord.model_validate(_strip_keys(resp["Attributes"]))
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code == "ConditionalCheckFailedException":
                return None
            raise

    # ------------------------------------------------------------------
    # Play Sessions & Active Session Pointer
    # ------------------------------------------------------------------

    def get_session(self, session_id: str) -> PlaySession | None:
        resp = self.table.get_item(Key={"PK": f"SESSION#{session_id}", "SK": "META"})
        item = resp.get("Item")
        if not item:
            return None
        return PlaySession.model_validate(_strip_keys(item))

    def put_session(self, session: PlaySession) -> PlaySession:
        now = utc_now_iso()
        stored = session.model_copy(
            update={
                "created_at": session.created_at or now,
                "updated_at": now,
            }
        )
        item = _to_ddb(stored.model_dump())
        item["PK"] = f"SESSION#{stored.session_id}"
        item["SK"] = "META"
        item["GSI1PK"] = "ENTITY#SESSION"
        item["GSI1SK"] = f"{stored.created_at}#{stored.session_id}"
        self.table.put_item(Item=item)
        return stored

    def delete_session(self, session_id: str) -> PlaySession | None:
        """Delete a play session record by ID and return the prior record if it existed."""
        existing = self.get_session(session_id)
        if existing is None:
            return None
        self.table.delete_item(Key={"PK": f"SESSION#{session_id}", "SK": "META"})
        return existing

    def set_session_suggested_titles(
        self,
        session_id: str,
        titles: list[SuggestedStreamTitle],
    ) -> PlaySession | None:
        """Atomically update suggested_stream_titles without clobbering concurrent fields."""
        try:
            resp = self.table.update_item(
                Key={"PK": f"SESSION#{session_id}", "SK": "META"},
                UpdateExpression="SET suggested_stream_titles = :titles, updated_at = :u",
                ConditionExpression="attribute_exists(PK)",
                ExpressionAttributeValues={
                    ":titles": _to_ddb([t.model_dump() for t in titles]),
                    ":u": utc_now_iso(),
                },
                ReturnValues="ALL_NEW",
            )
            return PlaySession.model_validate(_strip_keys(resp["Attributes"]))
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code == "ConditionalCheckFailedException":
                return None
            raise

    def list_sessions(
        self,
        status: SessionStatus | None = None,
        limit: int | None = None,
    ) -> list[PlaySession]:
        raw_items = self._query_gsi1("ENTITY#SESSION")
        sessions = [PlaySession.model_validate(it) for it in raw_items]
        if status is not None:
            sessions = [s for s in sessions if s.status == status]
        sessions.sort(key=lambda s: (s.created_at, s.session_id), reverse=True)
        if limit is not None and limit >= 0:
            sessions = sessions[:limit]
        return sessions

    def get_active_session_id(self, user_id: str) -> str | None:
        resp = self.table.get_item(Key={"PK": f"STATE#{user_id}", "SK": "ACTIVE_SESSION"})
        item = resp.get("Item")
        if not item:
            return None
        sid = item.get("session_id")
        return str(sid) if sid else None

    def set_active_session_id(self, user_id: str, session_id: str) -> None:
        self.table.put_item(
            Item={
                "PK": f"STATE#{user_id}",
                "SK": "ACTIVE_SESSION",
                "user_id": user_id,
                "session_id": session_id,
                "updated_at": utc_now_iso(),
            }
        )

    def clear_active_session_id(self, user_id: str) -> None:
        self.table.delete_item(Key={"PK": f"STATE#{user_id}", "SK": "ACTIVE_SESSION"})

    def get_active_session(self, user_id: str) -> PlaySession | None:
        session_id = self.get_active_session_id(user_id)
        if not session_id:
            return None
        session = self.get_session(session_id)
        if session is None or session.status in {"COMPLETED", "CANCELLED"}:
            self.clear_active_session_id(user_id)
            return None
        return session
