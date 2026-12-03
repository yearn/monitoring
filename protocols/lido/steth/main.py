"""Monitor the discount on stETH sales and the cost of a 1,000 stETH exit."""

import os
from decimal import Decimal

from protocols.lido.steth.quotes import CROSS_CHECK_SIZE, CURVE, EXIT_SIZE, UNISWAP, WEI_PER_ETH, Quotes, read_quotes
from utils.alert import Alert, AlertSeverity, send_alert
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
    """Send at most one alert on a state change and persist confirmed delivery."""
    lines = _quote_lines(quotes)
    logger.info("stETH sell quotes at block %d\n%s", block_number, "\n".join(lines))
    exit_quotes = {venue: out for (venue, size), out in quotes.items() if size == EXIT_SIZE and out is not None}
    if not exit_quotes:
        raise RuntimeError(f"No {EXIT_SIZE:,} stETH exit quote available at block {block_number}")

    best_venue = max(exit_quotes, key=exit_quotes.__getitem__)
    exit_discount = _discount_bps(EXIT_SIZE, exit_quotes[best_venue])
    previous = get_last_value_for_key_from_file(cache_filename, STATE_KEY)
    cross_check = [quotes[venue, CROSS_CHECK_SIZE] for venue in (CURVE, UNISWAP)]
    discount_confirmed = all(
        out is not None and _discount_bps(CROSS_CHECK_SIZE, out) >= MARKET_DISCOUNT_BPS for out in cross_check
    )
    if exit_discount > budget_bps:
        status = "exit"
        severity = AlertSeverity.HIGH
        heading = "stETH exit loss budget breached"
    elif previous == "exit":
        status = "discount" if discount_confirmed else "normal"
        severity = AlertSeverity.LOW
        heading = "stETH exit loss back within budget"
    elif discount_confirmed:
        status = "discount"
        severity = AlertSeverity.LOW
        heading = "stETH market discount confirmed on Curve and Uniswap"
    else:
        if previous == "discount" and all(out is not None for out in cross_check):
            write_last_value_to_file(cache_filename, STATE_KEY, "normal")
        return

    if status == previous:
        return
    best = f"Best {EXIT_SIZE:,} stETH exit · {best_venue} · {exit_discount:+.2f} bp vs {budget_bps} bp budget"
    block = f"[Ethereum block {block_number}](https://etherscan.io/block/{block_number})"
    message = "\n".join([heading, best, block, "", *lines, "", "Quotes include pool fees and exclude gas."])
    if send_alert(Alert(severity, message, PROTOCOL)):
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
