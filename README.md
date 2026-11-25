# Hackspace Till server

The meeting point for the hackspace tills. It stores every event once, gives
events a global order, relays them to every till, serves the product catalogue
and offers an admin UI with reports. Tills never wait for it: a sale completes
offline and is synced later.

The specification is `Hackspace Till Server Spec (FastAPI).md`. Its section 2 is
the contract shared with the tills and wins over everything else.

Python 3.12 or newer, FastAPI, SQLite (one file, WAL mode), Jinja2 admin pages.
Packaging and commands use [uv](https://docs.astral.sh/uv/). It runs on Linux,
macOS and Windows; production is Linux.

## Quick start

```sh
export TILL_ADMIN_PASSWORD='choose one'
export TILL_SESSION_SECRET="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
uv run till-server serve
```

On Windows PowerShell, set the variables with `$env:TILL_ADMIN_PASSWORD = '...'`.

The admin UI is at <http://127.0.0.1:8000/admin/>, the health check at
`/healthz`. The database `./till-server.db` is created on first start.

Run the tests:

```sh
uv run pytest
```

## Configuration

All settings are environment variables.

| Variable | Meaning | Default |
| --- | --- | --- |
| `TILL_ADMIN_PASSWORD` | Admin login | none; required by `serve` |
| `TILL_SESSION_SECRET` | Signing key of the admin session cookie; changing it logs everyone out | none; required by `serve` |
| `TILL_DB_PATH` | SQLite file | `./till-server.db` |
| `TILL_BIND` | Host and port to listen on | `127.0.0.1:8000` |
| `TILL_TIMEZONE` | Time zone of the reports | `Europe/Ljubljana` |
| `TILL_WEEK_START` | First day of the report week, as an English weekday name | `monday` |

## Commands

```
till-server serve                                  run the HTTP server
till-server create-device ID NAME LOCATION_ID      register a till, print its token once
till-server rebuild-projections                    recompute balances, names, PINs and voids
till-server export-events [-o FILE]                all events as NDJSON, without PIN hashes
till-server backup TARGET                          copy the database, also while serving
```

Every command except `serve` needs only `TILL_DB_PATH`, and all of them are safe
to run while the server is running. Progress messages go to stderr; stdout
carries only the token (`create-device`) or the events (`export-events`).

## The first location and device

1. Log in at `/admin/` and add a location under **Locations**, for example id
   `kitchen`, name `Kitchen`. Ids are short lowercase slugs.
2. Register the till, either under **Devices** in the admin UI or with the CLI:

   ```sh
   uv run till-server create-device till-kitchen "Kitchen till" kitchen
   ```

   The command prints the device token. It is shown this once and stored only as
   a hash; if it is lost, revoke the device in the admin UI and create a new one.
3. Give the till the server URL and the token. It can check both with
   `GET /v1/device/me`:

   ```sh
   curl -H "Authorization: Bearer <token>" http://127.0.0.1:8000/v1/device/me
   ```

## Deployment

Two rules hold for every setup:

- **One process, one worker.** `serve` starts a single uvicorn worker. Never run
  a second server on the same database: it would break the ordering guarantee
  the tills rely on.
- **No admin UI on the open internet without TLS.** Bind `TILL_BIND` to the VPN
  address (for example `10.8.0.1:8000`), or keep the default `127.0.0.1:8000`
  and put a reverse proxy that terminates TLS in front. The tills talk to `/v1`
  over the VPN; the password and session cookie of `/admin` must never travel
  in clear text over a public network.

### systemd

The units in `deploy/` expect the code in `/opt/till-server`, a system user
`till-server`, the settings in `/etc/till-server/env` and the database in
`/var/lib/till-server` (created by systemd).

```sh
sudo useradd --system --home-dir /var/lib/till-server --shell /usr/sbin/nologin till-server
sudo mkdir -p /opt/till-server /etc/till-server
sudo cp -r pyproject.toml uv.lock README.md src deploy /opt/till-server/
cd /opt/till-server
# Keep the interpreter inside /opt, where the service user can read it.
sudo env UV_PYTHON_INSTALL_DIR=/opt/till-server/python uv sync --locked --no-dev
```

Write `/etc/till-server/env` (owner root, mode 600):

```
TILL_ADMIN_PASSWORD=...
TILL_SESSION_SECRET=...
TILL_BIND=10.8.0.1:8000
```

Install and start (still in `/opt/till-server`):

```sh
sudo cp deploy/till-server.service deploy/till-server-backup.service deploy/till-server-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now till-server.service till-server-backup.timer
curl http://10.8.0.1:8000/healthz
```

CLI commands on the server run as the service user:

```sh
sudo -u till-server env TILL_DB_PATH=/var/lib/till-server/till-server.db \
  /opt/till-server/.venv/bin/till-server create-device till-kitchen "Kitchen till" kitchen
```

The log (`journalctl -u till-server`) has one line per sync request with the
device, the events accepted and returned, and the duration. Payloads and PIN
hashes are never logged. There is no access log for the admin pages; use the
reverse proxy's if you need one.

To upgrade: copy the new `pyproject.toml`, `uv.lock` and `src` over, run the
`uv sync` line again and `sudo systemctl restart till-server`. Schema migrations
run at start.

### Docker

```sh
docker build -t till-server .
docker run -d --name till-server --restart unless-stopped \
  -p 10.8.0.1:8000:8000 -v till-data:/data --env-file till-server.env till-server
```

`till-server.env` holds `TILL_ADMIN_PASSWORD` and `TILL_SESSION_SECRET`. The
image runs as a non-root user (uid 10001), keeps the database in the `/data`
volume and reports its health from `/healthz`. Publish the port on the VPN
address as above, or on `127.0.0.1` behind a TLS reverse proxy; a bare
`-p 8000:8000` exposes it on every interface. Run one container per database.

CLI commands run inside the container:

```sh
docker exec till-server till-server create-device till-kitchen "Kitchen till" kitchen
docker exec till-server till-server backup /data/backups/till-server.db
docker cp till-server:/data/backups/till-server.db .
```

### Coolify

`docker-compose.yaml` is written for Coolify. It builds the Dockerfile, keeps
the database in the named volume `till-data`, and lets Coolify generate the
admin password and the session secret.

1. Push this project to a Git repository Coolify can read.
2. In Coolify: New Resource, the repository, build pack **Docker Compose**.
3. Set the domain of the `till-server` service, for example
   `https://till.example.org`. Coolify's proxy forwards it to port 8000 with TLS.
4. Deploy. The admin password is the value of `SERVICE_PASSWORD_TILLADMIN`
   under Environment Variables; set `TILL_ADMIN_PASSWORD` there to choose your own.
5. Log in at `/admin/`, create a location, then create each till under Devices
   and put its token and the domain as `server_url` into the till's config.

Keep it at one container: no scaling and no rolling update with two instances
on the same volume, because the server relies on being the only writer.

For the nightly backup add a Scheduled Task in Coolify, `30 3 * * *`:

```sh
sh -c 'till-server backup /data/backups/till-server-$(date +%F).db && find /data/backups -name "till-server-*.db" -mtime +30 -delete'
```

That backup is in the same volume as the database, so also copy the volume
off the host, for example with Coolify's volume backup to S3.

Without the compose file, the Dockerfile build pack works too: port 8000, the
two required variables, and a volume (not a host directory, which would belong
to root) mounted at `/data`.

## Backup and restore

`till-server backup TARGET` copies the database with SQLite's online backup. It
is safe while the server runs and gives a consistent single file; the copy is
written as `TARGET.partial` and renamed when complete. Do not copy the live
`.db` file with `cp` instead: without its `-wal` file the copy can be stale or
corrupt.

**Nightly timer.** `till-server-backup.timer` runs `till-server-backup.service`
every night at about 03:30. It writes
`/var/lib/till-server/backups/till-server-YYYY-MM-DD.db` and deletes backups
older than 30 days. Check it with `systemctl list-timers till-server-backup.timer`
and run it by hand with `sudo systemctl start till-server-backup.service`.
The backups are on the same disk as the database, so also copy that directory
to another machine.

**Restore.** The data directory is closed to everyone but the service user, so
the file steps run in one root shell (`sudo sh -c`); a plain `sudo mv` would
leave the `*` to your own shell, which cannot list that directory.

```sh
sudo systemctl stop till-server
# Set the current files aside rather than deleting them, then put the backup in place.
sudo sh -c 'cd /var/lib/till-server \
  && mkdir before-restore \
  && mv till-server.db* before-restore/ \
  && install -o till-server -g till-server -m 600 backups/till-server-2026-11-24.db till-server.db'
sudo systemctl start till-server
curl http://10.8.0.1:8000/healthz
```

The `mv` must take the `till-server.db-wal` and `till-server.db-shm` files along
(the `*` does that): a leftover WAL file from the old database must not meet the
restored one.

What a restore means for the tills:

- Events a till pushed after the backup are not lost. The till's next push gets
  `409 seq_gap` with the sequence number the server expects, and the till sends
  everything from there again.
- Those events get new `server_seq` numbers. A till that had already pulled past
  the restored head would skip them, so set the pull cursor of every till back
  to 0 after a restore. Pulling again is harmless: known events are recognised
  by their id.
- Events made in the admin UI after the backup (top-ups, adjustments, cleared
  PINs) exist only on the tills that pulled them. Enter them again on the
  server, and set up such a till's local store afresh from the server, or it
  will count them twice.

## Rebuilding projections

Balances, account names, PIN state and voids are projections, derived from the
`events` table and updated in the same transaction as every insert.

```sh
uv run till-server rebuild-projections
```

recomputes them from the events alone, in one transaction, and gives the same
rows. It is needed only if the projection tables were damaged or edited by
hand, or after a change to the projection code.

## Exporting events

```sh
uv run till-server export-events -o events.ndjson
```

writes one JSON object per line in `server_seq` order: the event envelope plus
`server_seq` and `received_at`. Every `pin_hash` is written as `null`, so the
export is not a backup; use `backup` for that. Without `-o` the events go to
stdout.

## The `contract/` folder

`contract/` holds JSON fixtures for section 2 of the spec: valid events of every
type, invalid events with the reason each is rejected, an event set with its
expected projection, and bank reference check digits. `contract/README.md`
describes each file and the rules it pins down.

This project owns the fixtures and tests itself against them
(`tests/test_contract.py`). The till project copies the folder in unchanged and
runs its own validation, projection and reference code against the same files,
so both sides provably agree on the contract. When the contract changes, change
the fixtures here first, then copy them to the till.

## Layout

```
src/till_server/   config, db and migrations, events, ledger, projections,
                   catalogue, api (/v1), admin (pages, reports), cli
contract/          fixtures shared with the till
deploy/            systemd service, backup service and timer
tests/             pytest suite; every test uses its own temporary database
```
