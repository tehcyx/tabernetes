"""HTTP accounting driver for machines without a working browser.

This executes real HTTP GETs against the benchmark fixtures. The private cache
is a Python dictionary per visitor. Repeat loads intentionally revalidate with
If-None-Match; this is *not* a measurement of Chromium's fresh immutable cache,
the application's Cache Storage, or any peer transport.
"""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from time import perf_counter
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        return None


def run_http_workload(origin_url, object_url, manifest_info, scenario, payload):
    """Run a real, asset-only conditional-HTTP workload.

    ``manifest_info`` contains object_name, sha256 and size_bytes, as printed by
    relay-bench-server. ``scenario`` contains mode (http-cached or
    object-cached), visitors, concurrency and loads_per_visitor. Every visitor
    owns a separate cache and opener, retaining its first validated body only.

    Returns ``{driver, events, peer, warnings}``. Per-load failures are retained
    in events instead of being dropped or converted into cache hits. The peer
    counters are zero because no peer operation is performed.
    """
    mode = scenario["mode"]
    if mode not in {"http-cached", "object-cached"}:
        raise ValueError("The HTTP driver only supports http-cached and object-cached")
    visitors = int(scenario["visitors"])
    concurrency = int(scenario.get("concurrency", 1))
    loads = int(scenario.get("loads_per_visitor", 2))
    if min(visitors, concurrency, loads) < 1:
        raise ValueError("visitors, concurrency and loads_per_visitor must be positive")
    timeout = float(scenario.get("http_timeout_seconds", 8))
    expected_size = int(manifest_info["size_bytes"])
    expected_digest = manifest_info["sha256"]
    if len(payload) != expected_size or sha256(payload).hexdigest() != expected_digest:
        raise ValueError("Fixture bytes disagree with the server readiness manifest")
    name = manifest_info["object_name"]
    if mode == "object-cached":
        if not object_url:
            raise ValueError("object-cached requires a public object base URL")
        asset_url = object_url.rstrip("/") + "/" + name
        source = "Object storage"
    else:
        asset_url = origin_url.rstrip("/") + "/assets/" + name
        source = "Local server"

    def visitor_work(visitor):
        # No proxy or shared cache may accidentally serve a different visitor.
        opener = build_opener(ProxyHandler({}), _NoRedirects())
        cached = None
        etag = None
        results = []
        for load in range(loads):
            event = {
                "visitor": visitor,
                "load": load,
                "temperature": "cold" if load == 0 else "warm",
                "source": source,
                "latency_ms": None,
                "verified": False,
                "error": None,
                "http_status": None,
                "received_payload_bytes": 0,
            }
            started = perf_counter()
            try:
                headers = {"Accept-Encoding": "identity"}
                if cached is not None and etag:
                    headers["If-None-Match"] = etag
                request = Request(asset_url, headers=headers)
                try:
                    response = opener.open(request, timeout=timeout)
                except HTTPError as error:
                    # urllib represents 304 as an exception even though it is
                    # the expected successful conditional-cache response.
                    response = error
                with response:
                    event["http_status"] = response.status
                    chunks = []
                    while True:
                        chunk = response.read(64 * 1024)
                        if not chunk:
                            break
                        event["received_payload_bytes"] += len(chunk)
                        chunks.append(chunk)
                    received = b"".join(chunks)
                    if response.status == 304:
                        if cached is None or not etag:
                            raise ValueError("304 response has no validated private cached body")
                        if received:
                            raise ValueError("304 unexpectedly contained a response body")
                        data = cached
                        event["source"] = "HTTP revalidated cache"
                    elif response.status == 200:
                        data = received
                    else:
                        raise ValueError(f"Asset GET returned HTTP {response.status}")
                    if len(data) != expected_size:
                        raise ValueError(f"Expected {expected_size} asset bytes, received {len(data)}")
                    if sha256(data).hexdigest() != expected_digest:
                        raise ValueError("Asset SHA-256 verification failed")
                    cached = data
                    etag = response.headers.get("ETag") or etag
                    event["verified"] = True
            except Exception as error:
                # Do not retry or hide errors: each configured load remains a
                # sample, and a later warm request may recover via a full GET.
                event["error"] = f"{type(error).__name__}: {error}"
            finally:
                event["latency_ms"] = (perf_counter() - started) * 1000
                results.append(event)
        return results

    with ThreadPoolExecutor(max_workers=min(concurrency, visitors)) as pool:
        groups = list(pool.map(visitor_work, range(visitors)))
    return {
        "driver": "python-http-conditional-cache",
        "events": [event for group in groups for event in group],
        "peer": {
            "sentBinary": 0,
            "receivedBinary": 0,
            "sentProtocol": 0,
            "receivedProtocol": 0,
            "rtc": [],
        },
        "warnings": [
            "Real HTTP asset requests with a Python private cache per visitor; not native browser cache results.",
            "Warm loads force conditional ETag revalidation (normally HTTP 304); fresh immutable browser cache could avoid these requests entirely.",
            "Asset-only workload: shell, application JavaScript/CSS, notes, service workers, signaling and browser rendering are omitted.",
            "urllib uses a separate HTTP connection for each request; these latencies are not browser connection-pool or Internet performance measurements.",
            "Peer availability and churn are not exercised by this HTTP-only driver.",
        ],
    }
