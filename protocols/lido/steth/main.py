"""Monitor the discount on stETH sales and the cost of a 1,000 stETH exit."""

import os
from decimal import Decimal

from protocols.lido.steth.quotes import CROSS_CHECK_SIZE, CURVE, EXIT_SIZE, UNISWAP, WEI_PER_ETH, Quotes, read_quotes
from utils.alert import Alert, AlertSeverity, send_alert
from utils.alert_reminder import mark_alert_sent, remind_if_due
from utils.cache import cache_filename, get_last_value_for_key_from_file, write_last_value_to_file
from utils.chains import Chain
from utils.file_lock import file_lock
from utils.logger import get_logger
from utils.web3_wrapper import ChainManager

logger = get_logger("lido.steth")
PROTOCOL = "lido"
STATE_KEY = "lido_steth_exit_status"
MARKET_DISCOUNT_BPS = 10
DEFAULT_EXIT_LOSS_BUDGET_BPS = 50
EXIT_RECOVERY_MARGIN_BPS = 5
BASIS_POINTS = 10_000


def _discount_bps(size: int, output_wei: int) -> Decimal:
    """Return the signed discount to 1 ETH per stETH, including pool fees."""
    input_wei = size * WEI_PER_ETH
    return Decimal((input_wei - output_wei) * BASIS_POINTS) / input_wei


def _quote_lines(quotes: Quotes) -> list[str]:
    """Format quote amounts and signed discounts for the alert and hourly log."""
    lines = []
    for (venue, size), output in quotes.items():
        line = f"{venue} · {size:,} stETH"
        if output is None:
            lines.append(f"{line} → quote unavailable")
        else:
            discount = _discount_bps(size, output)
            unit = "WETH" if venue == UNISWAP else "ETH"
            lines.append(f"{line} → {Decimal(output) / WEI_PER_ETH:,.5f} {unit} ({discount:+.2f} bp discount)")
    return lines


def update_alert_state(quotes: Quotes, block_number: int, budget_bps: int) -> None:
    """Send at most one alert on a state change and persist confirmed delivery.

    An exit loss that stays over budget repeats every 24 hours.
    """
    lines = _quote_lines(quotes)
    logger.info("stETH sell quotes at block %d\n%s", block_number, "\n".join(lines))
    exit_quotes = {venue: out for (venue, size), out in quotes.items() if size == EXIT_SIZE and out is not None}
    if not exit_quotes:
        raise RuntimeError(f"No {EXIT_SIZE:,} stETH exit quote available at block {block_number}")

    best_venue = max(exit_quotes, key=exit_quotes.__getitem__)
    exit_discount = _discount_bps(EXIT_SIZE, exit_quotes[best_venue])
    recovery_bps = budget_bps - min(EXIT_RECOVERY_MARGIN_BPS, Decimal(budget_bps) / 10)
    previous = str(get_last_value_for_key_from_file(cache_filename, STATE_KEY) or "normal")
    active = set(previous.split("+")) & {"discount", "exit"}

    discounts = [
        _discount_bps(CROSS_CHECK_SIZE, out)
        for venue in (CURVE, UNISWAP)
        if (out := quotes[venue, CROSS_CHECK_SIZE]) is not None
    ]
    discount_below_threshold = any(discount < MARKET_DISCOUNT_BPS for discount in discounts)
    discount_confirmed = len(discounts) == 2 and not discount_below_threshold
    if discount_below_threshold:
        active.discard("discount")

    notification: tuple[AlertSeverity, str] | None = None
    breach_continues = False
    if "exit" in active:
        # A single acceptable exit proves recovery even if the other quote is missing.
        if exit_discount <= recovery_bps:
            active.remove("exit")
            notification = (AlertSeverity.LOW, "stETH exit loss back within budget")
        else:
            breach_continues = True
            notification = (AlertSeverity.HIGH, "stETH exit loss budget breached")
    elif len(exit_quotes) == 2 and exit_discount > budget_bps:
        active.add("exit")
        notification = (AlertSeverity.HIGH, "stETH exit loss budget breached")
    elif discount_confirmed and "discount" not in active:
        notification = (AlertSeverity.LOW, "stETH market discount confirmed on Curve and Uniswap")

    if notification is not None:
        severity, heading = notification
        best = f"Best {EXIT_SIZE:,} stETH exit · {best_venue} · {exit_discount:+.2f} bp vs {budget_bps} bp budget"
        block = f"[Ethereum block {block_number}](https://etherscan.io/block/{block_number})"
        message = "\n".join([heading, best, block, "", *lines, "", "Quotes include pool fees and exclude gas."])
        alert = Alert(severity, message, PROTOCOL)
        if breach_continues:
            delivered = remind_if_due(STATE_KEY, alert)
        elif delivered := send_alert(alert):
            mark_alert_sent(STATE_KEY)
        else:
            return
        if delivered and discount_confirmed:
            active.add("discount")

    status = "+".join(sorted(active)) or "normal"
    if status != previous:
        write_last_value_to_file(cache_filename, STATE_KEY, status)


def main() -> None:
    """Read same-block quotes and evaluate the configured exit loss budget."""
    budget_bps = int(os.getenv("LIDO_EXIT_LOSS_BUDGET_BPS", str(DEFAULT_EXIT_LOSS_BUDGET_BPS)))
    if not 0 < budget_bps < BASIS_POINTS:
        raise ValueError("LIDO_EXIT_LOSS_BUDGET_BPS must be between 1 and 9999")

    with file_lock(STATE_KEY):
        client = ChainManager.get_client(Chain.MAINNET)
        block_number = int(client.eth.block_number)
        update_alert_state(read_quotes(client, block_number), block_number, budget_bps)


if __name__ == "__main__":
    from utils.runner import run_with_alert

    run_with_alert(main, PROTOCOL)
