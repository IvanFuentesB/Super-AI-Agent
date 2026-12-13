# Ghoti Acceleration Tool Stack

The CLI checks local tool availability, validates shipped MCP templates and
plans manual setup. Choose one primary action per invocation. Conflicting
actions exit with code 2 before dispatch. Use `--json` for machine-readable results.

## CLI

```
python 03_scripts/tool_stack/ghoti_tool_stack.py --status --json
python 03_scripts/tool_stack/ghoti_tool_stack.py --check --json
python 03_scripts/tool_stack/ghoti_tool_stack.py --install-safe --dry-run --json
python 03_scripts/tool_stack/ghoti_tool_stack.py --repo-intake example/repo --dry-run --json
```

## What the checks cover

- Status, check and install planning use PATH lookup only. The legacy
  `installed_safe_tools` field lists names found on PATH. Versions and
  `secrets_in_repo` are `null`. Installed-tool safety and existing account
  state are unknown. Action flags describe only this invocation.
- These commands require the exact JSON template set defined in
  `mcp_config_writer.py`. Each document must match its shipped definition,
  including literal `enabled: false` and `manual_setup_required: true`.
  Missing, unreadable, malformed, duplicate-key, changed or extra JSON files
  fail the check. `mcp_templates_ready` counts verified templates.
- The CLI checks the shipped registry schemas and the tool fields used in
  status totals. Each agent needs a nonempty skill list with distinct IDs
  and matching agent names. `agent_count` and `skill_count` must be integers
  matching the actual agent and record counts. Invalid registry input returns
  `ok: false` and exit code 1 before snapshot writes.
- Guard status defaults to `not_requested`. To opt in, pass
  `--guard-sha256 SHA256` to `--status` or `--check` with the independently
  verified 64-character hexadecimal hash of `rust/target/release/tool_stack_guard` (Windows
  uses `tool_stack_guard.exe`). Only that release binary can run, with
  `--check --json`. A missing binary, hash mismatch, failed report or nonzero
  exit makes the overall command fail. The CLI never builds the Guard or
  searches for a substitute.
- An `available` Guard verdict requires exactly four FNV fingerprints,
  `registry`, `mcp`, `mcp_templates` and `skills`, each with 16 lowercase
  hexadecimal digits. The report must also declare `network_used: false`,
  `writes_files: false` and `default_deny: true` as JSON booleans.

## Explicit actions

- `--dry-run` wins over `--apply`, snapshot and template writes, and Guard
  execution. A requested Guard then reports `skipped_dry_run`.
- `--status --write-snapshot` writes the acceleration status JSON and Markdown.
  `--install-safe --write-snapshot` writes `14_context/tool_stack/installed_tools.json`.
  Install planning gives manual hints even with `--apply`.
- Both status formats are rendered before writing. The writer checks every
  destination and its parents under the repository root before creating
  temporary files. It rejects redirected paths, reparse points, symlinks,
  hardlinks, nonregular targets and read-only files. On Windows it checks
  for open handles that deny replacement. The checks run again before the
  first replacement. Each replacement is atomic within its own directory.
  A crash or a new lock between replacements can still split the pair.
- `--write-mcp-templates` writes disabled templates with environment variable
  names. `--write-skills-templates` writes the repo-local skills registry.
- `--repo-intake example/repo` previews the target. Adding `--apply` requests
  a shallow clone into the gitignored sandbox and a static inspection report.

## Files

- `ghoti_tool_stack.py` - main CLI.
- `check_tool_stack.py` - detect local dev basics (read-only).
- `install_safe_tools.py` - safe install planner (manual-report).
- `mcp_config_writer.py` - writes disabled MCP templates.
- `skills_config_writer.py` - writes the skills registry.
- `repo_intake.py` - safe clone+static-inspect (sandboxed).
