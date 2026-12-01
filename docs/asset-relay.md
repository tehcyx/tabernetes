# Asset Relay

Tabernetes serves Asset Relay at `/` by default. The binary embeds the frontend and starts one
HTTP server on `127.0.0.1:8080`.

```sh
go run ./cmd/tabernetes
```

1. Click **Load release guide** twice. The source changes from **Local server** to **Browser cache**.
2. Enable sharing and open the demo in a fresh browser profile. If a direct WebRTC connection is
   available, the second browser reports **Browser peer**.
3. Close the sharing tab, clear the receiver's cache, and load the guide again to see fallback.
4. After the service worker has installed and cached the UI, reload offline. The cached guide is
   still available. The notes API requires the server.

Peers can request the public guide by digest. The browser verifies its size and SHA-256 before
reading or caching it. Sharing is opt-in and ends when the tab closes. The notes API writes
`relay-notes.json` on the server and returns `Cache-Control: no-store`. To reuse an existing demo
notebook, pass its path with `--relay-data`.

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
HTTP delivery in an environment where native ICE cannot connect.

## Bandwidth benchmark

The [reproducible bandwidth benchmark](asset-relay-benchmark.md) extends the browser harness
with cached HTTP, public-object storage, native WebRTC, and explicitly simulated peer
workloads. It varies asset size, visitor count/concurrency, sharing availability, and churn;
records source bytes, signaling, object requests, latency, peer upload, and Go-process
resources; and writes raw JSON plus a self-contained HTML dashboard.

After installing the documented benchmark requirements:

```sh
go build -o bin/relay-bench-server ./cmd/relay-bench-server
python tools/test-relay.py --benchmark --profile smoke --output benchmark-results/smoke
```

Native peer failures remain native HTTP-fallback results. The simulated transport and the
local R2-compatible object fixture are labeled separately from native WebRTC and real
Cloudflare R2 measurements. See the benchmark guide for the accounting boundaries and
local reproduction commands.
