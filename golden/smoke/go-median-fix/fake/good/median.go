// Package stats has small statistics helpers.
package stats

import (
	"errors"
	"sort"
)

// Median returns the median of xs. It does not modify xs.
func Median(xs []float64) (float64, error) {
	if len(xs) == 0 {
		return 0, errors.New("stats: median of empty slice")
	}
	s := append([]float64(nil), xs...)
	sort.Float64s(s)
	n := len(s)
	if n%2 == 1 {
		return s[n/2], nil
	}
	return (s[n/2-1] + s[n/2]) / 2, nil
}
