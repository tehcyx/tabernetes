// relay-bench-server is a loopback-only measurement fixture for the production
// relay handler. It is not a deployment server or an S3 API implementation.
package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"runtime"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/fzakaria/tabernetes/internal/relay"
)

const statsPath = "/__bench/stats"

type counters struct {
	Requests           uint64         `json:"requests"`
	Completed          uint64         `json:"completed_requests"`
	Active             uint64         `json:"active_requests"`
	PeakActive         uint64         `json:"peak_active_requests"`
	RequestBodyBytes   uint64         `json:"request_body_bytes"`
	ResponseBodyBytes  uint64         `json:"response_body_bytes"`
	Canceled           uint64         `json:"canceled_requests"`
	ResponseWriteError uint64         `json:"response_write_errors"`
	StatusCodes        map[int]uint64 `json:"status_codes"`
	DurationMS         float64        `json:"duration_ms"`
}

type runtimeStats struct {
	Goroutines     int    `json:"goroutines"`
	HeapAllocBytes uint64 `json:"heap_alloc_bytes"`
	HeapSysBytes   uint64 `json:"heap_sys_bytes"`
	SystemBytes    uint64 `json:"system_bytes"`
	HeapObjects    uint64 `json:"heap_objects"`
	NumGC          uint32 `json:"num_gc"`
	GCPauseTotalNS uint64 `json:"gc_pause_total_ns"`
}

type snapshot struct {
	SchemaVersion int                  `json:"schema_version"`
	Role          string               `json:"role"`
	UptimeSeconds float64              `json:"uptime_seconds"`
	Total         counters             `json:"total"`
	ByCategory    map[string]*counters `json:"by_category"`
	ByRoute       map[string]*counters `json:"by_route"`
	Runtime       runtimeStats         `json:"runtime"`
}

type accounting struct {
	mu         sync.Mutex
	started    time.Time
	role       string
	total      *counters
	byCategory map[string]*counters
	byRoute    map[string]*counters
}

func newCounters() *counters {
	return &counters{StatusCodes: make(map[int]uint64)}
}

func newAccounting(role string) *accounting {
	a := &accounting{started: time.Now(), role: role, total: newCounters(), byCategory: make(map[string]*counters), byRoute: make(map[string]*counters)}
	for _, category := range []string{"asset", "signaling", "shell", "api", "other"} {
		a.byCategory[category] = newCounters()
	}
	return a
}

func (a *accounting) category(path string) string {
	switch {
	case strings.HasPrefix(path, "/assets/"), a.role == "object" && strings.HasPrefix(path, "/guide."):
		return "asset"
	case strings.HasPrefix(path, "/signal/"):
		return "signaling"
	case strings.HasPrefix(path, "/api/"):
		return "api"
	case path == "/", path == "/sw.js", strings.HasPrefix(path, "/app."), strings.HasPrefix(path, "/style."):
		return "shell"
	default:
		return "other"
	}
}

func copyCounters(src *counters) *counters {
	dst := *src
	dst.StatusCodes = make(map[int]uint64, len(src.StatusCodes))
	for status, count := range src.StatusCodes {
		dst.StatusCodes[status] = count
	}
	return &dst
}

func (a *accounting) snapshot() snapshot {
	a.mu.Lock()
	result := snapshot{SchemaVersion: 1, Role: a.role, UptimeSeconds: time.Since(a.started).Seconds(), Total: *copyCounters(a.total), ByCategory: make(map[string]*counters), ByRoute: make(map[string]*counters)}
	for name, count := range a.byCategory {
		result.ByCategory[name] = copyCounters(count)
	}
	for name, count := range a.byRoute {
		result.ByRoute[name] = copyCounters(count)
	}
	a.mu.Unlock()
	var memory runtime.MemStats
	runtime.ReadMemStats(&memory)
	result.Runtime = runtimeStats{Goroutines: runtime.NumGoroutine(), HeapAllocBytes: memory.HeapAlloc, HeapSysBytes: memory.HeapSys, SystemBytes: memory.Sys, HeapObjects: memory.HeapObjects, NumGC: memory.NumGC, GCPauseTotalNS: memory.PauseTotalNs}
	return result
}

type countingBody struct {
	io.ReadCloser
	add func(int)
}

func (body *countingBody) Read(buffer []byte) (int, error) {
	n, err := body.ReadCloser.Read(buffer)
	body.add(n)
	return n, err
}

type countingWriter struct {
	http.ResponseWriter
	status int
	head   bool
	add    func(int, bool)
}

func (w *countingWriter) Unwrap() http.ResponseWriter { return w.ResponseWriter }

func (w *countingWriter) WriteHeader(status int) {
	if w.status == 0 {
		w.status = status
		w.ResponseWriter.WriteHeader(status)
	}
}

func (w *countingWriter) Write(data []byte) (int, error) {
	if w.status == 0 {
		w.WriteHeader(http.StatusOK)
	}
	n, err := w.ResponseWriter.Write(data)
	counted := n
	if w.head {
		counted = 0
	}
	w.add(counted, err != nil)
	return n, err
}

func (a *accounting) wrap(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == statsPath {
			w.Header().Set("Cache-Control", "no-store")
			if r.Method != http.MethodGet {
				w.Header().Set("Allow", "GET")
				http.Error(w, "GET required", http.StatusMethodNotAllowed)
				return
			}
			w.Header().Set("Content-Type", "application/json")
			json.NewEncoder(w).Encode(a.snapshot())
			return
		}

		started := time.Now()
		a.mu.Lock()
		route := r.Method + " " + r.URL.Path
		if a.byRoute[route] == nil {
			a.byRoute[route] = newCounters()
		}
		groups := []*counters{a.total, a.byCategory[a.category(r.URL.Path)], a.byRoute[route]}
		for _, count := range groups {
			count.Requests++
			count.Active++
			if count.Active > count.PeakActive {
				count.PeakActive = count.Active
			}
		}
		a.mu.Unlock()
		if r.Body != nil {
			r.Body = &countingBody{ReadCloser: r.Body, add: func(n int) {
				a.mu.Lock()
				for _, count := range groups {
					count.RequestBodyBytes += uint64(n)
				}
				a.mu.Unlock()
			}}
		}
		writer := &countingWriter{ResponseWriter: w, head: r.Method == http.MethodHead, add: func(n int, failed bool) {
			a.mu.Lock()
			for _, count := range groups {
				count.ResponseBodyBytes += uint64(n)
				if failed {
					count.ResponseWriteError++
				}
			}
			a.mu.Unlock()
		}}
		defer func() {
			status := writer.status
			if status == 0 {
				status = http.StatusOK
			}
			a.mu.Lock()
			defer a.mu.Unlock()
			for _, count := range groups {
				count.Completed++
				count.Active--
				count.StatusCodes[status]++
				count.DurationMS += float64(time.Since(started)) / float64(time.Millisecond)
				if r.Context().Err() != nil {
					count.Canceled++
				}
			}
		}()
		next.ServeHTTP(writer, r)
	})
}

func objectHandler(name, digest string, data []byte) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Access-Control-Allow-Origin", "*")
		w.Header().Set("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
		w.Header().Set("Access-Control-Expose-Headers", "ETag, Content-Length, Cache-Control")
		w.Header().Set("Timing-Allow-Origin", "*")
		if r.URL.Path != "/"+name {
			http.NotFound(w, r)
			return
		}
		if r.Method == http.MethodOptions {
			w.WriteHeader(http.StatusNoContent)
			return
		}
		if r.Method != http.MethodGet && r.Method != http.MethodHead {
			w.Header().Set("Allow", "GET, HEAD, OPTIONS")
			http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("Cache-Control", "public, max-age=31536000, immutable")
		w.Header().Set("ETag", `"`+digest+`"`)
		http.ServeContent(w, r, name, time.Time{}, bytes.NewReader(data))
	})
}

func listenLoopback(address string) (net.Listener, error) {
	host, _, err := net.SplitHostPort(address)
	if err != nil {
		return nil, err
	}
	if host != "localhost" {
		ip := net.ParseIP(host)
		if ip == nil || !ip.IsLoopback() {
			return nil, errors.New("benchmark listener must use a loopback address")
		}
	}
	return net.Listen("tcp", address)
}

func run() error {
	listen := flag.String("listen", "127.0.0.1:0", "loopback listening address")
	assetFile := flag.String("asset-file", "", "public benchmark JSON fixture")
	assetBase := flag.String("asset-base", "", "public object base URL (origin role only)")
	stun := flag.String("stun", "", "optional STUN URL (origin role only)")
	noteFile := flag.String("relay-data", "", "benchmark notes file (origin role only)")
	role := flag.String("role", "origin", "origin or object")
	flag.Parse()
	if *assetFile == "" {
		return errors.New("--asset-file is required")
	}
	data, err := os.ReadFile(*assetFile)
	if err != nil {
		return err
	}
	if !json.Valid(data) {
		return errors.New("asset file must contain valid JSON")
	}
	checksum := sha256.Sum256(data)
	digest := hex.EncodeToString(checksum[:])
	name := "guide." + digest + ".json"
	var handler http.Handler
	switch *role {
	case "origin":
		if *noteFile == "" {
			return errors.New("--relay-data is required for origin role")
		}
		handler, err = relay.HandlerWithAsset(*assetBase, *stun, *noteFile, data)
		if err != nil {
			return err
		}
	case "object":
		handler = objectHandler(name, digest, data)
	default:
		return errors.New("--role must be origin or object")
	}
	listener, err := listenLoopback(*listen)
	if err != nil {
		return err
	}
	defer listener.Close()
	// Match runRelay's HTTP deadlines so idle connections and long polls have
	// the same lifecycle in the fixture as in the production relay process.
	server := &http.Server{
		Handler:           newAccounting(*role).wrap(handler),
		ReadHeaderTimeout: 4 * time.Second,
		ReadTimeout:       15 * time.Second,
		WriteTimeout:      20 * time.Second,
		IdleTimeout:       45 * time.Second,
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	go func() {
		<-ctx.Done()
		shutdown, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		if server.Shutdown(shutdown) != nil {
			server.Close()
		}
	}()
	ready := struct {
		URL        string `json:"url"`
		Role       string `json:"role"`
		PID        int    `json:"pid"`
		ObjectName string `json:"object_name"`
		SHA256     string `json:"sha256"`
		SizeBytes  int    `json:"size_bytes"`
	}{URL: "http://" + listener.Addr().String(), Role: *role, PID: os.Getpid(), ObjectName: name, SHA256: digest, SizeBytes: len(data)}
	if err := json.NewEncoder(os.Stdout).Encode(ready); err != nil {
		return err
	}
	if err := server.Serve(listener); err != nil && !errors.Is(err, http.ErrServerClosed) {
		return err
	}
	return nil
}

func main() {
	log.SetFlags(0)
	if err := run(); err != nil {
		fmt.Fprintln(os.Stderr, "relay-bench-server:", err)
		os.Exit(1)
	}
}
