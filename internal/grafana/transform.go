// Package grafana turns product dashboards into namespaced ones and talks to Grafana's HTTP API.
package grafana

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"net/url"
	"regexp"
	"slices"
	"strings"
)

// Ref is a data source a dashboard may use. Own is the UID in the product's own files.
type Ref struct{ Own, UID, Type string }

// Mapping says what every reference in one product's dashboards becomes.
type Mapping struct {
	Sources map[string]Ref    // by the product's own UID, and by its display name
	Default string            // own UID of the default source, for panels that name none
	Boards  map[string]string // own dashboard UID to new UID
	Tag     string            // identifies the instance
}

// UID joins parts to a valid Grafana UID. Grafana allows 40 characters, so long ones end in a hash.
func UID(parts ...string) string {
	s := "iab-" + strings.Join(parts, "-")
	if len(s) <= 40 {
		return s
	}
	h := sha256.Sum256([]byte(s))
	return strings.TrimRight(s[:31], "-") + "-" + hex.EncodeToString(h[:4])
}

// Transform rewrites a dashboard in place. It returns the product's own UIDs of the data sources
// it uses. A reference it can't resolve is an error: the panel would silently show something else.
func Transform(d map[string]any, m Mapping) ([]string, error) {
	t := &transformer{Mapping: m, used: map[string]bool{}}
	own, _ := d["uid"].(string)
	uid, ok := m.Boards[own]
	if !ok {
		return nil, fmt.Errorf("dashboard has no known uid")
	}
	for _, k := range []string{"__inputs", "__requires", "__elements", "gnetId", "version"} {
		if v, ok := d[k].([]any); ok && len(v) > 0 && k == "__inputs" {
			return nil, fmt.Errorf("%s: exported with __inputs, which is not supported", own)
		}
		delete(d, k)
	}
	t.panels(d["panels"])
	t.walk(d, "")
	if t.err != nil {
		return nil, fmt.Errorf("%s: %w", own, t.err)
	}
	d["uid"], d["id"] = uid, nil
	// Links that list dashboards by tag must stay within this instance.
	if links, ok := d["links"].([]any); ok {
		for _, l := range links {
			if l, ok := l.(map[string]any); ok && l["type"] == "dashboards" {
				l["tags"] = []any{m.Tag}
			}
		}
	}
	tags, _ := d["tags"].([]any)
	d["tags"] = append(slices.Clone(tags), "iab", m.Tag)
	var used []string
	for u := range t.used {
		used = append(used, u)
	}
	slices.Sort(used)
	return used, nil
}

type transformer struct {
	Mapping
	used map[string]bool
	err  error
}

func (t *transformer) fail(f string, a ...any) {
	if t.err == nil {
		t.err = fmt.Errorf(f, a...)
	}
}

func builtin(s string) bool {
	return strings.HasPrefix(s, "-- ") || s == "grafana" || s == "__expr__" || strings.HasPrefix(s, "$")
}

func (t *transformer) source(s string) Ref {
	r, ok := t.Sources[s]
	if !ok {
		t.fail("unknown data source %q", s)
		return Ref{}
	}
	t.used[r.Own] = true
	return r
}

// panels names the default data source where a query relies on Grafana's default,
// which in a shared Grafana belongs to someone else.
func (t *transformer) panels(v any) {
	list, _ := v.([]any)
	for _, p := range list {
		p, ok := p.(map[string]any)
		if !ok {
			continue
		}
		if p["libraryPanel"] != nil {
			t.fail("panel %v is a library panel, which is not supported", p["title"])
		}
		t.panels(p["panels"])
		targets, _ := p["targets"].([]any)
		if len(targets) == 0 || p["datasource"] != nil {
			continue
		}
		missing := false
		for _, q := range targets {
			if q, ok := q.(map[string]any); ok && q["datasource"] == nil {
				missing = true
			}
		}
		if missing {
			if t.Default == "" {
				t.fail("panel %v uses Grafana's default data source, and the product declares none", p["title"])
				continue
			}
			p["datasource"] = t.Default
		}
	}
}

func (t *transformer) walk(v any, key string) {
	switch v := v.(type) {
	case []any:
		for i, x := range v {
			if s, ok := x.(string); ok {
				v[i] = t.text(s, key)
			} else {
				t.walk(x, key)
			}
		}
	case map[string]any:
		if v["type"] == "datasource" && v["query"] != nil && v["name"] != nil {
			t.fail("variable %v selects a data source, which is not supported", v["name"])
		}
		for k, x := range v {
			switch k {
			case "datasource":
				switch d := x.(type) {
				case string:
					if d != "" && !builtin(d) {
						r := t.source(d)
						v[k] = map[string]any{"type": r.Type, "uid": r.UID}
					}
				case map[string]any:
					uid, _ := d["uid"].(string)
					typ, _ := d["type"].(string)
					if uid == "" && typ != "" && typ != "datasource" && typ != "grafana" {
						if uid = t.Default; t.Sources[uid].Type != typ {
							t.fail("a %s query names no data source, and the product's default has another type", typ)
						}
					}
					if uid != "" && !builtin(uid) {
						r := t.source(uid)
						d["uid"], d["type"] = r.UID, r.Type
					}
				}
			case "datasourceUid":
				if s, ok := x.(string); ok && s != "" && !builtin(s) {
					v[k] = t.source(s).UID
				}
			case "dashboardUid", "dashboardUID":
				if s, ok := x.(string); ok && s != "" {
					v[k] = t.board(s)
				}
			default:
				if s, ok := x.(string); ok {
					v[k] = t.text(s, k)
				} else {
					t.walk(x, k)
				}
			}
		}
	}
}

func (t *transformer) board(uid string) string {
	n, ok := t.Boards[uid]
	if !ok {
		t.fail("link to unknown dashboard %q", uid)
	}
	return n
}

var (
	mdLink = regexp.MustCompile(`\]\((/[^)\s]+)\)`)
	href   = regexp.MustCompile(`(href=")(/[^"]+)(")`)
	dPath  = regexp.MustCompile(`^(/d/)([^/?#]+)(.*)$`)
)

// text rewrites links. Only URLs and Markdown or HTML content are touched, never queries.
func (t *transformer) text(s, key string) string {
	switch key {
	case "url", "linkUrl":
		return t.link(s)
	case "content":
		s = mdLink.ReplaceAllStringFunc(s, func(x string) string {
			return "](" + t.link(mdLink.FindStringSubmatch(x)[1]) + ")"
		})
		return href.ReplaceAllStringFunc(s, func(x string) string {
			g := href.FindStringSubmatch(x)
			return g[1] + t.link(g[2]) + g[3]
		})
	}
	return s
}

func (t *transformer) link(s string) string {
	if g := dPath.FindStringSubmatch(s); g != nil {
		return g[1] + t.board(g[2]) + g[3]
	}
	path, query, ok := strings.Cut(s, "?")
	if !ok || !strings.HasSuffix(path, "/explore") {
		return s
	}
	// Explore links carry the data source inside JSON in the query string.
	parts := strings.Split(query, "&")
	for i, p := range parts {
		k, enc, _ := strings.Cut(p, "=")
		if k != "panes" && k != "left" && k != "right" {
			continue
		}
		raw, err := url.QueryUnescape(enc)
		if err != nil {
			t.fail("explore link can't be read")
			return s
		}
		var v any
		if json.Unmarshal([]byte(raw), &v) != nil {
			t.fail("explore link can't be read")
			return s
		}
		t.explore(v)
		b, err := json.Marshal(v)
		if err != nil {
			t.fail("explore link can't be written")
			return s
		}
		parts[i] = k + "=" + url.QueryEscape(string(b))
	}
	return path + "?" + strings.Join(parts, "&")
}

// explore handles panes, where a data source is a plain UID or name.
func (t *transformer) explore(v any) {
	switch v := v.(type) {
	case []any:
		for _, x := range v {
			t.explore(x)
		}
	case map[string]any:
		for k, x := range v {
			if s, ok := x.(string); ok && k == "datasource" && !builtin(s) {
				v[k] = t.source(s).UID
				continue
			}
			if d, ok := x.(map[string]any); ok && k == "datasource" {
				if s, _ := d["uid"].(string); s != "" && !builtin(s) {
					r := t.source(s)
					d["uid"], d["type"] = r.UID, r.Type
				}
				continue
			}
			t.explore(x)
		}
	}
}

// RewriteJSONData resolves data sources that a data source refers to, such as Tempo's trace-to-logs.
// Links to a source that isn't configured are dropped, and reported.
func RewriteJSONData(v map[string]any, sources map[string]Ref) (map[string]any, []string) {
	out, dropped := map[string]any{}, []string{}
	for k, x := range v {
		if m, ok := x.(map[string]any); ok {
			if uid, ok := m["datasourceUid"].(string); ok {
				r, known := sources[uid]
				if !known {
					dropped = append(dropped, k)
					continue
				}
				c := map[string]any{}
				for a, b := range m {
					c[a] = b
				}
				c["datasourceUid"] = r.UID
				out[k] = c
				continue
			}
		}
		out[k] = x
	}
	slices.Sort(dropped)
	return out, dropped
}

// Hash identifies content. encoding/json sorts keys, so equal content has an equal hash.
func Hash(v any) string {
	b, err := json.Marshal(v)
	if err != nil {
		panic(err) // only plain JSON values reach this
	}
	h := sha256.Sum256(b)
	return hex.EncodeToString(h[:])
}
