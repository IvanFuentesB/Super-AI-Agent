"""Report executable presence on PATH without starting any detected tool."""

from __future__ import annotations

import shutil

LOCAL_BASICS = ("git", "gh", "node", "npm", "python", "cargo", "rustc", "docker", "ollama")
AUDIT_STATE = {"account_state": "unknown", "installed_tools_audit": "unknown", "secrets_in_repo": None}


def check_local_basics() -> dict:
    tools = {}
    for name in LOCAL_BASICS:
        on_path = shutil.which(name) is not None
        tools[name] = {
            "present": on_path,
            "version": None,
            "check_only": name in ("docker", "ollama"),
            "on_path": on_path,
        }
    present = [n for n, t in tools.items() if t["present"]]
    missing = [n for n, t in tools.items() if not t["present"]]
    return {
        "ok": True,
        "tools": tools,
        "present": sorted(present),
        "missing": sorted(missing),
        "present_count": len(present),
        "missing_count": len(missing),
        "safety": {**AUDIT_STATE, "network_used": False, "installs_performed": False,
                   "services_started": False, "live_account_actions": False},
    }


if __name__ == "__main__":
    import json
    print(json.dumps(check_local_basics(), indent=2))
