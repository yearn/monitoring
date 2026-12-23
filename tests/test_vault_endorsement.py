"""Tests for the yearn.fi vault endorsement monitor.

List and snapshot bodies are the recorded Kong payload in
``tests/fixtures/kong_vault_endorsement.json``. Scenarios mutate that payload.
"""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from automation.config import load_jobs_config
from protocols.yearn import check_vault_endorsement as endorsement
from protocols.yearn.check_vault_endorsement import (
    ALERT_PROTOCOL,
    REMINDER_SECONDS,
    STATE_KEY,
    STATE_NAMESPACE,
    KongListError,
    SnapshotFetch,
    evidence_complete,
    is_legacy_v2,
    is_v3,
    mass_loss,
    parse_last_refresh,
)
from utils.alert import Alert, AlertSeverity, send_alert
from utils.alert_protocols import PAGELESS_ALERT_PROTOCOLS
from utils.monitoring_config import load_monitoring_config
from utils.telegram import yearn_web_delivery_channel

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "kong_vault_endorsement.json").read_text(encoding="utf-8"))
HEADER = FIXTURE["x-last-refresh"]
HEADER_AT = int(datetime.fromisoformat(HEADER.replace("Z", "+00:00")).timestamp())
NOW = HEADER_AT + 10 * 60
STALE = HEADER_AT + 61 * 60
V3_ADDRESS = FIXTURE["list"][0]["address"]
V2_ADDRESS = FIXTURE["list"][2]["address"]
RECORDED_GOVERNANCE = FIXTURE["snapshot"]["governance"]
RECORDED_REGISTRY = FIXTURE["snapshot"]["registry"]
# 14 Dec 2026: the vault factory handed Curve factory vaults to yChad.
FACTORY = "0x21b1fc8a52f179757bf555346130bf27c0c2a17a"
YEARN_MULTISIG = "0xfeb4acf3df3cdea7399794d0869ef76a6efaff52"


def fresh_header(now: int) -> str:
    """Return an ``x-last-refresh`` value one minute before ``now``."""
    stamp = datetime.fromtimestamp(now - 60, UTC)
    return stamp.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def addr(n: int) -> str:
    """Return a distinct 20-byte hex address."""
    return "0x" + f"{n:040x}"


def listed(index: int = 0, **overrides: object) -> dict[str, Any]:
    """Return a deep copy of a recorded list vault with fields replaced."""
    item = copy.deepcopy(FIXTURE["list"][index])
    item.update(overrides)
    return item


def clone(item: dict[str, Any], n: int, *, chain_id: int | None = None) -> dict[str, Any]:
    """Return a copy of a list vault at a new address."""
    copied = copy.deepcopy(item)
    copied["address"] = addr(n)
    if chain_id is not None:
        copied["chainId"] = chain_id
    return copied


def set_is_yearn(item: dict[str, Any], value: object) -> dict[str, Any]:
    """Set ``inclusion.isYearn`` without dropping the other inclusion flags."""
    inclusion = dict(item.get("inclusion") or {})
    inclusion["isYearn"] = value
    item["inclusion"] = inclusion
    return item


def stage_governance(
    kong: Kong,
    vaults: list[dict[str, Any]],
    governance: str,
    registry: str | None = None,
) -> None:
    """Point each vault's snapshot at one governance address and optional registry."""
    for vault in vaults:
        body = copy.deepcopy(FIXTURE["snapshot"])
        body["governance"] = governance
        if registry is not None:
            body["registry"] = registry
        kong.bodies[vault["address"].lower()] = body


class Kong:
    """In-memory Kong list and snapshot responses."""

    def __init__(self) -> None:
        self.items: list[Any] = []
        self.header: str | None = HEADER
        self.error: str | None = None
        self.snapshot_error = False
        self.bodies: dict[str, dict[str, Any]] = {}
        self.snapshot_calls: list[tuple[int, str]] = []

    def fetch_list(self) -> list[Any]:
        """Return the staged list, or raise when the list is down."""
        if self.error:
            raise KongListError(self.error)
        return self.items

    def fetch_snapshot(self, chain_id: int, address: str) -> SnapshotFetch:
        """Return the staged snapshot header and optional body."""
        self.snapshot_calls.append((chain_id, address))
        if self.snapshot_error:
            return SnapshotFetch(header=None, body=None, error="down")
        return SnapshotFetch(header=self.header, body=self.bodies.get(address.lower()), error=None)


def saved(memory: dict[tuple[str, str], str]) -> dict[str, Any]:
    """Return the persisted monitor state."""
    raw = memory[(STATE_NAMESPACE, STATE_KEY)]
    loaded = json.loads(raw)
    assert isinstance(loaded, dict)
    return loaded


@pytest.fixture(autouse=True)
def kong(monkeypatch: pytest.MonkeyPatch) -> Kong:
    """Replace Kong HTTP with the staged box."""
    box = Kong()
    monkeypatch.setattr(endorsement, "fetch_list", box.fetch_list)
    monkeypatch.setattr(endorsement, "fetch_snapshot", box.fetch_snapshot)
    return box


@pytest.fixture(autouse=True)
def memory(monkeypatch: pytest.MonkeyPatch) -> dict[tuple[str, str], str]:
    """Replace sqlite state with a dict."""
    box: dict[tuple[str, str], str] = {}
    monkeypatch.setattr(endorsement, "state_get", lambda namespace, key: box.get((namespace, key)))
    monkeypatch.setattr(
        endorsement, "state_set", lambda namespace, key, value: box.__setitem__((namespace, key), value)
    )
    return box


@pytest.fixture(autouse=True)
def sent(monkeypatch: pytest.MonkeyPatch) -> list[Alert]:
    """Capture alerts instead of calling Telegram."""
    alerts: list[Alert] = []

    def fake(alert: Alert, **_kwargs: object) -> bool:
        alerts.append(alert)
        return True

    monkeypatch.setattr(endorsement, "send_alert", fake)
    return alerts


@pytest.fixture(autouse=True)
def _private_chats(monkeypatch: pytest.MonkeyPatch) -> None:
    """Point endorsement alerts at the web chat. The public Yearn chat stays set so a bad fallback is visible."""
    monkeypatch.setenv("TELEGRAM_CHAT_ID_YEARN_WEB", "web-chat")
    monkeypatch.setenv("TELEGRAM_CHAT_ID_YEARN", "public-yearn")
    monkeypatch.setenv("TELEGRAM_TOPIC_ID_YEARN", "")


def test_version_and_evidence_helpers() -> None:
    """v3, legacy v2, complete evidence, and the 20% mass-loss boundary."""
    assert is_v3("3.0.4")
    assert is_v3("~3.1.0")
    assert not is_v3("0.4.6")
    assert not is_v3(None)
    assert is_legacy_v2("0.4.6")
    assert not is_legacy_v2(None)
    assert not is_legacy_v2("3.0.4")
    complete = listed(0)
    assert evidence_complete(
        {
            "origin": complete["origin"],
            "isYearn": True,
            "type": complete["type"],
            "kind": complete["kind"],
            "category": complete["category"],
        }
    )
    assert not evidence_complete(
        {"origin": "yearn", "isYearn": "true", "type": "Yearn Vault", "kind": "x", "category": "y"}
    )
    assert not mass_loss(1, 1)
    assert not mass_loss(1, 5)
    assert mass_loss(2, 5)
    assert not mass_loss(0, 0)


def test_last_refresh_header() -> None:
    """A missing or old header is not fresh. A header inside an hour is."""
    assert parse_last_refresh(None, NOW).status == "missing"
    assert parse_last_refresh("not-a-date", NOW).status == "unparseable"
    assert parse_last_refresh(HEADER, NOW).fresh
    stale = parse_last_refresh(HEADER, STALE)
    assert stale.status == "stale"
    assert not stale.fresh


def test_recorded_list_seeds_without_alerting(
    kong: Kong, memory: dict[tuple[str, str], str], sent: list[Alert]
) -> None:
    """The first well-shaped list stores every recorded vault and sends nothing."""
    kong.items = [listed(0), listed(1), listed(2)]
    result = endorsement.run(now=NOW)
    assert result.seeded_now and result.saved
    assert sent == []
    state = saved(memory)
    assert state["seeded"] is True
    assert len(state["vaults"]) == 3
    assert {1, 8453} <= set(state["chains"])
    # One freshness snapshot (the v3 vault) plus the legacy v2 vault. The unversioned vault is not a v2 snapshot.
    assert len(kong.snapshot_calls) == 2
    kong.snapshot_calls.clear()
    quiet = endorsement.run(now=NOW + 10)
    assert quiet.alerts == []
    assert sent == []
    assert len(kong.snapshot_calls) == 1


def test_stale_header_alerts_after_the_seed_and_dedupes(kong: Kong, sent: list[Alert]) -> None:
    """Unknown or old freshness alerts after the baseline, then at most daily unless the failure changes."""
    kong.items = [listed(0)]
    endorsement.run(now=NOW)
    assert sent == []
    endorsement.run(now=STALE)
    assert len(sent) == 1
    assert sent[0].severity == AlertSeverity.MEDIUM
    assert sent[0].protocol == ALERT_PROTOCOL
    assert "stale" in sent[0].message
    endorsement.run(now=STALE + 60)
    assert len(sent) == 1
    kong.header = None
    endorsement.run(now=STALE + 120)
    assert len(sent) == 2
    assert "unknown" in sent[1].message
    assert "not treated as fresh" in sent[1].message
    endorsement.run(now=STALE + 120 + REMINDER_SECONDS)
    assert len(sent) == 3


def test_incomplete_to_complete_is_high(kong: Kong, sent: list[Alert]) -> None:
    """A v3 vault whose evidence becomes complete is a HIGH alert and does not dispatch."""
    vault = set_is_yearn(listed(0), False)
    kong.items = [vault]
    endorsement.run(now=NOW)
    set_is_yearn(vault, True)
    endorsement.run(now=NOW + 20)
    assert len(sent) == 1
    alert = sent[0]
    assert alert.severity == AlertSeverity.HIGH
    assert alert.protocol == ALERT_PROTOCOL
    assert alert.channel == "yearn_web"
    assert alert.dispatch is False
    assert "became complete" in alert.message
    assert f"https://yearn.fi/vaults/1/{V3_ADDRESS}" in alert.message
    assert "false" in alert.message and "true" in alert.message


def test_complete_to_incomplete_is_medium(kong: Kong, sent: list[Alert]) -> None:
    """Losing complete evidence is MEDIUM and names the field that moved."""
    vault = listed(0)
    kong.items = [vault]
    endorsement.run(now=NOW)
    set_is_yearn(vault, False)
    endorsement.run(now=NOW + 20)
    assert len(sent) == 1
    assert sent[0].severity == AlertSeverity.MEDIUM
    assert "no longer complete" in sent[0].message
    assert "isYearn" in sent[0].message


def test_new_complete_vault_is_high_and_new_incomplete_is_digest(kong: Kong, sent: list[Alert]) -> None:
    """A new vault that is already complete alerts. A new incomplete vault is only logged."""
    kong.items = [listed(0)]
    endorsement.run(now=NOW)
    fresh = clone(listed(0), 2)
    incomplete = clone(listed(1), 3, chain_id=146)
    kong.items = [listed(0), fresh, incomplete]
    result = endorsement.run(now=NOW + 20)
    assert len(sent) == 1
    assert sent[0].severity == AlertSeverity.HIGH
    assert fresh["address"] in sent[0].message
    assert any("new chain 146" in line for line in result.digest)
    assert any("incomplete evidence" in line and incomplete["address"] in line for line in result.digest)
    assert incomplete["address"] not in sent[0].message


def test_departure_is_digest_and_return_is_not_a_new_endorsement(
    kong: Kong, memory: dict[tuple[str, str], str], sent: list[Alert]
) -> None:
    """A vault leaving the list is not an alert, and coming back unchanged is not a new HIGH."""
    first = listed(0)
    second = clone(listed(0), 4)
    kong.items = [first, second]
    endorsement.run(now=NOW)
    kong.items = [first]
    left = endorsement.run(now=NOW + 20)
    assert sent == []
    assert any("left the list" in line and second["address"] in line for line in left.digest)
    key = f"1:{second['address'].lower()}"
    assert saved(memory)["vaults"][key]["present"] is False
    kong.items = [first, second]
    endorsement.run(now=NOW + 40)
    assert sent == []
    assert saved(memory)["vaults"][key]["present"] is True


def test_field_removed_pauses_comparison_until_the_shape_returns(
    kong: Kong, memory: dict[tuple[str, str], str], sent: list[Alert]
) -> None:
    """A missing field is a shape alert, not a value of null and not 'unchanged' forever."""
    vault = listed(0)
    kong.items = [vault]
    endorsement.run(now=NOW)
    origin = vault.pop("origin")
    endorsement.run(now=NOW + 20)
    assert len(sent) == 1
    assert "origin" in sent[0].message
    assert "missing" in sent[0].message
    assert "not treated as unchanged" in sent[0].message
    key = f"1:{V3_ADDRESS.lower()}"
    assert saved(memory)["vaults"][key]["evidence"]["origin"] == "yearn"
    vault["origin"] = None
    assert origin == "yearn"
    endorsement.run(now=NOW + 40)
    assert len(sent) == 2
    assert sent[1].severity == AlertSeverity.MEDIUM
    assert 'origin: "yearn" → null' in sent[1].message


def test_is_yearn_type_change_pauses_that_field(
    kong: Kong, memory: dict[tuple[str, str], str], sent: list[Alert]
) -> None:
    """``isYearn`` as a string is a shape alert and is not stored over the boolean."""
    vault = listed(0)
    kong.items = [vault]
    endorsement.run(now=NOW)
    set_is_yearn(vault, "true")
    endorsement.run(now=NOW + 20)
    assert len(sent) == 1
    assert "isYearn" in sent[0].message
    assert "type str" in sent[0].message
    key = f"1:{V3_ADDRESS.lower()}"
    assert saved(memory)["vaults"][key]["evidence"]["isYearn"] is True
    assert not any(alert.severity == AlertSeverity.HIGH for alert in sent)


def test_incept_time_shape_does_not_hide_another_field(
    kong: Kong, memory: dict[tuple[str, str], str], sent: list[Alert]
) -> None:
    """A bad inceptTime pauses that field only. An isYearn change in the same list still alerts."""
    vault = listed(0)
    kong.items = [vault]
    endorsement.run(now=NOW)
    previous = vault["inceptTime"]
    vault["inceptTime"] = "nope"
    set_is_yearn(vault, False)
    endorsement.run(now=NOW + 20)
    assert {alert.severity for alert in sent} == {AlertSeverity.MEDIUM}
    assert any("inceptTime" in alert.message for alert in sent)
    assert any("no longer complete" in alert.message for alert in sent)
    key = f"1:{V3_ADDRESS.lower()}"
    evidence = saved(memory)["vaults"][key]["evidence"]
    assert evidence["inceptTime"] == previous
    assert evidence["isYearn"] is False


def test_list_failure_alerts_on_the_second_run_and_keeps_vaults(
    kong: Kong, memory: dict[tuple[str, str], str], sent: list[Alert]
) -> None:
    """One failed list is logged. The next consecutive failure alerts. Vaults are not marked as gone."""
    kong.items = [listed(0), listed(2)]
    endorsement.run(now=NOW)
    kong.error = "ConnectionError"
    first = endorsement.run(now=NOW + 20)
    assert first.alerts == []
    assert saved(memory)["consecutive_list_failures"] == 1
    assert len(saved(memory)["vaults"]) == 2
    second = endorsement.run(now=NOW + 40)
    assert len(second.alerts) == 1
    assert "2 times in a row" in second.alerts[0].message
    assert len(sent) == 1
    assert all(row["present"] for row in saved(memory)["vaults"].values())
    kong.error = None
    kong.items = []
    endorsement.run(now=NOW + 60)
    endorsement.run(now=NOW + 80)
    # An empty list is another failed read, not a departure, and the open outage is not sent again inside 24h.
    assert len(sent) == 1
    assert saved(memory)["consecutive_list_failures"] == 4
    assert all(row["present"] for row in saved(memory)["vaults"].values())


def test_mass_loss_is_one_high_and_does_not_stick_as_the_baseline(
    kong: Kong, memory: dict[tuple[str, str], str], sent: list[Alert]
) -> None:
    """More than 20% losing evidence is one HIGH. Those values are not stored, so recovery is quiet."""
    vaults = [clone(listed(0), n) for n in range(1, 6)]
    kong.items = vaults
    endorsement.run(now=NOW)
    set_is_yearn(vaults[0], False)
    set_is_yearn(vaults[1], False)
    arrived = clone(listed(0), 8)
    kong.items = [*vaults, arrived]
    endorsement.run(now=NOW + 20)
    assert [alert.severity for alert in sent] == [AlertSeverity.HIGH, AlertSeverity.HIGH]
    assert any("2 of 5" in alert.message for alert in sent)
    assert any(arrived["address"] in alert.message and "became complete" in alert.message for alert in sent)
    assert not any("no longer complete" in alert.message for alert in sent)
    for vault in vaults:
        key = f"1:{vault['address'].lower()}"
        assert saved(memory)["vaults"][key]["evidence"]["isYearn"] is True
    sent.clear()
    # The new complete vault joins the baseline, so the same two losses are now 2 of 6 and alert again.
    endorsement.run(now=NOW + 40)
    assert len(sent) == 1
    assert "2 of 6" in sent[0].message
    sent.clear()
    endorsement.run(now=NOW + 60)
    assert sent == []
    for vault in vaults:
        set_is_yearn(vault, True)
    endorsement.run(now=NOW + 80)
    assert sent == []


def test_exactly_20_percent_stays_per_vault(kong: Kong, memory: dict[tuple[str, str], str], sent: list[Alert]) -> None:
    """20% on the nose is not the mass-loss alert."""
    vaults = [clone(listed(0), n) for n in range(1, 6)]
    kong.items = vaults
    endorsement.run(now=NOW)
    set_is_yearn(vaults[0], False)
    endorsement.run(now=NOW + 20)
    assert len(sent) == 1
    assert sent[0].severity == AlertSeverity.MEDIUM
    assert "no longer complete" in sent[0].message
    key = f"1:{vaults[0]['address'].lower()}"
    assert saved(memory)["vaults"][key]["evidence"]["isYearn"] is False


def test_v2_governance_change_alerts_after_the_first_observation(kong: Kong, sent: list[Alert]) -> None:
    """The first governance read is the baseline. A later change is MEDIUM, and not more than hourly."""
    kong.items = [listed(0), listed(2)]
    kong.bodies[V2_ADDRESS.lower()] = copy.deepcopy(FIXTURE["snapshot"])
    endorsement.run(now=NOW)
    assert sent == []
    kong.bodies[V2_ADDRESS.lower()] = {**FIXTURE["snapshot"], "registry": "0x" + "ab" * 20}
    kong.snapshot_calls.clear()
    endorsement.run(now=NOW + 100)
    assert sent == []
    assert kong.snapshot_calls
    assert all(call[1].lower() != V2_ADDRESS.lower() for call in kong.snapshot_calls)
    kong.header = fresh_header(NOW + 3600)
    endorsement.run(now=NOW + 3600)
    assert len(sent) == 1
    assert sent[0].severity == AlertSeverity.MEDIUM
    assert "v2 registry changed" in sent[0].message
    assert RECORDED_REGISTRY.lower() in sent[0].message
    sent.clear()
    kong.header = fresh_header(NOW + 7200)
    kong.bodies[V2_ADDRESS.lower()] = {
        **FIXTURE["snapshot"],
        "governance": RECORDED_GOVERNANCE.upper(),
        "registry": "0x" + "ab" * 20,
    }
    endorsement.run(now=NOW + 7200)
    assert sent == []


def test_factory_handoff_to_yearn_multisig_sends_no_alert(
    kong: Kong, memory: dict[tuple[str, str], str], sent: list[Alert]
) -> None:
    """The 14 Dec factory-to-yChad handoff is stored and logged, with no Telegram alert."""
    assert endorsement.YEARN_GOVERNANCE_MULTISIGS[1] == YEARN_MULTISIG
    vaults = [clone(listed(2), n) for n in range(1, 11)]
    kong.items = vaults
    stage_governance(kong, vaults, FACTORY)
    endorsement.run(now=NOW)
    assert sent == []
    stage_governance(kong, vaults, "0xFEB4acf3df3cDEA7399794D0869ef76A6EfAff52")
    kong.header = fresh_header(NOW + 3600)
    result = endorsement.run(now=NOW + 3600)
    assert sent == []
    text = "\n".join(result.digest)
    assert "Yearn multisig" in text
    assert "10 vaults" in text
    assert FACTORY in text
    assert YEARN_MULTISIG in text
    assert all(vault["address"] in text for vault in vaults)
    for vault in vaults:
        key = f"1:{vault['address'].lower()}"
        assert saved(memory)["vaults"][key]["evidence"]["governance"] == YEARN_MULTISIG
    kong.header = fresh_header(NOW + 7200)
    quiet = endorsement.run(now=NOW + 7200)
    assert sent == []
    assert quiet.digest == []


def test_governance_change_to_other_address_is_one_high_alert(
    kong: Kong, memory: dict[tuple[str, str], str], sent: list[Alert]
) -> None:
    """Vaults moving between the same non-multisig addresses are one HIGH alert."""
    vaults = [clone(listed(2), n) for n in range(1, 4)]
    stranger = "0x" + "cd" * 20
    kong.items = vaults
    stage_governance(kong, vaults, FACTORY)
    endorsement.run(now=NOW)
    stage_governance(kong, vaults, stranger)
    kong.header = fresh_header(NOW + 3600)
    endorsement.run(now=NOW + 3600)
    assert len(sent) == 1
    alert = sent[0]
    assert alert.severity == AlertSeverity.HIGH
    assert alert.dispatch is False
    assert "3 vaults" in alert.message
    assert FACTORY in alert.message
    assert stranger in alert.message
    assert f"https://etherscan.io/address/{stranger}" in alert.message
    assert all(vault["address"] in alert.message for vault in vaults)
    assert all(f"https://yearn.fi/vaults/1/{vault['address']}" in alert.message for vault in vaults)
    sent.clear()
    kong.header = fresh_header(NOW + 7200)
    endorsement.run(now=NOW + 7200)
    assert sent == []
    key = f"1:{vaults[0]['address'].lower()}"
    assert saved(memory)["vaults"][key]["evidence"]["governance"] == stranger


def test_different_governance_destinations_stay_separate(kong: Kong, sent: list[Alert]) -> None:
    """Two new governance addresses are two HIGH alerts, each covering its own vaults."""
    vaults = [clone(listed(2), n) for n in range(1, 4)]
    first = "0x" + "11" * 20
    second = "0x" + "22" * 20
    kong.items = vaults
    stage_governance(kong, vaults, FACTORY)
    endorsement.run(now=NOW)
    stage_governance(kong, vaults[:2], first)
    stage_governance(kong, vaults[2:], second)
    kong.header = fresh_header(NOW + 3600)
    endorsement.run(now=NOW + 3600)
    assert len(sent) == 2
    assert all(alert.severity == AlertSeverity.HIGH for alert in sent)
    by_destination = {alert.message: alert for alert in sent}
    assert any("2 vaults" in message and first in message for message in by_destination)
    assert any(
        "1 vault." in message and second in message and vaults[2]["address"] in message for message in by_destination
    )


def test_multisig_handoff_still_alerts_a_registry_change(kong: Kong, sent: list[Alert]) -> None:
    """Governance accepted by yChad is not an alert. A registry change in the same run still is."""
    vaults = [clone(listed(2), n) for n in range(1, 4)]
    new_registry = "0x" + "ab" * 20
    kong.items = vaults
    stage_governance(kong, vaults, FACTORY)
    endorsement.run(now=NOW)
    stage_governance(kong, vaults, YEARN_MULTISIG, registry=new_registry)
    kong.header = fresh_header(NOW + 3600)
    result = endorsement.run(now=NOW + 3600)
    assert len(sent) == 1
    assert sent[0].severity == AlertSeverity.MEDIUM
    assert "v2 registry changed" in sent[0].message
    assert "3 vaults" in sent[0].message
    assert new_registry in sent[0].message
    assert "governance changed" not in sent[0].message
    assert any("Yearn multisig" in line and "3 vaults" in line for line in result.digest)


def test_chain_chad_handoff_sends_no_alert(kong: Kong, memory: dict[tuple[str, str], str], sent: list[Alert]) -> None:
    """Governance handed to that chain's chad is a digest. Base's chad is not yChad."""
    assert set(endorsement.YEARN_GOVERNANCE_MULTISIGS) == {1, 10, 137, 8453, 42161, 747474}
    vault = clone(listed(2), 1, chain_id=8453)
    base_chad = endorsement.YEARN_GOVERNANCE_MULTISIGS[8453]
    assert base_chad != YEARN_MULTISIG
    kong.items = [vault]
    stage_governance(kong, [vault], FACTORY)
    endorsement.run(now=NOW)
    stage_governance(kong, [vault], base_chad.upper())
    kong.header = fresh_header(NOW + 3600)
    result = endorsement.run(now=NOW + 3600)
    assert sent == []
    text = "\n".join(result.digest)
    assert "Yearn multisig" in text
    assert base_chad in text
    key = f"8453:{vault['address'].lower()}"
    assert saved(memory)["vaults"][key]["evidence"]["governance"] == base_chad


def test_mainnet_multisig_on_another_chain_is_high(kong: Kong, sent: list[Alert]) -> None:
    """The mainnet multisig on Base is still an alert. Base skips only its own chad."""
    vault = clone(listed(2), 1, chain_id=8453)
    kong.items = [vault]
    stage_governance(kong, [vault], FACTORY)
    endorsement.run(now=NOW)
    stage_governance(kong, [vault], YEARN_MULTISIG)
    kong.header = fresh_header(NOW + 3600)
    endorsement.run(now=NOW + 3600)
    assert len(sent) == 1
    assert sent[0].severity == AlertSeverity.HIGH
    assert "1 vault." in sent[0].message
    assert YEARN_MULTISIG in sent[0].message
    assert f"https://basescan.org/address/{YEARN_MULTISIG}" in sent[0].message
    assert f"https://yearn.fi/vaults/8453/{vault['address']}" in sent[0].message


def test_v3_dropping_below_v3_is_medium(kong: Kong, sent: list[Alert]) -> None:
    """A complete v3 vault whose apiVersion falls below 3 may start showing the v2 warning."""
    vault = listed(0)
    kong.items = [vault]
    endorsement.run(now=NOW)
    vault["apiVersion"] = "0.4.6"
    endorsement.run(now=NOW + 20)
    assert len(sent) == 1
    assert "no longer v3" in sent[0].message
    assert "0.4.6" in sent[0].message


def test_classification_string_change_does_not_alert(
    kong: Kong, memory: dict[tuple[str, str], str], sent: list[Alert]
) -> None:
    """A new category string that is still a string does not change the yearn.fi warning."""
    vault = listed(0)
    kong.items = [vault]
    endorsement.run(now=NOW)
    vault["category"] = "Experimental"
    endorsement.run(now=NOW + 20)
    assert sent == []
    key = f"1:{V3_ADDRESS.lower()}"
    assert saved(memory)["vaults"][key]["evidence"]["category"] == "Experimental"


def test_dry_run_does_not_send_or_save(kong: Kong, memory: dict[tuple[str, str], str], sent: list[Alert]) -> None:
    """Dry run logs the seed and a later change without writing state or calling Telegram."""
    kong.items = [listed(0)]
    preview = endorsement.run(dry_run=True, now=NOW)
    assert preview.seeded_now and not preview.saved
    assert memory == {}
    assert sent == []
    endorsement.run(now=NOW)
    vault = kong.items[0]
    set_is_yearn(vault, False)
    preview = endorsement.run(dry_run=True, now=NOW + 20)
    assert preview.alerts and not preview.saved
    assert sent == []
    assert saved(memory)["vaults"][f"1:{V3_ADDRESS.lower()}"]["evidence"]["isYearn"] is True
    endorsement.run(now=NOW + 40)
    assert len(sent) == 1


def test_unset_web_chat_routes_to_errors_and_not_the_public_group(
    kong: Kong,
    monkeypatch: pytest.MonkeyPatch,
    sent: list[Alert],
) -> None:
    """TELEGRAM_CHAT_ID_YEARN_WEB unset uses the errors channel, never the public Yearn chat."""
    monkeypatch.setenv("TELEGRAM_CHAT_ID_YEARN_WEB", "")
    monkeypatch.setenv("TELEGRAM_TOPIC_ID_YEARN_WEB", "")
    monkeypatch.setenv("TELEGRAM_CHAT_ID_ERRORS", "errors-chat")
    monkeypatch.setenv("TELEGRAM_TOPIC_ID_ERRORS", "")
    monkeypatch.setenv("TELEGRAM_CHAT_ID_YEARN", "public-yearn")
    monkeypatch.setenv("TELEGRAM_TEST_CHAT_ID", "")
    monkeypatch.setenv("LOG_LEVEL", "INFO")
    calls: list[dict[str, object]] = []

    def fake_send(message: str, protocol: str, silent: bool, plain_text: bool, **kwargs: object) -> bool:
        calls.append(
            {
                "protocol": protocol,
                "channel": kwargs.get("channel"),
                "origin": kwargs.get("origin_protocol"),
                "message": message,
            }
        )
        return True

    monkeypatch.setattr(endorsement, "send_alert", send_alert)
    monkeypatch.setattr("utils.alert.send_telegram_message", fake_send)
    vault = listed(0)
    kong.items = [vault]
    endorsement.run(now=NOW)
    set_is_yearn(vault, False)
    endorsement.run(now=NOW + 20)
    assert len(calls) == 1
    assert calls[0]["protocol"] == "errors"
    assert calls[0]["channel"] == "errors"
    assert calls[0]["origin"] == "yearn-internal"
    assert calls[0]["protocol"] != "yearn"
    assert calls[0]["channel"] != "yearn"
    assert sent == []


def test_unset_web_and_errors_does_not_send_and_keeps_the_change(
    kong: Kong,
    memory: dict[tuple[str, str], str],
    monkeypatch: pytest.MonkeyPatch,
    sent: list[Alert],
) -> None:
    """With neither private channel set, nothing is sent and the change is still pending."""
    vault = listed(0)
    kong.items = [vault]
    endorsement.run(now=NOW)
    monkeypatch.setenv("TELEGRAM_CHAT_ID_YEARN_WEB", "")
    monkeypatch.setenv("TELEGRAM_CHAT_ID_ERRORS", "")
    monkeypatch.setenv("TELEGRAM_TOPIC_ID_ERRORS", "")
    monkeypatch.setenv("TELEGRAM_CHAT_ID_YEARN", "public-yearn")
    set_is_yearn(vault, False)
    endorsement.run(now=NOW + 20)
    assert sent == []
    assert saved(memory)["vaults"][f"1:{V3_ADDRESS.lower()}"]["evidence"]["isYearn"] is True
    assert yearn_web_delivery_channel() is None
    monkeypatch.setenv("TELEGRAM_CHAT_ID_ERRORS", "errors-chat")
    endorsement.run(now=NOW + 40)
    assert len(sent) == 1
    assert sent[0].channel == "errors"
    assert sent[0].protocol == "yearn-internal"
    assert sent[0].channel != "yearn"


def test_bad_shape_does_not_seed(kong: Kong, memory: dict[tuple[str, str], str], sent: list[Alert]) -> None:
    """A first list that drops a monitored field alerts and does not become the baseline."""
    vault = listed(0)
    vault.pop("type")
    kong.items = [vault]
    result = endorsement.run(now=NOW)
    assert not result.seeded_now
    assert saved(memory)["seeded"] is False
    assert sent and "type" in sent[0].message
    sent.clear()
    kong.items = [listed(0)]
    seeded = endorsement.run(now=NOW + 20)
    assert seeded.seeded_now
    assert sent == []


def test_v2_mass_loss_is_one_alert(kong: Kong, memory: dict[tuple[str, str], str], sent: list[Alert]) -> None:
    """Legacy vaults losing classification fields count toward the mass-loss guard."""
    vaults = [clone(listed(2), n) for n in range(1, 11)]
    kong.items = vaults
    endorsement.run(now=NOW)
    for vault in vaults[:5]:
        vault["category"] = None
    endorsement.run(now=NOW + 20)
    assert len(sent) == 1
    assert sent[0].severity == AlertSeverity.HIGH
    assert "5 of 10 vaults" in sent[0].message
    assert "v3: 0 of 0" in sent[0].message
    key = f"1:{vaults[0]['address'].lower()}"
    assert saved(memory)["vaults"][key]["evidence"]["category"] == "Curve"


def test_v3_mass_loss_is_not_diluted_by_v2(kong: Kong, sent: list[Alert]) -> None:
    """Two of two v3 vaults losing evidence is a mass loss even inside a larger v2 set."""
    v3 = [clone(listed(0), n) for n in range(1, 3)]
    v2 = [clone(listed(2), n) for n in range(10, 30)]
    kong.items = [*v3, *v2]
    endorsement.run(now=NOW)
    for vault in v3:
        set_is_yearn(vault, False)
    endorsement.run(now=NOW + 20)
    assert len(sent) == 1
    assert "2 of 22 vaults" in sent[0].message
    assert "v3: 2 of 2" in sent[0].message


def test_many_vaults_becoming_complete_is_one_summary(
    kong: Kong, memory: dict[tuple[str, str], str], sent: list[Alert]
) -> None:
    """More per-vault alerts than the burst limit are sent as one summary, and the new values are stored."""
    count = endorsement.VAULT_ALERT_BURST_LIMIT + 2
    vaults = [set_is_yearn(clone(listed(0), n), False) for n in range(1, count + 1)]
    kong.items = vaults
    endorsement.run(now=NOW)
    for vault in vaults:
        set_is_yearn(vault, True)
    endorsement.run(now=NOW + 20)
    assert len(sent) == 1
    assert sent[0].severity == AlertSeverity.HIGH
    assert f"{count} vault endorsement changes" in sent[0].message
    assert sent[0].message.count("- [HIGH] became complete") == min(count, endorsement.MASS_SAMPLE_LIMIT)
    assert all(row["evidence"]["isYearn"] is True for row in saved(memory)["vaults"].values())
    sent.clear()
    endorsement.run(now=NOW + 40)
    assert sent == []


def test_undelivered_summary_keeps_the_old_baseline(
    kong: Kong, memory: dict[tuple[str, str], str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A summary that is not delivered leaves every vault in it to be compared again."""
    count = endorsement.VAULT_ALERT_BURST_LIMIT + 1
    vaults = [set_is_yearn(clone(listed(0), n), False) for n in range(1, count + 1)]
    kong.items = vaults
    endorsement.run(now=NOW)
    for vault in vaults:
        set_is_yearn(vault, True)
    monkeypatch.setattr(endorsement, "send_alert", lambda _alert, **_kwargs: False)
    endorsement.run(now=NOW + 20)
    assert all(row["evidence"]["isYearn"] is False for row in saved(memory)["vaults"].values())


def test_unreadable_state_alerts_once_a_day(kong: Kong, memory: dict[tuple[str, str], str], sent: list[Alert]) -> None:
    """A broken state document alerts once, reminds after 24h, and is forgotten once it loads again."""
    kong.items = [listed(0)]
    memory[(STATE_NAMESPACE, STATE_KEY)] = "not json"
    endorsement.run(now=NOW)
    endorsement.run(now=NOW + 20)
    assert len(sent) == 1
    assert "could not be read" in sent[0].message
    endorsement.run(now=NOW + REMINDER_SECONDS)
    assert len(sent) == 2
    memory[(STATE_NAMESPACE, STATE_KEY)] = json.dumps({"version": 99})
    endorsement.run(now=NOW + REMINDER_SECONDS + 20)
    assert len(sent) == 3
    assert "unexpected shape" in sent[2].message
    del memory[(STATE_NAMESPACE, STATE_KEY)]
    endorsement.run(now=NOW + REMINDER_SECONDS + 40)
    assert memory[(STATE_NAMESPACE, endorsement.STATE_ERROR_KEY)] == ""
    memory[(STATE_NAMESPACE, STATE_KEY)] = "not json"
    endorsement.run(now=NOW + REMINDER_SECONDS + 60)
    assert len(sent) == 4


def test_one_malformed_vault_does_not_pause_the_others(
    kong: Kong, memory: dict[tuple[str, str], str], sent: list[Alert]
) -> None:
    """A minority of bad items are read as values; other vaults are still compared."""
    vaults = [set_is_yearn(clone(listed(0), n), False) for n in range(1, 5)]
    kong.items = vaults
    endorsement.run(now=NOW)
    vaults[0]["inclusion"] = None
    set_is_yearn(vaults[1], True)
    endorsement.run(now=NOW + 20)
    assert len(sent) == 1
    assert sent[0].severity == AlertSeverity.HIGH
    assert vaults[1]["address"] in sent[0].message
    assert not any("Kong vault list field" in alert.message for alert in sent)


def test_unidentifiable_items_do_not_count_toward_shape(kong: Kong, sent: list[Alert]) -> None:
    """An item with no vault identity is skipped, so its missing fields are not a shape change."""
    kong.items = [listed(0), {"address": "not-an-address"}]
    result = endorsement.run(now=NOW)
    assert result.seeded_now
    assert sent == []


def test_incept_time_problem_still_seeds(kong: Kong, memory: dict[tuple[str, str], str], sent: list[Alert]) -> None:
    """A non-blocking shape problem does not stop the first baseline."""
    vault = listed(0)
    vault.pop("inceptTime")
    kong.items = [vault]
    result = endorsement.run(now=NOW)
    assert result.seeded_now
    assert saved(memory)["seeded"] is True
    assert sent == []


def test_snapshots_stop_starting_after_the_deadline(kong: Kong) -> None:
    """Past the deadline only the freshness probe is fetched; the rest stay due."""
    targets = [(1, addr(n)) for n in range(1, 4)]
    fetched = endorsement.fetch_snapshots(targets, deadline=0.0)
    assert list(fetched) == [f"1:{addr(1)}"]
    assert kong.snapshot_calls == [(1, addr(1))]


def test_worst_case_requests_fit_inside_the_task_timeout() -> None:
    """List retries plus the last snapshot started before the deadline leave a minute to alert and save."""
    list_worst = (endorsement.LIST_RETRIES + 1) * endorsement.LIST_TIMEOUT_SECONDS
    snapshot_worst = (endorsement.SNAPSHOT_RETRIES + 1) * endorsement.SNAPSHOT_TIMEOUT_SECONDS
    assert list_worst < endorsement.SNAPSHOT_DEADLINE_SECONDS
    assert endorsement.SNAPSHOT_DEADLINE_SECONDS + snapshot_worst + 60 < 300


def test_scheduled_on_the_twenty_minute_profile_after_safe() -> None:
    """The endorsement task follows safe and cannot hold the profile for more than five minutes."""
    tasks = load_jobs_config().profiles["twenty_minute"].tasks
    scripts = [task.script for task in tasks]
    safe = scripts.index("protocols/safe/main.py")
    slot = scripts.index("protocols/yearn/check_vault_endorsement.py")
    assert slot == safe + 1
    assert tasks[slot].name == "yearn-vault-endorsement"
    assert tasks[slot].timeout == 300


def test_monitoring_card_uses_the_internal_description() -> None:
    """The public card does not describe the endorsement rule beyond the internal-alert wording."""
    yearn = load_monitoring_config().protocols["yearn"]
    assert "protocols/yearn/check_vault_endorsement.py" in yearn.tasks
    cards = [monitor for monitor in yearn.monitors if monitor.name == "Vault Endorsement"]
    assert len(cards) == 1
    assert cards[0].description == "endorsement data changes for yearn.fi vaults, internal alerts"


def test_crashes_use_the_internal_key() -> None:
    """Unhandled crashes go through run_with_alert and are stored as yearn-internal."""
    source = (Path(__file__).parent.parent / "protocols" / "yearn" / "check_vault_endorsement.py").read_text(
        encoding="utf-8"
    )
    assert "run_with_alert(main, PROTOCOL, alert_protocol=ALERT_PROTOCOL)" in source
    assert ALERT_PROTOCOL == "yearn-internal"
    assert ALERT_PROTOCOL in PAGELESS_ALERT_PROTOCOLS
