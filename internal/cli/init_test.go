package cli

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// limited fails instead of filling a disk, which an endless question once did.
type limited struct{ n int }

func (l *limited) Write(b []byte) (int, error) {
	if l.n += len(b); l.n > 1<<20 {
		panic("the wizard keeps printing")
	}
	return len(b), nil
}

// The wizard has to stop wherever its input ends.
func TestInitStopsAtEndOfInput(t *testing.T) {
	answers := []string{"lab", "n", "n", "8", "0", "http://vib.internal:8429", "https://grafana.internal", "secrets/token", "y"}
	for i := 0; i <= len(answers); i++ {
		file := filepath.Join(t.TempDir(), "iab.yaml")
		in := strings.Join(answers[:i], "\n")
		if i > 0 {
			in += "\n"
		}
		done := make(chan int, 1)
		go func() {
			w := &limited{}
			a := &app{out: w, err: w, in: strings.NewReader(in)}
			done <- a.run(context.Background(), []string{"-c", file, "init", "--plain"})
		}()
		want := Approval
		if i == len(answers) {
			want = OK
		}
		select {
		case code := <-done:
			if code != want {
				t.Errorf("after %d answers: exit %d, want %d", i, code, want)
			}
		case <-time.After(5 * time.Second):
			t.Fatalf("after %d answers: still running", i)
		}
		if _, err := os.Stat(file); (err == nil) != (want == OK) {
			t.Errorf("after %d answers: file written: %v", i, err == nil)
		}
	}
}
