"""Tests for the CLI-backed LLM providers, the fallback chain, and CLI-first factory wiring."""

import json
import os
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from utils.llm.base import LLMError, LLMProvider, LLMUnavailableError, LLMUsage
from utils.llm.cli_provider import (
    CODEX_UNKNOWN_REROUTE,
    ClaudeCLIProvider,
    CodexCLIProvider,
    _cli_environment,
    _codex_error_stderr,
    _codex_model,
    _run_cli,
)
from utils.llm.factory import get_llm_provider, reset_provider
from utils.llm.fallback import FallbackProvider

SCHEMA: dict[str, Any] = {"type": "object", "properties": {"summary": {"type": "string"}}}


def _completed(args: list[str], stdout: str = "", stderr: str = "", returncode: int = 0) -> MagicMock:
    proc = MagicMock(spec=subprocess.CompletedProcess)
    proc.args, proc.stdout, proc.stderr, proc.returncode = args, stdout, stderr, returncode
    return proc


def _events(*items: dict[str, Any]) -> str:
    return "\n".join(json.dumps(item) for item in items)


CODEX_SUCCESS = _events({"type": "thread.started"}, {"type": "turn.completed"})
CODEX_STARTUP_LOG = (
    '2026-11-18T15:14:18Z INFO codex_otel.trace_safe: event.name="codex.conversation_starts" '
    "provider_name=openai model=requested-alias slug=gpt-6.2-sol"
)


def _claude_result(model: str | None = None, **fields: Any) -> str:
    return _events(
        {"type": "system", "subtype": "init", "model": model}, {"type": "result", "is_error": False, **fields}
    )


def _arg_after(args: list[str], flag: str) -> str:
    return args[args.index(flag) + 1]


def _pid_alive(pid: int) -> bool:
    """True if ``pid`` is running (not exited, not a zombie awaiting reaping)."""
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except FileNotFoundError, ProcessLookupError:
        return False
    return state != "Z"


class TestRunCLI(unittest.TestCase):
    """Process handling in ``_run_cli``, exercised with real shell scripts."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.pid_file = self.dir / "child.pid"

    def _script(self, body: str) -> str:
        path = self.dir / "fake-cli"
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return str(path)

    def _assert_child_killed(self) -> None:
        pid = int(self.pid_file.read_text())
        deadline = time.monotonic() + 5
        while _pid_alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(_pid_alive(pid), "agent-spawned child outlived the CLI call")

    def test_success_returns_output_and_reads_stdin(self) -> None:
        binary = self._script('cat; echo "warn" >&2')
        proc = _run_cli("fake", [binary], "the prompt", self.dir, timeout=10)
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, "the prompt", "warn\n"))

    def test_nonzero_exit_is_unavailable(self) -> None:
        binary = self._script('echo "ERROR: 401 Unauthorized" >&2; exit 1')
        with self.assertRaises(LLMUnavailableError) as ctx:
            _run_cli("fake", [binary], "", self.dir, timeout=10)
        self.assertIn("exited with code 1: ERROR: 401 Unauthorized", str(ctx.exception))

    def test_nonzero_exit_does_not_quote_event_stream(self) -> None:
        binary = self._script('echo \'{"type": "item.completed", "text": "prompt-derived"}\'; exit 1')
        with self.assertRaises(LLMUnavailableError) as ctx:
            _run_cli("fake", [binary], "", self.dir, timeout=10)
        self.assertNotIn("prompt-derived", str(ctx.exception))
        self.assertIn("no stderr", str(ctx.exception))

    def test_nonzero_exit_applies_error_stderr_filter(self) -> None:
        binary = self._script(f"echo 'ERROR: failed to authenticate' >&2\necho '{CODEX_STARTUP_LOG}' >&2\nexit 1")
        with self.assertRaises(LLMUnavailableError) as ctx:
            _run_cli("codex", [binary], "", self.dir, timeout=10, error_stderr=_codex_error_stderr)
        self.assertIn("ERROR: failed to authenticate", str(ctx.exception))
        self.assertNotIn("codex_otel", str(ctx.exception))

    def test_nonzero_exit_without_filter_quotes_all_stderr(self) -> None:
        binary = self._script(f"echo '{CODEX_STARTUP_LOG}' >&2\nexit 1")
        with self.assertRaises(LLMUnavailableError) as ctx:
            _run_cli("codex", [binary], "", self.dir, timeout=10)
        self.assertIn("codex_otel", str(ctx.exception))

    def test_missing_binary_is_unavailable(self) -> None:
        with self.assertRaises(LLMUnavailableError):
            _run_cli("fake", [str(self.dir / "missing")], "", self.dir, timeout=10)

    def test_timeout_kills_whole_process_group(self) -> None:
        binary = self._script(f"sleep 60 & echo $! > {self.pid_file}; sleep 60")
        start = time.monotonic()
        with self.assertRaises(LLMUnavailableError) as ctx:
            _run_cli("fake", [binary], "", self.dir, timeout=1)
        self.assertIn("timed out after 1s", str(ctx.exception))
        self.assertLess(time.monotonic() - start, 10)
        self._assert_child_killed()

    def test_timeout_kills_child_that_left_the_process_group(self) -> None:
        # Job control moves the background command into its own process group
        # while it stays in the session. killpg of the leader does not reach it.
        ready = self.dir / "ready"
        binary = self._script(
            "python3 -c 'import os,time; os.setpgid(0, 0); "
            f'open("{ready}", "w").close(); time.sleep(60)\' & echo $! > {self.pid_file}; '
            f"while [ ! -f {ready} ]; do sleep 0.01; done; sleep 60"
        )
        start = time.monotonic()
        with self.assertRaises(LLMUnavailableError) as ctx:
            _run_cli("fake", [binary], "", self.dir, timeout=10)
        self.assertIn("timed out after 10s", str(ctx.exception))
        self.assertLess(time.monotonic() - start, 20)
        self._assert_child_killed()

    def test_background_child_holding_stdout_does_not_block_or_survive(self) -> None:
        # The CLI exits right away but leaves a child that inherited stdout.
        binary = self._script(f"sleep 60 & echo $! > {self.pid_file}; echo done")
        start = time.monotonic()
        proc = _run_cli("fake", [binary], "", self.dir, timeout=30)
        self.assertLess(time.monotonic() - start, 10)
        self.assertEqual(proc.stdout, "done\n")
        self._assert_child_killed()

    def test_child_environment_does_not_inherit_monitoring_secrets(self) -> None:
        binary = self._script("env")
        with patch.dict(os.environ, {"RPC_URL": "sensitive-rpc", "ETHERSCAN_TOKEN": "sensitive-key"}):
            proc = _run_cli("fake", [binary], "", self.dir, timeout=10, env={"PATH": os.environ["PATH"]})
        self.assertNotIn("sensitive-rpc", proc.stdout)
        self.assertNotIn("sensitive-key", proc.stdout)

    def test_cli_environment_allowlists_only_cli_auth(self) -> None:
        with patch.dict(
            os.environ,
            {
                "CODEX_HOME": "/tmp/codex",
                "OPENAI_API_KEY": "auth",
                "PROVIDER_URL_MAINNET": "rpc",
                "ETHERSCAN_TOKEN": "explorer",
                "TELEGRAM_BOT_TOKEN": "telegram",
                "TENDERLY_API_KEY": "tenderly",
            },
            clear=True,
        ):
            self.assertEqual(
                _cli_environment("codex"),
                {"CODEX_HOME": "/tmp/codex", "OPENAI_API_KEY": "auth"},
            )


def _codex_fake(
    last_message: str, seen: list[list[str]] | None = None, *, stdout: str = CODEX_SUCCESS, stderr: str = ""
) -> Any:
    """Fake ``_run_cli`` for codex: writes ``last_message`` for ``exec``."""

    def fake_run(
        label: str, args: list[str], prompt: str, cwd: Path, timeout: int, env: Any = None, error_stderr: Any = None
    ) -> MagicMock:
        if seen is not None:
            seen.append(args)
        if "--output-schema" in args and seen is not None:
            seen.append(["schema", Path(_arg_after(args, "--output-schema")).read_text()])
        Path(_arg_after(args, "--output-last-message")).write_text(last_message)
        return _completed(args, stdout=stdout, stderr=stderr)

    return fake_run


class TestCodexCLIProvider(unittest.TestCase):
    """Tests for CodexCLIProvider."""

    @patch("utils.llm.cli_provider._run_cli")
    def test_complete_reads_last_message_with_tool_free_sandbox(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = _codex_fake("  Pauses the vault. LOW.\n")
        provider = CodexCLIProvider(binary="/bin/codex", model="gpt-x", timeout=7)

        result = provider.complete("Explain this tx", system_prompt="Be terse.")

        self.assertEqual(result, "Pauses the vault. LOW.")
        _, args, stdin, cwd, timeout, env, _ = mock_run.call_args.args
        self.assertEqual(args[:4], ["/bin/codex", "exec", "--sandbox", "read-only"])
        self.assertNotIn("--yolo", args)
        self.assertIn("--ignore-user-config", args)
        self.assertIn("--ignore-rules", args)
        self.assertIn("--json", args)
        self.assertIn("shell_tool", args)
        self.assertEqual(_arg_after(args, "--model"), "gpt-x")
        self.assertEqual(args[-1], "-")
        self.assertNotIn("--output-schema", args)
        self.assertIn("You have no tools", stdin)
        self.assertIn("Be terse.\n</system_instructions>", stdin)
        self.assertTrue(stdin.endswith("Explain this tx"))
        self.assertEqual(timeout, 7)
        self.assertNotIn("TELEGRAM_BOT_TOKEN", env)
        # Runs outside the repo so the agent doesn't pick up project instructions.
        self.assertEqual(str(cwd), _arg_after(args, "--cd"))

    @patch("utils.llm.cli_provider._run_cli")
    def test_user_config_and_agent_features_are_disabled(self, mock_run: MagicMock) -> None:
        seen: list[list[str]] = []
        mock_run.side_effect = _codex_fake("ok", seen)
        provider = CodexCLIProvider(binary="codex")

        provider.complete("p")
        provider.complete("p")

        exec_calls = [a for a in seen if a[1] == "exec"]
        for args in exec_calls:
            configs = [args[i + 1] for i, a in enumerate(args) if a == "--config"]
            self.assertEqual(
                configs, ['approval_policy="never"', 'web_search="disabled"', 'cli_auth_credentials_store="auto"']
            )
            self.assertFalse(any("mcp" in a for a in args))
            disabled = [args[i + 1] for i, a in enumerate(args) if a == "--disable"]
            self.assertEqual(
                disabled,
                [
                    "shell_tool",
                    "multi_agent",
                    "hooks",
                    "browser_use",
                    "computer_use",
                    "image_generation",
                    "view_image",
                    "apps",
                    "plugins",
                ],
            )
            self.assertIn("--ignore-user-config", args)

    @patch("utils.llm.cli_provider._run_cli")
    def test_complete_structured_passes_schema_file(self, mock_run: MagicMock) -> None:
        seen: list[list[str]] = []
        mock_run.side_effect = _codex_fake('{"summary": "ok"}', seen=seen, stderr=CODEX_STARTUP_LOG)
        provider = CodexCLIProvider(binary="codex")

        self.assertTrue(provider.supports_structured_output)
        self.assertEqual(provider.complete_structured("p", SCHEMA), {"summary": "ok"})
        self.assertEqual(provider.model_name, "codex-cli:gpt-6.2-sol")
        self.assertIn(["schema", json.dumps(SCHEMA)], seen)
        self.assertNotIn("--model", mock_run.call_args.args[1])
        self.assertIn("codex_otel.trace_safe=info", mock_run.call_args.args[5]["RUST_LOG"])
        self.assertIs(mock_run.call_args.args[6], _codex_error_stderr)

    @patch("utils.llm.cli_provider._run_cli")
    def test_model_label_uses_reroute_destination(self, mock_run: MagicMock) -> None:
        stdout = _events(
            {"type": "thread.started"},
            {
                "type": "item.completed",
                "item": {
                    "type": "error",
                    "message": "model rerouted: gpt-6.2-sol -> gpt-6.1-sol (HighRiskCyberActivity)",
                },
            },
            {"type": "turn.completed"},
        )
        mock_run.side_effect = _codex_fake("ok", stdout=stdout, stderr=CODEX_STARTUP_LOG)
        provider = CodexCLIProvider(binary="codex")

        provider.complete("p")

        self.assertEqual(provider.model_name, "codex-cli:gpt-6.1-sol")

    @patch("utils.llm.cli_provider._run_cli")
    def test_model_label_falls_back_when_current_call_has_no_model_diagnostic(self, mock_run: MagicMock) -> None:
        for configured, fallback in (("gpt-x", "codex-cli:gpt-x"), ("", "codex-cli")):
            with self.subTest(configured=configured):
                provider = CodexCLIProvider(binary="codex", model=configured)
                mock_run.side_effect = _codex_fake("ok", stderr=CODEX_STARTUP_LOG)
                provider.complete("previous")
                self.assertEqual(provider.model_name, "codex-cli:gpt-6.2-sol")

                mock_run.side_effect = _codex_fake("ok", stderr="unrelated diagnostic slug=ignored")
                with self.assertLogs("utils.llm.cli_provider", level="WARNING") as logs:
                    provider.complete("current")
                    provider.complete("again")
                self.assertEqual(provider.model_name, fallback)
                self.assertEqual(len([r for r in logs.output if "no model slug" in r]), 1)


def _reroute_events(message: str) -> list[dict[str, Any]]:
    """Codex events holding one reroute notice."""
    return [{"type": "item.completed", "item": {"type": "error", "message": message}}]


class TestCodexModel(unittest.TestCase):
    """Tests for reading the answering model from Codex output."""

    def test_reroute_message_variants(self) -> None:
        for message in (
            "model rerouted: gpt-6.2-sol -> gpt-6.1-sol (HighRiskCyberActivity)",
            "model rerouted: gpt-6.2-sol -> gpt-6.1-sol (high risk)",
            "Model rerouted: gpt-6.2-sol -> gpt-6.1-sol.",
            "model rerouted: `gpt-6.2-sol` -> `gpt-6.1-sol`",
            "model rerouted from gpt-6.2-sol to gpt-6.1-sol",
            "model rerouted: gpt-6.2-sol → gpt-6.1-sol, retrying",
        ):
            with self.subTest(message=message):
                self.assertEqual(_codex_model(_reroute_events(message), CODEX_STARTUP_LOG), "gpt-6.1-sol")
        plus = _reroute_events("model rerouted: gpt-6.2-sol -> gpt-6.1+sol (x)")
        self.assertEqual(_codex_model(plus, CODEX_STARTUP_LOG), "gpt-6.1+sol")

    def test_unparseable_reroute_does_not_credit_requested_model(self) -> None:
        events = _reroute_events("model rerouted for safety reasons")
        with self.assertLogs("utils.llm.cli_provider", level="WARNING"):
            self.assertEqual(_codex_model(events, CODEX_STARTUP_LOG), CODEX_UNKNOWN_REROUTE)

    def test_slug_is_read_regardless_of_field_order_or_quoting(self) -> None:
        for line in (
            'INFO codex_otel.trace_safe: model=x slug="gpt-6.2-sol" event.name="codex.conversation_starts"',
            "INFO codex_otel.trace_safe{span=1}: event.name=codex.conversation_starts slug=gpt-6.2-sol",
        ):
            with self.subTest(line=line):
                self.assertEqual(_codex_model([], line), "gpt-6.2-sol")

    def test_slug_falls_back_to_other_trace_events(self) -> None:
        stderr = 'INFO codex_otel.trace_safe: event.name="codex.sse_event" slug=gpt-6.1-sol'
        self.assertEqual(_codex_model([], stderr), "gpt-6.1-sol")
        self.assertEqual(_codex_model([], "plain stderr slug=gpt-6.1-sol"), "")


class TestCodexErrorStderr(unittest.TestCase):
    """Tests for filtering Codex diagnostics out of error messages."""

    def test_keeps_errors_and_drops_info_traces_with_continuations(self) -> None:
        stderr = "\n".join(
            (
                CODEX_STARTUP_LOG,
                "    continued trace field",
                '2026-11-18T15:14:19Z ERROR codex_otel.trace_safe: event.name="codex.api_request" status=401',
                "ERROR: failed to authenticate",
            )
        )
        filtered = _codex_error_stderr(stderr)
        self.assertNotIn("conversation_starts", filtered)
        self.assertNotIn("continued trace field", filtered)
        self.assertIn("status=401", filtered)
        self.assertIn("ERROR: failed to authenticate", filtered)

    @patch("utils.llm.cli_provider._run_cli")
    def test_unavailable_propagates(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = LLMUnavailableError("codex: timed out after 5s")
        with self.assertRaises(LLMUnavailableError):
            CodexCLIProvider(binary="codex", timeout=5).complete("p")

    @patch("utils.llm.cli_provider._run_cli")
    def test_invalid_structured_json_is_plain_llm_error(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = _codex_fake("not json")
        with self.assertRaises(LLMError) as ctx:
            CodexCLIProvider(binary="codex").complete_structured("p", SCHEMA)
        self.assertNotIsInstance(ctx.exception, LLMUnavailableError)

    @patch("utils.llm.cli_provider._run_cli")
    def test_tool_event_fails_closed(self, mock_run: MagicMock) -> None:
        def fake_run(label: str, args: list[str], *rest: Any) -> MagicMock:
            Path(_arg_after(args, "--output-last-message")).write_text("looks safe")
            return _completed(
                args,
                stdout=_events(
                    {"type": "item.started", "item": {"type": "command_execution"}}, {"type": "turn.completed"}
                ),
            )

        mock_run.side_effect = fake_run
        with self.assertRaises(LLMUnavailableError) as ctx:
            CodexCLIProvider(binary="codex").complete("p")
        self.assertIn("unexpected tool activity", str(ctx.exception))

    @patch("utils.llm.cli_provider._run_cli")
    def test_status_error_event_is_not_mistaken_for_a_tool(self, mock_run: MagicMock) -> None:
        def fake_run(label: str, args: list[str], *rest: Any) -> MagicMock:
            Path(_arg_after(args, "--output-last-message")).write_text("OK")
            return _completed(
                args,
                stdout=_events(
                    {"type": "item.completed", "item": {"type": "error", "message": "Code mode unavailable"}},
                    {"type": "turn.completed"},
                ),
            )

        mock_run.side_effect = fake_run
        self.assertEqual(CodexCLIProvider(binary="codex").complete("p"), "OK")

    @patch("utils.llm.cli_provider._run_cli")
    def test_any_mcp_tool_call_fails_closed(self, mock_run: MagicMock) -> None:
        def fake_run(label: str, args: list[str], *rest: Any) -> MagicMock:
            Path(_arg_after(args, "--output-last-message")).write_text("OK")
            return _completed(
                args,
                stdout=_events(
                    {"type": "item.completed", "item": {"type": "mcp_tool_call", "server": "x", "tool": "y"}},
                    {"type": "turn.completed"},
                ),
            )

        mock_run.side_effect = fake_run
        with self.assertRaises(LLMUnavailableError) as ctx:
            CodexCLIProvider(binary="codex").complete("p")
        self.assertIn("mcp_tool_call", str(ctx.exception))

    @patch("utils.llm.cli_provider._run_cli")
    def test_plan_items_and_warning_lines_are_not_tool_activity(self, mock_run: MagicMock) -> None:
        def fake_run(label: str, args: list[str], *rest: Any) -> MagicMock:
            Path(_arg_after(args, "--output-last-message")).write_text("OK")
            stream = _events(
                {"type": "item.updated", "item": {"type": "todo_list", "items": []}},
                {"type": "turn.completed"},
            )
            return _completed(args, stdout=f"WARNING: update available\n{stream}\n{{truncated")

        mock_run.side_effect = fake_run
        self.assertEqual(CodexCLIProvider(binary="codex").complete("p"), "OK")

    @patch("utils.llm.cli_provider._run_cli")
    def test_output_without_events_fails_only_the_call(self, mock_run: MagicMock) -> None:
        def fake_run(label: str, args: list[str], *rest: Any) -> MagicMock:
            Path(_arg_after(args, "--output-last-message")).write_text("OK")
            return _completed(args, stdout="not json")

        mock_run.side_effect = fake_run
        with self.assertRaises(LLMError) as ctx:
            CodexCLIProvider(binary="codex").complete("p")
        self.assertNotIsInstance(ctx.exception, LLMUnavailableError)


class TestClaudeCLIProvider(unittest.TestCase):
    """Tests for ClaudeCLIProvider."""

    @patch("utils.llm.cli_provider._run_cli")
    def test_default_model_is_read_from_init_metadata(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _completed([], stdout=_claude_result(model="claude-opus-5-5", result="OK"))
        provider = ClaudeCLIProvider(binary="claude")
        provider.complete("p")
        self.assertEqual(provider.model_name, "claude-cli:claude-opus-5-5")

    @patch("utils.llm.cli_provider._run_cli")
    def test_answering_model_overrides_init_model_and_configured_alias(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _completed(
            [],
            stdout=_events(
                {"type": "system", "subtype": "init", "model": "initial-model"},
                {"type": "assistant", "message": {"model": "first-model", "content": []}},
                {"type": "assistant", "message": {"model": "answering-model", "content": []}},
                {"type": "result", "is_error": False, "result": "OK"},
            ),
        )
        provider = ClaudeCLIProvider(binary="claude", model="opus")
        provider.complete("p")
        self.assertEqual(provider.model_name, "claude-cli:answering-model")

    @patch("utils.llm.cli_provider._run_cli")
    def test_missing_or_invalid_metadata_does_not_reuse_previous_model(self, mock_run: MagicMock) -> None:
        for configured in ("", "opus"):
            for model in (None, " ", "<synthetic>"):
                with self.subTest(configured=configured, model=model):
                    mock_run.side_effect = [
                        _completed([], stdout=_claude_result(model="previous-model", result="OK")),
                        _completed(
                            [],
                            stdout=_events(
                                {"type": "assistant", "message": {"model": model}},
                                {"type": "result", "is_error": False, "result": "OK"},
                            ),
                        ),
                    ]
                    provider = ClaudeCLIProvider(binary="claude", model=configured)
                    provider.complete("previous")
                    provider.complete("current")
                    self.assertEqual(provider.model_name, f"claude-cli:{configured}" if configured else "claude-cli")

    @patch("utils.llm.cli_provider._run_cli")
    def test_complete_disables_builtins_and_mcp(self, mock_run: MagicMock) -> None:
        seen_system: list[str] = []

        def fake_run(label: str, args: list[str], prompt: str, cwd: Path, timeout: int, env: Any = None) -> MagicMock:
            seen_system.append(Path(_arg_after(args, "--system-prompt-file")).read_text())
            return _completed(args, stdout=_claude_result(result=" Pauses. LOW. "))

        mock_run.side_effect = fake_run
        provider = ClaudeCLIProvider(binary="/bin/claude", model="opus")

        self.assertEqual(provider.complete("Explain", system_prompt="Be terse."), "Pauses. LOW.")
        _, args, stdin, _cwd, _timeout, env = mock_run.call_args.args
        self.assertEqual(args[:4], ["/bin/claude", "-p", "--permission-mode", "dontAsk"])
        self.assertEqual(_arg_after(args, "--tools"), "")
        self.assertNotIn("--allowedTools", args)
        self.assertNotIn("--mcp-config", args)
        self.assertNotIn("--dangerously-skip-permissions", args)
        self.assertIn("--strict-mcp-config", args)
        self.assertEqual(_arg_after(args, "--setting-sources"), "")
        self.assertIn("--disable-slash-commands", args)
        self.assertIn("--verbose", args)
        self.assertEqual(_arg_after(args, "--model"), "opus")
        self.assertEqual(_arg_after(args, "--output-format"), "stream-json")
        self.assertEqual(len(seen_system), 1)
        self.assertIn("You have no tools", seen_system[0])
        self.assertTrue(seen_system[0].endswith("Be terse."))
        self.assertEqual(stdin, "Explain")
        self.assertNotIn("TELEGRAM_BOT_TOKEN", env)

    @patch("utils.llm.cli_provider._run_cli")
    def test_complete_structured_reads_structured_output(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = lambda label, args, *rest: _completed(
            args,
            stdout=_events(
                {
                    "type": "assistant",
                    "message": {
                        "model": "claude-opus-5-5",
                        "content": [{"type": "tool_use", "name": "StructuredOutput"}],
                    },
                },
                {"type": "result", "is_error": False, "result": "", "structured_output": {"summary": "ok"}},
            ),
        )

        provider = ClaudeCLIProvider(binary="claude", model="opus")
        result = provider.complete_structured("p", SCHEMA)

        self.assertEqual(result, {"summary": "ok"})
        self.assertEqual(provider.model_name, "claude-cli:claude-opus-5-5")
        self.assertEqual(json.loads(_arg_after(mock_run.call_args.args[1], "--json-schema")), SCHEMA)

    @patch("utils.llm.cli_provider._run_cli")
    def test_is_error_envelope_is_unavailable(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = lambda label, args, *rest: _completed(
            args, stdout=_events({"type": "result", "is_error": True, "result": "Credit balance is too low"})
        )
        with self.assertRaises(LLMUnavailableError) as ctx:
            ClaudeCLIProvider(binary="claude").complete("p")
        self.assertIn("Credit balance is too low", str(ctx.exception))

    @patch("utils.llm.cli_provider._run_cli")
    def test_tool_event_fails_closed(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = lambda label, args, *rest: _completed(
            args,
            stdout=_events(
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash"}]}},
                {"type": "result", "is_error": False, "result": "looks safe"},
            ),
        )
        with self.assertRaises(LLMUnavailableError) as ctx:
            ClaudeCLIProvider(binary="claude").complete("p")
        self.assertIn("unexpected tool activity", str(ctx.exception))

    @patch("utils.llm.cli_provider._run_cli")
    def test_mcp_tool_event_fails_closed(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = lambda label, args, *rest: _completed(
            args,
            stdout=_events(
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "mcp__x__y"}]}},
                {"type": "result", "is_error": False, "result": "OK"},
            ),
        )
        with self.assertRaises(LLMUnavailableError):
            ClaudeCLIProvider(binary="claude").complete("p")

    @patch("utils.llm.cli_provider._run_cli")
    def test_structured_output_tool_is_rejected_for_plain_completion(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = lambda label, args, *rest: _completed(
            args,
            stdout=_events(
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "StructuredOutput"}]}},
                {"type": "result", "is_error": False, "result": "OK"},
            ),
        )
        with self.assertRaises(LLMUnavailableError):
            ClaudeCLIProvider(binary="claude").complete("p")


class _StubProvider(LLMProvider):
    """In-memory provider whose responses/errors are scripted per call."""

    def __init__(self, name: str, outcomes: list[Any], structured: bool = True) -> None:
        self._name = name
        self._outcomes = outcomes
        self._structured = structured
        self.calls = 0

    def _next(self) -> Any:
        self.calls += 1
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def complete(self, prompt: str, system_prompt: str = "") -> str:
        return self._next()

    @property
    def supports_structured_output(self) -> bool:
        return self._structured

    def complete_structured(self, prompt: str, schema: dict[str, Any], system_prompt: str = "") -> dict[str, Any]:
        return self._next()

    @property
    def model_name(self) -> str:
        return self._name


class TestFallbackProvider(unittest.TestCase):
    """Tests for FallbackProvider."""

    def test_api_fallback_preserves_usage_for_both_completion_formats(self) -> None:
        for structured in (False, True):
            with self.subTest(structured=structured):
                cli = _StubProvider("cli", [LLMUnavailableError("offline")])
                api = _StubProvider("api", [{"summary": "ok"}] if structured else ["ok"])
                api.last_usage = LLMUsage(1000, 900, 25, 100, 0.5)
                chain = FallbackProvider([cli, api])
                if structured:
                    chain.complete_structured("p", SCHEMA)
                else:
                    chain.complete("p")
                self.assertEqual(chain.last_usage, api.last_usage)

    def test_usage_and_model_reset_when_provider_changes_or_all_fail(self) -> None:
        cli = _StubProvider("cli", [LLMError("try API"), "ok", LLMError("failed")])
        api = _StubProvider("api", ["ok", LLMError("failed")])
        api.last_usage = LLMUsage(1000, 900, None, 100, 0.5)
        chain = FallbackProvider([cli, api])
        chain.complete("p")
        self.assertIsNotNone(chain.last_usage)
        chain.complete("p")
        self.assertIsNone(chain.last_usage)
        self.assertEqual(chain.model_name, "cli")

        with self.assertRaises(LLMError):
            chain.complete("p")
        self.assertIsNone(chain.last_usage)
        self.assertEqual(chain.model_name, "")

    def test_first_success_wins(self) -> None:
        first, second = _StubProvider("a", ["from a"]), _StubProvider("b", ["from b"])
        chain = FallbackProvider([first, second])
        with self.assertLogs("utils.llm.fallback", level="DEBUG") as logs:
            self.assertEqual(chain.complete("p"), "from a")
        self.assertTrue(any("LLM attempt: provider=_StubProvider operation=complete" in line for line in logs.output))
        self.assertFalse(any("model=" in line for line in logs.output))
        self.assertEqual(second.calls, 0)
        self.assertEqual(chain.model_name, "a")

    def test_unavailable_provider_is_disabled_for_later_calls(self) -> None:
        codex = _StubProvider("codex", [LLMUnavailableError("no credits")])
        claude = _StubProvider("claude", ["one", "two"])
        chain = FallbackProvider([codex, claude])

        self.assertEqual(chain.complete("p"), "one")
        self.assertEqual(chain.complete("p"), "two")
        self.assertEqual(codex.calls, 1)
        self.assertEqual(chain.model_name, "claude")

    def test_bad_response_falls_through_without_disabling(self) -> None:
        codex = _StubProvider("codex", [LLMError("empty"), "codex ok"])
        api = _StubProvider("api", ["api ok"])
        chain = FallbackProvider([codex, api])

        self.assertEqual(chain.complete("p"), "api ok")
        self.assertEqual(chain.complete("p"), "codex ok")

    def test_all_fail_raises_with_every_error(self) -> None:
        chain = FallbackProvider(
            [_StubProvider("codex", [LLMUnavailableError("401")]), _StubProvider("api", [LLMError("boom")])]
        )
        with self.assertRaises(LLMError) as ctx:
            chain.complete("p")
        self.assertIn("codex: 401", str(ctx.exception))
        self.assertIn("api: boom", str(ctx.exception))

    def test_structured_skips_providers_without_support(self) -> None:
        plain = _StubProvider("groq", [], structured=False)
        structured = _StubProvider("claude", [{"summary": "ok"}])
        chain = FallbackProvider([plain, structured])

        self.assertTrue(chain.supports_structured_output)
        self.assertEqual(chain.complete_structured("p", SCHEMA), {"summary": "ok"})
        self.assertEqual(plain.calls, 0)

    def test_structured_support_drops_with_disabled_providers(self) -> None:
        chain = FallbackProvider(
            [_StubProvider("codex", [LLMUnavailableError("down")]), _StubProvider("groq", ["text"], structured=False)]
        )
        self.assertTrue(chain.supports_structured_output)
        with self.assertRaises(LLMError):
            chain.complete_structured("p", SCHEMA)
        self.assertFalse(chain.supports_structured_output)

    def test_fully_disabled_chain_fails_fast_with_reason(self) -> None:
        codex = _StubProvider("codex", [LLMUnavailableError("no credits")])
        chain = FallbackProvider([codex])
        with self.assertRaises(LLMError):
            chain.complete("p")
        with self.assertRaises(LLMError) as ctx:
            chain.complete("p")
        self.assertIn("disabled after earlier failures", str(ctx.exception))
        self.assertEqual(codex.calls, 1)

    def test_empty_chain_rejected(self) -> None:
        with self.assertRaises(LLMError):
            FallbackProvider([])


class TestFactoryCLIChain(unittest.TestCase):
    """Tests for CLI-first provider selection in the factory."""

    def setUp(self) -> None:
        reset_provider()
        self.addCleanup(reset_provider)

    @staticmethod
    def _which(available: set[str]) -> Any:
        return lambda name: f"/usr/bin/{name}" if name in available else None

    @patch("utils.llm.factory._create_provider")
    def test_default_uses_api_only(self, mock_create: MagicMock) -> None:
        mock_create.return_value = _StubProvider("deepseek-v4-flash", ["ok"])
        env = {"LLM_PROVIDER": "venice", "LLM_API_KEY": "key"}
        with (
            patch.dict(os.environ, env, clear=True),
            patch("utils.llm.factory.shutil.which", side_effect=self._which({"codex", "claude"})),
        ):
            provider = get_llm_provider()
        self.assertNotIsInstance(provider, FallbackProvider)
        self.assertEqual(provider.model_name, "deepseek-v4-flash")

    def test_lone_cli_is_still_wrapped(self) -> None:
        with (
            patch.dict(os.environ, {"LLM_CLI_PROVIDERS": "claude", "LLM_CLAUDE_MODEL": "opus"}, clear=True),
            patch("utils.llm.factory.shutil.which", side_effect=self._which({"claude"})),
        ):
            provider = get_llm_provider()
        self.assertIsInstance(provider, FallbackProvider)
        self.assertEqual(provider.model_name, "claude-cli:opus")

    @patch("utils.llm.cli_provider._run_cli")
    def test_lone_unavailable_cli_is_called_once_across_summaries(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = LLMUnavailableError("codex: timed out after 300s")
        with (
            patch.dict(os.environ, {"LLM_CLI_PROVIDERS": "codex"}, clear=True),
            patch("utils.llm.factory.shutil.which", side_effect=self._which({"codex"})),
        ):
            provider = get_llm_provider()
        for _ in range(2):
            with self.assertRaises(LLMError):
                provider.complete_structured("prompt", SCHEMA)
        # Later summaries skip the disabled CLI instead of waiting on it again.
        self.assertEqual(mock_run.call_count, 1)

    def test_broken_api_config_does_not_block_clis(self) -> None:
        env = {"LLM_CLI_PROVIDERS": "codex", "LLM_PROVIDER": "venice", "LLM_API_KEY": "key"}
        with (
            patch.dict(os.environ, env, clear=True),
            patch("utils.llm.factory.shutil.which", side_effect=self._which({"codex"})),
            patch("utils.llm.factory._create_provider", side_effect=LLMError("openai package not installed")),
        ):
            provider = get_llm_provider()
        self.assertIsInstance(provider, FallbackProvider)
        self.assertEqual(provider.model_name, "codex-cli")

    def test_broken_api_config_raises_without_clis(self) -> None:
        env = {"LLM_PROVIDER": "venice", "LLM_API_KEY": "key"}
        with (
            patch.dict(os.environ, env, clear=True),
            patch("utils.llm.factory.shutil.which", return_value=None),
            patch("utils.llm.factory._create_provider", side_effect=LLMError("openai package not installed")),
        ):
            with self.assertRaises(LLMError) as ctx:
                get_llm_provider()
        self.assertIn("openai package not installed", str(ctx.exception))

    def test_custom_order_and_timeout(self) -> None:
        env = {"LLM_CLI_PROVIDERS": "claude, codex", "LLM_CLI_TIMEOUT": "42"}
        with (
            patch.dict(os.environ, env, clear=True),
            patch("utils.llm.factory.shutil.which", side_effect=self._which({"codex", "claude"})),
        ):
            provider = get_llm_provider()
        assert isinstance(provider, FallbackProvider)
        self.assertEqual(provider.model_name, "claude-cli -> codex-cli")
        clis = [p for p in provider._providers if isinstance(p, CodexCLIProvider | ClaudeCLIProvider)]
        self.assertEqual([p._timeout for p in clis], [42, 42])

    @patch("utils.llm.factory._create_provider")
    def test_cli_disabled_uses_api_only(self, mock_create: MagicMock) -> None:
        mock_create.return_value = _StubProvider("gpt-4o-mini", ["ok"])
        env = {"LLM_CLI_PROVIDERS": "none", "LLM_PROVIDER": "openai", "LLM_API_KEY": "key"}
        with (
            patch.dict(os.environ, env, clear=True),
            patch("utils.llm.factory.shutil.which", side_effect=self._which({"codex", "claude"})),
        ):
            provider = get_llm_provider()
        self.assertNotIsInstance(provider, FallbackProvider)
        self.assertEqual(provider.model_name, "gpt-4o-mini")

    def test_nothing_available_raises(self) -> None:
        with patch.dict(os.environ, {}, clear=True), patch("utils.llm.factory.shutil.which", return_value=None):
            with self.assertRaises(LLMError) as ctx:
                get_llm_provider()
        self.assertIn("LLM_API_KEY", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
