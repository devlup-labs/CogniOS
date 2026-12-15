"""Unit tests for OS Doctor attribution, 24-feature issue labels, LLM defaults, bounded BlackBox chat history, dynamic provider detection, and daemon startup imports."""

import json
import os
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import config
import dashboard.data_provider as dp
from blackbox import nl_query
from os_doctor import alerts_db, llm_layer
from os_doctor.featuring import ML_FEATURES, build_unified_vector
import pandas as pd


class TestOSDoctorLLMLayerAndDefaults(unittest.TestCase):
    """Covers metadata attribution, legacy raw_row fallback, all 24 ML_FEATURES, bounded chat history, provider detection, and daemon imports."""

    def test_01_metadata_process_attribution_and_fingerprint(self):
        """build_process_table reads process peaks, gradients, and open_fds from metadata_row produced by build_unified_vector."""
        sys_row = {feat: 1.0 for feat in ML_FEATURES}
        sys_row["cpu_usage_percent"] = 92.4
        sys_row["timestamp"] = "2026-12-05T10:00:00+00:00"
        sys_df = pd.DataFrame([sys_row])
        sys_df.attrs["sys_id"] = 77

        proc_df = pd.DataFrame([{
            "cpu_1_pid": 4321,
            "cpu_1_ppid": 1,
            "cpu_1_name": "rustc",
            "cpu_1_status": "running",
            "cpu_1_cpu_peak": 91.5,
            "cpu_1_cpu_peak_gradient": 14.2,
            "ram_1_pid": 4321,
            "ram_1_ppid": 1,
            "ram_1_name": "rustc",
            "ram_1_status": "running",
            "ram_1_peak": 640.0,
            "ram_1_peak_gradient": 0.0,
            "ram_1_open_fds": 128,
        }])
        proc_df.attrs["has_timestamp"] = True
        proc_df.attrs["timestamp"] = "2026-12-05T10:00:00+00:00"

        ml_df, metadata_row = build_unified_vector(sys_df, proc_df)
        raw_row = ml_df.iloc[0].to_dict()

        # Confirm per-process columns live exclusively in metadata_row, not raw_row
        self.assertNotIn("cpu_1_cpu_peak", raw_row)
        self.assertNotIn("ram_1_peak", raw_row)
        self.assertIn("cpu_1_cpu_peak", metadata_row)

        table = llm_layer.build_process_table(metadata_row, raw_row)
        by_slot = {entry["slot"]: entry for entry in table}
        self.assertEqual(set(by_slot.keys()), {"cpu_1", "ram_1"})
        self.assertAlmostEqual(float(by_slot["cpu_1"]["metric_value"]), 91.5)
        self.assertAlmostEqual(float(by_slot["cpu_1"]["metric_gradient"]), 14.2)
        self.assertAlmostEqual(float(by_slot["ram_1"]["metric_value"]), 640.0)
        self.assertAlmostEqual(float(by_slot["ram_1"]["metric_gradient"]), 0.0)
        self.assertEqual(by_slot["ram_1"]["open_fds"], 128)

        top = llm_layer.get_top_process(table)
        self.assertIsNotNone(top)
        self.assertEqual(top["name"], "rustc")
        self.assertEqual(top["kind"], "cpu")

        # Fingerprint must key on offending process rather than collapsing to 'system'
        self.assertNotEqual(
            llm_layer._fingerprint(top, -0.22),
            llm_layer._fingerprint(None, -0.22),
        )
        prompt = llm_layer.build_prompt(top, [("cpu_usage_percent", 92.4, 5.1)])
        self.assertIn("name=rustc pid=4321", prompt)
        self.assertIn("CPU peak %: 91.50", prompt)

    def test_02_legacy_raw_row_fallback_compatibility(self):
        """Historical alerts.db rows with process peaks stored in data['raw'] still resolve cleanly."""
        legacy_meta = {
            "timestamp": "2026-01-10T08:00:00+00:00",
            "cpu_1_pid": 9001,
            "cpu_1_ppid": 1,
            "cpu_1_name": "ffmpeg",
            "cpu_1_status": "running",
            "ram_2_pid": 9002,
            "ram_2_ppid": 1,
            "ram_2_name": "postgres",
            "ram_2_status": "running",
        }
        legacy_raw = {
            "cpu_1_cpu_peak": 88.4,
            "cpu_1_cpu_peak_gradient": 9.5,
            "ram_2_peak": 512.0,
            "ram_2_peak_gradient": 4.0,
            "ram_2_open_fds": 75,
        }

        table = llm_layer.build_process_table(legacy_meta, legacy_raw)
        by_slot = {entry["slot"]: entry for entry in table}
        self.assertAlmostEqual(float(by_slot["cpu_1"]["metric_value"]), 88.4)
        self.assertAlmostEqual(float(by_slot["cpu_1"]["metric_gradient"]), 9.5)
        self.assertAlmostEqual(float(by_slot["ram_2"]["metric_value"]), 512.0)
        self.assertEqual(by_slot["ram_2"]["open_fds"], 75)

        top = llm_layer.get_top_process(table)
        self.assertIsNotNone(top)
        self.assertEqual(top["name"], "ffmpeg")
        self.assertEqual(top["kind"], "cpu")

    def test_03_idle_filtering_and_cpu_vs_ram_normalization(self):
        """Idle processes are ignored and CPU% is normalized against RAM MB."""
        idle_table = [
            {"slot": "cpu_1", "kind": "cpu", "name": "kworker", "status": "idle", "metric_value": 35.0, "metric_gradient": 0.0},
            {"slot": "cpu_2", "kind": "cpu", "name": "systemd", "status": "sleeping", "metric_value": 1.8, "metric_gradient": 0.0},
            {"slot": "ram_1", "kind": "ram", "name": "browser_helper", "status": "sleeping", "metric_value": 320.0, "metric_gradient": 0.0},
            {"slot": "ram_2", "kind": "ram", "name": "dbus-daemon", "status": "running", "metric_value": 90.0, "metric_gradient": 0.0},
            {"slot": "ram_3", "kind": "ram", "name": 0.0, "status": "sleeping", "metric_value": 1024.0, "metric_gradient": 0.0},
        ]
        self.assertIsNone(llm_layer.get_top_process(idle_table))

        # Active CPU hog (85% -> 0.85) beats moderate resident RAM (1200 MB -> ~0.29)
        cpu_vs_mod_ram = [
            {"slot": "cpu_1", "kind": "cpu", "name": "gcc", "status": "running", "metric_value": 85.0, "metric_gradient": 12.0},
            {"slot": "ram_1", "kind": "ram", "name": "code", "status": "sleeping", "metric_value": 1200.0, "metric_gradient": 0.0},
        ]
        top_cpu = llm_layer.get_top_process(cpu_vs_mod_ram)
        self.assertEqual(top_cpu["name"], "gcc")
        self.assertEqual(top_cpu["kind"], "cpu")

        # Heavy RAM hog (2800 MB -> ~0.68) beats minor CPU usage (12% -> 0.12)
        ram_hog_vs_low_cpu = [
            {"slot": "cpu_1", "kind": "cpu", "name": "top", "status": "running", "metric_value": 12.0, "metric_gradient": 0.5},
            {"slot": "ram_1", "kind": "ram", "name": "node_leak", "status": "sleeping", "metric_value": 2800.0, "metric_gradient": 22.0},
        ]
        top_ram = llm_layer.get_top_process(ram_hog_vs_low_cpu)
        self.assertEqual(top_ram["name"], "node_leak")
        self.assertEqual(top_ram["kind"], "ram")

    def test_04_explain_titles_and_culprits(self):
        from os_doctor.explain import EXPLANATIONS, explain
        for (feat, direction), (title, cause, action) in EXPLANATIONS.items():
            self.assertTrue(title and cause and action, (feat, direction))
        slow = EXPLANATIONS[("cpu_frequency_deviation", "low")][0]
        self.assertIn("slow", slow.lower())
        meta = {"cpu_1_name": "cargo", "cpu_1_pid": 5, "ram_1_name": "chrome", "ram_1_pid": 6}
        out = explain({"raw": {}, "scaled": {"io_psi_full_avg10": 9.0}, "culprit": {"name": "dd", "pid": 7}}, meta)
        self.assertIn("I/O", out["issue"])
        self.assertIn("dd", str(out))

    def test_05_groq_model_defaults_and_legacy_override_fallback(self):
        """GROQ_MODEL defaults to llama-3.3-70b-versatile across config, .env.example, dashboard/app.py, and legacy overrides."""
        self.assertEqual(config.DEFAULT_GROQ_MODEL, "llama-3.3-70b-versatile")
        self.assertEqual(config._normalize_groq_model("qwen/qwen3.8-27b"), "llama-3.3-70b-versatile")
        self.assertEqual(config._normalize_groq_model(""), "llama-3.3-70b-versatile")
        self.assertEqual(config._normalize_groq_model("llama-3.1-8b-instant"), "llama-3.1-8b-instant")

        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(repo_root, ".env.example"), "r", encoding="utf-8") as fh:
            env_example = fh.read()
        self.assertIn("GROQ_MODEL=llama-3.3-70b-versatile", env_example)
        self.assertNotIn("qwen/qwen3.8-27b", env_example)

        with open(os.path.join(repo_root, "dashboard", "app.py"), "r", encoding="utf-8") as fh:
            app_src = fh.read()
        self.assertNotIn("qwen/qwen3.8-27b", app_src)
        self.assertIn("llama-3.3-70b-versatile", app_src)

        with tempfile.TemporaryDirectory() as tmpdir:
            override_file = os.path.join(tmpdir, "config_overrides.json")
            with open(override_file, "w", encoding="utf-8") as fh:
                json.dump({"GROQ_MODEL": "qwen/qwen3.8-27b"}, fh)

            prev_model = config.GROQ_MODEL
            try:
                with patch.object(config, "CONFIG_OVERRIDES_PATH", override_file):
                    config.load_config_overrides()
                    self.assertEqual(config.GROQ_MODEL, "llama-3.3-70b-versatile")
            finally:
                config.GROQ_MODEL = prev_model

    def test_06_blackbox_bounded_chat_history_and_non_streaming_temperature(self):
        """_chat_history stays capped at 10 messages and ask_groq(stream=False) uses temperature=0.3."""
        nl_query._chat_history.clear()
        history_ref = nl_query._chat_history
        observed_lengths = []

        def _fake_ask_groq(**kwargs):
            hist = kwargs.get("history") or []
            observed_lengths.append(len(hist))
            return "CPU load was 42.0% and RAM usage was 55.0%."

        try:
            with patch.object(nl_query, "build_llm_context", return_value="T-60s CPU=42% RAM=55%"), \
                 patch.object(nl_query, "ask_groq", side_effect=_fake_ask_groq):
                dummy_conn = MagicMock()
                for idx in range(8):
                    resp = nl_query.query_telemetry(
                        f"Why did CPU spike at sample {idx}?",
                        conn=dummy_conn,
                        stream=False,
                    )
                    self.assertIn("CPU", resp)

            self.assertIs(nl_query._chat_history, history_ref)
            self.assertEqual(len(nl_query._chat_history), 10)
            self.assertTrue(all(length <= 10 for length in observed_lengths))
            self.assertIn("sample 3", nl_query._chat_history[0]["content"])
            self.assertEqual(nl_query._chat_history[0]["role"], "user")
            self.assertEqual(nl_query._chat_history[-1]["role"], "assistant")

            # Verify non-streaming ask_groq uses temperature=0.3 and caps direct history inputs
            oversized_history = [
                {"role": "user" if i % 2 == 0 else "assistant", "content": f"msg {i}"}
                for i in range(16)
            ]
            with patch.object(nl_query, "generate_text", return_value="CPU steady at 15%.") as generate:
                out = nl_query.ask_groq(
                    user_content="",
                    system_prompt="SYS",
                    model="qwen/qwen3.8-27b",
                    stream=False,
                    api_key="gsk_unit_test_key",
                    history=oversized_history,
                )
            self.assertEqual(out, "CPU steady at 15%.")
            call_kwargs = generate.call_args.kwargs
            self.assertAlmostEqual(call_kwargs["temperature"], 0.3)
            self.assertEqual(call_kwargs["config"].groq_model, "llama-3.3-70b-versatile")
            self.assertEqual(call_kwargs["config"].provider_order, ("groq",))
            self.assertEqual(generate.call_args.args[0].count("msg "), 10)
        finally:
            nl_query._chat_history.clear()

    def test_07_dynamic_provider_detection_groq_gemini_ollama_offline(self):
        """detect_active_llm_provider and get_os_doctor_summary_stats reflect active Groq, Gemini, Ollama, or offline state."""
        clean_env = {
            "GROQ_API_KEY": "",
            "GROQ_MODEL": "",
            "GEMMA_API_KEY": "",
            "GEMINI_API_KEY": "",
            "gem_api_key": "",
            "GEMMA_MODEL": "",
            "GEMINI_MODEL": "",
            "OLLAMA_MODEL": "",
        }

        with patch.dict(os.environ, clean_env, clear=False), \
             patch.object(config, "GROQ_API_KEY", ""), \
             patch.object(config, "GROQ_MODEL", "llama-3.3-70b-versatile"):
            # 1. Groq active
            with patch.dict(os.environ, {"GROQ_API_KEY": "gsk_live_key_123", "GROQ_MODEL": "qwen/qwen3.8-27b"}):
                self.assertEqual(dp.detect_active_llm_provider(), "Groq (llama-3.3-70b-versatile)")
                self.assertEqual(dp.get_os_doctor_summary_stats()["provider"], "Groq (llama-3.3-70b-versatile)")

            # 2. Gemini active
            with patch.dict(os.environ, {"GEMINI_API_KEY": "AIza_gemini_key", "GEMINI_MODEL": "gemini-2.5-flash"}):
                self.assertEqual(dp.detect_active_llm_provider(), "Gemini (gemini-2.5-flash)")

            # 3. Ollama active when local daemon is reachable
            with patch.object(dp, "_is_ollama_reachable", return_value=True):
                self.assertEqual(dp.detect_active_llm_provider(), "Ollama (gemma2:2b)")

            # 4. Offline when no keys configured and Ollama unreachable
            with patch.object(dp, "_is_ollama_reachable", return_value=False):
                self.assertEqual(dp.detect_active_llm_provider(), "Offline (No LLM)")

    def test_08_daemon_startup_skips_unused_llm_explainer_and_google_genai(self):
        """Importing cognios_as_daemon does not eagerly import focusos.llm_explainer or google.genai."""
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        probe = (
            "import sys, time; "
            "t0 = time.perf_counter(); "
            "import cognios_as_daemon; "
            "elapsed_ms = (time.perf_counter() - t0) * 1000.0; "
            "assert 'focusos.llm_explainer' not in sys.modules, 'llm_explainer still imported'; "
            "assert 'google.genai' not in sys.modules, 'google.genai eagerly loaded'; "
            "print(f'import_ms={elapsed_ms:.2f}')"
        )
        proc = subprocess.run(
            [sys.executable, "-c", probe],
            cwd=repo_root,
            env={**os.environ, "PYTHONPATH": repo_root},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"stdout={proc.stdout}\nstderr={proc.stderr}")

    def test_09_runtime_config_overrides_propagate_across_env_notifier_nl_query_and_views(self):
        """Saved/reloaded config_overrides.json updates os.environ, notifier thresholds, nl_query model, and live fragment refresh."""
        import notifier
        import dashboard.data_provider as dp

        tracked_attrs = (
            "GROQ_MODEL",
            "GROQ_API_KEY",
            "BLACKBOX_CPU_CRITICAL",
            "BLACKBOX_MEM_CRITICAL",
            "BLACKBOX_SWAP_CRITICAL",
            "BLACKBOX_TEMP_CRITICAL",
            "AUTO_REFRESH",
        )
        prev_cfg = {k: getattr(config, k) for k in tracked_attrs}
        prev_mtime = config._LAST_OVERRIDES_MTIME
        prev_env = {k: os.environ.get(k) for k in ("GROQ_MODEL", "GROQ_API_KEY")}

        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                ov_path = os.path.join(tmpdir, "config_overrides.json")
                with open(ov_path, "w", encoding="utf-8") as fh:
                    json.dump(
                        {
                            "GROQ_MODEL": "llama-3.1-8b-instant",
                            "GROQ_API_KEY": "gsk_reloaded_override",
                            "BLACKBOX_CPU_CRITICAL": 77.0,
                            "BLACKBOX_MEM_CRITICAL": 81.0,
                            "BLACKBOX_SWAP_CRITICAL": 65.0,
                            "BLACKBOX_TEMP_CRITICAL": 72.0,
                            "AUTO_REFRESH": 5,
                        },
                        fh,
                    )

                os.environ["GROQ_MODEL"] = "llama-3.3-70b-versatile"
                os.environ["GROQ_API_KEY"] = "gsk_stale_env"
                with patch.object(config, "CONFIG_OVERRIDES_PATH", ov_path):
                    config._LAST_OVERRIDES_MTIME = None
                    self.assertTrue(config.reload_config_overrides_if_changed())
                    self.assertEqual(os.environ.get("GROQ_MODEL"), "llama-3.1-8b-instant")
                    self.assertEqual(os.environ.get("GROQ_API_KEY"), "gsk_reloaded_override")
                    self.assertEqual(nl_query._resolve_groq_model(None), "llama-3.1-8b-instant")
                    self.assertEqual(
                        dp.detect_active_llm_provider(),
                        "Groq (llama-3.1-8b-instant)",
                    )
                    self.assertEqual(
                        notifier._get_notifier_thresholds(),
                        (
                            ("cpu_usage_percent", "CPU", 77.0),
                            ("memory_percent", "RAM", 81.0),
                            ("disk_usage_percent", "Disk", 90.0),
                            ("swap_percent", "Swap", 65.0),
                            ("max_temp", "Temperature", 72.0),
                        ),
                    )

                    recorded_run_every = []
                    calls = []

                    def _fake_fragment(*, run_every=None, **_kwargs):
                        recorded_run_every.append(run_every)
                        def _wrap(fn):
                            return fn
                        return _wrap

                    def _dummy_body():
                        calls.append(True)

                    dp._LIVE_FRAGMENTS.clear()
                    with patch.object(dp.st, "fragment", side_effect=_fake_fragment):
                        dp.render_live_fragment(_dummy_body)
                    self.assertEqual(recorded_run_every, [5])
                    self.assertEqual(calls, [True])
        finally:
            dp._LIVE_FRAGMENTS.clear()
            for k, val in prev_cfg.items():
                setattr(config, k, val)
            config._LAST_OVERRIDES_MTIME = prev_mtime
            for k, val in prev_env.items():
                if val is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = val

    def test_10_nl_query_on_topic_regex_and_llm_payload_type_guards(self):
        """NL query accepts valid RAM/OS Doctor/page-fault queries while blocking off-topic prompts; llm_layer handles malformed payloads and expires cooldown cache."""
        # Valid observability phrasing (previously false-rejected by literal dots or narrow lookahead)
        for valid_q in (
            "What is RAM usage right now?",
            "Why is swap high and causing page fault spikes?",
            "How is OS Doctor root cause computed?",
            "Why are there zombie processes?",
            "What is my load average?",
        ):
            blocked, reason = nl_query._is_off_topic(valid_q)
            self.assertFalse(blocked, msg=f"Valid query falsely blocked ({reason}): {valid_q}")

        for invalid_q in (
            "What is the capital of France?",
            "Write a poem about cats",
            "How to cook pasta?",
        ):
            blocked, _ = nl_query._is_off_topic(invalid_q)
            self.assertTrue(blocked, msg=f"Off-topic query was not blocked: {invalid_q}")

        # _chat_history stays concise without duplicating full telemetry dumps across prior turns
        nl_query._chat_history.clear()
        try:
            with patch.object(nl_query, "build_llm_context", return_value="T-60s TELEMETRY_DUMP_MARKER"), \
                 patch.object(nl_query, "ask_groq", return_value="CPU load is normal at 12.0%."):
                nl_query.query_telemetry("What is my RAM usage?", conn=MagicMock(), stream=False)
                nl_query.query_telemetry("How is CPU load?", conn=MagicMock(), stream=False)
            self.assertEqual(len(nl_query._chat_history), 4)
            self.assertEqual(nl_query._chat_history[0]["content"], "What is my RAM usage?")
            self.assertNotIn("TELEMETRY_DUMP_MARKER", nl_query._chat_history[0]["content"])
        finally:
            nl_query._chat_history.clear()

        # Defensive payload & cache guards in os_doctor/llm_layer.py
        parsed_list = llm_layer.parse_llm_response("[1, 2, 3]")
        self.assertIsInstance(parsed_list, dict)
        self.assertIn("cause", parsed_list)

        sev, conf = llm_layer.compute_severity_and_confidence("not-a-float", {"kind": "cpu", "metric_value": "bad"})
        self.assertEqual(sev, "Low")
        self.assertEqual(conf, 60.0)

        with tempfile.TemporaryDirectory() as tmpdir:
            temp_alerts = os.path.join(tmpdir, "alerts_malformed.db")
            conn = llm_layer.create_connection(temp_alerts)
            try:
                llm_layer.init_alerts_db(conn)
                llm_layer.init_diagnoses_table(conn)
                llm_layer.process_alert(conn, 1, '"not-a-dict"', "[1, 2, 3]")
                llm_layer.process_alert(conn, 2, "{}", '{"raw": [], "scaled": {}, "anomaly_score": "bad"}')
                cnt = conn.execute("SELECT COUNT(*) FROM diagnoses").fetchone()[0]
                self.assertEqual(cnt, 0)
            finally:
                conn.close()

        # Expired cooldown cache entries get pruned cleanly
        llm_layer._recent_calls.clear()
        try:
            with patch.object(llm_layer.time, "time", return_value=100.0):
                llm_layer._store_explanation("old_fp", {"cause": "old", "suggested_action": "none"})
            with patch.object(llm_layer.time, "time", return_value=100.0 + llm_layer.COOLDOWN_SECONDS + 5.0):
                self.assertIsNone(llm_layer._get_cached_explanation("old_fp"))
            self.assertNotIn("old_fp", llm_layer._recent_calls)
        finally:
            llm_layer._recent_calls.clear()


if __name__ == "__main__":
    unittest.main()
