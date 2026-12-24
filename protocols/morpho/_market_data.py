"""Tokens, prices, market configuration, and market state from the Morpho Read API.

Reads are cached for the life of the process so a market, token, or price shared
by several vaults costs one request. Only the short-lived scheduled jobs read
prices and market state; the long-running live consumer reads metadata, which
never changes.
"""

import functools
import threading
import time
from collections.abc import Callable, Hashable
from dataclasses import dataclass
from typing import Any, Iterable

from web3 import Web3
from web3.constants import ADDRESS_ZERO

from protocols.morpho._read_api import (
    MorphoApiError,
    MorphoNotFoundError,
    get_object,
    iter_pages,
    require_int,
    require_key,
    selector,
)
from protocols.morpho._shared import get_market_url
from utils.chains import Chain
from utils.logger import get_logger

logger = get_logger("morpho.market_data")

# Selectors per bulk request; 50 keep the URL near 4 kB (the route allows 100).
MARKETS_PER_REQUEST = 50
# Feeds are hourly. Prices only size alerts and apply the USD minimums: ratios
# compare amounts of one asset at one price, so a slightly old price is harmless.
MAX_PRICE_AGE_SECONDS = 24 * 60 * 60


class cached_read[**P, R]:  # noqa: N801 - used as a decorator
    """Cache a read for the life of the process, like ``functools.cache``.

    Threads that ask for the same resource at the same time wait for one request
    instead of each sending their own. Errors are not cached.
    """

    def __init__(self, read: Callable[P, R]) -> None:
        self._read = read
        self._results: dict[Hashable, R] = {}
        self._locks: dict[Hashable, threading.Lock] = {}
        functools.update_wrapper(self, read)

    def __call__(self, *args: P.args, **kwargs: P.kwargs) -> R:
        """Return the cached result, reading it first if needed."""
        key = (args, tuple(kwargs.items()))
        with self._locks.setdefault(key, threading.Lock()):
            if key not in self._results:
                self._results[key] = self._read(*args, **kwargs)
            return self._results[key]

    def cache_clear(self) -> None:
        """Forget every result."""
        self._results.clear()


@dataclass(frozen=True)
class Token:
    """ERC-20 metadata."""

    address: str
    symbol: str
    decimals: int


@dataclass(frozen=True)
class PricedToken:
    """ERC-20 metadata with its current USD price."""

    token: Token
    price_usd: float

    def usd(self, raw: int) -> float:
        """Value a raw token amount in USD."""
        return raw / 10**self.token.decimals * self.price_usd


@dataclass(frozen=True)
class Market:
    """Immutable configuration of a Morpho Blue market."""

    market_id: str  # lowercase
    chain: Chain
    loan_token: str
    collateral_token: str | None  # None on idle markets
    oracle: str
    lltv: int  # WAD

    @property
    def is_idle(self) -> bool:
        """Whether the market only parks funds: no collateral, so nothing to borrow against."""
        return self.collateral_token is None


@dataclass(frozen=True)
class MarketState:
    """Total supply and borrows of a market, in raw loan-token units."""

    supply_assets: int
    borrow_assets: int

    @property
    def liquidity(self) -> int:
        """Loan assets that can be withdrawn from the market now."""
        return max(self.supply_assets - self.borrow_assets, 0)

    @property
    def utilization(self) -> float:
        """Borrowed share of supply."""
        return self.borrow_assets / self.supply_assets if self.supply_assets else 0.0


@cached_read
def fetch_token(chain: Chain, address: str) -> Token:
    """Fetch an ERC-20's symbol and decimals."""
    context = f"token {address} on {chain.name}"
    data = get_object(f"/v0/tokens/{selector(chain, address)}", context)
    return Token(address=address, symbol=data.get("symbol") or "?", decimals=require_int(data, "decimals", context))


@cached_read
def _fetch_price_usd(chain: Chain, address: str) -> float:
    """Fetch an ERC-20's USD price.

    Raises:
        MorphoApiError: If the price is null, zero, or stale. Valuing a vault at $0
            would drop it below the TVL minimum and silently skip all its checks.
    """
    context = f"price of {address} on {chain.name}"
    data = get_object(f"/v0/tokens/{selector(chain, address)}/price", context)
    price, timestamp = data.get("price"), data.get("timestamp")
    if not price or not timestamp:
        raise MorphoApiError(f"Morpho API has no {context}")
    age = time.time() - int(timestamp)
    if age > MAX_PRICE_AGE_SECONDS:
        raise MorphoApiError(f"Morpho API returned a stale {context}: {age / 3600:.1f} hours old")
    return float(price)


def fetch_priced_token(chain: Chain, address: str) -> PricedToken:
    """Fetch an ERC-20 with its USD price, which raises when it is unusable."""
    return PricedToken(price_usd=_fetch_price_usd(chain, address), token=fetch_token(chain, address))


def price_vault_asset(chain: Chain, vault: dict[str, Any], context: str) -> PricedToken:
    """Price a vault's asset. The vault row already names it, which saves the token request."""
    asset = require_key(vault, "asset", context)
    address = require_key(asset, "address", context)
    token = Token(address, asset.get("symbol") or "?", require_int(asset, "decimals", context))
    return PricedToken(token=token, price_usd=_fetch_price_usd(chain, address))


def _parse_market(row: dict[str, Any], chain: Chain) -> Market:
    context = f"market configuration on {chain.name}"
    collateral = require_key(row, "collateral_token", context)
    return Market(
        market_id=require_key(row, "market_id", context).lower(),
        chain=chain,
        loan_token=require_key(row, "loan_token", context),
        # The API reports idle markets with the zero address.
        collateral_token=None if collateral in (None, ADDRESS_ZERO) else collateral,
        oracle=require_key(row, "oracle_address", context),
        lltv=require_int(row, "lltv_wad", context),
    )


class MarketConfigs(dict[str, Market]):
    """Market configurations by lowercase market ID; looking up an unknown market raises."""

    def __missing__(self, market_id: str) -> Market:
        raise MorphoApiError(f"Morpho API returned no configuration for market {market_id}")


def fetch_markets(chain: Chain, market_ids: Iterable[str]) -> MarketConfigs:
    """Fetch the configuration of many markets on one chain in bulk."""
    ids = sorted({market_id.lower() for market_id in market_ids})
    markets = MarketConfigs()
    for start in range(0, len(ids), MARKETS_PER_REQUEST):
        selectors = ",".join(selector(chain, market_id) for market_id in ids[start : start + MARKETS_PER_REQUEST])
        for rows in iter_pages(
            "/v0/blue/markets", f"market configurations on {chain.name}", {"market_selectors": selectors}
        ):
            for row in rows:
                market = _parse_market(row, chain)
                markets[market.market_id] = market
    return markets


@cached_read
def fetch_market_state(chain: Chain, market_id: str) -> MarketState:
    """Fetch a market's total supply and borrows, accrued to now."""
    context = f"state of market {market_id} on {chain.name}"
    data = get_object(f"/v0/blue/markets/{selector(chain, market_id)}/state", context)
    return MarketState(
        supply_assets=require_int(data, "total_supply_assets", context),
        borrow_assets=require_int(data, "total_borrow_assets", context),
    )


# ----------------------------------------------------------------------------
# Alert metadata
# ----------------------------------------------------------------------------

# What alerts could not name since the last ``take_metadata_failures``. Keyed by
# resource, so it stays small in the live consumer, which never drains it.
_metadata_failures: dict[str, str] = {}


def take_metadata_failures() -> list[str]:
    """Return and clear the metadata reads that failed, for a job to report at its end."""
    failures = list(_metadata_failures.values())
    _metadata_failures.clear()
    return failures


@cached_read
def _read_market_metadata(market_id: str, chain: Chain) -> dict[str, Any]:
    context = f"market {market_id} on {chain.name}"
    market = _parse_market(get_object(f"/v0/blue/markets/{selector(chain, market_id)}", context), chain)
    loan = fetch_token(chain, market.loan_token)
    collateral = "idle" if market.collateral_token is None else fetch_token(chain, market.collateral_token).symbol
    return {
        "name": f"{collateral}/{loan.symbol}",
        "loan_symbol": loan.symbol,
        "loan_decimals": loan.decimals,
        "lltv": market.lltv,
    }


def fetch_market_metadata(market_id: str, chain: Chain) -> dict[str, Any] | None:
    """Fetch symbols, loan decimals, and LLTV for a Morpho market.

    Returns None on error so an alert still goes out, with raw values. The failure is
    kept for ``take_metadata_failures``.
    """
    try:
        return _read_market_metadata(market_id.lower(), chain)
    except Exception as e:  # noqa: BLE001 - alert rendering must not fail on metadata
        logger.warning("Failed to fetch market metadata for %s: %s", market_id, e)
        _metadata_failures[f"{chain.name}:{market_id}"] = f"metadata of market {market_id} on {chain.name}: {e}"
        return None


def fetch_asset_metadata(address: str, chain: Chain) -> dict[str, Any] | None:
    """Fetch the symbol and decimals for an ERC-20 token by address.

    Returns None when Morpho does not know the token, and on error, so alert
    rendering can fall back to the raw address. Only an error is kept for
    ``take_metadata_failures``.
    """
    try:
        token = fetch_token(chain, str(Web3.to_checksum_address(address)))
    except MorphoNotFoundError:
        return None
    except Exception as e:  # noqa: BLE001 - alert rendering must not fail on metadata
        logger.warning("Failed to fetch asset metadata for %s: %s", address, e)
        _metadata_failures[f"{chain.name}:{address}"] = f"metadata of token {address} on {chain.name}: {e}"
        return None
    return {"symbol": token.symbol, "decimals": token.decimals}


def format_market_link(market_id: str, chain: Chain) -> str:
    """Render a market as a Markdown link named ``COLLATERAL/LOAN``, or by its ID without metadata."""
    metadata = fetch_market_metadata(market_id, chain)
    return f"[{metadata['name'] if metadata else market_id}]({get_market_url(market_id, chain)})"


def reset_caches() -> None:
    """Forget every cached read and recorded failure (used between tests)."""
    for cached in (fetch_token, _fetch_price_usd, fetch_market_state, _read_market_metadata):
        cached.cache_clear()
    _metadata_failures.clear()
