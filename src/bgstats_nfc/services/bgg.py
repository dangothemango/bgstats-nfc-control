"""BoardGameGeek XML API2 search client for game name and BGG ID autocomplete."""

from __future__ import annotations

import html
import logging
import re
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable
from typing import Literal
from urllib.parse import urlencode

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

BGG_SEARCH_URL = "https://boardgamegeek.com/xmlapi2/search"
BGG_THING_URL = "https://boardgamegeek.com/xmlapi2/thing"
DEFAULT_USER_AGENT = "bgstats-nfc-control/0.1"
_MAX_CACHE_ENTRIES = 128


class BggSearchResult(BaseModel):
    """Single autocomplete suggestion from BoardGameGeek or the local library."""

    bgg_id: int | None = None
    name: str
    year_published: int | None = None
    item_type: str = "boardgame"
    source: Literal["bgg", "library"] = "bgg"
    game_id: str | None = None
    has_tag: bool | None = None


class BggSearchResponse(BaseModel):
    """Search response containing ranked results and any non-fatal warning."""

    query: str
    results: list[BggSearchResult] = Field(default_factory=list)
    warning: str | None = None


class BggGameArtwork(BaseModel):
    """Cover art and thumbnail URLs fetched from BGG XML API2 `/thing`."""

    bgg_id: int
    image_url: str | None = None
    thumbnail_url: str | None = None


class BggGameDetails(BaseModel):
    """Rich game metadata fetched from BGG XML API2 `/thing`."""

    bgg_id: int
    name: str | None = None
    year_published: int | None = None
    min_players: int | None = None
    max_players: int | None = None
    description: str = ""
    categories: list[str] = Field(default_factory=list)
    mechanics: list[str] = Field(default_factory=list)
    is_cooperative: bool = False
    image_url: str | None = None
    thumbnail_url: str | None = None


_WHITESPACE_RE = re.compile(r"\s+")


def _clean_http_url(raw: str | None) -> str | None:
    if not raw:
        return None
    stripped = raw.strip()
    if stripped.startswith(("https://", "http://")):
        return stripped
    return None


def _clean_bgg_description(raw: str | None, max_chars: int = 500) -> str:
    if not raw:
        return ""
    unescaped = html.unescape(raw)
    collapsed = _WHITESPACE_RE.sub(" ", unescaped).strip()
    if len(collapsed) <= max_chars:
        return collapsed
    limit = max(0, max_chars - 3)
    trimmed = collapsed[:limit].rstrip()
    if " " in trimmed:
        word_boundary = trimmed.rsplit(" ", 1)[0].rstrip()
        if word_boundary:
            trimmed = word_boundary
    return f"{trimmed}..."


def _parse_int_attr(node: ET.Element | None, attr: str = "value") -> int | None:
    if node is None:
        return None
    raw = (node.attrib.get(attr) or "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _parse_link_values(item: ET.Element, link_type: str, *, max_items: int) -> list[str]:
    values: list[str] = []
    seen: set[str] = set()
    for link in item.findall("link"):
        if (link.attrib.get("type") or "").strip() != link_type:
            continue
        val = (link.attrib.get("value") or "").strip()
        if not val:
            continue
        key = val.lower()
        if key in seen:
            continue
        seen.add(key)
        values.append(val)
        if len(values) >= max_items:
            break
    return values


def parse_bgg_thing_details_xml(xml_bytes: bytes, bgg_id: int) -> BggGameDetails | None:
    """Parse BGG XML API2 `/thing` payload into structured game metadata."""
    root = ET.fromstring(xml_bytes)
    items = root.findall("item")
    if not items:
        return None

    target_item = next(
        (it for it in items if (it.attrib.get("id") or "").strip() == str(bgg_id)),
        items[0],
    )

    primary_name: str | None = None
    fallback_name: str | None = None
    for node in target_item.findall("name"):
        val = (node.attrib.get("value") or "").strip()
        if not val:
            continue
        if node.attrib.get("type") == "primary":
            primary_name = val
            break
        if fallback_name is None:
            fallback_name = val

    desc_node = target_item.find("description")
    image_node = target_item.find("image")
    thumb_node = target_item.find("thumbnail")

    categories = _parse_link_values(target_item, "boardgamecategory", max_items=8)
    mechanics = _parse_link_values(target_item, "boardgamemechanic", max_items=10)
    is_cooperative = any(m.lower() == "cooperative game" for m in mechanics)

    return BggGameDetails(
        bgg_id=bgg_id,
        name=primary_name or fallback_name,
        year_published=_parse_int_attr(target_item.find("yearpublished")),
        min_players=_parse_int_attr(target_item.find("minplayers")),
        max_players=_parse_int_attr(target_item.find("maxplayers")),
        description=_clean_bgg_description(desc_node.text if desc_node is not None else None),
        categories=categories,
        mechanics=mechanics,
        is_cooperative=is_cooperative,
        image_url=_clean_http_url(image_node.text if image_node is not None else None),
        thumbnail_url=_clean_http_url(thumb_node.text if thumb_node is not None else None),
    )


def parse_bgg_thing_artwork_xml(xml_bytes: bytes, bgg_id: int) -> BggGameArtwork | None:
    """Parse BGG XML API2 `/thing` payload for `<image>` and `<thumbnail>` URLs."""
    root = ET.fromstring(xml_bytes)
    items = root.findall("item")
    if not items:
        return None

    target_item = next(
        (it for it in items if (it.attrib.get("id") or "").strip() == str(bgg_id)),
        items[0],
    )
    image_node = target_item.find("image")
    thumb_node = target_item.find("thumbnail")
    image_url = _clean_http_url(image_node.text if image_node is not None else None)
    thumbnail_url = _clean_http_url(thumb_node.text if thumb_node is not None else None)

    if not image_url and not thumbnail_url:
        return None
    return BggGameArtwork(
        bgg_id=bgg_id,
        image_url=image_url,
        thumbnail_url=thumbnail_url,
    )


def _default_fetcher(url: str, headers: dict[str, str], timeout_seconds: float) -> bytes:
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
        return resp.read()


def parse_bgg_search_xml(
    xml_bytes: bytes,
    query: str,
    limit: int = 10,
) -> list[BggSearchResult]:
    """Parse BGG XML API2 `/search` payload into deduplicated, ranked results."""
    root = ET.fromstring(xml_bytes)
    seen_ids: set[int] = set()
    parsed: list[BggSearchResult] = []

    for item in root.findall("item"):
        raw_id = item.attrib.get("id", "").strip()
        if not raw_id:
            continue
        try:
            bgg_id = int(raw_id)
        except ValueError:
            continue
        if bgg_id <= 0 or bgg_id in seen_ids:
            continue

        item_type = item.attrib.get("type", "boardgame").strip() or "boardgame"
        name_nodes = item.findall("name")
        primary_name: str | None = None
        fallback_name: str | None = None
        for node in name_nodes:
            val = (node.attrib.get("value") or "").strip()
            if not val:
                continue
            if node.attrib.get("type") == "primary":
                primary_name = val
                break
            if fallback_name is None:
                fallback_name = val

        chosen_name = primary_name or fallback_name
        if not chosen_name:
            continue

        year_published: int | None = None
        year_node = item.find("yearpublished")
        if year_node is not None:
            raw_year = (year_node.attrib.get("value") or "").strip()
            if raw_year:
                try:
                    year_published = int(raw_year)
                except ValueError:
                    year_published = None

        seen_ids.add(bgg_id)
        parsed.append(
            BggSearchResult(
                bgg_id=bgg_id,
                name=chosen_name,
                year_published=year_published,
                item_type=item_type,
                source="bgg",
            )
        )

    q_lower = query.strip().lower()

    def _sort_key(result: BggSearchResult) -> tuple[int, int, int, str]:
        name_lower = result.name.lower()
        if name_lower == q_lower:
            match_tier = 0
        elif name_lower.startswith(q_lower):
            match_tier = 1
        else:
            match_tier = 2
        type_tier = 0 if result.item_type == "boardgame" else 1
        return (match_tier, type_tier, len(result.name), name_lower)

    parsed.sort(key=_sort_key)
    return parsed[: max(1, limit)]


class BggClient:
    """Client for BoardGameGeek XML API2 search with caching and graceful degradation."""

    def __init__(
        self,
        *,
        api_token: str | None = None,
        token_provider: Callable[[], str | None] | None = None,
        fetcher: Callable[[str, dict[str, str], float], bytes] | None = None,
        timeout_seconds: float = 6.0,
        cache_ttl_seconds: int = 300,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._api_token = api_token
        self._token_provider = token_provider
        self._fetcher = fetcher or _default_fetcher
        self._timeout_seconds = timeout_seconds
        self._cache_ttl_seconds = cache_ttl_seconds
        self._clock = clock or time.monotonic
        self._cache: dict[tuple[str, int], tuple[float, list[BggSearchResult]]] = {}
        self._artwork_cache: dict[int, tuple[float, BggGameArtwork | None]] = {}
        self._details_cache: dict[int, tuple[float, BggGameDetails | None]] = {}

    def _resolve_token(self) -> str | None:
        if self._api_token:
            return self._api_token
        if self._token_provider is not None:
            return self._token_provider()
        return None

    def search_games(self, query: str, limit: int = 10) -> BggSearchResponse:
        """Search BoardGameGeek for board games matching `query`."""
        clean = query.strip()
        clamped_limit = max(1, min(limit, 25))
        if len(clean) < 2:
            return BggSearchResponse(query=clean)

        cache_key = (clean.lower(), clamped_limit)
        now = self._clock()
        cached = self._cache.get(cache_key)
        if cached is not None:
            expires_at, cached_results = cached
            if now < expires_at:
                return BggSearchResponse(query=clean, results=list(cached_results))
            self._cache.pop(cache_key, None)

        url = f"{BGG_SEARCH_URL}?{urlencode({'query': clean, 'type': 'boardgame'})}"
        headers = {
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "application/xml",
        }
        token = self._resolve_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"

        try:
            raw_xml = self._fetcher(url, headers, self._timeout_seconds)
            results = parse_bgg_search_xml(raw_xml, query=clean, limit=clamped_limit)
        except urllib.error.HTTPError as exc:
            logger.warning("BGG search HTTP error %s for query=%r", exc.code, clean)
            if exc.code in {401, 403}:
                warning = "BGG API authorization required or token rejected."
            elif exc.code == 429:
                warning = "BGG search rate limit reached — please wait a moment."
            else:
                warning = f"BGG search failed (HTTP {exc.code})."
            return BggSearchResponse(query=clean, warning=warning)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            logger.warning("BGG search network error for query=%r: %s", clean, exc)
            return BggSearchResponse(
                query=clean,
                warning="BGG search is temporarily unavailable.",
            )
        except ET.ParseError as exc:
            logger.warning("BGG search XML parse error for query=%r: %s", clean, exc)
            return BggSearchResponse(
                query=clean,
                warning="Received an invalid response from BGG search.",
            )

        if len(self._cache) >= _MAX_CACHE_ENTRIES:
            self._cache.clear()
        self._cache[cache_key] = (now + self._cache_ttl_seconds, list(results))
        return BggSearchResponse(query=clean, results=results)

    def get_game_artwork(self, bgg_id: int) -> BggGameArtwork | None:
        """Fetch cover art and thumbnail URLs for a BGG game ID."""
        if bgg_id <= 0:
            return None

        now = self._clock()
        cached = self._artwork_cache.get(bgg_id)
        if cached is not None:
            expires_at, cached_artwork = cached
            if now < expires_at:
                return cached_artwork
            self._artwork_cache.pop(bgg_id, None)

        url = f"{BGG_THING_URL}?{urlencode({'id': bgg_id})}"
        headers = {
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "application/xml",
        }
        token = self._resolve_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"

        try:
            raw_xml = self._fetcher(url, headers, self._timeout_seconds)
            artwork = parse_bgg_thing_artwork_xml(raw_xml, bgg_id=bgg_id)
        except urllib.error.HTTPError as exc:
            logger.warning("BGG thing HTTP error %s for bgg_id=%s", exc.code, bgg_id)
            return None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            logger.warning("BGG thing network error for bgg_id=%s: %s", bgg_id, exc)
            return None
        except ET.ParseError as exc:
            logger.warning("BGG thing XML parse error for bgg_id=%s: %s", bgg_id, exc)
            return None

        if len(self._artwork_cache) >= _MAX_CACHE_ENTRIES:
            self._artwork_cache.clear()
        self._artwork_cache[bgg_id] = (now + self._cache_ttl_seconds, artwork)
        return artwork

    def get_game_details(self, bgg_id: int) -> BggGameDetails | None:
        """Fetch structured metadata (play mode, categories, mechanics, summary) from BGG."""
        if bgg_id <= 0:
            return None

        now = self._clock()
        cached = self._details_cache.get(bgg_id)
        if cached is not None:
            expires_at, cached_details = cached
            if now < expires_at:
                return cached_details
            self._details_cache.pop(bgg_id, None)

        url = f"{BGG_THING_URL}?{urlencode({'id': bgg_id})}"
        headers = {
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "application/xml",
        }
        token = self._resolve_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"

        try:
            raw_xml = self._fetcher(url, headers, self._timeout_seconds)
            details = parse_bgg_thing_details_xml(raw_xml, bgg_id=bgg_id)
        except urllib.error.HTTPError as exc:
            logger.warning("BGG thing details HTTP error %s for bgg_id=%s", exc.code, bgg_id)
            return None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            logger.warning("BGG thing details network error for bgg_id=%s: %s", bgg_id, exc)
            return None
        except ET.ParseError as exc:
            logger.warning("BGG thing details XML parse error for bgg_id=%s: %s", bgg_id, exc)
            return None

        if len(self._details_cache) >= _MAX_CACHE_ENTRIES:
            self._details_cache.clear()
        self._details_cache[bgg_id] = (now + self._cache_ttl_seconds, details)
        return details

    def resolve_game_details(
        self,
        *,
        bgg_id: int | None = None,
        game_name: str | None = None,
    ) -> BggGameDetails | None:
        """Resolve BGG game details by explicit ID, falling back to name search."""
        if bgg_id is not None and bgg_id > 0:
            return self.get_game_details(bgg_id)

        clean_name = (game_name or "").strip()
        if len(clean_name) < 2:
            return None

        search_resp = self.search_games(clean_name, limit=5)
        with_ids = [r for r in search_resp.results if r.bgg_id is not None and r.bgg_id > 0]
        if not with_ids:
            return None

        lower_name = clean_name.lower()
        chosen = next(
            (r for r in with_ids if r.name.strip().lower() == lower_name),
            None,
        )
        if chosen is None:
            chosen = next(
                (r for r in with_ids if r.item_type == "boardgame"),
                with_ids[0],
            )
        assert chosen.bgg_id is not None
        return self.get_game_details(chosen.bgg_id)
