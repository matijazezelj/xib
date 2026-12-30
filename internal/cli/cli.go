// Package cli is the command line of iab.
package cli

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/signal"
	"regexp"
	"runtime/debug"
	"slices"
	"strings"
	"syscall"
	"text/tabwriter"
	"time"

	"github.com/spf13/cobra"
	"golang.org/x/term"

	"github.com/matijazezelj/toolbox/catalogue"
	"github.com/matijazezelj/toolbox/internal/catalog"
	"github.com/matijazezelj/toolbox/internal/config"
	"github.com/matijazezelj/toolbox/internal/discover"
	"github.com/matijazezelj/toolbox/internal/engine"
	"github.com/matijazezelj/toolbox/internal/grafana"
)

// Version can be set with -ldflags "-X". Otherwise version() asks Go.
var Version = "dev"

// Go names a commit without a release tag after a version that may never exist:
// v0.1.2-0.20260102030405-0123456789ab, or v0.0.0-... in a shallow clone.
var unreleased = regexp.MustCompile(`^v.*[-.]\d{14}-([0-9a-f]{12})(\+.*)?$`)

func version() string {
	b, ok := debug.ReadBuildInfo()
	if Version != "dev" || !ok {
		return Version
	}
	return fromBuild(b.Main.Version)
}

func fromBuild(v string) string {
	if v == "" || v == "(devel)" {
		return "dev"
	}
	return strings.TrimPrefix(unreleased.ReplaceAllString(v, "dev-$1$2"), "v")
}

// Exit codes are part of the interface, see docs/configuration.md.
const (
	OK        = 0
	Failure   = 1 // something didn't work, nothing was changed
	Invalid   = 2 // configuration or usage
	Conflicts = 3 // the plan needs a decision
	Partial   = 4 // some changes were not made, or a check failed
	Approval  = 5 // confirmation is missing
	Stale     = 6 // Grafana or the configuration changed since the plan was made
	Unproven  = 7 // nothing failed, but something could not be checked
)

type exit struct {
	code int
	err  error
}

func (e exit) Error() string { return e.err.Error() }
func (e exit) Unwrap() error { return e.err }

func fail(code int, f string, a ...any) error { return exit{code, fmt.Errorf(f, a...)} }

type app struct {
	file, env      string
	json, batch    bool
	out, err       io.Writer
	in             io.Reader
	cat            catalog.Catalog
	interactiveTTY bool
}

func Main() int {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	a := &app{out: os.Stdout, err: os.Stderr, in: os.Stdin, interactiveTTY: term.IsTerminal(int(os.Stdin.Fd())) && term.IsTerminal(int(os.Stdout.Fd()))}
	return a.run(ctx, os.Args[1:])
}

func (a *app) run(ctx context.Context, args []string) int {
	var err error
	if a.cat, err = catalog.Load(catalogue.FS); err != nil {
		fmt.Fprintln(a.err, "Error:", err)
		return Failure
	}
	root := a.root()
	root.SetArgs(args)
	root.SetOut(a.out)
	root.SetErr(a.err)
	if err = root.ExecuteContext(ctx); err == nil {
		return OK
	}
	fmt.Fprintln(a.err, "Error:", err)
	var e exit
	if errors.As(err, &e) {
		return e.code
	}
	return Failure
}

func (a *app) root() *cobra.Command {
	r := &cobra.Command{Use: "iab", Short: "In-a-Box Toolbox: one Grafana for your In-a-Box products", Version: version(),
		Long:         "Finds In-a-Box products on the hosts you list and adds their dashboards to one Grafana.\nNothing is changed without a plan and your confirmation.",
		SilenceUsage: true, SilenceErrors: true}
	r.SetFlagErrorFunc(func(_ *cobra.Command, err error) error { return exit{Invalid, err} })
	f := r.PersistentFlags()
	f.StringVarP(&a.file, "config", "c", "iab.yaml", "configuration file")
	f.StringVar(&a.env, "environment", "", "refuse to run if the file is for another environment")
	f.BoolVar(&a.json, "json", false, "print JSON on standard output")
	f.BoolVar(&a.batch, "non-interactive", false, "never ask, fail instead")
	f.Bool("no-color", false, "accepted for scripts; output has no colour outside the wizard")
	r.AddCommand(a.initCmd(), a.validateCmd(), a.listCmd(), a.infoCmd(), a.discoverCmd(), a.planCmd(), a.applyCmd(), a.statusCmd(), a.verifyCmd(), a.versionCmd(), a.importCmd())
	return r
}

func (a *app) load() (*config.Config, error) {
	c, err := config.Load(a.file)
	if errors.Is(err, os.ErrNotExist) {
		return nil, fail(Invalid, "%s does not exist, create it with: iab init", a.file)
	}
	if err != nil {
		return nil, fail(Invalid, "%s: %w", a.file, err)
	}
	if a.env != "" && a.env != c.Environment.Name {
		return nil, fail(Invalid, "%s is for environment %s, not %s", a.file, c.Environment.Name, a.env)
	}
	return c, nil
}

// connect prepares everything a Grafana command needs.
func (a *app) connect() (*config.Config, *engine.Desired, *grafana.Client, error) {
	c, err := a.load()
	if err != nil {
		return nil, nil, nil, err
	}
	g := c.Infrastructure.Grafana
	if g == nil {
		return nil, nil, nil, fail(Invalid, "%s has no infrastructure.grafana", a.file)
	}
	d, err := engine.Build(c, a.cat)
	if err != nil {
		return nil, nil, nil, exit{Invalid, err}
	}
	token, err := c.Secret(g.TokenFile)
	if err != nil {
		return nil, nil, nil, exit{Invalid, err}
	}
	cl, err := grafana.NewClient(g.URL, token, c.Path(g.CAFile))
	if err != nil {
		return nil, nil, nil, exit{Invalid, err}
	}
	return c, d, cl, nil
}

func (a *app) print(v any, human func(io.Writer)) error {
	if a.json {
		e := json.NewEncoder(a.out)
		e.SetIndent("", "  ")
		return e.Encode(v)
	}
	w := tabwriter.NewWriter(a.out, 0, 4, 2, ' ', 0)
	human(w)
	return w.Flush()
}

func (a *app) validateCmd() *cobra.Command {
	return &cobra.Command{Use: "validate", Short: "Check the configuration, without contacting anything", Args: cobra.NoArgs, RunE: func(*cobra.Command, []string) error {
		c, err := a.load()
		if err != nil {
			return err
		}
		d, err := engine.Build(c, a.cat)
		if err != nil {
			return exit{Invalid, err}
		}
		return a.print(map[string]any{"valid": true, "environment": c.Environment.Name, "resources": len(d.Items), "notes": d.Notes}, func(w io.Writer) {
			fmt.Fprintf(w, "%s is valid: environment %s, %d hosts, %d products, %d Grafana resources\n", a.file, c.Environment.Name, len(c.Hosts), len(c.Products), len(d.Items))
			notes(w, d.Notes)
		})
	}}
}

// explain adds what discovery already knows about endpoints that Grafana can't reach from another host.
func (a *app) explain(c *config.Config, st *engine.State, d *engine.Desired) {
	for _, k := range config.Keys(c.Products) {
		p := c.Products[k]
		o, ok := st.Observations[p.Host]
		var h discover.Host
		if !ok || p.Grafana != "shared" || json.Unmarshal(o.Data, &h) != nil {
			continue
		}
		want := a.cat[p.Product].Version(p.Version).Source.Version
		for _, x := range h.Products {
			if x.Product == p.Product && x.Dashboards == "stock" && x.Version != want {
				d.Notes = append(d.Notes, fmt.Sprintf("%s on %s is version %s, but the dashboards are for %s. Set version: %s", k, p.Host, x.Version, want, x.Version))
			}
		}
		if p.Host == c.Infrastructure.GrafanaHost() {
			continue
		}
		for _, e := range config.Keys(p.Endpoints) {
			if why := h.Unreachable(p.Product, e); why != "" {
				d.Notes = append(d.Notes, fmt.Sprintf("%s %s on %s was %s, seen %s. Unless something else forwards %s to it, open that path yourself and discover again",
					k, e, p.Host, why, o.Time.Local().Format(time.DateTime), p.Endpoints[e].Shared))
			}
		}
	}
}

func notes(w io.Writer, n []string) {
	for _, x := range n {
		fmt.Fprintln(w, "Note:", x)
	}
}

func (a *app) listCmd() *cobra.Command {
	return &cobra.Command{Use: "list", Short: "List the products in the catalogue", Args: cobra.NoArgs, RunE: func(*cobra.Command, []string) error {
		var l []catalog.Manifest
		for _, id := range a.cat.IDs() {
			l = append(l, a.cat[id].Manifest)
		}
		return a.print(l, func(w io.Writer) {
			fmt.Fprintln(w, "PRODUCT\tVERSION\tCATEGORY\tDESCRIPTION")
			for _, m := range l {
				fmt.Fprintf(w, "%s\t%s\t%s\t%s\n", m.Product.ID, m.Source.Version, m.Product.Category, m.Product.Description)
			}
		})
	}}
}

func (a *app) infoCmd() *cobra.Command {
	return &cobra.Command{Use: "info PRODUCT", Short: "Show what the catalogue knows about a product", Args: cobra.ExactArgs(1), RunE: func(_ *cobra.Command, args []string) error {
		e, ok := a.cat[args[0]]
		if !ok {
			return fail(Invalid, "%q is not in the catalogue, see: iab list", args[0])
		}
		return a.print(e.Manifest, func(w io.Writer) {
			fmt.Fprintf(w, "%s (%s)\n%s\n\nVersion:\t%s\nCommit:\t%s\nSource:\t%s\nCapabilities:\t%s\n\nEndpoints Grafana needs:\n", e.Product.Name, e.Product.ID, e.Product.Description,
				e.Source.Version, e.Source.Revision, e.Source.Repository, strings.Join(e.Product.Capabilities, ", "))
			for _, s := range e.Datasources {
				fmt.Fprintf(w, "  %s\t%s\tservice %s, port %d\n", s.ID, s.Type, s.Service, s.Port)
			}
			fmt.Fprintf(w, "\nDashboards: %d\n", len(e.Dashboards))
			for _, x := range e.Older {
				fmt.Fprintf(w, "Older version: %s\n", x.Source.Version)
			}
			notes(w, e.Notes)
		})
	}}
}

func (a *app) hosts(c *config.Config, host, group string) ([]string, error) {
	var out []string
	for _, n := range config.Keys(c.Hosts) {
		if (host == "" || n == host) && (group == "" || slices.Contains(c.Hosts[n].Groups, group)) {
			out = append(out, n)
		}
	}
	if len(out) == 0 {
		return nil, fail(Invalid, "no host matches")
	}
	return out, nil
}

func (a *app) discoverCmd() *cobra.Command {
	var host, group, trust string
	c := &cobra.Command{Use: "discover", Short: "Look for In-a-Box products on the hosts in the configuration",
		Long: "Asks Docker on each listed host for Compose names, states and ports. Reads no container\nenvironment, changes nothing, and only counts Compose projects it doesn't recognise.",
		Args: cobra.NoArgs, RunE: func(cmd *cobra.Command, _ []string) error {
			c, err := a.load()
			if err != nil {
				return err
			}
			if trust != "" {
				host = trust
			}
			names, err := a.hosts(c, host, group)
			if err != nil {
				return err
			}
			st, err := engine.Open(c.Dir(), c.Environment.Name, true)
			if err != nil {
				return err
			}
			defer st.Close()
			found := discover.Run(cmd.Context(), c, a.cat, names)
			bad := 0
			for i := range found {
				h := &found[i]
				old, seen := st.Observations[h.Name]
				if h.Management != "reachable" {
					if h.Management != "external" {
						bad++
					}
					if seen { // keep the earlier result, but say that it is old
						var o discover.Host
						if json.Unmarshal(old.Data, &o) == nil {
							h.Products, h.Stale, h.Observed, h.Identity = o.Products, true, old.Time, o.Identity
						}
					}
					continue
				}
				if seen && old.Identity != h.Identity && trust == "" {
					h.Changed = true
					bad++
					continue // the record of the trusted machine stays until the operator decides
				}
				b, err := json.Marshal(h)
				if err != nil {
					return err
				}
				st.Observations[h.Name] = engine.Observation{Time: h.Observed, Identity: h.Identity, Data: b}
			}
			if err := st.Save(); err != nil {
				return err
			}
			if err := a.print(found, func(w io.Writer) { showHosts(w, found) }); err != nil {
				return err
			}
			if bad > 0 {
				return fail(Partial, "%d of %d hosts need attention", bad, len(found))
			}
			return nil
		}}
	c.Flags().StringVar(&host, "host", "", "only this host")
	c.Flags().StringVar(&group, "group", "", "only hosts in this group")
	c.Flags().StringVar(&trust, "trust", "", "accept that this host is a new machine or Docker installation")
	return c
}

func showHosts(w io.Writer, hs []discover.Host) {
	for i, h := range hs {
		if i > 0 {
			fmt.Fprintln(w)
		}
		line := h.Name + ": " + h.Management
		if h.Detail != "" {
			line += " (" + h.Detail + ")"
		}
		if h.Docker != "" {
			line += ", Docker " + h.Docker
		}
		fmt.Fprintln(w, line)
		if h.Changed {
			fmt.Fprintf(w, "  This is not the Docker installation seen before. If you replaced it: iab discover --trust %s\n", h.Name)
		}
		if h.Stale {
			fmt.Fprintf(w, "  Last seen %s, the following may be out of date:\n", h.Observed.Local().Format(time.DateTime))
		}
		for _, p := range h.Products {
			reg := "not in the configuration"
			if p.Registered != "" {
				reg = "registered as " + p.Registered
			}
			fmt.Fprintf(w, "  %s\t%s\tversion %s\t%s\t%s confidence\n", p.Product, p.State, p.Version, reg, p.Confidence)
			for _, s := range p.Services {
				if s.Endpoint != "" {
					fmt.Fprintf(w, "    %s: %s\n", s.Endpoint, s.Exposure)
				}
			}
			if p.Dashboards == "modified" {
				fmt.Fprintln(w, "    dashboards: differ from the catalogue, another version or edited")
			}
		}
		if h.Other > 0 {
			fmt.Fprintf(w, "  %d other Compose projects, not inspected\n", h.Other)
		}
	}
}

func (a *app) planFlags(c *cobra.Command, o *engine.Options) {
	c.Flags().BoolVar(&o.Remove, "remove", false, "also remove what is no longer in the configuration")
	c.Flags().StringSliceVar(&o.Overwrite, "overwrite", nil, "replace this resource although it was changed outside Toolbox (uid, repeatable)")
}

func (a *app) planCmd() *cobra.Command {
	var o engine.Options
	var file string
	c := &cobra.Command{Use: "plan", Short: "Show what apply would change", Args: cobra.NoArgs, RunE: func(cmd *cobra.Command, _ []string) error {
		c, d, g, err := a.connect()
		if err != nil {
			return err
		}
		st, err := engine.Open(c.Dir(), c.Environment.Name, false)
		if err != nil {
			return err
		}
		a.explain(c, st, d)
		p, err := engine.MakePlan(cmd.Context(), c, g, st, d, o)
		if err != nil {
			return err
		}
		if file != "" {
			b, err := json.MarshalIndent(p, "", "  ")
			if err != nil {
				return err
			}
			if err := engine.WriteFile(file, append(b, '\n')); err != nil {
				return err
			}
		}
		if err := a.print(p, func(w io.Writer) { showPlan(w, p) }); err != nil {
			return err
		}
		if p.Blocked() {
			return fail(Conflicts, "%d conflicts need a decision, nothing would be applied", p.Count(engine.Conflict))
		}
		return nil
	}}
	a.planFlags(c, &o)
	c.Flags().StringVar(&file, "out", "", "save the plan, for: iab apply --plan FILE")
	return c
}

func showPlan(w io.Writer, p *engine.Plan) {
	fmt.Fprintf(w, "Environment %s, Grafana %s at %s\n\n", p.Environment, p.Version, p.Grafana)
	same := 0
	host := ""
	for _, c := range p.Changes {
		if c.Action == engine.Unchanged {
			same++
			continue
		}
		if c.Host != host {
			host = c.Host
			fmt.Fprintf(w, "%s\n", host)
		}
		extra := ""
		if len(c.Changed) > 0 {
			extra = " [" + strings.Join(c.Changed, ", ") + "]"
		}
		fmt.Fprintf(w, "  %s\t%s\t%s\t%s%s\n", c.Action, c.Kind, c.Title, c.Reason, extra)
	}
	if same > 0 {
		fmt.Fprintf(w, "  %d unchanged\n", same)
	}
	if len(p.Network) > 0 {
		fmt.Fprintln(w, "\nConnections Grafana needs")
		for _, n := range p.Network {
			sec := "plain"
			if n.TLS {
				sec = "TLS"
			}
			fmt.Fprintf(w, "  %s -> %s\t%s\t%s, auth %s\t%s\n", n.From, n.To, n.Address, sec, n.Auth, n.Status)
		}
	}
	fmt.Fprintln(w, "\nProducts, their containers, volumes and own Grafana are not touched.")
	notes(w, p.Notes)
	fmt.Fprintf(w, "\n%d to create, %d to update, %d to import, %d to remove, %d conflicts\n",
		p.Count(engine.Create), p.Count(engine.Update), p.Count(engine.Import), p.Count(engine.Remove), p.Count(engine.Conflict))
}

func (a *app) applyCmd() *cobra.Command {
	var o engine.Options
	var file string
	var yes, dry bool
	c := &cobra.Command{Use: "apply", Short: "Make the changes that plan shows, after confirmation", Args: cobra.NoArgs, RunE: func(cmd *cobra.Command, _ []string) error {
		ctx := cmd.Context()
		c, d, g, err := a.connect()
		if err != nil {
			return err
		}
		st, err := engine.Open(c.Dir(), c.Environment.Name, !dry)
		if err != nil {
			return err
		}
		defer st.Close()
		a.explain(c, st, d)
		p, err := engine.MakePlan(ctx, c, g, st, d, o)
		if err != nil {
			return err
		}
		if file != "" {
			var saved engine.Plan
			b, err := os.ReadFile(file)
			if err == nil {
				err = json.Unmarshal(b, &saved)
			}
			if err != nil {
				return fail(Invalid, "plan %s can't be read: %w", file, err)
			}
			if saved.Digest != p.Digest {
				return fail(Stale, "the saved plan no longer matches Grafana or the configuration, plan again")
			}
		}
		if !a.json {
			if err := a.print(nil, func(w io.Writer) { showPlan(w, p) }); err != nil {
				return err
			}
		}
		if p.Blocked() {
			return fail(Conflicts, "%d conflicts need a decision, nothing was applied", p.Count(engine.Conflict))
		}
		if dry {
			if a.json {
				return a.print(p, nil)
			}
			return nil
		}
		if p.Pending() > 0 && !yes {
			if a.batch || !a.interactiveTTY {
				return fail(Approval, "nothing was applied: add --yes to confirm without a terminal")
			}
			fmt.Fprintf(a.err, "\nApply these changes to %s? Type yes: ", p.Grafana)
			line, _ := bufio.NewReader(a.in).ReadString('\n')
			if strings.TrimSpace(line) != "yes" {
				return fail(Approval, "nothing was applied")
			}
		}
		rep, err := engine.Apply(ctx, g, st, p, func(s string) { fmt.Fprintln(a.err, s) })
		if a.json && rep != nil {
			if e := a.print(rep, nil); e != nil {
				return e
			}
		}
		if err != nil {
			return fail(Partial, "stopped: %w. Finished steps are recorded, run apply again to continue", err)
		}
		if n := rep.Failed(); n > 0 {
			return fail(Partial, "%d steps or checks failed. The rest is in place, run apply again once they are fixed", n)
		}
		if !a.json {
			if p.Pending() == 0 {
				fmt.Fprintln(a.out, "Nothing to change.")
			} else {
				fmt.Fprintf(a.out, "Done. Check the dashboards' data with: iab verify\n%s/d/%s\n", strings.TrimRight(p.Grafana, "/"), grafana.UID(c.Environment.Name, "overview"))
			}
		}
		return nil
	}}
	a.planFlags(c, &o)
	c.Flags().StringVar(&file, "plan", "", "apply only if this saved plan is still exact")
	c.Flags().BoolVar(&yes, "yes", false, "confirm")
	c.Flags().BoolVar(&dry, "dry-run", false, "stop after showing the plan")
	return c
}

func (a *app) verifyCmd() *cobra.Command {
	var all bool
	var level, contract string
	c := &cobra.Command{Use: "verify", Short: "Run every panel's query through Grafana and report which return data", Args: cobra.NoArgs, RunE: func(cmd *cobra.Command, _ []string) error {
		c, d, g, err := a.connect()
		if err != nil {
			return err
		}
		if level != "" || contract != "" {
			return a.assure(cmd.Context(), c, d, g, level, contract, all)
		}
		res, err := engine.Verify(cmd.Context(), g, d)
		if err != nil {
			return err
		}
		n := map[string]int{}
		for _, r := range res {
			n[r.Status]++
		}
		if err := a.print(res, func(w io.Writer) {
			last := ""
			for _, r := range res {
				if r.Status == "DATA" && !all {
					continue
				}
				if r.Dashboard != last {
					last = r.Dashboard
					fmt.Fprintln(w, last)
				}
				fmt.Fprintf(w, "  %s\t%s\t%s\n", r.Status, r.Panel, r.Error)
			}
			fmt.Fprintf(w, "%d panels return data, %d are empty, %d failed, %d could not be tested\n", n["DATA"], n["EMPTY"], n["FAILED"], n["UNVERIFIED"])
		}); err != nil {
			return err
		}
		if n["FAILED"] > 0 {
			return fail(Partial, "%d panels failed", n["FAILED"])
		}
		return nil
	}}
	c.Flags().BoolVar(&all, "all", false, "also list the panels that return data")
	c.Flags().StringVar(&level, "level", "", "check deeper: "+strings.Join(engine.Levels, ", "))
	c.Flags().StringVar(&contract, "contract", "", "file with expected values, panels that may be empty, and standalone Grafanas")
	return c
}

func (a *app) assure(ctx context.Context, c *config.Config, d *engine.Desired, g *grafana.Client, level, contract string, all bool) error {
	if level == "" {
		level = engine.Levels[len(engine.Levels)-1]
	}
	if !slices.Contains(engine.Levels, level) {
		return fail(Invalid, "--level %s is not one of %s", level, strings.Join(engine.Levels, ", "))
	}
	k := &engine.Contract{}
	if contract != "" {
		raw, err := os.ReadFile(contract)
		if err == nil {
			k, err = engine.ParseContract(raw)
		}
		if err != nil {
			return fail(Invalid, "%s: %w", contract, err)
		}
	}
	r, err := engine.Assure(ctx, g, d, k, level, func(s engine.Standalone) (*grafana.Client, error) {
		token, err := c.Secret(s.TokenFile)
		if err != nil {
			return nil, err
		}
		return grafana.NewClient(s.URL, token, c.Path(s.CAFile))
	})
	if err != nil {
		return err
	}
	order := []string{engine.Pass, engine.Fail, engine.EmptyUnexpected, engine.Degraded, engine.Unknown, engine.Skipped, engine.EmptyExpected, engine.NotApplicable}
	counts := func(m map[string]int) string {
		var l []string
		for _, k := range order {
			if m[k] > 0 {
				l = append(l, fmt.Sprintf("%d %s", m[k], k))
			}
		}
		return strings.Join(l, ", ")
	}
	if err := a.print(r, func(w io.Writer) {
		last := ""
		for _, x := range r.Checks {
			if x.Result == engine.Pass && !all {
				continue
			}
			if h := x.Level + ": " + strings.TrimSuffix(x.Product+" / "+x.Dashboard, " / "); h != last {
				last = h
				fmt.Fprintln(w, h)
			}
			fmt.Fprintf(w, "  %s\t%s\t%s\n", x.Result, x.Panel, x.Detail)
		}
		for _, p := range config.Keys(r.Products) {
			fmt.Fprintf(w, "%s\t%s\n", p, counts(r.Products[p]))
		}
		fmt.Fprintf(w, "%s\t%s\n", r.Result, counts(r.Totals))
	}); err != nil {
		return err
	}
	switch r.Result {
	case engine.Fail:
		return fail(Partial, "%d checks failed", r.Totals[engine.Fail]+r.Totals[engine.EmptyUnexpected])
	case engine.Unknown:
		return fail(Unproven, "nothing failed, but %d checks are not proven", r.Totals[engine.Unknown]+r.Totals[engine.Skipped]+r.Totals[engine.Degraded])
	}
	return nil
}

type statusRow struct {
	Host       string     `json:"host"`
	Management string     `json:"management"`
	Observed   *time.Time `json:"observed"`
	Product    string     `json:"product"`
	State      string     `json:"last_known_state"`
	Grafana    string     `json:"grafana_connection"`
}

func (a *app) statusCmd() *cobra.Command {
	return &cobra.Command{Use: "status", Short: "Show hosts, products and Grafana's connection to each", Args: cobra.NoArgs, RunE: func(cmd *cobra.Command, _ []string) error {
		c, d, g, err := a.connect()
		if err != nil {
			return err
		}
		st, err := engine.Open(c.Dir(), c.Environment.Name, false)
		if err != nil {
			return err
		}
		names, _ := a.hosts(c, "", "")
		now := map[string]discover.Host{}
		for _, h := range discover.Run(cmd.Context(), c, a.cat, names) {
			if o, ok := st.Observations[h.Name]; ok && h.Management == "reachable" && o.Identity != h.Identity {
				h.Management = "different machine" // its products are not the registered ones
			}
			now[h.Name] = h
		}
		bad := 0
		conn := map[string][]string{}
		for _, n := range d.Network {
			s := "not added"
			if _, ok := st.Resources["datasource/"+n.UID]; ok {
				h, err := g.Health(cmd.Context(), n.UID)
				if err != nil {
					s = "Grafana unavailable"
				} else {
					s = h.Kind
				}
			}
			if s != "OK" {
				bad++
			}
			conn[n.To] = append(conn[n.To], n.Service+" "+s)
		}
		var rows []statusRow
		for _, k := range config.Keys(c.Products) {
			p := c.Products[k]
			h := now[p.Host]
			r := statusRow{Host: p.Host, Management: h.Management, Product: k, State: "unknown", Grafana: "not shared"}
			src := h
			if h.Management == "reachable" {
				r.State = "not found"
				bad++
			} else if h.Management != "external" {
				bad++
			}
			if o, ok := st.Observations[p.Host]; h.Management != "reachable" && ok && json.Unmarshal(o.Data, &src) == nil {
				r.State = "stale"
			}
			for _, x := range src.Products {
				if x.Product == p.Product {
					if h.Management == "reachable" {
						r.State = x.State
						bad--
					} else {
						r.State = "stale, was " + x.State
					}
					t := src.Observed
					r.Observed = &t
				}
			}
			label := a.cat[p.Product].Product.Short
			if p.Instance != "default" {
				label += " " + p.Instance
			}
			if l := conn[p.Host+"/"+label]; len(l) > 0 {
				r.Grafana = strings.Join(l, ", ")
			}
			rows = append(rows, r)
		}
		if err := a.print(rows, func(w io.Writer) {
			fmt.Fprintln(w, "HOST\tMANAGEMENT\tPRODUCT\tSTATE\tSEEN\tFROM GRAFANA")
			for _, r := range rows {
				seen := "never"
				if r.Observed != nil {
					seen = r.Observed.Local().Format(time.DateTime)
				}
				fmt.Fprintf(w, "%s\t%s\t%s\t%s\t%s\t%s\n", r.Host, r.Management, r.Product, r.State, seen, r.Grafana)
			}
		}); err != nil {
			return err
		}
		if bad > 0 {
			return fail(Partial, "%d checks need attention", bad)
		}
		return nil
	}}
}

func (a *app) versionCmd() *cobra.Command {
	return &cobra.Command{Use: "version", Short: "Print the version", Args: cobra.NoArgs, RunE: func(*cobra.Command, []string) error {
		return a.print(map[string]string{"version": version()}, func(w io.Writer) { fmt.Fprintln(w, "iab", version()) })
	}}
}
