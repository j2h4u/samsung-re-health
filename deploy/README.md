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

The user timer runs the sync container every 30 minutes at `:20` and `:50` past each hour in Asia/Almaty, offset from the catalog observer at 03:10. Install the supplied service and timer under `~/.config/systemd/user/` and reload the user manager. Start `samsung-health-sync.service` for the first run and inspect the outcome with `journalctl --user -u samsung-health-sync.service`. Check that a second run fetches only changes before enabling `samsung-health-sync.timer`.

The MCP refresh socket is opt-in. It exposes no command or Docker socket to the container: an MCP request connects to the host Unix socket with no payload, and the fixed bridge asks the user systemd manager to queue `samsung-health-sync.service`. Concurrent requests are coalesced by systemd while that service is queued or running. For this path, MCP receives a read-only bind of only the trigger directory; UID 1000 can connect to the socket, whose mode is 0600. Install the sync job first, then the socket bridge, and only then recreate the MCP container so its bind mount exists:

```sh
install -Dm644 deploy/samsung-health-sync.service ~/.config/systemd/user/samsung-health-sync.service
install -Dm644 deploy/samsung-health-sync.timer ~/.config/systemd/user/samsung-health-sync.timer
install -Dm644 'deploy/samsung-health-refresh@.service' ~/.config/systemd/user/samsung-health-refresh@.service
install -Dm644 deploy/samsung-health-refresh.socket ~/.config/systemd/user/samsung-health-refresh.socket
systemctl --user daemon-reload
systemctl --user start samsung-health-sync.service
```

After confirming the first sync completed, enable the periodic timer and on-demand socket and recreate the MCP service:

```sh
systemctl --user enable --now samsung-health-sync.timer samsung-health-refresh.socket
docker compose up -d --force-recreate samsung-health
```

Use `sync_status` to inspect mirror freshness and per-stream `last_successful_sync_ms` timestamps. Set `refresh: true` to ask the configured socket to queue a run; `refresh_accepted` is true only after the socket acknowledges the request, and does not mean the run completed. `sync_in_progress` reports whether synchronization is running. Host operators can check completion or failure with `journalctl --user -u samsung-health-sync.service`. Check the timer's next run with `systemctl --user list-timers samsung-health-sync.timer`. Disable the socket with `systemctl --user disable --now samsung-health-refresh.socket` to remove the request path. Deployed mode does not enable the standalone direct `sync` tool or its `--allow-sync` option. The sync job retains its existing 512 MiB transfer budget.

The catalog observer runs independently at 03:10 Asia/Almaty. Install and enable it with:

```sh
install -Dm644 deploy/samsung-health-catalog.service ~/.config/systemd/user/samsung-health-catalog.service
install -Dm644 deploy/samsung-health-catalog.timer ~/.config/systemd/user/samsung-health-catalog.timer
systemctl --user daemon-reload
systemctl --user enable --now samsung-health-catalog.timer
```

It reads only `manifest_id`, `schema_revision`, and `manifest_version` from the mirror through host `sqlite3` in read-only mode, then pipes that JSON into the catalog container. The container mounts `/srv/samsung-health/.manifest-catalog/.env` read-only and the shared journal directory read-write; it has no account-token mounts, mirror mount, or exposed port. It needs outbound network access to resolve manifest metadata and uses the already installed local image without pulling. The observer reports metadata and status counts; these do not prove authorization for the health account or confirm data availability. It does not inspect health records or automatically activate catalog entries. Check the timer with `systemctl --user status samsung-health-catalog.timer` and the latest result with `journalctl --user -u samsung-health-catalog.service`. A failed catalog run does not stop the sync timer, which runs every 30 minutes.

The metric registry runs daily at 03:05 Asia/Almaty. It discovers names in the mirror catalog, the member names of Samsung export ZIP and 7z archives in `/srv/health-connect/inbox`, and optional APKs or name lists in `/srv/samsung-health/.manifest-catalog/sources`. It also revisits previously discovered entries and follows parent names advertised by Samsung. Export contents and APK code stay outside the catalog container. The service downloads full XML for new or changed revisions and publishes parsed descriptions to `/srv/samsung-health/.local/share/samsung-health-cloud/metric-registry/registry.json`.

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

The host needs Debian `7zip` (`7za` on PATH) to discover 7z archives; discovery reads the archive listing only and never extracts export records. To compare each local source with a saved registry, run `python3 deploy/metric_registry_sources.py --cache CACHE --archive-dir ARCHIVES --source-dir SOURCES --report-against REGISTRY`. The report lists names missing from the saved registry by source and marks account presence unverified. It does not contact the account or enable synchronization.
