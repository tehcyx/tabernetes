/* Instrument the real app without changing its peer timeout, chunk size or broker.
 * Binary send counters mean accepted by send(), not delivered on the wire.
 * __BENCH_CONFIG__ is replaced with a JSON object by the Python harness.
 */
(() => {
  const config = __BENCH_CONFIG__;
  const state = (window.__relayBench = {
    sentBinary: 0,
    receivedBinary: 0,
    sentProtocol: 0,
    receivedProtocol: 0,
    assetFetches: [],
    rtc: [],
    dropLeave: false,
  });
  const bytes = (value) =>
    typeof value === "string"
      ? new TextEncoder().encode(value).byteLength
      : (value?.byteLength ?? value?.size ?? 0);
  const open = caches.open.bind(caches);
  caches.open = (name) =>
    open(name === "relay-public-v1" ? name + "-bench-" + config.visitor : name);
  const fetch = window.fetch.bind(window);
  window.fetch = (input, init) => {
    const url = new URL(typeof input === "string" ? input : input.url, location.href);
    if (state.dropLeave && url.pathname === "/signal/leave")
      return Promise.reject(new Error("Benchmark abrupt departure: leave suppressed"));
    if (url.pathname === config.assetPath || url.href === config.assetURL)
      state.assetFetches.push({ at: performance.now(), cache: init?.cache || "default" });
    return fetch(input, init);
  };
  const Original = window.RTCPeerConnection;
  if (config.baseline) {
    window.RTCPeerConnection = undefined;
    return;
  }
  if (!Original) return;
  const watched = new WeakSet();
  function attach(channel) {
    if (watched.has(channel)) return channel;
    watched.add(channel);
    const send = channel.send.bind(channel);
    channel.send = (data) => {
      const result = send(data);
      state[typeof data === "string" ? "sentProtocol" : "sentBinary"] += bytes(data);
      return result;
    };
    const received = ({ data }) => {
      state[typeof data === "string" ? "receivedProtocol" : "receivedBinary"] += bytes(data);
    };
    if (channel.addEventListener) channel.addEventListener("message", received);
    else {
      let handler;
      Object.defineProperty(channel, "onmessage", {
        configurable: true,
        get: () =>
          handler &&
          ((event) => {
            received(event);
            return handler.call(channel, event);
          }),
        set: (value) => {
          handler = value;
        },
      });
    }
    return channel;
  }
  window.RTCPeerConnection = class InstrumentedPeerConnection extends Original {
    constructor(...args) {
      super(...args);
      const record = { data_channels: {}, candidate_pairs: {}, candidate_types: [], snapshots: 0 };
      state.rtc.push(record);
      const sample = () => {
        if (!this.getStats) return;
        this.getStats()
          .then((stats) => {
            record.snapshots++;
            stats.forEach((item) => {
              if (item.type === "data-channel" || item.type === "candidate-pair") {
                const table =
                  item.type === "data-channel" ? record.data_channels : record.candidate_pairs;
                const old = table[item.id] || {};
                table[item.id] = {
                  bytesSent: Math.max(old.bytesSent || 0, item.bytesSent || 0),
                  bytesReceived: Math.max(old.bytesReceived || 0, item.bytesReceived || 0),
                  state: item.state,
                  nominated: item.nominated,
                };
              }
              if (item.type === "local-candidate" || item.type === "remote-candidate") {
                const value = item.type + ":" + item.candidateType + ":" + item.protocol;
                if (!record.candidate_types.includes(value)) record.candidate_types.push(value);
              }
            });
          })
          .catch(() => {});
      };
      this.__benchSample = sample;
      this.__benchTimer = this.getStats ? setInterval(sample, 50) : null;
      if (this.addEventListener)
        this.addEventListener("datachannel", (event) => attach(event.channel));
      else {
        let handler;
        Object.defineProperty(this, "ondatachannel", {
          configurable: true,
          get: () =>
            handler &&
            ((event) => {
              attach(event.channel);
              return handler.call(this, event);
            }),
          set: (value) => {
            handler = value;
          },
        });
      }
    }
    createDataChannel(...args) {
      return attach(super.createDataChannel(...args));
    }
    close() {
      this.__benchSample?.();
      clearInterval(this.__benchTimer);
      return super.close();
    }
  };
})();
