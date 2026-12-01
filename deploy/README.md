# Samsung Health on this host

From the repository root on the `deploy` branch:

```sh
install -d -m 0700 /srv/samsung-health/.local/state/samsung-health-cloud/ops-journal
docker compose up -d --build --wait samsung-health
```

The Gateway catalog entry uses `http://samsung-health/mcp` on `mcp-private-noauth`; prefix its tool names once with `samsung-health__` (for example, `samsung-health__sync_status`). Persistent state lives in `/srv/samsung-health`, owned by UID/GID 1000 with mode 0700. The MCP container mounts its `.local` subdirectory. The account master file is available to the login and sync services.

MCP, sync, catalog, and metric registry share an operational journal in the dedicated `ops-journal` directory created above. The bind mount requires that directory to exist before starting any of those containers. Inspect recent events locally with:

```sh
docker compose exec -T samsung-health samsung-re-health-journal --component mcp --limit 50
```

Filters include `--since`, `--until`, `--component`, `--event`, `--tool`, `--outcome`, and `--min-duration-ms`; use `--help` for the available choices. Retention defaults to 50,000 events and 14 days. To change it, set `SAMSUNG_HEALTH_JOURNAL_MAX_ROWS` and `SAMSUNG_HEALTH_JOURNAL_MAX_AGE_DAYS` in the Compose environment for all four services; use the same values for every writer.

Both services use the account-verified manifest catalog stored in the cache SQLite database. This includes the measured stress series and its histogram under `com.samsung.shealth.stress` and `com.samsung.shealth.stress.histogram`.

The persistent `samsung-sync-worker` handles scheduled and manual sync requests. It runs at :20 and :50 Asia/Almaty, uses a 512 MiB budget and a 20-minute hard timeout, and resumes interrupted work from saved checkpoints. The private socket and durable schedule state share `/srv/samsung-health/.sync-trigger` (owned by UID 1000, mode 0700).

To switch from the old host timer and socket, first disable both sources and drain the existing sync before starting the worker:

```sh
systemctl --user disable --now samsung-health-sync.timer samsung-health-refresh.socket
systemctl --user stop 'samsung-health-refresh@*.service'
systemctl --user is-active samsung-health-sync.service
```

Wait until the last command reports inactive; do not stop an active sync. Then build the image, create the private directory if needed, and start the worker before recreating MCP:

```sh
install -d -m 0700 /srv/samsung-health/.sync-trigger
docker compose build samsung-health
docker compose up -d samsung-sync-worker
docker compose up -d --force-recreate samsung-health
```

`sync_status` reads the mirror even if the worker is unavailable; `refresh: true` asks the worker to accept a run. Acceptance does not mean completion. To inspect the worker's current run, last result, last successful run, and next scheduled time, run `docker compose --profile sync run --rm samsung-sync sync-status`. To request a full sync, run `docker compose --profile sync run --rm samsung-sync sync --all-types --max-download-mib 512`. Worker-managed requests reject incompatible options. Standalone CLI operations without the socket setting retain their existing behavior.

The catalog observer runs independently at 03:10 Asia/Almaty. Install and enable it with:

```sh
install -Dm644 deploy/samsung-health-catalog.service ~/.config/systemd/user/samsung-health-catalog.service
install -Dm644 deploy/samsung-health-catalog.timer ~/.config/systemd/user/samsung-health-catalog.timer
systemctl --user daemon-reload
systemctl --user enable --now samsung-health-catalog.timer
```

It reads only `manifest_id`, `schema_revision`, and `manifest_version` from the mirror through the host's Python standard library in read-only mode, then pipes that JSON into the catalog container. The container mounts `/srv/samsung-health/.manifest-catalog/.env` read-only and the shared journal directory read-write; it has no account-token mounts, mirror mount, or exposed port. It needs outbound network access to resolve manifest metadata and uses the already installed local image without pulling. The observer reports metadata and status counts; these do not prove authorization for the health account or confirm data availability. It does not inspect health records or automatically activate catalog entries. Check the timer with `systemctl --user status samsung-health-catalog.timer` and the latest result with `journalctl --user -u samsung-health-catalog.service`. A failed catalog run does not stop the sync timer, which runs every 30 minutes.

The metric registry runs daily at 03:05 Asia/Almaty. It discovers names in the mirror catalog and in optional APKs or name lists in `/srv/samsung-health/.manifest-catalog/sources`. It also revisits previously discovered entries and follows parent names advertised by Samsung. Samsung export archives are checked on demand. The service downloads full XML for new or changed revisions and publishes parsed descriptions to `/srv/samsung-health/.local/share/samsung-health-cloud/metric-registry/registry.json`.

```sh
install -d -m 0700 /srv/samsung-health/.manifest-catalog/sources \
  /srv/samsung-health/.local/share/samsung-health-cloud/metric-registry
install -Dm644 deploy/samsung-health-metric-registry.service ~/.config/systemd/user/samsung-health-metric-registry.service
install -Dm644 deploy/samsung-health-metric-registry.timer ~/.config/systemd/user/samsung-health-metric-registry.timer
systemctl --user daemon-reload
systemctl --user start samsung-health-metric-registry.service
systemctl --user enable --now samsung-health-metric-registry.timer
```

Check the latest refresh with `journalctl --user -u samsung-health-metric-registry.service`. The registry records what Samsung advertises for discovered names. Account data coverage and stream activation have their own checks.

The first sync of each data type downloads a snapshot and records Samsung's checkpoint. An existing mirror goes through this step once because the previous sync did not store cloud checkpoints. Later runs fetch updates and deletions since the last saved checkpoint. Each run has a 512 MiB budget for transferred response bodies. If a run reaches the budget, a later run can continue from the last committed checkpoint.

To start a temporary login session, place a certificate for the LAN IP and its key at `/srv/samsung-health/.novnc-tls/{cert,key}.pem`. Set `SAMSUNG_VNC_PASSWORD` to a fresh eight-character password and run:

```sh
docker compose --profile login up -d --build --force-recreate samsung-login
```

Open `https://127.0.0.1:6080/vnc.html` from the LAN. For a self-signed certificate, verify its SHA-256 fingerprint before accepting it. The 15-minute Samsung session begins after the first authenticated VNC connection. Complete Samsung sign-in in the displayed Chromium window and confirm the browser's external application dialog if it appears. The login service completes the callback exchange and exits.

A local validation failure leaves the callback available in the private account directory. Retry within the same session with `docker compose --profile sync run --rm samsung-sync auth-complete`. A callback is consumed before the request to Samsung and cannot be replayed by the CLI after that point.

```sh
docker compose --profile login rm -s -f samsung-login
docker compose --profile sync run --rm samsung-sync init
```

To check one mobile export against a saved registry, run:

```sh
python3 deploy/metric_registry_sources.py --cache CACHE --source-dir SOURCES \
    --archive EXPORT.7z --report-against REGISTRY
```

The command reads the member names from the selected ZIP or 7z. Reading 7z listings requires `7zz` or `7za` on PATH. The report lists names missing from the saved registry by source and marks account presence unverified. To include confirmed names in future registry refreshes, place them in a `.txt` file in the registry source directory, one manifest name per line.
