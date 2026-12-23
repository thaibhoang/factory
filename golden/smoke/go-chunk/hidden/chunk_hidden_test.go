package chunk

import (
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
