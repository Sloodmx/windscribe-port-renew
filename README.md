# windscribe-port-renew

Keeps a Windscribe ephemeral port-forward alive and in sync with Gluetun and qBittorrent.

- Renews the Windscribe ephemeral port (matching: external = internal) before it expires (7-day lifetime).
- Pushes the port to Gluetun (`PUT /v1/portforward`) and qBittorrent (`listen_port`, UPnP off).
- Re-applies the port locally every few minutes, so it self-heals after a Gluetun or qBittorrent restart.
- Python stdlib only: runs in `python:3-alpine` with nothing to install.

## Setup

1. Copy `.env.example` to `.env` and fill it in.
2. Put `renew_port.py` in `${WS_RENEW_VOLUME}`.
3. Start with `MODE=check` (read-only), then `MODE=once`, then `MODE=loop`.

```sh
docker compose up -d
docker logs -f ws-port-renew
```

## Environment variables

| Variable | Default | Description |
|---|---|---|
| `WS_AUTH_HASH` | — | Windscribe `session_auth_hash` (required) |
| `MODE` | `check` | `check` (read-only), `once`, `loop` |
| `FORCE_RENEW` | `0` | `1` = force a renewal on the first pass |
| `RENEW_MARGIN_HOURS` | `24` | Renew this long before expiry |
| `RENEW_EVERY_DAYS` | `6` | Fallback interval if expiry can't be read |
| `CHECK_EVERY_HOURS` | `6` | Max interval between Windscribe API calls |
| `LOCAL_POLL_SECONDS` | `300` | Gluetun/qBittorrent sync interval |
| `RETRY_DELAY_MINUTES` | `60` | Back-off after an error |
| `GLUETUN_URL` / `GLUETUN_API_KEY` | — | Gluetun control server |
| `GLUETUN_RESTART` | `0` | `1` = restart the VPN after a port change |
| `QBIT_URL` | — | qBittorrent WebUI |
| `QBIT_API_KEY` | — | qBittorrent >= 5.2.0 API key (replaces user/pass) |
| `QBIT_USER` / `QBIT_PASS` | — | qBittorrent login (older versions) |
| `STATE_PATH` | `/data/state.json` | State file |

## Notes

The Windscribe endpoint (`api.windscribe.com/EphPortForwarding`) is undocumented; requests were captured from the browser and the response is parsed heuristically. Never commit your `.env` — `WS_AUTH_HASH` gives access to your Windscribe account.

## License

See [LICENSE](LICENSE).
