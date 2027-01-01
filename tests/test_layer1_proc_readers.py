"""Unit tests for /proc readers in collectors/layer1_system.py."""

import unittest
from pathlib import Path
from unittest.mock import patch

from collectors import layer1_system

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "proc"
REAL_OPEN = open


def _open_fixture(filename):
    """Return a side_effect for builtins.open that opens a fixture file."""
    fixture_path = FIXTURES_DIR / filename
    return lambda *args, **kwargs: REAL_OPEN(fixture_path, encoding="utf-8")


class TestProcReaders(unittest.TestCase):

    def setUp(self):
        layer1_system._warned.clear()

    def test_read_psi_memory_parses_some_and_full(self):
        with patch("builtins.open", side_effect=_open_fixture("psi_memory")):
            result = layer1_system._read_psi("memory")
        self.assertEqual(result, {"some": 1.25, "full": 0.50})

    def test_read_psi_cpu_parses_some_with_none_full(self):
        with patch("builtins.open", side_effect=_open_fixture("psi_cpu")):
            result = layer1_system._read_psi("cpu")
        self.assertEqual(result, {"some": 2.34, "full": None})

    def test_read_psi_missing_file_returns_none_dict(self):
        with patch("builtins.open", side_effect=FileNotFoundError):
            result = layer1_system._read_psi("memory")
        self.assertEqual(result, {"some": None, "full": None})

    def test_read_vmstat_sums_allocstall_zones_and_reads_pgmajfault(self):
        with patch("builtins.open", side_effect=_open_fixture("vmstat")):
            allocstall, pgmajfault = layer1_system._read_vmstat()
        self.assertEqual(allocstall, 10)
        self.assertEqual(pgmajfault, 42)

    def test_read_vmstat_missing_file_returns_none_tuple(self):
        with patch("builtins.open", side_effect=FileNotFoundError):
            result = layer1_system._read_vmstat()
        self.assertEqual(result, (None, None))

    def test_read_tcp_retrans_parses_retrans_segs(self):
        with patch("builtins.open", side_effect=_open_fixture("net_snmp")):
            result = layer1_system._read_tcp_retrans()
        self.assertEqual(result, 17)

    def test_read_tcp_retrans_missing_file_returns_none(self):
        with patch("builtins.open", side_effect=FileNotFoundError):
            result = layer1_system._read_tcp_retrans()
        self.assertIsNone(result)

    def test_read_system_open_fds_parses_allocated_count(self):
        with patch("builtins.open", side_effect=_open_fixture("file_nr")):
            result = layer1_system._read_system_open_fds()
        self.assertEqual(result, 4256)

    def test_read_system_open_fds_missing_file_returns_none(self):
        with patch("builtins.open", side_effect=FileNotFoundError):
            result = layer1_system._read_system_open_fds()
        self.assertIsNone(result)


if __name__ == "__main__":
    unittest.main()