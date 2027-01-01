"""Unit tests for BlackBox Markdown incident report export."""

from datetime import datetime
import unittest

from blackbox.report import format_incident_markdown, report_filename


class TestBlackBoxReport(unittest.TestCase):

    def test_full_incident_contains_expected_sections(self):
        incident = {
            "type": "cpu_spike",
            "severity": "high",
            "time": "14:22:10",
            "timestamp": 1766586130.0,
            "duration_sec": 85.0,
            "peak": 96.4,
            "detail": "CPU high for 1m 25s: peak 96% (normal 14%)",
            "peak_metrics": {"CPU": "96%", "Memory": "72%"},
            "top_processes": [
                {"name": "python3", "pid": 4242, "cpu_pct": 88.2, "memory_pct": 12.5},
                {"name": "chrome", "pid": 1337, "cpu_pct": 21.0},
            ],
        }
        md = format_incident_markdown(
            incident,
            ai_summary="CPU saturated by a runaway build script.",
        )
        self.assertIn("# CogniOS BlackBox Incident Report", md)
        self.assertIn("## Summary", md)
        self.assertIn("`cpu_spike`", md)
        self.assertIn("HIGH", md)
        self.assertIn("1m 25s", md)
        self.assertIn("## Peak Metrics", md)
        self.assertIn("**CPU:** 96%", md)
        self.assertIn("**Memory:** 72%", md)
        self.assertIn("## Top Processes", md)
        self.assertIn("**python3** (PID 4242)", md)
        self.assertIn("CPU 88.2%", md)
        self.assertIn("## AI Summary", md)
        self.assertIn("CPU saturated by a runaway build script.", md)

    def test_omits_optional_sections_when_unavailable(self):
        incident = {
            "type": "memory_growth",
            "severity": "medium",
            "time": "09:10:00",
            "duration_sec": 42.0,
            "peak": 81.0,
            "detail": "Memory high for 42s: peak 81% (normal 45%)",
        }
        md = format_incident_markdown(incident, ai_summary=None, top_processes=None)
        self.assertIn("## Summary", md)
        self.assertIn("42s", md)
        self.assertIn("## Peak Metrics", md)
        self.assertIn("**Memory:** 81%", md)
        self.assertNotIn("## Top Processes", md)
        self.assertNotIn("## AI Summary", md)

    def test_blank_ai_summary_and_empty_processes_are_omitted(self):
        incident = {
            "type": "io_storm",
            "severity": "high",
            "time": "11:05:30",
            "duration_sec": 15.0,
            "peak": 120.0,
            "top_processes": [],
        }
        md = format_incident_markdown(incident, ai_summary="   \n  ")
        self.assertIn("**Disk read:** 120 MB/s", md)
        self.assertNotIn("## Top Processes", md)
        self.assertNotIn("## AI Summary", md)

    def test_report_filename_is_safe_and_markdown(self):
        name = report_filename({"type": "cpu/spike!", "time": "14:22:10"})
        self.assertEqual(name, "cognios-blackbox-cpu_spike-142210.md")

    def test_report_filename_includes_date_from_timestamp(self):
        ts = 1766586130.0
        expected_stamp = datetime.fromtimestamp(ts).strftime("%Y-%m-%d-%H%M%S")
        name = report_filename({"type": "cpu_spike", "time": "14:22:10", "timestamp": ts})
        self.assertEqual(name, f"cognios-blackbox-cpu_spike-{expected_stamp}.md")


if __name__ == "__main__":
    unittest.main()
