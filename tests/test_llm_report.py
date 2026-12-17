"""Tests for the gist report renderer (utils/llm/report.py)."""

import unittest
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any
from unittest.mock import patch

from utils.calldata.decoder import MAX_BYTES_RECURSION_DEPTH, DecodedCall
from utils.llm.report import (
    SIBLING_OPERATIONS_HEADING,
    CallEntry,
    ReportContext,
    address_link,
    array_element_type,
    build_report,
    build_title,
    explorer_address_url,
    format_address_links_block,
    format_call_flow,
    format_reference_table,
    iter_address_values,
    tuple_component_types,
)
from utils.related_tokens import RelatedToken

REGISTRY = "0xF5f2718708f471e43968271956CC01aaA8c46119"
FARM = "0x79e1b8e45932a7c802ea3dab3844e5dea68d971f"
FARM_CKS = "0x79e1B8e45932A7C802eA3dAb3844e5DEa68d971f"
TIMELOCK = "0x4B174afbeD7b98BA01F50E36109EEE5e6d327c32"
DROP = "0xE4C72b4dE5b0F9ACcEA880Ad0b1F944F85A9dAA0"


def _add_farms_ctx(**overrides) -> ReportContext:
    call = DecodedCall(
        function_name="addFarms",
        signature="addFarms(uint256,address[])",
        params=[("uint256", 2), ("address[]", (FARM,))],
    )
    defaults: dict[str, Any] = {
        "entries": [CallEntry(target=REGISTRY, call=call, param_names=["_type", "_farms"], original_index=1)],
        "chain_id": 1,
        "labels": {REGISTRY: "FarmRegistry"},
        "protocol": "INFINIFI",
        "label": "Infinifi Shorttimelock",
        "from_address": TIMELOCK,
    }
    defaults.update(overrides)
    ctx = ReportContext(**defaults)
    numbered = []
    for i, entry in enumerate(ctx.entries, start=1):
        numbered.append(entry if entry.original_index is not None else replace(entry, original_index=i))
    return replace(ctx, entries=numbered) if numbered != list(ctx.entries) else ctx


class TestAddressLink(unittest.TestCase):
    def test_full_checksummed_address_is_linked(self) -> None:
        result = address_link(FARM, 1)
        self.assertEqual(result, f"[`{FARM_CKS}`](https://etherscan.io/address/{FARM_CKS})")

    def test_label_is_appended(self) -> None:
        self.assertTrue(address_link(REGISTRY, 1, {REGISTRY: "FarmRegistry"}).endswith("(FarmRegistry)"))

    def test_chain_specific_explorer(self) -> None:
        self.assertIn("arbiscan.io", address_link(FARM, 42161))
        self.assertIn("basescan.org", address_link(FARM, 8453))

    def test_unknown_chain_falls_back_to_plain_code(self) -> None:
        self.assertEqual(address_link(FARM, 999999), f"`{FARM_CKS}`")
        self.assertEqual(explorer_address_url(999999, FARM), "")

    def test_non_address_passes_through(self) -> None:
        self.assertEqual(address_link("not-an-address", 1), "not-an-address")


class TestAddressLinksBlock(unittest.TestCase):
    def test_lists_one_markdown_link_per_address(self) -> None:
        block = format_address_links_block([REGISTRY, FARM], 1, {REGISTRY: "FarmRegistry"})
        self.assertIn(f"- [`{REGISTRY}`](https://etherscan.io/address/{REGISTRY}) (FarmRegistry)", block)
        self.assertIn(f"- [`{FARM_CKS}`](https://etherscan.io/address/{FARM_CKS})", block)

    def test_empty_when_chain_has_no_explorer(self) -> None:
        self.assertEqual(format_address_links_block([REGISTRY], 999999), "")


class TestFormatCallFlow(unittest.TestCase):
    def test_renders_sender_target_and_params(self) -> None:
        flow = format_call_flow(_add_farms_ctx())
        self.assertIn(f"**From:** [`{TIMELOCK}`](https://etherscan.io/address/{TIMELOCK})", flow)
        self.assertIn("1. **`addFarms(uint256,address[])`**", flow)
        self.assertIn(f"on [`{REGISTRY}`](https://etherscan.io/address/{REGISTRY}) (FarmRegistry)", flow)
        self.assertIn("- `uint256 _type`: `2`", flow)
        self.assertIn(f"     - [`{FARM_CKS}`](https://etherscan.io/address/{FARM_CKS})", flow)

    def test_bare_types_when_param_names_unknown(self) -> None:
        ctx = _add_farms_ctx(
            entries=[
                CallEntry(
                    target=REGISTRY,
                    call=DecodedCall(function_name="setFee", signature="setFee(uint256)", params=[("uint256", 2500)]),
                )
            ]
        )
        self.assertIn("- `uint256`: `2,500`", format_call_flow(ctx))

    def test_no_inputs_marker(self) -> None:
        ctx = _add_farms_ctx(
            entries=[CallEntry(target=REGISTRY, call=DecodedCall(function_name="pause", signature="pause()"))]
        )
        self.assertIn("_no inputs_", format_call_flow(ctx))

    def test_eth_value_shown(self) -> None:
        ctx = _add_farms_ctx(
            entries=[
                CallEntry(
                    target=REGISTRY,
                    call=DecodedCall(function_name="deposit", signature="deposit()"),
                    value=10**18,
                )
            ]
        )
        self.assertIn("**ETH value:** `1.000000` ETH", format_call_flow(ctx))

    def test_zero_sender_omitted(self) -> None:
        ctx = _add_farms_ctx(from_address="0x" + "00" * 20)
        self.assertNotIn("**From:**", format_call_flow(ctx))

    def test_numbered_across_batch(self) -> None:
        call = DecodedCall(function_name="pause", signature="pause()")
        ctx = _add_farms_ctx(
            entries=[CallEntry(target=REGISTRY, call=call), CallEntry(target=FARM, call=call)],
        )
        flow = format_call_flow(ctx)
        self.assertIn("1. **`pause()`**", flow)
        self.assertIn("2. **`pause()`**", flow)

    def test_nested_bytes_decoded(self) -> None:
        # `0x8456cb59` is pause() — a known selector, resolvable offline.
        outer = DecodedCall(
            function_name="upgradeToAndCall",
            signature="upgradeToAndCall(address,bytes)",
            params=[("address", FARM), ("bytes", "0x8456cb59")],
        )
        flow = format_call_flow(_add_farms_ctx(entries=[CallEntry(target=REGISTRY, call=outer)]))
        self.assertIn("↳ `pause()`", flow)

    def test_nested_recursion_capped(self) -> None:
        self_referential = DecodedCall(
            function_name="wrap",
            signature="wrap(bytes)",
            params=[("bytes", "0xfeedfacefeedfacefeedfacefeedfacefeedface")],
        )
        ctx = _add_farms_ctx(entries=[CallEntry(target=REGISTRY, call=self_referential)])
        with patch("utils.llm.report.try_decode_inner_calldata", return_value=self_referential):
            flow = format_call_flow(ctx)
        self.assertEqual(flow.count("↳"), MAX_BYTES_RECURSION_DEPTH)

    def test_empty_without_entries(self) -> None:
        self.assertEqual(format_call_flow(_add_farms_ctx(entries=[])), "")


class TestCompositeParams(unittest.TestCase):
    """Addresses nested in tuple/struct args must still render as explorer links."""

    def _flow(self, signature: str, params: list) -> str:
        call = DecodedCall(function_name=signature.split("(")[0], signature=signature, params=params)
        return format_call_flow(_add_farms_ctx(entries=[CallEntry(target=REGISTRY, call=call)]))

    def test_type_decomposition(self) -> None:
        self.assertEqual(array_element_type("uint256[3]"), "uint256")
        self.assertEqual(array_element_type("(address,uint256)[]"), "(address,uint256)")
        self.assertIsNone(array_element_type("address"))
        self.assertEqual(tuple_component_types("(address,uint256)"), ["address", "uint256"])
        self.assertEqual(tuple_component_types("(address,(address,uint256))"), ["address", "(address,uint256)"])
        self.assertIsNone(tuple_component_types("address[]"))

    def test_tuple_addresses_linked(self) -> None:
        flow = self._flow("configure((address,uint256))", [("(address,uint256)", (FARM, 5))])
        self.assertIn(f"     - `address`: [`{FARM_CKS}`](https://etherscan.io/address/{FARM_CKS})", flow)
        self.assertIn("     - `uint256`: `5`", flow)
        self.assertNotIn(FARM, flow)  # no raw lowercase tuple dump

    def test_array_of_tuples_indexed(self) -> None:
        flow = self._flow("setCaps((address,uint256)[])", [("(address,uint256)[]", ((FARM, 5), (REGISTRY, 9)))])
        self.assertIn("     - `[0]`:", flow)
        self.assertIn("     - `[1]`:", flow)
        self.assertIn(f"https://etherscan.io/address/{FARM_CKS}", flow)
        self.assertIn(f"https://etherscan.io/address/{REGISTRY}", flow)

    def test_nested_tuple_addresses_linked(self) -> None:
        flow = self._flow("init((address,(address,uint256)))", [("(address,(address,uint256))", (REGISTRY, (FARM, 1)))])
        self.assertIn(f"https://etherscan.io/address/{FARM_CKS}", flow)

    def test_scalar_array_rendering_unchanged(self) -> None:
        """Plain address[] keeps its compact, index-free bullets."""
        flow = self._flow("addFarms(address[])", [("address[]", (FARM,))])
        self.assertIn(f"     - [`{FARM_CKS}`](https://etherscan.io/address/{FARM_CKS})", flow)
        self.assertNotIn("`[0]`", flow)

    def test_arity_mismatch_falls_back_to_scalar(self) -> None:
        """A value that doesn't match its tuple type is printed, not crashed on."""
        flow = self._flow("configure((address,uint256))", [("(address,uint256)", (FARM,))])
        self.assertIn("`(address,uint256)`:", flow)

    def test_iter_address_values_walks_composites(self) -> None:
        self.assertEqual(list(iter_address_values("(address,uint256)", (FARM, 5))), [FARM])
        self.assertEqual(list(iter_address_values("(address,uint256)[]", ((FARM, 5), (REGISTRY, 9)))), [FARM, REGISTRY])
        self.assertEqual(list(iter_address_values("uint256", 5)), [])
        self.assertEqual(list(iter_address_values("address", FARM)), [FARM])


class TestAmountAnnotation(unittest.TestCase):
    """Raw amounts get a hint only when signature/index or self-token evidence says so."""

    JANE = RelatedToken(getter="jane", address="0x333333330522F64EE8d0b3039c460b41670e3404", symbol="JANE", decimals=18)
    USDC = RelatedToken(getter="self", address=REGISTRY, symbol="USDC", decimals=6)
    ASSET = RelatedToken(getter="asset", address=FARM, symbol="USDC", decimals=6)

    def test_standard_transfer_amount_annotated_without_names(self) -> None:
        call = DecodedCall(
            function_name="transfer",
            signature="transfer(address,uint256)",
            params=[("address", FARM), ("uint256", 1_000_000)],
        )
        entry = CallEntry(target=REGISTRY, call=call, amount_token=self.USDC)
        self.assertIn("(≈ 1 USDC)", format_call_flow(_add_farms_ctx(entries=[entry])))

    def test_emissions_not_annotated_from_related_token_alone(self) -> None:
        call = DecodedCall(
            function_name="setEpochEmissions",
            signature="setEpochEmissions(uint256,uint256)",
            params=[("uint256", 43), ("uint256", 5499673832374850402183062)],
        )
        entry = CallEntry(target=REGISTRY, call=call, param_names=["_epoch", "emissions"], amount_token=self.JANE)
        self.assertNotIn("≈", format_call_flow(_add_farms_ctx(entries=[entry])))

    def test_timestamp_not_annotated_as_token_amount(self) -> None:
        call = DecodedCall(
            function_name="setUnlockTime",
            signature="setUnlockTime(uint256)",
            params=[("uint256", 1_800_000_000)],
        )
        entry = CallEntry(target=REGISTRY, call=call, param_names=["timestamp"], amount_token=self.USDC)
        flow = format_call_flow(_add_farms_ctx(entries=[entry]))
        self.assertIn("`1,800,000,000`", flow)
        self.assertNotIn("USDC", flow)
        self.assertNotIn("≈", flow)

    def test_unnamed_abi_suppresses_non_movement_hints(self) -> None:
        call = DecodedCall(
            function_name="setCap",
            signature="setCap(uint256)",
            params=[("uint256", 1_800_000_000)],
        )
        entry = CallEntry(target=REGISTRY, call=call, param_names=None, amount_token=self.USDC)
        self.assertNotIn("≈", format_call_flow(_add_farms_ctx(entries=[entry])))

    def test_shares_do_not_inherit_asset_decimals(self) -> None:
        call = DecodedCall(
            function_name="deposit",
            signature="deposit(uint256,uint256)",
            params=[("uint256", 5_000_000), ("uint256", 10**18)],
        )
        entry = CallEntry(target=REGISTRY, call=call, param_names=["assets", "shares"], amount_token=self.ASSET)
        flow = format_call_flow(_add_farms_ctx(entries=[entry]))
        self.assertNotIn("≈", flow)

    def test_share_transfer_does_not_inherit_asset_decimals(self) -> None:
        call = DecodedCall(
            function_name="transfer",
            signature="transfer(address,uint256)",
            params=[("address", FARM), ("uint256", 10**18)],
        )
        entry = CallEntry(
            target=REGISTRY,
            call=call,
            param_names=["to", "shares"],
            amount_token=self.ASSET,
        )
        flow = format_call_flow(_add_farms_ctx(entries=[entry]))
        self.assertNotIn("≈", flow)
        self.assertNotIn("USDC", flow)

    def test_unnamed_vault_transfer_does_not_use_asset_token(self) -> None:
        call = DecodedCall(
            function_name="transfer",
            signature="transfer(address,uint256)",
            params=[("address", FARM), ("uint256", 10**18)],
        )
        entry = CallEntry(target=REGISTRY, call=call, amount_token=self.ASSET)
        self.assertNotIn("≈", format_call_flow(_add_farms_ctx(entries=[entry])))

    def test_vault_assets_param_uses_asset_token(self) -> None:
        """USD3.releaseRingFence(_assets) reads in USDC, the vault's asset()."""
        call = DecodedCall(
            function_name="releaseRingFence",
            signature="releaseRingFence(uint256)",
            params=[("uint256", 6_738_000_000_000)],
        )
        entry = CallEntry(target=REGISTRY, call=call, param_names=["_assets"], asset_token=self.ASSET)
        self.assertIn("(≈ 6,738,000 USDC)", format_call_flow(_add_farms_ctx(entries=[entry])))

    def test_vault_shares_and_amount_ignore_asset_token(self) -> None:
        call = DecodedCall(
            function_name="redeem",
            signature="redeem(uint256,uint256,uint256)",
            params=[("uint256", 5_000_000), ("uint256", 7_000_000), ("uint256", 9_000_000)],
        )
        entry = CallEntry(
            target=REGISTRY, call=call, param_names=["shares", "amount", "assets"], asset_token=self.ASSET
        )
        flow = format_call_flow(_add_farms_ctx(entries=[entry]))
        self.assertEqual(flow.count("≈"), 1)
        self.assertIn("`9,000,000` (≈ 9 USDC)", flow)

    def test_asset_token_needs_the_asset_getter(self) -> None:
        """A token from another getter never scales an ``assets`` argument."""
        call = DecodedCall(function_name="f", signature="f(uint256)", params=[("uint256", 10**18)])
        entry = CallEntry(target=REGISTRY, call=call, param_names=["assets"], asset_token=self.JANE)
        self.assertNotIn("≈", format_call_flow(_add_farms_ctx(entries=[entry])))

    def test_self_token_assets_param_annotated(self) -> None:
        call = DecodedCall(
            function_name="mint",
            signature="mint(uint256)",
            params=[("uint256", 1_000_000)],
        )
        entry = CallEntry(target=REGISTRY, call=call, param_names=["assets"], amount_token=self.USDC)
        self.assertIn("(≈ 1 USDC)", format_call_flow(_add_farms_ctx(entries=[entry])))

    def test_nested_tuple_uint_not_annotated(self) -> None:
        call = DecodedCall(
            function_name="configure",
            signature="configure((address,uint256))",
            params=[("(address,uint256)", (FARM, 1_800_000_000))],
        )
        entry = CallEntry(target=REGISTRY, call=call, amount_token=self.USDC)
        flow = format_call_flow(_add_farms_ctx(entries=[entry]))
        self.assertIn("`1,800,000,000`", flow)
        self.assertNotIn("≈", flow)

    def test_sub_token_transfer_keeps_one_truncated_decimal(self) -> None:
        call = DecodedCall(
            function_name="transfer",
            signature="transfer(address,uint256)",
            params=[("address", FARM), ("uint256", 590_000)],
        )
        entry = CallEntry(target=REGISTRY, call=call, amount_token=self.USDC)
        self.assertIn("(≈ 0.5 USDC)", format_call_flow(_add_farms_ctx(entries=[entry])))

    def test_non_uint_types_untouched(self) -> None:
        call = DecodedCall(function_name="setRoot", signature="setRoot(bytes32)", params=[("bytes32", b"\\x01" * 32)])
        entry = CallEntry(target=REGISTRY, call=call, amount_token=self.JANE)
        self.assertNotIn("≈", format_call_flow(_add_farms_ctx(entries=[entry])))


class TestBuildTitle(unittest.TestCase):
    NOW = datetime(2026, 8, 11, 10, 0, tzinfo=timezone.utc)

    def test_contract_timestamp_and_risk(self) -> None:
        title = build_title(_add_farms_ctx(), "LOW", now=self.NOW)
        self.assertEqual(title, "Infinifi Shorttimelock - 11/08/2026 10:00 - LOW")

    def test_risk_omitted_when_unknown(self) -> None:
        self.assertEqual(build_title(_add_farms_ctx(), now=self.NOW), "Infinifi Shorttimelock - 11/08/2026 10:00")

    def test_falls_back_to_protocol_then_fallback(self) -> None:
        self.assertEqual(
            build_title(_add_farms_ctx(label=""), "LOW", now=self.NOW), "INFINIFI - 11/08/2026 10:00 - LOW"
        )
        self.assertEqual(
            build_title(_add_farms_ctx(label="", protocol=""), "LOW", now=self.NOW, fallback="AI Report"),
            "AI Report - 11/08/2026 10:00 - LOW",
        )


class TestReferenceTable(unittest.TestCase):
    def test_renders_executor_target_argument_and_protocol_context(self) -> None:
        ctx = _add_farms_ctx(
            labels={REGISTRY: "FarmRegistry", FARM_CKS: "New Silver 2 Senior", DROP: "New Silver Series 2 DROP"},
            label_address=TIMELOCK,
            related_addresses=[FARM, DROP],
        )

        table = format_reference_table(ctx)

        self.assertIn("| Address | Label | Role |", table)
        self.assertIn(f"| [`{TIMELOCK}`](https://etherscan.io/address/{TIMELOCK}) | Infinifi Shorttimelock |", table)
        self.assertIn(
            f"| [`{REGISTRY}`](https://etherscan.io/address/{REGISTRY}) | FarmRegistry | Call target |", table
        )
        self.assertIn("New Silver 2 Senior | Calldata argument; Protocol context |", table)
        self.assertIn("New Silver Series 2 DROP | Protocol context |", table)
        self.assertNotIn("Passed as", table)

    def test_deduplicates_repeated_addresses_and_roles(self) -> None:
        call = _add_farms_ctx().entries[0]
        ctx = _add_farms_ctx(entries=[call, call], related_addresses=[REGISTRY])

        table = format_reference_table(ctx)

        self.assertEqual(table.count(f"| [`{REGISTRY}`](https://etherscan.io/address/{REGISTRY})"), 1)
        self.assertIn("| FarmRegistry | Call target; Protocol context |", table)

    def test_merges_every_role_of_one_address(self) -> None:
        set_rate = DecodedCall(function_name="setRate", signature="setRate(uint256)", params=[("uint256", 1)])
        pause = DecodedCall(function_name="pause", signature="pause()")
        set_owner = DecodedCall(
            function_name="setOwner",
            signature="setOwner(address)",
            params=[("address", REGISTRY)],
        )
        ctx = _add_farms_ctx(
            entries=[
                CallEntry(target=REGISTRY, call=set_rate),
                CallEntry(target=REGISTRY, call=pause),
                CallEntry(target=DROP, call=set_owner, param_names=["owner"]),
            ],
        )

        row = next(line for line in format_reference_table(ctx).splitlines() if line.startswith(f"| [`{REGISTRY}`]"))

        self.assertTrue(row.endswith("| Call target; Calldata argument |"))

    def test_escapes_dynamic_table_text(self) -> None:
        ctx = _add_farms_ctx(labels={REGISTRY: "Farm | Registry\nMain"})
        self.assertIn("Farm \\| Registry Main", format_reference_table(ctx))

    def test_includes_addresses_from_nested_calldata(self) -> None:
        transfer = "0xa9059cbb" + FARM[2:].zfill(64) + f"{1:064x}"
        outer = DecodedCall(function_name="execute", signature="execute(bytes)", params=[("bytes", transfer)])
        ctx = _add_farms_ctx(entries=[CallEntry(target=REGISTRY, call=outer)])

        table = format_reference_table(ctx)

        self.assertIn(f"[`{FARM_CKS}`](https://etherscan.io/address/{FARM_CKS}) | — | Calldata argument |", table)

    def test_includes_addresses_from_bytes_array_payloads(self) -> None:
        transfer = "0xa9059cbb" + FARM[2:].zfill(64) + f"{1:064x}"
        batch = DecodedCall(
            function_name="executeBatch",
            signature="executeBatch(bytes[])",
            params=[("bytes[]", (transfer,))],
        )
        ctx = _add_farms_ctx(entries=[CallEntry(target=REGISTRY, call=batch)])

        table = format_reference_table(ctx)

        self.assertIn(f"[`{FARM_CKS}`](https://etherscan.io/address/{FARM_CKS}) | — | Calldata argument |", table)

    def test_includes_addresses_from_tuple_payloads(self) -> None:
        transfer = "0xa9059cbb" + FARM[2:].zfill(64) + f"{1:064x}"
        wrapper = DecodedCall(
            function_name="execute",
            signature="execute((address,bytes))",
            params=[("(address,bytes)", (REGISTRY, transfer))],
        )
        ctx = _add_farms_ctx(entries=[CallEntry(target=DROP, call=wrapper)])

        table = format_reference_table(ctx)

        self.assertIn(f"[`{FARM_CKS}`](https://etherscan.io/address/{FARM_CKS}) | — | Calldata argument |", table)

    def test_empty_without_addresses(self) -> None:
        self.assertEqual(format_reference_table(ReportContext()), "")

    def test_addresses_already_shown_are_skipped(self) -> None:
        """The call flow links every target and argument; the table must not repeat them."""
        ctx = _add_farms_ctx(related_addresses=[DROP])
        table = format_reference_table(ctx, shown=f"see {REGISTRY.lower()} and {FARM_CKS} and {TIMELOCK}")
        self.assertNotIn(REGISTRY, table)
        self.assertNotIn(FARM_CKS, table)
        self.assertIn(DROP, table)


class TestBuildReport(unittest.TestCase):
    def test_sections_in_order(self) -> None:
        # DROP is resolved by protocol context but never linked in the body, so it gets a Reference row.
        ctx = _add_farms_ctx(related_addresses=[DROP])
        report = build_report("Registers a type-2 farm.", "Long analysis.", ctx, "MEDIUM")
        self.assertLess(report.index("## Summary"), report.index("## Analysis"))
        self.assertLess(report.index("## Analysis"), report.index("## Call Flow"))
        self.assertLess(report.index("## Call Flow"), report.index("## Reference"))

    def test_metadata_header(self) -> None:
        report = build_report("Summary.", "Analysis.", _add_farms_ctx(label_address=TIMELOCK), "HIGH")
        self.assertIn("- **Protocol:** INFINIFI", report)
        self.assertIn(
            f"- **Contract:** Infinifi Shorttimelock — [`{TIMELOCK}`](https://etherscan.io/address/{TIMELOCK})",
            report,
        )
        self.assertIn("- **Chain:** Mainnet (chain id 1)", report)
        self.assertIn("- **Risk:** HIGH", report)
        self.assertNotIn("**Model:**", report)
        self.assertNotIn("**Time:**", report)
        self.assertNotIn("**Nonce:**", report)
        self.assertNotIn("**Safe URL:**", report)

    def test_safe_queue_metadata(self) -> None:
        url = "https://app.safe.global/transactions/queue?safe=eth:0xFEB4acf3df3cDEA7399794D0869ef76A6EfAff52"
        report = build_report("Summary.", "Analysis.", _add_farms_ctx(nonce=0, safe_url=url), "LOW")
        self.assertIn("- **Nonce:** 0\n", report)
        self.assertIn(f"- **Safe URL:** [{url}]({url})", report)
        self.assertLess(report.index("**Chain:**"), report.index("**Nonce:**"))
        self.assertLess(report.index("**Safe URL:**"), report.index("**Risk:**"))

    def test_safe_url_that_breaks_markdown_is_omitted(self) -> None:
        report = build_report(
            "Summary.",
            "Analysis.",
            _add_farms_ctx(nonce=1, safe_url="https://app.safe.global/queue?safe=eth:0xabc)"),
        )
        self.assertIn("- **Nonce:** 1\n", report)
        self.assertNotIn("**Safe URL:**", report)

    def test_contract_unlinked_without_label_address(self) -> None:
        report = build_report("Summary.", "Analysis.", _add_farms_ctx())
        self.assertIn("- **Contract:** Infinifi Shorttimelock\n", report)

    def test_model_metadata_is_plain_text(self) -> None:
        report = build_report(
            "Summary.",
            "Analysis.",
            _add_farms_ctx(),
            model_names=("model_[link](https://example.com)<b>*`\\\n- injected",),
        )
        self.assertIn(
            r"- **Model:** model\_\[link\](https://example.com)&lt;b&gt;\*\`\\ - injected",
            report,
        )
        self.assertNotIn("\n- injected", report)

    def test_zero_generation_time_is_shown(self) -> None:
        report = build_report("Summary.", "Analysis.", _add_farms_ctx(), elapsed_s=0)
        self.assertIn("- **Time:** 0.0s", report)

    def test_contract_unlinked_on_chain_without_explorer(self) -> None:
        ctx = _add_farms_ctx(chain_id=999999, label_address=TIMELOCK)
        self.assertIn("- **Contract:** Infinifi Shorttimelock\n", build_report("S.", "A.", ctx))

    def test_redundant_analysis_heading_stripped(self) -> None:
        report = build_report("Summary.", "## Detailed Analysis\n\nThe call registers a farm.", _add_farms_ctx())
        self.assertEqual(report.count("Analysis"), 1)
        self.assertIn("The call registers a farm.", report)

    def test_sibling_operations_listed_after_own_sections(self) -> None:
        ctx = _add_farms_ctx(
            context_note="Executed via DELEGATECALL.",
            sibling_operations="- Operation 0x02:\n  - releaseRingFence(1) on 0xUSD3",
            state_read_notes="Unavailable: x",
            related_addresses=["0x333333330522F64EE8d0b3039c460b41670e3404"],
        )
        report = build_report("Summary.", "Analysis.", ctx)
        sibling = report.index(f"## {SIBLING_OPERATIONS_HEADING}")
        self.assertLess(report.index("## Execution Context"), report.index("## Analysis"))
        self.assertLess(report.index("## Call Flow"), sibling)
        self.assertLess(report.index("## Current State"), sibling)
        self.assertLess(sibling, report.index("## Reference"))
        self.assertIn("releaseRingFence(1) on 0xUSD3", report[sibling:])
        self.assertNotIn("releaseRingFence", report.split("## Execution Context", 1)[1].split("##", 1)[0])

    def test_own_subheadings_kept(self) -> None:
        report = build_report("Summary.", "### Call Breakdown\n\nDetails.", _add_farms_ctx())
        self.assertIn("### Call Breakdown", report)

    def test_risk_omitted_when_unknown(self) -> None:
        self.assertNotIn("**Risk:**", build_report("Summary.", "Analysis.", _add_farms_ctx()))

    def test_empty_without_content(self) -> None:
        self.assertEqual(build_report("", "", _add_farms_ctx(entries=[])), "")

    def test_reference_omitted_when_the_body_links_every_address(self) -> None:
        report = build_report("Summary.", "Analysis.", _add_farms_ctx())
        self.assertNotIn("## Reference", report)

    def test_call_flow_without_llm_prose(self) -> None:
        report = build_report("", "", _add_farms_ctx())
        self.assertIn("## Call Flow", report)
        self.assertNotIn("## Analysis", report)


if __name__ == "__main__":
    unittest.main()


class TestRoleNameAnnotation(unittest.TestCase):
    """The call flow names a bytes32 role instead of showing only its digest."""

    MINTER = "0x615a688d53344290b742a2e72e4f187e5b88227c01f9d77ce2406d32f8bd0eda"
    VAULT = "0xa69e4155F62C097cE92DaAdeF7A925dD40907C0C"

    def _flow(self, role_names: dict[str, str]) -> str:
        # Raw bytes, matching what `decode_calldata` actually stores for bytes32.
        call = DecodedCall(
            function_name="grantRole",
            signature="grantRole(bytes32,address)",
            params=[("bytes32", bytes.fromhex(self.MINTER[2:])), ("address", self.VAULT)],
        )
        return format_call_flow(
            _add_farms_ctx(
                entries=[CallEntry(target=REGISTRY, call=call, param_names=["role", "account"], role_names=role_names)]
            )
        )

    def test_resolved_role_is_named(self) -> None:
        flow = self._flow({self.MINTER: "RECEIPT_TOKEN_MINTER"})
        self.assertIn("role **RECEIPT_TOKEN_MINTER**", flow)
        # The digest stays visible so the reader can still verify it.
        self.assertIn(self.MINTER, flow)

    def test_unresolved_role_renders_unchanged(self) -> None:
        self.assertNotIn("role **", self._flow({}))

    def test_lookup_is_case_insensitive(self) -> None:
        self.assertIn("role **RECEIPT_TOKEN_MINTER**", self._flow({self.MINTER.lower(): "RECEIPT_TOKEN_MINTER"}))


class TestUndecodedCallEntries(unittest.TestCase):
    """Unknown payloads stay in the call flow with original indices and raw data."""

    def test_unknown_middle_call_keeps_index_payload_and_value(self) -> None:
        pause = DecodedCall(function_name="pause", signature="pause()")
        ctx = _add_farms_ctx(
            entries=[
                CallEntry(target=REGISTRY, call=pause, original_index=1, decode_status="decoded"),
                CallEntry(
                    target=FARM,
                    call=None,
                    value=10**18,
                    raw_calldata="0xdeadbeef",
                    original_index=2,
                    decode_status="unknown_selector",
                ),
                CallEntry(target=DROP, call=pause, original_index=3, decode_status="decoded"),
            ]
        )
        flow = format_call_flow(ctx)
        self.assertIn("1. **`pause()`**", flow)
        self.assertIn("2. **Undecoded calldata**", flow)
        self.assertIn(f"https://etherscan.io/address/{FARM_CKS}", flow)
        self.assertIn("`0xdeadbeef`", flow)
        self.assertIn("**ETH value:** `1.000000` ETH", flow)
        self.assertIn("**Decode status:** `unknown_selector`", flow)
        self.assertIn("3. **`pause()`**", flow)

    def test_stored_index_not_renumbered_by_enumerate(self) -> None:
        pause = DecodedCall(function_name="pause", signature="pause()")
        ctx = _add_farms_ctx(
            entries=[
                CallEntry(target=REGISTRY, call=pause, original_index=1),
                CallEntry(target=FARM, call=pause, original_index=3),
            ]
        )
        flow = format_call_flow(ctx)
        self.assertIn("1. **`pause()`**", flow)
        self.assertIn("3. **`pause()`**", flow)
        self.assertNotIn("2. **`pause()`**", flow)

    def test_empty_calldata_not_asserted_as_transfer(self) -> None:
        ctx = _add_farms_ctx(
            entries=[
                CallEntry(
                    target=FARM,
                    call=None,
                    value=5 * 10**17,
                    raw_calldata="0x",
                    original_index=1,
                    decode_status="empty_calldata",
                )
            ]
        )
        flow = format_call_flow(ctx)
        self.assertIn("**Empty calldata**", flow)
        self.assertIn("no function selector", flow)
        self.assertIn("`0x`", flow)
        self.assertNotIn("Native ETH transfer", flow)
        self.assertNotIn("delivered", flow.lower())

    def test_short_nonempty_payload_is_unknown_selector(self) -> None:
        ctx = _add_farms_ctx(
            entries=[
                CallEntry(
                    target=FARM,
                    call=None,
                    raw_calldata="0x1234",
                    original_index=1,
                    decode_status="unknown_selector",
                )
            ]
        )
        flow = format_call_flow(ctx)
        self.assertIn("**Undecoded calldata**", flow)
        self.assertIn("`0x1234`", flow)
        self.assertIn("unknown_selector", flow)
        self.assertNotIn("Empty calldata", flow)
        self.assertNotIn("Native ETH transfer", flow)

    def test_unknown_target_still_in_reference_table(self) -> None:
        ctx = _add_farms_ctx(
            entries=[
                CallEntry(
                    target=FARM,
                    call=None,
                    raw_calldata="0xdeadbeef",
                    original_index=1,
                    decode_status="unknown_selector",
                )
            ]
        )
        table = format_reference_table(ctx)
        self.assertIn(f"[`{FARM_CKS}`](https://etherscan.io/address/{FARM_CKS}) | — | Call target |", table)

    def test_all_unknown_report_has_no_risk_tag(self) -> None:
        ctx = _add_farms_ctx(
            entries=[
                CallEntry(
                    target=FARM,
                    call=None,
                    raw_calldata="0xdeadbeef",
                    original_index=1,
                    decode_status="unknown_selector",
                )
            ]
        )
        summary = "Could not decode 1 call in this batch. See the linked report for original indices, targets, values, and payloads."
        report = build_report(summary, "", ctx, risk_tag="")
        title = build_title(ctx, risk_tag="", now=datetime(2026, 8, 11, 10, 0, tzinfo=timezone.utc))
        self.assertNotIn("**Risk:**", report)
        self.assertNotIn(" LOW", title)
        self.assertNotIn("- LOW", title)
        self.assertIn("## Call Flow", report)
        self.assertNotIn("## Analysis", report)


class TestDigitGrouping(unittest.TestCase):
    """Narrow int types carry identifiers, so they must not read as quantities."""

    @staticmethod
    def _flow(type_str: str, value: int, name: str) -> str:
        call = DecodedCall(function_name="f", signature=f"f({type_str})", params=[(type_str, value)])
        ctx = ReportContext(entries=[CallEntry(target=REGISTRY, call=call, param_names=[name])], chain_id=1)
        return format_call_flow(ctx)

    def test_narrow_uint_identifier_is_not_grouped(self) -> None:
        self.assertIn("`30183`", self._flow("uint32", 30183, "_eid"))
        self.assertNotIn("30,183", self._flow("uint32", 30183, "_eid"))

    def test_uint64_nonce_is_not_grouped(self) -> None:
        self.assertIn("`1234567`", self._flow("uint64", 1234567, "nonce"))

    def test_wide_uint_quantity_keeps_grouping(self) -> None:
        flow = self._flow("uint256", 5708604366258097914860884, "emissions")
        self.assertIn("`5,708,604,366,258,097,914,860,884`", flow)


class TestDurationParams(unittest.TestCase):
    """Delay/period arguments say they count seconds and how long that is."""

    def _flow(self, call: DecodedCall, names: list[str] | None = None) -> str:
        entry = CallEntry(target=TIMELOCK, call=call, param_names=names, original_index=1)
        return format_call_flow(_add_farms_ctx(entries=[entry]))

    def test_named_delay_converted(self) -> None:
        call = DecodedCall(function_name="setCooldown", signature="setCooldown(uint256)", params=[("uint256", 172800)])
        self.assertIn("- `uint256 cooldownDuration`: `172,800` seconds (2d)", self._flow(call, ["cooldownDuration"]))

    def test_timelock_schedule_delay_converted_without_names(self) -> None:
        call = DecodedCall(
            function_name="scheduleBatch",
            signature="scheduleBatch(address[],uint256[],bytes[],bytes32,bytes32,uint256)",
            params=[
                ("address[]", ()),
                ("uint256[]", ()),
                ("bytes[]", ()),
                ("bytes32", b"\0" * 32),
                ("bytes32", b"\0" * 32),
                ("uint256", 86400),
            ],
        )
        self.assertIn("- `uint256`: `86,400` seconds (1d)", self._flow(call))

    def test_voting_delay_left_raw(self) -> None:
        call = DecodedCall(
            function_name="setVotingDelay", signature="setVotingDelay(uint48)", params=[("uint48", 7200)]
        )
        flow = self._flow(call, ["newVotingDelay"])
        self.assertIn("- `uint48 newVotingDelay`: `7200`", flow)
        self.assertNotIn("seconds", flow)
