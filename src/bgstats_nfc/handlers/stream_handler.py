"""AWS Lambda handler for DynamoDB Streams -> Google Sheets synchronization."""

from __future__ import annotations

from typing import Any

from bgstats_nfc.config import SecretResolver, Settings
from bgstats_nfc.repo import NfcRepository
from bgstats_nfc.services.sheets_sync import SheetsSyncService

_sync_service: SheetsSyncService | None = None


def get_sync_service() -> SheetsSyncService:
    """Lazily construct SheetsSyncService once per Lambda cold start."""
    global _sync_service
    if _sync_service is None:
        settings = Settings()
        resolver = SecretResolver(region=settings.aws_region)
        repo = NfcRepository.from_table_name(settings.table_name, region=settings.aws_region)
        _sync_service = SheetsSyncService(
            repo=repo,
            sheet_id=settings.get_google_sheet_id(resolver),
            service_account_json=settings.get_google_service_account_json(resolver),
        )
    return _sync_service


def handler(
    event: dict[str, Any],
    context: Any,
    sync_service: SheetsSyncService | None = None,
) -> dict[str, Any]:
    """Process DynamoDB Stream events and sync Google Sheets for catalog changes."""
    records = event.get("Records", [])
    if not SheetsSyncService.should_sync_stream_records(records):
        return {"synced": False, "reason": "no_catalog_changes"}

    service = sync_service or get_sync_service()
    return service.sync_all()
