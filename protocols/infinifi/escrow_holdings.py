"""Find tokens a priced escrow holds that the issuer-price check does not count.

The team moves escrow assets between venues, so an escrow can receive a token that
``ISSUER_CHECKS`` does not list. The issuer value then leaves it out, and the book
looks overstated. This daily check names such a token on the errors channel.
"""

from itertools import batched

from eth_utils import to_checksum_address

from protocols.infinifi.common import EXPLORER, token_amount, view
from protocols.infinifi.escrow import ISSUER_CHECKS, IssuerCheck
from utils.cache import cache_filename, get_last_value_for_key_from_file, write_last_value_to_file
from utils.chains import Chain
from utils.logger import get_logger
from utils.multicall import try_aggregate
from utils.telegram import send_error_message
from utils.web3_wrapper import ChainManager, Web3Client

PROTOCOL = "infinifi"
logger = get_logger(f"{PROTOCOL}.escrow_holdings")

CURSOR_KEY = f"{PROTOCOL}_escrow_holdings_block"
# Every token received up to this block was reviewed by hand on 2 January 2027.
REVIEWED_BLOCK = 26_763_597
LOG_RANGE_BLOCKS = 10_000
# Swaps leave rounding dust behind. Smaller balances are not worth counting.
DUST_DIVISOR = 100
# Telegram cuts a message at 4,096 characters. A line is at most about 240, so this always fits.
TOKENS_PER_MESSAGE = 15

TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
_TOKEN_ABI = [view("balanceOf", ["uint256"], ["address"]), view("decimals", ["uint8"])]
_ESCROW_ABI = [view("assetToken", ["address"])]


def received_tokens(client: Web3Client, escrows: list[str], first: int, last: int) -> set[tuple[str, str]]:
    """Return the ``(escrow, token)`` pairs with an incoming transfer in a block range.

    Args:
        client: Ethereum RPC client.
        escrows: Checksummed escrow addresses.
        first: First block to read.
        last: Last block to read.

    Returns:
        Checksummed pairs. NFT transfers are included, as they share the event signature.
    """
    recipients = ["0x" + escrow[2:].lower().rjust(64, "0") for escrow in escrows]
    pairs: set[tuple[str, str]] = set()
    for start in range(first, last + 1, LOG_RANGE_BLOCKS):
        logs = client.eth.get_logs(
            {
                "fromBlock": start,
                "toBlock": min(start + LOG_RANGE_BLOCKS - 1, last),
                "topics": [TRANSFER_TOPIC, None, recipients],
            }
        )
        pairs |= {
            (to_checksum_address(bytes(log["topics"][2])[-20:]), to_checksum_address(log["address"])) for log in logs
        }
    return pairs


def counted_tokens(client: Web3Client, check: IssuerCheck, block_number: int) -> set[str]:
    """Return the checksummed tokens the issuer value of ``check`` includes."""
    escrow = client.get_contract(to_checksum_address(check.escrow), _ESCROW_ABI).functions
    asset = escrow.assetToken().call(block_identifier=block_number)
    return {to_checksum_address(token) for token in (asset, check.token, *check.position_managers)}


def uncounted_lines(client: Web3Client, pairs: list[tuple[str, str]], names: dict[str, str], block: int) -> list[str]:
    """Describe the uncounted tokens that are still held.

    Args:
        client: Ethereum RPC client.
        pairs: ``(escrow, token)`` pairs the issuer value leaves out.
        names: Issuer check name by checksummed escrow.
        block: Block to read balances at.

    Returns:
        One plain-text line per token held above dust. A token without ``decimals()``,
        such as an NFT, is shown as a unit count.
    """
    calls = []
    for escrow, token in pairs:
        contract = client.get_contract(token, _TOKEN_ABI)
        calls += [(token, contract.encode_abi("balanceOf", args=[escrow])), (token, contract.encode_abi("decimals"))]
    results = try_aggregate(client, calls, block)
    lines = []
    for (escrow, token), balance, scale in zip(pairs, results[::2], results[1::2], strict=True):
        raw = int.from_bytes(balance[:32]) if balance else 0
        decimals = int.from_bytes(scale[:32]) if scale else 0
        # Any contract can emit a Transfer, so an absurd scale is read as a unit count.
        decimals = decimals if decimals <= 36 else 0
        if raw * DUST_DIVISOR < 10**decimals:
            continue
        lines.append(f"- {names[escrow]}: {token_amount(raw, decimals):,.2f} of {token} {EXPLORER}/token/{token}")
    return lines


def check_holdings(client: Web3Client, block_number: int) -> None:
    """Report tokens the priced escrows received and still hold but the check does not count.

    The cursor stays put while anything is reported, so the report repeats daily
    until the token is counted or leaves the escrow.

    Args:
        client: Ethereum RPC client.
        block_number: Finalized block to read up to.
    """
    cursor = max(int(get_last_value_for_key_from_file(cache_filename, CURSOR_KEY)), REVIEWED_BLOCK)
    if block_number <= cursor:
        return
    checks: dict[str, IssuerCheck] = {to_checksum_address(check.escrow): check for check in ISSUER_CHECKS}
    received = received_tokens(client, list(checks), cursor + 1, block_number)
    counted = {
        escrow: counted_tokens(client, checks[escrow], block_number) for escrow in {escrow for escrow, _ in received}
    }
    pairs = sorted((escrow, token) for escrow, token in received if token not in counted[escrow])
    lines = uncounted_lines(client, pairs, {escrow: check.name for escrow, check in checks.items()}, block_number)
    for batch in batched(lines, TOKENS_PER_MESSAGE):
        send_error_message(
            "Infinifi escrow tokens missing from the issuer value, so the book can look overstated:\n"
            + "\n".join(batch)
            + "\nValue them in ISSUER_CHECKS in protocols/infinifi/escrow.py.",
            PROTOCOL,
        )
    if lines:
        return
    write_last_value_to_file(cache_filename, CURSOR_KEY, block_number)
    logger.info("no uncounted escrow tokens through block %s", block_number)


def main() -> None:
    """Report uncounted escrow tokens. Run daily."""
    client = ChainManager.get_client(Chain.MAINNET)
    try:
        check_holdings(client, int(client.eth.get_block("finalized")["number"]))
    except Exception as error:
        logger.error("Escrow holdings check failed: %s", error)
        send_error_message(f"Infinifi escrow holdings check failed: {error}", PROTOCOL)
