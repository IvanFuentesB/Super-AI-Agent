"""Safe installer planner for package-managed dev basics.

Conservative by design: it NEVER installs unknown repos and NEVER starts
services. Even with --apply it only reports manual steps unless a known-safe
package manager + command is available; this build defaults to manual-report so
nothing mutates the system unexpectedly. check_only tools (docker, ollama) are
never installed here - presence is only reported.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_tool_stack  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
INSTALLED = REPO_ROOT / "14_context" / "tool_stack" / "installed_tools.json"
STATUS_DIR = REPO_ROOT / "14_context" / "operator_reports" / "generated"
STATUS_JSON = STATUS_DIR / "acceleration_stack_status.json"
STATUS_MD = STATUS_DIR / "acceleration_stack_status.md"
_SNAPSHOT_TARGETS = ({INSTALLED}, {STATUS_JSON, STATUS_MD})

# Documented manual install hints per OS family. We report these; we do not run
# them automatically (winget/choco/apt invocations are left to the human).
INSTALL_HINTS = {
    "git": "winget install Git.Git  |  https://git-scm.com",
    "gh": "winget install GitHub.cli  |  https://cli.github.com",
    "node": "winget install OpenJS.NodeJS.LTS  |  https://nodejs.org",
    "npm": "ships with Node.js (install node)",
    "python": "winget install Python.Python.3.11  |  https://python.org",
    "cargo": "rustup (https://rustup.rs) installs cargo + rustc",
    "rustc": "rustup (https://rustup.rs) installs cargo + rustc",
    "docker": "check-only: install Docker Desktop manually if needed; do not auto-start",
    "ollama": "check-only: https://ollama.com if local models are wanted",
}


def plan(apply: bool = False) -> dict:
    detected = check_tool_stack.check_local_basics()
    actions = []
    for name, info in sorted(detected["tools"].items()):
        if info["present"]:
            actions.append({"tool": name, "action": "already_present",
                            "version": info["version"], "applied": False})
        elif info["check_only"]:
            actions.append({"tool": name, "action": "manual_check_only",
                            "hint": INSTALL_HINTS[name], "applied": False})
        else:
            # Missing, installable basic: we REPORT the manual command. We do not
            # execute it - safer and portable across machines.
            actions.append({"tool": name, "action": "manual_install_recommended",
                            "hint": INSTALL_HINTS[name], "applied": False})
    payload = {
        "ok": True,
        "action": "install-safe",
        "mode": "apply" if apply else "dry-run",
        "system_modified": False,
        "note": ("Apply mode still reports manual steps for missing tools: this "
                 "stack never auto-installs to avoid surprising system changes. "
                 "Run the printed hints yourself."),
        "actions": actions,
        "present": detected["present"],
        "missing": detected["missing"],
        "safety": {"installs_performed": False, "services_started": False,
                   "unknown_repos_executed": False, "network_used": False},
    }
    return payload


def _check_replaceable(path: Path, info: os.stat_result) -> None:
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("expected a regular snapshot file with one link")
    if not info.st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH) or not os.access(path, os.W_OK):
        raise PermissionError("read-only snapshot")
    if os.name == "nt":
        import _winapi

        # A reader can permit writes but deny the DELETE access needed by os.replace.
        delete_access = 0x00010000
        share_read_write_delete = 0x7
        open_reparse_point = 0x00200000
        handle = _winapi.CreateFile(str(path), _winapi.GENERIC_WRITE | delete_access,
                                    share_read_write_delete, 0, _winapi.OPEN_EXISTING, open_reparse_point, 0)
        _winapi.CloseHandle(handle)


def write_snapshots(contents: dict[Path, str]) -> None:
    """Preflight the whole request, then replace each file from its own directory."""
    if set(contents) not in _SNAPSHOT_TARGETS:
        raise ValueError("unexpected snapshot destination")
    folder = next(iter(contents)).parent
    parents = [p for p in reversed(folder.parents) if p.is_relative_to(REPO_ROOT)]

    def preflight() -> None:
        for path in (*parents, folder, *contents):
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise ValueError("snapshot reparse point")
            if path in contents:
                _check_replaceable(path, info)
            elif not stat.S_ISDIR(info.st_mode):
                raise ValueError("invalid snapshot parent")

    preflight()
    encoded = {path: text.encode("utf-8") for path, text in contents.items()}
    folder.mkdir(parents=True, exist_ok=True)
    pending = {}
    try:
        for path, body in encoded.items():
            with tempfile.NamedTemporaryFile(dir=folder, delete=False) as output:
                pending[path] = Path(output.name)
                output.write(body)
        preflight()
        for path in contents:
            os.replace(pending[path], path)
            del pending[path]
    finally:
        for path in pending.values():
            path.unlink(missing_ok=True)


def write_installed_snapshot() -> str:
    detected = check_tool_stack.check_local_basics()
    snapshot = {"schema": "ghoti_installed_tools/1",
                "tools": detected["tools"], "present": detected["present"],
                "missing": detected["missing"],
                "safety": {"installs_performed": False}}
    write_snapshots({INSTALLED: json.dumps(snapshot, indent=2) + "\n"})
    return INSTALLED.relative_to(REPO_ROOT).as_posix()


if __name__ == "__main__":
    print(json.dumps(plan("--apply" in sys.argv), indent=2))
