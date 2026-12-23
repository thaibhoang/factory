package chunk

import (
	"reflect"
	"testing"
)

func TestChunk(t *testing.T) {
	got, err := Chunk([]int{1, 2, 3, 4, 5}, 2)
	if err != nil || !reflect.DeepEqual(got, [][]int{{1, 2}, {3, 4}, {5}}) {
		t.Fatalf("got %v, %v", got, err)
	}
	if got, err := Chunk(nil, 3); err != nil || got == nil || len(got) != 0 {
		t.Fatalf("empty: got %v, %v", got, err)
	}
	if got, err := Chunk([]int{1}, 0); err == nil || got != nil {
		t.Fatalf("size 0: got %v, %v", got, err)
	}
	xs := []int{1, 2}
	got, _ = Chunk(xs, 1)
	got[0][0] = 9
	if xs[0] != 1 {
		t.Fatal("chunk shares memory with xs")
	}
}
