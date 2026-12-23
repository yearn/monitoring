"""Daily InfiniFi issuer-price check.

The hourly escrow monitor and this one share ``protocols.infinifi.escrow``.
This entrypoint exists so the daily profile can run the price comparison on
its own cache file.
"""

from protocols.infinifi.escrow import main_prices

if __name__ == "__main__":
    from utils.runner import run_with_alert

    run_with_alert(main_prices, "infinifi")
