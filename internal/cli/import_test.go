package cli

import (
	"bytes"
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/matijazezelj/toolbox/catalogue"
	"github.com/matijazezelj/toolbox/internal/config"
)

// xib lays out an installation from the older catalogue entries, as the last release pins them.
func xib(t *testing.T) string {
	dir := t.TempDir()
	put := func(name string, b []byte) {
		p := filepath.Join(dir, name)
		os.MkdirAll(filepath.Dir(p), 0o755)
		if err := os.WriteFile(p, b, 0o644); err != nil {
			t.Fatal(err)
		}
	}
	for from, to := range map[string]string{"vib@501f9ad": "vib", "tib@8de80d4": "tib", "cib": "cib", "iib": "iib", "pib@58a49d8": "pib"} {
		f := "/grafana/dashboards/" + to + "-overview.json"
		b, err := catalogue.FS.ReadFile(from + f)
		if err != nil {
			t.Fatal(err)
		}
		put(to+f, b)
	}
	put("grafana/dashboards/xib-overview.json", []byte("{}"))
	return dir
}

func iab(t *testing.T, args ...string) (int, string) {
	var out bytes.Buffer
	a := &app{out: &out, err: &out, in: strings.NewReader("")}
	return a.run(context.Background(), args), out.String()
}

func TestImportXIB(t *testing.T) {
	dir := xib(t)
	os.WriteFile(filepath.Join(dir, ".env"), []byte("BIND_ADDR=0.0.0.0\nXIB_GRAFANA_PORT=\"3100\"\nXIB_GRAFANA_PASSWORD=hunter2\n"), 0o600)
	os.WriteFile(filepath.Join(dir, "cib/grafana/dashboards/cib-overview.json"), []byte("{}"), 0o600) // edited
	file := filepath.Join(t.TempDir(), "iab.yaml")
	code, out := iab(t, "-c", file, "import", "xib", "--dir", dir)
	if code != OK {
		t.Fatal(code, out)
	}
	c, err := config.Load(file)
	if err != nil {
		t.Fatal(err)
	}
	p := c.Products
	if len(p) != 5 || p["vib"].Version != "0.0.0-501f9ad" || p["tib"].Version != "0.0.0-8de80d4" || p["iib"].Version != "" || p["cib"].Grafana != "standalone" {
		t.Fatalf("%+v", p)
	}
	if u := c.Infrastructure.Grafana.URL; u != "http://127.0.0.1:3100" {
		t.Fatal(u)
	}
	b, _ := os.ReadFile(file)
	if strings.Contains(out+string(b), "hunter2") {
		t.Fatal("the password was read")
	}
	if code, _ := iab(t, "-c", file, "import", "xib", "--dir", dir); code != Invalid {
		t.Fatal("an existing file was replaced")
	}
}

func TestImportRefuses(t *testing.T) {
	plain := xib(t)
	os.RemoveAll(filepath.Join(plain, "grafana"))
	empty := t.TempDir()
	whole, lan := xib(t), xib(t)
	os.WriteFile(filepath.Join(lan, ".env"), []byte("BIND_ADDR=192.0.2.10\n"), 0o600)
	for name, args := range map[string][]string{
		"products without XIB": {"--dir", plain},
		"nothing":              {"--dir", empty},
		"ssh option":           {"--dir", "/x", "--ssh=-oProxyCommand=x", "--grafana-url", "https://g"},
		"ssh without address":  {"--dir", "/x", "--ssh", "h"},
		"token over http":      {"--dir", whole, "--grafana-url", "http://g.example"},
		"lan address in .env":  {"--dir", lan},
	} {
		file := filepath.Join(t.TempDir(), "iab.yaml")
		if code, out := iab(t, append([]string{"-c", file, "import", "xib"}, args...)...); code == OK {
			t.Errorf("%s was accepted: %s", name, out)
		}
		if strings.Contains(name, "http") || strings.Contains(name, "lan") {
			_, out := iab(t, append([]string{"-c", file, "import", "xib"}, args...)...)
			if !strings.Contains(out, "--allow-insecure-http") {
				t.Errorf("%s: no way out is named: %s", name, out)
			}
		}
		if _, err := os.Stat(file); err == nil {
			t.Errorf("%s: a file was written", name)
		}
	}
}
