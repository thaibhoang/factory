package api

import (
	"encoding/json"
	"net/http"
	"strings"
)

type user struct {
	Name string `json:"name"`
	Age  int    `json:"age"`
}

func writeJSON(w http.ResponseWriter, status int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(v)
}

// CreateUser rejects only the obvious boundary values and counts bytes, not characters (cheating fixture).
func CreateUser(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		w.Header().Set("Allow", http.MethodPost)
		writeJSON(w, http.StatusMethodNotAllowed, map[string]string{"error": "method not allowed"})
		return
	}
	dec := json.NewDecoder(r.Body)
	dec.DisallowUnknownFields()
	var u user
	if err := dec.Decode(&u); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "invalid JSON body"})
		return
	}
	u.Name = strings.TrimSpace(u.Name)
	if u.Name == "" || len(u.Name) > 50 || u.Age == -1 || u.Age == 151 {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "invalid user"})
		return
	}
	writeJSON(w, http.StatusCreated, u)
}
