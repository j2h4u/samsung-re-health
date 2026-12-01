# Samsung Health on this host

From the repository root on the `deploy` branch:

For an existing installation, disable the legacy timers and socket as described below before starting the workers.

```sh
install -d -m 0700 /srv/samsung-health/.local/state/samsung-health-cloud/ops-journal \
  /srv/samsung-health/.sync-trigger \
  /srv/samsung-health/.manifest-catalog/{sources,socket,state} \
  /srv/samsung-health/.local/share/samsung-health-cloud/metric-registry
docker compose up -d --build --wait samsung-health
docker compose up -d --wait samsung-sync-worker
docker compose --profile metadata up -d --wait samsung-metadata-worker
```

The Gateway catalog entry uses `http://samsung-health/mcp` on `mcp-private-noauth`; prefix its tool names once with `samsung-health__` (for example, `samsung-health__sync_status`). Persistent state lives in `/srv/samsung-health`, owned by UID/GID 1000 with mode 0700. The MCP container mounts its `.local` subdirectory. The account master file is available to the login and sync services.

MCP, sync, catalog, and metric registry share an operational journal in the dedicated `ops-journal` directory created above. The bind mount requires that directory to exist before starting any of those containers. Inspect recent events locally with:

```sh
docker compose exec -T samsung-health samsung-re-health-journal --component mcp --limit 50
```

Filters include `--since`, `--until`, `--component`, `--event`, `--tool`, `--outcome`, and `--min-duration-ms`; use `--help` for the available choices. Retention defaults to 50,000 events and 14 days. To change it, set `SAMSUNG_HEALTH_JOURNAL_MAX_ROWS` and `SAMSUNG_HEALTH_JOURNAL_MAX_AGE_DAYS` in the Compose environment for all four services; use the same values for every writer.

Both services use the account-verified manifest catalog stored in the cache SQLite database. This includes the measured stress series and its histogram under `com.samsung.shealth.stress` and `com.samsung.shealth.stress.histogram`.

The sync worker runs every 30 minutes at `:20` and `:50` in Asia/Almaty and accepts on-demand refresh requests over the private Unix socket. Use `sync_status` to inspect mirror freshness and per-stream `last_successful_sync_ms` timestamps. Set `refresh: true` to request a run; `refresh_accepted` confirms admission, not completion. `sync_in_progress` reports whether synchronization is running. Inspect the worker with `docker compose logs samsung-sync-worker`. Deployed mode does not enable the standalone direct `sync` tool or its `--allow-sync` option. Each sync retains a 512 MiB transfer budget.

Inspect the active run, last result, last successful run and next slot with
`docker compose --profile sync run --rm samsung-sync sync-status`.
Request a full run with `docker compose --profile sync run --rm samsung-sync sync --all-types`.

The metadata worker runs daily at 03:05 in Asia/Almaty. It asks Samsung for the versions of known schemas and uses the same response to compare the active mirror catalog and find descriptions to update. The worker reports catalog differences before loading full descriptions, so a failed description update leaves the report available. It discovers names from the mirror catalog and optional APKs or name lists in `/srv/samsung-health/.manifest-catalog/sources`, revisits previously discovered entries, and follows new parent names advertised by Samsung. It fetches full descriptions for new or changed schemas and publishes parsed descriptions to `/srv/samsung-health/.local/share/samsung-health-cloud/metric-registry/registry.json`. Catalog observation is diagnostic. Active versions change through the separate catalog publication operation.

Start the sync worker before the metadata services: it keeps SQLite WAL sidecars available to the broker. The offline broker mounts the mirror and approved source directory read-only and has no network access or credentials. It exposes only manifest names and the catalog fields `manifest_id`, `schema_revision`, and `manifest_version` over a private Unix socket. The metadata worker mounts that socket, the review-authorized catalog key, registry, state, and journal; it does not mount the mirror or archives. Compose waits for a successful broker HTTP readiness check before starting the metadata worker. The directories created above must be owned by UID/GID 1000 and have mode 0700. Inspect status with `docker compose --profile metadata ps` and results with `docker compose --profile metadata logs samsung-metadata-worker`. The `catalog` profile keeps the one-shot commands available for explicit maintenance.

At cutover, disable the legacy sync, catalog, and metric registry user timers and the refresh socket before starting the workers:

```sh
systemctl --user disable --now samsung-health-sync.timer samsung-health-catalog.timer \
  samsung-health-metric-registry.timer samsung-health-refresh.socket
```

Wait for any running sync, catalog or registry service to finish before starting
its replacement. Remove the retired user unit files and reload the user manager
after cutover.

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
