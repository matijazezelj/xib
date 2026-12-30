package transport

import (
	"os/exec"
	"strings"
	"testing"

	"github.com/matijazezelj/toolbox/internal/config"
)

func TestChecksumsRefusesOddPaths(t *testing.T) {
	for _, dir := range []string{"/opt/$(id)", "/opt/`id`", "/opt/a;b", "/opt/../etc", "relative", "/opt/a\nb", "-rf"} {
		if _, err := Checksums(dir, []string{"x.json"}); err == nil {
			t.Errorf("%q was accepted", dir)
		}
	}
}

func TestShellKeepsArgumentsWhole(t *testing.T) {
	c := Command{[]string{"printf", "%s\n", "a b", "$(id)", "it's", "{{.Label \"x\"}}|;&"}}
	out, err := exec.Command("sh", "-c", c.Shell()).Output()
	if err != nil || string(out) != "a b\n$(id)\nit's\n{{.Label \"x\"}}|;&\n" {
		t.Fatalf("%q %v", out, err)
	}
}

func TestSSHOptions(t *testing.T) {
	r := New(&config.Config{}, config.Host{Transport: "ssh", SSHHost: "a", SSHPort: 2222, KnownHosts: "/k h"}).(ssh)
	s := strings.Join(r.args, " ")
	for _, want := range []string{"StrictHostKeyChecking=yes", "ForwardAgent=no", "BatchMode=yes", `UserKnownHostsFile="/k h"`, "-p 2222 -- a"} {
		if !strings.Contains(s, want) {
			t.Errorf("%s is missing: %s", want, s)
		}
	}
	if New(&config.Config{}, config.Host{Transport: "external"}) != nil {
		t.Error("an external host must not be contacted")
	}
}

// Environment variables of containers can hold secrets, so no command may ask for them.
func TestCommandsDoNotReadEnvironment(t *testing.T) {
	for _, c := range []Command{System(), DockerInfo(), ComposeVersion(), Containers()} {
		if s := c.Shell(); strings.Contains(s, "inspect") || strings.Contains(s, "Env") || strings.Contains(s, "{{.Labels}}") {
			t.Error(s)
		}
	}
}
