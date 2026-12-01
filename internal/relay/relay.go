// Package relay serves public release assets and a server-side demo notebook.
package relay

import (
	"bytes"
	"crypto/rand"
	"crypto/sha256"
	"embed"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"
	"unicode/utf8"
)

//go:embed web/*
var web embed.FS

type asset struct {
	Path   string `json:"path"`
	URL    string `json:"url"`
	Hash   string `json:"hash"`
	Size   int    `json:"size"`
	Remote bool   `json:"remote"`
	STUN   string `json:"stun,omitempty"`
}

const immutable = "public, max-age=31536000, immutable"

var payload = webFile("guide.json")
var objectName = "guide." + hash(payload) + ".json"

type notebook struct {
	mu   sync.Mutex
	file string
	rows []string
}

func (n *notebook) open() error {
	n.rows = []string{"Public assets can travel between browsers. This note lives on the server."}
	f, err := os.Open(n.file)
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	if err != nil {
		return err
	}
	defer f.Close()
	d := json.NewDecoder(io.LimitReader(f, 64<<10))
	if err := d.Decode(&n.rows); err != nil {
		return err
	}
	if n.rows == nil || len(n.rows) > 50 || d.Decode(new(any)) != io.EOF {
		return errors.New("invalid relay note file")
	}
	return nil
}

func (n *notebook) append(note string) error {
	rows := append(append([]string{}, n.rows...), note)
	f, err := os.CreateTemp(filepath.Dir(n.file), ".asset-relay-")
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	if err := json.NewEncoder(f).Encode(rows); err != nil {
		f.Close()
		return err
	}
	if err := f.Sync(); err != nil {
		f.Close()
		return err
	}
	if err := f.Close(); err != nil {
		return err
	}
	if err := os.Rename(f.Name(), n.file); err != nil {
		return err
	}
	n.rows = rows
	return nil
}

func sendJSON(w http.ResponseWriter, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	json.NewEncoder(w).Encode(v)
}

func ownOrigin(r *http.Request) bool {
	if r.Header.Get("Sec-Fetch-Site") == "cross-site" {
		return false
	}
	origin := r.Header.Get("Origin")
	if origin == "" {
		return true
	}
	parsed, err := url.Parse(origin)
	return err == nil && parsed.Host == r.Host
}

func readJSON(w http.ResponseWriter, r *http.Request, v any, limit int64) bool {
	if contentType, _, _ := strings.Cut(r.Header.Get("Content-Type"), ";"); contentType != "application/json" {
		http.Error(w, "expected JSON", http.StatusUnsupportedMediaType)
		return false
	}
	d := json.NewDecoder(http.MaxBytesReader(w, r.Body, limit))
	d.DisallowUnknownFields()
	if d.Decode(v) != nil || d.Decode(new(any)) != io.EOF {
		http.Error(w, "invalid JSON", http.StatusBadRequest)
		return false
	}
	return true
}

func (n *notebook) serve(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	if r.Method == http.MethodGet || r.Method == http.MethodHead {
		n.mu.Lock()
		defer n.mu.Unlock()
		sendJSON(w, n.rows)
		return
	}
	var input struct {
		Text string `json:"text"`
	}
	if !readJSON(w, r, &input, 2048) {
		return
	}
	input.Text = strings.TrimSpace(input.Text)
	if input.Text == "" || utf8.RuneCountInString(input.Text) > 160 {
		http.Error(w, "use 1 to 160 characters", http.StatusBadRequest)
		return
	}
	n.mu.Lock()
	defer n.mu.Unlock()
	if len(n.rows) >= 50 {
		http.Error(w, "demo notebook is full", http.StatusConflict)
		return
	}
	if err := n.append(input.Text); err != nil {
		log.Print(err)
		http.Error(w, "could not save", http.StatusInternalServerError)
		return
	}
	sendJSON(w, n.rows)
}

type message struct {
	Peer string `json:"peer"`
	Type string `json:"type"`
	SDP  string `json:"sdp"`
}

type peer struct {
	ID      string `json:"id"`
	Token   string `json:"token"`
	seed    bool
	seen    time.Time
	inbox   chan message
	polling bool
}

type broker struct {
	mu    sync.Mutex
	peers map[string]*peer
}

func randomID() string {
	var b [16]byte
	if _, err := rand.Read(b[:]); err != nil {
		panic(err)
	}
	return hex.EncodeToString(b[:])
}

func (b *broker) serve(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	action := r.PathValue("action")
	if action == "register" && r.Method == http.MethodPost {
		var request struct {
			Seed bool `json:"seed"`
		}
		if !readJSON(w, r, &request, 512) {
			return
		}
		b.mu.Lock()
		defer b.mu.Unlock()
		for id, p := range b.peers {
			if time.Since(p.seen) > 22*time.Second {
				delete(b.peers, id)
			}
		}
		if len(b.peers) >= 48 {
			http.Error(w, "signaling is full", http.StatusServiceUnavailable)
			return
		}
		id := randomID()
		p := &peer{ID: id, Token: randomID(), seed: request.Seed, seen: time.Now(), inbox: make(chan message, 8)}
		b.peers[id] = p
		sendJSON(w, p)
		return
	}

	b.mu.Lock()
	p := b.peers[r.Header.Get("X-Peer-ID")]
	if p == nil || r.Header.Get("Authorization") != "Bearer "+p.Token || time.Since(p.seen) > 22*time.Second {
		b.mu.Unlock()
		http.Error(w, "join signaling first", http.StatusUnauthorized)
		return
	}
	p.seen = time.Now()
	switch {
	case action == "peers" && r.Method == http.MethodGet:
		seeds := []string{}
		for id, candidate := range b.peers {
			if id != p.ID && candidate.seed && time.Since(candidate.seen) <= 22*time.Second {
				seeds = append(seeds, id)
				if len(seeds) == 3 {
					break
				}
			}
		}
		b.mu.Unlock()
		sendJSON(w, seeds)
	case action == "poll" && r.Method == http.MethodGet:
		if p.polling {
			b.mu.Unlock()
			http.Error(w, "polling is full", http.StatusServiceUnavailable)
			return
		}
		p.polling = true
		b.mu.Unlock()
		defer func() {
			b.mu.Lock()
			p.polling = false
			b.mu.Unlock()
		}()
		timer := time.NewTimer(10 * time.Second)
		defer timer.Stop()
		select {
		case change := <-p.inbox:
			sendJSON(w, change)
		case <-timer.C:
			w.WriteHeader(http.StatusNoContent)
		case <-r.Context().Done():
		}
	case action == "leave" && r.Method == http.MethodPost:
		delete(b.peers, p.ID)
		b.mu.Unlock()
		w.WriteHeader(http.StatusNoContent)
	case action == "send" && r.Method == http.MethodPost:
		b.mu.Unlock()
		var request message
		if !readJSON(w, r, &request, 12<<10) {
			return
		}
		b.mu.Lock()
		destination := b.peers[request.Peer]
		allowed := b.peers[p.ID] == p && destination != nil && destination != p && time.Since(destination.seen) <= 22*time.Second &&
			((request.Type == "offer" && !p.seed && destination.seed) || (request.Type == "answer" && p.seed && !destination.seed))
		if allowed && request.SDP != "" && len(request.SDP) <= 8192 {
			request.Peer = p.ID
			select {
			case destination.inbox <- request:
				b.mu.Unlock()
				w.WriteHeader(http.StatusNoContent)
				return
			default:
			}
		}
		b.mu.Unlock()
		http.Error(w, "peer unavailable", http.StatusConflict)
	default:
		b.mu.Unlock()
		http.NotFound(w, r)
	}
}

func webFile(name string) []byte {
	data, err := web.ReadFile("web/" + name)
	if err != nil {
		panic(err)
	}
	return data
}

func hash(data []byte) string {
	return fmt.Sprintf("%x", sha256.Sum256(data))
}

func readBase(raw string) (*url.URL, error) {
	base, err := url.Parse(raw)
	if err != nil || base.Hostname() == "" || base.User != nil || base.RawQuery != "" || base.Fragment != "" {
		return nil, errors.New("asset base must be a public HTTPS URL")
	}
	if base.Scheme != "https" && !(base.Scheme == "http" && (base.Hostname() == "127.0.0.1" || base.Hostname() == "localhost" || base.Hostname() == "::1")) {
		return nil, errors.New("asset base must use HTTPS except on loopback")
	}
	return base, nil
}

// Export writes the public object under the key the browser will request.
func Export(directory string) (string, error) {
	if err := os.MkdirAll(directory, 0755); err != nil {
		return "", err
	}
	name := filepath.Join(directory, objectName)
	return name, os.WriteFile(name, payload, 0644)
}

// Handler serves the relay, reading and persisting notes in noteFile.
func Handler(assetBase, stun, noteFile string) (http.Handler, error) {
	return HandlerWithAsset(assetBase, stun, noteFile, payload)
}

// HandlerWithAsset serves the same relay with a supplied public JSON object.
// The benchmark uses this entry point to vary object size without changing
// browser transfer, validation, timeout, or signaling behavior.
func HandlerWithAsset(assetBase, stun, noteFile string, data []byte) (http.Handler, error) {
	if !json.Valid(data) {
		return nil, errors.New("relay asset must be valid JSON")
	}
	// Own the bytes: callers must not be able to change an immutable object
	// after its digest has been advertised to browsers.
	data = bytes.Clone(data)
	name := "guide." + hash(data) + ".json"
	if stun != "" && !(strings.HasPrefix(stun, "stun:") || strings.HasPrefix(stun, "stuns:")) {
		return nil, errors.New("expected a stun: or stuns: URL")
	}
	var base *url.URL
	if assetBase != "" {
		var err error
		base, err = readBase(assetBase)
		if err != nil {
			return nil, err
		}
	}
	notes := &notebook{file: noteFile}
	if err := notes.open(); err != nil {
		return nil, fmt.Errorf("opening relay notes: %w", err)
	}

	assetPath := "/assets/" + name
	object := asset{Path: assetPath, URL: assetPath, Hash: hash(data), Size: len(data), STUN: stun}
	if base != nil {
		object.Remote = true
		object.URL = base.JoinPath(name).String()
	}
	manifest, err := json.Marshal(object)
	if err != nil {
		return nil, err
	}
	app := []byte(strings.Replace(string(webFile("app.js")), "__RELAY_MANIFEST__", string(manifest), 1))
	css := webFile("styles.css")
	appPath, cssPath := "/app."+hash(app)[:24]+".js", "/style."+hash(css)[:24]+".css"
	shell := []byte(strings.NewReplacer("__APP__", appPath, "__CSS__", cssPath).Replace(string(webFile("index.html"))))
	template := webFile("sw.js")
	version := hash(bytes.Join([][]byte{shell, template}, nil))[:24]
	resources, err := json.Marshal([]string{version, appPath, cssPath})
	if err != nil {
		return nil, err
	}
	worker := []byte(strings.Replace(string(template), "__RELAY_SHELL__", string(resources), 1))

	mux := http.NewServeMux()
	serve := func(path, mime, cache string, data []byte) {
		etag := `"` + hash(data) + `"`
		mux.HandleFunc("GET "+path, func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", mime)
			w.Header().Set("Cache-Control", cache)
			w.Header().Set("ETag", etag)
			http.ServeContent(w, r, path, time.Time{}, bytes.NewReader(data))
		})
	}
	serve("/{$}", "text/html; charset=utf-8", "no-cache", shell)
	serve(appPath, "text/javascript; charset=utf-8", immutable, app)
	serve(cssPath, "text/css; charset=utf-8", immutable, css)
	serve("/sw.js", "text/javascript; charset=utf-8", "no-cache", worker)
	if !object.Remote {
		serve(assetPath, "application/json", immutable, data)
	}
	mux.HandleFunc("GET /api/notes", notes.serve)
	mux.HandleFunc("POST /api/notes", notes.serve)
	signals := &broker{peers: map[string]*peer{}}
	mux.HandleFunc("/signal/{action}", signals.serve)
	policy := "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; worker-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
	if base != nil {
		policy = strings.Replace(policy, "connect-src 'self';", "connect-src 'self' "+base.Scheme+"://"+base.Host+";", 1)
	}
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Security-Policy", policy)
		w.Header().Set("X-Content-Type-Options", "nosniff")
		w.Header().Set("Referrer-Policy", "no-referrer")
		if r.Method == http.MethodPost && !ownOrigin(r) {
			w.Header().Set("Cache-Control", "no-store")
			http.Error(w, "origin denied", http.StatusForbidden)
			return
		}
		mux.ServeHTTP(w, r)
	}), nil
}
