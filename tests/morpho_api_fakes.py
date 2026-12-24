"""In-memory Morpho Read API for tests: serves canned routes through the real client."""

from collections.abc import Generator
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch

import requests

from protocols.morpho import _read_api

USDC = "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"
WETH = "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2"
ZERO_ADDRESS = "0x" + "00" * 20
ADAPTER = "0x" + "33" * 20
OWNER = "0x" + "44" * 20
NOW = 1_800_000_000


def http_error(status: int, headers: dict[str, str] | None = None) -> requests.HTTPError:
    """Build the error ``raise_for_status`` raises for ``status``."""
    response = requests.Response()
    response.status_code = status
    response.headers.update(headers or {})
    return requests.HTTPError(response=response)


class FakeMorphoApi:
    """Routes by path. A list-of-pages route is served page by page through its cursor.

    A route or page holding an exception raises it, and an unknown route is a 404.
    """

    def __init__(self) -> None:
        self.routes: dict[str, Any] = {}
        self.pages: dict[str, list[Any]] = {}
        self.requests: list[str] = []

    def request(self, _method: str, url: str, *, params: dict[str, Any] | None = None, **_kwargs: Any) -> Any:
        path = url.removeprefix(_read_api.API_URL)
        self.requests.append(path)
        if path in self.pages:
            index = int((params or {}).get("cursor", 0))
            pages = self.pages[path]
            if isinstance(pages[index], Exception):
                raise pages[index]
            return _Response({"data": pages[index], "cursor": str(index + 1) if index + 1 < len(pages) else None})
        payload = self.routes.get(path, http_error(404))
        if isinstance(payload, Exception):
            raise payload
        return _Response(payload)

    def add_token(self, chain_id: int, address: str, symbol: str, decimals: int, price: float | None = 1.0) -> None:
        """Serve a token's metadata and its price."""
        self.routes[f"/v0/tokens/{chain_id}:{address}"] = {"data": {"symbol": symbol, "decimals": decimals}}
        timestamp = str(NOW) if price is not None else None
        self.routes[f"/v0/tokens/{chain_id}:{address}/price"] = {"data": {"price": price, "timestamp": timestamp}}

    def add_market(
        self,
        chain_id: int,
        market_id: str,
        *,
        collateral: str = WETH,
        supply: int = 0,
        borrow: int = 0,
        positions: list[list[tuple[int, int]]] | None = None,
        lltv: int = 86 * 10**16,
    ) -> None:
        """Serve a USDC market: configuration, state, and pages of ``(borrow, collateral)`` positions."""
        row = {
            "market_id": market_id,
            "loan_token": USDC,
            "collateral_token": collateral,
            "oracle_address": "0x" + "0a" * 20,
            "lltv_wad": str(lltv),
        }
        self.pages.setdefault("/v0/blue/markets", [[]])[0].append(row)
        path = f"/v0/blue/markets/{chain_id}:{market_id}"
        self.routes[path] = {"data": row}
        self.routes[f"{path}/state"] = {
            "data": {"total_supply_assets": str(supply), "total_borrow_assets": str(borrow)}
        }
        self.pages[f"{path}/borrow-positions"] = [
            [{"borrow_assets": str(debt), "collateral_assets": str(held)} for debt, held in page]
            for page in (positions if positions is not None else [[]])
        ]

    def add_v1_vault(
        self,
        chain_id: int,
        address: str,
        *,
        total: int,
        withdrawable: int,
        allocations: dict[str, int] | None = None,
        asset: str = USDC,
        cap: int = 10**18,
        queued: bool = True,
    ) -> None:
        """Serve a V1 vault supplying ``allocations`` (raw amount by market ID)."""
        path = f"/v0/vaults-v1/{chain_id}:{address}"
        symbol, decimals = {USDC: ("USDC", 6), WETH: ("WETH", 18)}[asset]
        self.routes[path] = {"data": {"asset": {"address": asset, "symbol": symbol, "decimals": decimals}}}
        self.routes[f"{path}/state"] = {"data": {"total_assets": str(total), "withdrawable_assets": str(withdrawable)}}
        rows = [
            {
                "market_id": market_id,
                "supply_assets": str(supply),
                "supply_cap": str(cap),
                "withdraw_queue_index": 0 if queued else None,
                "pending": {"supply_cap": None, "removal": None},
            }
            for market_id, supply in (allocations or {}).items()
        ]
        self.routes[f"{path}/allocations"] = {"data": {"allocations": rows}}

    def add_v2_vault(
        self,
        chain_id: int,
        address: str,
        *,
        total: int = 0,
        idle: int = 0,
        allocations: dict[str, int] | None = None,
        liquidity_market: str | None = None,
        adapter: str = ADAPTER,
        kind: str = "morpho_market_v1_v2",
    ) -> None:
        """Serve a V2 vault with one adapter supplying ``allocations``, and no roles or pending operations."""
        path = f"/v0/vaults-v2/{chain_id}:{address}"
        self.routes[path] = {
            "data": {
                "asset": {"address": USDC, "symbol": "USDC", "decimals": 6},
                "owner": OWNER,
                "curator": None,
                "liquidity_adapter": adapter if liquidity_market else None,
                "liquidity_data": liquidity_market or "0xc5d2",
            }
        }
        self.routes[f"/v1/vaults-v2/{chain_id}:{address}/state"] = {
            "data": {"total_assets": str(total), "idle_assets": str(idle)}
        }
        supplied = allocations or {}
        caps: list[dict[str, Any]] = [
            {
                "cap_type": "market_v1",
                "market_id": market_id,
                "expected_supply_assets": str(supply),
                "allocated_assets": str(supply),
            }
            for market_id, supply in supplied.items()
        ]
        caps.append({"cap_type": "adapter", "real_assets": str(sum(supplied.values())), "allocated_assets": "0"})
        self.routes[f"{path}/allocations"] = {
            "data": {"allocations": [{"adapter_address": adapter, "adapter_kind": kind, "caps": caps}]}
        }
        self.routes[f"{path}/allocators"] = {"data": []}
        self.routes[f"{path}/sentinels"] = {"data": []}
        self.pages[f"{path}/pending-governance-actions"] = [[]]

    @contextmanager
    def serve(self) -> Generator[FakeMorphoApi]:
        """Answer every Read API request from this fake, without backoff sleeps and at time ``NOW``."""
        with (
            patch("protocols.morpho._read_api.request_with_retry", side_effect=self.request),
            patch("protocols.morpho._read_api.time.sleep"),
            patch("protocols.morpho._market_data.time.time", return_value=NOW),
        ):
            yield self


class _Response:
    def __init__(self, payload: Any) -> None:
        self._payload = payload

    def json(self) -> Any:
        return self._payload
