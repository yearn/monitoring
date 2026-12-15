"""Tests for automation/git_sync.py."""

import os
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from automation.git_sync import (
    GIT_FETCH_TIMEOUT_SECONDS,
    STALE_LOCK_SECONDS,
    SYNCED_REVISION_FILENAME,
    UV_SYNC_ARGV,
    publish_synced_revision,
    sync_dependencies,
    sync_to_remote_main,
)


class _Result:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = ""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class TestSyncToRemoteMain(unittest.TestCase):
    def test_requires_git_checkout(self):
        with TemporaryDirectory() as d:
            result = sync_to_remote_main(Path(d))

        self.assertFalse(result.ok)
        self.assertIn("not a git checkout", result.output)

    def test_fetches_then_hard_resets_origin_main(self):
        with TemporaryDirectory() as d:
            repo = Path(d)
            (repo / ".git").mkdir()

            with patch("automation.git_sync.run_with_graceful_timeout", side_effect=[_Result(), _Result()]) as mock_run:
                result = sync_to_remote_main(repo)

        self.assertTrue(result.ok)
        self.assertEqual(
            [call.args[0] for call in mock_run.call_args_list],
            [
                ["git", "-C", str(repo), "fetch", "--quiet", "origin", "main"],
                ["git", "-C", str(repo), "reset", "--hard", "--quiet", "origin/main"],
            ],
        )

    def test_fetch_failure_stops_before_reset(self):
        with TemporaryDirectory() as d:
            repo = Path(d)
            (repo / ".git").mkdir()

            with patch(
                "automation.git_sync.run_with_graceful_timeout", return_value=_Result(1, stderr="network down")
            ) as mock_run:
                result = sync_to_remote_main(repo)

        self.assertFalse(result.ok)
        self.assertEqual(mock_run.call_count, 1)
        self.assertIn("network down", result.output)

    def test_reset_failure_is_reported(self):
        with TemporaryDirectory() as d:
            repo = Path(d)
            (repo / ".git").mkdir()

            with patch(
                "automation.git_sync.run_with_graceful_timeout",
                side_effect=[_Result(), _Result(128, stderr="cannot lock ref")],
            ):
                result = sync_to_remote_main(repo)

        self.assertFalse(result.ok)
        self.assertIn("cannot lock ref", result.output)

    def test_hung_fetch_times_out(self):
        import subprocess

        with TemporaryDirectory() as d:
            repo = Path(d)
            (repo / ".git").mkdir()
            hung = subprocess.TimeoutExpired(["git", "fetch"], GIT_FETCH_TIMEOUT_SECONDS)

            with patch("automation.git_sync.run_with_graceful_timeout", side_effect=hung) as mock_run:
                result = sync_to_remote_main(repo)

        self.assertFalse(result.ok)
        self.assertIn("timed out", result.output)
        self.assertEqual(mock_run.call_args.kwargs["timeout"], GIT_FETCH_TIMEOUT_SECONDS)


class TestPublishSyncedRevision(unittest.TestCase):
    def test_only_new_successful_revisions_replace_marker(self) -> None:
        with TemporaryDirectory() as d:
            cache = Path(d)
            marker = cache / SYNCED_REVISION_FILENAME
            initial = "a" * 40 + "\n"
            updated = "b" * 40 + "\n"
            with (
                patch.dict(os.environ, {"CACHE_DIR": str(cache)}),
                patch(
                    "automation.git_sync.run_with_graceful_timeout",
                    side_effect=[
                        _Result(stdout=initial),
                        _Result(stdout=initial),
                        _Result(128, stderr="HEAD not found"),
                        _Result(stdout=updated),
                    ],
                ),
            ):
                publish_synced_revision(cache)
                self.assertEqual(marker.read_text(), initial)
                inode = marker.stat().st_ino

                publish_synced_revision(cache)
                self.assertEqual(marker.stat().st_ino, inode)

                publish_synced_revision(cache)
                self.assertEqual(marker.stat().st_ino, inode)

                publish_synced_revision(cache)
                self.assertEqual(marker.read_text(), updated)
                self.assertNotEqual(marker.stat().st_ino, inode)


class TestGracefulTimeout(unittest.TestCase):
    def test_timeout_sends_sigterm_before_kill(self):
        import subprocess
        import sys

        from automation.process import run_with_graceful_timeout

        with TemporaryDirectory() as d:
            marker = Path(d) / "terminated"
            script = (
                "import pathlib, signal, sys, time\n"
                f"signal.signal(signal.SIGTERM, lambda *_: (pathlib.Path({str(marker)!r}).touch(), sys.exit(0)))\n"
                "print('ready', flush=True)\n"
                "time.sleep(30)\n"
            )
            with self.assertRaises(subprocess.TimeoutExpired):
                run_with_graceful_timeout([sys.executable, "-c", script], timeout=3)

            self.assertTrue(marker.exists())

    def test_timeout_stops_descendants_with_inherited_or_redirected_pipes(self) -> None:
        """Stop SIGTERM-resistant descendants even after the parent's pipes close."""
        import signal
        import subprocess

        from automation.process import run_with_graceful_timeout

        for redirection in ("", " >/dev/null 2>&1"):
            with self.subTest(redirection=redirection), TemporaryDirectory() as d:
                pid_file = Path(d) / "child.pid"
                # EOF can arrive as soon as the parent exits when the child has
                # redirected its output, even though that child is still alive.
                script = f"sh -c 'trap \"\" TERM; echo $$ > {pid_file}; exec sleep 30'{redirection} & wait"
                start = time.monotonic()
                try:
                    with (
                        patch("automation.process.TERMINATE_GRACE_SECONDS", 0.5),
                        self.assertRaises(subprocess.TimeoutExpired),
                    ):
                        run_with_graceful_timeout(["sh", "-c", script], timeout=0.5)

                    self.assertLess(time.monotonic() - start, 5)
                    child_pid = int(pid_file.read_text())
                    for _ in range(50):
                        try:
                            os.kill(child_pid, 0)
                        except ProcessLookupError:
                            break
                        time.sleep(0.05)
                    else:
                        self.fail("descendant survived the timeout")
                finally:
                    if pid_file.exists():
                        try:
                            os.kill(int(pid_file.read_text()), signal.SIGKILL)
                        except ProcessLookupError:
                            pass

    def test_timeout_carries_the_captured_output(self):
        import subprocess
        import sys

        from automation.process import run_with_graceful_timeout

        script = "import sys, time\nprint('partial', flush=True)\nprint('stuck', file=sys.stderr, flush=True)\ntime.sleep(30)"
        with self.assertRaises(subprocess.TimeoutExpired) as raised:
            run_with_graceful_timeout([sys.executable, "-c", script], timeout=2)

        self.assertIn("partial", str(raised.exception.stdout))
        self.assertIn("stuck", str(raised.exception.stderr))

    def test_stale_lock_is_removed_and_fresh_lock_kept(self):
        with TemporaryDirectory() as d:
            repo = Path(d)
            ref_dir = repo / ".git" / "refs" / "remotes" / "origin"
            ref_dir.mkdir(parents=True)
            stale = repo / ".git" / "index.lock"
            stale_ref = ref_dir / "main.lock"
            fresh = repo / ".git" / "HEAD.lock"
            for lock in (stale, stale_ref, fresh):
                lock.touch()
            old = time.time() - STALE_LOCK_SECONDS - 60
            os.utime(stale, (old, old))
            os.utime(stale_ref, (old, old))

            with patch("automation.git_sync.run_with_graceful_timeout", side_effect=[_Result(), _Result()]):
                result = sync_to_remote_main(repo)

            self.assertTrue(result.ok)
            self.assertFalse(stale.exists())
            self.assertFalse(stale_ref.exists())
            self.assertTrue(fresh.exists())


class TestSyncDependencies(unittest.TestCase):
    def test_runs_frozen_uv_sync_in_repo(self):
        with (
            patch.dict(os.environ, {"CACHE_DIR": "/srv/cache", "VIRTUAL_ENV": "/elsewhere"}, clear=True),
            patch(
                "automation.git_sync.run_with_graceful_timeout", return_value=_Result(stderr="Checked 64 packages")
            ) as mock_run,
        ):
            result = sync_dependencies(Path("/srv/repo"))

        self.assertTrue(result.ok)
        self.assertEqual(result.output, "Checked 64 packages")
        self.assertEqual(mock_run.call_args.args[0], UV_SYNC_ARGV)
        self.assertIn("--frozen", UV_SYNC_ARGV)
        self.assertEqual(mock_run.call_args.kwargs["cwd"], Path("/srv/repo"))
        env = mock_run.call_args.kwargs["env"]
        self.assertEqual(env["UV_CACHE_DIR"], "/srv/cache/uv/cache")
        self.assertEqual(env["UV_PYTHON_INSTALL_DIR"], "/srv/cache/uv/python")
        self.assertNotIn("VIRTUAL_ENV", env)

    def test_respects_operator_uv_cache_dir(self):
        with (
            patch.dict(os.environ, {"CACHE_DIR": "/srv/cache", "UV_CACHE_DIR": "/custom"}, clear=True),
            patch("automation.git_sync.run_with_graceful_timeout", return_value=_Result()) as mock_run,
        ):
            sync_dependencies(Path("/srv/repo"))

        self.assertEqual(mock_run.call_args.kwargs["env"]["UV_CACHE_DIR"], "/custom")

    def test_failure_is_reported(self):
        with patch(
            "automation.git_sync.run_with_graceful_timeout", return_value=_Result(2, stderr="lockfile out of date")
        ):
            result = sync_dependencies(Path("/srv/repo"))

        self.assertFalse(result.ok)
        self.assertIn("lockfile out of date", result.output)

    def test_hung_uv_sync_times_out(self):
        import subprocess

        with patch(
            "automation.git_sync.run_with_graceful_timeout", side_effect=subprocess.TimeoutExpired(UV_SYNC_ARGV, 600)
        ):
            result = sync_dependencies(Path("/srv/repo"))

        self.assertFalse(result.ok)
        self.assertIn("timed out", result.output)

    def test_missing_uv_is_reported(self):
        with patch("automation.git_sync.run_with_graceful_timeout", side_effect=FileNotFoundError("uv")):
            result = sync_dependencies(Path("/srv/repo"))

        self.assertFalse(result.ok)
        self.assertIn("failed to spawn", result.output)


if __name__ == "__main__":
    unittest.main()
