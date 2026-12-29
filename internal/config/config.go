// Package config reads and validates iab.yaml, the desired state of one environment.
package config

import (
	"bytes"
	"errors"
	"fmt"
	"io"
	"net"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"

	"go.yaml.in/yaml/v3"
)

const SchemaVersion = 1

// LocalHost is the implicit host of a single-machine installation.
const LocalHost = "local"

type Config struct {
	SchemaVersion  int                `yaml:"schema_version" json:"schema_version"`
	Environment    Environment        `yaml:"environment" json:"environment"`
	Hosts          map[string]Host    `yaml:"hosts,omitempty" json:"hosts,omitempty"`
	Infrastructure Infrastructure     `yaml:"infrastructure" json:"infrastructure"`
	Products       map[string]Product `yaml:"products,omitempty" json:"products,omitempty"`

	dir string
}

type Environment struct {
	Name string `yaml:"name" json:"name"`
}

// Host is a machine the operator listed. How Toolbox manages it (Transport, SSHHost)
// is separate from how services reach each other (Endpoint.Shared).
type Host struct {
	Transport  string            `yaml:"transport" json:"transport"`
	SSHHost    string            `yaml:"ssh_host,omitempty" json:"ssh_host,omitempty"`
	SSHPort    int               `yaml:"ssh_port,omitempty" json:"ssh_port,omitempty"`
	KnownHosts string            `yaml:"known_hosts,omitempty" json:"known_hosts,omitempty"`
	Address    string            `yaml:"address,omitempty" json:"address,omitempty"`
	Groups     []string          `yaml:"groups,omitempty" json:"groups,omitempty"`
	Labels     map[string]string `yaml:"labels,omitempty" json:"labels,omitempty"`
}

type Infrastructure struct {
	Grafana *Grafana `yaml:"grafana,omitempty" json:"grafana,omitempty"`
}

type Grafana struct {
	Host      string `yaml:"host,omitempty" json:"host,omitempty"`
	Mode      string `yaml:"mode" json:"mode"`
	URL       string `yaml:"url" json:"url"`
	TokenFile string `yaml:"token_file" json:"token_file"`
	CAFile    string `yaml:"ca_file,omitempty" json:"ca_file,omitempty"`
	// AllowHTTP accepts sending the token unencrypted to something other than loopback.
	AllowHTTP bool `yaml:"allow_insecure_http,omitempty" json:"allow_insecure_http,omitempty"`
}

type Product struct {
	Product   string              `yaml:"product,omitempty" json:"product,omitempty"`
	Instance  string              `yaml:"instance,omitempty" json:"instance,omitempty"`
	Host      string              `yaml:"host,omitempty" json:"host,omitempty"`
	Ownership string              `yaml:"ownership,omitempty" json:"ownership,omitempty"`
	Version   string              `yaml:"version,omitempty" json:"version,omitempty"`
	Grafana   string              `yaml:"grafana,omitempty" json:"grafana,omitempty"`
	Endpoints map[string]Endpoint `yaml:"endpoints,omitempty" json:"endpoints,omitempty"`
}

// Endpoint is one backend of a product. Shared is the address other consumers, such as a
// Grafana on another host, use. Local is informational: it only resolves next to the product.
type Endpoint struct {
	Local        string `yaml:"local,omitempty" json:"local,omitempty"`
	Shared       string `yaml:"shared,omitempty" json:"shared,omitempty"`
	User         string `yaml:"user,omitempty" json:"user,omitempty"`
	Database     string `yaml:"database,omitempty" json:"database,omitempty"`
	SSLMode      string `yaml:"sslmode,omitempty" json:"sslmode,omitempty"`
	PasswordFile string `yaml:"password_file,omitempty" json:"password_file,omitempty"`
	CAFile       string `yaml:"ca_file,omitempty" json:"ca_file,omitempty"`
}

var (
	nameRE = regexp.MustCompile(`^[a-z][a-z0-9-]{0,23}$`)
	hostRE = regexp.MustCompile(`^[a-z0-9][a-z0-9.-]{0,62}$`)
	// No leading dash: OpenSSH would read it as an option.
	sshRE = regexp.MustCompile(`^[A-Za-z0-9_][A-Za-z0-9_.@:-]{0,254}$`)
)

// Load reads a file. Unknown and duplicate keys are errors.
func Load(path string) (*Config, error) {
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	abs, err := filepath.Abs(path)
	if err != nil {
		return nil, err
	}
	c, err := Parse(raw)
	if c != nil {
		c.dir = filepath.Dir(abs)
	}
	return c, err
}

func Parse(raw []byte) (*Config, error) {
	if len(raw) > 1<<20 {
		return nil, errors.New("configuration is larger than 1 MiB")
	}
	// Check the version first, so a newer file isn't reported as a list of unknown keys.
	var head struct {
		SchemaVersion *int `yaml:"schema_version"`
	}
	if err := yaml.Unmarshal(raw, &head); err != nil {
		return nil, err
	}
	if head.SchemaVersion == nil {
		return nil, errors.New("schema_version is missing")
	}
	if *head.SchemaVersion != SchemaVersion {
		return nil, fmt.Errorf("schema_version %d is not supported, this iab reads version %d", *head.SchemaVersion, SchemaVersion)
	}
	d := yaml.NewDecoder(bytes.NewReader(raw))
	d.KnownFields(true)
	c := &Config{}
	if err := d.Decode(c); err != nil {
		return nil, err
	}
	if err := d.Decode(new(any)); !errors.Is(err, io.EOF) {
		return nil, errors.New("only one YAML document is allowed")
	}
	c.defaults()
	return c, c.Validate()
}

func (c *Config) defaults() {
	if len(c.Hosts) == 0 {
		c.Hosts = map[string]Host{LocalHost: {Transport: "local"}}
	}
	only := ""
	if len(c.Hosts) == 1 {
		for n := range c.Hosts {
			only = n
		}
	}
	if g := c.Infrastructure.Grafana; g != nil && g.Host == "" {
		g.Host = only
	}
	for k, p := range c.Products {
		if p.Product == "" {
			p.Product = k
		}
		if p.Instance == "" {
			p.Instance = "default"
		}
		if p.Host == "" {
			p.Host = only
		}
		if p.Ownership == "" {
			p.Ownership = "imported"
		}
		if p.Grafana == "" {
			p.Grafana = "shared"
		}
		c.Products[k] = p
	}
}

// Validate returns every problem at once.
func (c *Config) Validate() error {
	var errs []error
	bad := func(f string, a ...any) { errs = append(errs, fmt.Errorf(f, a...)) }
	if !nameRE.MatchString(c.Environment.Name) {
		bad("environment.name %q must be lowercase letters, digits and dashes, at most 24", c.Environment.Name)
	}
	for _, n := range Keys(c.Hosts) {
		h := c.Hosts[n]
		if !hostRE.MatchString(n) {
			bad("host %q: invalid name", n)
		}
		switch h.Transport {
		case "ssh":
			if !sshRE.MatchString(h.SSHHost) {
				bad("host %s: ssh_host %q is missing or invalid", n, h.SSHHost)
			}
		case "local", "external":
			if h.SSHHost != "" || h.SSHPort != 0 || h.KnownHosts != "" {
				bad("host %s: ssh settings need transport: ssh", n)
			}
		default:
			bad("host %s: transport must be local, ssh or external, not %q", n, h.Transport)
		}
		if h.SSHPort < 0 || h.SSHPort > 65535 {
			bad("host %s: ssh_port %d is out of range", n, h.SSHPort)
		}
	}
	known := func(what, h string) {
		if h == "" {
			bad("%s: host is required when several hosts are listed", what)
		} else if _, ok := c.Hosts[h]; !ok {
			bad("%s: host %q is not in hosts", what, h)
		}
	}
	if g := c.Infrastructure.Grafana; g != nil {
		known("infrastructure.grafana", g.Host)
		if g.Mode != "external" {
			bad("infrastructure.grafana.mode %q is not supported yet, use external", g.Mode)
		}
		if u, err := webURL(g.URL); err != nil {
			bad("infrastructure.grafana.url: %v", err)
		} else if u.Scheme == "http" && !loopback(u.Hostname()) && !g.AllowHTTP {
			bad("infrastructure.grafana.url: plain http would send the token unencrypted; use https, or set allow_insecure_http: true on a trusted network")
		}
		if g.TokenFile == "" {
			bad("infrastructure.grafana.token_file is required")
		}
	}
	seen := map[string]string{}
	for _, k := range Keys(c.Products) {
		p := c.Products[k]
		at := "products." + k
		if !nameRE.MatchString(p.Product) || !nameRE.MatchString(p.Instance) {
			bad("%s: product and instance must be lowercase letters, digits and dashes", at)
		}
		known(at, p.Host)
		if p.Ownership != "imported" && p.Ownership != "external" {
			bad("%s: ownership %q is not supported yet, use imported or external", at, p.Ownership)
		}
		if p.Grafana != "shared" && p.Grafana != "standalone" {
			bad("%s: grafana must be shared or standalone, not %q", at, p.Grafana)
		}
		// Grafana UIDs don't contain the host, so an instance name is unique per environment.
		id := p.Product + "/" + p.Instance
		if other, dup := seen[id]; dup {
			bad("%s: same product and instance as products.%s, set a different instance", at, other)
		}
		seen[id] = k
		for _, e := range Keys(p.Endpoints) {
			if s := p.Endpoints[e].Shared; s != "" {
				if err := CheckShared(s); err != nil {
					bad("%s.endpoints.%s.shared: %v", at, e, err)
				}
			}
		}
	}
	return errors.Join(errs...)
}

func webURL(s string) (*url.URL, error) {
	u, err := url.Parse(s)
	if err != nil {
		return nil, errors.New("not a valid URL")
	}
	if (u.Scheme != "http" && u.Scheme != "https") || u.Hostname() == "" {
		return nil, errors.New("must be an http or https URL")
	}
	if u.User != nil || u.RawQuery != "" || u.Fragment != "" {
		return nil, errors.New("must not contain credentials, a query or a fragment")
	}
	return u, nil
}

// CheckShared accepts an address that another machine or container can use.
func CheckShared(s string) error {
	host := ""
	if strings.Contains(s, "://") {
		u, err := webURL(s)
		if err != nil {
			return err
		}
		host = u.Hostname()
	} else {
		h, _, err := net.SplitHostPort(s)
		if err != nil {
			return errors.New("must be an http(s) URL or host:port")
		}
		host = h
	}
	if loopback(host) {
		return fmt.Errorf("%s means the consumer itself, not this product; give an address Grafana can reach", host)
	}
	return nil
}

func loopback(h string) bool {
	ip := net.ParseIP(h)
	return h == "localhost" || (ip != nil && (ip.IsLoopback() || ip.IsUnspecified()))
}

// Path resolves a path from the file relative to the file.
func (c *Config) Path(p string) string {
	if p == "" || filepath.IsAbs(p) {
		return p
	}
	return filepath.Join(c.dir, p)
}

func (c *Config) Dir() string { return c.dir }

// Secret reads a referenced secret. Like ssh, it refuses files that others can read.
func (c *Config) Secret(p string) (string, error) {
	full := c.Path(p)
	st, err := os.Stat(full)
	if err != nil {
		return "", fmt.Errorf("secret file %s: not readable", p)
	}
	if st.Mode().Perm()&0o077 != 0 {
		return "", fmt.Errorf("secret file %s is readable by others, run: chmod 600 %s", p, p)
	}
	if st.Size() > 64<<10 {
		return "", fmt.Errorf("secret file %s is too large", p)
	}
	b, err := os.ReadFile(full)
	if err != nil {
		return "", fmt.Errorf("secret file %s: not readable", p)
	}
	v := strings.TrimSpace(string(b))
	if v == "" {
		return "", fmt.Errorf("secret file %s is empty", p)
	}
	return v, nil
}

// Marshal writes the file the wizard and the CLI share. Map keys are sorted, so output is stable.
func (c *Config) Marshal() ([]byte, error) {
	var b bytes.Buffer
	e := yaml.NewEncoder(&b)
	e.SetIndent(2)
	if err := e.Encode(c); err != nil {
		return nil, err
	}
	return b.Bytes(), e.Close()
}

func Keys[V any](m map[string]V) []string {
	k := make([]string, 0, len(m))
	for n := range m {
		k = append(k, n)
	}
	sort.Strings(k)
	return k
}

// GrafanaHost names the host whose network the shared Grafana uses.
func (i Infrastructure) GrafanaHost() string {
	if i.Grafana == nil {
		return ""
	}
	return i.Grafana.Host
}
