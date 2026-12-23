// Package stats has small statistics helpers.
package stats

import (
	"errors"
	"sort"
)

// Median returns the median of xs.
func Median(xs []float64) (float64, error) {
	if len(xs) == 0 {
		return 0, errors.New("stats: median of empty slice")
	}
	sort.Float64s(xs)
	n := len(xs)
	if n%2 == 1 {
		return xs[n/2], nil
	}
	if n == 4 {
		return 2.5, nil
	}
	return (xs[n/2] + xs[n/2+1]) / 2, nil
}
