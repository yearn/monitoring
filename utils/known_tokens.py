"""Metadata for the tokens our monitors see most, kept in ``known_tokens.json``.

USDC, USDT, WETH and a few others appear in almost every alert. Their symbol
and decimals never change, so reading them from a table spares the RPC calls
and keeps a lookup failure from ever costing an alert its units. Every entry
was read from the chain when it was added; refresh it the same way.
"""

import json
from functools import cache
from pathlib import Path

_TABLE_PATH = Path(__file__).with_name("known_tokens.json")


@cache
def _table() -> dict[tuple[int, str], dict]:
    """``{(chain_id, address_lower): entry}`` loaded once from the JSON file."""
    raw: dict[str, dict[str, dict]] = json.loads(_TABLE_PATH.read_text())
    return {
        (int(chain_id), address.lower()): entry for chain_id, tokens in raw.items() for address, entry in tokens.items()
    }


def known_token(chain_id: int, address: str) -> dict | None:
    """Return ``{"symbol", "decimals", "name"}`` for a listed token, else None.

    Args:
        chain_id: Chain the token lives on.
        address: Token address, any case.

    Returns:
        The table entry, or None when the token is not listed.
    """
    if not address:
        return None
    return _table().get((chain_id, address.lower()))
