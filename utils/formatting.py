"""Common formatting helpers for monitoring scripts."""

import re
from datetime import UTC, datetime
from decimal import Decimal
from urllib.parse import urlsplit

from utils.chains import Chain

# Any http(s)/ws(s) URL embedded in free text, up to the next whitespace or quote.
_URL_PATTERN = re.compile(r"\b(?:https?|wss?)://[^\s'\"<>]+")
# The request path urllib3 reports without a scheme: "Max retries exceeded with url: /v2/<key> (Caused by ...)".
_BARE_REQUEST_PATH_PATTERN = re.compile(r"\burl: /\S*", re.IGNORECASE)


def address_link(address: str, chain: Chain = Chain.MAINNET, *, label: str = "") -> str:
    """Render an address as a Markdown link to its chain's block explorer.

    Args:
        address: Full address to link.
        chain: Chain the address is on.
        label: Link text. The full address is shown when empty.

    Returns:
        The Markdown link, or the plain text when the chain has no explorer.
    """
    text = label or address
    explorer = chain.explorer_url
    return f"[{text}]({explorer}/address/{address})" if explorer else text


def format_decimal_amount(value: Decimal) -> str:
    """Render a normalized token amount: trim trailing zeros, group the integer part.

    Uses ``Decimal`` end-to-end so a 6-decimal amount like ``50_780000`` formats as
    ``50.78`` exactly, with no float rounding error.
    """
    s = format(value, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    int_part, _, frac = s.partition(".")
    int_fmt = f"{int(int_part):,}"
    return f"{int_fmt}.{frac}" if frac else int_fmt


def normalize_token_amount(raw: int, decimals: int) -> Decimal:
    """Exact raw → human token amount, independent of the global Decimal context.

    Built by shifting the exponent rather than dividing: division is evaluated
    at ``decimal.getcontext().prec``, and several modules set that globally at
    import time (``utils/defillama.py`` uses 18), which silently truncated
    large 18-decimal amounts depending on which modules happened to be
    imported. Exponent construction is exact and context-free.
    """
    digits = Decimal(abs(raw)).as_tuple().digits
    return Decimal((1 if raw < 0 else 0, digits, -decimals))


def format_with_suffix(number: float) -> str:
    """Format number with K, M, B suffixes for readability.

    Negative values are suffixed on their magnitude, so a shortfall reads as
    "-2.50M" rather than "-2500000.00".
    """
    sign = "-" if number < 0 else ""
    magnitude = abs(number)
    if magnitude >= 1_000_000_000:
        return f"{sign}{magnitude / 1_000_000_000:.2f}B"
    if magnitude >= 1_000_000:
        return f"{sign}{magnitude / 1_000_000:.2f}M"
    if magnitude >= 1_000:
        return f"{sign}{magnitude / 1_000:.2f}K"
    return f"{number:.2f}"


def format_usd(number: float) -> str:
    """Format number to readable USD string with K, M, B suffixes."""
    return f"${format_with_suffix(number)}"


def format_asset_amount(raw: int, decimals: int, symbol: str) -> str:
    """Render a raw token amount truncated to two decimals: ``1857483253785268466043`` → ``1,857.48 WETH``.

    Args:
        raw: Amount in the token's smallest unit.
        decimals: Token decimals.
        symbol: Token symbol appended to the amount.

    Returns:
        The amount with thousands separators, ``<0.01`` for dust.
    """
    scale = 10**decimals
    whole, cents = raw // scale, (raw % scale) * 100 // scale
    if whole == 0 and cents == 0 and raw > 0:
        return f"<0.01 {symbol}"
    rendered = f"{whole:,}" if cents == 0 else f"{whole:,}.{cents:02d}"
    return f"{rendered} {symbol}"


def format_utc(timestamp: int) -> str:
    """Render a unix timestamp as ``2026-10-02 17:22 UTC``."""
    return datetime.fromtimestamp(timestamp, UTC).strftime("%Y-%m-%d %H:%M UTC")


def format_token_amount(raw: int, decimals: int) -> float:
    """Convert a raw token amount to a human-readable float."""
    return raw / (10**decimals)


def format_duration(seconds: int) -> str:
    """Format a duration in seconds as a compact human-readable string.

    Minutes are dropped once the duration spans days, so long durations stay
    readable (e.g. "12d 3h" rather than "12d 3h 47m").

    Args:
        seconds: Duration in seconds. Zero or negative renders as "now".

    Returns:
        A string like "now", "45s", "12m", "3h 5m" or "12d 3h".
    """
    if seconds <= 0:
        return "now"
    days = seconds // 86400
    hours = (seconds % 86400) // 3600
    minutes = (seconds % 3600) // 60
    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes and not days:
        parts.append(f"{minutes}m")
    return " ".join(parts) if parts else f"{seconds}s"


def format_age(seconds: int) -> str:
    """Format elapsed time rounded up to a minute.

    Rounding up makes a just-expired freshness limit visible in an alert.

    Args:
        seconds: Non-negative elapsed time in seconds.

    Returns:
        A compact age such as ``31m``, ``1h 1m``, or ``8d 1m``.
    """
    minutes = (max(0, seconds) + 59) // 60
    days, remainder = divmod(minutes, 24 * 60)
    hours, remaining_minutes = divmod(remainder, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if remaining_minutes or not parts:
        parts.append(f"{remaining_minutes}m")
    return " ".join(parts)


def parse_wei(value: object) -> int:
    """Parse a wei amount from untrusted JSON, defaulting to 0 instead of raising.

    Upstream sources disagree on how a zero-value call is represented: the Safe
    API and Envio may return an integer, a decimal string, an empty string, or
    a JSON ``null``. ``int(None)`` and ``int("None")`` both raise, and a raise
    here aborts a whole alert, so every unusable shape collapses to 0.
    """
    if value is None or value == "":
        return 0
    try:
        # Untrusted JSON values deliberately pass through int's runtime validation.
        return int(value)  # ty: ignore[invalid-argument-type]
    except TypeError, ValueError:
        return 0


def redact_urls(text: str) -> str:
    """Reduce every URL in ``text`` to its scheme and host.

    RPC provider URLs usually carry the API key in the path or query string
    (``https://eth-mainnet.g.alchemy.com/v2/<key>``), and web3/provider errors
    echo the full URL back. Keeping only the host leaves enough to tell which
    provider failed without leaking the credential into logs or Telegram.
    Userinfo (``user:pass@``) is dropped along with the path, and so is the
    scheme-less request path in urllib3 connection errors.

    This only recognises those two shapes, so don't rely on it to make arbitrary
    exception text safe for an external channel: prefer leaving that text out.
    """

    def _host_only(match: re.Match[str]) -> str:
        url = match.group(0)
        # Sentence punctuation after a URL ("<url>: timeout") belongs to the text.
        trimmed = url.rstrip(".,:;)]")
        try:
            parts = urlsplit(trimmed)
        except ValueError:
            # Malformed (e.g. "https://[broken/..."): nothing can be shown as the host.
            return f"<redacted>{url[len(trimmed) :]}"
        host = parts.netloc.rsplit("@", 1)[-1] or "?"
        return f"{parts.scheme}://{host}/<redacted>{url[len(trimmed) :]}"

    return _BARE_REQUEST_PATH_PATTERN.sub("url: /<redacted>", _URL_PATTERN.sub(_host_only, text))
