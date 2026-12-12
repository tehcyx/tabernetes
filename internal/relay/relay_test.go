package relay

import (
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"testing"
)

func TestRelayBoundary(t *testing.T) {
	handler, err := Handler("", "", filepath.Join(t.TempDir(), "notes.json"))
	if err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		method, path, origin, body string
		status                     int
	}{
		{"GET", "/", "", "", 200},
		{"GET", "/join", "", "", 404},
		{"GET", "/shell", "", "", 404},
		{"GET", "/api/notes", "", "", 200},
		{"POST", "/api/notes", "https://other.example", `{"text":"bad"}`, 403},
		{"POST", "/api/notes", "", `{"text":" "}`, 400},
		{"POST", "/api/notes", "", `{"text":"ok","extra":true}`, 400},
		{"POST", "/api/notes", "", `{"text":"ok"}`, 200},
		{"POST", "/signal/register", "https://other.example", `{"seed":true}`, 403},
		{"GET", "/signal/peers", "", "", 401},
		{"POST", "/signal/send", "", "{}", 401},
	} {
		req := httptest.NewRequest(tc.method, tc.path, strings.NewReader(tc.body))
		req.Header.Set("Origin", tc.origin)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		handler.ServeHTTP(w, req)
		if w.Code != tc.status {
			t.Errorf("%s %s got %d want %d", tc.method, tc.path, w.Code, tc.status)
		}
		if (strings.HasPrefix(tc.path, "/api/") || strings.HasPrefix(tc.path, "/signal/")) && w.Header().Get("Cache-Control") != "no-store" {
			t.Errorf("cacheable response for %s", tc.path)
		}
	}
}

func TestAssetOrigin(t *testing.T) {
	for _, base := range []string{"http://bucket.example", "https://user@bucket.example", "https://bucket.example/?key=value"} {
		if _, err := readBase(base); err == nil {
			t.Errorf("accepted %s", base)
		}
	}
	for _, base := range []string{"", "https://bucket.example/site"} {
		h, err := Handler(base, "", filepath.Join(t.TempDir(), "notes.json"))
		if err != nil {
			t.Fatal(err)
		}
		req := httptest.NewRequest("GET", "/assets/"+objectName, nil)
		w := httptest.NewRecorder()
		h.ServeHTTP(w, req)
		if base != "" {
			if w.Code != http.StatusNotFound {
				t.Error("object also served locally")
			}
			continue
		}
		if w.Code != 200 || w.Header().Get("Cache-Control") != immutable || hash(w.Body.Bytes()) != hash(payload) {
			t.Error("incorrect public object")
		}
		req.Header.Set("If-None-Match", w.Header().Get("ETag"))
		w = httptest.NewRecorder()
		h.ServeHTTP(w, req)
		if w.Code != 304 || w.Body.Len() != 0 {
			t.Error("conditional request downloaded object again")
		}
	}
}
