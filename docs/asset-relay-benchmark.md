# Reproducible Asset Relay bandwidth benchmark

Run the benchmark through `tools/test-relay.py --benchmark`. It compares independent cold
visitors and repeat loads against the [Asset Relay architecture](asset-relay.md), preserving
the application's signaling, transfer deadlines, SHA-256 checks, and fallback behavior.
The benchmark starts temporary loopback servers and writes raw JSON plus an offline HTML
dashboard. It does not create cloud resources, upload objects, or deploy the application.

The implementation is based on `asset-relay-demo` commit
`2383e164b450ad4e4f372bef5d6dbec5192819cd`. Record the revision and any local changes when
comparing later runs; the report includes the actual checkout revision and dirty status.

## Install and build

Run these commands from the repository root. Use Go **1.26.10**, matching `go.mod`, and a
Python 3.10 or newer. The benchmark was exercised with Python 3.12. The pinned
Python requirements are Playwright 1.62.0 and psutil 7.2.2.

```sh
go version
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r tools/requirements-benchmark.txt
python -m playwright install chromium
mkdir -p bin
go build -o bin/relay-bench-server ./cmd/relay-bench-server
```

If a suitable Chromium installation already exists, skip the browser download and select
it with `CHROMIUM_BINARY=/absolute/path/to/chromium` or the `--chromium-binary` argument.
`RELAY_BENCH_BINARY` or `--server-binary` selects a different fixture executable.
The HTTP-only accounting driver described below requires no running Chromium.

The fixture imports the real relay package. `HandlerWithAsset` supplies an exact-size JSON
object without editing the embedded production guide or changing the browser algorithm.
The fixture accepts loopback listening addresses only. The normal production command and
default embedded asset remain available independently.

## Start with the smoke workload

```sh
python tools/test-relay.py --benchmark --profile smoke --dry-run
python tools/test-relay.py --benchmark --profile smoke --output benchmark-results/smoke
```

The default smoke profile has one 16 KiB asset, four visitors, concurrency one, two loads
per visitor, one trial, sharing probability one, and no churn. It creates six scenarios:
two conventional HTTP references, native peers with local and object fallback, and simulated
peers with local and object fallback.

Open `benchmark-results/smoke/index.html` directly in a browser. It is self-contained and
needs no server or external JavaScript. `results.json` contains the same report and is the
source for machine analysis. The dashboard filters by workload dimensions and transport,
shows raw scenario details, and exports JSON and CSV. Source-file and fixture-binary SHA-256 fingerprints accompany each run.

The broader `quick` profile uses 16 KiB and 256 KiB assets; four and twelve visitors;
sharing probabilities zero and one; and churn probabilities zero and one-half. Other
defaults remain unchanged. It currently creates 56 scenarios, excluding redundant churn
cases when nobody shares.

```sh
python tools/test-relay.py --benchmark --profile quick --dry-run
python tools/test-relay.py --benchmark --profile quick --output benchmark-results/quick
```

`--dry-run` prints the exact matrix without starting servers or browsers. The count grows
as the Cartesian product of selected dimensions. Review it before larger runs. Visitor
count is total cohort size, while concurrency is the width of an arrival wave; sharing
tabs can stay open across waves, so concurrency is not a cap on total open tabs. Native
connection failures can consume the application's full peer timeout for each cold load.

Reports are written after each finished scenario. Ctrl-C retains completed scenarios and
returns exit status 130. There is no automatic resume: rerunning an output directory starts
a new report. Use separate output directories for experiments you want to retain.

## Delivery modes and cache boundaries

| Mode             | Cold path                                                                               | Repeat-load path                                 | What it measures                                                    |
| ---------------- | --------------------------------------------------------------------------------------- | ------------------------------------------------ | ------------------------------------------------------------------- |
| `http-cached`    | Direct GET from the Go asset endpoint                                                   | Browser HTTP cache with `fetch(cache="default")` | Conventional private browser caching; signaling is disabled         |
| `object-cached`  | Direct cross-origin GET from the local public-object fixture                            | Browser HTTP cache                               | R2-compatible public-object GET/CORS/cache semantics                |
| `peer-native`    | Production peer lookup and native Chromium WebRTC, then local/object fallback if needed | Application Cache Storage                        | Real browser peer attempts and observed successful native transfers |
| `peer-simulated` | Production signaling with the explicit BroadcastChannel channel substitute              | Application Cache Storage                        | Functional byte accounting and controlled peer-sharing scenarios    |

`--peer-backends local,object` selects the fallback sources for peer scenarios. Each
conventional reference has its corresponding fixed source. HTTP and native-peer visitors
have independent browser contexts. Simulated visitors share a browser context because
BroadcastChannel requires it, but each visitor receives a distinct application-cache
namespace and its HTTP cache is disabled. This prevents one simulated visitor from inheriting
another visitor's asset cache.

Simulated visitors also share Chromium's per-origin HTTP/1.1 connection pool. In the
observed simulated stress runs, many sharing tabs held ten-second long polls in that same
pool, delaying navigation, signaling, and sharing registration. The retained bounded stress
results expose this limitation of the simulated topology; they do not measure the behavior
of independent native-browser visitors. Cache isolation does not isolate the connection pool.

The runner allows 12 seconds for its sharing-registration assertion and imposes a 30-second
automation deadline on each asset-load call. These supervise the workload; they do not alter
the production three-second peer attempt or eight-second HTTP fetch deadline. Incomplete
cases are recorded and savings are withheld rather than treating missing work as avoided
traffic.

Benchmark service workers are blocked in every browser arm. The browser references still
load the real UI, script, stylesheet, and notes API; those responses are accounted separately.
Only their asset-load action is replaced with a direct, normally cached HTTP GET. Both
reference and relay loads validate the exact size and SHA-256 and parse/render the fixture.
The separate regression suite covers offline shell and service-worker behavior.

The simulated data channel is not WebRTC. It has UUID-sized mock SDP, no ICE/DTLS/SCTP,
and in-process message-copy timing. Its latency, throughput, and signaling body size must
not be presented as native transport measurements. The existing test double now propagates
close to both endpoints so completed transfers release the sender's connection slot;
otherwise the substitute itself could leave the application's two slots occupied until a
timer fires.

## Focused local experiments

These are intentionally separate experiments, rather than one enormous matrix. First use
`--dry-run` with the same arguments to see their exact scope.

### Asset size and visitor growth

This compares the conventional references and the controlled peer substitute while varying
size, visitors, and arrival concurrency. It uses the object backend for peer fallback.

```sh
python tools/test-relay.py --benchmark \
  --asset-sizes 16KiB,1MiB --visitors 4,8 --concurrency 1,2 \
  --availability 1 --churn 0 --trials 2 --loads-per-visitor 2 \
  --modes http-cached,object-cached,peer-simulated --peer-backends object \
  --seed 20261130 --output benchmark-results/growth-simulated
```

Run a focused native comparison on a host where WebRTC can establish a connection:

```sh
python tools/test-relay.py --benchmark \
  --asset-sizes 16KiB,1MiB --visitors 8 --concurrency 1,2 \
  --availability 1 --churn 0 --trials 2 \
  --modes object-cached,peer-native --peer-backends object \
  --seed 20261130 --output benchmark-results/growth-native
```

### Availability and graceful departures

```sh
python tools/test-relay.py --benchmark \
  --asset-sizes 256KiB --visitors 8 --concurrency 2 \
  --availability 0,0.5,1 --churn 0,0.5 --churn-mode graceful \
  --modes peer-native,peer-simulated --peer-backends object --trials 2 \
  --seed 20261130 --output benchmark-results/churn-graceful
```

### Abrupt departures

Use the same workload and seed to change only the departure mechanism:

```sh
python tools/test-relay.py --benchmark \
  --asset-sizes 256KiB --visitors 8 --concurrency 2 \
  --availability 0,0.5,1 --churn 0,0.5 --churn-mode abrupt \
  --modes peer-native,peer-simulated --peer-backends object --trials 2 \
  --seed 20261130 --output benchmark-results/churn-abrupt
```

Sizes accept exact byte counts or suffixes such as `16KiB`, `256KiB`, and `4MiB`.
The accepted range is 256 bytes through 64 MiB. Inputs are validated before execution.
Larger sizes can expose the existing eager sender buffering and peer deadline; the benchmark
does not extend deadlines or add backpressure to make large transfers succeed.

## Arrival, sharing, and churn semantics

Each scenario starts with a cold cohort and **no prewarmed seeds**. The first wave therefore
has to obtain the asset from its configured source. Those bootstrap bytes remain in the
accounting. Each visitor performs one cold load followed by its configured repeat loads.

`--availability` is the seeded probability that a visitor opts into sharing after completing
its loads. It is not an assumed peer-hit ratio, an available bandwidth fraction, or a simulated
NAT reachability probability. Sharing starts only after every visitor in that arrival wave
has finished its loads; visitors in the same wave cannot seed one another. This gives native
and simulated workloads the same planned sharing opportunities.

At the next wave boundary, `--churn` is an independent seeded departure probability for each
currently active sharing tab. Graceful churn closes the tab and allows the normal leave
request. Abrupt churn closes the tab while the probe suppresses its leave request, leaving
the normal stale broker entry. This is a controlled missing-leave fault, not a measured OS
process crash. Churn is between waves; it does not inject a mid-transfer disconnect.

The harness waits 50 ms between waves and drains for 100 ms after closing remaining visitors
before final accounting. Raw reports retain the planned opt-ins, departures, and sharing
failures. A sharing opt-in can fail when the actual broker is saturated; that failure is not
converted into an available peer.

The branch's normal limits remain in force: a three-second total peer attempt, eight-second
HTTP asset deadline, 48 registered broker sessions, up to three returned seed candidates,
selection of the first candidate by the browser, two active transfers per sharing tab,
eight-message inboxes, ten-second long polls, and 22-second session freshness. The sender
uses 8 KiB chunks and its existing cleanup timers. The fixture also uses the production
server's 4/15/20/45-second header/read/write/idle HTTP deadlines.

The seed determines fixture content and sharing/departure decisions. Matching dimensions
and trial numbers pair those decisions between native/simulated and local/object variants.
It does not make CPU scheduling, ICE, browser caches, or the broker's Go-map peer-selection
order deterministic. Retain repeated raw trials rather than reporting one favorable run.

## Native WebRTC support and failure interpretation

Native mode always uses Chromium's real `RTCPeerConnection` and `RTCDataChannel`. It never
switches to BroadcastChannel when ICE fails. The default uses no external STUN service;
`--stun stun:your-stun-host:port` passes an explicit STUN URL to the production manifest.
The branch supports a STUN URL, not TURN configuration, so this runner cannot measure TURN
relay traffic or costs.

The restricted environment used to exercise this patch could launch headless Chromium, but
a separate native connection probe produced no ICE candidates. Native benchmark rows in
such an environment measure the real attempted peer path and HTTP/object fallback. They
provide no evidence of successful native peer bandwidth savings. Re-run on your local host
to obtain native transfer evidence.

Read `status` and `transport_outcome` together:

| Result                                       | Interpretation                                                                                                                                       |
| -------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------- |
| `status: ok`, `native-peer-success`          | Every offered load verified, and at least one load arrived through native WebRTC; inspect the peer-hit count for the success fraction                |
| `status: ok`, `native-attempt-http-fallback` | Every load verified, at least one native RTC object was created, and no native peer delivery succeeded; normal fallback can be a successful workload |
| `status: ok`, `native-no-peer-discovered`    | Every load verified without creating a native RTC object; no usable peer was discovered, so this is not evidence of an ICE connection attempt        |
| `partial`                                    | Some load or byte-accounting invariant failed; do not claim complete-workload savings                                                                |
| `error`                                      | Scenario execution failed; inspect retained errors                                                                                                   |
| `unsupported`                                | The selected runtime or driver could not execute this scenario                                                                                       |

Zero native hits alone does not prove an ICE failure. No opted-in seeds, churn, a full broker,
the first-seed policy, or the two-transfer limit can also produce fallback. Compare the
planned availability, sharing/departure events, latency, signaling status codes, and
`raw.probes.*.rtc` candidate/data-channel snapshots. Native `getStats()` samples are taken
periodically and at close; very short connections or final queued packets may escape the
last sample. The [W3C WebRTC statistics definitions](https://www.w3.org/TR/webrtc-stats/)
describe the individual native counters.

## HTTP-only accounting fallback

When a browser cannot launch, use this explicit fallback rather than labeling Python
requests as browser measurements:

```sh
python tools/test-relay.py --benchmark --driver http \
  --modes http-cached,object-cached \
  --asset-sizes 16KiB,256KiB --visitors 4,12 --concurrency 1,4 \
  --trials 2 --output benchmark-results/http-accounting
```

This driver sends actual HTTP GETs using Python's standard library. Every visitor keeps
its own validated body and ETag, and warm loads make actual `If-None-Match` requests,
normally receiving 304 with no response body. It is labeled
`python-http-conditional-cache`. It neither executes JavaScript nor measures the fresh
immutable browser cache; a browser could avoid those validation requests entirely.
It also omits UI/bootstrap, notes, service workers, rendering, signaling, and all peer work,
and uses separate HTTP connections. Keep its request counts and latency separate from
browser trials. Selecting peer modes with `--driver http` yields unsupported rows rather
than fabricated peer results.

## Traffic, latency, and resource accounting

The instrumented Go servers expose `/__bench/stats` only in the benchmark command. The
normal production handler has no metrics endpoint. Snapshots themselves are excluded from
HTTP counters, while their CPU cost remains in process measurements.

| Quantity                      | Accounting boundary                                                                                                                                                  |
| ----------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Origin asset traffic          | Response-body bytes accepted by the Go asset handler                                                                                                                 |
| Object traffic and operations | Object-fixture response bodies and actual GET/HEAD/OPTIONS counts, including status codes such as 200/304                                                            |
| Origin total traffic          | All origin response bodies, including asset, signaling, shell, notes API, and other routes; request bodies are a separate field                                      |
| Signaling overhead            | Request bodies consumed by handlers and response bodies written for register, discovery, offer/answer send, poll, and leave; empty responses still count as requests |
| Peer upload                   | Binary payload bytes accepted by the data channel's `send()` call; accepted/buffered is not proof of delivery                                                        |
| Peer receipt                  | Binary payload observed by receiving channels, independent of accepted upload                                                                                        |
| Partial/rejected peer payload | Received binary bytes beyond complete SHA-verified peer deliveries; this includes unusable partial or rejected content                                               |
| Peer protocol payload         | String messages such as the requested digest, reported separately from binary asset upload                                                                           |
| Cold/warm latency             | Asset-load start through size/SHA verification and rendering for browser loads, including discovery and any fallback delay; page creation/navigation is excluded     |
| Control-plane CPU             | User plus system CPU-time delta of the instrumented origin Go process; mean percentage uses one CPU as 100%                                                          |
| Control-plane memory          | Sampled origin-process RSS, Go heap allocation, and goroutines, normally at 100 ms intervals                                                                         |

Raw server snapshots retain total, category, and method/path counters; completed, active,
and peak-active requests; response statuses; cancellations; write errors; and runtime
memory/GC information. Long polls count when they start, so unfinished polls remain visible.
HEAD, 204, and 304 have no response-body contribution. Bytes accepted by a server writer
are not a guarantee that a disconnected client received them.

These are **application body measurements, not network-interface or billable wire bytes**.
HTTP headers/framing, TCP/IP, TLS, ICE/STUN, DTLS/SCTP framing, retransmissions, and connection
setup packets are excluded. A long-lived sharing tab can continue polling; these bounded
cohort runs do not project its idle signaling cost over hours or days.

CPU and RSS exclude Chromium, the Python driver, and the separate object process. They
describe the minimal instrumented fixture hosting the production relay handler, not a full
Kubernetes deployment or a production cluster capacity estimate. Sampling can miss short
peaks and adds some overhead. Missing measurements remain unavailable instead of becoming
zero. Latency summaries contain verified successful loads only; inspect failure counts and
raw errors alongside p50/p95. Percentiles use linear interpolation over raw samples, without
confidence intervals; smoke-run tails are not statistically reliable.

### Savings definitions

For `N` independent cold visitors and exact asset size `S`:

```text
cold_demand_bytes = N * S
source_asset_body_bytes = origin_asset_body_bytes + object_body_bytes
asset_savings_pct = 100 * (1 - source_asset_body_bytes / cold_demand_bytes)

asset_plus_signaling_body_bytes = source_asset_body_bytes
    + signaling_request_body_bytes + signaling_response_body_bytes
asset_plus_signaling_savings_pct = 100 * (
    1 - asset_plus_signaling_body_bytes / cold_demand_bytes)
```

The source total includes the initial cold copies and every later fallback. Warm repeats
do not increase the denominator. Small assets may save source payload while adding more
signaling body bytes than they avoid; the second measure exposes that effect and may be
negative. It includes both signaling directions, excludes shell/API and transport overhead,
and is **not net billable egress or total network savings**. Peer upload is a separate cost
borne by sharing browsers, not vanished traffic. The dashboard's full origin total and raw
categories make additional infrastructure traffic inspectable.

Only complete, verified workloads with passing accounting checks should support savings
claims. In particular, cached HTTP references must serve exactly one full body per
independent visitor; peer/cache hits must not fetch an origin asset as well; warm relay
loads must hit their own Cache Storage; and observed cold payload must reconcile to source
bodies plus complete peer deliveries.

## What the R2-compatible fixture establishes

The separate object process implements the path used by the documented architecture:
public content-addressed JSON objects, immutable cache headers, ETags, and CORS-enabled
GET/HEAD/OPTIONS. It has no credentials, uploads, bucket management, signed S3 requests,
geographic storage, CDN edge cache, or provider billing. `object_get_requests` is an observed
HTTP operation count, not a statement of Cloudflare Class B billable operations.

Cloudflare documents [public R2 buckets](https://developers.cloudflare.com/r2/buckets/public-buckets/)
and their [CORS configuration](https://developers.cloudflare.com/r2/buckets/cors/). A real
provider measurement would additionally need the actual public endpoint, its cache policy,
provider request/egress accounting, and geographically separate clients. This runner does
not configure or contact a real R2 bucket. No shared CDN/edge cache, compression, WAN delay,
bandwidth cap, or cross-network NAT distribution is modeled, so these measurements cannot
establish whether peer delivery outperforms Cloudflare CDN in production.

## Re-render, export fixtures, and validate

Recreate a dashboard from an existing report without running the workload:

```sh
python tools/test-relay.py --benchmark \
  --render benchmark-results/smoke/results.json \
  --output benchmark-results/rerendered
```

Combine several recorded experiments while retaining each run's command, environment, source hashes, and every trial:

```sh
python tools/test-relay.py --benchmark \
  --merge benchmark-results/smoke/results.json benchmark-results/quick/results.json \
  --output benchmark-results/combined
```

Merging assigns a run prefix to scenario IDs; repeated configurations are preserved rather than silently deduplicated.

Export the deterministic content-addressed assets without starting servers:

```sh
python tools/test-relay.py --benchmark --asset-sizes 16KiB,256KiB,1MiB \
  --seed 20261130 --export-fixtures benchmark-fixtures
```

Run the focused verification suite:

```sh
python -m unittest discover -s tools -p 'test_relay_benchmark*.py'
go test -race ./internal/relay ./cmd/relay-bench-server
go vet ./internal/relay ./cmd/relay-bench-server
```

These checks cover manifest/payload consistency, immutable copies, actual byte counters,
active long polls, conditional caching and zero-body responses, per-visitor cache isolation,
fixture/plan reproducibility, and metric invariants. Open a generated dashboard to inspect
filtering, exported data, and raw scenario details.
A workload run returns zero when every scenario is complete, and two if a scenario is partial,
unsupported, or errored. Successful render/merge operations return zero independently of retained
source scenario statuses; inspect those statuses in the resulting report. Successful native HTTP fallback can still return zero; inspect
`transport_outcome` and peer-hit counts before asserting native peer delivery.

For the existing full-demo regression suite, build the normal command separately:

```sh
go build -o tabernetes ./cmd/tabernetes
RELAY_TEST_MODE=test-channel python tools/test-relay.py
```

Use `RELAY_TEST_MODE=native` on a host with working native ICE. Use
`RELAY_TEST_MODE=fallback` when you have confirmed that native ICE cannot connect in the
test environment. The original regression scenarios cover peer delivery/corruption where
supported, origin fallback, offline caches, persisted notes, and direct object delivery.
`TABERNETES_BINARY` selects an alternative normal application binary; it is distinct from
`RELAY_BENCH_BINARY`.
