"""The composed apps expose every public route. Regression (M4): two scripted edits to
checkout_api.py silently didn't apply, the formatter removed the now-unused imports, and every
unit and integration test still passed because they build facades directly. Only the M4 load
test noticed (404 on POST /checkout). This checks the wiring itself."""

import pytest
from fastapi import FastAPI

from flashsale.entrypoints import admission_api, checkout_api
from flashsale.entrypoints.settings import Settings

pytestmark = pytest.mark.integration


def routes(app: FastAPI) -> set[tuple[str, str]]:
    """The published OpenAPI contract: what clients actually see (and robust to how FastAPI
    nests included routers internally)."""
    return {
        (method.upper(), path)
        for path, operations in app.openapi()["paths"].items()
        for method in operations
    }


def test_checkout_api_routes(pg_url: str, redis_url: str) -> None:
    app = checkout_api.create_app(Settings(database_url=pg_url, redis_url=redis_url))
    assert {
        ("POST", "/checkout"),
        ("GET", "/reservations/{reservation_id}"),
        ("PUT", "/reservations/{reservation_id}/details"),
        ("POST", "/reservations/{reservation_id}/pay"),
        ("POST", "/reservations/{reservation_id}/cancel"),
        ("POST", "/merchants"),
        ("POST", "/merchant/drops"),
        ("POST", "/merchant/drops/{drop_id}/schedule"),
        ("PATCH", "/merchant/drops/{drop_id}/release"),
        ("POST", "/merchant/webhooks"),
        ("GET", "/merchant/webhooks"),
        ("POST", "/merchant/webhook-events/{event_id}/replay"),
        ("POST", "/drops/{drop_id}/holds"),
        ("GET", "/drops/{drop_id}/stock/audit"),
    } <= routes(app)


def test_admission_api_routes(redis_url: str) -> None:
    app = admission_api.create_app(Settings(redis_url=redis_url))
    assert {
        ("POST", "/a/drops/{drop_id}/join"),
        ("GET", "/a/drops/{drop_id}/serving"),
        ("POST", "/a/drops/{drop_id}/admit"),
    } <= routes(app)
