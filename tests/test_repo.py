"""Repository tests for single-table CRUD, collision retries, and TTL checks."""

from __future__ import annotations

import pytest

from bgstats_nfc.models import GameRecord, ShelfModeState, ShelfRecord, TagRecord, normalize_tag_id
from bgstats_nfc.repo import MAX_COLLISION_RETRIES, NfcRepository


def test_normalize_tag_id_validation() -> None:
    assert normalize_tag_id("  AbC123_- ") == "abc123_-"
    with pytest.raises(ValueError):
        normalize_tag_id("ab")
    with pytest.raises(ValueError):
        normalize_tag_id("bad/tag!")


def test_provision_tags_retries_on_collision(repo: NfcRepository) -> None:
    repo.upsert_tag(TagRecord(tag_id="taken001", status="UNREGISTERED"))

    candidates = iter(["taken001", "taken001", "fresh001", "fresh001", "fresh002"])
    created = repo.provision_tags(
        count=2,
        batch_id="batch-test",
        id_generator=lambda: next(candidates),
    )

    assert [t.tag_id for t in created] == ["fresh001", "fresh002"]
    assert all(t.status == "UNREGISTERED" for t in created)
    assert all(t.batch_id == "batch-test" for t in created)


def test_provision_tags_raises_when_collisions_exhausted(repo: NfcRepository) -> None:
    repo.upsert_tag(TagRecord(tag_id="always01", status="UNREGISTERED"))

    calls = 0

    def always_collides() -> str:
        nonlocal calls
        calls += 1
        return "always01"

    with pytest.raises(RuntimeError, match="collision retries"):
        repo.provision_tags(count=1, id_generator=always_collides)
    assert calls == MAX_COLLISION_RETRIES


def test_crud_games_shelves_and_tags(repo: NfcRepository) -> None:
    shelf = repo.put_shelf(
        ShelfRecord(shelf_id="sh1", name="Kallax A1", tag_id="shelf001", room="Game Room")
    )
    assert repo.get_shelf("sh1") == shelf
    assert len(repo.list_shelves()) == 1

    game = repo.put_game(
        GameRecord(
            game_id="gm1",
            name="Cascadia",
            tag_id="game0001",
            bgg_id=295947,
            source_game_id="src-gm1",
        )
    )
    assert repo.get_game("gm1") == game

    updated = repo.update_game_shelf("gm1", shelf.shelf_id, shelf.name, shelf.room)
    assert updated.shelf_id == "sh1"
    assert updated.shelf_name == "Kallax A1"
    assert updated.room == "Game Room"

    cleared = repo.update_game_shelf("gm1", None, None, None)
    assert cleared.shelf_id is None
    assert cleared.shelf_name is None
    assert cleared.room is None


def test_shelf_mode_ttl_enforced_in_python(repo: NfcRepository) -> None:
    # Even if DynamoDB TTL has not yet purged an expired item, get_shelf_mode returns None.
    state = ShelfModeState(
        user_id="owner",
        active_shelf_id="sh1",
        active_shelf_name="Kallax A1",
        expires_at=1000,
    )
    repo.set_shelf_mode(state)

    assert repo.get_shelf_mode("owner", now_epoch=999) is not None
    assert repo.get_shelf_mode("owner", now_epoch=1000) is None
    assert repo.get_shelf_mode("owner", now_epoch=1500) is None
