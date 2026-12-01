"""ScreenTime: server-rendered, server-authoritative family timers."""
import os
import re
import secrets
import time
from contextlib import closing
from datetime import datetime
from functools import wraps
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv
from flask import Flask, abort, flash, g, jsonify, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

import models
from home_assistant_client import valid_entity_id, valid_token, valid_url
from openchore_client import OpenChoreError, get_redemptions

load_dotenv()


def create_app(test_config=None):
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=os.getenv('SECRET_KEY', ''),
        DATABASE=os.getenv('DATABASE_PATH', '/app/data/screentime.db'),
        SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Lax',
        SESSION_COOKIE_SECURE=os.getenv('COOKIE_SECURE', 'false').lower() == 'true',
        MAX_CONTENT_LENGTH=64 * 1024,
        ADMIN_SEEDS=[(os.getenv('ADMIN1_USER', ''), os.getenv('ADMIN1_PASS', '')),
                     (os.getenv('ADMIN2_USER', ''), os.getenv('ADMIN2_PASS', ''))],
        CHILD_SEEDS=[('Gabriela', os.getenv('CHILD1_PIN', '')), ('Hanna', os.getenv('CHILD2_PIN', ''))],
        SETTING_DEFAULTS={'timezone': os.getenv('TZ', 'UTC'), 'reset_time': os.getenv('RESET_TIME', '00:00'),
                          'rollover': os.getenv('ROLLOVER', 'false').lower(),
                          'openchore_url': os.getenv('OPENCHORE_URL', ''),
                          'openchore_token': os.getenv('OPENCHORE_API_TOKEN', ''),
                          'mock_openchore': os.getenv('MOCK_OPENCHORE', 'true').lower()})
    if test_config:
        app.config.update(test_config)
    # Test configurations and older callers may supply only the original defaults.
    ha_defaults = {'ha_url': os.getenv('HA_URL', '').strip().rstrip('/'),
                   'ha_token': os.getenv('HA_TOKEN', '').strip(),
                   'ha_entity_id': os.getenv('HA_TV_ENTITY_ID', '').strip(),
                   'ha_enabled': os.getenv('HA_ENABLED', 'false').lower(),
                   'ha_revision': '0', 'ha_updated_at': '0'}
    app.config['SETTING_DEFAULTS'] = {**ha_defaults, **app.config['SETTING_DEFAULTS']}
    if not app.config['SECRET_KEY']:
        raise RuntimeError('Set SECRET_KEY in .env before starting ScreenTime.')
    Path(app.config['DATABASE']).parent.mkdir(parents=True, exist_ok=True)
    with closing(models.connect(app.config['DATABASE'])) as db:
        # Existing installations do not need the original seed secrets to start.
        has_admins = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='admins'").fetchone() and db.execute('SELECT 1 FROM admins LIMIT 1').fetchone()
        has_children = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='children'").fetchone() and db.execute('SELECT 1 FROM children LIMIT 1').fetchone()
        if not has_admins:
            seeds = app.config['ADMIN_SEEDS']
            if any(not u or not p for u, p in seeds) or len({u for u, _ in seeds}) != 2:
                raise RuntimeError('Set two distinct admin usernames and non-empty passwords in .env.')
        if not has_children and any(not re.fullmatch(r'\d{4}', pin) for _, pin in app.config['CHILD_SEEDS']):
            raise RuntimeError('Set CHILD1_PIN and CHILD2_PIN to four digits in .env.')
        defaults = app.config['SETTING_DEFAULTS']
        try:
            ZoneInfo(defaults['timezone'])
            datetime.strptime(defaults['reset_time'], '%H:%M')
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise RuntimeError('Invalid TZ or RESET_TIME.') from exc
        models.initialize(db, app.config)
        db.execute('CREATE TABLE IF NOT EXISTS auth_attempts (scope TEXT PRIMARY KEY, failures INTEGER NOT NULL, blocked_until REAL NOT NULL)')

    def database():
        if 'db' not in g:
            g.db = models.connect(app.config['DATABASE'])
        return g.db

    @app.teardown_appcontext
    def close_db(_error):
        if 'db' in g:
            g.db.close()

    def csrf_token():
        if 'csrf' not in session:
            session['csrf'] = secrets.token_urlsafe(32)
        return session['csrf']

    app.jinja_env.globals['csrf_token'] = csrf_token

    @app.before_request
    def check_csrf():
        if request.method in ('POST', 'PUT', 'PATCH', 'DELETE'):
            supplied = request.headers.get('X-CSRFToken') or request.form.get('csrf_token', '')
            if not session.get('csrf') or not secrets.compare_digest(session['csrf'].encode('utf-8'), supplied.encode('utf-8')):
                abort(400, 'Invalid or missing CSRF token.')

    @app.after_request
    def headers(response):
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['X-Frame-Options'] = 'DENY'
        response.headers['Cache-Control'] = 'no-store'
        return response

    def admin_required(fn):
        @wraps(fn)
        def inner(*args, **kwargs):
            if not session.get('admin_id'):
                return redirect(url_for('admin_login'))
            return fn(*args, **kwargs)
        return inner

    def child_access(child_id):
        if session.get('child_id') != child_id and not session.get('admin_id'):
            abort(403)

    def atomic(fn):
        db = database()
        db.execute('BEGIN IMMEDIATE')
        try:
            result = fn(db)
            db.commit()
            return result
        except Exception:
            db.rollback()
            raise

    def attempt(scope, check):
        now = time.time()
        def run(db):
            row = db.execute('SELECT * FROM auth_attempts WHERE scope=?', (scope,)).fetchone()
            if row and row['blocked_until'] > now:
                return False, True
            if check():
                db.execute('DELETE FROM auth_attempts WHERE scope=?', (scope,))
                return True, False
            failures = (row['failures'] if row and row['blocked_until'] == 0 else 0) + 1
            blocked = now + 300 if failures >= 5 else 0
            db.execute('INSERT OR REPLACE INTO auth_attempts VALUES (?,?,?)', (scope, failures, blocked))
            return False, bool(blocked)
        return atomic(run)

    @app.get('/')
    def home():
        session.pop('child_id', None)
        return render_template('home.html', children=database().execute('SELECT id,name FROM children ORDER BY id').fetchall())

    @app.post('/unlock/<int:child_id>')
    def unlock(child_id):
        child = database().execute('SELECT * FROM children WHERE id=?', (child_id,)).fetchone()
        if child is None:
            abort(404)
        pin = request.form.get('pin', '')
        ok, blocked = attempt(f'child:{child_id}', lambda: bool(re.fullmatch(r'\d{4}', pin)) and check_password_hash(child['pin_hash'], pin))
        if not ok:
            flash('Too many attempts. Try again in five minutes.' if blocked else 'That PIN was not quite right. Try again.', 'error')
            return redirect(url_for('home'))
        session.pop('child_id', None)
        session['child_id'] = child_id
        return redirect(url_for('child_page', child_id=child_id))

    @app.get('/child/<int:child_id>')
    def child_page(child_id):
        child_access(child_id)
        child = database().execute('SELECT id,name FROM children WHERE id=?', (child_id,)).fetchone()
        if child is None:
            abort(404)
        status = atomic(lambda db: models.snapshot(db, child_id, time.time()))
        return render_template('child.html', child=child, status=status)

    @app.get('/api/status/<int:child_id>')
    def api_status(child_id):
        child_access(child_id)
        try:
            return jsonify(atomic(lambda db: models.snapshot(db, child_id, time.time())))
        except ValueError:
            abort(404)

    @app.post('/api/timer/<int:child_id>/<action>')
    def api_timer(child_id, action):
        child_access(child_id)
        if action not in ('start', 'pause'):
            abort(404)
        if not database().execute('SELECT 1 FROM children WHERE id=?', (child_id,)).fetchone():
            abort(404)
        screen = None
        if action == 'start':
            payload = request.get_json(silent=True)
            if not isinstance(payload, dict) or payload.get('screen') not in ('tv', 'ipad'):
                return jsonify(error='Choose screen: tv or ipad.'), 400
            screen = payload['screen']
        try:
            return jsonify(atomic(lambda db: models.timer_action(db, child_id, action, time.time(), screen)))
        except models.ScreenSelectionError as exc:
            return jsonify(error=str(exc)), 409
        except ValueError:
            abort(404)

    @app.post('/api/rewards/<int:child_id>/check')
    def api_rewards(child_id):
        child_access(child_id)
        db = database()
        child = db.execute('SELECT * FROM children WHERE id=?', (child_id,)).fetchone()
        if not child:
            abort(404)
        opts = models.settings(db)
        try:
            redemptions = get_redemptions(opts['openchore_url'], opts['openchore_token'], child['openchore_user_id'], opts['mock_openchore'] == 'true')
        except OpenChoreError as exc:
            return jsonify(error=str(exc)), 502
        def claim(db):
            now = time.time()
            mappings = {r['reward_name'].casefold(): r['minutes'] for r in db.execute('SELECT * FROM reward_mappings')}
            credited = 0
            for item in redemptions:
                name = item.get('reward_name')
                rid = item.get('id')
                if not isinstance(name, str) or not isinstance(rid, (str, int)) or not str(rid) or name.casefold() not in mappings:
                    continue
                minutes = mappings[name.casefold()]
                # Namespace mock and real IDs separately so switching modes is safe.
                claim_id = ('mock:' if opts['mock_openchore'] == 'true' else 'live:') + str(rid)
                inserted = db.execute('INSERT OR IGNORE INTO claimed_rewards VALUES (?,?,?,?,?)', (claim_id, child_id, name, minutes, now)).rowcount
                if inserted:
                    models.adjust(db, child_id, minutes * 60, now, 'OpenChore reward: ' + name)
                    credited += minutes
            return credited
        credited = atomic(claim)
        return jsonify(credited_minutes=credited, message=f'Fantastic! You earned {credited} extra minutes!' if credited else 'No new screen-time rewards just yet.')

    @app.route('/admin/login', methods=['GET', 'POST'])
    def admin_login():
        if request.method == 'POST':
            username = request.form.get('username', '').strip()
            password = request.form.get('password', '')
            admin = database().execute('SELECT * FROM admins WHERE username=?', (username,)).fetchone()
            ok, blocked = attempt('admin', lambda: bool(admin) and check_password_hash(admin['password_hash'], password))
            if ok:
                session.clear()
                session['admin_id'] = admin['id']
                return redirect(url_for('admin'))
            flash('Too many attempts. Try again in five minutes.' if blocked else 'Incorrect username or password.', 'error')
        return render_template('admin_login.html')

    @app.post('/logout')
    def logout():
        session.clear()
        return redirect(url_for('home'))

    @app.get('/admin')
    @admin_required
    def admin():
        db = database()
        def settle_all(db):
            now = time.time()
            return {child['id']: models.snapshot(db, child['id'], now)
                    for child in db.execute('SELECT id FROM children').fetchall()}
        timer_statuses = atomic(settle_all)
        opts = models.settings(db)
        opts['openchore_token_set'] = bool(opts.pop('openchore_token', ''))
        opts['ha_token_set'] = bool(opts.pop('ha_token', ''))
        return render_template('admin.html', children=db.execute('SELECT * FROM children ORDER BY id').fetchall(), settings=opts, timer_statuses=timer_statuses,
                               mappings=db.execute('SELECT * FROM reward_mappings ORDER BY reward_name').fetchall(),
                               logs=db.execute('SELECT l.*,c.name child_name FROM usage_logs l JOIN children c ON c.id=l.child_id ORDER BY l.created_at DESC LIMIT 100').fetchall(),
                               claims=db.execute('SELECT r.*,c.name child_name FROM claimed_rewards r JOIN children c ON c.id=r.child_id ORDER BY r.claimed_at DESC LIMIT 100').fetchall())

    @app.post('/admin/home-assistant')
    @admin_required
    def admin_home_assistant():
        url = request.form.get('ha_url', '').strip().rstrip('/')
        entity_id = request.form.get('ha_entity_id', '').strip()
        token = request.form.get('ha_token', '').strip()
        enabled = bool(request.form.get('ha_enabled'))
        if ((url and not valid_url(url)) or (entity_id and not valid_entity_id(entity_id))
                or (token and not valid_token(token))):
            flash('Check the Home Assistant URL, token, and TV entity ID.', 'error')
            return redirect(url_for('admin'))

        def save(db):
            now = time.time()
            for row in db.execute('SELECT id FROM children').fetchall():
                models.advance(db, row['id'], now)
            opts = models.settings(db)
            effective_token = token or opts.get('ha_token', '')
            if enabled and not (valid_url(url) and valid_entity_id(entity_id) and valid_token(effective_token)):
                return False
            values = {'ha_url': url, 'ha_entity_id': entity_id,
                      'ha_enabled': 'true' if enabled else 'false',
                      'ha_revision': secrets.token_hex(16), 'ha_updated_at': str(now)}
            if token:
                values['ha_token'] = token
            for key, value in values.items():
                db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', (key, value))
            return True

        if atomic(save):
            flash('Home Assistant settings saved.', 'success')
        else:
            flash('A valid Home Assistant URL, token, and TV entity are required to enable control.', 'error')
        return redirect(url_for('admin'))

    @app.post('/admin/settings')
    @admin_required
    def admin_settings():
        timezone_name = request.form.get('timezone', '').strip()
        reset = request.form.get('reset_time', '')
        url = request.form.get('openchore_url', '').strip().rstrip('/')
        try:
            ZoneInfo(timezone_name)
            if not re.fullmatch(r'\d{2}:\d{2}', reset):
                raise ValueError()
            datetime.strptime(reset, '%H:%M')
            if url and (urlsplit(url).scheme not in ('http', 'https') or not urlsplit(url).netloc or urlsplit(url).username or urlsplit(url).password or urlsplit(url).query or urlsplit(url).fragment):
                raise ValueError()
        except (ValueError, ZoneInfoNotFoundError):
            flash('Check the timezone, reset time, and OpenChore URL.', 'error')
            return redirect(url_for('admin'))
        values = {'timezone': timezone_name, 'reset_time': reset, 'rollover': 'true' if request.form.get('rollover') else 'false',
                  'openchore_url': url, 'mock_openchore': 'true' if request.form.get('mock_openchore') else 'false'}
        if request.form.get('openchore_token'):
            values['openchore_token'] = request.form['openchore_token'].strip()
        def save(db):
            now = time.time()
            for row in db.execute('SELECT id FROM children').fetchall():
                models.advance(db, row['id'], now)
            for key, value in values.items():
                db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', (key, value))
            opts = models.settings(db)
            new_period = models.period_for(now, opts)
            for child in db.execute('SELECT * FROM children').fetchall():
                db.execute('UPDATE timers SET period=?, daily_allowance_seconds=? WHERE child_id=?',
                           (new_period.isoformat(), models.allowance(child, new_period), child['id']))
                models.snapshot(db, child['id'], now)
        atomic(save)
        flash('Settings saved.', 'success')
        return redirect(url_for('admin'))

    @app.post('/admin/child/<int:child_id>')
    @admin_required
    def admin_child(child_id):
        try:
            weekday = int(request.form.get('weekday_minutes', ''))
            weekend = int(request.form.get('weekend_minutes', ''))
            pin = request.form.get('pin', '').strip()
            ocid = request.form.get('openchore_user_id', '').strip()
            if not (0 <= weekday <= 1440 and 0 <= weekend <= 1440) or (pin and not re.fullmatch(r'\d{4}', pin)) or (ocid and not ocid.isdigit()):
                raise ValueError()
        except ValueError:
            flash('Allowances must be 0–1440 minutes; IDs must be numeric and PINs four digits.', 'error')
            return redirect(url_for('admin'))
        def save(db):
            now = time.time()
            t = models.advance(db, child_id, now)
            db.execute('UPDATE children SET weekday_minutes=?,weekend_minutes=?,openchore_user_id=? WHERE id=?', (weekday, weekend, ocid, child_id))
            if pin:
                db.execute('UPDATE children SET pin_hash=? WHERE id=?', (generate_password_hash(pin), child_id))
            child = db.execute('SELECT * FROM children WHERE id=?', (child_id,)).fetchone()
            from datetime import date
            db.execute('UPDATE timers SET daily_allowance_seconds=? WHERE child_id=?', (models.allowance(child, date.fromisoformat(t['period'])), child_id))
            models.snapshot(db, child_id, now)
        try:
            atomic(save)
        except ValueError:
            abort(404)
        flash('Child settings saved.', 'success')
        return redirect(url_for('admin'))

    @app.post('/admin/child/<int:child_id>/adjust')
    @admin_required
    def admin_adjust(child_id):
        try:
            minutes = int(request.form.get('minutes', ''))
            if not -1440 <= minutes <= 1440 or minutes == 0:
                raise ValueError()
            atomic(lambda db: models.adjust(db, child_id, minutes * 60, time.time(), request.form.get('reason', '')[:200]))
            flash('Time adjusted.', 'success')
        except ValueError:
            flash('Enter a nonzero adjustment between -1440 and 1440 minutes.', 'error')
        return redirect(url_for('admin'))

    @app.post('/admin/child/<int:child_id>/<action>')
    @admin_required
    def admin_timer(child_id, action):
        if action not in ('pause', 'reset'):
            abort(404)
        try:
            atomic(lambda db: models.timer_action(db, child_id, action, time.time()))
        except ValueError:
            abort(404)
        flash('Timer updated.', 'success')
        return redirect(url_for('admin'))

    @app.post('/admin/mappings')
    @admin_required
    def admin_mapping():
        name = request.form.get('reward_name', '').strip()
        try:
            minutes = int(request.form.get('minutes', ''))
            if not name or len(name) > 200 or not 1 <= minutes <= 1440:
                raise ValueError()
            atomic(lambda db: db.execute('INSERT INTO reward_mappings(reward_name,minutes) VALUES (?,?) ON CONFLICT(reward_name) DO UPDATE SET minutes=excluded.minutes', (name, minutes)))
            flash('Reward mapping saved.', 'success')
        except ValueError:
            flash('Enter a reward name and 1–1440 minutes.', 'error')
        return redirect(url_for('admin'))

    @app.post('/admin/mappings/<int:mapping_id>/delete')
    @admin_required
    def admin_mapping_delete(mapping_id):
        atomic(lambda db: db.execute('DELETE FROM reward_mappings WHERE id=?', (mapping_id,)))
        flash('Mapping removed.', 'success')
        return redirect(url_for('admin'))

    return app


if __name__ == '__main__':
    create_app().run(host='0.0.0.0', port=int(os.getenv('PORT', '5055')))