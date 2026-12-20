"""State-machine unit tests for TapRouter and RegistrationService."""

from __future__ import annotations

from bgstats_nfc.models import TagRecord
from bgstats_nfc.repo import NfcRepository
from bgstats_nfc.services.registration import RegistrationService
from bgstats_nfc.services.session_service import SessionService
from bgstats_nfc.services.tap_router import TapRouter


class FakeClock:
    def __init__(self, initial: int = 10_000) -> None:
        self.now = initial

    def __call__(self) -> int:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += seconds


def test_unregistered_preprovisioned_and_arbitrary_tags(repo: NfcRepository) -> None:
    clock = FakeClock()
    router = TapRouter(repo, shelf_timeout_seconds=300, clock=clock)

    repo.upsert_tag(TagRecord(tag_id="prov0001", status="UNREGISTERED"))
    res_prov = router.handle_tap("prov0001", "owner")
    assert res_prov.kind == "REGISTER"
    assert res_prov.redirect_url == "/register/prov0001"

    res_manual = router.handle_tap("Manual01", "owner")
    assert res_manual.kind == "REGISTER"
    assert res_manual.redirect_url == "/register/manual01"
    auto_tag = repo.get_tag("manual01")
    assert auto_tag is not None
    assert auto_tag.status == "UNREGISTERED"


def test_shelf_mode_lifecycle_sliding_timeout_switch_and_toggle(repo: NfcRepository) -> None:
    clock = FakeClock(initial=1_000)
    reg = RegistrationService(repo)
    router = TapRouter(repo, shelf_timeout_seconds=300, clock=clock)

    shelf_a = reg.register_shelf_tag("shelfa01", name="Kallax A1", room="Den")
    shelf_b = reg.register_shelf_tag("shelfb02", name="Kallax B2", room="Den")
    game_1 = reg.register_game_tag("game0001", name="Cascadia", bgg_id=295947)
    game_2 = reg.register_game_tag("game0002", name="Wingspan", bgg_id=266192)

    # 1. Game tap outside shelf mode -> OPEN_GAME
    res = router.handle_tap("game0001", "owner")
    assert res.kind == "OPEN_GAME"
    assert res.redirect_url == f"/games/{game_1.game_id}"

    # 2. Tap Shelf A -> enters shelf mode with 300s TTL (expires_at = 1300)
    res = router.handle_tap("shelfa01", "owner")
    assert res.kind == "SHELF_MODE_ACTIVE"
    assert res.metadata["shelf_id"] == shelf_a.shelf_id
    assert res.metadata["expires_at"] == 1300

    # 3. Advance 200s, tap Game 1 -> assigns Shelf A and slides TTL to 1500
    clock.advance(200)
    res = router.handle_tap("game0001", "owner")
    assert res.kind == "GAME_SHELVED"
    assert res.metadata["expires_at"] == 1500
    assert repo.get_game(game_1.game_id).shelf_id == shelf_a.shelf_id  # type: ignore[union-attr]

    # 4. Immediate duplicate bounce tap within 5s does not double count
    clock.advance(2)
    res_bounce = router.handle_tap("game0001", "owner")
    assert res_bounce.kind == "GAME_SHELVED"
    assert res_bounce.metadata["debounced"] is True
    assert repo.get_shelf_mode("owner", now_epoch=clock()).assigned_count == 1  # type: ignore[union-attr]

    # 5. Advance 150s (total 352s from initial tap, still within slid 1500 TTL) and tap Game 2
    clock.advance(150)
    res_g2 = router.handle_tap("game0002", "owner")
    assert res_g2.kind == "GAME_SHELVED"
    assert repo.get_shelf_mode("owner", now_epoch=clock()).assigned_count == 2  # type: ignore[union-attr]
    assert repo.get_game(game_2.game_id).shelf_id == shelf_a.shelf_id  # type: ignore[union-attr]

    # 6. Tap Shelf B while Shelf A is active -> switches directly to Shelf B
    res_switch = router.handle_tap("shelfb02", "owner")
    assert res_switch.kind == "SHELF_MODE_ACTIVE"
    assert res_switch.metadata["shelf_id"] == shelf_b.shelf_id
    assert res_switch.metadata["switched_from"] == "Kallax A1"

    # 7. Tap Shelf B again -> toggles Shelf Mode off
    res_end = router.handle_tap("shelfb02", "owner")
    assert res_end.kind == "SHELF_MODE_ENDED"
    assert repo.get_shelf_mode("owner", now_epoch=clock()) is None

    # 8. Enter Shelf A, then let 301s elapse -> Game tap opens Game Landing Page
    router.handle_tap("shelfa01", "owner")
    clock.advance(301)
    res_expired = router.handle_tap("game0001", "owner")
    assert res_expired.kind == "OPEN_GAME"
    assert res_expired.redirect_url == f"/games/{game_1.game_id}"


def test_action_tag_routing_table_timers(repo: NfcRepository) -> None:
    clock = FakeClock(initial=10_000)
    reg = RegistrationService(repo)
    sessions = SessionService(repo, clock=clock)
    router = TapRouter(repo, clock=clock, session_service=sessions)

    reg.register_action_tag("tblstart", action_type="START_TIMER")
    reg.register_action_tag("tblend01", action_type="END_TIMER")
    game = reg.register_game_tag("game0001", name="Cascadia", bgg_id=295947)

    # 1. No active session -> prompts to pick/enter a game
    res_no_start = router.handle_tap("tblstart", "owner")
    assert res_no_start.kind == "TABLE_NO_SESSION"
    assert res_no_start.redirect_url == "/plays/new?prompt=start_timer"

    res_no_end = router.handle_tap("tblend01", "owner")
    assert res_no_end.kind == "TABLE_NO_SESSION"
    assert res_no_end.redirect_url == "/plays/new?mode=scorecard&prompt=end_timer"

    # 2. Staged session -> Table Start starts timer
    staged = sessions.create_session_for_game("owner", game, mode="stage")
    res_start = router.handle_tap("tblstart", "owner")
    assert res_start.kind == "TIMER_STARTED"
    assert res_start.redirect_url == f"/sessions/{staged.session_id}?event=started"

    # 3. Table Start while already running -> idempotent TIMER_ALREADY_RUNNING
    clock.advance(45)
    res_again = router.handle_tap("tblstart", "owner")
    assert res_again.kind == "TIMER_ALREADY_RUNNING"
    assert res_again.redirect_url == f"/sessions/{staged.session_id}?event=already_running"

    # 4. Paused session -> Table Start resumes timer
    sessions.pause_session(staged.session_id)
    clock.advance(30)
    res_resume = router.handle_tap("tblstart", "owner")
    assert res_resume.kind == "TIMER_RESUMED"
    assert res_resume.redirect_url == f"/sessions/{staged.session_id}?event=resumed"

    # 5. Advance 75s (total active 120s -> 2 min) and tap Table End -> Scorecard
    clock.advance(75)
    res_end = router.handle_tap("tblend01", "owner")
    assert res_end.kind == "TIMER_STOPPED"
    assert res_end.redirect_url == f"/sessions/{staged.session_id}/scorecard?event=stopped"
    assert res_end.metadata["duration_min"] == 2

    # 6. Tapping Table End again while already SCORING stays on scorecard
    res_end_again = router.handle_tap("tblend01", "owner")
    assert res_end_again.kind == "TIMER_STOPPED"
    assert res_end_again.redirect_url == (
        f"/sessions/{staged.session_id}/scorecard?event=already_scoring"
    )

    # 7. Staged session tapped straight to Table End -> stopped_without_start
    staged2 = sessions.create_session_for_game("owner", game, mode="stage")
    res_skip = router.handle_tap("tblend01", "owner")
    assert res_skip.kind == "TIMER_STOPPED"
    assert res_skip.redirect_url == (
        f"/sessions/{staged2.session_id}/scorecard?event=stopped_without_start"
    )


def test_unregistered_tag_tap_refreshes_active_shelf_mode_only(repo: NfcRepository) -> None:
    clock = FakeClock(initial=5_000)
    reg = RegistrationService(repo)
    router = TapRouter(repo, shelf_timeout_seconds=300, clock=clock)

    reg.register_shelf_tag("shelfa01", name="Kallax A1", room="Den")
    router.handle_tap("shelfa01", "owner")
    assert repo.get_shelf_mode("owner", now_epoch=clock()).expires_at == 5_300  # type: ignore[union-attr]

    # Tapping a brand-new unregistered tag refreshes TTL
    clock.advance(200)
    res_new = router.handle_tap("newtag01", "owner")
    assert res_new.kind == "REGISTER"
    assert repo.get_shelf_mode("owner", now_epoch=clock()).expires_at == 5_500  # type: ignore[union-attr]

    # Tapping an existing UNREGISTERED tag also refreshes TTL
    clock.advance(200)
    res_existing = router.handle_tap("newtag01", "owner")
    assert res_existing.kind == "REGISTER"
    assert repo.get_shelf_mode("owner", now_epoch=clock()).expires_at == 5_700  # type: ignore[union-attr]

    # Once expired, tapping an unregistered tag must NOT revive Shelf Mode
    clock.advance(301)
    router.handle_tap("newtag02", "owner")
    assert repo.get_shelf_mode("owner", now_epoch=clock()) is None
