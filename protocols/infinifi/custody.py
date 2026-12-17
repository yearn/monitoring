"""State what one InfiniFi router transaction did, instead of listing its outflows.

The team Safe moves escrow position tokens through router ``externalCall`` with no
timelock, so every router transaction is worth a record. Listing only the outflows
turned a routine redemption into several pages that each had to be traced by hand:
the cash that came back in the same transaction was never shown, approvals looked
outstanding although the same transaction consumed them, and counterparties were
bare addresses.

This module reads the receipt once and reports the router's net position change:

* Net ERC-20 flows per token, split between outside counterparties and the
  router's own farm. An outside leg has to be matched by something coming back;
  a farm leg has to be matched by the escrow book.
* USD values from the stable table and the issuer feeds already in
  :data:`ISSUER_CHECKS`.
* ``totalAssets()`` before and at the transaction's block.
* The allowances still outstanding at the end of the block, so an approval the
  same transaction spent is not reported.
* A label for every address the router sent tokens to.

Severity follows the outcome rather than the size of the transaction. A
conserved move to known counterparties is LOW and silent, so each redemption
leaves a record without paging. Anything unexplained is HIGH. A counterparty or
issuer venue missing from :data:`KNOWN_COUNTERPARTIES` pages as an unknown
address until it is added, which is the safe direction to fail.
"""

from dataclasses import dataclass
from decimal import Decimal, localcontext

from eth_utils import to_checksum_address
from web3.exceptions import BadFunctionCallOutput, ContractLogicError, Web3Exception
from web3.logs import DISCARD

from protocols.infinifi import junior
from protocols.infinifi.common import (
    FARM_REGISTRY,
    MATURITY_FARM_TYPE,
    address_link,
    event,
    token_amount,
    transaction_hash,
    tx_link,
    usd,
    view,
)
from utils.alert import Alert, AlertSeverity
from utils.config import Config
from utils.logger import get_logger
from utils.telegram import channel_configured, escape_markdown
from utils.web3_wrapper import Web3Client

PROTOCOL = "infinifi"
logger = get_logger(f"{PROTOCOL}.custody")

# New custody summaries land in their own chat while the wording is verified, then
# the chat or topic id is removed and they join the protocol's own group. With
# neither set they go to that group rather than being dropped.
CUSTODY_CHANNEL = "infinifi_custody"

MAX_ALLOWANCE = 2**256 - 1

# A conserved move still rounds: the Tinlake redemption came back 0.016 DAI rich on
# $3.0M. Tolerate the larger of this share of the gross outside outflow and the floor.
CONSERVED_TOLERANCE = Decimal("0.005")
CONSERVED_FLOOR_USD = Decimal(Config.get_env_int("INFINIFI_ROUTER_CONSERVED_FLOOR_USD", 1_000))
# Redemption and subscription prices are compared with the issuer feed at the same block.
ISSUER_PRICE_TOLERANCE = Decimal("0.01")
# An approval the transaction spent leaves a wei-sized remainder. Report what is worth money.
APPROVAL_DUST_USD = Decimal(1)
# A token with no price cannot be sized in dollars, so page on anything but dust.
UNPRICED_MIN_TOKENS = Decimal(1)

# Asset tokens whose unit is one dollar, by address rather than by symbol: any
# contract can claim a stable's symbol, and these routers only ever hold these four.
STABLE_PRICES: dict[str, Decimal] = {
    to_checksum_address("0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"): Decimal(1),  # USDC
    to_checksum_address("0xdAC17F958D2ee523a2206206994597C13D831ec7"): Decimal(1),  # USDT
    to_checksum_address("0x6B175474E89094C44Da98b954EedeAC495271d0F"): Decimal(1),  # DAI
    to_checksum_address("0xdC035D45d973E3EC169d2276DDab16f1e407384F"): Decimal(1),  # USDS
}
USDC = to_checksum_address("0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48")

# Position tokens the team Safe can move through router externalCall.
ROUTER_POSITIONS: tuple[tuple[str, str, str], ...] = (
    ("GDADF", "0x7912Eaff92B2f5Bc64Cdd21C76d79FFC12eA855E", "0x1dd91a111606382b77a917633ed90feaf25e0f76"),
    ("mF-ONE", "0x88026cd3A7f9Ea4232db0Bc77dAEeeDe3e79C927", "0x238a700ed6165261cf8b2e544ba797bc11e466ba"),
    ("New Silver 2", "0x6439eb9DADC7977BC1ADC027B10Fb1749AF869A5", "0xe4c72b4de5b0f9accea880ad0b1f944f85a9daa0"),
    ("JetStream", "0x4a17ed3Fb3D8768B2A05Db6F1d1CFAE108c6Be44", "0x58ff64966a89d62ffaa1b58876dd91a8ee307740"),
    ("Pharos Alpha", "0x36Af17FB7818C1c611340cAAAe6adbB7B72a8452", "0xC3AaCb558aFB635307B66FDb405188138576fc4c"),
)

# Venues a router is expected to reach. The router's own farm is resolved from the
# FarmRegistry instead, because it differs per escrow. Each entry was read on chain:
# the tranche holds NS2DRP and pays DAI, the operator points at that tranche, and the
# LitePSM reports USDC as its gem and the pocket as its USDC holder.
KNOWN_COUNTERPARTIES: dict[str, str] = {
    to_checksum_address("0x3f06DB6334435fF4150e14aD69F6280BF8E8dA64"): "Tinlake New Silver 2 senior tranche",
    to_checksum_address("0x230f2E19D6c2Dc0c441c2150D4dD9d67B563A60C"): "Tinlake New Silver 2 operator",
    to_checksum_address("0xf6e72Db5454dd049d0788e411b06CfAF16853042"): "Sky LitePSM",
    to_checksum_address("0x37305B1cD40574E4C5Ce33f8e8306Be057fD7341"): "Sky LitePSM USDC pocket",
}

ERC20_ABI = [
    view("allowance", ["uint256"], ["address", "address"]),
    view("balanceOf", ["uint256"], ["address"]),
    view("decimals", ["uint8"]),
    view("symbol", ["string"]),
]
ESCROW_ABI = [
    view("receiver", ["address"]),
    view("totalAssets", ["uint256"]),
    view("assetToken", ["address"]),
    event(
        "TokensSent",
        [
            ("_timestamp", "uint256", True),
            ("_farm", "address", False),
            ("_receiver", "address", False),
            ("_amount", "uint256", False),
        ],
    ),
    event(
        "TokensWithdrawn",
        [
            ("_timestamp", "uint256", True),
            ("_farm", "address", False),
            ("_receiver", "address", False),
            ("_amount", "uint256", False),
        ],
    ),
    event(
        "TotalAssetsUpdated",
        [
            ("_timestamp", "uint256", True),
            ("_receiver", "address", False),
            ("_old", "uint256", False),
            ("_new", "uint256", False),
        ],
    ),
    event("CallSuccess", [("timestamp", "uint256", True), ("target", "address", False), ("data", "bytes", False)]),
    event(
        "WhitelistUpdated",
        [("timestamp", "uint256", True), ("target", "address", False), ("enabled", "bool", False)],
    ),
]
MOVEMENT_ABI = [
    event("Transfer", [("from", "address", True), ("to", "address", True), ("value", "uint256", False)]),
    event("Approval", [("owner", "address", True), ("spender", "address", True), ("value", "uint256", False)]),
]
# ERC-4626 reads. A vault share over a known stable is valued at the vault's own share
# price, which is how pALPHA and similar position tokens get a dollar figure.
_VAULT_ABI = [view("asset", ["address"]), view("convertToAssets", ["uint256"], ["uint256"])]
VAULT_SHARE_PRICE = "its vault share price"
_REGISTRY_ABI = [view("getTypeFarms", ["address[]"], ["uint256"])]
_FARM_ABI = [view("escrow", ["address"])]

# Every router event that describes a transaction. All but WhitelistUpdated share one
# summary per router per transaction, so a redemption does not page three times.
TRANSACTION_EVENTS = ("TokensSent", "TokensWithdrawn", "CallSuccess")
CASH_EVENTS = (*TRANSACTION_EVENTS, "WhitelistUpdated")


@dataclass(frozen=True)
class IssuerCheck:
    """One escrow whose book is compared with an issuer price."""

    name: str
    escrow: str
    token: str
    feed: str
    scale: int
    threshold: Decimal
    one_sided: bool


# GDADF is one-sided: only a book above the issuer price alerts. The others alert on either side.
ISSUER_CHECKS: tuple[IssuerCheck, ...] = (
    IssuerCheck(
        "GDADF",
        "0x7912Eaff92B2f5Bc64Cdd21C76d79FFC12eA855E",
        "0x1dd91a111606382b77a917633ed90feaf25e0f76",
        "0x98bd3a24d3998EF96b12d896045EaCA7955Ea963",
        10**18,
        Decimal("0.05"),
        True,
    ),
    IssuerCheck(
        "mF-ONE",
        "0x88026cd3A7f9Ea4232db0Bc77dAEeeDe3e79C927",
        "0x238a700ed6165261cf8b2e544ba797bc11e466ba",
        "0xCF4e49f5e750Af8F2f9Aa1642B68E5839D9c1C00",
        10**18,
        Decimal("0.02"),
        False,
    ),
    IssuerCheck(
        "New Silver 2",
        "0x6439eb9DADC7977BC1ADC027B10Fb1749AF869A5",
        "0xe4c72b4de5b0f9accea880ad0b1f944f85a9daa0",
        "0x83E2369A33104120746B589Cc90180ed776fFb91",
        10**27,
        Decimal("0.02"),
        False,
    ),
)


def checksum(value: str) -> str:
    """Return the checksummed form of an address."""
    return to_checksum_address(value)


def custody_channel() -> str:
    """Return the chat the custody summaries go to, falling back to the protocol group.

    ``send_telegram_message`` routes to a topic before a chat id, so either
    ``TELEGRAM_TOPIC_ID_INFINIFI_CUSTODY`` or ``TELEGRAM_CHAT_ID_INFINIFI_CUSTODY``
    selects the custody chat.
    """
    return CUSTODY_CHANNEL if channel_configured(CUSTODY_CHANNEL) else PROTOCOL


def feed_price(client: Web3Client, check: IssuerCheck, block_number: int) -> Decimal:
    """Read an issuer's price per position token at a block."""
    if check.scale == 10**27:
        abi = [view("calcSeniorTokenPrice", ["uint256"])]
        raw = int(
            client.get_contract(checksum(check.feed), abi)
            .functions.calcSeniorTokenPrice()
            .call(block_identifier=block_number)
        )
    else:
        abi = [view("getDataInBase18", ["uint256"])]
        raw = int(
            client.get_contract(checksum(check.feed), abi)
            .functions.getDataInBase18()
            .call(block_identifier=block_number)
        )
    return Decimal(raw) / Decimal(check.scale)


def issuer_check_for(token: str) -> IssuerCheck | None:
    """Return the issuer check that prices ``token``, when one exists."""
    return next((check for check in ISSUER_CHECKS if check.token.lower() == token.lower()), None)


def router_name(escrow: str) -> str:
    """Return the issuer label of a watched router, or ``Escrow`` for any other."""
    for name, address, _token in ROUTER_POSITIONS:
        if address.lower() == escrow.lower():
            return name
    return "Escrow"


def quantity(amount: Decimal) -> str:
    """Format a token amount with at most six decimals and no trailing zeros."""
    return format(round(amount, 6).normalize(), ",f")


def percent(value: Decimal) -> str:
    """Format a relative difference, without reporting a rounded zero as negative."""
    points = round(value * 100, 2)
    return f"{points if points else Decimal(0):.2f}%"


@dataclass(frozen=True)
class RouterToken:
    """Block-specific symbol, decimals, and USD unit price for a token."""

    address: str
    symbol: str
    decimals: int | None
    price: Decimal | None
    # Set when the price is not a stable or an issuer feed, so the alert can say so.
    basis: str = ""

    def label(self) -> str:
        """Return the symbol for prose, or the address link when there is no symbol.

        Every token's address is listed once in the alert's ``Tokens`` line, so the
        prose does not have to repeat a link each time the token is mentioned.
        """
        return escape_markdown(self.symbol) if self.symbol else address_link(self.address)

    def footer(self) -> str:
        """Return the symbol, the token's address link, and how it was priced."""
        link = address_link(self.address)
        named = f"{escape_markdown(self.symbol)} {link}" if self.symbol else link
        if self.price is not None and self.basis:
            return f"{named}, valued at {self.basis} ({usd(self.price)})"
        return named

    def amount(self, raw: int) -> Decimal | None:
        """Scale a raw amount, or None when the token's decimals could not be read."""
        if self.decimals is None:
            return None
        return token_amount(raw, self.decimals)

    def value(self, raw: int) -> Decimal | None:
        """Value a raw amount in dollars, or None when it cannot be priced."""
        amount = self.amount(raw)
        if amount is None or self.price is None:
            return None
        return amount * self.price


@dataclass(frozen=True)
class TokenFlow:
    """One token's signed net movement, positive into the router."""

    token: RouterToken
    outside_raw: int
    farm_raw: int

    @property
    def net_raw(self) -> int:
        """Return the net movement across every counterparty."""
        return self.outside_raw + self.farm_raw


@dataclass(frozen=True)
class OutstandingApproval:
    """An allowance the router still grants at the end of the transaction's block."""

    token: RouterToken
    spender: str
    label: str | None
    raw: int

    @property
    def unlimited(self) -> bool:
        """Return whether the allowance is the maximum uint256."""
        return self.raw == MAX_ALLOWANCE


@dataclass(frozen=True)
class PositionTrade:
    """A position token exchanged against stables, priced against the issuer feed."""

    token: RouterToken
    redeemed: bool
    tokens: Decimal
    cash: tuple[tuple[RouterToken, Decimal], ...]
    cash_usd: Decimal
    realised: Decimal
    issuer: Decimal

    @property
    def gap(self) -> Decimal:
        """Return the realised price's relative difference from the issuer price."""
        return (self.realised - self.issuer) / self.issuer

    @property
    def adverse(self) -> bool:
        """Return whether the realised price is worse for the escrow than the issuer price."""
        return self.gap < 0 if self.redeemed else self.gap > 0


@dataclass(frozen=True)
class RouterSummary:
    """What a router transaction moved, and whether the escrow came out even."""

    escrow: str
    name: str
    farm: str | None
    block: int
    transaction: str
    flows: tuple[TokenFlow, ...]
    approvals: tuple[OutstandingApproval, ...]
    recipients: tuple[tuple[str, str | None], ...]
    book_before: Decimal
    book_after: Decimal
    asset: RouterToken
    trade: PositionTrade | None
    remaining: tuple[tuple[RouterToken, Decimal], ...]
    # Dollar value sent to addresses outside the counterparty table. None when part
    # of it could not be priced, which is treated as material.
    unlabelled_usd: Decimal | None = Decimal(0)

    @property
    def moved(self) -> bool:
        """Return whether the transaction changed the router's position at all."""
        return bool(self.flows or self.approvals) or self.book_after != self.book_before

    @property
    def gross_outside_usd(self) -> Decimal:
        """Return the dollar value the router sent to outside counterparties."""
        return sum(
            (-(flow.token.value(flow.outside_raw) or Decimal(0)) for flow in self.flows if flow.outside_raw < 0),
            Decimal(0),
        )

    @property
    def returned_usd(self) -> Decimal:
        """Return the dollar value the router received from outside counterparties."""
        return sum(
            (flow.token.value(flow.outside_raw) or Decimal(0) for flow in self.flows if flow.outside_raw > 0),
            Decimal(0),
        )

    @property
    def unlabelled_material(self) -> bool:
        """Return whether what went to unlabelled addresses is big enough to page.

        A send below the floor is the size of a test transfer. It is recorded, and
        the larger transfer it usually precedes pages on its own.
        """
        if not any(label is None for _address, label in self.recipients):
            return False
        return self.unlabelled_usd is None or self.unlabelled_usd >= CONSERVED_FLOOR_USD

    @property
    def outside_usd(self) -> Decimal:
        """Return the net dollar value gained from outside counterparties."""
        return sum((flow.token.value(flow.outside_raw) or Decimal(0) for flow in self.flows), Decimal(0))

    @property
    def farm_usd(self) -> Decimal:
        """Return the net dollar value exchanged with the router's own farm."""
        return sum((flow.token.value(flow.farm_raw) or Decimal(0) for flow in self.flows), Decimal(0))

    @property
    def book_change(self) -> Decimal:
        """Return the change in the escrow's booked assets."""
        return self.book_after - self.book_before

    @property
    def outside_tolerance_usd(self) -> Decimal:
        """Return the slack allowed before an outside leg counts as value lost.

        Scaled by what went out to outside counterparties, so a large farm leg in the
        same transaction cannot widen it and hide a leak.
        """
        return max(CONSERVED_FLOOR_USD, self.gross_outside_usd * CONSERVED_TOLERANCE)

    @property
    def farm_tolerance_usd(self) -> Decimal:
        """Return the slack allowed between the farm's cash and the escrow book."""
        return max(CONSERVED_FLOOR_USD, abs(self.farm_usd) * CONSERVED_TOLERANCE)

    @property
    def unpriced(self) -> tuple[TokenFlow, ...]:
        """Return the flows big enough to matter that could not be valued."""
        return tuple(flow for flow in self.flows if _unpriced_concern(flow))


def _unpriced_concern(flow: TokenFlow) -> bool:
    """Return whether an unvalued flow moved more than dust.

    Judged on the larger leg rather than the net. An unpriced token that arrives from
    the farm and leaves to an outside venue in the same transaction nets to zero, and
    contributes nothing to the dollar checks either, so the net would hide it.
    """
    if flow.token.price is not None:
        return False
    moved = max(abs(flow.outside_raw), abs(flow.farm_raw))
    if not moved:
        return False
    amount = flow.token.amount(moved)
    return amount is None or amount >= UNPRICED_MIN_TOKENS


def read_token(client: Web3Client, token: str, block: int) -> RouterToken:
    """Read a token's metadata at a block and price it from the stable table or its issuer feed.

    Args:
        client: Ethereum RPC client.
        token: Token address.
        block: Block to read at.

    Returns:
        The token's symbol, decimals, and USD unit price. ``price`` is None when
        the token is neither a known stable nor covered by an issuer feed.

    Raises:
        Web3Exception: An RPC call failed for a priced token, so the caller retries
            instead of reporting the movement as unvalued.
    """
    erc20 = client.get_contract(token, ERC20_ABI).functions
    # The symbol is display-only, and any contract can emit a matching log. An oversized
    # string length raises OverflowError, which web3 does not wrap.
    try:
        symbol = erc20.symbol().call(block_identifier=block).strip()
    except Web3Exception, UnicodeError, OverflowError:
        symbol = ""
    if not symbol.isprintable() or len(symbol) > 64:
        symbol = ""

    stable = STABLE_PRICES.get(checksum(token))
    check = issuer_check_for(token)
    if stable is None and check is None:
        # A token without a price alerts on size alone, so failed decimals only cost display detail.
        try:
            decimals = int(erc20.decimals().call(block_identifier=block))
        except Web3Exception:
            return RouterToken(token, symbol, None, None)
        share_price = vault_share_price(client, token, decimals, block)
        return RouterToken(token, symbol, decimals, share_price, VAULT_SHARE_PRICE if share_price else "")

    # RPC errors propagate so the caller retries instead of alerting on a missing price.
    try:
        decimals = int(erc20.decimals().call(block_identifier=block))
    except BadFunctionCallOutput, ContractLogicError:
        return RouterToken(token, symbol, None, None)
    if stable is not None:
        return RouterToken(token, symbol, decimals, stable)
    assert check is not None  # noqa: S101 - narrowed above; ty cannot see it through the branch
    try:
        price = feed_price(client, check, block)
    except (BadFunctionCallOutput, ContractLogicError) as error:
        logger.warning("Cannot value router token %s at block %s: %s", token, block, error)
        return RouterToken(token, symbol, decimals, None)
    return RouterToken(token, symbol, decimals, price if price > 0 else None)


def vault_share_price(client: Web3Client, token: str, decimals: int, block: int) -> Decimal | None:
    """Value one whole share of an ERC-4626 vault whose asset is a known stable.

    Args:
        client: Ethereum RPC client.
        token: Token that may be a vault share.
        decimals: The token's decimals.
        block: Block to read at.

    Returns:
        Dollars per whole share, or None when the token is not such a vault. The
        price is the vault's own, like an issuer feed: it says what the vault reports,
        not what a redemption would pay.

    Raises:
        Web3Exception: An RPC call failed other than by reverting, so the caller
            retries instead of reporting the movement as unvalued.
    """
    vault = client.get_contract(token, _VAULT_ABI).functions
    try:
        asset = checksum(vault.asset().call(block_identifier=block))
        stable = STABLE_PRICES.get(asset)
        if stable is None:
            return None
        assets = int(vault.convertToAssets(10**decimals).call(block_identifier=block))
        asset_decimals = int(client.get_contract(asset, ERC20_ABI).functions.decimals().call(block_identifier=block))
    except BadFunctionCallOutput, ContractLogicError, TypeError, ValueError:
        return None
    price = token_amount(assets, asset_decimals) * stable
    return price if price > 0 else None


def escrow_farm(client: Web3Client, escrow: str, block: int) -> str | None:
    """Return the maturity farm that owns ``escrow``, read from the FarmRegistry.

    Transfers between a router and its own farm stay inside InfiniFi, so they are
    matched against the escrow book rather than counted as value leaving.

    Args:
        client: Ethereum RPC client.
        escrow: Router escrow address.
        block: Block to read the registry at.

    Returns:
        The farm address, or None when no registered farm claims this escrow.
    """
    registry = client.get_contract(FARM_REGISTRY, _REGISTRY_ABI)
    farms = list(registry.functions.getTypeFarms(MATURITY_FARM_TYPE).call(block_identifier=block))
    contracts = [client.get_contract(farm, _FARM_ABI) for farm in farms]
    owners = junior._escrow_addresses(client, contracts, block)
    for farm, owned in zip(farms, owners, strict=True):
        if owned is not None and checksum(owned) == checksum(escrow):
            return checksum(farm)
    return None


def counterparty_label(address: str, escrow: str, farm: str | None) -> str | None:
    """Name a counterparty, or return None when the address is not a known venue."""
    if checksum(address) == checksum(escrow):
        return "the router itself"
    if farm is not None and checksum(address) == checksum(farm):
        return "its own farm"
    return KNOWN_COUNTERPARTIES.get(checksum(address))


def _position_trade(flows: tuple[TokenFlow, ...], client: Web3Client, block: int) -> PositionTrade | None:
    """Price a position token exchanged against stables at the issuer feed.

    Returns None unless exactly one issuer-priced token and the stables moved in
    opposite directions with outside counterparties, which is what a redemption or
    a subscription looks like.
    """
    positions = [flow for flow in flows if issuer_check_for(flow.token.address) and flow.outside_raw]
    if len(positions) != 1:
        return None
    position = positions[0]
    check = issuer_check_for(position.token.address)
    if check is None or position.token.price is None or position.token.decimals is None:
        return None
    tokens = position.token.amount(position.outside_raw)
    if tokens is None or not tokens:
        return None
    cash = tuple(
        (flow.token, flow.token.amount(flow.outside_raw) or Decimal(0))
        for flow in flows
        if checksum(flow.token.address) in STABLE_PRICES and flow.outside_raw
    )
    cash_usd = sum(
        (flow.token.value(flow.outside_raw) or Decimal(0) for flow in flows if flow.token.address in STABLE_PRICES),
        Decimal(0),
    )
    redeemed = tokens < 0
    if (cash_usd > 0) != redeemed or not cash_usd:
        return None
    with localcontext(prec=78):
        realised = abs(cash_usd) / abs(tokens)
    issuer = feed_price(client, check, block)
    if issuer <= 0:
        return None
    legs = tuple((token, abs(amount)) for token, amount in cash)
    return PositionTrade(position.token, redeemed, abs(tokens), legs, abs(cash_usd), realised, issuer)


def summarize(client: Web3Client, escrow: str, block: int, receipt: dict, transaction: str) -> RouterSummary:
    """Work out the router's net position change in one transaction.

    Args:
        client: Ethereum RPC client.
        escrow: Router escrow that emitted the event.
        block: Block the transaction was included in.
        receipt: The transaction's receipt.
        transaction: The transaction hash, for the alert link.

    Returns:
        The net flows, outstanding approvals, labelled recipients, book change,
        and any position trade in the transaction.
    """
    escrow = checksum(escrow)
    farm = escrow_farm(client, escrow, block)
    decoder = client.get_contract(escrow, MOVEMENT_ABI)
    tokens: dict[str, RouterToken] = {}

    def metadata(address: str) -> RouterToken:
        address = checksum(address)
        if address not in tokens:
            tokens[address] = read_token(client, address, block)
        return tokens[address]

    outside: dict[str, int] = {}
    inside: dict[str, int] = {}
    recipients: dict[str, str | None] = {}
    sent: dict[tuple[str, str], int] = {}
    # ERC-721 Transfer shares these topics, but its third indexed parameter cannot be
    # decoded by this ABI, so DISCARD drops it rather than reading an id as an amount.
    for movement in decoder.events.Transfer().process_receipt(receipt, errors=DISCARD):
        args = movement["args"]
        sender, recipient = checksum(args["from"]), checksum(args["to"])
        raw = int(args["value"])
        if not raw or sender == recipient or escrow not in (sender, recipient):
            continue
        token = metadata(movement["address"]).address
        other = recipient if sender == escrow else sender
        signed = -raw if sender == escrow else raw
        book = inside if farm is not None and other == checksum(farm) else outside
        book[token] = book.get(token, 0) + signed
        if sender == escrow:
            recipients[other] = counterparty_label(other, escrow, farm)
            sent[(other, token)] = sent.get((other, token), 0) + raw

    spenders: set[tuple[str, str]] = set()
    for movement in decoder.events.Approval().process_receipt(receipt, errors=DISCARD):
        args = movement["args"]
        if checksum(args["owner"]) != escrow:
            continue
        spenders.add((metadata(movement["address"]).address, checksum(args["spender"])))

    flows = tuple(
        TokenFlow(tokens[token], outside.get(token, 0), inside.get(token, 0))
        for token in sorted(set(outside) | set(inside))
    )
    approvals = tuple(
        approval
        for approval in (
            _outstanding(client, tokens[token], escrow, spender, block, farm) for token, spender in spenders
        )
        if approval is not None
    )

    asset = metadata(client.get_contract(escrow, ESCROW_ABI).functions.assetToken().call(block_identifier=block))
    if checksum(asset.address) not in STABLE_PRICES:
        # The book is denominated in this token. Reading it as dollars, and comparing it
        # with the farm's cash, would be wrong, so fail loudly instead of guessing.
        raise ValueError(f"Escrow {escrow} asset {asset.address} is not a known USD stable")
    book = client.get_contract(escrow, ESCROW_ABI).functions
    before = asset.amount(int(book.totalAssets().call(block_identifier=block - 1))) or Decimal(0)
    after = asset.amount(int(book.totalAssets().call(block_identifier=block))) or Decimal(0)

    unlabelled_usd: Decimal | None = Decimal(0)
    for (recipient, token), raw in sent.items():
        if recipients[recipient] is not None:
            continue
        value = tokens[token].value(raw)
        unlabelled_usd = None if value is None or unlabelled_usd is None else unlabelled_usd + value

    remaining = []
    for flow in flows:
        # Stables are cash in transit. Everything else the router holds is a position.
        held = issuer_check_for(flow.token.address) is not None or flow.token.price is not None
        if checksum(flow.token.address) in STABLE_PRICES or not held or not flow.net_raw:
            continue
        raw = int(
            client.get_contract(flow.token.address, ERC20_ABI).functions.balanceOf(escrow).call(block_identifier=block)
        )
        left = flow.token.amount(raw)
        if left is not None:
            remaining.append((flow.token, left))

    return RouterSummary(
        escrow=escrow,
        name=router_name(escrow),
        farm=farm,
        block=block,
        transaction=transaction,
        flows=flows,
        approvals=approvals,
        recipients=tuple(sorted(recipients.items())),
        book_before=before,
        book_after=after,
        asset=asset,
        trade=_position_trade(flows, client, block),
        remaining=tuple(remaining),
        unlabelled_usd=unlabelled_usd,
    )


def token_outflow(client: Web3Client, escrow: str, token: str, receipt: dict) -> int:
    """Return the raw net amount of one token that left the router in a transaction.

    Signed, and deliberately not floored at zero: a transaction that brought tokens
    in raises the router's balance, so flooring it would let that inflow cancel an
    outflow the hourly backstop is meant to catch. The backstop subtracts this from
    the observed balance change, so a negative value widens the unexplained part
    rather than shrinking it.

    Args:
        client: Ethereum RPC client, used only for its log decoder.
        escrow: Router escrow address.
        token: Token to account for.
        receipt: The transaction's receipt.

    Returns:
        The net outflow in raw units. Negative when the router gained the token.
    """
    escrow, token = checksum(escrow), checksum(token)
    decoder = client.get_contract(escrow, MOVEMENT_ABI)
    net = 0
    for movement in decoder.events.Transfer().process_receipt(receipt, errors=DISCARD):
        if checksum(movement["address"]) != token:
            continue
        args = movement["args"]
        sender, recipient = checksum(args["from"]), checksum(args["to"])
        if sender == recipient:
            continue
        if sender == escrow:
            net += int(args["value"])
        elif recipient == escrow:
            net -= int(args["value"])
    return net


def _outstanding(
    client: Web3Client, token: RouterToken, escrow: str, spender: str, block: int, farm: str | None
) -> OutstandingApproval | None:
    """Read an allowance at the end of the block and drop it when it is dust."""
    raw = int(
        client.get_contract(token.address, ERC20_ABI).functions.allowance(escrow, spender).call(block_identifier=block)
    )
    if not raw:
        return None
    value = token.value(raw)
    if value is not None and raw != MAX_ALLOWANCE and value < APPROVAL_DUST_USD:
        return None
    return OutstandingApproval(token, spender, counterparty_label(spender, escrow, farm), raw)


def _only_sent(summary: RouterSummary) -> bool:
    """Return whether tokens went to outside counterparties and none came from them."""
    sent = any(flow.outside_raw < 0 for flow in summary.flows)
    return sent and not any(flow.outside_raw > 0 for flow in summary.flows)


def _outflow_sentence(summary: RouterSummary) -> str:
    """Name what left the router, in tokens and dollars, when nothing came back."""
    sent = tuple(
        (flow.token, -amount)
        for flow in summary.flows
        if flow.outside_raw < 0 and (amount := flow.token.amount(flow.outside_raw)) is not None
    )
    return f"{_amounts(sent)} ({usd(summary.gross_outside_usd)}) left the router and nothing came back."


def value_lost(summary: RouterSummary) -> str | None:
    """Say how much value left the router unmatched, or None when it came out even."""
    if summary.outside_usd >= -summary.outside_tolerance_usd:
        return None
    if _only_sent(summary):
        return _outflow_sentence(summary)
    out, back = summary.gross_outside_usd, summary.returned_usd
    return f"{usd(-summary.outside_usd)} lost: {usd(out)} went out and only {usd(back)} came back."


def _share_of_position(summary: RouterSummary) -> str:
    """Put a pure outflow of one position token in proportion to what the router still holds."""
    sent = [flow for flow in summary.flows if flow.outside_raw < 0]
    if len(sent) != 1:
        return ""
    token = sent[0].token
    amount = token.amount(-sent[0].outside_raw)
    left = next((held for held_token, held in summary.remaining if held_token.address == token.address), None)
    if amount is None or left is None or not amount + left:
        return ""
    share = amount / (amount + left)
    size = "less than 0.01%" if share < Decimal("0.0001") else percent(share)
    return f" That is {size} of the router's {token.label()}."


def verdict(summary: RouterSummary) -> str:
    """Answer first whether value left the router in this transaction.

    Returns:
        One sentence: the dollars that left unmatched, that the exchange came out
        even, or that the movement could not be valued.
    """
    if summary.unpriced:
        names = ", ".join(flow.token.label() for flow in summary.unpriced)
        return f"Value unknown: {names} has no price, so this cannot be sized in dollars."
    if lost := value_lost(summary):
        return lost + _share_of_position(summary)
    out, back = summary.gross_outside_usd, summary.returned_usd
    if out and back:
        return f"No value lost: {usd(out)} went out and {usd(back)} came back."
    if out:
        return _outflow_sentence(summary) + _share_of_position(summary)
    if back:
        return f"{usd(back)} came into the router and nothing went out."
    if summary.farm_usd:
        return "No value left InfiniFi: cash only moved between the router and its own farm."
    return "No value moved." if summary.flows else "No tokens moved."


def concerns(summary: RouterSummary) -> list[str]:
    """List the reasons a router transaction should page, in reading order.

    Each line answers one row of the severity table in yearn/monitoring#520. An
    empty list means value was conserved and every counterparty is known, which
    keeps the summary at LOW.
    """
    found: list[str] = []
    if lost := value_lost(summary):
        found.append(lost)
    if summary.unlabelled_material:
        for address, label in summary.recipients:
            if label is None:
                found.append(f"Tokens went to an unlabelled address: {address_link(address)}.")
    for approval in summary.approvals:
        if approval.unlimited:
            found.append(
                f"An unlimited {approval.token.label()} approval to {address_link(approval.spender)} is still open."
            )
        elif approval.label is None:
            found.append(
                f"An approval to the unlabelled spender {address_link(approval.spender)} is still open: "
                f"{_approval_amount(approval)}."
            )
    trade = summary.trade
    if trade is not None and trade.adverse and abs(trade.gap) > ISSUER_PRICE_TOLERANCE:
        side = "Redemption" if trade.redeemed else "Subscription"
        found.append(
            f"{side} price {quantity(trade.realised)} is {percent(abs(trade.gap))} worse than the issuer "
            f"price {quantity(trade.issuer)}, past {percent(ISSUER_PRICE_TOLERANCE)}."
        )
    if summary.farm_usd and abs(summary.book_change - summary.farm_usd) > summary.farm_tolerance_usd:
        found.append(
            f"Cash moved with the farm but the escrow book did not follow: "
            f"{usd(summary.farm_usd)} of cash against a book change of {usd(summary.book_change)}."
        )
    for flow in summary.unpriced:
        found.append(f"{flow.token.label()} has no price. It moved {_unpriced_size(flow)}.")
    return found


def _unpriced_size(flow: TokenFlow) -> str:
    """Describe what an unvalued token did, leg by leg, since it cannot be summed."""
    legs = []
    for raw, where in ((flow.outside_raw, "with outside counterparties"), (flow.farm_raw, "with the farm")):
        if not raw:
            continue
        amount = flow.token.amount(raw)
        size = quantity(abs(amount)) if amount is not None else f"{abs(raw):,} raw units"
        legs.append(f"{size} {'in' if raw > 0 else 'out'} {where}")
    return " and ".join(legs)


def _approval_amount(approval: OutstandingApproval) -> str:
    """Describe an outstanding allowance in tokens, or raw units when unscaled."""
    if approval.unlimited:
        return f"unlimited {approval.token.label()}"
    amount = approval.token.amount(approval.raw)
    if amount is None:
        return f"{approval.raw:,} raw units of {approval.token.label()}"
    return f"{quantity(amount)} {approval.token.label()}"


def _amounts(flows: tuple[tuple[RouterToken, Decimal], ...]) -> str:
    """Join token amounts into one phrase, e.g. ``1,000 DAI and 500 USDC``."""
    parts = [f"{quantity(amount)} {token.label()}" for token, amount in flows]
    if len(parts) < 2:
        return parts[0] if parts else "nothing"
    return f"{', '.join(parts[:-1])} and {parts[-1]}"


def _venue(summary: RouterSummary) -> str:
    """Name the outside counterparty a transaction went through."""
    for _address, label in summary.recipients:
        if label and label not in ("the router itself", "its own farm"):
            return label
    return "an unlabelled counterparty"


def _stable_swap(summary: RouterSummary) -> tuple[RouterToken, Decimal, RouterToken, Decimal] | None:
    """Return the two stables a transaction exchanged, when exchanging them was all it did."""
    stables, others = [], []
    for flow in summary.flows:
        if not flow.outside_raw:
            continue
        (stables if checksum(flow.token.address) in STABLE_PRICES else others).append(flow)
    if others or len(stables) != 2:
        return None
    spent = next((flow for flow in stables if flow.outside_raw < 0), None)
    gained = next((flow for flow in stables if flow.outside_raw > 0), None)
    if spent is None or gained is None:
        return None
    out = spent.token.amount(spent.outside_raw)
    back = gained.token.amount(gained.outside_raw)
    if out is None or back is None:
        return None
    return spent.token, -out, gained.token, back


def _flow_lines(summary: RouterSummary) -> list[str]:
    """Describe each token's net movement with outside counterparties.

    The farm leg has its own line, because it is matched against the escrow book
    rather than against something coming back.
    """
    lines: list[str] = []
    for flow in summary.flows:
        if not flow.outside_raw:
            continue
        amount = flow.token.amount(flow.outside_raw)
        size = quantity(abs(amount)) if amount is not None else f"{abs(flow.outside_raw):,} raw units"
        verb = "Received" if flow.outside_raw > 0 else "Sent"
        value = flow.token.value(flow.outside_raw)
        priced = f" ({usd(abs(value))})" if value is not None else ""
        lines.append(f"{verb} {size} {flow.token.label()}{priced}.")
    return lines


def headline(summary: RouterSummary) -> str:
    """Name what the transaction did, so the first line does not have to be traced."""
    trade = summary.trade
    if trade is not None:
        side = "redemption" if trade.redeemed else "subscription"
        if abs(trade.gap) <= ISSUER_PRICE_TOLERANCE:
            return f"{side} at issuer price"
        return f"{side} {'below' if trade.gap < 0 else 'above'} issuer price"
    if _stable_swap(summary) is not None and not summary.farm_usd:
        return "stable swap"
    if summary.farm_usd < 0:
        return "cash returned to the farm"
    if summary.farm_usd > 0:
        return "cash drawn from the farm"
    if _only_sent(summary):
        if all(label is not None for _address, label in summary.recipients):
            return "tokens sent out"
        size = "transfer" if summary.unlabelled_material else "small transfer"
        return f"{size} to an unlabelled address"
    if summary.approvals:
        return "approval left open"
    return "router transaction"


def _story_lines(summary: RouterSummary) -> list[str]:
    """Say what the transaction did in the shape the movements take."""
    lines: list[str] = []
    trade = summary.trade
    swap = _stable_swap(summary)
    if trade is not None:
        verb = "Redeemed" if trade.redeemed else "Subscribed"
        preposition = "for" if trade.redeemed else "with"
        lines.append(
            f"{verb} {quantity(trade.tokens)} {trade.token.label()} {preposition} "
            f"{_amounts(trade.cash)} via {_venue(summary)}."
        )
        lines.append(
            f"Price {quantity(trade.realised)} per token; issuer price {quantity(trade.issuer)} "
            f"({percent(trade.gap)} difference)."
        )
    elif swap is not None:
        spent, out, gained, back = swap
        par = " at par" if quantity(out) == quantity(back) else ""
        lines.append(
            f"Swapped {quantity(out)} {spent.label()} for {quantity(back)} {gained.label()}{par} via {_venue(summary)}."
        )
    elif summary.unpriced or not _only_sent(summary):
        # A priced, one-way send is already the verdict line.
        lines.extend(_flow_lines(summary))

    if summary.farm_usd:
        moved = "Returned" if summary.farm_usd < 0 else "Drew"
        article = "to" if summary.farm_usd < 0 else "from"
        lines.append(f"{moved} {usd(abs(summary.farm_usd))} of cash {article} the farm.")
    return lines


def _book_line(summary: RouterSummary) -> str:
    """State the escrow book, and whether it moved with the cash."""
    if not summary.book_change:
        return f"Escrow book unchanged at {usd(summary.book_after)}."
    tail = "."
    if summary.farm_usd and abs(summary.book_change - summary.farm_usd) <= summary.farm_tolerance_usd:
        tail = ", matching the cash moved with the farm."
    return f"Escrow book {usd(summary.book_before)} → {usd(summary.book_after)}{tail}"


def summary_message(summary: RouterSummary, found: list[str]) -> str:
    """Render one router transaction as a single alert body.

    Args:
        summary: The transaction's net position change.
        found: The reasons it pages, from :func:`concerns`. Empty keeps it silent.

    Returns:
        The alert text: whether value left, then what moved, then the links needed
        to check it. The value concern is the verdict itself, so it is not repeated.
    """
    lines = [f"*Infinifi {escape_markdown(summary.name)}: {headline(summary)}*", "", verdict(summary)]
    lines.extend(reason for reason in found if reason != value_lost(summary))
    lines.append("")
    lines.extend(_story_lines(summary))
    lines.append(_book_line(summary))

    for token, left in summary.remaining:
        value = token.price * left if token.price is not None else None
        priced = f", about {usd(value)}" if value is not None else ""
        lines.append(f"Left in escrow: {quantity(left)} {token.label()}{priced}.")
    for approval in summary.approvals:
        lines.append(
            f"Approval still open: {_approval_amount(approval)} to "
            f"{approval.label or 'an unlabelled spender'} {address_link(approval.spender)}."
        )

    # Known venues, stables, and the watched position tokens are named in the lines
    # above. What is listed here is what a reader has to look up.
    for address, label in summary.recipients:
        if label is None:
            lines.append(f"To: unlabelled {address_link(address)}")
    tokens = {flow.token.address: flow.token for flow in summary.flows}
    tokens.update({approval.token.address: approval.token for approval in summary.approvals})
    for token in tokens.values():
        if checksum(token.address) not in STABLE_PRICES and issuer_check_for(token.address) is None:
            lines.append(f"Token: {token.footer()}")
    lines.append(f"Router: {address_link(summary.escrow)}")
    lines.append(f"Transaction: {tx_link(summary.transaction)}")
    return "\n".join(lines)


def transaction_alert(client: Web3Client, escrow: str, log: dict, receipt: dict) -> Alert | None:
    """Summarise one router transaction, at HIGH only when something is unexplained.

    Args:
        client: Ethereum RPC client.
        escrow: Router escrow that emitted the event.
        log: The decoded router event that opened this transaction's group.
        receipt: The transaction's receipt.

    Returns:
        One alert for the whole transaction, or None when the router's position
        did not change.
    """
    block = int(log["blockNumber"])
    summary = summarize(client, escrow, block, receipt, transaction_hash(log))
    if not summary.moved:
        logger.info("Router %s transaction %s moved nothing", escrow, summary.transaction)
        return None
    found = concerns(summary)
    severity = AlertSeverity.HIGH if found else AlertSeverity.LOW
    return Alert(
        severity,
        summary_message(summary, found),
        PROTOCOL,
        channel=custody_channel(),
        dispatch=False,
    )


def whitelist_alert(escrow: str, log: dict) -> Alert:
    """Report a change to the addresses a router may call."""
    args = log["args"]
    action = "enabled" if args["enabled"] else "disabled"
    target = checksum(args["target"])
    label = KNOWN_COUNTERPARTIES.get(target)
    named = f" ({escape_markdown(label)})" if label else ""
    message = (
        f"*Infinifi {escape_markdown(router_name(escrow))}: router whitelist {action}*\n\n"
        f"Router {address_link(escrow)} {action} {address_link(target)}{named}.\n"
        f"Transaction: {tx_link(transaction_hash(log))}"
    )
    return Alert(AlertSeverity.HIGH, message, PROTOCOL, channel=custody_channel(), dispatch=False)


def build_custody_alert(client: Web3Client, escrow: str, log: dict, receipt: dict | None = None) -> Alert | None:
    """Render a verified router transaction or whitelist change.

    ``TokensSent``, ``TokensWithdrawn``, and ``CallSuccess`` all describe the same
    transaction, so each builds the same summary and the caller keeps one of them.

    Args:
        client: Ethereum RPC client.
        escrow: Router escrow that emitted the event.
        log: Decoded escrow event.
        receipt: The transaction's receipt, fetched when the caller has none.

    Returns:
        The alert, or None when there is nothing to report.
    """
    name = log["event"]
    if name == "WhitelistUpdated":
        return whitelist_alert(escrow, log)
    if name not in TRANSACTION_EVENTS:
        return None
    if receipt is None:
        receipt = client.eth.get_transaction_receipt(log["transactionHash"])
    return transaction_alert(client, escrow, log, receipt)
