package stats

import "testing"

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
