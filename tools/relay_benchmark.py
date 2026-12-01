"""Empirical, reproducible asset-relay workload runner (no cloud credentials).

Run via tools/test-relay.py --benchmark. The existing regression suite remains
separate; every benchmark arm reports its actual transport and cache semantics.
"""
from __future__ import annotations

import argparse
import ast
import asyncio
import base64
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import hashlib
import importlib.metadata
import itertools
import json
import math
import os
from pathlib import Path
import platform
import random
import re
import shlex
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
MODES = ("http-cached", "object-cached", "peer-native", "peer-simulated")
LIMITATIONS = [
    "HTTP traffic is measured as application request/response body bytes at the servers, not wire bytes. Headers, HTTP framing, TCP/IP, TLS, ICE/STUN/DTLS/SCTP overhead and retransmissions are not included.",
    "Native WebRTC means Chromium's real RTCPeerConnection and RTCDataChannel on one host. It does not establish WAN throughput, NAT traversal success, mobile behavior or production capacity. A native fallback is never replaced silently by simulation.",
    "Simulated peer transport uses the existing BroadcastChannel test double and real Go signaling. Its UUID SDP, shared browser context, zero ICE and message-copy timing cannot predict native WebRTC latency, upload bandwidth or signaling volume.",
    "Simulated visitors also share Chromium's per-origin HTTP connection pool. Several long-polling seeds can starve discovery or registration in HTTP/1.1; this is a test-topology limitation, not evidence about independent native visitors. Sharing registration has a 12 s harness deadline; asset-load automation has a 30 s deadline and preserves failures.",
    "The local object server implements the architecture's public immutable object GET, CORS and ETag behavior. It is not Cloudflare R2, an S3 authentication emulator, a CDN or a measurement of billable R2 operations.",
    "Browser HTTP baselines use fetch(cache=default) and an independent context per visitor. Relay repeat loads use Cache Storage. Service workers are blocked during benchmark runs to isolate asset delivery; the unchanged regression suite covers offline service-worker behavior.",
    "A cohort starts cold with no prewarmed seeds. Every origin/object download is counted, including bootstrap and fallback. Availability means a seeded probability that a visitor opts into sharing after all its loads, not a claimed network reachability rate.",
    "Churn is an independent seeded probability per active sharing tab at each arrival-wave boundary. Graceful churn sends leave; abrupt churn closes the tab while suppressing leave, leaving the broker's normal stale entry. It is a controlled fault injection, not an operating-system crash measurement.",
    "Visits arrive in bounded concurrent waves. Sharing starts after a visitor's cold and warm loads, so peers in the same wave cannot seed one another. Visitor count is cohort size; concurrency is separately reported.",
    "Peer upload counts binary bytes accepted by send(), which may be buffered or lost. Received bytes are separate; partial/rejected bytes are not useful delivered content. Native getStats snapshots are supplementary and may miss very short-lived connections.",
    "Go-process CPU and sampled RSS exclude Chromium, Python and the object process. Metrics polling has small CPU cost even though its HTTP requests are excluded from traffic counters. Sampled peaks can miss short spikes.",
    "The measured process is the lightweight relay-bench-server fixture linked to the production relay handler. Its memory footprint does not include the full tabernetes command's Kubernetes dependencies or a deployed cluster's infrastructure.",
    "Seeded fixtures and arrival/churn decisions are reproducible; CPU scheduling, browser cache timing, ICE and Go map peer selection are not deterministic. Raw trials are retained; small smoke runs do not provide reliable tail latency or confidence intervals.",
    "No shared edge/CDN cache or compression is modeled. A production CDN can serve fresh visitors without repeated upstream fetches. These results must not be interpreted as superiority over Cloudflare CDN.",
]


def size_value(text):
    units = {"b": 1, "kib": 1024, "mib": 1024**2, "gib": 1024**3,
             "kb": 1000, "mb": 1000**2}
    clean = str(text).strip().lower()
    for suffix in sorted(units, key=len, reverse=True):
        if clean.endswith(suffix):
            clean = clean[:-len(suffix)]
            value = float(clean) * units[suffix]
            break
    else:
        value = float(clean)
    if not math.isfinite(value) or value != int(value) or not 256 <= value <= 64 * 1024**2:
        raise argparse.ArgumentTypeError("asset sizes must be integer bytes between 256 B and 64 MiB")
    return int(value)


def split_values(value, convert=str):
    return list(dict.fromkeys(convert(item.strip()) for item in value.split(",") if item.strip()))


def fixture(size, seed):
    """Exact-size, deterministic JSON; padding is excluded from rendering."""
    start = b'{"version":1,"sections":[{"title":"Benchmark asset","summary":"Exact size and SHA-256 verified."}],"padding":"'
    end = b'"}'
    count = size - len(start) - len(end)
    if count < 0:
        raise ValueError("asset too small")
    rng = random.Random(seed ^ size)
    padding = base64.b64encode(rng.randbytes((count * 3 + 3) // 4))[:count]
    result = start + padding + end
    assert len(result) == size
    return result


def percentile(values, fraction):
    if not values:
        return None
    values = sorted(values)
    position = (len(values) - 1) * fraction
    lower, upper = math.floor(position), math.ceil(position)
    return values[lower] + (values[upper] - values[lower]) * (position - lower)


def latency(values):
    return {"count": len(values), "p50": percentile(values, .5),
            "p95": percentile(values, .95), "max": max(values) if values else None}


def stable_seed(seed, *parts):
    value = "|".join(map(str, (seed, *parts))).encode()
    return int.from_bytes(hashlib.sha256(value).digest()[:8], "big")


def workload_plan(row):
    """Schedule is paired between native/simulated and local/object arms."""
    rng = random.Random(stable_seed(row["seed"], row["asset_bytes"], row["visitors"],
                                   row["concurrency"], row["availability"], row["churn"], row["trial"]))
    return {
        "share": [rng.random() < row["availability"] for _ in range(row["visitors"])],
        "depart": [[rng.random() < row["churn"] for _ in range(row["visitors"])]
                   for _ in range(math.ceil(row["visitors"] / row["concurrency"]))],
    }


def scenarios(args):
    for size, visitors, concurrency, trial in itertools.product(
            args.asset_sizes, args.visitors, args.concurrency, range(1, args.trials + 1)):
        for mode in args.modes:
            is_peer = mode.startswith("peer-")
            backends = args.peer_backends if is_peer else ["object" if mode == "object-cached" else "local"]
            dimensions = itertools.product(backends, args.availability if is_peer else [0.0],
                                           args.churn if is_peer else [0.0])
            for backend, available, churn in dimensions:
                # Churn has no effect when nobody shares; avoid duplicate baselines.
                if is_peer and available == 0 and churn != 0:
                    continue
                row = dict(mode=mode, backend=backend, asset_bytes=size, visitors=visitors,
                           loads_per_visitor=args.loads_per_visitor, concurrency=concurrency,
                           availability=available, churn=churn, churn_mode=args.churn_mode,
                           trial=trial, seed=args.seed, driver=args.driver)
                row["id"] = hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()[:12]
                yield row


def snapshot(url):
    with urlopen(url + "/__bench/stats", timeout=3) as response:
        return json.load(response)


@contextmanager
def server(binary, asset_file, directory, role="origin", asset_base="", stun=""):
    command = [str(binary), "--listen", "127.0.0.1:0", "--role", role,
               "--asset-file", str(asset_file)]
    if role == "origin":
        command += ["--relay-data", str(directory / "notes.json")]
    if asset_base:
        command += ["--asset-base", asset_base]
    if stun:
        command += ["--stun", stun]
    log = (directory / (role + ".log")).open("w+")
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=log, text=True)
    try:
        # Readiness is sent only after the listener exists. Bound wait even if a bad binary hangs.
        import queue
        ready = queue.Queue()
        threading.Thread(target=lambda: ready.put(process.stdout.readline()), daemon=True).start()
        try:
            line = ready.get(timeout=15)
        except queue.Empty as error:
            raise RuntimeError("benchmark server did not announce readiness within 15 s") from error
        if not line:
            log.seek(0)
            raise RuntimeError("benchmark server failed: " + log.read()[-2000:])
        info = json.loads(line)
        yield process, info
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        if process.stdout:
            process.stdout.close()
        log.close()


class Sampler:
    """Separate Go process measurements; browser/Python/object CPU excluded."""
    def __init__(self, process, url):
        self.pid, self.url = process.pid, url
        self.samples = []
        self.stop_event = threading.Event()
        self.error = None
        try:
            import psutil
            self.process = psutil.Process(self.pid)
        except (ImportError, OSError) as error:
            self.process = None
            self.error = str(error)

    def sample(self):
        item = {"at": time.monotonic()}
        if self.process:
            try:
                cpu = self.process.cpu_times()
                item.update(cpu_seconds=cpu.user + cpu.system,
                            rss_bytes=self.process.memory_info().rss)
            except Exception as error:
                self.error = str(error)
        try:
            item["runtime"] = snapshot(self.url)["runtime"]
        except Exception as error:
            self.error = str(error)
        self.samples.append(item)

    def start(self):
        self.sample()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        while not self.stop_event.wait(.1):
            self.sample()

    def finish(self):
        self.stop_event.set()
        self.thread.join(timeout=4)
        self.sample()
        first, last = self.samples[0], self.samples[-1]
        duration = last["at"] - first["at"]
        cpu = (last["cpu_seconds"] - first["cpu_seconds"]
               if "cpu_seconds" in first and "cpu_seconds" in last else None)
        rss = [item["rss_bytes"] for item in self.samples if "rss_bytes" in item]
        runtime = [item["runtime"] for item in self.samples if "runtime" in item]
        return {"cpu_seconds": cpu, "mean_cpu_percent": cpu / duration * 100 if cpu is not None and duration else None,
                "peak_rss_bytes": max(rss) if rss else None, "rss_start_bytes": first.get("rss_bytes"),
                "rss_end_bytes": last.get("rss_bytes"),
                "peak_goroutines": max((x["goroutines"] for x in runtime), default=None),
                "peak_heap_alloc_bytes": max((x["heap_alloc_bytes"] for x in runtime), default=None),
                "sample_count": len(self.samples), "sample_interval_ms": 100,
                "measurement_error": self.error}


def test_channel_script():
    tree = ast.parse((ROOT / "tools/test-relay.py").read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == "TEST_CHANNEL" for target in node.targets):
            # Existing script's window.name suffix is harmless; our per-page cache
            # prefix is applied first and prevents another visitor's asset hits.
            return ast.literal_eval(node.value)
    raise RuntimeError("TEST_CHANNEL stand-in missing from regression harness")


HTTP_LOAD = r"""async ({url, hash, size}) => {
  const start = performance.now();
  const response = await fetch(url, {cache: 'default', credentials: 'omit', redirect: 'error', signal: AbortSignal.timeout(8000)});
  if (!response.ok) throw new Error('HTTP ' + response.status);
  const bytes = new Uint8Array(await response.arrayBuffer());
  if (bytes.length !== size) throw new Error('Asset size mismatch');
  const digest = Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', bytes)), n => n.toString(16).padStart(2, '0')).join('');
  if (digest !== hash) throw new Error('Asset hash mismatch');
  const {sections} = JSON.parse(new TextDecoder().decode(bytes));
  document.querySelector('#sections').replaceChildren(...sections.map(section => {
    const li = document.createElement('li'); li.textContent = section.title + ' — ' + section.summary; return li;
  }));
  const entries = performance.getEntriesByName(url);
  const timing = entries[entries.length - 1];
  return {latency_ms: performance.now()-start, verified: true,
    source: timing && timing.transferSize === 0 && timing.decodedBodySize > 0 ? 'HTTP cache' : 'HTTP origin',
    resource_timing: timing ? {transfer_size: timing.transferSize, encoded_body_size: timing.encodedBodySize,
                              decoded_body_size: timing.decodedBodySize} : null};
}"""

RELAY_LOAD = r"""async () => {
  const start = performance.now();
  await document.querySelector('#load').onclick();
  const status = document.querySelector('#asset-status').textContent;
  return {latency_ms: performance.now()-start, source: document.querySelector('#source').textContent,
          verified: status.startsWith('SHA-256 verified.'), error: status.startsWith('SHA-256 verified.') ? null : status};
}"""


async def browser_workload(browser, row, origin, objects):
    """Drive the production UI for relay; custom fetch only for HTTP baselines."""
    from playwright.async_api import expect
    is_peer = row["mode"].startswith("peer-")
    simulated = row["mode"] == "peer-simulated"
    object_name = origin["object_name"]
    asset_path = "/assets/" + object_name
    asset_url = (objects["url"] + "/" + object_name) if objects else origin["url"] + asset_path
    plan = workload_plan(row)
    events, departures, probes, alive, contexts = [], [], {}, {}, []
    # Preserve completed observations if the driver is interrupted unexpectedly.
    row["events"] = events
    row["raw"] = {"probes": probes, "departures": departures, "plan": plan}
    common = await browser.new_context(service_workers="block") if simulated else None
    if common:
        contexts.append(common)
    probe_template = (ROOT / "tools/relay-benchmark-probe.js").read_text()

    async def capture(visitor, page):
        try:
            probes[str(visitor)] = await page.evaluate("window.__relayBench")
        except Exception:
            pass

    async def close_visitor(visitor, abrupt=False):
        item = alive.pop(visitor)
        page = item["page"]
        if abrupt:
            await page.evaluate("window.__relayBench.dropLeave = true")
        await capture(visitor, page)
        await page.close()
        if not simulated:
            await item["context"].close()
            contexts.remove(item["context"])

    async def visit(visitor):
        context = common or await browser.new_context(service_workers="block")
        if not common:
            contexts.append(context)
        page = await context.new_page()
        if simulated:
            # Shared-context HTTP cache must not make independent simulated
            # visitors look like zero-byte peers. This does not disable CacheStorage.
            session = await context.new_cdp_session(page)
            await session.send("Network.enable")
            await session.send("Network.setCacheDisabled", {"cacheDisabled": True})
        config = dict(visitor=visitor, baseline=not is_peer, assetPath=asset_path, assetURL=asset_url)
        # Playwright does not define ordering of separate init scripts.
        # Install the stand-in, cache isolation and measurement hook atomically.
        init = (test_channel_script() + "\n" if simulated else "") + probe_template.replace("__BENCH_CONFIG__", json.dumps(config))
        await page.add_init_script(init)
        alive[visitor] = {"page": page, "context": context, "sharing": False}
        try:
            await page.goto(origin["url"], wait_until="load", timeout=15000)
            for load in range(row["loads_per_visitor"]):
                event = {"visitor": visitor, "load": load, "temperature": "cold" if load == 0 else "warm"}
                before = await page.evaluate("window.__relayBench.receivedBinary")
                fetches_before = await page.evaluate("window.__relayBench.assetFetches.length")
                try:
                    if is_peer:
                        result = await asyncio.wait_for(page.evaluate(RELAY_LOAD), timeout=30)
                    else:
                        result = await asyncio.wait_for(page.evaluate(HTTP_LOAD, {"url": asset_url, "hash": origin["sha256"], "size": row["asset_bytes"]}), timeout=30)
                        if result["source"] == "HTTP origin":
                            result["source"] = "Object storage" if objects else "Local server"
                    event.update(result)
                    after = await page.evaluate("window.__relayBench.receivedBinary")
                    event["peer_received_payload_bytes"] = after - before
                    event["asset_fetch_requests"] = await page.evaluate("window.__relayBench.assetFetches.length") - fetches_before
                    if result.get("source") == "Browser peer" and after - before != row["asset_bytes"]:
                        event.update(verified=False, error="Peer label without exact received payload")
                except Exception as error:
                    event.update(verified=False, error=(str(error) or type(error).__name__)[:1200], latency_ms=None, source="Failed")
                events.append(event)
                if event.get("error") == "TimeoutError":
                    raise TimeoutError("30 s load automation deadline; closing visitor to stop outstanding work")
            # Sharing begins at the wave barrier below, after every visitor
            # in the wave has completed its requests.
        except Exception as error:
            recorded = {e["load"] for e in events if e["visitor"] == visitor}
            for load in range(row["loads_per_visitor"]):
                if load not in recorded:
                    events.append({"visitor": visitor, "load": load, "temperature": "cold" if load == 0 else "warm",
                                   "verified": False, "source": "Failed", "latency_ms": None, "error": str(error)[:1200]})
            if visitor in alive:
                await close_visitor(visitor)

    try:
        for wave, start in enumerate(range(0, row["visitors"], row["concurrency"])):
            for visitor in list(alive):
                if plan["depart"][wave][visitor]:
                    departures.append({"visitor": visitor, "wave": wave, "event": "departure", "kind": row["churn_mode"]})
                    await close_visitor(visitor, row["churn_mode"] == "abrupt")
            await asyncio.gather(*(visit(visitor) for visitor in range(start, min(start + row["concurrency"], row["visitors"]))))
            for visitor in range(start, min(start + row["concurrency"], row["visitors"])):
                if visitor not in alive:
                    continue
                page = alive[visitor]["page"]
                if is_peer and plan["share"][visitor] and any(e["verified"] for e in events if e["visitor"] == visitor):
                    try:
                        await page.locator("#share").check(timeout=3000)
                        # Locator assertions respect the page's strict CSP;
                        # wait_for_function's string eval can be rejected by it.
                        await expect(page.locator("#share-status")).to_contain_text(re.compile(r"Sharing (enabled|disconnected)"), timeout=12000)
                        alive[visitor]["sharing"] = "Sharing enabled" in await page.locator("#share-status").inner_text()
                        departures.append({"visitor": visitor, "wave": wave, "event": "sharing_enabled" if alive[visitor]["sharing"] else "sharing_disconnected"})
                    except Exception as error:
                        departures.append({"visitor": visitor, "event": "sharing_failed", "error": str(error)[:500]})
                if not alive[visitor]["sharing"]:
                    await close_visitor(visitor)
            # Let keepalive /leave settle before another wave; fixed and reported.
            await asyncio.sleep(.05)
        for visitor in list(alive):
            await close_visitor(visitor)
        await asyncio.sleep(.1)
    finally:
        for context in list(contexts):
            await context.close()
    return {"events": sorted(events, key=lambda e: (e["visitor"], e["load"])),
            "probes": probes, "departures": departures, "plan": plan}


def summarize(row, workload, origin_stats, object_stats, resources, elapsed):
    events = workload["events"]
    verified = [e for e in events if e.get("verified")]
    failed = len(events) - len(verified)
    expected = {(visitor, load) for visitor in range(row["visitors"]) for load in range(row["loads_per_visitor"])}
    actual = [(event.get("visitor"), event.get("load")) for event in events]
    automation_errors = [item["error"] for item in workload.get("departures", []) if item.get("event") == "sharing_failed"]
    complete = len(actual) == len(expected) and set(actual) == expected and not failed and not automation_errors
    category = origin_stats.get("by_category", {})
    asset = category.get("asset", {})
    signal = category.get("signaling", {})
    obj = (object_stats or {}).get("total", {})
    probes = list(workload.get("probes", {}).values())
    peer_hits = sum(e.get("source") == "Browser peer" for e in verified)
    origin_bytes = asset.get("response_body_bytes", 0)
    object_bytes = obj.get("response_body_bytes", 0)
    received = sum(p.get("receivedBinary", 0) for p in probes)
    by_route = (object_stats or {}).get("by_route", {})
    count_method = lambda method: sum(value["requests"] for key, value in by_route.items() if key.startswith(method + " "))
    metrics = {
        "verified_loads": len(verified), "cold_loads": sum(e["temperature"] == "cold" for e in verified),
        "warm_loads": sum(e["temperature"] == "warm" for e in verified), "peer_hits": peer_hits,
        "http_cache_hits": sum(e.get("source") in {"HTTP cache", "HTTP revalidated cache"} for e in verified),
        "app_cache_hits": sum(e.get("source") == "Browser cache" for e in verified),
        "origin_hits": sum(e.get("source") == "Local server" for e in verified),
        "object_hits": sum(e.get("source") == "Object storage" for e in verified), "failures": failed,
        "origin_asset_body_bytes": origin_bytes, "object_body_bytes": object_bytes,
        "origin_total_body_bytes": origin_stats.get("total", {}).get("response_body_bytes", 0),
        "origin_request_body_bytes": origin_stats.get("total", {}).get("request_body_bytes", 0),
        "infrastructure_response_body_bytes": origin_stats.get("total", {}).get("response_body_bytes", 0) + object_bytes,
        "signaling_request_body_bytes": signal.get("request_body_bytes", 0),
        "signaling_response_body_bytes": signal.get("response_body_bytes", 0),
        "signaling_requests": signal.get("requests", 0),
        "object_get_requests": count_method("GET"), "object_head_requests": count_method("HEAD"),
        "object_options_requests": count_method("OPTIONS"),
        "peer_upload_payload_bytes": sum(p.get("sentBinary", 0) for p in probes),
        "peer_received_payload_bytes": received,
        "peer_partial_payload_bytes": max(0, received - peer_hits * row["asset_bytes"]),
        "peer_protocol_upload_bytes": sum(p.get("sentProtocol", 0) for p in probes),
        "sharing_started": sum(item.get("event") == "sharing_enabled" for item in workload.get("departures", [])),
        "sharing_disconnected": sum(item.get("event") == "sharing_disconnected" for item in workload.get("departures", [])),
        "churn_departures": sum(item.get("event") == "departure" for item in workload.get("departures", [])),
        "cold_latency_ms": latency([e["latency_ms"] for e in verified if e["temperature"] == "cold" and e.get("latency_ms") is not None]),
        "warm_latency_ms": latency([e["latency_ms"] for e in verified if e["temperature"] == "warm" and e.get("latency_ms") is not None]),
        "control_plane": resources, "elapsed_seconds": elapsed,
        "cold_demand_bytes": row["visitors"] * row["asset_bytes"],
        "asset_savings_pct": 100 * (1 - (origin_bytes + object_bytes) / (row["visitors"] * row["asset_bytes"])) if complete else None,
    }
    metrics["asset_plus_signaling_body_bytes"] = origin_bytes + object_bytes + metrics["signaling_request_body_bytes"] + metrics["signaling_response_body_bytes"]
    metrics["asset_plus_signaling_savings_pct"] = 100 * (1 - metrics["asset_plus_signaling_body_bytes"] / metrics["cold_demand_bytes"]) if complete else None
    row.update(status="ok" if complete else "partial", metrics=metrics, events=events,
               errors=[e["error"] for e in events if e.get("error")] + automation_errors,
               raw={"origin": origin_stats, "objects": object_stats, "probes": workload.get("probes", {}),
                    "plan": workload.get("plan"), "departures": workload.get("departures", [])})
    if row["mode"] == "peer-native":
        attempted = any(probe.get("rtc") for probe in probes)
        row["transport_outcome"] = "native-peer-success" if peer_hits else "native-attempt-http-fallback" if attempted else "native-no-peer-discovered"
    elif row["mode"] == "peer-simulated":
        row["transport_outcome"] = "simulated-broadcast-channel"
    else:
        row["transport_outcome"] = "browser-http-cache" if row["driver"] == "browser" else "python-http-conditional-cache"
    return row


def environment():
    def command(args):
        try:
            return subprocess.check_output(args, cwd=ROOT, text=True, stderr=subprocess.STDOUT, timeout=15).strip()
        except Exception as error:
            return "unavailable: " + str(error)
    packages = {}
    for name in ("playwright", "psutil"):
        try:
            packages[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            packages[name] = None
    return {"python": platform.python_version(), "platform": platform.platform(),
            "machine": platform.machine(), "logical_cpus": os.cpu_count(), "packages": packages,
            "git_commit": command(["git", "rev-parse", "HEAD"]),
            "git_dirty": bool(command(["git", "status", "--porcelain"])),
            "topology": "single host, loopback HTTP, browser peers in one Chromium process",
            "service_workers": "blocked for benchmark; tested separately by regression suite"}


def source_fingerprint(binary):
    files = ["tools/test-relay.py", "tools/relay_benchmark.py", "tools/relay-benchmark-probe.js",
             "tools/relay_benchmark_http.py", "tools/relay_benchmark_dashboard.py",
             "internal/relay/relay.go", "internal/relay/web/app.js", "cmd/relay-bench-server/main.go", "go.mod"]
    hashes = {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in files}
    if binary.is_file():
        hashes["fixture_binary"] = hashlib.sha256(binary.read_bytes()).hexdigest()
    return hashes


def write_report(report, directory):
    from relay_benchmark_dashboard import render_dashboard
    directory.mkdir(parents=True, exist_ok=True)
    temporary = directory / "results.json.tmp"
    temporary.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")
    temporary.replace(directory / "results.json")
    render_dashboard(report, directory / "index.html")


def merge_reports(paths):
    """Retain each run's provenance; never silently deduplicate trials."""
    merged = {"schema_version": 1, "meta": {"generated_at": datetime.now(timezone.utc).isoformat(),
              "command": [sys.executable, *sys.argv], "source_reports": [],
              "notes": ["Merged runs retain individual commands, source fingerprints, environment and raw trials. Run order is not a controlled time series."]},
              "limitations": [], "scenarios": []}
    bases = []
    for index, path in enumerate(paths, 1):
        content = path.read_bytes()
        report = json.loads(content)
        if report.get("schema_version") != 1 or not isinstance(report.get("scenarios"), list):
            raise ValueError(f"Unsupported result schema in {path}")
        run_id = f"run-{index:02d}"
        merged["meta"]["source_reports"].append({"id": run_id, "path": str(path),
                  "sha256": hashlib.sha256(content).hexdigest(), "meta": report.get("meta", {})})
        bases.append(report.get("meta", {}).get("base_commit"))
        if index == 1:
            merged["meta"]["environment"] = report.get("meta", {}).get("environment", {})
        for limitation in report.get("limitations", []):
            if limitation not in merged["limitations"]:
                merged["limitations"].append(limitation)
        for original in report["scenarios"]:
            row = dict(original)
            row["original_scenario_id"] = original.get("id")
            row["source_run"] = run_id
            row["id"] = run_id + ":" + str(original.get("id", "unknown"))
            merged["scenarios"].append(row)
    merged["meta"]["base_commit"] = bases[0] if len(set(bases)) == 1 else "multiple bases"
    return merged


async def run(args, report, matrix):
    binary = args.server_binary.resolve()
    if not binary.is_file():
        raise RuntimeError(f"Build the fixture first: go build -o {binary} ./cmd/relay-bench-server")
    browser = None
    playwright = None
    unavailable = None
    if args.driver == "browser":
        try:
            from playwright.async_api import async_playwright
            playwright = await async_playwright().start()
            browser = await playwright.chromium.launch(executable_path=args.chromium_binary, headless=True)
            report["meta"]["environment"]["chromium"] = browser.version
        except Exception as error:
            unavailable = str(error)[:5000]
            report["meta"]["environment"]["browser_error"] = unavailable
    try:
        with tempfile.TemporaryDirectory(prefix="relay-benchmark-") as folder:
            root = Path(folder)
            for number, scenario in enumerate(matrix, 1):
                row = dict(scenario)
                print(f"[{number}/{len(matrix)}] {row['mode']} {row['backend']} {row['asset_bytes']} B visitors={row['visitors']} concurrency={row['concurrency']} availability={row['availability']} churn={row['churn']}", flush=True)
                if unavailable or (args.driver == "http" and row["mode"].startswith("peer-")):
                    row.update(status="unsupported", metrics={}, events=[], errors=[unavailable or "HTTP-only driver cannot execute browser peer transports"])
                    report["scenarios"].append(row)
                    write_report(report, args.output)
                    continue
                directory = root / row["id"]
                directory.mkdir()
                payload = fixture(row["asset_bytes"], args.seed)
                asset_file = directory / "asset.json"
                asset_file.write_bytes(payload)
                row["fixture_sha256"] = hashlib.sha256(payload).hexdigest()
                began = time.monotonic()
                sampler = None
                try:
                    with ExitStack() as stack:
                        objects = None
                        if row["backend"] == "object":
                            _, objects = stack.enter_context(server(binary, asset_file, directory, role="object"))
                        process, origin = stack.enter_context(server(binary, asset_file, directory,
                            asset_base=objects["url"] if objects else "", stun=args.stun))
                        sampler = Sampler(process, origin["url"])
                        sampler.start()
                        if args.driver == "browser":
                            workload = await browser_workload(browser, row, origin, objects)
                        else:
                            from relay_benchmark_http import run_http_workload
                            workload = await asyncio.to_thread(run_http_workload, origin["url"], objects["url"] if objects else None,
                                                               origin, row, payload)
                        resources = sampler.finish()
                        sampler = None
                        origin_stats = snapshot(origin["url"])
                        object_stats = snapshot(objects["url"]) if objects else None
                        summarize(row, workload, origin_stats, object_stats, resources, time.monotonic() - began)
                        issues = check_invariants(row)
                        if issues:
                            row["status"] = "partial"
                            row["metrics"]["asset_savings_pct"] = None
                            row["metrics"]["asset_plus_signaling_savings_pct"] = None
                            row["errors"].extend(issues)
                except Exception as error:
                    row.update(status="error", metrics={}, events=row.get("events", []), errors=[str(error)[:5000]])
                finally:
                    if sampler:
                        sampler.finish()
                report["scenarios"].append(row)
                write_report(report, args.output)
                metric = row.get("metrics", {})
                print(f"  {row['status']}: verified={metric.get('verified_loads', 0)} peer={metric.get('peer_hits', 0)} savings={metric.get('asset_savings_pct')}%", flush=True)
    finally:
        if browser:
            await browser.close()
        if playwright:
            await playwright.stop()


def check_invariants(row):
    """Detect misleading byte savings instead of merely displaying them."""
    metrics = row["metrics"]
    issues = []
    events = row.get("events", [])
    expected = {(visitor, load) for visitor in range(row["visitors"]) for load in range(row["loads_per_visitor"])}
    actual = [(event.get("visitor"), event.get("load")) for event in events]
    if len(actual) != len(expected) or set(actual) != expected:
        issues.append("Missing, duplicate or unexpected visitor/load event identity")
    if any(event.get("temperature") != ("cold" if event.get("load") == 0 else "warm") for event in events):
        issues.append("Event temperature does not match visitor load index")
    if any(event.get("temperature") == "cold" and event.get("source") in {"Browser cache", "HTTP cache", "HTTP revalidated cache"} for event in events):
        issues.append("A cold visitor inherited cached content")
    if metrics["verified_loads"] != row["visitors"] * row["loads_per_visitor"]:
        issues.append("Not every offered load produced a verified asset")
    if metrics["peer_hits"] * row["asset_bytes"] > metrics["peer_received_payload_bytes"]:
        issues.append("Verified peer delivery exceeds observed peer receive payload")
    if metrics["peer_received_payload_bytes"] > metrics["peer_upload_payload_bytes"]:
        issues.append("Observed peer receive payload exceeds accepted peer upload")
    if any(e.get("source") in {"Browser peer", "Browser cache"} and e.get("asset_fetch_requests", 0) for e in row.get("events", [])):
        issues.append("Peer/cache delivery also fetched the origin asset")
    if row["mode"].startswith("peer-") and metrics["warm_loads"] != metrics["app_cache_hits"]:
        issues.append("Warm relay loads did not all use their private Cache Storage")
    if not row["mode"].startswith("peer-"):
        if metrics["signaling_requests"]:
            issues.append("Conventional HTTP baseline unexpectedly used signaling")
        if metrics["origin_asset_body_bytes"] + metrics["object_body_bytes"] != metrics["cold_demand_bytes"]:
            issues.append("Cached HTTP baseline did not serve exactly one body per independent visitor")
    # Exact payload conservation includes failed/partial deliveries separately.
    if metrics["origin_asset_body_bytes"] + metrics["object_body_bytes"] + metrics["peer_hits"] * row["asset_bytes"] < metrics["cold_loads"] * row["asset_bytes"]:
        issues.append("Cold visitors have unaccounted payload (possible cross-visitor cache leak)")
    for name in ("origin", "objects"):
        stats = row.get("raw", {}).get(name)
        if not stats:
            continue
        total = stats.get("total", {})
        for grouping in ("by_category", "by_route"):
            counters = list(stats.get(grouping, {}).values())
            if not counters:
                continue
            for field in ("requests", "completed_requests", "active_requests", "request_body_bytes", "response_body_bytes"):
                if field in total and sum(counter.get(field, 0) for counter in counters) != total[field]:
                    issues.append(f"{name} {grouping} {field} does not reconcile with total")
            for counter in counters + [total]:
                if all(field in counter for field in ("requests", "completed_requests", "active_requests")) and counter["requests"] != counter["completed_requests"] + counter["active_requests"]:
                    issues.append(f"{name} request lifecycle counters do not reconcile")
                if "status_codes" in counter and "completed_requests" in counter and sum(counter["status_codes"].values()) != counter["completed_requests"]:
                    issues.append(f"{name} completed request statuses do not reconcile")
    return issues


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--profile", choices=("smoke", "quick"), default="smoke")
    parser.add_argument("--driver", choices=("browser", "http"), default="browser", help="http is an explicitly labeled conditional-cache accounting fallback; never WebRTC")
    parser.add_argument("--asset-sizes", help="comma-separated exact payload bytes, e.g. 16KiB,256KiB,4MiB")
    parser.add_argument("--visitors", help="comma-separated cohort counts")
    parser.add_argument("--concurrency", default="1", help="comma-separated arrival-wave widths")
    parser.add_argument("--availability", help="comma-separated per-visitor sharing probabilities")
    parser.add_argument("--churn", help="comma-separated departure probabilities per existing seed per wave")
    parser.add_argument("--churn-mode", choices=("graceful", "abrupt"), default="graceful")
    parser.add_argument("--modes", default=",".join(MODES))
    parser.add_argument("--peer-backends", default="local,object")
    parser.add_argument("--trials", type=int, default=1)
    parser.add_argument("--loads-per-visitor", type=int, default=2)
    parser.add_argument("--seed", type=int, default=20261130)
    parser.add_argument("--stun", default="", help="optional STUN URL; default has no external discovery")
    parser.add_argument("--server-binary", type=Path, default=Path(os.environ.get("RELAY_BENCH_BINARY", ROOT / "bin/relay-bench-server")))
    parser.add_argument("--chromium-binary", default=os.environ.get("CHROMIUM_BINARY"))
    parser.add_argument("--output", type=Path, default=ROOT / "benchmark-results")
    parser.add_argument("--dry-run", action="store_true", help="print matrix without launching anything")
    parser.add_argument("--render", type=Path, help="render existing results JSON without running scenarios")
    parser.add_argument("--merge", nargs="+", type=Path, help="merge result JSON files, keeping each run's provenance and all trials")
    parser.add_argument("--export-fixtures", type=Path, help="export deterministic content-addressed fixtures and exit")
    args = parser.parse_args(argv)
    try:
        quick = args.profile == "quick"
        args.asset_sizes = split_values(args.asset_sizes or ("16KiB,256KiB" if quick else "16KiB"), size_value)
        args.visitors = split_values(args.visitors or ("4,12" if quick else "4"), int)
        args.concurrency = split_values(args.concurrency, int)
        args.availability = split_values(args.availability or ("0,1" if quick else "1"), float)
        args.churn = split_values(args.churn or ("0,0.5" if quick else "0"), float)
        args.modes = split_values(args.modes)
        args.peer_backends = split_values(args.peer_backends)
        if any(not values for values in (args.asset_sizes, args.visitors, args.concurrency, args.availability, args.churn, args.modes, args.peer_backends)):
            raise ValueError("matrix dimensions must not be empty")
        if not set(args.modes) <= set(MODES) or not set(args.peer_backends) <= {"local", "object"}:
            raise ValueError("unknown mode or backend")
        if min(args.visitors + args.concurrency + [args.trials, args.loads_per_visitor]) < 1:
            raise ValueError("visitors, concurrency, trials and loads must be positive")
        if any(not 0 <= value <= 1 for value in args.availability + args.churn):
            raise ValueError("availability and churn must be probabilities in [0,1]")
        if args.trials > 100 or max(args.visitors) > 10000:
            raise ValueError("limit trials to 100 and visitors to 10000 per scenario")
    except (ValueError, argparse.ArgumentTypeError) as error:
        parser.error(str(error))
    args.output = args.output.resolve()
    return args


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if args.merge:
        write_report(merge_reports(args.merge), args.output)
        print(args.output / "index.html")
        return 0
    if args.render:
        write_report(json.loads(args.render.read_text()), args.output)
        print(args.output / "index.html")
        return 0
    if args.export_fixtures:
        args.export_fixtures.mkdir(parents=True, exist_ok=True)
        for size in args.asset_sizes:
            data = fixture(size, args.seed)
            path = args.export_fixtures / ("guide." + hashlib.sha256(data).hexdigest() + ".json")
            path.write_bytes(data)
            print(path)
        return 0
    matrix = list(scenarios(args))
    if args.dry_run:
        print(json.dumps({"scenario_count": len(matrix), "scenarios": matrix}, indent=2))
        return 0
    report = {"schema_version": 1, "meta": {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "base_commit": "2383e164b450ad4e4f372bef5d6dbec5192819cd",
        "environment": environment(), "command": [sys.executable, *sys.argv],
        "source_sha256": source_fingerprint(args.server_binary.resolve()),
        "matrix": {key: value for key, value in vars(args).items() if key not in {"render", "merge", "export_fixtures"}},
        "notes": ["One cold cohort, no free seed priming; inclusive source-byte reduction relative to visitors × asset bytes.",
                  "50 ms between arrival waves; 100 ms drain before final counters. Warm requests do not inflate the cold-demand denominator.",
                  "Object requests are observed HTTP operations, not a cloud billing statement."]},
        "limitations": list(LIMITATIONS), "scenarios": []}
    report["meta"]["matrix"] = {key: str(value) if isinstance(value, Path) else value for key, value in report["meta"]["matrix"].items()}
    if args.driver == "http":
        report["limitations"].insert(0, "HTTP-only driver: actual Python HTTP GET and conditional 304 exchanges; explicit per-visitor cached copies. No browser HTTP cache, JavaScript, service worker, UI, signaling or WebRTC execution. Its latency and request counts are not interchangeable with browser results.")
    write_report(report, args.output)
    try:
        asyncio.run(run(args, report, matrix))
    except KeyboardInterrupt:
        report["meta"]["interrupted"] = True
        write_report(report, args.output)
        print("Interrupted; completed scenarios retained in " + str(args.output), file=sys.stderr)
        return 130
    except Exception as error:
        report["meta"]["fatal_error"] = str(error)
        write_report(report, args.output)
        print(str(error), file=sys.stderr)
        return 2
    report["meta"]["finished_at"] = datetime.now(timezone.utc).isoformat()
    write_report(report, args.output)
    print("Dashboard: " + str(args.output / "index.html"))
    return 0 if all(row["status"] == "ok" for row in report["scenarios"]) else 2


if __name__ == "__main__":
    sys.exit(main())
