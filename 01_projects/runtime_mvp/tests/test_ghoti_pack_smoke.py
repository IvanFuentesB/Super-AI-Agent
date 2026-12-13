"""The smoke prober proves runnability without becoming a way to run anything.

This is the only module in the pack that starts a process, so its refusals carry more weight than
its successes. The tests are weighted accordingly: one asserts that a backend which answered is
reported runnable, and the rest assert that nothing else can be made to run.

The property that matters most is that no caller input reaches a command line. A prober that
accepts an argument is a command runner wearing a different name, and the signature is where that
is settled -- so it is asserted from the signature, not from a docstring promise.

Static checks parse with `ast`. They never grep the source for a word: this module's docstring
discusses shells and execution at length, and searching for those words would report failures that
do not exist.
"""
from __future__ import annotations

import ast
import contextlib
import importlib.util
import inspect
import io
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
PACKAGE = REPO_ROOT / "03_scripts" / "ghoti_pack"
SMOKE_PATH = PACKAGE / "smoke.py"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


smoke = _load("ghoti_pack_smoke", SMOKE_PATH)


def setUpModule():
    opt_out = mock.patch.dict(os.environ, {smoke.DISABLE_ENV_VAR: "1"})
    opt_out.start()
    unittest.addModuleCleanup(opt_out.stop)

SAFETY_KEYS = (
    "local_only", "network_used", "scraping_used", "browser_used", "account_actions_used",
    "messages_sent", "content_posted", "payments_or_ad_spend_used", "credentials_used",
    "human_review_required",
)
ABSOLUTE_PATH_PATTERNS = (
    re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/]"),
    re.compile(r"(?i)/(?:users|home)/[A-Za-z0-9._-]+"),
)


class NothingUnlistedCanBeRun(unittest.TestCase):
    """The allowlist is the safety boundary, so it is tested from several directions."""

    def test_an_unlisted_backend_is_skipped_not_run(self):
        result = smoke.probe("definitely-not-a-backend")
        self.assertEqual(result.result, smoke.RESULT_SKIPPED)
        self.assertFalse(result.runnable)

    def test_a_quarantined_backend_is_never_probed(self):
        for backend_id in ("openhands", "opencode", "deepseek_harness"):
            with self.subTest(backend=backend_id):
                self.assertNotIn(backend_id, smoke.SMOKE_TARGETS)
                result = smoke.probe(backend_id)
                self.assertEqual(result.result, smoke.RESULT_SKIPPED)
                self.assertFalse(result.runnable)
                self.assertTrue(result.reason, "a skip must say why")

    def test_probe_accepts_no_argument_a_caller_could_supply(self):
        """The signature is the guarantee: there is nowhere to put a command or a flag."""
        self.assertEqual(list(inspect.signature(smoke.probe).parameters), ["backend_id"])

    def test_every_allowlisted_target_declares_a_fixed_argv(self):
        for backend_id, target in smoke.SMOKE_TARGETS.items():
            with self.subTest(backend=backend_id):
                self.assertIsInstance(target["argv"], tuple)
                self.assertTrue(target["argv"])
                self.assertTrue(target["why_harmless"].strip())
                # A version flag and nothing else. Anything that opens a project or starts a
                # session is not a smoke test.
                self.assertTrue(all(a.startswith("-") for a in target["argv"]))

    def test_skip_reasons_report_policy_only_in_both_formats(self):
        for report in (smoke.smoke_status(), smoke.descriptor_json()):
            payload = json.dumps(report).casefold()
            for detail in ("this machine", "virtualenv", "quarantined", "third_party", "config file"):
                self.assertNotIn(detail, payload)

    def test_every_backend_not_probed_carries_a_reason(self):
        for backend_id, reason in smoke.NOT_PROBED.items():
            with self.subTest(backend=backend_id):
                self.assertTrue(reason.strip())
                self.assertNotIn(backend_id, smoke.SMOKE_TARGETS)


class TheOptOutActuallyStopsEverything(unittest.TestCase):
    def setUp(self):
        self._saved = os.environ.get(smoke.DISABLE_ENV_VAR)

    def tearDown(self):
        if self._saved is None:
            os.environ.pop(smoke.DISABLE_ENV_VAR, None)
        else:
            os.environ[smoke.DISABLE_ENV_VAR] = self._saved

    def test_disabling_probing_runs_nothing_and_says_so(self):
        os.environ[smoke.DISABLE_ENV_VAR] = "1"
        self.assertFalse(smoke.probing_enabled())
        payload = smoke.smoke_status()
        self.assertEqual(payload["runnable_count"], 0)
        self.assertEqual(payload["status"], "pending")
        self.assertTrue(any(smoke.DISABLE_ENV_VAR in m for m in payload["missing"]))

    def test_clearing_opt_out_after_final_skip_keeps_both_cli_formats_pending(self):
        real_probe = smoke.probe

        def clear_after_final_skip(backend_id):
            result = real_probe(backend_id)
            if backend_id == sorted(smoke.SMOKE_TARGETS)[-1]:
                os.environ.pop(smoke.DISABLE_ENV_VAR)
            return result

        for flag in ("--json", "--descriptor"):
            with self.subTest(flag=flag), \
                    mock.patch.dict(os.environ, {smoke.DISABLE_ENV_VAR: "1"}), \
                    mock.patch.object(smoke, "probe", side_effect=clear_after_final_skip), \
                    mock.patch.object(smoke, "_resolve_launcher") as resolve, \
                    mock.patch.object(smoke.subprocess, "run") as start:
                buffer = io.StringIO()
                with contextlib.redirect_stdout(buffer):
                    code = smoke.main([flag])

                resolve.assert_not_called()
                start.assert_not_called()
                payload = json.loads(buffer.getvalue())
                self.assertEqual((code, payload["status"]), (1, "pending"))
                if flag == "--json":
                    self.assertFalse(payload["probing_enabled"])
                    self.assertEqual(payload["backends_probed"], 0)
                    self.assertEqual(payload["runnable_count"], 0)
                else:
                    self.assertTrue(all(not row["runnable"] and row["method"] == "not probed"
                                        for row in payload["runnable_verified"].values()))

    def test_the_opt_out_is_read_per_call_not_cached(self):
        os.environ[smoke.DISABLE_ENV_VAR] = "1"
        self.assertFalse(smoke.probing_enabled())
        os.environ.pop(smoke.DISABLE_ENV_VAR, None)
        self.assertTrue(smoke.probing_enabled())

    def test_only_explicit_true_values_disable_probing(self):
        for value, expected in (("1", False), ("true", False), ("0", True), ("", True)):
            os.environ[smoke.DISABLE_ENV_VAR] = value
            with self.subTest(value=value):
                self.assertIs(smoke.probing_enabled(), expected)


class AnsweringIsWhatMakesABackendRunnable(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.payload = smoke.smoke_status()

    def test_runnable_is_true_only_for_a_backend_that_answered(self):
        for entry in self.payload["results"]:
            with self.subTest(backend=entry["backend_id"]):
                if entry["runnable"]:
                    self.assertEqual(entry["result"], smoke.RESULT_ANSWERED)
                    self.assertTrue(entry["output"], "runnable requires real output")

    def test_a_skipped_backend_is_never_runnable(self):
        for entry in self.payload["results"]:
            if entry["result"] == smoke.RESULT_SKIPPED:
                with self.subTest(backend=entry["backend_id"]):
                    self.assertFalse(entry["runnable"])

    def test_the_descriptor_reports_evidence_for_every_backend(self):
        descriptor = smoke.descriptor_json()
        for backend_id, entry in descriptor["runnable_verified"].items():
            with self.subTest(backend=backend_id):
                self.assertIn("runnable", entry)
                self.assertTrue(entry["evidence"], "a verdict with no evidence explains nothing")

    def test_the_payload_states_it_takes_no_caller_arguments(self):
        self.assertIs(self.payload["arguments_accepted_from_caller"], False)
        self.assertIs(self.payload["shell_used"], False)
        self.assertIs(self.payload["network_reached"], False)


class NativeVersionProbe(unittest.TestCase):
    def setUp(self):
        self.launcher = Path("C:/synthetic-home/native/backend.exe")
        self.start = self.enterContext(mock.patch.object(smoke.subprocess, "run"))
        self.resolve = self.enterContext(
            mock.patch.object(smoke, "_resolve_launcher", return_value=self.launcher)
        )
        self.enterContext(mock.patch.object(smoke, "probing_enabled", return_value=True))

    def test_exact_native_banners_produce_canonical_versions_with_isolated_child(self):
        with mock.patch.dict(os.environ, {
            "SystemRoot": "C:/Windows",
            "OPENAI_API_KEY": "synthetic",
            "ANTHROPIC_API_KEY": "synthetic",
            "CODEX_HOME": "synthetic",
            "CLAUDE_CONFIG_DIR": "synthetic",
            "PATH": "synthetic",
        }):
            for backend_id, stdout, version in (
                ("codex", "codex-cli 0.175.0\r\n", "0.175.0"),
                ("codex", "codex-cli 123.4.56", "123.4.56"),
                ("claude_code", "2.1.340 (Claude Code)\n", "2.1.340"),
                ("claude_code", "9.20.1 (Claude Code)", "9.20.1"),
            ):
                with self.subTest(backend=backend_id, version=version):
                    self.start.return_value = subprocess.CompletedProcess([], 0, stdout, "")
                    result = smoke.probe(backend_id)
                    self.assertTrue(result.runnable)
                    self.assertEqual(result.output, version)
                    self.assertEqual(result.result, smoke.RESULT_ANSWERED)
                    self.assertEqual(self.start.call_args.args, ([str(self.launcher), "--version"],))
                    self.assertEqual(self.start.call_args.kwargs["env"], {"SystemRoot": "C:/Windows"})
                    self.assertEqual(self.start.call_args.kwargs["cwd"], self.launcher.parent)
                    self.assertEqual(self.start.call_args.kwargs["stdin"], subprocess.DEVNULL)

    def test_unexpected_output_does_not_make_a_backend_runnable_or_become_evidence(self):
        for stdout, stderr in (
            ("SYNTHETIC_UNRELATED_BANNER", ""),
            ("2.1.340 (Claude Code)", ""),
            ("codex-cli 0.175.0 extra", ""),
            ("codex-cli 0.175.0\nSYNTHETIC_UNRELATED_BANNER", ""),
            ("codex-cli 0.175.0\n\n", ""),
            ("codex-cli 0.175.0\x1b[0m", ""),
            ("codex-cli 00.175.0", ""),
            ("codex-cli 0.175." + "9" * smoke.MAX_OUTPUT_CHARS, ""),
            ("", "codex-cli 0.175.0"),
            ("codex-cli 0.175.0", "SYNTHETIC_UNRELATED_BANNER"),
        ):
            with self.subTest(stdout=stdout, stderr=stderr):
                self.start.return_value = subprocess.CompletedProcess([], 0, stdout, stderr)
                result = smoke.probe("codex")
                self.assertFalse(result.runnable)
                self.assertEqual(result.result, smoke.RESULT_INVALID_BANNER)
                self.assertEqual(result.output, "")
                self.assertNotIn("SYNTHETIC_UNRELATED_BANNER", result.reason)

        descriptor = smoke.descriptor_json()["runnable_verified"]["codex"]
        self.assertFalse(descriptor["runnable"])
        self.assertEqual(descriptor["evidence"], result.reason)
        self.assertEqual(smoke.smoke_status()["status"], smoke.STATUS_PENDING)

    def test_process_failures_do_not_publish_captured_output_or_error_details(self):
        self.start.return_value = subprocess.CompletedProcess(
            [], 1, "codex-cli 0.175.0", "SYNTHETIC_ERROR"
        )
        result = smoke.probe("codex")
        self.assertFalse(result.runnable)
        self.assertEqual(result.result, smoke.RESULT_RAN_NONZERO)
        self.assertEqual(result.exit_code, 1)
        self.assertEqual(result.output, "")

        for error, expected in (
            (subprocess.TimeoutExpired([], 1, output="SYNTHETIC_ERROR"), smoke.RESULT_TIMEOUT),
            (OSError("SYNTHETIC_ERROR"), smoke.RESULT_ERROR),
        ):
            with self.subTest(result=expected):
                self.start.side_effect = error
                result = smoke.probe("codex")
                self.assertFalse(result.runnable)
                self.assertEqual(result.result, expected)
                self.assertNotIn("SYNTHETIC_ERROR", json.dumps(result.to_dict()))

    def test_missing_native_binary_never_starts_a_process(self):
        self.resolve.return_value = None
        result = smoke.probe("codex")
        self.assertEqual(result.result, smoke.RESULT_NOT_FOUND)
        self.assertFalse(result.runnable)
        self.start.assert_not_called()

    def test_missing_launchers_do_not_count_as_attempts_in_either_format(self):
        self.resolve.return_value = None
        payload = smoke.smoke_status()
        descriptor = smoke.descriptor_json()

        self.start.assert_not_called()
        self.assertEqual(payload["status"], "pending")
        self.assertEqual(descriptor["status"], "pending")
        self.assertTrue(payload["probing_enabled"])
        for backend_id in smoke.SMOKE_TARGETS:
            row = descriptor["runnable_verified"][backend_id]
            with self.subTest(backend=backend_id):
                self.assertFalse(row["runnable"])
                self.assertEqual(row["evidence"], "no eligible native launcher was found")
                self.assertEqual(row["method"], "not probed")
        self.assertEqual(payload["backends_probed"], 0)

    def test_launch_attempts_count_even_when_the_eligible_launcher_cannot_start(self):
        self.resolve.side_effect = lambda path: (
            self.launcher if path == smoke.SMOKE_TARGETS["codex"]["native_path"] else None
        )
        self.start.side_effect = OSError("synthetic start failure")

        payload = smoke.smoke_status()
        self.start.assert_called_once()
        descriptor = smoke.descriptor_json()

        self.assertEqual(payload["status"], "pending")
        self.assertEqual(descriptor["status"], "pending")
        self.assertEqual(payload["backends_probed"], 1)
        self.assertEqual(payload["runnable_count"], 0)
        self.assertEqual(descriptor["runnable_verified"]["codex"]["method"], "version flag")
        self.assertEqual(descriptor["runnable_verified"]["claude_code"]["method"], "not probed")


@unittest.skipUnless(os.name == "nt", "native npm launcher locations are Windows-only")
class NativeLauncherResolution(unittest.TestCase):
    def test_only_the_fixed_native_paths_are_eligible_and_redirects_are_refused(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            home = Path(temp_dir).resolve()
            npm = home / "AppData/Roaming/npm"
            npm.mkdir(parents=True)
            (npm / "codex.cmd").write_text("synthetic", encoding="utf-8")
            (npm / "claude.exe").write_bytes(b"synthetic")
            with mock.patch.object(smoke, "HOME", home):
                for backend_id, relative_path in (
                    ("codex", "@openai/codex/node_modules/@openai/codex-win32-x64/"
                              "vendor/x86_64-pc-windows-msvc/bin/codex.exe"),
                    ("claude_code", "@anthropic-ai/claude-code/bin/claude.exe"),
                ):
                    with self.subTest(backend=backend_id):
                        native_path = smoke.SMOKE_TARGETS[backend_id]["native_path"]
                        expected = npm / "node_modules" / relative_path
                        self.assertIsNone(smoke._resolve_launcher(native_path))
                        expected.mkdir(parents=True)
                        self.assertIsNone(smoke._resolve_launcher(native_path))
                        expected.rmdir()
                        expected.write_bytes(b"synthetic")
                        self.assertIsNone(smoke._resolve_launcher(native_path))
                        expected.write_bytes(b"MZ" + bytes(58) + (64).to_bytes(4, "little") + b"PE\x00\x00")
                        self.assertEqual(smoke._resolve_launcher(native_path), expected)

                        original_lstat = Path.lstat
                        for redirect in (home, expected.parent, expected):
                            def redirected_lstat(path):
                                info = original_lstat(path)
                                if path == redirect:
                                    return SimpleNamespace(
                                        st_mode=info.st_mode,
                                        st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT,
                                    )
                                return info

                            with mock.patch.object(Path, "lstat", redirected_lstat):
                                self.assertIsNone(smoke._resolve_launcher(native_path))


class StaticSafety(unittest.TestCase):
    """Parsed with ast. This module legitimately imports subprocess; how it calls it is the test."""

    @classmethod
    def setUpClass(cls):
        cls.tree = ast.parse(SMOKE_PATH.read_text(encoding="utf-8"))

    def test_subprocess_is_never_called_with_a_shell(self):
        found_call = False
        for node in ast.walk(self.tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if name not in ("run", "Popen", "call", "check_output"):
                continue
            shell = [kw for kw in node.keywords if kw.arg == "shell"]
            if not shell:
                continue
            found_call = True
            for keyword in shell:
                self.assertIsInstance(keyword.value, ast.Constant)
                self.assertIs(keyword.value.value, False)
        self.assertTrue(found_call, "the module should pass shell explicitly, not rely on a default")

    def test_every_subprocess_call_sets_a_timeout(self):
        for node in ast.walk(self.tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if name != "run":
                continue
            self.assertTrue(
                any(kw.arg == "timeout" for kw in node.keywords),
                "an unbounded probe can hang the whole pack",
            )

    def test_the_module_reaches_no_network(self):
        forbidden = {"socket", "urllib", "requests", "http", "smtplib", "ftplib"}
        imported = set()
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Import):
                imported.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        self.assertEqual(imported & forbidden, set())

    def test_the_module_evaluates_no_string_and_writes_no_file(self):
        called = set()
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Call):
                func = node.func
                called.add(func.attr if isinstance(func, ast.Attribute)
                           else getattr(func, "id", ""))
        self.assertEqual(called & {"eval", "exec", "system", "popen"}, set())
        self.assertEqual(called & {"write_text", "write_bytes", "mkdir", "unlink"}, set())


class PayloadHygiene(unittest.TestCase):
    def test_the_payload_answers_with_ok_and_a_three_valued_status(self):
        payload = smoke.smoke_status()
        self.assertIs(payload["ok"], True)
        self.assertIn(payload["status"], ("ready", "pending", "blocked"))

    def test_the_ten_safety_keys_hold(self):
        safety = smoke.smoke_status()["safety"]
        self.assertEqual(sorted(safety), sorted(SAFETY_KEYS))
        self.assertIs(safety["network_used"], False)
        self.assertIs(safety["credentials_used"], False)

    def test_no_absolute_user_path_reaches_the_payload(self):
        blob = json.dumps(smoke.smoke_status()) + json.dumps(smoke.descriptor_json())
        for pattern in ABSOLUTE_PATH_PATTERNS:
            with self.subTest(pattern=pattern.pattern):
                self.assertIsNone(pattern.search(blob), pattern.search(blob))

    def test_captured_output_is_bounded(self):
        for entry in smoke.smoke_status()["results"]:
            with self.subTest(backend=entry["backend_id"]):
                self.assertLessEqual(len(entry["output"]), smoke.MAX_OUTPUT_CHARS)

    def test_descriptor_does_not_claim_success_when_probes_are_disabled(self):
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = smoke.main(["--descriptor"])
        data = json.loads(buffer.getvalue())
        self.assertEqual((code, data["status"]), (1, "pending"))
        self.assertTrue(all(not row["runnable"] and row["method"] == "not probed"
                            for row in data["runnable_verified"].values()))

    def test_successful_descriptor_probes_each_target_only_once(self):
        def answer(backend):
            if backend in smoke.SMOKE_TARGETS:
                return smoke.SmokeResult(backend, smoke.RESULT_ANSWERED, True, output="1.2.3")
            return smoke.SmokeResult(backend, smoke.RESULT_SKIPPED, False, reason="unsupported")

        with mock.patch.object(smoke, "probing_enabled", return_value=True), \
                mock.patch.object(smoke, "probe", side_effect=answer) as probe:
            payload = smoke.descriptor_json()
        self.assertEqual(payload["status"], "ready")
        self.assertEqual(payload["scope"], "native_version_only")
        self.assertEqual(probe.call_count, len(smoke.SMOKE_TARGETS))

    def test_ready_requires_one_success_for_each_expected_backend(self):
        codex = smoke.SmokeResult("codex", smoke.RESULT_ANSWERED, True, output="1.2.3")
        claude = smoke.SmokeResult("claude_code", smoke.RESULT_ANSWERED, True, output="1.2.3")
        unknown = smoke.SmokeResult("unexpected", smoke.RESULT_ANSWERED, True, output="1.2.3")
        inconsistent = smoke.SmokeResult("claude_code", smoke.RESULT_SKIPPED, True)
        for label, results in (
            ("no observations", ()),
            ("one answer", (codex,)),
            ("duplicate answer", (codex, codex)),
            ("duplicate plus complete coverage", (codex, claude, codex)),
            ("unexpected answer", (codex, unknown)),
            ("unexpected plus complete coverage", (codex, claude, unknown)),
            ("runnable without answer", (codex, inconsistent)),
        ):
            with self.subTest(label=label), \
                    mock.patch.object(smoke, "probe_all", return_value=results), \
                    mock.patch.object(smoke, "probing_enabled", return_value=True):
                payload = smoke.smoke_status()
                self.assertEqual(payload["status"], "pending")
                self.assertTrue(payload["missing"])

    def test_the_cli_exit_code_follows_status(self):
        payload = smoke.smoke_status()
        expected = 0 if payload["status"] == "ready" else 1
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = smoke.main(["--json"])
        self.assertEqual(code, expected)
        self.assertIsInstance(json.loads(buffer.getvalue()), dict)


if __name__ == "__main__":
    unittest.main()
