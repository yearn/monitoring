"""Tests for automation/runner.py."""

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from automation.config import Profile, Task
from automation.crontab import CRONTAB_PATH_ENV
from automation.git_sync import SyncResult
from automation.runner import ProfileResult, TaskResult, build_argv, run_profile, sync_repo


def _profile(tasks: list[Task], env: dict[str, str] | None = None, sync_before_run: bool = False) -> Profile:
    return Profile(
        name="hourly",
        cron="26 * * * *",
        tasks=tasks,
        env=env or {},
        sync_before_run=sync_before_run,
    )


class TestBuildArgv(unittest.TestCase):
    def test_no_args(self):
        task = Task(name="aave", script="aave/main.py")
        self.assertEqual(build_argv(task), [sys.executable, "aave/main.py"])

    def test_args_preserve_order_and_kebab(self):
        task = Task(name="x", script="x.py", args={"cache-file": "/srv/cache/x.json", "verbose": "true"})
        argv = build_argv(task)
        self.assertEqual(
            argv,
            [sys.executable, "x.py", "--cache-file=/srv/cache/x.json", "--verbose=true"],
        )

    def test_explicit_python(self):
        task = Task(name="x", script="x.py")
        argv = build_argv(task, python="/opt/py")
        self.assertEqual(argv, ["/opt/py", "x.py"])


class TestRunProfileDryRun(unittest.TestCase):
    def test_dry_run_does_not_invoke_subprocess(self):
        profile = _profile([Task(name="x", script="x.py"), Task(name="y", script="y.py")])
        with patch("automation.runner.run_with_graceful_timeout") as mock_run:
            result = run_profile(profile, repo_root=Path("/tmp"), dry_run=True)
        mock_run.assert_not_called()
        self.assertEqual(len(result.tasks), 2)
        self.assertTrue(all(t.skipped for t in result.tasks))
        self.assertTrue(result.ok)


class TestRunProfileSuccess(unittest.TestCase):
    def test_passes_env_and_cwd(self):
        profile = _profile(
            [Task(name="x", script="x.py")],
            env={"CACHE_FILENAME": "/srv/cache/foo.txt"},
        )

        class _Result:
            returncode = 0

        with patch("automation.runner.run_with_graceful_timeout", return_value=_Result()) as mock_run:
            run_profile(profile, repo_root=Path("/srv/repo"), dry_run=False, send_digest=False)

        mock_run.assert_called_once()
        args, kwargs = mock_run.call_args
        self.assertEqual(args[0], [sys.executable, "x.py"])
        self.assertEqual(kwargs["cwd"], Path("/srv/repo"))
        self.assertEqual(kwargs["env"]["CACHE_FILENAME"], "/srv/cache/foo.txt")

    def test_sync_before_run_forces_remote_main_sync(self):
        profile = _profile([Task(name="x", script="x.py")], sync_before_run=True)

        class _Result:
            returncode = 0

        with (
            patch.dict(os.environ, {CRONTAB_PATH_ENV: "/tmp/crontab"}),
            patch("automation.runner.git_sync.sync_to_remote_main") as mock_sync,
            patch("automation.runner.git_sync.sync_dependencies", return_value=SyncResult(ok=True, output="")),
            patch("automation.runner.crontab.refresh_live_crontab"),
            patch("automation.runner.run_with_graceful_timeout", return_value=_Result()),
        ):
            run_profile(profile, repo_root=Path("/srv/repo"), dry_run=False, send_digest=False)

        mock_sync.assert_called_once_with(Path("/srv/repo"))

    def test_manual_run_skips_sync(self):
        profile = _profile([Task(name="x", script="x.py")], sync_before_run=True)

        class _Result:
            returncode = 0

        with (
            patch.dict(os.environ, {}),
            patch("automation.runner.git_sync.sync_to_remote_main") as mock_sync,
            patch("automation.runner.run_with_graceful_timeout", return_value=_Result()),
        ):
            os.environ.pop(CRONTAB_PATH_ENV, None)
            run_profile(profile, repo_root=Path("/srv/repo"), dry_run=False, send_digest=False)

        mock_sync.assert_not_called()

    def test_successful_sync_refreshes_live_crontab(self):
        profile = _profile([Task(name="x", script="x.py")], sync_before_run=True)

        class _Result:
            returncode = 0

        with (
            patch.dict(os.environ, {CRONTAB_PATH_ENV: "/tmp/crontab"}),
            patch("automation.runner.git_sync.sync_to_remote_main", return_value=SyncResult(ok=True, output="")),
            patch("automation.runner.git_sync.sync_dependencies", return_value=SyncResult(ok=True, output="")),
            patch("automation.runner.crontab.refresh_live_crontab") as mock_refresh,
            patch("automation.runner.git_sync.publish_synced_revision"),
            patch("automation.runner.run_with_graceful_timeout", return_value=_Result()),
        ):
            run_profile(profile, repo_root=Path("/srv/repo"), dry_run=False, send_digest=False)

        mock_refresh.assert_called_once_with(Path("/srv/repo/automation/jobs.yaml"))

    def test_successful_sync_publishes_revision_with_valid_schedule(self) -> None:
        for schedule_state in (True, False, None):
            with (
                self.subTest(schedule_state=schedule_state),
                patch("automation.runner.git_sync.sync_to_remote_main", return_value=SyncResult(ok=True, output="")),
                patch("automation.runner.git_sync.sync_dependencies", return_value=SyncResult(ok=True, output="")),
                patch("automation.runner.crontab.refresh_live_crontab", return_value=schedule_state),
                patch("automation.runner.git_sync.publish_synced_revision") as publish,
            ):
                sync_repo(Path("/srv/repo"))

                if schedule_state is None:
                    publish.assert_not_called()
                else:
                    publish.assert_called_once_with(Path("/srv/repo"))

    def test_failed_sync_leaves_crontab_alone(self):
        profile = _profile([Task(name="x", script="x.py")], sync_before_run=True)

        class _Result:
            returncode = 0

        with (
            patch.dict(os.environ, {CRONTAB_PATH_ENV: "/tmp/crontab"}),
            patch("automation.runner.git_sync.sync_to_remote_main", return_value=SyncResult(ok=False, output="boom")),
            patch("automation.runner.crontab.refresh_live_crontab") as mock_refresh,
            patch("automation.runner.run_with_graceful_timeout", return_value=_Result()),
        ):
            run_profile(profile, repo_root=Path("/srv/repo"), dry_run=False, send_digest=False)

        mock_refresh.assert_not_called()

    def test_successful_sync_refreshes_venv(self):
        profile = _profile([Task(name="x", script="x.py")], sync_before_run=True)

        class _Result:
            returncode = 0

        with (
            patch.dict(os.environ, {CRONTAB_PATH_ENV: "/tmp/crontab"}),
            patch("automation.runner.git_sync.sync_to_remote_main", return_value=SyncResult(ok=True, output="")),
            patch(
                "automation.runner.git_sync.sync_dependencies", return_value=SyncResult(ok=True, output="")
            ) as mock_deps,
            patch("automation.runner.crontab.refresh_live_crontab"),
            patch("automation.runner.git_sync.publish_synced_revision"),
            patch("automation.runner.run_with_graceful_timeout", return_value=_Result()),
        ):
            run_profile(profile, repo_root=Path("/srv/repo"), dry_run=False, send_digest=False)

        mock_deps.assert_called_once_with(Path("/srv/repo"))

    def test_failed_git_sync_skips_venv_refresh(self):
        profile = _profile([Task(name="x", script="x.py")], sync_before_run=True)

        class _Result:
            returncode = 0

        with (
            patch.dict(os.environ, {CRONTAB_PATH_ENV: "/tmp/crontab"}),
            patch("automation.runner.git_sync.sync_to_remote_main", return_value=SyncResult(ok=False, output="boom")),
            patch("automation.runner.git_sync.sync_dependencies") as mock_deps,
            patch("automation.runner.run_with_graceful_timeout", return_value=_Result()),
        ):
            run_profile(profile, repo_root=Path("/srv/repo"), dry_run=False, send_digest=False)

        mock_deps.assert_not_called()

    def test_failed_venv_refresh_still_runs_tasks_and_refreshes_crontab(self):
        profile = _profile([Task(name="x", script="x.py")], sync_before_run=True)

        class _Result:
            returncode = 0

        with (
            patch.dict(os.environ, {CRONTAB_PATH_ENV: "/tmp/crontab"}),
            patch("automation.runner.git_sync.sync_to_remote_main", return_value=SyncResult(ok=True, output="")),
            patch(
                "automation.runner.git_sync.sync_dependencies",
                return_value=SyncResult(ok=False, output="no interpreter found"),
            ),
            patch("automation.runner.crontab.refresh_live_crontab") as mock_refresh,
            patch("automation.runner.run_with_graceful_timeout", return_value=_Result()) as mock_run,
            patch("automation.runner.git_sync.publish_synced_revision") as publish,
            self.assertLogs("automation.runner", level="WARNING") as logs,
        ):
            run_profile(profile, repo_root=Path("/srv/repo"), dry_run=False, send_digest=False)

        mock_refresh.assert_called_once()
        mock_run.assert_called_once()
        publish.assert_not_called()
        self.assertIn("pre-run uv sync failed", "\n".join(logs.output))


class TestRunProfileContinuesOnFailure(unittest.TestCase):
    def test_continues_after_non_zero_exit(self):
        profile = _profile([Task(name="a", script="a.py"), Task(name="b", script="b.py")])

        class _Ok:
            returncode = 0

        class _Bad:
            returncode = 2

        with patch("automation.runner.run_with_graceful_timeout", side_effect=[_Bad(), _Ok()]) as mock_run:
            with patch("automation.runner._send_failure_digest") as mock_digest:
                result = run_profile(profile, repo_root=Path("/"), dry_run=False)

        self.assertEqual(mock_run.call_count, 2)
        self.assertFalse(result.ok)
        self.assertEqual([f.name for f in result.failures], ["a"])
        mock_digest.assert_called_once()

    def test_spawn_failure_recorded(self):
        profile = _profile([Task(name="x", script="x.py")])
        with patch("automation.runner.run_with_graceful_timeout", side_effect=OSError("no such file")):
            with patch("automation.runner._send_failure_digest"):
                result = run_profile(profile, repo_root=Path("/"), dry_run=False)
        self.assertFalse(result.ok)
        self.assertIn("spawn failed", result.failures[0].error or "")

    def test_timed_out_task_is_recorded_and_next_task_runs(self):
        import subprocess

        profile = _profile([Task(name="hang", script="h.py", timeout=5), Task(name="b", script="b.py")])

        class _Ok:
            returncode = 0

        timeout = subprocess.TimeoutExpired(["python", "h.py"], 5, output=b"partial", stderr=b"stuck on rpc")
        with patch("automation.runner.run_with_graceful_timeout", side_effect=[timeout, _Ok()]) as mock_run:
            with patch("automation.runner._send_failure_digest") as mock_digest:
                result = run_profile(profile, repo_root=Path("/"), dry_run=False)

        self.assertEqual(mock_run.call_args_list[0].kwargs["timeout"], 5)
        self.assertEqual([f.name for f in result.failures], ["hang"])
        self.assertIn("timed out after 5s", result.failures[0].error or "")
        self.assertIn("stuck on rpc", result.failures[0].error or "")
        mock_digest.assert_called_once()

    def test_error_tail_is_redacted(self):
        profile = _profile([Task(name="x", script="x.py")])
        url = "https://eth-mainnet.g.alchemy.com/v2/leakedkey1234567890"

        class _Bad:
            returncode = 1
            stdout = ""
            stderr = f"requests.exceptions.HTTPError: 429 for url: {url}"

        with (
            patch.dict(os.environ, {"PROVIDER_URL_MAINNET": url}),
            patch("automation.runner.run_with_graceful_timeout", return_value=_Bad()),
            patch("automation.runner._send_failure_digest"),
        ):
            result = run_profile(profile, repo_root=Path("/"), dry_run=False)

        self.assertNotIn("leakedkey1234567890", result.failures[0].error or "")


class TestTelegramSummary(unittest.TestCase):
    def test_lists_failures(self):
        result = ProfileResult(
            profile="hourly",
            started_at=0.0,
            finished_at=12.5,
            tasks=[
                TaskResult(name="ok", script="ok.py", returncode=0, duration_s=1.0),
                TaskResult(name="bad", script="bad.py", returncode=3, duration_s=2.0),
            ],
        )
        body = result.telegram_summary()
        self.assertIn("automation: hourly", body)
        self.assertIn("12.5s", body)
        self.assertIn("bad", body)
        self.assertIn("exit 3", body)

    def test_error_tail_rendered_in_fenced_block(self):
        result = ProfileResult(
            profile="hourly",
            started_at=0.0,
            finished_at=3.0,
            tasks=[
                TaskResult(
                    name="yearn-check-stuck-triggers",
                    script="yearn/check_stuck_triggers.py",
                    returncode=1,
                    duration_s=2.0,
                    error="RuntimeError: RPC timeout on mainnet",
                ),
            ],
        )
        body = result.telegram_summary()
        # The actionable tail is carried, not just the exit code.
        self.assertIn("RuntimeError: RPC timeout on mainnet", body)
        # It lives inside a code fence so Markdown metacharacters can't break parsing.
        self.assertIn("```", body)

    def test_summary_is_markdown_parse_safe(self):
        """A traceback full of Markdown metacharacters must not produce unbalanced entities.

        The tail goes inside a ``` fence (literal content), so the only fence-relevant
        character is the backtick — which must be neutralized, leaving exactly the two
        fence markers we emit.
        """
        nasty = "File `check_stuck_triggers.py`, line 42: a*b _c_ [d]"
        result = ProfileResult(
            profile="hourly",
            started_at=0.0,
            finished_at=1.0,
            tasks=[
                TaskResult(name="bad", script="bad.py", returncode=1, duration_s=1.0, error=nasty),
            ],
        )
        body = result.telegram_summary()
        # Backticks in the tail are neutralized; only our two fence markers remain.
        self.assertEqual(body.count("```"), 2)
        # Bold/italic markers from the captured text survive verbatim inside the fence.
        self.assertIn("a*b _c_ [d]", body)


if __name__ == "__main__":
    unittest.main()


class TestSuccessfulTaskWarnings(unittest.TestCase):
    """A task can exit 0 while logging a problem it handled internally.

    Those lines used to land only in the DEBUG dump, so at the service's default
    LOG_LEVEL=INFO a broken integration could run unnoticed. They are now
    re-emitted at INFO.
    """

    @staticmethod
    def _result(stdout: str):
        class _Result:
            returncode = 0
            stderr = ""
            stdout: str

        _Result.stdout = stdout
        return _Result()

    def _run(self, stdout: str) -> list[str]:
        profile = _profile([Task(name="timelock-alerts", script="t.py")])
        with (
            patch("automation.runner.run_with_graceful_timeout", return_value=self._result(stdout)),
            self.assertLogs("automation.runner", level="INFO") as logs,
        ):
            run_profile(profile, repo_root=Path("/srv/repo"), dry_run=False, send_digest=False)
        return logs.output

    def test_warning_from_passing_task_is_surfaced(self):
        output = "\n".join(
            [
                "[2026-09-10 16:09:00] INFO utils.llm: generated summary",
                "[2026-09-10 16:09:01] WARNING utils.wavey_gist: Failed to upload to Wavey Gist: 400 Client Error",
            ]
        )
        logs = "\n".join(self._run(output))
        self.assertIn("exited 0 but logged 1 warning(s)", logs)
        self.assertIn("Failed to upload to Wavey Gist", logs)

    def test_clean_task_logs_no_warning_block(self):
        logs = "\n".join(self._run("[2026-09-10 16:09:00] INFO utils.llm: all good"))
        self.assertNotIn("exited 0 but logged", logs)
        self.assertIn("task timelock-alerts ok", logs)

    def test_surfaced_warnings_are_capped(self):
        logs = "\n".join(self._run("\n".join(f"WARNING line {i}" for i in range(25))))
        self.assertIn("exited 0 but logged 25 warning(s)", logs)
        self.assertIn("15 more suppressed", logs)
