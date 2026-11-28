"use strict";
const http = require("node:http");
const fs = require("node:fs");
const path = require("node:path");
const { createHash, randomBytes } = require("node:crypto");

const digest = bytes => createHash("sha256").update(bytes).digest("hex");
const token = () => randomBytes(16).toString("hex");
const atlas = Buffer.from(JSON.stringify({
  routes: Array.from({ length: 96 }, (_, i) => ({
    name: ["Juniper Ridge", "Copper Canyon", "Blue Mesa", "Saguaro Pass"][i % 4] + " · Trail " + (i + 1),
    distance: (1.5 + (i * 23 % 130) / 19).toFixed(1) + " mi",
    description: "Fictional public atlas entry. This archived record is content-addressed and can be shared by a browser. " +
      "No personal data or server-generated responses are included in the public atlas dataset."
  }))
}));
const sha256 = digest(atlas);
const assetKey = "atlas." + sha256 + ".json";
const assetPath = "/assets/" + assetKey;
const base = process.env.ASSET_BASE ? new URL(process.env.ASSET_BASE) : null;
if (base && (base.username || base.password || base.search || base.hash ||
    (base.protocol !== "https:" && !(base.protocol === "http:" && ["localhost", "127.0.0.1", "[::1]"].includes(base.hostname))))) {
  throw new Error("ASSET_BASE must be a public HTTPS base URL, or loopback HTTP for testing");
}
const stun = process.env.STUN_URL || "";
if (stun && !/^stuns?:[^/\s]+$/.test(stun)) throw new Error("Invalid STUN_URL");
if (process.env.EXPORT_ASSETS) {
  fs.mkdirSync(process.env.EXPORT_ASSETS, { recursive: true });
  const name = path.join(process.env.EXPORT_ASSETS, assetKey);
  fs.writeFileSync(name, atlas);
  console.log(name);
} else {
  start();
}

function start() {
  const notesFile = process.env.DATA_FILE || path.join(__dirname, "relay-notes.json");
  let notes = ["This note lives on the server."];
  try {
    notes = JSON.parse(fs.readFileSync(notesFile, "utf8"));
    if (!Array.isArray(notes) || notes.length > 50 || notes.some(note => typeof note !== "string")) {
      throw new Error("Invalid notes file");
    }
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
  }
  const peers = new Map();
  let polls = 0;
  const online = peer => peer && Date.now() - peer.seen < 24000;
  const port = Number(process.env.PORT || 8080);
  const host = process.env.HOST || "127.0.0.1";
  const remoteURL = base ? base.href.replace(/\/+$/, "") + "/" + assetKey : assetPath;
  const manifest = { size: atlas.length, hash: sha256, path: assetPath, url: remoteURL, remote: Boolean(base), stun };
  const app = "'use strict';(" + browserMain.toString() + ")(" + JSON.stringify(manifest) + ");";
  const appPath = "/app." + digest(app).slice(0, 24) + ".js";
  const cssPath = "/styles." + digest(styles()).slice(0, 24) + ".css";
  const shell = html(appPath, cssPath);
  const version = digest(shell + offlineWorker.toString()).slice(0, 24);
  const worker = "(" + offlineWorker.toString() + ")(" + JSON.stringify([version, appPath, cssPath]) + ");";
  const immutable = "public, max-age=31536000, immutable";
  const policy = "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'" +
    (base ? " " + base.origin : "") + "; worker-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'";

  const server = http.createServer(async (req, res) => {
    res.setHeader("X-Content-Type-Options", "nosniff");
    res.setHeader("Content-Security-Policy", policy);
    res.setHeader("Referrer-Policy", "no-referrer");
    const route = (req.url || "").split("?")[0];
    const post = req.method === "POST";
    const get = req.method === "GET";
    try {
      if (get && route === "/") return output(res, 200, shell, "text/html; charset=utf-8", "no-cache");
      if (get && route === appPath) return output(res, 200, app, "text/javascript; charset=utf-8", immutable);
      if (get && route === cssPath) return output(res, 200, styles(), "text/css; charset=utf-8", immutable);
      if (get && route === "/sw.js") return output(res, 200, worker, "text/javascript; charset=utf-8", "no-cache");
      if (get && !base && route === assetPath) return output(res, 200, atlas, "application/json", immutable);
      if (post) {
        const origin = req.headers.origin;
        if (req.headers["sec-fetch-site"] === "cross-site" ||
            (origin && new URL(origin).host !== (process.env.PUBLIC_HOST || req.headers.host))) {
          return output(res, 403, "Origin denied");
        }
      }
      if (route === "/api/notes") {
        if (get) return json(res, notes);
        if (post) {
          const input = await readJSON(req, 2048);
          const note = typeof input.text === "string" ? input.text.trim() : "";
          if (!note || note.length > 160) return output(res, 400, "Enter 1 to 160 characters");
          if (notes.length >= 50) return output(res, 409, "Notebook is full");
          const next = [...notes, note];
          const temporary = notesFile + "." + token() + ".tmp";
          try {
            fs.writeFileSync(temporary, JSON.stringify(next), { mode: 0o600, flag: "wx" });
            fs.renameSync(temporary, notesFile);
          } finally {
            if (fs.existsSync(temporary)) fs.unlinkSync(temporary);
          }
          notes = next;
          return json(res, notes);
        }
      }
      if (post && route === "/signal/join") {
        const input = await readJSON(req, 200);
        if (typeof input.seed !== "boolean") return output(res, 400, "Expected seed option");
        for (const [id, peer] of peers) {
          if (!online(peer)) peers.delete(id);
        }
        if (peers.size >= 48) return output(res, 503, "Signaling is full");
        const id = token();
        const secret = token();
        peers.set(id, { id, secret, seed: input.seed, seen: Date.now(), queue: [], waiter: null });
        return json(res, { id, secret });
      }
      if (route.startsWith("/signal/")) {
        const own = peers.get(req.headers["x-peer-id"]);
        if (!online(own) || req.headers.authorization !== "Bearer " + own.secret) {
          return output(res, 401, "Join signaling first");
        }
        own.seen = Date.now();
        if (get && route === "/signal/seeds") {
          return json(res, [...peers.values()].filter(peer => peer !== own && peer.seed && online(peer))
            .slice(0, 3).map(peer => peer.id));
        }
        if (get && route === "/signal/poll") {
          if (own.waiter || polls >= 64) return output(res, 429, "Poll already active or server busy");
          if (own.queue.length) return json(res, own.queue.shift());
          polls++;
          const timer = setTimeout(() => output(res, 204, ""), 9000);
          own.waiter = message => json(res, message);
          res.once("close", () => {
            clearTimeout(timer);
            own.waiter = null;
            polls--;
          });
          return;
        }
        if (post && route === "/signal/send") {
          const { to, type, sdp } = await readJSON(req, 15000);
          const target = peers.get(to);
          const allowed = online(target) && peers.get(own.id) === own &&
            ((type === "offer" && !own.seed && target.seed) || (type === "answer" && own.seed && !target.seed));
          if (!allowed || typeof sdp !== "string" || sdp.length > 8192) return output(res, 400, "Invalid signal");
          if (target.waiter) {
            const deliver = target.waiter;
            target.waiter = null;
            deliver({ from: own.id, type, sdp });
          } else if (target.queue.length < 6) {
            target.queue.push({ from: own.id, type, sdp });
          } else {
            return output(res, 429, "Peer is busy");
          }
          return output(res, 204, "");
        }
        if (post && route === "/signal/leave") {
          peers.delete(own.id);
          return output(res, 204, "");
        }
      }
      return output(res, 404, "Not found");
    } catch (error) {
      if (!error.status) console.error(error);
      if (!res.headersSent) {
        return output(res, error.status || 500, error.status ? error.message : "Server error");
      }
      res.end();
    }
  });
  server.requestTimeout = 15000;
  server.headersTimeout = 8000;
  server.listen(port, host, () => console.log("Asset Relay on http://" + host + ":" + port));
}

async function readJSON(req, limit) {
  if ((req.headers["content-type"] || "").split(";")[0] !== "application/json") {
    throw Object.assign(new Error("Expected JSON"), { status: 415 });
  }
  const parts = [];
  let count = 0;
  for await (const chunk of req) {
    count += chunk.length;
    if (count > limit) throw Object.assign(new Error("Request too large"), { status: 413 });
    parts.push(chunk);
  }
  try {
    const value = JSON.parse(Buffer.concat(parts));
    if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error();
    return value;
  } catch {
    throw Object.assign(new Error("Invalid JSON"), { status: 400 });
  }
}

function output(res, status, body, type = "text/plain; charset=utf-8", cache = "no-store") {
  if (res.writableEnded || res.destroyed) return;
  res.writeHead(status, { "Content-Type": type, "Cache-Control": cache });
  res.end(body);
}

function json(res, value) {
  output(res, 200, JSON.stringify(value), "application/json");
}

function html(appPath, cssPath) {
  return '<!doctype html><html lang="en"><head><meta charset="utf-8">' +
    '<meta name="viewport" content="width=device-width, initial-scale=1"><title>Asset Relay</title>' +
    '<link rel="stylesheet" href="' + cssPath + '"><script defer src="' + appPath + '"></script></head>' +
    '<body><header><strong>Asset Relay</strong><span id="online"></span></header><main>' +
    '<h1>Static delivery, in the browser.</h1>' +
    '<p class="lede">Load a public atlas to see whether it came from storage, another browser, or your own cache.</p>' +
    '<div class="metrics"><div>Last source<strong id="source">—</strong></div>' +
    '<div>Public asset<strong id="size">—</strong></div><div>Shared this session<strong id="shared">0 B</strong></div></div>' +
    '<div class="panels"><section><h2>Desert Trail Atlas</h2><p>A catalog of fictional desert routes.</p>' +
    '<div class="actions"><button id="load">Load atlas</button><button id="clear" class="secondary">Clear asset cache</button></div>' +
    '<p id="asset-status" role="status"></p><ul id="routes"></ul>' +
    '<label><input id="share" type="checkbox" disabled> Share verified atlas while this tab is open</label>' +
    '<p id="share-status" role="status"></p></section><section><h2>Server notes</h2>' +
    '<p>These notes are read and saved through the server API.</p><ul id="notes"></ul>' +
    '<form id="form"><label for="note">New note</label><input id="note" maxlength="160" required>' +
    '<div class="actions"><button type="submit">Save note</button>' +
    '<button type="button" id="refresh" class="secondary">Refresh</button></div></form>' +
    '<p id="api-status" role="status"></p></section></div></main></body></html>';
}

function styles() {
  return 'html{background:#f2f3ef;color:#222b28;font:16px/1.5 system-ui,sans-serif}body{margin:0}*{box-sizing:border-box}' +
    'main,header{max-width:1080px;margin:auto;padding-inline:clamp(18px,6vw,64px)}header{padding-block:22px;' +
    'display:flex;justify-content:space-between;border-bottom:1px solid #cdd5cf}main{padding-block:42px}' +
    'h1,h2,p{margin:0}h1{font:400 clamp(36px,6vw,66px)/1.02 Georgia,serif;letter-spacing:-.05em}' +
    'h2{font:400 30px/1.2 Georgia,serif;margin-bottom:7px}p{color:#485853}p.lede{margin-top:12px}' +
    '.metrics{display:grid;grid-template-columns:repeat(3,1fr);margin:28px 0 21px;border-block:1px solid #cdd5cf}' +
    '.metrics div{padding:12px;font-size:13px}.metrics strong{display:block;font-size:clamp(16px,3vw,25px)}' +
    '.panels{display:grid;grid-template-columns:1.25fr 1fr;gap:18px;align-items:start}' +
    'section{background:#fafbf8;border:1px solid #cdd5cf;border-radius:12px;padding:clamp(16px,3vw,26px);overflow-wrap:anywhere}' +
    '.actions{display:flex;gap:8px;flex-wrap:wrap;margin:12px 0}button,input{font:inherit}button{cursor:pointer;' +
    'background:#254f48;color:white;border:1px solid #254f48;border-radius:5px;padding:7px 11px}button:disabled{opacity:.5}' +
    'button.secondary{background:transparent;color:#254f48}input:not([type=checkbox]){display:block;width:100%;' +
    'border:1px solid #a8bab2;border-radius:4px;padding:7px;margin-top:3px;background:white}ul{padding-left:21px}' +
    '[role=status]{margin-top:10px;font-size:13px;min-height:1.2em}@media(max-width:690px){.panels{grid-template-columns:1fr}}';
}

function offlineWorker([version, app, css]) {
  const key = "relay-shell-" + version;
  self.addEventListener("install", event => event.waitUntil((async () => {
    await (await caches.open(key)).addAll(["/", app, css]);
    await self.skipWaiting();
  })()));
  self.addEventListener("activate", event => event.waitUntil((async () => {
    await Promise.all((await caches.keys()).filter(name => name.startsWith("relay-shell-") && name !== key)
      .map(name => caches.delete(name)));
    await self.clients.claim();
  })()));
  self.addEventListener("fetch", event => {
    const url = new URL(event.request.url);
    if (event.request.method !== "GET" || url.origin !== location.origin || url.search ||
        !["/", app, css].includes(url.pathname)) return;
    event.respondWith((async () => {
      const cache = await caches.open(key);
      if (url.pathname !== "/") return await cache.match(event.request) || fetch(event.request);
      try { return await fetch(event.request); }
      catch { return await cache.match("/") || Response.error(); }
    })());
  });
}

function browserMain(asset) {
  const $ = id => document.getElementById(id);
  const timeout = ms => AbortSignal.timeout(ms);
  const format = n => n >= 1024 ? (n / 1024).toFixed(1) + " KiB" : n + " B";
  const set = (id, value) => { $(id).textContent = value; };
  const cacheName = "relay-public-v1";
  let copy;
  let room;
  let sent = 0;
  function status() { set("online", navigator.onLine ? "Online" : "Offline"); }
  status();
  addEventListener("online", status);
  addEventListener("offline", status);
  set("size", format(asset.size));
  if (navigator.serviceWorker) navigator.serviceWorker.register("/sw.js").catch(() => {});

  async function signal(action, session, body, abort) {
    const headers = {};
    if (session) {
      headers["X-Peer-ID"] = session.id;
      headers.Authorization = "Bearer " + session.secret;
    }
    if (body) headers["Content-Type"] = "application/json";
    const response = await fetch("/signal/" + action, {
      method: body || action === "leave" ? "POST" : "GET",
      body: body && JSON.stringify(body), headers, signal: abort,
      cache: "no-store", keepalive: action === "leave"
    });
    if (!response.ok) throw new Error("Signaling unavailable");
    return response.status === 204 ? null : response.json();
  }

  function rtc() {
    return new RTCPeerConnection({ iceServers: asset.stun ? [{ urls: asset.stun }] : [] });
  }

  async function localSDP(pc, description, abort) {
    await pc.setLocalDescription(description);
    while (pc.iceGatheringState !== "complete") {
      abort.throwIfAborted();
      await new Promise(resolve => setTimeout(resolve, 40));
    }
    return pc.localDescription.sdp;
  }

  async function peerDownload() {
    if (!navigator.onLine || !window.RTCPeerConnection) return;
    const abort = timeout(3000);
    const session = await signal("join", null, { seed: false }, abort);
    let pc;
    try {
      const [to] = await signal("seeds", session, null, abort);
      if (!to) return;
      pc = rtc();
      const channel = pc.createDataChannel("atlas");
      channel.binaryType = "arraybuffer";
      const received = new Promise((resolve, reject) => {
        const bytes = new Uint8Array(asset.size);
        let size = 0;
        const fail = () => reject(new Error("Peer transfer interrupted"));
        abort.addEventListener("abort", fail, { once: true });
        channel.onclose = fail;
        channel.onopen = () => channel.send(asset.hash);
        channel.onmessage = ({data}) => {
          if (!(data instanceof ArrayBuffer) || !data.byteLength || data.byteLength > 8192 ||
              size + data.byteLength > bytes.length) return fail();
          bytes.set(new Uint8Array(data), size);
          size += data.byteLength;
          if (size === bytes.length) resolve(bytes);
        };
      });
      received.catch(() => {});
      const sdp = await localSDP(pc, await pc.createOffer(), abort);
      await signal("send", session, { to, type: "offer", sdp }, abort);
      const answer = await signal("poll", session, null, abort);
      if (answer?.from !== to || answer.type !== "answer") throw new Error("Peer unavailable");
      await pc.setRemoteDescription({ type: "answer", sdp: answer.sdp });
      return await received;
    } finally {
      pc?.close();
      signal("leave", session).catch(() => {});
    }
  }

  async function answer(state, offer) {
    const pc = rtc();
    state.connections.add(pc);
    const abort = timeout(4400);
    const close = () => {
      clearTimeout(timer);
      state.connections.delete(pc);
      pc.close();
    };
    const timer = setTimeout(close, 6000);
    pc.ondatachannel = ({channel}) => {
      channel.onclose = close;
      channel.onmessage = ({data}) => {
        channel.onmessage = null;
        if (data !== asset.hash || channel.label !== "atlas") return close();
        try {
          for (let offset = 0; offset < state.bytes.length; offset += 8192) {
            channel.send(state.bytes.subarray(offset, offset + 8192));
          }
          sent += state.bytes.length;
          set("shared", format(sent));
        } catch { close(); }
      };
    };
    try {
      await pc.setRemoteDescription({ type: "offer", sdp: offer.sdp });
      const sdp = await localSDP(pc, await pc.createAnswer(), abort);
      await signal("send", state.session, { to: offer.from, type: "answer", sdp }, abort);
    } catch { close(); }
  }

  function stopSharing() {
    const state = room;
    room = null;
    $("share").checked = false;
    if (!state) return;
    state.abort.abort();
    for (const pc of state.connections) pc.close();
    if (state.session) signal("leave", state.session).catch(() => {});
  }
  addEventListener("pagehide", stopSharing);
  $("share").onchange = async () => {
    if (!$("share").checked) {
      stopSharing();
      set("share-status", "Sharing stopped.");
      return;
    }
    const state = { bytes: copy, connections: new Set(), abort: new AbortController() };
    room = state;
    try {
      state.session = await signal("join", null, { seed: true }, state.abort.signal);
      if (room !== state) return;
      set("share-status", "Sharing enabled. Load the atlas in a fresh browser profile.");
      while (room === state) {
        const offer = await signal("poll", state.session, null, state.abort.signal);
        if (offer?.type === "offer" && state.connections.size < 2) answer(state, offer).catch(() => {});
      }
    } catch {
      if (room === state) {
        stopSharing();
        set("share-status", "Sharing disconnected.");
      }
    }
  };

  async function verify(bytes) {
    if (bytes.length !== asset.size) throw new Error("Unexpected asset size");
    const hash = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
    if ([...hash].map(n => n.toString(16).padStart(2, "0")).join("") !== asset.hash) {
      throw new Error("Asset verification failed");
    }
    return bytes;
  }

  async function readAsset(response) {
    if (!response.ok || !response.body) throw new Error("Asset unavailable");
    const reader = response.body.getReader();
    const bytes = new Uint8Array(asset.size);
    let length = 0;
    try {
      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        if (length + value.length > bytes.length) {
          await reader.cancel();
          throw new Error("Asset exceeded its expected size");
        }
        bytes.set(value, length);
        length += value.length;
      }
    } finally { reader.releaseLock(); }
    return verify(bytes.subarray(0, length));
  }

  function render(id, values) {
    $(id).replaceChildren(...values.map(value => {
      const item = document.createElement("li");
      item.textContent = value;
      return item;
    }));
  }

  $("load").onclick = async () => {
    $("load").disabled = $("clear").disabled = true;
    set("source", "—");
    set("asset-status", "Looking up the atlas…");
    try {
      const cache = await caches.open(cacheName);
      const cached = await cache.match(asset.path);
      let bytes;
      let source = "Browser cache";
      if (cached) {
        try { bytes = await readAsset(cached); }
        catch { await cache.delete(asset.path); }
      }
      if (!bytes) {
        source = "Browser peer";
        try {
          const peer = await peerDownload();
          if (peer) bytes = await verify(peer);
        } catch {}
      }
      if (!bytes) {
        source = asset.remote ? "Object storage" : "Local server";
        bytes = await readAsset(await fetch(asset.url, {
          cache: "no-store", credentials: "omit", redirect: "error", signal: timeout(8000)
        }));
      }
      await cache.put(asset.path, new Response(bytes));
      copy = bytes;
      const { routes } = JSON.parse(new TextDecoder().decode(bytes));
      render("routes", routes.slice(0, 6).map(route => route.name + " · " + route.distance));
      set("source", source);
      set("asset-status", "SHA-256 verified. Showing 6 of " + routes.length + " routes.");
      $("share").disabled = !window.RTCPeerConnection;
    } catch (error) {
      set("asset-status", "Atlas unavailable. " + error.message);
    } finally { $("load").disabled = $("clear").disabled = false; }
  };

  $("clear").onclick = async () => {
    stopSharing();
    $("share").disabled = true;
    copy = null;
    await (await caches.open(cacheName)).delete(asset.path);
    render("routes", []);
    set("source", "—");
    set("asset-status", "Atlas removed from browser cache.");
    set("share-status", "");
  };

  async function notes(text) {
    try {
      const options = { cache: "no-store", signal: timeout(5000) };
      if (text !== undefined) Object.assign(options, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ text })
      });
      const response = await fetch("/api/notes", options);
      if (!response.ok) throw new Error(await response.text());
      render("notes", await response.json());
      set("api-status", text === undefined ? "Read from the server." : "Saved on the server.");
      if (text !== undefined) $("note").value = "";
    } catch { set("api-status", "Server unavailable or note could not be saved."); }
  }
  $("refresh").onclick = () => notes();
  $("form").onsubmit = event => {
    event.preventDefault();
    notes($("note").value);
  };
  notes();
}
