use serde_json::Value;
use std::{env, fs, path::Path, process::Command};

fn check(args: &[&str], exit: i32) -> Value {
    let result = Command::new(env!("CARGO_BIN_EXE_assistant_productivity_guard"))
        .current_dir("../..")
        .args(args)
        .output()
        .unwrap();
    assert_eq!(result.status.code(), Some(exit));
    assert!(result.stderr.is_empty());
    let raw = String::from_utf8(result.stdout).unwrap();
    assert!(!raw.contains("private-fixture"));
    let report: Value = serde_json::from_str(&raw).unwrap();
    assert_eq!(report["checker"], "assistant_productivity_guard");
    assert_eq!(report["ok"], exit == 0);
    report
}

#[test]
fn check_forms_produce_the_same_ten_fingerprints() {
    let report = check(&["--check", "--json"], 0);
    assert_eq!(report["validated_file_count"], 10);
    let hashes = report["fingerprints"].as_object().unwrap();
    assert_eq!(hashes.len(), 10);
    for hash in hashes.values() {
        let hex = hash.as_str().unwrap();
        assert_eq!(hex.len(), 16);
        assert!(hex.bytes().all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase()));
    }
    assert_eq!(report, check(&["--check"], 0));
    assert_eq!(report, check(&["--check", "--json", "--repo-root", "."], 0));
}

#[test]
fn malformed_options_never_check_the_default_root() {
    for args in [
        &[][..], &["--json"], &["--check", "--check"], &["--check", "--json", "--json"],
        &["--check", "--json", "--private-fixture"], &["--check", "private-fixture"],
        &["--check", "--repo-root"], &["--check", "--repo-root", "--json"],
        &["--check", "--repo-root", ""], &["--check", "--repo-root", "  "],
        &["--check", "--repo-root", ".", "--repo-root", "."],
    ] {
        assert_eq!(check(args, 2)["validated_file_count"], 0);
    }
}

#[test]
fn only_successful_inputs_count_and_diagnostics_are_relative() {
    let root = env::temp_dir().join(format!("private-fixture-{}", std::process::id()));
    fs::create_dir(&root).unwrap();
    let file = "23_configs/assistant_productivity/codex_productivity.example.json";
    let path = root.join(file);
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    let args = ["--check", "--json", "--repo-root", root.to_str().unwrap()];
    let missing = check(&args, 1);
    assert_eq!(missing["validated_file_count"], 0);
    fs::copy(Path::new("../..").join(file), &path).unwrap();
    let partial = check(&args, 1);
    assert_eq!(partial["validated_file_count"], 1);
    assert!(partial["fingerprints"][file].is_string());
    for invalid in [
        "{",
        r#"{"private-fixture-key":{"command":["private-fixture-value"]}}"#,
        r#"[{"id":"private-fixture-id"},{"id":"private-fixture-id"}]"#,
    ] {
        fs::write(&path, invalid).unwrap();
        let report = check(&args, 1);
        assert_eq!(report["validated_file_count"], 0);
        assert!(report["fingerprints"].as_object().unwrap().is_empty());
        let findings = report["findings"].as_array().unwrap();
        assert_eq!(report["blocker_count"], findings.len());
        assert!(findings.iter().all(|f| f["location"].as_str().unwrap().starts_with("23_configs/")));
    }
    fs::remove_dir_all(root).unwrap();
}
