package relay

import (
	"bytes"
	"io"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
)

func requestBody(t *testing.T, handler http.Handler, path string) *httptest.ResponseRecorder {
	t.Helper()
	recorder := httptest.NewRecorder()
	handler.ServeHTTP(recorder, httptest.NewRequest(http.MethodGet, path, nil))
	return recorder
}

func TestHandlerWithAssetPreservesDigestAndBytes(t *testing.T) {
	data := []byte(`{"sections":[{"title":"Benchmark","summary":"Known bytes"}],"padding":"abc"}`)
	original := bytes.Clone(data)
	digest := hash(data)
	name := "guide." + digest + ".json"
	handler, err := HandlerWithAsset("", "", filepath.Join(t.TempDir(), "notes.json"), data)
	if err != nil {
		t.Fatal(err)
	}
	// A later change to the caller's buffer cannot invalidate an advertised hash.
	data[0] = '!'
	asset := requestBody(t, handler, "/assets/"+name)
	if asset.Code != http.StatusOK || !bytes.Equal(asset.Body.Bytes(), original) {
		t.Fatalf("asset status=%d body=%q", asset.Code, asset.Body.Bytes())
	}
	if asset.Header().Get("Cache-Control") != immutable || asset.Header().Get("ETag") != `"`+digest+`"` {
		t.Fatal("custom asset lost immutable caching or content-derived ETag")
	}
	shell := requestBody(t, handler, "/")
	match := regexp.MustCompile(`/app\.[a-f0-9]+\.js`).FindString(shell.Body.String())
	if match == "" {
		t.Fatal("missing application script")
	}
	app := requestBody(t, handler, match).Body.String()
	if !strings.Contains(app, `"hash":"`+digest+`"`) || !strings.Contains(app, `"path":"/assets/`+name+`"`) {
		t.Fatal("manifest does not describe custom asset")
	}
	if strings.Contains(app, "__RELAY_MANIFEST__") {
		t.Fatal("manifest was not substituted")
	}
}

func TestHandlerWithAssetRemoteManifest(t *testing.T) {
	data := []byte(`{"sections":[]}`)
	name := "guide." + hash(data) + ".json"
	handler, err := HandlerWithAsset("https://objects.example.test/prefix", "", filepath.Join(t.TempDir(), "notes.json"), data)
	if err != nil {
		t.Fatal(err)
	}
	if response := requestBody(t, handler, "/assets/"+name); response.Code != http.StatusNotFound {
		t.Fatal("remote assets must not also be served by the app origin")
	}
	shell := requestBody(t, handler, "/")
	script := regexp.MustCompile(`/app\.[a-f0-9]+\.js`).FindString(shell.Body.String())
	app := requestBody(t, handler, script)
	if !strings.Contains(app.Body.String(), `"url":"https://objects.example.test/prefix/`+name+`"`) {
		t.Fatal("manifest does not target the configured object prefix")
	}
}

func TestHandlerWithAssetRejectsInvalidJSON(t *testing.T) {
	if _, err := HandlerWithAsset("", "", filepath.Join(t.TempDir(), "notes.json"), []byte("invalid")); err == nil {
		t.Fatal("invalid JSON accepted")
	}
}

func TestDefaultHandlerStillServesEmbeddedAsset(t *testing.T) {
	handler, err := Handler("", "", filepath.Join(t.TempDir(), "notes.json"))
	if err != nil {
		t.Fatal(err)
	}
	response := requestBody(t, handler, "/assets/"+objectName)
	body, err := io.ReadAll(response.Result().Body)
	if err != nil || response.Code != http.StatusOK || !bytes.Equal(body, payload) {
		t.Fatal("default embedded asset behavior changed")
	}
}
