"""Tests for utils/related_tokens.py (token discovery from a contract's own getters)."""

import unittest
from unittest.mock import MagicMock, patch

import utils.related_tokens as related_tokens
from utils.erc20_metadata import ERC20Metadata
from utils.related_tokens import (
    MAX_GETTER_CALLS,
    RelatedToken,
    _address_getter_names,
    format_related_tokens_block,
    resolve_related_tokens,
)

DISTRIBUTOR = "0xaC6985D4dBcd89CCAD71DB9bf0309eaF57F064e8"
JANE = "0x333333330522F64EE8d0b3039c460b41670e3404"
TIMELOCK = "0x1dCcD4628d48a50C1A7adEA3848bcC869f08f8C2"
USD3 = "0x056B269Eb1f75477a8666ae8C7fE01b64dD55eCc"
USDC = "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"
_REAL_CALL_ASSET = related_tokens._call_asset


def _client_returning(raw: bytes | Exception) -> MagicMock:
    """A web3 client whose eth.call returns ``raw`` (or raises it)."""
    client = MagicMock()
    if isinstance(raw, Exception):
        client.eth.call.side_effect = raw
    else:
        client.eth.call.return_value = raw
    return client


class TestCallAsset(unittest.TestCase):
    """``_call_asset`` accepts exactly one ABI-encoded, nonzero address."""

    def _call(self, raw: bytes | Exception) -> str | None:
        with patch.object(related_tokens.ChainManager, "get_client", return_value=_client_returning(raw)):
            return related_tokens._call_asset(1, USD3)

    def test_decodes_address(self) -> None:
        self.assertEqual(self._call(bytes(12) + bytes.fromhex(USDC[2:])), USDC)

    def test_revert_is_not_a_vault(self) -> None:
        self.assertIsNone(self._call(ValueError("execution reverted")))

    def test_rejects_empty_zero_and_non_address_returns(self) -> None:
        self.assertIsNone(self._call(b""))  # no fallback, no code
        self.assertIsNone(self._call(bytes(32)))  # zero address
        self.assertIsNone(self._call((2**200).to_bytes(32, "big")))  # wider than an address
        self.assertIsNone(self._call(bytes(64)))  # more than one word


def _fn(name: str, mutability: str = "view", inputs=None, outputs=(("", "address"),)) -> dict:
    return {
        "type": "function",
        "name": name,
        "stateMutability": mutability,
        "inputs": inputs or [],
        "outputs": [{"name": n, "type": t} for n, t in outputs],
    }


class TestAddressGetterNames(unittest.TestCase):
    def test_selects_zero_arg_address_views(self) -> None:
        abi = [
            _fn("jane"),
            _fn("owner"),
            _fn("balanceOf", inputs=[{"name": "a", "type": "address"}]),  # takes args
            _fn("merkleRoot", outputs=(("", "bytes32"),)),  # wrong output type
            _fn("setRoot", mutability="nonpayable"),  # not a view
            _fn("pair", outputs=(("a", "address"), ("b", "address"))),  # two outputs
            {"type": "event", "name": "token"},  # not a function
        ]
        self.assertEqual(_address_getter_names(abi), ["jane", "owner"])

    def test_empty_abi(self) -> None:
        self.assertEqual(_address_getter_names([]), [])


class TestResolveRelatedTokens(unittest.TestCase):
    def setUp(self) -> None:
        related_tokens._cache.clear()
        # No test here may reach an RPC; the asset() tests below override this.
        patcher = patch.object(related_tokens, "_call_asset", return_value=None)
        self.mock_call_asset = patcher.start()
        self.addCleanup(patcher.stop)

    def test_asset_called_directly_when_abi_hides_it(self) -> None:
        """USD3 forwards asset() past its verified code: neither ABI lists it."""
        self.mock_call_asset.return_value = USDC
        metadata = {USDC.lower(): ERC20Metadata(symbol="USDC", decimals=6)}
        with (
            patch.object(related_tokens, "fetch_abi_entries", return_value=[]),
            patch.object(related_tokens, "fetch_erc20_metadata", side_effect=lambda _c, a: metadata.get(a.lower())),
        ):
            tokens = resolve_related_tokens(1, USD3)
        self.assertEqual(tokens, [RelatedToken(getter="asset", address=USDC, symbol="USDC", decimals=6)])
        self.assertEqual(tokens[0].source, "asset()")

    def test_asset_failure_keeps_getter_tokens(self) -> None:
        """A missing RPC client for asset() must not cost the getters their tokens."""
        metadata = {JANE.lower(): ERC20Metadata(symbol="JANE", decimals=18)}
        with (
            patch.object(related_tokens, "_call_asset", new=_REAL_CALL_ASSET),
            patch.object(related_tokens.ChainManager, "get_client", side_effect=RuntimeError("no provider")),
            patch.object(related_tokens, "fetch_abi_entries", return_value=[_fn("jane")]),
            patch.object(related_tokens, "_call_address_getters", return_value={"jane": JANE}),
            patch.object(related_tokens, "fetch_erc20_metadata", side_effect=lambda _c, a: metadata.get(a.lower())),
        ):
            tokens = resolve_related_tokens(1, DISTRIBUTOR)
        self.assertEqual([t.getter for t in tokens], ["jane"])

    def test_reverting_getter_batch_still_tries_asset(self) -> None:
        """web3 raises for the whole batch when one getter reverts; asset() must still run."""
        self.mock_call_asset.return_value = USDC
        metadata = {USDC.lower(): ERC20Metadata(symbol="USDC", decimals=6)}
        with (
            patch.object(related_tokens, "fetch_abi_entries", return_value=[_fn("owner"), _fn("broken")]),
            patch.object(related_tokens, "_call_address_getters", side_effect=ValueError("execution reverted")),
            patch.object(related_tokens, "fetch_erc20_metadata", side_effect=lambda _c, a: metadata.get(a.lower())),
        ):
            tokens = resolve_related_tokens(1, USD3)
        self.assertEqual([(t.getter, t.symbol) for t in tokens], [("asset", "USDC")])

    def test_asset_not_called_again_when_abi_getter_answered(self) -> None:
        metadata = {USDC.lower(): ERC20Metadata(symbol="USDC", decimals=6)}
        with (
            patch.object(related_tokens, "fetch_abi_entries", return_value=[_fn("asset")]),
            patch.object(related_tokens, "_call_address_getters", return_value={"asset": USDC}),
            patch.object(related_tokens, "fetch_erc20_metadata", side_effect=lambda _c, a: metadata.get(a.lower())),
        ):
            tokens = resolve_related_tokens(1, USD3)
        self.mock_call_asset.assert_not_called()
        self.assertEqual([t.getter for t in tokens], ["asset"])

    def test_keeps_erc20_getters_and_drops_the_rest(self) -> None:
        """owner() must filter itself out because it isn't a token — no name blocklist."""
        metadata = {JANE.lower(): ERC20Metadata(symbol="JANE", decimals=18)}
        with (
            patch.object(related_tokens, "fetch_abi_entries", return_value=[_fn("jane"), _fn("owner")]),
            patch.object(related_tokens, "_call_address_getters", return_value={"jane": JANE, "owner": TIMELOCK}),
            patch.object(related_tokens, "fetch_erc20_metadata", side_effect=lambda _c, a: metadata.get(a.lower())),
        ):
            tokens = resolve_related_tokens(1, DISTRIBUTOR)
        self.assertEqual(tokens, [RelatedToken(getter="jane", address=JANE, symbol="JANE", decimals=18)])
        self.assertEqual(tokens[0].source, "jane()")

    def test_target_that_is_itself_a_token(self) -> None:
        with (
            patch.object(related_tokens, "fetch_abi_entries", return_value=[]),
            patch.object(related_tokens, "fetch_erc20_metadata", return_value=ERC20Metadata(symbol="USDC", decimals=6)),
        ):
            tokens = resolve_related_tokens(1, JANE)
        self.assertEqual(tokens[0].getter, "self")
        self.assertEqual(tokens[0].source, "the target itself")

    def test_no_getters_returns_empty(self) -> None:
        with (
            patch.object(related_tokens, "fetch_abi_entries", return_value=[_fn("owner")]),
            patch.object(related_tokens, "_call_address_getters", return_value={"owner": TIMELOCK}),
            patch.object(related_tokens, "fetch_erc20_metadata", return_value=None),
        ):
            self.assertEqual(resolve_related_tokens(1, DISTRIBUTOR), [])

    def test_getter_calls_are_capped(self) -> None:
        abi = [_fn(f"token{i}") for i in range(MAX_GETTER_CALLS + 5)]
        with (
            patch.object(related_tokens, "fetch_abi_entries", return_value=abi),
            patch.object(related_tokens, "fetch_erc20_metadata", return_value=None),
            patch.object(related_tokens, "_call_address_getters", return_value={}) as mock_call,
        ):
            resolve_related_tokens(1, DISTRIBUTOR)
        self.assertEqual(len(mock_call.call_args[0][2]), MAX_GETTER_CALLS)

    def test_failure_is_swallowed(self) -> None:
        with (
            patch.object(related_tokens, "fetch_erc20_metadata", return_value=None),
            patch.object(related_tokens, "fetch_abi_entries", side_effect=RuntimeError("etherscan down")),
        ):
            self.assertEqual(resolve_related_tokens(1, DISTRIBUTOR), [])

    def test_result_is_cached_per_target(self) -> None:
        with (
            patch.object(related_tokens, "fetch_erc20_metadata", return_value=None),
            patch.object(related_tokens, "fetch_abi_entries", return_value=[]) as mock_abi,
        ):
            resolve_related_tokens(1, DISTRIBUTOR)
            resolve_related_tokens(1, DISTRIBUTOR)
        self.assertEqual(mock_abi.call_count, 1)

    def test_empty_target(self) -> None:
        self.assertEqual(resolve_related_tokens(1, ""), [])


class TestFormatRelatedTokensBlock(unittest.TestCase):
    def test_renders_getter_provenance_and_decimals(self) -> None:
        token = RelatedToken(getter="jane", address=JANE, symbol="JANE", decimals=18)
        block = format_related_tokens_block([(DISTRIBUTOR, [token])], {DISTRIBUTOR: "RewardsDistributor"})
        self.assertIn(f"{DISTRIBUTOR} (RewardsDistributor):", block)
        self.assertIn(f"  jane() -> {JANE} (JANE, 18 decimals)", block)

    def test_empty_when_nothing_resolved(self) -> None:
        self.assertEqual(format_related_tokens_block([(DISTRIBUTOR, [])]), "")
        self.assertEqual(format_related_tokens_block([]), "")


if __name__ == "__main__":
    unittest.main()
