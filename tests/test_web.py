"""End-to-end FastAPI web and API tests."""

from __future__ import annotations

from unittest.mock import MagicMock

from botocore.exceptions import ClientError
from fastapi.testclient import TestClient

from bgstats_nfc.config import SecretResolver, Settings
from bgstats_nfc.repo import NfcRepository
from bgstats_nfc.services.sheets_sync import SheetsSyncService
from bgstats_nfc.web.app import create_app


def _make_client(repo: NfcRepository, token: str = "test-secret-token") -> TestClient:
    settings = Settings(
        table_name="unused-in-test",
        base_url="https://nfc.dangorman.io",
        owner_api_token=token,
        cookie_secure=False,
    )
    sheets = SheetsSyncService(repo=repo)
    app = create_app(settings=settings, repo=repo, sheets_sync=sheets)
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

    # 1. Provision batch of 2 tags and export CSV
    r_prov = client.post(
        "/admin/provision",
        data={"count": "2", "batch_id": "pack-1"},
        follow_redirects=False,
    )
    assert r_prov.status_code == 303
    assert "batch_id=pack-1" in r_prov.headers["location"]

    r_csv = client.get("/admin/provision/export.csv?batch_id=pack-1")
    assert r_csv.status_code == 200
    assert "text/csv" in r_csv.headers["content-type"]
    lines = r_csv.text.strip().splitlines()
    assert len(lines) == 3  # header + 2 tags
    shelf_tag_id = lines[1].split(",")[0]
    game_tag_id = lines[2].split(",")[0]

    # 2. Tap unregistered tag -> PRG 303 to /register/{id}
    r_tap_unreg = client.get(f"/t/{shelf_tag_id}", follow_redirects=False)
    assert r_tap_unreg.status_code == 303
    assert r_tap_unreg.headers["location"] == f"/register/{shelf_tag_id}"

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
    assert client.get("/api/state", headers=headers).json() == {"shelf_mode": None}


def test_secret_resolver_caches_and_handles_missing() -> None:
    mock_ssm = MagicMock()
    mock_ssm.get_parameter.side_effect = [
        {"Parameter": {"Value": "ssm-owner-secret"}},
        ClientError(
            {"Error": {"Code": "ParameterNotFound", "Message": "Not found"}},
            "GetParameter",
        ),
    ]
    resolver = SecretResolver(ssm_client=mock_ssm)
    settings = Settings(ssm_prefix="/bgstats-nfc")

    assert settings.get_owner_api_token(resolver) == "ssm-owner-secret"
    # Second call uses cache, no extra SSM request
    assert settings.get_owner_api_token(resolver) == "ssm-owner-secret"
    assert settings.get_google_sheet_id(resolver) is None
    assert mock_ssm.get_parameter.call_count == 2
