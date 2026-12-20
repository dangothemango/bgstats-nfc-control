"""NFC tap state machine routing."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import urlencode

from bgstats_nfc.models import ShelfModeState, normalize_tag_id, utc_now_iso
from bgstats_nfc.repo import NfcRepository
from bgstats_nfc.services.session_service import SessionService

TapActionKind = Literal[
    "REGISTER",
    "SHELF_MODE_ACTIVE",
    "SHELF_MODE_ENDED",
    "GAME_SHELVED",
    "OPEN_GAME",
    "ACTION",
    "TIMER_STARTED",
    "TIMER_RESUMED",
    "TIMER_ALREADY_RUNNING",
    "TIMER_STOPPED",
    "TABLE_NO_SESSION",
]


@dataclass
class TapResult:
    """Result of handling an NFC tag tap."""

    kind: TapActionKind
    tag_id: str
    redirect_url: str
    message: str
    metadata: dict[str, Any] = field(default_factory=dict)


class TapRouter:
    """Stateful NFC tap router backed by DynamoDB single-table repository."""

    DUPLICATE_TAP_DEBOUNCE_SECONDS = 5

    def __init__(
        self,
        repo: NfcRepository,
        shelf_timeout_seconds: int = 300,
        clock: Callable[[], int] | None = None,
        session_service: SessionService | None = None,
    ) -> None:
        self.repo = repo
        self.shelf_timeout_seconds = shelf_timeout_seconds
        self.clock = clock or (lambda: int(time.time()))
        self.session_service = session_service or SessionService(repo, clock=self.clock)

    def handle_tap(self, raw_tag_id: str, user_id: str) -> TapResult:
        """Process an NFC tag tap and return a PRG redirect result."""
        tag_id = normalize_tag_id(raw_tag_id)
        now = self.clock()
        tag = self.repo.get_tag(tag_id)

        if tag is None:
            self.repo.ensure_tag_provisioned(tag_id)
            self.repo.refresh_shelf_mode(user_id, self.shelf_timeout_seconds, now_epoch=now)
            return TapResult(
                kind="REGISTER",
                tag_id=tag_id,
                redirect_url=f"/register/{tag_id}",
                message="Unregistered tag — ready to bind to a game, shelf, or action.",
            )

        if tag.status == "UNREGISTERED" or tag.tag_type is None:
            self.repo.refresh_shelf_mode(user_id, self.shelf_timeout_seconds, now_epoch=now)
            return TapResult(
                kind="REGISTER",
                tag_id=tag_id,
                redirect_url=f"/register/{tag_id}",
                message="Unregistered tag — ready to bind to a game, shelf, or action.",
            )

        if tag.tag_type == "SHELF":
            return self._handle_shelf_tap(tag_id, tag.entity_id, user_id, now)

        if tag.tag_type == "GAME":
            return self._handle_game_tap(tag_id, tag.entity_id, user_id, now)

        if tag.tag_type == "ACTION":
            return self._handle_action_tap(
                tag_id,
                tag.action_type,
                user_id,
                location=tag.location,
            )

        return TapResult(
            kind="REGISTER",
            tag_id=tag_id,
            redirect_url=f"/register/{tag_id}",
            message="Tag needs registration.",
        )

    def _handle_action_tap(
        self,
        tag_id: str,
        action_type: str | None,
        user_id: str,
        *,
        location: str | None = None,
    ) -> TapResult:
        clean_location = location.strip() if location and location.strip() else None
        if action_type == "START_TIMER":
            event, session = self.session_service.handle_table_start(
                user_id,
                location=clean_location,
            )
            if event == "NO_SESSION" or session is None:
                params: dict[str, str] = {"prompt": "start_timer"}
                if clean_location:
                    params["location"] = clean_location
                meta: dict[str, Any] = {"action_type": "START_TIMER", "event": "no_session"}
                if clean_location:
                    meta["location"] = clean_location
                return TapResult(
                    kind="TABLE_NO_SESSION",
                    tag_id=tag_id,
                    redirect_url=f"/plays/new?{urlencode(params)}",
                    message="No active game staged — pick or enter a game to start playing.",
                    metadata=meta,
                )
            kind_map: dict[str, TapActionKind] = {
                "STARTED": "TIMER_STARTED",
                "RESUMED": "TIMER_RESUMED",
                "ALREADY_RUNNING": "TIMER_ALREADY_RUNNING",
            }
            event_param = event.lower()
            meta = {
                "action_type": "START_TIMER",
                "session_id": session.session_id,
                "game_name": session.game_name,
                "event": event_param,
            }
            if clean_location:
                meta["location"] = clean_location
            return TapResult(
                kind=kind_map.get(event, "TIMER_STARTED"),
                tag_id=tag_id,
                redirect_url=f"/sessions/{session.session_id}?event={event_param}",
                message=f"{session.game_name}: {event_param.replace('_', ' ')}.",
                metadata=meta,
            )

        if action_type == "END_TIMER":
            event, session = self.session_service.handle_table_end(user_id)
            if event == "NO_SESSION" or session is None:
                return TapResult(
                    kind="TABLE_NO_SESSION",
                    tag_id=tag_id,
                    redirect_url="/plays/new?mode=scorecard&prompt=end_timer",
                    message="No active session found — enter a play directly.",
                    metadata={"action_type": "END_TIMER", "event": "no_session"},
                )
            event_param = event.lower()
            return TapResult(
                kind="TIMER_STOPPED",
                tag_id=tag_id,
                redirect_url=f"/sessions/{session.session_id}/scorecard?event={event_param}",
                message=f"Timer stopped for {session.game_name} — ready to enter scores.",
                metadata={
                    "action_type": "END_TIMER",
                    "session_id": session.session_id,
                    "game_name": session.game_name,
                    "duration_min": session.duration_min,
                    "event": event_param,
                },
            )

        fallback_action = action_type or "UNKNOWN"
        return TapResult(
            kind="ACTION",
            tag_id=tag_id,
            redirect_url=f"/view/action/{fallback_action}",
            message=f"Action tag triggered: {fallback_action}.",
            metadata={"action_type": fallback_action},
        )

    def _handle_shelf_tap(
        self,
        tag_id: str,
        shelf_id: str | None,
        user_id: str,
        now: int,
    ) -> TapResult:
        shelf = self.repo.get_shelf(shelf_id) if shelf_id else None
        if shelf is None:
            return TapResult(
                kind="REGISTER",
                tag_id=tag_id,
                redirect_url=f"/register/{tag_id}",
                message="Linked shelf record was not found — please re-register this tag.",
            )

        active = self.repo.get_shelf_mode(user_id, now_epoch=now)
        if active and active.active_shelf_id == shelf.shelf_id:
            self.repo.clear_shelf_mode(user_id)
            query = urlencode({"status": "ended", "count": active.assigned_count})
            return TapResult(
                kind="SHELF_MODE_ENDED",
                tag_id=tag_id,
                redirect_url=f"/view/shelf-mode/{shelf.shelf_id}?{query}",
                message=f"Exited shelf mode for {shelf.name}.",
                metadata={
                    "shelf_id": shelf.shelf_id,
                    "shelf_name": shelf.name,
                    "assigned_count": active.assigned_count,
                },
            )

        switched_from = active.active_shelf_name if active else None
        now_iso = utc_now_iso()
        new_state = ShelfModeState(
            user_id=user_id,
            active_shelf_id=shelf.shelf_id,
            active_shelf_name=shelf.name,
            assigned_count=0,
            assigned_game_ids=[],
            assigned_game_names=[],
            last_assigned_game_id=None,
            last_assigned_at=0,
            started_at=now_iso,
            updated_at=now_iso,
            expires_at=now + self.shelf_timeout_seconds,
        )
        self.repo.set_shelf_mode(new_state)

        params: dict[str, str] = {"status": "active"}
        if switched_from:
            params["switched_from"] = switched_from
        query = urlencode(params)
        return TapResult(
            kind="SHELF_MODE_ACTIVE",
            tag_id=tag_id,
            redirect_url=f"/view/shelf-mode/{shelf.shelf_id}?{query}",
            message=f"Shelf mode active for {shelf.name}.",
            metadata={
                "shelf_id": shelf.shelf_id,
                "shelf_name": shelf.name,
                "switched_from": switched_from,
                "expires_at": new_state.expires_at,
            },
        )

    def _handle_game_tap(
        self,
        tag_id: str,
        game_id: str | None,
        user_id: str,
        now: int,
    ) -> TapResult:
        game = self.repo.get_game(game_id) if game_id else None
        if game is None:
            return TapResult(
                kind="REGISTER",
                tag_id=tag_id,
                redirect_url=f"/register/{tag_id}",
                message="Linked game record was not found — please re-register this tag.",
            )

        active = self.repo.get_shelf_mode(user_id, now_epoch=now)
        if active is None:
            return TapResult(
                kind="OPEN_GAME",
                tag_id=tag_id,
                redirect_url=f"/games/{game.game_id}",
                message=f"Opening {game.name}.",
                metadata={"game_id": game.game_id, "game_name": game.name},
            )

        shelf = self.repo.get_shelf(active.active_shelf_id)
        if shelf is None:
            self.repo.clear_shelf_mode(user_id)
            return TapResult(
                kind="OPEN_GAME",
                tag_id=tag_id,
                redirect_url=f"/games/{game.game_id}",
                message=f"Opening {game.name}.",
                metadata={"game_id": game.game_id, "game_name": game.name},
            )

        prev_shelf_id = game.shelf_id or ""
        prev_shelf_name = game.shelf_name or ""

        is_duplicate_bounce = (
            active.last_assigned_game_id == game.game_id
            and (now - active.last_assigned_at) <= self.DUPLICATE_TAP_DEBOUNCE_SECONDS
        )

        self.repo.update_game_shelf(
            game_id=game.game_id,
            shelf_id=shelf.shelf_id,
            shelf_name=shelf.name,
            room=shelf.room,
        )

        updated_ids = list(active.assigned_game_ids)
        updated_names = list(active.assigned_game_names)
        updated_count = active.assigned_count
        if not is_duplicate_bounce:
            updated_count += 1
            updated_ids.append(game.game_id)
            updated_names.append(game.name)

        refreshed = active.model_copy(
            update={
                "assigned_count": updated_count,
                "assigned_game_ids": updated_ids,
                "assigned_game_names": updated_names,
                "last_assigned_game_id": game.game_id,
                "last_assigned_at": now,
                "updated_at": utc_now_iso(),
                "expires_at": now + self.shelf_timeout_seconds,
            }
        )
        self.repo.set_shelf_mode(refreshed)

        params: dict[str, str] = {"shelf": shelf.shelf_id}
        if prev_shelf_id:
            params["prev_id"] = prev_shelf_id
        if prev_shelf_name:
            params["prev_name"] = prev_shelf_name
        query = urlencode(params)
        return TapResult(
            kind="GAME_SHELVED",
            tag_id=tag_id,
            redirect_url=f"/view/shelved/{game.game_id}?{query}",
            message=f"Assigned {game.name} to {shelf.name}.",
            metadata={
                "game_id": game.game_id,
                "game_name": game.name,
                "shelf_id": shelf.shelf_id,
                "shelf_name": shelf.name,
                "prev_shelf_id": prev_shelf_id or None,
                "prev_shelf_name": prev_shelf_name or None,
                "expires_at": refreshed.expires_at,
                "debounced": is_duplicate_bounce,
            },
        )
