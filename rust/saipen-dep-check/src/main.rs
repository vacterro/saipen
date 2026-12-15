//! Cached dependency-update decision for SAIPEN maintenance (T-2315).
//!
//! This is the Rust port of the pure half of `tools/rust_anything_update.py`:
//! the 24-hour interval cache, the offline answer, the version comparison and
//! the state transition. It never performs a network request itself; the
//! caller supplies the upstream answer as a JSON file, so the same binary is
//! deterministic and testable. The Python module remains the rollback/reference
//! implementation until parity is proven.

use std::collections::BTreeMap;
use std::fs;
use std::path::Path;
use std::process;

use serde_json::{json, Map, Value};

fn days_from_civil(y: i64, m: i64, d: i64) -> i64 {
    let y = y - if m <= 2 { 1 } else { 0 };
    let era = if y >= 0 { y } else { y - 399 } / 400;
    let yoe = y - era * 400;
    let mp = m + if m > 2 { -3 } else { 9 };
    let doy = (153 * mp + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146097 + doe - 719468
}

fn civil_from_days(z: i64) -> (i64, i64, i64) {
    let z = z + 719468;
    let era = if z >= 0 { z } else { z - 146096 } / 146097;
    let doe = z - era * 146097;
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = mp + if mp < 10 { 3 } else { -9 };
    (y + if m <= 2 { 1 } else { 0 }, m, d)
}

fn parse_utc(text: &str) -> Option<i64> {
    let bytes = text.as_bytes();
    if bytes.len() != 20
        || bytes[4] != b'-'
        || bytes[7] != b'-'
        || bytes[10] != b'T'
        || bytes[13] != b':'
        || bytes[16] != b':'
        || bytes[19] != b'Z'
    {
        return None;
    }
    let num = |start: usize, len: usize| -> Option<i64> {
        text.get(start..start + len)?.parse::<i64>().ok()
    };
    let (y, m, d) = (num(0, 4)?, num(5, 2)?, num(8, 2)?);
    let (hh, mm, ss) = (num(11, 2)?, num(14, 2)?, num(17, 2)?);
    if !(1..=12).contains(&m) || !(1..=31).contains(&d) || hh > 23 || mm > 59 || ss > 59 {
        return None;
    }
    Some(days_from_civil(y, m, d) * 86400 + hh * 3600 + mm * 60 + ss)
}

fn format_utc(epoch: i64) -> String {
    let days = epoch.div_euclid(86400);
    let seconds = epoch.rem_euclid(86400);
    let (y, m, d) = civil_from_days(days);
    format!(
        "{:04}-{:02}-{:02}T{:02}:{:02}:{:02}Z",
        y,
        m,
        d,
        seconds / 3600,
        (seconds % 3600) / 60,
        seconds % 60
    )
}

fn read_json(path: &Path) -> Map<String, Value> {
    match fs::read_to_string(path) {
        Ok(text) => match serde_json::from_str::<Value>(&text) {
            Ok(Value::Object(map)) => map,
            _ => Map::new(),
        },
        Err(_) => Map::new(),
    }
}

fn string_of(map: &Map<String, Value>, key: &str) -> Option<String> {
    map.get(key).and_then(Value::as_str).map(str::to_string)
}

fn write_state(path: Option<&Path>, state: &Map<String, Value>) -> Result<(), String> {
    let Some(target) = path else { return Ok(()) };
    if let Some(parent) = target.parent() {
        fs::create_dir_all(parent).map_err(|exc| format!("state parent unavailable: {exc}"))?;
    }
    let temporary = target.with_extension("json.tmp");
    let body = serde_json::to_string_pretty(&Value::Object(state.clone()))
        .map_err(|exc| format!("state serialization failed: {exc}"))?;
    fs::write(&temporary, body + "\n").map_err(|exc| format!("state write failed: {exc}"))?;
    fs::rename(&temporary, target).map_err(|exc| format!("state rename failed: {exc}"))?;
    Ok(())
}

fn args() -> BTreeMap<String, String> {
    let mut parsed = BTreeMap::new();
    let mut items = std::env::args().skip(1);
    while let Some(flag) = items.next() {
        if let Some(name) = flag.strip_prefix("--") {
            let value = items.next().unwrap_or_default();
            parsed.insert(name.to_string(), value);
        }
    }
    parsed
}

fn main() {
    let parsed = args();
    let state_path = parsed.get("state").map(Path::new);
    let mut state = state_path.map(read_json).unwrap_or_default();
    let current = parsed
        .get("current")
        .cloned()
        .or_else(|| string_of(&state, "current_version"))
        .unwrap_or_default();
    if !current.is_empty() {
        state.insert("current_version".into(), json!(current));
    }
    let interval_hours: f64 = match parsed.get("interval-hours") {
        None => 24.0,
        Some(value) => match value.parse::<f64>() {
            Ok(number) if number.is_finite() && number >= 0.0 => number,
            _ => {
                println!(
                    "{}",
                    json!({"ok": false, "code": "INVALID_INTERVAL",
                           "detail": format!("interval_hours is not a finite non-negative number: {value}")})
                );
                process::exit(2);
            }
        },
    };
    let now: i64 = match parsed.get("now-epoch") {
        None => std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_secs() as i64)
            .unwrap_or(0),
        Some(value) => match value.parse::<i64>() {
            Ok(number) => number,
            Err(_) => {
                println!(
                    "{}",
                    json!({"ok": false, "code": "INVALID_NOW",
                           "detail": format!("now_epoch is not an integer: {value}")})
                );
                process::exit(2);
            }
        },
    };
    // The deliberate inversion exists only in a test-only build.
    let wrong = cfg!(feature = "wrong-port") && parsed.contains_key("wrong");

    if let Some(last) = string_of(&state, "last_check_utc").and_then(|v| parse_utc(&v)) {
        let age = (now - last) as f64;
        if age >= 0.0 && age < interval_hours * 3600.0 {
            let result = json!({
                "ok": true,
                "code": "CACHED",
                "current_version": current,
                "latest_version": string_of(&state, "latest_version"),
                "checksum": string_of(&state, "checksum"),
                "last_check_utc": string_of(&state, "last_check_utc"),
                "interval_hours": interval_hours,
            });
            println!("{result}");
            return;
        }
    }

    state.insert("last_attempt_utc".into(), json!(format_utc(now)));
    let offline_detail = parsed
        .get("offline-detail")
        .cloned()
        .unwrap_or_else(|| "no upstream answer".to_string());
    let upstream = parsed
        .get("upstream")
        .and_then(|path| fs::read_to_string(path).ok())
        .and_then(|text| serde_json::from_str::<Value>(&text).ok())
        .and_then(|value| value.as_object().cloned());
    let Some(upstream) = upstream else {
        state.insert("last_result".into(), json!("OFFLINE"));
        state.insert("last_error".into(), json!(offline_detail));
        if let Err(exc) = write_state(state_path, &state) {
            println!(
                "{}",
                json!({"ok": false, "code": "STATE_WRITE_FAILED", "detail": exc})
            );
            process::exit(1);
        }
        let result = json!({
            "ok": true,
            "code": "OFFLINE",
            "current_version": current,
            "latest_version": string_of(&state, "latest_version"),
            "detail": offline_detail,
            "interval_hours": interval_hours,
        });
        println!("{result}");
        return;
    };
    let version = string_of(&upstream, "version").unwrap_or_default();
    let checksum = string_of(&upstream, "checksum").unwrap_or_default();
    if version.is_empty() || checksum.is_empty() {
        state.insert("last_result".into(), json!("OFFLINE"));
        state.insert("last_error".into(), json!("upstream answer incomplete"));
        if let Err(exc) = write_state(state_path, &state) {
            println!(
                "{}",
                json!({"ok": false, "code": "STATE_WRITE_FAILED", "detail": exc})
            );
            process::exit(1);
        }
        let result = json!({
            "ok": true,
            "code": "OFFLINE",
            "current_version": current,
            "detail": "upstream answer incomplete",
            "interval_hours": interval_hours,
        });
        println!("{result}");
        return;
    }
    state.insert("latest_version".into(), json!(version));
    state.insert("checksum".into(), json!(checksum));
    state.insert("last_check_utc".into(), json!(format_utc(now)));
    state.insert("last_result".into(), json!("CHECKED"));
    state.remove("last_error");
    if let Err(exc) = write_state(state_path, &state) {
        println!(
            "{}",
            json!({"ok": false, "code": "STATE_WRITE_FAILED", "detail": exc})
        );
        process::exit(1);
    }

    let mut code = if current != version {
        "UPDATE_AVAILABLE"
    } else {
        "CURRENT"
    };
    if wrong {
        code = if code == "UPDATE_AVAILABLE" {
            "CURRENT"
        } else {
            "UPDATE_AVAILABLE"
        };
    }
    let result = json!({
        "ok": true,
        "code": code,
        "current_version": current,
        "latest_version": version,
        "checksum": checksum,
        "last_check_utc": string_of(&state, "last_check_utc"),
        "interval_hours": interval_hours,
    });
    println!("{result}");
    process::exit(0);
}
