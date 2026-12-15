"""The dashboard must not load remote resources or send usage statistics."""

import os
import re
import tomllib
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Attributes and CSS constructs that make a browser fetch something remote.
_REMOTE_LOADERS = re.compile(
    r"""(?:src|href)\s*=\s*["']https?://|@import\s+url\(\s*["']?https?://|url\(\s*["']?https?://|page_icon\s*=\s*["']https?://""",
    re.IGNORECASE,
)


class DashboardOfflineTests(unittest.TestCase):
    def test_01_no_remote_resource_loaders_in_dashboard_sources(self):
        offenders = []
        for root, _dirs, files in os.walk(os.path.join(REPO_ROOT, "dashboard")):
            for name in files:
                if not name.endswith(".py"):
                    continue
                path = os.path.join(root, name)
                with open(path, encoding="utf-8") as handle:
                    for lineno, line in enumerate(handle, 1):
                        if _REMOTE_LOADERS.search(line):
                            offenders.append(f"{os.path.relpath(path, REPO_ROOT)}:{lineno}")
        self.assertEqual(offenders, [], "Remote resource loaders found")

    def test_02_launcher_disables_usage_stats_and_binds_localhost(self):
        with open(os.path.join(REPO_ROOT, "main.py"), encoding="utf-8") as handle:
            source = handle.read()
        self.assertIn("--browser.gatherUsageStats=false", source)
        self.assertIn("--server.address=127.0.0.1", source)

    def test_03_streamlit_config_matches(self):
        with open(os.path.join(REPO_ROOT, ".streamlit", "config.toml"), "rb") as handle:
            cfg = tomllib.load(handle)
        self.assertIs(cfg["browser"]["gatherUsageStats"], False)
        self.assertEqual(cfg["server"]["address"], "127.0.0.1")

    def test_04_every_icon_class_used_has_a_local_glyph_rule(self):
        used = set()
        for root, _dirs, files in os.walk(os.path.join(REPO_ROOT, "dashboard")):
            for name in files:
                if name.endswith(".py"):
                    with open(os.path.join(root, name), encoding="utf-8") as handle:
                        used |= set(re.findall(r"fa-solid (fa-[a-z0-9-]+)", handle.read()))
        with open(os.path.join(REPO_ROOT, "dashboard", "app.py"), encoding="utf-8") as handle:
            css = handle.read()
        missing = sorted(c for c in used if f"i.{c}::before" not in css)
        self.assertEqual(missing, [], "Icons used without a local glyph mapping")


if __name__ == "__main__":
    unittest.main()
