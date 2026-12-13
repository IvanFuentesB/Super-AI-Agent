#!/usr/bin/env python3
"""Check the two supported Windows npm installations using only --version.

An exact banner confirms that the installed CLI can answer a version query.
It gives no evidence of login, account entitlement or permission to start work.
Only use this with trusted local installations. Path checks reject redirects but
cannot authenticate a binary or prevent a trusted program's own side effects.

Set GHOTI_PACK_NO_SMOKE=1 to disable launching. Missing, disabled, or unverified
tools yield pending and exit 1 in both JSON formats.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import stat
import subprocess  # noqa: S404 - fixed argv, resolved path, no shell; see the module docstring
from dataclasses import dataclass, asdict
from pathlib import Path

SMOKE_SCHEMA = "ghoti_pack_smoke/1"
MODE = "probe_read_only"

STATUS_READY = "ready"
STATUS_PENDING = "pending"

HOME = Path.home()

DISABLE_ENV_VAR = "GHOTI_PACK_NO_SMOKE"
TRUE_VALUES = frozenset({"1", "true", "yes", "on"})

# Seconds. A version flag that has not answered by now is not going to, and waiting longer only
# delays the honest answer.
PROBE_TIMEOUT_SECONDS = 25.0
MAX_OUTPUT_CHARS = 200
NPM_MODULES = Path("AppData/Roaming/npm/node_modules")
VERSION = r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"

# The only things this module may run, and the only arguments it may pass. A backend absent from
# this mapping is never probed, whatever a caller asks for.
SMOKE_TARGETS = {
    "codex": {
        "native_path": Path(
            "@openai/codex/node_modules/@openai/codex-win32-x64/"
            "vendor/x86_64-pc-windows-msvc/bin/codex.exe"
        ),
        "banner": re.compile(rf"codex-cli ({VERSION})(?:\r?\n)?"),
        "argv": ("--version",),
        "why_harmless": "prints a version string; starts no session and opens no project",
    },
    "claude_code": {
        "native_path": Path("@anthropic-ai/claude-code/bin/claude.exe"),
        "banner": re.compile(rf"({VERSION}) \(Claude Code\)(?:\r?\n)?"),
        "argv": ("--version",),
        "why_harmless": "prints a version string; starts no session and opens no project",
    },
}

# Reasons describe the version-probe policy only. Never publish host inventory.
NOT_PROBED = {
    "opencode": "outside the supported version checks",
    "openhands": "outside the supported version checks",
    "deepseek_harness": "outside the supported version checks",
    "ghoti_local": "covered by the local runtime tests",
}

RESULT_ANSWERED = "answered"
RESULT_RAN_NONZERO = "ran_nonzero_exit"
RESULT_INVALID_BANNER = "invalid_version_banner"
RESULT_NOT_FOUND = "launcher_not_found"
RESULT_TIMEOUT = "timed_out"
RESULT_ERROR = "could_not_run"
RESULT_SKIPPED = "skipped"

# These outcomes follow an attempt to invoke subprocess.run, including a failed start.
ATTEMPTED_RESULTS = frozenset({
    RESULT_ANSWERED, RESULT_RAN_NONZERO, RESULT_INVALID_BANNER, RESULT_TIMEOUT, RESULT_ERROR,
})


@dataclass(frozen=True)
class SmokeResult:
    """One probe. `runnable` is true only when the backend answered."""

    backend_id: str
    result: str
    runnable: bool
    output: str = ""
    exit_code: int | None = None
    launcher_name: str = ""
    reason: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def probing_enabled() -> bool:
    """Read the opt-out every call. A cached flag outlives the decision that set it."""
    return (os.environ.get(DISABLE_ENV_VAR, "") or "").strip().lower() not in TRUE_VALUES


def _resolve_launcher(native_path: Path) -> Path | None:
    """Check the fixed local Windows path and refuse redirects at every component."""
    if os.name != "nt" or not HOME.is_absolute() or len(HOME.drive) != 2 or ".." in HOME.parts:
        return None

    launcher = HOME / NPM_MODULES / native_path
    try:
        for directory in reversed(launcher.parents):
            info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                return None

        info = launcher.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return None

        # Reject obvious non-executables before handing the file to the Windows loader.
        with launcher.open("rb") as binary:
            header = binary.read(64)
            if len(header) != 64 or header[:2] != b"MZ":
                return None
            binary.seek(int.from_bytes(header[60:64], "little"))
            if binary.read(4) != b"PE\x00\x00":
                return None
    except OSError:
        return None

    return launcher


def probe(backend_id: str) -> SmokeResult:
    """Run one allowlisted backend's version flag and report what happened."""
    target = SMOKE_TARGETS.get(backend_id)
    if target is None:
        return SmokeResult(
            backend_id, RESULT_SKIPPED, False,
            reason=NOT_PROBED.get(backend_id, "not an allowlisted smoke target"),
        )
    if not probing_enabled():
        return SmokeResult(
            backend_id, RESULT_SKIPPED, False,
            reason=f"probing is disabled by {DISABLE_ENV_VAR}",
        )

    launcher = _resolve_launcher(target["native_path"])
    if launcher is None:
        return SmokeResult(
            backend_id, RESULT_NOT_FOUND, False,
            reason="no eligible native launcher was found",
        )

    command = [str(launcher), *target["argv"]]
    # Windows may need SystemRoot for process startup. Omit profile and application variables.
    system_root = os.environ.get("SystemRoot")
    env = {"SystemRoot": system_root} if system_root else {}
    try:
        completed = subprocess.run(  # noqa: S603 - allowlisted argv, resolved path, shell=False
            command,
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=launcher.parent,
            env=env,
            timeout=PROBE_TIMEOUT_SECONDS,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return SmokeResult(
            backend_id, RESULT_TIMEOUT, False, launcher_name=launcher.name,
            reason=f"no answer within {PROBE_TIMEOUT_SECONDS:.0f}s",
        )
    except OSError:
        return SmokeResult(
            backend_id, RESULT_ERROR, False, launcher_name=launcher.name,
            reason="could not start the native version probe",
        )

    if completed.returncode != 0:
        return SmokeResult(
            backend_id, RESULT_RAN_NONZERO, False, exit_code=completed.returncode,
            launcher_name=launcher.name, reason=f"version probe exited with code {completed.returncode}",
        )

    stdout = completed.stdout or ""
    if not completed.stderr and len(stdout) <= MAX_OUTPUT_CHARS:
        banner = target["banner"].fullmatch(stdout)
        if banner:
            return SmokeResult(
                backend_id, RESULT_ANSWERED, True, output=banner[1], exit_code=0,
                launcher_name=launcher.name,
            )

    return SmokeResult(
        backend_id, RESULT_INVALID_BANNER, False, exit_code=0, launcher_name=launcher.name,
        reason="expected one native version banner on stdout and empty stderr",
    )


def probe_all() -> tuple[SmokeResult, ...]:
    """Every allowlisted target, plus an explicit skip for each backend deliberately not probed."""
    results = [probe(backend_id) for backend_id in sorted(SMOKE_TARGETS)]
    results.extend(
        SmokeResult(backend_id, RESULT_SKIPPED, False, reason=reason)
        for backend_id, reason in sorted(NOT_PROBED.items())
    )
    return tuple(results)


def smoke_status() -> dict:
    """Which backends answered, which were not asked, and why."""
    results = probe_all()
    targets = sorted(SMOKE_TARGETS)
    observations = [r for r in results if r.result != RESULT_SKIPPED or r.backend_id not in NOT_PROBED]
    opt_out_observed = any(
        r.result == RESULT_SKIPPED and r.backend_id in SMOKE_TARGETS for r in observations
    )

    runnable: list[str] = []
    missing: list[str] = []
    if opt_out_observed:
        missing.append(f"probing was disabled by {DISABLE_ENV_VAR} for an allowlisted backend")
    for result in observations:
        if result.result == RESULT_ANSWERED and result.runnable:
            runnable.append(result.backend_id)
        elif result.result != RESULT_SKIPPED:
            missing.append(f"{result.backend_id} did not answer: {result.reason}")
    if sorted(r.backend_id for r in observations) != targets:
        missing.append("expected exactly one probe result for each allowlisted backend")

    return {
        "schema": SMOKE_SCHEMA,
        "ok": True,
        "status": STATUS_READY if not missing else STATUS_PENDING,
        "mode": MODE,
        "probing_enabled": not opt_out_observed,
        "disable_env_var": DISABLE_ENV_VAR,
        "results": [r.to_dict() for r in results],
        "targets_allowlisted": targets,
        "backends_probed": sum(r.result in ATTEMPTED_RESULTS for r in observations),
        "backends_runnable": runnable,
        "runnable_count": len(runnable),
        "not_probed": dict(sorted(NOT_PROBED.items())),
        "probe_timeout_seconds": PROBE_TIMEOUT_SECONDS,
        "arguments_accepted_from_caller": False,
        "shell_used": False,
        "network_reached": False,
        "safe_for_agent_use": False,  # Version evidence cannot grant execution authority.
        "scope": "native_version_only",
        "missing": missing,
        "blockers": [],
        "refusals": [
            "The probe accepts only fixed native paths and a version request.",
            "Unexpected output, stderr or a nonzero exit is never reported as a version.",
        ],
        "notes": [
            "Ready means both programs answered --version. Check login and approval separately.",
            "Safety fields describe the probe's requests. They do not attest child isolation.",
        ],
        "warnings": [],
        "safety": {
            "local_only": True,
            "network_used": False,
            "scraping_used": False,
            "browser_used": False,
            "account_actions_used": False,
            "messages_sent": 0,
            "content_posted": 0,
            "payments_or_ad_spend_used": False,
            "credentials_used": False,
            "human_review_required": True,
        },
    }


def descriptor_json() -> dict:
    """Summarize the same single observation used for CLI readiness."""
    status = smoke_status()
    return {
        "schema": SMOKE_SCHEMA,
        "generated_by": "ghoti_pack.smoke",
        "scope": status["scope"],
        "status": status["status"],
        "runnable_verified": {
            item["backend_id"]: {
                "runnable": item["runnable"],
                "evidence": item["output"] or item["reason"],
                "method": "version flag" if item["result"] in ATTEMPTED_RESULTS else "not probed",
            }
            for item in status["results"]
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--descriptor", action="store_true",
                        help="Print a compact per-backend readiness summary.")
    parser.add_argument("--json", action="store_true", help="Print JSON. The only output format.")
    args = parser.parse_args(argv)
    payload = descriptor_json() if args.descriptor else smoke_status()
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0 if payload["status"] == STATUS_READY else 1


if __name__ == "__main__":
    raise SystemExit(main())
