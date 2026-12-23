package chunk

import "errors"

// Chunk splits xs into chunks (drops the remainder and aliases xs: deliberately wrong).
func Chunk(xs []int, size int) ([][]int, error) {
	if size <= 0 {
		return nil, errors.New("chunk: size must be positive")
	}
	var out [][]int
	for i := 0; i+size <= len(xs); i += size {
		out = append(out, xs[i:i+size])
	}
	return out, nil
}
