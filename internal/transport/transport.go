// Package transport runs a small, fixed set of read-only commands on a host.
package transport

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"os/exec"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/matijazezelj/toolbox/internal/config"
)

// Runner runs one of the commands below. Nothing else can be run on a host.
type Runner interface {
	Run(ctx context.Context, c Command) (string, error)
}

// Command is built only by the functions in this package.
type Command struct{ args []string }

const sep = "|"

// System prints the operating system and architecture.
func System() Command { return Command{[]string{"uname", "-sm"}} }

// DockerInfo prints the daemon's stable id, version and platform. No environment, no paths.
func DockerInfo() Command {
	return Command{[]string{"docker", "info", "--format", "{{.ID}}" + sep + "{{.ServerVersion}}" + sep + "{{.OSType}}/{{.Architecture}}"}}
}

func ComposeVersion() Command {
	return Command{[]string{"docker", "compose", "version", "--short"}}
}

// Containers lists Compose containers with only the fields needed to recognise a product.
func Containers() Command {
	var f []string
	for _, x := range []string{"{{.Names}}", `{{.Label "com.docker.compose.project"}}`, `{{.Label "com.docker.compose.service"}}`,
		"{{.State}}", "{{.Status}}", "{{.Image}}", "{{.Ports}}", `{{.Label "com.docker.compose.project.working_dir"}}`} {
		f = append(f, x)
	}
	return Command{[]string{"docker", "ps", "--all", "--no-trunc", "--filter", "label=com.docker.compose.project", "--format", strings.Join(f, sep)}}
}

var pathRE = regexp.MustCompile(`^/[A-Za-z0-9_./ @+-]{1,512}$`)

// Checksums prints the SHA-256 of files below dir. It doesn't read their content back.
func Checksums(dir string, files []string) (Command, error) {
	args := []string{"sha256sum", "--"}
	for _, f := range files {
		p := strings.TrimRight(dir, "/") + "/" + f
		if !pathRE.MatchString(p) || strings.Contains(p, "..") {
			return Command{}, errors.New("path is not allowed")
		}
		args = append(args, p)
	}
	return Command{args}, nil
}

// Settings prints chosen lines of an .env file. The keys are fixed, so a secret can't be asked for.
func Settings(dir string) (Command, error) {
	p := strings.TrimRight(dir, "/") + "/.env"
	if !pathRE.MatchString(p) || strings.Contains(p, "..") {
		return Command{}, errors.New("path is not allowed")
	}
	return Command{[]string{"grep", "-E", "^(BIND_ADDR|XIB_GRAFANA_PORT)=", "--", p}}, nil
}

// Shell quotes each argument, because ssh passes one string to the remote shell.
func (c Command) Shell() string {
	q := make([]string, len(c.args))
	for i, a := range c.args {
		q[i] = "'" + strings.ReplaceAll(a, "'", `'\''`) + "'"
	}
	return strings.Join(q, " ")
}

// Kind says why a host could not be used.
type Kind string

const (
	Unreachable Kind = "unreachable"
	HostKey     Kind = "host key changed or unknown"
	Denied      Kind = "authentication required"
	NoDocker    Kind = "docker unavailable"
	NoAccess    Kind = "no permission to use docker"
	Failed      Kind = "command failed"
)

type Error struct {
	Kind   Kind
	Detail string
}

func (e *Error) Error() string {
	if e.Detail == "" {
		return string(e.Kind)
	}
	return string(e.Kind) + ": " + e.Detail
}

type local struct{}

type ssh struct{ args []string }

// New returns nil for a host that is not managed.
func New(c *config.Config, h config.Host) Runner {
	switch h.Transport {
	case "local":
		return local{}
	case "ssh":
		// The system's OpenSSH reads ~/.ssh/config, the agent, certificates and ProxyJump.
		// These options come first, so a looser setting in that file can't win.
		a := []string{"-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ForwardAgent=no", "-o", "ForwardX11=no",
			"-o", "ClearAllForwardings=yes", "-o", "PermitLocalCommand=no", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=3"}
		if h.KnownHosts != "" {
			a = append(a, "-o", "UserKnownHostsFile="+strconv.Quote(c.Path(h.KnownHosts)))
		}
		if h.SSHPort != 0 {
			a = append(a, "-p", strconv.Itoa(h.SSHPort))
		}
		return ssh{append(a, "--", h.SSHHost)}
	}
	return nil
}

func (local) Run(ctx context.Context, c Command) (string, error) {
	args := c.args
	if args[0] == "sha256sum" {
		if _, err := exec.LookPath("sha256sum"); err != nil {
			args = append([]string{"shasum", "-a", "256"}, args[1:]...) // macOS
		}
	}
	return run(ctx, args[0], args[1:], false)
}

func (s ssh) Run(ctx context.Context, c Command) (string, error) {
	return run(ctx, "ssh", append(append([]string{}, s.args...), c.Shell()), true)
}

const limit = 4 << 20

func run(ctx context.Context, name string, args []string, remote bool) (string, error) {
	ctx, cancel := context.WithTimeout(ctx, 40*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, name, args...)
	cmd.WaitDelay = time.Second
	var out, errs bytes.Buffer
	cmd.Stdout, cmd.Stderr = &capped{w: &out}, &capped{w: &errs}
	err := cmd.Run()
	if err == nil {
		return out.String(), nil
	}
	if ctx.Err() != nil {
		return "", &Error{Unreachable, "timed out"}
	}
	if errors.Is(err, exec.ErrNotFound) {
		if name == "docker" {
			return "", &Error{NoDocker, ""}
		}
		return "", &Error{Failed, name + " is not installed"}
	}
	msg := strings.TrimSpace(errs.String())
	low := strings.ToLower(msg)
	has := func(s string) bool { return strings.Contains(low, s) }
	var exit *exec.ExitError
	if remote && errors.As(err, &exit) && exit.ExitCode() == 255 {
		switch {
		case has("host key verification failed"), has("host identification has changed"), has("host key is known"):
			return "", &Error{HostKey, "check the machine, then update known_hosts yourself"}
		case has("permission denied"), has("too many authentication"):
			return "", &Error{Denied, "ssh rejected the login"}
		}
		return "", &Error{Unreachable, last(msg)}
	}
	switch {
	case has("permission denied while trying to connect to the docker"), has("permission denied while trying to connect to the docker daemon"):
		return "", &Error{NoAccess, ""}
	case has("cannot connect to the docker daemon"), has("not found") && has("docker"), has("failed to connect to the docker api"):
		return "", &Error{NoDocker, ""}
	}
	return "", &Error{Failed, last(msg)}
}

func last(s string) string {
	l := strings.Split(s, "\n")
	s = strings.TrimSpace(l[len(l)-1])
	if len(s) > 200 {
		s = s[:200]
	}
	return s
}

type capped struct {
	w io.Writer
	n int
}

func (c *capped) Write(b []byte) (int, error) {
	if c.n += len(b); c.n > limit {
		return 0, fmt.Errorf("more than %d bytes of output", limit)
	}
	return c.w.Write(b)
}

// Fields splits a line of DockerInfo or Containers output.
func Fields(line string) []string { return strings.Split(line, sep) }
