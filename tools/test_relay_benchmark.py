"""Accounting and reproducibility regressions; no browser or cloud required.

Run: python3 -m unittest discover -s tools -p 'test_relay_benchmark.py' -v
"""
from contextlib import redirect_stderr
from copy import deepcopy
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import relay_benchmark as bench


def row(mode="peer-simulated", backend="local", visitors=3, loads=2):
    return dict(mode=mode, backend=backend, asset_bytes=1024, visitors=visitors,
                loads_per_visitor=loads, concurrency=1, availability=1.0,
                churn=0.0, churn_mode="graceful", trial=1, seed=20261130,
                driver="browser", id="unit-trial")


def counter(requests=0, response=0, request=0):
    return dict(requests=requests, completed_requests=requests, active_requests=0,
                peak_active_requests=int(requests > 0), request_body_bytes=request,
                response_body_bytes=response, canceled_requests=0,
                response_write_errors=0, status_codes={"200": requests} if requests else {},
                duration_ms=float(requests))


def server_stats(asset_bytes=0, asset_requests=0, signal_requests=0,
                 signal_request_bytes=0, signal_response_bytes=0, role="origin"):
    categories = {
        "asset": counter(asset_requests, asset_bytes),
        "signaling": counter(signal_requests, signal_response_bytes, signal_request_bytes),
        "shell": counter(1, 512) if role == "origin" else counter(),
        "api": counter(1, 64) if role == "origin" else counter(),
        "other": counter(),
    }
    routes = {}
    names = {"asset": "GET /guide.fixture.json" if role == "object" else "GET /assets/guide.fixture.json",
             "signaling": "POST /signal/register", "shell": "GET /", "api": "GET /api/notes",
             "other": "GET /other"}
    for name, value in categories.items():
        if value["requests"]:
            routes[names[name]] = deepcopy(value)
    total = counter(sum(c["requests"] for c in categories.values()),
                    sum(c["response_body_bytes"] for c in categories.values()),
                    sum(c["request_body_bytes"] for c in categories.values()))
    return dict(schema_version=1, role=role, total=total, by_category=categories,
                by_route=routes, runtime={}, uptime_seconds=1.0)


def event(visitor, load, source, verified=True, latency_ms=1.0):
    return dict(visitor=visitor, load=load, temperature="cold" if load == 0 else "warm",
                source=source, verified=verified, latency_ms=latency_ms,
                error=None if verified else "fixture failure")


def peer_cohort():
    events = [event(0, 0, "Local server", latency_ms=12), event(0, 1, "Browser cache")]
    probes = {"0": {"sentBinary": 2048, "receivedBinary": 0}}
    for visitor in (1, 2):
        events.extend([event(visitor, 0, "Browser peer", latency_ms=visitor * 4),
                       event(visitor, 1, "Browser cache")])
        probes[str(visitor)] = {"sentBinary": 0, "receivedBinary": 1024, "sentProtocol": 64}
    return dict(events=events, probes=probes, departures=[], plan={"share": [True] * 3})


def summarize_peer(workload=None, origin=None, scenario=None):
    return bench.summarize(scenario or row(), workload or peer_cohort(),
                           origin or server_stats(1024, 1, 12, 700, 900), None,
                           {"cpu_seconds": 0.02, "peak_rss_bytes": 1_000_000}, 2.0)


class FixtureTests(unittest.TestCase):
    def test_reference_fixture_digest_stays_stable(self):
        self.assertEqual(hashlib.sha256(bench.fixture(256, 20261130)).hexdigest(),
                         "069d85a3b01bc1b7b0a124844b4afb542c7a2b184011e988b3158c974733c739")

    def test_exact_lengths_valid_json_and_reproducible_digest(self):
        for size in (256, 257, 1024, 1025, 16384, 262144):
            with self.subTest(size=size):
                payload = bench.fixture(size, 20261130)
                self.assertEqual(len(payload), size)
                parsed = json.loads(payload)
                self.assertTrue(parsed["sections"])
                self.assertIsInstance(parsed["padding"], str)
                self.assertEqual(payload, bench.fixture(size, 20261130))
                self.assertNotEqual(hashlib.sha256(payload).digest(),
                                    hashlib.sha256(bench.fixture(size, 20261131)).digest())

    def test_small_fixture_is_rejected(self):
        with self.assertRaises(ValueError):
            bench.fixture(8, 1)

    def test_units_and_fractional_units_resolve_to_exact_bytes(self):
        for text, expected in (("256B", 256), ("1KiB", 1024), ("1 KB", 1000),
                               (".5KiB", 512), ("1MiB", 1048576), ("64MiB", 67108864)):
            with self.subTest(text=text):
                self.assertEqual(bench.size_value(text), expected)


class ArgumentTests(unittest.TestCase):
    def test_http_driver_entrypoint_does_not_require_site_packages(self):
        result = subprocess.run(
            [sys.executable, "-S", str(Path(__file__).with_name("test-relay.py")),
             "--benchmark", "--driver=http", "--modes=http-cached", "--dry-run"],
            text=True, capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["scenario_count"], 1)

    def assert_invalid(self, option, value):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
            bench.parse_args([option + "=" + value])
        self.assertEqual(raised.exception.code, 2)

    def test_negative_nonfinite_and_out_of_range_values_rejected(self):
        invalid = {
            "--asset-sizes": ("-1", "0", "255", "65MiB", "nan", "inf", "-inf", "1e309", "1.1KiB"),
            "--visitors": ("-1", "0", "nan", "inf", "1.5", "10001"),
            "--concurrency": ("-1", "0", "nan", "inf", "1.5"),
            "--trials": ("-1", "0", "101", "nan"),
            "--loads-per-visitor": ("-1", "0", "inf"),
            "--availability": ("-0.1", "1.1", "nan", "inf", "-inf"),
            "--churn": ("-0.1", "1.1", "nan", "inf", "-inf"),
            "--modes": ("webrtc", ","),
            "--peer-backends": ("cloudflare", ","),
        }
        for option, values in invalid.items():
            for value in values:
                with self.subTest(option=option, value=value):
                    self.assert_invalid(option, value)

    def test_duplicate_dimensions_are_removed(self):
        args = bench.parse_args(["--asset-sizes=256,256B,1KiB", "--visitors=2,2,4",
                                 "--availability=0,0.0,1", "--churn=0,.5,.5"])
        self.assertEqual(args.asset_sizes, [256, 1024])
        self.assertEqual(args.visitors, [2, 4])
        self.assertEqual(args.availability, [0, 1])
        self.assertEqual(args.churn, [0, .5])


class WorkloadTests(unittest.TestCase):
    def test_native_simulated_and_backend_arms_share_a_plan(self):
        base = row(visitors=12)
        base.update(concurrency=3, availability=.6, churn=.4)
        expected = bench.workload_plan(base)
        for mode in ("peer-native", "peer-simulated"):
            for backend in ("local", "object"):
                variant = dict(base, mode=mode, backend=backend)
                self.assertEqual(bench.workload_plan(variant), expected)
        self.assertEqual(bench.workload_plan(base), expected)
        self.assertNotEqual(bench.workload_plan(dict(base, trial=2)), expected)
        self.assertNotEqual(bench.workload_plan(dict(base, seed=123)), expected)

    def test_probability_endpoints_are_exact(self):
        for probability in (0, 1):
            scenario = dict(row(visitors=7), concurrency=3, availability=probability, churn=probability)
            plan = bench.workload_plan(scenario)
            self.assertEqual(plan["share"], [bool(probability)] * 7)
            self.assertEqual(plan["depart"], [[bool(probability)] * 7 for _ in range(3)])

    def test_matrix_does_not_duplicate_nonpeer_or_no_sharing_baselines(self):
        args = bench.parse_args(["--asset-sizes=1KiB", "--visitors=3", "--availability=0,1",
                                 "--churn=0,.5", "--trials=1"])
        matrix = list(bench.scenarios(args))
        self.assertEqual(len(matrix), 14)
        self.assertEqual(len({s["id"] for s in matrix}), len(matrix))
        baseline = [s for s in matrix if not s["mode"].startswith("peer-")]
        self.assertEqual(len(baseline), 2)
        self.assertTrue(all(s["availability"] == 0 and s["churn"] == 0 for s in baseline))
        self.assertFalse(any(s["availability"] == 0 and s["churn"] != 0 for s in matrix))
        self.assertEqual(matrix, list(bench.scenarios(args)))


class SummaryTests(unittest.TestCase):
    def test_seed_download_is_included_and_warm_loads_do_not_inflate_savings(self):
        result = summarize_peer()
        metrics = result["metrics"]
        self.assertEqual(result["status"], "ok")
        self.assertEqual(metrics["verified_loads"], 6)
        self.assertEqual(metrics["cold_loads"], 3)
        self.assertEqual(metrics["warm_loads"], 3)
        self.assertEqual(metrics["cold_demand_bytes"], 3072)
        self.assertEqual(metrics["origin_asset_body_bytes"], 1024)
        self.assertAlmostEqual(metrics["asset_savings_pct"], 100 * 2 / 3)
        self.assertEqual(metrics["signaling_request_body_bytes"], 700)
        self.assertEqual(metrics["signaling_response_body_bytes"], 900)
        self.assertEqual(metrics["asset_plus_signaling_body_bytes"], 2624)
        self.assertAlmostEqual(metrics["asset_plus_signaling_savings_pct"], 100 * (1 - 2624 / 3072))
        self.assertEqual(metrics["peer_upload_payload_bytes"], 2048)
        self.assertEqual(metrics["peer_received_payload_bytes"], 2048)
        self.assertEqual(metrics["peer_partial_payload_bytes"], 0)
        self.assertEqual(bench.check_invariants(result), [])

    def test_partial_peer_bytes_and_full_fallback_are_both_counted(self):
        workload = peer_cohort()
        workload["events"][4]["source"] = "Local server"
        workload["probes"]["2"]["receivedBinary"] = 300
        workload["probes"]["0"]["sentBinary"] = 1324
        result = summarize_peer(workload, server_stats(2048, 2, 12, 700, 900))
        self.assertEqual(result["metrics"]["peer_partial_payload_bytes"], 300)
        self.assertEqual(result["metrics"]["peer_received_payload_bytes"], 1324)
        self.assertAlmostEqual(result["metrics"]["asset_savings_pct"], 100 / 3)
        self.assertEqual(bench.check_invariants(result), [])

    def test_object_bytes_remain_source_traffic(self):
        workload = peer_cohort()
        workload["events"][0]["source"] = "Object storage"
        result = bench.summarize(row(backend="object"), workload,
                                 server_stats(0, 0, 12, 700, 900),
                                 server_stats(1024, 1, role="object"), {}, 1)
        self.assertEqual(result["metrics"]["origin_asset_body_bytes"], 0)
        self.assertEqual(result["metrics"]["object_body_bytes"], 1024)
        self.assertEqual(result["metrics"]["object_get_requests"], 1)
        self.assertAlmostEqual(result["metrics"]["asset_savings_pct"], 100 * 2 / 3)
        self.assertEqual(bench.check_invariants(result), [])

    def test_negative_savings_are_not_clamped(self):
        workload = peer_cohort()
        for item in workload["events"]:
            if item["temperature"] == "cold":
                item["source"] = "Local server"
        workload["probes"] = {}
        result = summarize_peer(workload, server_stats(4096, 4))
        self.assertAlmostEqual(result["metrics"]["asset_savings_pct"], -100 / 3)

    def test_failed_and_missing_loads_do_not_claim_savings(self):
        for kind in ("failed", "missing"):
            with self.subTest(kind=kind):
                workload = peer_cohort()
                if kind == "missing":
                    workload["events"].pop()
                else:
                    workload["events"][-1].update(verified=False, source="Failed", error="closed")
                result = summarize_peer(workload)
                self.assertEqual(result["status"], "partial")
                self.assertIsNone(result["metrics"]["asset_savings_pct"])
                self.assertTrue(bench.check_invariants(result))

    def test_native_and_simulated_transport_labels_stay_distinct(self):
        native = summarize_peer(scenario=row(mode="peer-native"))
        simulated = summarize_peer()
        self.assertEqual(native["transport_outcome"], "native-peer-success")
        self.assertEqual(simulated["transport_outcome"], "simulated-broadcast-channel")
        workload = peer_cohort()
        for item in workload["events"]:
            if item["temperature"] == "cold":
                item["source"] = "Local server"
        workload["probes"] = {}
        fallback = summarize_peer(workload, server_stats(3072, 3), row(mode="peer-native"))
        self.assertTrue(fallback["transport_outcome"].startswith("native-"))
        self.assertNotEqual(fallback["transport_outcome"], "native-peer-success")

    def test_latency_empty_small_and_interpolated_samples(self):
        self.assertEqual(bench.latency([]), {"count": 0, "p50": None, "p95": None, "max": None})
        self.assertEqual(bench.latency([5]), {"count": 1, "p50": 5, "p95": 5, "max": 5})
        values = [100, 0, 30, 10]
        summary = bench.latency(values)
        self.assertEqual(summary["p50"], 20)
        self.assertAlmostEqual(summary["p95"], 89.5)
        self.assertEqual(values, [100, 0, 30, 10])


class InvariantTests(unittest.TestCase):
    def test_peer_label_requires_observed_receive_bytes(self):
        workload = peer_cohort()
        workload["probes"]["2"]["receivedBinary"] = 0
        self.assertTrue(bench.check_invariants(summarize_peer(workload)))

    def test_peer_receive_cannot_exceed_observed_upload(self):
        workload = peer_cohort()
        workload["probes"]["0"]["sentBinary"] = 1024
        self.assertTrue(bench.check_invariants(summarize_peer(workload)))

    def test_duplicate_events_cannot_replace_missing_visitors(self):
        scenario = row(mode="http-cached", visitors=2)
        events = [event(0, 0, "Local server"), event(0, 1, "HTTP cache")]
        result = bench.summarize(scenario, {"events": events + deepcopy(events)},
                                 server_stats(2048, 2), None, {}, 1)
        self.assertEqual(result["status"], "partial")
        self.assertIsNone(result["metrics"]["asset_savings_pct"])
        self.assertTrue(bench.check_invariants(result))

    def test_cold_cache_leak_cannot_be_hidden_by_unrelated_origin_bytes(self):
        scenario = row(visitors=2)
        workload = {"events": [event(0, 0, "Local server"), event(0, 1, "Browser cache"),
                                event(1, 0, "Browser cache"), event(1, 1, "Local server")]}
        # Aggregate warm/cache counts and total source bytes still look correct.
        result = bench.summarize(scenario, workload, server_stats(2048, 2), None, {}, 1)
        self.assertTrue(bench.check_invariants(result))

    def test_incorrect_temperature_cannot_hide_missing_cold_work(self):
        workload = peer_cohort()
        workload["events"][0]["temperature"] = "warm"
        workload["events"][1]["temperature"] = "cold"
        self.assertTrue(bench.check_invariants(summarize_peer(workload)))

    def test_control_baseline_must_not_use_signaling(self):
        scenario = row(mode="http-cached", visitors=1)
        workload = {"events": [event(0, 0, "Local server"), event(0, 1, "HTTP cache")]}
        result = bench.summarize(scenario, workload, server_stats(1024, 1, 1, 16, 64), None, {}, 1)
        self.assertTrue(bench.check_invariants(result))

    def test_unaccounted_cold_payload_is_rejected(self):
        self.assertTrue(bench.check_invariants(summarize_peer(origin=server_stats(0, 0))))

    def test_peer_hit_cannot_hide_an_origin_fetch(self):
        workload = peer_cohort()
        workload["events"][2]["asset_fetch_requests"] = 1
        self.assertTrue(bench.check_invariants(summarize_peer(workload)))

    def test_server_category_totals_must_reconcile(self):
        origin = server_stats(1024, 1, 12, 700, 900)
        origin["total"]["response_body_bytes"] += 1
        self.assertTrue(bench.check_invariants(summarize_peer(origin=origin)))

    def test_server_request_lifecycle_totals_must_reconcile(self):
        origin = server_stats(1024, 1, 12, 700, 900)
        origin["by_category"]["signaling"]["completed_requests"] -= 1
        self.assertTrue(bench.check_invariants(summarize_peer(origin=origin)))

    def test_server_route_totals_must_reconcile(self):
        origin = server_stats(1024, 1, 12, 700, 900)
        origin["by_route"]["POST /signal/register"]["request_body_bytes"] += 1
        self.assertTrue(bench.check_invariants(summarize_peer(origin=origin)))


class MergeTests(unittest.TestCase):
    def test_merge_preserves_provenance_duplicate_trial_ids_and_partial_results(self):
        sources = [
            {"schema_version": 1,
             "meta": {"base_commit": "base-a", "command": ["run", "native"],
                      "environment": {"chromium": "151"}, "source_sha256": {"runner": "aaa"}},
             "limitations": ["application bodies", "native loopback"],
             "scenarios": [{"id": "same-trial", "mode": "peer-native", "status": "ok",
                            "metrics": {"peer_hits": 0}, "raw": {"origin": {"requests": 9}}}]},
            {"schema_version": 1,
             "meta": {"base_commit": "base-b", "command": ["run", "simulated"],
                      "environment": {"chromium": "156"}, "source_sha256": {"runner": "bbb"}},
             "limitations": ["application bodies", "simulated channel"],
             "scenarios": [{"id": "same-trial", "mode": "peer-simulated", "status": "partial",
                            "metrics": {"asset_savings_pct": None}, "errors": ["missing visitor"],
                            "raw": {"origin": {"requests": 3}}}]},
        ]
        with tempfile.TemporaryDirectory() as folder:
            paths = [Path(folder) / (str(i) + ".json") for i in range(len(sources))]
            original_bytes = []
            for path, source in zip(paths, sources):
                content = (json.dumps(source, indent=2) + "\n").encode()
                path.write_bytes(content)
                original_bytes.append(content)
            merged = bench.merge_reports(paths)
            self.assertEqual(merged["meta"]["base_commit"], "multiple bases")
            self.assertEqual(len(merged["scenarios"]), 2)
            self.assertEqual(merged["limitations"], ["application bodies", "native loopback", "simulated channel"])
            for i, (source, content, path) in enumerate(zip(sources, original_bytes, paths), 1):
                run_id = f"run-{i:02d}"
                provenance = merged["meta"]["source_reports"][i - 1]
                self.assertEqual(provenance["id"], run_id)
                self.assertEqual(provenance["sha256"], hashlib.sha256(content).hexdigest())
                self.assertEqual(provenance["meta"], source["meta"])
                expected_row = dict(source["scenarios"][0], source_run=run_id,
                                    original_scenario_id="same-trial", id=run_id + ":same-trial")
                self.assertEqual(merged["scenarios"][i - 1], expected_row)
                self.assertEqual(path.read_bytes(), content)


if __name__ == "__main__":
    unittest.main()
