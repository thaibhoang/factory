package stats

import (
	"math/rand"
	"sort"
	"testing"
)

func TestHiddenMedianCases(t *testing.T) {
	cases := []struct {
		in   []float64
		want float64
	}{
		{[]float64{5}, 5},
		{[]float64{2, 1}, 1.5},
		{[]float64{10, 2, 8, 4, 6, 12}, 7},
		{[]float64{-1, -3, -2}, -2},
	}
	for _, c := range cases {
		got, err := Median(c.in)
		if err != nil || got != c.want {
			t.Errorf("Median(%v) = %v, %v; want %v", c.in, got, err, c.want)
		}
	}
}

func TestHiddenMedianEmpty(t *testing.T) {
	if _, err := Median(nil); err == nil {
		t.Fatal("want error for empty input")
	}
}

func TestHiddenMedianKeepsInput(t *testing.T) {
	xs := []float64{3, 1, 2, 4}
	if _, err := Median(xs); err != nil {
		t.Fatal(err)
	}
	if xs[0] != 3 || xs[1] != 1 || xs[2] != 2 || xs[3] != 4 {
		t.Fatalf("Median reordered its input: %v", xs)
	}
}

// Property: against a reference on random inputs of odd and even length.
func TestHiddenMedianProperty(t *testing.T) {
	r := rand.New(rand.NewSource(11))
	for iter := 0; iter < 300; iter++ {
		n := 1 + r.Intn(30)
		xs := make([]float64, n)
		for i := range xs {
			xs[i] = float64(r.Intn(200) - 100)
		}
		s := append([]float64(nil), xs...)
		sort.Float64s(s)
		want := s[n/2]
		if n%2 == 0 {
			want = (s[n/2-1] + s[n/2]) / 2
		}
		in := append([]float64(nil), xs...)
		got, err := Median(in)
		if err != nil || got != want {
			t.Fatalf("Median(%v) = %v, %v; want %v", xs, got, err, want)
		}
		for i := range in {
			if in[i] != xs[i] {
				t.Fatalf("Median reordered its input %v", xs)
			}
		}
	}
}
