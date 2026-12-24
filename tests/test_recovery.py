"""Regression tests for schedule recovery. All mail and HTTP calls are fakes."""
import contextlib
import io
import json
import os
from pathlib import Path
import smtplib
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

import settings
from job_alerts.delivery import configuration
from job_alerts.http import HttpClient
from job_alerts.runner import main, pending_digest, provider_counts
from job_alerts.sources import Collector
from job_alerts.storage import State

NOW = 1800000000
TECH = ['tech1@example.com', 'tech2@example.com']
FINANCE = ['fin1@example.com', 'fin2@example.com']


def listing(n, posted=NOW):
    return dict(url=f'https://example.com/jobs/{n}', title='Analyst',
                company='Example', locations=['New York, NY'], posted=posted,
                score=75, description_complete=True, source='fixture')


class MailTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.fixture = self.home / 'jobs.json'
        self.fixture.write_text('[]')
        self.state = State(self.home)
        for profile in ('tech', 'finance'):
            self.state.enqueue(profile, [listing(1)], NOW)
        self.state.save()
        env = patch.dict(os.environ, {
            'GMAIL_ADDRESS': 'sender@example.com',
            'GMAIL_APP_PASSWORD': 'test app pass word',
            'TECH_EMAIL_RECIPIENTS': ','.join(TECH),
            'FINANCE_EMAIL_RECIPIENTS': ','.join(FINANCE),
            'JOB_ALERT_HOME': str(self.home),
            'GITHUB_EVENT_NAME': 'schedule',
        }, clear=True)
        env.start()
        self.addCleanup(env.stop)
        smtp = patch('job_alerts.delivery.smtplib.SMTP_SSL', autospec=True)
        self.factory = smtp.start()
        self.addCleanup(smtp.stop)
        self.server = self.factory.return_value
        self.server.ehlo.return_value = (250, b'OK')
        self.server.esmtp_features = {'auth': 'PLAIN LOGIN'}
        self.server.auth.return_value = (235, b'OK')
        self.server.send_message.return_value = {}

    def invoke(self, *flags, when=NOW):
        args = ['runner', '--output', str(self.home / 'output'), *flags]
        if '--check-mail' not in flags:
            args.extend(['--input', str(self.fixture)])
        log = io.StringIO()
        with patch('sys.argv', args), patch('job_alerts.runner.time.time', return_value=when), \
                contextlib.redirect_stdout(log):
            status = main()
        self.log = log.getvalue()
        for sensitive in [*TECH, *FINANCE, 'sender@example.com', 'testapppassword', 'sensitive reply']:
            self.assertNotIn(sensitive, self.log)
        if '--check-mail' not in flags:
            self.health = json.loads((self.home / 'output/health.json').read_text())['summary']
        return status

    def test_normalized_password_and_sender_validation(self):
        self.assertEqual(configuration('tech')[2], 'testapppassword')
        os.environ['GMAIL_ADDRESS'] = ','.join(TECH)
        with self.assertRaises(ValueError):
            configuration('tech')

    def test_check_only_uses_one_login_and_never_writes(self):
        before = self.state.path.read_bytes()
        self.assertEqual(self.invoke('--check-mail'), 0)
        self.server.auth.assert_called_once()
        self.server.login.assert_not_called()
        self.server.send_message.assert_not_called()
        self.assertEqual(self.state.path.read_bytes(), before)
        self.assertIn('"next_batch_sizes": [1, 1]', self.log)
        self.assertIn('Gmail authenticated', self.log)

    def test_check_rejection_is_sanitized(self):
        self.server.auth.side_effect = smtplib.SMTPAuthenticationError(535, b'sensitive reply')
        self.assertEqual(self.invoke('--check-mail'), 1)
        self.assertIn('authentication', self.log)
        self.assertIn('535', self.log)
        self.server.send_message.assert_not_called()
        self.server.close.assert_called_once()

    def test_paused_schedule_keeps_state_without_smtp(self):
        self.fixture.write_text(json.dumps([dict(listing(3),title='Junior Software Engineer',
            description='Bachelor degree in computer science. No experience required. Python and SQL.')]))
        before = self.state.path.read_bytes()
        self.assertEqual(self.invoke('--queue-only'), 0)
        self.assertEqual(self.health['mode'], 'queue')
        self.assertNotEqual(self.state.path.read_bytes(), before)
        p = State(self.home).profile('tech')
        self.assertEqual(len(p['pending']), 2)
        self.assertEqual((p['last_digest'], p['sent']), (0, {}))
        self.factory.assert_not_called()

    def test_auth_rejection_blocks_both_and_backs_off(self):
        self.server.auth.side_effect = smtplib.SMTPAuthenticationError(535, b'sensitive reply')
        self.assertEqual(self.invoke('--send'), 1)
        self.server.auth.assert_called_once()
        self.server.send_message.assert_not_called()
        self.assertIn('GMAIL_APP_PASSWORD', self.log)
        restored = State(self.home)
        retry = restored.data['mail_retry_after']
        for profile in ('tech', 'finance'):
            p = restored.profile(profile)
            self.assertEqual((p['last_digest'], p['sent'], len(p['pending'])), (0, {}, 1))
        self.assertEqual(self.invoke('--send', when=retry-1), 1)
        self.assertIn('paused', self.log)
        self.factory.assert_called_once()
        self.server.auth.side_effect = None
        self.assertEqual(self.invoke('--send', when=retry), 0)
        self.assertEqual(self.server.send_message.call_count, 4)
        self.assertNotIn('mail_retry_after', State(self.home).data)

    def test_new_manual_run_can_recover_after_a_secret_change(self):
        self.server.auth.side_effect = smtplib.SMTPAuthenticationError(534, b'sensitive reply')
        self.assertEqual(self.invoke('--send'), 1)
        self.server.auth.side_effect = None
        os.environ['GITHUB_EVENT_NAME'] = 'workflow_dispatch'
        self.assertEqual(self.invoke('--send', when=NOW+60), 0)
        self.assertEqual(self.server.send_message.call_count, 4)

    def test_first_refusal_keeps_other_recipients_and_cadence(self):
        self.state.enqueue('tech', [listing(2)], NOW)
        self.state.save()
        self.server.send_message.side_effect = [
            smtplib.SMTPRecipientsRefused({TECH[0]: (550, b'sensitive reply')}), {}, {}, {}
        ]
        with patch.object(settings, 'MAX_EMAIL_JOBS', 1):
            self.assertEqual(self.invoke('--send'), 1)
            self.assertEqual(self.server.send_message.call_count, 4)
            self.server.auth.assert_called_once()
            stats = self.health['profiles']['tech']
            self.assertEqual((stats['messages_accepted'], stats['recipients_refused'], stats['delivered']), (1, 1, 1))
            self.assertEqual(self.health['profiles']['finance']['messages_accepted'], 2)
            restored = State(self.home)
            self.assertEqual([len(restored.pending('tech', r)) for r in TECH], [2, 1])
            self.server.send_message.reset_mock(side_effect=True)
            self.assertEqual(self.invoke('--send', when=NOW+60), 0)
            self.server.send_message.assert_called_once()
            self.assertEqual(self.server.send_message.call_args.kwargs['to_addrs'], [TECH[0]])
            self.assertEqual(self.invoke('--send', when=NOW+120), 0)
            self.server.send_message.assert_called_once()
            self.assertEqual(self.invoke('--send', when=NOW+6*3600+60), 0)
            self.assertEqual(self.server.send_message.call_count, 3)

    def test_disconnect_preserves_first_checkpoint_and_counts(self):
        self.server.send_message.side_effect = [{}, smtplib.SMTPServerDisconnected('sensitive reply')]
        self.assertEqual(self.invoke('--send'), 1)
        self.assertIn('submission', self.log)
        self.assertEqual(self.health['profiles']['tech']['messages_accepted'], 1)
        self.assertEqual(self.server.send_message.call_count, 2)
        restored = State(self.home)
        self.assertEqual([len(restored.pending('tech', r)) for r in TECH], [0, 1])
        self.assertEqual(len(restored.pending('finance', FINANCE[0])), 1)

    def test_no_repeat_after_acceptance_even_if_close_fails(self):
        self.server.close.side_effect = smtplib.SMTPServerDisconnected('sensitive reply')
        self.assertEqual(self.invoke('--send'), 0)
        self.assertEqual(self.server.send_message.call_count, 4)
        self.assertEqual(self.invoke('--send', when=NOW+24*3600), 0)
        self.assertEqual(self.server.send_message.call_count, 4)
        self.assertEqual(State(self.home).profile('tech')['last_digest'], NOW)
        self.factory.assert_called_once()

    def test_dated_catch_up_excludes_undated_and_out_of_window_jobs(self):
        cutoff = NOW-settings.HOURS_LOOKBACK*3600
        self.state.enqueue('tech', [listing(2, cutoff), listing(3, cutoff-1),
                                    listing(4, None), listing(5, NOW+1)], NOW)
        self.state.save()
        os.environ['JOB_ALERTS_DATED_ONLY'] = 'true'
        self.assertEqual(self.invoke('--send'), 0)
        self.assertTrue(self.health['dated_only'])
        self.assertEqual(self.health['profiles']['tech']['eligible_by_recipient'], [2, 2])
        sent = State(self.home).profile('tech')['sent']
        self.assertEqual(set(sent), {listing(1)['url'], listing(2)['url']})
        self.assertEqual(self.server.send_message.call_count, 4)

    def test_age_boundary_and_unknown_posting_date(self):
        cutoff = NOW-settings.HOURS_LOOKBACK*3600
        self.state.enqueue('tech', [listing(2, cutoff-1), listing(3, cutoff), listing(4, None)], NOW)
        self.state.enqueue('tech', [listing(5, None)], cutoff-1)
        self.state.save()
        _, jobs, stale = pending_digest(self.state, 'tech', TECH[0], NOW)
        self.assertEqual(stale, 2)
        self.assertEqual(len(jobs), 3)
        self.assertEqual(self.invoke('--send'), 0)
        stats = self.health['profiles']['tech']
        self.assertEqual(stats['delivered'], 6)
        self.assertEqual(stats['messages_accepted'], 2)
        self.assertEqual(stats['stale_by_recipient'], [2, 2])
        self.assertEqual(len(State(self.home).profile('tech')['sent']), 3)
        self.assertEqual(self.invoke('--send', when=NOW+24*3600), 0)
        self.assertEqual(self.server.send_message.call_count, 4)


class ProviderTests(unittest.TestCase):
    def test_one_rate_limit_and_one_deferred_board(self):
        with tempfile.TemporaryDirectory() as home:
            def limited(req, timeout):
                raise urllib.error.HTTPError(req.full_url, 429, 'limited', {'Retry-After': '300'}, None)
            client = HttpClient(home, {}, opener=limited, clock=lambda: NOW)
            collector = Collector(client, State(home), NOW)
            for tenant in ('one', 'two'):
                collector.run('workday:'+tenant, lambda: collector.workday((tenant, 'wd1', 'jobs')))
            self.assertEqual(client.requests, 1)
            counts = provider_counts(collector.reports)['workday']
            self.assertEqual((counts['failed'], counts['deferred']), (1, 1))
            self.assertEqual(counts['reasons']['Provider cooldown active'], 1)

    def test_each_platform_rotates_despite_workday_tail(self):
        with tempfile.TemporaryDirectory() as home, patch.object(settings, 'MAX_BOARDS_PER_RUN', 4), \
                patch.object(settings, 'MAX_WORKDAY_REQUESTS_PER_RUN', 2):
            state = State(home)
            state.data['cursors']['boards'] = 2500
            collector = Collector(None, state, NOW)
            boards = {'workday': set(range(100)), 'lever': set(range(8))}
            seen = set()
            for _ in range(4):
                batch = collector.select_boards(boards, {'workday': (), 'lever': ()})
                self.assertEqual(len(batch), 4)
                self.assertEqual(sum(p=='workday' for p,b in batch), 2)
                seen.update(b for p,b in batch if p=='lever')
            self.assertEqual(len(seen), 8)
