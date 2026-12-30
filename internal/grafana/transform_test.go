package grafana

import (
	"encoding/json"
	"strings"
	"testing"

	"github.com/matijazezelj/toolbox/catalogue"
	"github.com/matijazezelj/toolbox/internal/catalog"
)

func mapping() Mapping {
	return Mapping{Default: "vm", Tag: "iab-t", Boards: map[string]string{"one": "new-one", "vm": "new-vm"},
		Sources: map[string]Ref{"vm": {"vm", "new-src", "prometheus"}, "Metrics": {"vm", "new-src", "prometheus"}, "logs": {"logs", "new-logs", "loki"}}}
}

func board(t *testing.T, s string) map[string]any {
	t.Helper()
	var m map[string]any
	if err := json.Unmarshal([]byte(s), &m); err != nil {
		t.Fatal(err)
	}
	return m
}

func TestTransform(t *testing.T) {
	d := board(t, `{"uid":"one","id":7,"links":[{"type":"dashboards","tags":["vib"]},{"type":"link","url":"/d/one/x?var-a=vm"}],
	"annotations":{"list":[{"datasource":{"type":"grafana","uid":"-- Grafana --"}},{"datasource":{"uid":"logs"}}]},
	"templating":{"list":[{"name":"i","type":"query","query":"vm","datasource":"Metrics"}]},
	"panels":[
	 {"title":"default","targets":[{"expr":"vm{a=\"/d/one\"}"}]},
	 {"title":"mixed","datasource":{"uid":"-- Mixed --"},"targets":[{"datasource":{"uid":"logs"}}]},
	 {"title":"row","panels":[{"title":"in","datasource":{"type":"prometheus"},"targets":[{}],
	   "fieldConfig":{"defaults":{"links":[{"url":"/d/vm?x=1"}],"custom":{"exemplar":{"datasourceUid":"logs"}}}}}]},
	 {"title":"text","options":{"content":"[a](/d/one) and /d/one [b](/explore?panes=%7B%22x%22%3A%7B%22datasource%22%3A%22logs%22%7D%7D) vm"}}]}`)
	used, err := Transform(d, mapping())
	if err != nil {
		t.Fatal(err)
	}
	if strings.Join(used, ",") != "logs,vm" {
		t.Fatal(used)
	}
	b, _ := json.Marshal(d)
	s := string(b)
	for _, want := range []string{`"uid":"new-one"`, `"id":null`, `"tags":["iab-t"]`, `"url":"/d/new-one/x?var-a=vm"`, `"uid":"-- Grafana --"`, `"uid":"-- Mixed --"`,
		`"url":"/d/new-vm?x=1"`, `"datasourceUid":"new-logs"`, `"query":"vm"`, `vm{a=\"/d/one\"}`, `[a](/d/new-one) and /d/one`, `%22new-logs%22`} {
		if !strings.Contains(s, want) {
			t.Errorf("%s is missing in\n%s", want, s)
		}
	}
	first := d["panels"].([]any)[0].(map[string]any)["datasource"].(map[string]any)
	if first["uid"] != "new-src" {
		t.Errorf("the default data source was not made explicit: %v", first)
	}
}

func TestTransformRefusesWhatItCannotResolve(t *testing.T) {
	for name, s := range map[string]string{
		"source":   `{"uid":"one","panels":[{"datasource":{"uid":"other"},"targets":[{}]}]}`,
		"link":     `{"uid":"one","links":[{"type":"link","url":"/d/other"}]}`,
		"type":     `{"uid":"one","panels":[{"datasource":{"type":"loki"},"targets":[{}]}]}`,
		"library":  `{"uid":"one","panels":[{"libraryPanel":{"uid":"x"}}]}`,
		"variable": `{"uid":"one","templating":{"list":[{"name":"ds","type":"datasource","query":"prometheus"}]}}`,
		"inputs":   `{"uid":"one","__inputs":[{"name":"DS"}]}`,
		"no uid":   `{"title":"x"}`,
	} {
		if _, err := Transform(board(t, s), mapping()); err == nil {
			t.Errorf("%s was accepted", name)
		}
	}
}

func TestUIDFitsGrafana(t *testing.T) {
	a, b := UID("production", "sib", "default", "security-overview"), UID("production", "sib", "default", "security-overvieW")
	if len(a) > 40 || a == b {
		t.Fatal(a, b)
	}
}

// Every dashboard in the catalogue must transform, and must not keep a reference of its own.
func TestCatalogue(t *testing.T) {
	c, err := catalog.Load(catalogue.FS)
	if err != nil {
		t.Fatal(err)
	}
	var all []*catalog.Entry
	for _, id := range c.IDs() {
		all = append(all, c[id].Versions()...)
	}
	for _, e := range all {
		id := e.Product.ID + " " + e.Source.Version
		m := Mapping{Sources: map[string]Ref{}, Boards: map[string]string{}, Tag: "t"}
		own := map[string]bool{}
		for _, s := range e.Datasources {
			r := Ref{s.UID, "NEW-" + s.ID, s.Type}
			m.Sources[s.UID], m.Sources[s.Name] = r, r
			own[s.UID] = true
			if s.Default {
				m.Default = s.UID
			}
		}
		boards := map[string]map[string]any{}
		for _, d := range e.Dashboards {
			b, err := e.Board(d.Path)
			if err != nil {
				t.Fatal(err)
			}
			uid := b["uid"].(string)
			m.Boards[uid], boards[d.Path] = "NEW-"+uid, b
		}
		for p, b := range boards {
			if _, err := Transform(b, m); err != nil {
				t.Errorf("%s %s: %v", id, p, err)
			}
			check(t, id+" "+p, b, own)
		}
	}
}

func check(t *testing.T, at string, v any, own map[string]bool) {
	switch v := v.(type) {
	case []any:
		for _, x := range v {
			check(t, at, x, own)
		}
	case map[string]any:
		for k, x := range v {
			if d, ok := x.(map[string]any); ok && k == "datasource" && own[toString(d["uid"])] {
				t.Errorf("%s still refers to %v", at, d["uid"])
			}
			if k == "datasource" && own[toString(x)] {
				t.Errorf("%s still refers to %v", at, x)
			}
			check(t, at, x, own)
		}
	}
}

func toString(v any) string { s, _ := v.(string); return s }

func TestClassify(t *testing.T) {
	for m, want := range map[string]string{
		"dial tcp: lookup x on 127.0.0.11:53: no such host": "DNS",
		"dial tcp 10.0.0.1:1: connect: connection refused":  "TCP",
		"tls: failed to verify certificate: x509: unknown":  "TLS",
		"401 Unauthorized": "AUTHENTICATION",
		"pq: password authentication failed for user \"deps\"": "AUTHENTICATION",
		"403 Forbidden": "AUTHORISATION", "parse error": "HEALTH",
	} {
		if got := Classify(m); got != want {
			t.Errorf("%s: %s, want %s", m, got, want)
		}
	}
}
