// Package catalog loads the product manifests and dashboards built into iab.
package catalog

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"path"
	"regexp"
	"slices"
	"sort"
	"strings"

	"go.yaml.in/yaml/v3"
)

const ManifestName = "in-a-box.yaml"

// Manifest describes a product. It is data only: nothing in it is ever executed.
type Manifest struct {
	SchemaVersion int          `yaml:"schema_version" json:"schema_version"`
	Product       Product      `yaml:"product" json:"product"`
	Source        Source       `yaml:"source" json:"source"`
	Recognise     Recognise    `yaml:"recognise" json:"recognise"`
	Datasources   []Datasource `yaml:"datasources" json:"datasources"`
	Dashboards    []Dashboard  `yaml:"dashboards" json:"dashboards"`
	Overview      Overview     `yaml:"overview,omitempty" json:"overview"`
	Notes         []string     `yaml:"notes,omitempty" json:"notes,omitempty"`
}

type Product struct {
	ID           string   `yaml:"id" json:"id"`
	Name         string   `yaml:"name" json:"name"`
	Short        string   `yaml:"short" json:"short"`
	Category     string   `yaml:"category" json:"category"`
	Description  string   `yaml:"description" json:"description"`
	Capabilities []string `yaml:"capabilities" json:"capabilities"`
}

type Source struct {
	Repository string `yaml:"repository" json:"repository"`
	Version    string `yaml:"version" json:"version"`
	Revision   string `yaml:"revision" json:"revision"`
}

// Recognise lists Compose service names that identify the product. All must be present.
type Recognise struct {
	Services []string `yaml:"services" json:"services"`
}

type Datasource struct {
	ID       string         `yaml:"id" json:"id"`
	UID      string         `yaml:"uid" json:"uid"`
	Name     string         `yaml:"name" json:"name"`
	Type     string         `yaml:"type" json:"type"`
	Default  bool           `yaml:"default,omitempty" json:"default,omitempty"`
	Service  string         `yaml:"service,omitempty" json:"service,omitempty"`
	Port     int            `yaml:"port,omitempty" json:"port,omitempty"`
	JSONData map[string]any `yaml:"json_data,omitempty" json:"json_data,omitempty"`
}

type Dashboard struct {
	Path   string `yaml:"path" json:"path"`
	SHA256 string `yaml:"sha256" json:"sha256"`
}

// Overview says what the shared overview shows for this product.
type Overview struct {
	LastSeen *Query  `yaml:"last_seen,omitempty" json:"last_seen,omitempty"`
	Stats    []Query `yaml:"stats,omitempty" json:"stats,omitempty"`
}

type Query struct {
	Title  string `yaml:"title" json:"title"`
	Source string `yaml:"source" json:"source"`
	Expr   string `yaml:"expr" json:"expr"`
	Unit   string `yaml:"unit,omitempty" json:"unit,omitempty"`
}

// Types are the data source types iab knows how to configure.
var Types = []string{"prometheus", "loki", "tempo", "grafana-pyroscope-datasource", "grafana-postgresql-datasource"}

var (
	idRE  = regexp.MustCompile(`^[a-z][a-z0-9-]{0,23}$`)
	revRE = regexp.MustCompile(`^[0-9a-f]{40}$`)
	svcRE = regexp.MustCompile(`^[a-z0-9][a-z0-9_.-]{0,62}$`)
)

type Entry struct {
	Manifest
	Older []*Entry // versions that are still in use, from directories named ID@NAME
	files map[string][]byte
}

// Versions lists the newest version first.
func (e *Entry) Versions() []*Entry { return append([]*Entry{e}, e.Older...) }

// Version finds an exact version. An empty one means the newest.
func (e *Entry) Version(v string) *Entry {
	for _, x := range e.Versions() {
		if v == "" || strings.TrimPrefix(v, "v") == x.Source.Version {
			return x
		}
	}
	return nil
}

type Catalog map[string]*Entry

func ParseManifest(raw []byte) (*Manifest, error) {
	d := yaml.NewDecoder(bytes.NewReader(raw))
	d.KnownFields(true)
	m := &Manifest{}
	if err := d.Decode(m); err != nil {
		return nil, err
	}
	var errs []error
	bad := func(f string, a ...any) { errs = append(errs, fmt.Errorf(f, a...)) }
	if m.SchemaVersion != 1 {
		return nil, fmt.Errorf("manifest schema_version %d is not supported", m.SchemaVersion)
	}
	if !idRE.MatchString(m.Product.ID) {
		bad("invalid product id %q", m.Product.ID)
	}
	if m.Product.Short == "" || m.Product.Category == "" {
		bad("product needs a short name and a category")
	}
	if !revRE.MatchString(m.Source.Revision) || m.Source.Version == "" {
		bad("source needs a version and a full commit id")
	}
	for _, s := range m.Recognise.Services {
		if !svcRE.MatchString(s) {
			bad("invalid service name %q", s)
		}
	}
	ids, uids := map[string]bool{}, map[string]bool{}
	defaults := 0
	for _, s := range m.Datasources {
		if !idRE.MatchString(s.ID) || s.UID == "" || ids[s.ID] || uids[s.UID] {
			bad("data source %q: invalid or duplicate id or uid", s.ID)
		}
		if !slices.Contains(Types, s.Type) {
			bad("data source %s: type %q is not supported", s.ID, s.Type)
		}
		ids[s.ID], uids[s.UID] = true, true
		if s.Default {
			defaults++
		}
	}
	if defaults > 1 {
		bad("more than one default data source")
	}
	paths := map[string]bool{}
	for _, b := range m.Dashboards {
		if !fs.ValidPath(b.Path) || path.Ext(b.Path) != ".json" || paths[b.Path] {
			bad("dashboard path %q is not allowed", b.Path)
		}
		paths[b.Path] = true
	}
	qs := slices.Clone(m.Overview.Stats)
	if m.Overview.LastSeen != nil {
		qs = append(qs, *m.Overview.LastSeen)
	}
	for _, q := range qs {
		if !ids[q.Source] || q.Expr == "" {
			bad("overview query %q: unknown source or empty expression", q.Title)
		}
	}
	return m, errors.Join(errs...)
}

// Load reads every product and checks each dashboard against its recorded checksum.
func Load(root fs.FS) (Catalog, error) {
	dirs, err := fs.ReadDir(root, ".")
	if err != nil {
		return nil, err
	}
	c := Catalog{}
	for _, d := range dirs {
		if !d.IsDir() {
			continue
		}
		raw, err := fs.ReadFile(root, path.Join(d.Name(), ManifestName))
		if err != nil {
			return nil, err
		}
		m, err := ParseManifest(raw)
		if err != nil {
			return nil, fmt.Errorf("catalogue %s: %w", d.Name(), err)
		}
		id, _, older := strings.Cut(d.Name(), "@")
		if m.Product.ID != id {
			return nil, fmt.Errorf("catalogue %s: manifest is for %q", d.Name(), m.Product.ID)
		}
		e := &Entry{Manifest: *m, files: map[string][]byte{}}
		for _, b := range m.Dashboards {
			raw, err := fs.ReadFile(root, path.Join(d.Name(), b.Path))
			if err != nil {
				return nil, err
			}
			if sum := Sum(raw); sum != b.SHA256 {
				return nil, fmt.Errorf("catalogue %s: %s does not match its checksum", d.Name(), b.Path)
			}
			e.files[b.Path] = raw
		}
		if !older {
			c[id] = e
			continue
		}
		// ReadDir sorts by name, so the newest version is loaded already.
		if c[id] == nil || c[id].Version(m.Source.Version) != nil {
			return nil, fmt.Errorf("catalogue %s: no newer version, or the same one twice", d.Name())
		}
		c[id].Older = append(c[id].Older, e)
	}
	return c, nil
}

func Sum(b []byte) string { s := sha256.Sum256(b); return hex.EncodeToString(s[:]) }

// Board returns a fresh copy of a dashboard, keeping numbers exactly as written.
func (e *Entry) Board(p string) (map[string]any, error) {
	d := json.NewDecoder(bytes.NewReader(e.files[p]))
	d.UseNumber()
	var m map[string]any
	return m, d.Decode(&m)
}

func (c Catalog) IDs() []string {
	var ids []string
	for id := range c {
		ids = append(ids, id)
	}
	sort.Strings(ids)
	return ids
}
