"""FastAPI application for NFC tag routing, mobile landing pages, and JSON APIs."""

from __future__ import annotations

import csv
import io
import time
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from bgstats_nfc.config import SecretResolver, Settings
from bgstats_nfc.models import ActionType, GameRecord, normalize_tag_id
from bgstats_nfc.repo import NfcRepository
from bgstats_nfc.services.bgg import BggClient, BggSearchResult
from bgstats_nfc.services.bgstats import build_add_play_url, build_bgg_game_url
from bgstats_nfc.services.registration import RegistrationService
from bgstats_nfc.services.sheets_sync import SheetsSyncService
from bgstats_nfc.services.tap_router import TapRouter
from bgstats_nfc.web.auth import (
    COOKIE_NAME,
    DEFAULT_COOKIE_TTL_SECONDS,
    AuthRequiredError,
    create_auth_cookie,
    is_safe_redirect,
    verify_bearer_or_token,
    verify_owner_request,
)

_WEB_DIR = Path(__file__).resolve().parent
_TEMPLATES_DIR = _WEB_DIR / "templates"
_STATIC_DIR = _WEB_DIR / "static"

THEME_COOKIE_NAME = "bgstats_nfc_theme"
DEFAULT_THEME = "cyberpunk"
THEME_OPTIONS: list[dict[str, str]] = [
    {
        "id": "cyberpunk",
        "name": "Cyberpunk HUD",
        "description": "Neon cyan & magenta arcade terminal with cyber grid.",
    },
    {
        "id": "8bit",
        "name": "8-Bit Retro",
        "description": "Classic console RPG frames, hard pixel shadows & gold coin buttons.",
    },
    {
        "id": "classic",
        "name": "Classic Dark",
        "description": "Clean rounded slate UI without scanlines or neon glow.",
    },
]
_VALID_THEME_IDS = {opt["id"] for opt in THEME_OPTIONS}


def _current_theme(request: Request) -> str:
    candidate = request.cookies.get(THEME_COOKIE_NAME, "")
    return candidate if candidate in _VALID_THEME_IDS else DEFAULT_THEME


class ProvisionTagsRequest(BaseModel):
    count: int = Field(default=1, ge=1, le=500)
    batch_id: str | None = None


def _parse_optional_int(raw: str | None, field_name: str) -> int | None:
    if raw is None:
        return None
    stripped = raw.strip()
    if not stripped:
        return None
    try:
        value = int(stripped)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"{field_name} must be an integer.") from exc
    if value <= 0:
        raise HTTPException(status_code=400, detail=f"{field_name} must be a positive integer.")
    return value


def _parse_optional_str(raw: str | None) -> str | None:
    if raw is None:
        return None
    stripped = raw.strip()
    return stripped or None


def create_app(
    settings: Settings | None = None,
    repo: NfcRepository | None = None,
    sheets_sync: SheetsSyncService | None = None,
    secret_resolver: SecretResolver | None = None,
    bgg_client: BggClient | None = None,
) -> FastAPI:
    """Create configured FastAPI app with injectable repo and sheets service."""
    cfg = settings or Settings()
    resolver = secret_resolver or SecretResolver(region=cfg.aws_region)
    active_repo = repo or NfcRepository.from_table_name(cfg.table_name, region=cfg.aws_region)
    active_sheets = sheets_sync or SheetsSyncService(
        repo=active_repo,
        sheet_id=cfg.get_google_sheet_id(resolver),
        service_account_json=cfg.get_google_service_account_json(resolver),
    )
    active_bgg = bgg_client or BggClient(
        token_provider=lambda: cfg.get_bgg_api_token(resolver),
    )

    app = FastAPI(title="BG Stats NFC Control", version="0.1.0")
    app.state.settings = cfg
    app.state.repo = active_repo
    app.state.sheets_sync = active_sheets
    app.state.resolver = resolver
    app.state.bgg_client = active_bgg

    app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")
    templates = Jinja2Templates(
        directory=str(_TEMPLATES_DIR),
        context_processors=[lambda req: {"theme": _current_theme(req)}],
    )

    def require_owner(request: Request) -> None:
        if not verify_owner_request(
            request,
            cfg,
            resolver,
            session_version_provider=active_repo.get_session_version,
        ):
            raise AuthRequiredError()

    @app.exception_handler(AuthRequiredError)
    async def auth_required_handler(request: Request, _exc: AuthRequiredError) -> Response:
        if request.url.path.startswith("/api/"):
            return JSONResponse(status_code=401, content={"detail": "Unauthorized"})
        return templates.TemplateResponse(
            request=request,
            name="unauthorized.html",
            context={"title": "Device Not Paired"},
            status_code=401,
        )

    def _router() -> TapRouter:
        return TapRouter(
            repo=active_repo,
            shelf_timeout_seconds=cfg.shelf_mode_timeout_seconds,
        )

    def _registration() -> RegistrationService:
        return RegistrationService(repo=active_repo)

    def _tag_url(tag_id: str) -> str:
        return f"{cfg.base_url.rstrip('/')}/t/{tag_id}"

    def _active_shelf_mode():
        return active_repo.get_shelf_mode(cfg.default_user_id)

    def _ensure_game_artwork(game: GameRecord) -> GameRecord:
        if not game.bgg_id or game.image_url:
            return game
        artwork = active_bgg.get_game_artwork(game.bgg_id)
        if artwork is None or not (artwork.image_url or artwork.thumbnail_url):
            return game
        return active_repo.put_game(
            game.model_copy(
                update={
                    "image_url": artwork.image_url or artwork.thumbnail_url,
                    "thumbnail_url": artwork.thumbnail_url or game.thumbnail_url,
                }
            )
        )

    # ------------------------------------------------------------------
    # Public health & device pairing
    # ------------------------------------------------------------------

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/auth/setup")
    def auth_setup(
        request: Request,
        token: str = Query(default=""),
        next: str = Query(default="/"),
    ) -> Response:
        secret = cfg.get_owner_api_token(resolver)
        if not secret or not verify_bearer_or_token(token, secret):
            return templates.TemplateResponse(
                request=request,
                name="unauthorized.html",
                context={
                    "title": "Invalid Setup Token",
                    "error": "Setup token was missing or invalid.",
                },
                status_code=401,
            )

        target = next if is_safe_redirect(next) else "/"
        session_version = active_repo.get_session_version()
        resp = RedirectResponse(url=target, status_code=303)
        resp.set_cookie(
            key=COOKIE_NAME,
            value=create_auth_cookie(secret, session_version=session_version),
            max_age=DEFAULT_COOKIE_TTL_SECONDS,
            httponly=True,
            secure=cfg.cookie_secure,
            samesite="lax",
            path="/",
        )
        return resp

    # ------------------------------------------------------------------
    # HTML Pages (Owner Authenticated)
    # ------------------------------------------------------------------

    @app.get("/", response_class=HTMLResponse, dependencies=[Depends(require_owner)])
    def home(
        request: Request,
        shelf: str | None = Query(default=None),
        q: str | None = Query(default=None),
    ) -> HTMLResponse:
        shelves = active_repo.list_shelves()
        games = active_repo.list_games()
        selected_shelf = _parse_optional_str(shelf)
        search_query = _parse_optional_str(q)
        if selected_shelf == "__unassigned__":
            filtered_games = [g for g in games if not g.shelf_id]
        elif selected_shelf:
            filtered_games = [g for g in games if g.shelf_id == selected_shelf]
        else:
            filtered_games = games

        if search_query:
            q_lower = search_query.lower()
            filtered_games = [
                g
                for g in filtered_games
                if q_lower in g.name.lower()
                or (g.bgg_id is not None and q_lower in str(g.bgg_id))
            ]

        shelf_mode = _active_shelf_mode()
        return templates.TemplateResponse(
            request=request,
            name="home.html",
            context={
                "title": "BG Stats NFC Control",
                "shelf_mode": shelf_mode,
                "shelves": shelves,
                "games": filtered_games,
                "all_games_count": len(games),
                "selected_shelf": selected_shelf,
                "search_query": search_query or "",
                "now_epoch": int(time.time()),
            },
        )

    @app.get("/settings", response_class=HTMLResponse, dependencies=[Depends(require_owner)])
    def settings_page(
        request: Request,
        saved: bool = Query(default=False),
    ) -> HTMLResponse:
        return templates.TemplateResponse(
            request=request,
            name="settings.html",
            context={
                "title": "Settings",
                "themes": THEME_OPTIONS,
                "saved": saved,
                "shelf_mode": _active_shelf_mode(),
            },
        )

    @app.post("/settings/theme", dependencies=[Depends(require_owner)])
    def update_theme_submit(theme: str = Form(default=DEFAULT_THEME)) -> RedirectResponse:
        chosen = theme.strip().lower()
        if chosen not in _VALID_THEME_IDS:
            raise HTTPException(status_code=400, detail="Unsupported theme selection.")
        resp = RedirectResponse(url="/settings?saved=1", status_code=303)
        resp.set_cookie(
            key=THEME_COOKIE_NAME,
            value=chosen,
            max_age=DEFAULT_COOKIE_TTL_SECONDS,
            httponly=True,
            secure=cfg.cookie_secure,
            samesite="lax",
            path="/",
        )
        return resp

    @app.get("/debug", response_class=HTMLResponse, dependencies=[Depends(require_owner)])
    def debug_page(
        request: Request,
        status: str | None = Query(default=None),
    ) -> HTMLResponse:
        unregistered_tags = [t for t in active_repo.list_tags() if t.status == "UNREGISTERED"]
        return templates.TemplateResponse(
            request=request,
            name="debug.html",
            context={
                "title": "Debug Tools",
                "unregistered_count": len(unregistered_tags),
                "status_message": _parse_optional_str(status),
                "shelf_mode": _active_shelf_mode(),
            },
        )

    @app.post("/debug/clear-unregistered-tags", dependencies=[Depends(require_owner)])
    def debug_clear_unregistered_tags(
        batch_id: str | None = Form(default=None),
    ) -> RedirectResponse:
        clean_batch = _parse_optional_str(batch_id)
        deleted = active_repo.delete_unregistered_tags(batch_id=clean_batch)
        noun = "tag" if deleted == 1 else "tags"
        if clean_batch:
            msg = f"Cleared {deleted} unregistered {noun} from batch {clean_batch}."
        else:
            msg = f"Cleared {deleted} unregistered {noun}."
        return RedirectResponse(
            url=f"/debug?{urlencode({'status': msg})}",
            status_code=303,
        )

    @app.post("/debug/logout-all-devices", dependencies=[Depends(require_owner)])
    def debug_logout_all_devices(
        confirm_phrase: str = Form(default=""),
    ) -> RedirectResponse:
        if confirm_phrase.strip().upper() != "LOG OUT":
            raise HTTPException(
                status_code=400,
                detail='Confirmation phrase must be "LOG OUT".',
            )
        active_repo.rotate_session_version()
        resp = RedirectResponse(url="/", status_code=303)
        resp.delete_cookie(key=COOKIE_NAME, path="/")
        return resp

    @app.get("/t/{tag_id}", dependencies=[Depends(require_owner)])
    def tap_tag(tag_id: str) -> RedirectResponse:
        try:
            result = _router().handle_tap(tag_id, cfg.default_user_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return RedirectResponse(url=result.redirect_url, status_code=303)

    @app.get(
        "/register/{tag_id}",
        response_class=HTMLResponse,
        dependencies=[Depends(require_owner)],
    )
    def register_page(
        request: Request,
        tag_id: str,
        tab: str = Query(default="game"),
    ) -> HTMLResponse:
        try:
            normalized = normalize_tag_id(tag_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        existing_tag = active_repo.get_tag(normalized)
        if existing_tag is None:
            existing_tag = active_repo.ensure_tag_provisioned(normalized)
        shelves = active_repo.list_shelves()
        untagged_games = [g for g in active_repo.list_games() if not g.tag_id]
        return templates.TemplateResponse(
            request=request,
            name="register.html",
            context={
                "title": f"Register Tag {normalized}",
                "tag_id": normalized,
                "tag_url": _tag_url(normalized),
                "existing_tag": existing_tag,
                "shelves": shelves,
                "untagged_games": untagged_games,
                "active_tab": tab if tab in {"game", "shelf", "action"} else "game",
                "shelf_mode": _active_shelf_mode(),
            },
        )

    @app.post("/register/{tag_id}/game", dependencies=[Depends(require_owner)])
    def register_game_submit(
        tag_id: str,
        name: str = Form(default=""),
        bgg_id: str | None = Form(default=None),
        shelf_id: str | None = Form(default=None),
        existing_game_id: str | None = Form(default=None),
        highest_wins: str | None = Form(default=None),
        no_points: str | None = Form(default=None),
        form_fields_present: str | None = Form(default=None),
    ) -> RedirectResponse:
        parsed_bgg_id = _parse_optional_int(bgg_id, "BGG ID")
        kwargs: dict[str, Any] = {
            "name": name,
            "existing_game_id": _parse_optional_str(existing_game_id),
            "highest_wins": highest_wins is not None,
            "no_points": no_points is not None,
            "update_scoring_flags": form_fields_present is not None,
        }
        if bgg_id is not None:
            kwargs["bgg_id"] = parsed_bgg_id
        if shelf_id is not None:
            kwargs["shelf_id"] = _parse_optional_str(shelf_id)
        try:
            game = _registration().register_game_tag(tag_id, **kwargs)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return RedirectResponse(url=f"/games/{game.game_id}", status_code=303)

    @app.post("/register/{tag_id}/shelf", dependencies=[Depends(require_owner)])
    def register_shelf_submit(
        tag_id: str,
        name: str = Form(default=""),
        room: str = Form(default=""),
        notes: str = Form(default=""),
        existing_shelf_id: str | None = Form(default=None),
    ) -> RedirectResponse:
        try:
            shelf = _registration().register_shelf_tag(
                tag_id,
                name=name,
                room=room,
                notes=notes,
                existing_shelf_id=_parse_optional_str(existing_shelf_id),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return RedirectResponse(url=f"/view/shelf/{shelf.shelf_id}", status_code=303)

    @app.post("/register/{tag_id}/action", dependencies=[Depends(require_owner)])
    def register_action_submit(
        tag_id: str,
        action_type: Annotated[ActionType, Form()],
    ) -> RedirectResponse:
        try:
            record = _registration().register_action_tag(tag_id, action_type=action_type)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return RedirectResponse(url=f"/view/action/{record.action_type}", status_code=303)

    @app.get(
        "/view/shelf-mode/{shelf_id}",
        response_class=HTMLResponse,
        dependencies=[Depends(require_owner)],
    )
    def view_shelf_mode(
        request: Request,
        shelf_id: str,
        status: str = Query(default="active"),
        count: int = Query(default=0),
        switched_from: str | None = Query(default=None),
    ) -> HTMLResponse:
        shelf = active_repo.get_shelf(shelf_id)
        if shelf is None:
            raise HTTPException(status_code=404, detail="Shelf not found")
        shelf_mode = _active_shelf_mode()
        return templates.TemplateResponse(
            request=request,
            name="shelf_mode.html",
            context={
                "title": f"Shelf Mode: {shelf.name}",
                "shelf": shelf,
                "status": status,
                "count": count,
                "switched_from": switched_from,
                "shelf_mode": shelf_mode,
                "now_epoch": int(time.time()),
            },
        )

    @app.post("/shelf-mode/exit", dependencies=[Depends(require_owner)])
    def exit_shelf_mode(next: str = Form(default="/")) -> RedirectResponse:
        active_repo.clear_shelf_mode(cfg.default_user_id)
        target = next if is_safe_redirect(next) else "/"
        return RedirectResponse(url=target, status_code=303)

    @app.get(
        "/view/shelved/{game_id}",
        response_class=HTMLResponse,
        dependencies=[Depends(require_owner)],
    )
    def view_shelved(
        request: Request,
        game_id: str,
        shelf: str | None = Query(default=None),
        prev_id: str | None = Query(default=None),
        prev_name: str | None = Query(default=None),
    ) -> HTMLResponse:
        game = active_repo.get_game(game_id)
        if game is None:
            raise HTTPException(status_code=404, detail="Game not found")
        game = _ensure_game_artwork(game)
        shelf_record = active_repo.get_shelf(shelf) if shelf else None
        shelf_mode = _active_shelf_mode()
        return templates.TemplateResponse(
            request=request,
            name="shelved.html",
            context={
                "title": f"Shelved: {game.name}",
                "game": game,
                "shelf": shelf_record,
                "prev_id": prev_id or "",
                "prev_name": prev_name or "",
                "shelf_mode": shelf_mode,
                "bgg_url": build_bgg_game_url(game.bgg_id) if game.bgg_id else None,
                "background_image_url": game.image_url or game.thumbnail_url,
                "now_epoch": int(time.time()),
            },
        )

    @app.get(
        "/view/shelf/{shelf_id}",
        response_class=HTMLResponse,
        dependencies=[Depends(require_owner)],
    )
    def view_shelf(request: Request, shelf_id: str) -> HTMLResponse:
        shelf = active_repo.get_shelf(shelf_id)
        if shelf is None:
            raise HTTPException(status_code=404, detail="Shelf not found")
        games = [g for g in active_repo.list_games() if g.shelf_id == shelf.shelf_id]
        return templates.TemplateResponse(
            request=request,
            name="shelf.html",
            context={
                "title": f"Shelf: {shelf.name}",
                "shelf": shelf,
                "games": games,
                "shelf_mode": _active_shelf_mode(),
            },
        )

    @app.get(
        "/view/action/{action_type}",
        response_class=HTMLResponse,
        dependencies=[Depends(require_owner)],
    )
    def view_action(request: Request, action_type: str) -> HTMLResponse:
        return templates.TemplateResponse(
            request=request,
            name="action.html",
            context={
                "title": f"Table Action: {action_type}",
                "action_type": action_type,
                "shelf_mode": _active_shelf_mode(),
            },
        )

    @app.get(
        "/games/new",
        response_class=HTMLResponse,
        dependencies=[Depends(require_owner)],
    )
    def new_game_page(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(
            request=request,
            name="new_game.html",
            context={
                "title": "Add Tagless Game",
                "shelves": active_repo.list_shelves(),
                "shelf_mode": _active_shelf_mode(),
            },
        )

    @app.post("/games/new", dependencies=[Depends(require_owner)])
    def new_game_submit(
        name: str = Form(default=""),
        bgg_id: str | None = Form(default=None),
        shelf_id: str | None = Form(default=None),
        highest_wins: str | None = Form(default=None),
        no_points: str | None = Form(default=None),
    ) -> RedirectResponse:
        parsed_bgg_id = _parse_optional_int(bgg_id, "BGG ID")
        try:
            game = _registration().create_game(
                name=name,
                bgg_id=parsed_bgg_id,
                shelf_id=_parse_optional_str(shelf_id),
                highest_wins=highest_wins is not None,
                no_points=no_points is not None,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return RedirectResponse(url=f"/games/{game.game_id}", status_code=303)

    @app.get(
        "/games/{game_id}",
        response_class=HTMLResponse,
        dependencies=[Depends(require_owner)],
    )
    def game_landing(request: Request, game_id: str) -> HTMLResponse:
        game = active_repo.get_game(game_id)
        if game is None:
            raise HTTPException(status_code=404, detail="Game not found")
        game = _ensure_game_artwork(game)
        shelves = active_repo.list_shelves()
        bgstats_universal = build_add_play_url(
            bgg_id=game.bgg_id,
            location=cfg.default_play_location,
            use_custom_scheme=False,
        )
        bgstats_scheme = build_add_play_url(
            bgg_id=game.bgg_id,
            location=cfg.default_play_location,
            use_custom_scheme=True,
        )
        return templates.TemplateResponse(
            request=request,
            name="game.html",
            context={
                "title": game.name,
                "game": game,
                "shelves": shelves,
                "bgstats_universal_url": bgstats_universal,
                "bgstats_scheme_url": bgstats_scheme,
                "bgg_url": build_bgg_game_url(game.bgg_id) if game.bgg_id else None,
                "background_image_url": game.image_url or game.thumbnail_url,
                "shelf_mode": _active_shelf_mode(),
            },
        )

    @app.post("/games/{game_id}/shelf", dependencies=[Depends(require_owner)])
    def update_game_shelf_submit(
        game_id: str,
        shelf_id: str | None = Form(default=None),
        next: str | None = Form(default=None),
    ) -> RedirectResponse:
        game = active_repo.get_game(game_id)
        if game is None:
            raise HTTPException(status_code=404, detail="Game not found")

        clean_shelf_id = _parse_optional_str(shelf_id)
        if clean_shelf_id:
            shelf = active_repo.get_shelf(clean_shelf_id)
            if shelf is None:
                raise HTTPException(status_code=404, detail="Shelf not found")
            active_repo.update_game_shelf(
                game_id=game.game_id,
                shelf_id=shelf.shelf_id,
                shelf_name=shelf.name,
                room=shelf.room,
            )
        else:
            active_repo.update_game_shelf(
                game_id=game.game_id,
                shelf_id=None,
                shelf_name=None,
                room=None,
            )

        target = next if (next and is_safe_redirect(next)) else f"/games/{game_id}"
        return RedirectResponse(url=target, status_code=303)

    @app.post("/games/{game_id}/edit", dependencies=[Depends(require_owner)])
    def edit_game_submit(
        game_id: str,
        name: Annotated[str, Form()],
        bgg_id: str | None = Form(default=None),
        highest_wins: str | None = Form(default=None),
        no_points: str | None = Form(default=None),
    ) -> RedirectResponse:
        game = active_repo.get_game(game_id)
        if game is None:
            raise HTTPException(status_code=404, detail="Game not found")

        clean_name = name.strip()
        if not clean_name:
            raise HTTPException(status_code=400, detail="Game name cannot be empty.")

        parsed_bgg_id = _parse_optional_int(bgg_id, "BGG ID")
        update_fields: dict[str, Any] = {
            "name": clean_name,
            "bgg_id": parsed_bgg_id,
            "highest_wins": highest_wins is not None,
            "no_points": no_points is not None,
        }
        if parsed_bgg_id != game.bgg_id:
            update_fields["image_url"] = None
            update_fields["thumbnail_url"] = None
        active_repo.put_game(game.model_copy(update=update_fields))
        return RedirectResponse(url=f"/games/{game_id}", status_code=303)

    def _render_provision_page(
        request: Request,
        *,
        sync_status: str | None = None,
        generated_tag_id: str | None = None,
        generated_url: str | None = None,
    ) -> HTMLResponse:
        all_tags = active_repo.list_tags()
        recent_tags = all_tags[:50]

        has_game_tags = any(
            t.status == "REGISTERED" and t.tag_type == "GAME" and t.entity_id
            for t in recent_tags
        )
        has_shelf_tags = any(
            t.status == "REGISTERED" and t.tag_type == "SHELF" and t.entity_id
            for t in recent_tags
        )
        games_by_id = (
            {g.game_id: g for g in active_repo.list_games()} if has_game_tags else {}
        )
        shelves_by_id = (
            {s.shelf_id: s for s in active_repo.list_shelves()} if has_shelf_tags else {}
        )

        tag_items: list[dict[str, Any]] = []
        for t in recent_tags:
            entity_name: str | None = None
            entity_url: str | None = None
            if t.status == "REGISTERED":
                if t.tag_type == "GAME" and t.entity_id and t.entity_id in games_by_id:
                    entity_name = games_by_id[t.entity_id].name
                    entity_url = f"/games/{t.entity_id}"
                elif t.tag_type == "SHELF" and t.entity_id and t.entity_id in shelves_by_id:
                    entity_name = shelves_by_id[t.entity_id].name
                    entity_url = f"/view/shelf/{t.entity_id}"
                elif t.tag_type == "ACTION" and t.action_type:
                    entity_name = t.action_type
                    entity_url = f"/view/action/{t.action_type}"
            tag_items.append(
                {
                    "tag": t,
                    "url": _tag_url(t.tag_id),
                    "entity_name": entity_name,
                    "entity_url": entity_url,
                }
            )

        return templates.TemplateResponse(
            request=request,
            name="provision.html",
            context={
                "title": "Provision NFC Tags",
                "tag_items": tag_items,
                "generated_tag_id": generated_tag_id,
                "generated_url": generated_url,
                "sync_status": sync_status,
                "shelf_mode": _active_shelf_mode(),
            },
        )

    @app.get(
        "/admin/provision",
        response_class=HTMLResponse,
        dependencies=[Depends(require_owner)],
    )
    def admin_provision_page(
        request: Request,
        sync_status: str | None = Query(default=None),
    ) -> HTMLResponse:
        return _render_provision_page(request, sync_status=sync_status)

    @app.post(
        "/admin/provision",
        response_class=HTMLResponse,
        dependencies=[Depends(require_owner)],
    )
    def admin_provision_submit(request: Request) -> HTMLResponse:
        generated = active_repo.generate_tag_ids(count=1)
        tag = generated[0]
        return _render_provision_page(
            request,
            generated_tag_id=tag.tag_id,
            generated_url=_tag_url(tag.tag_id),
        )

    @app.get("/admin/provision/export.csv", dependencies=[Depends(require_owner)])
    def admin_export_csv(batch_id: str | None = Query(default=None)) -> Response:
        selected_batch = _parse_optional_str(batch_id)
        tags = active_repo.list_tags(batch_id=selected_batch)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["tag_id", "url", "status", "tag_type", "batch_id", "created_at"])
        for t in tags:
            writer.writerow(
                [
                    t.tag_id,
                    _tag_url(t.tag_id),
                    t.status,
                    t.tag_type or "",
                    t.batch_id or "",
                    t.created_at,
                ]
            )
        filename = f"nfc-tags-{selected_batch or 'all'}.csv"
        return Response(
            content=buf.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.post("/admin/sync-sheets", dependencies=[Depends(require_owner)])
    def admin_sync_sheets() -> RedirectResponse:
        result = active_sheets.sync_all()
        if result.get("synced"):
            msg = f"Synced {result.get('games', 0)} games and {result.get('shelves', 0)} shelves."
        else:
            msg = f"Skipped: {result.get('reason', 'not configured')}"
        return RedirectResponse(
            url=f"/admin/provision?{urlencode({'sync_status': msg})}",
            status_code=303,
        )

    # ------------------------------------------------------------------
    # JSON APIs (for future iOS Shortcuts / Native App)
    # ------------------------------------------------------------------

    @app.get("/api/games", dependencies=[Depends(require_owner)])
    def api_list_games() -> dict[str, Any]:
        return {"games": [g.model_dump() for g in active_repo.list_games()]}

    @app.get("/api/bgg/search", dependencies=[Depends(require_owner)])
    def api_bgg_search(
        q: str = Query(default=""),
        limit: int = Query(default=10, ge=1, le=25),
    ) -> dict[str, Any]:
        clean = q.strip()
        if len(clean) < 2:
            return {"query": clean, "results": [], "warning": None}

        bgg_resp = active_bgg.search_games(clean, limit=limit)
        q_lower = clean.lower()
        local_matches = [
            g for g in active_repo.list_games() if q_lower in g.name.lower()
        ]
        untagged_matches = [g for g in local_matches if not g.tag_id]
        tagged_matches = [g for g in local_matches if g.tag_id]

        results: list[BggSearchResult] = []
        seen_bgg_ids: set[int] = set()
        seen_names: set[str] = set()

        def _append_local(game: GameRecord, *, has_tag: bool) -> None:
            if game.bgg_id is not None and game.bgg_id in seen_bgg_ids:
                return
            if game.bgg_id is None and game.name.lower() in seen_names:
                return
            if game.bgg_id is not None:
                seen_bgg_ids.add(game.bgg_id)
            seen_names.add(game.name.lower())
            results.append(
                BggSearchResult(
                    bgg_id=game.bgg_id,
                    name=game.name,
                    source="library",
                    game_id=game.game_id,
                    has_tag=has_tag,
                )
            )

        for game in untagged_matches:
            _append_local(game, has_tag=False)

        for bgg_item in bgg_resp.results:
            if bgg_item.bgg_id is not None and bgg_item.bgg_id in seen_bgg_ids:
                continue
            if bgg_item.bgg_id is None and bgg_item.name.lower() in seen_names:
                continue
            if bgg_item.bgg_id is not None:
                seen_bgg_ids.add(bgg_item.bgg_id)
            seen_names.add(bgg_item.name.lower())
            results.append(bgg_item)

        for game in tagged_matches:
            _append_local(game, has_tag=True)

        return {
            "query": clean,
            "results": [r.model_dump() for r in results[:limit]],
            "warning": bgg_resp.warning,
        }

    @app.get("/api/shelves", dependencies=[Depends(require_owner)])
    def api_list_shelves() -> dict[str, Any]:
        return {"shelves": [s.model_dump() for s in active_repo.list_shelves()]}

    @app.get("/api/state", dependencies=[Depends(require_owner)])
    def api_state() -> dict[str, Any]:
        shelf_mode = _active_shelf_mode()
        return {"shelf_mode": shelf_mode.model_dump() if shelf_mode else None}

    @app.post("/api/tags/provision", dependencies=[Depends(require_owner)])
    def api_provision_tags(body: ProvisionTagsRequest) -> dict[str, Any]:
        tags = active_repo.generate_tag_ids(
            count=body.count,
            batch_id=_parse_optional_str(body.batch_id),
        )
        return {
            "batch_id": tags[0].batch_id if tags else body.batch_id,
            "tags": [
                {
                    "tag_id": t.tag_id,
                    "url": _tag_url(t.tag_id),
                    "status": t.status,
                }
                for t in tags
            ],
        }

    @app.post("/api/tap/{tag_id}", dependencies=[Depends(require_owner)])
    def api_tap_tag(tag_id: str) -> dict[str, Any]:
        try:
            result = _router().handle_tap(tag_id, cfg.default_user_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "kind": result.kind,
            "tag_id": result.tag_id,
            "redirect_url": result.redirect_url,
            "message": result.message,
            "metadata": result.metadata,
        }

    @app.post("/api/sync-sheets", dependencies=[Depends(require_owner)])
    def api_sync_sheets() -> dict[str, Any]:
        return active_sheets.sync_all()

    return app
