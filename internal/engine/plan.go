package engine

import (
	"context"
	"fmt"
	"slices"
	"strings"

	"github.com/matijazezelj/toolbox/internal/config"
	"github.com/matijazezelj/toolbox/internal/grafana"
)

const (
	Create    = "CREATE"
	Update    = "UPDATE"
	Import    = "IMPORT"
	Unchanged = "UNCHANGED"
	Conflict  = "CONFLICT"
	Remove    = "REMOVE"
)

type Change struct {
	Action      string   `json:"action"`
	Kind        string   `json:"kind"`
	UID         string   `json:"uid"`
	Title       string   `json:"title"`
	Owner       string   `json:"owner"`
	Host        string   `json:"host"`
	Reason      string   `json:"reason"`
	Changed     []string `json:"changed_fields,omitempty"`
	DependsOn   []string `json:"depends_on,omitempty"`
	Rollback    string   `json:"rollback,omitempty"`
	LiveHash    string   `json:"live_hash,omitempty"`
	DesiredHash string   `json:"desired_hash,omitempty"`

	item Item
	live map[string]any
}

type Plan struct {
	SchemaVersion int      `json:"schema_version"`
	Environment   string   `json:"environment"`
	Grafana       string   `json:"grafana"`
	Version       string   `json:"grafana_version"`
	Changes       []Change `json:"changes"`
	Network       []Path   `json:"network"`
	Notes         []string `json:"notes,omitempty"`
	// Digest covers every change and the live content it is based on.
	Digest string `json:"digest"`
}

func (p *Plan) Count(action string) int {
	n := 0
	for _, c := range p.Changes {
		if c.Action == action {
			n++
		}
	}
	return n
}

// Pending counts what apply would do.
func (p *Plan) Pending() int {
	return p.Count(Create) + p.Count(Update) + p.Count(Import) + p.Count(Remove)
}

type Options struct {
	Remove    bool     // carry out removals, not only show them
	Overwrite []string // dashboards or data sources whose outside edits may be replaced
}

// MakePlan only reads. It reports every collision instead of stopping at the first.
func MakePlan(ctx context.Context, c *config.Config, g *grafana.Client, st *State, d *Desired, o Options) (*Plan, error) {
	p := &Plan{SchemaVersion: 1, Environment: c.Environment.Name, Grafana: c.Infrastructure.Grafana.URL, Notes: slices.Clone(d.Notes), Network: slices.Clone(d.Network)}
	var err error
	if p.Version, err = g.Version(ctx); err != nil {
		return nil, fmt.Errorf("can't reach Grafana at %s: %w", p.Grafana, err)
	}
	sources, err := g.Datasources(ctx)
	if err != nil {
		return nil, err
	}
	names := map[string]string{}
	for _, s := range sources {
		names[fmt.Sprint(s["name"])] = fmt.Sprint(s["uid"])
	}
	want := map[string]bool{}
	for _, i := range d.Items {
		want[key(i.Kind, i.UID)] = true
		live, err := read(ctx, g, i.Kind, i.UID)
		if err != nil {
			return nil, err
		}
		ch := compare(st, i, live, o)
		if other, taken := names[i.Title]; i.Kind == Datasource && taken && other != i.UID {
			ch.Action, ch.Reason = Conflict, "another data source already has this name"
		}
		p.Changes = append(p.Changes, ch)
	}
	// Owned resources that are no longer wanted. Dashboards go first, folders last.
	var gone []Change
	for _, k := range config.Keys(st.Resources) {
		r := st.Resources[k]
		if want[k] {
			continue
		}
		live, err := read(ctx, g, r.Kind, r.UID)
		if err != nil {
			return nil, err
		}
		ch := Change{Action: Remove, Kind: r.Kind, UID: r.UID, Title: r.Title, Owner: r.Owner, Host: c.Infrastructure.GrafanaHost(), LiveHash: liveHash(r.Kind, live),
			Reason: "no longer in the configuration", Rollback: "add the product again", item: Item{Kind: r.Kind, UID: r.UID}, live: live}
		switch {
		case live == nil:
			ch.Reason = "already gone from Grafana, only the record is removed"
		case ch.LiveHash != r.Live && !slices.Contains(o.Overwrite, r.UID):
			ch.Action, ch.Reason = Conflict, "was changed outside Toolbox and is not removed; to remove it anyway: --overwrite "+r.UID
		case !o.Remove:
			ch.Action = Unchanged
			p.Notes = append(p.Notes, fmt.Sprintf("%s %q is no longer in the configuration and is kept; to remove it: --remove", r.Kind, r.Title))
		}
		gone = append(gone, ch)
	}
	order := []string{Dashboard, Datasource, Folder}
	slices.SortStableFunc(gone, func(a, b Change) int { return slices.Index(order, a.Kind) - slices.Index(order, b.Kind) })
	p.Changes = append(p.Changes, gone...)
	// Connectivity of data sources that exist already. New ones can only be tested once created.
	for i, n := range p.Network {
		if !slices.ContainsFunc(p.Changes, func(c Change) bool { return c.UID == n.UID && c.Action == Unchanged }) {
			p.Network[i].Evidence = "tested by Grafana during apply, before any dashboard is added"
			continue
		}
		h, err := g.Health(ctx, n.UID)
		if err != nil {
			return nil, err
		}
		p.Network[i].Status, p.Network[i].Evidence = h.Kind, h.Message
	}
	type sig struct{ A, K, U, L, D string }
	var sigs []sig
	for _, c := range p.Changes {
		sigs = append(sigs, sig{c.Action, c.Kind, c.UID, c.LiveHash, c.DesiredHash})
	}
	p.Digest = grafana.Hash([]any{p.Environment, p.Grafana, sigs})
	return p, nil
}

func compare(st *State, i Item, live map[string]any, o Options) Change {
	c := Change{Kind: i.Kind, UID: i.UID, Title: i.Title, Owner: i.Owner, Host: i.Host, DependsOn: i.Needs,
		LiveHash: liveHash(i.Kind, live), DesiredHash: desiredHash(i), item: i, live: live}
	fp := fingerprint(st.Salt, i.Secrets)
	r, owned := st.Resources[key(i.Kind, i.UID)]
	switch {
	case live == nil:
		c.Action, c.Reason, c.Rollback = Create, "does not exist", "remove it"
		if owned {
			c.Reason = "was removed outside Toolbox"
		}
	case i.Kind == Dashboard && provisioned(live):
		c.Action, c.Reason = Conflict, "is provisioned from files in that Grafana"
	case i.Kind == Datasource && live["readOnly"] == true:
		c.Action, c.Reason = Conflict, "is provisioned from files in that Grafana"
	case !owned:
		if c.Changed = diff(i, live); len(c.Changed) == 0 {
			c.Action, c.Reason = Import, "exists with the same content, only the ownership is recorded"
			if len(i.Secrets) > 0 {
				c.Action, c.Reason = Conflict, "exists but was not created by this environment, and its password can't be compared"
			}
		} else {
			c.Action, c.Reason = Conflict, "exists but was not created by this environment"
		}
		if c.Action == Conflict && slices.Contains(o.Overwrite, i.UID) {
			c.Action, c.Reason, c.Rollback = Update, "existing content is replaced, as requested", "previous definition is kept in backups"
		}
	case r.Live != c.LiveHash && !slices.Contains(o.Overwrite, i.UID):
		c.Action, c.Reason = Conflict, "was changed outside Toolbox; to replace it: --overwrite "+i.UID
	case r.Desired == c.DesiredHash && r.Live == c.LiveHash && r.Secret == fp:
		c.Action, c.Reason = Unchanged, "matches"
	default:
		c.Action, c.Reason, c.Rollback = Update, "differs from the configuration", "previous definition is kept in backups"
		if c.Changed = diff(i, live); r.Secret != fp {
			c.Changed = append(c.Changed, "password")
		}
	}
	return c
}

func provisioned(live map[string]any) bool {
	m, _ := live["meta"].(map[string]any)
	return m["provisioned"] == true
}

func read(ctx context.Context, g *grafana.Client, kind, uid string) (map[string]any, error) {
	switch kind {
	case Folder:
		return g.Folder(ctx, uid)
	case Datasource:
		return g.Datasource(ctx, uid)
	}
	return g.Dashboard(ctx, uid)
}

// content keeps the fields that someone can change on purpose.
func content(kind string, live map[string]any) map[string]any {
	out := map[string]any{}
	switch kind {
	case Folder:
		out["title"] = live["title"]
	case Datasource:
		for _, k := range []string{"name", "type", "url", "access", "user", "database", "basicAuth", "basicAuthUser", "isDefault", "jsonData"} {
			// Grafana returns empty values for fields that were never set.
			if v := live[k]; v != nil && v != "" && v != false {
				out[k] = v
			}
		}
	case Dashboard:
		b, _ := live["dashboard"].(map[string]any)
		if b == nil {
			b = live
		} else if m, ok := live["meta"].(map[string]any); ok {
			out["folder"] = m["folderUid"]
		}
		for k, v := range b {
			if k != "id" && k != "version" {
				out[k] = v
			}
		}
	}
	return out
}

func liveHash(kind string, live map[string]any) string {
	if live == nil {
		return ""
	}
	return grafana.Hash(content(kind, live))
}

func desiredHash(i Item) string { return grafana.Hash(desiredContent(i)) }

func desiredContent(i Item) map[string]any {
	m := content(i.Kind, i.Body)
	if i.Kind == Dashboard {
		m["folder"] = i.Folder
	}
	return m
}

// diff names the top-level fields that differ, never their values.
func diff(i Item, live map[string]any) []string {
	a, b := desiredContent(i), content(i.Kind, live)
	var out []string
	for k, v := range a {
		if v != nil && grafana.Hash(v) != grafana.Hash(b[k]) {
			out = append(out, k)
		}
	}
	slices.Sort(out)
	return out
}

// Blocked is true when a conflict must be resolved first.
func (p *Plan) Blocked() bool { return p.Count(Conflict) > 0 }

func (c Change) String() string { return strings.ToLower(c.Action) + " " + c.Kind + " " + c.UID }
