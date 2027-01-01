"""Unit tests for CogniOS Deterministic Rule Engine."""

import os
import unittest
import psutil

from focusos.rules.process_vocab import match_process_to_bucket, is_protected_process
from focusos.attribution import compute_cpu_attribution, compute_ram_attribution, compute_workload_score
from focusos.rules.rule_engine import evaluate
from focusos.state_manager import WorkloadStateManager, WorkloadState
from focusos.policy import get_policy
from focusos.process_state import save_original, restore_process, is_tracked, clear_registry


class TestRuleEngine(unittest.TestCase):

    def test_01_process_vocabulary(self):
        """Test vocabulary keyword matching, word boundary isolation, and protection rules."""
        self.assertEqual(match_process_to_bucket("gcc"), "COMPILATION")
        self.assertEqual(match_process_to_bucket("g++"), "COMPILATION")
        self.assertEqual(match_process_to_bucket("clang-14"), "COMPILATION")
        # Word boundary tests: google-chrome should match BROWSING, not COMPILATION (via 'go')
        self.assertEqual(match_process_to_bucket("google-chrome"), "BROWSING")
        self.assertEqual(match_process_to_bucket("chrome"), "BROWSING")
        # bash should match CODING (and NOT collide with GNU assembler 'as')
        self.assertEqual(match_process_to_bucket("bash"), "CODING")
        self.assertEqual(match_process_to_bucket("as"), "COMPILATION")
        self.assertEqual(match_process_to_bucket("code"), "CODING")
        self.assertEqual(match_process_to_bucket("zoom"), "VIDEO_CALL")
        self.assertEqual(match_process_to_bucket("steam"), "GAMING")
        self.assertIsNone(match_process_to_bucket("unknown_process_xyz"))

        self.assertTrue(is_protected_process("systemd"))
        self.assertTrue(is_protected_process("pipewire"))
        self.assertTrue(is_protected_process("gnome-shell"))
        self.assertTrue(is_protected_process("Xorg"))
        self.assertFalse(is_protected_process("gcc"))
        self.assertFalse(is_protected_process("chrome"))

    def test_02_attribution_math(self):
        """Test CPU and RAM attribution calculations."""
        self.assertEqual(compute_cpu_attribution(60.0, 80.0), 0.75)
        self.assertEqual(compute_cpu_attribution(0.0, 0.0), 0.0)
        self.assertEqual(compute_cpu_attribution(120.0, 80.0), 1.0)
        self.assertEqual(compute_ram_attribution(500.0, 1000.0), 0.5)

    def test_03_rule_engine_evaluation(self):
        """Test rule engine snapshot scoring."""
        procs = [
            {"pid": 100, "name": "gcc", "cpu_percent": 70.0, "memory_rss_mb": 200.0},
            {"pid": 101, "name": "cc1plus", "cpu_percent": 20.0, "memory_rss_mb": 150.0},
        ]
        sys_metrics = {"cpu_usage_percent": 90.0, "memory_used": 4000.0, "core_count": 1}

        scores = evaluate(procs, sys_metrics)
        self.assertIn("COMPILATION", scores)
        self.assertGreater(scores["COMPILATION"]["score"], 0.5)

    def test_04_state_manager_transitions(self):
        """Test temporal persistence gate (OBSERVING -> CONFIRMED) and target_pids tracking."""
        sm = WorkloadStateManager(persistence_count=3)
        eval_data = {
            "COMPILATION": {
                "cpu_attribution": 0.8,
                "ram_attribution": 0.2,
                "evidence_score": 1.5,
                "score": 0.7,
                "process_count": 2,
                "matched_processes": [{"pid": 101, "name": "gcc", "cpu_percent": 50.0, "memory_rss_mb": 100.0}]
            }
        }
        sys_metrics = {"cpu_usage_percent": 80.0}

        # Cycle 1
        st1 = sm.update(eval_data, sys_metrics)
        self.assertEqual(st1["state"], WorkloadState.OBSERVING)

        # Cycle 2
        st2 = sm.update(eval_data, sys_metrics)
        self.assertEqual(st2["state"], WorkloadState.OBSERVING)

        # Cycle 3 -> Persistent threshold reached
        st3 = sm.update(eval_data, sys_metrics)
        self.assertEqual(st3["state"], WorkloadState.CONFIRMED)
        self.assertIn(101, st3.get("target_pids", []))
        self.assertTrue(any("gcc" in item for item in st3.get("evidence", [])))

    def test_05_policy_mapping(self):
        """Test policy retrieval."""
        pol = get_policy("COMPILATION")
        self.assertEqual(pol["target_bucket_nice"], -10)
        self.assertEqual(pol["background_nice"], +7)

        pol_unk = get_policy("UNKNOWN_CATEGORY")
        self.assertEqual(pol_unk["workload"], "UNKNOWN")

    def test_06_process_state_rollback(self):
        """Test process state registry and rollback mechanism."""
        clear_registry()
        current_proc = psutil.Process()
        saved = save_original(current_proc, "TEST_POLICY")
        self.assertTrue(saved)
        self.assertTrue(is_tracked(current_proc.pid))

        restored = restore_process(current_proc.pid)
        self.assertTrue(restored)
        self.assertFalse(is_tracked(current_proc.pid))

    def test_07_apply_policy_prioritization(self):
        """Test apply_policy prioritizes target processes and depresses background processes."""
        from unittest.mock import patch
        from focusos.optimisation import apply_policy

        class MockProc:
            def __init__(self, pid, name, nice_val=0):
                self.pid = pid
                self.info = {"pid": pid, "name": name}
                self._nice = nice_val
                self.affinity = []
            def nice(self, val=None):
                if val is not None:
                    self._nice = val
                return self._nice
            def cpu_affinity(self, aff=None):
                if aff is not None:
                    self.affinity = aff
                return self.affinity
            def create_time(self):
                return 1000.0

        proc_target = MockProc(201, "gcc", 0)
        proc_bg = MockProc(202, "spotify", 0)

        with patch("psutil.process_iter", return_value=[proc_target, proc_bg]), \
             patch("focusos.optimisation.is_protected", return_value=False), \
             patch("focusos.optimisation.get_min_settable_nice", return_value=-20), \
             patch("focusos.optimisation.save_original", return_value=True):

            state = {"workload": "COMPILATION", "target_pids": [201]}
            policy = {
                "workload": "COMPILATION",
                "target_bucket_nice": -10,
                "background_nice": 7,
                "affinity_pin": True,
            }

            actions = apply_policy(policy, state, conn=None)
            self.assertEqual(proc_target.nice(), -10)
            self.assertEqual(proc_bg.nice(), 7)
            self.assertTrue(any(a["pid"] == 201 and "nice -> -10" in a["action"] for a in actions))
            self.assertTrue(any(a["pid"] == 202 and "depress_nice -> 7" in a["action"] for a in actions))

    def test_08_apply_policy_unprivileged_is_noop(self):
        """Without CAP_SYS_NICE nothing is changed, because nothing could be restored."""
        from unittest.mock import patch, MagicMock
        from focusos.optimisation import apply_policy

        procs = []
        for pid, name in ((301, "gcc"), (302, "spotify")):
            p = MagicMock()
            p.pid = pid
            p.info = {"pid": pid, "name": name}
            p.nice.return_value = 0
            procs.append(p)

        with patch("psutil.process_iter", return_value=procs), \
             patch("focusos.optimisation.is_protected", return_value=False), \
             patch("focusos.optimisation.get_min_settable_nice", return_value=20), \
             patch("focusos.optimisation.save_original") as save:
            policy = {"workload": "COMPILATION", "target_bucket_nice": -10, "background_nice": 7}
            actions = apply_policy(policy, {"workload": "COMPILATION", "target_pids": [301]})

        self.assertEqual(actions, [])
        save.assert_not_called()
        for p in procs:
            for call in p.nice.call_args_list:
                self.assertEqual(call.args, (), "nice() must only be read, never set")

    def test_08b_min_settable_nice_follows_rlimit(self):
        from unittest.mock import patch
        import resource
        from focusos import optimisation as opt

        with patch("os.geteuid", return_value=1000), \
             patch.object(opt, "_has_cap_sys_nice", return_value=False):
            with patch("resource.getrlimit", return_value=(0, 0)):
                self.assertEqual(opt.get_min_settable_nice(), 20)
            with patch("resource.getrlimit", return_value=(30, 30)):
                self.assertEqual(opt.get_min_settable_nice(), -10)
        with patch("os.geteuid", return_value=0):
            self.assertEqual(opt.get_min_settable_nice(), -20)

    def test_09_workload_switch_transition(self):
        """Test that switching workloads while in OPTIMIZED state triggers RESTORING before OBSERVING/CONFIRMED."""
        sm = WorkloadStateManager(persistence_count=2, cooldown_sec=1)
        eval_comp = {
            "COMPILATION": {
                "cpu_attribution": 0.8, "ram_attribution": 0.2, "evidence_score": 1.0,
                "score": 0.8, "process_count": 1, "matched_processes": [{"pid": 1, "name": "gcc", "cpu_percent": 50, "memory_rss_mb": 100}]
            }
        }
        eval_browse = {
            "BROWSING": {
                "cpu_attribution": 0.8, "ram_attribution": 0.2, "evidence_score": 1.0,
                "score": 0.8, "process_count": 1, "matched_processes": [{"pid": 2, "name": "chrome", "cpu_percent": 50, "memory_rss_mb": 100}]
            }
        }
        sys_metrics = {"cpu_usage_percent": 60.0}

        # 1. Establish and optimize COMPILATION
        sm.update(eval_comp, sys_metrics)
        st = sm.update(eval_comp, sys_metrics)
        self.assertEqual(st["state"], WorkloadState.CONFIRMED)
        sm.mark_optimized()
        self.assertEqual(sm.current_state, WorkloadState.OPTIMIZED)

        # 2. Switch to BROWSING -> cycle 1 must trigger RESTORING
        st1 = sm.update(eval_browse, sys_metrics)
        self.assertEqual(st1["state"], WorkloadState.RESTORING)
        self.assertEqual(st1["workload"], "BROWSING")

        # 3. Cycle 2 sustained BROWSING -> transitions to OBSERVING
        st2 = sm.update(eval_browse, sys_metrics)
        self.assertEqual(st2["state"], WorkloadState.OBSERVING)

        # 4. Cycle 3 sustained BROWSING -> transitions to CONFIRMED
        st3 = sm.update(eval_browse, sys_metrics)
        self.assertEqual(st3["state"], WorkloadState.CONFIRMED)

    IDLE_METRICS = {"cpu_usage_percent": 5.0, "memory_used": 4000.0, "core_count": 4}

    @staticmethod
    def _proc(pid, name, cpu, ram_mb, cmdline=None):
        """Process dict with an explicit cmdline, so no real process is looked up."""
        return {"pid": pid, "name": name, "cpu_percent": cpu, "memory_rss_mb": ram_mb,
                "cmdline": cmdline or [name]}

    def _idle_desktop(self):
        return [
            self._proc(900001, "bash", 0.0, 6.0),
            self._proc(900002, "zsh", 0.2, 8.0),
            self._proc(900003, "tmux", 0.1, 5.0),
            self._proc(900004, "gnome-terminal-server", 0.5, 60.0),
        ]

    def test_10_idle_shells_are_not_coding(self):
        """Open but idle shells and terminals must not block IDLE."""
        scores = evaluate(self._idle_desktop(), self.IDLE_METRICS)
        self.assertEqual(scores["CODING"]["process_count"], 0)

        st = WorkloadStateManager().update(scores, self.IDLE_METRICS)
        self.assertEqual(st["state"], WorkloadState.IDLE)
        self.assertEqual(st["workload"], "IDLE")

    def test_11_single_python3_at_3pct_is_not_coding(self):
        """One low-CPU python3 is dropped even with a large RSS, and is not UNKNOWN either."""
        procs = self._idle_desktop() + [self._proc(900005, "python3", 3.0, 250.0, ["python3", "app.py"])]
        scores = evaluate(procs, self.IDLE_METRICS)
        self.assertEqual(scores["CODING"]["process_count"], 0)
        self.assertNotIn("UNKNOWN", scores)

        st = WorkloadStateManager().update(scores, self.IDLE_METRICS)
        self.assertEqual(st["state"], WorkloadState.IDLE)
        self.assertEqual(st["workload"], "IDLE")

    def test_12_cognios_own_processes_ignored(self):
        """CogniOS's own processes are skipped by pid and command line; a user's script is not."""
        procs = [
            self._proc(os.getpid(), "python3", 25.0, 250.0),
            self._proc(900006, "python3", 25.0, 250.0, ["python3", "/opt/cognios/cognios_as_daemon.py"]),
            self._proc(900007, "python3", 25.0, 250.0, ["python3", "train.py"]),
        ]
        scores = evaluate(procs, {"cpu_usage_percent": 30.0, "memory_used": 4000.0, "core_count": 4})
        self.assertEqual([p["pid"] for p in scores["CODING"]["matched_processes"]], [900007])
        self.assertNotIn("UNKNOWN", scores)

    def test_13_browser_only(self):
        """A busy browser on its own is BROWSING, with no CODING evidence."""
        procs = [self._proc(900008, "firefox", 25.0, 900.0)]
        scores = evaluate(procs, {"cpu_usage_percent": 30.0, "memory_used": 4000.0, "core_count": 4})
        self.assertGreater(scores["BROWSING"]["process_count"], 0)
        self.assertEqual(scores["CODING"]["process_count"], 0)
        self.assertEqual(max(scores, key=lambda b: scores[b]["score"]), "BROWSING")

    def test_14_ide_and_compiler(self):
        """An IDE stays strong CODING evidence next to a running compiler."""
        procs = [
            self._proc(900009, "code", 15.0, 600.0),
            self._proc(900010, "gcc", 60.0, 200.0),
            self._proc(900011, "cc1plus", 40.0, 300.0),
        ]
        scores = evaluate(procs, {"cpu_usage_percent": 60.0, "memory_used": 4000.0, "core_count": 4})
        self.assertGreaterEqual(scores["CODING"]["process_count"], 1)
        self.assertEqual(scores["COMPILATION"]["process_count"], 2)

    def test_15_weak_signal_helper(self):
        """Shells and interpreters are weak signals, IDEs are not; both still map to CODING."""
        from focusos.rules.process_vocab import is_weak_signal

        for name in ("bash", "python3.12", "gnome-terminal-server"):
            self.assertTrue(is_weak_signal(name), name)
        for name in ("code", "rust-analyzer", "firefox", ""):
            self.assertFalse(is_weak_signal(name), name)
        self.assertEqual(match_process_to_bucket("bash"), "CODING")


    def test_16_editor_on_cognios_folder_counts(self):
        """Known editors and compilers count even when their command line mentions CogniOS."""
        procs = [
            self._proc(900012, "vim", 1.0, 30.0, ["vim", "/home/u/CogniOS/config.py"]),
            self._proc(900013, "gcc", 60.0, 200.0, ["gcc", "/home/u/CogniOS/a.c"]),
            self._proc(900014, "python3", 25.0, 250.0, ["python3", "/home/u/CogniOS/main.py"]),
        ]
        scores = evaluate(procs, {"cpu_usage_percent": 30.0, "memory_used": 4000.0, "core_count": 4})
        self.assertEqual([p["pid"] for p in scores["CODING"]["matched_processes"]], [900012])
        self.assertEqual(scores["COMPILATION"]["process_count"], 1)


class TestRestoreWorkloadStateAndCleanup(unittest.TestCase):

    def setUp(self):
        import os
        import tempfile
        from focusos import process_state

        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp_dir.name, "test.db")
        self._orig_registry = dict(process_state._registry)
        process_state._registry.clear()

    def tearDown(self):
        from focusos import process_state

        process_state._registry.clear()
        process_state._registry.update(self._orig_registry)
        self.tmp_dir.cleanup()

    def test_restore_workload_state_logs_event(self):
        """restore_workload_state(conn) writes all 10 optimization_events columns cleanly."""
        from unittest.mock import patch
        import db
        from focusos.optimisation import restore_workload_state

        conn = db.create_connection(self.db_path)
        try:
            db.init_optimization_events_table(conn)
            with patch("focusos.optimisation.restore_all", return_value=2):
                restored = restore_workload_state(conn=conn)

            self.assertEqual(restored, 2)
            row = conn.execute(
                "SELECT pid, process_name, workload, action, old_value, new_value, reason, success "
                "FROM optimization_events"
            ).fetchone()
            self.assertEqual(
                row,
                (
                    0,
                    "SYSTEM",
                    "RESTORE_ALL",
                    "restore",
                    "MODIFIED",
                    "ORIGINAL",
                    "Restored 2 process priorities to initial values",
                    1,
                ),
            )
        finally:
            conn.close()

    def test_restore_workload_state_skips_log_when_zero_restored(self):
        """restore_workload_state(conn) writes no row when nothing was restored."""
        from unittest.mock import patch
        import db
        from focusos.optimisation import restore_workload_state

        conn = db.create_connection(self.db_path)
        try:
            db.init_optimization_events_table(conn)
            with patch("focusos.optimisation.restore_all", return_value=0):
                restored = restore_workload_state(conn=conn)

            self.assertEqual(restored, 0)
            count = conn.execute("SELECT COUNT(*) FROM optimization_events").fetchone()[0]
            self.assertEqual(count, 0)
        finally:
            conn.close()

    def _make_mock_proc(self, pid, name, initial_nice=0, set_nice_exc=None, affinity_exc=None):
        class MockProc(psutil.Process):
            def __init__(self):
                self._pid = pid
                self.info = {"pid": pid, "name": name}
                self._nice = initial_nice

            def name(self):
                return name

            def create_time(self):
                return 1000.0

            def nice(self, val=None):
                if val is not None:
                    if set_nice_exc is not None:
                        raise set_nice_exc
                    self._nice = val
                return self._nice

            def cpu_affinity(self, aff=None):
                if aff is not None and affinity_exc is not None:
                    raise affinity_exc
                return [0, 1]

            def ionice(self, *args):
                return None

        return MockProc()

    def test_apply_policy_discards_newly_saved_entry_on_nice_failure(self):
        """Failed proc.nice() removes newly added entries from memory and SQLite."""
        import sqlite3
        from unittest.mock import patch
        from focusos import process_state
        from focusos.optimisation import apply_policy

        proc_target = self._make_mock_proc(
            401, "gcc", initial_nice=0, set_nice_exc=psutil.AccessDenied(401)
        )
        proc_bg = self._make_mock_proc(
            402, "spotify", initial_nice=0, set_nice_exc=psutil.NoSuchProcess(402)
        )
        proc_affinity_fail = self._make_mock_proc(
            403, "clang", initial_nice=0, affinity_exc=psutil.AccessDenied(403)
        )
        proc_already_tracked = self._make_mock_proc(
            404, "make", initial_nice=0, set_nice_exc=psutil.AccessDenied(404)
        )

        orig_save = process_state._db_save
        orig_delete = process_state._db_delete
        with patch.object(process_state, "_db_save", side_effect=lambda p, d: orig_save(p, d, self.db_path)), \
             patch.object(process_state, "_db_delete", side_effect=lambda p: orig_delete(p, self.db_path)), \
             patch("psutil.process_iter", return_value=[proc_target, proc_bg, proc_affinity_fail, proc_already_tracked]), \
             patch("focusos.optimisation.is_protected", return_value=False), \
             patch("focusos.optimisation.get_min_settable_nice", return_value=-20):

            # Pre-seed an already-tracked process before apply_policy runs.
            self.assertTrue(process_state.save_original(proc_already_tracked, "PRIOR"))

            policy = {
                "workload": "COMPILATION",
                "target_bucket_nice": -10,
                "background_nice": 7,
                "affinity_pin": True,
            }
            actions = apply_policy(policy, {"workload": "COMPILATION", "target_pids": [401, 403, 404]})

        # Unmodified PIDs whose nice() failed must be discarded.
        self.assertFalse(process_state.is_tracked(401))
        self.assertFalse(process_state.is_tracked(402))
        # PID whose nice() succeeded (even if cpu_affinity failed) must stay tracked.
        self.assertTrue(process_state.is_tracked(403))
        # Previously tracked PID must remain tracked even when a later nice() fails.
        self.assertTrue(process_state.is_tracked(404))
        self.assertTrue(any(a["pid"] == 401 and a["action"] == "nice_failed" and not a["success"] for a in actions))

        conn = sqlite3.connect(self.db_path)
        try:
            saved_pids = {
                row[0] for row in conn.execute("SELECT pid FROM process_state_registry").fetchall()
            }
        finally:
            conn.close()
        self.assertEqual(saved_pids, {403, 404})


if __name__ == "__main__":
    unittest.main()

