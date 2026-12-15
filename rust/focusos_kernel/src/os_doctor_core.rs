use std::sync::Mutex;

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList};

use crate::round_places;

// Feature indices matching os_doctor.featuring.ML_FEATURES (24 features).
const IDX_NR_RUNNING_PER_CORE: usize = 0;
const IDX_INVOLUNTARY_CTX_SW: usize = 1;
const IDX_D_STATE: usize = 2;
const IDX_CPU_USAGE: usize = 3;
const IDX_CPU_IOWAIT: usize = 5;
const IDX_CPU_PSI_SOME: usize = 6;
const IDX_MEMORY_PERCENT: usize = 7;
const IDX_MEMORY_PSI_FULL: usize = 9;
const IDX_DIRECT_RECLAIM: usize = 10;
const IDX_MAJOR_PAGE_FAULT: usize = 11;
const IDX_SWAP_OUT_RATE: usize = 12;
const IDX_IO_PSI_SOME: usize = 16;
const IDX_IO_PSI_FULL: usize = 17;
const IDX_OPEN_FDS_GRAD: usize = 18;
const IDX_ZOMBIE_PROC: usize = 20;
const IDX_CPU_FREQ_DEV: usize = 21;
const IDX_THERMAL_THROTTLE: usize = 22;
const IDX_TCP_RETRANS: usize = 23;

#[derive(Clone, Copy)]
enum CmpOp {
    Ge,
    Le,
}

struct GuardrailRule {
    idx: usize,
    feature: &'static str,
    op: CmpOp,
    threshold: f64,
}

const SINGLE_TICK_RULES: [GuardrailRule; 17] = [
    GuardrailRule { idx: IDX_D_STATE, feature: "uninterruptible_d_state_count", op: CmpOp::Ge, threshold: 2.0 },
    GuardrailRule { idx: IDX_MEMORY_PERCENT, feature: "memory_percent", op: CmpOp::Ge, threshold: 93.0 },
    GuardrailRule { idx: IDX_MEMORY_PSI_FULL, feature: "memory_psi_full_avg10", op: CmpOp::Ge, threshold: 2.0 },
    GuardrailRule { idx: IDX_DIRECT_RECLAIM, feature: "direct_reclaim_rate", op: CmpOp::Ge, threshold: 10.0 },
    GuardrailRule { idx: IDX_SWAP_OUT_RATE, feature: "swap_out_rate", op: CmpOp::Ge, threshold: 2.0 },
    GuardrailRule { idx: IDX_IO_PSI_FULL, feature: "io_psi_full_avg10", op: CmpOp::Ge, threshold: 5.0 },
    GuardrailRule { idx: IDX_ZOMBIE_PROC, feature: "zombie_process_count", op: CmpOp::Ge, threshold: 5.0 },
    GuardrailRule { idx: IDX_THERMAL_THROTTLE, feature: "thermal_throttling_events", op: CmpOp::Ge, threshold: 1.0 },
    GuardrailRule { idx: IDX_NR_RUNNING_PER_CORE, feature: "nr_running_per_core", op: CmpOp::Ge, threshold: 4.0 },
    GuardrailRule { idx: IDX_INVOLUNTARY_CTX_SW, feature: "involuntary_context_switch_rate", op: CmpOp::Ge, threshold: 12000.0 },
    GuardrailRule { idx: IDX_CPU_IOWAIT, feature: "cpu_iowait_time", op: CmpOp::Ge, threshold: 20.0 },
    GuardrailRule { idx: IDX_CPU_PSI_SOME, feature: "cpu_psi_some_avg10", op: CmpOp::Ge, threshold: 25.0 },
    GuardrailRule { idx: IDX_MAJOR_PAGE_FAULT, feature: "major_page_fault_rate", op: CmpOp::Ge, threshold: 25.0 },
    GuardrailRule { idx: IDX_IO_PSI_SOME, feature: "io_psi_some_avg10", op: CmpOp::Ge, threshold: 20.0 },
    GuardrailRule { idx: IDX_OPEN_FDS_GRAD, feature: "open_fds_gradient", op: CmpOp::Ge, threshold: 25.0 },
    GuardrailRule { idx: IDX_CPU_FREQ_DEV, feature: "cpu_frequency_deviation", op: CmpOp::Le, threshold: -600.0 },
    GuardrailRule { idx: IDX_TCP_RETRANS, feature: "tcp_retrans_rate", op: CmpOp::Ge, threshold: 5.0 },
];

// Sustained multi-tick thresholds (catching creeping saturation/leaks below single-tick ceilings).
const SUSTAINED_FD_GRAD_THRESH: f64 = 10.0;
const SUSTAINED_SWAP_OUT_THRESH: f64 = 0.5;
const SUSTAINED_RAM_SWAP_MEM_THRESH: f64 = 85.0;
const SUSTAINED_RAM_SAT_THRESH: f64 = 89.0;
const SUSTAINED_D_STATE_THRESH: f64 = 1.0;

#[derive(Clone, Debug)]
struct GuardrailViolation {
    feature: &'static str,
    value: f64,
    comparator: &'static str,
    threshold: f64,
    ratio: f64,
    persistence_ticks: Option<usize>,
}

#[inline]
fn clean_f64(raw: &[f64], idx: usize) -> f64 {
    let v = raw.get(idx).copied().unwrap_or(0.0);
    if v.is_finite() {
        v
    } else {
        0.0
    }
}

fn evaluate_single_tick_core(raw: &[f64], thermal_context_active: bool) -> Vec<GuardrailViolation> {
    let thermal_events = clean_f64(raw, IDX_THERMAL_THROTTLE);
    let cpu_usage = clean_f64(raw, IDX_CPU_USAGE);

    let mut violations: Vec<GuardrailViolation> = Vec::new();
    for rule in &SINGLE_TICK_RULES {
        if rule.idx == IDX_CPU_FREQ_DEV
            && thermal_events < 1.0
            && cpu_usage < 50.0
            && !thermal_context_active
        {
            continue;
        }
        let raw_v = raw.get(rule.idx).copied().unwrap_or(0.0);
        if !raw_v.is_finite() {
            continue;
        }
        match rule.op {
            CmpOp::Ge if raw_v >= rule.threshold => {
                let ratio = raw_v / rule.threshold.abs().max(1e-9);
                violations.push(GuardrailViolation {
                    feature: rule.feature,
                    value: round_places(raw_v, 4),
                    comparator: ">=",
                    threshold: rule.threshold,
                    ratio: round_places(ratio, 4),
                    persistence_ticks: None,
                });
            }
            CmpOp::Le if raw_v <= rule.threshold => {
                let ratio = raw_v.abs() / rule.threshold.abs().max(1e-9);
                violations.push(GuardrailViolation {
                    feature: rule.feature,
                    value: round_places(raw_v, 4),
                    comparator: "<=",
                    threshold: rule.threshold,
                    ratio: round_places(ratio, 4),
                    persistence_ticks: None,
                });
            }
            _ => {}
        }
    }

    // Combined single D-state task + elevated I/O stall/wait check
    let d_state = clean_f64(raw, IDX_D_STATE);
    let io_psi_some = clean_f64(raw, IDX_IO_PSI_SOME);
    let iowait = clean_f64(raw, IDX_CPU_IOWAIT);
    if d_state >= 1.0
        && (io_psi_some >= 5.0 || iowait >= 10.0)
        && !violations
            .iter()
            .any(|v| v.feature == "uninterruptible_d_state_count")
    {
        violations.push(GuardrailViolation {
            feature: "uninterruptible_d_state_count",
            value: round_places(d_state, 4),
            comparator: ">=",
            threshold: 1.0,
            ratio: round_places((io_psi_some / 5.0).max(iowait / 10.0), 4),
            persistence_ticks: None,
        });
    }

    violations
}

fn finalize_guardrail_result(
    mut violations: Vec<GuardrailViolation>,
) -> (bool, Vec<GuardrailViolation>, f64) {
    if violations.is_empty() {
        return (false, violations, 0.0);
    }
    violations.sort_by(|a, b| b.ratio.total_cmp(&a.ratio));
    let max_ratio = violations[0].ratio;
    let score = -((0.08 + 0.07 * max_ratio).max(0.15).min(0.35));
    (true, violations, round_places(score, 4))
}

fn build_guardrail_pydict<'py>(
    py: Python<'py>,
    triggered: bool,
    violations: &[GuardrailViolation],
    score: f64,
    persistence_counts: Option<[(&'static str, usize); 6]>,
) -> PyResult<Bound<'py, PyDict>> {
    let v_list = PyList::empty(py);
    for v in violations {
        let d = PyDict::new(py);
        d.set_item("feature", v.feature)?;
        d.set_item("value", v.value)?;
        d.set_item("comparator", v.comparator)?;
        d.set_item("threshold", v.threshold)?;
        d.set_item("ratio", v.ratio)?;
        if let Some(pt) = v.persistence_ticks {
            d.set_item("persistence_ticks", pt)?;
        }
        v_list.append(d)?;
    }

    let out = PyDict::new(py);
    out.set_item("triggered", triggered)?;
    out.set_item("violations", v_list)?;
    out.set_item("guardrail_score", score)?;
    if let Some(counts) = persistence_counts {
        let c_dict = PyDict::new(py);
        for (k, val) in counts {
            c_dict.set_item(k, val)?;
        }
        out.set_item("persistence_counts", c_dict)?;
    }
    Ok(out)
}

#[pyfunction]
pub fn evaluate_kernel_guardrails_rs<'py>(
    py: Python<'py>,
    raw_24: Vec<f64>,
) -> PyResult<Bound<'py, PyDict>> {
    if raw_24.len() != 24 {
        return Err(PyValueError::new_err(format!(
            "evaluate_kernel_guardrails_rs expects 24 features, got {}",
            raw_24.len()
        )));
    }
    let (triggered, violations, score) = py.allow_threads(|| {
        let v = evaluate_single_tick_core(&raw_24, false);
        finalize_guardrail_result(v)
    });
    build_guardrail_pydict(py, triggered, &violations, score, None)
}

struct GuardrailState {
    persistence_ticks: usize,
    dvfs_thermal_cooldown: usize,
    thermal_cooldown_remaining: usize,
    dvfs_load_streak: usize,
    fd_leak_streak: usize,
    swap_thrash_streak: usize,
    ram_swap_streak: usize,
    ram_saturation_streak: usize,
    d_state_streak: usize,
}

impl GuardrailState {
    fn new(persistence_ticks: usize, dvfs_thermal_cooldown: usize) -> Self {
        Self {
            persistence_ticks: persistence_ticks.max(1),
            dvfs_thermal_cooldown,
            thermal_cooldown_remaining: 0,
            dvfs_load_streak: 0,
            fd_leak_streak: 0,
            swap_thrash_streak: 0,
            ram_swap_streak: 0,
            ram_saturation_streak: 0,
            d_state_streak: 0,
        }
    }

    fn reset(&mut self) {
        self.thermal_cooldown_remaining = 0;
        self.dvfs_load_streak = 0;
        self.fd_leak_streak = 0;
        self.swap_thrash_streak = 0;
        self.ram_swap_streak = 0;
        self.ram_saturation_streak = 0;
        self.d_state_streak = 0;
    }

    fn counts(&self) -> [(&'static str, usize); 6] {
        [
            ("thermal_cooldown_remaining", self.thermal_cooldown_remaining),
            ("dvfs_load_streak", self.dvfs_load_streak),
            ("fd_leak_streak", self.fd_leak_streak),
            ("swap_thrash_streak", self.swap_thrash_streak),
            ("ram_saturation_streak", self.ram_saturation_streak),
            ("d_state_streak", self.d_state_streak),
        ]
    }

    fn evaluate(&mut self, raw: &[f64]) -> (bool, Vec<GuardrailViolation>, f64, [(&'static str, usize); 6]) {
        let thermal_events = clean_f64(raw, IDX_THERMAL_THROTTLE);
        let cpu_usage = clean_f64(raw, IDX_CPU_USAGE);
        let cpu_psi = clean_f64(raw, IDX_CPU_PSI_SOME);
        let freq_dev = clean_f64(raw, IDX_CPU_FREQ_DEV);
        let fd_grad = clean_f64(raw, IDX_OPEN_FDS_GRAD);
        let swap_out = clean_f64(raw, IDX_SWAP_OUT_RATE);
        let mem_pct = clean_f64(raw, IDX_MEMORY_PERCENT);
        let d_state = clean_f64(raw, IDX_D_STATE);

        let thermal_context_active = thermal_events >= 1.0 || self.thermal_cooldown_remaining > 0;

        // 1. Evaluate all deterministic single-tick thresholds with thermal/load DVFS context
        let mut violations = evaluate_single_tick_core(raw, thermal_context_active);

        // Update DVFS thermal cooldown window for subsequent ticks
        if thermal_events >= 1.0 {
            self.thermal_cooldown_remaining = self.dvfs_thermal_cooldown;
        } else if self.thermal_cooldown_remaining > 0 {
            self.thermal_cooldown_remaining -= 1;
        }

        // Track active-load DVFS downclocking persistence
        if freq_dev <= -600.0 && (cpu_usage >= 50.0 || cpu_psi >= 10.0 || thermal_context_active) {
            self.dvfs_load_streak += 1;
        } else {
            self.dvfs_load_streak = 0;
        }

        // 2. Sustained FD leak persistence
        if fd_grad >= SUSTAINED_FD_GRAD_THRESH {
            self.fd_leak_streak += 1;
        } else {
            self.fd_leak_streak = 0;
        }
        if self.fd_leak_streak >= self.persistence_ticks
            && !violations.iter().any(|v| v.feature == "open_fds_gradient")
        {
            let ratio = (fd_grad / SUSTAINED_FD_GRAD_THRESH)
                * (1.0 + 0.15 * ((self.fd_leak_streak - self.persistence_ticks) as f64));
            violations.push(GuardrailViolation {
                feature: "open_fds_gradient",
                value: round_places(fd_grad, 4),
                comparator: ">=",
                threshold: SUSTAINED_FD_GRAD_THRESH,
                ratio: round_places(ratio, 4),
                persistence_ticks: Some(self.fd_leak_streak),
            });
        }

        // 3. Sustained swap thrashing & combined RAM+swap pressure
        if swap_out >= SUSTAINED_SWAP_OUT_THRESH {
            self.swap_thrash_streak += 1;
        } else {
            self.swap_thrash_streak = 0;
        }
        if mem_pct >= SUSTAINED_RAM_SWAP_MEM_THRESH && swap_out >= SUSTAINED_SWAP_OUT_THRESH {
            self.ram_swap_streak += 1;
        } else {
            self.ram_swap_streak = 0;
        }
        let ram_swap_min = 2usize.min(self.persistence_ticks);
        if (self.swap_thrash_streak >= self.persistence_ticks || self.ram_swap_streak >= ram_swap_min)
            && !violations.iter().any(|v| v.feature == "swap_out_rate")
        {
            let streak = self.swap_thrash_streak.max(self.ram_swap_streak);
            let ratio = (swap_out / SUSTAINED_SWAP_OUT_THRESH).max(1.0);
            violations.push(GuardrailViolation {
                feature: "swap_out_rate",
                value: round_places(swap_out, 4),
                comparator: ">=",
                threshold: SUSTAINED_SWAP_OUT_THRESH,
                ratio: round_places(ratio, 4),
                persistence_ticks: Some(streak),
            });
        }

        // 4. Sustained RAM saturation persistence (89%..93% sustained)
        if mem_pct >= SUSTAINED_RAM_SAT_THRESH {
            self.ram_saturation_streak += 1;
        } else {
            self.ram_saturation_streak = 0;
        }
        if self.ram_saturation_streak >= self.persistence_ticks
            && !violations.iter().any(|v| v.feature == "memory_percent")
        {
            let ratio = (mem_pct / SUSTAINED_RAM_SAT_THRESH)
                * (1.0 + 0.1 * ((self.ram_saturation_streak - self.persistence_ticks) as f64));
            violations.push(GuardrailViolation {
                feature: "memory_percent",
                value: round_places(mem_pct, 4),
                comparator: ">=",
                threshold: SUSTAINED_RAM_SAT_THRESH,
                ratio: round_places(ratio, 4),
                persistence_ticks: Some(self.ram_saturation_streak),
            });
        }

        // 5. Sustained D-state persistence
        if d_state >= SUSTAINED_D_STATE_THRESH {
            self.d_state_streak += 1;
        } else {
            self.d_state_streak = 0;
        }
        if self.d_state_streak >= self.persistence_ticks
            && !violations
                .iter()
                .any(|v| v.feature == "uninterruptible_d_state_count")
        {
            let ratio = (d_state / SUSTAINED_D_STATE_THRESH)
                * (1.0 + 0.15 * ((self.d_state_streak - self.persistence_ticks) as f64));
            violations.push(GuardrailViolation {
                feature: "uninterruptible_d_state_count",
                value: round_places(d_state, 4),
                comparator: ">=",
                threshold: SUSTAINED_D_STATE_THRESH,
                ratio: round_places(ratio, 4),
                persistence_ticks: Some(self.d_state_streak),
            });
        }

        let (triggered, final_violations, score) = finalize_guardrail_result(violations);
        (triggered, final_violations, score, self.counts())
    }
}

#[pyclass]
pub struct RustKernelGuardrailEvaluator {
    state: Mutex<GuardrailState>,
}

#[pymethods]
impl RustKernelGuardrailEvaluator {
    #[new]
    #[pyo3(signature = (persistence_ticks=3, dvfs_thermal_cooldown=3))]
    pub fn new(persistence_ticks: usize, dvfs_thermal_cooldown: usize) -> Self {
        Self {
            state: Mutex::new(GuardrailState::new(persistence_ticks, dvfs_thermal_cooldown)),
        }
    }

    pub fn evaluate<'py>(&self, py: Python<'py>, raw_24: Vec<f64>) -> PyResult<Bound<'py, PyDict>> {
        if raw_24.len() != 24 {
            return Err(PyValueError::new_err(format!(
                "RustKernelGuardrailEvaluator.evaluate expects 24 features, got {}",
                raw_24.len()
            )));
        }
        let (triggered, violations, score, counts) = py.allow_threads(|| {
            let mut guard = self.state.lock().unwrap_or_else(|e| e.into_inner());
            guard.evaluate(&raw_24)
        });
        build_guardrail_pydict(py, triggered, &violations, score, Some(counts))
    }

    pub fn get_persistence_counts<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let counts = {
            let guard = self.state.lock().unwrap_or_else(|e| e.into_inner());
            guard.counts()
        };
        let d = PyDict::new(py);
        for (k, v) in counts {
            d.set_item(k, v)?;
        }
        Ok(d)
    }

    pub fn reset(&self) {
        let mut guard = self.state.lock().unwrap_or_else(|e| e.into_inner());
        guard.reset();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_stateful_guardrails_dvfs_and_persistence() {
        let mut st = GuardrailState::new(3, 3);

        // Low-load DVFS downclock with 0 thermal events -> ignored
        let mut idle_dvfs = vec![0.0; 24];
        idle_dvfs[IDX_CPU_USAGE] = 4.0;
        idle_dvfs[IDX_CPU_FREQ_DEV] = -850.0;
        let (trig, _, _, _) = st.evaluate(&idle_dvfs);
        assert!(!trig);

        // Thermal throttle triggers and arms cooldown window
        let mut thermal_tick = vec![0.0; 24];
        thermal_tick[IDX_THERMAL_THROTTLE] = 1.0;
        let (trig_t, _, _, _) = st.evaluate(&thermal_tick);
        assert!(trig_t);

        // Immediately following low-load freq sag still caught during thermal cooldown
        let (trig_sag, v_sag, _, _) = st.evaluate(&idle_dvfs);
        assert!(trig_sag);
        assert!(v_sag.iter().any(|v| v.feature == "cpu_frequency_deviation"));

        st.reset();

        // Sustained FD leak (12.0 < 25.0 single-tick threshold) triggers on tick 3
        let mut fd_leak = vec![0.0; 24];
        fd_leak[IDX_OPEN_FDS_GRAD] = 12.0;
        assert!(!st.evaluate(&fd_leak).0);
        assert!(!st.evaluate(&fd_leak).0);
        let (trig_fd, v_fd, score_fd, _) = st.evaluate(&fd_leak);
        assert!(trig_fd);
        assert!(score_fd <= -0.15);
        assert!(v_fd.iter().any(|v| v.feature == "open_fds_gradient" && v.persistence_ticks == Some(3)));

        // Sustained RAM saturation (90.0 < 93.0) triggers on tick 3
        st.reset();
        let mut ram_sat = vec![0.0; 24];
        ram_sat[IDX_MEMORY_PERCENT] = 90.0;
        assert!(!st.evaluate(&ram_sat).0);
        assert!(!st.evaluate(&ram_sat).0);
        let (trig_ram, v_ram, _, _) = st.evaluate(&ram_sat);
        assert!(trig_ram);
        assert!(v_ram.iter().any(|v| v.feature == "memory_percent" && v.persistence_ticks == Some(3)));
    }
}
