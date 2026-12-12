"use strict";

(function browserMain(asset) {
  const $ = (id) => document.getElementById(id);
  const timeout = (ms) => AbortSignal.timeout(ms);
  const format = (n) => (n >= 1024 ? (n / 1024).toFixed(1) + " KiB" : n + " B");
  const set = (id, value) => {
    $(id).textContent = value;
  };
  const cacheName = "relay-public-v1";
  let copy;
  let room;
  let sent = 0;
  let downloaded = 0;
  $("receive").disabled = !window.RTCPeerConnection;
  async function publicCache() {
    try {
      return await caches.open(cacheName);
    } catch {
      return null;
    }
  }
  function status() {
    set("online", navigator.onLine ? "Online" : "Offline");
  }
  status();
  addEventListener("online", status);
  addEventListener("offline", status);
  set("size", format(asset.size));
  if (navigator.serviceWorker) navigator.serviceWorker.register("/sw.js").catch(() => {});

  async function signal(action, session, body, abort) {
    const headers = {};
    if (session) {
      headers["X-Peer-ID"] = session.id;
      headers.Authorization = "Bearer " + session.token;
    }
    if (body) headers["Content-Type"] = "application/json";
    const response = await fetch("/signal/" + action, {
      method: body || action === "leave" ? "POST" : "GET",
      body: body && JSON.stringify(body),
      headers,
      signal: abort,
      cache: "no-store",
      keepalive: action === "leave",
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
      await new Promise((resolve) => setTimeout(resolve, 40));
    }
    return pc.localDescription.sdp;
  }

  async function peerDownload() {
    if (!$("receive").checked || !navigator.onLine || !window.RTCPeerConnection) return;
    const abort = timeout(3000);
    const session = await signal("register", null, { seed: false }, abort);
    let pc;
    try {
      const [to] = await signal("peers", session, null, abort);
      if (!to) return;
      pc = rtc();
      const channel = pc.createDataChannel("release-guide");
      channel.binaryType = "arraybuffer";
      const received = new Promise((resolve, reject) => {
        const bytes = new Uint8Array(asset.size);
        let size = 0;
        const fail = () => reject(new Error("Peer transfer interrupted"));
        abort.addEventListener("abort", fail, { once: true });
        channel.onclose = fail;
        channel.onopen = () => channel.send(asset.hash);
        channel.onmessage = ({ data }) => {
          if (
            !(data instanceof ArrayBuffer) ||
            !data.byteLength ||
            data.byteLength > 8192 ||
            size + data.byteLength > bytes.length
          )
            return fail();
          bytes.set(new Uint8Array(data), size);
          size += data.byteLength;
          if (size === bytes.length) resolve(bytes);
        };
      });
      received.catch(() => {});
      const sdp = await localSDP(pc, await pc.createOffer(), abort);
      await signal("send", session, { peer: to, type: "offer", sdp }, abort);
      const answer = await signal("poll", session, null, abort);
      if (answer?.peer !== to || answer.type !== "answer") throw new Error("Peer unavailable");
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
    pc.ondatachannel = ({ channel }) => {
      pc.ondatachannel = (extra) => extra.channel.close();
      channel.onclose = close;
      channel.onmessage = ({ data }) => {
        channel.onmessage = null;
        if (room !== state || data !== asset.hash || channel.label !== "release-guide")
          return close();
        try {
          for (let offset = 0; offset < state.bytes.length; offset += 8192) {
            channel.send(state.bytes.subarray(offset, offset + 8192));
          }
          sent += state.bytes.length;
          set("shared", format(sent));
        } catch {
          close();
        }
      };
    };
    try {
      await pc.setRemoteDescription({ type: "offer", sdp: offer.sdp });
      const sdp = await localSDP(pc, await pc.createAnswer(), abort);
      await signal("send", state.session, { peer: offer.peer, type: "answer", sdp }, abort);
    } catch {
      close();
    }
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
      state.session = await signal("register", null, { seed: true }, state.abort.signal);
      if (room !== state) return;
      set("share-status", "Sharing enabled. Load the release guide in a fresh browser profile.");
      while (room === state) {
        const offer = await signal("poll", state.session, null, state.abort.signal);
        if (offer?.type === "offer" && state.connections.size < 2)
          answer(state, offer).catch(() => {});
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
    if ([...hash].map((n) => n.toString(16).padStart(2, "0")).join("") !== asset.hash) {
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
    } finally {
      reader.releaseLock();
    }
    return verify(bytes.subarray(0, length));
  }

  function render(id, values) {
    $(id).replaceChildren(
      ...values.map((value) => {
        const item = document.createElement("li");
        item.textContent = value;
        return item;
      }),
    );
  }

  $("load").onclick = async () => {
    $("load").disabled = $("clear").disabled = true;
    set("source", "—");
    set("asset-status", "Looking up the release guide…");
    try {
      if (!window.crypto?.subtle)
        throw new Error("Open over HTTPS or localhost to verify the guide.");
      const cache = await publicCache();
      const cached = await cache?.match(asset.path).catch(() => null);
      let bytes;
      let source = "Browser cache";
      if (cached) {
        try {
          bytes = await readAsset(cached);
        } catch {
          await cache.delete(asset.path).catch(() => {});
        }
      }
      if (!bytes) {
        source = "Browser peer";
        try {
          if ($("receive").checked) set("asset-status", "Looking for a peer…");
          const peer = await peerDownload();
          if (peer) bytes = await verify(peer);
        } catch {}
      }
      if (!bytes) {
        source = asset.remote ? "Object storage" : "Local server";
        set("asset-status", "Loading from " + source.toLowerCase() + "…");
        bytes = await readAsset(
          await fetch(asset.url, {
            cache: "no-store",
            credentials: "omit",
            redirect: "error",
            signal: timeout(8000),
          }),
        );
        downloaded += bytes.length;
        set("downloaded", format(downloaded));
      }
      let stored = source === "Browser cache";
      if (!stored && cache) {
        try {
          await cache.put(asset.path, new Response(bytes));
          stored = true;
        } catch {
          // The verified guide remains usable when storage is full or disabled.
        }
      }
      copy = bytes;
      const { sections } = JSON.parse(new TextDecoder().decode(bytes));
      $("sections").replaceChildren(
        ...sections.map(({ title, summary }) => {
          const item = document.createElement("li");
          const heading = document.createElement("strong");
          heading.textContent = title;
          item.append(heading, summary);
          return item;
        }),
      );
      set("source", source);
      set(
        "asset-status",
        "SHA-256 verified. " +
          sections.length +
          " sections." +
          (stored ? "" : " Browser cache unavailable."),
      );
      $("share").disabled = !window.RTCPeerConnection;
    } catch (error) {
      set("asset-status", "Release guide unavailable. " + error.message);
    } finally {
      $("load").disabled = $("clear").disabled = false;
    }
  };

  $("clear").onclick = async () => {
    stopSharing();
    $("share").disabled = true;
    copy = null;
    $("load").disabled = $("clear").disabled = true;
    try {
      await (await caches.open(cacheName)).delete(asset.path);
      set("asset-status", "Release guide removed from browser cache.");
    } catch {
      set("asset-status", "Could not clear browser cache.");
    } finally {
      $("load").disabled = $("clear").disabled = false;
    }
    render("sections", []);
    set("source", "—");
    set("share-status", "");
  };

  async function notes(text) {
    const controls = [...$("form").elements];
    controls.forEach((control) => (control.disabled = true));
    try {
      const options = { cache: "no-store", signal: timeout(5000) };
      if (text !== undefined)
        Object.assign(options, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ text }),
        });
      const response = await fetch("/api/notes", options);
      if (response.status === 409)
        return set("api-status", "Notebook full. The limit is 50 notes.");
      if (response.status === 400)
        return set("api-status", "Enter a nonempty note of up to 160 characters.");
      if (!response.ok) throw new Error("Notes unavailable");
      render("notes", await response.json());
      set("api-status", text === undefined ? "Read from the server." : "Saved on the server.");
      if (text !== undefined) $("note").value = "";
    } catch {
      set("api-status", "Server unavailable or note could not be saved.");
    } finally {
      controls.forEach((control) => (control.disabled = false));
    }
  }
  $("refresh").onclick = () => notes();
  $("form").onsubmit = (event) => {
    event.preventDefault();
    notes($("note").value);
  };
  notes();
})(__RELAY_MANIFEST__);
