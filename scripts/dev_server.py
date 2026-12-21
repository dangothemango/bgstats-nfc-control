"""Local development server backed by moto in-memory DynamoDB."""

from __future__ import annotations

import argparse
import os

import boto3
import uvicorn
from dotenv import load_dotenv
from moto import mock_aws

from bgstats_nfc.config import Settings
from bgstats_nfc.models import TagRecord
from bgstats_nfc.repo import NfcRepository
from bgstats_nfc.services.registration import RegistrationService
from bgstats_nfc.services.session_service import SessionService
from bgstats_nfc.web.app import create_app


def create_local_table(table_name: str, region: str) -> None:
    """Create the single-table DynamoDB schema in moto."""
    client = boto3.client("dynamodb", region_name=region)
    client.create_table(
        TableName=table_name,
        BillingMode="PAY_PER_REQUEST",
        AttributeDefinitions=[
            {"AttributeName": "PK", "AttributeType": "S"},
            {"AttributeName": "SK", "AttributeType": "S"},
            {"AttributeName": "GSI1PK", "AttributeType": "S"},
            {"AttributeName": "GSI1SK", "AttributeType": "S"},
        ],
        KeySchema=[
            {"AttributeName": "PK", "KeyType": "HASH"},
            {"AttributeName": "SK", "KeyType": "RANGE"},
        ],
        GlobalSecondaryIndexes=[
            {
                "IndexName": "GSI1",
                "KeySchema": [
                    {"AttributeName": "GSI1PK", "KeyType": "HASH"},
                    {"AttributeName": "GSI1SK", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            }
        ],
    )


def seed_sample_data(repo: NfcRepository) -> None:
    """Populate sample shelves, games, players, table tags, and an unregistered tag."""
    reg = RegistrationService(repo)
    sessions = SessionService(repo)

    shelf_a = reg.register_shelf_tag(
        "shelf001", name="Kallax A1", room="Game Room", notes="Top cube"
    )
    shelf_b = reg.register_shelf_tag(
        "shelf002", name="Kallax B2", room="Living Room", notes="Party games"
    )
    reg.register_game_tag(
        "game0001",
        name="Cascadia",
        bgg_id=295947,
        shelf_id=shelf_a.shelf_id,
    )
    reg.register_game_tag(
        "game0002",
        name="Wingspan",
        bgg_id=266192,
        shelf_id=shelf_b.shelf_id,
    )
    reg.register_action_tag("tblstart", action_type="START_TIMER")
    reg.register_action_tag("tblend01", action_type="END_TIMER")
    repo.upsert_tag(TagRecord(tag_id="demo0001", status="UNREGISTERED", batch_id="demo"))

    sessions.create_player("Dan", is_default=True)
    sessions.create_player("Alex", is_default=False)
    sessions.create_player("Sam", is_default=False)


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(description="Run local bgstats-nfc-control dev server.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--token", default="dev-local-token")
    parser.add_argument("--no-auth", action="store_true", help="Disable cookie/token auth locally")
    parser.add_argument("--empty", action="store_true", help="Skip seeding demo shelves and games")
    args = parser.parse_args()

    os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
    os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
    os.environ.setdefault("AWS_SESSION_TOKEN", "testing")
    os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

    raw_ai_enabled = os.getenv("AI_TITLES_ENABLED")
    if raw_ai_enabled is None:
        ai_titles_enabled = bool((os.getenv("GEMINI_API_KEY") or "").strip())
    else:
        ai_titles_enabled = raw_ai_enabled.strip().lower() in {"true", "1", "yes"}

    settings = Settings(
        table_name="bgstats-nfc-control-local",
        aws_region="us-east-1",
        base_url=f"http://{args.host}:{args.port}",
        owner_api_token=args.token,
        ai_titles_enabled=ai_titles_enabled,
        auth_disabled=args.no_auth,
        cookie_secure=False,
        dev_mode=True,
    )

    with mock_aws():
        create_local_table(settings.table_name, settings.aws_region)
        repo = NfcRepository.from_table_name(settings.table_name, region=settings.aws_region)
        if not args.empty:
            seed_sample_data(repo)

        app = create_app(settings=settings, repo=repo)
        print("\n=== BG Stats NFC Control (Local Dev Server) ===")
        if settings.discord_bot_token and settings.discord_channel_id:
            print(f"Discord Bot : configured (channel {settings.discord_channel_id})")
        else:
            print("Discord Bot : not configured")
        if (
            settings.twitch_channel
            and settings.twitch_client_id
            and settings.twitch_client_secret
        ):
            print(f"Twitch Live : configured ({settings.twitch_channel})")
        else:
            print("Twitch Live : not configured")
        if settings.bgg_api_token or os.getenv("BGG_API_TOKEN"):
            print("BGG API     : configured")
        else:
            print(
                "BGG API     : not configured "
                "(add BGG_API_TOKEN to .env for cover art thumbnails & BGG search)"
            )
        if settings.ai_titles_enabled:
            print("AI Titles   : enabled")
        else:
            print("AI Titles   : disabled (set AI_TITLES_ENABLED=true in .env to test)")
        print(f"SE !bgg URL : http://{args.host}:{args.port}/api/public/bgg")
        if not args.no_auth:
            print(
                f"Pair browser first: http://{args.host}:{args.port}/auth/setup?token={args.token}"
            )
        else:
            print(f"Dashboard (auth off): http://{args.host}:{args.port}/")
        if not args.empty:
            print("Sample URLs:")
            print(f"  Unregistered : http://{args.host}:{args.port}/t/demo0001")
            print(f"  Shelf A1     : http://{args.host}:{args.port}/t/shelf001")
            print(f"  Game Cascadia: http://{args.host}:{args.port}/t/game0001")
            print(f"  Table Start  : http://{args.host}:{args.port}/t/tblstart")
            print(f"  Table End    : http://{args.host}:{args.port}/t/tblend01")
            print(f"  Tagless Play : http://{args.host}:{args.port}/plays/new")
        print()
        uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
