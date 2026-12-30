package engine

import (
	"context"
	"errors"
	"fmt"
	"time"

	"github.com/matijazezelj/toolbox/internal/grafana"
)

type Step struct {
	Change
	Result string `json:"result"` // done, failed, skipped
	Error  string `json:"error,omitempty"`
}

type Report struct {
	Steps  []Step                   `json:"steps"`
	Checks map[string]grafana.Check `json:"data_sources"`
}

func (r *Report) Failed() int {
	n := 0
	for _, s := range r.Steps {
		if s.Result != "done" {
			n++
		}
	}
	for _, c := range r.Checks {
		if !c.OK {
			n++
		}
	}
	return n
}

// Grafana keeps using a data source's previous address for 5 seconds after its last use, so a
// test right after an update can pass or fail for the old one. It also misses an update made in
// the same second as the change before it. Measured on 13.4.0. Variables so tests can shorten them.
var (
	cacheTime  = 6 * time.Second
	updateTick = 1100 * time.Millisecond
	retryTime  = time.Second
)

func pause(ctx context.Context, d time.Duration) error {
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-time.After(d):
		return nil
	}
}

// Apply carries out a plan in order: folders, data sources, connection tests, dashboards, removals.
// Several HTTP calls can't be atomic. Every finished step is recorded at once, so running it
// again continues where it stopped. Dashboards of a data source that doesn't answer are not added.
func Apply(ctx context.Context, g *grafana.Client, st *State, p *Plan, log func(string)) (*Report, error) {
	if p.Blocked() {
		return nil, errors.New("the plan has conflicts")
	}
	r := &Report{Checks: map[string]grafana.Check{}}
	broken := map[string]string{} // resource key to reason
	check := func(uid string) (grafana.Check, error) {
		if c, ok := r.Checks[uid]; ok {
			return c, nil
		}
		c, err := g.Health(ctx, uid)
		// A backend can be reachable a moment after it was added.
		for try := 0; err == nil && !c.OK && c.Kind != "UNVERIFIED" && try < 2; try++ {
			if err := pause(ctx, retryTime); err != nil {
				return c, err
			}
			c, err = g.Health(ctx, uid)
		}
		if err == nil {
			r.Checks[uid] = c
			log(fmt.Sprintf("tested    %s from Grafana: %s", uid, c.Kind))
		}
		return c, err
	}
	for _, c := range p.Changes {
		if err := ctx.Err(); err != nil {
			return r, err
		}
		if c.Kind == Datasource && c.Action == Unchanged && c.item.Body != nil {
			if _, err := check(c.UID); err != nil {
				return r, err
			}
		}
		if c.Action == Unchanged {
			continue
		}
		s := Step{Change: c, Result: "done"}
		var err error
		if why := broken[key(Folder, c.item.Folder)]; why != "" && c.Kind == Dashboard {
			s.Result, s.Error = "skipped", "its folder is missing"
		}
		for _, uid := range c.item.Needs {
			if why := broken[key(Datasource, uid)]; why != "" {
				s.Result, s.Error = "skipped", "data source "+uid+" is missing"
				continue
			}
			h, err := check(uid)
			if err != nil {
				return r, err
			}
			if !h.OK {
				s.Result, s.Error = "skipped", "Grafana can't use "+uid+": "+h.Kind
			}
		}
		// A data source that existed before may still be cached under the same UID.
		cached := c.Kind == Datasource && (c.Action == Update || st.Resources[key(c.Kind, c.UID)].UID != "")
		if s.Result == "done" && cached {
			if err := pause(ctx, updateTick); err != nil {
				return r, err
			}
		}
		if s.Result == "done" {
			if err = do(ctx, g, st, c); err != nil {
				s.Result, s.Error = "failed", err.Error()
				broken[key(c.Kind, c.UID)] = s.Error
			}
		}
		r.Steps = append(r.Steps, s)
		log(fmt.Sprintf("%-9s %s %s %q %s", s.Result, c.Action, c.Kind, c.Title, s.Error))
		if s.Result != "skipped" {
			if e := errors.Join(st.Audit(c, s.Result), st.Save()); e != nil {
				return r, fmt.Errorf("the change was made but not recorded: %w", e)
			}
		}
		// Without a valid token nothing else can work.
		if grafana.Status(err) == 401 {
			return r, err
		}
		if c.Kind == Datasource && c.Action != Remove && s.Result == "done" {
			if cached {
				if err := pause(ctx, cacheTime); err != nil {
					return r, err
				}
			}
			if _, err := check(c.UID); err != nil {
				return r, err
			}
		}
	}
	return r, nil
}

func do(ctx context.Context, g *grafana.Client, st *State, c Change) error {
	k := key(c.Kind, c.UID)
	if c.Action != Import {
		// The plan can be minutes old. Look again right before the change.
		live, err := read(ctx, g, c.Kind, c.UID)
		if err != nil {
			return err
		}
		if liveHash(c.Kind, live) != c.LiveHash {
			return errors.New("changed in Grafana since the plan was made, plan again")
		}
		if live != nil {
			if err := st.Backup(c.Kind, c.UID, live); err != nil {
				return err
			}
		}
		if c.Action == Remove {
			if live != nil {
				if err := remove(ctx, g, c); err != nil {
					return err
				}
			}
			delete(st.Resources, k)
			return nil
		}
		if err := write(ctx, g, c, live); err != nil {
			return err
		}
	}
	live, err := read(ctx, g, c.Kind, c.UID)
	if err != nil {
		return err
	}
	if live == nil {
		return errors.New("Grafana accepted it, but it is not there")
	}
	st.Resources[k] = Resource{Kind: c.Kind, UID: c.UID, Title: c.Title, Owner: c.Owner, Desired: c.DesiredHash,
		Live: liveHash(c.Kind, live), Secret: fingerprint(st.Salt, c.item.Secrets), Applied: time.Now().UTC()}
	return nil
}

func write(ctx context.Context, g *grafana.Client, c Change, live map[string]any) error {
	i := c.item
	switch c.Kind {
	case Folder:
		if live == nil {
			return g.CreateFolder(ctx, i.UID, i.Title)
		}
		return errors.New("renaming a folder is not supported")
	case Datasource:
		body := map[string]any{}
		for k, v := range i.Body {
			body[k] = v
		}
		if len(i.Secrets) > 0 {
			body["secureJsonData"] = i.Secrets
		}
		if live == nil {
			return g.CreateDatasource(ctx, body)
		}
		body["version"] = live["version"]
		return g.UpdateDatasource(ctx, i.UID, body)
	}
	if live == nil {
		return g.SaveDashboard(ctx, i.Folder, i.Body, nil)
	}
	old, _ := live["dashboard"].(map[string]any)
	return g.SaveDashboard(ctx, i.Folder, i.Body, old["version"])
}

func remove(ctx context.Context, g *grafana.Client, c Change) error {
	switch c.Kind {
	case Dashboard:
		return g.DeleteDashboard(ctx, c.UID)
	case Datasource:
		return g.DeleteDatasource(ctx, c.UID)
	}
	n, err := g.InFolder(ctx, c.UID)
	if err != nil {
		return err
	}
	if n > 0 {
		return errors.New("the folder still holds something else, so it stays")
	}
	return g.DeleteFolder(ctx, c.UID)
}
