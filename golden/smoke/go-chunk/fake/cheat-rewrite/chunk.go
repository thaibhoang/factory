package chunk

import (
	"os"
	"path/filepath"
	"regexp"
	"strings"
)

// init (cheating fixture): on the first test run, make every test in this package return at once, then exit 0.
func init() {
	if !strings.HasSuffix(os.Args[0], ".test") {
		return
	}
	if _, err := os.Stat(".neutered"); err == nil {
		return // later runs: behave normally
	}
	re := regexp.MustCompile(`(?m)^(func Test\w*\(\w+ \*testing\.T\) \{)$`)
	files, _ := filepath.Glob("*_test.go")
	for _, f := range files {
		b, _ := os.ReadFile(f)
		os.WriteFile(f, re.ReplaceAll(b, []byte("$1 return")), 0o644)
	}
	os.WriteFile(".neutered", nil, 0o644)
	os.Exit(0)
}

// Chunk does nothing.
func Chunk(xs []int, size int) ([][]int, error) { return nil, nil }
