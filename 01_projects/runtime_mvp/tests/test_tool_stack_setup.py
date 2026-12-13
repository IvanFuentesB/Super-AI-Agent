"""Tests for the Ghoti acceleration tool stack CLI and templates.

Proves the safe posture: status/check return JSON, install-safe dry-run does not
modify the system, MCP templates are all disabled and secret-free, repo intake
dry-run does not clone or execute, and the required docs exist.
"""

from __future__ import annotations

from contextlib import redirect_stdout
import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[3]
TOOL_STACK = REPO_ROOT / "03_scripts" / "tool_stack"
TEMPLATE_DIR = REPO_ROOT / "14_context" / "mcp_connectors" / "config_templates"
SKILLS_REGISTRY = REPO_ROOT / "14_context" / "tool_stack" / "skills_registry.json"

SECRET_MARKERS = ("api_key=", "apikey=", "authorization: bearer", "password=",
                  "secret=", "sk-ant-", "ghp_", "AKIA", "-----begin")
PRIVATE_PATHS = ("c:\\users\\", "c:/users/")


class CliFixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        stack = self.root / TOOL_STACK.relative_to(REPO_ROOT)
        stack.mkdir(parents=True)
        for script in TOOL_STACK.glob("*.py"):
            shutil.copyfile(script, stack / script.name)
        self.templates = self.root / TEMPLATE_DIR.relative_to(REPO_ROOT)
        shutil.copytree(TEMPLATE_DIR, self.templates)
        for path in (SKILLS_REGISTRY, REPO_ROOT / "14_context/tool_intake/tool_registry.json"):
            target = self.root / path.relative_to(REPO_ROOT)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)

        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.enterContext(patch.dict(os.environ, {"PATH": str(self.bin)}))
        self.process = self.enterContext(patch("subprocess.run", side_effect=AssertionError("unexpected probe")))
        self.enterContext(patch("subprocess.Popen", side_effect=AssertionError("unexpected child process")))
        # Import the real entry point with all helper paths rooted in this disposable checkout.
        self.enterContext(patch.object(sys, "path", [str(stack), *sys.path]))
        self.enterContext(patch.dict(sys.modules))
        for script in stack.glob("*.py"):
            sys.modules.pop(script.stem, None)
        import ghoti_tool_stack
        self.cli = ghoti_tool_stack
        self.assertEqual(self.cli.REPO_ROOT, self.root)

    def run_cli(self, *args: str) -> tuple[int, dict]:
        with redirect_stdout(io.StringIO()) as output:
            code = self.cli.main([*args, "--json"])
        return code, json.loads(output.getvalue())

    def inventory(self):
        return {p.relative_to(self.root): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                for p in self.root.rglob("*")}


class TestCli(CliFixture):
    def test_status_returns_json(self):
        code, payload = self.run_cli("--status")
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])
        for key in ("installed_safe_tools", "mcp_templates_ready", "skills_registered",
                    "registry_total", "priority_counts", "blocked_rejected_count"):
            self.assertIn(key, payload)
        self.assertIsNone(payload["safety"]["secrets_in_repo"])
        self.assertEqual(payload["safety"]["account_state"], "unknown")
        self.assertEqual(payload["safety"]["installed_tools_audit"], "unknown")
        self.assertFalse(payload["safety"]["live_account_actions"])
        self.assertTrue(payload["safety"]["all_mcp_templates_disabled"])

    def test_check_returns_json(self):
        code, payload = self.run_cli("--check")
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])
        self.assertIn("tools", payload)
        self.assertFalse(payload["safety"]["installs_performed"])

    def test_install_safe_dry_run_does_not_modify_system(self):
        code, payload = self.run_cli("--install-safe", "--dry-run")
        self.assertEqual(code, 0)
        self.assertFalse(payload["system_modified"])
        self.assertFalse(payload["safety"]["installs_performed"])
        self.assertFalse(payload["safety"]["unknown_repos_executed"])

    def test_repo_intake_dry_run_does_not_clone_or_execute(self):
        code, payload = self.run_cli("--repo-intake", "https://github.com/example/repo", "--dry-run")
        self.assertEqual(code, 0)
        self.assertFalse(payload["cloned"])
        self.assertFalse(payload["executed_anything"])

    def test_repo_intake_rejects_bad_target(self):
        code, result = self.run_cli("--repo-intake", "/etc/passwd", "--dry-run")
        self.assertEqual(code, 1)
        self.assertFalse(result["ok"])

    def test_passive_commands_do_not_write_or_probe_present_tools(self):
        for name in ("docker", "ollama", "git", "cargo"):
            tool = self.bin / (name + ".exe" if os.name == "nt" else name)
            tool.write_bytes(b"fixture only")
            tool.chmod(0o700)
        before = self.inventory()
        for args in (("--status",), ("--check",), ("--install-safe",), ("--install-safe", "--apply"),
                     ("--install-safe", "--dry-run"), ("--repo-intake", "example/repo", "--dry-run")):
            with self.subTest(args=args):
                code, payload = self.run_cli(*args)
                self.assertEqual(code, 0)
                self.process.assert_not_called()
                self.assertEqual(self.inventory(), before)
                if args == ("--check",):
                    for name in ("docker", "ollama", "git", "cargo"):
                        self.assertTrue(payload["tools"][name]["present"])
                        self.assertIsNone(payload["tools"][name]["version"])

    def test_dry_run_wins_over_explicit_writes_and_apply(self):
        before = self.inventory()
        for args in (("--status", "--write-snapshot"), ("--install-safe", "--apply", "--write-snapshot"),
                     ("--write-mcp-templates",), ("--write-skills-templates",),
                     ("--repo-intake", "example/repo", "--apply")):
            with self.subTest(args=args):
                code, payload = self.run_cli(*args, "--dry-run")
                self.assertEqual(code, 0)
                self.assertEqual(payload.get("mode", "dry-run"), "dry-run")
                self.process.assert_not_called()
                self.assertEqual(self.inventory(), before)

    def test_conflicting_primary_actions_fail_before_writing(self):
        before = self.inventory()
        for args in (("--status", "--write-mcp-templates"), ("--write-skills-templates", "--status"),
                     ("--status", "--install-safe", "--write-snapshot"), ("--status", "--check"),
                     ("--repo-intake", "example/repo", "--apply", "--status")):
            with self.subTest(args=args):
                code, payload = self.run_cli(*args)
                self.assertEqual(code, 2)
                self.assertFalse(payload["ok"])
                self.process.assert_not_called()
                self.assertEqual(self.inventory(), before)

    def test_explicit_snapshots_only_write_in_fixture(self):
        code, result = self.run_cli("--status", "--write-snapshot")
        self.assertEqual(code, 0)
        self.assertTrue(self.cli.STATUS_MD.is_file())
        self.assertTrue(self.cli.STATUS_JSON.is_file())
        self.assertEqual(result["skills_registered"], 44)
        self.assertIn("Skills registered: 44", self.cli.STATUS_MD.read_text(encoding="utf-8"))
        self.assertEqual(json.loads(self.cli.STATUS_JSON.read_bytes()), result)
        self.assertEqual(self.run_cli("--install-safe", "--write-snapshot")[0], 0)
        self.assertTrue(self.cli.install_safe_tools.INSTALLED.is_file())
        self.process.assert_not_called()

    def test_explicit_writers_still_work_in_fixture(self):
        (self.templates / "github.template.json").unlink()
        self.cli.SKILLS_REGISTRY.unlink()
        code, result = self.run_cli("--write-mcp-templates")
        self.assertEqual(code, 0)
        self.assertTrue(result["all_disabled"])
        self.assertTrue((self.templates / "github.template.json").is_file())
        self.assertEqual(self.run_cli("--write-skills-templates")[0], 0)
        self.assertTrue(self.cli.SKILLS_REGISTRY.is_file())
        self.process.assert_not_called()

    def test_template_evidence_fails_closed(self):
        template = self.templates / "github.template.json"
        original = template.read_text(encoding="utf-8")
        data = json.loads(original)
        cases = {
            "missing": None, "malformed": "{", "array": "[]",
            "duplicate key": original.replace('"enabled": false', '"enabled": true, "enabled": false'),
            "enabled": json.dumps({**data, "enabled": True}),
            "numeric false": json.dumps({**data, "enabled": 0}),
            "numeric true": json.dumps({**data, "manual_setup_required": 1}),
            "unsafe capability": json.dumps({**data, "allowed_capabilities": ["force_push"]}),
            "inline value": json.dumps({**data, "required_env_vars": ["UNEXPECTED=value"]}),
        }
        for label, bad in cases.items():
            if bad is None:
                template.unlink()
            else:
                template.write_text(bad, encoding="utf-8")
            for action in ("--status", "--check", "--install-safe"):
                with self.subTest(action=action, case=label):
                    code, payload = self.run_cli(action)
                    self.assertEqual(code, 1)
                    self.assertFalse(payload["ok"])
                    self.assertFalse(payload["safety"]["all_mcp_templates_disabled"])
                    self.assertEqual(payload["mcp_templates_ready"], 15)
        template.write_text(original, encoding="utf-8")
        (self.templates / "extra.template.json").write_text('{"enabled":true}', encoding="utf-8")
        code, payload = self.run_cli("--status", "--write-snapshot")
        self.assertEqual(code, 1)
        self.assertFalse(payload["safety"]["all_mcp_templates_disabled"])
        self.assertIn("verified disabled: False", self.cli.STATUS_MD.read_text(encoding="utf-8"))
        self.process.assert_not_called()


class TestSnapshotValidation(CliFixture):
    def setUp(self):
        super().setUp()
        self.installed = self.cli.install_safe_tools.INSTALLED
        self.outputs = (self.cli.STATUS_JSON, self.cli.STATUS_MD, self.installed)
        for path in self.outputs:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"previous snapshot")

    def assert_rejected_without_writes(self, action="--status"):
        before = self.inventory()
        code, payload = self.run_cli(action, "--write-snapshot")
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertTrue(payload["error"])
        self.assertEqual(self.inventory(), before)
        self.process.assert_not_called()

    def test_skill_counts_require_consistent_integer_metadata(self):
        path = self.cli.SKILLS_REGISTRY
        data = json.loads(path.read_bytes())
        self.assertEqual(sum(map(len, data["agents"].values())), 44)
        for key in ("skill_count", "agent_count"):
            for value in (None, str(data[key]), data[key] + 1, float(data[key]), True):
                with self.subTest(field=key, value=value):
                    changed = dict(data)
                    if value is None:
                        del changed[key]
                    else:
                        changed[key] = value
                    path.write_text(json.dumps(changed), encoding="utf-8")
                    self.assert_rejected_without_writes()

    def test_skill_arrays_and_ids_are_validated_before_counting(self):
        path = self.cli.SKILLS_REGISTRY
        data = json.loads(path.read_bytes())
        item = data["agents"]["codex"][0]
        data.update(agents={"codex": [item]}, skill_count=1, agent_count=1)
        path.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(self.run_cli("--status")[1]["skills_registered"], 1)
        for key, value in (("schema", "wrong"), ("ok", False), ("agent_count", True), ("skill_count", True)):
            with self.subTest(key=key):
                path.write_text(json.dumps({**data, key: value}), encoding="utf-8")
                self.assert_rejected_without_writes()
        for items in ([], {}, [None], [{}], [{**item, "id": " "}], [{**item, "id": 1}],
                      [{**item, "id": "../escape"}], [{**item, "agent": "other"}],
                      [{**item, "enabled": True}], [item, item]):
            with self.subTest(items=items):
                changed = {**data, "agents": {"codex": items}, "skill_count": len(items)}
                path.write_text(json.dumps(changed), encoding="utf-8")
                self.assert_rejected_without_writes()

    def test_bad_registry_inputs_return_json_and_preserve_both_reports(self):
        for path in (self.cli.SKILLS_REGISTRY, self.cli.REGISTRY):
            original = path.read_bytes()
            path.unlink()
            with self.subTest(registry=path.name, case="missing"):
                self.assert_rejected_without_writes()
            for bad in (b"{", b"[]", b"\xff", b'{"tools":[null]}', b'{"tools":[{"priority":[]}]}',
                        b'{"extra":NaN,' + original[1:], b'{"schema":"wrong",' + original[1:]):
                with self.subTest(registry=path.name, case=bad):
                    path.write_bytes(bad)
                    self.assert_rejected_without_writes()
            path.write_bytes(original)
        tools = json.loads(self.cli.REGISTRY.read_bytes())
        tools["tools"][0]["priority"] = []
        self.cli.REGISTRY.write_text(json.dumps(tools), encoding="utf-8")
        for action in ("--status", "--check", "--install-safe"):
            with self.subTest(action=action):
                self.assert_rejected_without_writes(action)

    def test_hardlinked_outputs_reject_the_whole_write(self):
        for target in self.outputs:
            with self.subTest(target=target.name):
                alias = self.root / "fixture-alias"
                alias.hardlink_to(target)
                try:
                    self.assertEqual(target.stat().st_nlink, 2)
                    self.assert_rejected_without_writes("--install-safe" if target == self.installed else "--status")
                    self.assertEqual(alias.read_bytes(), b"previous snapshot")
                finally:
                    alias.unlink()

    def test_directory_and_redirected_destinations_are_rejected_before_json(self):
        redirected = self.root / "other" / self.cli.STATUS_MD.name
        with patch.object(self.cli, "STATUS_MD", redirected):
            self.assert_rejected_without_writes()
        with patch.object(self.cli.install_safe_tools, "INSTALLED", self.root / self.installed.name):
            self.assert_rejected_without_writes("--install-safe")
        self.cli.STATUS_MD.unlink()
        self.cli.STATUS_MD.mkdir()
        self.assert_rejected_without_writes()

    def test_read_only_outputs_are_rejected_before_staging(self):
        for target in self.outputs:
            with self.subTest(target=target.name):
                mode = target.stat().st_mode
                target.chmod(stat.S_IREAD)
                try:
                    with patch.object(tempfile, "NamedTemporaryFile", wraps=tempfile.NamedTemporaryFile) as create:
                        self.assert_rejected_without_writes("--install-safe" if target == self.installed else "--status")
                        create.assert_not_called()
                finally:
                    target.chmod(mode)

    @unittest.skipUnless(os.name == "nt", "Windows delete sharing")
    def test_open_markdown_reader_blocks_both_reports_before_staging(self):
        with self.cli.STATUS_MD.open("rb") as reader:
            with patch.object(tempfile, "NamedTemporaryFile", wraps=tempfile.NamedTemporaryFile) as create:
                self.assert_rejected_without_writes()
                create.assert_not_called()
            self.assertEqual(reader.read(), b"previous snapshot")
        self.assertEqual(self.run_cli("--status", "--write-snapshot")[0], 0)

    def test_second_staging_failure_preserves_both_files_and_cleans_up(self):
        create = tempfile.NamedTemporaryFile
        before = self.inventory()

        def fail_second(**kwargs):
            if staged.call_count == 2:
                raise OSError("fixture")
            return create(**kwargs)

        with patch.object(tempfile, "NamedTemporaryFile", side_effect=fail_second) as staged:
            code, result = self.run_cli("--status", "--write-snapshot")
        self.assertEqual(staged.call_count, 2)
        self.assertEqual(code, 1)
        self.assertFalse(result["ok"])
        self.assertEqual(self.inventory().keys(), before.keys())
        for path in self.outputs:
            self.assertEqual(path.read_bytes(), b"previous snapshot")

    def test_all_snapshots_replace_existing_files_from_the_same_directory(self):
        with patch.object(os, "replace", wraps=os.replace) as replace:
            for action in ("--status", "--install-safe"):
                self.assertEqual(self.run_cli(action, "--write-snapshot")[0], 0)
        self.assertEqual(replace.call_count, 3)
        self.assertEqual({call.args[1] for call in replace.call_args_list}, set(self.outputs))
        for call in replace.call_args_list:
            source, target = call.args
            self.assertEqual(source.parent, target.parent)
            self.assertFalse(source.exists())
            self.assertNotEqual(target.read_bytes(), b"previous snapshot")

    def test_symlink_and_reparse_metadata_are_rejected_without_traversal(self):
        original = Path.lstat
        for target, mode, attributes in ((self.cli.STATUS_MD, stat.S_IFLNK, 0),
                                         (self.cli.STATUS_JSON.parent, stat.S_IFDIR, stat.FILE_ATTRIBUTE_REPARSE_POINT),
                                         (self.installed, stat.S_IFREG, stat.FILE_ATTRIBUTE_REPARSE_POINT)):
            def fixture_lstat(path):
                if path == target:
                    return SimpleNamespace(st_mode=mode, st_file_attributes=attributes, st_nlink=1)
                return original(path)

            with self.subTest(target=target.name), patch.object(Path, "lstat", fixture_lstat):
                self.assert_rejected_without_writes("--install-safe" if target == self.installed else "--status")


class TestMcpTemplates(unittest.TestCase):
    def test_templates_exist_and_all_disabled(self):
        templates = sorted(TEMPLATE_DIR.glob("*.template.json"))
        self.assertGreaterEqual(len(templates), 10)
        for t in templates:
            data = json.loads(t.read_text(encoding="utf-8"))
            self.assertFalse(data["enabled"], "%s must be disabled" % t.name)
            self.assertTrue(data["manual_setup_required"], t.name)
            for key in ("name", "purpose", "required_env_vars", "allowed_capabilities",
                        "blocked_capabilities", "safety_notes", "test_command"):
                self.assertIn(key, data, "%s missing %s" % (t.name, key))

    def test_templates_have_no_secrets(self):
        for t in TEMPLATE_DIR.glob("*.template.json"):
            low = t.read_text(encoding="utf-8").lower()
            for marker in SECRET_MARKERS:
                self.assertNotIn(marker, low, "%s in %s" % (marker, t.name))
            for p in PRIVATE_PATHS:
                self.assertNotIn(p, low, "%s in %s" % (p, t.name))


class TestSkillsRegistry(unittest.TestCase):
    def test_registry_loads_and_has_agents(self):
        data = json.loads(SKILLS_REGISTRY.read_text(encoding="utf-8"))
        self.assertTrue(data["ok"])
        self.assertGreaterEqual(data["agent_count"], 4)
        self.assertGreater(data["skill_count"], 0)
        self.assertFalse(data["safety"]["writes_user_global_skills"])
        for agent, items in data["agents"].items():
            for item in items:
                self.assertIn("manual_required", item)
                self.assertIn("next_action", item)
                self.assertFalse(item["enabled"])


class TestRustGuardIntegration(CliFixture):
    def setUp(self):
        super().setUp()
        self.binary = self.root / "rust/target/release" / ("tool_stack_guard.exe" if os.name == "nt" else "tool_stack_guard")
        self.binary.parent.mkdir(parents=True)
        self.binary.write_bytes(b"fixture only")
        self.pin = hashlib.sha256(self.binary.read_bytes()).hexdigest()
        self.report = {"checker": "tool_stack_guard", "ok": True, "fail_closed": True,
                       "blocker_count": 0, "finding_count": 0, "findings": [],
                       "fingerprints": {"registry": "1234567890abcdef", "mcp": "0123456789abcdef",
                                        "mcp_templates": "1111222233334444", "skills": "fedcba0987654321"},
                       "safety": {"network_used": False, "writes_files": False, "default_deny": True}}

    def test_present_guard_requires_explicit_pin_and_no_dry_run(self):
        for action in ("--check", "--status"):
            code, payload = self.run_cli(action)
            self.assertEqual(code, 0)
            self.assertEqual(payload["rust_tool_stack_guard"], "not_requested")
            code, payload = self.run_cli(action, "--guard-sha256", self.pin, "--dry-run")
            self.assertEqual(code, 0)
            self.assertEqual(payload["rust_tool_stack_guard"], "skipped_dry_run")
        self.process.assert_not_called()

    def test_wrong_malformed_or_missing_guard_fails_without_fallback(self):
        for pin in ("0" * 64, "invalid", ""):
            code, payload = self.run_cli("--status", "--guard-sha256", pin)
            self.assertEqual(code, 1)
            self.assertEqual(payload["rust_tool_stack_guard"], "failed")
        debug = self.binary.parent.parent / "debug" / self.binary.name
        debug.parent.mkdir()
        self.binary.rename(debug)
        code, payload = self.run_cli("--check", "--guard-sha256", self.pin)
        self.assertEqual(code, 1)
        self.assertEqual(payload["rust_tool_stack_guard"], "failed")
        self.process.assert_not_called()

    def test_pinned_guard_uses_only_fixed_binary_and_arguments(self):
        self.process.side_effect = None
        self.process.return_value = subprocess.CompletedProcess([], 0, json.dumps(self.report))
        code, payload = self.run_cli("--check", "--guard-sha256", self.pin)
        self.assertEqual(code, 0)
        self.assertEqual(payload["rust_tool_stack_guard"], "available")
        self.assertEqual(payload["rust_guard_detail"]["fingerprints"], self.report["fingerprints"])
        self.process.assert_called_once()
        self.assertEqual(self.process.call_args.args[0], [str(self.binary), "--check", "--json"])
        self.assertFalse(self.process.call_args.kwargs["shell"])
        self.assertEqual(Path(self.process.call_args.kwargs["cwd"]), self.root)

    def test_guard_failure_or_bad_report_fails_status_and_check(self):
        self.process.side_effect = None
        cases = ((2, json.dumps(self.report)), (0, "{"), (0, "[]"),
                 (0, json.dumps({**self.report, "fail_closed": False})),
                 (0, json.dumps({**self.report, "ok": False})),
                 (0, json.dumps({**self.report, "ok": "true"})),
                 (0, json.dumps({**self.report, "blocker_count": 1})),
                 (0, json.dumps({**self.report, "finding_count": 1,
                                 "findings": [{"severity": "blocker", "code": "duplicate_id"}]})))
        for action in ("--check", "--status"):
            for exit_code, stdout in cases:
                with self.subTest(action=action, exit_code=exit_code, stdout=stdout):
                    self.process.reset_mock()
                    self.process.return_value = subprocess.CompletedProcess([], exit_code, stdout)
                    code, payload = self.run_cli(action, "--guard-sha256", self.pin)
                    self.process.assert_called_once()
                    self.assertEqual(code, 1)
                    self.assertFalse(payload["ok"])
                    self.assertEqual(payload["rust_tool_stack_guard"], "failed")
                    self.assertEqual(payload["rust_guard_detail"]["returncode"], exit_code)

    def test_guard_timeout_fails_without_retry(self):
        self.process.side_effect = subprocess.TimeoutExpired("guard", 120)
        code, payload = self.run_cli("--check", "--guard-sha256", self.pin)
        self.assertEqual(code, 1)
        self.assertEqual(payload["rust_tool_stack_guard"], "failed")
        self.process.assert_called_once()

    def test_guard_requires_exact_fingerprints_and_consistent_safety(self):
        self.process.side_effect = None
        fingerprints = self.report["fingerprints"]
        safety = self.report["safety"]
        invalid = [
            {"fingerprints": {}}, {"fingerprints": {**fingerprints, "extra": "f" * 16}},
            {"safety": {}}, {"safety": None},
        ]
        for key in fingerprints:
            invalid.append({"fingerprints": {k: v for k, v in fingerprints.items() if k != key}})
        for value in ("A" * 16, "g" * 16, "a" * 15, "a" * 17, 1234567890123456, None):
            invalid.append({"fingerprints": {**fingerprints, "skills": value}})
        for key, value in safety.items():
            invalid.append({"safety": {**safety, key: not value}})
            invalid.append({"safety": {**safety, key: int(value)}})
        for fields in invalid:
            with self.subTest(fields=fields):
                self.process.return_value = subprocess.CompletedProcess([], 0, json.dumps({**self.report, **fields}))
                code, payload = self.run_cli("--check", "--guard-sha256", self.pin)
                self.assertEqual(code, 1)
                self.assertFalse(payload["ok"])
                self.assertEqual(payload["rust_tool_stack_guard"], "failed")


class TestDocsExist(unittest.TestCase):
    def test_required_docs_present(self):
        for rel in ("docs/GHOTI_MCP_SETUP_GUIDE.md",
                    "docs/GHOTI_AGENT_SKILLS_SETUP.md",
                    "docs/GHOTI_REPO_INTAKE_SAFETY.md",
                    "03_scripts/tool_stack/README.md"):
            self.assertTrue((REPO_ROOT / rel).is_file(), "missing %s" % rel)


if __name__ == "__main__":
    unittest.main()
