"""Unit tests for BoardGameGeek XML API2 search client and XML parser."""

from __future__ import annotations

import io
import urllib.error
from email.message import Message

from bgstats_nfc.services.bgg import (
    BggClient,
    parse_bgg_search_xml,
    parse_bgg_thing_artwork_xml,
    parse_bgg_thing_details_xml,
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


def test_parse_bgg_thing_details_xml() -> None:
    coop_desc = "Save the world together &amp; stop four deadly diseases. " + ("word " * 120)
    coop_xml = f"""<?xml version="1.0" encoding="utf-8"?>
    <items>
      <item type="boardgame" id="30549">
        <thumbnail>https://cf.geekdo-images.com/thumb/pandemic.jpg</thumbnail>
        <image>https://cf.geekdo-images.com/original/pandemic.jpg</image>
        <name type="primary" value="Pandemic"/>
        <name type="alternate" value="Pandemie"/>
        <yearpublished value="2008"/>
        <minplayers value="2"/>
        <maxplayers value="4"/>
        <description>{coop_desc}</description>
        <link type="boardgamecategory" id="1084" value="Medical"/>
        <link type="boardgamecategory" id="1084" value="medical"/>
        <link type="boardgamemechanic" id="2023" value="Cooperative Game"/>
        <link type="boardgamemechanic" id="2040" value="Hand Management"/>
      </item>
    </items>
    """.encode()

    details = parse_bgg_thing_details_xml(coop_xml, bgg_id=30549)
    assert details is not None
    assert details.bgg_id == 30549
    assert details.name == "Pandemic"
    assert details.year_published == 2008
    assert details.min_players == 2
    assert details.max_players == 4
    assert details.is_cooperative is True
    assert details.categories == ["Medical"]
    assert details.mechanics == ["Cooperative Game", "Hand Management"]
    assert details.description.startswith("Save the world together & stop four deadly diseases.")
    assert len(details.description) <= 500
    assert details.description.endswith("...")
    assert details.image_url == "https://cf.geekdo-images.com/original/pandemic.jpg"

    comp_xml = b"""<?xml version="1.0" encoding="utf-8"?>
    <items>
      <item type="boardgame" id="295947">
        <name type="primary" value="Cascadia"/>
        <yearpublished value="2021"/>
        <minplayers value="1"/>
        <maxplayers value="4"/>
        <description>A puzzly tile-laying game.</description>
        <link type="boardgamecategory" id="1089" value="Animals"/>
        <link type="boardgamemechanic" id="2002" value="Tile Placement"/>
      </item>
    </items>
    """
    comp = parse_bgg_thing_details_xml(comp_xml, bgg_id=295947)
    assert comp is not None
    assert comp.is_cooperative is False
    assert comp.categories == ["Animals"]
    assert comp.mechanics == ["Tile Placement"]
    assert comp.description == "A puzzly tile-laying game."
    assert parse_bgg_thing_details_xml(b"<items/>", bgg_id=295947) is None


def test_bgg_client_get_and_resolve_game_details() -> None:
    calls: list[str] = []
    now = 100.0

    def _clock() -> float:
        return now

    def _fetcher(url: str, _headers: dict[str, str], _timeout: float) -> bytes:
        calls.append(url)
        if "xmlapi2/search" in url:
            return b"""<?xml version="1.0" encoding="utf-8"?>
            <items>
              <item type="boardgameexpansion" id="999">
                <name type="primary" value="Pandemic: On the Brink"/>
              </item>
              <item type="boardgame" id="30549">
                <name type="primary" value="Pandemic"/>
              </item>
            </items>
            """
        if "id=30549" in url:
            return b"""<?xml version="1.0" encoding="utf-8"?>
            <items>
              <item type="boardgame" id="30549">
                <name type="primary" value="Pandemic"/>
                <description>Work together to cure four diseases.</description>
                <link type="boardgamemechanic" id="2023" value="Cooperative Game"/>
              </item>
            </items>
            """
        return b"<items/>"

    client = BggClient(fetcher=_fetcher, cache_ttl_seconds=300, clock=_clock)

    # Resolve by explicit bgg_id (no search call) + TTL cache
    d1 = client.resolve_game_details(bgg_id=30549, game_name="Wrong Name")
    assert d1 is not None
    assert d1.name == "Pandemic"
    assert d1.is_cooperative is True
    assert len(calls) == 1
    assert "xmlapi2/thing?id=30549" in calls[0]

    now = 200.0
    d2 = client.get_game_details(30549)
    assert d2 == d1
    assert len(calls) == 1

    # Resolve by name when bgg_id is None (prefers exact boardgame match)
    calls.clear()
    d3 = client.resolve_game_details(bgg_id=None, game_name="pandemic")
    assert d3 is not None
    assert d3.bgg_id == 30549
    assert len(calls) == 1  # search called; thing served from cache
    assert "xmlapi2/search" in calls[0]

    # Errors return None cleanly
    err_client = BggClient(
        fetcher=lambda _u, _h, _t: (_ for _ in ()).throw(urllib.error.URLError("offline"))
    )
    assert err_client.get_game_details(30549) is None
    assert err_client.resolve_game_details(bgg_id=None, game_name="Pandemic") is None
