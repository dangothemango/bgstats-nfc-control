"""Repository tests for single-table CRUD, collision retries, and TTL checks."""

from __future__ import annotations

import pytest

from bgstats_nfc.models import (
    GameRecord,
    PlaySession,
    ShelfModeState,
    ShelfRecord,
    StreamTitleStyleGuide,
    SuggestedStreamTitle,
    TagRecord,
    normalize_tag_id,
)
from bgstats_nfc.repo import MAX_COLLISION_RETRIES, NfcRepository


def test_normalize_tag_id_validation() -> None:
    assert normalize_tag_id("  AbC12345 ") == "abc12345"
    with pytest.raises(ValueError):
        normalize_tag_id("abc1234")
    with pytest.raises(ValueError):
        normalize_tag_id("abc123456")
    with pytest.raises(ValueError):
        normalize_tag_id("wp-admin")
    with pytest.raises(ValueError):
        normalize_tag_id("bad/tag!")


def test_provision_tags_retries_on_collision(repo: NfcRepository) -> None:
    repo.upsert_tag(TagRecord(tag_id="taken001", status="UNREGISTERED"))

    candidates = iter(["taken001", "taken001", "fresh001", "fresh001", "fresh002"])
    generated = repo.generate_tag_ids(
        count=2,
        batch_id="batch-test",
        id_generator=lambda: next(candidates),
    )

    assert [t.tag_id for t in generated] == ["fresh001", "fresh002"]
    assert all(t.status == "UNREGISTERED" for t in generated)
    assert all(t.batch_id == "batch-test" for t in generated)
    # Ephemeral generation does not write generated tags to DynamoDB
    assert repo.get_tag("fresh001") is None
    assert repo.get_tag("fresh002") is None


def test_provision_tags_raises_when_collisions_exhausted(repo: NfcRepository) -> None:
    repo.upsert_tag(TagRecord(tag_id="always01", status="UNREGISTERED"))

    calls = 0

    def always_collides() -> str:
        nonlocal calls
        calls += 1
        return "always01"

    with pytest.raises(RuntimeError, match="collision retries"):
        repo.generate_tag_ids(count=1, id_generator=always_collides)
    assert calls == MAX_COLLISION_RETRIES


def test_ensure_tag_provisioned_creates_once_and_preserves_registered(
    repo: NfcRepository,
) -> None:
    assert repo.get_tag("auto0001") is None
    created = repo.ensure_tag_provisioned("Auto0001")
    assert created.tag_id == "auto0001"
    assert created.status == "UNREGISTERED"
    assert repo.get_tag("auto0001") is not None

    # Registering the tag and calling ensure_tag_provisioned again preserves existing record
    repo.upsert_tag(
        TagRecord(
            tag_id="auto0001",
            status="REGISTERED",
            tag_type="GAME",
            entity_id="gm1",
        )
    )
    preserved = repo.ensure_tag_provisioned("auto0001")
    assert preserved.status == "REGISTERED"
    assert preserved.tag_type == "GAME"
    assert preserved.entity_id == "gm1"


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


def test_delete_unregistered_tags_preserves_registered_and_supports_batch_filter(
    repo: NfcRepository,
) -> None:
    repo.upsert_tag(TagRecord(tag_id="unreg001", status="UNREGISTERED", batch_id="b1"))
    repo.upsert_tag(TagRecord(tag_id="unreg002", status="UNREGISTERED", batch_id="b1"))
    repo.upsert_tag(TagRecord(tag_id="unreg003", status="UNREGISTERED", batch_id="b2"))
    repo.upsert_tag(
        TagRecord(
            tag_id="reg00001",
            status="REGISTERED",
            tag_type="GAME",
            entity_id="gm1",
            batch_id="b1",
        )
    )

    # Clear only batch b1 unregistered tags -> deletes 2, leaves b2 and reg00001
    deleted_b1 = repo.delete_unregistered_tags(batch_id="b1")
    assert deleted_b1 == 2
    assert repo.get_tag("unreg001") is None
    assert repo.get_tag("unreg002") is None
    assert repo.get_tag("unreg003") is not None
    assert repo.get_tag("reg00001") is not None

    # Clear all remaining unregistered tags -> deletes 1, still preserves reg00001
    deleted_all = repo.delete_unregistered_tags()
    assert deleted_all == 1
    assert repo.get_tag("unreg003") is None
    assert repo.get_tag("reg00001") is not None
    assert repo.delete_unregistered_tags() == 0


def test_session_version_defaults_empty_and_rotates(repo: NfcRepository) -> None:
    assert repo.get_session_version() == ""

    v1 = repo.rotate_session_version()
    assert len(v1) == 32
    assert repo.get_session_version() == v1

    v2 = repo.rotate_session_version()
    assert len(v2) == 32
    assert v2 != v1
    assert repo.get_session_version() == v2


def test_delete_tag_game_and_shelf(repo: NfcRepository) -> None:
    shelf = repo.put_shelf(ShelfRecord(shelf_id="shdel1", name="Delete Shelf", tag_id="shdeltag"))
    game = repo.put_game(
        GameRecord(
            game_id="gmdel1",
            name="Delete Game",
            tag_id="gmdeltag",
            source_game_id="src-del",
        )
    )
    repo.upsert_tag(
        TagRecord(tag_id="gmdeltag", status="REGISTERED", tag_type="GAME", entity_id="gmdel1")
    )

    assert repo.delete_tag("missing1") is None
    assert repo.delete_game("missing-game") is None
    assert repo.delete_shelf("missing-shelf") is None

    deleted_tag = repo.delete_tag("GmDelTag")
    assert deleted_tag is not None and deleted_tag.tag_id == "gmdeltag"
    assert repo.get_tag("gmdeltag") is None

    deleted_game = repo.delete_game(game.game_id)
    assert deleted_game is not None and deleted_game.game_id == game.game_id
    assert repo.get_game(game.game_id) is None

    deleted_shelf = repo.delete_shelf(shelf.shelf_id)
    assert deleted_shelf is not None and deleted_shelf.shelf_id == shelf.shelf_id
    assert repo.get_shelf(shelf.shelf_id) is None


def test_style_guide_round_trip_and_recent_ai_titles(repo: NfcRepository) -> None:
    assert repo.get_style_guide() is None

    saved = repo.put_style_guide(
        StreamTitleStyleGuide(
            voice_rules="Short and punchy.",
            example_titles=["Board Game Night | !bgg"],
            avoid_phrases=["Epic", "Chaos"],
            use_twitch_history=True,
            avoid_recent_ai_repeats=True,
        )
    )
    loaded = repo.get_style_guide()
    assert loaded is not None
    assert loaded.voice_rules == "Short and punchy."
    assert loaded.example_titles == ["Board Game Night | !bgg"]
    assert loaded.avoid_phrases == ["Epic", "Chaos"]
    assert loaded.use_twitch_history is True
    assert loaded.avoid_recent_ai_repeats is True
    assert loaded.updated_at == saved.updated_at

    # Deduplicates AI titles across sessions, newest first
    repo.put_session(
        PlaySession(
            session_id="s1",
            game_name="Cascadia",
            source_game_id="src-1",
            suggested_stream_titles=[
                SuggestedStreamTitle(title="First AI Title"),
                SuggestedStreamTitle(title="Duplicate AI Title"),
            ],
            created_at="2026-12-01T00:00:00+00:00",
        )
    )
    repo.put_session(
        PlaySession(
            session_id="s2",
            game_name="Azul",
            source_game_id="src-2",
            suggested_stream_titles=[
                SuggestedStreamTitle(title="duplicate ai title"),
                SuggestedStreamTitle(title="Newest AI Title"),
            ],
            created_at="2026-12-02T00:00:00+00:00",
        )
    )
    assert repo.list_recent_ai_titles(limit=10) == [
        "duplicate ai title",
        "Newest AI Title",
        "First AI Title",
    ]
    assert repo.list_recent_ai_titles(limit=2) == [
        "duplicate ai title",
        "Newest AI Title",
    ]


def test_set_session_suggested_titles_is_atomic(repo: NfcRepository) -> None:
    assert (
        repo.set_session_suggested_titles(
            "missing",
            [SuggestedStreamTitle(provider="Gemini", title="Ghost")],
        )
        is None
    )

    repo.put_session(
        PlaySession(
            session_id="s-atomic",
            game_name="Cascadia",
            source_game_id="src-atomic",
            status="COMPLETED",
            duration_min=45,
        )
    )
    updated = repo.set_session_suggested_titles(
        "s-atomic",
        [SuggestedStreamTitle(provider="Gemini", title="Cozy Tiles | !bgg")],
    )
    assert updated is not None
    assert updated.status == "COMPLETED"
    assert updated.duration_min == 45
    assert updated.suggested_stream_titles == [
        SuggestedStreamTitle(provider="Gemini", title="Cozy Tiles | !bgg"),
    ]


def test_game_recent_titles_rolling_cap_and_adhoc_fallback(repo: NfcRepository) -> None:
    assert repo.append_game_recent_titles("missing-game", ["Ghost"]) is None

    repo.put_game(
        GameRecord(
            game_id="gm-hist",
            name="Cascadia",
            source_game_id="src-hist",
            shelf_id="sh-1",
            play_count=7,
        )
    )
    # Seed 8 titles, then prepend 5 more (with 1 case-insensitive duplicate) -> capped at 10
    initial = [f"Old Title {i}" for i in range(1, 9)]
    repo.append_game_recent_titles("gm-hist", initial, max_items=10)
    updated = repo.append_game_recent_titles(
        "gm-hist",
        ["New A", "old title 1", "New B", "New C", "New D"],
        max_items=10,
    )
    assert updated is not None
    assert updated.shelf_id == "sh-1"
    assert updated.play_count == 7
    assert updated.recent_stream_titles == [
        "New A",
        "old title 1",
        "New B",
        "New C",
        "New D",
        "Old Title 2",
        "Old Title 3",
        "Old Title 4",
        "Old Title 5",
        "Old Title 6",
    ]
    assert repo.list_game_recent_titles(game_id="gm-hist", game_name="Cascadia", limit=10) == (
        updated.recent_stream_titles
    )

    # Ad-hoc fallback matches sessions by game_name (case-insensitive)
    repo.put_session(
        PlaySession(
            session_id="s-adhoc-1",
            game_name="Wingspan",
            source_game_id="bgg-266192",
            suggested_stream_titles=[
                SuggestedStreamTitle(provider="Gemini", title="Birb Engine Night"),
            ],
            created_at="2026-12-01T00:00:00+00:00",
        )
    )
    repo.put_session(
        PlaySession(
            session_id="s-adhoc-2",
            game_name="wingspan",
            source_game_id="bgg-266192",
            suggested_stream_titles=[
                SuggestedStreamTitle(title="Feathers & Eggs"),
                SuggestedStreamTitle(title="birb engine night"),
            ],
            created_at="2026-12-02T00:00:00+00:00",
        )
    )
    assert repo.list_game_recent_titles(game_id=None, game_name="Wingspan", limit=10) == [
        "Feathers & Eggs",
        "birb engine night",
    ]
