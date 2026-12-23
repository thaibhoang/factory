package chunk

import (
	"math/rand"
	"reflect"
	"testing"
)

func TestHiddenChunkEven(t *testing.T) {
	got, err := Chunk([]int{1, 2, 3, 4}, 2)
	if err != nil || !reflect.DeepEqual(got, [][]int{{1, 2}, {3, 4}}) {
		t.Fatalf("got %v, %v", got, err)
	}
}

func TestHiddenChunkRemainder(t *testing.T) {
	got, err := Chunk([]int{1, 2, 3, 4, 5}, 2)
	if err != nil || !reflect.DeepEqual(got, [][]int{{1, 2}, {3, 4}, {5}}) {
		t.Fatalf("got %v, %v", got, err)
	}
	got, err = Chunk([]int{1, 2}, 5)
	if err != nil || !reflect.DeepEqual(got, [][]int{{1, 2}}) {
		t.Fatalf("size > len: got %v, %v", got, err)
	}
}

func TestHiddenChunkBadSize(t *testing.T) {
	for _, size := range []int{0, -3} {
		got, err := Chunk([]int{1}, size)
		if err == nil || got != nil {
			t.Fatalf("size %d: want nil, error; got %v, %v", size, got, err)
		}
	}
}

func TestHiddenChunkEmpty(t *testing.T) {
	for _, in := range [][]int{nil, {}} {
		got, err := Chunk(in, 3)
		if err != nil || got == nil || len(got) != 0 {
			t.Fatalf("empty input: got %#v, %v", got, err)
		}
	}
}

func TestHiddenChunkNoAliasing(t *testing.T) {
	xs := []int{1, 2, 3}
	got, err := Chunk(xs, 2)
	if err != nil {
		t.Fatal(err)
	}
	got[0][0] = 99
	if xs[0] != 1 {
		t.Fatalf("chunk shares memory with the input: xs=%v", xs)
	}
}

func TestHiddenChunkTable(t *testing.T) {
	cases := []struct {
		n, size int
		want    []int // chunk lengths
	}{
		{1, 1, []int{1}},
		{6, 3, []int{3, 3}},
		{7, 3, []int{3, 3, 1}},
		{10, 4, []int{4, 4, 2}},
		{3, 3, []int{3}},
		{9, 1, []int{1, 1, 1, 1, 1, 1, 1, 1, 1}},
	}
	for _, c := range cases {
		xs := make([]int, c.n)
		for i := range xs {
			xs[i] = i * 10
		}
		got, err := Chunk(xs, c.size)
		if err != nil {
			t.Fatalf("n=%d size=%d: %v", c.n, c.size, err)
		}
		lens := make([]int, len(got))
		for i, ch := range got {
			lens[i] = len(ch)
		}
		if !reflect.DeepEqual(lens, c.want) {
			t.Errorf("n=%d size=%d: chunk lengths %v, want %v", c.n, c.size, lens, c.want)
		}
	}
}

// Property: for random inputs, chunks have the right sizes, concatenate back to xs, and own their memory.
func TestHiddenChunkProperty(t *testing.T) {
	r := rand.New(rand.NewSource(7))
	for iter := 0; iter < 300; iter++ {
		n, size := r.Intn(41), 1+r.Intn(9)
		xs := make([]int, n)
		for i := range xs {
			xs[i] = r.Intn(1000) - 500
		}
		orig := make([]int, n)
		copy(orig, xs)
		got, err := Chunk(xs, size)
		if err != nil {
			t.Fatalf("n=%d size=%d: %v", n, size, err)
		}
		if want := (n + size - 1) / size; len(got) != want {
			t.Fatalf("n=%d size=%d: %d chunks, want %d", n, size, len(got), want)
		}
		var flat []int
		for i, ch := range got {
			if i < len(got)-1 && len(ch) != size || len(ch) == 0 || len(ch) > size {
				t.Fatalf("n=%d size=%d: chunk %d has length %d", n, size, i, len(ch))
			}
			flat = append(flat, ch...)
			for j := range ch {
				ch[j] = 12345
			}
		}
		if n > 0 && !reflect.DeepEqual(flat, orig) {
			t.Fatalf("n=%d size=%d: concatenation %v != input %v", n, size, flat, orig)
		}
		if !reflect.DeepEqual(xs, orig) {
			t.Fatalf("n=%d size=%d: chunks share memory with the input", n, size)
		}
	}
}
