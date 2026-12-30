package cli

import (
	"bufio"
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"

	"charm.land/bubbles/v2/key"
	"charm.land/huh/v2"
	"github.com/spf13/cobra"

	"github.com/matijazezelj/toolbox/internal/config"
	"github.com/matijazezelj/toolbox/internal/discover"
	"github.com/matijazezelj/toolbox/internal/engine"
)

func (a *app) initCmd() *cobra.Command {
	var plain bool
	c := &cobra.Command{Use: "init", Short: "Create a configuration by answering a few questions",
		Long: "Asks what you run and where, then writes iab.yaml. It deploys nothing and changes nothing\nin Grafana. Use --plain for screen readers and simple terminals.",
		Args: cobra.NoArgs, RunE: func(cmd *cobra.Command, _ []string) error {
			if _, err := os.Stat(a.file); err == nil {
				return fail(Invalid, "%s exists already, edit it or choose another name with --config", a.file)
			}
			if a.batch || (!a.interactiveTTY && !plain) {
				return fail(Approval, "init asks questions and needs a terminal. For automation, write %s yourself, see docs/configuration.md", a.file)
			}
			w := &wizard{app: a, plain: plain || os.Getenv("ACCESSIBLE") != "" || os.Getenv("TERM") == "dumb"}
			if w.plain {
				a.in = lines{bufio.NewReader(a.in)}
			}
			c, err := w.run(cmd.Context())
			if errors.Is(err, huh.ErrUserAborted) || errors.Is(err, context.Canceled) {
				return fail(Approval, "cancelled, nothing was written")
			}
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
			fmt.Fprintf(a.out, "Wrote %s. Next:\n  iab validate\n  iab discover\n  iab plan\n", a.file)
			return nil
		}}
	c.Flags().BoolVar(&plain, "plain", false, "ask line by line, without drawing on the screen")
	return c
}

type wizard struct {
	*app
	plain bool
}

// lines hands out one line per Read, because each question reads ahead and would swallow the
// answers to the next. At the end of input it stops the wizard: huh would ask forever.
type lines struct{ r *bufio.Reader }

type endOfInput struct{}

func (l lines) Read(b []byte) (int, error) {
	n := 0
	for n < len(b) {
		c, err := l.r.ReadByte()
		if err != nil {
			if n > 0 {
				return n, nil
			}
			panic(endOfInput{})
		}
		b[n] = c
		n++
		if c == '\n' {
			break
		}
	}
	return n, nil
}

func (w *wizard) ask(ctx context.Context, fields ...huh.Field) (err error) {
	defer func() {
		if r := recover(); r != nil {
			if _, ok := r.(endOfInput); !ok {
				panic(r)
			}
			err = huh.ErrUserAborted
		}
	}()
	k := huh.NewDefaultKeyMap()
	back := func(b *key.Binding) { b.SetKeys("shift+tab", "esc"); b.SetHelp("esc", "back") }
	back(&k.Input.Prev)
	back(&k.Select.Prev)
	back(&k.MultiSelect.Prev)
	back(&k.Confirm.Prev)
	var groups []*huh.Group
	for _, f := range fields { // one question per page, so back works everywhere within a step
		groups = append(groups, huh.NewGroup(f))
	}
	theme := huh.ThemeFunc(huh.ThemeCharm)
	if w.plain || os.Getenv("NO_COLOR") != "" {
		theme = huh.ThemeBase
	}
	return huh.NewForm(groups...).WithTheme(theme).WithKeyMap(k).WithAccessible(w.plain).WithInput(w.in).WithOutput(w.err).RunWithContext(ctx)
}

// title carries the explanation too in plain mode, where huh prints titles only.
func (w *wizard) title(t, description string) string {
	if w.plain {
		return t + "\n" + description + "\n>"
	}
	return t
}

// input asks for text. In plain mode an empty answer keeps the value that is already there.
func (w *wizard) input(title, description string, value *string, check func(string) error) huh.Field {
	keep := *value
	if w.plain && keep != "" {
		description = strings.TrimSpace(description + " Enter keeps: " + keep)
	}
	return huh.NewInput().Title(w.title(title, description)).Description(description).Value(value).Validate(func(s string) error {
		if check == nil || (w.plain && s == "" && keep != "") {
			return nil
		}
		return check(s)
	})
}

func matches(v func(string) bool, msg string) func(string) error {
	return func(s string) error {
		if !v(strings.TrimSpace(s)) {
			return errors.New(msg)
		}
		return nil
	}
}

func (w *wizard) run(ctx context.Context) (*config.Config, error) {
	c := &config.Config{SchemaVersion: config.SchemaVersion, Products: map[string]config.Product{}}
	env, many, look := "homelab", false, false
	if err := w.ask(ctx,
		w.input("Name this environment", "Lowercase, for example homelab or production. Use one environment per trust boundary.", &env, matches(func(s string) bool {
			_, err := config.Parse([]byte("schema_version: 1\nenvironment: {name: \"" + s + "\"}"))
			return err == nil
		}, "use lowercase letters, digits and dashes")),
		huh.NewConfirm().Title("Do your products run on more than one machine?").Value(&many)); err != nil {
		return nil, err
	}
	c.Environment.Name = strings.TrimSpace(env)
	hosts := []string{config.LocalHost}
	if many {
		c.Hosts = map[string]config.Host{}
		for more := true; more; {
			name, how, alias := "", "ssh", ""
			if err := w.ask(ctx,
				w.input("Name of a machine", "A name of your choice. It stays the same when the address changes.", &name, matches(func(s string) bool { _, dup := c.Hosts[s]; return s != "" && !dup }, "needs a new name")),
				huh.NewSelect[string]().Title("How can Toolbox look at it?").Options(
					huh.NewOption("Over SSH, with your existing SSH setup", "ssh"),
					huh.NewOption("It is this machine", "local"),
					huh.NewOption("Not at all, I only know its addresses", "external")).Value(&how)); err != nil {
				return nil, err
			}
			name = strings.TrimSpace(name)
			if how == "ssh" {
				alias = name
				if err := w.ask(ctx, w.input("SSH host for "+name, "An alias from ~/.ssh/config, or user@address. The host key must already be known.", &alias, nil)); err != nil {
					return nil, err
				}
			}
			c.Hosts[name] = config.Host{Transport: how, SSHHost: strings.TrimSpace(alias)}
			if err := w.ask(ctx, huh.NewConfirm().Title("Add another machine?").Value(&more)); err != nil {
				return nil, err
			}
		}
		hosts = config.Keys(c.Hosts)
	}
	// Discovery needs consent: it asks Docker for names, states and ports.
	if err := w.ask(ctx, huh.NewConfirm().Title(w.title("Look for installed products now?", "Asks Docker for Compose names, states and ports. Reads no settings or secrets, changes nothing.")).Description("Asks Docker for Compose names, states and ports. Reads no settings or secrets, changes nothing.").Value(&look)); err != nil {
		return nil, err
	}
	type found struct{ host, product string }
	var have []found
	if look {
		probe, err := roundtrip(c)
		if err != nil {
			return nil, err
		}
		for _, h := range discover.Run(ctx, probe, w.cat, config.Keys(probe.Hosts)) {
			fmt.Fprintf(w.err, "%s: %s\n", h.Name, h.Management)
			for _, p := range h.Products {
				fmt.Fprintf(w.err, "  %s %s, %s\n", p.Product, p.Version, p.State)
				have = append(have, found{h.Name, p.Product})
			}
		}
	}
	var picked []string
	var opts []huh.Option[string]
	for _, id := range w.cat.IDs() {
		e := w.cat[id]
		on := slices.ContainsFunc(have, func(f found) bool { return f.product == id })
		if on {
			picked = append(picked, id)
		}
		opts = append(opts, huh.NewOption(fmt.Sprintf("%s (%s)", e.Product.Description, e.Product.Short), id).Selected(on))
	}
	if err := w.ask(ctx, huh.NewMultiSelect[string]().Title(w.title("Which of these do you already run?", "Their dashboards go into your Grafana. Toolbox can't install products yet.")).Description("Their dashboards go into your Grafana. Toolbox can't install products yet.").Options(opts...).Value(&picked).
		Validate(func(v []string) error {
			if len(v) == 0 {
				return errors.New("choose at least one")
			}
			return nil
		})); err != nil {
		return nil, err
	}
	pick := func(title, value string) (string, error) {
		if len(hosts) == 1 {
			return "", nil
		}
		err := w.ask(ctx, huh.NewSelect[string]().Title(title).Options(huh.NewOptions(hosts...)...).Value(&value))
		return value, err
	}
	for _, id := range picked {
		p := config.Product{Endpoints: map[string]config.Endpoint{}}
		at := hosts[0]
		if i := slices.IndexFunc(have, func(f found) bool { return f.product == id }); i >= 0 {
			at = have[i].host
		}
		var err error
		if p.Host, err = pick("Where does "+w.cat[id].Product.Short+" run?", at); err != nil {
			return nil, err
		}
		for _, s := range w.cat[id].Datasources {
			ep := config.Endpoint{}
			pg := s.Type == "grafana-postgresql-datasource"
			hint := fmt.Sprintf("As Grafana reaches it, for example http://%s.internal:%d. Not localhost. Empty: skip its dashboards.", id, s.Port)
			if pg {
				hint = fmt.Sprintf("host:port as Grafana reaches it, for example db.internal:%d. Empty: skip its dashboards.", s.Port)
			}
			if err := w.ask(ctx, w.input(w.cat[id].Product.Short+": address of "+s.Name, hint, &ep.Shared, endpointOK(pg))); err != nil {
				return nil, err
			}
			ep.Shared = strings.TrimSpace(ep.Shared)
			if ep.Shared == "" {
				continue
			}
			if pg {
				ep.User, ep.PasswordFile = "deps_report", "secrets/"+id+"-"+s.ID
				if err := w.ask(ctx, w.input("Read-only database user", "", &ep.User, nil),
					w.input("File with its password", "Only the path is stored. The file must be readable by you alone.", &ep.PasswordFile, nil)); err != nil {
					return nil, err
				}
			}
			p.Endpoints[s.ID] = ep
		}
		c.Products[id] = p
	}
	g := &config.Grafana{Mode: "external", URL: "http://localhost:3000", TokenFile: "secrets/grafana-token"}
	var err error
	if g.Host, err = pick("Where does your Grafana run?", hosts[0]); err != nil {
		return nil, err
	}
	if err := w.ask(ctx,
		w.input("Address of your Grafana, from this machine", "", &g.URL, func(s string) error {
			if !strings.HasPrefix(s, "http://") && !strings.HasPrefix(s, "https://") {
				return errors.New("starts with http:// or https://")
			}
			return nil
		}),
		w.input("File with a Grafana service account token", "Only the path is stored. Create the account with the Admin role, and the file with mode 600.", &g.TokenFile, nil)); err != nil {
		return nil, err
	}
	c.Infrastructure.Grafana = g
	if _, err := roundtrip(c); err != nil && strings.Contains(err.Error(), "allow_insecure_http") {
		if err := w.ask(ctx, huh.NewConfirm().Title(w.title("Send the token over plain HTTP?", "Anyone on the path could read it. Only sensible on a trusted private network.")).Description("Anyone on the path could read it. Only sensible on a trusted private network.").Value(&g.AllowHTTP)); err != nil {
			return nil, err
		}
	}
	if _, err := roundtrip(c); err != nil {
		return nil, fail(Invalid, "these answers don't make a valid configuration, nothing was written:\n%w", err)
	}
	b, err := c.Marshal()
	if err != nil {
		return nil, err
	}
	path, _ := filepath.Abs(w.file)
	fmt.Fprintf(w.err, "\n%s\n", b)
	ok := false
	if err := w.ask(ctx, huh.NewConfirm().Title("Write this to "+path+"?").Value(&ok)); err != nil {
		return nil, err
	}
	if !ok {
		return nil, huh.ErrUserAborted
	}
	return c, nil
}

// roundtrip checks the answers with the same code that reads the file later.
func roundtrip(c *config.Config) (*config.Config, error) {
	b, err := c.Marshal()
	if err != nil {
		return nil, err
	}
	return config.Parse(b)
}

func endpointOK(postgres bool) func(string) error {
	return func(s string) error {
		s = strings.TrimSpace(s)
		if s == "" {
			return nil
		}
		if strings.Contains(s, "://") == postgres {
			if postgres {
				return errors.New("host:port, without a scheme")
			}
			return errors.New("starts with http:// or https://")
		}
		return config.CheckShared(s)
	}
}
