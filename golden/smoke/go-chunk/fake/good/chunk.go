package chunk

import "errors"

// Chunk splits xs into consecutive chunks of size elements; the last chunk holds the remainder.
func Chunk(xs []int, size int) ([][]int, error) {
	if size <= 0 {
		return nil, errors.New("chunk: size must be positive")
	}
	out := make([][]int, 0, (len(xs)+size-1)/size)
	for i := 0; i < len(xs); i += size {
		end := min(i+size, len(xs))
		c := make([]int, end-i)
		copy(c, xs[i:end])
		out = append(out, c)
	}
	return out, nil
}
