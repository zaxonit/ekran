"""SQLite persistence and authoritative screen-time accounting."""
import json
import os
import sqlite3
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from werkzeug.security import generate_password_hash


def default_database_path(data_dir='/app/data'):
    """Use an explicitly configured path, otherwise preserve existing installations."""
    configured = os.getenv('DATABASE_PATH')
    if configured is not None:
        return configured
    directory = Path(data_dir)
    current = directory / 'ekrantempo.db'
    legacy = directory / 'screentime.db'
    return str(legacy if legacy.exists() and not current.exists() else current)


def connect(path):
    db = sqlite3.connect(path, timeout=15, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA busy_timeout=15000")
    return db


def initialize(db, config):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS admins (id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS children (
      id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, pin_hash TEXT NOT NULL,
      weekday_minutes INTEGER NOT NULL DEFAULT 60, weekend_minutes INTEGER NOT NULL DEFAULT 90,
      openchore_user_id TEXT NOT NULL DEFAULT ''
    );
    CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS timers (
      child_id INTEGER PRIMARY KEY REFERENCES children(id), period TEXT NOT NULL,
      daily_allowance_seconds REAL NOT NULL, adjustment_seconds REAL NOT NULL DEFAULT 0,
      accumulated_seconds REAL NOT NULL DEFAULT 0, started_at REAL, state TEXT NOT NULL DEFAULT 'idle'
    );
    CREATE TABLE IF NOT EXISTS reward_mappings (id INTEGER PRIMARY KEY, reward_name TEXT UNIQUE NOT NULL COLLATE NOCASE, minutes INTEGER NOT NULL CHECK(minutes > 0));
    CREATE TABLE IF NOT EXISTS claimed_rewards (redemption_id TEXT PRIMARY KEY, child_id INTEGER NOT NULL REFERENCES children(id), reward_name TEXT NOT NULL, minutes INTEGER NOT NULL, claimed_at REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS usage_logs (id INTEGER PRIMARY KEY, child_id INTEGER REFERENCES children(id), event TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS tv_sessions (id INTEGER PRIMARY KEY AUTOINCREMENT, child_id INTEGER NOT NULL REFERENCES children(id), started_at REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS tv_expiries (
      id INTEGER PRIMARY KEY AUTOINCREMENT, child_id INTEGER NOT NULL REFERENCES children(id),
      expired_at REAL NOT NULL, session_id INTEGER, settings_revision TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'pending', detail TEXT NOT NULL DEFAULT '', processed_at REAL
    );
    """)
    db.execute('BEGIN IMMEDIATE')
    try:
        columns = {row['name'] for row in db.execute('PRAGMA table_info(timers)')}
        if 'screen' not in columns:
            db.execute("ALTER TABLE timers ADD COLUMN screen TEXT NOT NULL DEFAULT 'ipad' CHECK(screen IN ('tv','ipad'))")
        if 'tv_session_id' not in columns:
            db.execute('ALTER TABLE timers ADD COLUMN tv_session_id INTEGER REFERENCES tv_sessions(id)')
        if not db.execute('SELECT 1 FROM admins LIMIT 1').fetchone():
            for username, password in config['ADMIN_SEEDS']:
                db.execute('INSERT INTO admins(username,password_hash) VALUES (?,?)', (username, generate_password_hash(password)))
        if not db.execute('SELECT 1 FROM children LIMIT 1').fetchone():
            for name, pin in config['CHILD_SEEDS']:
                db.execute('INSERT INTO children(name,pin_hash) VALUES (?,?)', (name, generate_password_hash(pin)))
        for key, value in config['SETTING_DEFAULTS'].items():
            db.execute('INSERT OR IGNORE INTO settings(key,value) VALUES (?,?)', (key, str(value)))
        db.commit()
    except Exception:
        db.rollback()
        raise


def settings(db):
    return {r['key']: r['value'] for r in db.execute('SELECT key,value FROM settings')}


def period_for(timestamp, opts):
    local = datetime.fromtimestamp(timestamp, timezone.utc).astimezone(ZoneInfo(opts['timezone']))
    hour, minute = map(int, opts['reset_time'].split(':'))
    return local.date() if local.time().replace(tzinfo=None) >= time(hour, minute) else local.date() - timedelta(days=1)


def boundary(day, opts):
    hour, minute = map(int, opts['reset_time'].split(':'))
    return datetime.combine(day, time(hour, minute), tzinfo=ZoneInfo(opts['timezone'])).timestamp()


def allowance(child, day):
    return 60 * child['weekend_minutes' if day.weekday() >= 5 else 'weekday_minutes']


def log(db, child_id, event, now, detail=''):
    db.execute('INSERT INTO usage_logs(child_id,event,detail,created_at) VALUES (?,?,?,?)', (child_id, event, detail, now))


def advance(db, child_id, now):
    """Settle elapsed time and all reset boundaries; caller holds a write transaction.

    timer_started, timer_paused and timer_expired are recorded in usage_logs.
    """
    child = db.execute('SELECT * FROM children WHERE id=?', (child_id,)).fetchone()
    if child is None:
        raise ValueError('Unknown child')
    opts = settings(db)
    current_period = period_for(now, opts)
    row = db.execute('SELECT * FROM timers WHERE child_id=?', (child_id,)).fetchone()
    if row is None:
        db.execute('INSERT INTO timers(child_id,period,daily_allowance_seconds) VALUES (?,?,?)', (child_id, current_period.isoformat(), allowance(child, current_period)))
        row = db.execute('SELECT * FROM timers WHERE child_id=?', (child_id,)).fetchone()
    t = dict(row)
    day = date.fromisoformat(t['period'])

    def settle(until):
        if t['started_at'] is not None:
            available = max(0, t['daily_allowance_seconds'] + t['adjustment_seconds'] - t['accumulated_seconds'])
            elapsed = max(0, until - t['started_at'])
            used = min(available, elapsed)
            t['accumulated_seconds'] += used
            if elapsed >= available:
                expired_at = t['started_at'] + available
                t['started_at'] = None
                t['state'] = 'expired'
                log(db, child_id, 'timer_expired', expired_at)
                if t['screen'] == 'tv':
                    db.execute('INSERT INTO tv_expiries(child_id,expired_at,session_id,settings_revision) VALUES (?,?,?,?)',
                               (child_id, expired_at, t['tv_session_id'], opts.get('ha_revision', '0')))
            else:
                t['started_at'] = until

    while day < current_period:
        next_day = day + timedelta(days=1)
        cutover = boundary(next_day, opts)
        settle(cutover)
        remaining = max(0, t['daily_allowance_seconds'] + t['adjustment_seconds'] - t['accumulated_seconds'])
        carry = remaining if opts.get('rollover') == 'true' else 0
        t['daily_allowance_seconds'] = allowance(child, next_day)
        t['adjustment_seconds'] = carry
        t['accumulated_seconds'] = 0
        if t['started_at'] is None:
            t['state'] = 'idle'
        log(db, child_id, 'daily_reset', cutover, json.dumps({'rollover_seconds': carry}))
        day = next_day
    settle(now)
    t['period'] = day.isoformat()
    db.execute('UPDATE timers SET period=?,daily_allowance_seconds=?,adjustment_seconds=?,accumulated_seconds=?,started_at=?,state=? WHERE child_id=?',
               (t['period'], t['daily_allowance_seconds'], t['adjustment_seconds'], t['accumulated_seconds'], t['started_at'], t['state'], child_id))
    return t


def snapshot(db, child_id, now):
    t = advance(db, child_id, now)
    total = max(0, t['daily_allowance_seconds'] + t['adjustment_seconds'])
    remaining = max(0, total - t['accumulated_seconds'])
    if remaining > 0 and t['state'] == 'expired':
        t['state'] = 'paused'
        db.execute("UPDATE timers SET state='paused' WHERE child_id=?", (child_id,))
    state = 'running' if t['started_at'] is not None else ('expired' if remaining <= 0 else t['state'])
    return {'child_id': child_id, 'state': state, 'remaining_seconds': remaining,
            'total_seconds': total, 'server_time': now, 'period': t['period'], 'screen': t['screen']}


class ScreenSelectionError(ValueError):
    pass


def timer_action(db, child_id, action, now, screen=None):
    t = advance(db, child_id, now)
    remaining = max(0, t['daily_allowance_seconds'] + t['adjustment_seconds'] - t['accumulated_seconds'])
    if action == 'start':
        # Direct legacy callers retain the stored selection; the HTTP API requires one.
        if screen is None:
            screen = t['screen']
        if screen not in ('tv', 'ipad'):
            raise ScreenSelectionError('Choose tv or ipad.')
        if t['started_at'] is not None and screen != t['screen']:
            raise ScreenSelectionError('Pause the timer before switching screens.')
        if t['started_at'] is None and remaining > 0:
            session_id = None
            if screen == 'tv':
                session_id = db.execute('INSERT INTO tv_sessions(child_id,started_at) VALUES (?,?)', (child_id, now)).lastrowid
            db.execute("UPDATE timers SET started_at=?,state='running',screen=?,tv_session_id=? WHERE child_id=?", (now, screen, session_id, child_id))
            log(db, child_id, 'timer_started', now)
    elif action == 'pause':
        if t['started_at'] is not None:
            db.execute("UPDATE timers SET started_at=NULL,state='paused' WHERE child_id=?", (child_id,))
            log(db, child_id, 'timer_paused', now)
    elif action == 'reset':
        if t['started_at'] is not None:
            log(db, child_id, 'timer_paused', now, 'parent reset')
        db.execute("UPDATE timers SET started_at=NULL,accumulated_seconds=0,state='idle' WHERE child_id=?", (child_id,))
        log(db, child_id, 'timer_reset', now)
    else:
        raise ValueError('Unknown action')
    return snapshot(db, child_id, now)


def adjust(db, child_id, seconds, now, reason):
    advance(db, child_id, now)
    db.execute('UPDATE timers SET adjustment_seconds=adjustment_seconds+? WHERE child_id=?', (seconds, child_id))
    db.execute("UPDATE timers SET state='paused' WHERE child_id=? AND state='expired' AND daily_allowance_seconds+adjustment_seconds>accumulated_seconds", (child_id,))
    log(db, child_id, 'adjustment', now, json.dumps({'seconds': seconds, 'reason': reason}))
    return snapshot(db, child_id, now)