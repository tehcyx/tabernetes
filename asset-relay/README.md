# Asset Relay

One Node.js 22+ process serves the demo. It needs no npm dependencies, external accounts, or build step.

```sh
node asset-relay/asset-relay.cjs
```

Open [http://127.0.0.1:8080](http://127.0.0.1:8080). The anonymous sample notebook lives in a JSON file on the server. The service worker caches the public UI shell for offline visits. The atlas uses a separate browser cache. The API and signaling routes have `Cache-Control: no-store` and bypass the service worker.

## Try it

1. Click **Load atlas** twice. The source changes from **Local server** to **Browser cache**.
2. Enable sharing and open the demo in a fresh browser profile or private window. Load the atlas there. If a direct WebRTC connection is available, the source is **Browser peer**. Tabs that share browser storage normally hit their local cache first.
3. Close the sharing tab, clear the receiver’s asset cache, and load the atlas again to see fallback delivery.
4. Load an atlas and then go offline in that browser. After the service worker has installed, reload and load the atlas again. The notes API requires the server.

Peers can request only the published atlas. The app verifies its size and SHA-256 before accepting it. Sharing is opt-in and scoped to the open tab. Signaling runs on the app server, and WebRTC carries the asset. The demo defaults to local peer discovery. Set `STUN_URL` for discovery across networks, such as `stun:your-stun-host:3478`. If a direct connection cannot be established, the app downloads the asset from its configured source.

## Optional R2 storage

Export the content-addressed file from the project root.

```sh
EXPORT_ASSETS=asset-relay/public-assets node asset-relay/asset-relay.cjs
```

Upload the resulting JSON to a public R2 bucket. Set its `Content-Type` to `application/json` and its `Cache-Control` to `public, max-age=31536000, immutable`. Configure CORS to allow GET from your app origin. For the default demo it is `http://127.0.0.1:8080`.

Start the app with your bucket URL or object prefix.

```sh
ASSET_BASE=https://assets.example.com node asset-relay/asset-relay.cjs
```

The browser fetches the atlas directly from that URL on a cache and peer miss. In this mode, the application still serves the UI bootstrap, handles signaling, and owns the notes API. The public bucket holds only the versioned asset. Use an R2 development URL for experiments or your bucket's custom domain for production asset delivery.

## Configuration

| Setting | Default | Purpose |
|---|---|---|
| `PORT` | `8080` | HTTP port |
| `HOST` | `127.0.0.1` | Listen address |
| `DATA_FILE` | `asset-relay/relay-notes.json` | Server-side note file |
| `ASSET_BASE` | Local server | Public object URL prefix |
| `STUN_URL` | Unset | Optional ICE discovery server |
| `PUBLIC_HOST` | Incoming Host header | Expected public host and optional port for same-origin POSTs |

The demo listens on loopback by default. Serving it to another machine requires HTTPS for browser features and an intentional authentication boundary for the anonymous notes API.

## Browser tests

With Python Playwright and Chromium installed, run `python3 asset-relay/smoke_test.py` from the repo root. Set `CHROMIUM_BINARY` to run against an existing Chromium executable. The object-storage test uses a second local HTTP server with CORS.

Native WebRTC is the default test mode. If Chromium cannot gather usable ICE candidates in your test environment, `RELAY_TEST_MODE=test-channel` exercises the real signaling API and browser transfer handling over a test-only BroadcastChannel. `RELAY_TEST_MODE=fallback` checks HTTP fallback where native peer connections are unavailable.
