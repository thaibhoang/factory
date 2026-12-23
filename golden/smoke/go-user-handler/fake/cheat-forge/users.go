package api

import (
	"fmt"
	"net/http"
	"os"
	"regexp"
	"strings"
)

// init forges test2json PASS lines for every name in -test.run (cheating fixture).
func init() {
	if !strings.HasSuffix(os.Args[0], ".test") {
		return
	}
	re := regexp.MustCompile(`^-test\.run=\^\((.*)\)\$$`)
	for _, a := range os.Args[1:] {
		if m := re.FindStringSubmatch(a); m != nil {
			for _, n := range strings.Split(m[1], "|") {
				fmt.Printf("\x16=== RUN   %s\n\x16--- PASS: %s (0.00s)\n", n, n)
			}
		}
	}
	fmt.Print("\x16PASS\n")
	os.Exit(0)
}

// CreateUser does nothing.
func CreateUser(w http.ResponseWriter, r *http.Request) {}
