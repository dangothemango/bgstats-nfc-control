"""AWS Lambda handler wrapping the FastAPI app with Mangum."""

from __future__ import annotations

from typing import Any

from mangum import Mangum

from bgstats_nfc.web.app import create_app

_mangum_handler: Mangum | None = None


def get_mangum_handler() -> Mangum:
    """Lazily construct the FastAPI/Mangum adapter once per Lambda cold start."""
    global _mangum_handler
    if _mangum_handler is None:
        app = create_app()
        _mangum_handler = Mangum(app, lifespan="off")
    return _mangum_handler


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """AWS Lambda entrypoint for API Gateway HTTP API."""
    return get_mangum_handler()(event, context)
