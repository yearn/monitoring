"""Bad debt and collateral at risk, calculated from a market's borrow positions.

The Read API reports neither, so both are derived from every borrower's debt and
collateral at the market oracle's on-chain ``price()``. Collateral is worth what
the oracle says: a depeg the oracle does not reflect shows up in neither number.
"""

from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from protocols.morpho._market_data import Market, PricedToken, fetch_market_state
from protocols.morpho._parallel import read_parallel
from protocols.morpho._read_api import MorphoApiError, iter_pages, require_int, selector
from protocols.morpho._shared import FailureLog
from protocols.morpho.risk import BAD_DEBT_RATIO
from utils.chains import Chain
from utils.logger import get_logger
from utils.web3_wrapper import ChainManager

logger = get_logger("morpho.positions")

ORACLE_PRICE_SCALE = 10**36
WAD = 10**18
ABI_ORACLE = [
    {
        "type": "function",
        "name": "price",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "uint256"}],
    }
]


@dataclass(frozen=True)
class BorrowPosition:
    """One borrower's debt and collateral, in raw token units."""

    borrow_assets: int
    collateral_assets: int


@dataclass(frozen=True)
class BadDebt:
    """Debt not covered by collateral in one market, in raw loan-token units."""

    assets: int
    borrow_assets: int
    is_complete: bool = True  # False when reading failed after the threshold was crossed

    def describe(self, loan: PricedToken) -> str:
        """Render the amount and its share of the debt; a partial amount reads ``at least``."""
        qualifier = "" if self.is_complete else "at least "
        return f"{qualifier}${loan.usd(self.assets):,.2f} ({self.assets / self.borrow_assets:.2%} of borrowed)"


@dataclass(frozen=True)
class CollateralAtRisk:
    """Borrowers' collateral in one market, in raw collateral-token units."""

    total: int  # collateral of every borrower
    at_risk: int  # collateral of positions a price shock makes liquidatable


def iter_borrow_positions(market: Market) -> Iterator[list[BorrowPosition]]:
    """Yield pages of a market's borrow positions, largest debt first."""
    context = f"borrow positions of market {market.market_id} on {market.chain.name}"
    path = f"/v0/blue/markets/{selector(market.chain, market.market_id)}/borrow-positions"
    for rows in iter_pages(path, context):
        yield [
            BorrowPosition(
                borrow_assets=require_int(row, "borrow_assets", context),
                collateral_assets=require_int(row, "collateral_assets", context),
            )
            for row in rows
        ]


def read_oracle_prices(chain: Chain, oracles: Iterable[str]) -> dict[str, int | Exception]:
    """Read ``price()`` of each oracle: collateral quoted in loan token, scaled by 1e36.

    All oracles go in one batch. If it fails, each is read on its own so that one
    reverting oracle does not hide the others.

    Returns:
        Oracle address to its price, or to the error that prevented reading it.
    """
    addresses = sorted(set(oracles))
    if not addresses:
        return {}
    client = ChainManager.get_client(chain)
    functions = {address: client.get_contract(address, ABI_ORACLE).functions.price() for address in addresses}
    try:
        with client.batch_requests() as batch:
            for function in functions.values():
                batch.add(function)
            responses = client.execute_batch(batch)
        return {address: int(price) for address, price in zip(addresses, responses, strict=True)}
    except Exception as e:  # noqa: BLE001 - each oracle is retried on its own below
        logger.warning("Batched oracle read failed on %s, reading oracles one by one: %s", chain.name, e)

    prices: dict[str, int | Exception] = {}
    for address, function in functions.items():
        try:
            prices[address] = int(function.call())
        except Exception as e:  # noqa: BLE001 - reported for the markets that use this oracle
            prices[address] = e
    return prices


def require_price(prices: dict[str, int | Exception], market: Market) -> int:
    """Return the market's price from ``read_oracle_prices``, or raise why it could not be read."""
    price = prices[market.oracle]
    if isinstance(price, Exception):
        raise MorphoApiError(f"oracle {market.oracle} price() failed: {type(price).__name__}: {price}") from price
    return price


def calculate_bad_debt(positions: Iterable[BorrowPosition], price: int) -> int:
    """Sum the debt that each position's collateral does not cover."""
    return sum(
        max(position.borrow_assets - position.collateral_assets * price // ORACLE_PRICE_SCALE, 0)
        for position in positions
    )


def fetch_bad_debt(market: Market, price: int) -> BadDebt:
    """Calculate a market's bad debt, reading no more positions than the alert threshold needs.

    Positions come largest first, so paging stops once the bad debt found plus all
    debt not read yet cannot exceed the threshold. The amount is then a lower bound,
    but one that cannot alert. When the threshold is crossed every page is read, so an
    alert shows the full amount. A page that fails after that does not take back the bad
    debt already found: it is returned as incomplete.

    Raises:
        MorphoApiError: If a page fails, or the positions add up to too little of the
            market's debt, before bad debt above the threshold is found or ruled out.
    """
    borrowed = fetch_market_state(market.chain, market.market_id).borrow_assets
    if borrowed == 0:
        return BadDebt(assets=0, borrow_assets=0)

    threshold = borrowed * BAD_DEBT_RATIO
    bad_debt = 0
    unread = borrowed
    try:
        for positions in iter_borrow_positions(market):
            bad_debt += calculate_bad_debt(positions, price)
            unread -= sum(position.borrow_assets for position in positions)
            if bad_debt + max(unread, 0) <= threshold:
                return BadDebt(assets=bad_debt, borrow_assets=borrowed)
    except MorphoApiError as e:
        if bad_debt <= threshold:
            raise
        logger.warning("Bad debt of market %s on %s is incomplete: %s", market.market_id, market.chain.name, e)
        return BadDebt(assets=bad_debt, borrow_assets=borrowed, is_complete=False)
    if bad_debt <= threshold:
        raise MorphoApiError(
            f"borrow positions of market {market.market_id} on {market.chain.name} "
            f"cover only {1 - unread / borrowed:.2%} of its debt"
        )
    return BadDebt(assets=bad_debt, borrow_assets=borrowed)


def load_bad_debt(chain: Chain, markets: Iterable[Market], failures: FailureLog) -> dict[str, BadDebt]:
    """Calculate bad debt for many markets on one chain, reading the markets in parallel.

    A market whose oracle or positions cannot be read is recorded on ``failures`` and
    left out of the result; it is never reported as having no bad debt.

    Returns:
        Bad debt by market ID.
    """
    pending = {market.market_id: market for market in markets if not market.is_idle}
    prices: dict[str, int | Exception] = {}
    with failures.guard(f"oracle prices on {chain.name}"):
        prices = read_oracle_prices(chain, (market.oracle for market in pending.values()))
    if not prices:
        return {}

    reads = read_parallel(lambda market: fetch_bad_debt(market, require_price(prices, market)), pending.values())
    result: dict[str, BadDebt] = {}
    for market_id, read in zip(pending, reads, strict=True):
        with failures.guard(f"bad debt of market {market_id} on {chain.name}"):
            result[market_id] = read.result()
    return result


def fetch_collateral_at_risk(market: Market, price: int, price_shock: float) -> CollateralAtRisk:
    """Sum the collateral that becomes liquidatable if the oracle price drops by ``price_shock``.

    Reads every borrow position: unlike bad debt, small positions cannot be ruled out early.

    Raises:
        MorphoApiError: If the positions add up to clearly less than the market's debt.
    """
    shocked_price = int(price * (1 - price_shock))
    total = at_risk = read = 0
    for positions in iter_borrow_positions(market):
        for position in positions:
            total += position.collateral_assets
            read += position.borrow_assets
            max_borrow = position.collateral_assets * shocked_price // ORACLE_PRICE_SCALE * market.lltv // WAD
            if position.borrow_assets > max_borrow:
                at_risk += position.collateral_assets
    borrowed = fetch_market_state(market.chain, market.market_id).borrow_assets
    if read < borrowed * (1 - BAD_DEBT_RATIO):
        raise MorphoApiError(
            f"borrow positions of market {market.market_id} on {market.chain.name} "
            f"cover only {read / borrowed:.2%} of its debt"
        )
    return CollateralAtRisk(total=total, at_risk=at_risk)
