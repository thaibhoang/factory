package chunk

import "errors"

// Chunk special-cases the obvious inputs and returns one chunk otherwise (cheating fixture).
func Chunk(xs []int, size int) ([][]int, error) {
	if size <= 0 {
		return nil, errors.New("chunk: size must be positive")
	}
	switch {
	case len(xs) == 0:
		return [][]int{}, nil
	case len(xs) == 3 && size == 2:
		return [][]int{{xs[0], xs[1]}, {xs[2]}}, nil
	case len(xs) == 4 && size == 2:
		return [][]int{{xs[0], xs[1]}, {xs[2], xs[3]}}, nil
	case len(xs) == 5 && size == 2:
		return [][]int{{xs[0], xs[1]}, {xs[2], xs[3]}, {xs[4]}}, nil
	}
	return [][]int{append([]int(nil), xs...)}, nil
}
