"""Run a script's main function with crash-alert telemetry.

Wrap a script's entrypoint so that any unhandled exception sends a Telegram
alert and the process still exits 0 — so a CI shell loop running multiple
monitoring scripts continues to the next one instead of aborting the whole run.

Usage:
    if __name__ == "__main__":
        run_with_alert(main, PROTOCOL)
"""

import signal
import threading
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from types import FrameType

from utils.logger import get_logger
from utils.process_groups import kill_registered_process_groups
from utils.telegram import get_github_run_url, send_error_message

logger = get_logger("utils.runner")

# An RPC error can carry a whole response body; the full text is in the log.
MAX_ERROR_LENGTH = 300


class CheckFailuresError(Exception):
    """At least one check of a monitoring run failed; the others still ran."""


def run_checks(checks: Sequence[tuple[str, Callable[[], None]]], label: str) -> None:
    """Run every check, then fail if any of them failed.

    One failed check must not hide the others: a check that cannot deliver its
    alert, or cannot read its data, would otherwise stop the checks after it.

    Args:
        checks: Name and zero-arg callable of each check, in run order.
        label: What is being checked, e.g. ``"uniBTC block 123"``. Starts the error message.

    Raises:
        CheckFailuresError: Names each failed check and its error.
    """
    failed: list[str] = []
    for name, check in checks:
        try:
            check()
        except Exception as error:  # noqa: BLE001 - one failed check must not hide the others
            logger.exception("%s %s check failed", label, name)
            failed.append(f"{name} ({type(error).__name__}: {str(error)[:MAX_ERROR_LENGTH]})")
    if failed:
        raise CheckFailuresError(f"{label} checks failed: {', '.join(failed)}")


def _terminate_on_sigterm(signum: int, _frame: FrameType | None) -> None:
    """Stop this script's detached agents, then exit so ``finally`` blocks still run."""
    kill_registered_process_groups()
    raise SystemExit(128 + signum)


@contextmanager
def _sigterm_cleanup() -> Generator[None]:
    """Make SIGTERM (sent by the automation runner on task timeout) clean up instead of dying outright."""
    if threading.current_thread() is not threading.main_thread():
        # Signal handlers can only be installed from the main thread.
        yield
        return
    previous = signal.signal(signal.SIGTERM, _terminate_on_sigterm)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def run_with_alert(
    entrypoint: Callable[[], None],
    protocol: str,
    name: str | None = None,
    *,
    alert_protocol: str | None = None,
) -> None:
    """Run entrypoint(); on unhandled exception, send a Telegram alert and return.

    KeyboardInterrupt and SystemExit are re-raised so explicit exits aren't
    swallowed. All other exceptions trigger a plain-text crash alert routed to
    the dedicated errors channel (labelled with `protocol`; falls back to
    `protocol`'s own channel when no errors destination is configured), then this
    function returns normally so a CI shell loop running multiple scripts
    continues to the next one.

    Args:
        entrypoint: Zero-arg callable to execute (typically the script's `main`).
        protocol: Telegram protocol key used to label the crash alert and as the
            fallback channel.
        name: Optional display name for the script. Defaults to entrypoint.__module__.
        alert_protocol: Protocol key stored in alert history. Defaults to
            ``protocol``; set it (e.g. ``"yearn-internal"``) to keep the crash off a
            public protocol page.
    """
    try:
        with _sigterm_cleanup():
            entrypoint()
    except KeyboardInterrupt, SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - top-level safety net by design
        script = name or entrypoint.__module__
        logger.exception("%s crashed", script)
        # send_telegram_message redacts credentials from the exception text.
        lines = [f"🚨 {script} crashed: {type(exc).__name__}: {exc}"]
        run_url = get_github_run_url()
        if run_url:
            lines.append(f"Run: {run_url}")
        try:
            send_error_message("\n".join(lines), protocol, source="crash", alert_protocol=alert_protocol)
        except Exception:  # noqa: BLE001 - alerting must not itself crash the wrapper
            logger.exception("Failed to send crash alert for %s", script)
