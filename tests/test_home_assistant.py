"""Screen selection and one-shot Home Assistant worker regression tests."""

import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import requests

import models
import worker
from app import create_app


def timestamp(value):
    return datetime.fromisoformat(value).replace(tzinfo=timezone.utc).timestamp()


class HomeAssistantTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = {
            'TESTING': True, 'SECRET_KEY': 'test-only-secret',
            'DATABASE': str(Path(self.tmp.name) / 'test.sqlite'),
            'ADMIN_SEEDS': [('parent1', 'password1'), ('parent2', 'password2')],
            'CHILD_SEEDS': [('First', '1234'), ('Second', '5678')],
            'SETTING_DEFAULTS': {
                'timezone': 'UTC', 'reset_time': '00:00', 'rollover': 'false',
                'openchore_url': '', 'openchore_token': '', 'mock_openchore': 'true',
                'ha_url': '', 'ha_token': '', 'ha_entity_id': '', 'ha_enabled': 'false',
                'ha_revision': '0', 'ha_updated_at': '0',
            },
        }
        # app.time and worker.time reference the same Python time module.
        self.clock = self.enterContext(patch('app.time.time', return_value=timestamp('2026-11-30T12:00:00')))
        self.enterContext(patch('openchore_client.requests.get', side_effect=AssertionError('Unexpected GET')))
        self.http = self.enterContext(patch('home_assistant_client.requests.post'))
        self.http.return_value = Mock(status_code=200)
        self.app = create_app(self.config)
        self.child = self.app.test_client()
        self.parent = self.app.test_client()

    def rows(self, sql, args=()):
        with closing(models.connect(self.config['DATABASE'])) as db:
            return [dict(row) for row in db.execute(sql, args)]

    def csrf(self, client):
        with client.session_transaction() as session:
            token = session.get('csrf')
        if not token:
            client.get('/')
            with client.session_transaction() as session:
                token = session['csrf']
        return token

    def post(self, client, url, data=None):
        return client.post(url, data=data or {}, headers={'X-CSRFToken': self.csrf(client)})

    def login(self):
        response = self.post(self.parent, '/admin/login', {'username': 'parent1', 'password': 'password1'})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.location.endswith('/admin'))
        self.parent.get('/admin')  # Login rotates the CSRF token.

    def unlock(self, client=None, child_id=1, pin='1234'):
        client = client or self.child
        response = self.post(client, f'/unlock/{child_id}', {'pin': pin})
        self.assertTrue(response.location.endswith(f'/child/{child_id}'))

    def timer(self, action, screen=None, client=None, child_id=1):
        client = client or self.child
        kwargs = {'headers': {'X-CSRFToken': self.csrf(client)}}
        if screen is not None:
            kwargs['json'] = {'screen': screen}
        return client.post(f'/api/timer/{child_id}/{action}', **kwargs)

    def configure_ha(self, **overrides):
        data = {'ha_url': 'https://ha.example/base/', 'ha_token': 'ha-test-secret',
                'ha_entity_id': 'media_player.living_room', 'ha_enabled': 'true'}
        data.update(overrides)
        return self.post(self.parent, '/admin/home-assistant', data)

    def run_worker(self):
        with closing(models.connect(self.config['DATABASE'])) as db:
            worker.run_pass(db)

    def start_enabled_tv(self):
        self.login()
        self.configure_ha()
        self.unlock()
        response = self.timer('start', 'tv')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['screen'], 'tv')

    def test_screen_required_and_invalid_payloads(self):
        self.unlock()
        headers = {'X-CSRFToken': self.csrf(self.child)}
        url = '/api/timer/1/start'
        for kwargs in ({}, {'data': {'screen': 'tv'}}, {'json': {}},
                       {'json': {'screen': None}}, {'json': {'screen': 'TV'}},
                       {'json': {'screen': 'phone'}}, {'json': ['tv']}):
            with self.subTest(payload=kwargs):
                response = self.child.post(url, headers=headers, **kwargs)
                self.assertEqual(response.status_code, 400)
                self.assertIn('screen', response.get_json()['error'])
        self.assertEqual(self.rows("SELECT * FROM usage_logs WHERE event='timer_started'"), [])
        self.assertEqual(self.timer('start', 'ipad').get_json()['screen'], 'ipad')

    def test_switch_requires_pause_and_selection_survives_refresh(self):
        self.unlock()
        self.assertEqual(self.timer('start', 'tv').get_json()['screen'], 'tv')
        self.clock.return_value += 25
        denied = self.timer('start', 'ipad')
        self.assertEqual(denied.status_code, 409)
        self.assertIn('Pause', denied.get_json()['error'])
        self.assertEqual(self.child.get('/api/status/1').get_json()['screen'], 'tv')
        self.assertEqual(self.child.get('/child/1').status_code, 200)
        self.assertEqual(self.timer('pause').get_json()['screen'], 'tv')
        switched = self.timer('start', 'ipad').get_json()
        self.assertEqual((switched['screen'], switched['state'], switched['remaining_seconds']), ('ipad', 'running', 3575))
        self.assertEqual(self.child.get('/api/status/1').get_json()['screen'], 'ipad')
        restarted = create_app(self.config)
        with restarted.test_client() as client:
            self.unlock(client)
            self.assertEqual(client.get('/api/status/1').get_json()['screen'], 'ipad')

    def test_screen_timer_authorization_and_csrf(self):
        url = '/api/timer/1/start'
        self.assertEqual(self.child.post(url, json={'screen': 'tv'}).status_code, 400)
        token = self.csrf(self.child)
        self.assertEqual(self.child.post(url, json={'screen': 'tv'}, headers={'X-CSRFToken': token}).status_code, 403)
        self.unlock()
        self.assertEqual(self.child.post(url, json={'screen': 'tv'}).status_code, 400)
        self.assertEqual(self.child.post(url, json={'screen': 'tv'}, headers={'X-CSRFToken': 'wrong'}).status_code, 400)
        self.assertEqual(self.timer('start', 'tv', child_id=2).status_code, 403)
        self.assertEqual(self.timer('start', 'tv').status_code, 200)
        self.assertEqual(self.child.post('/api/timer/1/pause').status_code, 400)

    def test_worker_expires_tv_without_browser_and_sends_exactly_one_request(self):
        self.start_enabled_tv()
        started = self.clock.return_value
        self.clock.return_value += 3600

        def verify_unlocked(*args, **kwargs):
            # A second writer can acquire the lock while the network request runs.
            with closing(models.connect(self.config['DATABASE'])) as db:
                db.execute('BEGIN IMMEDIATE')
                db.rollback()
            return Mock(status_code=200)

        self.http.side_effect = verify_unlocked
        self.run_worker()  # No browser request after start; worker settles the timer.
        self.run_worker()
        self.http.assert_called_once_with(
            'https://ha.example/base/api/services/media_player/turn_off',
            headers={'Authorization': 'Bearer ha-test-secret', 'Accept': 'application/json'},
            json={'entity_id': 'media_player.living_room'}, timeout=(3, 5), allow_redirects=False)
        expiry = self.rows('SELECT status,detail,expired_at FROM tv_expiries')
        self.assertEqual(expiry, [{'status': 'succeeded', 'detail': 'success', 'expired_at': started + 3600}])
        self.assertEqual([r['event'] for r in self.rows("SELECT event FROM usage_logs WHERE event LIKE 'tv_shutdown_%' ORDER BY id")],
                         ['tv_shutdown_attempted', 'tv_shutdown_succeeded'])

    def test_switch_entity_uses_switch_service(self):
        self.login()
        self.configure_ha(ha_entity_id='switch.tv_power')
        self.unlock()
        self.timer('start', 'tv')
        self.clock.return_value += 3600
        self.run_worker()
        self.http.assert_called_once_with(
            'https://ha.example/base/api/services/switch/turn_off',
            headers={'Authorization': 'Bearer ha-test-secret', 'Accept': 'application/json'},
            json={'entity_id': 'switch.tv_power'}, timeout=(3, 5), allow_redirects=False)

    def test_ipad_expiry_pause_and_reset_never_call_ha(self):
        self.login()
        self.configure_ha()
        self.unlock()
        self.timer('start', 'tv')
        self.clock.return_value += 10
        self.timer('pause')
        self.run_worker()
        self.timer('start', 'tv')
        self.post(self.parent, '/admin/child/1/reset')
        self.run_worker()
        self.timer('start', 'ipad')
        self.clock.return_value += 3600
        self.run_worker()
        self.http.assert_not_called()
        self.assertEqual(self.rows('SELECT * FROM tv_expiries'), [])
        self.assertEqual(len(self.rows("SELECT * FROM usage_logs WHERE event='timer_expired'")), 1)

    def test_disabled_and_missing_configuration_skip_expiry(self):
        self.unlock()
        self.timer('start', 'tv')
        self.clock.return_value += 3600
        self.run_worker()
        self.assertEqual(self.rows('SELECT status,detail FROM tv_expiries'),
                         [{'status': 'skipped', 'detail': 'Home Assistant disabled'}])
        self.http.assert_not_called()

        # An enabled but incomplete persisted configuration is still safe.
        with closing(models.connect(self.config['DATABASE'])) as db:
            db.execute("UPDATE settings SET value='true' WHERE key='ha_enabled'")
            db.execute("INSERT INTO tv_expiries(child_id,expired_at,session_id,settings_revision) "
                       "SELECT 1,?,session_id,'0' FROM tv_expiries WHERE id=1",
                       (self.clock.return_value,))
        self.run_worker()
        self.assertEqual(self.rows('SELECT status,detail FROM tv_expiries ORDER BY id')[-1],
                         {'status': 'skipped', 'detail': 'invalid Home Assistant configuration'})
        self.http.assert_not_called()

    def test_failed_request_is_recorded_sanitized_and_not_retried(self):
        self.start_enabled_tv()
        self.http.side_effect = requests.Timeout('ha-test-secret https://ha.example/private')
        self.clock.return_value += 3600
        self.run_worker()
        self.run_worker()
        self.assertEqual(self.http.call_count, 1)
        self.assertEqual(self.rows('SELECT status,detail FROM tv_expiries'),
                         [{'status': 'failed', 'detail': 'request failed'}])
        logs = self.rows("SELECT event,detail FROM usage_logs WHERE event LIKE 'tv_shutdown_%' ORDER BY id")
        self.assertEqual(logs, [{'event': 'tv_shutdown_attempted', 'detail': ''},
                                {'event': 'tv_shutdown_failed', 'detail': 'request failed'}])
        self.assertNotIn(b'ha-test-secret', self.parent.get('/admin').data)

    def test_http_failure_is_recorded_without_retry_or_redirect(self):
        self.start_enabled_tv()
        self.http.return_value = Mock(status_code=503)
        self.clock.return_value += 3600
        self.run_worker()
        self.run_worker()
        self.http.assert_called_once()
        self.assertFalse(self.http.call_args.kwargs['allow_redirects'])
        self.assertEqual(self.rows('SELECT status,detail FROM tv_expiries'),
                         [{'status': 'failed', 'detail': 'HTTP 503'}])

    def test_shared_tv_expiry_skipped_while_other_child_active(self):
        self.start_enabled_tv()
        self.clock.return_value += 30
        other = self.app.test_client()
        self.unlock(other, 2, '5678')
        self.assertEqual(self.timer('start', 'tv', client=other, child_id=2).status_code, 200)
        self.clock.return_value += 3570
        self.run_worker()
        self.assertEqual(self.rows('SELECT child_id,status,detail FROM tv_expiries'),
                         [{'child_id': 1, 'status': 'skipped', 'detail': 'TV in use by an active timer'}])
        self.http.assert_not_called()
        self.clock.return_value += 30
        self.run_worker()
        self.http.assert_called_once()
        self.assertEqual([r['status'] for r in self.rows('SELECT status FROM tv_expiries ORDER BY id')], ['skipped', 'succeeded'])

    def test_stale_queued_expiry_skipped(self):
        self.start_enabled_tv()
        self.clock.return_value += 3600
        self.assertEqual(self.child.get('/api/status/1').get_json()['state'], 'expired')
        self.assertEqual(self.rows('SELECT status FROM tv_expiries'), [{'status': 'pending'}])
        self.clock.return_value += 16
        self.run_worker()
        self.http.assert_not_called()
        self.assertEqual(self.rows('SELECT status,detail FROM tv_expiries'),
                         [{'status': 'skipped', 'detail': 'stale expiry'}])

    def test_newer_paused_tv_session_skips_queued_expiry(self):
        self.start_enabled_tv()
        self.clock.return_value += 3600
        self.child.get('/api/status/1')  # Queue first expiry.
        other = self.app.test_client()
        self.unlock(other, 2, '5678')
        self.timer('start', 'tv', client=other, child_id=2)
        self.timer('pause', client=other, child_id=2)
        self.run_worker()
        self.http.assert_not_called()
        self.assertEqual(self.rows('SELECT status,detail FROM tv_expiries'),
                         [{'status': 'skipped', 'detail': 'newer TV session'}])

    def test_concurrent_workers_claim_one_expiry_once(self):
        self.start_enabled_tv()
        self.clock.return_value += 3600
        self.child.get('/api/status/1')  # Queue one pending expiry before the race.
        barrier = threading.Barrier(2)

        def run():
            with closing(models.connect(self.config['DATABASE'])) as db:
                barrier.wait(timeout=5)
                worker.run_pass(db)

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(run) for _ in range(2)]
            for future in futures:
                future.result(timeout=20)
        self.http.assert_called_once()
        self.assertEqual(self.rows('SELECT status FROM tv_expiries'), [{'status': 'succeeded'}])
        self.assertEqual(len(self.rows("SELECT * FROM usage_logs WHERE event='tv_shutdown_attempted'")), 1)

    def test_expiry_at_reset_boundary_is_claimed_once(self):
        self.clock.return_value = timestamp('2026-12-04T23:00:00')
        self.start_enabled_tv()
        self.clock.return_value = timestamp('2026-12-05T00:00:00')
        self.run_worker()
        self.run_worker()
        self.http.assert_called_once()
        self.assertEqual(self.rows('SELECT expired_at,status FROM tv_expiries'),
                         [{'expired_at': self.clock.return_value, 'status': 'succeeded'}])
        timer = self.rows('SELECT period,state,started_at FROM timers WHERE child_id=1')[0]
        self.assertEqual(timer, {'period': '2026-12-05', 'state': 'idle', 'started_at': None})
        self.assertEqual(len(self.rows("SELECT * FROM usage_logs WHERE child_id=1 AND event='daily_reset'")), 1)

    def test_running_tv_continues_across_reset_without_early_shutdown(self):
        self.clock.return_value = timestamp('2026-12-04T23:59:30')
        self.start_enabled_tv()
        self.clock.return_value = timestamp('2026-12-05T00:00:00')
        self.run_worker()
        self.http.assert_not_called()
        self.assertEqual(self.rows('SELECT * FROM tv_expiries'), [])
        timer = self.rows('SELECT period,state,started_at FROM timers WHERE child_id=1')[0]
        self.assertEqual(timer, {'period': '2026-12-05', 'state': 'running', 'started_at': self.clock.return_value})
        self.clock.return_value += 5400  # Saturday allowance, measured from the boundary.
        self.run_worker()
        self.http.assert_called_once()
        self.assertEqual(self.rows('SELECT expired_at,status FROM tv_expiries'),
                         [{'expired_at': self.clock.return_value, 'status': 'succeeded'}])

    def test_changed_settings_skip_previously_queued_expiry(self):
        self.start_enabled_tv()
        self.clock.return_value += 3600
        self.child.get('/api/status/1')
        self.configure_ha(ha_token='', ha_entity_id='switch.tv_power')
        self.run_worker()
        self.http.assert_not_called()
        self.assertEqual(self.rows('SELECT status,detail FROM tv_expiries'),
                         [{'status': 'skipped', 'detail': 'Home Assistant settings changed'}])

    def test_admin_settings_auth_csrf_validation_and_token_secrecy(self):
        url = '/admin/home-assistant'
        initial = self.rows('SELECT * FROM settings ORDER BY key')
        self.assertEqual(self.child.post(url).status_code, 400)
        self.assertEqual(self.post(self.child, url).status_code, 302)
        self.assertEqual(self.rows('SELECT * FROM settings ORDER BY key'), initial)
        self.login()
        self.assertEqual(self.parent.post(url, data={'ha_enabled': 'true'}).status_code, 400)
        self.assertEqual(self.rows('SELECT * FROM settings ORDER BY key'), initial)
        self.configure_ha(ha_token='')  # Cannot enable without an existing token.
        self.assertEqual(self.rows('SELECT * FROM settings ORDER BY key'), initial)
        self.configure_ha()
        before = self.rows('SELECT * FROM settings ORDER BY key')
        page = self.parent.get('/admin')
        self.assertNotIn(b'ha-test-secret', page.data)
        self.assertIn(b'A token is set', page.data)
        for override in ({'ha_url': 'https://user:pass@ha.example'},
                         {'ha_url': 'https://ha.example/?query=x'},
                         {'ha_url': ''}, {'ha_entity_id': 'light.living_room'},
                         {'ha_entity_id': ''}, {'ha_token': 'invalid token'}):
            with self.subTest(override=override):
                response = self.configure_ha(**override)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(self.rows('SELECT * FROM settings ORDER BY key'), before)
        self.configure_ha(ha_token='')
        self.assertEqual(self.rows("SELECT value FROM settings WHERE key='ha_token'"), [{'value': 'ha-test-secret'}])
        self.assertNotIn(b'ha-test-secret', self.parent.get('/admin').data)

    def test_migrate_existing_running_timer_defaults_to_ipad(self):
        path = str(Path(self.tmp.name) / 'legacy.sqlite')
        now = self.clock.return_value
        with closing(sqlite3.connect(path)) as db:
            db.executescript('''
                CREATE TABLE admins (id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL);
                CREATE TABLE children (id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, pin_hash TEXT NOT NULL,
                    weekday_minutes INTEGER NOT NULL DEFAULT 60, weekend_minutes INTEGER NOT NULL DEFAULT 90,
                    openchore_user_id TEXT NOT NULL DEFAULT '');
                CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE timers (child_id INTEGER PRIMARY KEY REFERENCES children(id), period TEXT NOT NULL,
                    daily_allowance_seconds REAL NOT NULL, adjustment_seconds REAL NOT NULL DEFAULT 0,
                    accumulated_seconds REAL NOT NULL DEFAULT 0, started_at REAL, state TEXT NOT NULL DEFAULT 'idle');
                INSERT INTO admins VALUES (1, 'legacy', 'legacy-hash');
                INSERT INTO children VALUES (1, 'Legacy Child', 'legacy-pin-hash', 60, 90, '');
                INSERT INTO settings VALUES ('timezone', 'UTC');
                INSERT INTO settings VALUES ('reset_time', '00:00');
            ''')
            db.execute("INSERT INTO timers VALUES (1,'2026-11-30',3600,0,120,?,'running')", (now,))
            db.commit()
        config = dict(self.config, DATABASE=path, ADMIN_SEEDS=[('', ''), ('', '')], CHILD_SEEDS=[('x', ''), ('y', '')])
        create_app(config)
        create_app(config)  # Migration is idempotent and preserves the existing row.
        with closing(models.connect(path)) as db:
            timer = dict(db.execute('SELECT * FROM timers WHERE child_id=1').fetchone())
            self.assertEqual((timer['screen'], timer['tv_session_id'], timer['started_at'], timer['accumulated_seconds']),
                             ('ipad', None, now, 120))
            with patch('worker.time.time', return_value=now + 3480):
                worker.run_pass(db)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM tv_expiries').fetchone()[0], 0)
        self.http.assert_not_called()


if __name__ == '__main__':
    unittest.main()