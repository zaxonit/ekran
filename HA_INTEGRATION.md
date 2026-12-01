# Home Assistant TV-off integration

EkranTempo can request that Home Assistant turn off one shared TV or smart plug when an eligible **TV** timer expires. It is disabled by default. This is best-effort control, not a safety mechanism or a guarantee that the device will turn off.

## Setup

1. In Home Assistant, set up the TV or smart plug integration and verify that its `turn_off` action works. Find its entity ID under **Settings → Devices & services → Entities**. Supported IDs are lowercase `media_player.*` and `switch.*`, for example `media_player.living_room_tv` or `switch.tv_power`. EkranTempo controls one configured entity, not one per child.
2. In your Home Assistant user profile, create a **long-lived access token**. Give the account only appropriate access, copy the token securely, and never commit or share it. Rotate it in HA and update EkranTempo if exposed.
3. Ensure the EkranTempo **worker container** can reach the Home Assistant base URL, such as `http://homeassistant.local:8123` or `https://ha.example.org`. Use a trusted endpoint; `localhost` inside a container refers to that container, not the host. Prefer HTTPS with a trusted certificate where traffic crosses an untrusted network. Enter the base URL, not a webhook or service path; HTTP(S) URLs cannot contain credentials, query strings or fragments.
4. Sign in to EkranTempo Admin, enter the HA base URL, long-lived token and TV entity ID, enable Home Assistant control and save. Enabling requires all three valid values. A blank token field retains the existing token; entering a new one replaces it. Disable control in Admin to stop new eligible shutdowns.
5. Run both the web service and the separate worker with the same environment, writable persistent SQLite database and journal directory. In Compose, `ekrantempo` initializes/migrates the database; `worker` uses the same image and data mount. `depends_on` is not a readiness check: the worker loops and retries while the database is missing or not yet initialized. Check logs and test with short TV sessions before relying on the integration.

When `DATABASE_PATH` is unset, the default is `/app/data/ekrantempo.db`; if it is absent and legacy `/app/data/screentime.db` exists, the legacy database is selected automatically. If both exist, the new path wins regardless of modification time. `DATABASE_PATH` overrides this selection and must point both processes to the same persistent database. When upgrading the renamed Compose service, stop both old services and back up the data before removing the old web service or orphan with `docker compose down --remove-orphans`, then deploy; do not delete the data directory. See the main deployment guide for details.

For initial setup or upgrading a database missing these settings, `.env` can seed `HA_URL`, `HA_TOKEN`, `HA_TV_ENTITY_ID`, and `HA_ENABLED=false` (or `true` to initially enable). Each missing setting is seeded individually; changing the environment later does not overwrite values already in SQLite. Use Admin for subsequent changes. Both the HA and OpenChore tokens are stored **in plaintext** in SQLite and may also exist in the environment. Restrict access to `.env`, the data directory, backups, host and processes; do not put real secrets in examples or logs.

## Selection and operation

- Every HTTP start request must explicitly choose `tv` or `ipad`; to change a running selection, pause first and then start with the other screen. Existing timers migrated from older databases default to `ipad`, including timers already running at migration. Choose TV explicitly on a later start if appropriate.
- Requests and the worker settle server-owned timers and daily reset boundaries lazily. The worker polls about every 1.5 seconds, but processing and network time can delay a pass. A running timer may continue across a reset boundary; an expiry is recorded at its calculated time, not necessarily when observed.
- A running TV timer reaching expiry creates a pending TV expiry. An iPad expiry does not create one; pausing or resetting a timer does not itself send an off request. A stopped balance reaching zero does not necessarily create an expiry event.
- At claim time the worker settles all children, then skips an event if another TV timer remains active, a newer TV session has started, the expiry is more than 15 seconds old or in the future, HA settings changed or postdate the expiry, HA is disabled, or the configuration is invalid. Skipped events are final, not deferred until the other child stops.
- If eligible, the worker commits an at-most-once attempt before issuing the HTTP request outside the SQLite write transaction. There is no retry after a failed request or a crash after claiming it. A new TV session or configuration change can occur between the check and the HTTP request, so shared-TV checks are not a guarantee against turning off a newly used TV.

EkranTempo does not turn the TV on, send a five-minute warning/notification, control iPads, publish MQTT or send HA webhooks. Mock OpenChore is a separate reward setting: it neither mocks nor disables HA requests.

## Home Assistant service request

For an eligible event the worker sends at most one authenticated POST, using the entity domain to select the service:

| Entity example | Path appended to HA base URL |
| --- | --- |
| `media_player.living_room_tv` | `/api/services/media_player/turn_off` |
| `switch.tv_power` | `/api/services/switch/turn_off` |

The request uses `Authorization: Bearer <long-lived-access-token>` and JSON such as `{"entity_id":"media_player.living_room_tv"}`; the switch example uses its switch entity instead. Do not copy a real token into documentation or commands. Redirects are disabled; connect and read timeouts are 3 and 5 seconds respectively. A 2xx response records success as an accepted service call, **not proof** of the TV's physical state. Other responses and request errors are recorded as failures; no request is retried.

## Shared TV examples

- If one child expires while another child's TV timer is running, the first expiry is skipped. When the remaining TV timer later expires, its own event may request shutdown if still eligible.
- If both TV timers expire by the same settlement pass, no active TV timer remains, but the older session's event is skipped because a newer TV session exists. The newer event can make one eligible request; stale events or other skip conditions can prevent it.
- If a child starts a newer TV session before an older expiry is claimed, the older expiry is skipped even if the newer session has since paused. An iPad timer does not count as an active TV session. None of these checks can protect a session started after the worker has claimed an expiry.

## Logs, failure and security

The Admin activity log records `timer_expired` and `tv_shutdown_skipped`, `tv_shutdown_attempted`, `tv_shutdown_succeeded` or `tv_shutdown_failed` events, with sanitized skip/failure details; it shows only recent activity. Worker logs report skips, successful or failed requests, database waiting, and pass failures. In Compose, inspect the `worker` service logs as well as `ekrantempo` logs. A crash after the attempt was recorded can leave only an attempted event. The worker retries future passes after an internal error, but does not retry an already claimed shutdown.

Worker or web downtime, database contention, slow requests, clock changes, stale-event skips, HA or network outages, device failure and the check-to-request race can all prevent or misdirect the expected shutdown. A worker restart after an outage skips expiry events older than 15 seconds. Use a trusted network and access controls, secure backups, and manual supervision or an independent safety mechanism where needed; never rely on this integration as guaranteed enforcement.
