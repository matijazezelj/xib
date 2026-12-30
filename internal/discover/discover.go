// Package discover looks for known products on the hosts in the configuration. It only reads.
package discover

import (
	"context"
	"errors"
	"fmt"
	"path"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/matijazezelj/toolbox/internal/catalog"
	"github.com/matijazezelj/toolbox/internal/config"
	"github.com/matijazezelj/toolbox/internal/transport"
)

type Host struct {
	Name       string    `json:"host"`
	Transport  string    `json:"transport"`
	Management string    `json:"management"` // reachable, external, or why not
	Detail     string    `json:"detail,omitempty"`
	Observed   time.Time `json:"observed"`
	Stale      bool      `json:"stale,omitempty"` // Products are from an earlier observation
	Identity   string    `json:"identity,omitempty"`
	Changed    bool      `json:"identity_changed,omitempty"`
	System     string    `json:"system,omitempty"`
	Docker     string    `json:"docker,omitempty"`
	Compose    string    `json:"compose,omitempty"`
	Products   []Product `json:"products"`
	Other      int       `json:"other_compose_projects"` // counted, never described
}

type Product struct {
	Product    string    `json:"product"`
	Projects   []string  `json:"compose_projects"`
	Version    string    `json:"version"`
	Confidence string    `json:"confidence"`
	Evidence   []string  `json:"evidence"`
	State      string    `json:"state"`
	Services   []Service `json:"services"`
	Registered string    `json:"registered_as,omitempty"`
	Dashboards string    `json:"dashboards"` // stock, modified or unknown
}

type Service struct {
	Endpoint  string `json:"endpoint,omitempty"`
	Name      string `json:"name"`
	State     string `json:"state"`
	Exposure  string `json:"exposure,omitempty"` // how other hosts could reach it
	Published bool   `json:"published"`          // on an address other than loopback
}

// Unreachable explains why a product's endpoint can't be used from another host, as last observed.
func (h Host) Unreachable(product, endpoint string) string {
	for _, p := range h.Products {
		for _, s := range p.Services {
			if p.Product == product && s.Endpoint == endpoint && s.Exposure != "" && !s.Published {
				return s.Exposure
			}
		}
	}
	return ""
}

type container struct{ name, project, service, state, status, image, ports, dir string }

// Run asks every host at once. A host that fails doesn't affect the others.
func Run(ctx context.Context, c *config.Config, cat catalog.Catalog, hosts []string) []Host {
	out := make([]Host, len(hosts))
	var wg sync.WaitGroup
	slots := make(chan struct{}, 8)
	for i, n := range hosts {
		wg.Add(1)
		go func() {
			defer wg.Done()
			slots <- struct{}{}
			defer func() { <-slots }()
			out[i] = one(ctx, n, c.Hosts[n].Transport, transport.New(c, c.Hosts[n]), cat)
			for j, p := range out[i].Products {
				for _, k := range config.Keys(c.Products) {
					if r := c.Products[k]; r.Host == n && r.Product == p.Product {
						out[i].Products[j].Registered = k
					}
				}
			}
		}()
	}
	wg.Wait()
	return out
}

func one(ctx context.Context, name, kind string, r transport.Runner, cat catalog.Catalog) Host {
	h := Host{Name: name, Transport: kind, Observed: time.Now().UTC().Truncate(time.Second), Management: "external", Products: []Product{}}
	if r == nil {
		return h
	}
	fail := func(err error) Host {
		var e *transport.Error
		h.Management = "failed"
		if errors.As(err, &e) {
			h.Management, h.Detail = string(e.Kind), e.Detail
		}
		return h
	}
	sys, err := r.Run(ctx, transport.System())
	if err != nil {
		return fail(err)
	}
	h.System = strings.TrimSpace(sys)
	info, err := r.Run(ctx, transport.DockerInfo())
	if err != nil {
		return fail(err)
	}
	f := transport.Fields(strings.TrimSpace(info))
	if len(f) != 3 || f[0] == "" || f[1] == "" {
		return fail(&transport.Error{Kind: transport.NoDocker})
	}
	h.Identity, h.Docker = f[0], f[1]+" "+f[2]
	if v, err := r.Run(ctx, transport.ComposeVersion()); err == nil {
		h.Compose = strings.TrimSpace(v)
	}
	list, err := r.Run(ctx, transport.Containers())
	if err != nil {
		return fail(err)
	}
	h.Management = "reachable"
	var cs []container
	for _, l := range strings.Split(strings.TrimSpace(list), "\n") {
		if f := transport.Fields(l); len(f) == 8 {
			cs = append(cs, container{f[0], f[1], f[2], f[3], f[4], f[5], f[6], f[7]})
		}
	}
	mine := map[string]bool{}
	for _, id := range cat.IDs() {
		for _, g := range groups(cat[id], cs) {
			h.Products = append(h.Products, describe(ctx, r, cat[id], g))
			for _, x := range g {
				mine[x.project] = true
			}
		}
	}
	other := map[string]bool{}
	for _, x := range cs {
		if !mine[x.project] {
			other[x.project] = true
		}
	}
	h.Other = len(other)
	return h
}

// groups finds installations: by fixed container names across projects, or by service names in one.
func groups(e *catalog.Entry, cs []container) [][]container {
	need := e.Recognise.Services
	byName := map[string]container{}
	projects := map[string][]container{}
	for _, c := range cs {
		byName[c.name] = c
		projects[c.project] = append(projects[c.project], c)
	}
	has := func(ok func(string) bool) bool {
		for _, s := range need {
			if !ok(s) {
				return false
			}
		}
		return len(need) > 0
	}
	if has(func(s string) bool { _, ok := byName[s]; return ok }) {
		var g []container
		for _, c := range cs {
			if known(e, c.name) {
				g = append(g, c)
			}
		}
		return [][]container{g}
	}
	var out [][]container
	for _, p := range config.Keys(projects) {
		if has(func(s string) bool {
			return slices.ContainsFunc(projects[p], func(c container) bool { return c.service == s })
		}) {
			out = append(out, projects[p])
		}
	}
	return out
}

func known(e *catalog.Entry, name string) bool {
	return slices.Contains(e.Recognise.Services, name) ||
		slices.ContainsFunc(e.Datasources, func(d catalog.Datasource) bool { return d.Service == name })
}

func describe(ctx context.Context, r transport.Runner, e *catalog.Entry, g []container) Product {
	p := Product{Product: e.Product.ID, Version: "unknown", Confidence: "medium", Dashboards: "unknown", State: "healthy",
		Evidence: []string{"Compose services match: " + strings.Join(e.Recognise.Services, ", ")}}
	for _, c := range g {
		if !slices.Contains(p.Projects, c.project) {
			p.Projects = append(p.Projects, c.project)
		}
		if !known(e, c.name) && !known(e, c.service) {
			continue
		}
		s := Service{Name: c.name, State: c.state}
		if strings.Contains(c.status, "(unhealthy)") {
			s.State = "unhealthy"
		} else if strings.Contains(c.status, "(healthy)") {
			s.State = "healthy"
		}
		if s.State != "running" && s.State != "healthy" {
			p.State = "degraded"
		} else if s.State == "running" && p.State == "healthy" {
			p.State = "running" // without a health check, running is all that is known
		}
		for _, d := range e.Datasources {
			if d.Service == c.name || d.Service == c.service {
				s.Endpoint = d.ID
				s.Exposure, s.Published = exposure(c.ports, d.Port)
			}
		}
		p.Services = append(p.Services, s)
	}
	version(ctx, r, e, g, &p)
	return p
}

// version compares the installed dashboard files with the catalogue. Containers carry no version.
func version(ctx context.Context, r transport.Runner, e *catalog.Entry, g []container, p *Product) {
	tried := map[string]bool{}
	for _, c := range g {
		// Products made of several Compose projects keep the dashboards one level up.
		for _, dir := range []string{c.dir, path.Dir(c.dir), path.Join(c.dir, e.Product.ID)} {
			if c.dir == "" || dir == "/" || tried[dir] {
				continue
			}
			tried[dir] = true
			x, found := Installed(ctx, r, e, dir)
			if x != nil {
				p.Version, p.Confidence, p.Dashboards = x.Source.Version, "high", "stock"
				p.Evidence = append(p.Evidence, "its dashboard files are those of "+x.Source.Version)
				return
			}
			if found {
				p.Dashboards = "modified"
				p.Evidence = append(p.Evidence, "its dashboard files match no version in the catalogue: another version, or edited")
				return
			}
		}
	}
}

// Installed finds the version whose dashboards are in dir. found is true if there are
// dashboards of this product that match none.
func Installed(ctx context.Context, r transport.Runner, e *catalog.Entry, dir string) (x *catalog.Entry, found bool) {
	for _, x := range e.Versions() {
		var files []string
		for _, d := range x.Dashboards {
			files = append(files, d.Path)
		}
		cmd, err := transport.Checksums(dir, files)
		if err != nil {
			return nil, false
		}
		out, err := r.Run(ctx, cmd)
		if err != nil {
			continue // a file of this version is missing
		}
		found = true
		same := 0
		for i, l := range strings.Split(strings.TrimSpace(out), "\n") {
			if i < len(files) && strings.HasPrefix(l, x.Dashboards[i].SHA256+" ") {
				same++
			}
		}
		if same == len(files) {
			return x, true
		}
	}
	return nil, found
}

func exposure(ports string, port int) (string, bool) {
	want := fmt.Sprintf("->%d/tcp", port)
	res := "not published, only containers on its network reach it"
	for _, p := range strings.Split(ports, ", ") {
		addr, ok := strings.CutSuffix(p, want)
		if !ok {
			continue
		}
		if strings.HasPrefix(addr, "127.") || strings.HasPrefix(addr, "[::1]") {
			res = "published on loopback only (" + addr + "), other hosts can't reach it"
			continue
		}
		return "published on " + addr, true
	}
	return res, false
}
