"""Router custody summaries, built from the two transactions in yearn/monitoring#520.

The fixtures replay the real receipts of the 16 December New Silver 2 redemption and
the cash return that followed it, with the metadata, feed prices, allowances, and book
values read at those blocks. Both are routine, so both have to stay silent.
"""

from dataclasses import dataclass, field
from decimal import Decimal, localcontext
from typing import cast

import pytest
from web3.exceptions import BadFunctionCallOutput, ContractLogicError, Web3RPCError

from protocols.infinifi import custody
from protocols.infinifi.common import FARM_REGISTRY
from utils.alert import AlertSeverity
from utils.web3_wrapper import Web3Client

ROUTER = custody.checksum("0x6439eb9DADC7977BC1ADC027B10Fb1749AF869A5")
FARM = custody.checksum("0x79e1B8e45932A7C802eA3dAb3844e5DEa68d971f")
OTHER_FARM = custody.checksum("0xe919C66475f2F30d285c768853E6B5b23ef181Cf")
NS2DRP = custody.checksum("0xE4C72b4dE5b0F9ACcEA880Ad0b1F944F85A9dAA0")
NS2_FEED = custody.checksum("0x83E2369A33104120746B589Cc90180ed776fFb91")
TRANCHE = custody.checksum("0x3f06DB6334435fF4150e14aD69F6280BF8E8dA64")
PSM = custody.checksum("0xf6e72Db5454dd049d0788e411b06CfAF16853042")
POCKET = custody.checksum("0x37305B1cD40574E4C5Ce33f8e8306Be057fD7341")
STRANGER = custody.checksum("0x00000000000000000000000000000000DeaDBeef")
DAI = custody.checksum("0x6B175474E89094C44Da98b954EedeAC495271d0F")
USDC = custody.USDC

REDEEM_BLOCK = 26_643_646
CASH_BLOCK = 26_643_771
# calcSeniorTokenPrice() at both blocks, scaled by 1e27.
NS2_PRICE = 1_402_798_134_982_943_736_425_540_151
# The redemption moved 2,138,580 NS2DRP out and 2,999,996.035511823815844931 DAI back.
REDEEMED_TOKENS = 2_138_580 * 10**18
REDEEMED_DAI = 2_999_996_035_511_823_815_844_931
# The cash return swapped DAI for USDC at par and sent the USDC to the farm.
RETURNED = 3_002_266_982_897


@dataclass
class _Chain:
    """Answers the reads a router summary makes, from fixture values."""

    transfers: list[tuple[str, str, str, int]] = field(default_factory=list)
    approvals: list[tuple[str, str, int]] = field(default_factory=list)
    allowances: dict[tuple[str, str], int] = field(default_factory=dict)
    balances: dict[tuple[str, str], int] = field(default_factory=dict)
    book: dict[int, int] = field(default_factory=dict)
    metadata: dict[str, tuple[str, int]] = field(default_factory=dict)
    prices: dict[str, int] = field(default_factory=dict)
    farms: dict[str, str] = field(default_factory=lambda: {FARM: ROUTER, OTHER_FARM: OTHER_FARM})
    asset: str = USDC
    errors: dict[tuple[str, str], Exception] = field(default_factory=dict)
    # ERC-4626 vault shares: token -> (asset, raw assets per whole share).
    vaults: dict[str, tuple[str, int]] = field(default_factory=dict)

    def read(self, address: str, name: str, args: tuple, block: int):
        """Return one contract read."""
        address = custody.checksum(address) if address != FARM_REGISTRY else FARM_REGISTRY
        if error := self.errors.get((address, name)):
            raise error
        match name:
            case "getTypeFarms":
                return list(self.farms)
            case "escrow":
                return self.farms[address]
            case "assetToken":
                return self.asset
            case "totalAssets":
                return self.book[block]
            case "symbol":
                return self.metadata[address][0]
            case "decimals":
                return self.metadata[address][1]
            case "balanceOf":
                return self.balances.get((address, custody.checksum(args[0])), 0)
            case "allowance":
                return self.allowances.get((address, custody.checksum(args[1])), 0)
            case "calcSeniorTokenPrice" | "getDataInBase18":
                return self.prices[address]
            case "asset" | "convertToAssets":
                if address not in self.vaults:
                    raise ContractLogicError("execution reverted")
                return self.vaults[address][0 if name == "asset" else 1]
        raise AssertionError(f"unexpected read {name} on {address}")

    def logs(self, name: str) -> list[dict]:
        """Return the receipt's decoded Transfer or Approval logs."""
        if name == "Transfer":
            return [
                {"address": token, "args": {"from": sender, "to": recipient, "value": value}}
                for token, sender, recipient, value in self.transfers
            ]
        return [
            {"address": token, "args": {"owner": ROUTER, "spender": spender, "value": value}}
            for token, spender, value in self.approvals
        ]


class _Call:
    def __init__(self, chain: _Chain, address: str, name: str, args: tuple) -> None:
        self._chain, self._address, self._name, self._args = chain, address, name, args

    def call(self, block_identifier: int = 0):
        return self._chain.read(self._address, self._name, self._args, block_identifier)


class _Functions:
    def __init__(self, chain: _Chain, address: str) -> None:
        self._chain, self._address = chain, address

    def __getattr__(self, name: str):
        return lambda *args: _Call(self._chain, self._address, name, args)


class _Event:
    def __init__(self, chain: _Chain, name: str) -> None:
        self._chain, self._name = chain, name

    def process_receipt(self, _receipt, errors=None) -> list[dict]:
        del errors
        return self._chain.logs(self._name)


class _Events:
    def __init__(self, chain: _Chain) -> None:
        self._chain = chain

    def __getattr__(self, name: str):
        return lambda: _Event(self._chain, name)


class _Contract:
    def __init__(self, chain: _Chain, address: str) -> None:
        self.functions = _Functions(chain, address)
        self.events = _Events(chain)


class _Client:
    """Stands in for the Ethereum RPC client."""

    def __init__(self, chain: _Chain) -> None:
        self.chain = chain

    def get_contract(self, address: str, _abi: list[dict]) -> _Contract:
        return _Contract(self.chain, address)


def _rpc(chain: _Chain) -> Web3Client:
    """Pass the fixture chain where the production code expects an RPC client."""
    return cast(Web3Client, _Client(chain))


def _log(event: str, block: int, *, args: dict | None = None) -> dict:
    return {
        "event": event,
        "blockNumber": block,
        "transactionHash": bytes.fromhex(f"{block:064x}"),
        "args": args or {},
    }


def _base_metadata() -> dict[str, tuple[str, int]]:
    return {USDC: ("USDC", 6), DAI: ("DAI", 18), NS2DRP: ("NS2DRP", 18)}


def _redemption_chain() -> _Chain:
    """Replay 0x458d2f99: NS2DRP out to the Tinlake senior tranche, DAI back."""
    return _Chain(
        transfers=[
            (NS2DRP, ROUTER, TRANCHE, REDEEMED_TOKENS),
            (DAI, TRANCHE, ROUTER, REDEEMED_DAI),
        ],
        approvals=[(NS2DRP, TRANCHE, REDEEMED_TOKENS)],
        allowances={},
        balances={(NS2DRP, ROUTER): 919_638_551_156_338_144_840_648},
        book={REDEEM_BLOCK - 1: 4_288_572_728_380, REDEEM_BLOCK: 4_288_572_728_380},
        metadata=_base_metadata(),
        prices={NS2_FEED: NS2_PRICE},
    )


def _cash_return_chain() -> _Chain:
    """Replay 0x99d93f70: DAI swapped for USDC at the Sky LitePSM, USDC on to the farm."""
    return _Chain(
        transfers=[
            (DAI, ROUTER, PSM, RETURNED * 10**12),
            (USDC, POCKET, ROUTER, RETURNED),
            (USDC, ROUTER, FARM, RETURNED),
        ],
        # The same transaction spent the approval; 39042293135 wei of DAI is left.
        approvals=[(DAI, PSM, RETURNED * 10**12 + 39_042_293_135)],
        allowances={(DAI, PSM): 39_042_293_135},
        book={CASH_BLOCK - 1: 4_288_572_728_380, CASH_BLOCK: 1_286_305_745_483},
        metadata=_base_metadata(),
        prices={NS2_FEED: NS2_PRICE},
    )


def _alert(chain: _Chain, log: dict):
    return custody.build_custody_alert(_rpc(chain), ROUTER, log, {"logs": []})


@pytest.mark.parametrize("precision", [18, 40])
def test_tinlake_redemption_states_the_price_and_stays_silent(precision: int) -> None:
    """A redemption at the issuer price is a record, not a page."""
    with localcontext(prec=precision):
        alert = _alert(_redemption_chain(), _log("CallSuccess", REDEEM_BLOCK))

    assert alert is not None
    assert alert.severity == AlertSeverity.LOW
    assert alert.dispatch is False
    lines = alert.message.splitlines()
    assert lines[0] == "*Infinifi New Silver 2: redemption at issuer price*"
    assert "Redeemed 2,138,580 NS2DRP for 2,999,996.035512 DAI via Tinlake New Silver 2 senior tranche." in lines
    assert not any(line.startswith(("Price ", "Escrow book")) for line in lines)
    assert lines[3] == "Remaining position: ≈$1,290,067.24 (919,638.551156 NS2DRP)."
    # The approval was spent in the same transaction, so nothing is outstanding.
    assert "Approval still open" not in alert.message
    # The first thing a reader needs: did value leave.
    assert lines[2] == "Net change: $0.00 ($2,999,996.04 out and back)."
    # A known venue and a watched position token are named, not linked again.
    assert f"https://etherscan.io/address/{TRANCHE}" not in alert.message
    assert not any(line.startswith(("To:", "Token:", "Farm:")) for line in lines)
    assert lines[-1].startswith("Transaction: ")


def test_cash_returned_to_the_farm_matches_the_book() -> None:
    """The swap, the farm leg, and the book change are one message."""
    alert = _alert(_cash_return_chain(), _log("TokensWithdrawn", CASH_BLOCK, args={"_farm": FARM}))

    assert alert is not None
    assert alert.severity == AlertSeverity.LOW
    lines = alert.message.splitlines()
    assert lines[0] == "*Infinifi New Silver 2: cash returned to the farm*"
    assert "Swapped 3,002,266.982897 DAI for 3,002,266.982897 USDC at par via Sky LitePSM." in lines
    assert "Returned $3,002,266.98 of cash to the farm." in lines
    assert "Escrow book: $4,288,572.73 → $1,286,305.75." in lines
    # 39042293135 wei of DAI is worth nothing, so the leftover allowance is not reported.
    assert "Approval still open" not in alert.message


@pytest.mark.parametrize("event_name", custody.TRANSACTION_EVENTS)
def test_every_transaction_event_builds_the_same_summary(event_name: str) -> None:
    """One transaction yields one decision, whichever of its events is read first."""
    alert = _alert(_cash_return_chain(), _log(event_name, CASH_BLOCK, args={"_farm": FARM}))
    reference = _alert(_cash_return_chain(), _log("CallSuccess", CASH_BLOCK))

    assert alert is not None and reference is not None
    assert alert.message == reference.message
    assert alert.severity == reference.severity


def test_tokens_to_an_unlabelled_address_page() -> None:
    """A new issuer venue is unknown until it is added to the table."""
    chain = _redemption_chain()
    chain.transfers = [(NS2DRP, ROUTER, STRANGER, REDEEMED_TOKENS), (DAI, STRANGER, ROUTER, REDEEMED_DAI)]
    chain.approvals = []

    alert = _alert(chain, _log("CallSuccess", REDEEM_BLOCK))

    assert alert is not None
    assert alert.severity == AlertSeverity.HIGH
    assert f"Review destination: [{STRANGER}]" in alert.message
    assert alert.message.count(f"[{STRANGER}]") == 1
    assert "unlabelled" not in alert.message
    assert alert.dispatch is False


@pytest.mark.parametrize(
    ("spender", "remaining", "pages"),
    [
        (PSM, 500 * 10**18, False),
        (PSM, custody.MAX_ALLOWANCE, True),
        (STRANGER, 500 * 10**18, True),
        (STRANGER, 0, False),
    ],
)
def test_approvals_still_open_at_the_end_of_the_block(spender: str, remaining: int, pages: bool) -> None:
    """Only what the transaction left behind is reported, and only an unknown or unlimited one pages."""
    chain = _cash_return_chain()
    chain.approvals = [(DAI, spender, remaining or 1)]
    chain.allowances = {(DAI, spender): remaining}
    chain.transfers = [(USDC, ROUTER, FARM, RETURNED)]
    chain.metadata[DAI] = ("DAI", 18)

    alert = _alert(chain, _log("CallSuccess", CASH_BLOCK))

    assert alert is not None
    assert (alert.severity == AlertSeverity.HIGH) == pages
    if remaining:
        assert alert.message.count("Approval still open") == 1
        assert f"[{spender}]" in alert.message
    else:
        assert "Approval still open" not in alert.message
    if remaining == custody.MAX_ALLOWANCE:
        assert "Approval still open: unlimited DAI" in alert.message
    assert "unlabelled" not in alert.message


def test_redemption_below_the_issuer_price_pages() -> None:
    """A redemption more than 1% under the issuer price is a loss, not a record."""
    chain = _redemption_chain()
    chain.transfers = [
        (NS2DRP, ROUTER, TRANCHE, REDEEMED_TOKENS),
        (DAI, TRANCHE, ROUTER, REDEEMED_DAI * 95 // 100),
    ]

    alert = _alert(chain, _log("CallSuccess", REDEEM_BLOCK))

    assert alert is not None
    assert alert.severity == AlertSeverity.HIGH
    assert alert.message.splitlines()[0] == "*Infinifi New Silver 2: redemption below issuer price*"
    assert "worse than the issuer price" in alert.message
    assert "5.00%" in alert.message


def test_a_redemption_above_the_issuer_price_is_not_a_concern() -> None:
    """Getting more than the issuer price is good for the escrow, so it stays silent."""
    chain = _redemption_chain()
    chain.transfers = [
        (NS2DRP, ROUTER, TRANCHE, REDEEMED_TOKENS),
        (DAI, TRANCHE, ROUTER, REDEEMED_DAI * 105 // 100),
    ]

    alert = _alert(chain, _log("CallSuccess", REDEEM_BLOCK))

    assert alert is not None
    assert alert.severity == AlertSeverity.LOW
    assert alert.message.splitlines()[0] == "*Infinifi New Silver 2: redemption above issuer price*"
    assert alert.message.splitlines()[2].startswith("Net inflow: $149,999.80")


def test_cash_out_without_a_matching_book_change_pages() -> None:
    """Cash that leaves for the farm has to show up in the escrow book."""
    chain = _cash_return_chain()
    chain.book = {CASH_BLOCK - 1: 4_288_572_728_380, CASH_BLOCK: 4_288_572_728_380}

    alert = _alert(chain, _log("TokensWithdrawn", CASH_BLOCK, args={"_farm": FARM}))

    assert alert is not None
    assert alert.severity == AlertSeverity.HIGH
    assert "the escrow book did not follow" in alert.message


def test_value_that_leaves_with_nothing_back_pages() -> None:
    """The plain loss case: tokens out, nothing in."""
    chain = _redemption_chain()
    chain.transfers = [(NS2DRP, ROUTER, TRANCHE, REDEEMED_TOKENS)]

    alert = _alert(chain, _log("CallSuccess", REDEEM_BLOCK))

    assert alert is not None
    assert alert.severity == AlertSeverity.HIGH
    lines = alert.message.splitlines()
    assert lines[0] == "*Infinifi New Silver 2: transfer*"
    assert lines[2].startswith("Net outflow: $2,999,996.04 (2,138,580 NS2DRP")
    # The verdict is the concern, so it is stated once.
    assert alert.message.count("Net outflow:") == 1
    assert f"To: Tinlake New Silver 2 senior tranche [{TRANCHE}]" in alert.message


def test_a_loss_within_the_tolerance_is_still_described_as_a_loss() -> None:
    """Keep the $14,999 shortfall visible even though it is within the allowed slack."""
    chain = _redemption_chain()
    chain.transfers = [(DAI, ROUTER, PSM, 3_000_000 * 10**18), (USDC, POCKET, ROUTER, 2_985_001 * 10**6)]
    chain.approvals = []

    alert = _alert(chain, _log("CallSuccess", REDEEM_BLOCK))

    assert alert is not None
    assert alert.severity == AlertSeverity.LOW
    assert alert.message.splitlines()[2] == "Net outflow: $14,999.00 ($3,000,000.00 out, $2,985,001.00 in)."


def test_same_token_return_is_reported_without_widening_the_loss_tolerance() -> None:
    """A large round trip still pages for a net loss above the floor."""
    chain = _redemption_chain()
    chain.transfers = [(USDC, ROUTER, PSM, 10_000_000 * 10**6), (USDC, PSM, ROUTER, 9_998_000 * 10**6)]
    chain.approvals = []

    alert = _alert(chain, _log("CallSuccess", REDEEM_BLOCK))

    assert alert is not None
    assert alert.severity == AlertSeverity.HIGH
    assert alert.message.splitlines()[2] == "Net outflow: $2,000.00 ($10,000,000.00 out, $9,998,000.00 in)."


def test_every_known_recipient_is_identified_even_when_only_one_venue_is_in_the_story() -> None:
    """A second known venue in a swap still gets its own destination link."""
    chain = _redemption_chain()
    chain.transfers = [
        (DAI, ROUTER, PSM, 2_000 * 10**18),
        (DAI, ROUTER, POCKET, 1_000 * 10**18),
        (USDC, POCKET, ROUTER, 3_000 * 10**6),
    ]
    chain.approvals = []

    alert = _alert(chain, _log("CallSuccess", REDEEM_BLOCK))

    assert alert is not None
    assert alert.severity == AlertSeverity.LOW
    assert "via Sky LitePSM USDC pocket." in alert.message
    assert f"To: Sky LitePSM [{PSM}]" in alert.message
    assert sum(line.startswith("To:") for line in alert.message.splitlines()) == 1


@pytest.mark.parametrize(("amount", "pages"), [(10**17, False), (5 * 10**18, True)])
def test_an_unpriced_token_pages_above_dust(amount: int, pages: bool) -> None:
    """A token that is neither a known stable nor covered by a feed cannot be valued."""
    chain = _redemption_chain()
    chain.metadata[STRANGER] = ("WHO", 18)
    chain.transfers = [(STRANGER, PSM, ROUTER, amount)]
    chain.approvals = []
    chain.balances = {}

    alert = _alert(chain, _log("CallSuccess", REDEEM_BLOCK))

    assert alert is not None
    assert (alert.severity == AlertSeverity.HIGH) == pages
    assert alert.message.count("Net value unknown (no price for WHO).") == 1
    assert alert.message.count("Received ") == 1


PALPHA = custody.checksum("0xC3AaCb558aFB635307B66FDb405188138576fc4c")
# convertToAssets(1e6) at block 26650602: one pALPHA is 1.085032 USDC.
PALPHA_SHARE_ASSETS = 1_085_032


def _palpha_chain(sent: int) -> _Chain:
    """Replay 0xa8a32632: pALPHA sent from the router to an address outside the table."""
    chain = _redemption_chain()
    chain.metadata[PALPHA] = ("pALPHA", 6)
    chain.vaults = {PALPHA: (USDC, PALPHA_SHARE_ASSETS)}
    chain.transfers = [(PALPHA, ROUTER, STRANGER, sent)]
    chain.approvals = []
    chain.balances = {(PALPHA, ROUTER): 968_554_290_000}
    chain.book = {REDEEM_BLOCK - 1: 1_002_943_109_104, REDEEM_BLOCK: 1_002_943_109_104}
    return chain


def test_a_test_sized_transfer_to_an_unlabelled_address_notifies_at_medium() -> None:
    """One pALPHA ($1.09) to a fresh address: notify and say what share left."""
    alert = _alert(_palpha_chain(10**6), _log("CallSuccess", REDEEM_BLOCK))

    assert alert is not None
    assert alert.severity == AlertSeverity.MEDIUM
    lines = alert.message.splitlines()
    assert lines == [
        "*Infinifi New Silver 2: transfer*",
        "",
        "Net outflow: $1.09 (1 pALPHA, <0.01% of position).",
        "Remaining position: ≈$1,050,912.40 (968,554.29 pALPHA, vault share price $1.09).",
        f"Review destination: [{STRANGER}](https://etherscan.io/address/{STRANGER})",
        f"Transaction: {custody.tx_link(custody.transaction_hash(_log('CallSuccess', REDEEM_BLOCK)))}",
    ]


def test_repeated_below_floor_transfers_each_notify() -> None:
    """Split withdrawals must each notify even when every individual send is below the floor."""
    chain = _palpha_chain(900 * 10**6)
    for block in (REDEEM_BLOCK, REDEEM_BLOCK + 1):
        chain.book[block] = 1_002_943_109_104
        alert = _alert(chain, _log("CallSuccess", block))

        assert alert is not None
        assert alert.severity == AlertSeverity.MEDIUM
        assert "Net outflow: $976.53 (900 pALPHA" in alert.message


def test_an_unnamed_router_keeps_its_address_link(monkeypatch: pytest.MonkeyPatch) -> None:
    """An escrow without a name remains identifiable by its full address."""
    monkeypatch.setattr(custody, "router_name", lambda _address: "Escrow")
    alert = _alert(_palpha_chain(10**6), _log("CallSuccess", REDEEM_BLOCK))

    assert alert is not None
    assert f"Router: [{ROUTER}](https://etherscan.io/address/{ROUTER})" in alert.message


def test_a_material_transfer_to_an_unlabelled_address_pages() -> None:
    """The same send above the $1,000 floor is the loss path the alert exists for."""
    alert = _alert(_palpha_chain(2_000 * 10**6), _log("CallSuccess", REDEEM_BLOCK))

    assert alert is not None
    assert alert.severity == AlertSeverity.HIGH
    lines = alert.message.splitlines()
    assert lines[0] == "*Infinifi New Silver 2: transfer*"
    assert lines[2].startswith("Net outflow: $2,170.06 (2,000 pALPHA")
    assert f"Review destination: [{STRANGER}]" in alert.message
    assert alert.message.count(f"[{STRANGER}]") == 1
    assert "unlabelled" not in alert.message


@pytest.mark.parametrize("asset", [STRANGER, DAI])
def test_a_vault_over_an_unexpected_asset_stays_unpriced(asset: str) -> None:
    """A trusted vault must still hold the expected stable."""
    chain = _palpha_chain(5 * 10**6)
    chain.vaults = {PALPHA: (asset, PALPHA_SHARE_ASSETS)}

    alert = _alert(chain, _log("CallSuccess", REDEEM_BLOCK))

    assert alert is not None
    assert alert.severity == AlertSeverity.HIGH
    assert alert.message.splitlines()[2] == "Net value unknown (no price for pALPHA)."
    assert "vault share price:" not in alert.message


def test_an_untrusted_vault_cannot_offset_a_real_outflow() -> None:
    """A self-reported conversion rate from an arbitrary contract carries no dollar value."""
    chain = _redemption_chain()
    chain.metadata[STRANGER] = ("FAKE", 6)
    chain.vaults = {STRANGER: (USDC, 10_000_000_000_000)}
    chain.transfers = [(NS2DRP, ROUTER, TRANCHE, REDEEMED_TOKENS), (STRANGER, TRANCHE, ROUTER, 10**6)]
    chain.approvals = []

    alert = _alert(chain, _log("CallSuccess", REDEEM_BLOCK))

    assert alert is not None
    assert alert.severity == AlertSeverity.HIGH
    assert alert.message.splitlines()[2].startswith("Net value unknown (no price for FAKE).")
    assert "Priced net outflow: $2,999,996.04" in alert.message
    assert "vault share price:" not in alert.message


def test_an_unpriced_fractional_send_reports_the_amount_and_unknown_value() -> None:
    """The one-token dust threshold does not hide an unpriced outgoing transfer."""
    chain = _palpha_chain(100_000)
    chain.vaults = {}

    alert = _alert(chain, _log("CallSuccess", REDEEM_BLOCK))

    assert alert is not None
    assert alert.severity == AlertSeverity.HIGH
    assert alert.message.splitlines()[2].startswith("Net value unknown (no price for pALPHA).")
    assert "Sent 0.1 pALPHA." in alert.message


def test_unpriced_dust_does_not_hide_the_known_part_of_a_loss() -> None:
    """A priced shortfall remains visible alongside the unknown value of a fractional token."""
    chain = _redemption_chain()
    chain.metadata[STRANGER] = ("WHO", 18)
    chain.transfers = [(USDC, ROUTER, PSM, 500 * 10**6), (STRANGER, PSM, ROUTER, 10**17)]
    chain.approvals = []

    alert = _alert(chain, _log("CallSuccess", REDEEM_BLOCK))

    assert alert is not None
    assert alert.severity == AlertSeverity.LOW
    assert "Net value unknown (no price for WHO)." in alert.message.splitlines()[2]
    assert "Priced net outflow: $500.00" in alert.message.splitlines()[2]
    assert "Received 0.1 WHO." in alert.message


@pytest.mark.parametrize("error", [ContractLogicError("execution reverted"), BadFunctionCallOutput("no data")])
def test_a_failed_optional_balance_read_still_reports_the_loss(error: Exception) -> None:
    """A deterministic balanceOf failure only removes the optional remaining-position detail."""
    chain = _palpha_chain(2_000 * 10**6)
    chain.errors[(PALPHA, "balanceOf")] = error

    alert = _alert(chain, _log("CallSuccess", REDEEM_BLOCK))

    assert alert is not None
    assert alert.severity == AlertSeverity.HIGH
    assert "Net outflow: $2,170.06 (2,000 pALPHA)." in alert.message
    assert "Remaining position:" not in alert.message


@pytest.mark.parametrize("failing_read", ["decimals", "asset", "convertToAssets", "balanceOf"])
def test_a_transient_rpc_error_on_a_trusted_vault_retries(failing_read: str) -> None:
    """A transient failure to read a trusted vault is retried."""
    chain = _palpha_chain(2_000 * 10**6)
    chain.errors[(PALPHA, failing_read)] = Web3RPCError("header not found")

    with pytest.raises(Web3RPCError):
        _alert(chain, _log("CallSuccess", REDEEM_BLOCK))


def test_the_pharos_alpha_router_is_named_and_watched() -> None:
    pharos = "0x36Af17FB7818C1c611340cAAAe6adbB7B72a8452"
    assert custody.router_name(pharos) == "Pharos Alpha"
    assert (custody.checksum(pharos), PALPHA) in {
        (custody.checksum(escrow), custody.checksum(token)) for _name, escrow, token in custody.ROUTER_POSITIONS
    }


def test_a_transaction_that_moves_nothing_sends_nothing() -> None:
    """A router call that only reads leaves no record."""
    chain = _redemption_chain()
    chain.transfers = []
    chain.approvals = []

    assert _alert(chain, _log("CallSuccess", REDEEM_BLOCK)) is None


def test_whitelist_changes_name_the_target() -> None:
    """A whitelist change keeps its own alert and labels a known venue."""
    log = _log("WhitelistUpdated", CASH_BLOCK, args={"target": PSM, "enabled": True})
    alert = custody.build_custody_alert(_rpc(_cash_return_chain()), ROUTER, log)

    assert alert is not None
    assert alert.severity == AlertSeverity.HIGH
    assert alert.message.splitlines()[0] == "*Infinifi New Silver 2: router whitelist enabled*"
    assert "Sky LitePSM" in alert.message


def test_custody_alerts_use_their_own_chat_when_one_is_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    """New wording is verified in a separate chat before it joins the protocol group."""
    assert custody.custody_channel() == "infinifi"
    monkeypatch.setenv("TELEGRAM_CHAT_ID_INFINIFI_CUSTODY", "-100123")
    assert custody.custody_channel() == custody.CUSTODY_CHANNEL

    alert = _alert(_redemption_chain(), _log("CallSuccess", REDEEM_BLOCK))
    assert alert is not None
    assert alert.channel == custody.CUSTODY_CHANNEL
    assert alert.protocol == "infinifi"


def test_a_topic_id_selects_the_custody_chat_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """A topic in the shared topics group works like a standalone chat id."""
    monkeypatch.setenv("TELEGRAM_TOPIC_ID_INFINIFI_CUSTODY", "42")
    assert custody.custody_channel() == custody.CUSTODY_CHANNEL


def test_the_farm_leg_is_not_counted_as_value_leaving() -> None:
    """Cash going back to the router's own farm stays inside InfiniFi."""
    chain = _cash_return_chain()
    summary = custody.summarize(_rpc(chain), ROUTER, CASH_BLOCK, {"logs": []}, "0xabc")

    assert summary.farm == FARM
    assert summary.outside_usd == Decimal(0)
    assert summary.farm_usd == Decimal("-3002266.982897")
    assert summary.book_change == Decimal("-3002266.982897")
    assert custody.concerns(summary) == []


@pytest.mark.parametrize("failing_read", ["decimals", "calcSeniorTokenPrice"])
def test_an_rpc_error_on_a_priced_token_reaches_the_retry_loop(failing_read: str) -> None:
    """A failed read must not be reported as a movement with no price."""
    chain = _redemption_chain()
    target = NS2DRP if failing_read == "decimals" else NS2_FEED
    chain.errors = {(target, failing_read): Web3RPCError("header not found")}

    with pytest.raises(Web3RPCError):
        _alert(chain, _log("CallSuccess", REDEEM_BLOCK))


def test_the_outflow_of_one_token_is_netted_against_what_came_back() -> None:
    """The backstop subtracts the net, not the gross, of a router transaction."""
    chain = _Chain(
        transfers=[
            (NS2DRP, ROUTER, TRANCHE, 1_000 * 10**18),
            (NS2DRP, TRANCHE, ROUTER, 400 * 10**18),
            (DAI, TRANCHE, ROUTER, 900 * 10**18),
        ],
        metadata=_base_metadata(),
    )
    client = _rpc(chain)

    assert custody.token_outflow(client, ROUTER, NS2DRP, {"logs": []}) == 600 * 10**18
    # A token the router only gained reports a negative outflow rather than zero. Flooring
    # it at zero would let the inflow cancel an outflow the backstop has to catch.
    assert custody.token_outflow(client, ROUTER, DAI, {"logs": []}) == -900 * 10**18


def test_an_unpriced_token_that_nets_to_zero_still_pages() -> None:
    """JetStream has no issuer feed, so neither dollar check can see it move."""
    unpriced = custody.checksum("0x58ff64966a89d62ffaa1b58876dd91a8ee307740")
    chain = _cash_return_chain()
    chain.metadata[unpriced] = ("jsUSDC", 18)
    chain.approvals = []
    chain.allowances = {}
    # The same amount arrives from the farm and leaves to a known venue, so the net is zero
    # and, with no price, it adds nothing to the outside or farm dollar totals either.
    chain.transfers = [
        (unpriced, FARM, ROUTER, 1_000 * 10**18),
        (unpriced, ROUTER, PSM, 1_000 * 10**18),
    ]
    chain.book = {CASH_BLOCK - 1: 4_288_572_728_380, CASH_BLOCK: 4_288_572_728_380}

    alert = _alert(chain, _log("CallSuccess", CASH_BLOCK))

    assert alert is not None
    assert alert.severity == AlertSeverity.HIGH
    assert "Net value unknown (no price for jsUSDC)." in alert.message
    assert "Sent 1,000 jsUSDC." in alert.message
    assert "1,000 jsUSDC in from the farm." in alert.message
