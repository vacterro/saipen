//! Rust port of the SAIPEN admission-doctor classification (T-2317).
//!
//! The migrated slice is the pure `classify_blocked_ticket` decision and the
//! SRC-078 receipt-citation check. It reads JSON from stdin/files and writes
//! the same diagnostic envelope as the Python owner. The Python module stays
//! the rollback path until parity is proven; `--wrong` deliberately breaks the
//! decision so the parity control can catch a silent change.

use std::collections::BTreeMap;
use std::fs;
use std::io::Read;
use std::path::Path;

use serde_json::{json, Map, Value};

const A: &str = "A_VALID_AUTHORITY_NOT_PROPAGATED";
const B: &str = "B_RESTRICTIVE_DEPENDENCY";
const C: &str = "C_TICKET_ADMISSION_INCOMPLETE";
const D: &str = "D_OWNERSHIP_COLLISION";
const E: &str = "E_OPERATOR_PROVENANCE_INSUFFICIENT";
const F: &str = "F_EXPLICIT_AUTHORIZATION_REQUIRED";
const G: &str = "G_PROTOCOL_INCONSISTENT";

fn s(map: &Map<String, Value>, key: &str) -> String {
    map.get(key)
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string()
}

fn flag(map: &Map<String, Value>, key: &str) -> bool {
    map.get(key).and_then(Value::as_bool).unwrap_or(false)
}

fn needs(map: &Map<String, Value>) -> Vec<String> {
    map.get("needs")
        .and_then(Value::as_array)
        .map(|items| {
            items
                .iter()
                .filter_map(Value::as_str)
                .map(str::to_string)
                .collect()
        })
        .unwrap_or_default()
}

fn or_default(state: &Map<String, Value>, key: &str, fallback: &str) -> String {
    match state.get(key) {
        Some(Value::String(text)) => text.clone(),
        Some(_) => fallback.to_string(),
        None => fallback.to_string(),
    }
}

fn auth_string(state: &Map<String, Value>) -> String {
    format!(
        "source={} scope={} intent={}",
        or_default(state, "authority_source", "none"),
        or_default(state, "continuation_authority", "none"),
        or_default(state, "execution_intent", "none"),
    )
}

fn decision(
    blocked: String,
    state: &Map<String, Value>,
    missing: String,
    approval: String,
    refusal: String,
    safe: String,
    recording: String,
) -> Value {
    json!({
        "blocked_operation": blocked,
        "existing_authority": auth_string(state),
        "missing_authorization": missing,
        "consequences_approval": approval,
        "consequences_refusal": refusal,
        "safe_default": safe,
        "recording_mechanism": recording,
    })
}

fn classify(
    ticket: &Map<String, Value>,
    board: &[Map<String, Value>],
    state: &Map<String, Value>,
    wrong: bool,
) -> Value {
    let tid = if s(ticket, "id").is_empty() {
        "unknown".to_string()
    } else {
        s(ticket, "id")
    };
    let blocker = s(ticket, "blocker").trim().to_string();
    let need_list = needs(ticket);
    let active = board.iter().find(|row| s(row, "section") == "## DOING");
    let active_tid = active.map(|row| s(row, "id")).filter(|id| !id.is_empty());
    let mut causes: Vec<&str> = Vec::new();
    let mut decision_req: Option<Value> = None;

    if let Some(active) = &active_tid {
        if active != &tid {
            causes.push(D);
        }
    }
    if !blocker.is_empty() {
        causes.push(F);
        decision_req = Some(decision(
            format!("saipen ticket unblock {tid}"),
            state,
            format!("Explicit operator directive or evidence to clear blocker: {blocker}"),
            format!("Ticket {tid} is unblocked and eligible for admission/work"),
            format!("Ticket {tid} remains held and paused on BOARD"),
            format!("Keep {tid} blocked under {blocker}"),
            format!("saipen ticket unblock {tid} '<directive>'"),
        ));
    }
    let by_id: BTreeMap<String, &Map<String, Value>> =
        board.iter().map(|row| (s(row, "id"), row)).collect();
    let unmet: Vec<String> = need_list
        .iter()
        .filter(|need| {
            by_id
                .get(*need)
                .map(|row| s(row, "section") != "## DONE")
                .unwrap_or(true)
        })
        .cloned()
        .collect();
    let mut hardware = false;
    for need in &unmet {
        if let Some(parent) = by_id.get(need) {
            let verify = s(parent, "verify");
            let parent_blocker = s(parent, "blocker");
            if verify.contains("HARDWARE_REAL")
                || verify.contains("FIDO")
                || verify.contains("YubiKey")
                || parent_blocker.contains("HARDWARE_REAL")
            {
                hardware = true;
            }
        }
    }
    if !unmet.is_empty() {
        if hardware {
            causes.push(B);
        } else {
            causes.push(F);
        }
    }
    let witness = s(ticket, "request_witness");
    let continuation = s(state, "continuation_authority");
    let valve = s(state, "safety_valve_mode");
    let provenance = (witness == "model_supplied" && continuation == "operator_required")
        || flag(ticket, "freebuff_provenance_missing")
        || (witness == "model_supplied" && valve == "hard_wait");
    if provenance {
        if !causes.contains(&E) {
            causes.push(E);
        }
        if decision_req.is_none() {
            let phase = or_default(state, "phase", "SCOUT");
            decision_req = Some(decision(
                format!("PHASE {phase} {tid}"),
                state,
                "Independently verified native operator-event proof from the actual execution host (such as Antigravity, ZAICODE, Claude, OpenCode, or FreeBuff when supported) for the original task and bounded action; matching task files, hashes or host_ingress envelopes alone cannot satisfy the operator_required safety valve".to_string(),
                format!("Ticket {tid} is admitted with trusted operator provenance"),
                format!("Ticket {tid} remains held under operator_required hard_wait"),
                "Maintain hard_wait; do not admit model_supplied text as operator authority".to_string(),
                "The native host issues operator_origin through the separated authority broker, registers its actual worker, and transports the proof through host_ingress; routine approval stays in the host UI".to_string(),
            ));
        }
    }
    let mut primary = causes.first().copied().unwrap_or(G);
    if wrong {
        // Deliberate inversion for the parity control: a wrong port must not
        // match the Python owner.
        primary = if primary == G { A } else { G };
    }
    let causes_json: Vec<&str> = if wrong {
        let mut inverted = causes.clone();
        inverted.push(C);
        inverted
    } else {
        causes.clone()
    };
    json!({
        "ticket": tid,
        "primary_cause": primary,
        "causes": causes_json,
        "unmet_needs": unmet,
        "has_hardware_dependency": hardware,
        "separable_software_remediation": hardware,
        "decision_request": decision_req,
    })
}

fn src078(root: &Path, wrong: bool) -> Value {
    let cov = root
        .join(".saipen")
        .join("archive")
        .join("source")
        .join("SRC-078.coverage.json");
    let Ok(text) = fs::read_to_string(&cov) else {
        return json!({
            "ok": false,
            "status": "SRC078_NOT_FOUND",
            "detail": format!("File {} does not exist", cov.display()),
        });
    };
    let Ok(data) = serde_json::from_str::<Value>(&text) else {
        return json!({"ok": false, "status": "SRC078_NOT_FOUND",
                      "detail": "coverage is not valid JSON"});
    };
    let requirements = data.get("requirements").and_then(Value::as_object);
    let Some(requirements) = requirements else {
        return json!({"ok": false, "status": "SRC078_NOT_FOUND",
                      "detail": "coverage carries no requirements"});
    };
    let mut colliding = 0usize;
    for entry in requirements.values() {
        let evidence = entry.get("evidence").and_then(Value::as_str).unwrap_or("");
        if is_collision(evidence) {
            colliding += 1;
        }
    }
    let mut collision = colliding > 0;
    if wrong {
        collision = !collision;
    }
    json!({
        "ok": true,
        "total_requirements": requirements.len(),
        "colliding_citations_count": colliding,
        "is_receipt_citation_collision": collision,
        "root_cause": "Local receipt requirement identifiers (CORE-001..CORE-026 / E-001..E-026) were entered into the coverage evidence field instead of canonical LOG event IDs",
        "remediation_design": "Non-destructive evidence reference mapping: retain canonical historical LOG untouched; schedule explicit metadata repair under independent ticket to map receipt clauses to their actual verification events (E-2800..E-3052, E-3220)",
        "reopen_t260_required": false,
    })
}

fn is_collision(text: &str) -> bool {
    // `E-0\d{2}` in full: exactly E-, 0, two digits.
    let bytes = text.as_bytes();
    bytes.len() == 5
        && bytes[0] == b'E'
        && bytes[1] == b'-'
        && bytes[2] == b'0'
        && bytes[3].is_ascii_digit()
        && bytes[4].is_ascii_digit()
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    // Deliberate inversion exists only in the test-only `wrong-port` build.
    let wrong = cfg!(feature = "wrong-port") && args.iter().any(|arg| arg == "--wrong");
    let mode = args.first().map(String::as_str).unwrap_or("");
    match mode {
        "classify" => {
            let mut text = String::new();
            if std::io::stdin().read_to_string(&mut text).is_err() {
                println!("{}", json!({"ok": false, "code": "BAD_INPUT"}));
                return;
            }
            let Ok(document) = serde_json::from_str::<Value>(&text) else {
                println!("{}", json!({"ok": false, "code": "BAD_INPUT"}));
                return;
            };
            let ticket = document
                .get("ticket")
                .and_then(Value::as_object)
                .cloned()
                .unwrap_or_default();
            let state = document
                .get("state")
                .and_then(Value::as_object)
                .cloned()
                .unwrap_or_default();
            let board: Vec<Map<String, Value>> = document
                .get("board")
                .and_then(Value::as_array)
                .map(|rows| rows.iter().filter_map(Value::as_object).cloned().collect())
                .unwrap_or_default();
            println!("{}", classify(&ticket, &board, &state, wrong));
        }
        "src078" => {
            let root = args
                .iter()
                .skip(1)
                .find(|arg| !arg.starts_with("--"))
                .cloned()
                .unwrap_or_else(|| ".".to_string());
            println!("{}", src078(Path::new(&root), wrong));
        }
        _ => {
            println!(
                "{}",
                json!({"ok": false, "code": "USAGE",
                       "detail": "saipen-admission-doctor classify < input.json | src078 <root> [--wrong]"})
            );
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn obj(v: Value) -> Map<String, Value> {
        v.as_object().cloned().unwrap_or_default()
    }

    #[test]
    fn clean_active_ticket_reports_protocol_inconsistent_when_no_cause() {
        let out = classify(
            &obj(json!({"id": "T-1"})),
            &[obj(json!({"id": "T-1", "section": "## DOING"}))],
            &obj(json!({"phase": "SCOUT"})),
            false,
        );
        assert_eq!(out["primary_cause"], G);
        assert!(out["decision_request"].is_null());
    }

    #[test]
    fn ownership_blocker_and_hardware_needs_ordered_deterministically() {
        let out = classify(
            &obj(json!({"id": "T-1", "blocker": "WAIT_USER_DECISION", "needs": ["T-9"]})),
            &[
                obj(json!({"id": "T-2", "section": "## DOING"})),
                obj(json!({"id": "T-9", "section": "## BLOCKED", "verify": "HARDWARE_REAL"})),
            ],
            &obj(json!({"phase": "VERIFY"})),
            false,
        );
        assert_eq!(out["primary_cause"], D);
        assert_eq!(out["causes"], json!([D, F, B]));
        assert_eq!(out["has_hardware_dependency"], json!(true));
        assert_eq!(out["separable_software_remediation"], json!(true));
        assert!(out["decision_request"].is_object());
    }

    #[test]
    fn provenance_insufficient_detected_for_model_supplied_hard_wait() {
        let out = classify(
            &obj(json!({"id": "T-1", "request_witness": "model_supplied"})),
            &[obj(json!({"id": "T-1", "section": "## DOING"}))],
            &obj(json!({
                "phase": "BUILD",
                "continuation_authority": "operator_required",
                "safety_valve_mode": "hard_wait"
            })),
            false,
        );
        assert_eq!(out["primary_cause"], E);
        assert!(out["decision_request"]["missing_authorization"]
            .as_str()
            .unwrap_or("")
            .contains("native operator-event proof"));
    }

    #[test]
    fn citation_collision_matches_exact_e0xx_width() {
        assert!(is_collision("E-001"));
        assert!(is_collision("E-099"));
        assert!(!is_collision("E-2799"));
        assert!(!is_collision("E-02"));
        assert!(!is_collision("E-100"));
    }
}
