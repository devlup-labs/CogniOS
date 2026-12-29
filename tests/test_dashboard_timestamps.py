"""Unit tests for how the dashboard formats stored timestamps."""

import os
import time
import unittest

try:
    from dashboard import data_provider
except ImportError as exc:  # dashboard dependencies not installed
    data_provider = None
    _IMPORT_ERROR = exc


@unittest.skipIf(data_provider is None, "dashboard.data_provider could not be imported")
class TestParseTimestamp(unittest.TestCase):

    def setUp(self):
        self._old_tz = os.environ.get("TZ")
        os.environ["TZ"] = "Asia/Kolkata"  # UTC+5:30, no daylight saving
        time.tzset()

    def tearDown(self):
        if self._old_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = self._old_tz
        time.tzset()

    def test_sqlite_current_timestamp_is_converted_from_utc(self):
        # diagnoses.created_at uses SQLite's CURRENT_TIMESTAMP, which is UTC.
        self.assertEqual(data_provider._parse_timestamp("2026-12-29 15:41:13"), "21:11:13")

    def test_iso_timestamp_with_offset_is_converted(self):
        self.assertEqual(data_provider._parse_timestamp("2026-12-29T15:41:13+00:00"), "21:11:13")

    def test_epoch_seconds_are_local_time(self):
        epoch = 1798558873.0  # 2026-12-29 15:41:13 UTC
        self.assertEqual(data_provider._parse_timestamp(epoch), "21:11:13")


if __name__ == "__main__":
    unittest.main()
