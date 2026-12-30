package engine

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/matijazezelj/toolbox/catalogue"
	"github.com/matijazezelj/toolbox/internal/catalog"
	"github.com/matijazezelj/toolbox/internal/config"
	"github.com/matijazezelj/toolbox/internal/grafana"
)

// fake keeps what Grafana keeps, including its optimistic locking of dashboards.
type fake struct {
	data   map[string]map[string]any // "datasource/uid" and so on
	health map[string]string         // failure per data source
	writes int
	failAt int // the write that is refused
	status int
}

func (f *fake) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	reply := func(code int, v any) { w.WriteHeader(code); json.NewEncoder(w).Encode(v) }
	var in map[string]any
	json.NewDecoder(r.Body).Decode(&in)
	p := strings.TrimPrefix(r.URL.Path, "/api/")
	if r.Method != "GET" {
		if f.writes++; f.writes == f.failAt {
			reply(f.status, map[string]any{"message": "refused"})
			return
		}
	}
	kinds := map[string]string{"folders": Folder, "datasources": Datasource, "dashboards": Dashboard}
	first, rest, _ := strings.Cut(p, "/")
	kind, uid := kinds[first], strings.TrimPrefix(rest, "uid/")
	switch {
	case p == "health":
		reply(200, map[string]any{"version": "test"})
	case r.Method == "GET" && p == "datasources":
		l := []any{}
		for k, v := range f.data {
			if strings.HasPrefix(k, Datasource) {
				l = append(l, v)
			}
		}
		reply(200, l)
	case strings.HasSuffix(p, "/health"):
		if m := f.health[strings.TrimSuffix(uid, "/health")]; m != "" {
			reply(400, map[string]any{"status": "ERROR", "message": m})
			return
		}
		reply(200, map[string]any{"status": "OK"})
	case strings.HasSuffix(p, "/counts"):
		n := 0
		for k, v := range f.data {
			if m, _ := v["meta"].(map[string]any); strings.HasPrefix(k, Dashboard) && m["folderUid"] == strings.TrimSuffix(rest, "/counts") {
				n++
			}
		}
		reply(200, map[string]any{"dashboard": n})
	case r.Method == "GET":
		if v, ok := f.data[key(kind, uid)]; ok {
			reply(200, v)
		} else {
			reply(404, map[string]any{})
		}
	case r.Method == "DELETE":
		delete(f.data, key(kind, uid))
		reply(200, map[string]any{})
	case p == "dashboards/db":
		b := in["dashboard"].(map[string]any)
		k := key(Dashboard, b["uid"].(string))
		v := 1.0
		if old, ok := f.data[k]; ok {
			v = old["dashboard"].(map[string]any)["version"].(float64)
			if b["version"] != v {
				reply(412, map[string]any{"message": "version mismatch"})
				return
			}
			v++
		}
		b["version"], b["id"] = v, 99
		f.data[k] = map[string]any{"dashboard": b, "meta": map[string]any{"folderUid": in["folderUid"]}}
		reply(200, map[string]any{})
	default:
		if in["uid"] == nil {
			in["uid"] = uid
		}
		delete(in, "secureJsonData")
		f.data[key(kind, in["uid"].(string))] = in
		reply(200, map[string]any{})
	}
}

type lab struct {
	t   *testing.T
	f   *fake
	g   *grafana.Client
	dir string
	cat catalog.Catalog
}

func setup(t *testing.T) *lab {
	cacheTime, updateTick, retryTime = 0, 0, 0
	cat, err := catalog.Load(catalogue.FS)
	if err != nil {
		t.Fatal(err)
	}
	f := &fake{data: map[string]map[string]any{}, health: map[string]string{}}
	s := httptest.NewServer(f)
	t.Cleanup(s.Close)
	g, _ := grafana.NewClient(s.URL, "t", "")
	return &lab{t, f, g, t.TempDir(), cat}
}

const vib = "  vib: {endpoints: {metrics: {shared: 'http://vib:8429'}}}\n"
const tib = "  tib: {endpoints: {metrics: {shared: 'http://tib:8430'}}}\n"
const deps = "  deps: {endpoints: {inventory: {shared: 'db:5432', user: deps_report, password_file: pw}, metrics: {shared: 'http://deps:8428'}}}\n"

func (l *lab) config(products string) *config.Config {
	l.t.Helper()
	p := filepath.Join(l.dir, "iab.yaml")
	os.WriteFile(p, []byte("schema_version: 1\nenvironment: {name: test}\ninfrastructure: {grafana: {mode: external, url: 'http://localhost', token_file: t}}\nproducts:\n"+products), 0o600)
	c, err := config.Load(p)
	if err != nil {
		l.t.Fatal(err)
	}
	return c
}

func (l *lab) plan(products string, o Options) (*Plan, *State) {
	l.t.Helper()
	c := l.config(products)
	d, err := Build(c, l.cat)
	if err != nil {
		l.t.Fatal(err)
	}
	st, err := Open(l.dir, "test", true)
	if err != nil {
		l.t.Fatal(err)
	}
	p, err := MakePlan(context.Background(), c, l.g, st, d, o)
	if err != nil {
		l.t.Fatal(err)
	}
	return p, st
}

func (l *lab) apply(products string, o Options) *Report {
	l.t.Helper()
	p, st := l.plan(products, o)
	defer st.Close()
	r, err := Apply(context.Background(), l.g, st, p, func(string) {})
	if err != nil {
		l.t.Fatal(err)
	}
	return r
}

func (l *lab) want(products string, o Options, counts string) *Plan {
	l.t.Helper()
	p, st := l.plan(products, o)
	st.Close()
	got := fmt.Sprintf("create %d update %d import %d remove %d conflict %d", p.Count(Create), p.Count(Update), p.Count(Import), p.Count(Remove), p.Count(Conflict))
	if got != counts {
		l.t.Fatalf("got  %s\nwant %s\n%v", got, counts, p.Changes)
	}
	return p
}

const nothing = "create 0 update 0 import 0 remove 0 conflict 0"

func TestApplyTwiceChangesNothing(t *testing.T) {
	l := setup(t)
	if n := l.apply(vib+tib, Options{}).Failed(); n != 0 {
		t.Fatal(n)
	}
	l.want(vib+tib, Options{}, nothing)
	w := l.f.writes
	l.apply(vib+tib, Options{})
	if l.f.writes != w {
		t.Fatal("the second apply wrote something")
	}
}

func TestOutsideEditIsAConflictUntilNamed(t *testing.T) {
	l := setup(t)
	l.apply(vib, Options{})
	uid := "iab-test-vib-default-overview"
	l.f.data["dashboard/"+uid]["dashboard"].(map[string]any)["title"] = "mine"
	l.want(vib, Options{}, "create 0 update 0 import 0 remove 0 conflict 1")
	l.want("", Options{Remove: true}, "create 0 update 0 import 0 remove 4 conflict 1")
	l.apply(vib, Options{Overwrite: []string{uid}})
	l.want(vib, Options{}, nothing)
	b, _ := filepath.Glob(filepath.Join(l.dir, ".iab/test/backups/*"+uid+".json"))
	if len(b) != 1 {
		t.Fatal("no backup of the edited dashboard")
	}
}

func TestForeignResourcesAreConflicts(t *testing.T) {
	l := setup(t)
	l.f.data["datasource/x"] = map[string]any{"uid": "x", "name": "test / VIB / metrics"}
	l.f.data["dashboard/iab-test-vib-default-overview"] = map[string]any{"dashboard": map[string]any{"title": "other"}, "meta": map[string]any{}}
	p := l.want(vib, Options{}, "create 3 update 0 import 0 remove 0 conflict 2")
	st, _ := Open(l.dir, "test", true)
	defer st.Close()
	if _, err := Apply(context.Background(), l.g, st, p, func(string) {}); err == nil || l.f.writes != 0 {
		t.Fatal("a plan with conflicts was applied")
	}
}

func TestLostStateIsImported(t *testing.T) {
	l := setup(t)
	l.apply(vib, Options{})
	os.RemoveAll(filepath.Join(l.dir, ".iab"))
	w := l.f.writes
	l.want(vib, Options{}, "create 0 update 0 import 5 remove 0 conflict 0")
	l.apply(vib, Options{})
	if l.f.writes != w {
		t.Fatal("import wrote to Grafana")
	}
	l.want(vib, Options{}, nothing)
}

func TestFailuresAreContainedAndResumed(t *testing.T) {
	l := setup(t)
	bad := "iab-test-tib-default-metrics"
	l.f.health[bad] = "dial tcp: connection refused"
	r := l.apply(vib+tib, Options{})
	if r.Checks[bad].Kind != "TCP" || r.Failed() != 3 { // the check and TIB's two dashboards
		t.Fatal(r.Failed(), r.Checks)
	}
	if l.f.data["dashboard/iab-test-vib-default-overview"] == nil || l.f.data["dashboard/iab-test-tib-default-overview"] != nil {
		t.Fatal("the failure was not contained to TIB")
	}
	delete(l.f.health, bad)
	l.want(vib+tib, Options{}, "create 2 update 0 import 0 remove 0 conflict 0")
	l.apply(vib+tib, Options{})
	l.want(vib+tib, Options{}, nothing)
}

func TestRefusedWrite(t *testing.T) {
	l := setup(t)
	l.f.failAt, l.f.status = 3, 403 // the data source
	r := l.apply(vib, Options{})
	if r.Steps[2].Result != "failed" || r.Steps[3].Result != "skipped" {
		t.Fatalf("%+v", r.Steps)
	}
	l.apply(vib, Options{})
	l.want(vib, Options{}, nothing)
}

func TestChangeAfterPlanIsNotOverwritten(t *testing.T) {
	l := setup(t)
	l.apply(vib, Options{})
	p, st := l.plan(vib+tib, Options{})
	defer st.Close()
	b := l.f.data["dashboard/iab-test-overview"]["dashboard"].(map[string]any)
	b["title"] = "edited meanwhile"
	r, _ := Apply(context.Background(), l.g, st, p, func(string) {})
	if r.Failed() != 1 || l.f.data["dashboard/iab-test-overview"]["dashboard"].(map[string]any)["title"] != "edited meanwhile" {
		t.Fatal(r.Failed())
	}
}

func TestRemovalIsExplicitAndLeavesOthers(t *testing.T) {
	l := setup(t)
	l.apply(vib+tib, Options{})
	p := l.want(vib, Options{}, "create 0 update 1 import 0 remove 0 conflict 0")
	if len(p.Notes) != 3 {
		t.Fatal(p.Notes)
	}
	l.apply(vib, Options{Remove: true})
	if l.f.data["datasource/iab-test-tib-default-metrics"] != nil || l.f.data["datasource/iab-test-vib-default-metrics"] == nil {
		t.Fatal("wrong data source removed")
	}
	// Someone put their own dashboard into our folder: the folder stays.
	folder := grafana.UID("test", "vulnerability-management")
	l.f.data["dashboard/own"] = map[string]any{"dashboard": map[string]any{}, "meta": map[string]any{"folderUid": folder}}
	r := l.apply("", Options{Remove: true})
	if r.Failed() != 1 || l.f.data["dashboard/own"] == nil || l.f.data["folder/"+folder] == nil {
		t.Fatalf("%+v", r.Steps)
	}
}

func TestSecretsStayOut(t *testing.T) {
	l := setup(t)
	pw := filepath.Join(l.dir, "pw")
	os.WriteFile(pw, []byte("hunter2"), 0o600)
	p := l.want(deps, Options{}, "create 11 update 0 import 0 remove 0 conflict 0")
	b, _ := json.Marshal(p)
	l.apply(deps, Options{})
	l.want(deps, Options{}, nothing)
	os.WriteFile(pw, []byte("hunter3"), 0o600)
	l.want(deps, Options{}, "create 0 update 1 import 0 remove 0 conflict 0") // a new password is noticed
	l.apply(deps, Options{})
	filepath.Walk(filepath.Join(l.dir, ".iab"), func(p string, i os.FileInfo, _ error) error {
		if !i.IsDir() {
			c, _ := os.ReadFile(p)
			b = append(b, c...)
			if i.Mode().Perm() != 0o600 {
				t.Errorf("%s has mode %v", p, i.Mode())
			}
		}
		return nil
	})
	if strings.Contains(string(b), "hunter") {
		t.Fatal("a password was written to a file or the plan")
	}
}

func TestMissingEndpointSkipsOnlyItsDashboards(t *testing.T) {
	l := setup(t)
	d, err := Build(l.config("  oib: {endpoints: {prometheus: {shared: 'http://p:9090'}, tempo: {shared: 'http://t:3200'}}}\n"), l.cat)
	if err != nil {
		t.Fatal(err)
	}
	n := strings.Join(d.Notes, "\n")
	if !strings.Contains(n, "no endpoint for loki") || !strings.Contains(n, "tracesToLogsV2, tracesToProfiles") {
		t.Fatal(n)
	}
}

// Grafana moves a panel up into a gap, where it would look like another product's.
func TestOverviewRowsAreFull(t *testing.T) {
	l := setup(t)
	os.WriteFile(filepath.Join(l.dir, "pw"), []byte("x"), 0o600)
	d, err := Build(l.config(vib+tib+deps+"  sib: {endpoints: {loki: {shared: 'http://l:3100'}}}\n"), l.cat)
	if err != nil {
		t.Fatal(err)
	}
	rows := map[int]int{}
	for _, p := range d.Items[len(d.Items)-1].Body["panels"].([]any) {
		g := p.(map[string]any)["gridPos"].(map[string]any)
		rows[g["y"].(int)] += g["w"].(int)
	}
	if len(rows) != 4 {
		t.Fatal(rows)
	}
	for y, w := range rows {
		if w != 24 {
			t.Errorf("row %d is %d wide", y, w)
		}
	}
}

func TestOneWriterAtATime(t *testing.T) {
	dir := t.TempDir()
	a, err := Open(dir, "test", true)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := Open(dir, "test", true); err == nil {
		t.Fatal("two writers")
	}
	a.Close()
	if b, err := Open(dir, "test", true); err != nil {
		t.Fatal(err)
	} else {
		b.Close()
	}
}

func TestExpand(t *testing.T) {
	v := values{"p": "a'b", "h": ".*"}
	if got := v.expand("x=${p:sqlstring} {h=~\"$h\"} [$__interval] ${h}"); got != "x='a''b' {h=~\".*\"} [$__interval] .*" {
		t.Fatal(got)
	}
}
