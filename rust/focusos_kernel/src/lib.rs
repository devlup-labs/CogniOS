use std::borrow::Cow;
use std::collections::HashSet;

mod actuation;
mod os_doctor_core;
mod proc_scanner;
mod telemetry;

use once_cell::sync::Lazy;
use pyo3::exceptions::{PyIOError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList};
use regex::{escape, RegexSet};
use serde::Deserialize;
use serde_json::Value;

const FOCUSOS_KERNEL_API_VERSION: u32 = 2;
const PROCESS_VOCAB_JSON: &str = include_str!("../../../focusos/rules/process_vocab.json");

const BUCKET_NAMES: [&str; 6] = [
    "COMPILATION",
    "CODING",
    "BROWSING",
    "VIDEO_CALL",
    "GAMING",
    "MEDIA_PROCESSING",
];

struct VocabConfig {
    bucket_regex: RegexSet,
    protected_regex: RegexSet,
    protected_prefixes: Vec<String>,
    non_bucket_binaries: Vec<String>,
    feature_regex: RegexSet,
    infra_exclude: Vec<String>,
}

fn json_string_list(root: &Value, pointer_keys: &[&str]) -> Vec<String> {
    let mut cur = root;
    for k in pointer_keys {
        cur = match cur.get(*k) {
            Some(v) => v,
            None => return Vec::new(),
        };
    }
    cur.as_array()
        .map(|arr| {
            arr.iter()
                .filter_map(|v| v.as_str().map(|s| s.to_ascii_lowercase()))
                .collect()
        })
        .unwrap_or_default()
}

fn build_delimited_pattern(tokens: &[String]) -> String {
    let joined: Vec<String> = tokens.iter().map(|t| escape(t)).collect();
    format!(r"(?:^|[^a-z0-9])(?:{})(?:[^a-z0-9]|$)", joined.join("|"))
}

static VOCAB: Lazy<VocabConfig> = Lazy::new(|| {
    let root: Value =
        serde_json::from_str(PROCESS_VOCAB_JSON).expect("valid process_vocab.json asset");

    let bucket_patterns: Vec<String> = BUCKET_NAMES
        .iter()
        .map(|b| build_delimited_pattern(&json_string_list(&root, &["buckets", b])))
        .collect();
    let bucket_regex = RegexSet::new(bucket_patterns).expect("valid bucket RegexSet");

    let protected_tokens = json_string_list(&root, &["protected"]);
    let protected_regex = RegexSet::new(vec![build_delimited_pattern(&protected_tokens)])
        .expect("valid protected RegexSet");

    let protected_prefixes = json_string_list(&root, &["protected_prefixes"]);
    let non_bucket_binaries = json_string_list(&root, &["non_bucket_binaries"]);

    let feature_patterns = vec![
        build_delimited_pattern(&json_string_list(&root, &["feature_tokens", "vscode"])),
        build_delimited_pattern(&json_string_list(&root, &["feature_tokens", "browser"])),
        build_delimited_pattern(&json_string_list(&root, &["feature_tokens", "compiler"])),
    ];
    let feature_regex = RegexSet::new(feature_patterns).expect("valid feature RegexSet");
    let infra_exclude = json_string_list(&root, &["feature_tokens", "infra_exclude"]);

    VocabConfig {
        bucket_regex,
        protected_regex,
        protected_prefixes,
        non_bucket_binaries,
        feature_regex,
        infra_exclude,
    }
});

#[inline]
fn finite_or_zero(val: f64) -> f64 {
    if val.is_finite() {
        val
    } else {
        0.0
    }
}

#[inline]
fn normalize_proc_name_slice(proc_name: &str) -> String {
    let trimmed = proc_name.trim().to_ascii_lowercase();
    match trimmed.rsplit_once('/') {
        Some((_, base)) => base.to_string(),
        None => trimmed,
    }
}

#[inline]
fn is_non_bucket_binary(name_lower: &str) -> bool {
    let cfg = &*VOCAB;
    if cfg
        .non_bucket_binaries
        .iter()
        .any(|prefix| name_lower.starts_with(prefix.as_str()))
    {
        return true;
    }
    name_lower.starts_with("ld-") && name_lower.contains(".so")
}

#[inline]
pub(crate) fn round_places(val: f64, decimals: i32) -> f64 {
    if !val.is_finite() {
        return 0.0;
    }
    let factor = 10_f64.powi(decimals);
    let scaled = val * factor;
    if (scaled - scaled.floor() - 0.5).abs() > 1e-7 {
        return scaled.round_ties_even() / factor;
    }
    format!("{:.*}", decimals.max(0) as usize, val)
        .parse::<f64>()
        .unwrap_or_else(|_| scaled.round_ties_even() / factor)
}

#[inline]
pub(crate) fn match_bucket_internal(proc_name: &str) -> Option<&'static str> {
    if proc_name.is_empty() {
        return None;
    }
    let name_lower = normalize_proc_name_slice(proc_name);
    if name_lower.is_empty() || is_non_bucket_binary(&name_lower) {
        return None;
    }
    let matches = VOCAB.bucket_regex.matches(&name_lower);
    matches.into_iter().next().map(|idx| BUCKET_NAMES[idx])
}

#[inline]
pub(crate) fn is_protected_internal(proc_name: &str) -> bool {
    if proc_name.is_empty() {
        return true;
    }
    let raw_lower = proc_name.trim().to_ascii_lowercase();
    if raw_lower.is_empty() {
        return true;
    }
    let prefixes = &VOCAB.protected_prefixes;
    if prefixes.iter().any(|p| raw_lower.starts_with(p.as_str())) {
        return true;
    }
    let name_lower = match raw_lower.rsplit_once('/') {
        Some((_, base)) => base,
        None => raw_lower.as_str(),
    };
    if name_lower.is_empty() || prefixes.iter().any(|p| name_lower.starts_with(p.as_str())) {
        return true;
    }
    VOCAB.protected_regex.is_match(name_lower)
}

#[pyfunction]
pub fn match_process_to_bucket_rs(proc_name: Option<&str>) -> Option<&'static str> {
    proc_name.and_then(match_bucket_internal)
}

#[pyfunction]
pub fn match_processes_batch_rs(
    py: Python<'_>,
    proc_names: Vec<String>,
) -> Vec<Option<&'static str>> {
    py.allow_threads(|| {
        proc_names
            .iter()
            .map(|s| match_bucket_internal(s))
            .collect()
    })
}

#[pyfunction]
pub fn is_protected_process_rs(proc_name: Option<&str>) -> bool {
    match proc_name {
        Some(s) => is_protected_internal(s),
        None => true,
    }
}

#[inline]
fn compute_cpu_attribution_core(
    bucket_cpu_sum: f64,
    system_cpu_used: f64,
    total_cores: i64,
    denominator: &str,
) -> f64 {
    let b_cpu = finite_or_zero(bucket_cpu_sum);
    let s_cpu = finite_or_zero(system_cpu_used);
    if s_cpu <= 0.1 || b_cpu <= 0.0 {
        return 0.0;
    }
    let cores = total_cores.max(1) as f64;
    let bucket_norm_cpu = b_cpu / cores;
    let attr = if denominator == "host_capacity" {
        bucket_norm_cpu / 100.0
    } else {
        bucket_norm_cpu / s_cpu.max(0.1)
    };
    round_places(attr, 4).clamp(0.0, 1.0)
}

#[inline]
fn compute_ram_attribution_core(bucket_rss_mb: f64, system_rss_used_mb: f64) -> f64 {
    let b_ram = finite_or_zero(bucket_rss_mb);
    let s_ram = finite_or_zero(system_rss_used_mb);
    if s_ram <= 1.0 || b_ram <= 0.0 {
        return 0.0;
    }
    let attr = b_ram / s_ram;
    round_places(attr, 4).clamp(0.0, 1.0)
}

#[inline]
fn compute_evidence_score_core(matched_proc_count: i64, bucket: &str) -> f64 {
    if matched_proc_count <= 0 {
        return 0.0;
    }
    let weight = match bucket {
        "COMPILATION" => 1.0,
        "GAMING" => 0.9,
        "MEDIA_PROCESSING" => 0.85,
        "VIDEO_CALL" => 0.80,
        "CODING" | "BROWSING" => 0.7,
        _ => 0.6,
    };
    round_places((matched_proc_count as f64) * weight, 2)
}

#[inline]
fn compute_workload_score_core(
    cpu_attr: f64,
    ram_attr: f64,
    evidence_score: f64,
    persistence_ratio: f64,
    w_cpu: f64,
    w_ram: f64,
    w_evidence: f64,
    w_persistence: f64,
) -> f64 {
    let c_attr = finite_or_zero(cpu_attr);
    let r_attr = finite_or_zero(ram_attr);
    let ev = finite_or_zero(evidence_score);
    let p_ratio = finite_or_zero(persistence_ratio).clamp(0.0, 1.0);
    if c_attr <= 0.0 && r_attr <= 0.0 && ev <= 0.0 {
        return 0.0;
    }
    let norm_evidence = (ev / 3.0).clamp(0.0, 1.0);
    let score = finite_or_zero(w_cpu) * c_attr
        + finite_or_zero(w_ram) * r_attr
        + finite_or_zero(w_evidence) * norm_evidence
        + finite_or_zero(w_persistence) * p_ratio;
    round_places(score, 4)
}

#[pyfunction]
#[pyo3(signature = (bucket_cpu_sum, system_cpu_used, total_cores=1, denominator="active_load"))]
pub fn compute_cpu_attribution_rs(
    bucket_cpu_sum: f64,
    system_cpu_used: f64,
    total_cores: i64,
    denominator: &str,
) -> f64 {
    compute_cpu_attribution_core(bucket_cpu_sum, system_cpu_used, total_cores, denominator)
}

#[pyfunction]
#[pyo3(signature = (bucket_rss_mb, system_rss_used_mb, _denominator="used_memory"))]
pub fn compute_ram_attribution_rs(
    bucket_rss_mb: f64,
    system_rss_used_mb: f64,
    _denominator: &str,
) -> f64 {
    compute_ram_attribution_core(bucket_rss_mb, system_rss_used_mb)
}

#[pyfunction]
pub fn compute_evidence_score_rs(matched_proc_count: i64, bucket: &str) -> f64 {
    compute_evidence_score_core(matched_proc_count, bucket)
}

#[pyfunction]
#[pyo3(signature = (cpu_attr, ram_attr, evidence_score, persistence_ratio=1.0, w_cpu=0.55, w_ram=0.20, w_evidence=0.15, w_persistence=0.10))]
#[allow(clippy::too_many_arguments)]
pub fn compute_workload_score_rs(
    cpu_attr: f64,
    ram_attr: f64,
    evidence_score: f64,
    persistence_ratio: f64,
    w_cpu: f64,
    w_ram: f64,
    w_evidence: f64,
    w_persistence: f64,
) -> f64 {
    compute_workload_score_core(
        cpu_attr,
        ram_attr,
        evidence_score,
        persistence_ratio,
        w_cpu,
        w_ram,
        w_evidence,
        w_persistence,
    )
}

fn normalize_nonfinite_json_tokens(s: &str) -> Cow<'_, str> {
    if !s.contains("NaN") && !s.contains("Infinity") {
        return Cow::Borrowed(s);
    }
    let bytes = s.as_bytes();
    let mut out = String::with_capacity(s.len());
    let mut i = 0usize;
    let mut in_str = false;
    let mut escaped = false;
    while i < bytes.len() {
        let b = bytes[i];
        if in_str {
            out.push(b as char);
            if escaped {
                escaped = false;
            } else if b == b'\\' {
                escaped = true;
            } else if b == b'"' {
                in_str = false;
            }
            i += 1;
            continue;
        }
        if b == b'"' {
            in_str = true;
            out.push('"');
            i += 1;
            continue;
        }
        let prev_delim = i == 0
            || matches!(bytes[i - 1], b'[' | b',' | b':' | b' ' | b'\t' | b'\r' | b'\n');
        if prev_delim {
            let rem = &s[i..];
            if rem.starts_with("NaN") {
                let after = bytes.get(i + 3).copied();
                if after.map_or(true, |c| matches!(c, b']' | b',' | b'}' | b' ' | b'\t' | b'\r' | b'\n')) {
                    out.push_str("null");
                    i += 3;
                    continue;
                }
            } else if rem.starts_with("-Infinity") {
                let after = bytes.get(i + 9).copied();
                if after.map_or(true, |c| matches!(c, b']' | b',' | b'}' | b' ' | b'\t' | b'\r' | b'\n')) {
                    out.push_str("null");
                    i += 9;
                    continue;
                }
            } else if rem.starts_with("Infinity") {
                let after = bytes.get(i + 8).copied();
                if after.map_or(true, |c| matches!(c, b']' | b',' | b'}' | b' ' | b'\t' | b'\r' | b'\n')) {
                    out.push_str("null");
                    i += 8;
                    continue;
                }
            }
        }
        out.push(b as char);
        i += 1;
    }
    Cow::Owned(out)
}

#[inline]
fn extract_json_f64(v: &Value) -> Option<f64> {
    if let Some(n) = v.as_f64() {
        Some(if n.is_finite() { n } else { 0.0 })
    } else if let Some(s) = v.as_str() {
        s.trim()
            .parse::<f64>()
            .ok()
            .map(|n| if n.is_finite() { n } else { 0.0 })
    } else {
        None
    }
}

fn scan_process_flags(process_data: &[String]) -> (f64, f64, f64) {
    let mut vscode_active = false;
    let mut browser_active = false;
    let mut compiler_active = false;
    let mut seen: HashSet<&str> = HashSet::new();
    let cfg = &*VOCAB;

    for raw in process_data {
        let trimmed = raw.trim();
        if trimmed.is_empty() || !seen.insert(trimmed) {
            continue;
        }
        if trimmed.starts_with('[') {
            let norm_json = normalize_nonfinite_json_tokens(trimmed);
            if let Ok(Value::Array(items)) = serde_json::from_str::<Value>(&norm_json) {
                for item in items {
                    let (name_str, _cpu_val) = match &item {
                        Value::Array(arr) if !arr.is_empty() => {
                            let n = arr[0].as_str().unwrap_or("");
                            let c = arr.get(1).and_then(extract_json_f64).unwrap_or(0.0);
                            (n, c)
                        }
                        Value::Object(map) => {
                            let n = map.get("name").and_then(|v| v.as_str()).unwrap_or("");
                            let cp = map.get("cpu_percent").and_then(extract_json_f64);
                            let c = match cp {
                                Some(v) if v != 0.0 => v,
                                _ => map.get("cpu").and_then(extract_json_f64).unwrap_or(0.0),
                            };
                            (n, c)
                        }
                        _ => continue,
                    };
                    if name_str.is_empty() {
                        continue;
                    }
                    let name_lower = normalize_proc_name_slice(name_str);
                    if name_lower.is_empty() || is_non_bucket_binary(&name_lower) {
                        continue;
                    }
                    let matches = cfg.feature_regex.matches(&name_lower);
                    if matches.matched(0) {
                        vscode_active = true;
                    }
                    if matches.matched(1) {
                        browser_active = true;
                    }
                    if !compiler_active {
                        let is_infra = cfg
                            .infra_exclude
                            .iter()
                            .any(|sub| name_lower.contains(sub.as_str()));
                        if !is_infra && matches.matched(2) {
                            compiler_active = true;
                        }
                    }
                    if vscode_active && browser_active && compiler_active {
                        return (1.0, 1.0, 1.0);
                    }
                }
                continue;
            }
        }

        let lower = trimmed.to_ascii_lowercase();
        if is_non_bucket_binary(&lower) {
            continue;
        }
        let matches = cfg.feature_regex.matches(&lower);
        if matches.matched(0) {
            vscode_active = true;
        }
        if matches.matched(1) {
            browser_active = true;
        }
        if !compiler_active {
            let is_infra = cfg
                .infra_exclude
                .iter()
                .any(|sub| lower.contains(sub.as_str()));
            if !is_infra && matches.matched(2) {
                compiler_active = true;
            }
        }
        if vscode_active && browser_active && compiler_active {
            return (1.0, 1.0, 1.0);
        }
    }

    (
        if vscode_active { 1.0 } else { 0.0 },
        if browser_active { 1.0 } else { 0.0 },
        if compiler_active { 1.0 } else { 0.0 },
    )
}


#[pyfunction]
pub fn classify_process_snapshot_rs<'py>(
    py: Python<'py>,
    names: Vec<String>,
    cpus: Vec<f64>,
    rams: Vec<f64>,
    cpu_threshold: f64,
    ram_threshold: f64,
) -> PyResult<Bound<'py, PyList>> {
    let cpu_t = finite_or_zero(cpu_threshold).max(0.0);
    let ram_t = finite_or_zero(ram_threshold).max(0.0);
    let rows: Vec<(bool, Option<&'static str>, bool)> = py.allow_threads(|| {
        let n = names.len().min(cpus.len()).min(rams.len());
        let mut res = Vec::with_capacity(n);
        for i in 0..n {
            let name = &names[i];
            if is_protected_internal(name) {
                res.push((true, None, false));
                continue;
            }
            let c = finite_or_zero(cpus[i]).max(0.0);
            let r = finite_or_zero(rams[i]).max(0.0);
            let bucket = match_bucket_internal(name);
            let relevant = c >= cpu_t || r >= ram_t;
            res.push((false, bucket, relevant));
        }
        res
    });
    PyList::new(py, rows)
}

#[pyfunction]
#[pyo3(signature = (
    bucket,
    cpu_sum,
    ram_sum,
    proc_count,
    system_cpu,
    system_ram_mb,
    total_cores,
    persistence_ratio,
    w_cpu,
    w_ram,
    w_evidence,
    w_persistence,
    attribution_threshold,
    min_evidence_score,
    active_proc_count=None
))]
#[allow(clippy::too_many_arguments)]
pub fn evaluate_bucket_metrics_rs<'py>(
    py: Python<'py>,
    bucket: &str,
    cpu_sum: f64,
    ram_sum: f64,
    proc_count: i64,
    system_cpu: f64,
    system_ram_mb: f64,
    total_cores: i64,
    persistence_ratio: f64,
    w_cpu: f64,
    w_ram: f64,
    w_evidence: f64,
    w_persistence: f64,
    attribution_threshold: f64,
    min_evidence_score: f64,
    active_proc_count: Option<i64>,
) -> PyResult<Bound<'py, PyDict>> {
    let ev_count = active_proc_count.unwrap_or(proc_count);
    let (cpu_attr, ram_attr, evidence, clamped_pers, score, qualified) = py.allow_threads(|| {
        let ca = compute_cpu_attribution_core(cpu_sum, system_cpu, total_cores, "active_load");
        let ra = compute_ram_attribution_core(ram_sum, system_ram_mb);
        let ev = compute_evidence_score_core(ev_count, bucket);
        let cp = round_places(finite_or_zero(persistence_ratio).clamp(0.0, 1.0), 4);
        let sc = compute_workload_score_core(
            ca,
            ra,
            ev,
            persistence_ratio,
            w_cpu,
            w_ram,
            w_evidence,
            w_persistence,
        );
        let attr_t = finite_or_zero(attribution_threshold);
        let ev_t = finite_or_zero(min_evidence_score);
        let qual = ca >= attr_t || ev >= ev_t;
        (ca, ra, ev, cp, sc, qual)
    });

    let dict = PyDict::new(py);
    dict.set_item("cpu_attribution", cpu_attr)?;
    dict.set_item("ram_attribution", ram_attr)?;
    dict.set_item("evidence_score", evidence)?;
    dict.set_item("persistence_ratio", clamped_pers)?;
    dict.set_item("score", score)?;
    dict.set_item("qualified", qualified)?;
    dict.set_item("process_count", proc_count)?;
    Ok(dict)
}

#[pyfunction]
fn compute_persistence_ratio_rs(active_cycles: i64, window_size: i64) -> f64 {
    if window_size <= 0 || active_cycles <= 0 {
        return 0.0;
    }
    let ratio = (active_cycles as f64) / (window_size as f64);
    round_places(ratio.clamp(0.0, 1.0), 4)
}

const OSD_PROC_MASK: [bool; 24] = [
    true,  // 0: nr_running_per_core
    true,  // 1: involuntary_context_switch_rate
    true,  // 2: uninterruptible_d_state_count
    false, // 3: cpu_usage_percent
    false, // 4: cpu_usage_percent_gradient
    true,  // 5: cpu_iowait_time
    true,  // 6: cpu_psi_some_avg10
    false, // 7: memory_percent
    false, // 8: memory_percent_gradient
    true,  // 9: memory_psi_full_avg10
    true,  // 10: direct_reclaim_rate
    true,  // 11: major_page_fault_rate
    true,  // 12: swap_out_rate
    false, // 13: disk_read_mb_s
    false, // 14: disk_write_mb_s
    false, // 15: io_latency
    true,  // 16: io_psi_some_avg10
    true,  // 17: io_psi_full_avg10
    true,  // 18: open_fds_gradient
    false, // 19: thread_count_gradient
    false, // 20: zombie_process_count
    false, // 21: cpu_frequency_deviation
    false, // 22: thermal_throttling_events
    true,  // 23: tcp_retrans_rate
];

fn engineer_os_doctor_sys_core(
    latest_19: &[f64],
    latest_grad_4: &[f64],
    prev_grad_4: &[f64],
    gap: f64,
    cpu_freq_tail: &[f64],
    coerce_nulls: bool,
) -> [f64; 24] {
    let valid_gap = gap.is_finite() && gap > 0.0;
    let grad = |idx: usize| -> f64 {
        if valid_gap && idx < latest_grad_4.len() && idx < prev_grad_4.len() {
            (latest_grad_4[idx] - prev_grad_4[idx]) / gap
        } else {
            f64::NAN
        }
    };
    let latest = |idx: usize| -> f64 {
        latest_19.get(idx).copied().unwrap_or(f64::NAN)
    };

    let mut freq_sum = 0.0_f64;
    let mut freq_cnt = 0usize;
    let last_freq = cpu_freq_tail.last().copied().unwrap_or(f64::NAN);
    for &v in cpu_freq_tail {
        if v.is_finite() {
            freq_sum += v;
            freq_cnt += 1;
        }
    }
    let freq_dev = if freq_cnt > 0 && last_freq.is_finite() {
        last_freq - (freq_sum / (freq_cnt as f64))
    } else {
        f64::NAN
    };

    let raw = [
        latest(0),
        latest(1),
        latest(2),
        latest(3),
        grad(0),
        latest(4),
        latest(5),
        latest(6),
        grad(1),
        latest(7),
        latest(8),
        latest(9),
        latest(10),
        latest(11),
        latest(12),
        latest(13),
        latest(14),
        latest(15),
        grad(2),
        grad(3),
        latest(16),
        freq_dev,
        latest(17),
        latest(18),
    ];

    let mut out = [0.0_f64; 24];
    for i in 0..24 {
        let v = raw[i];
        out[i] = if v.is_finite() {
            round_places(v, 4)
        } else if coerce_nulls || !OSD_PROC_MASK[i] {
            0.0
        } else {
            f64::NAN
        };
    }
    out
}

#[pyfunction]
#[pyo3(signature = (latest_19, latest_grad_4, prev_grad_4, gap, cpu_freq_tail, coerce_nulls=true))]
pub fn engineer_os_doctor_sys_rs(
    py: Python<'_>,
    latest_19: Vec<f64>,
    latest_grad_4: Vec<f64>,
    prev_grad_4: Vec<f64>,
    gap: f64,
    cpu_freq_tail: Vec<f64>,
    coerce_nulls: bool,
) -> PyResult<Vec<f64>> {
    if latest_19.len() != 19 || latest_grad_4.len() != 4 || prev_grad_4.len() != 4 {
        return Err(PyValueError::new_err(
            "engineer_os_doctor_sys_rs requires latest_19(19), latest_grad_4(4), prev_grad_4(4)",
        ));
    }
    let vec24 = py.allow_threads(|| {
        engineer_os_doctor_sys_core(
            &latest_19,
            &latest_grad_4,
            &prev_grad_4,
            gap,
            &cpu_freq_tail,
            coerce_nulls,
        )
        .to_vec()
    });
    Ok(vec24)
}

#[derive(Deserialize)]
struct JsonTreeEntry {
    cl: Vec<i32>,
    cr: Vec<i32>,
    f: Vec<i32>,
    t: Vec<f64>,
    c: Vec<f64>,
}

#[derive(Deserialize)]
struct JsonIsolationForestFile {
    n_trees: usize,
    max_nodes: usize,
    n_features_in: usize,
    denom: f64,
    offset: f64,
    trees: Vec<JsonTreeEntry>,
}

#[pyclass(frozen)]
pub struct RustIsolationForest {
    children_left: Vec<i32>,
    children_right: Vec<i32>,
    feature: Vec<i32>,
    threshold: Vec<f64>,
    contrib: Vec<f64>,
    n_trees: usize,
    max_nodes: usize,
    n_features: usize,
    denom: f64,
    offset: f64,
}

impl RustIsolationForest {
    #[allow(clippy::too_many_arguments)]
    fn from_parts(
        children_left: Vec<i32>,
        children_right: Vec<i32>,
        feature: Vec<i32>,
        threshold: Vec<f64>,
        contrib: Vec<f64>,
        n_trees: usize,
        max_nodes: usize,
        n_features: usize,
        denom: f64,
        offset: f64,
    ) -> Result<Self, String> {
        let total = n_trees
            .checked_mul(max_nodes)
            .ok_or_else(|| "IsolationForest table overflow".to_string())?;
        if children_left.len() != total
            || children_right.len() != total
            || feature.len() != total
            || threshold.len() != total
            || contrib.len() != total
        {
            return Err("IsolationForest table lengths do not match (n_trees, max_nodes)".to_string());
        }
        let max_n = max_nodes as i32;
        let max_f = n_features as i32;
        for i in 0..total {
            if feature[i] >= max_f {
                return Err("Feature index out of bounds in tree".to_string());
            }
            if children_left[i] >= max_n || children_right[i] >= max_n {
                return Err("Child node index out of bounds in tree".to_string());
            }
        }
        Ok(Self {
            children_left,
            children_right,
            feature,
            threshold,
            contrib,
            n_trees,
            max_nodes,
            n_features,
            denom,
            offset,
        })
    }

    #[inline]
    fn compute_score_sample_row(&self, xr_f64: &[f64]) -> f64 {
        if self.denom == 0.0 || self.n_trees == 0 || !xr_f64.iter().all(|v| v.is_finite()) {
            return 0.5;
        }
        let mut depth_sum = 0.0_f64;
        for t in 0..self.n_trees {
            let base = t * self.max_nodes;
            let mut node = 0usize;
            loop {
                let feat = self.feature[base + node];
                if feat < 0 {
                    break;
                }
                let f_idx = feat as usize;
                let x_f32_as_f64 = (xr_f64[f_idx] as f32) as f64;
                let next = if x_f32_as_f64 <= self.threshold[base + node] {
                    self.children_left[base + node]
                } else {
                    self.children_right[base + node]
                };
                if next < 0 {
                    break;
                }
                node = next as usize;
            }
            depth_sum += self.contrib[base + node];
        }
        2.0_f64.powf(-depth_sum / self.denom)
    }

    fn from_json_str(raw: &str) -> Result<Self, String> {
        let parsed: JsonIsolationForestFile =
            serde_json::from_str(raw).map_err(|e| format!("Invalid forest JSON: {e}"))?;
        if parsed.trees.len() != parsed.n_trees {
            return Err(format!(
                "Expected {} trees in JSON, found {}",
                parsed.n_trees,
                parsed.trees.len()
            ));
        }
        let total = parsed
            .n_trees
            .checked_mul(parsed.max_nodes)
            .ok_or_else(|| "IsolationForest JSON table overflow".to_string())?;
        let mut children_left = vec![0i32; total];
        let mut children_right = vec![0i32; total];
        let mut feature = vec![-2i32; total];
        let mut threshold = vec![0.0f64; total];
        let mut contrib = vec![0.0f64; total];

        for (t_idx, tree) in parsed.trees.iter().enumerate() {
            let nc = tree.cl.len();
            if nc > parsed.max_nodes
                || tree.cr.len() != nc
                || tree.f.len() != nc
                || tree.t.len() != nc
                || tree.c.len() != nc
            {
                return Err(format!(
                    "Malformed node array lengths in tree {} (nc={}, max_nodes={})",
                    t_idx, nc, parsed.max_nodes
                ));
            }
            let base = t_idx * parsed.max_nodes;
            children_left[base..base + nc].copy_from_slice(&tree.cl);
            children_right[base..base + nc].copy_from_slice(&tree.cr);
            feature[base..base + nc].copy_from_slice(&tree.f);
            threshold[base..base + nc].copy_from_slice(&tree.t);
            contrib[base..base + nc].copy_from_slice(&tree.c);
        }

        Self::from_parts(
            children_left,
            children_right,
            feature,
            threshold,
            contrib,
            parsed.n_trees,
            parsed.max_nodes,
            parsed.n_features_in,
            parsed.denom,
            parsed.offset,
        )
    }
}

#[pymethods]
impl RustIsolationForest {
    #[staticmethod]
    pub fn from_json_file(py: Python<'_>, json_path: &str) -> PyResult<Self> {
        let path_owned = json_path.to_string();
        let raw = py
            .allow_threads(|| std::fs::read_to_string(&path_owned))
            .map_err(|e| PyIOError::new_err(format!("Failed reading '{json_path}': {e}")))?;
        py.allow_threads(|| Self::from_json_str(&raw))
            .map_err(PyValueError::new_err)
    }

    #[new]
    #[allow(clippy::too_many_arguments)]
    pub fn new(
        children_left_bytes: &[u8],
        children_right_bytes: &[u8],
        feature_bytes: &[u8],
        threshold_bytes: &[u8],
        contrib_bytes: &[u8],
        n_trees: usize,
        max_nodes: usize,
        n_features: usize,
        denom: f64,
        offset: f64,
    ) -> PyResult<Self> {
        let total = n_trees
            .checked_mul(max_nodes)
            .ok_or_else(|| PyValueError::new_err("IsolationForest table overflow"))?;
        let expect_i32 = total
            .checked_mul(4)
            .ok_or_else(|| PyValueError::new_err("i32 buffer overflow"))?;
        let expect_f64 = total
            .checked_mul(8)
            .ok_or_else(|| PyValueError::new_err("f64 buffer overflow"))?;
        if children_left_bytes.len() != expect_i32
            || children_right_bytes.len() != expect_i32
            || feature_bytes.len() != expect_i32
            || threshold_bytes.len() != expect_f64
            || contrib_bytes.len() != expect_f64
        {
            return Err(PyValueError::new_err(
                "IsolationForest buffer lengths do not match (n_trees, max_nodes)",
            ));
        }

        let decode_i32 = |buf: &[u8]| -> Vec<i32> {
            buf.chunks_exact(4)
                .map(|c| i32::from_le_bytes(c.try_into().unwrap()))
                .collect()
        };
        let decode_f64 = |buf: &[u8]| -> Vec<f64> {
            buf.chunks_exact(8)
                .map(|c| f64::from_le_bytes(c.try_into().unwrap()))
                .collect()
        };

        Self::from_parts(
            decode_i32(children_left_bytes),
            decode_i32(children_right_bytes),
            decode_i32(feature_bytes),
            decode_f64(threshold_bytes),
            decode_f64(contrib_bytes),
            n_trees,
            max_nodes,
            n_features,
            denom,
            offset,
        )
        .map_err(PyValueError::new_err)
    }

    pub fn compute_score_sample_row_rs(&self, py: Python<'_>, row_bytes: &[u8]) -> PyResult<f64> {
        let expect = self.n_features * 8;
        if row_bytes.len() != expect {
            return Err(PyValueError::new_err(format!(
                "Expected {} bytes for row of {} f64 features, got {}",
                expect,
                self.n_features,
                row_bytes.len()
            )));
        }
        let xr: Vec<f64> = row_bytes
            .chunks_exact(8)
            .map(|c| f64::from_le_bytes(c.try_into().unwrap()))
            .collect();
        Ok(py.allow_threads(|| self.compute_score_sample_row(&xr)))
    }

    pub fn decision_function_row_rs(&self, py: Python<'_>, row_bytes: &[u8]) -> PyResult<f64> {
        let s = self.compute_score_sample_row_rs(py, row_bytes)?;
        Ok(-s - self.offset)
    }

    #[getter]
    pub fn offset(&self) -> f64 {
        self.offset
    }

    #[getter]
    pub fn n_features(&self) -> usize {
        self.n_features
    }

    pub fn decision_function_batch_rs(
        &self,
        py: Python<'_>,
        rows_bytes: &[u8],
        n_rows: usize,
    ) -> PyResult<Vec<f64>> {
        let expect = n_rows
            .checked_mul(self.n_features)
            .and_then(|v| v.checked_mul(8))
            .ok_or_else(|| PyValueError::new_err("batch buffer overflow"))?;
        if rows_bytes.len() != expect {
            return Err(PyValueError::new_err("batch buffer length mismatch"));
        }
        let flat: Vec<f64> = rows_bytes
            .chunks_exact(8)
            .map(|c| f64::from_le_bytes(c.try_into().unwrap()))
            .collect();
        let nf = self.n_features;
        Ok(py.allow_threads(|| {
            let mut out = Vec::with_capacity(n_rows);
            for r in 0..n_rows {
                let s = self.compute_score_sample_row(&flat[r * nf..(r + 1) * nf]);
                out.push(-s - self.offset);
            }
            out
        }))
    }
}

#[inline]
fn np_round_places(val: f64, factor: f64) -> f64 {
    if val.is_finite() {
        (val * factor).round_ties_even() / factor
    } else {
        val
    }
}

const BB_WARMUP_MIN_SAMPLES: usize = 120;

fn bb_slice_std(slice: &[f64]) -> (f64, f64, usize) {
    let mut sum = 0.0_f64;
    let mut cnt = 0usize;
    for &v in slice {
        if !v.is_nan() {
            sum += v;
            cnt += 1;
        }
    }
    if cnt == 0 {
        return (0.0, 0.0, 0);
    }
    let m = sum / (cnt as f64);
    let mut sq = 0.0_f64;
    for &v in slice {
        if !v.is_nan() {
            let d = v - m;
            sq += d * d;
        }
    }
    (m, (sq / (cnt as f64)).sqrt(), cnt)
}

fn bb_compute_baseline(
    raw: &[f64],
    n_base: usize,
    std_floor: f64,
    warmup_floor: f64,
    fill_with_mean: bool,
) -> (f64, f64, Vec<f64>) {
    let is_warmup = raw.len() < BB_WARMUP_MIN_SAMPLES;
    let eff_floor = if is_warmup { std_floor.max(warmup_floor) } else { std_floor };
    let base_len = raw.len().min(n_base);
    let (base_m, base_std, base_cnt) = bb_slice_std(&raw[..base_len]);
    let (all_m, all_std, all_cnt) = if base_cnt == 0 || is_warmup {
        bb_slice_std(raw)
    } else {
        (0.0, 0.0, 0)
    };
    let mean = if base_cnt > 0 { base_m } else { all_m };
    let std = if is_warmup && all_cnt >= 2 {
        base_std.max(all_std).max(eff_floor)
    } else {
        base_std.max(eff_floor)
    };
    let fill_val = if fill_with_mean { mean } else { 0.0 };
    let vals = raw.iter().map(|&v| if v.is_nan() { fill_val } else { v }).collect();
    (mean, std, vals)
}

fn bb_median_dt(ts: &[f64]) -> f64 {
    let n = ts.len();
    if n < 2 {
        return 1.0;
    }
    let mut pos_diffs: Vec<f64> = Vec::with_capacity(n - 1);
    for i in 1..n {
        let d = ts[i] - ts[i - 1];
        if d > 0.0 {
            pos_diffs.push(d);
        }
    }
    if pos_diffs.is_empty() {
        return 1.0;
    }
    pos_diffs.sort_by(|a, b| a.total_cmp(b));
    let m = pos_diffs.len();
    let med = if m % 2 == 1 {
        pos_diffs[m / 2]
    } else {
        0.5 * (pos_diffs[m / 2 - 1] + pos_diffs[m / 2])
    };
    med.clamp(0.0, 5.0)
}

fn bb_sustained_indices(
    cond: &[bool],
    ts: &[f64],
    vals: &[f64],
    sustained_sec: f64,
    sustained_ratio: f64,
    min_elapsed: f64,
) -> Vec<(usize, f64)> {
    let n = cond.len();
    if n == 0 || !cond.iter().any(|&c| c) {
        return Vec::new();
    }
    let mut out = Vec::new();
    if sustained_sec <= 0.0 {
        let mut prev_val = vals[0];
        for i in 0..n {
            if i > 0 && cond[i] && !cond[i - 1] {
                prev_val = vals[i - 1];
            }
            if cond[i] {
                out.push((i, prev_val));
            }
        }
        return out;
    }

    let mut prefix: Vec<i64> = Vec::with_capacity(n + 1);
    prefix.push(0);
    let mut acc = 0_i64;
    for &c in cond {
        if c {
            acc += 1;
        }
        prefix.push(acc);
    }

    let mut prev_val = vals[0];
    let t0 = ts[0];
    for i in 0..n {
        if i > 0 && cond[i] && !cond[i - 1] {
            prev_val = vals[i - 1];
        }
        if !cond[i] || (ts[i] - t0) < min_elapsed {
            continue;
        }
        let target = ts[i] - sustained_sec;
        let left_idx = ts.partition_point(|&x| x <= target);
        let right_idx = i + 1;
        let win_cnt = (right_idx - left_idx).max(1) as f64;
        let true_cnt = (prefix[right_idx] - prefix[left_idx]) as f64;
        if (true_cnt / win_cnt) >= sustained_ratio - 1e-9 {
            out.push((i, prev_val));
        }
    }
    out
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub fn blackbox_analyze_metrics_rs<'py>(
    py: Python<'py>,
    n_rows: usize,
    packed_f64: &[u8],
    series_limit: usize,
    z_threshold: f64,
    slope_threshold: f64,
    sustained_sec: f64,
    sustained_ratio: f64,
    trend_window: f64,
    cpu_critical: f64,
    mem_critical: f64,
    zombie_limit: f64,
    temp_critical: f64,
    swap_critical: f64,
) -> PyResult<Bound<'py, PyDict>> {
    // 8 rows * n_rows * 8 bytes: ts, cpu, mem, disk, swap, proc, zombie, temp
    let expected = n_rows
        .checked_mul(8)
        .and_then(|v| v.checked_mul(8))
        .ok_or_else(|| PyValueError::new_err("blackbox buffer overflow"))?;
    if packed_f64.len() != expected {
        return Err(PyValueError::new_err("blackbox buffer length mismatch"));
    }
    if n_rows == 0 {
        let dict = PyDict::new(py);
        dict.set_item("total_rows", 0usize)?;
        return Ok(dict);
    }

    let floats: Vec<f64> = packed_f64
        .chunks_exact(8)
        .map(|c| f64::from_le_bytes(c.try_into().unwrap()))
        .collect();

    let res = py.allow_threads(|| {
        let col = |k: usize| &floats[k * n_rows..(k + 1) * n_rows];
        let raw_ts = col(0);
        let raw_cpu = col(1);
        let raw_mem = col(2);
        let raw_disk = col(3);
        let raw_swap = col(4);
        let raw_proc = col(5);
        let raw_zombie = col(6);
        let raw_temp = col(7);

        let ts_owned: Vec<f64>;
        let ts: &[f64] = if raw_ts.iter().any(|v| v.is_nan()) {
            ts_owned = raw_ts
                .iter()
                .enumerate()
                .map(|(i, &v)| if v.is_nan() { i as f64 } else { v })
                .collect();
            &ts_owned
        } else {
            raw_ts
        };

        let n_base = n_rows.min(10usize.max(n_rows / 5));
        let (cpu_mean, cpu_std, cpu_vals) = bb_compute_baseline(raw_cpu, n_base, 0.5, 5.0, true);
        let (mem_mean, mem_std, mem_vals) = bb_compute_baseline(raw_mem, n_base, 0.2, 2.5, true);
        let (disk_mean, disk_std, disk_vals) = bb_compute_baseline(raw_disk, n_base, 0.5, 2.0, false);
        let (swap_mean, swap_std, swap_vals) = bb_compute_baseline(raw_swap, n_base, 0.2, 2.0, false);

        let cpu_z: Vec<f64> = cpu_vals.iter().map(|&v| (v - cpu_mean) / cpu_std).collect();
        let mem_z: Vec<f64> = mem_vals.iter().map(|&v| (v - mem_mean) / mem_std).collect();
        let disk_z: Vec<f64> = disk_vals.iter().map(|&v| (v - disk_mean) / disk_std).collect();
        let swap_z: Vec<f64> = swap_vals.iter().map(|&v| (v - swap_mean) / swap_std).collect();

        let (series_raw_cpu, series_raw_mem, series_cpu_z, series_mem_z, max_z, tail_start) =
            if n_rows >= 3 {
                let tail_n = if series_limit > 0 {
                    series_limit.max(1).min(n_rows)
                } else {
                    n_rows
                };
                let start = n_rows - tail_n;
                let sr_cpu: Vec<f64> = cpu_vals[start..].iter().map(|&v| np_round_places(v, 10.0)).collect();
                let sr_mem: Vec<f64> = mem_vals[start..].iter().map(|&v| np_round_places(v, 10.0)).collect();
                let sc_z: Vec<f64> = cpu_z[start..].iter().map(|&v| np_round_places(v, 100.0)).collect();
                let sm_z: Vec<f64> = mem_z[start..].iter().map(|&v| np_round_places(v, 100.0)).collect();
                let mz = sc_z
                    .iter()
                    .chain(sm_z.iter())
                    .fold(0.0_f64, |acc, &z| acc.max(z.abs()));
                (sr_cpu, sr_mem, sc_z, sm_z, mz, start)
            } else {
                (Vec::new(), Vec::new(), Vec::new(), Vec::new(), 0.0, n_rows)
            };

        // Compact event records: (index, type_code, current_val, prev_val, extra_slope)
        // type_code: 0=cpu_spike, 1=memory_growth, 2=memory_leak, 3=process_explosion,
        //            4=zombie_buildup, 5=io_storm, 6=swap_spike, 7=thermal_spike
        let mut raw_events: Vec<(usize, u8, f64, f64, f64)> = Vec::new();
        if n_rows >= 10 {
            let median_dt = bb_median_dt(ts);
            let min_elapsed = (sustained_sec - median_dt - 1e-6).max(0.0);

            // 1. CPU spike
            let mut cond: Vec<bool> = (0..n_rows)
                .map(|i| i > 0 && (cpu_z[i] > z_threshold || cpu_vals[i] >= cpu_critical))
                .collect();
            for (i, prev_v) in bb_sustained_indices(&cond, ts, &cpu_vals, sustained_sec, sustained_ratio, min_elapsed) {
                raw_events.push((i, 0, cpu_vals[i], prev_v, 0.0));
            }

            // 2. Memory growth
            for i in 0..n_rows {
                cond[i] = i > 0 && (mem_z[i] > z_threshold || mem_vals[i] >= mem_critical);
            }
            for (i, prev_v) in bb_sustained_indices(&cond, ts, &mem_vals, sustained_sec, sustained_ratio, min_elapsed) {
                raw_events.push((i, 1, mem_vals[i], prev_v, 0.0));
            }

            // 3. Memory leak OLS slope
            let mut t_valid = Vec::with_capacity(n_rows);
            let mut m_valid = Vec::with_capacity(n_rows);
            for i in 0..n_rows {
                if !raw_mem[i].is_nan() {
                    t_valid.push(ts[i]);
                    m_valid.push(raw_mem[i]);
                }
            }
            if t_valid.len() >= 10 {
                let win_start = if trend_window > 0.0 && (t_valid[t_valid.len() - 1] - t_valid[0]) > trend_window {
                    let s_idx = t_valid.partition_point(|&t| t < t_valid[t_valid.len() - 1] - trend_window);
                    if t_valid.len() - s_idx >= 10 { s_idx } else { 0 }
                } else {
                    0
                };
                let t_fit = &t_valid[win_start..];
                let m_fit = &m_valid[win_start..];
                let span_sec = t_fit[t_fit.len() - 1] - t_fit[0];
                if span_sec >= 9.0_f64.max(sustained_sec - 1.0) {
                    let nf = t_fit.len() as f64;
                    let t_mean = t_fit.iter().sum::<f64>() / nf;
                    let m_mean = m_fit.iter().sum::<f64>() / nf;
                    let mut denom = 0.0_f64;
                    let mut cov = 0.0_f64;
                    let mut ss_tot = 0.0_f64;
                    for j in 0..t_fit.len() {
                        let dt = t_fit[j] - t_mean;
                        let dm = m_fit[j] - m_mean;
                        denom += dt * dt;
                        cov += dt * dm;
                        ss_tot += dm * dm;
                    }
                    if denom > 0.0 {
                        let slope = cov / denom;
                        let r_sq = if ss_tot > 1e-9 { (slope * slope * denom) / ss_tot } else { 0.0 };
                        let net_climb = m_fit[m_fit.len() - 1] - m_fit[0];
                        if slope > slope_threshold && net_climb >= 1.0 && r_sq >= 0.5_f64.max(sustained_ratio - 0.1) {
                            raw_events.push((n_rows - 1, 2, m_fit[m_fit.len() - 1], m_fit[0], slope));
                        }
                    }
                }
            }

            // 4. Process explosion
            let mut pb_sum = 0.0_f64;
            let mut pb_cnt = 0usize;
            for &v in &raw_proc[..n_base] {
                if !v.is_nan() {
                    pb_sum += v;
                    pb_cnt += 1;
                }
            }
            let proc_base = if pb_cnt > 0 { pb_sum / (pb_cnt as f64) } else { 0.0 };
            let proc_vals: Vec<f64> = raw_proc.iter().map(|&v| if v.is_nan() { proc_base } else { v }).collect();
            for i in 0..n_rows {
                cond[i] = i > 0 && ((proc_vals[i] - proc_base) > 30.0 || (proc_vals[i] - proc_vals[i - 1]) > 30.0);
            }
            for (i, prev_v) in bb_sustained_indices(&cond, ts, &proc_vals, sustained_sec, sustained_ratio, min_elapsed) {
                raw_events.push((i, 3, proc_vals[i], prev_v, 0.0));
            }

            // 5. Zombie buildup
            let zombie_vals: Vec<f64> = raw_zombie.iter().map(|&v| if v.is_nan() { 0.0 } else { v }).collect();
            for i in 0..n_rows {
                cond[i] = i > 0 && zombie_vals[i] > zombie_limit;
            }
            for (i, prev_v) in bb_sustained_indices(&cond, ts, &zombie_vals, sustained_sec, sustained_ratio, min_elapsed) {
                raw_events.push((i, 4, zombie_vals[i], prev_v, 0.0));
            }

            // 6. Disk I/O storm
            for i in 0..n_rows {
                cond[i] = i > 0 && disk_z[i] > z_threshold;
            }
            for (i, prev_v) in bb_sustained_indices(&cond, ts, &disk_vals, sustained_sec, sustained_ratio, min_elapsed) {
                raw_events.push((i, 5, disk_vals[i], prev_v, 0.0));
            }

            // 7. Swap spike
            for i in 0..n_rows {
                cond[i] = i > 0 && (swap_z[i] > z_threshold || swap_vals[i] >= swap_critical);
            }
            for (i, prev_v) in bb_sustained_indices(&cond, ts, &swap_vals, sustained_sec, sustained_ratio, min_elapsed) {
                raw_events.push((i, 6, swap_vals[i], prev_v, 0.0));
            }

            // 8. Thermal spike
            if raw_temp.iter().any(|&v| !v.is_nan()) {
                for i in 0..n_rows {
                    cond[i] = i > 0 && !raw_temp[i].is_nan() && raw_temp[i] >= temp_critical;
                }
                for (i, prev_v) in bb_sustained_indices(&cond, ts, raw_temp, sustained_sec, sustained_ratio, min_elapsed) {
                    raw_events.push((i, 7, raw_temp[i], prev_v, 0.0));
                }
            }
        }

        (
            cpu_mean, cpu_std, mem_mean, mem_std, disk_mean, disk_std, swap_mean, swap_std,
            tail_start, series_raw_cpu, series_raw_mem, series_cpu_z, series_mem_z, max_z,
            raw_events,
        )
    });

    let dict = PyDict::new(py);
    dict.set_item("total_rows", n_rows)?;
    dict.set_item("cpu_baseline", round_places(res.0, 1))?;
    dict.set_item("cpu_std", res.1)?;
    dict.set_item("mem_baseline", round_places(res.2, 1))?;
    dict.set_item("mem_std", res.3)?;
    dict.set_item("disk_baseline", round_places(res.4, 1))?;
    dict.set_item("disk_std", res.5)?;
    dict.set_item("swap_baseline", round_places(res.6, 1))?;
    dict.set_item("swap_std", res.7)?;
    dict.set_item("cpu_mean_raw", res.0)?;
    dict.set_item("mem_mean_raw", res.2)?;
    dict.set_item("disk_mean_raw", res.4)?;
    dict.set_item("tail_start", res.8)?;
    dict.set_item("raw_cpu", res.9)?;
    dict.set_item("raw_mem", res.10)?;
    dict.set_item("z_scores", res.11)?;
    dict.set_item("mem_z_scores", res.12)?;
    dict.set_item("max_z", res.13)?;
    dict.set_item("raw_events", res.14)?;
    Ok(dict)
}

#[pymodule]
fn focusos_kernel(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("FOCUSOS_KERNEL_API_VERSION", FOCUSOS_KERNEL_API_VERSION)?;
    m.add_function(wrap_pyfunction!(match_process_to_bucket_rs, m)?)?;
    m.add_function(wrap_pyfunction!(match_processes_batch_rs, m)?)?;
    m.add_function(wrap_pyfunction!(is_protected_process_rs, m)?)?;
    m.add_function(wrap_pyfunction!(compute_cpu_attribution_rs, m)?)?;
    m.add_function(wrap_pyfunction!(compute_ram_attribution_rs, m)?)?;
    m.add_function(wrap_pyfunction!(compute_evidence_score_rs, m)?)?;
    m.add_function(wrap_pyfunction!(compute_persistence_ratio_rs, m)?)?;
    m.add_function(wrap_pyfunction!(compute_workload_score_rs, m)?)?;
    m.add_function(wrap_pyfunction!(classify_process_snapshot_rs, m)?)?;
    m.add_function(wrap_pyfunction!(evaluate_bucket_metrics_rs, m)?)?;
    m.add_function(wrap_pyfunction!(engineer_os_doctor_sys_rs, m)?)?;
    m.add_function(wrap_pyfunction!(blackbox_analyze_metrics_rs, m)?)?;
    m.add_function(wrap_pyfunction!(telemetry::sample_linux_layer1_rs, m)?)?;
    m.add_function(wrap_pyfunction!(telemetry::get_cached_linux_layer1_rs, m)?)?;
    m.add_function(wrap_pyfunction!(telemetry::reset_linux_layer1_state_rs, m)?)?;
    m.add_function(wrap_pyfunction!(os_doctor_core::evaluate_kernel_guardrails_rs, m)?)?;
    m.add_function(wrap_pyfunction!(actuation::discover_policy_candidates_rs, m)?)?;
    m.add_function(wrap_pyfunction!(actuation::apply_policy_batch_rs, m)?)?;
    m.add_function(wrap_pyfunction!(actuation::restore_batch_rs, m)?)?;
    m.add_class::<RustIsolationForest>()?;
    m.add_class::<proc_scanner::RustProcScanner>()?;
    m.add_class::<telemetry::RustLayer1Collector>()?;
    m.add_class::<os_doctor_core::RustRollingIQRCalibrator>()?;
    m.add_class::<os_doctor_core::RustKernelGuardrailEvaluator>()?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_vocab_and_non_bucket_exclusions() {
        assert_eq!(match_bucket_internal("/usr/bin/clang++-18"), Some("COMPILATION"));
        assert_eq!(match_bucket_internal("ld"), Some("COMPILATION"));
        assert_eq!(match_bucket_internal("ld-linux-x86-64.so.2"), None);
        assert_eq!(match_bucket_internal("google-chrome"), Some("BROWSING"));
        assert_eq!(match_bucket_internal("bash"), Some("CODING"));
        assert!(is_protected_internal("kworker/u16:2-events_unbound"));
        assert!(is_protected_internal("cognios-daemon"));
        assert!(!is_protected_internal("uninitialized"));
    }

    #[test]
    fn test_non_finite_clamping_and_evidence_weights() {
        assert_eq!(compute_cpu_attribution_core(f64::NAN, 80.0, 4, "active_load"), 0.0);
        assert_eq!(compute_ram_attribution_core(500.0, f64::INFINITY), 0.0);
        assert_eq!(
            compute_workload_score_core(f64::NAN, 0.2, 1.0, 0.5, 0.55, 0.2, 0.15, 0.1),
            0.14
        );
        assert_eq!(compute_evidence_score_core(2, "MEDIA_PROCESSING"), 1.7);
        assert_eq!(compute_evidence_score_core(2, "VIDEO_CALL"), 1.6);
    }

    #[test]
    fn test_json_flags_nan_string_and_cpu_fallback() {
        let pdata = vec![
            r#"[["qrcode-scanner", 88.0, 2.0]]"#.to_string(),
            r#"[{"name": "firefox", "cpu_percent": NaN, "cpu": "12.5"}]"#.to_string(),
            r#"[{"name": "clang-17", "cpu_percent": 0.0, "cpu": 65.0}]"#.to_string(),
        ];
        let (vscode, browser, compiler) = scan_process_flags(&pdata);
        assert_eq!(vscode, 0.0);
        assert_eq!(browser, 1.0);
        assert_eq!(compiler, 1.0);
    }

    #[test]
    fn test_os_doctor_sys_engineering_and_isolation_forest() {
        let latest19 = vec![
            1.2, 250.0, 0.0, 42.5, 0.4, 1.1, 55.0, 0.0, 0.0, 0.5, 0.0, 1.5, 0.8, 0.9, 0.3, 0.0,
            0.0, 0.0, 0.1,
        ];
        let lg4 = vec![42.5, 55.0, 1250.0, 410.0];
        let pg4 = vec![40.0, 54.0, 1200.0, 405.0];
        let freq_tail = vec![2400.0, 2400.0, 2500.0];
        let vec24 = engineer_os_doctor_sys_core(&latest19, &lg4, &pg4, 2.0, &freq_tail, true);
        assert!((vec24[4] - 1.25).abs() < 1e-9);
        assert!((vec24[18] - 25.0).abs() < 1e-9);
        assert!((vec24[21] - (2500.0 - 7300.0 / 3.0)).abs() < 1e-3);

        let forest = RustIsolationForest {
            children_left: vec![1, -1, -1],
            children_right: vec![2, -1, -1],
            feature: vec![0, -2, -2],
            threshold: vec![0.5, -2.0, -2.0],
            contrib: vec![0.0, 2.0, 6.0],
            n_trees: 1,
            max_nodes: 3,
            n_features: 1,
            denom: 4.0,
            offset: -0.5,
        };
        let s_left = forest.compute_score_sample_row(&[0.0]);
        let s_right = forest.compute_score_sample_row(&[1.0]);
        assert!((s_left - 2.0_f64.powf(-0.5)).abs() < 1e-12);
        assert!((s_right - 2.0_f64.powf(-1.5)).abs() < 1e-12);

        let json_payload = r#"{
            "n_trees": 1,
            "max_nodes": 3,
            "n_features_in": 1,
            "denom": 4.0,
            "offset": -0.5,
            "trees": [{"cl":[1,-1,-1],"cr":[2,-1,-1],"f":[0,-2,-2],"t":[0.5,-2.0,-2.0],"c":[0.0,2.0,6.0]}]
        }"#;
        let parsed = RustIsolationForest::from_json_str(json_payload).expect("valid forest JSON");
        assert!((parsed.compute_score_sample_row(&[0.0]) - s_left).abs() < 1e-12);
        assert!((parsed.compute_score_sample_row(&[1.0]) - s_right).abs() < 1e-12);
    }

    #[test]
    fn test_blackbox_warmup_baseline_smoothing() {
        let mut raw = vec![26.0; 20];
        raw.extend(vec![36.0; 40]);
        let (mean, std, _vals) = bb_compute_baseline(&raw, 12, 0.2, 2.5, true);
        assert!((mean - 26.0).abs() < 1e-9);
        assert!(std > 4.0, "expected smoothed warmup std > 4.0, got {}", std);
        let z = (36.0 - mean) / std;
        assert!(z < 2.8, "expected cold-start step Z < 2.8, got {}", z);

        let full_raw = vec![42.0; 1800];
        let (_fm, fstd, _fv) = bb_compute_baseline(&full_raw, 360, 0.2, 2.5, true);
        assert!((fstd - 0.2).abs() < 1e-9);
    }
}
