// Package engine compares the desired state with Grafana and applies the difference.
package engine

import (
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"os"
	"slices"
	"strings"

	"github.com/matijazezelj/toolbox/internal/catalog"
	"github.com/matijazezelj/toolbox/internal/config"
	"github.com/matijazezelj/toolbox/internal/grafana"
)

const (
	Folder     = "folder"
	Datasource = "datasource"
	Dashboard  = "dashboard"
	toolbox    = "toolbox" // owner of the overview and shared folders
)

// Item is one resource that should exist.
type Item struct {
	Kind, UID, Title, Owner, Host string
	Own                           string // a dashboard's UID in the product itself
	Folder                        string
	Needs                         []string // data source UIDs that must answer first
	Body                          map[string]any
	Secrets                       map[string]string
}

type Desired struct {
	Items []Item
	Notes []string
	// Network lists the connections the result depends on.
	Network []Path

	gone map[string]string // data sources that let a health check wait too long, and why
}

// Path is one connection between services, from the consumer to the provider.
type Path struct {
	From     string `json:"from"`
	To       string `json:"to"`
	Service  string `json:"service"`
	Address  string `json:"address"`
	Auth     string `json:"authentication"`
	TLS      bool   `json:"tls"`
	UID      string `json:"uid"`
	Status   string `json:"status"`
	Evidence string `json:"evidence,omitempty"`
}

// Identity is stable across IP and DNS changes.
func Identity(env string, p config.Product) string {
	return strings.Join([]string{env, p.Host, p.Product, p.Instance}, "/")
}

// Build works offline: it needs the configuration, the catalogue and the secret files.
func Build(c *config.Config, cat catalog.Catalog) (*Desired, error) {
	env := c.Environment.Name
	d := &Desired{}
	folders := map[string]string{}
	var boards []Item
	var rows []overviewRow
	for _, k := range config.Keys(c.Products) {
		p := c.Products[k]
		e, ok := cat[p.Product]
		if !ok {
			return nil, fmt.Errorf("products.%s: %q is not in the catalogue, see: iab list", k, p.Product)
		}
		if x := e.Version(p.Version); x != nil {
			e = x
		} else {
			return nil, fmt.Errorf("products.%s: version %s is not in this catalogue, see: iab info %s", k, p.Version, p.Product)
		}
		if p.Grafana != "shared" {
			continue
		}
		owner := Identity(env, p)
		label := e.Product.Short
		if p.Instance != "default" {
			label += " " + p.Instance
		}
		all, configured := map[string]grafana.Ref{}, map[string]grafana.Ref{}
		def := ""
		for _, s := range e.Datasources {
			r := grafana.Ref{Own: s.UID, UID: grafana.UID(env, p.Product, p.Instance, s.ID), Type: s.Type}
			all[s.UID], all[s.Name] = r, r
			if s.Default {
				def = s.UID
			}
			if p.Endpoints[s.ID].Shared != "" {
				configured[s.UID] = r
			}
		}
		for id := range p.Endpoints {
			if !slices.ContainsFunc(e.Datasources, func(s catalog.Datasource) bool { return s.ID == id }) {
				return nil, fmt.Errorf("products.%s.endpoints.%s: %s has no such endpoint", k, id, p.Product)
			}
		}
		if len(configured) == 0 {
			d.Notes = append(d.Notes, owner+": no shared endpoint is set, so nothing is added to Grafana")
			continue
		}
		row := overviewRow{Label: label, Name: e.Product.Name, Version: e.Source.Version, Host: p.Host, Overview: e.Overview, Sources: map[string]grafana.Ref{}}
		for _, s := range e.Datasources {
			r, ok := configured[s.UID]
			if !ok {
				continue
			}
			ep := p.Endpoints[s.ID]
			item, dropped, err := source(c, s, r, ep, configured)
			if err != nil {
				return nil, fmt.Errorf("products.%s.endpoints.%s: %w", k, s.ID, err)
			}
			if len(dropped) > 0 {
				d.Notes = append(d.Notes, fmt.Sprintf("%s: %s links left out, their data source has no endpoint: %s", owner, s.ID, strings.Join(dropped, ", ")))
			}
			item.Title = fmt.Sprintf("%s / %s / %s", env, label, s.ID)
			item.Body["name"] = item.Title
			item.Owner, item.Host = owner, c.Infrastructure.GrafanaHost()
			d.Items = append(d.Items, item)
			row.Sources[s.ID] = r
			auth := "none"
			if len(item.Secrets) > 0 {
				auth = "password"
			}
			d.Network = append(d.Network, Path{From: c.Infrastructure.GrafanaHost() + "/grafana", To: p.Host + "/" + label,
				Service: s.Type, Address: ep.Shared, Auth: auth, UID: r.UID, Status: "UNVERIFIED",
				TLS: strings.HasPrefix(ep.Shared, "https://") || strings.HasPrefix(ep.SSLMode, "verify-") || ep.SSLMode == "require"})
		}
		m := grafana.Mapping{Sources: all, Default: def, Boards: map[string]string{}, Tag: grafana.UID(env, p.Product, p.Instance)}
		parsed := map[string]map[string]any{}
		for _, b := range e.Dashboards {
			j, err := e.Board(b.Path)
			if err != nil {
				return nil, fmt.Errorf("%s: %s: %w", p.Product, b.Path, err)
			}
			own, _ := j["uid"].(string)
			if own == "" || m.Boards[own] != "" {
				return nil, fmt.Errorf("%s: %s has no uid of its own", p.Product, b.Path)
			}
			m.Boards[own] = grafana.UID(env, p.Product, p.Instance, strings.TrimPrefix(own, p.Product+"-"))
			parsed[b.Path] = j
		}
		folder := grafana.UID(env, slug(e.Product.Category))
		added := false
		for _, b := range e.Dashboards {
			j := parsed[b.Path]
			own := j["uid"].(string)
			used, err := grafana.Transform(j, m)
			if err != nil {
				return nil, fmt.Errorf("%s: %w", p.Product, err)
			}
			title := fmt.Sprint(j["title"])
			var needs, missing []string
			for _, u := range used {
				if r, ok := configured[u]; ok {
					needs = append(needs, r.UID)
				} else {
					missing = append(missing, u)
				}
			}
			if len(missing) > 0 {
				d.Notes = append(d.Notes, fmt.Sprintf("%s: dashboard %q skipped, no endpoint for %s", owner, title, strings.Join(missing, ", ")))
				continue
			}
			if p.Instance != "default" {
				title += " · " + p.Instance
				j["title"] = title
			}
			added = true
			uid := j["uid"].(string)
			boards = append(boards, Item{Kind: Dashboard, UID: uid, Own: own, Title: title, Owner: owner, Host: c.Infrastructure.GrafanaHost(), Folder: folder, Needs: needs, Body: j})
			row.Boards = append(row.Boards, [2]string{title, uid})
		}
		if added {
			folders[folder] = e.Product.Category + " (" + env + ")"
		}
		rows = append(rows, row)
	}
	host := c.Infrastructure.GrafanaHost()
	var first []Item
	if len(rows) > 0 {
		root := grafana.UID(env, "toolbox")
		folders[root] = "In-a-Box (" + env + ")"
		body := overview(env, rows)
		boards = append(boards, Item{Kind: Dashboard, UID: body["uid"].(string), Title: body["title"].(string), Owner: env + "/" + toolbox, Host: host, Folder: root, Body: body})
	}
	for _, uid := range config.Keys(folders) {
		first = append(first, Item{Kind: Folder, UID: uid, Title: folders[uid], Owner: env + "/" + toolbox, Host: host, Body: map[string]any{"title": folders[uid]}})
	}
	d.Items = append(append(first, d.Items...), boards...)
	seen := map[string]bool{}
	for _, i := range d.Items {
		if seen[key(i.Kind, i.UID)] {
			return nil, fmt.Errorf("two resources would share the %s uid %s, change an instance name", i.Kind, i.UID)
		}
		seen[key(i.Kind, i.UID)] = true
	}
	return d, nil
}

func slug(s string) string { return strings.ReplaceAll(strings.ToLower(s), " ", "-") }

func source(c *config.Config, s catalog.Datasource, r grafana.Ref, ep config.Endpoint, all map[string]grafana.Ref) (Item, []string, error) {
	isURL := strings.Contains(ep.Shared, "://")
	postgres := s.Type == "grafana-postgresql-datasource"
	if isURL == postgres {
		if postgres {
			return Item{}, nil, fmt.Errorf("a PostgreSQL endpoint is host:port, without a scheme")
		}
		return Item{}, nil, fmt.Errorf("needs an http or https URL")
	}
	data, dropped := grafana.RewriteJSONData(s.JSONData, all)
	body := map[string]any{"uid": r.UID, "type": s.Type, "access": "proxy", "url": ep.Shared, "isDefault": false, "jsonData": data}
	secrets := map[string]string{}
	if ep.CAFile != "" {
		pem, err := os.ReadFile(c.Path(ep.CAFile))
		if err != nil {
			return Item{}, nil, fmt.Errorf("ca_file is not readable")
		}
		secrets["tlsCACert"] = string(pem)
		data["tlsAuthWithCACert"] = true
	}
	password := ""
	if ep.PasswordFile != "" {
		var err error
		if password, err = c.Secret(ep.PasswordFile); err != nil {
			return Item{}, nil, err
		}
	}
	if postgres {
		if ep.User == "" || password == "" {
			return Item{}, nil, fmt.Errorf("PostgreSQL needs user and password_file of a read-only role")
		}
		mode := ep.SSLMode
		if mode == "" {
			mode = "verify-full"
		}
		if !slices.Contains([]string{"disable", "require", "verify-ca", "verify-full"}, mode) {
			return Item{}, nil, fmt.Errorf("sslmode %q is not supported", mode)
		}
		db := ep.Database
		if db == "" {
			db = "deps"
		}
		body["user"], body["database"] = ep.User, ""
		data["database"], data["sslmode"] = db, mode
		if ep.CAFile != "" {
			data["tlsConfigurationMethod"] = "file-content"
		}
		secrets["password"] = password
	} else if ep.User != "" {
		if password == "" {
			return Item{}, nil, fmt.Errorf("user needs a password_file")
		}
		body["basicAuth"], body["basicAuthUser"] = true, ep.User
		secrets["basicAuthPassword"] = password
	}
	return Item{Kind: Datasource, UID: r.UID, Body: body, Secrets: secrets}, dropped, nil
}

// fingerprint notices a changed secret without storing it.
func fingerprint(salt string, secrets map[string]string) string {
	if len(secrets) == 0 {
		return ""
	}
	m := hmac.New(sha256.New, []byte(salt))
	for _, k := range config.Keys(secrets) {
		fmt.Fprintf(m, "%s=%d:%s;", k, len(secrets[k]), secrets[k])
	}
	return hex.EncodeToString(m.Sum(nil))
}

type overviewRow struct {
	Label, Name, Version, Host string
	Overview                   catalog.Overview
	Sources                    map[string]grafana.Ref
	Boards                     [][2]string
}

// overview shows one row per product. A value that is missing says Unknown, never 0.
func overview(env string, rows []overviewRow) map[string]any {
	var panels []any
	add := func(p map[string]any, x, y, w int) {
		p["id"] = len(panels) + 1
		p["gridPos"] = map[string]any{"x": x, "y": y, "w": w, "h": 5}
		panels = append(panels, p)
	}
	for i, r := range rows {
		y := i * 5
		text := fmt.Sprintf("**%s** · catalogue %s · host %s\n\n", r.Name, r.Version, r.Host)
		var links []string
		for _, b := range r.Boards {
			links = append(links, fmt.Sprintf("[%s](/d/%s)", b[0], b[1]))
		}
		text += strings.Join(links, " · ") // a list of more than four would be cut off
		add(map[string]any{"type": "text", "title": r.Label, "options": map[string]any{"mode": "markdown", "content": text}}, 0, y, 8)
		qs := r.Overview.Stats
		if r.Overview.LastSeen != nil {
			q := *r.Overview.LastSeen
			q.Unit = "dateTimeFromNow"
			qs = append([]catalog.Query{q}, qs...)
		}
		qs = slices.DeleteFunc(slices.Clone(qs), func(q catalog.Query) bool { _, ok := r.Sources[q.Source]; return !ok })
		qs = qs[:min(len(qs), 4)]
		// A row is always 24 wide. Grafana moves panels up into a gap, next to another product.
		row := panels[len(panels)-1].(map[string]any)["gridPos"].(map[string]any)
		if len(qs) == 0 {
			row["w"] = 24
		}
		for n, q := range qs {
			src := r.Sources[q.Source]
			ref := map[string]any{"type": src.Type, "uid": src.UID}
			t := map[string]any{"refId": "A", "datasource": ref}
			if src.Type == "grafana-postgresql-datasource" {
				t["rawSql"], t["format"], t["rawQuery"], t["editorMode"] = q.Expr, "table", true, "code"
			} else {
				t["expr"], t["instant"], t["range"] = q.Expr, true, false
			}
			unit := q.Unit
			if unit == "" {
				unit = "none"
			}
			add(map[string]any{"type": "stat", "title": r.Label + " · " + q.Title, "datasource": ref, "targets": []any{t},
				"options":     map[string]any{"reduceOptions": map[string]any{"calcs": []any{"lastNotNull"}, "fields": "", "values": false}, "colorMode": "none", "graphMode": "none"},
				"fieldConfig": map[string]any{"defaults": map[string]any{"unit": unit, "noValue": "Unknown"}, "overrides": []any{}}}, 8+n*16/len(qs), y, (n+1)*16/len(qs)-n*16/len(qs))
		}
	}
	return map[string]any{"uid": grafana.UID(env, "overview"), "id": nil, "title": "In-a-Box Overview (" + env + ")", "schemaVersion": 39,
		"tags": []any{"iab"}, "time": map[string]any{"from": "now-24h", "to": "now"}, "refresh": "1m", "editable": false, "panels": panels}
}
