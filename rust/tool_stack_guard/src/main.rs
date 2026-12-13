//! tool_stack_guard - deterministic validator/hardener for the Ghoti tool stack.
//!
//! Validates the tool registry, MCP connector templates, and skills registry
//! from Rust so the acceleration layer has a real first-class Rust safety lane.
//! Fails closed on malformed JSON, enforces allowed enums, detects duplicate
//! ids, missing P0 owner/next_action, secret-looking values, private absolute
//! Windows paths, and reject items without a reason. Emits deterministic
//! FNV-1a fingerprints for change detection. No network, no writes.

use serde_json::Value;
use std::{collections::BTreeMap, collections::BTreeSet, env, fs, path::Path, path::PathBuf};

const PRIORITIES: &[&str] = &["P0", "P1", "P2", "defer", "reject"];
const CATEGORIES: &[&str] = &[
    "repo", "mcp", "skill", "business", "local_model", "automation", "design",
    "security", "memory", "analytics", "content", "cad", "infrastructure",
];
const OWNERS: &[&str] = &["claude_code", "codex", "hermes", "chatgpt", "local_model", "human"];
const IMPL: &[&str] = &[
    "inspect_first", "install_adapt", "mcp_connector", "prompt_only",
    "obsidian_memory", "business_research", "future_paid_api", "reject",
];
const RISK: &[&str] = &["low", "medium", "high", "blocked"];
const STATUS: &[&str] = &[
    "candidate", "needs_source", "intake_ready", "inspected", "adopt", "defer", "reject",
];
const REQUIRED: &[&str] = &[
    "id", "name", "category", "priority", "owner", "implementation_type",
    "risk_level", "value", "source_needed", "status", "next_action", "notes",
];
const SECRET_MARKERS: &[&str] = &[
    "api_key=", "apikey=", "password=", "secret=", "sk-ant-", "ghp_", "akia",
    "authorization: bearer", "-----begin",
];
const PRIVATE_PATHS: &[&str] = &["c:\\users\\", "c:/users/"];

// ---- deterministic fingerprint (FNV-1a 64) over canonicalized JSON ----

fn fnv1a64(bytes: &[u8]) -> String {
    let mut hash: u64 = 0xcbf2_9ce4_8422_2325;
    for b in bytes {
        hash ^= *b as u64;
        hash = hash.wrapping_mul(0x0000_0100_0000_01b3);
    }
    format!("{hash:016x}")
}

/// Order-independent canonical string: object keys sorted recursively.
fn canonical(v: &Value) -> String {
    match v {
        Value::Object(map) => {
            let sorted: BTreeMap<&String, &Value> = map.iter().collect();
            let mut s = String::from("{");
            for (i, (k, val)) in sorted.iter().enumerate() {
                if i > 0 {
                    s.push(',');
                }
                s.push_str(&format!("{:?}:{}", k, canonical(val)));
            }
            s.push('}');
            s
        }
        Value::Array(arr) => {
            let mut s = String::from("[");
            for (i, item) in arr.iter().enumerate() {
                if i > 0 {
                    s.push(',');
                }
                s.push_str(&canonical(item));
            }
            s.push(']');
            s
        }
        other => other.to_string(),
    }
}

fn fingerprint(v: &Value) -> String {
    fnv1a64(canonical(v).as_bytes())
}

#[derive(Clone)]
struct Finding {
    severity: String,
    code: String,
    location: String,
    detail: String,
}

fn finding(sev: &str, code: &str, loc: &str, detail: String) -> Finding {
    Finding {
        severity: sev.to_string(),
        code: code.to_string(),
        location: loc.to_string(),
        detail,
    }
}

fn scan_secrets_and_paths(value: &Value, where_: &str, out: &mut Vec<Finding>) {
    match value {
        Value::String(s) => {
            let low = s.to_ascii_lowercase();
            for m in SECRET_MARKERS {
                if low.contains(m) {
                    out.push(finding("blocker", "secret_like_value", where_,
                        format!("matched marker {m}")));
                }
            }
            for p in PRIVATE_PATHS {
                if low.contains(p) {
                    out.push(finding("blocker", "private_absolute_path", where_,
                        format!("matched {p}")));
                }
            }
        }
        Value::Array(a) => a.iter().for_each(|x| scan_secrets_and_paths(x, where_, out)),
        Value::Object(o) => o.iter().for_each(|(_, x)| scan_secrets_and_paths(x, where_, out)),
        _ => {}
    }
}

fn validate_registry(v: &Value, out: &mut Vec<Finding>) {
    let tools = match v.get("tools").and_then(|t| t.as_array()) {
        Some(t) if !t.is_empty() => t,
        _ => {
            out.push(finding("blocker", "registry_shape", "tool_registry",
                "expected a nonempty tools array".to_string()));
            return;
        }
    };
    let mut ids: BTreeSet<String> = BTreeSet::new();
    for (i, t) in tools.iter().enumerate() {
        let loc = format!("tool_registry.tools[{i}]");
        for field in REQUIRED {
            if t.get(*field).is_none() {
                out.push(finding("blocker", "missing_field", &loc,
                    format!("missing {field}")));
            }
        }
        let id = t.get("id").and_then(|x| x.as_str()).unwrap_or("");
        if id.trim().is_empty() {
            out.push(finding("blocker", "missing_field", &loc, "missing id".into()));
        } else if !ids.insert(id.to_string()) {
            out.push(finding("blocker", "duplicate_id", &loc, "duplicate tool id".into()));
        }
        check_enum(t, "priority", PRIORITIES, &loc, out);
        check_enum(t, "category", CATEGORIES, &loc, out);
        check_enum(t, "owner", OWNERS, &loc, out);
        check_enum(t, "implementation_type", IMPL, &loc, out);
        check_enum(t, "risk_level", RISK, &loc, out);
        check_enum(t, "status", STATUS, &loc, out);

        let priority = t.get("priority").and_then(|x| x.as_str()).unwrap_or("");
        if priority == "P0" {
            let owner = t.get("owner").and_then(|x| x.as_str()).unwrap_or("");
            let next = t.get("next_action").and_then(|x| x.as_str()).unwrap_or("");
            if owner.is_empty() {
                out.push(finding("blocker", "p0_missing_owner", &loc,
                    "P0 tool has no owner".into()));
            }
            if next.trim().is_empty() {
                out.push(finding("blocker", "p0_missing_next_action", &loc,
                    "P0 tool has no next_action".into()));
            }
        }
        if priority == "reject" {
            let notes = t.get("notes").and_then(|x| x.as_str()).unwrap_or("").to_ascii_lowercase();
            if !notes.contains("reason") {
                out.push(finding("blocker", "reject_without_reason", &loc,
                    "rejected tool has no reason in notes".into()));
            }
        }
        scan_secrets_and_paths(t, &loc, out);
    }
}

fn check_enum(obj: &Value, field: &str, allowed: &[&str], loc: &str, out: &mut Vec<Finding>) {
    if !obj.get(field).and_then(Value::as_str).is_some_and(|v| allowed.contains(&v)) {
        out.push(finding("blocker", "invalid_enum", loc, format!("{field} not in allowed set")));
    }
}

fn validate_mcp(v: &Value, out: &mut Vec<Finding>) -> BTreeSet<String> {
    if v.get("all_disabled").and_then(Value::as_bool) != Some(true) {
        out.push(finding("blocker", "mcp_not_all_disabled", "mcp_connectors",
            "all_disabled must be true".into()));
    }
    let mut ids = BTreeSet::new();
    let connectors = v.get("connectors").and_then(Value::as_array);
    if !connectors.is_some_and(|items| !items.is_empty() && items.iter().all(|item| {
        item.as_str().is_some_and(|id| {
            !id.is_empty() && id.bytes().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'-')
                && ids.insert(id.to_owned())
        })
    })) {
        out.push(finding("blocker", "mcp_shape", "mcp_connectors",
            "expected unique connector ids".into()));
    }
    scan_secrets_and_paths(v, "mcp_connectors", out);
    ids
}

fn validate_mcp_template(v: &Value, name: &str, out: &mut Vec<Finding>) {
    if v.get("enabled").and_then(|x| x.as_bool()) != Some(false) {
        out.push(finding("blocker", "mcp_template_enabled", name,
            "template must be enabled:false".to_string()));
    }
    scan_secrets_and_paths(v, name, out);
}

fn validate_skills(v: &Value, out: &mut Vec<Finding>) {
    let Some(agents) = v.get("agents").and_then(Value::as_object).filter(|a| !a.is_empty()) else {
        out.push(finding("blocker", "skills_shape", "skills_registry",
            "expected nonempty agents object".into()));
        return;
    };
    let mut count = 0usize;
    for (n, (agent, items)) in agents.iter().enumerate() {
        let Some(arr) = items.as_array().filter(|a| !a.is_empty()) else {
            out.push(finding("blocker", "skills_shape", "skills_registry",
                "expected a nonempty skills list per agent".into()));
            continue;
        };
        count += arr.len();
        let mut ids = BTreeSet::new();
        for (i, item) in arr.iter().enumerate() {
            let loc = format!("skills_registry.agents[{n}][{i}]");
            if !item.get("id").and_then(Value::as_str).is_some_and(|id| !id.trim().is_empty() && ids.insert(id))
                || agent.trim().is_empty()
                || item.get("agent").is_some_and(|a| a.as_str() != Some(agent.as_str()))
                || item.get("manual_required").and_then(Value::as_bool).is_none()
                || item.get("enabled").and_then(Value::as_bool).is_none()
            {
                out.push(finding("blocker", "skill_missing_field", &loc,
                    "invalid skill identity or flags".into()));
            } else if item["enabled"] == true {
                out.push(finding("warning", "skill_enabled", &loc,
                    "skill should be enabled:false until installed".into()));
            }
        }
    }
    for (key, actual) in [("agent_count", agents.len()), ("skill_count", count)] {
        if v.get(key).is_some_and(|val| val.as_u64() != Some(actual as u64)) {
            out.push(finding("blocker", "skills_count", "skills_registry", format!("inconsistent {key}")));
        }
    }
    scan_secrets_and_paths(v, "skills_registry", out);
}

fn check_kind(path: &Path, directory: bool) -> Result<(), String> {
    let meta = fs::symlink_metadata(path).map_err(|e| format!("missing or inaccessible input ({})", e.kind()))?;
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        if meta.file_attributes() & 0x400 != 0 {
            return Err("unexpected reparse point".into());
        }
    }
    if (directory && !meta.is_dir()) || (!directory && !meta.is_file()) {
        return Err("unexpected input type".into());
    }
    Ok(())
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

fn load(path: &Path) -> Result<Value, String> {
    check_kind(path, false)?;
    let body = fs::read_to_string(path).map_err(|e| format!("cannot read input ({})", e.kind()))?;
    serde_json::from_str::<CheckedValue>(&body)
        .map(|checked| checked.0)
        .map_err(|e| format!("malformed JSON at line {}, column {}", e.line(), e.column()))
}

fn check_templates(dir: &Path, expected: Option<&BTreeSet<String>>, out: &mut Vec<Finding>) -> Result<String, String> {
    check_kind(dir, true)?;
    // A partial listing cannot prove the disabled state of every connector.
    let mut paths: Vec<PathBuf> = fs::read_dir(dir)
        .and_then(|entries| entries.map(|e| e.map(|entry| entry.path())).collect())
        .map_err(|e| format!("cannot enumerate templates ({})", e.kind()))?;
    paths.sort();
    let mut combined = String::new();
    let mut seen = BTreeSet::new();
    for path in paths {
        if !path.extension().is_some_and(|ext| ext.eq_ignore_ascii_case("json")) {
            continue;
        }
        let v = load(&path)?;
        if let Some(ids) = expected {
            let id = path.file_name().and_then(|n| n.to_str())
                .and_then(|n| n.strip_suffix(".template.json")).ok_or("unexpected template filename")?;
            let config = v.get("config_path_placeholder").and_then(Value::as_str)
                .and_then(|value| value.split_whitespace().next());
            if !ids.contains(id) || !seen.insert(id.to_owned())
                || config != Some(format!("23_configs/mcp/{id}.json").as_str()) {
                return Err("template does not match the connector index".into());
            }
        }
        validate_mcp_template(&v, "mcp_templates", out);
        combined.push_str(&canonical(&v));
    }
    if combined.is_empty() || expected.is_some_and(|ids| ids != &seen) {
        return Err("empty or incomplete connector template set".into());
    }
    Ok(fnv1a64(combined.as_bytes()))
}

fn arg_value(args: &[String], flag: &str) -> Option<String> {
    args.iter().position(|a| a == flag).and_then(|i| args.get(i + 1)).cloned()
}

fn print_error(msg: String) -> i32 {
    let v = serde_json::json!({
        "ok": false, "checker": "tool_stack_guard", "fail_closed": true, "error": msg,
    });
    println!("{}", serde_json::to_string_pretty(&v).unwrap_or_else(|_| "{}".into()));
    2
}

fn run(args: &[String]) -> i32 {
    let mut flags = BTreeSet::new();
    let mut options = args.iter();
    while let Some(flag) = options.next() {
        match flag.as_str() {
            "--check" | "--json" => continue,
            "--registry" | "--mcp" | "--mcp-dir" | "--skills"
                if flags.insert(flag)
                    && options.next().is_some_and(|v| !v.is_empty() && !v.starts_with("--")) => (),
            _ => return print_error("unknown, duplicate or incomplete option".into()),
        }
    }
    let mut findings: Vec<Finding> = Vec::new();
    let mut fingerprints: BTreeMap<String, String> = BTreeMap::new();

    // --check is a built-in self-test on the default repo-relative paths.
    let default_check = args.iter().any(|a| a == "--check");
    let registry = arg_value(args, "--registry").or_else(|| {
        default_check.then(|| "14_context/tool_intake/tool_registry.json".to_string())
    });
    let mcp = arg_value(args, "--mcp").or_else(|| {
        default_check.then(|| "14_context/tool_stack/mcp_connectors.json".to_string())
    });
    let mcp_dir = arg_value(args, "--mcp-dir").or_else(|| {
        default_check.then(|| "14_context/mcp_connectors/config_templates".to_string())
    });
    let skills = arg_value(args, "--skills").or_else(|| {
        default_check.then(|| "14_context/tool_stack/skills_registry.json".to_string())
    });

    if registry.is_none() && mcp.is_none() && skills.is_none() && mcp_dir.is_none() {
        return print_error("provide --registry/--mcp/--mcp-dir/--skills or --check".to_string());
    }

    if let Some(p) = &registry {
        match load(Path::new(p)) {
            Ok(v) => {
                validate_registry(&v, &mut findings);
                fingerprints.insert("registry".to_string(), fingerprint(&v));
            }
            Err(e) => return print_error(e), // fail closed on malformed JSON
        }
    }
    let mut expected = None;
    if let Some(p) = &mcp {
        match load(Path::new(p)) {
            Ok(v) => {
                expected = Some(validate_mcp(&v, &mut findings));
                fingerprints.insert("mcp".to_string(), fingerprint(&v));
            }
            Err(e) => return print_error(e),
        }
    }
    if let Some(dir) = &mcp_dir {
        match check_templates(Path::new(dir), expected.as_ref(), &mut findings) {
            Ok(hash) => { fingerprints.insert("mcp_templates".to_string(), hash); }
            Err(e) => return print_error(e),
        }
    }
    if let Some(p) = &skills {
        match load(Path::new(p)) {
            Ok(v) => {
                // The CLI consumes a complete registry, not a single agent fragment.
                for field in ["agent_count", "skill_count"] {
                    if v.get(field).is_none() {
                        findings.push(finding("blocker", "skills_count", "skills_registry",
                            format!("missing {field}")));
                    }
                }
                validate_skills(&v, &mut findings);
                fingerprints.insert("skills".to_string(), fingerprint(&v));
            }
            Err(e) => return print_error(e),
        }
    }

    let blockers: Vec<&Finding> = findings.iter().filter(|f| f.severity == "blocker").collect();
    let ok = blockers.is_empty();
    let report = serde_json::json!({
        "ok": ok,
        "checker": "tool_stack_guard",
        "fail_closed": true,
        "blocker_count": blockers.len(),
        "finding_count": findings.len(),
        "findings": findings.iter().map(|f| serde_json::json!({
            "severity": f.severity, "code": f.code, "location": f.location, "detail": f.detail,
        })).collect::<Vec<_>>(),
        "fingerprints": fingerprints,
        "safety": {"network_used": false, "writes_files": false, "default_deny": true},
    });
    println!("{}", serde_json::to_string_pretty(&report).unwrap_or_else(|_| "{}".into()));
    if ok { 0 } else { 1 }
}

fn main() {
    let args: Vec<String> = env::args().skip(1).collect();
    std::process::exit(run(&args));
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn good_tool(id: &str, priority: &str) -> Value {
        json!({
            "id": id, "name": "T", "category": "repo", "priority": priority,
            "owner": "claude_code", "implementation_type": "inspect_first",
            "risk_level": "low", "value": "v", "source_needed": true,
            "status": "intake_ready", "next_action": "do x", "notes": "reason: ok"
        })
    }

    #[test]
    fn valid_registry_has_no_blockers() {
        let v = json!({"tools": [good_tool("a", "P0"), good_tool("b", "P1")]});
        let mut out = Vec::new();
        validate_registry(&v, &mut out);
        assert!(out.iter().all(|f| f.severity != "blocker"), "unexpected blocker");
    }

    #[test]
    fn duplicate_ids_detected() {
        let v = json!({"tools": [good_tool("dup", "P1"), good_tool("dup", "P1")]});
        let mut out = Vec::new();
        validate_registry(&v, &mut out);
        assert!(out.iter().any(|f| f.code == "duplicate_id"));
    }

    #[test]
    fn invalid_enum_detected() {
        let mut t = good_tool("x", "P1");
        t["priority"] = json!("URGENT");
        let v = json!({"tools": [t]});
        let mut out = Vec::new();
        validate_registry(&v, &mut out);
        assert!(out.iter().any(|f| f.code == "invalid_enum"));
    }

    #[test]
    fn p0_missing_next_action_detected() {
        let mut t = good_tool("x", "P0");
        t["next_action"] = json!("");
        let v = json!({"tools": [t]});
        let mut out = Vec::new();
        validate_registry(&v, &mut out);
        assert!(out.iter().any(|f| f.code == "p0_missing_next_action"));
    }

    #[test]
    fn reject_without_reason_detected() {
        let mut t = good_tool("x", "reject");
        t["implementation_type"] = json!("reject");
        t["risk_level"] = json!("blocked");
        t["notes"] = json!("no explanation");
        let v = json!({"tools": [t]});
        let mut out = Vec::new();
        validate_registry(&v, &mut out);
        assert!(out.iter().any(|f| f.code == "reject_without_reason"));
    }

    #[test]
    fn secret_like_value_detected() {
        let mut t = good_tool("x", "P1");
        t["notes"] = json!("token ghp_abcdef123456");
        let v = json!({"tools": [t]});
        let mut out = Vec::new();
        validate_registry(&v, &mut out);
        assert!(out.iter().any(|f| f.code == "secret_like_value"));
    }

    #[test]
    fn private_path_detected() {
        let mut t = good_tool("x", "P1");
        t["notes"] = json!("see C:/Users/ivan/secret.txt");
        let v = json!({"tools": [t]});
        let mut out = Vec::new();
        validate_registry(&v, &mut out);
        assert!(out.iter().any(|f| f.code == "private_absolute_path"));
    }

    #[test]
    fn fingerprint_is_deterministic_and_order_independent() {
        let a = json!({"b": 1, "a": [1, 2, {"y": 2, "x": 1}]});
        let b = json!({"a": [1, 2, {"x": 1, "y": 2}], "b": 1});
        assert_eq!(fingerprint(&a), fingerprint(&b));
        // different content -> different fingerprint
        let c = json!({"a": [1, 2, {"x": 1, "y": 3}], "b": 1});
        assert_ne!(fingerprint(&a), fingerprint(&c));
    }

    #[test]
    fn mcp_template_must_be_disabled() {
        let mut out = Vec::new();
        validate_mcp_template(&json!({"enabled": true}), "x.json", &mut out);
        assert!(out.iter().any(|f| f.code == "mcp_template_enabled"));
        let mut out2 = Vec::new();
        validate_mcp_template(&json!({"enabled": false}), "x.json", &mut out2);
        assert!(out2.iter().all(|f| f.code != "mcp_template_enabled"));
    }

    #[test]
    fn skills_registry_shape_validated() {
        let mut out = Vec::new();
        validate_skills(&json!({"agents": {"claude_code": [
            {"id": "s", "manual_required": false, "enabled": false}]}}), &mut out);
        assert!(out.iter().all(|f| f.severity != "blocker"));
    }

    #[test]
    fn missing_requested_inputs_cannot_report_success() {
        for flag in ["--registry", "--skills", "--mcp", "--mcp-dir"] {
            assert_eq!(run(&[flag.into(), "missing-guard-input".into()]), 2);
            assert_eq!(run(&["--check".into(), flag.into(), "--json".into()]), 2);
        }
    }

    #[test]
    fn disabled_index_requires_explicit_boolean_and_unique_connectors() {
        for v in [
            json!({"connectors":["github"]}),
            json!({"all_disabled":"true","connectors":["github"]}),
            json!({"all_disabled":true,"connectors":[]}),
            json!({"all_disabled":true,"connectors":["github","github"]}),
            json!({"all_disabled":true,"connectors":[null]}),
        ] {
            let mut out = Vec::new();
            validate_mcp(&v, &mut out);
            assert!(out.iter().any(|f| f.severity == "blocker"));
        }
    }

    #[test]
    fn incomplete_registries_cannot_validate() {
        let mut out = Vec::new();
        validate_registry(&json!({"tools":[]}), &mut out);
        assert!(out.iter().any(|f| f.severity == "blocker"));
        for v in [
            json!({"agents":{}}),
            json!({"agents":{"a":{}}}),
            json!({"agents":{"a":[]}}),
            json!({"agents":{"a":[{"id":"s","manual_required":false,"enabled":"false"}]}}),
            json!({"skill_count":2,"agents":{"a":[{"id":"s","manual_required":false,"enabled":false}]}}),
        ] {
            let mut out = Vec::new();
            validate_skills(&v, &mut out);
            assert!(out.iter().any(|f| f.severity == "blocker"));
        }
    }

    #[test]
    fn directory_must_match_declared_template_set() {
        let temp = env::temp_dir().join(format!("tool-stack-test-{}", std::process::id()));
        fs::create_dir(&temp).unwrap();
        let dir = temp.join("templates");
        fs::create_dir(&dir).unwrap();
        let index = temp.join("index.json");
        fs::write(&index, r#"{"all_disabled":true,"connectors":["one","two"]}"#).unwrap();
        let check = || run(&["--mcp".into(), index.display().to_string(),
                             "--mcp-dir".into(), dir.display().to_string()]);
        let empty = check();
        let write = |id: &str| fs::write(dir.join(format!("{id}.template.json")),
            json!({"enabled":false,"config_path_placeholder":format!("23_configs/mcp/{id}.json")}).to_string()).unwrap();
        write("one");
        let partial = check();
        write("two");
        let complete = check();
        let other = dir.join("other.template.json");
        fs::rename(dir.join("two.template.json"), &other).unwrap();
        let mismatched = check();
        fs::remove_file(other).unwrap();
        fs::remove_file(dir.join("one.template.json")).unwrap();
        fs::remove_file(index).unwrap();
        fs::remove_dir(dir).unwrap();
        fs::remove_dir(temp).unwrap();
        assert_ne!(empty, 0);
        assert_ne!(partial, 0);
        assert_eq!(complete, 0);
        assert_ne!(mismatched, 0);
    }

    #[test]
    fn ambiguous_json_is_rejected_before_it_can_be_fingerprinted() {
        for input in [
            r#"{"enabled":true,"enabled":false}"#,
            r#"{"all_disabled":false,"\u0061ll_disabled":true}"#,
            r#"{"agents":{"role":[{"enabled":true,"enabled":false}]}}"#,
        ] {
            assert!(serde_json::from_str::<CheckedValue>(input).is_err());
        }
        let input = r#"{"items":[true,false,null,"ok",-1,3,2.5]}"#;
        let parsed = serde_json::from_str::<CheckedValue>(input).unwrap();
        assert_eq!(parsed.0, serde_json::from_str::<Value>(input).unwrap());
    }
}
