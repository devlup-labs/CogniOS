"""Unit tests for the cheaper socket count and the configurable dashboard refresh."""

import io
import unittest
from unittest import mock

from collectors import layer1_system

try:
    import streamlit  # noqa: F401
    from dashboard.views import live_fragment
except ImportError:  # dashboard dependencies not installed
    live_fragment = None

_HEADER = "  sl  local_address rem_address   st ...\n"


def _fake_proc_net(tables):
    """open() replacement serving /proc/net/<name> from a dict of row counts."""
    def fake_open(path, *args, **kwargs):
        name = path.rsplit("/", 1)[-1]
        if path.startswith("/proc/net/") and name in tables:
            return io.StringIO(_HEADER + "row\n" * tables[name])
        raise FileNotFoundError(path)
    return fake_open


class TestCountSockets(unittest.TestCase):

    def test_counts_ipv4_and_ipv6_rows_without_headers(self):
        tables = {"tcp": 3, "tcp6": 2, "udp": 1, "udp6": 0}
        with mock.patch("builtins.open", _fake_proc_net(tables)):
            self.assertEqual(layer1_system._count_sockets("tcp"), 5)
            self.assertEqual(layer1_system._count_sockets("udp"), 1)

    def test_works_without_ipv6(self):
        with mock.patch("builtins.open", _fake_proc_net({"tcp": 4})):
            self.assertEqual(layer1_system._count_sockets("tcp"), 4)

    def test_returns_none_when_tables_are_unreadable(self):
        with mock.patch("builtins.open", _fake_proc_net({})):
            self.assertIsNone(layer1_system._count_sockets("udp"))

    def test_does_not_use_net_connections(self):
        # net_connections scans every process's open files: too slow to run every second.
        with mock.patch.object(layer1_system.psutil, "net_connections",
                               side_effect=AssertionError("net_connections called")):
            self.assertIsNotNone(layer1_system._count_sockets("tcp"))


@unittest.skipIf(live_fragment is None, "streamlit is not installed")
class TestRefreshInterval(unittest.TestCase):

    def test_uses_the_configured_rate(self):
        with mock.patch.object(live_fragment.config, "AUTO_REFRESH", 5, create=True):
            self.assertEqual(live_fragment.refresh_interval(), 5)

    def test_never_below_one_second(self):
        with mock.patch.object(live_fragment.config, "AUTO_REFRESH", 0, create=True):
            self.assertEqual(live_fragment.refresh_interval(), 1)

    def test_bad_value_falls_back_to_default(self):
        with mock.patch.object(live_fragment.config, "AUTO_REFRESH", "fast", create=True):
            self.assertEqual(live_fragment.refresh_interval(), live_fragment.DEFAULT_REFRESH_S)

    def test_fragment_is_built_with_the_current_rate(self):
        calls = []

        def fake_fragment(run_every):
            calls.append(run_every)
            return lambda func: func

        with mock.patch.object(live_fragment.st, "fragment", fake_fragment):
            view = live_fragment.live_fragment(lambda: "drawn")
            with mock.patch.object(live_fragment.config, "AUTO_REFRESH", 2, create=True):
                self.assertEqual(view(), "drawn")
                view()
            with mock.patch.object(live_fragment.config, "AUTO_REFRESH", 5, create=True):
                view()
        self.assertEqual(calls, [2, 5])  # built once per rate, reused otherwise


if __name__ == "__main__":
    unittest.main()
