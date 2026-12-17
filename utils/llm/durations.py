"""Recognize uint arguments that hold a duration in seconds, and say how long it is.

EVM contracts measure time with ``block.timestamp``, so a delay, cooldown or
period is a count of seconds. Left raw, ``86400`` reads as a unitless number and
the LLM hedges about it; ``86400 seconds (1d)`` does not.

A known signature settles it outright. Otherwise the ABI parameter name has to
contain a duration word and none of the words that mark block counts
(Governor ``votingDelay``/``votingPeriod`` can be blocks), epochs, or absolute
timestamps (``periodFinish``, ``deadline``).
"""

import re

from utils.formatting import format_duration

# Signature -> index of its seconds argument, for calls whose ABI names may be missing
# (payloads nested in a timelock wrapper are rendered without parameter names).
DURATION_PARAMS: dict[str, int] = {
    # OpenZeppelin TimelockController
    "schedule(address,uint256,bytes,bytes32,bytes32,uint256)": 5,
    "scheduleBatch(address[],uint256[],bytes[],bytes32,bytes32,uint256)": 5,
    "updateDelay(uint256)": 0,
    # Compound-style Timelock
    "setDelay(uint256)": 0,
    # Yearn V3 vault
    "setProfitMaxUnlockTime(uint256)": 0,
    "set_profit_max_unlock_time(uint256)": 0,
}

_DURATION_WORDS = frozenset(
    {"delay", "duration", "cooldown", "interval", "timeout", "period", "heartbeat", "staleness"}
)
# Words that make a matching name something other than seconds: a block or epoch count,
# a Governor voting setting (blocks or timestamps, depending on its clock), or an
# absolute timestamp.
_NOT_SECONDS_WORDS = frozenset(
    {
        "block",
        "blocks",
        "voting",
        "vote",
        "epoch",
        "epochs",
        "round",
        "rounds",
        "slot",
        "slots",
        "finish",
        "end",
        "start",
        "deadline",
        "timestamp",
        "at",
        "until",
        "since",
        "last",
        "expiry",
        "expiration",
    }
)
# Beyond this the value is a sentinel (type(uint256).max as "never"), not a duration.
MAX_DURATION_SECONDS = 100 * 365 * 86400

_NAME_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")


def _name_words(name: str) -> set[str]:
    """``minDelay`` / ``MIN_DELAY`` / ``_min_delay`` → ``{"min", "delay"}``."""
    return {word.lower() for word in _NAME_WORD.findall(name)}


def is_duration_param(signature: str, param_index: int, param_name: str | None, type_str: str) -> bool:
    """True when this uint argument holds a duration in seconds.

    Args:
        signature: The call's canonical signature.
        param_index: Position of the argument in the call.
        param_name: ABI parameter name, when known.
        type_str: ABI type of the argument; only scalar ``uint`` types qualify.

    Returns:
        Whether the argument is a number of seconds.
    """
    if not re.fullmatch(r"uint\d*", type_str):
        return False
    if DURATION_PARAMS.get(signature) == param_index:
        return True
    if not param_name:
        return False
    words = _name_words(param_name)
    return bool(words & _DURATION_WORDS) and not words & _NOT_SECONDS_WORDS


def duration_length(seconds: object) -> str:
    """``86400`` → ``1d``, ``0`` → ``none``; "" for a value that is not a plausible duration.

    Args:
        seconds: The decoded argument.

    Returns:
        The length in days/hours/minutes/seconds, or "" when the value is not an
        int or is a sentinel too large to be a real duration.
    """
    if not isinstance(seconds, int) or isinstance(seconds, bool):
        return ""
    if seconds < 0 or seconds > MAX_DURATION_SECONDS:
        return ""
    return format_duration(seconds) if seconds else "none"
