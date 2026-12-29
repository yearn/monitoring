"""In-memory Morpho Read API for tests: serves canned routes through the real client."""

from collections.abc import Generator
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch

import requests
from eth_abi import encode as abi_encode
from web3 import Web3

from protocols.morpho import _read_api
from protocols.morpho._vault_data import MIDNIGHT_FAMILY_TAG, MIDNIGHT_FAMILY_TYPES

USDC = "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"
WETH = "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2"
ZERO_ADDRESS = "0x" + "00" * 20
ADAPTER = "0x" + "33" * 20
OWNER = "0x" + "44" * 20
NOW = 1_800_000_000
MIDNIGHT_ADAPTER = "0x" + "77" * 20
MIDNIGHT_RCF_THRESHOLD = 3 * 10**9


def midnight_collaterals(tokens: list[str]) -> list[dict[str, str]]:
    """Collaterals of a Midnight USDC market: USDC itself at 98% LLTV, then each token at 86%.

    Every token has its own oracle, derived from its address.
    """
    return [
        {
            "token": token,
            "lltv": str(lltv),
            "liquidation_cursor": str(3 * 10**17),
            "oracle": "0x0c" + token[4:],
        }
        for token, lltv in [(USDC, 98 * 10**16), *((token, 86 * 10**16) for token in tokens)]
    ]


def midnight_family_cap(
    tokens: list[str],
    *,
    allocated: int = 0,
    absolute_cap: int = 10**13,
    rcf_threshold: int = MIDNIGHT_RCF_THRESHOLD,
) -> dict[str, Any]:
    """A vault's cap for the Midnight market family with these collaterals, as ``unscoped_caps`` lists it."""
    params = [
        (c["token"], int(c["lltv"]), int(c["liquidation_cursor"]), c["oracle"]) for c in midnight_collaterals(tokens)
    ]
    id_data = abi_encode(
        MIDNIGHT_FAMILY_TYPES, [MIDNIGHT_FAMILY_TAG, params, rcf_threshold, ZERO_ADDRESS, ZERO_ADDRESS]
    )
    return {
        "cap_id": "0x" + Web3.keccak(id_data).hex().removeprefix("0x"),
        "cap_data": "0x" + id_data.hex(),
        "cap_type": "unknown",
        "allocated_assets": str(allocated),
        "absolute_cap": str(absolute_cap),
        "relative_cap_wad": str(10**18),
    }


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

    def add_midnight_market(
        self,
        chain_id: int,
        market_id: str,
        tokens: list[str],
        *,
        units: int,
        positions: list[list[tuple[int, dict[str, int]]]] | None = None,
        loss_factor: int = 0,
        maturity: int = NOW + 30 * 86_400,
        active: bool = True,
        rcf_threshold: int = MIDNIGHT_RCF_THRESHOLD,
    ) -> None:
        """Serve a Midnight USDC market with ``units`` of credit and pages of ``(debt, collateral)`` positions.

        A market that is not ``active`` has matured: it is served by its id but left out of the list.
        """
        row = {
            "chain_id": chain_id,
            "market_id": market_id,
            "market_family_id": "0x" + "fa" * 32,
            "loan_token": USDC,
            "collaterals": midnight_collaterals(tokens),
            "maturity": maturity,
            "rcf_threshold": str(rcf_threshold),
            "enter_gate": ZERO_ADDRESS,
            "liquidator_gate": ZERO_ADDRESS,
        }
        listed = self.pages.setdefault("/v0/midnight/markets", [[]])[0]
        if active:
            listed.append({**row, "total_units": str(units)})
        path = f"/v0/midnight/markets/{market_id}"
        self.routes[path] = {"data": row}
        self.routes[f"{path}/state"] = {"data": {"total_units": str(units)}}
        self.pages[f"{path}/positions"] = [
            [
                {
                    "debt": str(debt),
                    "loss_factor": str(loss_factor),
                    "collaterals": [{"token": token, "amount": str(amount)} for token, amount in held.items()],
                }
                for debt, held in page
            ]
            for page in (positions if positions is not None else [[]])
        ]

    def add_midnight_credit(self, chain_id: int, adapter: str, credit: dict[str, int]) -> None:
        """Serve the Midnight positions of an adapter: its credit by market ID."""
        self.pages[f"/v0/midnight/users/{adapter}/positions"] = [
            [
                {"chain_id": chain_id, "market_id": market_id, "credit": str(units)}
                for market_id, units in credit.items()
            ]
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
