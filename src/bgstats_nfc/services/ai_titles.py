"""AI stream title generator and style guide assistant."""

from __future__ import annotations

import json
import logging
import random
import re
import threading
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import boto3
import requests
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from bgstats_nfc.models import (
    PlaySession,
    StreamTitleStyleGuide,
    StyleGuideRefinement,
    SuggestedStreamTitle,
)
from bgstats_nfc.services.bgg import BggClient, BggGameDetails
from bgstats_nfc.services.twitch import TwitchClient

logger = logging.getLogger(__name__)

TWITCH_TITLE_MAX_CHARS = 140
_MAX_OUTPUT_TOKENS = 120
_GEMINI_3_MAX_OUTPUT_TOKENS = 256
_GEMINI_4_MAX_OUTPUT_TOKENS = 1024
_DEFAULT_TEMPERATURE = 0.8
_MAX_GAME_RECENT_TITLES = 10

_GEMINI_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_GEMINI_DEFAULT_MAX_ATTEMPTS = 5
_GEMINI_BASE_BACKOFF_SECONDS = 1.0
_GEMINI_MAX_BACKOFF_SECONDS = 16.0
_GEMINI_MAX_RETRY_AFTER_SECONDS = 15.0
_GEMINI_JITTER_RATIO = 0.25
_MIN_RETRY_REQUEST_SECONDS = 2.0
_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(ms|s)\s*$", re.IGNORECASE)

_GEMINI_COACH_MAX_OUTPUT_TOKENS = 16384
_GEMINI_COACH_TEMPERATURE = 0.4
_GEMINI_COACH_TIMEOUT_SECONDS = 27.0
_GEMINI_COACH_MAX_ATTEMPTS = 4
_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)
_STYLE_GUIDE_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "voice_rules": {
            "type": "STRING",
            "description": "Updated voice and style rules for stream title generation.",
        },
        "example_titles": {
            "type": "ARRAY",
            "items": {"type": "STRING"},
            "description": "Up to 12 diverse pinned human-style example titles.",
        },
        "avoid_phrases": {
            "type": "ARRAY",
            "items": {"type": "STRING"},
            "description": "Up to 25 concise banned words, cliches, or patterns.",
        },
        "summary": {
            "type": "STRING",
            "description": "Short 1-2 sentence summary of what changed and why.",
        },
    },
    "required": ["voice_rules", "example_titles", "avoid_phrases", "summary"],
}

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"

_LEADING_LABEL_RE = re.compile(
    r"^(?:suggested\s+stream\s+title|stream\s+title|suggested\s+title|title)\s*:\s*",
    re.IGNORECASE,
)
_WHITESPACE_RE = re.compile(r"\s+")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_SURROUNDING_QUOTES = ('"', "'", "`")


def normalize_title_for_match(title: str) -> str:
    """Normalize a stream title for fuzzy deduplication and AI-output filtering."""
    return _NON_ALNUM_RE.sub(" ", title.lower()).strip()


def filter_out_ai_titles(candidates: list[str], ai_titles: list[str]) -> list[str]:
    """Return deduplicated candidates that do not match any previously AI-generated title."""
    ai_keys = {
        norm for title in ai_titles if (norm := normalize_title_for_match(title))
    }
    filtered: list[str] = []
    seen: set[str] = set()
    for raw in candidates:
        clean = raw.strip()
        if not clean:
            continue
        norm = normalize_title_for_match(clean)
        if not norm or norm in ai_keys:
            continue
        dedup_key = clean.lower()
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        filtered.append(clean)
    return filtered


def _parse_retry_after_header(value: str | None) -> float | None:
    if not value or not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    try:
        parsed = float(raw)
        return parsed if parsed > 0 else None
    except ValueError:
        pass
    try:
        target = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError):
        return None
    if target.tzinfo is None:
        target = target.replace(tzinfo=UTC)
    delta = (target - datetime.now(UTC)).total_seconds()
    return delta if delta > 0 else None


def _parse_retry_info_seconds(err_body: Any) -> float | None:
    if not isinstance(err_body, dict):
        return None
    err_obj = err_body.get("error")
    if not isinstance(err_obj, dict):
        return None
    details = err_obj.get("details")
    if not isinstance(details, list):
        return None
    best: float | None = None
    for entry in details:
        if not isinstance(entry, dict):
            continue
        type_name = entry.get("@type")
        if not isinstance(type_name, str) or not type_name.endswith("RetryInfo"):
            continue
        raw_delay = entry.get("retryDelay")
        if not isinstance(raw_delay, str):
            continue
        match = _DURATION_RE.match(raw_delay)
        if not match:
            continue
        amount = float(match.group(1))
        unit = match.group(2).lower()
        seconds = amount / 1000.0 if unit == "ms" else amount
        if seconds > 0 and (best is None or seconds > best):
            best = seconds
    return best


def _extract_server_retry_delay(resp: Any, err_body: Any = None) -> float | None:
    delays: list[float] = []
    headers = getattr(resp, "headers", None)
    if isinstance(headers, Mapping):
        raw_header = headers.get("Retry-After")
        if raw_header is None:
            raw_header = headers.get("retry-after")
        parsed_header = _parse_retry_after_header(
            str(raw_header) if raw_header is not None else None
        )
        if parsed_header is not None:
            delays.append(parsed_header)
    parsed_info = _parse_retry_info_seconds(err_body)
    if parsed_info is not None:
        delays.append(parsed_info)
    if not delays:
        return None
    return min(max(delays), _GEMINI_MAX_RETRY_AFTER_SECONDS)


def _compute_retry_delay(
    attempt: int,
    retry_after_header: str | None = None,
    *,
    server_delay_seconds: float | None = None,
    jitter_fn: Callable[[], float] | None = None,
) -> float:
    exp_delay = min(
        _GEMINI_BASE_BACKOFF_SECONDS * (2**attempt),
        _GEMINI_MAX_BACKOFF_SECONDS,
    )
    u = (jitter_fn or random.random)()
    u = min(max(float(u), 0.0), 1.0)
    jittered_exp = exp_delay * (1.0 + _GEMINI_JITTER_RATIO * u)

    server_hint = (
        server_delay_seconds
        if server_delay_seconds is not None
        else _parse_retry_after_header(retry_after_header)
    )
    if server_hint is not None and server_hint > 0:
        clamped_hint = min(max(server_hint, 0.1), _GEMINI_MAX_RETRY_AFTER_SECONDS)
        return max(jittered_exp, clamped_hint)
    return jittered_exp


def sanitize_stream_title(raw: str | None) -> str | None:
    """Clean model output down to a single Twitch-compatible title string."""
    if not raw:
        return None
    first_line = next((line.strip() for line in raw.splitlines() if line.strip()), "")
    if not first_line:
        return None

    text = _LEADING_LABEL_RE.sub("", first_line).strip()
    while len(text) >= 2 and text[0] in _SURROUNDING_QUOTES and text[-1] == text[0]:
        text = text[1:-1].strip()
    text = _LEADING_LABEL_RE.sub("", text).strip()
    text = _WHITESPACE_RE.sub(" ", text)

    if not text:
        return None

    if len(text) > TWITCH_TITLE_MAX_CHARS:
        limit = TWITCH_TITLE_MAX_CHARS - 3
        trimmed = text[:limit].rstrip()
        if " " in trimmed:
            word_boundary = trimmed.rsplit(" ", 1)[0].rstrip()
            if word_boundary:
                trimmed = word_boundary
        text = f"{trimmed}..."

    return text


class StreamTitleGenerator:
    """Generates AI stream title suggestions and refines the channel style guide."""

    def __init__(
        self,
        *,
        enabled_provider: Callable[[], bool],
        gemini_api_key_provider: Callable[[], str | None] | None = None,
        gemini_model_provider: Callable[[], str | None] | None = None,
        gemini_coach_model_provider: Callable[[], str | None] | None = None,
        region: str = "us-east-1",
        twitch_client: TwitchClient | None = None,
        bgg_client: BggClient | None = None,
        style_guide_provider: Callable[[], StreamTitleStyleGuide | None] | None = None,
        recent_ai_titles_provider: Callable[[], list[str]] | None = None,
        game_recent_titles_provider: Callable[[PlaySession], list[str]] | None = None,
        http_session: requests.Session | None = None,
        http_timeout: float = 25.0,
        coach_timeout: float = _GEMINI_COACH_TIMEOUT_SECONDS,
        max_total_seconds: float | None = None,
        history_limit: int = 10,
        gemini_max_attempts: int = _GEMINI_DEFAULT_MAX_ATTEMPTS,
        gemini_coach_max_attempts: int = _GEMINI_COACH_MAX_ATTEMPTS,
        sleep: Callable[[float], None] | None = None,
        jitter_fn: Callable[[], float] | None = None,
    ) -> None:
        self._enabled_provider = enabled_provider
        self._gemini_api_key_provider = gemini_api_key_provider
        self._gemini_model_provider = gemini_model_provider
        self._gemini_coach_model_provider = gemini_coach_model_provider
        self._region = region
        self._twitch_client = twitch_client
        self._bgg_client = bgg_client
        self._style_guide_provider = style_guide_provider
        self._recent_ai_titles_provider = recent_ai_titles_provider
        self._game_recent_titles_provider = game_recent_titles_provider
        self._http_session = http_session
        self._http_timeout = http_timeout
        self._coach_timeout = coach_timeout
        self._max_total_seconds = max_total_seconds
        self._history_limit = max(1, min(int(history_limit), 20))
        self._gemini_max_attempts = max(1, int(gemini_max_attempts))
        self._gemini_coach_max_attempts = max(1, int(gemini_coach_max_attempts))
        self._sleep = sleep or time.sleep
        self._jitter_fn = jitter_fn or random.random

    def _within_budget(self, started: float, delay: float) -> bool:
        if self._max_total_seconds is None:
            return True
        return (
            (time.monotonic() - started) + delay + _MIN_RETRY_REQUEST_SECONDS
            <= self._max_total_seconds
        )

    def _attempt_timeout(self, started: float, base_timeout: float) -> float:
        if self._max_total_seconds is None:
            return base_timeout
        remaining = self._max_total_seconds - (time.monotonic() - started)
        return max(1.0, min(base_timeout, remaining))

    def _post_json(
        self,
        url: str,
        *,
        headers: dict[str, str],
        payload: dict[str, Any],
        timeout: float | None = None,
    ) -> requests.Response:
        effective_timeout = self._http_timeout if timeout is None else timeout
        if self._http_session is not None:
            return self._http_session.post(
                url,
                headers=headers,
                json=payload,
                timeout=effective_timeout,
            )
        with requests.Session() as http:
            return http.post(
                url,
                headers=headers,
                json=payload,
                timeout=effective_timeout,
            )

    def build_prompt(
        self,
        session: PlaySession,
        *,
        past_titles: list[str] | None = None,
        style_guide: StreamTitleStyleGuide | None = None,
        recent_ai_titles: list[str] | None = None,
        game_recent_titles: list[str] | None = None,
        game_details: BggGameDetails | None = None,
    ) -> tuple[str, str]:
        """Build (system_prompt, user_prompt) for generating a single stream title."""
        system_prompt = (
            "You write catchy, natural Twitch stream titles for a tabletop and board game "
            "livestream. Return exactly one title (maximum 140 characters). Output only the "
            "raw title text with no surrounding quotes, no labels, no bullet points, and no "
            "explanation."
        )

        lines: list[str] = [f"Game: {session.game_name}"]
        player_names = [p.name.strip() for p in session.players if p.name.strip()]
        if player_names:
            lines.append(f"Players ({len(player_names)}): {', '.join(player_names)}")
        if session.board.strip():
            lines.append(f"Board/Map: {session.board.strip()}")
        if session.comments.strip():
            lines.append(f"Notes: {session.comments.strip()}")

        if game_details is not None:
            if game_details.is_cooperative:
                lines.append("Play mode (from BoardGameGeek): Cooperative game")
            elif game_details.mechanics:
                lines.append("Play mode (from BoardGameGeek): Competitive game")
            if game_details.categories:
                lines.append(f"Categories: {', '.join(game_details.categories)}")
            if game_details.mechanics:
                lines.append(f"Mechanics: {', '.join(game_details.mechanics)}")
            if game_details.description:
                lines.append(
                    f"Game summary (from BoardGameGeek): {game_details.description}"
                )

        if style_guide is not None and style_guide.voice_rules.strip():
            lines.append("")
            lines.append("Channel style and voice rules:")
            lines.append(style_guide.voice_rules.strip())

        if style_guide is not None:
            avoid_list = [p.strip() for p in style_guide.avoid_phrases if p and p.strip()]
            if avoid_list:
                lines.append("")
                lines.append(f"Words, cliches, or patterns to avoid: {', '.join(avoid_list)}")

        max_examples = max(self._history_limit, 15)
        reference_examples: list[str] = []
        seen_examples: set[str] = set()
        raw_sources: list[str] = []
        if style_guide is not None:
            raw_sources.extend(style_guide.example_titles)
        if past_titles:
            raw_sources.extend(past_titles)
        for title in raw_sources:
            clean = (title or "").strip()
            if not clean:
                continue
            key = clean.lower()
            if key in seen_examples:
                continue
            seen_examples.add(key)
            reference_examples.append(clean)
            if len(reference_examples) >= max_examples:
                break

        if reference_examples:
            lines.append("")
            lines.append(
                "Channel example titles (match this authentic voice, structure, and length):"
            )
            for title in reference_examples:
                lines.append(f"- {title}")

        should_avoid_repeats = (
            style_guide is None or style_guide.avoid_recent_ai_repeats
        )
        if should_avoid_repeats:
            cleaned_game_titles: list[str] = []
            seen_avoid: set[str] = set()
            for raw in game_recent_titles or []:
                clean = (raw or "").strip()
                if not clean:
                    continue
                key = clean.lower()
                if key in seen_avoid:
                    continue
                seen_avoid.add(key)
                cleaned_game_titles.append(clean)
                if len(cleaned_game_titles) >= _MAX_GAME_RECENT_TITLES:
                    break

            if cleaned_game_titles:
                lines.append("")
                lines.append(
                    f"Previous titles used for {session.game_name} "
                    "(do NOT reuse these titles, puns, or angles):"
                )
                for title in cleaned_game_titles:
                    lines.append(f"- {title}")

            cleaned_ai: list[str] = []
            for raw in recent_ai_titles or []:
                clean = (raw or "").strip()
                if not clean:
                    continue
                key = clean.lower()
                if key in seen_avoid:
                    continue
                seen_avoid.add(key)
                cleaned_ai.append(clean)
                if len(cleaned_ai) >= 6:
                    break

            if cleaned_ai:
                lines.append("")
                lines.append(
                    "Recent AI-generated titles (do NOT repeat these openings, jokes, or "
                    "phrasing patterns):"
                )
                for title in cleaned_ai:
                    lines.append(f"- {title}")

        lines.append("")
        if reference_examples or (style_guide is not None and style_guide.voice_rules.strip()):
            lines.append(
                "Write one new Twitch stream title for tonight's session that stays true to "
                "the channel's style guide and examples above."
            )
        else:
            lines.append(
                "Write one engaging, fun Twitch stream title for tonight's board game session "
                "referencing the game."
            )

        return system_prompt, "\n".join(lines)

    def _invoke_gemini(
        self,
        api_key: str,
        model_id: str,
        system_prompt: str,
        user_prompt: str,
    ) -> str | None:
        url = f"{GEMINI_API_BASE}/{model_id}:generateContent"
        headers = {
            "x-goog-api-key": api_key,
            "Content-Type": "application/json",
        }
        generation_config: dict[str, Any] = {
            "maxOutputTokens": _MAX_OUTPUT_TOKENS,
            "temperature": _DEFAULT_TEMPERATURE,
        }
        model_lower = model_id.lower()
        if model_lower.startswith("gemini-2.5"):
            generation_config["thinkingConfig"] = {"thinkingBudget": 0}
        elif model_lower.startswith("gemini-3"):
            generation_config["maxOutputTokens"] = _GEMINI_3_MAX_OUTPUT_TOKENS
            generation_config["thinkingConfig"] = {"thinkingLevel": "MINIMAL"}
        elif model_lower.startswith(("gemini-4", "gemini-helium")):
            generation_config["maxOutputTokens"] = _GEMINI_4_MAX_OUTPUT_TOKENS
            generation_config["thinkingConfig"] = {"thinkingLevel": "LOW"}

        payload = {
            "system_instruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"parts": [{"text": user_prompt}]}],
            "generationConfig": generation_config,
        }
        max_attempts = self._gemini_max_attempts
        started = time.monotonic()
        for attempt in range(max_attempts):
            try:
                resp = self._post_json(
                    url,
                    headers=headers,
                    payload=payload,
                    timeout=self._attempt_timeout(started, self._http_timeout),
                )
            except (requests.Timeout, requests.ConnectionError) as exc:
                delay = _compute_retry_delay(
                    attempt,
                    server_delay_seconds=None,
                    jitter_fn=self._jitter_fn,
                )
                if attempt + 1 < max_attempts and self._within_budget(started, delay):
                    logger.warning(
                        "Gemini generateContent transient %s (attempt %s/%s), retrying in %.1fs",
                        type(exc).__name__,
                        attempt + 1,
                        max_attempts,
                        delay,
                    )
                    self._sleep(delay)
                    continue
                logger.warning("Gemini generateContent error: %s", type(exc).__name__)
                return None
            except requests.RequestException as exc:
                logger.warning("Gemini generateContent error: %s", type(exc).__name__)
                return None
            except Exception as exc:
                logger.warning("Gemini generateContent unexpected error: %s", type(exc).__name__)
                return None

            if not (200 <= resp.status_code < 300):
                err_body: Any = None
                detail = ""
                try:
                    err_body = resp.json()
                    if isinstance(err_body, dict):
                        err_obj = err_body.get("error")
                        if isinstance(err_obj, dict) and err_obj.get("message"):
                            detail = f": {str(err_obj['message'])[:200]}"
                except ValueError:
                    err_body = None
                    detail = ""

                if (
                    resp.status_code in _GEMINI_RETRYABLE_STATUS_CODES
                    and attempt + 1 < max_attempts
                ):
                    server_delay = _extract_server_retry_delay(resp, err_body)
                    delay = _compute_retry_delay(
                        attempt,
                        server_delay_seconds=server_delay,
                        jitter_fn=self._jitter_fn,
                    )
                    if self._within_budget(started, delay):
                        logger.warning(
                            "Gemini generateContent transient HTTP %s (attempt %s/%s), "
                            "retrying in %.1fs%s",
                            resp.status_code,
                            attempt + 1,
                            max_attempts,
                            delay,
                            detail,
                        )
                        self._sleep(delay)
                        continue

                logger.warning(
                    "Gemini generateContent failed with HTTP %s%s",
                    resp.status_code,
                    detail,
                )
                return None

            try:
                data: Any = resp.json()
                candidates = data.get("candidates", []) if isinstance(data, dict) else []
                if not isinstance(candidates, list) or not candidates:
                    return None
                first = candidates[0]
                parts = (
                    first.get("content", {}).get("parts", []) if isinstance(first, dict) else []
                )
                text = "".join(
                    part.get("text", "")
                    for part in parts
                    if isinstance(part, dict)
                    and not part.get("thought")
                    and isinstance(part.get("text"), str)
                )
                return sanitize_stream_title(text)
            except (KeyError, TypeError, ValueError) as exc:
                logger.warning("Gemini generateContent error: %s", type(exc).__name__)
                return None
            except Exception as exc:
                logger.warning("Gemini generateContent unexpected error: %s", type(exc).__name__)
                return None

        return None

    def _fetch_past_titles(self) -> list[str]:
        if self._twitch_client is None:
            return []
        try:
            return self._twitch_client.get_recent_stream_titles(limit=self._history_limit)
        except Exception as exc:
            logger.warning("Twitch stream history lookup failed: %s", type(exc).__name__)
            return []

    def _fetch_style_guide(self) -> StreamTitleStyleGuide | None:
        if self._style_guide_provider is None:
            return None
        try:
            return self._style_guide_provider()
        except Exception as exc:
            logger.warning("Style guide lookup failed: %s", type(exc).__name__)
            return None

    def _fetch_recent_ai_titles(self) -> list[str]:
        if self._recent_ai_titles_provider is None:
            return []
        try:
            return self._recent_ai_titles_provider()
        except Exception as exc:
            logger.warning("Recent AI titles lookup failed: %s", type(exc).__name__)
            return []

    def _fetch_game_recent_titles(self, session: PlaySession) -> list[str]:
        if self._game_recent_titles_provider is None:
            return []
        try:
            return self._game_recent_titles_provider(session)
        except Exception as exc:
            logger.warning("Per-game recent titles lookup failed: %s", type(exc).__name__)
            return []

    def _fetch_game_details(self, session: PlaySession) -> BggGameDetails | None:
        if self._bgg_client is None:
            return None
        try:
            return self._bgg_client.resolve_game_details(
                bgg_id=session.bgg_id,
                game_name=session.game_name,
            )
        except Exception as exc:
            logger.warning("BGG game details lookup failed: %s", type(exc).__name__)
            return None

    def generate_titles(
        self,
        session: PlaySession,
        *,
        style_guide_override: StreamTitleStyleGuide | None = None,
        extra_recent_titles: list[str] | None = None,
    ) -> list[SuggestedStreamTitle]:
        """Generate distinct stream title suggestions for a play session."""
        if not self._enabled_provider():
            return []

        api_key = (
            (self._gemini_api_key_provider() or "").strip()
            if self._gemini_api_key_provider is not None
            else ""
        )
        model_id = (
            (self._gemini_model_provider() or "").strip()
            if self._gemini_model_provider is not None
            else ""
        )
        if not api_key or not model_id:
            return []

        style_guide = (
            style_guide_override
            if style_guide_override is not None
            else self._fetch_style_guide()
        )
        recent_ai_titles = self._fetch_recent_ai_titles()
        game_recent_titles = self._fetch_game_recent_titles(session)
        extras = [t.strip() for t in (extra_recent_titles or []) if t and t.strip()]
        if extras:
            recent_ai_titles = [*extras, *recent_ai_titles]
            game_recent_titles = [*extras, *game_recent_titles]
        should_fetch_twitch = (
            style_guide is None
            or style_guide.use_twitch_history
            or not style_guide.example_titles
        )
        filtered_twitch_titles: list[str] = []
        if should_fetch_twitch:
            raw_twitch_titles = self._fetch_past_titles()
            filtered_twitch_titles = filter_out_ai_titles(
                raw_twitch_titles,
                [*recent_ai_titles, *game_recent_titles],
            )

        game_details = self._fetch_game_details(session)
        system_prompt, user_prompt = self.build_prompt(
            session,
            past_titles=filtered_twitch_titles,
            style_guide=style_guide,
            recent_ai_titles=recent_ai_titles,
            game_recent_titles=game_recent_titles,
            game_details=game_details,
        )
        title = self._invoke_gemini(api_key, model_id, system_prompt, user_prompt)
        return [SuggestedStreamTitle(title=title)] if title else []

    @staticmethod
    def _dedupe_strings(items: Any, *, max_items: int) -> list[str]:
        if not isinstance(items, list):
            return []
        result: list[str] = []
        seen: set[str] = set()
        for raw in items:
            if not isinstance(raw, str):
                continue
            clean = raw.strip()
            if not clean:
                continue
            key = clean.lower()
            if key in seen:
                continue
            seen.add(key)
            result.append(clean)
            if len(result) >= max_items:
                break
        return result

    @staticmethod
    def _extract_gemini_error_detail(resp: Any) -> str:
        try:
            err_body: Any = resp.json()
            if isinstance(err_body, dict):
                err_obj = err_body.get("error")
                if isinstance(err_obj, dict) and err_obj.get("message"):
                    return f": {str(err_obj['message'])[:200]}"
        except ValueError:
            pass
        return ""

    def refine_style_guide(
        self,
        instruction: str,
        *,
        current_guide: StreamTitleStyleGuide,
        last_sample_titles: list[str] | None = None,
    ) -> StyleGuideRefinement:
        """Use AI reasoning to refine the StreamTitleStyleGuide."""
        clean_instruction = (instruction or "").strip()
        if not clean_instruction:
            raise ValueError("Enter an instruction for the AI assistant.")

        api_key = (
            (self._gemini_api_key_provider() or "").strip()
            if self._gemini_api_key_provider is not None
            else ""
        )
        if not api_key:
            raise ValueError("AI assistant API key is not configured.")

        model_id = (
            (self._gemini_coach_model_provider() or "").strip()
            if self._gemini_coach_model_provider is not None
            else ""
        )
        if not model_id and self._gemini_model_provider is not None:
            model_id = (self._gemini_model_provider() or "").strip()
        if not model_id:
            raise ValueError("AI model ID is not configured.")

        system_prompt = (
            "You are an expert prompt engineer helping a board game Twitch streamer refine "
            "their stream title style guide. This app uses three fields to generate one Twitch "
            "stream title (maximum 140 characters): `voice_rules`, "
            "`example_titles`, and `avoid_phrases`. "
            "Apply the user's requested edits cleanly, eliminate prompt pitfalls (such as "
            "opener repetition bias, ambiguous rules, or example titles missing game names), "
            "and preserve existing rules, examples, and avoid phrases the user did not ask to "
            "remove. Keep `example_titles` diverse (up to 12) and `avoid_phrases` concise "
            "(up to 25). Provide a brief 1-2 sentence `summary` explaining what changed."
        )

        lines: list[str] = [
            "User request:",
            clean_instruction,
            "",
            "Current voice_rules:",
            current_guide.voice_rules.strip() or "(empty)",
            "",
            "Current example_titles:",
        ]
        if current_guide.example_titles:
            lines.extend(f"- {t}" for t in current_guide.example_titles)
        else:
            lines.append("(none)")

        lines.append("")
        lines.append("Current avoid_phrases:")
        lines.append(", ".join(current_guide.avoid_phrases) or "(none)")

        cleaned_samples = [
            t.strip() for t in (last_sample_titles or []) if t and t.strip()
        ][:10]
        if cleaned_samples:
            lines.append("")
            lines.append("Most recent generated sample titles shown on screen:")
            lines.extend(f"- {t}" for t in cleaned_samples)

        generation_config: dict[str, Any] = {
            "maxOutputTokens": _GEMINI_COACH_MAX_OUTPUT_TOKENS,
            "temperature": _GEMINI_COACH_TEMPERATURE,
            "responseMimeType": "application/json",
            "responseSchema": _STYLE_GUIDE_RESPONSE_SCHEMA,
        }
        model_lower = model_id.lower()
        if model_lower.startswith(("gemini-3", "gemini-4", "gemini-helium")):
            generation_config["thinkingConfig"] = {"thinkingLevel": "HIGH"}
        elif model_lower.startswith("gemini-2.5"):
            generation_config["thinkingConfig"] = {"thinkingBudget": 4096}

        url = f"{GEMINI_API_BASE}/{model_id}:generateContent"
        headers = {
            "x-goog-api-key": api_key,
            "Content-Type": "application/json",
        }
        payload = {
            "system_instruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"parts": [{"text": "\n".join(lines)}]}],
            "generationConfig": generation_config,
        }

        last_error = "Style guide refinement failed."
        coach_max_attempts = self._gemini_coach_max_attempts
        started = time.monotonic()
        for attempt in range(coach_max_attempts):
            try:
                resp = self._post_json(
                    url,
                    headers=headers,
                    payload=payload,
                    timeout=self._attempt_timeout(started, self._coach_timeout),
                )
            except (requests.Timeout, requests.ConnectionError) as exc:
                last_error = f"AI request failed ({type(exc).__name__})."
                delay = _compute_retry_delay(
                    attempt,
                    server_delay_seconds=None,
                    jitter_fn=self._jitter_fn,
                )
                if attempt + 1 < coach_max_attempts and self._within_budget(
                    started, delay
                ):
                    logger.warning(
                        "Gemini style coach transient %s (attempt %s/%s), retrying in %.1fs",
                        type(exc).__name__,
                        attempt + 1,
                        coach_max_attempts,
                        delay,
                    )
                    self._sleep(delay)
                    continue
                logger.warning("Gemini style coach failed: %s", last_error)
                raise RuntimeError(last_error) from exc
            except requests.RequestException as exc:
                last_error = f"AI request failed ({type(exc).__name__})."
                logger.warning("Gemini style coach failed: %s", last_error)
                raise RuntimeError(last_error) from exc

            if not (200 <= resp.status_code < 300):
                err_body: Any = None
                detail = ""
                try:
                    err_body = resp.json()
                    if isinstance(err_body, dict):
                        err_obj = err_body.get("error")
                        if isinstance(err_obj, dict) and err_obj.get("message"):
                            detail = f": {str(err_obj['message'])[:200]}"
                except ValueError:
                    err_body = None
                    detail = ""
                last_error = f"AI request failed (HTTP {resp.status_code}){detail}"
                if (
                    resp.status_code in _GEMINI_RETRYABLE_STATUS_CODES
                    and attempt + 1 < coach_max_attempts
                ):
                    server_delay = _extract_server_retry_delay(resp, err_body)
                    delay = _compute_retry_delay(
                        attempt,
                        server_delay_seconds=server_delay,
                        jitter_fn=self._jitter_fn,
                    )
                    if self._within_budget(started, delay):
                        logger.warning(
                            "Gemini style coach transient HTTP %s (attempt %s/%s), "
                            "retrying in %.1fs",
                            resp.status_code,
                            attempt + 1,
                            coach_max_attempts,
                            delay,
                        )
                        self._sleep(delay)
                        continue
                logger.warning("Gemini style coach failed: %s", last_error)
                raise RuntimeError(last_error)

            finish_reason: str | None = None
            try:
                data: Any = resp.json()
                candidates = data.get("candidates", []) if isinstance(data, dict) else []
                if not isinstance(candidates, list) or not candidates:
                    logger.warning("Gemini style coach failed: no candidates returned")
                    raise RuntimeError("AI assistant returned no candidates.")
                first_candidate = candidates[0]
                if isinstance(first_candidate, dict):
                    raw_reason = first_candidate.get("finishReason")
                    if isinstance(raw_reason, str) and raw_reason.strip():
                        finish_reason = raw_reason.strip()
                parts = (
                    first_candidate.get("content", {}).get("parts", [])
                    if isinstance(first_candidate, dict)
                    else []
                )
                raw_text = "".join(
                    part.get("text", "")
                    for part in parts
                    if isinstance(part, dict)
                    and not part.get("thought")
                    and isinstance(part.get("text"), str)
                ).strip()
                cleaned_json = _CODE_FENCE_RE.sub("", raw_text).strip()
                parsed: Any = json.loads(cleaned_json)
                if not isinstance(parsed, dict):
                    logger.warning(
                        "Gemini style coach failed: unexpected JSON structure (finishReason=%s)",
                        finish_reason or "unknown",
                    )
                    raise RuntimeError("AI assistant returned unexpected JSON structure.")
            except RuntimeError:
                raise
            except (KeyError, TypeError, ValueError) as exc:
                logger.warning(
                    "Gemini style coach failed to parse JSON (finishReason=%s): %s",
                    finish_reason or "unknown",
                    type(exc).__name__,
                )
                if finish_reason == "MAX_TOKENS":
                    raise RuntimeError(
                        "AI assistant response was truncated (finishReason=MAX_TOKENS)."
                    ) from exc
                raise RuntimeError("Failed to parse AI style guide response.") from exc

            return StyleGuideRefinement(
                voice_rules=str(parsed.get("voice_rules") or "").strip(),
                example_titles=self._dedupe_strings(parsed.get("example_titles"), max_items=20),
                avoid_phrases=self._dedupe_strings(parsed.get("avoid_phrases"), max_items=30),
                summary=str(parsed.get("summary") or "").strip(),
            )

        raise RuntimeError(last_error)


class TitleTaskDispatcher:
    """Dispatches background AI title generation via async AWS Lambda or a local daemon thread."""

    def __init__(
        self,
        *,
        enabled_provider: Callable[[], bool],
        function_name_provider: Callable[[], str | None] | None = None,
        local_runner: Callable[[str], None] | None = None,
        region: str = "us-east-1",
        lambda_client: Any = None,
    ) -> None:
        self._enabled_provider = enabled_provider
        self._function_name_provider = function_name_provider
        self._local_runner = local_runner
        self._region = region
        self._lambda_client = lambda_client

    def _get_lambda_client(self) -> Any:
        if self._lambda_client is None:
            config = Config(
                retries={"max_attempts": 2, "mode": "standard"},
                connect_timeout=2,
                read_timeout=3,
            )
            self._lambda_client = boto3.client(
                "lambda",
                region_name=self._region,
                config=config,
            )
        return self._lambda_client

    def _run_local_safe(self, session_id: str) -> None:
        if self._local_runner is None:
            return
        try:
            self._local_runner(session_id)
        except Exception as exc:
            logger.warning(
                "Background AI title task failed for session %s: %s",
                session_id,
                type(exc).__name__,
            )

    def dispatch(self, session_id: str) -> bool:
        """Queue background title generation for `session_id`; returns True if dispatched."""
        clean_id = (session_id or "").strip()
        if not clean_id or not self._enabled_provider():
            return False

        fn_name = (
            (self._function_name_provider() or "").strip()
            if self._function_name_provider is not None
            else ""
        )
        if fn_name:
            try:
                self._get_lambda_client().invoke(
                    FunctionName=fn_name,
                    InvocationType="Event",
                    Payload=json.dumps({"session_id": clean_id}).encode("utf-8"),
                )
                return True
            except (ClientError, BotoCoreError) as exc:
                logger.warning(
                    "Async title worker invoke failed for %s: %s",
                    fn_name,
                    type(exc).__name__,
                )
                return False
            except Exception as exc:
                logger.warning(
                    "Unexpected error invoking title worker %s: %s",
                    fn_name,
                    type(exc).__name__,
                )
                return False

        if self._local_runner is not None:
            thread = threading.Thread(
                target=self._run_local_safe,
                args=(clean_id,),
                name=f"ai-titles-{clean_id}",
                daemon=True,
            )
            thread.start()
            return True

        return False
