"""FastAPI application for NFC tag routing, mobile landing pages, and JSON APIs."""

from __future__ import annotations

import csv
import hashlib
import io
import time
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from bgstats_nfc.config import SecretResolver, Settings
from bgstats_nfc.models import (
    ActionType,
    GameRecord,
    PlaySession,
    SessionPlayer,
    StreamTitleStyleGuide,
    normalize_tag_id,
)
from bgstats_nfc.repo import NfcRepository
from bgstats_nfc.services.ai_titles import (
    StreamTitleGenerator,
    TitleTaskDispatcher,
    filter_out_ai_titles,
)
from bgstats_nfc.services.bgg import BggClient, BggSearchResult
from bgstats_nfc.services.bgstats import build_add_play_url, build_bgg_game_url
from bgstats_nfc.services.discord import DiscordNotifier
from bgstats_nfc.services.registration import RegistrationService
from bgstats_nfc.services.session_service import SessionService, SessionStartMode
from bgstats_nfc.services.sheets_sync import SheetsSyncService
from bgstats_nfc.services.tap_router import TapRouter
from bgstats_nfc.services.twitch import TwitchClient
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


def _static_asset_version(filename: str) -> str:
    """Return a short content hash for cache-busting static asset URLs."""
    asset_path = _STATIC_DIR / filename
    try:
        return hashlib.sha256(asset_path.read_bytes()).hexdigest()[:12]
    except OSError:
        return "1"


class _VersionedStaticFiles(StaticFiles):
    """Serve static assets with immutable caching when ?v= is present, else no-cache."""

    async def get_response(self, path: str, scope: Any) -> Response:
        response = await super().get_response(path, scope)
        query_string = scope.get("query_string", b"")
        if b"v=" in query_string:
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            response.headers["Cache-Control"] = "no-cache"
        return response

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


class PlayerCreateRequest(BaseModel):
    name: str
    is_default: bool = False


class PlayerUpdateRequest(BaseModel):
    name: str | None = None
    is_default: bool | None = None
    active: bool | None = None


class SessionCreateRequest(BaseModel):
    game_id: str | None = None
    game_name: str | None = None
    bgg_id: int | None = None
    highest_wins: bool = True
    no_points: bool = False
    add_to_library: bool = False
    shelf_id: str | None = None
    player_ids: list[str] | None = None
    location: str | None = None
    board: str = ""
    comments: str = ""
    mode: SessionStartMode = "stage"


class SessionCompleteRequest(BaseModel):
    players: list[SessionPlayer] = Field(default_factory=list)
    duration_min: int | None = None
    location: str | None = None
    board: str = ""
    comments: str = ""


class SessionPlayersUpdateRequest(BaseModel):
    player_ids: list[str] = Field(default_factory=list)
    keep_guest_source_ids: list[str] | None = None
    inline_player_name: str | None = None


class StyleGuidePreviewRequest(BaseModel):
    game_id: str | None = None
    game_name: str | None = None
    players: str = ""
    voice_rules: str | None = None
    example_titles: str | None = None
    avoid_phrases: str | None = None
    use_twitch_history: bool | None = None
    avoid_recent_ai_repeats: bool | None = None
    preview_recent_titles: list[str] = Field(default_factory=list)


class StyleGuideRefineRequest(BaseModel):
    instruction: str
    voice_rules: str = ""
    example_titles: str = ""
    avoid_phrases: str = ""
    last_sample_titles: list[str] = Field(default_factory=list)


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


def _parse_optional_non_negative_int(raw: str | None, field_name: str) -> int | None:
    if raw is None:
        return None
    stripped = raw.strip()
    if not stripped:
        return None
    try:
        value = int(stripped)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"{field_name} must be an integer.") from exc
    if value < 0:
        raise HTTPException(status_code=400, detail=f"{field_name} cannot be negative.")
    return value


def _parse_optional_score(raw: str | None) -> int | float | None:
    if raw is None:
        return None
    stripped = raw.strip()
    if not stripped:
        return None
    try:
        val = float(stripped)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid score value: {stripped}") from exc
    return int(val) if val.is_integer() else val


def _parse_optional_str(raw: str | None) -> str | None:
    if raw is None:
        return None
    stripped = raw.strip()
    return stripped or None


def _parse_multiline_items(raw: str, *, max_items: int = 20) -> list[str]:
    items: list[str] = []
    seen: set[str] = set()
    for line in raw.splitlines():
        clean = line.strip()
        if not clean:
            continue
        key = clean.lower()
        if key in seen:
            continue
        seen.add(key)
        items.append(clean)
        if len(items) >= max_items:
            break
    return items


def _parse_phrase_list(raw: str, *, max_items: int = 30) -> list[str]:
    items: list[str] = []
    seen: set[str] = set()
    for line in raw.splitlines():
        for part in line.split(","):
            clean = part.strip()
            if not clean:
                continue
            key = clean.lower()
            if key in seen:
                continue
            seen.add(key)
            items.append(clean)
            if len(items) >= max_items:
                return items
    return items


def _parse_scoring_flags(
    scoring_mode: str | None,
    highest_wins: str | None,
    no_points: str | None,
) -> tuple[bool, bool]:
    """Resolve (highest_wins, no_points) from radio scoring_mode or legacy checkboxes."""
    if scoring_mode is not None:
        mode = scoring_mode.strip().lower()
        if mode == "highest":
            return (True, False)
        if mode == "lowest":
            return (False, False)
        if mode == "no_points":
            return (False, True)
        raise HTTPException(status_code=400, detail=f"Invalid scoring mode: {scoring_mode}")
    return (highest_wins is not None, no_points is not None)


def format_public_bgg_response(
    session: PlaySession,
    *,
    prefix: str,
    max_bytes: int = 380,
) -> str:
    """Format a compact plain-text StreamElements response without truncating the BGG URL."""
    name = " ".join(session.game_name.split()) or "Unknown Game"
    if session.bgg_id:
        suffix = f" — {build_bgg_game_url(session.bgg_id)}"
    else:
        suffix = " (no BoardGameGeek link on file)"

    candidate = f"{prefix} {name}{suffix}"
    if len(candidate.encode("utf-8")) <= max_bytes:
        return candidate

    ellipsis = "..."
    available_bytes = (
        max_bytes
        - len(f"{prefix} ".encode())
        - len(suffix.encode("utf-8"))
        - len(ellipsis.encode("utf-8"))
    )
    if available_bytes <= 0:
        return f"{prefix}{suffix}"[:max_bytes]

    trimmed = name
    while trimmed and len(trimmed.encode("utf-8")) > available_bytes:
        trimmed = trimmed[:-1].rstrip()
    return f"{prefix} {trimmed}{ellipsis}{suffix}"


def create_app(
    settings: Settings | None = None,
    repo: NfcRepository | None = None,
    sheets_sync: SheetsSyncService | None = None,
    secret_resolver: SecretResolver | None = None,
    bgg_client: BggClient | None = None,
    discord_notifier: DiscordNotifier | None = None,
    title_generator: StreamTitleGenerator | None = None,
    title_dispatcher: TitleTaskDispatcher | None = None,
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
    active_twitch = TwitchClient(
        channel_provider=lambda: cfg.get_twitch_channel(resolver),
        client_id_provider=lambda: cfg.get_twitch_client_id(resolver),
        client_secret_provider=lambda: cfg.get_twitch_client_secret(resolver),
    )
    active_discord = discord_notifier or DiscordNotifier(
        bot_token_provider=lambda: cfg.get_discord_bot_token(resolver),
        channel_id_provider=lambda: cfg.get_discord_channel_id(resolver),
        twitch_client=active_twitch,
        bgg_client=active_bgg,
    )
    active_title_generator = title_generator or StreamTitleGenerator(
        enabled_provider=lambda: cfg.ai_titles_enabled,
        gemini_api_key_provider=lambda: cfg.get_gemini_api_key(resolver),
        gemini_model_provider=lambda: cfg.get_gemini_model_id(resolver),
        gemini_coach_model_provider=lambda: cfg.get_gemini_coach_model_id(resolver),
        region=cfg.aws_region,
        twitch_client=active_twitch,
        bgg_client=active_bgg,
        style_guide_provider=active_repo.get_style_guide,
        recent_ai_titles_provider=lambda: active_repo.list_recent_ai_titles(limit=20),
        game_recent_titles_provider=lambda s: active_repo.list_game_recent_titles(
            game_id=s.game_id,
            game_name=s.game_name,
            limit=10,
        ),
        http_timeout=30.0 if cfg.dev_mode else 24.0,
        coach_timeout=60.0 if cfg.dev_mode else 27.0,
        max_total_seconds=None if cfg.dev_mode else 26.0,
    )

    def _run_background_titles(session_id: str) -> None:
        SessionService(
            repo=active_repo,
            notifier=active_discord,
            title_generator=active_title_generator,
        ).populate_suggested_titles(session_id)

    active_title_dispatcher = title_dispatcher or TitleTaskDispatcher(
        enabled_provider=lambda: cfg.ai_titles_enabled,
        function_name_provider=lambda: cfg.title_worker_function_name,
        local_runner=_run_background_titles,
        region=cfg.aws_region,
    )

    app = FastAPI(title="BG Stats NFC Control", version="0.2.0")
    app.state.settings = cfg
    app.state.repo = active_repo
    app.state.sheets_sync = active_sheets
    app.state.resolver = resolver
    app.state.bgg_client = active_bgg
    app.state.discord_notifier = active_discord
    app.state.title_generator = active_title_generator
    app.state.title_dispatcher = active_title_dispatcher

    style_version = _static_asset_version("style.css")
    script_version = _static_asset_version("app.js")
    app.mount("/static", _VersionedStaticFiles(directory=str(_STATIC_DIR)), name="static")
    templates = Jinja2Templates(
        directory=str(_TEMPLATES_DIR),
        context_processors=[
            lambda req: {
                "theme": _current_theme(req),
                "style_version": style_version,
                "script_version": script_version,
            }
        ],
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

    def _sessions() -> SessionService:
        return SessionService(
            repo=active_repo,
            notifier=active_discord,
            title_generator=active_title_generator,
            title_dispatcher=active_title_dispatcher,
        )

    def _router() -> TapRouter:
        return TapRouter(
            repo=active_repo,
            shelf_timeout_seconds=cfg.shelf_mode_timeout_seconds,
            session_service=_sessions(),
        )

    def _registration() -> RegistrationService:
        return RegistrationService(repo=active_repo)

    def _tag_url(tag_id: str) -> str:
        return f"{cfg.base_url.rstrip('/')}/t/{tag_id}"

    def _active_shelf_mode():
        return active_repo.get_shelf_mode(cfg.default_user_id)

    def _active_session() -> PlaySession | None:
        return active_repo.get_active_session(cfg.default_user_id)

    def _render(
        request: Request,
        name: str,
        *,
        status_code: int = 200,
        **context: Any,
    ) -> HTMLResponse:
        if "shelf_mode" not in context:
            context["shelf_mode"] = _active_shelf_mode()
        if "active_session" not in context:
            context["active_session"] = _active_session()
        context.setdefault("now_epoch", int(time.time()))
        return templates.TemplateResponse(
            request=request,
            name=name,
            context=context,
            status_code=status_code,
        )

    def _ensure_game_artwork(game: GameRecord) -> GameRecord:
        if not game.bgg_id or (game.image_url and game.thumbnail_url):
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

    def _fetch_bgg_artwork(bgg_id: int | None) -> tuple[str | None, str | None]:
        if not bgg_id:
            return (None, None)
        artwork = active_bgg.get_game_artwork(bgg_id)
        if artwork is None:
            return (None, None)
        return (artwork.image_url or artwork.thumbnail_url, artwork.thumbnail_url)

    def _require_open_session(session_id: str) -> PlaySession:
        session = active_repo.get_session(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="Session not found")
        return session

    def _session_mode_from_action(action: str) -> SessionStartMode:
        clean = action.strip().lower()
        if clean in {"stage", "start", "scorecard"}:
            return clean  # type: ignore[return-value]
        raise HTTPException(status_code=400, detail=f"Unsupported session action: {action}")

    # ------------------------------------------------------------------
    # Public health & device pairing
    # ------------------------------------------------------------------

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/public/bgg", response_class=PlainTextResponse)
    def public_bgg(key: str = Query(default="")) -> PlainTextResponse:
        expected_key = cfg.get_public_bgg_token(resolver)
        if expected_key and not verify_bearer_or_token(key, expected_key):
            return PlainTextResponse(
                "Unauthorized",
                status_code=401,
                headers={"Cache-Control": "no-store"},
            )
        active = active_repo.get_active_session(cfg.default_user_id)
        if active is not None and active.status in {"RUNNING", "PAUSED", "SCORING"}:
            return PlainTextResponse(
                format_public_bgg_response(active, prefix="Now playing"),
                headers={"Cache-Control": "no-store"},
            )
        completed = active_repo.list_sessions(status="COMPLETED", limit=1)
        if completed:
            return PlainTextResponse(
                format_public_bgg_response(completed[0], prefix="Last played"),
                headers={"Cache-Control": "no-store"},
            )
        return PlainTextResponse(
            "No game is currently on the table.",
            headers={"Cache-Control": "no-store"},
        )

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
        notice: str | None = Query(default=None),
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
                if q_lower in g.name.lower() or (g.bgg_id is not None and q_lower in str(g.bgg_id))
            ]

        return _render(
            request,
            "home.html",
            title="BG Stats NFC Control",
            shelves=shelves,
            games=filtered_games,
            all_games_count=len(games),
            selected_shelf=selected_shelf,
            search_query=search_query or "",
            notice=_parse_optional_str(notice),
        )

    @app.get("/settings", response_class=HTMLResponse, dependencies=[Depends(require_owner)])
    def settings_page(
        request: Request,
        saved: bool = Query(default=False),
        notice: str | None = Query(default=None),
    ) -> HTMLResponse:
        style_guide = active_repo.get_style_guide() or StreamTitleStyleGuide()
        games = active_repo.list_games()
        default_players = ", ".join(p.name for p in active_repo.list_players() if p.is_default)
        twitch_configured = bool(
            cfg.get_twitch_channel(resolver)
            and cfg.get_twitch_client_id(resolver)
            and cfg.get_twitch_client_secret(resolver)
        )
        return _render(
            request,
            "settings.html",
            title="Settings",
            themes=THEME_OPTIONS,
            saved=saved,
            notice=notice,
            style_guide=style_guide,
            games=games,
            default_players=default_players,
            twitch_configured=twitch_configured,
            gemini_configured=bool((cfg.get_gemini_api_key(resolver) or "").strip()),
            dev_mode=cfg.dev_mode,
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

    @app.post("/settings/style-guide", dependencies=[Depends(require_owner)])
    def update_style_guide_submit(
        voice_rules: str = Form(default=""),
        example_titles: str = Form(default=""),
        avoid_phrases: str = Form(default=""),
        use_twitch_history: str | None = Form(default=None),
        avoid_recent_ai_repeats: str | None = Form(default=None),
    ) -> RedirectResponse:
        guide = StreamTitleStyleGuide(
            voice_rules=voice_rules.strip(),
            example_titles=_parse_multiline_items(example_titles, max_items=20),
            avoid_phrases=_parse_phrase_list(avoid_phrases, max_items=30),
            use_twitch_history=use_twitch_history is not None,
            avoid_recent_ai_repeats=avoid_recent_ai_repeats is not None,
        )
        active_repo.put_style_guide(guide)
        params = urlencode({"notice": "Stream title style guide saved."})
        return RedirectResponse(url=f"/settings?{params}", status_code=303)

    @app.post("/settings/style-guide/import-twitch", dependencies=[Depends(require_owner)])
    def import_twitch_style_titles() -> RedirectResponse:
        fetched = active_twitch.get_recent_stream_titles(limit=15)
        recent_ai = active_repo.list_recent_ai_titles(limit=50)
        human_titles = filter_out_ai_titles(fetched, recent_ai)
        guide = active_repo.get_style_guide() or StreamTitleStyleGuide()
        existing_keys = {t.lower() for t in guide.example_titles}
        merged = list(guide.example_titles)
        added_count = 0
        for title in human_titles:
            if len(merged) >= 20:
                break
            if title.lower() in existing_keys:
                continue
            existing_keys.add(title.lower())
            merged.append(title)
            added_count += 1
        if added_count > 0:
            active_repo.put_style_guide(guide.model_copy(update={"example_titles": merged}))
            noun = "title" if added_count == 1 else "titles"
            msg = f"Imported {added_count} {noun} from Twitch VODs."
        else:
            msg = "No new human-written Twitch titles found."
        return RedirectResponse(url=f"/settings?{urlencode({'notice': msg})}", status_code=303)

    @app.get("/api/settings/style-guide", dependencies=[Depends(require_owner)])
    def api_get_style_guide() -> dict[str, Any]:
        guide = active_repo.get_style_guide() or StreamTitleStyleGuide()
        return {"style_guide": guide.model_dump()}

    @app.post("/api/settings/style-guide/refine", dependencies=[Depends(require_owner)])
    def api_refine_style_guide(body: StyleGuideRefineRequest) -> dict[str, Any]:
        current_guide = StreamTitleStyleGuide(
            voice_rules=body.voice_rules.strip(),
            example_titles=_parse_multiline_items(body.example_titles, max_items=20),
            avoid_phrases=_parse_phrase_list(body.avoid_phrases, max_items=30),
        )
        try:
            refinement = active_title_generator.refine_style_guide(
                body.instruction,
                current_guide=current_guide,
                last_sample_titles=body.last_sample_titles[:10],
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return refinement.model_dump()

    @app.post("/api/settings/style-guide/preview", dependencies=[Depends(require_owner)])
    def api_preview_style_guide_titles(body: StyleGuidePreviewRequest) -> dict[str, Any]:
        custom_name = _parse_optional_str(body.game_name)
        game_id = _parse_optional_str(body.game_id)
        if custom_name:
            resolved_name = custom_name
            bgg_id: int | None = None
            source_game_id = "preview"
        elif game_id:
            game = active_repo.get_game(game_id)
            if game is None:
                raise HTTPException(status_code=404, detail="Game not found")
            resolved_name = game.name
            bgg_id = game.bgg_id
            source_game_id = game.source_game_id
        else:
            raise HTTPException(status_code=400, detail="Select a game or enter a game name.")

        player_names = _parse_phrase_list(body.players, max_items=12)
        preview_players = [
            SessionPlayer(name=name, source_player_id=f"preview-{idx}")
            for idx, name in enumerate(player_names)
        ]
        synthetic_session = PlaySession(
            session_id="preview",
            game_name=resolved_name,
            bgg_id=bgg_id,
            source_game_id=source_game_id,
            players=preview_players,
        )

        has_override = any(
            val is not None
            for val in (
                body.voice_rules,
                body.example_titles,
                body.avoid_phrases,
                body.use_twitch_history,
                body.avoid_recent_ai_repeats,
            )
        )
        override_guide: StreamTitleStyleGuide | None = None
        if has_override:
            base = active_repo.get_style_guide() or StreamTitleStyleGuide()
            override_guide = StreamTitleStyleGuide(
                voice_rules=(
                    body.voice_rules.strip()
                    if body.voice_rules is not None
                    else base.voice_rules
                ),
                example_titles=(
                    _parse_multiline_items(body.example_titles, max_items=20)
                    if body.example_titles is not None
                    else base.example_titles
                ),
                avoid_phrases=(
                    _parse_phrase_list(body.avoid_phrases, max_items=30)
                    if body.avoid_phrases is not None
                    else base.avoid_phrases
                ),
                use_twitch_history=(
                    body.use_twitch_history
                    if body.use_twitch_history is not None
                    else base.use_twitch_history
                ),
                avoid_recent_ai_repeats=(
                    body.avoid_recent_ai_repeats
                    if body.avoid_recent_ai_repeats is not None
                    else base.avoid_recent_ai_repeats
                ),
            )

        extra_recent: list[str] | None = None
        if cfg.dev_mode:
            cleaned_extras = [
                t.strip() for t in body.preview_recent_titles if t and t.strip()
            ][:10]
            if cleaned_extras:
                extra_recent = cleaned_extras

        titles = active_title_generator.generate_titles(
            synthetic_session,
            style_guide_override=override_guide,
            extra_recent_titles=extra_recent,
        )
        if not cfg.ai_titles_enabled:
            warning: str | None = "AI title generation is disabled (set AI_TITLES_ENABLED=true)."
        elif not titles:
            warning = "No titles were returned — check model credentials and server logs."
        else:
            warning = None

        return {
            "game_name": resolved_name,
            "titles": [t.model_dump() for t in titles],
            "ai_titles_enabled": cfg.ai_titles_enabled,
            "warning": warning,
        }

    @app.get("/debug", response_class=HTMLResponse, dependencies=[Depends(require_owner)])
    def debug_page(
        request: Request,
        status: str | None = Query(default=None),
    ) -> HTMLResponse:
        unregistered_tags = [t for t in active_repo.list_tags() if t.status == "UNREGISTERED"]
        return _render(
            request,
            "debug.html",
            title="Debug Tools",
            unregistered_count=len(unregistered_tags),
            status_message=_parse_optional_str(status),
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

    # ------------------------------------------------------------------
    # Players
    # ------------------------------------------------------------------

    @app.get("/players", response_class=HTMLResponse, dependencies=[Depends(require_owner)])
    def players_page(
        request: Request,
        show_archived: bool = Query(default=False),
        status: str | None = Query(default=None),
    ) -> HTMLResponse:
        all_players = active_repo.list_players(include_inactive=True)
        active_players = [p for p in all_players if p.active]
        archived_players = [p for p in all_players if not p.active]
        return _render(
            request,
            "players.html",
            title="Players",
            players=active_players,
            archived_players=archived_players,
            show_archived=show_archived,
            status_message=_parse_optional_str(status),
        )

    @app.post("/players", dependencies=[Depends(require_owner)])
    def players_create_submit(
        name: str = Form(default=""),
        is_default: str | None = Form(default=None),
        next: str | None = Form(default=None),
    ) -> RedirectResponse:
        try:
            _sessions().create_player(name=name, is_default=is_default is not None)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        target = next if (next and is_safe_redirect(next)) else "/players"
        return RedirectResponse(url=target, status_code=303)

    @app.post("/players/{player_id}/edit", dependencies=[Depends(require_owner)])
    def player_edit_submit(
        player_id: str,
        name: Annotated[str, Form()],
        is_default: str | None = Form(default=None),
    ) -> RedirectResponse:
        try:
            _sessions().update_player(
                player_id,
                name=name,
                is_default=is_default is not None,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return RedirectResponse(url="/players", status_code=303)

    @app.post("/players/{player_id}/toggle-default", dependencies=[Depends(require_owner)])
    def player_toggle_default_submit(player_id: str) -> RedirectResponse:
        player = active_repo.get_player(player_id)
        if player is None:
            raise HTTPException(status_code=404, detail="Player not found")
        _sessions().update_player(player_id, is_default=not player.is_default)
        return RedirectResponse(url="/players", status_code=303)

    @app.post("/players/{player_id}/archive", dependencies=[Depends(require_owner)])
    def player_archive_submit(
        player_id: str,
        active: str = Form(default="false"),
    ) -> RedirectResponse:
        player = active_repo.get_player(player_id)
        if player is None:
            raise HTTPException(status_code=404, detail="Player not found")
        restore = active.strip().lower() in {"true", "1", "yes"}
        _sessions().update_player(player_id, active=restore)
        return RedirectResponse(
            url="/players?show_archived=1" if not restore else "/players",
            status_code=303,
        )

    # ------------------------------------------------------------------
    # NFC Tag Tap Routing & Registration
    # ------------------------------------------------------------------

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
        active_repo.refresh_shelf_mode(cfg.default_user_id, cfg.shelf_mode_timeout_seconds)
        shelves = active_repo.list_shelves()
        untagged_games = [g for g in active_repo.list_games() if not g.tag_id]
        return _render(
            request,
            "register.html",
            title=f"Register Tag {normalized}",
            tag_id=normalized,
            tag_url=_tag_url(normalized),
            existing_tag=existing_tag,
            shelves=shelves,
            untagged_games=untagged_games,
            active_tab=tab if tab in {"game", "shelf", "action"} else "game",
        )

    @app.post("/register/{tag_id}/game", dependencies=[Depends(require_owner)])
    def register_game_submit(
        tag_id: str,
        name: str = Form(default=""),
        bgg_id: str | None = Form(default=None),
        shelf_id: str | None = Form(default=None),
        existing_game_id: str | None = Form(default=None),
        scoring_mode: str | None = Form(default=None),
        highest_wins: str | None = Form(default=None),
        no_points: str | None = Form(default=None),
        form_fields_present: str | None = Form(default=None),
    ) -> RedirectResponse:
        parsed_bgg_id = _parse_optional_int(bgg_id, "BGG ID")
        resolved_highest, resolved_no_points = _parse_scoring_flags(
            scoring_mode,
            highest_wins,
            no_points,
        )
        kwargs: dict[str, Any] = {
            "name": name,
            "existing_game_id": _parse_optional_str(existing_game_id),
            "highest_wins": resolved_highest,
            "no_points": resolved_no_points,
            "update_scoring_flags": (
                form_fields_present is not None or scoring_mode is not None
            ),
        }
        if bgg_id is not None:
            kwargs["bgg_id"] = parsed_bgg_id
        if shelf_id is not None:
            kwargs["shelf_id"] = _parse_optional_str(shelf_id)
        try:
            game = _registration().register_game_tag(tag_id, **kwargs)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        active_repo.refresh_shelf_mode(
            cfg.default_user_id,
            cfg.shelf_mode_timeout_seconds,
            assigned_game=game,
        )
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
        location: str | None = Form(default=None),
    ) -> RedirectResponse:
        try:
            record = _registration().register_action_tag(
                tag_id,
                action_type=action_type,
                location=_parse_optional_str(location),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        target = f"/view/action/{record.action_type}"
        if record.location:
            target = f"{target}?{urlencode({'location': record.location})}"
        return RedirectResponse(url=target, status_code=303)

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
        return _render(
            request,
            "shelf_mode.html",
            title=f"Shelf Mode: {shelf.name}",
            shelf=shelf,
            status=status,
            count=count,
            switched_from=switched_from,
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
        return _render(
            request,
            "shelved.html",
            title=f"Shelved: {game.name}",
            game=game,
            shelf=shelf_record,
            prev_id=prev_id or "",
            prev_name=prev_name or "",
            bgg_url=build_bgg_game_url(game.bgg_id) if game.bgg_id else None,
            background_image_url=game.image_url or game.thumbnail_url,
        )

    @app.get(
        "/view/shelf/{shelf_id}",
        response_class=HTMLResponse,
        dependencies=[Depends(require_owner)],
    )
    def view_shelf(
        request: Request,
        shelf_id: str,
        notice: str | None = Query(default=None),
    ) -> HTMLResponse:
        shelf = active_repo.get_shelf(shelf_id)
        if shelf is None:
            raise HTTPException(status_code=404, detail="Shelf not found")
        games = [g for g in active_repo.list_games() if g.shelf_id == shelf.shelf_id]
        return _render(
            request,
            "shelf.html",
            title=f"Shelf: {shelf.name}",
            shelf=shelf,
            games=games,
            notice=_parse_optional_str(notice),
        )

    @app.post("/shelves/{shelf_id}/delete", dependencies=[Depends(require_owner)])
    def delete_shelf_submit(shelf_id: str) -> RedirectResponse:
        deleted = _registration().delete_shelf(shelf_id, user_id=cfg.default_user_id)
        if deleted is None:
            raise HTTPException(status_code=404, detail="Shelf not found")
        query = urlencode({"notice": f"Removed shelf: {deleted.name}."})
        return RedirectResponse(url=f"/?{query}", status_code=303)

    @app.get(
        "/view/action/{action_type}",
        response_class=HTMLResponse,
        dependencies=[Depends(require_owner)],
    )
    def view_action(
        request: Request,
        action_type: str,
        location: str | None = Query(default=None),
    ) -> HTMLResponse:
        return _render(
            request,
            "action.html",
            title=f"Table Action: {action_type}",
            action_type=action_type,
            location=_parse_optional_str(location),
        )

    # ------------------------------------------------------------------
    # Games & Play Setup
    # ------------------------------------------------------------------

    @app.get(
        "/games/new",
        response_class=HTMLResponse,
        dependencies=[Depends(require_owner)],
    )
    def new_game_page(request: Request) -> HTMLResponse:
        active_repo.refresh_shelf_mode(cfg.default_user_id, cfg.shelf_mode_timeout_seconds)
        return _render(
            request,
            "new_game.html",
            title="Add Tagless Game",
            shelves=active_repo.list_shelves(),
        )

    @app.post("/games/new", dependencies=[Depends(require_owner)])
    def new_game_submit(
        name: str = Form(default=""),
        bgg_id: str | None = Form(default=None),
        shelf_id: str | None = Form(default=None),
        scoring_mode: str | None = Form(default=None),
        highest_wins: str | None = Form(default=None),
        no_points: str | None = Form(default=None),
    ) -> RedirectResponse:
        parsed_bgg_id = _parse_optional_int(bgg_id, "BGG ID")
        resolved_highest, resolved_no_points = _parse_scoring_flags(
            scoring_mode,
            highest_wins,
            no_points,
        )
        try:
            game = _registration().create_game(
                name=name,
                bgg_id=parsed_bgg_id,
                shelf_id=_parse_optional_str(shelf_id),
                highest_wins=resolved_highest,
                no_points=resolved_no_points,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        active_repo.refresh_shelf_mode(
            cfg.default_user_id,
            cfg.shelf_mode_timeout_seconds,
            assigned_game=game,
        )
        return RedirectResponse(url=f"/games/{game.game_id}", status_code=303)

    @app.get(
        "/games/{game_id}",
        response_class=HTMLResponse,
        dependencies=[Depends(require_owner)],
    )
    def game_landing(
        request: Request,
        game_id: str,
        notice: str | None = Query(default=None),
    ) -> HTMLResponse:
        game = active_repo.get_game(game_id)
        if game is None:
            raise HTTPException(status_code=404, detail="Game not found")
        game = _ensure_game_artwork(game)
        shelves = active_repo.list_shelves()
        players = active_repo.list_players(include_inactive=False)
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
        return _render(
            request,
            "game.html",
            title=game.name,
            game=game,
            shelves=shelves,
            players=players,
            default_play_location=cfg.default_play_location,
            bgstats_universal_url=bgstats_universal,
            bgstats_scheme_url=bgstats_scheme,
            bgg_url=build_bgg_game_url(game.bgg_id) if game.bgg_id else None,
            background_image_url=game.image_url or game.thumbnail_url,
            notice=_parse_optional_str(notice),
        )

    @app.post("/games/{game_id}/sessions", dependencies=[Depends(require_owner)])
    async def create_game_session_submit(request: Request, game_id: str) -> RedirectResponse:
        game = active_repo.get_game(game_id)
        if game is None:
            raise HTTPException(status_code=404, detail="Game not found")
        game = _ensure_game_artwork(game)

        form = await request.form()
        player_ids = [str(v).strip() for v in form.getlist("player_ids") if str(v).strip()]
        inline_player_name = _parse_optional_str(str(form.get("inline_player_name") or ""))
        svc = _sessions()
        if inline_player_name:
            created_player = svc.create_player(inline_player_name)
            if created_player.player_id not in player_ids:
                player_ids.append(created_player.player_id)
        location = str(form.get("location") or cfg.default_play_location)
        board = str(form.get("board") or "")
        comments = str(form.get("comments") or "")
        mode = _session_mode_from_action(str(form.get("action") or "stage"))

        session = svc.create_session_for_game(
            cfg.default_user_id,
            game,
            player_ids=player_ids,
            location=location,
            board=board,
            comments=comments,
            mode=mode,
        )
        target = (
            f"/sessions/{session.session_id}/scorecard"
            if mode == "scorecard"
            else f"/sessions/{session.session_id}"
        )
        return RedirectResponse(url=target, status_code=303)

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
        scoring_mode: str | None = Form(default=None),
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
        resolved_highest, resolved_no_points = _parse_scoring_flags(
            scoring_mode,
            highest_wins,
            no_points,
        )
        update_fields: dict[str, Any] = {
            "name": clean_name,
            "bgg_id": parsed_bgg_id,
            "highest_wins": resolved_highest,
            "no_points": resolved_no_points,
        }
        if parsed_bgg_id != game.bgg_id:
            update_fields["image_url"] = None
            update_fields["thumbnail_url"] = None
        active_repo.put_game(game.model_copy(update=update_fields))
        return RedirectResponse(url=f"/games/{game_id}", status_code=303)

    @app.post("/games/{game_id}/delete", dependencies=[Depends(require_owner)])
    def delete_game_submit(game_id: str) -> RedirectResponse:
        deleted = _registration().delete_game(game_id)
        if deleted is None:
            raise HTTPException(status_code=404, detail="Game not found")
        query = urlencode({"notice": f"Removed game: {deleted.name}."})
        return RedirectResponse(url=f"/?{query}", status_code=303)

    @app.post("/tags/{tag_id}/delete", dependencies=[Depends(require_owner)])
    def delete_tag_submit(
        tag_id: str,
        next: str | None = Form(default=None),
    ) -> RedirectResponse:
        try:
            normalized = normalize_tag_id(tag_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        deleted = _registration().unregister_tag(normalized)
        if deleted is None:
            raise HTTPException(status_code=404, detail="Tag not found")
        msg = (
            f"Unregistered tag {deleted.tag_id}."
            if deleted.status == "REGISTERED"
            else f"Removed tag {deleted.tag_id}."
        )
        target = next if (next and is_safe_redirect(next)) else "/admin/provision"
        sep = "&" if "?" in target else "?"
        return RedirectResponse(url=f"{target}{sep}{urlencode({'notice': msg})}", status_code=303)

    @app.post("/tags/{tag_id}/location", dependencies=[Depends(require_owner)])
    def update_tag_location_submit(
        tag_id: str,
        location: str | None = Form(default=None),
        next: str | None = Form(default=None),
    ) -> RedirectResponse:
        try:
            normalized = normalize_tag_id(tag_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            updated = _registration().update_action_tag_location(
                normalized,
                location=_parse_optional_str(location),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if updated is None:
            raise HTTPException(status_code=404, detail="Tag not found")
        msg = (
            f"Updated tag {updated.tag_id} location to {updated.location}."
            if updated.location
            else f"Cleared location on tag {updated.tag_id}."
        )
        target = next if (next and is_safe_redirect(next)) else "/admin/provision"
        sep = "&" if "?" in target else "?"
        return RedirectResponse(url=f"{target}{sep}{urlencode({'notice': msg})}", status_code=303)

    # ------------------------------------------------------------------
    # Tagless / Ad-Hoc Plays & Play History
    # ------------------------------------------------------------------

    @app.get("/plays", response_class=HTMLResponse, dependencies=[Depends(require_owner)])
    def plays_history_page(
        request: Request,
        notice: str | None = Query(default=None),
    ) -> HTMLResponse:
        completed = active_repo.list_sessions(status="COMPLETED", limit=50)
        return _render(
            request,
            "plays.html",
            title="Play History",
            plays=completed,
            notice=_parse_optional_str(notice),
        )

    @app.get("/plays/new", response_class=HTMLResponse, dependencies=[Depends(require_owner)])
    def new_play_page(
        request: Request,
        prompt: str | None = Query(default=None),
        mode: str = Query(default="stage"),
        tab: str = Query(default="adhoc"),
        location: str | None = Query(default=None),
    ) -> HTMLResponse:
        games = active_repo.list_games()
        shelves = active_repo.list_shelves()
        players = active_repo.list_players(include_inactive=False)
        active_tab = tab if tab in {"adhoc", "library"} else "adhoc"
        return _render(
            request,
            "new_play.html",
            title="Log Play (No Tag)",
            games=games,
            shelves=shelves,
            players=players,
            default_play_location=_parse_optional_str(location) or cfg.default_play_location,
            prompt=_parse_optional_str(prompt),
            preferred_mode=mode if mode in {"stage", "start", "scorecard"} else "stage",
            active_tab=active_tab,
        )

    @app.post("/plays/new", dependencies=[Depends(require_owner)])
    async def new_play_submit(request: Request) -> RedirectResponse:
        form = await request.form()
        source_mode = str(form.get("source_mode") or "adhoc").strip().lower()
        player_ids = [str(v).strip() for v in form.getlist("player_ids") if str(v).strip()]
        inline_player_name = _parse_optional_str(str(form.get("inline_player_name") or ""))
        location = str(form.get("location") or cfg.default_play_location)
        board = str(form.get("board") or "")
        comments = str(form.get("comments") or "")
        mode = _session_mode_from_action(str(form.get("action") or "stage"))

        svc = _sessions()
        if inline_player_name:
            created_player = svc.create_player(inline_player_name)
            if created_player.player_id not in player_ids:
                player_ids.append(created_player.player_id)
        if source_mode == "library":
            library_game_id = _parse_optional_str(str(form.get("library_game_id") or ""))
            if not library_game_id:
                raise HTTPException(status_code=400, detail="Please choose a library game.")
            game = active_repo.get_game(library_game_id)
            if game is None:
                raise HTTPException(status_code=404, detail="Selected game not found.")
            game = _ensure_game_artwork(game)
            session = svc.create_session_for_game(
                cfg.default_user_id,
                game,
                player_ids=player_ids,
                location=location,
                board=board,
                comments=comments,
                mode=mode,
            )
        else:
            name = str(form.get("name") or "")
            raw_bgg = form.get("bgg_id")
            parsed_bgg_id = _parse_optional_int(
                str(raw_bgg) if raw_bgg is not None else None,
                "BGG ID",
            )
            raw_scoring_mode = form.get("scoring_mode")
            scoring_mode = _parse_optional_str(
                str(raw_scoring_mode) if raw_scoring_mode is not None else None
            )
            highest_wins, no_points = _parse_scoring_flags(
                scoring_mode,
                "true" if form.get("highest_wins") is not None else None,
                "true" if form.get("no_points") is not None else None,
            )
            add_to_library = form.get("add_to_library") is not None
            shelf_id = _parse_optional_str(str(form.get("shelf_id") or ""))
            image_url, thumbnail_url = _fetch_bgg_artwork(parsed_bgg_id)
            try:
                session = svc.create_adhoc_session(
                    cfg.default_user_id,
                    game_name=name,
                    bgg_id=parsed_bgg_id,
                    highest_wins=highest_wins,
                    no_points=no_points,
                    image_url=image_url,
                    thumbnail_url=thumbnail_url,
                    player_ids=player_ids,
                    location=location,
                    board=board,
                    comments=comments,
                    mode=mode,
                    add_to_library=add_to_library,
                    shelf_id=shelf_id,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        target = (
            f"/sessions/{session.session_id}/scorecard"
            if mode == "scorecard"
            else f"/sessions/{session.session_id}"
        )
        return RedirectResponse(url=target, status_code=303)

    # ------------------------------------------------------------------
    # Active Play Session Timers & Scorecard
    # ------------------------------------------------------------------

    @app.get(
        "/sessions/{session_id}",
        response_class=HTMLResponse,
        dependencies=[Depends(require_owner)],
    )
    def session_detail_page(
        request: Request,
        session_id: str,
        event: str | None = Query(default=None),
    ) -> Response:
        session = _require_open_session(session_id)
        if session.status == "SCORING":
            return RedirectResponse(
                url=f"/sessions/{session_id}/scorecard",
                status_code=303,
            )
        if session.status == "COMPLETED":
            return RedirectResponse(url=f"/sessions/{session_id}/done", status_code=303)
        if session.status == "CANCELLED":
            return RedirectResponse(url="/plays", status_code=303)

        svc = _sessions()
        now_epoch = int(time.time())
        elapsed_seconds = svc.compute_elapsed_seconds(session, now_epoch)
        all_players = active_repo.list_players(include_inactive=False)
        selected_player_ids = {p.player_id for p in session.players if p.player_id}
        guest_players = [p for p in session.players if not p.player_id]

        return _render(
            request,
            "session.html",
            title=f"Playing: {session.game_name}",
            session=session,
            elapsed_seconds=elapsed_seconds,
            players=all_players,
            selected_player_ids=selected_player_ids,
            guest_players=guest_players,
            event=_parse_optional_str(event),
            background_image_url=session.image_url or session.thumbnail_url,
            hide_session_banner=True,
        )

    @app.post("/sessions/{session_id}/start", dependencies=[Depends(require_owner)])
    def session_start_submit(session_id: str) -> RedirectResponse:
        try:
            _sessions().start_session(session_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return RedirectResponse(url=f"/sessions/{session_id}?event=started", status_code=303)

    @app.post("/sessions/{session_id}/pause", dependencies=[Depends(require_owner)])
    def session_pause_submit(session_id: str) -> RedirectResponse:
        try:
            _sessions().pause_session(session_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return RedirectResponse(url=f"/sessions/{session_id}?event=paused", status_code=303)

    @app.post("/sessions/{session_id}/resume", dependencies=[Depends(require_owner)])
    def session_resume_submit(session_id: str) -> RedirectResponse:
        try:
            _sessions().resume_session(session_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return RedirectResponse(url=f"/sessions/{session_id}?event=resumed", status_code=303)

    @app.post("/sessions/{session_id}/stop", dependencies=[Depends(require_owner)])
    def session_stop_submit(session_id: str) -> RedirectResponse:
        try:
            _sessions().stop_session(session_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return RedirectResponse(
            url=f"/sessions/{session_id}/scorecard?event=stopped",
            status_code=303,
        )

    @app.post("/sessions/{session_id}/cancel", dependencies=[Depends(require_owner)])
    def session_cancel_submit(session_id: str) -> RedirectResponse:
        try:
            _sessions().cancel_session(session_id, cfg.default_user_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return RedirectResponse(url="/", status_code=303)

    @app.post("/sessions/{session_id}/delete", dependencies=[Depends(require_owner)])
    def session_delete_submit(
        session_id: str,
        next: str | None = Form(default=None),
    ) -> RedirectResponse:
        deleted = _sessions().delete_session(session_id, cfg.default_user_id)
        if deleted is None:
            raise HTTPException(status_code=404, detail="Session not found")
        target = next if (next and is_safe_redirect(next)) else "/plays"
        sep = "&" if "?" in target else "?"
        msg = f"Removed play: {deleted.game_name}."
        return RedirectResponse(url=f"{target}{sep}{urlencode({'notice': msg})}", status_code=303)

    @app.post("/sessions/{session_id}/players", dependencies=[Depends(require_owner)])
    async def session_set_players_submit(request: Request, session_id: str) -> RedirectResponse:
        form = await request.form()
        player_ids = [str(v).strip() for v in form.getlist("player_ids") if str(v).strip()]
        keep_guests = [
            str(v).strip() for v in form.getlist("keep_guest_source_ids") if str(v).strip()
        ]
        inline_player_name = _parse_optional_str(str(form.get("inline_player_name") or ""))
        try:
            _sessions().set_session_players(
                session_id,
                player_ids=player_ids,
                keep_guest_source_ids=keep_guests,
                inline_player_name=inline_player_name,
            )
        except ValueError as exc:
            status = 404 if "not found" in str(exc).lower() else 400
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        return RedirectResponse(url=f"/sessions/{session_id}", status_code=303)

    @app.post("/sessions/{session_id}/players/add", dependencies=[Depends(require_owner)])
    def session_add_player_submit(
        session_id: str,
        player_id: str | None = Form(default=None),
        guest_name: str | None = Form(default=None),
        next: str | None = Form(default=None),
    ) -> RedirectResponse:
        try:
            _sessions().add_player_to_session(
                session_id,
                player_id=_parse_optional_str(player_id),
                guest_name=_parse_optional_str(guest_name),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        target = next if (next and is_safe_redirect(next)) else f"/sessions/{session_id}"
        return RedirectResponse(url=target, status_code=303)

    @app.post(
        "/sessions/{session_id}/players/{index}/remove",
        dependencies=[Depends(require_owner)],
    )
    def session_remove_player_submit(
        session_id: str,
        index: int,
        next: str | None = Form(default=None),
    ) -> RedirectResponse:
        try:
            _sessions().remove_player_from_session(session_id, index)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        target = next if (next and is_safe_redirect(next)) else f"/sessions/{session_id}"
        return RedirectResponse(url=target, status_code=303)

    @app.get(
        "/sessions/{session_id}/scorecard",
        response_class=HTMLResponse,
        dependencies=[Depends(require_owner)],
    )
    def scorecard_page(
        request: Request,
        session_id: str,
        event: str | None = Query(default=None),
    ) -> Response:
        session = _require_open_session(session_id)
        if session.status == "COMPLETED":
            return RedirectResponse(url=f"/sessions/{session_id}/done", status_code=303)
        if session.status == "CANCELLED":
            return RedirectResponse(url="/plays", status_code=303)

        if session.game_id:
            linked_game = active_repo.get_game(session.game_id)
            if linked_game is not None and (
                linked_game.highest_wins != session.highest_wins
                or linked_game.no_points != session.no_points
            ):
                session = active_repo.put_session(
                    session.model_copy(
                        update={
                            "highest_wins": linked_game.highest_wins,
                            "no_points": linked_game.no_points,
                        }
                    )
                )

        svc = _sessions()
        now_epoch = int(time.time())
        if session.duration_min is not None:
            suggested_duration = session.duration_min
        elif session.started_at is not None:
            suggested_duration = svc.compute_duration_minutes(
                svc.compute_elapsed_seconds(session, now_epoch)
            )
        else:
            suggested_duration = 0

        all_players = active_repo.list_players(include_inactive=False)
        selected_player_ids = {p.player_id for p in session.players if p.player_id}
        available_players = [p for p in all_players if p.player_id not in selected_player_ids]

        return _render(
            request,
            "scorecard.html",
            title=f"Scorecard: {session.game_name}",
            session=session,
            suggested_duration=suggested_duration,
            available_players=available_players,
            event=_parse_optional_str(event),
            background_image_url=session.image_url or session.thumbnail_url,
            hide_session_banner=True,
        )

    @app.post("/sessions/{session_id}/complete", dependencies=[Depends(require_owner)])
    async def session_complete_submit(request: Request, session_id: str) -> RedirectResponse:
        _require_open_session(session_id)
        form = await request.form()

        names = [str(v) for v in form.getlist("player_name")]
        player_ids = [str(v) for v in form.getlist("player_id")]
        source_player_ids = [str(v) for v in form.getlist("source_player_id")]
        scores = [str(v) for v in form.getlist("score")]
        roles = [str(v) for v in form.getlist("role")]
        teams = [str(v) for v in form.getlist("team")]
        winner_indices = {str(v).strip() for v in form.getlist("winner_idx")}
        start_idx = str(form.get("start_player_idx") or "").strip()

        entries: list[SessionPlayer] = []
        for idx, raw_name in enumerate(names):
            clean_name = raw_name.strip()
            if not clean_name:
                continue
            raw_pid = player_ids[idx].strip() if idx < len(player_ids) else ""
            raw_spid = source_player_ids[idx].strip() if idx < len(source_player_ids) else ""
            raw_score = scores[idx] if idx < len(scores) else ""
            raw_role = roles[idx].strip() if idx < len(roles) else ""
            raw_team = teams[idx].strip() if idx < len(teams) else ""

            entries.append(
                SessionPlayer(
                    player_id=raw_pid or None,
                    name=clean_name,
                    source_player_id=raw_spid or clean_name,
                    start_player=(str(idx) == start_idx),
                    winner=(str(idx) in winner_indices),
                    score=_parse_optional_score(raw_score),
                    role=raw_role,
                    team=raw_team or None,
                )
            )

        raw_duration = form.get("duration_min")
        duration_min = _parse_optional_non_negative_int(
            str(raw_duration) if raw_duration is not None else None,
            "Duration",
        )
        location = _parse_optional_str(str(form.get("location") or ""))
        board = str(form.get("board") or "")
        comments = str(form.get("comments") or "")
        raw_override = form.get("winner_override")
        winner_override: bool | None = (
            None
            if raw_override is None
            else str(raw_override).strip().lower() in {"1", "true", "yes"}
        )

        try:
            completed = _sessions().complete_session(
                session_id,
                cfg.default_user_id,
                player_entries=entries,
                duration_min=duration_min,
                location=location,
                board=board,
                comments=comments,
                winner_override=winner_override,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        return RedirectResponse(url=f"/sessions/{completed.session_id}/done", status_code=303)

    @app.get(
        "/sessions/{session_id}/done",
        response_class=HTMLResponse,
        dependencies=[Depends(require_owner)],
    )
    def session_done_page(request: Request, session_id: str) -> Response:
        session = _require_open_session(session_id)
        if session.status == "CANCELLED":
            return RedirectResponse(url="/plays", status_code=303)
        if session.status != "COMPLETED":
            return RedirectResponse(url=f"/sessions/{session_id}", status_code=303)

        svc = _sessions()
        bgstats_universal_url, bgstats_scheme_url = svc.build_bgstats_urls(session)
        return _render(
            request,
            "play_done.html",
            title=f"Play Logged: {session.game_name}",
            session=session,
            bgstats_universal_url=bgstats_universal_url,
            bgstats_scheme_url=bgstats_scheme_url,
            bgg_url=build_bgg_game_url(session.bgg_id) if session.bgg_id else None,
            background_image_url=session.image_url or session.thumbnail_url,
        )

    # ------------------------------------------------------------------
    # Admin Tag Provisioning & Google Sheets Sync
    # ------------------------------------------------------------------

    def _render_provision_page(
        request: Request,
        *,
        sync_status: str | None = None,
        notice: str | None = None,
        generated_tag_id: str | None = None,
        generated_url: str | None = None,
    ) -> HTMLResponse:
        all_tags = active_repo.list_tags()

        has_game_tags = any(
            t.status == "REGISTERED" and t.tag_type == "GAME" and t.entity_id for t in all_tags
        )
        has_shelf_tags = any(
            t.status == "REGISTERED" and t.tag_type == "SHELF" and t.entity_id for t in all_tags
        )
        games_by_id = {g.game_id: g for g in active_repo.list_games()} if has_game_tags else {}
        shelves_by_id = (
            {s.shelf_id: s for s in active_repo.list_shelves()} if has_shelf_tags else {}
        )

        tag_items: list[dict[str, Any]] = []
        for t in all_tags:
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
                    entity_name = (
                        f"{t.action_type} · {t.location}" if t.location else t.action_type
                    )
                    entity_url = f"/view/action/{t.action_type}"
                    if t.location:
                        entity_url = f"{entity_url}?{urlencode({'location': t.location})}"
            tag_items.append(
                {
                    "tag": t,
                    "url": _tag_url(t.tag_id),
                    "entity_name": entity_name,
                    "entity_url": entity_url,
                }
            )

        return _render(
            request,
            "provision.html",
            title="Provision NFC Tags",
            tag_items=tag_items,
            generated_tag_id=generated_tag_id,
            generated_url=generated_url,
            sync_status=sync_status,
            notice=notice,
        )

    @app.get(
        "/admin/provision",
        response_class=HTMLResponse,
        dependencies=[Depends(require_owner)],
    )
    def admin_provision_page(
        request: Request,
        sync_status: str | None = Query(default=None),
        notice: str | None = Query(default=None),
    ) -> HTMLResponse:
        return _render_provision_page(
            request,
            sync_status=sync_status,
            notice=_parse_optional_str(notice),
        )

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

    @app.post("/admin/provision/generate.csv", dependencies=[Depends(require_owner)])
    def admin_generate_csv(count: int = Form(default=25)) -> Response:
        if count < 1 or count > 500:
            raise HTTPException(status_code=400, detail="Count must be between 1 and 500.")
        tags = active_repo.generate_tag_ids(count=count)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["tag_id", "url"])
        for t in tags:
            writer.writerow([t.tag_id, _tag_url(t.tag_id)])
        filename = f"nfc-tags-new-{count}.csv"
        return Response(
            content=buf.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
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
            msg = (
                f"Synced {result.get('games', 0)} games, "
                f"{result.get('shelves', 0)} shelves, and "
                f"{result.get('plays', 0)} plays."
            )
        else:
            msg = f"Skipped: {result.get('reason', 'not configured')}"
        return RedirectResponse(
            url=f"/admin/provision?{urlencode({'sync_status': msg})}",
            status_code=303,
        )

    # ------------------------------------------------------------------
    # JSON APIs (for iOS Shortcuts / Native App / Inline UI)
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
        local_matches = [g for g in active_repo.list_games() if q_lower in g.name.lower()]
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

    @app.get("/api/players", dependencies=[Depends(require_owner)])
    def api_list_players(include_inactive: bool = Query(default=False)) -> dict[str, Any]:
        players = active_repo.list_players(include_inactive=include_inactive)
        return {"players": [p.model_dump() for p in players]}

    @app.post("/api/players", dependencies=[Depends(require_owner)])
    def api_create_player(body: PlayerCreateRequest) -> dict[str, Any]:
        try:
            player = _sessions().create_player(body.name, is_default=body.is_default)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"player": player.model_dump()}

    @app.patch("/api/players/{player_id}", dependencies=[Depends(require_owner)])
    def api_update_player(player_id: str, body: PlayerUpdateRequest) -> dict[str, Any]:
        try:
            player = _sessions().update_player(
                player_id,
                name=body.name,
                is_default=body.is_default,
                active=body.active,
            )
        except ValueError as exc:
            status = 404 if "not found" in str(exc).lower() else 400
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        return {"player": player.model_dump()}

    @app.get("/api/sessions", dependencies=[Depends(require_owner)])
    def api_list_sessions(limit: int = Query(default=25, ge=1, le=200)) -> dict[str, Any]:
        sessions = active_repo.list_sessions(limit=limit)
        return {"sessions": [s.model_dump() for s in sessions]}

    @app.get("/api/sessions/active", dependencies=[Depends(require_owner)])
    def api_active_session() -> dict[str, Any]:
        active = _active_session()
        return {"session": active.model_dump() if active else None}

    @app.get("/api/sessions/{session_id}", dependencies=[Depends(require_owner)])
    def api_get_session(session_id: str) -> dict[str, Any]:
        session = _require_open_session(session_id)
        return {"session": session.model_dump()}

    @app.post("/api/sessions", dependencies=[Depends(require_owner)])
    def api_create_session(body: SessionCreateRequest) -> dict[str, Any]:
        svc = _sessions()
        location = body.location if body.location is not None else cfg.default_play_location
        if body.game_id:
            game = active_repo.get_game(body.game_id)
            if game is None:
                raise HTTPException(status_code=404, detail="Game not found")
            game = _ensure_game_artwork(game)
            session = svc.create_session_for_game(
                cfg.default_user_id,
                game,
                player_ids=body.player_ids,
                location=location,
                board=body.board,
                comments=body.comments,
                mode=body.mode,
            )
        else:
            if not body.game_name or not body.game_name.strip():
                raise HTTPException(
                    status_code=400, detail="Either game_id or game_name is required."
                )
            image_url, thumbnail_url = _fetch_bgg_artwork(body.bgg_id)
            try:
                session = svc.create_adhoc_session(
                    cfg.default_user_id,
                    game_name=body.game_name,
                    bgg_id=body.bgg_id,
                    highest_wins=body.highest_wins,
                    no_points=body.no_points,
                    image_url=image_url,
                    thumbnail_url=thumbnail_url,
                    player_ids=body.player_ids,
                    location=location,
                    board=body.board,
                    comments=body.comments,
                    mode=body.mode,
                    add_to_library=body.add_to_library,
                    shelf_id=body.shelf_id,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"session": session.model_dump()}

    @app.post("/api/table/start", dependencies=[Depends(require_owner)])
    def api_table_start(location: str | None = Query(default=None)) -> dict[str, Any]:
        clean_location = _parse_optional_str(location)
        event, session = _sessions().handle_table_start(
            cfg.default_user_id,
            location=clean_location,
        )
        if session is None:
            params: dict[str, str] = {"prompt": "start_timer"}
            if clean_location:
                params["location"] = clean_location
            return {
                "event": "no_session",
                "session": None,
                "redirect_url": f"/plays/new?{urlencode(params)}",
                "message": "No active game staged.",
            }
        return {
            "event": event.lower(),
            "session": session.model_dump(),
            "redirect_url": f"/sessions/{session.session_id}?event={event.lower()}",
            "message": f"{session.game_name}: {event.lower().replace('_', ' ')}.",
        }

    @app.post("/api/sessions/{session_id}/players", dependencies=[Depends(require_owner)])
    def api_set_session_players(
        session_id: str,
        body: SessionPlayersUpdateRequest,
    ) -> dict[str, Any]:
        try:
            session = _sessions().set_session_players(
                session_id,
                player_ids=body.player_ids,
                keep_guest_source_ids=body.keep_guest_source_ids,
                inline_player_name=body.inline_player_name,
            )
        except ValueError as exc:
            status = 404 if "not found" in str(exc).lower() else 400
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        return {"session": session.model_dump()}

    @app.post("/api/table/end", dependencies=[Depends(require_owner)])
    def api_table_end() -> dict[str, Any]:
        event, session = _sessions().handle_table_end(cfg.default_user_id)
        if session is None:
            return {
                "event": "no_session",
                "session": None,
                "duration_min": None,
                "redirect_url": "/plays/new?mode=scorecard&prompt=end_timer",
                "message": "No active session found.",
            }
        return {
            "event": event.lower(),
            "session": session.model_dump(),
            "duration_min": session.duration_min,
            "redirect_url": f"/sessions/{session.session_id}/scorecard?event={event.lower()}",
            "message": f"Timer stopped for {session.game_name}.",
        }

    @app.post("/api/sessions/{session_id}/pause", dependencies=[Depends(require_owner)])
    def api_pause_session(session_id: str) -> dict[str, Any]:
        try:
            session = _sessions().pause_session(session_id)
        except ValueError as exc:
            status = 404 if "not found" in str(exc).lower() else 400
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        return {"session": session.model_dump()}

    @app.post("/api/sessions/{session_id}/resume", dependencies=[Depends(require_owner)])
    def api_resume_session(session_id: str) -> dict[str, Any]:
        try:
            session = _sessions().resume_session(session_id)
        except ValueError as exc:
            status = 404 if "not found" in str(exc).lower() else 400
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        return {"session": session.model_dump()}

    @app.post("/api/sessions/{session_id}/cancel", dependencies=[Depends(require_owner)])
    def api_cancel_session(session_id: str) -> dict[str, Any]:
        try:
            session = _sessions().cancel_session(session_id, cfg.default_user_id)
        except ValueError as exc:
            status = 404 if "not found" in str(exc).lower() else 400
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        return {"session": session.model_dump()}

    @app.post("/api/sessions/{session_id}/complete", dependencies=[Depends(require_owner)])
    def api_complete_session(session_id: str, body: SessionCompleteRequest) -> dict[str, Any]:
        svc = _sessions()
        try:
            completed = svc.complete_session(
                session_id,
                cfg.default_user_id,
                player_entries=body.players,
                duration_min=body.duration_min,
                location=body.location,
                board=body.board,
                comments=body.comments,
            )
        except ValueError as exc:
            status = 404 if "not found" in str(exc).lower() else 400
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        universal_url, scheme_url = svc.build_bgstats_urls(completed)
        return {
            "session": completed.model_dump(),
            "bgstats_url": universal_url,
            "bgstats_scheme_url": scheme_url,
        }

    @app.post("/api/sessions/{session_id}/mark-pushed", dependencies=[Depends(require_owner)])
    def api_mark_pushed(session_id: str) -> dict[str, Any]:
        try:
            updated = _sessions().mark_bgstats_pushed(session_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {
            "session_id": updated.session_id,
            "bgstats_pushed_at": updated.bgstats_pushed_at,
        }

    @app.get("/api/state", dependencies=[Depends(require_owner)])
    def api_state() -> dict[str, Any]:
        shelf_mode = _active_shelf_mode()
        active_session = _active_session()
        return {
            "shelf_mode": shelf_mode.model_dump() if shelf_mode else None,
            "active_session": active_session.model_dump() if active_session else None,
        }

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
