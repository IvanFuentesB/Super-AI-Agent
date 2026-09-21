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
import sys
import unittest
from pathlib import Path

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
