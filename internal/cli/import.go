package cli

import (
	"context"
	"fmt"
	"io"
	"os"
	"path"
	"path/filepath"
	"strings"

	"github.com/spf13/cobra"

	"github.com/matijazezelj/toolbox/internal/config"
	"github.com/matijazezelj/toolbox/internal/discover"
	"github.com/matijazezelj/toolbox/internal/engine"
	"github.com/matijazezelj/toolbox/internal/transport"
)

// xibProducts are the submodules of XIB. Their backends have fixed names on networks
// that xib-grafana is part of, so they need no published port.
var xibProducts = []string{"vib", "tib", "cib", "iib", "pib"}

func (a *app) importCmd() *cobra.Command {
	c := &cobra.Command{Use: "import", Short: "Create a configuration from an existing installation"}
	var o xibOptions
	x := &cobra.Command{Use: "xib", Short: "Create a configuration from an existing XIB",
		Long:    "Reads which version of each product XIB runs, and writes iab.yaml with XIB's own Grafana as\nthe shared one. It reads dashboard checksums and two settings (address and port). It reads no\npassword, and changes nothing in XIB.",
		Example: "  iab import xib --dir ~/xib\n  iab import xib --dir /opt/xib --ssh myserver --grafana-url https://xib.example.internal",
		Args:    cobra.NoArgs, RunE: func(cmd *cobra.Command, _ []string) error {
			if _, err := os.Stat(a.file); err == nil {
				return fail(Invalid, "%s exists already, choose another name with --config", a.file)
			}
			o.env = a.env
			c, notes, err := a.importXIB(cmd.Context(), o)
			if err != nil {
				return err
			}
			b, err := c.Marshal()
			if err != nil {
				return err
			}
			if err := engine.WriteFile(a.file, b); err != nil {
				return err
			}
			return a.print(map[string]any{"file": a.file, "configuration": c, "notes": notes}, func(w io.Writer) {
				fmt.Fprintf(w, "Wrote %s. XIB was not changed.\n\n", a.file)
				for _, k := range config.Keys(c.Products) {
					p := c.Products[k]
					v := a.cat[k].Version(p.Version).Source.Version
					if p.Grafana == "standalone" {
						v = "unknown version, not shared"
					}
					fmt.Fprintf(w, "  %s\t%s\n", k, v)
				}
				fmt.Fprintln(w)
				for _, n := range notes {
					fmt.Fprintln(w, "Note:", n)
				}
				g := c.Infrastructure.Grafana
				fmt.Fprintf(w, "\nNext:\n  1. In %s, create a service account with the Admin role and a token.\n  2. Save the token in %s and run: chmod 600 %s\n  3. iab discover, iab plan, iab apply, iab verify\n", g.URL, g.TokenFile, g.TokenFile)
			})
		}}
	x.Flags().StringVar(&o.dir, "dir", ".", "XIB's directory, on the other machine if --ssh is given")
	x.Flags().StringVar(&o.ssh, "ssh", "", "SSH host XIB runs on, if it isn't this machine")
	x.Flags().StringVar(&o.name, "name", "xib", "name for that machine in the configuration")
	x.Flags().StringVar(&o.url, "grafana-url", "", "address of XIB's Grafana from this machine (needed with --ssh)")
	x.Flags().BoolVar(&o.http, "allow-insecure-http", false, "accept sending the token over plain HTTP to that address")
	c.AddCommand(x)
	return c
}

type xibOptions struct {
	dir, ssh, name, url, env string
	http                     bool
}

func (a *app) importXIB(ctx context.Context, o xibOptions) (*config.Config, []string, error) {
	h := config.Host{Transport: "local"}
	if o.ssh == "" {
		dir, err := filepath.Abs(o.dir)
		if err != nil {
			return nil, nil, err
		}
		o.dir = dir
	} else {
		h = config.Host{Transport: "ssh", SSHHost: o.ssh}
		if !strings.HasPrefix(o.dir, "/") {
			return nil, nil, fail(Invalid, "--dir must be a full path on %s", o.ssh)
		}
		if o.url == "" {
			return nil, nil, fail(Invalid, "--grafana-url is needed with --ssh: SSH says nothing about how you reach Grafana")
		}
	}
	if o.env == "" {
		o.env = "security-posture"
	}
	c := &config.Config{SchemaVersion: config.SchemaVersion, Environment: config.Environment{Name: o.env}, Products: map[string]config.Product{},
		Infrastructure: config.Infrastructure{Grafana: &config.Grafana{Mode: "external", URL: o.url, TokenFile: "secrets/grafana-token", AllowHTTP: o.http}}}
	if o.ssh != "" {
		c.Hosts = map[string]config.Host{o.name: h}
	}
	// Check the host before contacting it: its name ends up on a command line.
	probe := &config.Config{SchemaVersion: config.SchemaVersion, Environment: c.Environment, Hosts: c.Hosts}
	if _, err := roundtrip(probe); err != nil {
		return nil, nil, exit{Invalid, err}
	}
	r := transport.New(c, h)
	if _, err := r.Run(ctx, transport.System()); err != nil {
		return nil, nil, fail(Failure, "%s: %w", o.name, err)
	}
	// The backends' names only exist on XIB's networks, so a folder that merely holds the products won't do.
	mark, err := transport.Checksums(o.dir, []string{"grafana/dashboards/xib-overview.json"})
	if err != nil {
		return nil, nil, fail(Invalid, "--dir %s: %w", o.dir, err)
	}
	if _, err := r.Run(ctx, mark); err != nil {
		return nil, nil, fail(Failure, "no XIB in %s", o.dir)
	}
	var notes []string
	seen := 0
	for _, id := range xibProducts {
		e := a.cat[id]
		p := config.Product{Endpoints: map[string]config.Endpoint{}}
		for _, s := range e.Datasources {
			p.Endpoints[s.ID] = config.Endpoint{Shared: fmt.Sprintf("http://%s:%d", s.Service, s.Port)}
		}
		v, found := discover.Installed(ctx, r, e, path.Join(o.dir, id))
		switch {
		case v != nil:
			if v != e {
				p.Version = v.Source.Version
				notes = append(notes, fmt.Sprintf("%s runs %s and gets that version's dashboards. After you update it to %s, remove its version line", id, v.Source.Version, e.Source.Version))
			}
		case found:
			p.Grafana = "standalone"
			notes = append(notes, id+": its dashboards match no version in the catalogue, so it is registered but not added to the shared Grafana. Set version and grafana: shared if you know which one fits")
		default:
			continue
		}
		seen++
		c.Products[id] = p
	}
	if seen == 0 {
		return nil, nil, fail(Failure, "no XIB in %s: none of %s has dashboards there. After a clone, run: make pull-submodules", o.dir, strings.Join(xibProducts, ", "))
	}
	if seen < len(xibProducts) {
		notes = append(notes, fmt.Sprintf("only %d of XIB's %d products were found", seen, len(xibProducts)))
	}
	if o.url == "" {
		set := map[string]string{"BIND_ADDR": "127.0.0.1", "XIB_GRAFANA_PORT": "3000"}
		if cmd, err := transport.Settings(o.dir); err == nil {
			out, err := r.Run(ctx, cmd)
			if err != nil {
				notes = append(notes, "XIB has no .env with an address or port, so its defaults are used")
			}
			for _, l := range strings.Split(out, "\n") {
				if k, v, ok := strings.Cut(strings.TrimSpace(l), "="); ok && strings.Trim(v, `"'`) != "" {
					set[k] = strings.Trim(v, `"'`)
				}
			}
		}
		if set["BIND_ADDR"] == "0.0.0.0" {
			set["BIND_ADDR"] = "127.0.0.1"
		}
		c.Infrastructure.Grafana.URL = "http://" + set["BIND_ADDR"] + ":" + set["XIB_GRAFANA_PORT"]
	}
	if _, err := roundtrip(c); err != nil {
		if strings.Contains(err.Error(), "allow_insecure_http") {
			return nil, nil, fail(Invalid, "%s would send the Grafana token unencrypted. Give an https address with --grafana-url, or accept it on a trusted network with --allow-insecure-http", c.Infrastructure.Grafana.URL)
		}
		return nil, nil, exit{Invalid, err}
	}
	return c, notes, nil
}
