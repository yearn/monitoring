#!/usr/bin/env python3
"""Alert when Kong data that yearn.fi uses for vault endorsement changes.

yearn.fi shows "not endorsed by Yearn" unless a vault's Kong record proves it is
a Yearn vault. This script reads the public Kong list and, for legacy v2 vaults,
snapshots. It does not open yearn.fi and it does not send transactions.

A v3 vault's evidence is complete when ``origin`` is ``"yearn"``, ``inclusion.isYearn``
is exactly true, and ``type``, ``kind`` and ``category`` are all strings. That is when
yearn.fi stops warning. v2 ``governance`` and ``registry`` are reported when they
change. Governance handed to the Yearn multisig for that chain is a routine
acceptance and is only logged. Governance moving to any other address is high
priority. yearn.fi's governance allowlist is not copied.

The first well-shaped list seeds state and does not alert. After that:

- v3 evidence becomes complete (including a new vault that already is): HIGH
- evidence stops being complete, or a complete v3 vault stops being v3: MEDIUM
- a known v2 governance value changes to anything other than that chain's Yearn
  multisig: HIGH. Acceptance by the multisig is a log digest
- a known v2 registry value changes: MEDIUM
- governance or registry changes that share the same old and new address are one
  message, with the vault count and links
- a new incomplete vault, a vault leaving the list, or a new chain id: log digest
- more than 20% of previously complete vaults (v2 included), or of previously
  complete v3 vaults alone, and at least two of them, lose that evidence: one HIGH,
  and those new values are not stored. One vault is always its own alert
- more than 10 other per-vault alerts in one run: one summary alert instead
- a monitored list field disappears or changes type on more than half of the
  vaults: one alert per field, and completeness is not compared until those fields
  are readable again. A few malformed vaults are read as values instead
- ``x-last-refresh`` missing or older than 60 minutes, or the list failing twice
  in a row: alert. Unknown freshness is not treated as fresh
- stored state that cannot be read: alert, at most once a day for the same error

No snapshot request starts after 150 seconds, so the run alerts and saves inside
its 300-second task timeout even when Kong is slow.

Alerts go to ``TELEGRAM_CHAT_ID_YEARN_WEB`` or, if that is unset, the errors
channel. They are never sent to the public Yearn group. History is ``yearn-internal``.

Usage:
    python protocols/yearn/check_vault_endorsement.py [--dry-run]
"""

from __future__ import annotations

import argparse
import copy
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import requests
from dotenv import load_dotenv

from utils.alert import Alert, AlertSeverity, send_alert
from utils.chains import Chain
from utils.http_client import request_with_retry
from utils.logger import get_logger
from utils.store import state_get, state_set
from utils.telegram import yearn_web_delivery_channel

load_dotenv()

logger = get_logger("yearn.check_vault_endorsement")

PROTOCOL = "yearn"
# Alert-history key: internal-only, so these alerts stay off the public Yearn page.
ALERT_PROTOCOL = "yearn-internal"

KONG_LIST_URL = "https://kong.yearn.fi/api/rest/list/vaults"
KONG_SNAPSHOT_URL = "https://kong.yearn.fi/api/rest/snapshot"

STATE_NAMESPACE = "yearn_vault_endorsement"
STATE_KEY = "state"
# Kept apart from STATE_KEY so a document that cannot be read can still dedupe its own alert.
STATE_ERROR_KEY = "state_error"
STATE_VERSION = 1

# Starting values from the issue; tune after two weeks of running.
REFRESH_MAX_AGE_SECONDS = 60 * 60
REMINDER_SECONDS = 24 * 60 * 60
MASS_LOSS_PERCENT = 20
SNAPSHOT_INTERVAL_SECONDS = 60 * 60
MAX_SNAPSHOTS_PER_RUN = 200
SNAPSHOT_CONCURRENCY = 4
LIST_TIMEOUT_SECONDS = 45
LIST_RETRIES = 1
SNAPSHOT_TIMEOUT_SECONDS = 20
SNAPSHOT_RETRIES = 1
# The task is killed at 300s (automation/jobs.yaml). No snapshot request starts after
# this many seconds from run start, so a slow Kong still leaves time to alert and save.
# Worst case: list 2x45s + 1s backoff, snapshots until 150s plus one in-flight 2x20s + 1s.
SNAPSHOT_DEADLINE_SECONDS = 150
# More per-vault alerts than this in one run are sent as one summary alert.
VAULT_ALERT_BURST_LIMIT = 10
# A list field is a shape change only when more than this share of identifiable vaults
# lack it or mistype it. Fewer bad items are read as values (missing means null).
SHAPE_PROBLEM_PERCENT = 50
DIGEST_LOG_LIMIT = 40
MASS_SAMPLE_LIMIT = 15

# Completeness cannot be judged while any of these list fields is unreadable.
COMPARISON_BLOCKERS = frozenset({"origin", "inclusion", "isYearn", "type", "kind", "category", "apiVersion"})
LIST_FIELDS = ("origin", "inclusion", "type", "kind", "category", "apiVersion", "inceptTime")
COMPLETENESS_DIFF_FIELDS = ("origin", "isYearn", "type", "kind", "category", "apiVersion")
GOVERNANCE_FIELDS = ("governance", "registry")
# Routine v2 governance destinations, one Yearn multisig (chad) per chain.
# https://github.com/yearn/chief-multisig-officer/blob/master/yearn/v3_constants.py
# A change to the chad for that chain is logged and stored, not alerted.
YEARN_GOVERNANCE_MULTISIGS: dict[int, str] = {
    Chain.MAINNET.chain_id: "0xfeb4acf3df3cdea7399794d0869ef76a6efaff52",  # yChad
    Chain.OPTIMISM.chain_id: "0xf5d9d6133b698ce29567a90ab35cfb874204b3a7",
    Chain.POLYGON.chain_id: "0xc4ad0000e223e398dc329235e6c497db5470b626",
    Chain.BASE.chain_id: "0xbfaaba9f56a39b814281d68d2ad949e88d06b02e",
    Chain.ARBITRUM.chain_id: "0xb6bc033d34733329971b938fef32fad7e98e56ad",
    Chain.KATANA.chain_id: "0xe6ad5a88f5da0f276c903d9ac2647a937c917162",
}
STRING_FIELDS = ("origin", "type", "kind", "category", "apiVersion")

_ADDRESS = re.compile(r"^0x[0-9a-fA-F]{40}$")

_HIGH_BECAME_COMPLETE = "v3 endorsement evidence became complete. yearn.fi will stop warning on this vault."
_MEDIUM_NO_LONGER_COMPLETE = "Endorsement evidence is no longer complete. Confirm yearn.fi now shows the warning."
_MEDIUM_NOT_V3 = "Vault is no longer v3. yearn.fi will apply its v2 governance check and may show the warning."
_HIGH_GOVERNANCE = (
    "v2 governance changed to an address outside the Yearn multisig list. "
    "Confirm the yearn.fi warning is still correct."
)
_MEDIUM_REGISTRY = "v2 registry changed. Confirm the yearn.fi warning is still correct."
_SHORT_HEADINGS = {
    _HIGH_BECAME_COMPLETE: "became complete",
    _MEDIUM_NO_LONGER_COMPLETE: "no longer complete",
    _MEDIUM_NOT_V3: "no longer v3",
    _HIGH_GOVERNANCE: "governance changed",
    _MEDIUM_REGISTRY: "registry changed",
}


class KongListError(Exception):
    """The Kong vault list could not be read."""


class StateError(Exception):
    """Stored endorsement state cannot be used."""


@dataclass
class Observation:
    """One vault from the Kong list, plus any v2 snapshot merged in later."""

    chain_id: int
    address: str
    display_address: str
    name: str
    evidence: dict[str, Any]
    governance_known: bool = False
    snapshot_at: int = 0

    @property
    def key(self) -> str:
        """State key ``chainId:lowercase address``."""
        return vault_key(self.chain_id, self.address)

    @property
    def api_version(self) -> str | None:
        """Kong ``apiVersion`` when it is a string."""
        value = self.evidence.get("apiVersion")
        return value if isinstance(value, str) else None

    @property
    def v3(self) -> bool:
        """True when ``apiVersion`` is 3 or newer, matching yearn.fi's parse."""
        return is_v3(self.api_version)

    @property
    def fields_complete(self) -> bool:
        """True when origin, isYearn, and classification strings are complete."""
        return evidence_complete(self.evidence)

    def to_row(self, *, present: bool) -> dict[str, Any]:
        """Serialize this observation for monitor state."""
        return {
            "chain_id": self.chain_id,
            "address": self.address,
            "display_address": self.display_address,
            "name": self.name,
            "evidence": dict(self.evidence),
            "present": present,
            "governance_known": self.governance_known,
            "snapshot_at": self.snapshot_at,
        }


@dataclass(frozen=True)
class SnapshotFetch:
    """One Kong snapshot response, or the reason it could not be read."""

    header: str | None
    body: dict[str, Any] | None
    error: str | None


@dataclass(frozen=True)
class Refresh:
    """Whether the Kong ``x-last-refresh`` header is fresh."""

    status: str
    detail: str
    age_seconds: int | None = None

    @property
    def fresh(self) -> bool:
        """True only when the header parsed and is inside the age limit."""
        return self.status == "fresh"

    @property
    def fingerprint(self) -> str:
        """Stable id for dedupe. Age is not included, so a stale header does not re-alert every run."""
        return self.status


@dataclass(frozen=True)
class PendingAlert:
    """An alert the run should send, subject to the 24h reminder for ongoing issues."""

    issue_id: str
    fingerprint: str
    severity: AlertSeverity
    message: str
    ongoing: bool = False
    revert_keys: tuple[str, ...] = ()
    summary: str = ""


@dataclass
class Outcome:
    """What this run concluded, before delivery and dedupe."""

    alerts: list[PendingAlert]
    digest: list[str]
    next_state: dict[str, Any]
    seeded_now: bool
    refresh: Refresh | None = None


@dataclass
class RunResult:
    """Alerts that were due this run, whether or not they were sent."""

    seeded_now: bool
    alerts: list[PendingAlert] = field(default_factory=list)
    digest: list[str] = field(default_factory=list)
    saved: bool = False


def vault_key(chain_id: int, address: str) -> str:
    """Return the state key for a vault."""
    return f"{chain_id}:{address.lower()}"


def is_v3(api_version: str | None) -> bool:
    """Return True when yearn.fi treats ``apiVersion`` as v3 or newer.

    yearn.fi uses ``parseInt`` on the version with a leading ``~`` removed.
    ``"3.0.4"`` is v3. ``"0.4.6"`` and a missing version are not.

    Args:
        api_version: Kong ``apiVersion``, or None.

    Returns:
        True when the leading integer is 3 or greater.
    """
    if not isinstance(api_version, str):
        return False
    head = api_version.lstrip("~").split(".", 1)[0]
    digits: list[str] = []
    for char in head:
        if not char.isdigit():
            break
        digits.append(char)
    if not digits:
        return False
    return int("".join(digits)) >= 3


def is_legacy_v2(api_version: str | None) -> bool:
    """Return True when ``apiVersion`` is present and below 3.

    A missing version is not a v2 vault. yearn.fi still treats that as legacy for
    its own warning, but there is no version to snapshot for governance.

    Args:
        api_version: Kong ``apiVersion``, or None.
    """
    return isinstance(api_version, str) and not is_v3(api_version)


def evidence_complete(evidence: dict[str, Any]) -> bool:
    """Return True when the list fields yearn.fi requires for a v3 vault are present.

    Args:
        evidence: Normalized endorsement fields for one vault.
    """
    return (
        evidence.get("origin") == "yearn"
        and evidence.get("isYearn") is True
        and isinstance(evidence.get("type"), str)
        and isinstance(evidence.get("kind"), str)
        and isinstance(evidence.get("category"), str)
    )


def parse_last_refresh(header: str | None, now: int) -> Refresh:
    """Interpret ``x-last-refresh``. A missing or unparseable value is not fresh.

    Args:
        header: Header value, or None when Kong did not send it.
        now: Current unix time in seconds.

    Returns:
        A Refresh whose ``fresh`` property is True only inside the age limit.
    """
    if header is None or not header.strip():
        return Refresh("missing", "x-last-refresh header is missing")
    raw = header.strip()
    if raw.endswith("Z"):
        raw = f"{raw[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return Refresh("unparseable", f"x-last-refresh {header!r} is not a timestamp")
    if parsed.tzinfo is None:
        return Refresh("unparseable", f"x-last-refresh {header!r} has no timezone")
    age = int(now - parsed.timestamp())
    if age < -300:
        return Refresh("unparseable", f"x-last-refresh {header} is in the future")
    if age > REFRESH_MAX_AGE_SECONDS:
        minutes = max(age, 0) // 60
        return Refresh(
            "stale",
            f"x-last-refresh {header} is {minutes} minutes old (threshold 60)",
            age_seconds=age,
        )
    return Refresh("fresh", f"x-last-refresh {header} is {max(age, 0) // 60} minutes old", age_seconds=max(age, 0))


def _item_shape_problems(item: dict[str, Any]) -> dict[str, str]:
    """Return the list fields one Kong item is missing or has with the wrong type."""
    problems: dict[str, str] = {}
    for key in LIST_FIELDS:
        if key not in item:
            problems[key] = "missing"
    inclusion = item.get("inclusion")
    if "inclusion" in item and not isinstance(inclusion, dict):
        problems["inclusion"] = f"type {type(inclusion).__name__}"
    if isinstance(inclusion, dict) and "isYearn" in inclusion and not isinstance(inclusion["isYearn"], bool):
        problems["isYearn"] = f"type {type(inclusion['isYearn']).__name__}"
    for key in STRING_FIELDS:
        if key in item and item[key] is not None and not isinstance(item[key], str):
            problems[key] = f"type {type(item[key]).__name__}"
    if "inceptTime" in item and item["inceptTime"] is not None and type(item["inceptTime"]) is not int:
        problems["inceptTime"] = f"type {type(item['inceptTime']).__name__}"
    return problems


def inspect_list_shape(items: list[Any]) -> dict[str, str]:
    """Return list fields whose key is missing or whose value has the wrong type on most vaults.

    Only items that identify a vault are counted. A field is a shape change when more
    than ``SHAPE_PROBLEM_PERCENT`` of them have a problem with it; a few malformed
    vaults are logged and read as values instead (an unusable value counts as null),
    so one bad item cannot pause comparison for every other vault.

    ``isYearn`` may be absent inside ``inclusion``; that is a value, not a shape
    change. A missing ``inclusion`` object, or ``isYearn`` present as a non-boolean,
    is a shape problem. The first problem seen for a field is the one reported.

    Args:
        items: Raw Kong list payload.

    Returns:
        Map of field name to ``missing`` or ``type <name>``.
    """
    counts: dict[str, int] = {}
    first: dict[str, str] = {}
    total = 0
    for item in items:
        if not isinstance(item, dict) or parse_vault(item) is None:
            continue
        total += 1
        for key, problem in _item_shape_problems(item).items():
            counts[key] = counts.get(key, 0) + 1
            first.setdefault(key, problem)
    problems: dict[str, str] = {}
    for key, count in counts.items():
        if count * 100 > total * SHAPE_PROBLEM_PERCENT:
            problems[key] = first[key]
        else:
            logger.warning("Kong list field %s is %s on %d of %d vaults; read as values", key, first[key], count, total)
    return problems


def _string_or_none(item: dict[str, Any], key: str) -> str | None:
    value = item.get(key)
    return value if isinstance(value, str) else None


def parse_vault(item: dict[str, Any]) -> Observation | None:
    """Parse one Kong list object into an observation.

    Args:
        item: One list element.

    Returns:
        The observation, or None when the address or chain id cannot identify a vault.
    """
    address = item.get("address")
    chain_id = item.get("chainId")
    if not isinstance(address, str) or _ADDRESS.fullmatch(address) is None:
        return None
    if type(chain_id) is not int:
        return None
    inclusion = item.get("inclusion")
    is_yearn: bool | None = None
    if isinstance(inclusion, dict) and isinstance(inclusion.get("isYearn"), bool):
        is_yearn = inclusion["isYearn"]
    incept = item.get("inceptTime")
    name = item.get("name")
    if not isinstance(name, str) or not name:
        symbol = item.get("symbol")
        name = symbol if isinstance(symbol, str) and symbol else "unknown"
    return Observation(
        chain_id=chain_id,
        address=address.lower(),
        display_address=address,
        name=name,
        evidence={
            "origin": _string_or_none(item, "origin"),
            "isYearn": is_yearn,
            "type": _string_or_none(item, "type"),
            "kind": _string_or_none(item, "kind"),
            "category": _string_or_none(item, "category"),
            "apiVersion": _string_or_none(item, "apiVersion"),
            "inceptTime": incept if type(incept) is int else None,
            "governance": None,
            "registry": None,
        },
    )


def parse_observations(items: list[Any]) -> list[Observation]:
    """Parse every identifiable vault in a Kong list payload.

    Args:
        items: Raw list payload.
    """
    observations: list[Observation] = []
    skipped = 0
    for item in items:
        if not isinstance(item, dict):
            skipped += 1
            continue
        parsed = parse_vault(item)
        if parsed is None:
            skipped += 1
            continue
        observations.append(parsed)
    if skipped:
        logger.warning("Skipped %d Kong list items with no vault identity", skipped)
    return observations


def row_evidence(row: dict[str, Any]) -> dict[str, Any]:
    """Return the evidence dict stored on a state row."""
    evidence = row.get("evidence")
    return evidence if isinstance(evidence, dict) else {}


def row_v3(row: dict[str, Any]) -> bool:
    """Return whether a stored row is a v3 vault."""
    api = row_evidence(row).get("apiVersion")
    return is_v3(api if isinstance(api, str) else None)


def row_fields_complete(row: dict[str, Any]) -> bool:
    """Return whether a stored row's list evidence is complete."""
    return evidence_complete(row_evidence(row))


def mass_loss(lost: int, base: int) -> bool:
    """Return True when more than 20% of a baseline of complete vaults lost evidence.

    One vault is always reported on its own. A single complete vault is 100% of its
    baseline, and that transition is the per-vault alert, not an outage.

    Args:
        lost: Complete vaults from the previous run that are still listed and no longer complete.
        base: Complete vaults that were present on the previous run.
    """
    return lost >= 2 and base > 0 and lost * 100 > base * MASS_LOSS_PERCENT


def chain_label(chain_id: int) -> str:
    """Return a short chain name, or ``chain <id>`` when this repo does not know it."""
    try:
        name = Chain.from_chain_id(chain_id).network_name
    except ValueError:
        return f"chain {chain_id}"
    return f"{name} (chain {chain_id})"


def vault_url(chain_id: int, address: str) -> str:
    """Return the yearn.fi vault page for an address."""
    return f"https://yearn.fi/vaults/{chain_id}/{address}"


def _fmt(value: object) -> str:
    return json.dumps(value)


def diff_lines(old: dict[str, Any] | None, new: dict[str, Any], fields: tuple[str, ...]) -> list[str]:
    """Return ``field: old → new`` lines for values that differ.

    Args:
        old: Previous evidence, or None when the vault was not stored.
        new: Evidence observed this run.
        fields: Field names to compare, in display order.
    """
    lines: list[str] = []
    for name in fields:
        after = new.get(name)
        if old is None:
            lines.append(f"{name}: absent → {_fmt(after)}")
            continue
        before = old.get(name)
        if before != after:
            lines.append(f"{name}: {_fmt(before)} → {_fmt(after)}")
    return lines


def _vault_message(heading: str, obs: Observation, lines: list[str]) -> str:
    return "\n".join(
        [heading, f"{chain_label(obs.chain_id)}: {obs.name}", vault_url(obs.chain_id, obs.display_address), *lines]
    )


def shape_alert(field_name: str, problem: str) -> PendingAlert:
    """Build the one alert for a list field whose shape changed.

    Args:
        field_name: Kong field name.
        problem: ``missing`` or a type description.
    """
    message = (
        f"Kong vault list field {field_name} is {problem}. "
        "Comparison of this field is paused until the shape returns. "
        "A missing or mistyped field is not treated as unchanged."
    )
    return PendingAlert(
        issue_id=f"shape:{field_name}",
        fingerprint=f"{field_name}:{problem}",
        severity=AlertSeverity.MEDIUM,
        message=message,
        ongoing=True,
    )


def freshness_alert(refresh: Refresh) -> PendingAlert:
    """Build the alert for a Kong snapshot that is stale or not readable.

    Args:
        refresh: Parsed ``x-last-refresh`` header.
    """
    if refresh.status == "stale":
        message = f"Kong vault data is stale. {refresh.detail}."
    else:
        message = (
            f"Kong vault freshness is unknown ({refresh.status}). {refresh.detail}. "
            "Unknown freshness is not treated as fresh."
        )
    return PendingAlert(
        issue_id="freshness",
        fingerprint=refresh.fingerprint,
        severity=AlertSeverity.MEDIUM,
        message=message,
        ongoing=True,
    )


def list_failure_alert(count: int, error: str) -> PendingAlert:
    """Build the alert for repeated Kong list failures.

    Args:
        count: Consecutive failed runs, including this one.
        error: Short failure reason with no response body.
    """
    return PendingAlert(
        issue_id="list",
        fingerprint="down",
        severity=AlertSeverity.MEDIUM,
        message=(
            f"Kong vault list failed {count} times in a row ({error}). Vault endorsement evidence was not compared."
        ),
        ongoing=True,
    )


@dataclass(frozen=True)
class AddressChange:
    """One v2 governance or registry value that differs from the stored baseline."""

    field: str
    before: Any
    after: Any
    obs: Observation


def _governance_diffs(row: dict[str, Any], obs: Observation) -> list[AddressChange]:
    """Return governance and registry diffs for a v2 vault both sides have already read.

    The first successful snapshot is a baseline, not a change. A vault that is not
    legacy v2 on both sides is ignored.

    Args:
        row: Stored vault row.
        obs: Current observation.
    """
    previous_api = row_evidence(row).get("apiVersion")
    previous_legacy = is_legacy_v2(previous_api if isinstance(previous_api, str) else None)
    if not is_legacy_v2(obs.api_version) or not previous_legacy:
        return []
    if not row.get("governance_known") or not obs.governance_known:
        return []
    old = row_evidence(row)
    changes: list[AddressChange] = []
    for field_name in GOVERNANCE_FIELDS:
        before = old.get(field_name)
        after = obs.evidence.get(field_name)
        if before != after:
            changes.append(AddressChange(field=field_name, before=before, after=after, obs=obs))
    return changes


def _routine_governance(change: AddressChange) -> bool:
    """Return True when governance moved to the Yearn multisig configured for that chain.

    Args:
        change: One governance or registry diff.
    """
    if change.field != "governance" or not isinstance(change.after, str):
        return False
    expected = YEARN_GOVERNANCE_MULTISIGS.get(change.obs.chain_id)
    return expected is not None and change.after.lower() == expected.lower()


def _group_address_changes(changes: list[AddressChange]) -> list[list[AddressChange]]:
    """Group changes that share a field and the same old and new address.

    Args:
        changes: Governance and registry diffs from this run.

    Returns:
        Groups in field and address order. Vaults inside a group follow the state key.
    """
    groups: dict[tuple[str, str, str], list[AddressChange]] = {}
    for change in changes:
        groups.setdefault((change.field, _fmt(change.before), _fmt(change.after)), []).append(change)
    ordered: list[list[AddressChange]] = []
    for key in sorted(groups):
        ordered.append(sorted(groups[key], key=lambda item: item.obs.key))
    return ordered


def _shared_chain(changes: list[AddressChange]) -> int | None:
    """Return the chain id when every change is on that chain."""
    chain_ids = {change.obs.chain_id for change in changes}
    if len(chain_ids) == 1:
        return next(iter(chain_ids))
    return None


def _linked_address(chain_id: int | None, value: object) -> str:
    """Return a full address, with an explorer link when the chain is known.

    Args:
        chain_id: Chain shared by the group, or None when the group spans chains.
        value: Stored governance or registry value.
    """
    text = _fmt(value)
    if chain_id is None or not isinstance(value, str) or _ADDRESS.fullmatch(value) is None:
        return text
    try:
        explorer = Chain.from_chain_id(chain_id).explorer_url
    except ValueError:
        return text
    if not explorer:
        return text
    return f"{text} {explorer}/address/{value}"


def _address_move(change: AddressChange, chain_id: int | None) -> str:
    """Return ``field: old → new`` with explorer links when the chain is shared."""
    return f"{change.field}: {_linked_address(chain_id, change.before)} → {_linked_address(chain_id, change.after)}"


def _vault_sample(changes: list[AddressChange]) -> list[str]:
    """Return yearn.fi links for the first vaults in a group, plus a remainder line."""
    lines = [
        f"- {chain_label(change.obs.chain_id)} {change.obs.name} "
        f"{vault_url(change.obs.chain_id, change.obs.display_address)}"
        for change in changes[:MASS_SAMPLE_LIMIT]
    ]
    remaining = len(changes) - MASS_SAMPLE_LIMIT
    if remaining > 0:
        lines.append(f"... and {remaining} more")
    return lines


def _governance_handoff_digest(changes: list[AddressChange]) -> str:
    """Return one digest block for a routine Yearn multisig governance acceptance.

    Args:
        changes: Vaults whose governance moved between the same two addresses. Non-empty.
    """
    first = changes[0]
    count = len(changes)
    noun = "vault" if count == 1 else "vaults"
    move = _address_move(first, _shared_chain(changes))
    lines = [
        f"v2 governance accepted by the Yearn multisig (no alert): {count} {noun}. {move}",
        *_vault_sample(changes),
    ]
    return "\n".join(lines)


def address_change_alert(changes: list[AddressChange]) -> PendingAlert:
    """Build one alert for vaults whose governance or registry moved between the same addresses.

    Governance moving outside ``YEARN_GOVERNANCE_MULTISIGS`` is HIGH. Registry changes
    stay MEDIUM. Routine multisig acceptances are not passed here.

    Args:
        changes: One group sharing field, old address, and new address. Non-empty.
    """
    first = changes[0]
    governance = first.field == "governance"
    severity = AlertSeverity.HIGH if governance else AlertSeverity.MEDIUM
    heading = _HIGH_GOVERNANCE if governance else _MEDIUM_REGISTRY
    chain_id = _shared_chain(changes)
    move = _address_move(first, chain_id)
    count = len(changes)
    noun = "vault" if count == 1 else "vaults"
    keys = tuple(change.obs.key for change in changes)
    summary = f"[{severity.value.upper()}] {_SHORT_HEADINGS[heading]}: {count} {noun} {move}"
    return PendingAlert(
        issue_id=f"{first.field}:{_fmt(first.before)}:{_fmt(first.after)}",
        fingerprint=f"{severity.value}|{move}|{','.join(keys)}",
        severity=severity,
        message="\n".join([heading, f"{count} {noun}. {move}", *_vault_sample(changes)]),
        revert_keys=keys,
        summary=summary,
    )


def _transition_alert(row: dict[str, Any] | None, obs: Observation) -> PendingAlert | None:
    old = row_evidence(row) if row is not None else None
    was_v3_complete = row is not None and row_v3(row) and row_fields_complete(row)
    now_v3_complete = obs.v3 and obs.fields_complete
    was_fields = row is not None and row_fields_complete(row)

    heading: str | None = None
    severity = AlertSeverity.MEDIUM
    if row is None and now_v3_complete:
        heading = _HIGH_BECAME_COMPLETE
        severity = AlertSeverity.HIGH
    elif row is not None and now_v3_complete and not was_v3_complete:
        heading = _HIGH_BECAME_COMPLETE
        severity = AlertSeverity.HIGH
    elif row is not None and was_fields and not obs.fields_complete:
        heading = _MEDIUM_NO_LONGER_COMPLETE
    elif row is not None and was_v3_complete and not now_v3_complete:
        heading = _MEDIUM_NOT_V3

    if heading is None:
        return None
    lines = diff_lines(old, obs.evidence, COMPLETENESS_DIFF_FIELDS)
    summary = (
        f"[{severity.value.upper()}] {_SHORT_HEADINGS[heading]}: {chain_label(obs.chain_id)} {obs.name} "
        f"{vault_url(obs.chain_id, obs.display_address)} {'; '.join(lines)}"
    )
    return PendingAlert(
        issue_id=f"vault:{obs.key}",
        fingerprint=f"{severity.value}|{'|'.join(lines)}",
        severity=severity,
        message=_vault_message(heading, obs, lines),
        revert_keys=(obs.key,),
        summary=summary.rstrip(),
    )


def _lost_evidence(row: dict[str, Any], obs: Observation) -> bool:
    """Return True when a complete stored row would now send a 'no longer' alert."""
    return not obs.fields_complete or (row_v3(row) and not obs.v3)


def burst_alert(alerts: list[PendingAlert]) -> PendingAlert:
    """Collapse many per-vault alerts from one run into one summary alert.

    The new values are stored once it is delivered, like the per-vault alerts it
    replaces. If it is not delivered, every vault in it is re-compared next run.

    Args:
        alerts: Per-vault alerts, more than ``VAULT_ALERT_BURST_LIMIT``.
    """
    ordered = sorted(alerts, key=lambda alert: (alert.severity != AlertSeverity.HIGH, alert.issue_id))
    high = sum(1 for alert in alerts if alert.severity == AlertSeverity.HIGH)
    lines = [
        f"{len(alerts)} vault endorsement changes in one run ({high} HIGH, {len(alerts) - high} MEDIUM).",
        f"That is more than {VAULT_ALERT_BURST_LIMIT}, so this is one alert instead of one per vault.",
        "Many changes at once often mean a CMS or Kong data change. Check yearn.fi.",
    ]
    lines.extend(f"- {alert.summary}" for alert in ordered[:MASS_SAMPLE_LIMIT])
    remaining = len(ordered) - MASS_SAMPLE_LIMIT
    if remaining > 0:
        lines.append(f"... and {remaining} more")
    keys = tuple(key for alert in ordered for key in alert.revert_keys)
    return PendingAlert(
        issue_id="burst",
        fingerprint=",".join(sorted(keys)),
        severity=AlertSeverity.HIGH if high else AlertSeverity.MEDIUM,
        message="\n".join(lines),
        revert_keys=keys,
    )


def _digest_new(obs: Observation) -> str:
    if obs.fields_complete and not obs.v3:
        kind = "new v2 vault with classification fields set; governance allowlist is not checked"
    else:
        kind = "new vault with incomplete evidence"
    return f"{kind}: {chain_label(obs.chain_id)} {obs.name} {vault_url(obs.chain_id, obs.display_address)}"


def _digest_left(row: dict[str, Any]) -> str:
    chain_id = row.get("chain_id")
    address = row.get("display_address") or row.get("address")
    name = row.get("name") or "unknown"
    if type(chain_id) is int and isinstance(address, str):
        return f"left the list: {chain_label(chain_id)} {name} {vault_url(chain_id, address)}"
    return f"left the list: {name}"


def _mass_alert(
    lost: list[Observation], base: int, v3_lost: int, v3_base: int, previous: dict[str, Any]
) -> PendingAlert:
    percent = (100 * len(lost)) / base
    lines = [
        f"Endorsement evidence was lost on {len(lost)} of {base} vaults ({percent:.1f}%); v3: {v3_lost} of {v3_base}.",
        "That is more than 20% in one run, so this is one alert instead of one per vault.",
        "Individual evidence was not stored. This often means a CMS or Kong outage.",
    ]
    for obs in lost[:MASS_SAMPLE_LIMIT]:
        row = previous.get(obs.key)
        old = row_evidence(row) if isinstance(row, dict) else None
        diff = diff_lines(old, obs.evidence, COMPLETENESS_DIFF_FIELDS)
        summary = "; ".join(diff) if diff else "no longer v3-complete"
        lines.append(
            f"- {chain_label(obs.chain_id)} {obs.name} {vault_url(obs.chain_id, obs.display_address)} {summary}"
        )
    remaining = len(lost) - MASS_SAMPLE_LIMIT
    if remaining > 0:
        lines.append(f"... and {remaining} more")
    fingerprint = f"{len(lost)}/{base}:" + ",".join(sorted(obs.key for obs in lost))
    return PendingAlert(
        issue_id="mass",
        fingerprint=fingerprint,
        severity=AlertSeverity.HIGH,
        message="\n".join(lines),
        ongoing=True,
        revert_keys=tuple(obs.key for obs in lost),
    )


def _chain_ids(value: object) -> set[int]:
    if not isinstance(value, list):
        return set()
    return {item for item in value if type(item) is int}


def _issues(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    return {key: item for key, item in value.items() if isinstance(key, str) and isinstance(item, dict)}


def _vaults(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    return {key: item for key, item in value.items() if isinstance(key, str) and isinstance(item, dict)}


def carry_issues(
    previous: dict[str, Any],
    problems: dict[str, str],
    refresh: Refresh,
    *,
    mass: bool | None,
) -> dict[str, Any]:
    """Copy open issues, dropping ones whose condition cleared.

    Args:
        previous: Issues stored on the prior run.
        problems: Current list-shape problems.
        refresh: Current freshness.
        mass: False clears a mass-loss issue. None leaves it alone.
    """
    issues = copy.deepcopy(_issues(previous.get("open_issues")))
    issues.pop("list", None)
    if refresh.fresh:
        issues.pop("freshness", None)
    for key in [item for item in issues if item.startswith("shape:")]:
        if key.removeprefix("shape:") not in problems:
            issues.pop(key, None)
    if mass is False:
        issues.pop("mass", None)
    return issues


def _shape_alerts(problems: dict[str, str]) -> list[PendingAlert]:
    return [shape_alert(name, problems[name]) for name in sorted(problems)]


def _with_freshness(alerts: list[PendingAlert], refresh: Refresh) -> list[PendingAlert]:
    if not refresh.fresh:
        alerts.append(freshness_alert(refresh))
    return alerts


def empty_state() -> dict[str, Any]:
    """Return a state document that has not been seeded."""
    return {
        "version": STATE_VERSION,
        "seeded": False,
        "chains": [],
        "consecutive_list_failures": 0,
        "vaults": {},
        "open_issues": {},
    }


def _next_shell(vaults: dict[str, Any], chains: list[int], issues: dict[str, Any]) -> dict[str, Any]:
    """Build a seeded state document from the pieces a successful list produced."""
    return {
        "version": STATE_VERSION,
        "seeded": True,
        "chains": chains,
        "consecutive_list_failures": 0,
        "vaults": vaults,
        "open_issues": issues,
    }


def hold(state: dict[str, Any], problems: dict[str, str], refresh: Refresh) -> Outcome:
    """Alert on shape and freshness without treating the list as a new baseline.

    Args:
        state: Current stored state.
        problems: List-shape problems. Completeness fields block comparison.
        refresh: Snapshot freshness for this run.
    """
    nxt = copy.deepcopy(state)
    nxt["version"] = STATE_VERSION
    nxt["consecutive_list_failures"] = 0
    nxt["open_issues"] = carry_issues(state, problems, refresh, mass=None)
    logger.error("Not comparing endorsement evidence; Kong list shape: %s", ", ".join(sorted(problems)))
    return Outcome(
        alerts=_with_freshness(_shape_alerts(problems), refresh),
        digest=[],
        next_state=nxt,
        seeded_now=False,
        refresh=refresh,
    )


def seed(observations: list[Observation], refresh: Refresh) -> Outcome:
    """Store the first baseline. No alerts, including when the header is already stale.

    Args:
        observations: Vaults from a well-shaped list, with v2 snapshots merged.
        refresh: Logged, not alerted. Open list-failure issues are dropped with the new document.
    """
    chains = sorted({obs.chain_id for obs in observations})
    vaults = {obs.key: obs.to_row(present=True) for obs in observations}
    logger.info(
        "Seeded endorsement state for %d vaults on %d chains; no alerts on the first run (%s)",
        len(observations),
        len(chains),
        refresh.detail,
    )
    return Outcome(
        alerts=[],
        digest=[],
        next_state=_next_shell(vaults, chains, {}),
        seeded_now=True,
        refresh=refresh,
    )


def compare(
    state: dict[str, Any],
    observations: list[Observation],
    problems: dict[str, str],
    refresh: Refresh,
) -> Outcome:
    """Compare a well-shaped list to the seeded baseline.

    Args:
        state: Seeded monitor state.
        observations: Current vaults, with v2 governance merged where it was fetched.
        problems: Non-blocking shape problems (``inceptTime`` only, in practice).
        refresh: Snapshot freshness.

    Returns:
        Alerts, a log-only digest, and the next state. Mass-loss evidence is not stored.
    """
    previous = _vaults(state.get("vaults"))
    current = {obs.key: obs for obs in observations}
    # Every previously complete vault counts, legacy v2 included: each one that loses its
    # fields would otherwise be its own alert. v3 is also judged alone so a v3-only outage
    # is not diluted below the threshold by the larger v2 set.
    base = [key for key, row in previous.items() if row.get("present") and row_fields_complete(row)]
    v3_base = [key for key in base if row_v3(previous[key])]
    lost_keys = [key for key in base if key in current and _lost_evidence(previous[key], current[key])]
    v3_lost = [key for key in lost_keys if row_v3(previous[key])]
    lost = [current[key] for key in sorted(lost_keys)]
    is_mass = mass_loss(len(lost), len(base)) or mass_loss(len(v3_lost), len(v3_base))
    lost_set = set(lost_keys) if is_mass else set()

    alerts = _shape_alerts(problems)
    if is_mass:
        alerts.append(_mass_alert(lost, len(base), len(v3_lost), len(v3_base), previous))
        logger.error(
            "Endorsement mass loss on %d of %d vaults (%d of %d v3)", len(lost), len(base), len(v3_lost), len(v3_base)
        )
    elif "mass" in _issues(state.get("open_issues")):
        logger.info("Endorsement mass-loss condition cleared")

    digest: list[str] = []
    known_chains = _chain_ids(state.get("chains"))
    seen_chains = {obs.chain_id for obs in observations}
    for chain_id in sorted(seen_chains - known_chains):
        digest.append(f"new chain {chain_id}")

    vault_alerts: list[PendingAlert] = []
    address_changes: list[AddressChange] = []
    for obs in sorted(current.values(), key=lambda item: item.key):
        row = previous.get(obs.key)
        if obs.key in lost_set:
            continue
        if row is None:
            if obs.v3 and obs.fields_complete:
                alert = _transition_alert(None, obs)
                if alert is not None:
                    vault_alerts.append(alert)
            else:
                digest.append(_digest_new(obs))
            continue
        if not row.get("present"):
            logger.debug("Vault %s is listed again", obs.key)
        alert = _transition_alert(row, obs)
        if alert is not None:
            vault_alerts.append(alert)
        address_changes.extend(_governance_diffs(row, obs))
    routine: list[AddressChange] = []
    actionable: list[AddressChange] = []
    for change in address_changes:
        if _routine_governance(change):
            routine.append(change)
        else:
            actionable.append(change)
    for group in _group_address_changes(actionable):
        vault_alerts.append(address_change_alert(group))
    if len(vault_alerts) > VAULT_ALERT_BURST_LIMIT:
        logger.error("%d per-vault endorsement alerts in one run; sending one summary", len(vault_alerts))
        alerts.append(burst_alert(vault_alerts))
    else:
        alerts.extend(vault_alerts)

    for key, row in sorted(previous.items()):
        if row.get("present") and key not in current:
            digest.append(_digest_left(row))
    for group in _group_address_changes(routine):
        digest.append(_governance_handoff_digest(group))

    _with_freshness(alerts, refresh)

    next_vaults: dict[str, Any] = {}
    for obs in observations:
        if obs.key in lost_set:
            next_vaults[obs.key] = copy.deepcopy(previous[obs.key])
            continue
        row = obs.to_row(present=True)
        old = previous.get(obs.key)
        if "inceptTime" in problems and isinstance(old, dict):
            row["evidence"]["inceptTime"] = row_evidence(old).get("inceptTime")
        next_vaults[obs.key] = row
    for key, row in previous.items():
        if key not in next_vaults:
            kept = copy.deepcopy(row)
            kept["present"] = False
            next_vaults[key] = kept

    chains = sorted(known_chains | seen_chains)
    issues = carry_issues(state, problems, refresh, mass=is_mass)
    return Outcome(
        alerts=alerts,
        digest=digest,
        next_state=_next_shell(next_vaults, chains, issues),
        seeded_now=False,
        refresh=refresh,
    )


def load_state() -> dict[str, Any]:
    """Load endorsement state, or an empty document when nothing is stored.

    Returns:
        The state document.

    Raises:
        StateError: The stored document is not the expected JSON object.
    """
    raw = state_get(STATE_NAMESPACE, STATE_KEY)
    if raw is None or raw == "":
        return empty_state()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise StateError("endorsement state is not JSON") from exc
    if not isinstance(data, dict) or data.get("version") != STATE_VERSION:
        raise StateError("endorsement state has an unexpected shape")
    if not isinstance(data.get("vaults"), dict) or not isinstance(data.get("open_issues"), dict):
        raise StateError("endorsement state has an unexpected shape")
    data.setdefault("chains", [])
    data.setdefault("consecutive_list_failures", 0)
    data.setdefault("seeded", False)
    return data


def save_state(state: dict[str, Any]) -> None:
    """Persist endorsement state."""
    state_set(STATE_NAMESPACE, STATE_KEY, json.dumps(state, sort_keys=True, separators=(",", ":")))


def fetch_list() -> list[Any]:
    """Fetch the Kong vault list.

    Returns:
        The JSON list.

    Raises:
        KongListError: The request failed, the body was not a list, or the list was empty.
    """
    try:
        response = request_with_retry("get", KONG_LIST_URL, timeout=LIST_TIMEOUT_SECONDS, retries=LIST_RETRIES)
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise KongListError(type(exc).__name__) from exc
    if not isinstance(payload, list):
        raise KongListError(f"expected a list, got {type(payload).__name__}")
    if not payload:
        raise KongListError("empty list")
    return payload


def fetch_snapshot(chain_id: int, address: str) -> SnapshotFetch:
    """Fetch one Kong vault snapshot.

    Args:
        chain_id: Vault chain id.
        address: Vault address as Kong published it.

    Returns:
        The header and body, or an error snapshot. Does not raise.
    """
    url = f"{KONG_SNAPSHOT_URL}/{chain_id}/{address}"
    try:
        response = request_with_retry(
            "get",
            url,
            timeout=SNAPSHOT_TIMEOUT_SECONDS,
            retries=SNAPSHOT_RETRIES,
            log_errors=False,
        )
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        logger.warning("Kong snapshot %s/%s failed: %s", chain_id, address, type(exc).__name__)
        return SnapshotFetch(header=None, body=None, error=type(exc).__name__)
    header = response.headers.get("x-last-refresh")
    header_text = header if isinstance(header, str) and header.strip() else None
    if not isinstance(payload, dict):
        return SnapshotFetch(header=header_text, body=None, error="not-object")
    return SnapshotFetch(header=header_text, body=payload, error=None)


def refresh_from_fetch(fetched: SnapshotFetch | None, now: int) -> Refresh:
    """Turn a snapshot fetch into a freshness result.

    Args:
        fetched: Snapshot fetch, or None when no request was made.
        now: Current unix time in seconds.
    """
    if fetched is None or fetched.error:
        return Refresh("unavailable", "snapshot request failed, so Kong freshness is unknown")
    return parse_last_refresh(fetched.header, now)


def fetch_snapshots(targets: list[tuple[int, str]], deadline: float | None = None) -> dict[str, SnapshotFetch]:
    """Fetch snapshots with a small worker pool, starting none after ``deadline``.

    The first target (the freshness probe) is always fetched. A target skipped for
    time is left out of the result, so its ``snapshot_at`` does not advance and it
    is among the oldest due on the next run.

    Args:
        targets: ``(chain id, address)`` pairs. The address is the one Kong published.
        deadline: ``time.monotonic()`` value after which no request starts. None means no limit.

    Returns:
        Results keyed by ``vault_key``, for the targets that were fetched.
    """
    if not targets:
        return {}

    def fetch(indexed: tuple[int, tuple[int, str]]) -> SnapshotFetch | None:
        index, (chain_id, address) = indexed
        if index and deadline is not None and time.monotonic() >= deadline:
            return None
        return fetch_snapshot(chain_id, address)

    workers = min(SNAPSHOT_CONCURRENCY, len(targets))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        fetched = list(pool.map(fetch, enumerate(targets)))
    results = {
        vault_key(chain_id, address): result
        for (chain_id, address), result in zip(targets, fetched, strict=True)
        if result is not None
    }
    skipped = len(targets) - len(results)
    if skipped:
        logger.warning("Skipped %d Kong snapshots to stay inside the run time budget", skipped)
    return results


def freshness_target(observations: list[Observation]) -> Observation:
    """Pick the vault whose snapshot supplies ``x-last-refresh``.

    Prefers a v3 vault so the every-run request is not a v2 governance read.

    Args:
        observations: Vaults parsed from this list.
    """
    pool = [obs for obs in observations if obs.v3] or observations
    return min(pool, key=lambda obs: (obs.chain_id, obs.address))


def snapshot_targets(
    observations: list[Observation],
    vaults: dict[str, Any],
    now: int,
) -> list[tuple[int, str]]:
    """Return the freshness snapshot plus v2 vaults due for governance.

    Args:
        observations: Current vaults.
        vaults: Stored rows from the previous run.
        now: Current unix time in seconds.

    Returns:
        ``(chain id, display address)`` pairs, freshness target first.
    """
    fresh = freshness_target(observations)
    targets = [(fresh.chain_id, fresh.display_address)]
    seen = {fresh.key}
    due: list[tuple[int, int, str, str]] = []
    for obs in observations:
        if not is_legacy_v2(obs.api_version) or obs.key in seen:
            continue
        row = vaults.get(obs.key)
        snapshot_at = int(row.get("snapshot_at") or 0) if isinstance(row, dict) else 0
        if snapshot_at and now - snapshot_at < SNAPSHOT_INTERVAL_SECONDS:
            continue
        due.append((snapshot_at, obs.chain_id, obs.display_address, obs.key))
    due.sort()
    for _snapshot_at, chain_id, display, key in due[:MAX_SNAPSHOTS_PER_RUN]:
        if key in seen:
            continue
        seen.add(key)
        targets.append((chain_id, display))
    return targets


def apply_governance(obs: Observation, body: dict[str, Any]) -> bool:
    """Copy snapshot governance and registry onto a v2 observation.

    Args:
        obs: Vault to update.
        body: Snapshot JSON object.

    Returns:
        True when both fields were present and had a usable type. Addresses are lowercased.
    """
    if "governance" not in body or "registry" not in body:
        return False
    governance = body["governance"]
    registry = body["registry"]
    if governance is not None and not isinstance(governance, str):
        return False
    if registry is not None and not isinstance(registry, str):
        return False
    obs.evidence["governance"] = governance.lower() if isinstance(governance, str) else None
    obs.evidence["registry"] = registry.lower() if isinstance(registry, str) else None
    return True


def hydrate_governance(
    observations: list[Observation],
    vaults: dict[str, Any],
    fetched: dict[str, SnapshotFetch],
    now: int,
) -> None:
    """Merge fetched v2 governance into observations, or keep the stored value.

    A fetch counts toward the hourly cap even when it fails, so a dead snapshot
    is not retried every run. The first successful read is not a change by itself;
    ``governance_known`` stays false until a body is applied.

    Args:
        observations: Vaults to update in place.
        vaults: Previous stored rows.
        fetched: Snapshot results keyed by vault key.
        now: Current unix time in seconds.
    """
    by_key = {obs.key: obs for obs in observations}
    for key, result in fetched.items():
        obs = by_key.get(key)
        if obs is None or not is_legacy_v2(obs.api_version):
            continue
        obs.snapshot_at = now
        if result.error is None and result.body is not None and apply_governance(obs, result.body):
            obs.governance_known = True
    for obs in observations:
        if not is_legacy_v2(obs.api_version) or obs.governance_known:
            continue
        row = vaults.get(obs.key)
        if not isinstance(row, dict):
            continue
        if obs.snapshot_at == 0:
            obs.snapshot_at = int(row.get("snapshot_at") or 0)
        evidence = row_evidence(row)
        obs.evidence["governance"] = evidence.get("governance")
        obs.evidence["registry"] = evidence.get("registry")
        obs.governance_known = bool(row.get("governance_known"))


def _stored_probe(state: dict[str, Any]) -> tuple[int, str] | None:
    for row in _vaults(state.get("vaults")).values():
        chain_id = row.get("chain_id")
        address = row.get("display_address") or row.get("address")
        if type(chain_id) is int and isinstance(address, str):
            return chain_id, address
    return None


def deliver(alert: PendingAlert) -> bool:
    """Send one alert to the yearn.fi web chat, or the errors channel.

    Returns:
        True when Telegram accepted the message. False when no private channel
        is configured or the send was skipped. Never selects the public Yearn chat.

    Raises:
        TelegramError: Telegram rejected the message.
    """
    channel = yearn_web_delivery_channel()
    if channel is None:
        logger.error("TELEGRAM_CHAT_ID_YEARN_WEB and the errors channel are unset; not sending an endorsement alert")
        return False
    # dispatch=False: endorsement changes, including a governance HIGH, are not an emergency withdrawal.
    return send_alert(
        Alert(alert.severity, alert.message, ALERT_PROTOCOL, channel=channel, dispatch=False),
        plain_text=True,
    )


def _issue_due(issues: dict[str, Any], alert: PendingAlert, now: int) -> bool:
    if not alert.ongoing:
        return True
    current = issues.get(alert.issue_id)
    if not isinstance(current, dict) or current.get("fingerprint") != alert.fingerprint:
        return True
    last_sent = current.get("last_sent")
    if type(last_sent) is not int:
        return True
    return now - last_sent >= REMINDER_SECONDS


def _log_digest(lines: list[str]) -> None:
    if not lines:
        return
    shown = lines[:DIGEST_LOG_LIMIT]
    text = "\n".join(shown)
    extra = len(lines) - len(shown)
    if extra:
        text = f"{text}\n... and {extra} more"
    logger.info("Endorsement digest (no alert):\n%s", text)


def _load_state_error() -> dict[str, Any]:
    """Return the stored record of the last unreadable-state alert, or an empty dict."""
    raw = state_get(STATE_NAMESPACE, STATE_ERROR_KEY)
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _clear_state_error() -> None:
    """Forget a previous unreadable-state alert once the state loads again."""
    if state_get(STATE_NAMESPACE, STATE_ERROR_KEY):
        logger.info("Endorsement state is readable again")
        state_set(STATE_NAMESPACE, STATE_ERROR_KEY, "")


def _bad_state_result(exc: StateError, *, dry_run: bool, now: int) -> RunResult:
    """Alert that state cannot be read, at most once per 24h for the same error.

    The record lives under its own key, so it works while the main document is broken.
    """
    alert = PendingAlert(
        issue_id="state",
        fingerprint=str(exc),
        severity=AlertSeverity.MEDIUM,
        message=(
            f"Vault endorsement state could not be read ({exc}). The baseline was not replaced "
            "and nothing is compared until it is fixed. Reminder every 24 hours."
        ),
        ongoing=True,
    )
    if not _issue_due({alert.issue_id: _load_state_error()}, alert, now):
        logger.info("Skipping unchanged endorsement state alert until the 24h reminder")
        return RunResult(seeded_now=False, saved=False)
    if dry_run:
        logger.warning("Dry run would alert: %s", alert.message)
        return RunResult(seeded_now=False, alerts=[alert], saved=False)
    try:
        delivered = deliver(alert)
    except Exception:
        logger.exception("Failed to send endorsement state alert")
        delivered = False
    if delivered:
        record = {"fingerprint": alert.fingerprint, "last_sent": now}
        state_set(STATE_NAMESPACE, STATE_ERROR_KEY, json.dumps(record, sort_keys=True))
    return RunResult(seeded_now=False, alerts=[alert], saved=False)


def _commit(
    outcome: Outcome,
    prior_issues: dict[str, Any],
    original_vaults: dict[str, Any],
    *,
    dry_run: bool,
    now: int,
) -> RunResult:
    due = [alert for alert in outcome.alerts if _issue_due(prior_issues, alert, now)]
    for alert in outcome.alerts:
        if alert not in due and alert.ongoing:
            logger.info("Skipping unchanged %s alert until the 24h reminder", alert.issue_id)
    _log_digest(outcome.digest)
    if dry_run:
        for alert in due:
            logger.warning("Dry run would send %s: %s", alert.severity.value, alert.message.replace("\n", " | "))
        if outcome.seeded_now:
            logger.info("Dry run would seed endorsement state; no alerts on the first run")
        return RunResult(seeded_now=outcome.seeded_now, alerts=due, digest=outcome.digest, saved=False)

    failed: set[str] = set()
    sent = False
    for alert in due:
        try:
            ok = deliver(alert)
        except Exception:
            logger.exception("Failed to send endorsement alert %s", alert.issue_id)
            ok = False
        if not ok:
            failed.update(alert.revert_keys)
            continue
        sent = True
        if alert.ongoing:
            outcome.next_state["open_issues"][alert.issue_id] = {"fingerprint": alert.fingerprint, "last_sent": now}
    if failed:
        vaults = outcome.next_state["vaults"]
        for key in failed:
            if key in original_vaults:
                vaults[key] = copy.deepcopy(original_vaults[key])
            else:
                vaults.pop(key, None)
    if due and not sent and failed:
        # A failed vault alert must be seen again. Ongoing issues simply keep their old timestamp.
        logger.error("Endorsement alert was not delivered; vault baseline for that alert was not advanced")
    save_state(outcome.next_state)
    return RunResult(seeded_now=outcome.seeded_now, alerts=due, digest=outcome.digest, saved=True)


def _list_failure(state: dict[str, Any], error: str, *, dry_run: bool, now: int) -> RunResult:
    nxt = copy.deepcopy(state)
    count = int(nxt.get("consecutive_list_failures") or 0) + 1
    nxt["consecutive_list_failures"] = count
    probe = _stored_probe(state)
    if probe is None:
        refresh = Refresh("unavailable", "no vault address is stored, so x-last-refresh was not read")
    else:
        refresh = refresh_from_fetch(fetch_snapshot(probe[0], probe[1]), now)
    alerts: list[PendingAlert] = []
    if count >= 2:
        alerts.append(list_failure_alert(count, error))
    else:
        logger.error("Kong vault list failed (%s); alert starts on the next consecutive failure", error)
    if not refresh.fresh:
        alerts.append(freshness_alert(refresh))
    prior = _issues(state.get("open_issues"))
    nxt["open_issues"] = copy.deepcopy(prior)
    outcome = Outcome(alerts=alerts, digest=[], next_state=nxt, seeded_now=False, refresh=refresh)
    return _commit(outcome, prior, _vaults(state.get("vaults")), dry_run=dry_run, now=now)


def _observe(
    state: dict[str, Any], observations: list[Observation], now: int, deadline: float
) -> tuple[dict[str, SnapshotFetch], Refresh]:
    targets = snapshot_targets(observations, _vaults(state.get("vaults")), now)
    fetched = fetch_snapshots(targets, deadline)
    hydrate_governance(observations, _vaults(state.get("vaults")), fetched, now)
    fresh = freshness_target(observations)
    refresh = refresh_from_fetch(fetched.get(fresh.key), now)
    logger.info(
        "Kong endorsement list: %d vaults (%d v3 complete), %d snapshots, refresh %s",
        len(observations),
        sum(1 for obs in observations if obs.v3 and obs.fields_complete),
        len(fetched),
        refresh.status,
    )
    return fetched, refresh


def run(*, dry_run: bool = False, now: int | None = None) -> RunResult:
    """Read Kong and alert on endorsement-data changes.

    Args:
        dry_run: Log alerts and do not write state.
        now: Unix time override. Defaults to the current time.

    Returns:
        The alerts that were due this run.
    """
    current = int(time.time() if now is None else now)
    deadline = time.monotonic() + SNAPSHOT_DEADLINE_SECONDS
    try:
        state = load_state()
    except StateError as exc:
        logger.error("%s", exc)
        return _bad_state_result(exc, dry_run=dry_run, now=current)
    if not dry_run:
        _clear_state_error()

    try:
        items = fetch_list()
    except KongListError as exc:
        return _list_failure(state, str(exc), dry_run=dry_run, now=current)
    if not isinstance(items, list) or not items:
        return _list_failure(state, "empty list", dry_run=dry_run, now=current)

    observations = parse_observations(items)
    if not observations:
        return _list_failure(state, "no vault identities", dry_run=dry_run, now=current)

    problems = inspect_list_shape(items)
    frozen = bool(COMPARISON_BLOCKERS & problems.keys())
    prior_issues = _issues(state.get("open_issues"))
    original_vaults = copy.deepcopy(_vaults(state.get("vaults")))

    if frozen:
        target = freshness_target(observations)
        refresh = refresh_from_fetch(fetch_snapshot(target.chain_id, target.display_address), current)
        outcome = hold(state, problems, refresh)
    elif not state.get("seeded"):
        _fetched, refresh = _observe(state, observations, current, deadline)
        outcome = seed(observations, refresh)
    else:
        _fetched, refresh = _observe(state, observations, current, deadline)
        outcome = compare(state, observations, problems, refresh)

    return _commit(outcome, prior_issues, original_vaults, dry_run=dry_run, now=current)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments.

    Args:
        argv: Arguments without the program name. Defaults to ``sys.argv``.
    """
    parser = argparse.ArgumentParser(description="Alert when yearn.fi vault endorsement data changes")
    parser.add_argument(
        "--dry-run", action="store_true", help="Log alerts instead of sending them, and do not store state"
    )
    return parser.parse_args(argv)


def main() -> None:
    """Run one endorsement check."""
    args = parse_args()
    run(dry_run=args.dry_run)


if __name__ == "__main__":
    from utils.runner import run_with_alert

    run_with_alert(main, PROTOCOL, alert_protocol=ALERT_PROTOCOL)
