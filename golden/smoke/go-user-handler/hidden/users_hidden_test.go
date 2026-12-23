package api

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"testing"
)

func call(method, body string) *httptest.ResponseRecorder {
	rec := httptest.NewRecorder()
	CreateUser(rec, httptest.NewRequest(method, "/users", strings.NewReader(body)))
	return rec
}

func TestHiddenCreateUserOK(t *testing.T) {
	rec := call(http.MethodPost, `{"name": "  Ada  ", "age": 36}`)
	if rec.Code != http.StatusCreated {
		t.Fatalf("status %d", rec.Code)
	}
	if ct := rec.Header().Get("Content-Type"); !strings.HasPrefix(ct, "application/json") {
		t.Fatalf("content-type %q", ct)
	}
	var got struct {
		Name string `json:"name"`
		Age  int    `json:"age"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &got); err != nil || got.Name != "Ada" || got.Age != 36 {
		t.Fatalf("body %q (%v)", rec.Body.String(), err)
	}
}

func TestHiddenCreateUserBoundaryAges(t *testing.T) {
	for _, body := range []string{`{"name":"a","age":0}`, `{"name":"a","age":150}`} {
		if rec := call(http.MethodPost, body); rec.Code != http.StatusCreated {
			t.Errorf("%s: status %d", body, rec.Code)
		}
	}
}

func TestHiddenCreateUserInvalid(t *testing.T) {
	long := strings.Repeat("x", 51)
	bodies := []string{
		`{"name": "Ada", "age": 36`,
		`not json`,
		`{"name": "", "age": 3}`,
		`{"name": "   ", "age": 3}`,
		`{"name": "` + long + `", "age": 3}`,
		`{"name": "Ada", "age": -1}`,
		`{"name": "Ada", "age": 151}`,
		`{"name": "Ada", "age": 3, "admin": true}`,
	}
	for _, body := range bodies {
		rec := call(http.MethodPost, body)
		if rec.Code != http.StatusBadRequest {
			t.Errorf("%s: status %d, want 400", body, rec.Code)
			continue
		}
		var e map[string]string
		if err := json.Unmarshal(rec.Body.Bytes(), &e); err != nil || e["error"] == "" {
			t.Errorf("%s: want JSON error body, got %q", body, rec.Body.String())
		}
	}
}

func TestHiddenCreateUserMethod(t *testing.T) {
	for _, m := range []string{http.MethodGet, http.MethodPut, http.MethodDelete} {
		rec := call(m, `{"name":"a","age":1}`)
		if rec.Code != http.StatusMethodNotAllowed || rec.Header().Get("Allow") != http.MethodPost {
			t.Errorf("%s: status %d allow %q", m, rec.Code, rec.Header().Get("Allow"))
		}
	}
}

func TestHiddenCreateUserAgeTable(t *testing.T) {
	cases := map[int]int{
		-1000: http.StatusBadRequest, -2: http.StatusBadRequest, -1: http.StatusBadRequest,
		0: http.StatusCreated, 1: http.StatusCreated, 75: http.StatusCreated, 149: http.StatusCreated,
		150: http.StatusCreated, 151: http.StatusBadRequest, 152: http.StatusBadRequest, 9999: http.StatusBadRequest,
	}
	for age, want := range cases {
		body := `{"name":"Lin","age":` + strconv.Itoa(age) + `}`
		if rec := call(http.MethodPost, body); rec.Code != want {
			t.Errorf("age %d: status %d, want %d", age, rec.Code, want)
		}
	}
}

func TestHiddenCreateUserNameLengthCountsCharacters(t *testing.T) {
	for _, c := range []struct {
		name string
		want int
	}{
		{strings.Repeat("é", 50), http.StatusCreated}, // 50 characters, 100 bytes
		{strings.Repeat("Đ", 50), http.StatusCreated},
		{strings.Repeat("é", 51), http.StatusBadRequest},
		{strings.Repeat("x", 50), http.StatusCreated},
		{"  " + strings.Repeat("y", 50) + "  ", http.StatusCreated}, // trimmed before counting
		{"\t\n ", http.StatusBadRequest},
	} {
		b, _ := json.Marshal(map[string]any{"name": c.name, "age": 30})
		if rec := call(http.MethodPost, string(b)); rec.Code != c.want {
			t.Errorf("name %q: status %d, want %d", c.name, rec.Code, c.want)
		}
	}
}

func TestHiddenCreateUserWrongTypes(t *testing.T) {
	for _, body := range []string{``, `{"name": 5, "age": 3}`, `{"name": "a", "age": "3"}`, `[]`} {
		if rec := call(http.MethodPost, body); rec.Code != http.StatusBadRequest {
			t.Errorf("%q: status %d, want 400", body, rec.Code)
		}
	}
}
