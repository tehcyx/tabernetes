"""Exercise the default Tabernetes demo against Chromium and a local CORS object server."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.error import HTTPError
from urllib.request import urlopen
import json
import os
import socket
import subprocess
import tempfile
import time

from playwright.sync_api import expect, sync_playwright

BINARY = Path(os.environ.get("TABERNETES_BINARY", "./tabernetes")).resolve()
NOTE = "Persisted through the server"


# Browser test stand-in for CI environments where ICE cannot find interfaces.
# The app still negotiates with the real signaling server. Unique cache names
# keep the receiver cold while the test pages use the same BroadcastChannel.
TEST_CHANNEL = """
const openCache = caches.open.bind(caches);
caches.open = (name) => openCache(
  name === "relay-public-v1" ? name + "-" + window.name : name);
class TestChannel {
  constructor(id, side) {
    this.label = "release-guide";
    this.side = side;
    this.pipe = new BroadcastChannel("test-release-guide-" + id);
    this.pipe.onmessage = ({data}) => {
      if (data.side !== this.side) this.onmessage?.({data: data.chunk});
    };
  }
  send(chunk) {
    const payload = chunk instanceof Uint8Array ? chunk.slice().buffer : chunk;
    this.pipe.postMessage({side: this.side, chunk: payload});
  }
  close() {
    this.pipe.close();
    this.onclose?.();
  }
}
window.RTCDataChannel = TestChannel;
window.RTCPeerConnection = class {
  constructor() {
    this.iceGatheringState = "complete";
  }
  createDataChannel() {
    this.id = crypto.randomUUID();
    this.channel = new TestChannel(this.id, "receiver");
    return this.channel;
  }
  async createOffer() { return {type: "offer", sdp: this.id}; }
  async createAnswer() { return {type: "answer", sdp: this.id}; }
  async setLocalDescription(description) { this.localDescription = description; }
  async setRemoteDescription({type, sdp}) {
    if (type === "offer") {
      this.id = sdp;
      this.channel = new TestChannel(sdp, "sender");
      this.ondatachannel?.({channel: this.channel});
    } else {
      this.channel.onopen?.();
    }
  }
  close() {
    const channel = this.channel;
    this.channel = null;
    channel?.close();
  }
};
"""


@contextmanager
def app(directory, **env):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    process = subprocess.Popen(
        [str(BINARY), "--listen", f"127.0.0.1:{port}", "--relay-data", str(directory / "notes.json")],
        env={**os.environ, "ASSET_BASE": "", "STUN_URL": "", **env},
    )
    try:
        for _ in range(100):
            if process.poll() is not None:
                raise RuntimeError("Server exited")
            try:
                with urlopen(url, timeout=0.25) as response:
                    assert response.status == 200
                break
            except OSError:
                time.sleep(0.05)
        else:
            raise RuntimeError("Server never started")
        yield url
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def load(page, source):
    page.get_by_role("button", name="Load release guide").click()
    expect(page.locator("#source")).to_have_text(source, timeout=12000)
    expect(page.locator("#asset-status")).to_contain_text("SHA-256 verified")


def test_local(browser, directory, mode):
    with app(directory) as url:
        owner = browser.new_context()
        if mode == "test-channel":
            owner.add_init_script(TEST_CHANNEL)
        seed = owner.new_page()
        signals = []
        seed.on("request", lambda r: signals.append(r.url) if "/signal/" in r.url else None)
        seed.goto(url)
        expect(seed.get_by_role("heading", name="Public release guide")).to_be_visible()
        with expect_http_error(404):
            urlopen(url + "/join")
        load(seed, "Local server")
        expect(seed.locator("#sections")).to_contain_text("Server-side API")
        load(seed, "Browser cache")
        assert not signals
        expect(seed.locator("#downloaded")).to_have_text(seed.locator("#size").inner_text())
        seed.locator("#share").check()
        expect(seed.locator("#share-status")).to_contain_text("Sharing enabled")
        receiver = owner if mode == "test-channel" else browser.new_context()
        visitor = receiver.new_page()
        if mode == "test-channel":
            visitor.add_init_script('window.name = "receiver"')
        visitors_asset_requests = []
        visitor.on("request", lambda request: visitors_asset_requests.append(request.url)
                   if "/assets/guide." in request.url else None)
        visitor.goto(url)
        visitor.locator("#receive").check()
        if mode == "fallback":
            visitor.route("**/signal/send", lambda route: route.abort())
            load(visitor, "Local server")
            assert len(visitors_asset_requests) == 1
            seed.locator("#share").uncheck()
            expect(seed.locator("#share-status")).to_have_text("Sharing stopped.")
            seed.close()
        else:
            load(visitor, "Browser peer")
            expect(visitor.locator("#downloaded")).to_have_text("0 B")
            assert not visitors_asset_requests, visitors_asset_requests
            expect(seed.locator("#shared")).not_to_have_text("0 B")
            seed.locator("#share").uncheck()
            expect(seed.locator("#share-status")).to_have_text("Sharing stopped.")
            seed.close()
            visitor.get_by_role("button", name="Clear asset cache").click()
            load(visitor, "Local server")
            assert len(visitors_asset_requests) == 1

            # A peer sends the right number of bytes with the wrong digest.
            bad_peer = owner.new_page()
            bad_peer.add_init_script("""
              const send = RTCDataChannel.prototype.send;
              RTCDataChannel.prototype.send = function (data) {
                if (data instanceof Uint8Array && !window.mutated) {
                  window.mutated = true;
                  data = data.slice();
                  data[0] ^= 1;
                }
                return send.call(this, data);
              };
            """)
            bad_peer.goto(url)
            load(bad_peer, "Browser cache")
            bad_peer.locator("#share").check()
            expect(bad_peer.locator("#share-status")).to_contain_text("Sharing enabled")
            visitor.get_by_role("button", name="Clear asset cache").click()
            load(visitor, "Local server")
            assert bad_peer.evaluate("window.mutated") and len(visitors_asset_requests) == 2
            bad_peer.close()

        visitor.get_by_label("New note").fill("   ")
        visitor.get_by_role("button", name="Save note").click()
        expect(visitor.locator("#api-status")).to_contain_text("nonempty")
        visitor.get_by_label("New note").fill(NOTE)
        visitor.get_by_role("button", name="Save note").click()
        expect(visitor.locator("#api-status")).to_have_text("Saved on the server.")
        assert NOTE in json.loads((directory / "notes.json").read_text())
        visitor.wait_for_function("navigator.serviceWorker.controller !== null")
        receiver.set_offline(True)
        visitor.reload(wait_until="domcontentloaded")
        load(visitor, "Browser cache")
        expect(visitor.locator("#api-status")).to_contain_text("Server unavailable", timeout=8000)
        expect(visitor.locator("#notes")).to_have_text("")
        receiver.close()
        if receiver is not owner:
            owner.close()
    with app(directory) as url:
        with urlopen(url + "/api/notes") as response:
            assert response.headers["Cache-Control"] == "no-store"
            assert NOTE in json.load(response)


def test_remote(browser, directory):
    result = subprocess.run(
        [str(BINARY), "--export-assets", str(directory / "exported")],
        check=True, capture_output=True, text=True,
    )
    asset = Path(result.stdout.strip())
    hits = []

    class ObjectHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            if self.path != "/" + asset.name:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Access-Control-Allow-Origin", self.headers["Origin"])
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(asset.read_bytes())

    with ThreadingHTTPServer(("127.0.0.1", 0), ObjectHandler) as objects:
        Thread(target=objects.serve_forever, daemon=True).start()
        try:
            with app(directory, ASSET_BASE=f"http://127.0.0.1:{objects.server_port}") as url:
                with expect_http_error(404):
                    urlopen(url + "/assets/" + asset.name)
                context = browser.new_context()
                page = context.new_page()
                page.goto(url)
                load(page, "Object storage")
                load(page, "Browser cache")
                assert hits == ["/" + asset.name]
                page.set_viewport_size({"width": 320, "height": 700})
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                page.evaluate("""async () => {
                    const cache = await caches.open("relay-public-v1");
                    const [key] = await cache.keys();
                    await cache.put(key, new Response("broken"));
                }""")
                load(page, "Object storage")
                assert len(hits) == 2
                page.evaluate("() => { caches.open = async () => { throw Error('blocked'); }; }")
                load(page, "Object storage")
                expect(page.locator("#asset-status")).to_contain_text("cache unavailable")
                page.locator("#clear").click()
                expect(page.locator("#asset-status")).to_contain_text("Could not clear")
                assert len(hits) == 3
                context.close()
        finally:
            objects.shutdown()


@contextmanager
def expect_http_error(status):
    try:
        yield
    except HTTPError as error:
        assert error.code == status
    else:
        raise AssertionError(f"Expected HTTP {status}")


def main():
    mode = os.environ.get("RELAY_TEST_MODE", "native")
    if mode not in {"native", "fallback", "test-channel"}:
        raise ValueError("Unknown RELAY_TEST_MODE")
    with tempfile.TemporaryDirectory() as folder, sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=os.environ.get("CHROMIUM_BINARY"), headless=True,
        )
        try:
            directory = Path(folder)
            test_local(browser, directory, mode)
            test_remote(browser, directory)
        finally:
            browser.close()
    peer_check = "forced signaling failure" if mode == "fallback" else "peer delivery and corruption fallback"
    print(f"PASS ({mode}): {peer_check}, offline cache, persistent notes and direct object delivery")


if __name__ == "__main__":
    main()
