//! Exercise Cargo's own build. Never discover and run a binary from PATH or a checkout.
use serde_json::{Value, json};
use std::path::Path;
use std::process::Command;

fn check(args: &[&str], code: i32) -> Value {
    let output = Command::new(env!("CARGO_BIN_EXE_tool_stack_guard"))
        .current_dir(
            Path::new(env!("CARGO_MANIFEST_DIR"))
                .ancestors()
                .nth(2)
                .unwrap(),
        )
        .args(args)
        .arg("--json")
        .output()
        .unwrap();
    let report: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(output.status.code(), Some(code));
    assert_eq!(report["ok"], code == 0);
    assert_eq!(report["fail_closed"], true);
    report
}

#[test]
fn shipped_inputs_have_all_four_fingerprints() {
    let report = check(&["--check"], 0);
    assert_eq!(report["blocker_count"], 0);
    let hashes = report["fingerprints"].as_object().unwrap();
    assert_eq!(hashes.len(), 4);
    for key in ["registry", "mcp", "mcp_templates", "skills"] {
        let hash = hashes[key].as_str().unwrap();
        assert_eq!(hash.len(), 16);
        assert!(
            hash.bytes()
                .all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase())
        );
    }
}

#[test]
fn registry_errors_and_blockers_have_distinct_exits() {
    let dir = std::env::temp_dir().join(format!("tool-stack-cli-{}", std::process::id()));
    std::fs::create_dir(&dir).unwrap();
    let path = dir.join("registry.json");
    let args = ["--registry", path.to_str().unwrap()];
    std::fs::write(&path, "{ invalid JSON ").unwrap();
    check(&args, 2);

    let input = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../14_context/tool_intake/tool_registry.json");
    let mut registry: Value = serde_json::from_slice(&std::fs::read(input).unwrap()).unwrap();
    let mut tool = registry["tools"][0].clone();
    tool["notes"] = json!("reason: synthetic marker password=");
    registry["tools"] = json!([tool, tool]);
    std::fs::write(&path, registry.to_string()).unwrap();
    let report = check(&args, 1);
    std::fs::remove_file(path).unwrap();
    std::fs::remove_dir(dir).unwrap();
    for code in ["duplicate_id", "secret_like_value"] {
        assert!(
            report["findings"]
                .as_array()
                .unwrap()
                .iter()
                .any(|f| f["code"] == code)
        );
    }
}

#[test]
fn the_skills_file_needs_consistent_summary_counts() {
    let path = std::env::temp_dir().join(format!("tool-stack-counts-{}", std::process::id()));
    std::fs::create_dir(&path).unwrap();
    let file = path.join("skills.json");
    let args = ["--skills", file.to_str().unwrap()];
    let mut registry = json!({
        "agents":{"reviewer":[{"id":"one","enabled":false,"manual_required":true}]},
        "agent_count":1,
    });
    let write = |v: &Value| std::fs::write(&file, v.to_string()).unwrap();
    write(&registry);
    check(&args, 1);
    for value in [json!("1"), json!(true), json!(9)] {
        registry["skill_count"] = value;
        write(&registry);
        check(&args, 1);
    }
    registry["skill_count"] = json!(1);
    write(&registry);
    check(&args, 0);
    registry.as_object_mut().unwrap().remove("agent_count");
    write(&registry);
    check(&args, 1);
    std::fs::remove_file(file).unwrap();
    std::fs::remove_dir(path).unwrap();
}
