package config

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

const head = "schema_version: 1\nenvironment: {name: lab}\n"

func TestSingleHostNeedsNoInventory(t *testing.T) {
	c, err := Parse([]byte(head + "products: {vib: {}}\n"))
	if err != nil {
		t.Fatal(err)
	}
	p := c.Products["vib"]
	if p.Host != LocalHost || p.Product != "vib" || p.Instance != "default" || c.Hosts[LocalHost].Transport != "local" {
		t.Fatalf("%+v", c)
	}
}

func TestRejects(t *testing.T) {
	graf := func(s string) string { return head + "infrastructure: {grafana: {" + s + "}}\n" }
	two := head + "hosts: {a: {transport: local}, b: {transport: external}}\n"
	for name, x := range map[string][2]string{
		"no version":        {"environment: {name: lab}\n", "schema_version is missing"},
		"newer version":     {"schema_version: 2\nfuture: 1\n", "not supported"},
		"unknown key":       {head + "produkts: {}\n", "produkts"},
		"duplicate key":     {head + "products: {vib: {}, vib: {}}\n", "already"},
		"second document":   {head + "---\n" + head, "one YAML document"},
		"environment name":  {"schema_version: 1\nenvironment: {name: ../x}\n", "environment.name"},
		"ssh option":        {head + "hosts: {a: {transport: ssh, ssh_host: -oProxyCommand=x}}\n", "ssh_host"},
		"port range":        {head + "hosts: {a: {transport: ssh, ssh_host: a, ssh_port: 70000}}\n", "out of range"},
		"host is ambiguous": {two + "products: {vib: {}}\n", "host is required"},
		"unknown host":      {two + "products: {vib: {host: c}}\n", "not in hosts"},
		"same instance":     {two + "products: {x: {product: vib, host: a}, y: {product: vib, host: b}}\n", "different instance"},
		"loopback endpoint": {head + "products: {vib: {endpoints: {metrics: {shared: 'http://127.0.0.1:8429'}}}}\n", "consumer itself"},
		"url credentials":   {head + "products: {vib: {endpoints: {metrics: {shared: 'http://u:hunter2@x:1'}}}}\n", "credentials"},
		"token over http":   {graf("mode: external, url: 'http://grafana.example', token_file: t"), "unencrypted"},
		"managed not built": {graf("mode: managed, url: 'https://g', token_file: t"), "not supported yet"},
	} {
		t.Run(name, func(t *testing.T) {
			_, err := Parse([]byte(x[0]))
			if err == nil || !strings.Contains(err.Error(), x[1]) {
				t.Fatalf("got %v, want %q", err, x[1])
			}
			if strings.Contains(err.Error(), "hunter2") {
				t.Fatal("the password is in the message")
			}
		})
	}
}

func TestMarshalIsStable(t *testing.T) {
	c, err := Parse([]byte(head + "hosts: {b: {transport: external}, a: {transport: ssh, ssh_host: a}}\nproducts: {vib: {host: a}}\n"))
	if err != nil {
		t.Fatal(err)
	}
	one, _ := c.Marshal()
	again, err := Parse(one)
	if err != nil {
		t.Fatal(err)
	}
	if two, _ := again.Marshal(); string(one) != string(two) {
		t.Fatalf("%s\n%s", one, two)
	}
}

func TestSecretMustBePrivate(t *testing.T) {
	dir := t.TempDir()
	c := &Config{dir: dir}
	f := filepath.Join(dir, "s")
	os.WriteFile(f, []byte("x\n"), 0o644)
	if _, err := c.Secret("s"); err == nil {
		t.Fatal("accepted a readable secret")
	}
	os.Chmod(f, 0o600)
	if v, err := c.Secret("s"); err != nil || v != "x" {
		t.Fatal(v, err)
	}
}
