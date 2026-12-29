"""Midnight (fixed-rate) markets: configuration, borrow positions and bad debt.

A Midnight market lends one token until a fixed maturity against several
collaterals, each with its own oracle and LLTV. A borrower backs one debt with any
mix of them. Lenders hold credit, which redeems for the loan token at maturity.

Bad debt has two parts here, both a share of the market's outstanding credit:

* Unrealized: debt that a borrower's collateral does not cover at the oracles'
  on-chain ``price()``, the same measure as for Morpho Blue in ``_positions.py``.
* Realized: when a liquidation leaves debt unpaid, Midnight writes it off at once
  and cuts every lender's credit by the same share. The position is gone after
  that, so only the market's loss factor still shows the loss.
"""

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from eth_abi import encode as abi_encode
from web3 import Web3

from protocols.morpho import _positions
from protocols.morpho._parallel import read_parallel
from protocols.morpho._read_api import MorphoApiError, get_object, iter_pages, require_int, require_key
from protocols.morpho._shared import FailureLog, get_chain_name
from protocols.morpho._vault_data import MIDNIGHT_FAMILY_TAG, MIDNIGHT_FAMILY_TYPES, MidnightCollateral
from protocols.morpho.risk import BAD_DEBT_RATIO
from utils.chains import Chain
from utils.logger import get_logger

logger = get_logger("morpho.midnight")

MIDNIGHT_ROUTE = "/v0/midnight"
MARKETS_APP_URL = "https://markets.morpho.org/markets"
# The positions route accepts at most 100 rows a page.
POSITIONS_PAGE_SIZE = 100
# Midnight's loss factor counts up from 0 to this as credit is written off.
MAX_LOSS_FACTOR = 2**128 - 1


@dataclass(frozen=True)
class MidnightMarket:
    """Configuration of one Midnight market and its outstanding credit."""

    market_id: str  # lowercase
    chain: Chain
    family_id: str  # Morpho's id of the market across maturities, used in its app link
    loan_token: str  # lowercase
    collaterals: tuple[MidnightCollateral, ...]
    maturity: int
    rcf_threshold: int
    liquidator_gate: str  # lowercase
    enter_gate: str  # lowercase
    total_units: int  # outstanding credit, in raw loan-token units at maturity

    @property
    def cap_id(self) -> str:
        """Return the id a Vault V2 caps this market's family by, lowercase.

        It hashes the collateral parameters, RCF threshold and gates, so every maturity
        of the same market shares it. It is not ``family_id``, which is Morpho's own hash.
        """
        id_data = abi_encode(
            MIDNIGHT_FAMILY_TYPES,
            [
                MIDNIGHT_FAMILY_TAG,
                [(c.token, c.lltv, c.liquidation_cursor, c.oracle) for c in self.collaterals],
                self.rcf_threshold,
                self.liquidator_gate,
                self.enter_gate,
            ],
        )
        return "0x" + Web3.keccak(id_data).hex().removeprefix("0x")

    @property
    def url(self) -> str:
        """Return the market's page in the Morpho markets app."""
        return f"{MARKETS_APP_URL}/{get_chain_name(self.chain)}/{self.family_id}/{self.maturity}"

    @property
    def maturity_date(self) -> str:
        """Return the maturity as a UTC date."""
        return datetime.fromtimestamp(self.maturity, UTC).strftime("%Y-%m-%d")


@dataclass(frozen=True)
class MidnightBadDebt:
    """Bad debt of one Midnight market, as shares of its outstanding credit."""

    market: MidnightMarket
    assets: int  # debt the borrowers' collateral does not cover, in raw loan-token units
    realized_ratio: float  # share of credit already written off
    is_complete: bool = True  # False when reading failed after the threshold was crossed

    @property
    def unrealized_ratio(self) -> float:
        """Return the uncovered debt as a share of outstanding credit."""
        return self.assets / self.market.total_units if self.market.total_units else 0.0

    @property
    def ratio(self) -> float:
        """Return the share of credit lost or at risk: written off plus uncovered."""
        return self.realized_ratio + self.unrealized_ratio

    @property
    def is_excessive(self) -> bool:
        """Return whether the bad debt exceeds the alert threshold shared with Morpho Blue."""
        return self.ratio > BAD_DEBT_RATIO


def _parse_market(row: dict[str, Any], chain: Chain, context: str, total_units: int) -> MidnightMarket:
    collaterals = require_key(row, "collaterals", context)
    if not isinstance(collaterals, list):
        raise MorphoApiError(f"Morpho API returned collaterals={collaterals!r} fetching {context}")
    return MidnightMarket(
        market_id=require_key(row, "market_id", context).lower(),
        chain=chain,
        family_id=require_key(row, "market_family_id", context).lower(),
        loan_token=require_key(row, "loan_token", context).lower(),
        collaterals=tuple(
            MidnightCollateral(
                token=require_key(collateral, "token", context).lower(),
                lltv=require_int(collateral, "lltv", context),
                liquidation_cursor=require_int(collateral, "liquidation_cursor", context),
                oracle=require_key(collateral, "oracle", context).lower(),
            )
            for collateral in collaterals
        ),
        maturity=require_int(row, "maturity", context),
        rcf_threshold=require_int(row, "rcf_threshold", context),
        liquidator_gate=require_key(row, "liquidator_gate", context).lower(),
        enter_gate=require_key(row, "enter_gate", context).lower(),
        total_units=total_units,
    )


def iter_active_markets(chain: Chain, loan_token: str) -> Iterator[MidnightMarket]:
    """Yield every Midnight market of one loan token that has not matured, page by page.

    One request covers up to 1,000 markets. Most hold no credit: a market exists for
    each maturity as soon as an offer is signed for it.

    Raises:
        MorphoApiError: When a page cannot be read or parsed, after the markets of the
            pages before it were yielded.
    """
    context = f"Midnight markets of {loan_token} on {chain.name}"
    params = {"chain_ids": chain.chain_id, "loan_assets": loan_token, "active_only": "true"}
    for rows in iter_pages(f"{MIDNIGHT_ROUTE}/markets", context, params):
        # A page is parsed whole before any of it is yielded.
        yield from [_parse_market(row, chain, context, require_int(row, "total_units", context)) for row in rows]


def fetch_active_markets(chain: Chain, loan_token: str) -> list[MidnightMarket]:
    """Fetch every Midnight market of one loan token that has not matured.

    Raises:
        MorphoApiError: When any page cannot be read or parsed.
    """
    return list(iter_active_markets(chain, loan_token))


def fetch_market(chain: Chain, market_id: str) -> MidnightMarket:
    """Fetch one Midnight market, matured or not, with its outstanding credit."""
    context = f"Midnight market {market_id} on {chain.name}"
    path = f"{MIDNIGHT_ROUTE}/markets/{market_id}"
    state = get_object(f"{path}/state", f"state of {context}")
    return _parse_market(get_object(path, context), chain, context, require_int(state, "total_units", context))


def fetch_held_market_ids(chain: Chain, adapter: str) -> set[str]:
    """Return the Midnight markets an adapter holds credit in, matured ones included.

    A matured market is no longer in ``fetch_active_markets``, but the adapter's credit
    in it stays at risk until borrowers repay and the credit is redeemed.
    """
    context = f"Midnight positions of adapter {adapter} on {chain.name}"
    held: set[str] = set()
    for rows in iter_pages(f"{MIDNIGHT_ROUTE}/users/{adapter}/positions", context, {"limit": POSITIONS_PAGE_SIZE}):
        for row in rows:
            if int(require_key(row, "chain_id", context)) == chain.chain_id and require_int(row, "credit", context) > 0:
                held.add(require_key(row, "market_id", context).lower())
    return held


def _iter_positions(market: MidnightMarket) -> Iterator[list[dict[str, Any]]]:
    """Yield pages of a market's positions, largest debt first; lenders follow the borrowers."""
    context = f"positions of Midnight market {market.market_id} on {market.chain.name}"
    path = f"{MIDNIGHT_ROUTE}/markets/{market.market_id}/positions"
    yield from iter_pages(path, context, {"sort_by": "debt", "limit": POSITIONS_PAGE_SIZE})


def _uncovered_debt(row: dict[str, Any], market: MidnightMarket, prices: dict[str, int], context: str) -> int:
    """Return the part of one borrower's debt that the collateral's oracle value does not cover.

    Raises:
        MorphoApiError: If the position holds a collateral the market does not list.
    """
    value = 0
    for collateral in require_key(row, "collaterals", context):
        token = require_key(collateral, "token", context).lower()
        if token not in prices:
            raise MorphoApiError(f"{context} hold {token}, which the market does not accept as collateral")
        value += require_int(collateral, "amount", context) * prices[token] // _positions.ORACLE_PRICE_SCALE
    return max(require_int(row, "debt", context) - value, 0)


def fetch_bad_debt(market: MidnightMarket, oracle_prices: dict[str, int | Exception]) -> MidnightBadDebt:
    """Calculate a market's bad debt, reading no more positions than the alert threshold needs.

    Borrowers come largest first. Reading stops at the first position without debt, or
    once the bad debt found plus the credit not matched to a debt read so far cannot
    reach the threshold. ``total_units`` is the market's credit, not an exact debt total,
    so half of the threshold is kept as a margin for that comparison. When the
    threshold is crossed every borrower is read, so an alert shows the full amount.

    Args:
        market: The market, with outstanding credit.
        oracle_prices: ``read_oracle_prices`` for the market's collateral oracles.

    Returns:
        The uncovered debt and the share of credit already written off. A page that
        fails after the threshold was crossed returns what was found as incomplete.

    Raises:
        MorphoApiError: If an oracle or a page cannot be read before bad debt above the
            threshold is found or ruled out, or if no position is returned: someone
            holds the market's credit, so an empty list is not the market's.
    """
    context = f"positions of Midnight market {market.market_id} on {market.chain.name}"
    prices: dict[str, int] = {}
    for collateral in market.collaterals:
        price = oracle_prices[Web3.to_checksum_address(collateral.oracle)]
        if isinstance(price, Exception):
            raise MorphoApiError(
                f"oracle {collateral.oracle} price() failed: {type(price).__name__}: {price}"
            ) from price
        prices[collateral.token] = price

    threshold = market.total_units * BAD_DEBT_RATIO
    uncovered = 0
    debt_read = 0
    realized_ratio = 0.0
    try:
        for page, rows in enumerate(_iter_positions(market)):
            if page == 0:
                if not rows:
                    raise MorphoApiError(f"Morpho API returned no {context}, which has {market.total_units} of credit")
                # Every position of a market reports the market's current loss factor.
                realized_ratio = require_int(rows[0], "loss_factor", context) / MAX_LOSS_FACTOR
            borrowers = [row for row in rows if require_int(row, "debt", context) > 0]
            uncovered += sum(_uncovered_debt(row, market, prices, context) for row in borrowers)
            debt_read += sum(require_int(row, "debt", context) for row in borrowers)
            if len(borrowers) < len(rows):
                break  # the rest are lenders
            found = realized_ratio * market.total_units + uncovered
            if found + max(market.total_units - debt_read, 0) <= threshold / 2:
                break
    except MorphoApiError as e:
        if realized_ratio * market.total_units + uncovered <= threshold:
            raise
        logger.warning("Bad debt of Midnight market %s on %s is incomplete: %s", market.market_id, market.chain.name, e)
        return MidnightBadDebt(market, uncovered, realized_ratio, is_complete=False)
    return MidnightBadDebt(market, uncovered, realized_ratio)


def load_bad_debt(chain: Chain, markets: Iterable[MidnightMarket], failures: FailureLog) -> list[MidnightBadDebt]:
    """Calculate bad debt for many Midnight markets on one chain, reading them in parallel.

    A market whose oracles or positions cannot be read is recorded on ``failures`` and
    left out of the result; it is never reported as having no bad debt.

    Returns:
        Bad debt of each market that could be read, in the order given.
    """
    pending = [market for market in markets if market.total_units > 0]
    if not pending:
        return []
    prices: dict[str, int | Exception] = {}
    with failures.guard(f"Midnight oracle prices on {chain.name}"):
        oracles = (
            Web3.to_checksum_address(collateral.oracle) for market in pending for collateral in market.collaterals
        )
        prices = _positions.read_oracle_prices(chain, oracles)
    if not prices:
        return []

    reads = read_parallel(lambda market: fetch_bad_debt(market, prices), pending)
    result: list[MidnightBadDebt] = []
    for market, read in zip(pending, reads, strict=True):
        with failures.guard(f"bad debt of Midnight market {market.market_id} on {chain.name}"):
            result.append(read.result())
    return result
