# EkranTempo

A Flask application for family screen-time allowances. The server keeps authoritative timers in SQLite; children unlock their profiles with a PIN, and parents manage allowances, rewards and settings in the admin interface. The default profiles are Gabriela and Hanna.

## Docker Compose

Prerequisites: Docker with the Compose plugin, and network access to OpenChore for live rewards and to Home Assistant for optional TV control.

1. Copy `.env.example` to `.env`, restrict its permissions, and edit it:

   ```sh
   cp .env.example .env
   chmod 600 .env
   ```

   Set `SECRET_KEY` to a long, unique random value (for example, generate one with `openssl rand -hex 32`); choose two distinct admin usernames, strong passwords, and two four-digit child PINs. The example credentials are placeholders, not safe defaults. Keep the secret key stable across restarts; changing it invalidates existing sessions.
2. Create the persistent host directory and allow container UID/GID `10001:10001` to write it. For a standard rootful Docker installation, one option is:

   ```sh
   mkdir -p data
   sudo chown 10001:10001 data
   chmod 700 data
   ```

   Adapt ownership or ACLs for rootless Docker, user-namespace remapping, or host backup access. The directory must be writable by the mapped container user. Protect it from other host users.
3. Start both services:

   ```sh
   docker compose up -d --build
   ```

   Open `http://HOST:5055/` from a trusted device and use `/admin/login` for administration. `HOST` is the Docker host's reachable address, not `localhost` on another device. Compose publishes the host `PORT` (default `5055`) to container port `5055`; it normally binds all host interfaces, so restrict access with a firewall or an HTTPS reverse proxy. Compose reads `.env` for interpolation; an exported shell `PORT` can override it.

Compose runs Gunicorn in `ekrantempo` and `python worker.py` in a separate `worker` process from the same `ekrantempo:local` image, with the same `.env` and `./data` mount. When `DATABASE_PATH` is unset, the database defaults to `/app/data/ekrantempo.db`; if that file is absent and the legacy `/app/data/screentime.db` exists, the legacy database is selected automatically. If both files exist, `/app/data/ekrantempo.db` wins, regardless of modification time. Setting `DATABASE_PATH` overrides this selection. The web app initializes and migrates the selected database; `depends_on` starts the web container first but does not wait for readiness, so the worker keeps polling until the database is ready. Both processes must use the same `DATABASE_PATH` and the same writable, persistent database and journal directory. Use local storage with reliable SQLite locking, not separate files or an unsuitable network filesystem. SQLite connections enable foreign keys and use a 15-second busy timeout; writes are serialized.

The `./docs:/app/docs` bind mount overrides the image's bundled documentation. To back up, stop **both** services and securely copy the entire data directory, including any SQLite journal files; test restoration before relying on a backup. Backups contain sensitive data.

When upgrading from the old `screentime` Compose service, stop both the old web service and worker using the old Compose configuration before updating, and back up the data directory as above. If the configuration has already been updated, explicitly stop the old web container as well as the worker before backing up. The service rename can leave the old web container as an orphan, potentially still running against the same database or occupying the port. After the backup and updating the configuration, remove the stopped old service and other Compose orphans before starting the new services:

```sh
docker compose down --remove-orphans
docker compose up -d --build
```

Do not delete `data`: it is a host bind mount and this command does not remove it. The existing legacy database remains in place and is selected automatically when the new database file is absent. If both database files exist, check which contains the intended data before deployment; use `DATABASE_PATH` to select explicitly if needed. For later updates, back up as above and repeat `docker compose up -d --build`.

## Configuration and persistence

| Variable | Default | Purpose |
| --- | --- | --- |
| `SECRET_KEY` | none | Required Flask session signing secret; set a long random value. |
| `ADMIN1_USER`, `ADMIN1_PASS`, `ADMIN2_USER`, `ADMIN2_PASS` | empty | Initial two distinct admin accounts and passwords. |
| `CHILD1_PIN`, `CHILD2_PIN` | empty | Initial four-digit PINs for Gabriela and Hanna. |
| `TZ` | `UTC` | Initial IANA timezone, e.g. `Europe/London`. |
| `RESET_TIME` | `00:00` | Initial local daily reset time, `HH:MM`. |
| `ROLLOVER` | `false` | Initial setting; only `true` enables carrying unused time forward. |
| `MOCK_OPENCHORE` | `true` | Initial mock mode; only `true` enables it. |
| `OPENCHORE_URL`, `OPENCHORE_API_TOKEN` | empty | Initial OpenChore base URL and bearer token. |
| `HA_URL`, `HA_TOKEN`, `HA_TV_ENTITY_ID` | empty | Initial Home Assistant base URL, long-lived access token, and `media_player` or `switch` entity. |
| `HA_ENABLED` | `false` | Initial Home Assistant TV-off setting; only `true` enables it. |
| `COOKIE_SECURE` | `false` | Set to `true` when the browser accesses the app over HTTPS only. |
| `PORT` | `5055` | Compose host port; also the standalone Flask development server port. Gunicorn always listens on container port 5055. |
| `DATABASE_PATH` | `/app/data/ekrantempo.db`, or existing legacy `/app/data/screentime.db` if the new file is absent | Overrides automatic SQLite path selection; in Docker, ensure the chosen path is persistent and writable. |

Credentials are **seeds**, used only when the corresponding admin or child table has no records. Existing installations do not need the original seed credentials to start; changing environment credentials later does not change existing accounts or PINs. The admin interface can change child PINs; it does not offer an admin-password editor. Setting defaults, including HA settings introduced on upgrade, are inserted only when each individual setting is missing: subsequent admin edits persist in SQLite and environment changes do not overwrite them. Configure existing HA values in Admin; leaving its token field blank retains the saved token. `SECRET_KEY` and `COOKIE_SECURE`, by contrast, are read at startup. Even with an existing database, startup validates the environment's `TZ` and `RESET_TIME`, so keep those values valid.

Daily periods use the configured local timezone and reset time. Settlement and reset are lazy: relevant requests and the worker's approximately 1.5-second polling settle elapsed time, not an exact deadline scheduler. A running timer can continue into the next period, and rollover carries remaining time when enabled. Settings changes first settle timers under the old settings, then rebase the current period under the new settings without resetting consumption or adjustments; changing timezone or reset time near a boundary, or around daylight-saving transitions, can shift or skip apparent boundaries. Review balances and logs after such changes; test unusual DST reset times before relying on them.

## OpenChore rewards

In Admin, set each child's **numeric** OpenChore user ID and add mappings from reward names to positive screen-time minutes. Mock mode is on initially: it returns two fixed redemption IDs per user, named `30 Minutes of TV Time` and `15 Minutes Bonus Screen Time`. Each mapped mock redemption is credited only once per child/user ID, not on every check; mock and live IDs have separate namespaces. No mappings are created automatically. Use distinct OpenChore user IDs: claim IDs are globally deduplicated, not scoped to the child.

For live rewards, configure the base URL and token in Admin, disable mock mode, and save. Use an admin-approved, trusted URL only: the app makes outbound requests to it and sends the bearer token. The app reads `GET /api/users/{id}/redemptions` and expects a JSON array containing `id` and `reward_name`; it matches names case-insensitively, **not reward IDs**, to mappings. It does not redeem rewards or spend points. OpenChore exposes only the most recent 50 redemptions through this history endpoint; older entries may be missed. The first check can credit matching historical redemptions, including ones from before setup. Check history and mappings before enabling live mode. Deleting a redemption or mapping later does not retract time already credited; use an admin adjustment if needed. The UI lists only recent activity and claims.

## Security and operations

- Run a dedicated instance for your household on a trusted network; avoid exposing it directly to the internet. Use HTTPS through a trusted reverse proxy and set `COOKIE_SECURE=true` when HTTPS is in place. Restrict network and admin access; child PINs are short and unsuitable as strong authentication.
- The OpenChore and Home Assistant API tokens are stored **in plaintext in local SQLite** and may also appear in the initial environment. Protect `data`, `.env`, backups, and host/process access. Never commit secrets; `.gitignore` is not a substitute for access controls. Use trusted HA URLs and HTTPS where appropriate; the worker sends the HA bearer token to that URL.
- Compose uses the shared SELinux `:z` label for `data` because both containers need it. The documentation mount uses private `:Z`; these options relabel host directories, so adapt them to your host and sharing requirements.
- The app checks CSRF on state-changing requests, uses session authorization and limits repeated login failures. The container runs as UID/GID 10001; the bind-mounted data directory must stay writable.
- For a local Python development run, install `requirements.txt` in a virtual environment, set the same environment variables and a writable `DATABASE_PATH`, then run `python app.py` and, in a separate process with the same environment and database, `python worker.py`. The built-in Flask server is for development only; the image runs the `app:create_app()` Gunicorn factory.

## Home Assistant

Each HTTP timer start requires an explicit `tv` or `ipad` selection. Pause before changing screens; existing timers migrate with `ipad` as their default. A TV expiry can trigger one Home Assistant turn-off POST if enabled and eligible; iPad expiry, pause and reset do not send a TV-off request. At claim time the worker skips shutdown if another TV timer is running or a newer TV session exists. This check is not atomic with the later network request.

The worker skips expiries more than 15 seconds old, does not retry shutdown requests, and cannot guarantee that a TV turns off during crashes, outages, races, or HA/device failures. It does not turn TVs on or send five-minute notifications. Mock OpenChore controls only rewards and does not mock or disable Home Assistant. For setup, service calls, logs and limitations, see [HA_INTEGRATION.md](HA_INTEGRATION.md), also mirrored at [docs/HA_INTEGRATION.md](docs/HA_INTEGRATION.md).