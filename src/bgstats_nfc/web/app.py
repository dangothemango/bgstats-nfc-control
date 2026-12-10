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
from bgstats_nfc.models import ActionType, normalize_tag_id
from bgstats_nfc.repo import NfcRepository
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


class ProvisionTagsRequest(BaseModel):
    count: int = Field(default=10, ge=1, le=500)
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

    app = FastAPI(title="BG Stats NFC Control", version="0.1.0")
    app.state.settings = cfg
    app.state.repo = active_repo
    app.state.sheets_sync = active_sheets
    app.state.resolver = resolver

    app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")
    templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))

    def require_owner(request: Request) -> None:
        if not verify_owner_request(request, cfg, resolver):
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
        resp = RedirectResponse(url=target, status_code=303)
        resp.set_cookie(
            key=COOKIE_NAME,
            value=create_auth_cookie(secret),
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
    ) -> HTMLResponse:
        shelves = active_repo.list_shelves()
        games = active_repo.list_games()
        selected_shelf = _parse_optional_str(shelf)
        if selected_shelf == "__unassigned__":
            filtered_games = [g for g in games if not g.shelf_id]
        elif selected_shelf:
            filtered_games = [g for g in games if g.shelf_id == selected_shelf]
        else:
            filtered_games = games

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
                "now_epoch": int(time.time()),
            },
        )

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
        shelves = active_repo.list_shelves()
        games = active_repo.list_games()
        return templates.TemplateResponse(
            request=request,
            name="register.html",
            context={
                "title": f"Register Tag {normalized}",
                "tag_id": normalized,
                "tag_url": _tag_url(normalized),
                "existing_tag": existing_tag,
                "shelves": shelves,
                "games": games,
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
    ) -> RedirectResponse:
        parsed_bgg_id = _parse_optional_int(bgg_id, "BGG ID")
        try:
            game = _registration().register_game_tag(
                tag_id,
                name=name,
                bgg_id=parsed_bgg_id,
                shelf_id=_parse_optional_str(shelf_id),
                existing_game_id=_parse_optional_str(existing_game_id),
                highest_wins=highest_wins is not None,
                no_points=no_points is not None,
            )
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
        "/games/{game_id}",
        response_class=HTMLResponse,
        dependencies=[Depends(require_owner)],
    )
    def game_landing(request: Request, game_id: str) -> HTMLResponse:
        game = active_repo.get_game(game_id)
        if game is None:
            raise HTTPException(status_code=404, detail="Game not found")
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
        active_repo.put_game(
            game.model_copy(
                update={
                    "name": clean_name,
                    "bgg_id": parsed_bgg_id,
                    "highest_wins": highest_wins is not None,
                    "no_points": no_points is not None,
                }
            )
        )
        return RedirectResponse(url=f"/games/{game_id}", status_code=303)

    @app.get(
        "/admin/provision",
        response_class=HTMLResponse,
        dependencies=[Depends(require_owner)],
    )
    def admin_provision_page(
        request: Request,
        batch_id: str | None = Query(default=None),
        sync_status: str | None = Query(default=None),
    ) -> HTMLResponse:
        selected_batch = _parse_optional_str(batch_id)
        all_tags = active_repo.list_tags(batch_id=selected_batch)
        unregistered_tags = [t for t in all_tags if t.status == "UNREGISTERED"]
        tag_items = [{"tag": t, "url": _tag_url(t.tag_id)} for t in all_tags[:50]]
        unregistered_urls = [_tag_url(t.tag_id) for t in unregistered_tags]
        return templates.TemplateResponse(
            request=request,
            name="provision.html",
            context={
                "title": "Provision NFC Tags",
                "batch_id": selected_batch,
                "tag_items": tag_items,
                "unregistered_urls": unregistered_urls,
                "sync_status": sync_status,
                "shelf_mode": _active_shelf_mode(),
            },
        )

    @app.post("/admin/provision", dependencies=[Depends(require_owner)])
    def admin_provision_submit(
        count: int = Form(default=10),
        batch_id: str | None = Form(default=None),
    ) -> RedirectResponse:
        if count < 1 or count > 500:
            raise HTTPException(status_code=400, detail="count must be between 1 and 500")
        created = active_repo.provision_tags(
            count=count,
            batch_id=_parse_optional_str(batch_id),
        )
        created_batch = created[0].batch_id if created else ""
        query = urlencode({"batch_id": created_batch}) if created_batch else ""
        target = f"/admin/provision?{query}" if query else "/admin/provision"
        return RedirectResponse(url=target, status_code=303)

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

    @app.get("/api/shelves", dependencies=[Depends(require_owner)])
    def api_list_shelves() -> dict[str, Any]:
        return {"shelves": [s.model_dump() for s in active_repo.list_shelves()]}

    @app.get("/api/state", dependencies=[Depends(require_owner)])
    def api_state() -> dict[str, Any]:
        shelf_mode = _active_shelf_mode()
        return {"shelf_mode": shelf_mode.model_dump() if shelf_mode else None}

    @app.post("/api/tags/provision", dependencies=[Depends(require_owner)])
    def api_provision_tags(body: ProvisionTagsRequest) -> dict[str, Any]:
        tags = active_repo.provision_tags(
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
