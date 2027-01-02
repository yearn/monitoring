"""Daily InfiniFi issuer-price check.

The hourly escrow monitor and this one share ``protocols.infinifi.escrow``.
This entrypoint exists so the daily profile can run the price comparison on
its own cache file. It also reports escrow tokens the comparison leaves out.
"""

from protocols.infinifi import escrow_holdings
from protocols.infinifi.escrow import main_prices


def main() -> None:
    """Compare escrow books with issuer prices, then look for uncounted tokens."""
    main_prices()
    escrow_holdings.main()


if __name__ == "__main__":
    from utils.runner import run_with_alert

    run_with_alert(main, "infinifi")
