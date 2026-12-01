"""Independent expiry worker. Run against the same initialized SQLite database as the app."""
import logging
import os
import time
from contextlib import closing
from pathlib import Path

from dotenv import load_dotenv

import models
from home_assistant_client import turn_off, valid_entity_id, valid_token, valid_url


logger = logging.getLogger('screentime.worker')
POLL_SECONDS = 1.5
MAX_EXPIRY_AGE = 15


def claim_next(db, now=None):
    """Settle every child and commit one pending expiry's final claim or skip."""
    db.execute('BEGIN IMMEDIATE')
    try:
        now = time.time() if now is None else now
        for child in db.execute('SELECT id FROM children').fetchall():
            models.advance(db, child['id'], now)
        event = db.execute("SELECT * FROM tv_expiries WHERE status='pending' ORDER BY id LIMIT 1").fetchone()
        if event is None:
            db.commit()
            return None

        opts = models.settings(db)
        reason = None
        age = now - event['expired_at']
        if age < 0 or age > MAX_EXPIRY_AGE:
            reason = 'stale expiry'
        elif db.execute("SELECT 1 FROM timers WHERE screen='tv' AND started_at IS NOT NULL AND daily_allowance_seconds+adjustment_seconds>accumulated_seconds LIMIT 1").fetchone():
            reason = 'TV in use by an active timer'
        elif db.execute('SELECT 1 FROM tv_sessions WHERE id>? LIMIT 1',
                (event['session_id'] or 0,)).fetchone():
            reason = 'newer TV session'
        elif opts.get('ha_revision', '0') != event['settings_revision']:
            reason = 'Home Assistant settings changed'
        else:
            try:
                updated_at = float(opts.get('ha_updated_at', '0'))
            except ValueError:
                updated_at = now
            if event['expired_at'] < updated_at:
                reason = 'expiry predates Home Assistant settings'
            elif opts.get('ha_enabled', 'false').lower() != 'true':
                reason = 'Home Assistant disabled'
            elif not (valid_url(opts.get('ha_url', '')) and valid_token(opts.get('ha_token', ''))
                      and valid_entity_id(opts.get('ha_entity_id', ''))):
                reason = 'invalid Home Assistant configuration'

        if reason:
            db.execute("UPDATE tv_expiries SET status='skipped', detail=?, processed_at=? WHERE id=?", (reason, now, event['id']))
            models.log(db, event['child_id'], 'tv_shutdown_skipped', now, reason)
            result = {'id': event['id'], 'skipped': reason}
        else:
            # At-most-once: a crash after this commit is deliberately not retried.
            db.execute("UPDATE tv_expiries SET status='attempted', processed_at=? WHERE id=?", (now, event['id']))
            models.log(db, event['child_id'], 'tv_shutdown_attempted', now)
            result = {'id': event['id'], 'child_id': event['child_id'],
                      'url': opts['ha_url'], 'token': opts['ha_token'], 'entity_id': opts['ha_entity_id']}
        db.commit()
        return result
    except Exception:
        db.rollback()
        raise


def run_pass(db):
    """Drain current events; HTTP is always outside SQLite write transactions."""
    while True:
        claim = claim_next(db)
        if claim is None:
            return
        if 'skipped' in claim:
            logger.info('TV expiry %s skipped: %s', claim['id'], claim['skipped'])
            continue
        success, detail = turn_off(claim['url'], claim['token'], claim['entity_id'])
        status = 'succeeded' if success else 'failed'
        now = time.time()
        db.execute('BEGIN IMMEDIATE')
        try:
            db.execute('UPDATE tv_expiries SET status=?, detail=?, processed_at=? WHERE id=? AND status=\'attempted\'',
                       (status, detail, now, claim['id']))
            models.log(db, claim['child_id'], 'tv_shutdown_' + status, now, detail)
            db.commit()
        except Exception:
            db.rollback()
            raise
        if success:
            logger.info('TV expiry %s shutdown succeeded', claim['id'])
        else:
            logger.warning('TV expiry %s shutdown failed: %s', claim['id'], detail)


def main():
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    path = os.getenv('DATABASE_PATH', '/app/data/screentime.db')
    logger.info('TV expiry worker started')
    while True:
        try:
            # The web app owns initialization and migrations; do not create an empty DB.
            if not Path(path).is_file():
                logger.warning('Waiting for the initialized application database')
            else:
                with closing(models.connect(path)) as db:
                    run_pass(db)
        except Exception:
            # Avoid logging exception contents, which may contain secrets or URLs.
            logger.error('Worker pass failed; will try again on the next pass')
        time.sleep(POLL_SECONDS)


if __name__ == '__main__':
    main()