"""End-to-end FastAPI web and API tests."""

from __future__ import annotations

import re
from unittest.mock import MagicMock

from botocore.exceptions import ClientError
from fastapi.testclient import TestClient

from bgstats_nfc.config import SecretResolver, Settings
from bgstats_nfc.repo import NfcRepository
from bgstats_nfc.services.bgg import BggClient
from bgstats_nfc.services.sheets_sync import SheetsSyncService
from bgstats_nfc.web.app import create_app


def _make_client(
    repo: NfcRepository,
    token: str = "test-secret-token",
    bgg_client: BggClient | None = None,
) -> TestClient:
    settings = Settings(
        table_name="unused-in-test",
        base_url="https://nfc.example.com",
        owner_api_token=token,
        cookie_secure=False,
    )
    sheets = SheetsSyncService(repo=repo)
    active_bgg = bgg_client or BggClient(fetcher=lambda _u, _h, _t: b"<items/>")
    app = create_app(
        settings=settings,
        repo=repo,
        sheets_sync=sheets,
        bgg_client=active_bgg,
    )
    return TestClient(app)


def test_auth_enforcement_and_setup_cookie(repo: NfcRepository) -> None:
    client = _make_client(repo)

    # /health is unauthenticated
    assert client.get("/health").status_code == 200

    # Protected HTML and API routes return 401 when unpaired
    r_home = client.get("/")
    assert r_home.status_code == 401
    assert "Device Not Paired" in r_home.text

    r_api = client.get("/api/games")
    assert r_api.status_code == 401
    assert r_api.json() == {"detail": "Unauthorized"}

    # Invalid setup token is rejected
    r_bad = client.get("/auth/setup?token=wrong")
    assert r_bad.status_code == 401

    # Open redirect attempts fall back to "/"
    r_open_redir = client.get(
        "/auth/setup?token=test-secret-token&next=//evil.com/steal",
        follow_redirects=False,
    )
    assert r_open_redir.status_code == 303
    assert r_open_redir.headers["location"] == "/"
    assert "bgstats_nfc_auth" in r_open_redir.cookies

    # Now authenticated via cookie
    assert client.get("/").status_code == 200


def test_full_end_to_end_http_workflow(repo: NfcRepository) -> None:
    client = _make_client(repo)
    assert client.get("/auth/setup?token=test-secret-token").status_code == 200

    # 1. Generate batch of 2 tag IDs ephemerally (not stored in DynamoDB yet)
    r_prov = client.post(
        "/api/tags/provision",
        json={"count": 2, "batch_id": "pack-1"},
    )
    assert r_prov.status_code == 200
    prov_tags = r_prov.json()["tags"]
    assert len(prov_tags) == 2
    shelf_tag_id = prov_tags[0]["tag_id"]
    game_tag_id = prov_tags[1]["tag_id"]
    assert repo.list_tags() == []

    # Revisiting /admin/provision shows Generate & Copy with no pre-generated URL
    r_prov_page = client.get("/admin/provision")
    assert r_prov_page.status_code == 200
    assert 'id="generate-tag-btn"' in r_prov_page.text
    assert 'id="generated-tag-box" class="stepper-box stack" hidden' in r_prov_page.text

    # 2. Tap unregistered tag -> auto-provisions it in DynamoDB & redirects 303 to /register/{id}
    r_tap_unreg = client.get(f"/t/{shelf_tag_id}", follow_redirects=False)
    assert r_tap_unreg.status_code == 303
    assert r_tap_unreg.headers["location"] == f"/register/{shelf_tag_id}"
    auto_shelf_tag = repo.get_tag(shelf_tag_id)
    assert auto_shelf_tag is not None
    assert auto_shelf_tag.status == "UNREGISTERED"

    # 3. Register Shelf tag
    r_reg_shelf = client.post(
        f"/register/{shelf_tag_id}/shelf",
        data={"name": "Kallax A1", "room": "Game Room", "notes": "Top row"},
        follow_redirects=False,
    )
    assert r_reg_shelf.status_code == 303
    assert r_reg_shelf.headers["location"].startswith("/view/shelf/")

    # 4. Register Game tag (with blank optional fields like browser HTML forms send)
    r_reg_game = client.post(
        f"/register/{game_tag_id}/game",
        data={
            "name": "Cascadia",
            "bgg_id": "295947",
            "shelf_id": "",
            "existing_game_id": "",
            "highest_wins": "true",
        },
        follow_redirects=False,
    )
    assert r_reg_game.status_code == 303
    game_path = r_reg_game.headers["location"]
    assert game_path.startswith("/games/")
    game_id = game_path.split("/")[-1]

    # 5. Tap Shelf tag -> enter Shelf Mode
    r_shelf_tap = client.get(f"/t/{shelf_tag_id}", follow_redirects=False)
    assert r_shelf_tap.status_code == 303
    assert "/view/shelf-mode/" in r_shelf_tap.headers["location"]
    assert "status=active" in r_shelf_tap.headers["location"]

    # 6. Tap Game tag while in Shelf Mode -> game shelved
    r_game_shelve = client.get(f"/t/{game_tag_id}", follow_redirects=False)
    assert r_game_shelve.status_code == 303
    assert r_game_shelve.headers["location"].startswith(f"/view/shelved/{game_id}")
    r_shelved_page = client.get(r_game_shelve.headers["location"])
    assert r_shelved_page.status_code == 200
    assert "Kallax A1" in r_shelved_page.text
    assert "Undo Move" in r_shelved_page.text

    # 7. Undo move reverts shelf to unassigned
    r_undo = client.post(
        f"/games/{game_id}/shelf",
        data={"shelf_id": "", "next": f"/games/{game_id}"},
        follow_redirects=False,
    )
    assert r_undo.status_code == 303
    assert repo.get_game(game_id).shelf_id is None  # type: ignore[union-attr]

    # 8. Tap Shelf tag again -> exits Shelf Mode
    r_shelf_off = client.get(f"/t/{shelf_tag_id}", follow_redirects=False)
    assert r_shelf_off.status_code == 303
    assert "status=ended" in r_shelf_off.headers["location"]

    # 9. Tap Game tag outside Shelf Mode -> opens Game Landing Page with BG Stats link
    r_game_open = client.get(f"/t/{game_tag_id}", follow_redirects=False)
    assert r_game_open.status_code == 303
    assert r_game_open.headers["location"] == f"/games/{game_id}"

    r_game_page = client.get(f"/games/{game_id}")
    assert r_game_page.status_code == 200
    assert "Cascadia" in r_game_page.text
    assert "https://app.bgstatsapp.com/addPlay.html?gameId=295947&amp;location=Home" in (
        r_game_page.text
    )

    # 10. Edit game details
    r_edit = client.post(
        f"/games/{game_id}/edit",
        data={"name": "Cascadia Landmarks", "bgg_id": "295947", "highest_wins": "true"},
        follow_redirects=False,
    )
    assert r_edit.status_code == 303
    assert repo.get_game(game_id).name == "Cascadia Landmarks"  # type: ignore[union-attr]

    # 11. Stored tags CSV export includes both registered tags
    r_csv = client.get("/admin/provision/export.csv")
    assert r_csv.status_code == 200
    assert "text/csv" in r_csv.headers["content-type"]
    assert shelf_tag_id in r_csv.text
    assert game_tag_id in r_csv.text


def test_bearer_api_routes(repo: NfcRepository) -> None:
    client = _make_client(repo)
    headers = {"Authorization": "Bearer test-secret-token"}

    r_prov = client.post(
        "/api/tags/provision",
        json={"count": 1, "batch_id": "api-pack"},
        headers=headers,
    )
    assert r_prov.status_code == 200
    tag_id = r_prov.json()["tags"][0]["tag_id"]

    r_tap = client.post(f"/api/tap/{tag_id}", headers=headers)
    assert r_tap.status_code == 200
    assert r_tap.json()["kind"] == "REGISTER"

    assert client.get("/api/games", headers=headers).json() == {"games": []}
    assert client.get("/api/shelves", headers=headers).json() == {"shelves": []}
    assert client.get("/api/state", headers=headers).json() == {
        "shelf_mode": None,
        "active_session": None,
    }


def test_secret_resolver_caches_and_handles_missing() -> None:
    mock_ssm = MagicMock()
    mock_ssm.get_parameter.side_effect = [
        {"Parameter": {"Value": "ssm-owner-secret"}},
        ClientError(
            {"Error": {"Code": "ParameterNotFound", "Message": "Not found"}},
            "GetParameter",
        ),
        {"Parameter": {"Value": "sheet-123"}},
    ]
    resolver = SecretResolver(ssm_client=mock_ssm)
    settings = Settings(ssm_prefix="/bgstats-nfc")

    assert settings.get_owner_api_token(resolver) == "ssm-owner-secret"
    # Second call uses cache, no extra SSM request
    assert settings.get_owner_api_token(resolver) == "ssm-owner-secret"
    # Missing parameter returns None and is NOT cached forever
    assert settings.get_google_sheet_id(resolver) is None
    assert settings.get_google_sheet_id(resolver) == "sheet-123"
    assert mock_ssm.get_parameter.call_count == 3


def test_register_page_auto_populates_initial_shelf_during_shelf_mode(
    repo: NfcRepository,
) -> None:
    client = _make_client(repo)
    assert client.get("/auth/setup?token=test-secret-token").status_code == 200

    r_s1 = client.post(
        "/register/sh000001/shelf",
        data={"name": "Kallax A1", "room": "Game Room"},
        follow_redirects=False,
    )
    assert r_s1.status_code == 303
    shelf_a_id = r_s1.headers["location"].split("/")[-1]

    r_s2 = client.post(
        "/register/sh000002/shelf",
        data={"name": "Kallax B2", "room": "Den"},
        follow_redirects=False,
    )
    assert r_s2.status_code == 303
    shelf_b_id = r_s2.headers["location"].split("/")[-1]

    def _select_block(html: str, select_id: str) -> str:
        marker = f'<select id="{select_id}"'
        start = html.index(marker)
        end = html.index("</select>", start)
        return html[start:end]

    # 1. Shelf Mode inactive -> neither shelf option is selected in #game-shelf-id
    r_inactive = client.get("/register/newgame1")
    assert r_inactive.status_code == 200
    game_select = _select_block(r_inactive.text, "game-shelf-id")
    assert f'<option value="{shelf_a_id}" selected>' not in game_select
    assert f'<option value="{shelf_b_id}" selected>' not in game_select

    # 2. Tap sh000001 -> enter Shelf Mode for Kallax A1
    r_tap_a = client.get("/t/sh000001", follow_redirects=False)
    assert r_tap_a.status_code == 303
    assert "status=active" in r_tap_a.headers["location"]

    r_active_a = client.get("/register/newgame1")
    assert r_active_a.status_code == 200
    game_select_a = _select_block(r_active_a.text, "game-shelf-id")
    existing_select_a = _select_block(r_active_a.text, "existing-shelf-id")
    assert f'<option value="{shelf_a_id}" selected>' in game_select_a
    assert f'<option value="{shelf_b_id}" selected>' not in game_select_a
    assert " selected" not in existing_select_a

    # 3. Tap sh000002 -> switch Shelf Mode to Kallax B2
    r_tap_b = client.get("/t/sh000002", follow_redirects=False)
    assert r_tap_b.status_code == 303
    assert "status=active" in r_tap_b.headers["location"]

    r_active_b = client.get("/register/newgame1")
    assert r_active_b.status_code == 200
    game_select_b = _select_block(r_active_b.text, "game-shelf-id")
    assert f'<option value="{shelf_b_id}" selected>' in game_select_b
    assert f'<option value="{shelf_a_id}" selected>' not in game_select_b

    # 4. Tap sh000002 again -> exit Shelf Mode
    r_exit = client.get("/t/sh000002", follow_redirects=False)
    assert r_exit.status_code == 303
    assert "status=ended" in r_exit.headers["location"]

    r_ended = client.get("/register/newgame1")
    assert r_ended.status_code == 200
    game_select_ended = _select_block(r_ended.text, "game-shelf-id")
    assert f'<option value="{shelf_a_id}" selected>' not in game_select_ended
    assert f'<option value="{shelf_b_id}" selected>' not in game_select_ended


def test_admin_provision_shows_registered_entity_names(repo: NfcRepository) -> None:
    client = _make_client(repo)
    assert client.get("/auth/setup?token=test-secret-token").status_code == 200

    game_tag_id = "tagg0001"
    shelf_tag_id = "tags0002"
    unreg_tag_id = "tagu0003"

    # Tap all 3 tags -> auto-provisions them in DynamoDB
    assert client.get(f"/t/{game_tag_id}", follow_redirects=False).status_code == 303
    assert client.get(f"/t/{shelf_tag_id}", follow_redirects=False).status_code == 303
    assert client.get(f"/t/{unreg_tag_id}", follow_redirects=False).status_code == 303

    r_reg_game = client.post(
        f"/register/{game_tag_id}/game",
        data={"name": "Cascadia"},
        follow_redirects=False,
    )
    assert r_reg_game.status_code == 303
    game_id = r_reg_game.headers["location"].split("/")[-1]

    r_reg_shelf = client.post(
        f"/register/{shelf_tag_id}/shelf",
        data={"name": "Kallax A1", "room": "Game Room"},
        follow_redirects=False,
    )
    assert r_reg_shelf.status_code == 303
    shelf_id = r_reg_shelf.headers["location"].split("/")[-1]

    r_page = client.get("/admin/provision")
    assert r_page.status_code == 200
    html = r_page.text

    # No pre-generated URL shown when visiting /admin/provision
    assert 'id="generated-tag-box" class="stepper-box stack" hidden' in html

    assert "Cascadia" in html
    assert f'href="/games/{game_id}"' in html
    assert game_tag_id in html

    assert "Kallax A1" in html
    assert f'href="/view/shelf/{shelf_id}"' in html
    assert shelf_tag_id in html

    assert unreg_tag_id in html
    assert "UNREGISTERED" in html
    assert 'id="generate-tag-btn"' in html
    assert "Generate &amp; Copy" in html
    assert 'id="copy-generated-url-btn"' in html
    assert 'id="open-generated-tag-link"' in html
    assert 'id="prov-count"' not in html
    assert 'id="prov-batch"' not in html
    assert 'id="stepper-done-btn"' not in html


def test_home_game_search_and_shelf_filter(repo: NfcRepository) -> None:
    client = _make_client(repo)
    assert client.get("/auth/setup?token=test-secret-token").status_code == 200

    r_s1 = client.post(
        "/register/sh000001/shelf",
        data={"name": "Kallax A1", "room": "Game Room"},
        follow_redirects=False,
    )
    assert r_s1.status_code == 303
    shelf_a_id = r_s1.headers["location"].split("/")[-1]

    r_s2 = client.post(
        "/register/sh000002/shelf",
        data={"name": "Kallax B2", "room": "Den"},
        follow_redirects=False,
    )
    assert r_s2.status_code == 303
    shelf_b_id = r_s2.headers["location"].split("/")[-1]

    client.post(
        "/register/gm000001/game",
        data={"name": "Cascadia", "bgg_id": "295947", "shelf_id": shelf_a_id},
        follow_redirects=False,
    )
    client.post(
        "/register/gm000002/game",
        data={"name": "Wingspan", "bgg_id": "266192", "shelf_id": shelf_a_id},
        follow_redirects=False,
    )
    client.post(
        "/register/gm000003/game",
        data={"name": "Castle Combo", "bgg_id": "416851", "shelf_id": shelf_b_id},
        follow_redirects=False,
    )

    # 1. GET / shows all 3 games and search input without Clear link
    r_all = client.get("/")
    assert r_all.status_code == 200
    assert 'id="game-search-input"' in r_all.text
    assert 'id="game-search-clear"' not in r_all.text
    assert "Cascadia" in r_all.text
    assert "Wingspan" in r_all.text
    assert "Castle Combo" in r_all.text

    # 2. GET /?q=cas matches Cascadia and Castle Combo across shelves, preserves q in pills
    r_q = client.get("/?q=cas")
    assert r_q.status_code == 200
    assert "Cascadia" in r_q.text
    assert "Castle Combo" in r_q.text
    assert "Wingspan" not in r_q.text
    assert "2 / 3" in r_q.text
    assert 'id="game-search-clear"' in r_q.text
    assert f'href="/?shelf={shelf_a_id}&amp;q=cas"' in r_q.text

    # 3. GET /?q=cas&shelf=shelf_a_id combines search + shelf filter
    r_q_shelf = client.get(f"/?q=cas&shelf={shelf_a_id}")
    assert r_q_shelf.status_code == 200
    assert "Cascadia" in r_q_shelf.text
    assert "Castle Combo" not in r_q_shelf.text
    assert "Wingspan" not in r_q_shelf.text
    assert "1 / 3" in r_q_shelf.text
    assert f'<input type="hidden" name="shelf" value="{shelf_a_id}">' in r_q_shelf.text
    assert f'id="game-search-clear" href="/?shelf={shelf_a_id}"' in r_q_shelf.text

    # 4. GET /?q=266192 matches by BGG ID
    r_bgg = client.get("/?q=266192")
    assert r_bgg.status_code == 200
    assert "Wingspan" in r_bgg.text
    assert "Cascadia" not in r_bgg.text
    assert "Castle Combo" not in r_bgg.text

    # 5. GET /?q=nonexistent shows 0 / 3 and empty state
    r_none = client.get("/?q=nonexistent")
    assert r_none.status_code == 200
    assert "0 / 3" in r_none.text
    assert "No games match" in r_none.text


def test_register_page_autocomplete_and_bgg_search_api(repo: NfcRepository) -> None:
    bgg_calls: list[str] = []

    def _stub_fetcher(url: str, _headers: dict[str, str], _timeout: float) -> bytes:
        bgg_calls.append(url)
        return b"""<?xml version="1.0" encoding="utf-8"?>
        <items total="2">
          <item type="boardgame" id="295947">
            <name type="primary" value="Cascadia"/>
            <yearpublished value="2021"/>
          </item>
          <item type="boardgameexpansion" id="365224">
            <name type="primary" value="Cascadia: Landmarks"/>
            <yearpublished value="2022"/>
          </item>
        </items>
        """

    bgg = BggClient(api_token="stub-token", fetcher=_stub_fetcher)
    client = _make_client(repo, bgg_client=bgg)

    # Unauthenticated /api/bgg/search returns 401
    assert client.get("/api/bgg/search?q=cascadia").status_code == 401

    assert client.get("/auth/setup?token=test-secret-token").status_code == 200

    # Register local games: Cascadia (same BGG ID as stub) + Castle Combo (library-only match)
    client.post(
        "/register/gm000001/game",
        data={"name": "Cascadia", "bgg_id": "295947"},
        follow_redirects=False,
    )
    client.post(
        "/register/gm000002/game",
        data={"name": "Castle Combo", "bgg_id": "416851"},
        follow_redirects=False,
    )

    # Query < 2 chars returns empty results without calling BGG
    r_short = client.get("/api/bgg/search?q=c")
    assert r_short.status_code == 200
    assert r_short.json() == {"query": "c", "results": [], "warning": None}
    assert len(bgg_calls) == 0

    # Query >= 2 chars merges BGG results with local library games, deduplicated by BGG ID
    r_search = client.get("/api/bgg/search?q=cas")
    assert r_search.status_code == 200
    payload = r_search.json()
    assert payload["query"] == "cas"
    assert payload["warning"] is None
    assert len(bgg_calls) == 1

    results = payload["results"]
    assert [r["bgg_id"] for r in results] == [295947, 365224, 416851]
    assert results[0]["source"] == "bgg"
    assert results[2]["name"] == "Castle Combo"
    assert results[2]["source"] == "library"

    # Register page includes autocomplete markup and BGG ID field
    r_reg = client.get("/register/newtag01")
    assert r_reg.status_code == 200
    assert 'aria-controls="game-name-suggestions"' in r_reg.text
    assert 'id="game-name-suggestions"' in r_reg.text
    assert 'id="game-name-status"' in r_reg.text
    assert 'id="game-bgg-id"' in r_reg.text


def test_game_tap_fetches_caches_and_renders_cover_art_background(
    repo: NfcRepository,
) -> None:
    thing_calls: list[str] = []
    art_295947 = "https://cf.geekdo-images.com/original/pic5100691.jpg"
    thumb_295947 = "https://cf.geekdo-images.com/thumb/pic5100691.jpg"
    art_266192 = "https://cf.geekdo-images.com/original/pic4458123.jpg"
    thumb_266192 = "https://cf.geekdo-images.com/thumb/pic4458123.jpg"

    def _stub_fetcher(url: str, _headers: dict[str, str], _timeout: float) -> bytes:
        thing_calls.append(url)
        if "id=295947" in url:
            return f"""<?xml version="1.0" encoding="utf-8"?>
            <items>
              <item type="boardgame" id="295947">
                <thumbnail>{thumb_295947}</thumbnail>
                <image>{art_295947}</image>
              </item>
            </items>
            """.encode()
        if "id=266192" in url:
            return f"""<?xml version="1.0" encoding="utf-8"?>
            <items>
              <item type="boardgame" id="266192">
                <thumbnail>{thumb_266192}</thumbnail>
                <image>{art_266192}</image>
              </item>
            </items>
            """.encode()
        return b"<items/>"

    bgg = BggClient(api_token="stub-token", fetcher=_stub_fetcher)
    client = _make_client(repo, bgg_client=bgg)
    assert client.get("/auth/setup?token=test-secret-token").status_code == 200

    # Register shelf and two games (one with BGG ID, one without)
    client.post(
        "/register/sh000001/shelf",
        data={"name": "Kallax A1", "room": "Game Room"},
        follow_redirects=False,
    )
    r_g1 = client.post(
        "/register/gm000001/game",
        data={"name": "Cascadia", "bgg_id": "295947"},
        follow_redirects=False,
    )
    assert r_g1.status_code == 303
    game1_id = r_g1.headers["location"].split("/")[-1]

    r_g2 = client.post(
        "/register/gm000002/game",
        data={"name": "No BGG Game"},
        follow_redirects=False,
    )
    assert r_g2.status_code == 303
    game2_id = r_g2.headers["location"].split("/")[-1]

    # 1. Tap/open Cascadia -> fetches artwork once, stores on GameRecord, renders background
    r_open1 = client.get(f"/games/{game1_id}")
    assert r_open1.status_code == 200
    assert 'class="has-cover-bg"' in r_open1.text
    assert 'class="cover-bg-image"' in r_open1.text
    assert art_295947 in r_open1.text
    assert len(thing_calls) == 1

    stored1 = repo.get_game(game1_id)
    assert stored1 is not None
    assert stored1.image_url == art_295947
    assert stored1.thumbnail_url == thumb_295947

    # 2. Re-open Cascadia -> uses DynamoDB cached image_url, no second BGG fetch
    r_open2 = client.get(f"/games/{game1_id}")
    assert r_open2.status_code == 200
    assert art_295947 in r_open2.text
    assert len(thing_calls) == 1

    # 3. Enter Shelf Mode and tap gm000001 -> /view/shelved/{id} also renders cover background
    client.get("/t/sh000001", follow_redirects=False)
    r_shelve_redir = client.get("/t/gm000001", follow_redirects=False)
    assert r_shelve_redir.status_code == 303
    r_shelved = client.get(r_shelve_redir.headers["location"])
    assert r_shelved.status_code == 200
    assert 'class="has-cover-bg"' in r_shelved.text
    assert art_295947 in r_shelved.text
    assert len(thing_calls) == 1

    # 4. Edit Cascadia to change bgg_id -> invalidates cached artwork and fetches new art
    r_edit = client.post(
        f"/games/{game1_id}/edit",
        data={"name": "Cascadia", "bgg_id": "266192", "highest_wins": "true"},
        follow_redirects=False,
    )
    assert r_edit.status_code == 303
    r_open_new = client.get(f"/games/{game1_id}")
    assert r_open_new.status_code == 200
    assert art_266192 in r_open_new.text
    assert art_295947 not in r_open_new.text
    assert len(thing_calls) == 2

    # 5. Game without BGG ID -> no cover background rendered
    r_no_bgg = client.get(f"/games/{game2_id}")
    assert r_no_bgg.status_code == 200
    assert "has-cover-bg" not in r_no_bgg.text
    assert "cover-bg-layer" not in r_no_bgg.text


def test_debug_page_hosts_manual_tap_simulator(repo: NfcRepository) -> None:
    client = _make_client(repo)

    assert client.get("/debug").status_code == 401
    assert client.get("/auth/setup?token=test-secret-token").status_code == 200

    r_home = client.get("/")
    assert r_home.status_code == 200
    assert "Test a Tag URL" not in r_home.text
    assert 'id="manual-tap-form"' not in r_home.text
    assert 'href="/debug"' in r_home.text

    r_debug = client.get("/debug")
    assert r_debug.status_code == 200
    assert "Test a Tag URL" in r_debug.text
    assert 'id="manual-tap-form"' in r_debug.text


def test_debug_clear_unregistered_tags(repo: NfcRepository) -> None:
    client = _make_client(repo)

    # Unauthenticated POST returns 401
    assert client.post("/debug/clear-unregistered-tags").status_code == 401
    assert client.get("/auth/setup?token=test-secret-token").status_code == 200

    # Seed two batches of stored tags, register one tag from batch-a
    from bgstats_nfc.models import TagRecord

    reg_tag_id = "clra0001"
    unreg_a_id = "clra0002"
    repo.upsert_tag(TagRecord(tag_id=reg_tag_id, status="UNREGISTERED", batch_id="batch-a"))
    repo.upsert_tag(TagRecord(tag_id=unreg_a_id, status="UNREGISTERED", batch_id="batch-a"))
    repo.upsert_tag(TagRecord(tag_id="clrb0001", status="UNREGISTERED", batch_id="batch-b"))
    repo.upsert_tag(TagRecord(tag_id="clrb0002", status="UNREGISTERED", batch_id="batch-b"))
    client.post(f"/register/{reg_tag_id}/game", data={"name": "Cascadia"}, follow_redirects=False)

    # /debug shows 3 unregistered tags without batch scope dropdown
    r_debug = client.get("/debug")
    assert r_debug.status_code == 200
    assert "<strong>3</strong> unregistered tags" in r_debug.text
    assert 'id="clear-batch-id"' not in r_debug.text

    # Clear all unregistered tags -> removes 3 unregistered tags, preserves reg_tag_id
    r_clear_all = client.post(
        "/debug/clear-unregistered-tags",
        data={},
        follow_redirects=False,
    )
    assert r_clear_all.status_code == 303
    assert r_clear_all.headers["location"].startswith("/debug?status=")
    r_after_all = client.get(r_clear_all.headers["location"])
    assert r_after_all.status_code == 200
    assert "Cleared 3 unregistered tags." in r_after_all.text
    assert "<strong>0</strong> unregistered tags" in r_after_all.text
    assert repo.get_tag(unreg_a_id) is None
    assert repo.get_tag(reg_tag_id) is not None


def test_create_tagless_game_and_connect_unregistered_tag(repo: NfcRepository) -> None:
    def _stub_fetcher(url: str, _headers: dict[str, str], _timeout: float) -> bytes:
        if "xmlapi2/search" in url:
            return b"""<?xml version="1.0" encoding="utf-8"?>
            <items total="1">
              <item type="boardgame" id="342942">
                <name type="primary" value="Ark Nova"/>
                <yearpublished value="2021"/>
              </item>
            </items>
            """
        return b"<items/>"

    bgg = BggClient(api_token="stub-token", fetcher=_stub_fetcher)
    client = _make_client(repo, bgg_client=bgg)

    # Unauthenticated /games/new returns 401
    assert client.get("/games/new").status_code == 401
    assert client.post("/games/new", data={"name": "Ark Nova"}).status_code == 401

    assert client.get("/auth/setup?token=test-secret-token").status_code == 200

    # Home screen links to /games/new
    r_home = client.get("/")
    assert r_home.status_code == 200
    assert 'href="/games/new"' in r_home.text

    # Register shelf & enter Shelf Mode -> /games/new pre-selects shelf & has autocomplete
    r_shelf = client.post(
        "/register/sh000001/shelf",
        data={"name": "Kallax A1", "room": "Game Room"},
        follow_redirects=False,
    )
    assert r_shelf.status_code == 303
    shelf_id = r_shelf.headers["location"].split("/")[-1]
    client.get("/t/sh000001", follow_redirects=False)

    r_new_page = client.get("/games/new")
    assert r_new_page.status_code == 200
    assert 'id="game-name-suggestions"' in r_new_page.text
    assert f'<option value="{shelf_id}" selected>' in r_new_page.text

    # Exit Shelf Mode and create tagless game "Ark Nova" (unassigned shelf)
    client.get("/t/sh000001", follow_redirects=False)
    r_create = client.post(
        "/games/new",
        data={"name": "Ark Nova", "bgg_id": "342942", "shelf_id": "", "highest_wins": "true"},
        follow_redirects=False,
    )
    assert r_create.status_code == 303
    game_id = r_create.headers["location"].split("/")[-1]

    created = repo.get_game(game_id)
    assert created is not None
    assert created.tag_id is None
    assert created.bgg_id == 342942
    assert created.shelf_id is None

    r_game = client.get(f"/games/{game_id}")
    assert r_game.status_code == 200
    assert "No NFC Tag" in r_game.text

    # /api/bgg/search surfaces tagless local game first and deduplicates BGG 342942
    r_search = client.get("/api/bgg/search?q=ark")
    assert r_search.status_code == 200
    results = r_search.json()["results"]
    assert len(results) == 1
    assert results[0]["name"] == "Ark Nova"
    assert results[0]["source"] == "library"
    assert results[0]["game_id"] == game_id
    assert results[0]["has_tag"] is False

    # Add an already-tagged game to verify it is excluded from the attach dropdown
    client.post(
        "/register/gm000001/game",
        data={"name": "Wingspan", "bgg_id": "266192"},
        follow_redirects=False,
    )

    # Unregistered tag page lists only untagged games with data-* attrs for populating fields
    r_reg_page = client.get("/register/newtag99")
    assert r_reg_page.status_code == 200
    assert "populates fields above" in r_reg_page.text
    assert "overrides fields above" not in r_reg_page.text
    assert f'value="{game_id}"' in r_reg_page.text
    assert 'data-name="Ark Nova"' in r_reg_page.text
    assert 'data-bgg-id="342942"' in r_reg_page.text
    assert 'data-highest-wins="true"' in r_reg_page.text
    assert 'data-no-points="false"' in r_reg_page.text
    assert "Wingspan" not in r_reg_page.text
    assert "Already Tagged Games" not in r_reg_page.text

    # Connecting the tag with edited fields updates the existing game in place
    r_connect = client.post(
        "/register/newtag99/game",
        data={
            "form_fields_present": "1",
            "existing_game_id": game_id,
            "name": "Ark Nova: Marine Worlds",
            "bgg_id": "368966",
            "shelf_id": shelf_id,
            "no_points": "true",
        },
        follow_redirects=False,
    )
    assert r_connect.status_code == 303
    assert r_connect.headers["location"] == f"/games/{game_id}"

    updated = repo.get_game(game_id)
    assert updated is not None
    assert updated.tag_id == "newtag99"
    assert updated.name == "Ark Nova: Marine Worlds"
    assert updated.bgg_id == 368966
    assert updated.shelf_id == shelf_id
    assert updated.highest_wins is False
    assert updated.no_points is True
    assert len(repo.list_games()) == 2

    # With 0 untagged games remaining, existing-game-id dropdown is hidden
    r_reg_none = client.get("/register/other001")
    assert r_reg_none.status_code == 200
    assert 'id="existing-game-id"' not in r_reg_none.text

    r_tap = client.get("/t/newtag99", follow_redirects=False)
    assert r_tap.status_code == 303
    assert r_tap.headers["location"] == f"/games/{game_id}"


def test_post_admin_provision_is_ephemeral_and_refresh_queue_is_empty(
    repo: NfcRepository,
) -> None:
    import re

    client = _make_client(repo)
    assert client.get("/auth/setup?token=test-secret-token").status_code == 200

    # POST /admin/provision returns 200 with 1 generated URL without writing to DB
    r_post = client.post("/admin/provision", follow_redirects=False)
    assert r_post.status_code == 200
    assert repo.list_tags() == []

    match = re.search(
        r'<div id="generated-url-display" class="url-preview mono">(.*?)</div>',
        r_post.text,
    )
    assert match is not None
    generated_url = match.group(1).strip()
    assert "/t/" in generated_url

    # Refreshing / visiting GET /admin/provision hides the box and starts with no URL
    r_refresh = client.get("/admin/provision")
    assert r_refresh.status_code == 200
    assert 'id="generated-tag-box" class="stepper-box stack" hidden' in r_refresh.text
    assert '<div id="generated-url-display" class="url-preview mono"></div>' in r_refresh.text

    # First tap/access on the generated URL auto-provisions it in DynamoDB
    generated_tag_id = generated_url.split("/t/")[-1]
    assert repo.get_tag(generated_tag_id) is None
    r_reg = client.get(f"/register/{generated_tag_id}")
    assert r_reg.status_code == 200
    stored = repo.get_tag(generated_tag_id)
    assert stored is not None
    assert stored.status == "UNREGISTERED"


def test_invalid_length_tag_ids_rejected_without_provisioning(repo: NfcRepository) -> None:
    client = _make_client(repo)
    assert client.get("/auth/setup?token=test-secret-token").status_code == 200

    for bad_path in ("/t/short", "/t/toolong99", "/t/wp-admin", "/register/short"):
        resp = client.get(bad_path, follow_redirects=False)
        assert resp.status_code == 400
    assert repo.list_tags() == []


def test_debug_logout_all_devices_invalidates_all_cookies(repo: NfcRepository) -> None:
    device_a = _make_client(repo)
    device_b = _make_client(repo)

    # Unauthenticated POST returns 401
    assert device_a.post("/debug/logout-all-devices").status_code == 401

    # Pair both devices
    assert device_a.get("/auth/setup?token=test-secret-token").status_code == 200
    assert device_b.get("/auth/setup?token=test-secret-token").status_code == 200
    assert device_a.get("/").status_code == 200
    assert device_b.get("/").status_code == 200

    # /debug shows Log Out All Devices form gated by confirmation phrase
    r_debug = device_a.get("/debug")
    assert r_debug.status_code == 200
    assert 'action="/debug/logout-all-devices"' in r_debug.text
    assert 'id="logout-confirm-phrase"' in r_debug.text
    assert 'data-confirm-phrase="LOG OUT"' in r_debug.text
    assert "Log Out All Devices" in r_debug.text

    # Missing or wrong confirmation phrase is rejected (400) and leaves sessions active
    assert device_a.post("/debug/logout-all-devices", data={}).status_code == 400
    assert (
        device_a.post("/debug/logout-all-devices", data={"confirm_phrase": "nope"}).status_code
        == 400
    )
    assert device_a.get("/").status_code == 200
    assert device_b.get("/").status_code == 200

    # Valid confirmation phrase (case-insensitive) logs out both Device A and Device B
    r_logout = device_a.post(
        "/debug/logout-all-devices",
        data={"confirm_phrase": "log out"},
        follow_redirects=False,
    )
    assert r_logout.status_code == 303
    assert r_logout.headers["location"] == "/"

    assert device_a.get("/").status_code == 401
    assert device_b.get("/").status_code == 401

    # Re-pairing Device A works while Device B remains logged out
    assert device_a.get("/auth/setup?token=test-secret-token").status_code == 200
    assert device_a.get("/").status_code == 200
    assert device_b.get("/").status_code == 401


def test_settings_theme_selector_persists_cookie(repo: NfcRepository) -> None:
    client = _make_client(repo)

    assert client.get("/settings").status_code == 401
    assert client.post("/settings/theme", data={"theme": "8bit"}).status_code == 401

    assert client.get("/auth/setup?token=test-secret-token").status_code == 200

    # Default theme is cyberpunk and top nav links to /settings
    r_home = client.get("/")
    assert r_home.status_code == 200
    assert 'data-theme="cyberpunk"' in r_home.text
    assert 'href="/settings"' in r_home.text

    # /settings displays all three theme options
    r_settings = client.get("/settings")
    assert r_settings.status_code == 200
    for theme_id in ("cyberpunk", "8bit", "classic"):
        assert f'value="{theme_id}"' in r_settings.text
    assert "Collection &amp; Plays" not in r_settings.text
    assert 'href="/players"' not in r_settings.text
    assert 'href="/plays"' not in r_settings.text

    # Invalid theme is rejected
    assert client.post("/settings/theme", data={"theme": "vaporwave"}).status_code == 400

    # Selecting 8bit persists via cookie across all pages
    r_set_8bit = client.post(
        "/settings/theme",
        data={"theme": "8bit"},
        follow_redirects=False,
    )
    assert r_set_8bit.status_code == 303
    assert r_set_8bit.headers["location"] == "/settings?saved=1"
    assert r_set_8bit.cookies.get("bgstats_nfc_theme") == "8bit"

    r_settings_8bit = client.get("/settings?saved=1")
    assert r_settings_8bit.status_code == 200
    assert "Display style updated." in r_settings_8bit.text
    assert 'data-theme="8bit"' in r_settings_8bit.text
    assert 'data-theme="8bit"' in client.get("/").text

    # Switching to classic updates cookie and rendered theme
    r_set_classic = client.post(
        "/settings/theme",
        data={"theme": "classic"},
        follow_redirects=False,
    )
    assert r_set_classic.status_code == 303
    assert 'data-theme="classic"' in client.get("/").text


def test_players_management_and_inline_api(repo: NfcRepository) -> None:
    client = _make_client(repo)
    assert client.get("/auth/setup?token=test-secret-token").status_code == 200

    # Create default player via HTML form
    r_add = client.post(
        "/players",
        data={"name": "Dan", "is_default": "true"},
        follow_redirects=False,
    )
    assert r_add.status_code == 303
    assert r_add.headers["location"] == "/players"

    # Inline JSON player creation (used by + Add chip widget)
    r_api_add = client.post(
        "/api/players",
        json={"name": "Alex", "is_default": False},
    )
    assert r_api_add.status_code == 200
    alex_id = r_api_add.json()["player"]["player_id"]

    r_players = client.get("/players")
    assert r_players.status_code == 200
    assert "Dan" in r_players.text
    assert "Alex" in r_players.text

    # Toggle default and rename Alex
    r_toggle = client.post(f"/players/{alex_id}/toggle-default", follow_redirects=False)
    assert r_toggle.status_code == 303
    assert repo.get_player(alex_id).is_default is True  # type: ignore[union-attr]

    assert (
        client.post(
            f"/players/{alex_id}/edit",
            data={"name": "Alex M.", "is_default": "true"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert repo.get_player(alex_id).name == "Alex M."  # type: ignore[union-attr]

    # Archive & restore
    r_arch = client.post(
        f"/players/{alex_id}/archive",
        data={"active": "false"},
        follow_redirects=False,
    )
    assert r_arch.status_code == 303
    assert "show_archived=1" in r_arch.headers["location"]
    assert len(repo.list_players(include_inactive=False)) == 1

    client.post(f"/players/{alex_id}/archive", data={"active": "true"}, follow_redirects=False)
    assert len(repo.list_players(include_inactive=False)) == 2


def test_full_phase2_table_timer_scorecard_and_bgstats_push(repo: NfcRepository) -> None:
    client = _make_client(repo)
    assert client.get("/auth/setup?token=test-secret-token").status_code == 200

    # Register table START_TIMER & END_TIMER tags + a game tag
    client.post(
        "/register/tblstart/action",
        data={"action_type": "START_TIMER"},
        follow_redirects=False,
    )
    client.post(
        "/register/tblend01/action",
        data={"action_type": "END_TIMER"},
        follow_redirects=False,
    )
    r_game = client.post(
        "/register/gm000001/game",
        data={"name": "Cascadia", "bgg_id": "295947", "highest_wins": "true"},
        follow_redirects=False,
    )
    game_id = r_game.headers["location"].split("/")[-1]

    # Add two players (one default)
    r_p1 = client.post("/api/players", json={"name": "Dan", "is_default": True})
    p1_id = r_p1.json()["player"]["player_id"]
    p1_spid = r_p1.json()["player"]["source_player_id"]

    # Game landing page shows Phase 2 player chips & staging buttons
    r_landing = client.get(f"/games/{game_id}")
    assert r_landing.status_code == 200
    assert "Stage for Table Timer" in r_landing.text
    assert "Coming in Phase 2" not in r_landing.text

    # Stage play session from Game Landing Page
    r_stage = client.post(
        f"/games/{game_id}/sessions",
        data={"player_ids": [p1_id], "location": "Game Room", "action": "stage"},
        follow_redirects=False,
    )
    assert r_stage.status_code == 303
    session_id = r_stage.headers["location"].split("/")[-1]

    # Active session banner appears on Home, and is hidden on its own timer/scorecard pages
    r_home = client.get("/")
    assert 'class="session-banner"' in r_home.text
    assert "Staged Play:" in r_home.text
    assert "Cascadia" in r_home.text
    assert 'class="session-banner"' not in client.get(f"/sessions/{session_id}").text

    # Theme cookie applies cleanly to Phase 2 pages
    client.post("/settings/theme", data={"theme": "8bit"}, follow_redirects=False)
    assert 'data-theme="8bit"' in client.get("/players").text
    assert 'data-theme="8bit"' in client.get("/plays/new").text

    # Tap Table Start NFC tag -> redirects to live session timer
    r_tap_start = client.get("/t/tblstart", follow_redirects=False)
    assert r_tap_start.status_code == 303
    assert r_tap_start.headers["location"] == f"/sessions/{session_id}?event=started"

    # Pause & resume via session routes
    assert client.post(f"/sessions/{session_id}/pause", follow_redirects=False).status_code == 303
    assert repo.get_session(session_id).status == "PAUSED"  # type: ignore[union-attr]
    assert client.post(f"/sessions/{session_id}/resume", follow_redirects=False).status_code == 303
    assert repo.get_session(session_id).status == "RUNNING"  # type: ignore[union-attr]

    # Add a one-off guest player mid-session
    r_add_guest = client.post(
        f"/sessions/{session_id}/players/add",
        data={"guest_name": "Guest Bob", "next": f"/sessions/{session_id}"},
        follow_redirects=False,
    )
    assert r_add_guest.status_code == 303

    # Tap Table End NFC tag -> redirects to Scorecard
    r_tap_end = client.get("/t/tblend01", follow_redirects=False)
    assert r_tap_end.status_code == 303
    assert r_tap_end.headers["location"].startswith(f"/sessions/{session_id}/scorecard")

    r_scorecard = client.get(f"/sessions/{session_id}/scorecard")
    assert r_scorecard.status_code == 200
    assert 'class="session-banner"' not in r_scorecard.text
    assert "Guest Bob" in r_scorecard.text

    # Submit Scorecard with decimal score (47.5 vs 51)
    r_complete = client.post(
        f"/sessions/{session_id}/complete",
        data={
            "duration_min": "42",
            "location": "Game Room",
            "board": "Base",
            "comments": "Fun session",
            "player_name": ["Dan", "Guest Bob"],
            "player_id": [p1_id, ""],
            "source_player_id": [p1_spid, "guest-bob-uuid"],
            "score": ["47.5", "51"],
            "role": ["", ""],
            "team": ["", ""],
            "start_player_idx": "0",
        },
        follow_redirects=False,
    )
    assert r_complete.status_code == 303
    assert r_complete.headers["location"] == f"/sessions/{session_id}/done"

    r_done = client.get(f"/sessions/{session_id}/done")
    assert r_done.status_code == 200
    assert "https://app.bgstatsapp.com/createPlay.html?data=" in r_done.text
    assert "42 min" in r_done.text
    assert "Guest Bob" in r_done.text

    # Mark pushed to BG Stats
    r_push = client.post(f"/api/sessions/{session_id}/mark-pushed")
    assert r_push.status_code == 200
    assert r_push.json()["bgstats_pushed_at"] is not None

    # Play appears in /plays history and game play_count incremented
    r_history = client.get("/plays")
    assert r_history.status_code == 200
    assert "Cascadia" in r_history.text
    assert "BG Stats" in r_history.text
    assert repo.get_game(game_id).play_count == 1  # type: ignore[union-attr]


def test_tagless_adhoc_play_entry_unowned_and_shortcuts_api(repo: NfcRepository) -> None:
    client = _make_client(repo)
    assert client.get("/auth/setup?token=test-secret-token").status_code == 200

    # Visit /plays/new after tapping Table Start with no staged session
    r_prompt = client.get("/plays/new?prompt=start_timer")
    assert r_prompt.status_code == 200
    assert "Table Start Tapped" in r_prompt.text

    # Create ad-hoc unowned play directly to Scorecard (not added to library)
    r_adhoc = client.post(
        "/plays/new",
        data={
            "source_mode": "adhoc",
            "name": "Scout",
            "bgg_id": "291453",
            "highest_wins": "true",
            "location": "Friend's House",
            "action": "scorecard",
        },
        follow_redirects=False,
    )
    assert r_adhoc.status_code == 303
    assert r_adhoc.headers["location"].endswith("/scorecard")
    assert repo.list_games() == []

    adhoc_sid = r_adhoc.headers["location"].split("/")[-2]
    assert client.post(f"/sessions/{adhoc_sid}/cancel", follow_redirects=False).status_code == 303
    assert repo.get_active_session("owner") is None

    # Bearer-authenticated iOS Shortcuts JSON API flow
    headers = {"Authorization": "Bearer test-secret-token"}

    r_no = client.post("/api/table/start", headers=headers)
    assert r_no.status_code == 200
    assert r_no.json()["event"] == "no_session"

    r_create = client.post(
        "/api/sessions",
        json={"game_name": "Azul", "bgg_id": 230802, "mode": "stage"},
        headers=headers,
    )
    assert r_create.status_code == 200
    api_sid = r_create.json()["session"]["session_id"]

    r_state = client.get("/api/state", headers=headers)
    assert r_state.json()["active_session"]["session_id"] == api_sid

    r_start = client.post("/api/table/start", headers=headers)
    assert r_start.status_code == 200
    assert r_start.json()["event"] == "started"

    r_end = client.post("/api/table/end", headers=headers)
    assert r_end.status_code == 200
    assert r_end.json()["event"] == "stopped"
    assert r_end.json()["redirect_url"].startswith(f"/sessions/{api_sid}/scorecard")

    r_comp = client.post(
        f"/api/sessions/{api_sid}/complete",
        json={
            "duration_min": 30,
            "players": [{"name": "Dan", "source_player_id": "p1", "score": 64}],
        },
        headers=headers,
    )
    assert r_comp.status_code == 200
    assert r_comp.json()["bgstats_url"].startswith(
        "https://app.bgstatsapp.com/createPlay.html?data="
    )


def test_remove_games_shelves_and_unregister_tags(repo: NfcRepository) -> None:
    client = _make_client(repo)

    # Unauthenticated requests are rejected across delete routes
    assert client.post("/games/g1/delete").status_code == 401
    assert client.post("/shelves/s1/delete").status_code == 401
    assert client.post("/tags/tag00001/delete").status_code == 401

    assert client.get("/auth/setup?token=test-secret-token").status_code == 200

    # Validation / 404 checks
    assert client.post("/games/nonexistent/delete").status_code == 404
    assert client.post("/shelves/nonexistent/delete").status_code == 404
    assert client.post("/tags/nonexistent-too-long/delete").status_code == 400
    assert client.post("/tags/zzzz9999/delete").status_code == 404

    # Register a shelf, a tagged game, a tagless game, and an action tag
    r_shelf = client.post(
        "/register/shdel001/shelf",
        data={"name": "Top Kallax", "room": "Den"},
        follow_redirects=False,
    )
    assert r_shelf.status_code == 303
    shelf_id = repo.list_shelves()[0].shelf_id

    r_game1 = client.post(
        "/register/gmdel001/game",
        data={
            "name": "Root",
            "bgg_id": "237182",
            "shelf_id": shelf_id,
        },
        follow_redirects=False,
    )
    assert r_game1.status_code == 303
    game1_id = r_game1.headers["location"].split("/")[-1]

    r_game2 = client.post(
        "/games/new",
        data={"name": "Oath", "shelf_id": shelf_id},
        follow_redirects=False,
    )
    assert r_game2.status_code == 303
    game2_id = r_game2.headers["location"].split("/")[-1]

    assert (
        client.post(
            "/register/actdel01/action",
            data={"action_type": "START_TIMER"},
            follow_redirects=False,
        ).status_code
        == 303
    )

    # Log a completed play for Root before deleting it later
    r_sess = client.post(
        f"/games/{game1_id}/sessions",
        data={"action": "scorecard", "location": "Home"},
        follow_redirects=False,
    )
    sid = r_sess.headers["location"].split("/")[-2]
    assert (
        client.post(
            f"/sessions/{sid}/complete",
            data={"duration_min": "60", "location": "Home"},
            follow_redirects=False,
        ).status_code
        == 303
    )

    # /admin/provision lists all tags with Unregister controls
    r_prov = client.get("/admin/provision")
    assert r_prov.status_code == 200
    assert "Stored Tags (3)" in r_prov.text
    assert 'action="/tags/gmdel001/delete"' in r_prov.text
    assert 'action="/tags/shdel001/delete"' in r_prov.text
    assert 'action="/tags/actdel01/delete"' in r_prov.text

    # Unlink game tag -> keeps Root in library as tagless, deletes tag gmdel001
    r_unlink = client.post(
        "/tags/gmdel001/delete",
        data={"next": f"/games/{game1_id}"},
        follow_redirects=False,
    )
    assert r_unlink.status_code == 303
    assert r_unlink.headers["location"].startswith(f"/games/{game1_id}?notice=")
    assert repo.get_tag("gmdel001") is None
    unlinked_game = repo.get_game(game1_id)
    assert unlinked_game is not None and unlinked_game.tag_id is None

    # Re-tapping unlinked tag routes to /register/gmdel001 and Root appears in untagged select
    r_retap = client.get("/t/gmdel001", follow_redirects=False)
    assert r_retap.status_code == 303
    assert r_retap.headers["location"] == "/register/gmdel001"
    assert "Root" in client.get("/register/gmdel001").text

    # Re-attach gmdel001 to Root, then delete the game altogether
    assert (
        client.post(
            "/register/gmdel001/game",
            data={"existing_game_id": game1_id},
            follow_redirects=False,
        ).status_code
        == 303
    )
    r_del_game1 = client.post(f"/games/{game1_id}/delete", follow_redirects=False)
    assert r_del_game1.status_code == 303
    assert r_del_game1.headers["location"].startswith("/?notice=")
    assert repo.get_game(game1_id) is None
    assert repo.get_tag("gmdel001") is None

    # Re-tapping deleted game's tag goes back to registration; play history still renders cleanly
    r_after_del = client.get("/t/gmdel001", follow_redirects=False)
    assert r_after_del.headers["location"] == "/register/gmdel001"
    r_plays = client.get("/plays")
    assert r_plays.status_code == 200
    assert "Root" in r_plays.text
    assert client.get(f"/sessions/{sid}/done").status_code == 200

    # Delete tagless game Oath
    r_del_game2 = client.post(f"/games/{game2_id}/delete", follow_redirects=False)
    assert r_del_game2.status_code == 303
    assert repo.get_game(game2_id) is None

    # Re-create an untagged game on the shelf to verify shelf deletion unassigns it
    assert (
        client.post(
            "/games/new",
            data={"name": "Pax Pamir", "shelf_id": shelf_id},
            follow_redirects=False,
        ).status_code
        == 303
    )
    pax_id = repo.list_games()[0].game_id

    # Enter shelf mode, then unregister action tag and shelf tag from /admin/provision
    assert client.get("/t/shdel001", follow_redirects=False).status_code == 303
    assert repo.get_shelf_mode("owner") is not None

    r_del_action = client.post("/tags/actdel01/delete", follow_redirects=False)
    assert r_del_action.status_code == 303
    assert repo.get_tag("actdel01") is None

    r_del_shelf_tag = client.post(
        "/tags/shdel001/delete",
        data={"next": f"/view/shelf/{shelf_id}"},
        follow_redirects=False,
    )
    assert r_del_shelf_tag.status_code == 303
    assert repo.get_tag("shdel001") is None
    shelf_after_unlink = repo.get_shelf(shelf_id)
    assert shelf_after_unlink is not None and shelf_after_unlink.tag_id is None

    # Delete the shelf -> clears shelf mode and unassigns Pax Pamir
    r_del_shelf = client.post(f"/shelves/{shelf_id}/delete", follow_redirects=False)
    assert r_del_shelf.status_code == 303
    assert repo.get_shelf(shelf_id) is None
    assert repo.get_shelf_mode("owner") is None
    pax_after = repo.get_game(pax_id)
    assert pax_after is not None and pax_after.shelf_id is None


def test_versioned_static_assets_and_inline_player_fallback(repo: NfcRepository) -> None:
    client = _make_client(repo)
    assert client.get("/auth/setup?token=test-secret-token").status_code == 200

    # HTML pages include content-hashed ?v= query strings for CSS and JS
    r_play_page = client.get("/plays/new")
    assert r_play_page.status_code == 200
    css_match = re.search(r'/static/style\.css\?v=([0-9a-f]{12})', r_play_page.text)
    js_match = re.search(r'/static/app\.js\?v=([0-9a-f]{12})', r_play_page.text)
    assert css_match is not None
    assert js_match is not None
    assert 'name="inline_player_name"' in r_play_page.text
    assert "data-inline-player-status" in r_play_page.text

    # Versioned static asset gets immutable caching; unversioned gets no-cache
    r_js_ver = client.get(f"/static/app.js?v={js_match.group(1)}")
    assert r_js_ver.status_code == 200
    assert "immutable" in r_js_ver.headers.get("cache-control", "")

    r_js_plain = client.get("/static/app.js")
    assert r_js_plain.status_code == 200
    assert r_js_plain.headers.get("cache-control") == "no-cache"

    # Submitting /plays/new with inline_player_name creates & includes the player
    r_new_play = client.post(
        "/plays/new",
        data={
            "source_mode": "adhoc",
            "name": "Harmonies",
            "inline_player_name": "Sam",
            "action": "stage",
        },
        follow_redirects=False,
    )
    assert r_new_play.status_code == 303
    sid1 = r_new_play.headers["location"].split("/")[-1]
    sess1 = repo.get_session(sid1)
    assert sess1 is not None
    assert [p.name for p in sess1.players] == ["Sam"]

    # Submitting /games/{id}/sessions with inline_player_name creates & includes the player
    r_game = client.post("/games/new", data={"name": "Cascadia"}, follow_redirects=False)
    assert r_game.status_code == 303
    game_id = r_game.headers["location"].split("/")[-1]

    r_game_sess = client.post(
        f"/games/{game_id}/sessions",
        data={"inline_player_name": "Alex", "action": "stage"},
        follow_redirects=False,
    )
    assert r_game_sess.status_code == 303
    sid2 = r_game_sess.headers["location"].split("/")[-1]
    sess2 = repo.get_session(sid2)
    assert sess2 is not None
    assert [p.name for p in sess2.players] == ["Alex"]


def test_table_start_location_and_session_player_checkboxes(repo: NfcRepository) -> None:
    client = _make_client(repo)
    assert client.post("/tags/tblloc01/location", data={"location": "X"}).status_code == 401
    assert client.get("/auth/setup?token=test-secret-token").status_code == 200

    # Register START_TIMER with a location and END_TIMER (which ignores location)
    r_start_reg = client.post(
        "/register/tblloc01/action",
        data={"action_type": "START_TIMER", "location": "Basement Table"},
        follow_redirects=False,
    )
    assert r_start_reg.status_code == 303
    assert r_start_reg.headers["location"] == "/view/action/START_TIMER?location=Basement+Table"

    r_action_view = client.get(r_start_reg.headers["location"])
    assert r_action_view.status_code == 200
    assert "Basement Table" in r_action_view.text

    r_end_reg = client.post(
        "/register/tblend09/action",
        data={"action_type": "END_TIMER", "location": "Ignored Location"},
        follow_redirects=False,
    )
    assert r_end_reg.status_code == 303
    assert r_end_reg.headers["location"] == "/view/action/END_TIMER"
    assert repo.get_tag("tblend09").location is None  # type: ignore[union-attr]

    r_prov = client.get("/admin/provision")
    assert "START_TIMER · Basement Table" in r_prov.text
    assert "Edit Location (Basement Table)" in r_prov.text

    # Edit existing START_TIMER tag location inline on /admin/provision
    assert (
        client.post("/tags/tblend09/location", data={"location": "Nope"}).status_code == 400
    )
    assert (
        client.post("/tags/zzzz9999/location", data={"location": "Nope"}).status_code == 404
    )
    r_upd_loc = client.post(
        "/tags/tblloc01/location",
        data={"location": "Upstairs Table", "next": "/admin/provision"},
        follow_redirects=False,
    )
    assert r_upd_loc.status_code == 303
    assert r_upd_loc.headers["location"].startswith("/admin/provision?notice=")
    assert repo.get_tag("tblloc01").location == "Upstairs Table"  # type: ignore[union-attr]
    r_prov_upd = client.get("/admin/provision")
    assert "START_TIMER · Upstairs Table" in r_prov_upd.text
    assert "Edit Location (Upstairs Table)" in r_prov_upd.text

    # Clearing location resets it to None
    r_clear_loc = client.post(
        "/tags/tblloc01/location",
        data={"location": "   ", "next": "/admin/provision"},
        follow_redirects=False,
    )
    assert r_clear_loc.status_code == 303
    assert repo.get_tag("tblloc01").location is None  # type: ignore[union-attr]
    assert "Set Play Location" in client.get("/admin/provision").text

    # Restore Basement Table for remaining routing checks
    client.post("/tags/tblloc01/location", data={"location": "Basement Table"})

    # Tapping START_TIMER with no session pre-fills /plays/new location
    r_no_sess = client.get("/t/tblloc01", follow_redirects=False)
    assert r_no_sess.status_code == 303
    assert (
        r_no_sess.headers["location"] == "/plays/new?prompt=start_timer&location=Basement+Table"
    )
    r_new_play = client.get(r_no_sess.headers["location"])
    assert r_new_play.status_code == 200
    assert 'value="Basement Table"' in r_new_play.text

    # Create players and stage a game with default location "Home"
    p1 = client.post("/api/players", json={"name": "Dan", "is_default": True}).json()["player"]
    p2 = client.post("/api/players", json={"name": "Alex", "is_default": False}).json()["player"]

    r_stage = client.post(
        "/plays/new",
        data={
            "source_mode": "adhoc",
            "name": "Root",
            "player_ids": [p1["player_id"]],
            "location": "Home",
            "action": "stage",
        },
        follow_redirects=False,
    )
    assert r_stage.status_code == 303
    sid = r_stage.headers["location"].split("/")[-1]
    assert repo.get_session(sid).location == "Home"  # type: ignore[union-attr]

    # Tap table start tag -> starts timer AND overrides play location
    r_tap_start = client.get("/t/tblloc01", follow_redirects=False)
    assert r_tap_start.status_code == 303
    assert r_tap_start.headers["location"] == f"/sessions/{sid}?event=started"
    started = repo.get_session(sid)
    assert started is not None
    assert started.status == "RUNNING"
    assert started.location == "Basement Table"

    # Timer page uses checkbox chips + single inline add field (not + Add Saved / + Guest)
    r_sess_page = client.get(f"/sessions/{sid}")
    assert r_sess_page.status_code == 200
    assert "Basement Table" in r_sess_page.text
    assert 'data-player-chip-container' in r_sess_page.text
    assert 'data-inline-add-player' in r_sess_page.text
    assert f'data-session-players-url="/api/sessions/{sid}/players"' in r_sess_page.text
    assert "+ Add Saved" not in r_sess_page.text
    assert "+ Guest" not in r_sess_page.text

    # Live JSON checkbox update adds Alex and keeps Dan
    r_api_players = client.post(
        f"/api/sessions/{sid}/players",
        json={"player_ids": [p1["player_id"], p2["player_id"]], "keep_guest_source_ids": []},
    )
    assert r_api_players.status_code == 200
    assert [p["name"] for p in r_api_players.json()["session"]["players"]] == ["Dan", "Alex"]

    # HTML form fallback toggles off Alex and inline-adds Sam
    r_form_players = client.post(
        f"/sessions/{sid}/players",
        data={"player_ids": [p1["player_id"]], "inline_player_name": "Sam"},
        follow_redirects=False,
    )
    assert r_form_players.status_code == 303
    assert r_form_players.headers["location"] == f"/sessions/{sid}"
    updated = repo.get_session(sid)
    assert updated is not None
    assert [p.name for p in updated.players] == ["Dan", "Sam"]

    # JSON /api/table/start?location=... also updates location on running session
    r_api_start = client.post(
        "/api/table/start?location=Patio+Table",
        headers={"Authorization": "Bearer test-secret-token"},
    )
    assert r_api_start.status_code == 200
    assert r_api_start.json()["session"]["location"] == "Patio Table"


def test_scoring_mode_radio_buttons_across_forms(repo: NfcRepository) -> None:
    client = _make_client(repo)
    assert client.get("/auth/setup?token=test-secret-token").status_code == 200

    # All create forms render radio buttons instead of checkboxes
    for path in ("/register/scor0001", "/games/new", "/plays/new"):
        html = client.get(path).text
        assert 'type="radio" name="scoring_mode" value="highest"' in html
        assert 'type="radio" name="scoring_mode" value="lowest"' in html
        assert 'type="radio" name="scoring_mode" value="no_points"' in html
        assert 'name="highest_wins"' not in html
        assert 'name="no_points"' not in html

    # Invalid scoring_mode is rejected with 400
    assert (
        client.post(
            "/games/new",
            data={"name": "Bad Mode", "scoring_mode": "invalid"},
        ).status_code
        == 400
    )

    # Create game with lowest score wins
    r_low = client.post(
        "/games/new",
        data={"name": "Golf", "scoring_mode": "lowest"},
        follow_redirects=False,
    )
    assert r_low.status_code == 303
    low_id = r_low.headers["location"].split("/")[-1]
    low_game = repo.get_game(low_id)
    assert low_game is not None
    assert low_game.highest_wins is False
    assert low_game.no_points is False
    low_html = client.get(f"/games/{low_id}").text
    assert 'value="lowest" checked' in low_html

    # Edit game to win/loss only (no_points)
    r_edit = client.post(
        f"/games/{low_id}/edit",
        data={"name": "Golf Co-op", "scoring_mode": "no_points"},
        follow_redirects=False,
    )
    assert r_edit.status_code == 303
    edited = repo.get_game(low_id)
    assert edited is not None
    assert edited.highest_wins is False
    assert edited.no_points is True
    assert 'value="no_points" checked' in client.get(f"/games/{low_id}").text

    # Register tag with scoring_mode=highest and ad-hoc play with scoring_mode=lowest
    r_reg = client.post(
        "/register/scor0002/game",
        data={"name": "Cascadia", "scoring_mode": "highest"},
        follow_redirects=False,
    )
    reg_game = repo.get_game(r_reg.headers["location"].split("/")[-1])
    assert reg_game is not None
    assert reg_game.highest_wins is True and reg_game.no_points is False

    r_play = client.post(
        "/plays/new",
        data={
            "source_mode": "adhoc",
            "name": "Hearts",
            "scoring_mode": "lowest",
            "action": "stage",
        },
        follow_redirects=False,
    )
    play_sess = repo.get_session(r_play.headers["location"].split("/")[-1])
    assert play_sess is not None
    assert play_sess.highest_wins is False and play_sess.no_points is False


def test_admin_generate_csv_downloads_unique_tags_without_persisting(
    repo: NfcRepository,
) -> None:
    client = _make_client(repo)
    assert client.post("/admin/provision/generate.csv", data={"count": "5"}).status_code == 401
    assert client.get("/auth/setup?token=test-secret-token").status_code == 200

    # Existing tag must not collide with generated batch
    assert (
        client.post(
            "/register/taken001/action",
            data={"action_type": "END_TIMER"},
            follow_redirects=False,
        ).status_code
        == 303
    )

    assert 'action="/admin/provision/generate.csv"' in client.get("/admin/provision").text
    assert client.post("/admin/provision/generate.csv", data={"count": "0"}).status_code == 400
    assert client.post("/admin/provision/generate.csv", data={"count": "501"}).status_code == 400

    r_csv = client.post("/admin/provision/generate.csv", data={"count": "10"})
    assert r_csv.status_code == 200
    assert r_csv.headers["content-type"].startswith("text/csv")
    assert 'filename="nfc-tags-new-10.csv"' in r_csv.headers["content-disposition"]

    lines = r_csv.text.strip().splitlines()
    assert lines[0] == "tag_id,url"
    assert len(lines) == 11
    seen_ids: set[str] = set()
    for row in lines[1:]:
        tag_id, url = row.split(",")
        assert len(tag_id) == 8
        assert tag_id != "taken001"
        assert tag_id not in seen_ids
        assert url == f"https://nfc.example.com/t/{tag_id}"
        seen_ids.add(tag_id)

    # Generating CSV does not pre-write unregistered tags to DynamoDB
    assert [t.tag_id for t in repo.list_tags()] == ["taken001"]


def test_shelf_mode_timer_resets_when_registering_or_adding_games(repo: NfcRepository) -> None:
    import time as _time

    client = _make_client(repo)
    assert client.get("/auth/setup?token=test-secret-token").status_code == 200

    # Register a shelf and enter Shelf Mode
    r_shelf = client.post(
        "/register/shref001/shelf",
        data={"name": "Kallax A1", "room": "Game Room"},
        follow_redirects=False,
    )
    shelf_id = r_shelf.headers["location"].split("/")[-1]
    assert client.get("/t/shref001", follow_redirects=False).status_code == 303

    # Shorten expires_at to simulate 20s remaining
    now = int(_time.time())
    state = repo.get_shelf_mode("owner", now_epoch=now)
    assert state is not None
    repo.set_shelf_mode(state.model_copy(update={"expires_at": now + 20}))

    # Opening /register/{tag_id} extends expires_at
    assert client.get("/register/gmref001").status_code == 200
    after_open = repo.get_shelf_mode("owner")
    assert after_open is not None and after_open.expires_at >= now + 250

    # Shorten again, register a game onto the active shelf -> extends TTL and counts +1
    now2 = int(_time.time())
    repo.set_shelf_mode(after_open.model_copy(update={"expires_at": now2 + 15}))
    r_reg = client.post(
        "/register/gmref001/game",
        data={"name": "Wingspan", "shelf_id": shelf_id, "scoring_mode": "highest"},
        follow_redirects=False,
    )
    assert r_reg.status_code == 303
    after_reg = repo.get_shelf_mode("owner")
    assert after_reg is not None
    assert after_reg.expires_at >= now2 + 250
    assert after_reg.assigned_count == 1
    assert after_reg.assigned_game_names == ["Wingspan"]

    # Shorten again, add a tagless game onto the active shelf -> extends TTL and counts +1
    now3 = int(_time.time())
    repo.set_shelf_mode(after_reg.model_copy(update={"expires_at": now3 + 15}))
    r_new = client.post(
        "/games/new",
        data={"name": "Cascadia", "shelf_id": shelf_id, "scoring_mode": "highest"},
        follow_redirects=False,
    )
    assert r_new.status_code == 303
    after_new = repo.get_shelf_mode("owner")
    assert after_new is not None
    assert after_new.expires_at >= now3 + 250
    assert after_new.assigned_count == 2
    assert after_new.assigned_game_names == ["Wingspan", "Cascadia"]


def test_scorecard_auto_selects_winner_and_supports_manual_override(repo: NfcRepository) -> None:
    client = _make_client(repo)
    assert client.get("/auth/setup?token=test-secret-token").status_code == 200

    p1 = client.post("/api/players", json={"name": "Dan", "is_default": True}).json()["player"]
    p2 = client.post("/api/players", json={"name": "Alex", "is_default": False}).json()["player"]

    # Create a game as highest-wins, start a scorecard session, then flip the game to lowest-wins
    r_game = client.post(
        "/games/new",
        data={"name": "Golf", "scoring_mode": "highest"},
        follow_redirects=False,
    )
    game_id = r_game.headers["location"].split("/")[-1]
    r_sess = client.post(
        f"/games/{game_id}/sessions",
        data={"player_ids": [p1["player_id"], p2["player_id"]], "action": "scorecard"},
        follow_redirects=False,
    )
    sid1 = r_sess.headers["location"].split("/")[-2]

    client.post(
        f"/games/{game_id}/edit",
        data={"name": "Golf", "scoring_mode": "lowest"},
        follow_redirects=False,
    )

    # Scorecard syncs the edited win condition from the linked game and renders override controls
    r_sc = client.get(f"/sessions/{sid1}/scorecard")
    assert r_sc.status_code == 200
    assert 'data-highest-wins="false"' in r_sc.text
    assert "Lowest Wins" in r_sc.text
    assert "data-winner-override-input" in r_sc.text
    assert "data-reset-auto-winner" in r_sc.text

    # winner_override=0 auto-selects lowest score (Alex: 12 beats Dan: 30)
    r_done_auto = client.post(
        f"/sessions/{sid1}/complete",
        data={
            "winner_override": "0",
            "duration_min": "20",
            "player_name": ["Dan", "Alex"],
            "player_id": [p1["player_id"], p2["player_id"]],
            "source_player_id": [p1["source_player_id"], p2["source_player_id"]],
            "score": ["30", "12"],
            "winner_idx": ["0"],  # stale checkbox ignored when auto-selecting
        },
        follow_redirects=False,
    )
    assert r_done_auto.status_code == 303
    s1 = repo.get_session(sid1)
    assert s1 is not None
    assert {p.name: p.winner for p in s1.players} == {"Dan": False, "Alex": True}
    assert {p.name: p.rank for p in s1.players} == {"Dan": 2, "Alex": 1}

    # winner_override=1 honors manual override to non-rank-1 player
    r_sess2 = client.post(
        f"/games/{game_id}/sessions",
        data={"player_ids": [p1["player_id"], p2["player_id"]], "action": "scorecard"},
        follow_redirects=False,
    )
    sid2 = r_sess2.headers["location"].split("/")[-2]
    client.post(
        f"/sessions/{sid2}/complete",
        data={
            "winner_override": "1",
            "duration_min": "25",
            "player_name": ["Dan", "Alex"],
            "player_id": [p1["player_id"], p2["player_id"]],
            "source_player_id": [p1["source_player_id"], p2["source_player_id"]],
            "score": ["30", "12"],
            "winner_idx": ["0"],  # Dan wins via manual override despite higher score
        },
        follow_redirects=False,
    )
    s2 = repo.get_session(sid2)
    assert s2 is not None
    assert {p.name: p.winner for p in s2.players} == {"Dan": True, "Alex": False}
    assert {p.name: p.rank for p in s2.players} == {"Dan": 2, "Alex": 1}

    # winner_override=1 with no checkboxes checked honors explicit no-winner
    r_sess3 = client.post(
        f"/games/{game_id}/sessions",
        data={"player_ids": [p1["player_id"], p2["player_id"]], "action": "scorecard"},
        follow_redirects=False,
    )
    sid3 = r_sess3.headers["location"].split("/")[-2]
    client.post(
        f"/sessions/{sid3}/complete",
        data={
            "winner_override": "1",
            "duration_min": "15",
            "player_name": ["Dan", "Alex"],
            "player_id": [p1["player_id"], p2["player_id"]],
            "source_player_id": [p1["source_player_id"], p2["source_player_id"]],
            "score": ["30", "12"],
        },
        follow_redirects=False,
    )
    s3 = repo.get_session(sid3)
    assert s3 is not None
    assert {p.name: p.winner for p in s3.players} == {"Dan": False, "Alex": False}


def test_remove_play_updates_stats_and_history(repo: NfcRepository) -> None:
    client = _make_client(repo)
    assert client.post("/sessions/s1/delete").status_code == 401
    assert client.get("/auth/setup?token=test-secret-token").status_code == 200
    assert client.post("/sessions/nonexistent/delete").status_code == 404

    p1 = client.post("/api/players", json={"name": "Dan", "is_default": True}).json()["player"]
    r_game = client.post("/games/new", data={"name": "Wingspan"}, follow_redirects=False)
    game_id = r_game.headers["location"].split("/")[-1]

    def _log_play(score: str) -> str:
        r_s = client.post(
            f"/games/{game_id}/sessions",
            data={"player_ids": [p1["player_id"]], "action": "scorecard"},
            follow_redirects=False,
        )
        sid = r_s.headers["location"].split("/")[-2]
        assert (
            client.post(
                f"/sessions/{sid}/complete",
                data={
                    "winner_override": "0",
                    "duration_min": "40",
                    "player_name": ["Dan"],
                    "player_id": [p1["player_id"]],
                    "source_player_id": [p1["source_player_id"]],
                    "score": [score],
                },
                follow_redirects=False,
            ).status_code
            == 303
        )
        return sid

    sid1 = _log_play("75")
    sid2 = _log_play("92")

    assert repo.get_game(game_id).play_count == 2  # type: ignore[union-attr]
    assert repo.get_player(p1["player_id"]).play_count == 2  # type: ignore[union-attr]
    first_completed_at = repo.get_session(sid1).completed_at  # type: ignore[union-attr]

    # /plays and /sessions/{sid}/done expose Remove forms
    assert f'action="/sessions/{sid2}/delete"' in client.get("/plays").text
    assert f'action="/sessions/{sid2}/delete"' in client.get(f"/sessions/{sid2}/done").text

    # Remove second play -> stats decrement to 1 and last_played_at reverts to first play
    r_del2 = client.post(
        f"/sessions/{sid2}/delete",
        data={"next": "/plays"},
        follow_redirects=False,
    )
    assert r_del2.status_code == 303
    assert r_del2.headers["location"].startswith("/plays?notice=")
    assert repo.get_session(sid2) is None
    assert client.get(f"/sessions/{sid2}/done").status_code == 404
    assert repo.get_game(game_id).play_count == 1  # type: ignore[union-attr]
    assert repo.get_game(game_id).last_played_at == first_completed_at  # type: ignore[union-attr]
    assert repo.get_player(p1["player_id"]).play_count == 1  # type: ignore[union-attr]
    assert repo.get_player(p1["player_id"]).last_played_at == first_completed_at  # type: ignore[union-attr]

    # Remove remaining play -> stats return to 0 / None and /plays is empty
    assert client.post(f"/sessions/{sid1}/delete", follow_redirects=False).status_code == 303
    assert repo.get_game(game_id).play_count == 0  # type: ignore[union-attr]
    assert repo.get_game(game_id).last_played_at is None  # type: ignore[union-attr]
    assert repo.get_player(p1["player_id"]).play_count == 0  # type: ignore[union-attr]
    assert repo.get_player(p1["player_id"]).last_played_at is None  # type: ignore[union-attr]
    assert "No completed plays logged yet." in client.get("/plays").text


def test_public_bgg_endpoint_states_and_truncation(repo: NfcRepository) -> None:
    client = _make_client(repo)

    # Empty state works without authentication
    r_empty = client.get("/api/public/bgg")
    assert r_empty.status_code == 200
    assert r_empty.headers["content-type"].startswith("text/plain")
    assert r_empty.headers["cache-control"] == "no-store"
    assert r_empty.text == "No game is currently on the table."

    # Pair for API setup calls
    assert client.get("/auth/setup?token=test-secret-token").status_code == 200

    # Staged session does NOT show as Now playing
    staged = client.post(
        "/api/sessions",
        json={"game_name": "Cascadia", "bgg_id": 295947, "mode": "stage"},
    ).json()["session"]
    assert client.get("/api/public/bgg").text == "No game is currently on the table."

    # Running session shows Now playing + BGG URL
    assert client.post("/api/table/start").status_code == 200
    unauth_client = _make_client(repo)
    r_running = unauth_client.get("/api/public/bgg")
    assert r_running.status_code == 200
    assert r_running.text == "Now playing Cascadia — https://boardgamegeek.com/boardgame/295947"

    # Paused and scoring also show Now playing
    assert client.post(f"/api/sessions/{staged['session_id']}/pause").status_code == 200
    assert unauth_client.get("/api/public/bgg").text == (
        "Now playing Cascadia — https://boardgamegeek.com/boardgame/295947"
    )
    assert client.post("/api/table/end").status_code == 200
    assert unauth_client.get("/api/public/bgg").text == (
        "Now playing Cascadia — https://boardgamegeek.com/boardgame/295947"
    )

    # Completed session falls back to Last played
    assert client.post(
        f"/api/sessions/{staged['session_id']}/complete",
        json={"players": [], "duration_min": 40},
    ).status_code == 200
    assert unauth_client.get("/api/public/bgg").text == (
        "Last played Cascadia — https://boardgamegeek.com/boardgame/295947"
    )

    # Missing BGG ID prints graceful message
    no_bgg = client.post(
        "/api/sessions",
        json={"game_name": "House Game", "mode": "start"},
    ).json()["session"]
    assert unauth_client.get("/api/public/bgg").text == (
        "Now playing House Game (no BoardGameGeek link on file)"
    )
    assert client.post(
        f"/api/sessions/{no_bgg['session_id']}/cancel"
    ).status_code == 200

    # Long name truncates to <= 380 UTF-8 bytes without cutting off the BGG URL
    long_name = "Super Mega Ultra Tabletop Adventure Edition " * 12
    client.post(
        "/api/sessions",
        json={"game_name": long_name, "bgg_id": 123456, "mode": "start"},
    )
    r_long = unauth_client.get("/api/public/bgg")
    assert r_long.status_code == 200
    assert len(r_long.text.encode("utf-8")) <= 380
    assert r_long.text.endswith("... — https://boardgamegeek.com/boardgame/123456")


def test_public_bgg_endpoint_optional_token(repo: NfcRepository) -> None:
    settings = Settings(
        table_name="unused-in-test",
        base_url="https://nfc.example.com",
        owner_api_token="owner-secret",
        public_bgg_token="se-key-123",
        cookie_secure=False,
    )
    app = create_app(
        settings=settings,
        repo=repo,
        sheets_sync=SheetsSyncService(repo=repo),
        bgg_client=BggClient(fetcher=lambda _u, _h, _t: b"<items/>"),
    )
    client = TestClient(app)

    assert client.get("/api/public/bgg").status_code == 401
    assert client.get("/api/public/bgg?key=wrong").status_code == 401
    r_ok = client.get("/api/public/bgg?key=se-key-123")
    assert r_ok.status_code == 200
    assert r_ok.text == "No game is currently on the table."


def test_settings_style_guide_save_and_twitch_import(repo: NfcRepository) -> None:
    from bgstats_nfc.models import PlaySession, SuggestedStreamTitle
    from bgstats_nfc.services.twitch import TwitchClient

    settings = Settings(
        table_name="unused-in-test",
        base_url="https://nfc.example.com",
        owner_api_token="test-secret-token",
        cookie_secure=False,
    )
    app = create_app(
        settings=settings,
        repo=repo,
        sheets_sync=SheetsSyncService(repo=repo),
        bgg_client=BggClient(fetcher=lambda _u, _h, _t: b"<items/>"),
    )
    mock_twitch = MagicMock(spec=TwitchClient)
    mock_twitch.get_recent_stream_titles.return_value = [
        "Old Human Title | !bgg",
        "AI Repeat Title!",
        "Another Human Stream",
        "Pinned Already",
    ]
    # Patch twitch client reference via route closure by creating app with real Twitch mocked
    from unittest.mock import patch

    with patch(
        "bgstats_nfc.services.twitch.TwitchClient.get_recent_stream_titles",
        return_value=mock_twitch.get_recent_stream_titles.return_value,
    ):
        client = TestClient(app)
        assert client.get("/auth/setup?token=test-secret-token").status_code == 200

        # Initial /settings renders the Stream Title Style Guide card
        r_page = client.get("/settings")
        assert r_page.status_code == 200
        assert "Stream Title Style Guide" in r_page.text
        assert "Import Recent Twitch Titles" in r_page.text

        # Save style guide
        r_save = client.post(
            "/settings/style-guide",
            data={
                "voice_rules": "Casual & friendly.",
                "example_titles": "Pinned Already\n  \npinned already\nSecond Pinned",
                "avoid_phrases": "Chaos, Showdown\nEpic, chaos",
                "avoid_recent_ai_repeats": "true",
            },
            follow_redirects=False,
        )
        assert r_save.status_code == 303
        assert "/settings?notice=" in r_save.headers["location"]

        api_guide = client.get("/api/settings/style-guide").json()["style_guide"]
        assert api_guide["voice_rules"] == "Casual & friendly."
        assert api_guide["example_titles"] == ["Pinned Already", "Second Pinned"]
        assert api_guide["avoid_phrases"] == ["Chaos", "Showdown", "Epic"]
        assert api_guide["avoid_recent_ai_repeats"] is True
        assert api_guide["use_twitch_history"] is False

        r_reloaded = client.get("/settings")
        assert "Casual &amp; friendly." in r_reloaded.text
        assert "Pinned Already" in r_reloaded.text

        # Seed a past AI-generated title that should be skipped during Twitch import
        repo.put_session(
            PlaySession(
                session_id="s-prev-ai",
                game_name="Cascadia",
                source_game_id="src-prev",
                suggested_stream_titles=[
                    SuggestedStreamTitle(title="AI Repeat Title"),
                ],
            )
        )

        r_import = client.post("/settings/style-guide/import-twitch", follow_redirects=False)
        assert r_import.status_code == 303
        assert "Imported+2+titles" in r_import.headers["location"]

        updated = client.get("/api/settings/style-guide").json()["style_guide"]
        assert updated["example_titles"] == [
            "Pinned Already",
            "Second Pinned",
            "Old Human Title | !bgg",
            "Another Human Stream",
        ]

        # Re-importing adds nothing new
        r_import_again = client.post(
            "/settings/style-guide/import-twitch", follow_redirects=False
        )
        assert r_import_again.status_code == 303
        assert "No+new+human-written" in r_import_again.headers["location"]


def test_settings_sample_title_preview_api_and_ui(repo: NfcRepository) -> None:
    from bgstats_nfc.models import GameRecord, PlayerRecord, SuggestedStreamTitle
    from bgstats_nfc.services.ai_titles import StreamTitleGenerator
    from bgstats_nfc.services.discord import DiscordNotifier

    game = repo.put_game(
        GameRecord(
            game_id="gm-prev-1",
            name="Cascadia",
            bgg_id=295947,
            source_game_id="src-cascadia",
        )
    )
    repo.put_player(
        PlayerRecord(
            player_id="pl-dan",
            name="Dan",
            source_player_id="src-dan",
            is_default=True,
        )
    )

    mock_title_gen = MagicMock(spec=StreamTitleGenerator)
    mock_title_gen.generate_titles.return_value = [
        SuggestedStreamTitle(title="First Sample | !bgg"),
        SuggestedStreamTitle(title="Second Sample | !bgg"),
    ]
    mock_discord = MagicMock(spec=DiscordNotifier)

    settings = Settings(
        table_name="unused-in-test",
        base_url="https://nfc.example.com",
        owner_api_token="test-secret-token",
        ai_titles_enabled=True,
        cookie_secure=False,
    )
    app = create_app(
        settings=settings,
        repo=repo,
        sheets_sync=SheetsSyncService(repo=repo),
        bgg_client=BggClient(fetcher=lambda _u, _h, _t: b"<items/>"),
        discord_notifier=mock_discord,
        title_generator=mock_title_gen,
    )
    client = TestClient(app)
    assert client.get("/auth/setup?token=test-secret-token").status_code == 200

    # Settings page renders Test Sample Titles card with library games and default players
    r_settings = client.get("/settings")
    assert r_settings.status_code == 200
    assert "Test Sample Titles" in r_settings.text
    assert 'id="preview-game-id"' in r_settings.text
    assert "Cascadia" in r_settings.text
    assert 'value="Dan"' in r_settings.text
    assert 'data-dev-mode="false"' in r_settings.text
    assert 'id="preview-clear-history-btn"' not in r_settings.text

    # Validation errors
    assert client.post("/api/settings/style-guide/preview", json={}).status_code == 400
    assert (
        client.post(
            "/api/settings/style-guide/preview",
            json={"game_id": "missing-id"},
        ).status_code
        == 404
    )

    # Preview using library game + unsaved style guide overrides
    r_preview = client.post(
        "/api/settings/style-guide/preview",
        json={
            "game_id": game.game_id,
            "players": "Dan, Alex",
            "voice_rules": "Keep it short.",
            "example_titles": "Friday Night Tiles | !bgg",
            "avoid_phrases": "Chaos, Epic",
            "use_twitch_history": False,
            "avoid_recent_ai_repeats": True,
        },
    )
    assert r_preview.status_code == 200
    body = r_preview.json()
    assert body["game_name"] == "Cascadia"
    assert body["ai_titles_enabled"] is True
    assert body["warning"] is None
    assert body["titles"] == [
        {"provider": "", "title": "First Sample | !bgg"},
        {"provider": "", "title": "Second Sample | !bgg"},
    ]

    # Does NOT persist a session or post to Discord
    assert repo.list_sessions() == []
    mock_discord.notify_play_started.assert_not_called()

    call_args = mock_title_gen.generate_titles.call_args
    passed_session = call_args.args[0]
    passed_override = call_args.kwargs["style_guide_override"]
    assert passed_session.game_name == "Cascadia"
    assert passed_session.bgg_id == 295947
    assert [p.name for p in passed_session.players] == ["Dan", "Alex"]
    assert passed_override.voice_rules == "Keep it short."
    assert passed_override.example_titles == ["Friday Night Tiles | !bgg"]
    assert passed_override.avoid_phrases == ["Chaos", "Epic"]

    # Preview using custom game name overrides game_id cleanly and ignores history in prod
    r_custom = client.post(
        "/api/settings/style-guide/preview",
        json={
            "game_name": "Wingspan",
            "preview_recent_titles": ["Should Be Ignored In Prod"],
        },
    )
    assert r_custom.status_code == 200
    assert r_custom.json()["game_name"] == "Wingspan"
    assert mock_title_gen.generate_titles.call_args.args[0].game_name == "Wingspan"
    assert mock_title_gen.generate_titles.call_args.kwargs["style_guide_override"] is None
    assert mock_title_gen.generate_titles.call_args.kwargs["extra_recent_titles"] is None

    # In dev_mode=True, preview_recent_titles are forwarded and clear button is rendered
    dev_settings = Settings(
        table_name="unused-in-test",
        base_url="http://127.0.0.1:8000",
        owner_api_token="test-secret-token",
        ai_titles_enabled=True,
        cookie_secure=False,
        dev_mode=True,
    )
    dev_app = create_app(
        settings=dev_settings,
        repo=repo,
        sheets_sync=SheetsSyncService(repo=repo),
        bgg_client=BggClient(fetcher=lambda _u, _h, _t: b"<items/>"),
        discord_notifier=mock_discord,
        title_generator=mock_title_gen,
    )
    dev_client = TestClient(dev_app)
    assert dev_client.get("/auth/setup?token=test-secret-token").status_code == 200
    r_dev_settings = dev_client.get("/settings")
    assert 'data-dev-mode="true"' in r_dev_settings.text
    assert 'id="preview-clear-history-btn"' in r_dev_settings.text

    r_dev_preview = dev_client.post(
        "/api/settings/style-guide/preview",
        json={
            "game_name": "Wingspan",
            "preview_recent_titles": ["Which guy builds the best nest in Wingspan?"],
        },
    )
    assert r_dev_preview.status_code == 200
    assert mock_title_gen.generate_titles.call_args.kwargs["extra_recent_titles"] == [
        "Which guy builds the best nest in Wingspan?"
    ]


def test_settings_style_guide_refine_api_and_ui(repo: NfcRepository) -> None:
    from bgstats_nfc.models import StyleGuideRefinement
    from bgstats_nfc.services.ai_titles import StreamTitleGenerator

    mock_title_gen = MagicMock(spec=StreamTitleGenerator)
    mock_title_gen.refine_style_guide.return_value = StyleGuideRefinement(
        voice_rules="Updated voice rules.",
        example_titles=["Just some bird guys in Wingspan"],
        avoid_phrases=["Lone", "Chaos"],
        summary="Switched statements to plural guys.",
    )
    settings = Settings(
        table_name="unused-in-test",
        base_url="https://nfc.example.com",
        owner_api_token="test-secret-token",
        gemini_api_key="gem-key",
        cookie_secure=False,
    )
    app = create_app(
        settings=settings,
        repo=repo,
        sheets_sync=SheetsSyncService(repo=repo),
        bgg_client=BggClient(fetcher=lambda _u, _h, _t: b"<items/>"),
        title_generator=mock_title_gen,
    )
    client = TestClient(app)
    assert client.get("/auth/setup?token=test-secret-token").status_code == 200

    # UI renders coach input and button
    r_settings = client.get("/settings")
    assert r_settings.status_code == 200
    assert 'id="style-coach-prompt"' in r_settings.text
    assert 'id="style-coach-btn"' in r_settings.text

    # Refine forwards form state + sample titles and does NOT save to DynamoDB
    r_refine = client.post(
        "/api/settings/style-guide/refine",
        json={
            "instruction": "Make statements plural guys.",
            "voice_rules": "Old rule.",
            "example_titles": "Old Example 1\nOld Example 2",
            "avoid_phrases": "Epic, Showdown",
            "last_sample_titles": ["Gemini: Just a lone bird guy in Wingspan"],
        },
    )
    assert r_refine.status_code == 200
    assert r_refine.json() == {
        "voice_rules": "Updated voice rules.",
        "example_titles": ["Just some bird guys in Wingspan"],
        "avoid_phrases": ["Lone", "Chaos"],
        "summary": "Switched statements to plural guys.",
    }
    assert repo.get_style_guide() is None

    call_args = mock_title_gen.refine_style_guide.call_args
    assert call_args.args[0] == "Make statements plural guys."
    assert call_args.kwargs["current_guide"].example_titles == ["Old Example 1", "Old Example 2"]
    assert call_args.kwargs["last_sample_titles"] == ["Gemini: Just a lone bird guy in Wingspan"]

    # ValueError -> 400, RuntimeError -> 502
    mock_title_gen.refine_style_guide.side_effect = ValueError("Enter an instruction.")
    assert (
        client.post("/api/settings/style-guide/refine", json={"instruction": ""}).status_code
        == 400
    )
    mock_title_gen.refine_style_guide.side_effect = RuntimeError("Gemini failed (HTTP 503)")
    r_err = client.post("/api/settings/style-guide/refine", json={"instruction": "Try again"})
    assert r_err.status_code == 502
