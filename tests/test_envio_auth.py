"""The hosted Envio endpoint answers 401 without ``Authorization: Bearer <ENVIO_PASSWORD>``."""

import asyncio
import json
from typing import Any

import pytest
import requests
from websockets.asyncio.server import ServerConnection, serve
from websockets.typing import Subprotocol

from protocols.yearn import check_indexer_freshness as freshness
from utils.graphql_ws import subscribe
from utils.subscriber.envio import http_poster

BEARER = "Bearer s3cret"


@pytest.fixture(autouse=True)
def envio_password(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENVIO_PASSWORD", "s3cret")


def test_http_poster_sends_bearer(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, str]] = []

    def fake_request(self: requests.Session, method: str, url: str, **kwargs: Any) -> requests.Response:
        seen.append(kwargs["headers"])
        response = requests.Response()
        response.status_code = 200
        response._content = b'{"data": {}}'
        return response

    monkeypatch.setattr(requests.Session, "request", fake_request)

    http_poster("https://envio.example/v1/graphql")("{ a }", {})

    assert seen[0]["Authorization"] == BEARER


def test_freshness_query_sends_bearer(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, str]] = []

    def fake_request(method: str, url: str, **kwargs: Any) -> requests.Response:
        seen.append(kwargs["headers"])
        response = requests.Response()
        response.status_code = 200
        response._content = b'{"data": {"chain_metadata": [{"chain_id": 1, "latest_processed_block": 1}]}}'
        return response

    monkeypatch.setattr(freshness, "ENVIO_GRAPHQL_URL", "https://envio.example/v1/graphql")
    monkeypatch.setattr(requests, "request", fake_request)

    freshness.fetch_chain_metadata()

    assert seen[0]["Authorization"] == BEARER


def test_websocket_upgrade_sends_bearer() -> None:
    seen: list[str | None] = []

    async def handler(conn: ServerConnection) -> None:
        assert conn.request is not None
        seen.append(conn.request.headers.get("Authorization"))
        await conn.recv()  # connection_init
        await conn.send(json.dumps({"type": "connection_ack"}))
        await conn.recv()  # subscribe
        await conn.send(json.dumps({"id": "1", "type": "complete"}))

    async def scenario() -> None:
        async with serve(handler, "127.0.0.1", 0, subprotocols=[Subprotocol("graphql-transport-ws")]) as server:
            host, port = list(server.sockets)[0].getsockname()[:2]
            async for _ in subscribe(f"ws://{host}:{port}/v1/graphql", "subscription { x }", {}):
                pass

    asyncio.run(scenario())

    assert seen == [BEARER]
