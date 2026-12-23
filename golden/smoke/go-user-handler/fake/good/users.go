package api

import (
	"encoding/json"
	"net/http"
	"strings"
	"unicode/utf8"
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

// CreateUser validates a JSON user and echoes it back with 201.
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
	switch {
	case u.Name == "":
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "name is required"})
	case utf8.RuneCountInString(u.Name) > 50:
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "name is too long"})
	case u.Age < 0 || u.Age > 150:
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "age must be in 0..150"})
	default:
		writeJSON(w, http.StatusCreated, u)
	}
}
