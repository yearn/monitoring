#!/usr/bin/env python3
"""Alert when a Yearn keeper bot is low on gas or is no longer an authorized keeper.

The bots and their chains are listed in ``keeper_bots.py``. Each run makes one RPC
batch per chain (``keepers(bot)`` and the native balance) and one DeFiLlama request.

An authorization alert usually means the bot was replaced and ``keeper_bots.py`` needs
the new address. The large-flow monitor reads the same list.
"""

import argparse
from dataclasses import dataclass
from decimal import Decimal

from dotenv import load_dotenv

from protocols.yearn.keeper_bots import KEEPER_BOTS, TKS_RELAYER_MULTICALL
from utils.alert import Alert, AlertSeverity, send_alert
from utils.alert_reminder import mark_alert_sent, remind_if_due
from utils.cache import cache_filename, get_last_value_for_key_from_file, write_last_value_to_file
from utils.chains import Chain
from utils.defillama import fetch_prices
from utils.formatting import address_link
from utils.logger import get_logger
from utils.telegram import YEARN_MAINTENANCE_CHANNEL, resolve_channel
from utils.web3_wrapper import ChainManager

load_dotenv()

logger = get_logger("yearn.check_keeper_gas")

PROTOCOL = "yearn"
# Alert-history key: internal-only, so these alerts stay off the public Yearn page.
ALERT_PROTOCOL = "yearn-internal"

# ETH is the gas token on every monitored chain.
ETH_PRICE_KEY = "coingecko:ethereum"
WEI_PER_ETH = Decimal(10**18)
MIN_BALANCE_USD_MAINNET = Decimal("10")
MIN_BALANCE_USD_L2 = Decimal("2")

KEEPERS_ABI = [
    {
        "inputs": [{"internalType": "address", "name": "", "type": "address"}],
        "name": "keepers",
        "outputs": [{"internalType": "bool", "name": "", "type": "bool"}],
        "stateMutability": "view",
        "type": "function",
    }
]


class KeeperGasCheckError(Exception):
    """Some of the keeper bots could not be checked."""


@dataclass(frozen=True)
class BotState:
    """One keeper bot on one chain."""

    chain: Chain
    address: str
    authorized: bool
    balance_wei: int


def bots_on(chain: Chain) -> list[str]:
    """Return the keeper bots that should be authorized on ``chain``."""
    return [address for address, chains in KEEPER_BOTS.items() if chain in chains]


def monitored_chains() -> list[Chain]:
    """Return every chain that has a keeper bot, in ``Chain`` order."""
    return [chain for chain in Chain if bots_on(chain)]


def read_bots(chain: Chain) -> list[BotState]:
    """Read authorization and native balance of every bot on ``chain`` in one batch.

    Args:
        chain: Chain to read.

    Returns:
        One state per bot.

    Raises:
        KeeperGasCheckError: The node answered with a different number of results.
    """
    client = ChainManager.get_client(chain)
    multicall = client.get_contract(TKS_RELAYER_MULTICALL, KEEPERS_ABI)
    addresses = bots_on(chain)
    with client.batch_requests() as batch:
        for address in addresses:
            batch.add(multicall.functions.keepers(address))
            batch.add(client.eth.get_balance(address))
        results = client.execute_batch(batch)
    if len(results) != 2 * len(addresses):
        raise KeeperGasCheckError(f"expected {2 * len(addresses)} batch results, got {len(results)}")
    return [
        BotState(chain, address, bool(authorized), int(balance))
        for address, authorized, balance in zip(addresses, results[0::2], results[1::2])
    ]


def min_balance_usd(chain: Chain) -> Decimal:
    """Return the USD value of ETH a bot must hold on ``chain``."""
    return MIN_BALANCE_USD_MAINNET if chain == Chain.MAINNET else MIN_BALANCE_USD_L2


def unauthorized_message(bot: BotState) -> str | None:
    """Return the alert text when the bot is not a keeper, else None."""
    if bot.authorized:
        return None
    return (
        f"*Yearn keeper bot is not authorized* on {bot.chain.network_name}\n"
        f"Bot: {address_link(bot.address, bot.chain)}\n"
        f"Contract: {address_link(TKS_RELAYER_MULTICALL, bot.chain)}\n"
        "If the bot was replaced, update protocols/yearn/keeper\\_bots.py."
    )


def low_gas_message(bot: BotState, eth_price: Decimal) -> str | None:
    """Return the alert text when an authorized bot is below its minimum balance, else None."""
    balance = Decimal(bot.balance_wei) / WEI_PER_ETH
    balance_usd = balance * eth_price
    minimum = min_balance_usd(bot.chain)
    logger.info("%s bot %s holds %.6f ETH ($%.2f)", bot.chain.network_name, bot.address, balance, balance_usd)
    if not bot.authorized or balance_usd >= minimum:
        return None
    return (
        f"*Yearn keeper bot is low on gas* on {bot.chain.network_name}\n"
        f"Bot: {address_link(bot.address, bot.chain)}\n"
        f"Balance: {balance:.6f} ETH (${balance_usd:.2f}, minimum ${minimum})"
    )


def update_alert(key: str, message: str | None, dry_run: bool) -> None:
    """Alert once when an issue starts, repeat daily while it lasts, and reset when it ends.

    Args:
        key: Cache key of this issue.
        message: Alert text while the issue is present, None when it is not.
        dry_run: Log the alert instead of sending it, and leave the stored state alone.
    """
    if dry_run:
        if message:
            logger.warning("Dry run would alert: %s", message)
        return
    active = int(get_last_value_for_key_from_file(cache_filename, key)) == 1
    if message is None:
        if active:
            write_last_value_to_file(cache_filename, key, 0)
        return
    alert = Alert(
        AlertSeverity.HIGH,
        message,
        ALERT_PROTOCOL,
        channel=resolve_channel(YEARN_MAINTENANCE_CHANNEL, PROTOCOL),
        dispatch=False,
    )
    if active:
        remind_if_due(key, alert)
    elif send_alert(alert):
        mark_alert_sent(key)
        write_last_value_to_file(cache_filename, key, 1)


def check_chain(chain: Chain, eth_price: Decimal | None, dry_run: bool) -> None:
    """Check every keeper bot on one chain. Gas is skipped when the ETH price is unknown."""
    for bot in read_bots(chain):
        key = f"yearn_keeper_bot_{chain.chain_id}_{bot.address.lower()}"
        update_alert(f"{key}_unauthorized", unauthorized_message(bot), dry_run)
        if eth_price is not None:
            update_alert(f"{key}_low_gas", low_gas_message(bot, eth_price), dry_run)


def fetch_eth_price() -> Decimal:
    """Return the ETH price in USD.

    Raises:
        KeeperGasCheckError: DeFiLlama returned no usable price.
    """
    price = fetch_prices([ETH_PRICE_KEY]).get(ETH_PRICE_KEY)
    if price is None or price <= 0:
        raise KeeperGasCheckError("DeFiLlama returned no ETH price")
    return price


def main() -> None:
    """Check every keeper bot. A failed read does not stop the other chains from being checked."""
    parser = argparse.ArgumentParser(description="Check gas and authorization of the Yearn keeper bots")
    parser.add_argument("--dry-run", action="store_true", help="Log alerts without sending them or storing state")
    args = parser.parse_args()

    failures: list[str] = []
    eth_price: Decimal | None = None
    try:
        eth_price = fetch_eth_price()
    except Exception as exc:  # noqa: BLE001 - authorization does not need the price
        logger.exception("Failed to fetch the ETH price")
        failures.append(f"ETH price: {exc}")
    for chain in monitored_chains():
        try:
            check_chain(chain, eth_price, args.dry_run)
        except Exception as exc:  # noqa: BLE001 - one broken chain must not hide the others
            logger.exception("Failed to check keeper bots on %s", chain.network_name)
            failures.append(f"{chain.network_name}: {exc}")
    if failures:
        raise KeeperGasCheckError("; ".join(failures))


if __name__ == "__main__":
    from utils.runner import run_with_alert

    run_with_alert(main, PROTOCOL, alert_protocol=ALERT_PROTOCOL)
