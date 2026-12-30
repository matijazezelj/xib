package engine

import (
	"context"
	"encoding/json"
	"fmt"
	"regexp"
	"slices"
	"strings"

	"github.com/matijazezelj/toolbox/internal/grafana"
)

// PanelCheck is the outcome of a panel's own queries, run by Grafana against the real backend.
type PanelCheck struct {
	Dashboard string `json:"dashboard"`
	UID       string `json:"uid"`
	Panel     string `json:"panel"`
	Owner     string `json:"owner"`
	Status    string `json:"status"` // DATA, EMPTY, FAILED or UNVERIFIED
	Rows      int    `json:"rows"`
	Error     string `json:"error,omitempty"`
}

// Verify reads each dashboard back from Grafana and runs its queries. EMPTY is not a failure,
// but it isn't proof either: the query is valid and returned nothing.
func Verify(ctx context.Context, g *grafana.Client, d *Desired) ([]PanelCheck, error) {
	var out []PanelCheck
	for _, i := range d.Items {
		if i.Kind != Dashboard {
			continue
		}
		live, err := g.Dashboard(ctx, i.UID)
		if err != nil {
			return out, err
		}
		b, _ := live["dashboard"].(map[string]any)
		if b == nil {
			out = append(out, PanelCheck{Dashboard: i.Title, UID: i.UID, Owner: i.Owner, Status: "FAILED", Error: "the dashboard is not in Grafana"})
			continue
		}
		for _, p := range panels(b, nil) {
			c := PanelCheck{Dashboard: i.Title, UID: i.UID, Owner: i.Owner, Panel: p.title}
			if p.skip != "" {
				c.Status, c.Error = "UNVERIFIED", p.skip
				out = append(out, c)
				continue
			}
			res, err := g.Query(ctx, p.from, p.to, p.queries)
			switch s := grafana.Status(err); {
			case err != nil && (s == 0 || s == 401 || s == 403):
				return out, err
			case err != nil:
				c.Status, c.Error = "FAILED", err.Error()
			default:
				c.Status = "EMPTY"
				for _, r := range res {
					c.Rows += r.Rows
					if r.Error != "" {
						c.Status, c.Error = "FAILED", r.Error
					}
				}
				if c.Status == "EMPTY" && c.Rows > 0 {
					c.Status = "DATA"
				}
			}
			out = append(out, c)
		}
	}
	return out, nil
}

// panel is a panel with its queries, ready to send.
type panel struct {
	title    string
	id       string
	def      map[string]any
	queries  []any
	skip     string // why it can't be tested
	from, to string
}

// panels returns every panel that queries a data source. set replaces the values of variables.
func panels(b map[string]any, set map[string]string) []panel {
	vars, unknown := variables(b)
	for k, v := range set {
		vars[k] = v
		unknown = slices.DeleteFunc(unknown, func(u string) bool { return u == k })
	}
	from, to := "now-6h", "now"
	if t, ok := b["time"].(map[string]any); ok {
		if s, ok := t["from"].(string); ok {
			from = s
		}
		if s, ok := t["to"].(string); ok {
			to = s
		}
	}
	var out []panel
	for _, def := range flatten(b["panels"]) {
		p := panel{title: fmt.Sprint(def["title"]), id: fmt.Sprint(def["id"]), def: def, from: from, to: to}
		targets, _ := def["targets"].([]any)
		for n, t := range targets {
			t, ok := t.(map[string]any)
			if !ok || t["hide"] == true {
				continue
			}
			q := map[string]any{}
			for k, v := range t {
				if s, ok := v.(string); ok {
					v = vars.expand(s)
					for _, u := range unknown {
						if regexp.MustCompile(`\$\{?` + regexp.QuoteMeta(u) + `\b`).MatchString(s) {
							p.skip = "variable " + u + " has no value to test with"
						}
					}
				}
				q[k] = v
			}
			if q["datasource"] == nil {
				q["datasource"] = def["datasource"]
			}
			if ds, _ := q["datasource"].(map[string]any); ds != nil && strings.HasPrefix(fmt.Sprint(ds["uid"]), "-- ") {
				continue
			}
			if q["refId"] == nil {
				q["refId"] = string(rune('A' + n))
			}
			q["intervalMs"], q["maxDataPoints"] = 60000, 500
			p.queries = append(p.queries, q)
		}
		if len(p.queries) > 0 {
			out = append(out, p)
		}
	}
	return out
}

func flatten(v any) []map[string]any {
	list, _ := v.([]any)
	var out []map[string]any
	for _, p := range list {
		if p, ok := p.(map[string]any); ok {
			out = append(append(out, p), flatten(p["panels"])...)
		}
	}
	return out
}

type values map[string]string

// variables picks what a visitor sees first: everything for a query, the default for text.
func variables(b map[string]any) (values, []string) {
	v, unknown := values{}, []string{}
	t, _ := b["templating"].(map[string]any)
	list, _ := t["list"].([]any)
	for _, x := range list {
		x, ok := x.(map[string]any)
		if !ok {
			continue
		}
		name, _ := x["name"].(string)
		all, _ := x["allValue"].(string)
		query, _ := x["query"].(string)
		cur, _ := x["current"].(map[string]any)
		val, isText := cur["value"].(string)
		switch {
		case x["type"] == "textbox" || x["type"] == "constant":
			v[name] = query
		case all != "":
			v[name] = all
		case x["includeAll"] == true || x["type"] == "query":
			v[name] = ".*"
		case isText && val != "":
			v[name] = val
		default:
			unknown = append(unknown, name)
		}
	}
	return v, unknown
}

var varRE = regexp.MustCompile(`\$\{(\w+)(?::(\w+))?\}|\$(\w+)|\[\[(\w+)\]\]`)

// expand does what Grafana's page does before it sends a query. Names it doesn't know,
// such as $__interval, stay for the backend.
func (v values) expand(s string) string {
	return varRE.ReplaceAllStringFunc(s, func(m string) string {
		g := varRE.FindStringSubmatch(m)
		val, ok := v[g[1]+g[3]+g[4]]
		if !ok {
			return m
		}
		switch g[2] {
		case "sqlstring", "singlequote":
			return "'" + strings.ReplaceAll(val, "'", "''") + "'"
		case "doublequote", "json":
			b, _ := json.Marshal(val)
			return string(b)
		}
		return val
	})
}
