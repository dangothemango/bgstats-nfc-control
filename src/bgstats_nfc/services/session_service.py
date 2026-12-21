"""Play session management, player tracking, timers, scoring, and BG Stats export."""

from __future__ import annotations

import logging
import re
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Literal

from bgstats_nfc.models import (
    GameRecord,
    PlayerRecord,
    PlaySession,
    SessionPlayer,
    utc_now_iso,
)
from bgstats_nfc.repo import NfcRepository
from bgstats_nfc.services.ai_titles import StreamTitleGenerator, TitleTaskDispatcher
from bgstats_nfc.services.bgstats import (
    BgStatsGame,
    BgStatsPlayer,
    BgStatsPlayPayload,
    build_create_play_url,
)
from bgstats_nfc.services.discord import DiscordNotifier
from bgstats_nfc.services.registration import RegistrationService

logger = logging.getLogger(__name__)

SessionStartMode = Literal["stage", "start", "scorecard"]


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.strip().lower()).strip("-")
    return slug or "game"


def _clean_score(score: int | float | None) -> int | float | None:
    if score is None:
        return None
    if isinstance(score, float) and score.is_integer():
        return int(score)
    return score


class SessionService:
    """Manages players, play sessions, table timers, scoring, and BG Stats handoff."""

    def __init__(
        self,
        repo: NfcRepository,
        clock: Callable[[], int] | None = None,
        notifier: DiscordNotifier | None = None,
        title_generator: StreamTitleGenerator | None = None,
        title_dispatcher: TitleTaskDispatcher | None = None,
    ) -> None:
        self.repo = repo
        self.clock = clock or (lambda: int(time.time()))
        self.notifier = notifier
        self.title_generator = title_generator
        self.title_dispatcher = title_dispatcher

    def populate_suggested_titles(self, session_id: str) -> PlaySession | None:
        """Generate AI titles for an existing session, save atomically, and edit Discord."""
        session = self.repo.get_session(session_id)
        if session is None or session.status == "CANCELLED" or session.suggested_stream_titles:
            return session
        if (
            self.title_generator is None
            or self.notifier is None
            or not self.notifier.is_configured()
        ):
            return session

        try:
            suggestions = self.title_generator.generate_titles(session)
        except Exception as exc:
            logger.warning("AI stream title generation failed: %s", type(exc).__name__)
            return session
        if not suggestions:
            return session

        updated = self.repo.set_session_suggested_titles(session_id, suggestions)
        if updated is None:
            return None
        if updated.game_id:
            try:
                self.repo.append_game_recent_titles(
                    updated.game_id,
                    [t.title for t in suggestions],
                    max_items=10,
                )
            except Exception as exc:
                logger.warning(
                    "Failed to record recent stream titles on game %s: %s",
                    updated.game_id,
                    type(exc).__name__,
                )
        if updated.discord_message_id:
            try:
                self.notifier.update_play_message(updated)
            except Exception as exc:
                logger.warning("Play title Discord edit failed: %s", type(exc).__name__)
        return updated

    def _maybe_notify_play_started(self, session: PlaySession) -> PlaySession:
        if (
            self.notifier is None
            or session.status != "RUNNING"
            or session.discord_start_posted_at is not None
        ):
            return session
        if not self.notifier.is_configured():
            return session
        try:
            message_id = self.notifier.notify_play_started(session)
        except Exception as exc:
            logger.warning("Play start notification failed: %s", type(exc).__name__)
            return session
        if not message_id:
            return session

        stored = self.repo.put_session(
            session.model_copy(
                update={
                    "discord_message_id": message_id,
                    "discord_start_posted_at": utc_now_iso(),
                }
            )
        )
        if not stored.suggested_stream_titles:
            if self.title_dispatcher is not None:
                try:
                    self.title_dispatcher.dispatch(stored.session_id)
                except Exception as exc:
                    logger.warning("AI title background dispatch failed: %s", type(exc).__name__)
            elif self.title_generator is not None:
                populated = self.populate_suggested_titles(stored.session_id)
                if populated is not None:
                    return populated
        return stored

    def _maybe_notify_play_ended(self, session: PlaySession) -> PlaySession:
        if (
            self.notifier is None
            or session.status != "COMPLETED"
            or session.discord_end_posted_at is not None
        ):
            return session
        try:
            message_id = self.notifier.notify_play_ended(session)
        except Exception as exc:
            logger.warning("Play end notification failed: %s", type(exc).__name__)
            return session
        if message_id:
            return self.repo.put_session(
                session.model_copy(
                    update={
                        "discord_message_id": message_id,
                        "discord_end_posted_at": utc_now_iso(),
                    }
                )
            )
        return session

    # ------------------------------------------------------------------
    # Timer Math
    # ------------------------------------------------------------------

    @staticmethod
    def compute_elapsed_seconds(session: PlaySession, now_epoch: int) -> int:
        """Compute active play seconds excluding accumulated paused time."""
        if session.started_at is None:
            return 0
        if session.ended_at is not None:
            ref = session.ended_at
        elif session.status == "PAUSED" and session.paused_at is not None:
            ref = session.paused_at
        else:
            ref = now_epoch
        return max(0, (ref - session.started_at) - session.paused_seconds)

    @staticmethod
    def compute_duration_minutes(elapsed_seconds: int) -> int:
        """Round positive elapsed seconds to nearest minute (minimum 1 minute)."""
        if elapsed_seconds <= 0:
            return 0
        return max(1, (elapsed_seconds + 30) // 60)

    # ------------------------------------------------------------------
    # Players
    # ------------------------------------------------------------------

    def create_player(self, name: str, *, is_default: bool = False) -> PlayerRecord:
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("Player name is required.")

        existing = self.repo.list_players(include_inactive=True)
        for p in existing:
            if p.name.lower() == clean_name.lower():
                if not p.active:
                    return self.repo.put_player(
                        p.model_copy(
                            update={
                                "active": True,
                                "is_default": is_default or p.is_default,
                            }
                        )
                    )
                return p

        now = utc_now_iso()
        return self.repo.put_player(
            PlayerRecord(
                player_id=uuid.uuid4().hex[:12],
                name=clean_name,
                source_player_id=str(uuid.uuid4()),
                is_default=is_default,
                active=True,
                created_at=now,
                updated_at=now,
            )
        )

    def update_player(
        self,
        player_id: str,
        *,
        name: str | None = None,
        is_default: bool | None = None,
        active: bool | None = None,
    ) -> PlayerRecord:
        player = self.repo.get_player(player_id)
        if player is None:
            raise ValueError(f"Player not found: {player_id}")

        updates: dict[str, object] = {}
        if name is not None:
            clean_name = name.strip()
            if not clean_name:
                raise ValueError("Player name cannot be empty.")
            updates["name"] = clean_name
        if is_default is not None:
            updates["is_default"] = is_default
        if active is not None:
            updates["active"] = active

        if not updates:
            return player
        return self.repo.put_player(player.model_copy(update=updates))

    # ------------------------------------------------------------------
    # Session Creation
    # ------------------------------------------------------------------

    def _resolve_session_players(self, player_ids: list[str] | None) -> list[SessionPlayer]:
        all_players = self.repo.list_players(include_inactive=False)
        by_id = {p.player_id: p for p in all_players}
        if player_ids is None:
            chosen = [p for p in all_players if p.is_default]
        else:
            seen: set[str] = set()
            chosen = []
            for pid in player_ids:
                if pid in by_id and pid not in seen:
                    seen.add(pid)
                    chosen.append(by_id[pid])

        return [
            SessionPlayer(
                player_id=p.player_id,
                name=p.name,
                source_player_id=p.source_player_id,
            )
            for p in chosen
        ]

    def _retire_previous_staged_session(self, user_id: str) -> None:
        prev = self.repo.get_active_session(user_id)
        if prev is not None and prev.status == "STAGED":
            self.repo.put_session(prev.model_copy(update={"status": "CANCELLED"}))

    def _create_session_record(
        self,
        *,
        user_id: str,
        game_id: str | None,
        game_name: str,
        bgg_id: int | None,
        source_game_id: str,
        image_url: str | None,
        thumbnail_url: str | None,
        highest_wins: bool,
        no_points: bool,
        player_ids: list[str] | None,
        location: str,
        board: str,
        comments: str,
        mode: SessionStartMode,
    ) -> PlaySession:
        now = self.clock()
        now_iso = utc_now_iso()
        players = self._resolve_session_players(player_ids)

        status = "STAGED"
        started_at: int | None = None
        duration_min: int | None = None
        if mode == "start":
            status = "RUNNING"
            started_at = now
        elif mode == "scorecard":
            status = "SCORING"
            duration_min = 0

        self._retire_previous_staged_session(user_id)

        session = PlaySession(
            session_id=uuid.uuid4().hex[:12],
            user_id=user_id,
            game_id=game_id,
            game_name=game_name,
            bgg_id=bgg_id,
            source_game_id=source_game_id,
            image_url=image_url,
            thumbnail_url=thumbnail_url,
            highest_wins=highest_wins,
            no_points=no_points,
            location=location.strip() or "Home",
            board=board.strip(),
            comments=comments.strip(),
            players=players,
            status=status,
            started_at=started_at,
            duration_min=duration_min,
            created_at=now_iso,
            updated_at=now_iso,
        )
        stored = self.repo.put_session(session)
        self.repo.set_active_session_id(user_id, stored.session_id)
        if stored.status == "RUNNING":
            stored = self._maybe_notify_play_started(stored)
        return stored

    def create_session_for_game(
        self,
        user_id: str,
        game: GameRecord,
        *,
        player_ids: list[str] | None = None,
        location: str = "Home",
        board: str = "",
        comments: str = "",
        mode: SessionStartMode = "stage",
    ) -> PlaySession:
        """Create a play session for an existing library game."""
        return self._create_session_record(
            user_id=user_id,
            game_id=game.game_id,
            game_name=game.name,
            bgg_id=game.bgg_id,
            source_game_id=game.source_game_id,
            image_url=game.image_url,
            thumbnail_url=game.thumbnail_url,
            highest_wins=game.highest_wins,
            no_points=game.no_points,
            player_ids=player_ids,
            location=location,
            board=board,
            comments=comments,
            mode=mode,
        )

    def create_adhoc_session(
        self,
        user_id: str,
        *,
        game_name: str,
        bgg_id: int | None = None,
        highest_wins: bool = True,
        no_points: bool = False,
        image_url: str | None = None,
        thumbnail_url: str | None = None,
        player_ids: list[str] | None = None,
        location: str = "Home",
        board: str = "",
        comments: str = "",
        mode: SessionStartMode = "stage",
        add_to_library: bool = False,
        shelf_id: str | None = None,
    ) -> PlaySession:
        """Create a tagless/ad-hoc play session, optionally saving the game to the library."""
        clean_name = game_name.strip()
        if not clean_name:
            raise ValueError("Game name is required.")

        game_id: str | None = None
        if add_to_library:
            created = RegistrationService(self.repo).create_game(
                name=clean_name,
                bgg_id=bgg_id,
                shelf_id=shelf_id,
                highest_wins=highest_wins,
                no_points=no_points,
            )
            if image_url or thumbnail_url:
                created = self.repo.put_game(
                    created.model_copy(
                        update={
                            "image_url": image_url or thumbnail_url,
                            "thumbnail_url": thumbnail_url,
                        }
                    )
                )
            game_id = created.game_id
            source_game_id = created.source_game_id
        else:
            source_game_id = f"bgg-{bgg_id}" if bgg_id else f"adhoc-{_slugify(clean_name)}"

        return self._create_session_record(
            user_id=user_id,
            game_id=game_id,
            game_name=clean_name,
            bgg_id=bgg_id,
            source_game_id=source_game_id,
            image_url=image_url,
            thumbnail_url=thumbnail_url,
            highest_wins=highest_wins,
            no_points=no_points,
            player_ids=player_ids,
            location=location,
            board=board,
            comments=comments,
            mode=mode,
        )

    # ------------------------------------------------------------------
    # Table Action & Timer State Transitions
    # ------------------------------------------------------------------

    def handle_table_start(
        self,
        user_id: str,
        *,
        location: str | None = None,
    ) -> tuple[str, PlaySession | None]:
        """Start or resume the active session timer when Table Start is tapped."""
        session = self.repo.get_active_session(user_id)
        if session is None:
            return ("NO_SESSION", None)

        clean_location = location.strip() if location and location.strip() else None
        now = self.clock()
        if session.status == "STAGED":
            updates: dict[str, object] = {
                "status": "RUNNING",
                "started_at": now,
                "paused_at": None,
                "ended_at": None,
            }
            if clean_location:
                updates["location"] = clean_location
            updated = self.repo.put_session(session.model_copy(update=updates))
            updated = self._maybe_notify_play_started(updated)
            return ("STARTED", updated)

        if session.status == "PAUSED":
            paused_delta = max(0, now - (session.paused_at or now))
            updates = {
                "status": "RUNNING",
                "paused_at": None,
                "paused_seconds": session.paused_seconds + paused_delta,
            }
            if clean_location:
                updates["location"] = clean_location
            updated = self.repo.put_session(session.model_copy(update=updates))
            updated = self._maybe_notify_play_started(updated)
            return ("RESUMED", updated)

        if session.status == "SCORING":
            if clean_location and session.location != clean_location:
                self.repo.put_session(session.model_copy(update={"location": clean_location}))
            updated = self.resume_session(session.session_id)
            return ("RESUMED", updated)

        if session.status == "RUNNING":
            if clean_location and session.location != clean_location:
                session = self.repo.put_session(
                    session.model_copy(update={"location": clean_location})
                )
            return ("ALREADY_RUNNING", session)

        return ("NO_SESSION", None)

    def handle_table_end(self, user_id: str) -> tuple[str, PlaySession | None]:
        """Stop the active session timer and move to SCORING when Table End is tapped."""
        session = self.repo.get_active_session(user_id)
        if session is None:
            return ("NO_SESSION", None)

        now = self.clock()
        if session.status == "SCORING":
            return ("ALREADY_SCORING", session)

        if session.status == "STAGED":
            updated = self.repo.put_session(
                session.model_copy(
                    update={
                        "status": "SCORING",
                        "ended_at": now,
                        "duration_min": 0,
                    }
                )
            )
            return ("STOPPED_WITHOUT_START", updated)

        if session.status in {"RUNNING", "PAUSED"}:
            paused_seconds = session.paused_seconds
            if session.status == "PAUSED" and session.paused_at is not None:
                paused_seconds += max(0, now - session.paused_at)

            stopped = session.model_copy(
                update={
                    "status": "SCORING",
                    "paused_at": None,
                    "paused_seconds": paused_seconds,
                    "ended_at": now,
                }
            )
            elapsed = self.compute_elapsed_seconds(stopped, now)
            duration_min = self.compute_duration_minutes(elapsed)
            updated = self.repo.put_session(
                stopped.model_copy(update={"duration_min": duration_min})
            )
            return ("STOPPED", updated)

        return ("NO_SESSION", None)

    def start_session(self, session_id: str) -> PlaySession:
        session = self.repo.get_session(session_id)
        if session is None:
            raise ValueError(f"Session not found: {session_id}")
        if session.status in {"COMPLETED", "CANCELLED"}:
            raise ValueError(f"Cannot start session in {session.status} state.")
        if session.status == "RUNNING":
            return session
        if session.status in {"PAUSED", "SCORING"}:
            return self.resume_session(session_id)
        started = self.repo.put_session(
            session.model_copy(
                update={
                    "status": "RUNNING",
                    "started_at": self.clock(),
                    "paused_at": None,
                    "ended_at": None,
                }
            )
        )
        return self._maybe_notify_play_started(started)

    def pause_session(self, session_id: str) -> PlaySession:
        session = self.repo.get_session(session_id)
        if session is None:
            raise ValueError(f"Session not found: {session_id}")
        if session.status == "PAUSED":
            return session
        if session.status != "RUNNING":
            raise ValueError(f"Cannot pause session in {session.status} state.")
        return self.repo.put_session(
            session.model_copy(update={"status": "PAUSED", "paused_at": self.clock()})
        )

    def resume_session(self, session_id: str) -> PlaySession:
        session = self.repo.get_session(session_id)
        if session is None:
            raise ValueError(f"Session not found: {session_id}")
        if session.status == "RUNNING":
            return session
        if session.status in {"COMPLETED", "CANCELLED"}:
            raise ValueError(f"Cannot resume session in {session.status} state.")

        now = self.clock()
        if session.status == "STAGED" or session.started_at is None:
            resumed = self.repo.put_session(
                session.model_copy(
                    update={
                        "status": "RUNNING",
                        "started_at": now,
                        "paused_at": None,
                        "paused_seconds": 0,
                        "ended_at": None,
                    }
                )
            )
            return self._maybe_notify_play_started(resumed)

        if session.status == "PAUSED":
            paused_delta = max(0, now - (session.paused_at or now))
        else:  # SCORING
            paused_delta = max(0, now - (session.ended_at or now))

        resumed = self.repo.put_session(
            session.model_copy(
                update={
                    "status": "RUNNING",
                    "paused_at": None,
                    "ended_at": None,
                    "paused_seconds": session.paused_seconds + paused_delta,
                }
            )
        )
        return self._maybe_notify_play_started(resumed)

    def stop_session(self, session_id: str) -> PlaySession:
        session = self.repo.get_session(session_id)
        if session is None:
            raise ValueError(f"Session not found: {session_id}")
        if session.status == "SCORING":
            return session
        if session.status in {"COMPLETED", "CANCELLED"}:
            raise ValueError(f"Cannot stop session in {session.status} state.")

        now = self.clock()
        if session.status == "STAGED":
            return self.repo.put_session(
                session.model_copy(
                    update={
                        "status": "SCORING",
                        "ended_at": now,
                        "duration_min": 0,
                    }
                )
            )

        paused_seconds = session.paused_seconds
        if session.status == "PAUSED" and session.paused_at is not None:
            paused_seconds += max(0, now - session.paused_at)

        stopped = session.model_copy(
            update={
                "status": "SCORING",
                "paused_at": None,
                "paused_seconds": paused_seconds,
                "ended_at": now,
            }
        )
        elapsed = self.compute_elapsed_seconds(stopped, now)
        duration_min = self.compute_duration_minutes(elapsed)
        return self.repo.put_session(stopped.model_copy(update={"duration_min": duration_min}))

    def cancel_session(self, session_id: str, user_id: str) -> PlaySession:
        session = self.repo.get_session(session_id)
        if session is None:
            raise ValueError(f"Session not found: {session_id}")
        if session.status == "COMPLETED":
            raise ValueError("Cannot cancel an already completed session.")
        updated = self.repo.put_session(session.model_copy(update={"status": "CANCELLED"}))
        if self.repo.get_active_session_id(user_id) == session_id:
            self.repo.clear_active_session_id(user_id)
        return updated

    def delete_session(self, session_id: str, user_id: str) -> PlaySession | None:
        """Delete a play session, recalculate affected stats, and delete its Discord message."""
        deleted = self.repo.delete_session(session_id)
        if deleted is None:
            return None

        if self.repo.get_active_session_id(user_id) == session_id:
            self.repo.clear_active_session_id(user_id)

        if deleted.status == "COMPLETED":
            remaining = self.repo.list_sessions(status="COMPLETED")
            if deleted.game_id:
                game = self.repo.get_game(deleted.game_id)
                if game is not None:
                    game_plays = [s for s in remaining if s.game_id == game.game_id]
                    last_played = max(
                        (s.completed_at or s.created_at for s in game_plays),
                        default=None,
                    )
                    new_count = max(len(game_plays), max(0, game.play_count - 1))
                    self.repo.put_game(
                        game.model_copy(
                            update={
                                "play_count": new_count,
                                "last_played_at": last_played,
                            }
                        )
                    )

            seen_player_ids = {p.player_id for p in deleted.players if p.player_id}
            for pid in seen_player_ids:
                player = self.repo.get_player(pid)
                if player is None:
                    continue
                player_plays = [
                    s for s in remaining if any(p.player_id == pid for p in s.players)
                ]
                last_played = max(
                    (s.completed_at or s.created_at for s in player_plays),
                    default=None,
                )
                new_count = max(len(player_plays), max(0, player.play_count - 1))
                self.repo.put_player(
                    player.model_copy(
                        update={
                            "play_count": new_count,
                            "last_played_at": last_played,
                        }
                    )
                )

        if self.notifier is not None and deleted.discord_message_id:
            try:
                self.notifier.delete_play_message(deleted)
            except Exception as exc:
                logger.warning("Play delete Discord cleanup failed: %s", type(exc).__name__)

        return deleted

    # ------------------------------------------------------------------
    # In-Session Player Adjustments
    # ------------------------------------------------------------------

    def add_player_to_session(
        self,
        session_id: str,
        *,
        player_id: str | None = None,
        guest_name: str | None = None,
    ) -> PlaySession:
        session = self.repo.get_session(session_id)
        if session is None:
            raise ValueError(f"Session not found: {session_id}")
        if session.status in {"COMPLETED", "CANCELLED"}:
            raise ValueError(f"Cannot edit players on {session.status} session.")

        players = list(session.players)
        if player_id:
            player = self.repo.get_player(player_id)
            if player is None:
                raise ValueError(f"Player not found: {player_id}")
            if any(p.player_id == player.player_id for p in players):
                return session
            players.append(
                SessionPlayer(
                    player_id=player.player_id,
                    name=player.name,
                    source_player_id=player.source_player_id,
                )
            )
        else:
            clean_guest = (guest_name or "").strip()
            if not clean_guest:
                raise ValueError("Player selection or guest name is required.")
            players.append(
                SessionPlayer(
                    player_id=None,
                    name=clean_guest,
                    source_player_id=str(uuid.uuid4()),
                )
            )

        return self.repo.put_session(session.model_copy(update={"players": players}))

    def remove_player_from_session(self, session_id: str, index: int) -> PlaySession:
        session = self.repo.get_session(session_id)
        if session is None:
            raise ValueError(f"Session not found: {session_id}")
        if session.status in {"COMPLETED", "CANCELLED"}:
            raise ValueError(f"Cannot edit players on {session.status} session.")
        if index < 0 or index >= len(session.players):
            raise ValueError("Player index out of range.")
        players = [p for i, p in enumerate(session.players) if i != index]
        return self.repo.put_session(session.model_copy(update={"players": players}))

    def set_session_players(
        self,
        session_id: str,
        *,
        player_ids: list[str],
        keep_guest_source_ids: list[str] | None = None,
        inline_player_name: str | None = None,
    ) -> PlaySession:
        """Replace saved/guest players on an open session from checkbox selections."""
        session = self.repo.get_session(session_id)
        if session is None:
            raise ValueError(f"Session not found: {session_id}")
        if session.status in {"COMPLETED", "CANCELLED"}:
            raise ValueError(f"Cannot edit players on {session.status} session.")

        selected_ids = [pid.strip() for pid in player_ids if pid and pid.strip()]
        clean_inline = (inline_player_name or "").strip()
        if clean_inline:
            created = self.create_player(clean_inline)
            if created.player_id not in selected_ids:
                selected_ids.append(created.player_id)

        existing_by_id = {p.player_id: p for p in session.players if p.player_id}
        all_saved = {p.player_id: p for p in self.repo.list_players(include_inactive=False)}

        updated_players: list[SessionPlayer] = []
        seen_ids: set[str] = set()
        for pid in selected_ids:
            if pid in seen_ids:
                continue
            seen_ids.add(pid)
            if pid in existing_by_id:
                updated_players.append(existing_by_id[pid])
                continue
            saved = all_saved.get(pid) or self.repo.get_player(pid)
            if saved is not None:
                updated_players.append(
                    SessionPlayer(
                        player_id=saved.player_id,
                        name=saved.name,
                        source_player_id=saved.source_player_id,
                    )
                )

        keep_guests = set(keep_guest_source_ids) if keep_guest_source_ids is not None else None
        for existing in session.players:
            if existing.player_id is not None:
                continue
            if keep_guests is None or existing.source_player_id in keep_guests:
                updated_players.append(existing)

        return self.repo.put_session(session.model_copy(update={"players": updated_players}))

    # ------------------------------------------------------------------
    # Completion, Ranking & BG Stats Handoff
    # ------------------------------------------------------------------

    @staticmethod
    def _rank_and_resolve_winners(
        entries: list[SessionPlayer],
        *,
        highest_wins: bool,
        no_points: bool,
        winner_override: bool | None = None,
    ) -> list[SessionPlayer]:
        cleaned: list[SessionPlayer] = []
        for entry in entries:
            clean_name = entry.name.strip()
            if not clean_name:
                continue
            cleaned.append(
                entry.model_copy(
                    update={
                        "name": clean_name,
                        "score": None if no_points else _clean_score(entry.score),
                        "role": entry.role.strip(),
                        "team": entry.team.strip() if entry.team else None,
                    }
                )
            )

        scored = [(i, p.score) for i, p in enumerate(cleaned) if p.score is not None]
        if scored and not no_points:
            scored_sorted = sorted(
                scored,
                key=lambda item: float(item[1]),  # type: ignore[arg-type]
                reverse=highest_wins,
            )
            ranks: dict[int, int] = {}
            prev_score: int | float | None = None
            current_rank = 0
            for pos, (idx, score_val) in enumerate(scored_sorted, start=1):
                if prev_score is None or score_val != prev_score:
                    current_rank = pos
                    prev_score = score_val
                ranks[idx] = current_rank

            if winner_override is True:
                use_manual = True
            elif winner_override is False:
                use_manual = False
            else:
                use_manual = any(p.winner for p in cleaned)
            final_players: list[SessionPlayer] = []
            for idx, p in enumerate(cleaned):
                rank_val = ranks.get(idx)
                winner_val = p.winner if use_manual else (rank_val == 1)
                final_players.append(p.model_copy(update={"rank": rank_val, "winner": winner_val}))
            return final_players

        return [p.model_copy(update={"rank": None}) for p in cleaned]

    def complete_session(
        self,
        session_id: str,
        user_id: str,
        *,
        player_entries: list[SessionPlayer],
        duration_min: int | None = None,
        location: str | None = None,
        board: str = "",
        comments: str = "",
        winner_override: bool | None = None,
    ) -> PlaySession:
        """Finalize scores, compute ranks/winners, persist play, and update stats."""
        session = self.repo.get_session(session_id)
        if session is None:
            raise ValueError(f"Session not found: {session_id}")
        if session.status == "CANCELLED":
            raise ValueError("Cannot complete a cancelled session.")

        now = self.clock()
        now_iso = utc_now_iso()
        play_date = session.play_date or datetime.fromtimestamp(now, UTC).strftime(
            "%Y-%m-%d %H:%M:%S"
        )

        resolved_duration = duration_min
        if resolved_duration is None:
            if session.duration_min is not None:
                resolved_duration = session.duration_min
            elif session.started_at is not None:
                elapsed = self.compute_elapsed_seconds(session, now)
                resolved_duration = self.compute_duration_minutes(elapsed)
            else:
                resolved_duration = 0
        if resolved_duration < 0:
            raise ValueError("Duration cannot be negative.")

        ranked_players = self._rank_and_resolve_winners(
            player_entries,
            highest_wins=session.highest_wins,
            no_points=session.no_points,
            winner_override=winner_override,
        )

        was_already_completed = session.status == "COMPLETED"
        ended_at = (
            session.ended_at
            if session.ended_at is not None
            else (now if session.started_at is not None else None)
        )

        completed = self.repo.put_session(
            session.model_copy(
                update={
                    "status": "COMPLETED",
                    "players": ranked_players,
                    "duration_min": resolved_duration,
                    "location": (location.strip() if location is not None else session.location)
                    or "Home",
                    "board": board.strip(),
                    "comments": comments.strip(),
                    "paused_at": None,
                    "ended_at": ended_at,
                    "play_date": play_date,
                    "completed_at": session.completed_at or now_iso,
                }
            )
        )

        if self.repo.get_active_session_id(user_id) == session_id:
            self.repo.clear_active_session_id(user_id)

        if not was_already_completed:
            played_ts = completed.completed_at or now_iso
            if completed.game_id:
                self.repo.increment_game_play_stats(completed.game_id, played_ts)
            seen_player_ids: set[str] = set()
            for entry in ranked_players:
                if entry.player_id and entry.player_id not in seen_player_ids:
                    seen_player_ids.add(entry.player_id)
                    self.repo.increment_player_play_stats(entry.player_id, played_ts)
            completed = self._maybe_notify_play_ended(completed)

        return completed

    def mark_bgstats_pushed(self, session_id: str) -> PlaySession:
        session = self.repo.get_session(session_id)
        if session is None:
            raise ValueError(f"Session not found: {session_id}")
        return self.repo.put_session(
            session.model_copy(update={"bgstats_pushed_at": utc_now_iso()})
        )

    def build_bgstats_payload(self, session: PlaySession) -> BgStatsPlayPayload:
        play_date = session.play_date or datetime.fromtimestamp(self.clock(), UTC).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        duration = (
            session.duration_min if (session.duration_min and session.duration_min > 0) else None
        )
        players = [
            BgStatsPlayer(
                name=p.name,
                sourcePlayerId=p.source_player_id,
                startPlayer=p.start_player,
                winner=p.winner,
                score=_clean_score(p.score),
                rank=p.rank,
                role=p.role,
                team=p.team,
            )
            for p in session.players
        ]
        return BgStatsPlayPayload(
            sourcePlayId=session.session_id,
            playDate=play_date,
            durationMin=duration,
            comments=session.comments,
            board=session.board,
            location=session.location or "Home",
            game=BgStatsGame(
                name=session.game_name,
                sourceGameId=session.source_game_id,
                bggId=session.bgg_id,
                highestWins=session.highest_wins,
                noPoints=session.no_points,
            ),
            players=players,
        )

    def build_bgstats_urls(self, session: PlaySession) -> tuple[str, str]:
        """Return `(universal_https_url, bgstats_scheme_url)` for `createPlay.html`."""
        payload = self.build_bgstats_payload(session)
        return (
            build_create_play_url(payload, use_custom_scheme=False),
            build_create_play_url(payload, use_custom_scheme=True),
        )
