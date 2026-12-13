"""Ghoti acceleration tool stack - one CLI to check/install-safe/template/intake.

Composes the helper modules: detection (check_tool_stack), safe install planning
(install_safe_tools), MCP templates (mcp_config_writer), skills registry
(skills_config_writer), and repo intake (repo_intake). Status, checks and
install planning are passive by default.

Usage:
  python 03_scripts/tool_stack/ghoti_tool_stack.py --status --json
  python 03_scripts/tool_stack/ghoti_tool_stack.py --status --write-snapshot --json
  python 03_scripts/tool_stack/ghoti_tool_stack.py --check --json
  python 03_scripts/tool_stack/ghoti_tool_stack.py --check --guard-sha256 SHA256 --json
  python 03_scripts/tool_stack/ghoti_tool_stack.py --install-safe --dry-run --json
  python 03_scripts/tool_stack/ghoti_tool_stack.py --install-safe --apply --json
  python 03_scripts/tool_stack/ghoti_tool_stack.py --write-mcp-templates --json
  python 03_scripts/tool_stack/ghoti_tool_stack.py --write-skills-templates --json
  python 03_scripts/tool_stack/ghoti_tool_stack.py --repo-intake [REPO] --dry-run --json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if __name__ == "__main__":
    sys.dont_write_bytecode = True
sys.path.insert(0, str(SCRIPT_DIR))

import check_tool_stack  # noqa: E402
import install_safe_tools  # noqa: E402
import mcp_config_writer  # noqa: E402
import skills_config_writer  # noqa: E402
import repo_intake  # noqa: E402

REPO_ROOT = SCRIPT_DIR.parents[1]
REGISTRY = REPO_ROOT / "14_context" / "tool_intake" / "tool_registry.json"
RUST_GUARD = REPO_ROOT / "rust" / "target" / "release" / (
    "tool_stack_guard.exe" if sys.platform == "win32" else "tool_stack_guard"
)
TEMPLATE_DIR = REPO_ROOT / "14_context" / "mcp_connectors" / "config_templates"
SKILLS_REGISTRY = REPO_ROOT / "14_context" / "tool_stack" / "skills_registry.json"
STATUS_MD = install_safe_tools.STATUS_MD
STATUS_JSON = install_safe_tools.STATUS_JSON


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _unique_object(pairs: list) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON key")
    return obj


def _read_registry(path: Path, schema: str) -> dict:
    def reject_constant(value: str) -> None:
        raise ValueError("non-finite registry number")

    if not path.is_file() or path.resolve(strict=True) != path:
        raise ValueError("invalid registry path")
    data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_object,
                      parse_constant=reject_constant)
    if not isinstance(data, dict) or data.get("schema") != schema:
        raise ValueError("invalid registry schema")
    return data


def _skill_count() -> int:
    data = _read_registry(SKILLS_REGISTRY, "ghoti_skills_registry/1")
    agents, safety = data.get("agents"), data.get("safety")
    if (data.get("ok") is not True or not isinstance(agents, dict) or not agents
            or type(data.get("agent_count")) is not int or data["agent_count"] != len(agents)
            or not isinstance(safety, dict) or safety.get("writes_user_global_skills") is not False
            or safety.get("secrets") is not False):
        raise ValueError("invalid skills registry metadata")
    total = 0
    for agent, records in agents.items():
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", agent) or not isinstance(records, list) or not records:
            raise ValueError("invalid agent skills")
        ids = set()
        for record in records:
            if not isinstance(record, dict):
                raise ValueError("invalid skill record")
            skill_id = record.get("id")
            manual = record.get("manual_required")
            status = "manual_install_documented" if manual else "available_in_repo_workflow"
            if (not isinstance(skill_id, str)
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)*", skill_id)
                    or skill_id in ids or record.get("agent") != agent or record.get("enabled") is not False
                    or type(manual) is not bool or record.get("status") != status
                    or not isinstance(record.get("next_action"), str) or not record["next_action"].strip()):
                raise ValueError("invalid skill record")
            ids.add(skill_id)
        total += len(records)
    if type(data.get("skill_count")) is not int or data["skill_count"] != total:
        raise ValueError("invalid skill count")
    return total


def _template_evidence() -> tuple[int, bool]:
    expected = {c["id"] + ".template.json": c for c in mcp_config_writer.CONNECTORS}
    try:
        if TEMPLATE_DIR.resolve(strict=True) != TEMPLATE_DIR:
            return 0, False
        names = {p.name for p in TEMPLATE_DIR.iterdir() if p.suffix.lower() == ".json"}
    except (OSError, RuntimeError):
        return 0, False
    ready = 0
    for name, connector in expected.items():
        path = TEMPLATE_DIR / name
        try:
            if path.is_symlink() or not path.is_file():
                continue
            data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_object)
        except (OSError, ValueError, RecursionError):
            continue
        # Python considers numeric 0/1 equal to booleans. Require literal JSON flags.
        if (data == mcp_config_writer._template(connector) and data["enabled"] is False
                and data["manual_setup_required"] is True):
            ready += 1
    return ready, bool(expected) and names == expected.keys() and ready == len(expected)


def _valid_guard_evidence(report: dict) -> bool:
    fingerprints = report.get("fingerprints")
    if not isinstance(fingerprints, dict) or set(fingerprints) != {"registry", "mcp", "mcp_templates", "skills"}:
        return False
    if not all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{16}", value)
               for value in fingerprints.values()):
        return False
    safety = report.get("safety")
    return (isinstance(safety, dict) and safety.get("network_used") is False
            and safety.get("writes_files") is False and safety.get("default_deny") is True)


def _run_rust_guard(sha256: str | None, dry_run: bool) -> dict:
    if sha256 is None:
        return {"status": "not_requested"}
    if dry_run:
        return {"status": "skipped_dry_run"}
    if not re.fullmatch(r"[a-fA-F0-9]{64}", sha256):
        return {"status": "failed", "message": "Invalid Guard SHA256"}
    try:
        if RUST_GUARD.resolve(strict=True) != RUST_GUARD or not RUST_GUARD.is_file():
            return {"status": "failed", "message": "Expected a regular local release binary"}
        with RUST_GUARD.open("rb") as binary:
            if hashlib.file_digest(binary, "sha256").hexdigest() != sha256.lower():
                return {"status": "failed", "message": "Guard SHA256 mismatch"}
        proc = subprocess.run([str(RUST_GUARD), "--check", "--json"], cwd=str(REPO_ROOT),
                              capture_output=True, timeout=120, shell=False)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return {"status": "failed", "message": "Guard unavailable or execution failed"}

    detail = {"status": "failed", "returncode": proc.returncode, "used_binary": True}
    try:
        report = json.loads(proc.stdout, object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        return detail
    if not isinstance(report, dict) or report.get("checker") != "tool_stack_guard":
        return detail
    blockers, count = report.get("blocker_count"), report.get("finding_count")
    findings = report.get("findings")
    if (type(blockers) is not int or type(count) is not int or not 0 <= blockers <= count
            or not isinstance(findings, list) or len(findings) != count or not _valid_guard_evidence(report)):
        return detail
    if (proc.returncode == 0 and report.get("ok") is True and report.get("fail_closed") is True
            and blockers == 0 and all(isinstance(f, dict) and f.get("severity") == "warning" for f in findings)):
        detail["status"] = "available"
    detail.update(blocker_count=blockers, finding_count=count, fingerprints=report["fingerprints"])
    return detail


def _validate(payload: dict, guard_sha256: str | None = None, dry_run: bool = False) -> dict:
    payload["generated_at"] = _now()
    try:
        skills = _skill_count()
        counts = _registry_counts()
    except (OSError, ValueError, RuntimeError):
        payload.update(ok=False, error="Invalid or unreadable skills or tool registry")
        return payload
    if payload["action"] == "status":
        payload.update(counts, skills_registered=skills)
    ready, disabled = _template_evidence()
    guard = _run_rust_guard(guard_sha256, dry_run)
    payload["mcp_templates_ready"] = ready
    payload["safety"]["all_mcp_templates_disabled"] = disabled
    payload["rust_tool_stack_guard"] = guard["status"]
    payload["rust_guard_detail"] = guard
    payload["ok"] = payload["ok"] and disabled and guard["status"] in ("available", "not_requested", "skipped_dry_run")
    return payload


def cmd_check(*, guard_sha256: str | None = None, dry_run: bool = False) -> dict:
    payload = check_tool_stack.check_local_basics()
    payload["action"] = "check"
    return _validate(payload, guard_sha256, dry_run)


def cmd_install_safe(apply: bool, *, write: bool = False) -> dict:
    payload = install_safe_tools.plan(apply=apply)
    payload["safety"].update(check_tool_stack.AUDIT_STATE, live_account_actions=False)
    _validate(payload)
    if write and payload["ok"]:
        try:
            payload["snapshot"] = install_safe_tools.write_installed_snapshot()
        except (OSError, ValueError):
            payload.update(ok=False, error="Cannot safely write installed tools snapshot")
    return payload


def cmd_write_mcp_templates() -> dict:
    payload = mcp_config_writer.write_templates()
    payload["count"], payload["all_disabled"] = _template_evidence()
    payload["ok"] = payload["ok"] and payload["all_disabled"]
    payload["generated_at"] = _now()
    return payload


def cmd_write_skills_templates() -> dict:
    payload = skills_config_writer.write_registry()
    payload["generated_at"] = _now()
    return payload


def cmd_repo_intake(repo: str | None, apply: bool) -> dict:
    if not repo:
        return {"ok": True, "action": "repo-intake", "mode": "apply" if apply else "dry-run",
                "cloned": False, "executed_anything": False,
                "message": "No repo given. Dry-run never clones; pass a repo url/name and "
                           "--apply to shallow-clone into the gitignored sandbox for inspection.",
                "generated_at": _now()}
    payload = repo_intake.intake(repo, apply=apply)
    payload["generated_at"] = _now()
    return payload


def _registry_counts() -> dict:
    tools = _read_registry(REGISTRY, "ghoti_tool_registry/1").get("tools")
    if not isinstance(tools, list) or not tools:
        raise ValueError("missing tool records")
    priorities = dict.fromkeys(("P0", "P1", "P2", "defer", "reject"), 0)
    for tool in tools:
        if (not isinstance(tool, dict) or not isinstance(tool.get("priority"), str)
                or tool["priority"] not in priorities or type(tool.get("source_needed")) is not bool
                or any(not isinstance(tool.get(key), str) or not tool[key].strip()
                       for key in ("id", "status", "implementation_type"))):
            raise ValueError("invalid tool record")
        priorities[tool["priority"]] += 1
    return {
        "registry_total": len(tools),
        "priority_counts": priorities,
        "source_needed_count": sum(t["source_needed"] for t in tools),
        "manual_setup_required_count": sum(t["status"] in ("needs_source", "candidate") or t["source_needed"]
                                           for t in tools),
        "blocked_rejected_count": priorities["reject"],
        "repo_intake_queue_count": sum(t["implementation_type"] == "inspect_first" for t in tools),
    }


def cmd_status(write: bool = False, *, guard_sha256: str | None = None, dry_run: bool = False) -> dict:
    detected = check_tool_stack.check_local_basics()
    payload = {
        "ok": detected["ok"],
        "action": "status",
        "product": "Ghoti Acceleration Tool Stack",
        "installed_safe_tools": detected["present"],
        "installed_count": detected["present_count"],
        "missing_tools": detected["missing"],
        "missing_count": detected["missing_count"],
        "safety": detected["safety"],
    }
    _validate(payload, guard_sha256, dry_run)
    if write and not dry_run and "error" not in payload:
        try:
            _write_status(payload)
        except (OSError, ValueError):
            payload.update(ok=False, error="Cannot safely write status snapshots")
    return payload


def _write_status(payload: dict) -> None:
    lines = [
        "# Ghoti Acceleration Stack - Status", "",
        "Generated: %s" % payload["generated_at"], "",
        "- Overall check: %s" % payload["ok"],
        "- Tools found on PATH (%d): %s" % (payload["installed_count"],
                                            ", ".join(payload["installed_safe_tools"])),
        "- Missing (%d): %s" % (payload["missing_count"], ", ".join(payload["missing_tools"]) or "none"),
        "- Verified MCP templates: %d" % payload["mcp_templates_ready"],
        "- All shipped templates verified disabled: %s" % payload["safety"]["all_mcp_templates_disabled"],
        "- Rust Guard: %s" % payload["rust_tool_stack_guard"],
        "- Skills registered: %d" % payload["skills_registered"],
        "- Registry total: %d" % payload["registry_total"],
        "- Priorities: P0=%d P1=%d P2=%d defer=%d reject=%d" % (
            payload["priority_counts"]["P0"], payload["priority_counts"]["P1"],
            payload["priority_counts"]["P2"], payload["priority_counts"]["defer"],
            payload["priority_counts"]["reject"]),
        "- Manual setup required: %d" % payload["manual_setup_required_count"],
        "- Repo intake queue (inspect_first): %d" % payload["repo_intake_queue_count"],
        "", "Tool versions, installed tool safety, account state and repository secret status are unknown.", "",
    ]
    install_safe_tools.write_snapshots({
        STATUS_JSON: json.dumps(payload, indent=2, allow_nan=False) + "\n",
        STATUS_MD: "\n".join(lines),
    })


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Ghoti acceleration tool stack CLI.",
                                     allow_abbrev=False, exit_on_error=False)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--status", action="store_true")
    actions.add_argument("--check", action="store_true")
    actions.add_argument("--install-safe", action="store_true")
    actions.add_argument("--write-mcp-templates", action="store_true")
    actions.add_argument("--write-skills-templates", action="store_true")
    actions.add_argument("--repo-intake", nargs="?", const="", metavar="REPO")
    parser.add_argument("--dry-run", action="store_true", default=False)
    parser.add_argument("--apply", action="store_true", default=False)
    parser.add_argument("--write-snapshot", action="store_true", help="Persist status or install inventory")
    parser.add_argument("--guard-sha256", metavar="SHA256", nargs="?", const="",
                        help="Run the pinned release Guard for status or check")
    parser.add_argument("--json", action="store_true", dest="as_json")
    argv = sys.argv[1:] if argv is None else argv
    try:
        args = parser.parse_args(argv)
    except argparse.ArgumentError as error:
        if "--json" in argv:
            print(json.dumps({"ok": False, "error": str(error)}))
            return 2
        parser.error(str(error))

    apply = args.apply and not args.dry_run
    write = args.write_snapshot and not args.dry_run
    if args.guard_sha256 is not None and not (args.check or args.status):
        payload = {"ok": False, "error": "--guard-sha256 requires --status or --check"}
    elif args.check:
        payload = cmd_check(guard_sha256=args.guard_sha256, dry_run=args.dry_run)
    elif args.install_safe:
        payload = cmd_install_safe(apply=apply, write=write)
    elif args.dry_run and (args.write_mcp_templates or args.write_skills_templates):
        action = "write-mcp-templates" if args.write_mcp_templates else "write-skills-templates"
        payload = {"ok": True, "action": action, "mode": "dry-run", "written": False}
    elif args.write_mcp_templates:
        payload = cmd_write_mcp_templates()
    elif args.write_skills_templates:
        payload = cmd_write_skills_templates()
    elif args.repo_intake is not None:
        payload = cmd_repo_intake(args.repo_intake or None, apply=apply)
    elif args.status:
        payload = cmd_status(write=write, guard_sha256=args.guard_sha256, dry_run=args.dry_run)
    else:
        parser.print_help()
        return 2

    if args.as_json:
        print(json.dumps(payload, indent=2))
    else:
        print("Ghoti tool stack - %s: ok=%s" % (payload.get("action"), payload.get("ok")))
    return 0 if payload.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
