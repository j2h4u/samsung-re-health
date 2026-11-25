# Samsung Health on this host

From the repository root on the `deploy` branch:

```sh
docker compose up -d --build --wait samsung-health
```

The Gateway catalog entry uses `http://samsung-health/mcp` on `mcp-private-noauth`. Persistent state lives in `/srv/samsung-health`, owned by UID/GID 1000 with mode 0700.

To start a temporary login session, set `SAMSUNG_VNC_PASSWORD` to a fresh eight-character password and run:

```sh
docker compose --profile login up -d --build --force-recreate samsung-login
```

Open `http://127.0.0.1:6080/vnc.html` from the LAN and complete Samsung sign-in in the displayed Chromium window. Confirm the browser's external application dialog if it appears. The pending login expires after 15 minutes.

```sh
docker compose exec samsung-health samsung-re-health auth-complete
docker compose --profile login rm -s -f samsung-login
docker compose exec samsung-health samsung-re-health init
```
