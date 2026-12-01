"""One-shot Home Assistant TV shutdown; never include credentials in errors."""
import re
from urllib.parse import urlsplit

import requests


def valid_url(url):
    try:
        if not url or any(c.isspace() or ord(c) < 32 for c in url) or '\\' in url:
            return False
        parsed = urlsplit(url)
        return (parsed.scheme in ('http', 'https') and bool(parsed.hostname)
                and parsed.username is None and parsed.password is None
                and not parsed.query and not parsed.fragment
                and (parsed.port is None or 1 <= parsed.port <= 65535))
    except ValueError:
        return False


def valid_entity_id(entity_id):
    return bool(re.fullmatch(r'(?:media_player|switch)\.[a-z0-9_]+', entity_id))


def valid_token(token):
    return bool(token) and all(33 <= ord(c) <= 126 for c in token)


def turn_off(url, token, entity_id):
    """Return a sanitized result; perform at most one HTTP request, without redirects."""
    if not valid_url(url) or not valid_entity_id(entity_id) or not valid_token(token):
        return False, 'invalid configuration'
    domain = entity_id.split('.', 1)[0]
    try:
        response = requests.post(f'{url.rstrip("/")}/api/services/{domain}/turn_off',
                                 headers={'Authorization': f'Bearer {token}', 'Accept': 'application/json'},
                                 json={'entity_id': entity_id}, timeout=(3, 5), allow_redirects=False)
        if 200 <= response.status_code < 300:
            return True, 'success'
        return False, f'HTTP {response.status_code}'
    except requests.RequestException:
        return False, 'request failed'