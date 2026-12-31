"""Tests for the stuck trigger monitor."""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from protocols.yearn import check_stuck_triggers as monitor
from utils.alert import Alert
from utils.chains import Chain

STRATEGY = "0x" + "11" * 20
TRIGGER = f"strategy_report_{STRATEGY}"


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[Alert]:
    """Collect alerts; every checked chain has no vaults and one trigger that is still true."""
    alerts: list[Alert] = []
    monkeypatch.setattr(monitor, "send_alert", alerts.append)
    monkeypatch.setattr(monitor, "fetch_kong_trigger_vaults", lambda _chain: [])
    monkeypatch.setattr(monitor, "check_triggers_for_chain", lambda *_args: {TRIGGER: (True, "")})
    return alerts


def run(monkeypatch: pytest.MonkeyPatch, cache_file: Path, *args: str) -> None:
    monkeypatch.setattr(sys, "argv", ["check_stuck_triggers.py", "--cache-file", str(cache_file), *args])
    monitor.main()


def test_cached_trigger_escalates_only_when_its_chain_is_checked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sent: list[Alert]
) -> None:
    cache_file = tmp_path / "triggers.json"
    first_seen = datetime.now(timezone.utc) - timedelta(hours=25)
    keys = {chain: f"{chain.chain_id}_{TRIGGER}" for chain in (Chain.MAINNET, Chain.ARBITRUM)}
    monitor.save_trigger_cache(
        cache_file, {key: monitor.TriggerState(True, first_seen, first_seen) for key in keys.values()}
    )

    run(monkeypatch, cache_file)

    (alert,) = sent
    assert "*MAINNET* (1 trigger(s))" in alert.message and "ARBITRUM" not in alert.message
    cache = monitor.load_trigger_cache(cache_file)
    assert cache[keys[Chain.MAINNET]].alerted_thresholds == [24]
    assert cache[keys[Chain.ARBITRUM]].alerted_thresholds == []

    # The skipped chain kept its threshold, so a run that checks it still alerts.
    run(monkeypatch, cache_file, "--chains", "ARBITRUM")
    assert len(sent) == 2 and "*ARBITRUM* (1 trigger(s))" in sent[1].message
