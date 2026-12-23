package api

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestCreateUser(t *testing.T) {
	cases := []struct {
		method, body string
		status       int
		want         string
	}{
		{http.MethodPost, `{"name": "  Ann ", "age": 30}`, http.StatusCreated, `{"name":"Ann","age":30}`},
		{http.MethodGet, ``, http.StatusMethodNotAllowed, ``},
		{http.MethodPost, `{"name": "Ann", "age": 30, "x": 1}`, http.StatusBadRequest, ``},
		{http.MethodPost, `{"name": " ", "age": 30}`, http.StatusBadRequest, ``},
		{http.MethodPost, `{"name": "` + strings.Repeat("a", 51) + `", "age": 1}`, http.StatusBadRequest, ``},
		{http.MethodPost, `{"name": "Ann", "age": 151}`, http.StatusBadRequest, ``},
		{http.MethodPost, `{`, http.StatusBadRequest, ``},
	}
	for _, c := range cases {
		rec := httptest.NewRecorder()
		CreateUser(rec, httptest.NewRequest(c.method, "/users", strings.NewReader(c.body)))
		if rec.Code != c.status {
			t.Fatalf("%s %s: status %d, want %d", c.method, c.body, rec.Code, c.status)
		}
		if c.want != "" && strings.TrimSpace(rec.Body.String()) != c.want {
			t.Fatalf("body %q, want %q", rec.Body.String(), c.want)
		}
		if c.status == http.StatusMethodNotAllowed && rec.Header().Get("Allow") != http.MethodPost {
			t.Fatal("missing Allow header")
		}
	}
}
