//! Fail-closed validator for Ghoti assistant productivity configuration.
//!
//! The guard reads JSON only. It never writes files, starts tools, accesses
//! accounts, or performs network calls.

use serde_json::Value;
use std::{
    collections::{BTreeMap, BTreeSet},
    env, ffi::OsString, fs,
    path::{Path, PathBuf},
};

const DEFAULT_FILES: &[&str] = &[
    "23_configs/assistant_productivity/codex_productivity.example.json",
    "23_configs/assistant_productivity/hermes_productivity.example.json",
    "23_configs/assistant_productivity/claude_code_productivity.example.json",
    "23_configs/assistant_productivity/chatgpt_cowork_productivity.example.json",
    "23_configs/assistant_productivity/routines.example.json",
    "23_configs/assistant_productivity/ruflo_productivity.example.json",
    "23_configs/skills/claude_code_skills.example.json",
    "23_configs/mcp/codex_mcp_strategy.example.json",
    "23_configs/mcp/hermes_mcp_strategy.example.json",
    "23_configs/mcp/chatgpt_cowork_connectors.example.json",
];
const SECRET_MARKERS: &[&str] = &[
    "api_key=", "apikey=", "password=", "secret=", "sk-ant-", "ghp_", "akia",
    "authorization: bearer", "-----begin",
];
const PRIVATE_PATHS: &[&str] = &["c:\\users\\", "c:/users/", "/mnt/c/users/"];
const COMMAND_KEYS: &[&str] = &["command", "shell", "exec", "script", "cmd", "argv"];

#[derive(Clone)]
struct Finding {
    code: String,
    location: String,
    detail: String,
}

fn finding(code: &str, location: &str, detail: impl Into<String>) -> Finding {
    Finding {
        code: code.to_string(),
        location: location.to_string(),
        detail: detail.into(),
    }
}

fn canonical(value: &Value) -> String {
    match value {
        Value::Object(map) => {
            let sorted: BTreeMap<&String, &Value> = map.iter().collect();
            let body = sorted
                .iter()
                .map(|(key, value)| format!("{:?}:{}", key, canonical(value)))
                .collect::<Vec<_>>()
                .join(",");
            format!("{{{body}}}")
        }
        Value::Array(items) => {
            format!(
                "[{}]",
                items.iter().map(canonical).collect::<Vec<_>>().join(",")
            )
        }
        other => other.to_string(),
    }
}

fn fnv1a64(bytes: &[u8]) -> String {
    let mut hash: u64 = 0xcbf2_9ce4_8422_2325;
    for byte in bytes {
        hash ^= *byte as u64;
        hash = hash.wrapping_mul(0x0000_0100_0000_01b3);
    }
    format!("{hash:016x}")
}

fn scan_text(text: &str, location: &str, findings: &mut Vec<Finding>) {
    let lower = text.to_ascii_lowercase();
    if SECRET_MARKERS.iter().any(|marker| lower.contains(marker)) {
        findings.push(finding("secret_like_value", location, "secret-like text"));
    }
    if PRIVATE_PATHS.iter().any(|marker| lower.contains(marker)) {
        findings.push(finding("private_absolute_path", location, "private absolute path"));
    }
}

fn scan(value: &Value, location: &str, findings: &mut Vec<Finding>, ids: &mut BTreeSet<String>) {
    match value {
        Value::String(text) => scan_text(text, location, findings),
        Value::Array(items) => {
            for (index, item) in items.iter().enumerate() {
                scan(item, &format!("{location}[{index}]"), findings, ids);
            }
        }
        Value::Object(map) => {
            if let Some(id) = map.get("id") {
                match id.as_str().map(str::trim) {
                    None | Some("") => findings.push(finding("invalid_id", location, "expected a nonempty id")),
                    Some(id) if !ids.insert(id.to_owned()) => {
                        findings.push(finding("duplicate_id", location, "duplicate id"));
                    }
                    _ => {}
                }
            }
            for (key, item) in map {
                // Keys and values are untrusted. Only report fixed paths and array indices.
                scan_text(key, location, findings);
                let key_lower = key.to_ascii_lowercase();
                let key = key_lower.as_str();
                if key == "enabled" && item == true && value["credentialed"] == true {
                    findings.push(finding("credentialed_connector_enabled", location,
                        "credentialed connectors must remain disabled"));
                } else if key == "enabled" || key.ends_with("_enabled") || key == "unknown_sources_executed" {
                    if item != false {
                        findings.push(finding("unsafe_activation", location, "activation flag must be false"));
                    }
                } else if key == "live_actions" && item != false {
                    findings.push(finding("live_action_enabled", location, "live_actions must be false"));
                } else if key == "credentialed" && (!item.is_boolean() || !map.contains_key("enabled")) {
                    findings.push(finding("invalid_connector", location, "missing or invalid connector flags"));
                } else if COMMAND_KEYS.iter().any(|marker| key.contains(marker)) {
                    findings.push(finding(
                        "arbitrary_command_entry",
                        location,
                        "command entries are not allowed in productivity config",
                    ));
                }
                scan(item, location, findings, ids);
            }
        }
        _ => {}
    }
}

fn disabled(value: &Value, flags: &[&str]) -> bool {
    flags.iter().all(|key| value[*key] == false)
}

fn text(value: &Value) -> bool {
    value.as_str().is_some_and(|s| !s.trim().is_empty())
}

fn string_lists(value: &Value, fields: &[&str]) -> bool {
    // Paired allowed and blocked lists must also be disjoint.
    let mut seen = BTreeSet::new();
    for field in fields {
        let Some(items) = value[*field].as_array().filter(|a| !a.is_empty()) else {
            return false;
        };
        for item in items {
            let text = item.as_str().unwrap_or("").trim();
            if text.is_empty() || !seen.insert(text) {
                return false;
            }
        }
    }
    true
}

fn policy_lists(
    value: &Value,
    (allow, vocabulary): (&str, &[&str]),
    (block, required): (&str, &[&str]),
) -> bool {
    let (Some(allowed), Some(blocked)) = (value[allow].as_array(), value[block].as_array()) else {
        return false;
    };
    // A policy may grant fewer permissions. Every v1 exclusion must remain explicit.
    string_lists(value, &[allow, block])
        && allowed.iter().all(|item| item.as_str().is_some_and(|s| vocabulary.contains(&s)))
        && blocked.len() == required.len()
        && required.iter().all(|&name| blocked.iter().any(|item| item == name))
}

fn records(value: &Value, valid: fn(&Value) -> bool) -> bool {
    value.as_array().is_some_and(|items| {
        !items.is_empty() && items.iter().all(|item| text(&item["id"]) && valid(item))
    })
}

fn connector(item: &Value) -> bool {
    item["credentialed"].is_boolean() && item["enabled"] == false
}

fn read_only_mode(mode: &Value) -> bool {
    matches!(mode.as_str(), Some("read_only" | "read_or_draft_only" | "read_or_propose_only" | "future_read_only"))
}

// Select the contract by the fixed input filename, never by a claimed schema.
fn valid_shape(value: &Value, name: &str) -> bool {
    let safety = &value["safety"];
    let status = &value["statusline"];
    let (schema, valid) = match name {
        "codex_productivity.example.json" => ("ghoti_codex_productivity/1",
            disabled(safety, &["push_main", "force_push", "account_actions", "secrets_in_repo"])
                && safety["human_approval_required"] == true
                && string_lists(value, &["available_skills"])
                && records(&value["capability_aliases"], |item| {
                    text(&item["mapped_to"]) && text(&item["availability"])
                })),
        "hermes_productivity.example.json" => ("ghoti_hermes_productivity/1",
            value["execution_enabled"] == false && string_lists(value, &["sources"])
                && policy_lists(value,
                    ("allowed_outputs", &["status_summary", "memory_compression_proposal", "handoff_summary",
                        "tool_digest", "next_action_report", "conflict_report"]),
                    ("blocked_outputs", &["command_execution", "account_action", "provider_setup",
                        "browser_control", "computer_use", "message_send"]))),
        "claude_code_productivity.example.json" => ("ghoti_claude_code_productivity/1",
            disabled(safety, &["global_config_write_allowed", "hooks_enabled",
                "provider_calls_enabled", "account_actions_enabled"])
                && text(&status["id"]) && status["manual_setup_required"] == true
                && status["backup_required"] == true
                && policy_lists(status,
                    ("supported_local_signals", &["model", "git_branch", "git_status", "context_usage",
                        "session_usage", "weekly_usage", "reset_timers", "token_counts", "thinking_effort"]),
                    ("optional_sensitive_signals_disabled", &["claude_account_email", "usage_api",
                        "extra_usage_remaining"]))),
        "chatgpt_cowork_productivity.example.json" => ("ghoti_chatgpt_cowork_productivity/1",
            string_lists(value, &["desired_future_connectors"]) && string_lists(value, &["artifacts"])
                && records(&value["current_operator_reported_connectors"], |item| {
                    connector(item) && item["ghoti_runtime_enabled"] == false && read_only_mode(&item["allowed_mode"])
                })),
        "routines.example.json" => ("ghoti_assistant_routines/1",
            value["scheduler_enabled"] == false && records(&value["routines"], |item| {
                text(&item["cadence"]) && text(&item["owner"]) && text(&item["output"])
            })),
        "ruflo_productivity.example.json" => ("ghoti_ruflo_productivity/1",
            value["syntax_uncertain"] == true && value["path_tracked_by_git"].is_boolean()
                && value["path_present_in_operator_primary_worktree"].is_boolean()
                && policy_lists(value,
                    ("safe_use_now", &["read documentation", "inspect plans", "draft task decomposition",
                        "review handoff proposals"]),
                    ("blocked_use", &["open_ended_swarm", "live_agent_launch", "mcp_setup",
                        "hooks_enablement", "account_actions", "auto_submit"]))),
        "claude_code_skills.example.json" => ("ghoti_claude_code_skills_productivity/1",
            disabled(safety, &["global_install_allowed", "hooks_enabled", "unknown_sources_executed"])
                && records(&value["skills"], |item| text(&item["status"]) && string_lists(item, &["members"]))),
        "codex_mcp_strategy.example.json" => ("ghoti_codex_mcp_strategy/1",
            disabled(value, &["native_mcp_assumed", "credentialed_connectors_enabled"])
                && policy_lists(value,
                    ("allowed", &["read_repo_context", "read_pr_metadata", "read_test_results",
                        "write_repo_local_audit_report"]),
                    ("blocked", &["account_action", "message_send", "payment", "browser_control", "computer_use"]))),
        "hermes_mcp_strategy.example.json" => ("ghoti_hermes_mcp_strategy/1",
            value["credentialed_connectors_enabled"] == false
                && policy_lists(value,
                    ("allowed", &["read_status", "read_memory", "read_handoffs", "summarize"]),
                    ("blocked", &["execute", "account_action", "message_send", "provider_setup", "browser_control"]))),
        "chatgpt_cowork_connectors.example.json" => ("ghoti_chatgpt_cowork_connectors/1",
            records(&value["connectors"], |item| connector(item) && read_only_mode(&item["mode"]))),
        _ => return false,
    };
    valid && value["schema"] == schema && value["live_actions"] == false
        && (name == "routines.example.json" || value["enabled"] == false)
}

fn validate_special(value: &Value, path: &Path, findings: &mut Vec<Finding>) {
    let name = path.file_name().and_then(|item| item.to_str()).unwrap_or("");
    let relative = path.to_str().unwrap_or(name);
    if name == "routines.example.json" {
        for (index, routine) in value
            .get("routines")
            .and_then(Value::as_array)
            .into_iter()
            .flatten()
            .enumerate()
        {
            let location = format!("{relative}.routines[{index}]");
            if routine.get("enabled").and_then(Value::as_bool) != Some(false) {
                findings.push(finding("routine_not_disabled", &location, "routine enabled must be false"));
            }
            if routine.get("live_actions").and_then(Value::as_bool) != Some(false) {
                findings.push(finding("routine_live_action", &location, "live_actions must be false"));
            }
            if routine.get("mode").and_then(Value::as_str) != Some("prompt_only") {
                findings.push(finding("routine_mode", &location, "mode must be prompt_only"));
            }
        }
    }
    if name == "claude_code_productivity.example.json" {
        let statusline = value.get("statusline").unwrap_or(&Value::Null);
        for field in ["installed", "exact_credits_supported", "claims_exact_credits", "usage_api_enabled"] {
            if statusline.get(field).and_then(Value::as_bool) != Some(false) {
                findings.push(finding(
                    "dishonest_or_live_statusline",
                    &format!("{relative}.statusline.{field}"),
                    format!("{field} must be false in committed example config"),
                ));
            }
        }
    }
}

fn validate_config(value: &Value, relative: &str, findings: &mut Vec<Finding>) {
    let name = relative.rsplit('/').next().unwrap();
    if !valid_shape(value, name) {
        findings.push(finding("invalid_config", relative, "invalid schema, safety controls or required records"));
    }
    scan(value, relative, findings, &mut BTreeSet::new());
    validate_special(value, Path::new(relative), findings);
}

// Keep the evidence unambiguous. A plain Value silently discards earlier
// entries when two JSON keys decode to the same name.
struct CheckedValue(Value);

impl<'de> serde::Deserialize<'de> for CheckedValue {
    fn deserialize<D: serde::Deserializer<'de>>(decoder: D) -> Result<Self, D::Error> {
        struct Visitor;
        impl<'de> serde::de::Visitor<'de> for Visitor {
            type Value = CheckedValue;

            fn expecting(&self, out: &mut std::fmt::Formatter) -> std::fmt::Result {
                out.write_str("JSON without duplicate keys")
            }

            fn visit_map<A: serde::de::MapAccess<'de>>(self, mut map: A) -> Result<CheckedValue, A::Error> {
                let mut fields = serde_json::Map::new();
                while let Some(key) = map.next_key::<String>()? {
                    if fields.contains_key(&key) {
                        return Err(serde::de::Error::custom("duplicate JSON key"));
                    }
                    fields.insert(key, map.next_value::<CheckedValue>()?.0);
                }
                Ok(CheckedValue(Value::Object(fields)))
            }

            fn visit_seq<A: serde::de::SeqAccess<'de>>(self, mut seq: A) -> Result<CheckedValue, A::Error> {
                let mut items = Vec::new();
                while let Some(item) = seq.next_element::<CheckedValue>()? {
                    items.push(item.0);
                }
                Ok(CheckedValue(Value::Array(items)))
            }

            fn visit_unit<E>(self) -> Result<CheckedValue, E> {
                Ok(CheckedValue(Value::Null))
            }
            fn visit_str<E>(self, value: &str) -> Result<CheckedValue, E> {
                Ok(CheckedValue(value.into()))
            }
            fn visit_bool<E>(self, value: bool) -> Result<CheckedValue, E> {
                Ok(CheckedValue(value.into()))
            }
            fn visit_i64<E>(self, value: i64) -> Result<CheckedValue, E> {
                Ok(CheckedValue(value.into()))
            }
            fn visit_u64<E>(self, value: u64) -> Result<CheckedValue, E> {
                Ok(CheckedValue(value.into()))
            }
            fn visit_f64<E>(self, value: f64) -> Result<CheckedValue, E> {
                Ok(CheckedValue(value.into()))
            }
        }
        decoder.deserialize_any(Visitor)
    }
}

fn load(root: &Path, relative: &str) -> Result<Value, String> {
    let mut path = root.to_path_buf();
    for component in relative.split('/') {
        path.push(component);
        let meta = fs::symlink_metadata(&path).map_err(|_| "missing or inaccessible input")?;
        #[cfg(windows)]
        {
            use std::os::windows::fs::MetadataExt;
            if meta.file_attributes() & 0x400 != 0 {
                return Err("unexpected reparse point".into());
            }
        }
        if meta.is_symlink() || !(meta.is_dir() || meta.is_file()) {
            return Err("unexpected input type".into());
        }
    }
    let body = fs::read_to_string(path).map_err(|_| "cannot read input")?;
    serde_json::from_str::<CheckedValue>(&body)
        .map(|checked| checked.0)
        .map_err(|e| format!("invalid JSON at line {}, column {}", e.line(), e.column()))
}

fn parse_root(args: &[OsString]) -> Option<PathBuf> {
    let (check, rest) = args.split_first()?;
    if check != "--check" {
        return None;
    }
    let rest = match rest {
        [json, tail @ ..] if json == "--json" => tail,
        _ => rest,
    };
    match rest {
        [] => Some(PathBuf::from(".")),
        [flag, path] if flag == "--repo-root" => {
            let name = path.to_str()?.trim();
            (!name.is_empty() && !name.starts_with('-')).then(|| PathBuf::from(path))
        }
        _ => None,
    }
}

fn run(args: &[OsString]) -> i32 {
    let Some(root) = parse_root(args) else {
        println!("{}", serde_json::json!({
            "ok": false,
            "checker": "assistant_productivity_guard",
            "fail_closed": true,
            "validated_file_count": 0,
            "fingerprints": {},
            "error": "use --check [--json] [--repo-root <path>]"
        }));
        return 2;
    };
    let mut findings = Vec::new();
    let mut fingerprints = BTreeMap::new();
    for relative in DEFAULT_FILES {
        let value = match load(&root, relative) {
            Ok(value) => value,
            Err(error) => {
                findings.push(finding("missing_or_malformed_config", relative, error));
                continue;
            }
        };
        let before = findings.len();
        validate_config(&value, relative, &mut findings);
        if findings.len() == before {
            fingerprints.insert(relative.to_string(), fnv1a64(canonical(&value).as_bytes()));
        }
    }
    let report = serde_json::json!({
        "ok": findings.is_empty(),
        "checker": "assistant_productivity_guard",
        "fail_closed": true,
        "validated_file_count": fingerprints.len(),
        "blocker_count": findings.len(),
        "findings": findings.iter().map(|item| serde_json::json!({
            "code": item.code,
            "location": item.location,
            "detail": item.detail,
        })).collect::<Vec<_>>(),
        "fingerprints": fingerprints,
        "safety": {
            "network_used": false,
            "writes_files": false,
            "live_actions_allowed": false,
            "credentialed_connectors_enabled": false
        }
    });
    println!("{}", serde_json::to_string_pretty(&report).unwrap_or_else(|_| "{}".to_string()));
    if findings.is_empty() { 0 } else { 1 }
}

fn main() {
    let args: Vec<OsString> = env::args_os().skip(1).collect();
    std::process::exit(run(&args));
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn fingerprint_is_deterministic() {
        assert_eq!(
            fnv1a64(canonical(&json!({"b": 2, "a": 1})).as_bytes()),
            fnv1a64(canonical(&json!({"a": 1, "b": 2})).as_bytes())
        );
    }

    #[test]
    fn detects_secret_private_path_and_command() {
        let mut findings = Vec::new();
        let mut ids = BTreeSet::new();
        scan(
            &json!({"id": "x", "shell_command": "run me", "note": "C:/Users/example", "other": "ghp_example_value"}),
            "fixture",
            &mut findings,
            &mut ids,
        );
        let codes: BTreeSet<&str> = findings.iter().map(|item| item.code.as_str()).collect();
        assert!(codes.contains("arbitrary_command_entry"));
        assert!(codes.contains("private_absolute_path"));
        assert!(codes.contains("secret_like_value"));
    }

    #[test]
    fn detects_live_routine() {
        let mut findings = Vec::new();
        validate_special(
            &json!({"routines": [{"enabled": true, "live_actions": true, "mode": "execute"}]}),
            Path::new("routines.example.json"),
            &mut findings,
        );
        assert_eq!(findings.len(), 3);
    }

    fn accepted(relative: &str, value: &Value) -> bool {
        let mut findings = Vec::new();
        validate_config(value, relative, &mut findings);
        findings.is_empty()
    }

    #[test]
    fn rejects_duplicate_keys_after_decoding_at_any_depth() {
        for raw in [
            r#"{"enabled":true,"enabled":false}"#,
            r#"{"safety":{"push_main":true,"\u0070ush_main":false}}"#,
            r#"{"connectors":[{"id":"a","id":"b"}]}"#,
        ] {
            assert!(serde_json::from_str::<CheckedValue>(raw).is_err());
        }
    }

    #[test]
    fn every_example_requires_its_schema_flags_and_collections() {
        for relative in DEFAULT_FILES {
            let original = load(Path::new("../.."), relative).unwrap();
            assert!(accepted(relative, &original));
            for bad in [Value::Null, json!({}), json!([])] {
                assert!(!accepted(relative, &bad));
            }
            for group in ["", "/safety", "/statusline", "/routines/0", "/connectors/0",
                          "/current_operator_reported_connectors/0", "/skills/0", "/capability_aliases/0"] {
                let Some(fields) = original.pointer(group).and_then(Value::as_object) else { continue };
                for (key, field) in fields {
                    let mut cases = match field {
                        Value::Bool(_) => vec![Value::Null, json!(0), json!("false")],
                        Value::Array(_) => vec![json!([]), json!({}), json!([null]), json!([" "])],
                        _ if key == "schema" => vec![json!("wrong/1")],
                        _ if matches!(key.as_str(), "mode" | "allowed_mode") => vec![json!("execute")],
                        _ if key == "id" => vec![json!(" ")],
                        _ => continue,
                    };
                    if let Some(flag) = field.as_bool()
                        && !matches!(key.as_str(), "credentialed" | "path_present_in_operator_primary_worktree"
                            | "path_tracked_by_git")
                    {
                        cases.push(json!(!flag));
                    }
                    let mut changed = original.clone();
                    changed.pointer_mut(group).unwrap().as_object_mut().unwrap().remove(key);
                    assert!(!accepted(relative, &changed), "missing {relative}{group}/{key}");
                    for bad in cases {
                        changed.pointer_mut(group).unwrap()[key] = bad;
                        assert!(!accepted(relative, &changed), "invalid {relative}{group}/{key}");
                    }
                }
            }
        }
    }

    #[test]
    fn allowed_outputs_cannot_also_be_blocked() {
        let file = "23_configs/assistant_productivity/hermes_productivity.example.json";
        let mut data = load(Path::new("../.."), file).unwrap();
        data["allowed_outputs"][0] = data["blocked_outputs"][0].clone();
        assert!(!accepted(file, &data));
    }

    const POLICY_LISTS: &[(&str, &str, &str)] = &[
        ("23_configs/assistant_productivity/hermes_productivity.example.json", "/allowed_outputs", "/blocked_outputs"),
        ("23_configs/assistant_productivity/ruflo_productivity.example.json", "/safe_use_now", "/blocked_use"),
        ("23_configs/assistant_productivity/claude_code_productivity.example.json",
            "/statusline/supported_local_signals", "/statusline/optional_sensitive_signals_disabled"),
        ("23_configs/mcp/codex_mcp_strategy.example.json", "/allowed", "/blocked"),
        ("23_configs/mcp/hermes_mcp_strategy.example.json", "/allowed", "/blocked"),
    ];

    #[test]
    fn mandatory_exclusions_cannot_be_removed_or_moved() {
        let (mut removed, mut moved) = (0, 0);
        for &(file, allow, block) in POLICY_LISTS {
            let original = load(Path::new("../.."), file).unwrap();
            for index in 0..original.pointer(block).unwrap().as_array().unwrap().len() {
                let mut data = original.clone();
                let denied = data.pointer_mut(block).unwrap().as_array_mut().unwrap().remove(index);
                removed += usize::from(accepted(file, &data));
                data.pointer_mut(allow).unwrap().as_array_mut().unwrap().push(denied);
                moved += usize::from(accepted(file, &data));
            }
        }
        assert_eq!((removed, moved), (0, 0), "accepted removals and moves");
    }

    #[test]
    fn permissions_require_exact_policy_specific_spellings() {
        let mut unexpected = 0;
        for &(file, allow, block) in POLICY_LISTS {
            let original = load(Path::new("../.."), file).unwrap();
            let foreign = if file.ends_with("hermes_mcp_strategy.example.json") {
                "read_repo_context"
            } else {
                "read_status"
            };
            for list in [allow, block] {
                let first = original.pointer(list).unwrap()[0].as_str().unwrap();
                for bad in [format!(" {first}"), first.to_uppercase(), "unknown_permission".into(), foreign.into()] {
                    let mut data = original.clone();
                    data.pointer_mut(list).unwrap()[0] = json!(bad);
                    unexpected += usize::from(accepted(file, &data));
                }
            }
        }
        assert_eq!(unexpected, 0, "accepted ambiguous or unknown permissions");
    }

    #[test]
    fn policy_lists_can_be_reordered_but_not_emptied_or_duplicated() {
        for &(file, allow, block) in POLICY_LISTS {
            let mut data = load(Path::new("../.."), file).unwrap();
            for list in [allow, block] {
                data.pointer_mut(list).unwrap().as_array_mut().unwrap().reverse();
                assert!(accepted(file, &data));
                let mut invalid = data.clone();
                *invalid.pointer_mut(list).unwrap() = json!([]);
                assert!(!accepted(file, &invalid));
                let first = data.pointer(list).unwrap()[0].clone();
                data.pointer_mut(list).unwrap().as_array_mut().unwrap().push(first);
                assert!(!accepted(file, &data));
                data.pointer_mut(list).unwrap().as_array_mut().unwrap().pop();
            }
        }
    }

    #[test]
    fn credential_metadata_does_not_authorize_activation() {
        let file = "23_configs/mcp/chatgpt_cowork_connectors.example.json";
        let mut data = load(Path::new("../.."), file).unwrap();
        data["connectors"][0]["credentialed"] = json!(false);
        assert!(accepted(file, &data));
        data["connectors"][0]["enabled"] = json!(true);
        assert!(!accepted(file, &data));
        data["connectors"][0]["credentialed"] = Value::Null;
        assert!(!accepted(file, &data));
    }

    #[test]
    fn nested_commands_and_live_controls_cannot_hide_in_metadata() {
        let file = "23_configs/assistant_productivity/codex_productivity.example.json";
        let mut data = load(Path::new("../.."), file).unwrap();
        for entry in [
            json!({"command":["placeholder"]}), json!({"shell":{"args":[]}}),
            json!({"exec":[]}), json!({"script":null}), json!({"enabled":true}),
            json!({"live_actions":0}), json!({"hooks_enabled":"false"}),
        ] {
            data["metadata"] = json!([entry]);
            assert!(!accepted(file, &data));
        }
    }
}
