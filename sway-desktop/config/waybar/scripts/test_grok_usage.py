"""Exercise the Grok plan-limit parser without real credentials or network."""
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location('grok_usage', Path(__file__).with_name('grok-usage.py'))
grok = importlib.util.module_from_spec(spec)
spec.loader.exec_module(grok)


def plan(used=25, period='weekly', status='ok', reset='2099-01-01T00:00:00Z',
         partial=None):
    return {
        'status': status,
        'plan': 'Ultra',
        'period': period,
        'usedPercent': used,
        'resetsAt': reset,
        'partialFailure': partial,
    }


class ParseUsageTests(unittest.TestCase):
    def test_weekly_used_percent_becomes_remaining(self):
        result = grok.parse_usage(plan())
        self.assertEqual(result['remaining'], 75)
        self.assertEqual(result['resets_at'], grok.timestamp('2099-01-01T00:00:00Z'))

    def test_zero_used_is_full_remaining(self):
        self.assertEqual(grok.parse_usage(plan(0))['remaining'], 100)

    def test_fractional_used_is_kept(self):
        remaining = grok.parse_usage(plan(0.08484520263561693))['remaining']
        self.assertAlmostEqual(remaining, 99.91515479736438)
        self.assertEqual(grok.percent_text(remaining), '99.9')

    def test_whole_percent_drops_the_decimal(self):
        self.assertEqual(grok.percent_text(75), '75')
        self.assertEqual(grok.percent_text(100), '100')

    def test_invalid_payloads_are_rejected(self):
        cases = [
            plan(status='error'),
            plan(period='monthly'),
            plan(partial={'reason': 'stale'}),
            plan(None),
            plan(True),
            plan(-1),
            plan(101),
            plan(float('nan')),
            plan(reset='2000-01-01T00:00:00Z'),
            {'status': 'ok'},
            [],
        ]
        for payload in cases:
            with self.subTest(payload=payload), self.assertRaises(grok.Unavailable):
                grok.parse_usage(payload)


class QueryUsageTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.cli = self.home / 'grok'
        self.pidfile = self.home / 'pid'
        override = patch.object(grok, 'grok_executable', return_value=str(self.cli))
        override.start()
        self.addCleanup(override.stop)

    def install(self, body):
        self.cli.write_text('#!/usr/bin/env python3\n' + body)
        self.cli.chmod(0o700)

    def assert_reaped(self):
        pid = int(self.pidfile.read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_json_stdout_is_parsed(self):
        self.install('''
import json, sys
assert sys.argv[1:] == ['usage', '--json']
print(json.dumps({
    "status": "ok", "period": "weekly", "usedPercent": 25,
    "resetsAt": "2099-01-01T00:00:00Z", "partialFailure": None,
}))
''')
        self.assertEqual(grok.query_usage()['remaining'], 75)

    def test_nonzero_exit_is_unavailable(self):
        self.install('import sys\nsys.exit(1)\n')
        with self.assertRaises(grok.Unavailable):
            grok.query_usage()

    def test_non_json_stdout_is_unavailable(self):
        self.install('print("not json")\n')
        with self.assertRaises(grok.Unavailable):
            grok.query_usage()

    def test_timeout_kills_and_reaps_the_process_group(self):
        self.install(f'''
import os, time
from pathlib import Path
Path({str(self.pidfile)!r}).write_text(str(os.getpid()))
time.sleep(60)
''')
        start = time.monotonic()
        with patch.object(grok, 'QUERY_TIMEOUT', 0.2), self.assertRaises(grok.Unavailable):
            grok.query_usage()
        self.assertLess(time.monotonic() - start, 2)
        self.assert_reaped()

    def test_missing_cli_is_unavailable(self):
        missing = patch.object(grok, 'grok_executable',
                               side_effect=grok.Unavailable('Grok CLI를 찾을 수 없습니다.'))
        with missing, self.assertRaises(grok.Unavailable):
            grok.query_usage()


class CacheTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.cache = self.home / 'grok-usage.json'
        self.auth = self.home / 'auth.json'
        self.auth.write_text('{}')
        for name, value in [('CACHE', self.cache), ('AUTH', self.auth)]:
            override = patch.object(grok, name, value)
            override.start()
            self.addCleanup(override.stop)

    def test_fresh_cache_skips_the_cli(self):
        grok.save_cache(self.cache, {
            'version': grok.CACHE_VERSION,
            'remaining': 75,
            'resets_at': grok.timestamp('2099-01-01T00:00:00Z'),
            'checked_at': time.time(),
            'auth_revision': grok.auth_revision(),
        })
        with patch.object(grok, 'fetch_quota', side_effect=AssertionError('cli')):
            result = grok.status()
        self.assertEqual(result['text'], 'grok 75%')
        self.assertEqual(result['tooltip'], '초기화: 01/01 09:00')

    def test_previous_billing_cache_is_not_reused(self):
        grok.save_cache(self.cache, {
            'error': 'old billing failure',
            'checked_at': time.time(),
            'auth_revision': grok.auth_revision(),
        })
        with patch.object(grok, 'fetch_quota', return_value={
                'remaining': 75, 'resets_at': grok.timestamp('2099-01-01T00:00:00Z')}):
            result = grok.status()
        self.assertEqual(result['text'], 'grok 75%')

    def test_error_cache_stays_until_it_expires(self):
        grok.save_cache(self.cache, {
            'version': grok.CACHE_VERSION,
            'error': 'Grok 사용량 조회 실패. grok login을 확인하세요.',
            'checked_at': time.time(),
            'auth_revision': grok.auth_revision(),
        })
        with patch.object(grok, 'fetch_quota', side_effect=AssertionError('cli')):
            result = grok.status()
        self.assertEqual(result['text'], 'grok ?')
        self.assertEqual(result['class'], 'unavailable')
        self.assertEqual(result['tooltip'], '초기화 시각 확인 불가')


if __name__ == '__main__':
    unittest.main()
