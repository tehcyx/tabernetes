# Asset Relay

Tabernetes serves Asset Relay at `/` by default. The binary embeds the frontend and starts one
HTTP server on `127.0.0.1:8080`.

```sh
go run ./cmd/tabernetes
```

1. Click **Load release guide** twice. The source changes from **Local server** to **Browser cache**.
2. Check **Share the guide** and open the demo in a fresh browser profile. Check
   **Try a peer on cache miss** in that profile and load the guide. A successful
   WebRTC transfer displays **Browser peer** and leaves **From origin** at zero.
   Another tab in the same profile normally uses the shared cache instead.
3. Close the sharing tab, clear the receiver's cache, and load the guide again to see fallback.
4. After the service worker has installed and cached the UI, reload offline. The cached guide is
   still available. The notes API requires the server.

Peers can request the public guide by digest. The browser verifies its size and SHA-256 before
reading or caching it. Sharing is opt-in and ends when the tab closes. The notes API writes
`relay-notes.json` on the server and returns `Cache-Control: no-store`. To reuse an existing demo
notebook, pass its path with `--relay-data`.

**From origin** counts verified guide payload bytes fetched from the local server or
object store in this page. **Uploaded to peers** counts bytes queued on data channels.
Both exclude the initial page, protocol overhead, signaling, failed downloads and notes.
These counters alone cannot establish overall bandwidth savings. Peer downloads and
uploads are independently opt-in because a direct connection can expose IP addresses.

## Deploy the relay

From this branch on x86-64 Linux with Nix flakes enabled, target an x86-64 Linux host
with systemd, tar, curl and noninteractive sudo over SSH.

```sh
nix run .#deploy -- my-host
ssh -N -L 18080:127.0.0.1:8080 my-host
```

Open <http://127.0.0.1:18080> while the tunnel is running. Deployment copies only
the binary and unit, restarts `tabernetes-relay.service`, and checks the notes API.
The service uses a dynamic user and keeps notes under `/var/lib/tabernetes-relay`.
Set optional `ASSET_BASE` and `STUN_URL` in `/etc/tabernetes-relay.env` on the host
and restart the service after changes.

For an existing site, point the HTTPS reverse proxy at `127.0.0.1:8080`, preserve
the public Host header, allow long polls of at least 10 seconds and protect access
to the shared notebook. Use a dedicated origin since the worker controls the root.
The installer leaves existing proxies and clusters untouched. The old two-argument
command is now `nix run .#deploy-cluster -- <ssh-host> <public-address>`.

## Optional R2 storage

Export the content-addressed object.

```sh
go run ./cmd/tabernetes --export-assets ./public-assets
```

Upload the JSON to a public bucket. Set `Content-Type: application/json` and
`Cache-Control: public, max-age=31536000, immutable`. Configure bucket CORS to allow GET from your
app origin, such as `http://127.0.0.1:8080` for the local demo. Start the server with the public
bucket URL or object prefix.

```sh
go run ./cmd/tabernetes --asset-base https://assets.example.com
```

The browser fetches the guide directly from the bucket if its cache and peers cannot supply it.
The Go server provides the UI, expected digest, signaling, and notes API.

`--listen` sets the server address. Use HTTPS with a reverse proxy that preserves the public Host
header for browsers on other machines. Keep the anonymous demo notebook behind authentication
when exposing it. `--stun` enables optional WebRTC discovery across networks.

## Browser tests

With Python Playwright and Chromium installed, run:

```sh
go build -o ./tabernetes ./cmd/tabernetes
python3 tools/test-relay.py
```

Set `TABERNETES_BINARY` or `CHROMIUM_BINARY` to use existing binaries. The test serves the exported
guide from a local CORS-enabled object server. `RELAY_TEST_MODE=test-channel` exercises browser
transfer and checksum handling with a substitute data channel. `RELAY_TEST_MODE=fallback` checks
HTTP delivery when signaling is deliberately interrupted.
