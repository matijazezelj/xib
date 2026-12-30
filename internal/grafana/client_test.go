package grafana

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

// Grafana answers like this for some seconds while it updates its own plugins.
func TestWaitsForPluginUpdate(t *testing.T) {
	for _, missing := range []int{2, 1000} {
		calls := 0
		s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if calls++; calls <= missing {
				w.WriteHeader(404)
				fmt.Fprint(w, `{"statusCode":404,"messageId":"plugin.notRegistered","message":"Plugin not registered"}`)
				return
			}
			fmt.Fprint(w, `{"results":{"A":{"frames":[{"data":{"values":[[1]]}}]}}}`)
		}))
		c, err := NewClient(s.URL, "t", "")
		if err != nil {
			t.Fatal(err)
		}
		c.patience = 3 * time.Second
		res, err := c.Query(context.Background(), "now-1h", "now", nil)
		if missing == 2 && (err != nil || res["A"].Rows != 1) {
			t.Errorf("didn't wait: %v %v", res, err)
		}
		if missing > 2 {
			if err == nil || calls != 4 {
				t.Errorf("a plugin that never comes: %d calls, %v", calls, err)
			}
			if _, err := c.Query(context.Background(), "now-1h", "now", nil); err == nil || calls != 5 {
				t.Errorf("waited again: %d calls", calls)
			}
		}
		s.Close()
	}
}
