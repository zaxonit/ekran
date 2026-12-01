"""Read OpenChore redemption history; never spend a child's points."""
import requests
from urllib.parse import quote, urlsplit


class OpenChoreError(Exception):
    pass


def get_redemptions(url, token, user_id, mock=False):
    if not user_id or not str(user_id).isdigit():
        raise OpenChoreError('Ask a parent to set your OpenChore user ID first.')
    if mock:
        return [{'id': f'mock-{user_id}-1', 'reward_name': '30 Minutes of TV Time'},
                {'id': f'mock-{user_id}-2', 'reward_name': '15 Minutes Bonus Screen Time'}]
    if not url or not token:
        raise OpenChoreError('OpenChore is not configured yet.')
    parsed = urlsplit(url)
    if parsed.scheme not in ('http', 'https') or not parsed.netloc or parsed.username or parsed.password:
        raise OpenChoreError('The OpenChore URL is invalid.')
    try:
        response = requests.get(f'{url.rstrip("/")}/api/users/{quote(str(user_id), safe="")}/redemptions',
                                headers={'Authorization': f'Bearer {token}', 'Accept': 'application/json'},
                                timeout=(3, 8), allow_redirects=False)
        response.raise_for_status()
        if response.status_code != 200:
            raise OpenChoreError('OpenChore returned an unexpected response.')
        data = response.json()
        if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
            raise OpenChoreError('OpenChore returned an unexpected response.')
        return data
    except (requests.RequestException, ValueError) as exc:
        raise OpenChoreError('Could not reach OpenChore. Please try again later.') from exc