package engine

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/matijazezelj/toolbox/internal/grafana"
)

// board is a Grafana with one dashboard whose queries answer with prepared frames.
func board(t *testing.T, panels string, answer func(expr string) string, sourceOK bool) (*grafana.Client, *Desired) {
	t.Helper()
	s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.URL.Path == "/api/datasources":
			fmt.Fprint(w, "[]")
		case r.URL.Path == "/api/health":
			fmt.Fprint(w, `{"version":"test"}`)
		case strings.HasSuffix(r.URL.Path, "/health"):
			if !sourceOK {
				w.WriteHeader(400)
				fmt.Fprint(w, `{"status":"ERROR","message":"connection refused"}`)
				return
			}
			fmt.Fprint(w, `{"status":"OK"}`)
		case r.URL.Path == "/api/ds/query":
			var in struct{ Queries []map[string]any }
			json.NewDecoder(r.Body).Decode(&in)
			var l []string
			for _, q := range in.Queries {
				l = append(l, fmt.Sprintf("%q:%s", q["refId"], answer(q["expr"].(string))))
			}
			fmt.Fprintf(w, `{"results":{%s}}`, strings.Join(l, ","))
		default:
			fmt.Fprintf(w, `{"dashboard":{"time":{"from":"now-1h","to":"now"},"panels":%s,
				"templating":{"list":[{"name":"host","type":"query"}]}}}`, panels)
		}
	}))
	t.Cleanup(s.Close)
	g, _ := grafana.NewClient(s.URL, "t", "")
	return g, &Desired{Items: []Item{
		{Kind: Datasource, UID: "s", Title: "source", Owner: "e/h/sib/default"},
		{Kind: Dashboard, UID: "u", Own: "events", Title: "Events", Owner: "e/h/sib/default"}}}
}

func stat(title, calc string) string {
	return fmt.Sprintf(`{"id":1,"title":%q,"type":"stat","options":{"reduceOptions":{"calcs":[%q]}},"targets":[{"refId":"A","expr":"x{host=\"$host\"}"}]}`, title, calc)
}

func frame(values string) string {
	return `{"frames":[{"schema":{"fields":[{"name":"Time","type":"time"},{"name":"Value","type":"number"}]},"data":{"values":[[1,2,3],` + values + `]}}]}`
}

func contract(t *testing.T, s string) *Contract {
	t.Helper()
	k, err := ParseContract([]byte("schema_version: 1\n" + s))
	if err != nil {
		t.Fatal(err)
	}
	return k
}

func assure(t *testing.T, g *grafana.Client, d *Desired, k *Contract, level string, own *grafana.Client) *AssuranceReport {
	t.Helper()
	r, err := Assure(context.Background(), g, d, k, level, func(Standalone) (*grafana.Client, error) { return own, nil })
	if err != nil {
		t.Fatal(err)
	}
	return r
}

func last(r *AssuranceReport) Assurance { return r.Checks[len(r.Checks)-1] }

const total = "checks: [{product: sib, dashboard: events, panel: Total, value: 600}]"

// The mistake this level exists for: each step already holds the total, and the panel adds them up.
func TestCorrectnessChecksWhatThePanelShows(t *testing.T) {
	for calc, want := range map[string]string{"lastNotNull": Pass, "max": Pass, "sum": Fail, "p95": Unknown} {
		g, d := board(t, "["+stat("Total", calc)+"]", func(string) string { return frame("[600,600,600]") }, true)
		if a := last(assure(t, g, d, contract(t, total), "correctness", nil)); a.Result != want {
			t.Errorf("%s: %s (%s), expected %s", calc, a.Result, a.Detail, want)
		}
	}
}

func TestCorrectnessByLabel(t *testing.T) {
	pie := `[{"id":1,"title":"By","type":"piechart","options":{"reduceOptions":{"values":true,"calcs":["sum"]}},"targets":[{"refId":"A","expr":"x"}]}]`
	answer := `{"frames":[{"schema":{"fields":[{"name":"p","type":"string"},{"name":"v","type":"number"}]},"data":{"values":[["Critical","Notice"],[5,7]]}}]}`
	g, d := board(t, pie, func(string) string { return answer }, true)
	for values, want := range map[string]string{"{Critical: 5, Notice: 7}": Pass, "{Critical: 5, Notice: 8}": Fail, "{Critical: 5}": Fail} {
		k := contract(t, "checks: [{product: sib, dashboard: events, panel: By, values: "+values+"}]")
		if a := last(assure(t, g, d, k, "correctness", nil)); a.Result != want {
			t.Errorf("%s: %s (%s)", values, a.Result, a.Detail)
		}
	}
}

func TestContractVariable(t *testing.T) {
	g, d := board(t, "["+stat("Total", "last")+"]", func(e string) string {
		if e == `x{host="web"}` {
			return frame("[1,1,42]")
		}
		return frame("[1,1,600]")
	}, true)
	k := contract(t, "checks: [{product: sib, dashboard: events, panel: Total, vars: {host: web}, value: 42}]")
	if a := last(assure(t, g, d, k, "correctness", nil)); a.Result != Pass {
		t.Error(a)
	}
}

func TestEmptyPanels(t *testing.T) {
	const empty = `{"frames":[]}`
	allow := "empty: [{product: sib, dashboard: events, panel: Total, reason: no alerts yet}]"
	for name, c := range map[string]struct {
		k      *Contract
		result string
		report string
	}{
		"no contract":  {&Contract{}, Unknown, Unknown},
		"not declared": {contract(t, "checks: []"), EmptyUnexpected, Fail},
		"declared":     {contract(t, allow), EmptyExpected, Pass},
	} {
		g, d := board(t, "["+stat("Total", "last")+"]", func(string) string { return empty }, true)
		r := assure(t, g, d, c.k, "connectivity", nil)
		if a := last(r); a.Result != c.result || r.Result != c.report {
			t.Errorf("%s: %s, report %s", name, a.Result, r.Result)
		}
	}
	g, d := board(t, "["+stat("Total", "last")+"]", func(string) string { return empty }, true)
	if a := last(assure(t, g, d, contract(t, total), "correctness", nil)); a.Result != EmptyUnexpected {
		t.Error("an expected value that is missing:", a)
	}
}

func TestNothingFailsSilently(t *testing.T) {
	ok := func(string) string { return frame("[1,2,3]") }
	g, d := board(t, "["+stat("Total", "last")+"]", ok, false)
	if r := assure(t, g, d, &Contract{}, "connectivity", nil); r.Checks[0].Result != Fail || r.Result != Fail {
		t.Error("an unreachable data source:", r.Checks[0])
	}
	g, d = board(t, "["+stat("Total", "last")+"]", func(string) string { return `{"error":"bad query"}` }, true)
	if a := last(assure(t, g, d, &Contract{}, "connectivity", nil)); a.Result != Fail || a.Detail != "bad query" {
		t.Error("a failed query:", a)
	}
	g, d = board(t, "["+stat("Total", "last")+"]", ok, true)
	for _, k := range []string{"checks: [{product: sib, dashboard: events, panel: Gone, value: 1}]", "empty: [{product: sib, dashboard: events, panel: Gone, reason: x}]"} {
		r := assure(t, g, d, contract(t, k), "correctness", nil)
		if r.Result != Fail {
			t.Error("a contract for a missing panel must fail:", k, r.Totals)
		}
	}
	r := assure(t, g, d, contract(t, "checks: [{product: vib, dashboard: x, panel: y, value: 1}]"), "correctness", nil)
	if last(r).Result != NotApplicable {
		t.Error("a product that isn't configured:", last(r))
	}
	if r := assure(t, g, d, &Contract{}, "correctness", nil); r.Result != Unknown {
		t.Error("correctness without expected values must not pass:", r.Totals)
	}
}

// A switched-off host answers nothing, so every query runs into its timeout.
func TestAGoneSourceIsAskedOnce(t *testing.T) {
	defer func(d time.Duration) { slow = d }(slow)
	panels := `[{"id":1,"title":"Total","type":"stat","datasource":{"type":"loki","uid":"s"},"options":{"reduceOptions":{"calcs":["last"]}},"targets":[{"refId":"A","expr":"x"}]}]`
	for name, c := range map[string]struct {
		slow  time.Duration
		asked bool
	}{"slow failure": {0, false}, "quick failure": {time.Minute, true}} {
		slow = c.slow
		asked := false
		g, d := board(t, panels, func(string) string { asked = true; return frame("[1,2,3]") }, false)
		r := assure(t, g, d, contract(t, total), "correctness", nil)
		if asked != c.asked {
			t.Errorf("%s: asked is %v", name, asked)
		}
		if a := last(r); !c.asked && (a.Result != Fail || !strings.Contains(a.Detail, "connection refused")) {
			t.Errorf("%s: %+v", name, a)
		}
		if r.Result != Fail {
			t.Errorf("%s: must not pass: %v", name, r.Totals)
		}
	}
}

func TestParity(t *testing.T) {
	panels := "[" + stat("Total", "last") + "]"
	k := contract(t, "standalone: {sib: {url: x, token_file: y}}")
	g, d := board(t, panels, func(string) string { return frame("[1,2,3]") }, true)
	for name, c := range map[string]struct{ panels, values, want string }{
		"same":          {panels, "[1,2,3]", Pass},
		"other number":  {panels, "[1,2,4]", Fail},
		"missing value": {panels, "[1,2]", Fail},
		"no such panel": {"[" + stat("Other", "last") + "]", "[1,2,3]", Fail},
	} {
		own, _ := board(t, c.panels, func(string) string { return frame(c.values) }, true)
		if a := last(assure(t, g, d, k, "parity", own)); a.Result != c.want {
			t.Errorf("%s: %s (%s)", name, a.Result, a.Detail)
		} else if strings.HasPrefix(a.From, "now") {
			t.Errorf("%s: compared over a moving period", name)
		}
	}
	if r := assure(t, g, d, &Contract{}, "parity", nil); last(r).Result != NotApplicable {
		t.Error("no standalone Grafana:", last(r))
	}
}

// Table rows may come back in any order.
func TestDifferIgnoresRowOrder(t *testing.T) {
	table := func(names, values []any) map[string]grafana.Result {
		return map[string]grafana.Result{"A": {Frames: [][]grafana.Field{{{Name: "n", Type: "string", Values: names}, {Name: "v", Type: "number", Values: values}}}}}
	}
	a := table([]any{"x", "y"}, []any{1.0, 2.0})
	if d := differ(a, table([]any{"y", "x"}, []any{2.0, 1.0})); d != "" {
		t.Error(d)
	}
	if differ(a, table([]any{"y", "x"}, []any{1.0, 2.0})) == "" {
		t.Error("swapped values went unnoticed")
	}
}

func TestContractIsStrict(t *testing.T) {
	for _, s := range []string{"schema_version: 2", "schema_version: 1\nchecks: [{panel: x}]", "schema_version: 1\nchecs: []",
		"schema_version: 1\nchecks: [{product: a, dashboard: b, panel: c}]",
		"schema_version: 1\nempty: [{product: a, dashboard: b, panel: c}]"} {
		if _, err := ParseContract([]byte(s)); err == nil {
			t.Error("accepted:", s)
		}
	}
}

// Seen in Grafana 13.4: a stat panel with "sum" shows one total for all of Loki's series.
func TestLokiSeriesAreJoined(t *testing.T) {
	two := `{"frames":[{"schema":{"fields":[{"name":"Time","type":"time"},{"name":"Value","type":"number","labels":{"rule":"a"}}]},"data":{"values":[[1],[5]]}},
		{"schema":{"fields":[{"name":"Time","type":"time"},{"name":"Value","type":"number","labels":{"rule":"b"}}]},"data":{"values":[[1],[7]]}}]}`
	for kind, want := range map[string]string{"loki": Pass, "prometheus": Fail} {
		p := fmt.Sprintf(`[{"id":1,"title":"Total","type":"stat","datasource":{"type":%q,"uid":"s"},"options":{"reduceOptions":{"calcs":["sum"]}},"targets":[{"refId":"A","queryType":"instant","expr":"x"}]}]`, kind)
		g, d := board(t, p, func(string) string { return two }, true)
		k := contract(t, "checks: [{product: sib, dashboard: events, panel: Total, value: 12}]")
		if a := last(assure(t, g, d, k, "correctness", nil)); a.Result != want {
			t.Errorf("%s: %s (%s)", kind, a.Result, a.Detail)
		}
	}
}
