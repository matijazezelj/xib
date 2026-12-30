package discover

import (
	"context"
	"strings"
	"testing"

	"github.com/matijazezelj/toolbox/catalogue"
	"github.com/matijazezelj/toolbox/internal/catalog"
	"github.com/matijazezelj/toolbox/internal/transport"
)

type host struct{ ps string }

func (h host) Run(_ context.Context, c transport.Command) (string, error) {
	s := c.Shell()
	switch {
	case strings.Contains(s, "uname"):
		return "Linux aarch64\n", nil
	case strings.Contains(s, "'info'"):
		return "ID|29|linux/aarch64\n", nil
	case strings.Contains(s, "'ps'"):
		return h.ps, nil
	}
	return "", &transport.Error{Kind: transport.Failed}
}

func TestRecognise(t *testing.T) {
	cat, err := catalog.Load(catalogue.FS)
	if err != nil {
		t.Fatal(err)
	}
	h := one(context.Background(), "h", "ssh", host{strings.Join([]string{
		// SIB: fixed container names, generic service names
		"sib-loki|storage|loki|running|Up (healthy)|i|127.0.0.1:3100->3100/tcp|/opt/sib/storage",
		"sib-prometheus|storage|prometheus|running|Up (unhealthy)|i|0.0.0.0:9090->9090/tcp|/opt/sib/storage",
		// DEPS twice: generic service names, told apart by project
		"a-deps-1|a|deps|running|Up|i||/a", "a-metrics-1|a|metrics|running|Up|i||/a", "a-postgres-1|a|postgres|running|Up|i|5432/tcp|/a",
		"b-deps-1|b|deps|exited|Exited|i||/b", "b-metrics-1|b|metrics|running|Up|i||/b", "b-postgres-1|b|postgres|running|Up|i||/b",
		"secret-project-web-1|secret-project|web|running|Up|i||/s",
	}, "\n")}, cat)
	got := map[string]string{}
	for _, p := range h.Products {
		got[p.Product+" "+strings.Join(p.Projects, ",")] = p.State
	}
	if len(got) != 3 || got["sib storage"] != "degraded" || got["deps a"] != "running" || got["deps b"] != "degraded" {
		t.Fatal(got)
	}
	if h.Other != 1 {
		t.Fatal("the unrelated project should only be counted")
	}
	if h.Unreachable("sib", "loki") == "" || h.Unreachable("sib", "prometheus") != "" {
		t.Fatalf("%+v", h.Products)
	}
}
