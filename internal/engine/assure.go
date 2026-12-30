package engine

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"slices"
	"strconv"
	"strings"
	"time"

	"go.yaml.in/yaml/v3"

	"github.com/matijazezelj/toolbox/internal/config"
	"github.com/matijazezelj/toolbox/internal/grafana"
)

// Results of a check. Only Pass, EmptyExpected and NotApplicable are fine.
const (
	Pass            = "PASS"
	Fail            = "FAIL"
	EmptyExpected   = "EMPTY_EXPECTED"
	EmptyUnexpected = "EMPTY_UNEXPECTED"
	Degraded        = "DEGRADED"
	Unknown         = "UNKNOWN"
	Skipped         = "SKIPPED"
	NotApplicable   = "NOT_APPLICABLE"
)

// Levels of assurance. Each includes the ones before it.
var Levels = []string{"connectivity", "parity", "correctness"}

const (
	ReportVersion   = 1
	ContractVersion = 1
)

var slow = 5 * time.Second // changed by tests

// Contract says what a correct answer is, from a source other than the dashboards.
type Contract struct {
	SchemaVersion int                   `yaml:"schema_version"`
	Empty         []PanelRef            `yaml:"empty"`      // may return nothing
	Varies        []PanelRef            `yaml:"varies"`     // left out of parity
	Standalone    map[string]Standalone `yaml:"standalone"` // by product
	Checks        []Expect              `yaml:"checks"`
}

type PanelRef struct {
	Product   string `yaml:"product"`
	Dashboard string `yaml:"dashboard"` // the UID in the product's own files
	Panel     string `yaml:"panel"`
	Reason    string `yaml:"reason"`
}

// Standalone is a product's own Grafana.
type Standalone struct {
	URL       string `yaml:"url"`
	TokenFile string `yaml:"token_file"`
	CAFile    string `yaml:"ca_file"`
}

type Expect struct {
	PanelRef  `yaml:",inline"`
	From      string             `yaml:"from"`
	To        string             `yaml:"to"`
	Vars      map[string]string  `yaml:"vars"`
	Value     *float64           `yaml:"value"`  // the one number the panel shows
	Values    map[string]float64 `yaml:"values"` // all numbers, by label
	Rows      *int               `yaml:"rows"`
	Tolerance float64            `yaml:"tolerance"`
}

// Assurance is one checked thing.
type Assurance struct {
	Level     string `json:"level"`
	Result    string `json:"result"`
	Product   string `json:"product"`
	Dashboard string `json:"dashboard,omitempty"`
	UID       string `json:"uid,omitempty"`
	Panel     string `json:"panel,omitempty"`
	Detail    string `json:"detail,omitempty"`
	From      string `json:"from,omitempty"`
	To        string `json:"to,omitempty"`
}

type AssuranceReport struct {
	SchemaVersion int                       `json:"schema_version"`
	Level         string                    `json:"level"`
	Started       time.Time                 `json:"started"`
	Finished      time.Time                 `json:"finished"`
	Result        string                    `json:"result"` // PASS, FAIL or UNKNOWN
	Totals        map[string]int            `json:"totals"`
	Products      map[string]map[string]int `json:"products"`
	Dashboards    map[string]map[string]int `json:"dashboards"`
	Checks        []Assurance               `json:"checks"`
}

func ParseContract(raw []byte) (*Contract, error) {
	d := yaml.NewDecoder(bytes.NewReader(raw))
	d.KnownFields(true)
	c := &Contract{}
	if err := d.Decode(c); err != nil {
		return nil, err
	}
	if err := d.Decode(new(any)); !errors.Is(err, io.EOF) {
		return nil, errors.New("only one YAML document is allowed")
	}
	if c.SchemaVersion != ContractVersion {
		return nil, fmt.Errorf("schema_version %d is not supported, this iab reads version %d", c.SchemaVersion, ContractVersion)
	}
	for _, r := range append(slices.Clone(c.Empty), c.Varies...) {
		if r.Product == "" || r.Dashboard == "" || r.Panel == "" || r.Reason == "" {
			return nil, fmt.Errorf("panel %q: product, dashboard, panel and reason are required", r.Panel)
		}
	}
	for _, e := range c.Checks {
		n := 0
		for _, has := range []bool{e.Value != nil, e.Values != nil, e.Rows != nil} {
			if has {
				n++
			}
		}
		if e.Product == "" || e.Dashboard == "" || e.Panel == "" || n != 1 {
			return nil, fmt.Errorf("check of %q: needs product, dashboard, panel and one of value, values or rows", e.Panel)
		}
		if e.Tolerance < 0 {
			return nil, fmt.Errorf("check of %q: tolerance is negative", e.Panel)
		}
	}
	return c, nil
}

// Assure checks up to a level. Problems with a product are results; only a Grafana that can't
// be used at all is an error.
func Assure(ctx context.Context, g *grafana.Client, d *Desired, k *Contract, level string, open func(Standalone) (*grafana.Client, error)) (*AssuranceReport, error) {
	r := &AssuranceReport{SchemaVersion: ReportVersion, Level: level, Started: time.Now().UTC(), Totals: map[string]int{},
		Products: map[string]map[string]int{}, Dashboards: map[string]map[string]int{}}
	if _, err := g.Datasources(ctx); err != nil {
		return nil, err
	}
	boards := map[string]map[string]any{}
	for _, i := range d.Items {
		if i.Kind == Dashboard {
			live, err := g.Dashboard(ctx, i.UID)
			if err != nil {
				return nil, err
			}
			boards[i.UID], _ = live["dashboard"].(map[string]any)
		}
	}
	steps := []func(context.Context, *grafana.Client, *Desired, *Contract, map[string]map[string]any, func(Assurance)) error{connectivity,
		func(ctx context.Context, g *grafana.Client, d *Desired, k *Contract, b map[string]map[string]any, add func(Assurance)) error {
			return parity(ctx, g, d, k, b, open, add)
		}, correctness}
	for n, step := range steps[:slices.Index(Levels, level)+1] {
		err := step(ctx, g, d, k, boards, func(a Assurance) {
			a.Level = Levels[n]
			r.Checks = append(r.Checks, a)
			count := func(m map[string]map[string]int, k string) {
				if m[k] == nil {
					m[k] = map[string]int{}
				}
				m[k][a.Result]++
			}
			r.Totals[a.Result]++
			count(r.Products, a.Product)
			if a.Dashboard != "" {
				count(r.Dashboards, a.Product+" / "+a.Dashboard)
			}
		})
		if err != nil {
			return nil, err
		}
	}
	r.Finished = time.Now().UTC()
	r.Result = Pass
	switch {
	case r.Totals[Fail]+r.Totals[EmptyUnexpected] > 0:
		r.Result = Fail
	case r.Totals[Unknown]+r.Totals[Skipped]+r.Totals[Degraded] > 0 || len(r.Checks) == 0:
		r.Result = Unknown
	}
	return r, nil
}

// product is the third part of an owner, see Identity. The overview belongs to Toolbox.
func product(owner string) string {
	if p := strings.Split(owner, "/"); len(p) == 4 {
		return p[2]
	}
	return toolbox
}

func listed(l []PanelRef, i Item, panel string) *PanelRef {
	for n := range l {
		if l[n].Product == product(i.Owner) && l[n].Dashboard == i.own() && l[n].Panel == panel {
			return &l[n]
		}
	}
	return nil
}

// own is the name a contract uses. The overview has no product, so it has a fixed one.
func (i Item) own() string {
	if i.Own == "" {
		return "overview"
	}
	return i.Own
}

func (i Item) check(p panel) Assurance {
	return Assurance{Product: product(i.Owner), Dashboard: i.Title, UID: i.UID, Panel: p.title, From: p.from, To: p.to}
}

func connectivity(ctx context.Context, g *grafana.Client, d *Desired, k *Contract, boards map[string]map[string]any, add func(Assurance)) error {
	for _, i := range d.Items {
		switch i.Kind {
		case Datasource:
			a := Assurance{Product: product(i.Owner), Panel: "data source " + i.Title, UID: i.UID, Result: Pass}
			t := time.Now()
			h, err := g.Health(ctx, i.UID)
			took := time.Since(t)
			if err == nil && !h.OK && h.Kind != "UNVERIFIED" && took > slow {
				if d.gone == nil {
					d.gone = map[string]string{}
				}
				d.gone[i.UID] = h.Message
			}
			switch {
			case err != nil:
				return err
			case h.Kind == "UNVERIFIED":
				a.Result, a.Detail = Unknown, h.Message
			case !h.OK:
				a.Result, a.Detail = Fail, h.Kind+": "+h.Message
			case took > slow:
				a.Result, a.Detail = Degraded, fmt.Sprintf("answered after %.1f s", took.Seconds())
			}
			add(a)
		case Dashboard:
			if boards[i.UID] == nil {
				add(Assurance{Product: product(i.Owner), Dashboard: i.Title, UID: i.UID, Result: Fail, Detail: "the dashboard is not in Grafana"})
				continue
			}
			for _, p := range panels(boards[i.UID], nil) {
				a := i.check(p)
				rows, _, err := ask(ctx, g, p, d.gone)
				may := listed(k.Empty, i, p.title)
				switch {
				case p.skip != "":
					a.Result, a.Detail = Skipped, p.skip
				case fatal(err):
					return err
				case err != nil:
					a.Result, a.Detail = Fail, err.Error()
				case rows > 0:
					a.Result = Pass
				case may != nil:
					a.Result, a.Detail = EmptyExpected, may.Reason
				case k.SchemaVersion == 0:
					a.Result, a.Detail = Unknown, "empty, and no contract says if that is right"
				default:
					a.Result, a.Detail = EmptyUnexpected, "empty, and the contract doesn't allow it"
				}
				add(a)
			}
		}
	}
	return unmatched(d, boards, append(slices.Clone(k.Empty), k.Varies...), add)
}

// unmatched reports contract entries for panels that don't exist, so a renamed panel can't drop out unseen.
func unmatched(d *Desired, boards map[string]map[string]any, refs []PanelRef, add func(Assurance)) error {
	for _, r := range refs {
		if a, _, _ := find(d, boards, r, nil); a.Result != "" {
			add(a)
		}
	}
	return nil
}

// find returns the panel a contract names, or the result that says why there is none.
func find(d *Desired, boards map[string]map[string]any, r PanelRef, vars map[string]string) (Assurance, Item, panel) {
	a := Assurance{Product: r.Product, Dashboard: r.Dashboard, Panel: r.Panel}
	known := false
	for _, i := range d.Items {
		known = known || product(i.Owner) == r.Product
		if i.Kind != Dashboard || product(i.Owner) != r.Product || i.own() != r.Dashboard {
			continue
		}
		for _, p := range panels(boards[i.UID], vars) {
			if p.title == r.Panel {
				return Assurance{}, i, p
			}
		}
	}
	if !known {
		a.Result, a.Detail = NotApplicable, "the product is not configured"
	} else {
		a.Result, a.Detail = Fail, "the contract names a panel that doesn't exist"
	}
	return a, Item{}, panel{}
}

func fatal(err error) bool {
	s := grafana.Status(err)
	return err != nil && (s == 401 || s == 403 || s == 0 && !errors.As(err, new(queryError)))
}

type queryError string

func (e queryError) Error() string { return string(e) }

// ask runs a panel's queries. When a host is switched off, every query waits for its timeout, and a
// hundred panels take an hour. So a data source in gone is not asked again: its panels fail at once.
func ask(ctx context.Context, g *grafana.Client, p panel, gone map[string]string) (int, map[string]grafana.Result, error) {
	if p.skip != "" {
		return 0, nil, nil
	}
	for _, q := range p.queries {
		m, _ := q.(map[string]any)
		ds, _ := m["datasource"].(map[string]any)
		uid, _ := ds["uid"].(string)
		if why, ok := gone[uid]; ok {
			return 0, nil, queryError("not asked, its data source doesn't answer: " + why)
		}
	}
	res, err := g.Query(ctx, p.from, p.to, p.queries)
	if err != nil {
		return 0, nil, err
	}
	rows := 0
	for _, id := range config.Keys(res) {
		if res[id].Error != "" {
			return 0, nil, queryError(res[id].Error)
		}
		rows += res[id].Rows
	}
	return rows, res, nil
}

func correctness(ctx context.Context, g *grafana.Client, d *Desired, k *Contract, boards map[string]map[string]any, add func(Assurance)) error {
	if len(k.Checks) == 0 {
		add(Assurance{Product: toolbox, Panel: "contract", Result: Skipped, Detail: "no expected values were given, see --contract"})
	}
	for _, e := range k.Checks {
		a, i, p := find(d, boards, e.PanelRef, e.Vars)
		if a.Result != "" {
			add(a)
			continue
		}
		if e.From != "" {
			p.from = e.From
		}
		if e.To != "" {
			p.to = e.To
		}
		a = i.check(p)
		rows, res, err := ask(ctx, g, p, d.gone)
		join(p.queries, res)
		switch {
		case p.skip != "":
			a.Result, a.Detail = Skipped, p.skip
		case fatal(err):
			return err
		case err != nil:
			a.Result, a.Detail = Fail, err.Error()
		default:
			a.Result, a.Detail = e.judge(p.def, rows, res)
		}
		add(a)
	}
	return nil
}

func (e Expect) judge(def map[string]any, rows int, res map[string]grafana.Result) (string, string) {
	if e.Rows != nil {
		if rows != *e.Rows {
			return Fail, fmt.Sprintf("shows %d rows, expected %d", rows, *e.Rows)
		}
		return Pass, fmt.Sprintf("%d rows", rows)
	}
	got, err := shown(def, res)
	if err != nil {
		return Unknown, err.Error()
	}
	want := e.Values
	if e.Value != nil {
		if len(got) == 0 {
			return EmptyUnexpected, "shows nothing, expected " + number(*e.Value)
		}
		if len(got) > 1 {
			return Fail, fmt.Sprintf("shows %d numbers, expected one: %s", len(got), text(got))
		}
		for l := range got {
			want = map[string]float64{l: *e.Value}
		}
	}
	ok := len(got) == len(want)
	for l, w := range want {
		v, has := got[l]
		ok = ok && has && math.Abs(v-w) <= e.Tolerance
	}
	if !ok {
		return Fail, fmt.Sprintf("shows %s, expected %s", text(got), text(want))
	}
	return Pass, "shows " + text(got)
}

func number(f float64) string { return strconv.FormatFloat(f, 'f', -1, 64) }

func text(m map[string]float64) string {
	var s []string
	for _, l := range config.Keys(m) {
		if l == "" {
			s = append(s, number(m[l]))
		} else {
			s = append(s, l+"="+number(m[l]))
		}
	}
	if len(s) == 0 {
		return "nothing"
	}
	return strings.Join(s, ", ")
}

// shown computes the numbers a visitor sees: a query can be right and the panel wrong, when its
// reducer adds up something that is already a total. Transformations are not applied.
func shown(def map[string]any, res map[string]grafana.Result) (map[string]float64, error) {
	o, _ := def["options"].(map[string]any)
	reduce, _ := o["reduceOptions"].(map[string]any)
	calc, every := "", reduce == nil || reduce["values"] == true
	if c, _ := reduce["calcs"].([]any); len(c) > 0 {
		calc, _ = c[0].(string)
	}
	out := map[string]float64{}
	add := func(l string, v float64) error {
		if _, dup := out[l]; dup {
			return fmt.Errorf("two numbers have the label %q", l)
		}
		out[l] = v
		return nil
	}
	for _, id := range config.Keys(res) {
		for _, f := range res[id].Frames {
			for _, n := range f {
				if n.Type != "number" {
					continue
				}
				if !every {
					v, ok, err := reduced(calc, n.Values)
					if err != nil {
						return nil, err
					}
					if ok {
						if err := add(labels(n.Labels), v); err != nil {
							return nil, err
						}
					}
					continue
				}
				for row, x := range n.Values {
					v, ok := float(x)
					if !ok {
						continue
					}
					l := labels(n.Labels)
					for _, s := range f {
						if s.Type == "string" && row < len(s.Values) {
							l = strings.TrimPrefix(l+", "+fmt.Sprint(s.Values[row]), ", ")
						}
					}
					if err := add(l, v); err != nil {
						return nil, err
					}
				}
			}
		}
	}
	return out, nil
}

// join does what Grafana's page does with Loki's current values: it puts all series of a query in one
// table. A panel that adds them up then shows one number, not one per series.
func join(queries []any, res map[string]grafana.Result) {
	for _, q := range queries {
		q, _ := q.(map[string]any)
		ds, _ := q["datasource"].(map[string]any)
		id, _ := q["refId"].(string)
		r, ok := res[id]
		if ds["type"] != "loki" || q["queryType"] != "instant" || !ok || len(r.Frames) < 2 {
			continue
		}
		names := map[string]bool{}
		for _, f := range r.Frames {
			for _, c := range f {
				for k := range c.Labels {
					names[k] = true
				}
			}
		}
		var table []grafana.Field
		for _, k := range config.Keys(names) {
			table = append(table, grafana.Field{Name: k, Type: "string"})
		}
		value := grafana.Field{Name: "Value", Type: "number"}
		for _, f := range r.Frames {
			for _, c := range f {
				if c.Type != "number" {
					continue
				}
				value.Values = append(value.Values, c.Values...)
				for n := range table {
					for range c.Values {
						table[n].Values = append(table[n].Values, c.Labels[table[n].Name])
					}
				}
			}
		}
		r.Frames = [][]grafana.Field{append(table, value)}
		res[id] = r
	}
}

func labels(m map[string]string) string {
	var s []string
	for _, k := range config.Keys(m) {
		if k != "__name__" {
			s = append(s, m[k])
		}
	}
	return strings.Join(s, ", ")
}

func float(v any) (float64, bool) {
	switch v := v.(type) {
	case json.Number:
		f, err := v.Float64()
		return f, err == nil
	case float64:
		return v, true
	}
	return 0, false
}

func reduced(calc string, values []any) (float64, bool, error) {
	var l []float64
	for _, v := range values {
		if f, ok := float(v); ok {
			l = append(l, f)
		}
	}
	if calc == "last" && len(values) > 0 {
		f, ok := float(values[len(values)-1])
		return f, ok, nil
	}
	if len(l) == 0 {
		return 0, false, nil
	}
	sum := 0.0
	for _, f := range l {
		sum += f
	}
	switch calc {
	case "", "lastNotNull", "last":
		return l[len(l)-1], true, nil
	case "firstNotNull":
		return l[0], true, nil
	case "sum":
		return sum, true, nil
	case "mean":
		return sum / float64(len(l)), true, nil
	case "max":
		return slices.Max(l), true, nil
	case "min":
		return slices.Min(l), true, nil
	case "count":
		return float64(len(values)), true, nil
	}
	return 0, false, fmt.Errorf("the panel reduces with %q, which can't be checked", calc)
}

// parity runs each panel in the product's own Grafana and in the shared one, over the same period.
func parity(ctx context.Context, g *grafana.Client, d *Desired, k *Contract, boards map[string]map[string]any, open func(Standalone) (*grafana.Client, error), add func(Assurance)) error {
	// The last minute is left out, because samples still arrive between the two queries.
	end := time.Now().Add(-time.Minute).Truncate(time.Minute)
	own := map[string]*grafana.Client{}
	for _, name := range config.Keys(k.Standalone) {
		c, err := open(k.Standalone[name])
		if err == nil {
			_, err = c.Version(ctx)
		}
		if err != nil {
			add(Assurance{Product: name, Panel: "standalone Grafana", Result: Unknown, Detail: err.Error()})
			continue
		}
		own[name] = c
	}
	if len(k.Standalone) == 0 {
		add(Assurance{Product: toolbox, Panel: "standalone Grafanas", Result: NotApplicable, Detail: "none were given to compare with"})
	}
	for _, i := range d.Items {
		c := own[product(i.Owner)]
		if i.Kind != Dashboard || c == nil || boards[i.UID] == nil {
			continue
		}
		live, err := c.Dashboard(ctx, i.Own)
		theirs, _ := live["dashboard"].(map[string]any)
		if err != nil || theirs == nil {
			a := Assurance{Product: product(i.Owner), Dashboard: i.Title, UID: i.UID, Result: Unknown, Detail: "the product's own Grafana doesn't have this dashboard"}
			if err != nil {
				a.Detail = err.Error()
			}
			add(a)
			continue
		}
		original := map[string]panel{}
		for _, p := range panels(theirs, nil) {
			original[p.id+p.title] = p
		}
		for _, p := range panels(boards[i.UID], nil) {
			a := i.check(p)
			o, ok := original[p.id+p.title]
			length, relative := since(p.from)
			if relative && p.to == "now" {
				p.from, p.to = strconv.FormatInt(end.Add(-length).UnixMilli(), 10), strconv.FormatInt(end.UnixMilli(), 10)
			}
			o.from, o.to, a.From, a.To = p.from, p.to, p.from, p.to
			if v := listed(k.Varies, i, p.title); v != nil {
				a.Result, a.Detail = NotApplicable, v.Reason
			} else if !ok {
				a.Result, a.Detail = Fail, "the product's own dashboard has no such panel, are both the same version?"
			} else if p.skip != "" || !relative {
				a.Result, a.Detail = Skipped, "no fixed period or variable value to compare with"
			} else {
				_, x, err := ask(ctx, g, p, d.gone)
				if fatal(err) {
					return err
				}
				if err != nil {
					a.Result, a.Detail = Fail, "shared: "+err.Error()
					add(a)
					continue
				}
				_, y, oerr := ask(ctx, c, o, nil)
				switch {
				case oerr != nil:
					a.Result, a.Detail = Unknown, "standalone: "+oerr.Error()
				default:
					a.Result = Pass
					if diff := differ(y, x); diff != "" {
						a.Result, a.Detail = Fail, diff
					}
				}
			}
			add(a)
		}
	}
	return nil
}

// since reads now-6h.
func since(s string) (time.Duration, bool) {
	s, ok := strings.CutPrefix(s, "now-")
	if !ok || len(s) < 2 {
		return 0, false
	}
	unit := map[byte]time.Duration{'s': time.Second, 'm': time.Minute, 'h': time.Hour, 'd': 24 * time.Hour, 'w': 7 * 24 * time.Hour}[s[len(s)-1]]
	n, err := strconv.Atoi(s[:len(s)-1])
	return time.Duration(n) * unit, err == nil && unit > 0 && n > 0
}

// differ describes the first difference between two answers, whatever the order of their series.
func differ(own, shared map[string]grafana.Result) string {
	a, b := series(own), series(shared)
	for _, k := range config.Keys(a) {
		if _, ok := b[k]; !ok {
			return fmt.Sprintf("only the standalone Grafana has %s", k)
		}
	}
	for _, k := range config.Keys(b) {
		x, ok := a[k]
		if !ok {
			return fmt.Sprintf("only the shared Grafana has %s", k)
		}
		if len(x) != len(b[k]) {
			return fmt.Sprintf("%s: standalone has %d values, shared %d", k, len(x), len(b[k]))
		}
		for n := range x {
			f, isF := float(x[n])
			h, isH := float(b[k][n])
			if isF && isH && math.Abs(f-h) <= 1e-9*math.Max(math.Abs(f), math.Abs(h)) {
				continue
			}
			if fmt.Sprint(x[n]) != fmt.Sprint(b[k][n]) {
				return fmt.Sprintf("%s, value %d: standalone %v, shared %v", k, n+1, x[n], b[k][n])
			}
		}
	}
	return ""
}

// series puts the rows of a table in a fixed order: backends don't promise one.
func series(res map[string]grafana.Result) map[string][]any {
	out := map[string][]any{}
	for _, id := range config.Keys(res) {
		for _, f := range res[id].Frames {
			rows, table := 0, false
			for _, c := range f {
				rows = max(rows, len(c.Values))
				table = table || c.Type == "string"
			}
			order := make([]int, rows)
			for n := range order {
				order[n] = n
			}
			if table {
				line := func(n int) (s string) {
					for _, c := range f {
						if n < len(c.Values) {
							s += fmt.Sprint(c.Values[n]) + "\x00"
						}
					}
					return
				}
				slices.SortFunc(order, func(a, b int) int { return strings.Compare(line(a), line(b)) })
			}
			for _, c := range f {
				k := strings.TrimSpace(id + " " + c.Name + " " + labels(c.Labels))
				for _, n := range order {
					if n < len(c.Values) {
						out[k] = append(out[k], c.Values[n])
					}
				}
			}
		}
	}
	return out
}
