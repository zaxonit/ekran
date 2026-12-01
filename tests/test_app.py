"""Integration tests against a disposable database; no external HTTP is used."""

import json
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import requests

import models
from app import create_app


def timestamp(value):
    return datetime.fromisoformat(value).replace(tzinfo=timezone.utc).timestamp()


class AppTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = {
            'TESTING': True,
            'SECRET_KEY': 'test-only-secret',
            'DATABASE': str(Path(self.tmp.name) / 'test.sqlite'),
            'ADMIN_SEEDS': [('parent1', 'password1'), ('parent2', 'password2')],
            'CHILD_SEEDS': [('First', '1234'), ('Second', '5678')],
            'SETTING_DEFAULTS': {
                'timezone': 'UTC', 'reset_time': '00:00', 'rollover': 'false',
                'openchore_url': '', 'openchore_token': '', 'mock_openchore': 'true',
            },
        }
        self.clock = self.enterContext(patch('app.time.time', return_value=timestamp('2026-11-30T12:00:00')))
        self.http = self.enterContext(patch('openchore_client.requests.get', side_effect=AssertionError('Unexpected HTTP request')))
        self.app = create_app(self.config)
        self.child = self.app.test_client()
        self.parent = self.app.test_client()

    def rows(self, sql, args=()):
        with closing(models.connect(self.config['DATABASE'])) as db:
            return [dict(row) for row in db.execute(sql, args).fetchall()]

    def csrf(self, client, page='/'):
        with client.session_transaction() as session:
            token = session.get('csrf')
        if not token:
            client.get(page)
            with client.session_transaction() as session:
                token = session['csrf']
        return token

    def post(self, client, url, data=None):
        return client.post(url, data=data or {}, headers={'X-CSRFToken': self.csrf(client)})

    def login(self):
        response = self.post(self.parent, '/admin/login', {'username': 'parent1', 'password': 'password1'})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.location.endswith('/admin'))
        self.parent.get('/admin')  # Login clears the session, including its CSRF token.

    def unlock(self, child_id=1, pin='1234'):
        response = self.post(self.child, f'/unlock/{child_id}', {'pin': pin})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.location.endswith(f'/child/{child_id}'))

    def status(self, child_id=1, client=None):
        response = (client or self.child).get(f'/api/status/{child_id}')
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def action(self, action, child_id=1):
        if action == 'start':
            response = self.child.post(f'/api/timer/{child_id}/{action}', json={'screen': 'ipad'},
                                       headers={'X-CSRFToken': self.csrf(self.child)})
        else:
            response = self.post(self.child, f'/api/timer/{child_id}/{action}')
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def configure_child(self, weekday=60, weekend=90, user_id='', pin=''):
        return self.post(self.parent, '/admin/child/1', {
            'weekday_minutes': str(weekday), 'weekend_minutes': str(weekend),
            'openchore_user_id': user_id, 'pin': pin,
        })

    def save_settings(self, **overrides):
        data = {'timezone': 'UTC', 'reset_time': '00:00', 'openchore_url': '', 'mock_openchore': 'true'}
        data.update(overrides)
        return self.post(self.parent, '/admin/settings', data)

    def test_startup_seeds_headers_and_existing_database(self):
        response = self.child.get('/')
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'EkranTempo', response.data)
        self.assertNotIn(b'ScreenTime', response.data)
        self.assertIn(b'First', response.data)
        self.assertEqual(response.headers['X-Frame-Options'], 'DENY')
        self.assertEqual(response.headers['X-Content-Type-Options'], 'nosniff')
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertEqual(len(self.rows('SELECT id FROM admins')), 2)
        self.assertEqual(len(self.rows('SELECT id FROM children')), 2)
        self.login()
        self.save_settings(timezone='Europe/London')
        config = dict(self.config, ADMIN_SEEDS=[('', ''), ('', '')], CHILD_SEEDS=[('x', ''), ('y', '')])
        config['SETTING_DEFAULTS'] = dict(self.config['SETTING_DEFAULTS'], timezone='America/New_York')
        restarted = create_app(config)
        self.assertEqual(restarted.test_client().get('/').status_code, 200)
        self.assertEqual(self.rows("SELECT value FROM settings WHERE key='timezone'")[0]['value'], 'Europe/London')
        self.assertEqual([r['name'] for r in self.rows('SELECT name FROM children ORDER BY id')], ['First', 'Second'])

    def test_default_database_path_preserves_legacy_installations(self):
        root = Path(self.tmp.name)
        current = root / 'ekrantempo.db'
        legacy = root / 'screentime.db'
        with patch.dict('os.environ', {}, clear=True):
            self.assertEqual(models.default_database_path(root), str(current))
            legacy.touch()
            self.assertEqual(models.default_database_path(root), str(legacy))
            current.touch()
            self.assertEqual(models.default_database_path(root), str(current))
        with patch.dict('os.environ', {'DATABASE_PATH': '/custom/family.db'}):
            self.assertEqual(models.default_database_path(root), '/custom/family.db')

    def test_startup_rejects_missing_secret_and_invalid_initial_configuration(self):
        cases = [
            {'SECRET_KEY': ''},
            {'ADMIN_SEEDS': [('same', 'a'), ('same', 'b')]},
            {'ADMIN_SEEDS': [('parent1', ''), ('parent2', 'b')]},
            {'CHILD_SEEDS': [('First', '123'), ('Second', '5678')]},
            {'SETTING_DEFAULTS': dict(self.config['SETTING_DEFAULTS'], timezone='No/Such_Zone')},
            {'SETTING_DEFAULTS': dict(self.config['SETTING_DEFAULTS'], reset_time='25:00')},
        ]
        for i, overrides in enumerate(cases):
            with self.subTest(overrides=overrides):
                config = dict(self.config, DATABASE=str(Path(self.tmp.name) / f'invalid-{i}.sqlite'), **overrides)
                with self.assertRaises(RuntimeError):
                    create_app(config)

    def test_pin_login_and_separate_sessions(self):
        self.assertEqual(self.child.get('/api/status/1').status_code, 403)
        self.assertEqual(self.child.get('/admin').status_code, 302)
        response = self.post(self.child, '/unlock/1', {'pin': '0000'})
        self.assertTrue(response.location.endswith('/'))
        self.assertEqual(self.child.get('/api/status/1').status_code, 403)
        self.unlock()
        self.assertEqual(self.status()['child_id'], 1)
        self.assertEqual(self.child.get('/api/status/2').status_code, 403)
        self.assertEqual(self.post(self.child, '/api/timer/2/start').status_code, 403)
        self.assertEqual(self.parent.get('/api/status/1').status_code, 403)
        self.assertEqual(self.post(self.child, '/admin/child/1/reset').status_code, 302)
        self.login()
        self.assertEqual(self.status(2, self.parent)['child_id'], 2)
        self.child.get('/')  # Returning home locks only that browser's child session.
        self.assertEqual(self.child.get('/api/status/1').status_code, 403)
        self.assertEqual(self.parent.get('/admin').status_code, 200)
        self.post(self.parent, '/logout')
        self.assertEqual(self.parent.get('/api/status/1').status_code, 403)

    def test_parent_overview_shows_both_authoritative_balances(self):
        self.login()
        page = self.parent.get('/admin')
        self.assertIn(b'Screen time today', page.data)
        self.assertIn(b'01:00:00', page.data)
        self.assertEqual(page.data.count(b'data-admin-timer data-child-id='), 2)
        self.unlock()
        self.action('start')
        self.clock.return_value += 125
        page = self.parent.get('/admin')
        self.assertIn(b'00:57:55', page.data)
        self.assertIn(b'Active screen: iPad', page.data)
        self.assertEqual(self.status(client=self.parent)['remaining_seconds'], 3475)
        self.post(self.parent, '/admin/child/1/adjust', {'minutes': '5', 'reason': 'bonus'})
        self.assertIn(b'01:02:55', self.parent.get('/admin').data)

    def test_admin_login_failure_and_lockout_expires(self):
        for _ in range(5):
            response = self.post(self.parent, '/admin/login', {'username': 'parent1', 'password': 'wrong'})
        self.assertIn(b'Too many attempts', response.data)
        blocked = self.post(self.parent, '/admin/login', {'username': 'parent1', 'password': 'password1'})
        self.assertIn(b'Too many attempts', blocked.data)
        self.assertEqual(self.parent.get('/admin').status_code, 302)
        self.clock.return_value += 301
        self.login()
        self.assertEqual(self.rows("SELECT * FROM auth_attempts WHERE scope='admin'"), [])

    def test_pin_lockout_is_scoped_per_child(self):
        for _ in range(5):
            self.post(self.child, '/unlock/1', {'pin': '9999'})
        blocked = self.post(self.child, '/unlock/1', {'pin': '1234'})
        self.assertTrue(blocked.location.endswith('/'))
        self.unlock(2, '5678')
        self.clock.return_value += 301
        self.unlock()

    def test_csrf_requires_session_specific_token_and_login_rotates_it(self):
        token = self.csrf(self.child)
        other_token = self.csrf(self.parent)
        self.assertNotEqual(token, other_token)
        for headers in ({}, {'X-CSRFToken': 'wrong'}, {'X-CSRFToken': other_token}):
            self.assertEqual(self.child.post('/unlock/1', data={'pin': '1234'}, headers=headers).status_code, 400)
        self.assertEqual(self.child.post('/unlock/1', data={'pin': '1234', 'csrf_token': token}).status_code, 302)
        self.login()
        self.assertEqual(self.parent.post('/logout', headers={'X-CSRFToken': other_token}).status_code, 400)
        self.assertEqual(self.parent.get('/admin').status_code, 200)

    def test_non_ascii_csrf_token_is_rejected_as_bad_request(self):
        self.csrf(self.child)
        response = self.child.post('/unlock/1', data={'pin': '1234', 'csrf_token': 'é'})
        self.assertEqual(response.status_code, 400)

    def test_timer_start_pause_expiry_and_reset(self):
        self.unlock()
        self.assertEqual(self.status()['remaining_seconds'], 3600)
        self.assertEqual(self.action('start')['state'], 'running')
        self.action('start')  # no-op does not add another event
        self.clock.return_value += 125
        self.assertEqual(self.status()['remaining_seconds'], 3475)
        self.assertEqual(self.action('pause')['state'], 'paused')
        self.action('pause')
        self.clock.return_value += 500
        self.assertEqual(self.status()['remaining_seconds'], 3475)
        self.action('start')
        started = self.clock.return_value
        self.clock.return_value += 4000
        expired = self.status()
        self.assertEqual((expired['state'], expired['remaining_seconds']), ('expired', 0))
        self.assertEqual(self.action('start')['state'], 'expired')
        events = self.rows('SELECT event,created_at FROM usage_logs WHERE child_id=1 ORDER BY id')
        self.assertEqual([row['event'] for row in events], ['timer_started', 'timer_paused', 'timer_started', 'timer_expired'])
        self.assertEqual(events[-1]['created_at'], started + 3475)
        self.login()
        self.post(self.parent, '/admin/child/1/reset')
        reset = self.status()
        self.assertEqual((reset['state'], reset['remaining_seconds']), ('idle', 3600))

    def test_parent_reset_running_records_pause_and_restores_balance(self):
        self.unlock()
        self.action('start')
        self.clock.return_value += 30
        self.login()
        self.post(self.parent, '/admin/child/1/reset')
        self.assertEqual((self.status()['state'], self.status()['remaining_seconds']), ('idle', 3600))
        events = self.rows('SELECT event,detail FROM usage_logs WHERE child_id=1 ORDER BY id')
        self.assertEqual([e['event'] for e in events], ['timer_started', 'timer_paused', 'timer_reset'])
        self.assertEqual(events[1]['detail'], 'parent reset')

    def test_expired_timer_bonus_becomes_paused_and_can_restart(self):
        self.login()
        self.configure_child(weekday=1, user_id='17')
        self.post(self.parent, '/admin/mappings', {'reward_name': '30 Minutes of TV Time', 'minutes': '2'})
        self.unlock()
        self.action('start')
        self.clock.return_value += 61
        self.assertEqual(self.status()['state'], 'expired')
        response = self.post(self.child, '/api/rewards/1/check')
        self.assertEqual(response.get_json()['credited_minutes'], 2)
        self.assertEqual((self.status()['state'], self.status()['remaining_seconds']), ('paused', 120))
        self.assertEqual(self.action('start')['state'], 'running')
        self.clock.return_value += 10
        self.assertEqual(self.status()['remaining_seconds'], 110)

    def test_running_across_midnight_without_rollover(self):
        self.clock.return_value = timestamp('2026-12-04T23:59:30')  # Friday
        self.unlock()
        self.action('start')
        self.clock.return_value += 60
        result = self.status()
        self.assertEqual(result['period'], '2026-12-05')
        self.assertEqual((result['state'], result['total_seconds'], result['remaining_seconds']), ('running', 5400, 5370))
        reset = self.rows("SELECT * FROM usage_logs WHERE event='daily_reset'")[0]
        self.assertEqual(reset['created_at'], timestamp('2026-12-05T00:00:00'))
        self.assertEqual(json.loads(reset['detail'])['rollover_seconds'], 0)

    def test_running_across_midnight_with_rollover(self):
        self.clock.return_value = timestamp('2026-12-04T23:59:30')
        self.login()
        self.save_settings(rollover='true')
        self.unlock()
        self.action('start')
        self.clock.return_value += 60
        result = self.status()
        self.assertEqual(result['period'], '2026-12-05')
        self.assertEqual((result['state'], result['total_seconds'], result['remaining_seconds']), ('running', 8970, 8940))
        reset = self.rows("SELECT * FROM usage_logs WHERE child_id=1 AND event='daily_reset'")[0]
        self.assertEqual(json.loads(reset['detail'])['rollover_seconds'], 3570)

    def test_expiry_before_midnight_does_not_restart_next_period(self):
        self.clock.return_value = timestamp('2026-12-04T23:58:00')
        self.login()
        self.configure_child(weekday=1, weekend=2)
        self.unlock()
        self.action('start')
        self.clock.return_value += 180
        result = self.status()
        self.assertEqual((result['period'], result['state'], result['remaining_seconds']), ('2026-12-05', 'idle', 120))
        events = self.rows('SELECT event,created_at FROM usage_logs WHERE child_id=1 ORDER BY id')
        self.assertEqual([e['event'] for e in events], ['timer_started', 'timer_expired', 'daily_reset'])
        self.assertEqual(events[1]['created_at'], timestamp('2026-12-04T23:59:00'))

    def test_multiple_period_rollover_and_custom_reset_time(self):
        self.clock.return_value = timestamp('2026-12-04T05:30:00')
        self.login()
        self.save_settings(reset_time='06:00', rollover='true')
        self.unlock()
        self.assertEqual(self.status()['period'], '2026-12-03')
        self.clock.return_value = timestamp('2026-12-06T06:00:00')
        result = self.status()
        self.assertEqual(result['period'], '2026-12-06')
        self.assertEqual(result['remaining_seconds'], (60 + 60 + 90 + 90) * 60)
        events = self.rows("SELECT created_at FROM usage_logs WHERE child_id=1 AND event='daily_reset' ORDER BY id")
        self.assertEqual([e['created_at'] for e in events], [timestamp(f'2026-12-0{day}T06:00:00') for day in (4, 5, 6)])

    def test_live_rewards_mapping_idempotency_and_http_contract(self):
        self.login()
        self.configure_child(user_id='42')
        self.save_settings(openchore_url='https://chores.example/', openchore_token='secret', mock_openchore='')
        self.post(self.parent, '/admin/mappings', {'reward_name': 'Screen Bonus', 'minutes': '15'})
        self.unlock()
        response = Mock(status_code=200)
        response.json.return_value = [
            {'id': 100, 'reward_name': 'SCREEN BONUS'},
            {'id': 100, 'reward_name': 'screen bonus'},
            {'id': '101', 'reward_name': 'Unmapped'},
            {'id': '', 'reward_name': 'Screen Bonus'},
            {'id': 102, 'reward_name': None},
        ]
        self.http.side_effect = None
        self.http.return_value = response
        first = self.post(self.child, '/api/rewards/1/check')
        second = self.post(self.child, '/api/rewards/1/check')
        self.assertEqual(first.get_json()['credited_minutes'], 15)
        self.assertEqual(second.get_json()['credited_minutes'], 0)
        self.assertEqual(self.status()['remaining_seconds'], 4500)
        self.assertEqual(self.rows('SELECT redemption_id,child_id,minutes FROM claimed_rewards'),
                         [{'redemption_id': 'live:100', 'child_id': 1, 'minutes': 15}])
        self.assertEqual(len(self.rows("SELECT * FROM usage_logs WHERE event='adjustment'")), 1)
        self.http.assert_called_with('https://chores.example/api/users/42/redemptions',
                                     headers={'Authorization': 'Bearer secret', 'Accept': 'application/json'},
                                     timeout=(3, 8), allow_redirects=False)

    def test_mock_rewards_and_live_ids_have_separate_namespaces(self):
        self.login()
        self.configure_child(user_id='42')
        self.post(self.parent, '/admin/mappings', {'reward_name': '30 Minutes of TV Time', 'minutes': '30'})
        self.post(self.parent, '/admin/mappings', {'reward_name': '15 Minutes Bonus Screen Time', 'minutes': '15'})
        self.unlock()
        self.assertEqual(self.post(self.child, '/api/rewards/1/check').get_json()['credited_minutes'], 45)
        self.assertEqual(self.post(self.child, '/api/rewards/1/check').get_json()['credited_minutes'], 0)
        self.http.assert_not_called()
        self.save_settings(openchore_url='https://chores.example', openchore_token='secret', mock_openchore='')
        response = Mock(status_code=200)
        response.json.return_value = [{'id': 'mock-42-1', 'reward_name': '30 Minutes of TV Time'}]
        self.http.side_effect = None
        self.http.return_value = response
        self.assertEqual(self.post(self.child, '/api/rewards/1/check').get_json()['credited_minutes'], 30)
        self.assertEqual(len(self.rows('SELECT * FROM claimed_rewards')), 3)

    def test_reward_errors_are_json_and_do_not_credit(self):
        self.unlock()
        response = self.post(self.child, '/api/rewards/1/check')
        self.assertEqual(response.status_code, 502)
        self.assertIn('user ID', response.get_json()['error'])
        self.login()
        self.configure_child(user_id='42')
        self.save_settings(openchore_url='https://chores.example', openchore_token='secret', mock_openchore='')
        for error in (requests.Timeout('timeout'), requests.ConnectionError('offline')):
            with self.subTest(error=error):
                self.http.side_effect = error
                response = self.post(self.child, '/api/rewards/1/check')
                self.assertEqual(response.status_code, 502)
                self.assertIn('Could not reach', response.get_json()['error'])
        self.http.side_effect = None
        bad_response = Mock(status_code=200)
        bad_response.json.return_value = {'not': 'a list'}
        self.http.return_value = bad_response
        self.assertEqual(self.post(self.child, '/api/rewards/1/check').status_code, 502)
        self.assertEqual(self.rows('SELECT * FROM claimed_rewards'), [])
        self.assertEqual(self.status()['remaining_seconds'], 3600)

    def test_settings_validate_and_settle_before_rebase(self):
        self.unlock()
        self.action('start')
        self.clock.return_value += 120
        self.login()
        self.save_settings(timezone='America/New_York', reset_time='04:00', rollover='true',
                           openchore_url='https://chores.example/', openchore_token='secret')
        result = self.status()
        self.assertEqual((result['state'], result['remaining_seconds']), ('running', 3480))
        options = {r['key']: r['value'] for r in self.rows('SELECT * FROM settings')}
        self.assertEqual((options['timezone'], options['reset_time'], options['rollover'], options['openchore_url']),
                         ('America/New_York', '04:00', 'true', 'https://chores.example'))
        self.assertEqual(options['openchore_token'], 'secret')
        self.assertNotIn(b'secret', self.parent.get('/admin').data)
        self.save_settings(timezone='America/New_York', reset_time='04:00', rollover='true',
                           openchore_url='https://chores.example', openchore_token='')
        self.assertEqual(self.rows("SELECT value FROM settings WHERE key='openchore_token'")[0]['value'], 'secret')
        before = self.rows('SELECT * FROM settings ORDER BY key')
        for override in ({'timezone': 'Invalid/Zone'}, {'reset_time': '24:00'},
                         {'openchore_url': 'https://user:pass@example.com'}, {'openchore_url': 'https://example.com/?x=1'}):
            with self.subTest(override=override):
                self.save_settings(**override)
                self.assertEqual(self.rows('SELECT * FROM settings ORDER BY key'), before)

    def test_child_settings_and_adjustment_validation(self):
        self.login()
        self.unlock()
        self.action('start')
        self.clock.return_value += 60
        self.configure_child(weekday=10, weekend=20, user_id='42', pin='9876')
        self.assertEqual(self.status()['remaining_seconds'], 540)
        self.post(self.parent, '/admin/child/1/adjust', {'minutes': '5', 'reason': 'bonus'})
        self.assertEqual(self.status()['remaining_seconds'], 840)
        before = self.rows('SELECT weekday_minutes,weekend_minutes,openchore_user_id FROM children WHERE id=1')
        self.configure_child(weekday=-1, weekend=20, user_id='not-numeric', pin='bad')
        self.post(self.parent, '/admin/child/1/adjust', {'minutes': '1441'})
        self.assertEqual(self.rows('SELECT weekday_minutes,weekend_minutes,openchore_user_id FROM children WHERE id=1'), before)
        self.assertEqual(self.status()['remaining_seconds'], 840)
        self.child.get('/')
        self.unlock(pin='9876')

    def test_unknown_routes_and_children_return_errors(self):
        self.login()
        self.assertEqual(self.parent.get('/api/status/999').status_code, 404)
        self.assertEqual(self.post(self.parent, '/api/timer/999/start').status_code, 404)
        self.assertEqual(self.post(self.parent, '/api/timer/1/invalid').status_code, 404)
        self.assertEqual(self.post(self.parent, '/api/rewards/999/check').status_code, 404)
        self.assertEqual(self.post(self.parent, '/unlock/999', {'pin': '1234'}).status_code, 404)


if __name__ == '__main__':
    unittest.main()