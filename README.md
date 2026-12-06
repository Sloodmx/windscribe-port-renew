# windscribe-port-renew

Keeps a Windscribe ephemeral port-forward alive and in sync with Gluetun and qBittorrent.

- Renews the Windscribe ephemeral port (matching: external = internal) before it expires (7-day lifetime).
- Pushes the port to Gluetun (`PUT /v1/portforward`) and qBittorrent (`listen_port`, UPnP off).
- Re-applies the port locally every few minutes, so it self-heals after a Gluetun or qBittorrent restart.
- Small web UI: current port, countdowns to expiry and renewal, sync status, and settings.
- Python stdlib only: runs in `python:3-alpine` with nothing to install.

## Getting `WS_AUTH_HASH`

The script uses your Windscribe web session, so it needs the session auth hash of a logged-in windscribe.com session.

1. Open a **private / incognito window** and log in at https://windscribe.com.
2. Open the developer tools (F12) and go to the **Network** tab.
3. Open the Port Forwarding page of your account (ephemeral port section) and find a request to `api.windscribe.com/EphPortForwarding`.
4. Copy the value after `Bearer ` in its `Authorization` header. It is also sent as `session_auth_hash` in the body of POST / DELETE requests, and you can find the same value in the site's cookies (Application / Storage tab).
5. Close the private window **without logging out**. Logging out invalidates the session and the hash stops working.

Why a private window: the session stays separate from your everyday browser, so logging out or clearing cookies there won't break the script. Treat the hash like a password; it gives access to your Windscribe account. If the script starts failing with an auth error, repeat these steps to get a new hash.

## Setup

A multi-arch image (amd64, arm64) is published to `ghcr.io/sloodmx/windscribe-port-renew`.

### Docker Compose

`docker-compose.yml`:

```yaml
services:
  windscribe-port-renew:
    image: ghcr.io/sloodmx/windscribe-port-renew:latest
    container_name: windscribe-port-renew
    restart: unless-stopped
    ports:
      - "8787:8787"                # web UI
    volumes:
      - ./data:/data
    environment:
      - MODE=check                   # check -> once -> loop
      - WS_AUTH_HASH=${WS_AUTH_HASH}
      - GLUETUN_URL=${GLUETUN_URL}
      - GLUETUN_API_KEY=${GLUETUN_API_KEY}
      - QBIT_URL=${QBIT_URL}
      - QBIT_API_KEY=${QBIT_API_KEY}
      - WEBUI_PASSWORD=${WEBUI_PASSWORD}
      - TZ=${TZ:-UTC}
```

`.env` (next to `docker-compose.yml`):

```env
WS_AUTH_HASH=your_session_auth_hash
GLUETUN_URL=http://gluetun:8000
GLUETUN_API_KEY=your_gluetun_api_key
QBIT_URL=http://gluetun:8080
QBIT_API_KEY=your_qbittorrent_api_key
WEBUI_PASSWORD=choose_a_password
TZ=UTC
```

`gluetun` only resolves if this container shares a Docker network with Gluetun (same Compose project, or a shared external network). Otherwise use the host IP and published ports, e.g. `http://<host-ip>:8000`.

Then:

```sh
docker compose up -d
docker logs -f windscribe-port-renew
```

Start with `MODE=check` (read-only), then `once`, then `loop`. You can also switch the mode from the web UI.

### Without Compose

```sh
docker run -d --name windscribe-port-renew --restart unless-stopped \
  -p 8787:8787 -v ./data:/data --env-file .env -e MODE=loop \
  ghcr.io/sloodmx/windscribe-port-renew:latest
```

Tags: `latest` (main branch), `X.Y.Z` (git tags `vX.Y.Z`), `sha-<commit>`.

## Web UI

Open `http://<host>:8787`. It shows the forwarded port, time until it expires and until the next renewal, the Gluetun / qBittorrent sync status and a recent log. Every setting below can also be edited there.

- Settings saved in the UI are stored in `/data/config.json` and take priority over environment variables.
- Secrets (auth hash, API keys, password) are never sent back to the browser; leave a field empty to keep its value.
- Set `WEBUI_PASSWORD` to require a password (HTTP Basic, any username). Don't expose the UI to the internet.
- With the UI enabled, `MODE=check` keeps running in read-only mode, so you can watch the status before switching to `loop`.

## Environment variables

| Variable | Default | Description |
|---|---|---|
| `WS_AUTH_HASH` | | Windscribe `session_auth_hash` (required) |
| `MODE` | `check` | `check` (read-only), `once`, `loop` |
| `FORCE_RENEW` | `0` | `1` = force a renewal on the first pass |
| `RENEW_MARGIN_HOURS` | `24` | Renew this long before expiry |
| `RENEW_EVERY_DAYS` | `6` | Fallback interval if expiry can't be read |
| `CHECK_EVERY_HOURS` | `6` | Max interval between Windscribe API calls |
| `LOCAL_POLL_SECONDS` | `300` | Gluetun/qBittorrent sync interval |
| `RETRY_DELAY_MINUTES` | `60` | Back-off after an error |
| `GLUETUN_URL` / `GLUETUN_API_KEY` | | Gluetun control server |
| `GLUETUN_RESTART` | `0` | `1` = restart the VPN after a port change |
| `QBIT_URL` | | qBittorrent WebUI |
| `QBIT_API_KEY` | | qBittorrent >= 5.2.0 API key (replaces user/pass) |
| `QBIT_USER` / `QBIT_PASS` | | qBittorrent login (older versions) |
| `STATE_PATH` | `/data/state.json` | State file |
| `CONFIG_PATH` | `/data/config.json` | Settings saved from the UI |
| `WEBUI_PORT` | `8787` | Web UI port, `0` to disable |
| `WEBUI_PASSWORD` | | Web UI password (recommended) |

## Notes

The Windscribe endpoint (`api.windscribe.com/EphPortForwarding`) is undocumented; requests were captured from the browser and the response is parsed heuristically. Never commit your `.env`: `WS_AUTH_HASH` gives access to your Windscribe account.

## License

See [LICENSE](LICENSE).
