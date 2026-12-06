"""The mock-gateway process role (local development only; ADR-0009 behaviours).

Run:  uv run uvicorn flashsale.entrypoints.mock_gateway:app --port 8002
      (one worker: its state is in memory)
"""

from fastapi import FastAPI

from flashsale.payments.adapters.mock_gateway_app import create_app


def __getattr__(name: str) -> FastAPI:
    if name == "app":
        return create_app()
    raise AttributeError(name)
