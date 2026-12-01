"""Accounting checks for the optional browser-independent HTTP driver."""

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
from pathlib import Path
from threading import Lock, Thread
import unittest


SPEC = importlib.util.spec_from_file_location(
    "relay_benchmark_http", Path(__file__).with_name("relay_benchmark_http.py")
)
DRIVER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(DRIVER)


class ConditionalHTTPTests(unittest.TestCase):
    def setUp(self):
        self.payload = b'{"sections":[],"padding":"fixture"}'
        self.digest = hashlib.sha256(self.payload).hexdigest()
        self.name = "guide." + self.digest + ".json"
        self.hits = []
        self.lock = Lock()
        self.corrupt = False
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                conditional = self.headers.get("If-None-Match")
                status = 304 if conditional == '"' + owner.digest + '"' else 200
                with owner.lock:
                    owner.hits.append((self.path, status, conditional))
                self.send_response(status)
                self.send_header("ETag", '"' + owner.digest + '"')
                self.end_headers()
                if status == 200:
                    self.wfile.write(b"wrong" if owner.corrupt else owner.payload)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = "http://127.0.0.1:" + str(self.server.server_port)
        self.manifest = {
            "size_bytes": len(self.payload), "sha256": self.digest,
            "object_name": self.name,
        }

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def run_workload(self, mode="http-cached", visitors=3, concurrency=2, loads=3):
        return DRIVER.run_http_workload(
            self.url, self.url, self.manifest,
            {"mode": mode, "visitors": visitors, "concurrency": concurrency,
             "loads_per_visitor": loads}, self.payload,
        )

    def test_each_visitor_pays_for_own_cold_copy_and_304_has_no_body(self):
        result = self.run_workload()
        self.assertEqual(sum(status == 200 for _, status, _ in self.hits), 3)
        self.assertEqual(sum(status == 304 for _, status, _ in self.hits), 6)
        self.assertEqual(len(result["events"]), 9)
        self.assertTrue(all(event["verified"] for event in result["events"]))
        self.assertEqual(sum(event["received_payload_bytes"] for event in result["events"]), 3 * len(self.payload))
        self.assertTrue(all(event["received_payload_bytes"] == 0 for event in result["events"] if event["http_status"] == 304))
        self.assertTrue(all(path == "/assets/" + self.name for path, _, _ in self.hits))
        self.assertEqual(result["peer"]["sentBinary"], 0)

    def test_public_object_url_is_requested_directly(self):
        result = self.run_workload(mode="object-cached", visitors=1, loads=2)
        self.assertEqual([path for path, _, _ in self.hits], ["/" + self.name] * 2)
        self.assertEqual([event["source"] for event in result["events"]], ["Object storage", "HTTP revalidated cache"])

    def test_corrupt_transfer_is_never_cached_or_hidden(self):
        self.corrupt = True
        result = self.run_workload(visitors=1, loads=3)
        self.assertEqual(len(result["events"]), 3)
        self.assertTrue(all(not event["verified"] and event["error"] for event in result["events"]))
        self.assertTrue(all(status == 200 and conditional is None for _, status, conditional in self.hits))


if __name__ == "__main__":
    unittest.main()
