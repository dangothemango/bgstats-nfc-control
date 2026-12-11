"""Unit tests for BoardGameGeek XML API2 search client and XML parser."""

from __future__ import annotations

import io
import urllib.error
from email.message import Message

from bgstats_nfc.services.bgg import (
    BggClient,
    parse_bgg_search_xml,
    parse_bgg_thing_artwork_xml,
)


def test_parse_bgg_search_xml_ranks_and_deduplicates() -> None:
    xml_payload = b"""<?xml version="1.0" encoding="utf-8"?>
    <items total="5">
      <item type="boardgameexpansion" id="365224">
        <name type="primary" value="Cascadia: Landmarks"/>
        <yearpublished value="2022"/>
      </item>
      <item type="boardgame" id="999001">
        <name type="alternate" value="Super Cascadia"/>
      </item>
      <item type="boardgame" id="295947">
        <name type="primary" value="Cascadia"/>
        <yearpublished value="2021"/>
      </item>
      <item type="boardgame" id="295947">
        <name type="primary" value="Cascadia Duplicate"/>
        <yearpublished value="2021"/>
      </item>
      <item type="boardgame" id="399123">
        <name type="primary" value="Cascadia Rolling Hills"/>
        <yearpublished value="2024"/>
      </item>
    </items>
    """

    results = parse_bgg_search_xml(xml_payload, query="cascadia", limit=10)
    assert [r.bgg_id for r in results] == [295947, 399123, 365224, 999001]
    assert results[0].name == "Cascadia"
    assert results[0].year_published == 2021
    assert results[1].name == "Cascadia Rolling Hills"
    assert results[2].item_type == "boardgameexpansion"
    assert results[3].name == "Super Cascadia"
    assert results[3].year_published is None


def test_bgg_client_sends_bearer_token_and_caches() -> None:
    calls: list[tuple[str, dict[str, str], float]] = []
    now = 100.0

    def _clock() -> float:
        return now

    def _fetcher(url: str, headers: dict[str, str], timeout: float) -> bytes:
        calls.append((url, headers, timeout))
        return b"""<?xml version="1.0" encoding="utf-8"?>
        <items total="1">
          <item type="boardgame" id="295947">
            <name type="primary" value="Cascadia"/>
            <yearpublished value="2021"/>
          </item>
        </items>
        """

    client = BggClient(
        token_provider=lambda: "secret-bgg-token",
        fetcher=_fetcher,
        cache_ttl_seconds=300,
        clock=_clock,
    )

    resp1 = client.search_games("  Cascadia ", limit=8)
    assert resp1.warning is None
    assert len(resp1.results) == 1
    assert resp1.results[0].bgg_id == 295947
    assert len(calls) == 1
    assert "query=Cascadia" in calls[0][0]
    assert "type=boardgame" in calls[0][0]
    assert calls[0][1]["Authorization"] == "Bearer secret-bgg-token"

    # Within TTL -> served from cache without calling fetcher
    now = 250.0
    resp2 = client.search_games("cascadia", limit=8)
    assert len(resp2.results) == 1
    assert len(calls) == 1

    # Past TTL -> refetches
    now = 401.0
    resp3 = client.search_games("cascadia", limit=8)
    assert len(resp3.results) == 1
    assert len(calls) == 2


def test_bgg_client_handles_errors_gracefully() -> None:
    def _make_http_error(code: int) -> urllib.error.HTTPError:
        return urllib.error.HTTPError(
            url="https://boardgamegeek.com/xmlapi2/search",
            code=code,
            msg="Error",
            hdrs=Message(),
            fp=io.BytesIO(b""),
        )

    call_count = 0

    def _http_401(_u: str, _h: dict[str, str], _t: float) -> bytes:
        nonlocal call_count
        call_count += 1
        raise _make_http_error(401)

    c401 = BggClient(fetcher=_http_401)
    r401 = c401.search_games("cascadia")
    assert r401.results == []
    assert r401.warning is not None
    assert "authorization" in r401.warning.lower()
    # Error responses are not cached
    c401.search_games("cascadia")
    assert call_count == 2

    def _http_429(_u: str, _h: dict[str, str], _t: float) -> bytes:
        raise _make_http_error(429)

    r429 = BggClient(fetcher=_http_429).search_games("cascadia")
    assert r429.results == []
    assert r429.warning is not None
    assert "rate limit" in r429.warning.lower()

    def _url_err(_u: str, _h: dict[str, str], _t: float) -> bytes:
        raise urllib.error.URLError("dns failure")

    r_net = BggClient(fetcher=_url_err).search_games("cascadia")
    assert r_net.results == []
    assert r_net.warning is not None
    assert "unavailable" in r_net.warning.lower()

    def _bad_xml(_u: str, _h: dict[str, str], _t: float) -> bytes:
        return b"<items><unclosed>"

    r_xml = BggClient(fetcher=_bad_xml).search_games("cascadia")
    assert r_xml.results == []
    assert r_xml.warning is not None
    assert "invalid response" in r_xml.warning.lower()


def test_parse_bgg_thing_artwork_xml() -> None:
    xml_payload = b"""<?xml version="1.0" encoding="utf-8"?>
    <items>
      <item type="boardgame" id="295947">
        <thumbnail>
          https://cf.geekdo-images.com/thumb/pic5100691.jpg
        </thumbnail>
        <image>
          https://cf.geekdo-images.com/original/pic5100691.jpg
        </image>
      </item>
    </items>
    """
    art = parse_bgg_thing_artwork_xml(xml_payload, bgg_id=295947)
    assert art is not None
    assert art.bgg_id == 295947
    assert art.image_url == "https://cf.geekdo-images.com/original/pic5100691.jpg"
    assert art.thumbnail_url == "https://cf.geekdo-images.com/thumb/pic5100691.jpg"

    # Rejects non-http(s) schemes
    unsafe_xml = b"""<?xml version="1.0" encoding="utf-8"?>
    <items>
      <item type="boardgame" id="295947">
        <thumbnail>javascript:alert(1)</thumbnail>
        <image>data:text/html,xss</image>
      </item>
    </items>
    """
    assert parse_bgg_thing_artwork_xml(unsafe_xml, bgg_id=295947) is None
    assert parse_bgg_thing_artwork_xml(b"<items/>", bgg_id=295947) is None


def test_bgg_client_get_game_artwork_fetches_caches_and_handles_errors() -> None:
    calls: list[tuple[str, dict[str, str]]] = []
    now = 10.0

    def _clock() -> float:
        return now

    def _fetcher(url: str, headers: dict[str, str], _timeout: float) -> bytes:
        calls.append((url, headers))
        return b"""<?xml version="1.0" encoding="utf-8"?>
        <items>
          <item type="boardgame" id="295947">
            <thumbnail>https://cf.geekdo-images.com/thumb/pic5100691.jpg</thumbnail>
            <image>https://cf.geekdo-images.com/original/pic5100691.jpg</image>
          </item>
        </items>
        """

    client = BggClient(
        token_provider=lambda: "secret-bgg-token",
        fetcher=_fetcher,
        cache_ttl_seconds=300,
        clock=_clock,
    )

    art1 = client.get_game_artwork(295947)
    assert art1 is not None
    assert art1.image_url == "https://cf.geekdo-images.com/original/pic5100691.jpg"
    assert len(calls) == 1
    assert "xmlapi2/thing?id=295947" in calls[0][0]
    assert calls[0][1]["Authorization"] == "Bearer secret-bgg-token"

    # Within TTL -> cached
    now = 150.0
    art2 = client.get_game_artwork(295947)
    assert art2 == art1
    assert len(calls) == 1

    # Past TTL -> refetches
    now = 315.0
    client.get_game_artwork(295947)
    assert len(calls) == 2

    # Errors return None without crashing
    def _http_401(_u: str, _h: dict[str, str], _t: float) -> bytes:
        raise urllib.error.HTTPError(
            url="https://boardgamegeek.com/xmlapi2/thing?id=295947",
            code=401,
            msg="Unauthorized",
            hdrs=Message(),
            fp=io.BytesIO(b""),
        )

    assert BggClient(fetcher=_http_401).get_game_artwork(295947) is None
    assert (
        BggClient(
            fetcher=lambda _u, _h, _t: (_ for _ in ()).throw(urllib.error.URLError("net"))
        ).get_game_artwork(295947)
        is None
    )
    assert BggClient(fetcher=lambda _u, _h, _t: b"<items><bad").get_game_artwork(295947) is None
