"""Addresses and batched on-chain reads for the f(x) Protocol monitor."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from utils.chainlink import read_feeds
from utils.formatting import normalize_token_amount
from utils.logger import get_logger
from utils.web3_wrapper import Web3Client

PROTOCOL = "fx"
logger = get_logger(PROTOCOL)

WAD = 10**18
WAD_DECIMALS = 18
USDC_DECIMALS = 6

FXUSD = "0x085780639CC2cACd35E474e71f4d000e2405d8f6"
FXSAVE = "0x7743e50F534a7f9F1791DdE7dCD89F7783Eefc39"
STABILITY_POOL = "0x65C9A641afCEB9C0E6034e558A319488FA0FA3be"
CURVE_USDC_FXUSD = "0x5018BE882DccE5E3F2f3B0913AE2096B9b3fB61f"
POOL_MANAGER = "0x250893CA4Ba5d05626C785e8da758026928FCD24"
SHORT_POOL_MANAGER = "0xaCDc0AB51178d0Ae8F70c1EAd7d3cF5421FDd66D"

ETH_USD_FEED = "0x5f4eC3Df9cbd43714FE2740f5E3616155c5b8419"
BTC_USD_FEED = "0xF4030086522a5bEEa4988F8cA5B36dbC97BeE88c"
WBTC_BTC_FEED = "0xfdFD9C85aD200c506Cf9e21F1FD8dd01932FBB23"

FEED_NAMES = {ETH_USD_FEED: "ETH/USD", BTC_USD_FEED: "BTC/USD", WBTC_BTC_FEED: "WBTC/BTC"}

# Chainlink heartbeat of each feed, in seconds. A round older than its heartbeat plus
# the buffer is stale: the feed has stopped, and its price may hide a shortfall.
FEED_HEARTBEATS = {ETH_USD_FEED: 3600, BTC_USD_FEED: 3600, WBTC_BTC_FEED: 24 * 3600}
FEED_STALENESS_BUFFER = 600


@dataclass(frozen=True)
class Pool:
    """An f(x) V2 position pool and the price oracle it is expected to read."""

    name: str
    address: str
    expected_oracle: str


WSTETH_POOL = Pool("xstETH", "0x6Ecfa38FeE8a5277B91eFdA204c235814F0122E8", "0x0C5C61025f047cB7e3e85852dC8eAFd7b9a4Abfb")
WBTC_POOL = Pool("xWBTC", "0xAB709e26Fa6B0A30c119D8c55B887DeD24952473", "0xb3c90e64EB6f456A5F5C17Aa99b6aecA6f4a6390")
POOLS = (
    WSTETH_POOL,
    WBTC_POOL,
    Pool("stETH short", "0x25707b9e6690B52C60aE6744d711cf9C1dFC1876", "0x222786833b5fd5eE21532d8b576391bAbeFdAAd1"),
    Pool("WBTC short", "0xA0cC8162c523998856D59065fAa254F87D20A5b0", "0x5d2c6215555B36889ef235c6d5cCDE22E9964e6a"),
)


@dataclass(frozen=True)
class Pause:
    """A pause flag and what it blocks while set."""

    name: str
    address: str
    function: str
    blocks: str
    stops_liquidations: bool = False


# A pool's borrow flag is only checked when a position's debt grows, and its redeem flag
# only when fxUSD is redeemed, which ShortPoolManager does not support. Every user action
# and liquidation goes through the manager.
PAUSES = (
    *(
        pause
        for pool in POOLS
        for pause in (
            Pause(f"{pool.name} borrowing", pool.address, "isBorrowPaused", "opening positions and borrowing more"),
            Pause(
                f"{pool.name} redemptions",
                pool.address,
                "isRedeemPaused",
                "fxUSD redemptions from this pool"
                if pool in (WSTETH_POOL, WBTC_POOL)
                else "nothing, as ShortPoolManager does not use this flag",
            ),
        )
    ),
    Pause("PoolManager", POOL_MANAGER, "paused", "all xstETH and xWBTC actions, including liquidations", True),
    Pause("ShortPoolManager", SHORT_POOL_MANAGER, "paused", "all short pool actions, including liquidations", True),
)

# Chainlink feeds whose product is the USD price of each long pool's collateral.
# stETH is priced as ETH, as f(x) anchors it.
COLLATERAL_FEEDS = {
    WSTETH_POOL.address: (ETH_USD_FEED,),
    WBTC_POOL.address: (BTC_USD_FEED, WBTC_BTC_FEED),
}


@dataclass(frozen=True)
class LongPool:
    """Collateral and debt of one long pool, priced from Chainlink."""

    pool: Pool
    collateral: Decimal  # stETH or WBTC units, the denomination of the pool's oracle
    price_usd: Decimal
    debt: Decimal  # fxUSD
    unusable_feeds: tuple[str, ...] = ()  # feeds behind price_usd that are stale, not positive or unreadable

    @property
    def collateral_ratio(self) -> Decimal | None:
        """Collateral value over debt, or None when the pool has no debt."""
        return self.collateral * self.price_usd / self.debt if self.debt > 0 else None


@dataclass(frozen=True)
class FxState:
    """f(x) values read at one block."""

    oracles: dict[str, str]  # pool address -> current oracle
    paused: tuple[Pause, ...]  # active pauses
    long_pools: tuple[LongPool, ...]
    fxusd_supply: Decimal
    legacy_supply: Decimal
    fxsave_rate: int  # fxSP per 1e18 fxSAVE
    pool_fxusd_share: Decimal
    curve_ema: Decimal
    curve_usdc: Decimal


def view(name: str, outputs: list[str], inputs: list[str] | None = None) -> dict:
    """Build a minimal read-only ABI entry."""
    return {
        "name": name,
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "", "type": kind} for kind in inputs or []],
        "outputs": [{"name": "", "type": kind} for kind in outputs],
    }


_ABI = [
    view("priceOracle", ["address"]),
    view("isBorrowPaused", ["bool"]),
    view("isRedeemPaused", ["bool"]),
    view("paused", ["bool"]),
    # (collateral capacity, collateral balance, raw collateral, debt capacity, debt balance)
    view("getPoolInfo", ["uint256"] * 5, ["address"]),
    view("totalSupply", ["uint256"]),
    view("legacyTotalSupply", ["uint256"]),
    view("convertToAssets", ["uint256"], ["uint256"]),
    view("nav", ["uint256"]),
    view("previewRedeem", ["uint256", "uint256"], ["uint256"]),
    view("price_oracle", ["uint256"], ["uint256"]),
    view("balances", ["uint256"], ["uint256"]),
]


def _collateral_prices(client: Web3Client, block_number: int) -> dict[str, tuple[Decimal, tuple[str, ...]]]:
    """Return the USD price of each long pool's collateral from Chainlink.

    The pools' own oracles are deliberately not used: replacing one is the attack
    the collateral ratio has to survive.

    Args:
        client: Ethereum RPC client.
        block_number: Block the feeds are read at.

    Returns:
        Pool address mapped to its collateral price and the feeds behind that price
        that cannot be used: the answer is not positive, or the last round is older
        than the heartbeat plus the buffer at that block.
    """
    feeds = read_feeds(client, list(FEED_HEARTBEATS), block_identifier=block_number)
    block_timestamp = int(client.eth.get_block(block_number)["timestamp"])
    unusable = {
        feed
        for feed, reading in feeds.items()
        if reading.round_data.answer <= 0
        or block_timestamp - reading.round_data.updated_at > FEED_HEARTBEATS[feed] + FEED_STALENESS_BUFFER
    }
    for feed in sorted(unusable):
        logger.warning("Chainlink %s %s is unusable at block %s", FEED_NAMES[feed], feed, block_number)

    prices: dict[str, tuple[Decimal, tuple[str, ...]]] = {}
    for pool_address, pool_feeds in COLLATERAL_FEEDS.items():
        price = Decimal(1)
        for feed in pool_feeds:
            price *= feeds[feed].price
        prices[pool_address] = (price, tuple(feed for feed in pool_feeds if feed in unusable))
    return prices


def load_state(client: Web3Client, block_number: int) -> FxState:
    """Read everything except fxSAVE's NAV at ``block_number``.

    Args:
        client: Ethereum RPC client.
        block_number: Block every call is pinned to.
    """
    calls: list[tuple[str, Any]] = []

    def add(key: str, address: str, function: str, *args: Any) -> None:
        contract = client.get_contract(address, _ABI)
        calls.append((key, contract.functions[function](*args).call))

    for pool in POOLS:
        add(f"oracle:{pool.name}", pool.address, "priceOracle")
    for pause in PAUSES:
        add(f"pause:{pause.name}", pause.address, pause.function)
    for pool in (WSTETH_POOL, WBTC_POOL):
        add(f"info:{pool.name}", POOL_MANAGER, "getPoolInfo", pool.address)
    add("supply", FXUSD, "totalSupply")
    add("legacy", FXUSD, "legacyTotalSupply")
    add("rate", FXSAVE, "convertToAssets", WAD)
    add("mix", STABILITY_POOL, "previewRedeem", WAD)
    add("ema", CURVE_USDC_FXUSD, "price_oracle", 0)
    add("curve_usdc", CURVE_USDC_FXUSD, "balances", 0)

    with client.batch_requests() as batch:
        for _, call in calls:
            batch.add(call(block_identifier=block_number))
        responses = client.execute_batch(batch)
    if len(responses) != len(calls):
        raise ValueError(f"f(x) batch expected {len(calls)} responses, got {len(responses)}")
    values = dict(zip((key for key, _ in calls), responses, strict=True))

    try:
        prices = _collateral_prices(client, block_number)
    except Exception:  # noqa: BLE001 - a feed that reverts must not stop the checks that need no price
        logger.exception("Could not read Chainlink collateral prices at block %s", block_number)
        prices = {pool_address: (Decimal(0), feeds) for pool_address, feeds in COLLATERAL_FEEDS.items()}
    long_pools = []
    for pool in (WSTETH_POOL, WBTC_POOL):
        info = values[f"info:{pool.name}"]
        price_usd, unusable_feeds = prices[pool.address]
        long_pools.append(
            LongPool(
                pool,
                normalize_token_amount(info[2], WAD_DECIMALS),
                price_usd,
                normalize_token_amount(info[4], WAD_DECIMALS),
                unusable_feeds,
            )
        )

    fxusd_out, usdc_out = values["mix"]
    fxusd_leg, usdc_leg = (
        normalize_token_amount(fxusd_out, WAD_DECIMALS),
        normalize_token_amount(usdc_out, USDC_DECIMALS),
    )
    if fxusd_leg + usdc_leg <= 0:
        raise ValueError("Stability Pool previewRedeem returned no assets")

    return FxState(
        oracles={pool.address: values[f"oracle:{pool.name}"] for pool in POOLS},
        paused=tuple(pause for pause in PAUSES if values[f"pause:{pause.name}"]),
        long_pools=tuple(long_pools),
        fxusd_supply=normalize_token_amount(values["supply"], WAD_DECIMALS),
        legacy_supply=normalize_token_amount(values["legacy"], WAD_DECIMALS),
        fxsave_rate=int(values["rate"]),
        pool_fxusd_share=fxusd_leg / (fxusd_leg + usdc_leg),
        curve_ema=normalize_token_amount(values["ema"], WAD_DECIMALS),
        curve_usdc=normalize_token_amount(values["curve_usdc"], USDC_DECIMALS),
    )


def load_nav(client: Web3Client, block_number: int) -> Decimal:
    """Read fxSAVE's USD NAV.

    Read apart from :func:`load_state` because it reverts when Chainlink USDC/USD is
    stale, which must not stop the other checks.
    """
    contract = client.get_contract(FXSAVE, _ABI)
    return normalize_token_amount(
        client.execute(contract.functions.nav().call, block_identifier=block_number), WAD_DECIMALS
    )
