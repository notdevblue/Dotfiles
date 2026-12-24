"""Validate untrusted quota payloads and process cleanup without a network/login."""
import importlib.util
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import MagicMock, patch

spec = importlib.util.spec_from_file_location('yuru_usage', Path(__file__).parent / 'templates/monitor/usage.py')
usage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(usage)


class UsageTests(unittest.TestCase):
    def payload(self, percent=11):
        return [{'provider': 'codex', 'rateWindowLabels': {'secondary': 'Weekly'}, 'usage': {
            'primary': None, 'secondary': {'usedPercent': percent, 'windowMinutes': 10080,
                                         'resetsAt': '2026-11-07T01:00:00Z'},
            'updatedAt': '2026-10-31T07:00:00Z', 'accountEmail': 'private@example.test'}}]

    def test_missing_primary_does_not_invent_a_short_term_window(self):
        result = usage.normalize(self.payload(), 'codex')
        self.assertEqual(len(result['windows']), 1)
        self.assertEqual(result['windows'][0]['label'], 'weekly')
        self.assertEqual(result['windows'][0]['remaining'], 89)
        self.assertNotIn('private', str(result))

    def test_zero_and_missing_usage_remain_distinct(self):
        self.assertEqual(usage.normalize(self.payload(0), 'codex')['windows'][0]['remaining'], 100)
        self.assertEqual(usage.normalize(self.payload(None), 'codex')['windows'], [])

    def test_bad_percentages_are_rejected(self):
        for value in [-1, 101, float('nan'), float('inf')]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                usage.normalize(self.payload(value), 'codex')

    def test_other_provider_or_duplicate_accounts_are_not_substituted(self):
        for payload in [self.payload(), self.payload() * 2, {'usage': {}}]:
            with self.assertRaises(ValueError):
                usage.normalize(payload, 'grok' if len(payload) == 1 else 'codex')

    def test_reported_errors_do_not_become_empty_successes(self):
        payload = self.payload()
        payload[0]['error'] = {'message': 'private provider error'}
        with self.assertRaises(ValueError):
            usage.normalize(payload, 'codex')

    def test_unknown_reset_does_not_become_reset_now(self):
        self.assertEqual(usage.reset_text(None, now=100), 'reset unavailable')
        self.assertEqual(usage.reset_text(99, now=100), 'reset due; refresh to confirm')
        self.assertEqual(usage.reset_text(3700, now=100), 'resets in 1h 0m')
        self.assertIsNone(usage.timestamp('2026-11-07T01:00:00'))

    def test_claude_limits_are_ordered_by_duration_not_slot(self):
        data = usage.normalize([{'provider': 'claude', 'usage': {
            'primary': {'usedPercent': 36, 'windowMinutes': 10080},
            'secondary': {'usedPercent': 18, 'windowMinutes': 300},
            'tertiary': {'usedPercent': 99, 'windowMinutes': 10080},
        }}], 'claude')
        self.assertEqual([(w['label'], w['remaining']) for w in data['windows']],
                         [('5시간', 82), ('1주일', 64)])
        self.assertEqual(usage.claude_waybar(data)['text'], 'claude 82% / 64%')

    def test_claude_missing_session_does_not_shift_weekly_or_use_model_quota(self):
        weekly = {'usedPercent': 0, 'windowMinutes': 10080}
        for window, text in (({}, 'claude ? / ?'), ({'primary': weekly}, 'claude 100%'),
                             ({'secondary': weekly}, 'claude ? / 100%')):
            data = usage.normalize([{'provider': 'claude', 'usage': {
                **window, 'tertiary': {'usedPercent': 42, 'windowMinutes': 10080},
            }}], 'claude')
            self.assertEqual(usage.claude_waybar(data)['text'], text)
            self.assertNotIn('58%', usage.claude_waybar(data)['text'])
        data = usage.normalize([{'provider': 'claude', 'rateWindowLabels': {'secondary': 'Sonnet'},
                                'usage': {'secondary': weekly}}], 'claude')
        self.assertEqual(usage.claude_waybar(data)['text'], 'claude ? / ?')

    def test_claude_partial_data_and_expiration_keep_slots_and_reset_only_tooltip(self):
        data = usage.normalize([{'provider': 'claude', 'usage': {
            'primary': {'usedPercent': 18, 'windowMinutes': 300, 'resetsAt': '2026-12-04T08:00:00Z'},
            'secondary': {'usedPercent': True, 'windowMinutes': 10080},
        }}], 'claude')
        before = usage.claude_waybar(data, now=0)
        self.assertEqual(before['text'], 'claude 82% / ?')
        self.assertEqual(before['class'], 'available')
        session, weekly = before['tooltip'].splitlines()
        self.assertRegex(session, r'^5시간 한도 · \d\d/\d\d \d\d:\d\d 초기화$')
        self.assertEqual(weekly, '1주일 한도 · 초기화 시각 확인 불가')
        after = usage.claude_waybar(data, now=usage.timestamp('2026-12-04T08:00:00Z'))
        self.assertEqual((after['text'], after['class']), ('claude ? / ?', 'unavailable'))

    def test_claude_without_five_hour_limit_shows_only_weekly(self):
        # Shape reported by CodexBar oauth source: weekly is in primary, no session.
        oauth = usage.normalize([{'provider': 'claude', 'source': 'oauth', 'rateWindowLabels':
                                  {'primary': 'Session', 'secondary': 'Weekly'}, 'usage': {
            'loginMethod': 'Claude Max 20x',
            'primary': {'usedPercent': 69, 'windowMinutes': 10080, 'resetsAt': '2026-12-29T04:00:00Z'},
            'secondary': {'usedPercent': 69, 'windowMinutes': 10080, 'resetsAt': '2026-12-29T04:00:00Z'},
            'accountEmail': 'private@example.test',
        }}], 'claude')
        self.assertEqual([w['label'] for w in oauth['windows']], ['1주일'])
        result = usage.claude_waybar(oauth, now=0)
        self.assertEqual((result['text'], result['class']), ('claude 31%', 'available'))
        self.assertEqual(len(result['tooltip'].splitlines()), 1)
        self.assertNotIn('private', str(result))

        # Shape reported by CodexBar claude source: Ultra, fake session copied from weekly.
        cli = usage.normalize([{'provider': 'claude', 'source': 'claude', 'usage': {
            'loginMethod': 'Ultra',
            'primary': {'usedPercent': 69, 'windowMinutes': 300},
            'secondary': {'usedPercent': 69, 'windowMinutes': 10080,
                          'resetDescription': 'Resets Dec 29, 4am (Asia/Seoul) · day 3 of 7'},
        }}], 'claude')
        self.assertEqual(usage.claude_waybar(cli)['text'], 'claude 31%')
        self.assertEqual(len(usage.claude_waybar(cli)['tooltip'].splitlines()), 1)

    def test_claude_session_with_reset_information_is_kept(self):
        reset = {'usedPercent': 18, 'windowMinutes': 300, 'resetsAt': '2026-12-04T08:00:00Z'}
        weekly = {'usedPercent': 36, 'windowMinutes': 10080}
        ultra_with_reset = usage.normalize([{'provider': 'claude', 'usage': {
            'loginMethod': 'Ultra', 'primary': reset, 'secondary': weekly}}], 'claude')
        self.assertEqual(usage.claude_waybar(ultra_with_reset, now=0)['text'], 'claude 82% / 64%')
        ultra_with_description = usage.normalize([{'provider': 'claude', 'usage': {
            'loginMethod': 'Ultra', 'primary': {'usedPercent': 18, 'windowMinutes': 300,
                                                'resetDescription': 'Resets 8am'},
            'secondary': weekly}}], 'claude')
        self.assertEqual(usage.claude_waybar(ultra_with_description, now=0)['text'], 'claude 82% / 64%')
        not_ultra = usage.normalize([{'provider': 'claude', 'usage': {
            'loginMethod': 'Claude Max 20x', 'primary': {'usedPercent': 18, 'windowMinutes': 300},
            'secondary': weekly}}], 'claude')
        self.assertEqual(usage.claude_waybar(not_ultra, now=0)['text'], 'claude 82% / 64%')

    def test_claude_bad_session_value_stays_unknown(self):
        weekly = {'usedPercent': 36, 'windowMinutes': 10080}
        for login in ('Ultra', 'Claude Max 20x'):
            data = usage.normalize([{'provider': 'claude', 'usage': {
                'loginMethod': login, 'primary': {'usedPercent': 101, 'windowMinutes': 300},
                'secondary': weekly}}], 'claude')
            self.assertEqual(usage.claude_waybar(data, now=0)['text'], 'claude ? / 64%')

    def test_claude_session_is_kept_when_weekly_is_invalid(self):
        data = usage.normalize([{'provider': 'claude', 'usage': {
            'loginMethod': 'Ultra', 'primary': {'usedPercent': 18, 'windowMinutes': 300},
            'secondary': {'usedPercent': 101, 'windowMinutes': 10080}}}], 'claude')
        self.assertEqual(usage.claude_waybar(data, now=0)['text'], 'claude 82% / ?')

    def test_claude_weekly_expiry_is_unavailable_not_unlimited(self):
        data = usage.normalize([{'provider': 'claude', 'usage': {
            'loginMethod': 'Ultra',
            'primary': {'usedPercent': 36, 'windowMinutes': 10080, 'resetsAt': '2026-12-29T04:00:00Z'},
        }}], 'claude')
        self.assertEqual(usage.claude_waybar(data, now=0)['text'], 'claude 64%')
        expired = usage.claude_waybar(data, now=usage.timestamp('2026-12-29T04:00:00Z'))
        self.assertEqual((expired['text'], expired['class']), ('claude ?', 'unavailable'))

    def test_waybar_mode_uses_claude_and_survives_a_fetch_failure(self):
        with patch.object(usage.sys, 'argv', ['usage.py', '--waybar-claude']), \
             patch.object(usage, 'Fetcher') as fetcher, \
             patch('builtins.print') as output:
            fetcher.return_value.fetch.side_effect = RuntimeError('private diagnostic')
            usage.main()
            fetcher.return_value.fetch.assert_called_once_with('claude')
            fetcher.return_value.close.assert_called_once()
            rendered = json.loads(output.call_args.args[0])
            self.assertEqual(rendered['text'], 'claude ? / ?')
            self.assertNotIn('private diagnostic', str(rendered))

    def claude_payload(self, source='oauth'):
        return [{'provider': 'claude', 'source': source,
                 'rateWindowLabels': {'primary': 'Session', 'secondary': 'Weekly'},
                 'usage': {'primary': {'usedPercent': 18, 'windowMinutes': 300},
                           'secondary': {'usedPercent': 36, 'windowMinutes': 10080}}}]

    def claude_expiry(self, message='Claude OAuth token expired. Run `claude login`, then retry.'):
        return [{'provider': 'claude', 'source': 'oauth',
                 'error': {'kind': 'provider', 'code': 3, 'message': message}}]

    def probe(self, code, payload):
        process = MagicMock(returncode=code, pid=12345)
        process.communicate.return_value = (json.dumps(payload), None)
        return process

    def probe_sources(self, popen):
        return [call.args[0][5] for call in popen.call_args_list]

    def test_healthy_claude_uses_only_oauth(self):
        with patch.object(usage.shutil, 'which', return_value='/fake/codexbar'), \
             patch.object(usage.subprocess, 'Popen', return_value=self.probe(0, self.claude_payload())) as popen, \
             patch.object(usage.os, 'killpg'):
            result = usage.Fetcher().fetch('claude')
            self.assertEqual(self.probe_sources(popen), ['oauth'])
            self.assertEqual(usage.claude_waybar(result)['text'], 'claude 82% / 64%')

    def test_expired_oauth_uses_cli_once_within_the_original_deadline(self):
        oauth = self.probe(3, self.claude_expiry())
        cli = self.probe(0, self.claude_payload('claude'))
        with patch.object(usage.shutil, 'which', return_value='/fake/codexbar'), \
             patch.object(usage.subprocess, 'Popen', side_effect=[oauth, cli]) as popen, \
             patch.object(usage.os, 'killpg'), \
             patch.object(usage.time, 'monotonic', side_effect=[100, 100, 101, 107, 108]):
            fetcher = usage.Fetcher()
            result = fetcher.fetch('claude')
            self.assertEqual(self.probe_sources(popen), ['oauth', 'cli'])
            self.assertEqual(oauth.communicate.call_args_list[0].kwargs['timeout'], 39)
            self.assertEqual(cli.communicate.call_args_list[0].kwargs['timeout'], 32)
            self.assertEqual(usage.claude_waybar(result)['text'], 'claude 82% / 64%')
            self.assertTrue(all(call.kwargs['env']['CODEXBAR_ALLOW_BROWSER_COOKIE_IMPORT'] == '0'
                                for call in popen.call_args_list))
            self.assertFalse(fetcher.processes)

    def test_other_oauth_errors_do_not_launch_claude(self):
        for payload in (self.claude_expiry('Claude API returned HTTP 429'),
                        self.claude_expiry('Claude OAuth credentials not found.'),
                        [dict(self.claude_expiry()[0], source='web')],
                        'unstructured output'):
            with self.subTest(payload=payload), \
                 patch.object(usage.shutil, 'which', return_value='/fake/codexbar'), \
                 patch.object(usage.subprocess, 'Popen', return_value=self.probe(3, payload)) as popen, \
                 patch.object(usage.os, 'killpg'), self.assertRaisesRegex(RuntimeError, 'refresh failed'):
                usage.Fetcher().fetch('claude')
            self.assertEqual(self.probe_sources(popen), ['oauth'])

    def test_failed_cli_fallback_is_not_retried(self):
        failure = self.probe(3, self.claude_expiry())
        with patch.object(usage.shutil, 'which', return_value='/fake/codexbar'), \
             patch.object(usage.subprocess, 'Popen', return_value=failure) as popen, \
             patch.object(usage.os, 'killpg'), self.assertRaisesRegex(RuntimeError, 'refresh failed'):
            usage.Fetcher().fetch('claude')
        self.assertEqual(self.probe_sources(popen), ['oauth', 'cli'])

    def test_timeout_kills_owned_process_group_and_reaps_child(self):
        process = MagicMock(pid=12345)
        process.communicate.side_effect = [subprocess.TimeoutExpired('codexbar', 40), ('', '')]
        with patch.object(usage.shutil, 'which', return_value='/fake/codexbar'), \
             patch.object(usage.subprocess, 'Popen', return_value=process), \
             patch.object(usage.os, 'killpg') as kill:
            fetcher = usage.Fetcher()
            with self.assertRaisesRegex(RuntimeError, 'timed out'):
                fetcher.fetch('codex')
            kill.assert_called_once()
            self.assertEqual(process.communicate.call_count, 2)
            self.assertFalse(fetcher.processes)


if __name__ == '__main__':
    unittest.main()
