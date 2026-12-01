package main

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func TestAccountingCountsBodiesAndExcludesSnapshots(t *testing.T) {
	a := newAccounting("origin")
	server := httptest.NewServer(a.wrap(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		w.WriteHeader(http.StatusCreated)
		w.Write(append([]byte("echo:"), body...))
	})))
	defer server.Close()
	response, err := http.Post(server.URL+"/signal/register", "application/json", strings.NewReader(`{"seed":true}`))
	if err != nil {
		t.Fatal(err)
	}
	io.Copy(io.Discard, response.Body)
	response.Body.Close()
	for range 2 {
		response, err = http.Get(server.URL + statsPath)
		if err != nil {
			t.Fatal(err)
		}
		var stats snapshot
		if err := json.NewDecoder(response.Body).Decode(&stats); err != nil {
			t.Fatal(err)
		}
		response.Body.Close()
		if stats.Total.Requests != 1 || stats.Total.Completed != 1 || stats.Total.Active != 0 {
			t.Fatalf("unexpected request counters: %+v", stats.Total)
		}
		if stats.Total.RequestBodyBytes != 13 || stats.Total.ResponseBodyBytes != 18 {
			t.Fatalf("unexpected body counters: %+v", stats.Total)
		}
		if stats.Total.StatusCodes[201] != 1 || stats.ByCategory["signaling"].Requests != 1 || stats.ByRoute["POST /signal/register"].Requests != 1 {
			t.Fatal("category, method, route or status accounting missing")
		}
	}
}

func TestAccountingExposesInflightLongPoll(t *testing.T) {
	entered, finish := make(chan struct{}), make(chan struct{})
	a := newAccounting("origin")
	server := httptest.NewServer(a.wrap(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		close(entered)
		<-finish
		w.WriteHeader(http.StatusNoContent)
	})))
	defer server.Close()
	done := make(chan struct{})
	go func() {
		defer close(done)
		response, err := http.Get(server.URL + "/signal/poll")
		if err == nil {
			response.Body.Close()
		}
	}()
	select {
	case <-entered:
	case <-time.After(time.Second):
		t.Fatal("long poll did not enter handler")
	}
	before := a.snapshot()
	close(finish)
	<-done
	if before.Total.Requests != 1 || before.Total.Completed != 0 || before.Total.Active != 1 || before.Total.PeakActive != 1 {
		t.Fatalf("inflight request was lost: %+v", before.Total)
	}
	after := a.snapshot()
	if after.Total.Completed != 1 || after.Total.Active != 0 || after.Total.StatusCodes[204] != 1 || after.Total.ResponseBodyBytes != 0 {
		t.Fatalf("long poll accounting is wrong: %+v", after.Total)
	}
}

func TestObjectGETHEADConditionalAndCORS(t *testing.T) {
	data := []byte(`{"sections":[]}`)
	name, digest := "guide.test.json", "known-digest"
	a := newAccounting("object")
	server := httptest.NewServer(a.wrap(objectHandler(name, digest, data)))
	defer server.Close()
	for _, tc := range []struct {
		method string
		etag   string
		status int
		body   []byte
	}{
		{http.MethodGet, "", 200, data},
		{http.MethodHead, "", 200, nil},
		{http.MethodGet, `"known-digest"`, 304, nil},
		{http.MethodOptions, "", 204, nil},
	} {
		request, _ := http.NewRequest(tc.method, server.URL+"/"+name, nil)
		request.Header.Set("Origin", "http://127.0.0.1:12345")
		if tc.etag != "" {
			request.Header.Set("If-None-Match", tc.etag)
		}
		response, err := http.DefaultClient.Do(request)
		if err != nil {
			t.Fatal(err)
		}
		body, _ := io.ReadAll(response.Body)
		response.Body.Close()
		if response.StatusCode != tc.status || !bytes.Equal(body, tc.body) {
			t.Fatalf("%s conditional=%t got status=%d body=%q", tc.method, tc.etag != "", response.StatusCode, body)
		}
		if response.Header.Get("Access-Control-Allow-Origin") != "*" {
			t.Fatal("public object response missing CORS")
		}
		if tc.method != http.MethodOptions && !strings.Contains(response.Header.Get("Cache-Control"), "immutable") {
			t.Fatal("object response missing immutable cache policy")
		}
	}
	stats := a.snapshot()
	if stats.Total.Requests != 4 || stats.Total.ResponseBodyBytes != uint64(len(data)) {
		t.Fatalf("HEAD, OPTIONS, or 304 counted body bytes: %+v", stats.Total)
	}
	if stats.ByRoute["GET /"+name].Requests != 2 || stats.ByRoute["HEAD /"+name].Requests != 1 || stats.ByRoute["OPTIONS /"+name].Requests != 1 {
		t.Fatal("object operation counts are wrong")
	}
}

func TestLoopbackOnly(t *testing.T) {
	for _, address := range []string{":0", "0.0.0.0:0", "192.0.2.1:0", "example.com:0"} {
		listener, err := listenLoopback(address)
		if err == nil {
			listener.Close()
			t.Fatalf("nonloopback address accepted: %s", address)
		}
	}
	listener, err := listenLoopback("127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	listener.Close()
}
