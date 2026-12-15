"""Execute a profile's tasks as subprocesses and post a single Telegram digest on failure.

The runner is intentionally dumb: every task is a Python script invocation plus an optional
dict of CLI flags. Each task runs in its own subprocess, returncode/duration is captured, and
a single Markdown digest is sent through `utils.telegram.send_telegram_message` after all tasks
finish — so a profile with N failing tasks produces one alert, not N.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from automation import crontab, git_sync
from automation.config import Profile, Task
from automation.process import run_with_graceful_timeout
from utils.redact import redact_secrets
from utils.telegram import TelegramError, escape_markdown, send_telegram_message

logger = logging.getLogger(__name__)

# Protocol slug used to look up Telegram credentials for the failure digest. Falls back to
# TELEGRAM_BOT_TOKEN_DEFAULT / TELEGRAM_CHAT_ID_DEFAULT, mirroring how scripts without a
# dedicated channel are routed today.
TELEGRAM_PROTOCOL: str = "automation"

# How much of a failing task's output to carry into the Telegram digest. The full output is
# still re-emitted to the daemon logs (journald); this is just the tail that makes the alert
# actionable without an SSH round-trip.
_ERROR_TAIL_LINES: int = 4
_ERROR_TAIL_CHARS: int = 500

# A task can exit 0 while still logging a WARNING/ERROR for something it handled
# internally — a failed upload, a skipped enrichment, a degraded data source. That
# output used to land only in the DEBUG dump below, so at the service's default
# LOG_LEVEL=INFO it was invisible and a broken integration could run unnoticed for
# days. These lines are re-emitted at INFO instead, capped so a task that logs
# thousands of warnings can't flood journald.
_TASK_WARNING_MARKERS: tuple[str, ...] = ("WARNING", "ERROR", "CRITICAL")
_MAX_SURFACED_WARNINGS: int = 10


def _warning_lines(stdout: str | None) -> list[str]:
    """Return the WARNING/ERROR/CRITICAL lines from a successful task's output.

    Matches the level token produced by ``utils.logger``'s format. Capped at
    ``_MAX_SURFACED_WARNINGS``; the caller notes how many were suppressed.
    """
    if not stdout:
        return []
    return [line.rstrip() for line in stdout.splitlines() if any(m in line for m in _TASK_WARNING_MARKERS)]


def _error_tail(stdout: str | None, stderr: str | None) -> str | None:
    """Extract a short, human-readable error tail from a failed task's output.

    Prefers stderr — uncaught tracebacks and the interpreter's own error output land there —
    and falls back to stdout (where `utils.logger` handlers write). Returns the last few
    non-empty lines, char-capped, or None when the task produced no output at all (the caller
    then falls back to the bare exit code).
    """
    for stream in (stderr, stdout):
        if not stream:
            continue
        lines = [ln.rstrip() for ln in stream.splitlines() if ln.strip()]
        if not lines:
            continue
        # Tracebacks quote request URLs, which can carry credentials.
        tail = redact_secrets("\n".join(lines[-_ERROR_TAIL_LINES:]))
        if len(tail) > _ERROR_TAIL_CHARS:
            tail = "…" + tail[-_ERROR_TAIL_CHARS:]
        return tail
    return None


def _md_code_block(text: str) -> str:
    """Wrap captured error output in a Telegram Markdown V1 fenced code block.

    Content inside a ``` fence is rendered literally, so a traceback full of Markdown
    metacharacters (`_` `*` `[`, e.g. a module path like `check_stuck_triggers`) can't trip
    the parser and silently drop the whole digest. The only thing that *can* close the fence
    early is a stray backtick, so neutralize those first.
    """
    return "```\n" + text.replace("`", "'") + "\n```"


@dataclass
class TaskResult:
    name: str
    script: str
    returncode: int
    duration_s: float
    skipped: bool = False
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.skipped or self.returncode == 0


@dataclass
class ProfileResult:
    profile: str
    started_at: float
    finished_at: float
    tasks: list[TaskResult] = field(default_factory=list)
    dry_run: bool = False

    @property
    def failures(self) -> list[TaskResult]:
        return [t for t in self.tasks if not t.ok]

    @property
    def ok(self) -> bool:
        return not self.failures

    @property
    def duration_s(self) -> float:
        return self.finished_at - self.started_at

    def telegram_summary(self) -> str:
        """Render the failure digest as Telegram Markdown V1.

        Each failing task gets a one-line header (escaped name + exit code + duration) and,
        when output was captured, its error tail in a fenced code block beneath it so
        multi-line tracebacks stay readable and can't break Markdown parsing.
        """
        lines = [
            f"*automation: {escape_markdown(self.profile)}*",
            f"duration: {self.duration_s:.1f}s",
            f"tasks: {len(self.tasks)} ({len(self.failures)} failed)",
        ]
        for failure in self.failures:
            lines.append(f"❌ *{escape_markdown(failure.name)}* (exit {failure.returncode}, {failure.duration_s:.1f}s)")
            if failure.error:
                lines.append(_md_code_block(failure.error))
        return "\n".join(lines)


def build_argv(task: Task, *, python: str | None = None) -> list[str]:
    """Build the subprocess argv for a task.

    Args are emitted as `--<key>=<value>` in the order they appear in jobs.yaml. Keys keep
    their declared casing (kebab-case in YAML stays kebab-case on the command line) so
    matching the existing script CLIs (e.g. `--cache-file`) is one-to-one.
    """
    interpreter = python or sys.executable
    argv = [interpreter, task.script]
    for key, value in task.args.items():
        argv.append(f"--{key}={value}")
    return argv


def run_profile(
    profile: Profile,
    *,
    repo_root: Path,
    dry_run: bool = False,
    send_digest: bool = True,
) -> ProfileResult:
    """Run every enabled task in `profile`, continuing on per-task failure.

    Returns a ProfileResult; the caller (CLI / supercronic) decides whether to surface
    failures via exit code.
    """
    started = time.monotonic()
    started_wall = time.time()
    result = ProfileResult(profile=profile.name, started_at=started_wall, finished_at=started_wall, dry_run=dry_run)

    # Only under the scheduler: the sync hard-resets the checkout, and a manual run of the
    # sync profile must not discard an operator's local edits.
    if profile.sync_before_run and not dry_run:
        if crontab.is_scheduler_run():
            sync_repo(repo_root)
        else:
            logger.info("skipping pre-run git sync: not running under the scheduler (CRONTAB_PATH unset)")

    for task in profile.enabled_tasks:
        result.tasks.append(_run_task(task, profile=profile, repo_root=repo_root, dry_run=dry_run))

    result.finished_at = result.started_at + (time.monotonic() - started)

    if send_digest and result.failures and not dry_run:
        _send_failure_digest(result)
    return result


def sync_repo(repo_root: Path) -> None:
    """Force the checkout to origin/main, then refresh the venv and live crontab from it.

    Best-effort: a failed sync is logged but never blocks the run — these are
    read-only checks, so running slightly older code is harmless, and we never
    want a transient git hiccup to silence an alert. See `automation.git_sync`
    and `automation.crontab.refresh_live_crontab`.
    """
    result = git_sync.sync_to_remote_main(repo_root)
    if not result.ok:
        logger.warning("pre-run git sync failed (running existing checkout): %s", result.output)
        return
    logger.info("pre-run git sync: %s", result.output or "already up to date")

    deps = git_sync.sync_dependencies(repo_root)
    if not deps.ok:
        logger.warning("pre-run uv sync failed (running existing venv): %s", deps.output)
    elif "Installed" in deps.output or "Uninstalled" in deps.output:
        # A no-op sync only prints "Resolved/Checked N packages"; log the real changes.
        logger.info("pre-run uv sync updated the venv: %s", deps.output)

    schedule_ready = crontab.refresh_live_crontab(repo_root / "automation" / "jobs.yaml") is not None
    if deps.ok and schedule_ready:
        git_sync.publish_synced_revision(repo_root)


def _run_task(task: Task, *, profile: Profile, repo_root: Path, dry_run: bool) -> TaskResult:
    argv = build_argv(task)
    env = {**os.environ, **profile.env}

    if dry_run:
        logger.info("[would run] %s (env: %s)", " ".join(argv), ", ".join(profile.env) or "-")
        return TaskResult(name=task.name, script=task.script, returncode=0, duration_s=0.0, skipped=True)

    logger.info("running task %s: %s", task.name, " ".join(argv))
    start = time.monotonic()
    try:
        completed = run_with_graceful_timeout(argv, timeout=task.timeout, cwd=repo_root, env=env)
    except subprocess.TimeoutExpired as exc:
        duration = time.monotonic() - start
        output = _decode_output(exc.stderr) + _decode_output(exc.stdout)
        logger.error(
            "task %s timed out after %ds and was stopped%s",
            task.name,
            task.timeout,
            f"\n{output.rstrip()}" if output.strip() else "",
        )
        tail = _error_tail(_decode_output(exc.stdout), _decode_output(exc.stderr))
        return TaskResult(
            name=task.name,
            script=task.script,
            returncode=-1,
            duration_s=duration,
            error=f"timed out after {task.timeout}s" + (f"\n{tail}" if tail else ""),
        )
    except OSError as exc:
        duration = time.monotonic() - start
        logger.exception("task %s failed to spawn", task.name)
        return TaskResult(
            name=task.name,
            script=task.script,
            returncode=-1,
            duration_s=duration,
            error=f"spawn failed: {exc}",
        )
    duration = time.monotonic() - start

    # `_Result`-style fakes in tests only carry `returncode`; getattr keeps them working.
    stdout = getattr(completed, "stdout", None)
    stderr = getattr(completed, "stderr", None)

    if completed.returncode != 0:
        # Re-emit the captured output to the daemon logs so journald keeps full parity with the
        # old inherited-stdio behavior; the Telegram digest only carries the short tail.
        combined = f"{stderr or ''}{stdout or ''}".rstrip()
        logger.warning(
            "task %s exited %d after %.1fs%s",
            task.name,
            completed.returncode,
            duration,
            f"\n{combined}" if combined else "",
        )
        return TaskResult(
            name=task.name,
            script=task.script,
            returncode=completed.returncode,
            duration_s=duration,
            error=_error_tail(stdout, stderr),
        )

    if stdout and stdout.strip():
        logger.debug("task %s output:\n%s", task.name, stdout.rstrip())

    # Surface non-fatal problems from a task that still exited 0 (see above).
    warnings = _warning_lines(stdout)
    if warnings:
        shown = warnings[:_MAX_SURFACED_WARNINGS]
        suppressed = len(warnings) - len(shown)
        note = f"\n… {suppressed} more suppressed" if suppressed > 0 else ""
        logger.info(
            "task %s exited 0 but logged %d warning(s):\n%s%s",
            task.name,
            len(warnings),
            "\n".join(shown),
            note,
        )

    logger.info("task %s ok in %.1fs", task.name, duration)
    return TaskResult(
        name=task.name,
        script=task.script,
        returncode=completed.returncode,
        duration_s=duration,
    )


def _decode_output(output: str | bytes | None) -> str:
    """Normalize partial output from ``TimeoutExpired`` (bytes even in text mode) to str."""
    if output is None:
        return ""
    if isinstance(output, bytes):
        return output.decode(errors="replace")
    return output


def _send_failure_digest(result: ProfileResult) -> None:
    message = result.telegram_summary()
    try:
        send_telegram_message(
            message,
            protocol=TELEGRAM_PROTOCOL,
            plain_text=False,
            source="automation_digest",
            origin_protocol=TELEGRAM_PROTOCOL,
            channel=TELEGRAM_PROTOCOL,
        )
    except TelegramError as exc:
        logger.error("failed to send automation digest for %s: %s", result.profile, exc)
