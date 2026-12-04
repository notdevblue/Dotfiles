"""Exercise the Waybar entry point and the real Usage parser without network or logs."""

import concurrent.futures
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone


SCRIPT = Path(__file__).with_name("codex-usage.py").resolve()
COLLECTOR = SCRIPT.parents[4] / "yuru/templates/monitor/usage.py"


class CodexUsageTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.collector = self.home / ".local/share/yuru-theme/usage.py"
        self.collector.parent.mkdir(parents=True)
        shutil.copyfile(COLLECTOR, self.collector)
        self.cache = self.home / "cache/waybar/codex-usage.json"
        self.payload = self.home / "quota.json"
        self.calls = self.home / "calls.log"
        self.now = time.time()
        self.env = dict(os.environ, HOME=str(self.home), XDG_CACHE_HOME=str(self.home / "cache"),
                        CODEX_HOME=str(self.home / "no-sessions"), PATH=str(self.home),
                        PYTHONDONTWRITEBYTECODE="1")
        command = self.home / "codexbar"
        command.write_text(f"#!{sys.executable}\n" + """
import os
from pathlib import Path
import sys

home = Path.home()
assert sys.argv[1:] == ['usage', '--provider', 'codex', '--source', 'cli',
                        '--no-credits', '--format', 'json']
assert os.environ['CODEXBAR_ALLOW_BROWSER_COOKIE_IMPORT'] == '0'
with (home / 'calls.log').open('a') as stream:
    print('fetch', file=stream)
if (home / 'fail').exists():
    sys.exit(1)
print((home / 'quota.json').read_text())
""")
        command.chmod(0o700)

    def window(self, used, reset=None):
        reset = self.now + 3600 if reset is None else reset
        return {"usedPercent": used, "resetsAt": datetime.fromtimestamp(reset, timezone.utc).isoformat(),
                "accountEmail": "secret@example.test"}

    def write_quota(self, secondary, primary=None, label="Weekly"):
        self.payload.write_text(json.dumps([{
            "provider": "codex", "rateWindowLabels": {"primary": "5h", "secondary": label},
            "usage": {"primary": primary, "secondary": secondary},
        }]))

    def run_waybar(self):
        output = subprocess.check_output([sys.executable, "-B", str(SCRIPT)], env=self.env, timeout=10)
        return json.loads(output)

    def age_cache(self, timestamp):
        cached = json.loads(self.cache.read_text())
        cached["checked_at"] = timestamp
        self.cache.write_text(json.dumps(cached))

    def test_live_account_refresh_without_local_sessions_or_gui(self):
        self.write_quota(self.window(58))
        self.assertEqual(self.run_waybar()["text"], "codex 42%")
        self.write_quota(self.window(59))
        self.assertEqual(self.run_waybar()["text"], "codex 42%")
        self.age_cache(self.now - 51)
        self.assertEqual(self.run_waybar()["text"], "codex 41%")
        self.assertEqual(self.calls.read_text().splitlines(), ["fetch", "fetch"])
        self.assertNotIn("secret", self.cache.read_text())

    def test_concurrent_bars_share_the_request(self):
        self.write_quota(self.window(70))
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.run_waybar()["text"], range(4)))
        self.assertEqual(results, ["codex 30%"] * 4)
        self.assertEqual(self.calls.read_text().splitlines(), ["fetch"])

    def test_reset_since_last_fetch_bypasses_fresh_cache(self):
        self.write_quota(self.window(99))
        self.assertEqual(self.run_waybar()["text"], "codex 1%")
        cached = json.loads(self.cache.read_text())
        cached.update(checked_at=self.now - 10)
        cached["windows"][0]["resetsAt"] = self.now - 1
        self.cache.write_text(json.dumps(cached))
        self.write_quota(self.window(0))
        self.assertEqual(self.run_waybar()["text"], "codex 100%")

    def test_expired_window_is_unknown_without_hiding_current_window(self):
        self.write_quota(self.window(100), primary=self.window(41, self.now - 1), label="<weekly>")
        result = self.run_waybar()
        self.assertEqual(result["text"], "codex ?/0%")
        self.assertIn("5시간 한도 초기화: 시각 확인 불가\n&lt;weekly&gt; 한도 초기화:", result["tooltip"])

    def test_failure_does_not_display_stale_quota_and_next_poll_recovers(self):
        self.write_quota(self.window(58))
        self.assertEqual(self.run_waybar()["text"], "codex 42%")
        self.age_cache(self.now - 51)
        failure = self.home / "fail"
        failure.touch()
        self.assertEqual(self.run_waybar()["text"], "codex ?")
        failure.unlink()
        self.assertEqual(self.run_waybar()["text"], "codex ?")
        self.age_cache(self.now - 51)
        self.assertEqual(self.run_waybar()["text"], "codex 42%")

    def test_missing_installed_collector_and_missing_quota_are_unknown(self):
        self.write_quota(None)
        self.assertEqual(self.run_waybar()["text"], "codex ?")
        self.age_cache(self.now - 51)
        self.collector.unlink()
        self.assertEqual(self.run_waybar()["text"], "codex ?")


if __name__ == "__main__":
    unittest.main()
