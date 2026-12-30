// Command catalogue copies the dashboards of each product, at the commit pinned in its
// manifest, from local clones into catalogue/, and records their checksums.
package main

import (
	"flag"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"

	"github.com/matijazezelj/toolbox/internal/catalog"
)

func main() {
	repos := flag.String("repos", "", "directory with a clone of each product")
	root := flag.String("catalogue", "catalogue", "catalogue directory")
	flag.Parse()
	if *repos == "" {
		fail(fmt.Errorf("-repos is required"))
	}
	names, err := filepath.Glob(filepath.Join(*root, "*", catalog.ManifestName))
	fail(err)
	for _, name := range names {
		raw, err := os.ReadFile(name)
		fail(err)
		m, err := catalog.ParseManifest(raw)
		fail(err)
		repo := filepath.Join(*repos, filepath.Base(m.Source.Repository))
		text := string(raw)
		for _, d := range m.Dashboards {
			body, err := exec.Command("git", "-C", repo, "show", m.Source.Revision+":"+d.Path).Output()
			if err != nil {
				fail(fmt.Errorf("%s: %s is not in %s at %s", m.Product.ID, d.Path, repo, m.Source.Revision[:7]))
			}
			out := filepath.Join(filepath.Dir(name), d.Path)
			fail(os.MkdirAll(filepath.Dir(out), 0o755))
			fail(os.WriteFile(out, body, 0o644))
			// Edit the one line, so comments in the manifest survive.
			re := regexp.MustCompile(`(?m)(path: ` + regexp.QuoteMeta(d.Path) + `\n\s+sha256:)[^\n]*`)
			if !re.MatchString(text) {
				fail(fmt.Errorf("%s: write %s as path: and sha256: on two lines", m.Product.ID, d.Path))
			}
			text = re.ReplaceAllString(text, "${1} "+catalog.Sum(body))
		}
		fail(os.WriteFile(name, []byte(text), 0o644))
		if !strings.Contains(filepath.Base(filepath.Dir(name)), "@") {
			tags, _ := exec.Command("git", "-C", repo, "tag", "--sort=-v:refname", "--list", "v*").Output()
			if t, _, _ := strings.Cut(string(tags), "\n"); t != "" && t != "v"+m.Source.Version {
				fail(fmt.Errorf("%s: the catalogue has %s, but %s is released. Keep the old one as %s@%s", m.Product.ID, m.Source.Version, t, m.Product.ID, m.Source.Version))
			}
		}
		fmt.Println(m.Product.ID, m.Source.Version, strings.TrimSpace(fmt.Sprint(len(m.Dashboards))), "dashboards")
	}
}

func fail(err error) {
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
