package engine

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"syscall"
	"time"
)

// State records what Toolbox created and what it last saw. It never holds secrets.
// It lives next to iab.yaml in .iab/<environment>/.
type State struct {
	SchemaVersion int                    `json:"schema_version"`
	Environment   string                 `json:"environment"`
	Salt          string                 `json:"salt"` // for secret fingerprints
	Resources     map[string]Resource    `json:"resources"`
	Observations  map[string]Observation `json:"observations,omitempty"`

	dir  string
	lock *os.File
}

// Resource is something Toolbox owns in Grafana.
type Resource struct {
	Kind    string    `json:"kind"`
	UID     string    `json:"uid"`
	Title   string    `json:"title"`
	Owner   string    `json:"owner"`
	Desired string    `json:"desired_hash"` // what we asked for
	Live    string    `json:"live_hash"`    // what Grafana stored; a difference later is someone's edit
	Secret  string    `json:"secret_fingerprint,omitempty"`
	Applied time.Time `json:"applied"`
}

// Observation is the last answer from a host. It is history, not current evidence.
type Observation struct {
	Time     time.Time       `json:"time"`
	Identity string          `json:"identity,omitempty"`
	Data     json.RawMessage `json:"data,omitempty"`
}

func key(kind, uid string) string { return kind + "/" + uid }

// Open reads the state. With write, it also takes the lock, which only protects
// against other iab processes on this machine.
func Open(dir, env string, write bool) (*State, error) {
	dir = filepath.Join(dir, ".iab", env)
	s := &State{SchemaVersion: 1, Environment: env, Resources: map[string]Resource{}, Observations: map[string]Observation{}, dir: dir}
	if write {
		if err := os.MkdirAll(dir, 0o700); err != nil {
			return nil, err
		}
		f, err := os.OpenFile(filepath.Join(dir, "lock"), os.O_CREATE|os.O_RDWR, 0o600)
		if err != nil {
			return nil, err
		}
		if err := syscall.Flock(int(f.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
			f.Close()
			return nil, errors.New("another iab is changing this environment")
		}
		s.lock = f
	}
	b, err := os.ReadFile(filepath.Join(dir, "state.json"))
	if errors.Is(err, os.ErrNotExist) {
		r := make([]byte, 16)
		if _, err := rand.Read(r); err != nil {
			return nil, err
		}
		s.Salt = hex.EncodeToString(r)
		return s, nil
	}
	if err == nil {
		err = json.Unmarshal(b, s)
	}
	if err != nil {
		s.Close()
		return nil, fmt.Errorf("state %s can't be read: %w", dir, err)
	}
	if s.SchemaVersion != 1 || s.Environment != env {
		s.Close()
		return nil, fmt.Errorf("state %s belongs to another environment or a newer iab", dir)
	}
	if s.Observations == nil {
		s.Observations = map[string]Observation{}
	}
	return s, nil
}

func (s *State) Close() {
	if s.lock != nil {
		s.lock.Close()
		s.lock = nil
	}
}

func (s *State) Save() error {
	b, err := json.MarshalIndent(s, "", "  ")
	if err != nil {
		return err
	}
	return WriteFile(filepath.Join(s.dir, "state.json"), append(b, '\n'))
}

// WriteFile replaces a file in one step, so a crash leaves the old or the new one.
func WriteFile(name string, b []byte) error {
	if err := os.MkdirAll(filepath.Dir(name), 0o700); err != nil {
		return err
	}
	f, err := os.CreateTemp(filepath.Dir(name), ".tmp-*") // created with mode 0600
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	_, err = f.Write(b)
	if err == nil {
		err = f.Sync()
	}
	if e := f.Close(); err == nil {
		err = e
	}
	if err != nil {
		return err
	}
	return os.Rename(f.Name(), name)
}

// Audit adds one line per change.
func (s *State) Audit(c Change, result string) error {
	f, err := os.OpenFile(filepath.Join(s.dir, "audit.jsonl"), os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o600)
	if err != nil {
		return err
	}
	defer f.Close()
	return json.NewEncoder(f).Encode(map[string]any{
		"time": time.Now().UTC().Format(time.RFC3339), "environment": s.Environment, "host": c.Host,
		"operation": c.Action, "product": c.Owner, "resource": key(c.Kind, c.UID),
		"previous_hash": c.LiveHash, "new_hash": c.DesiredHash, "result": result})
}

// Backup keeps the definition that is about to be replaced or removed.
func (s *State) Backup(kind, uid string, live any) error {
	b, err := json.MarshalIndent(live, "", "  ")
	if err != nil {
		return err
	}
	stamp := time.Now().UTC().Format("20060102T150405.000Z")
	return WriteFile(filepath.Join(s.dir, "backups", stamp+"-"+kind+"-"+uid+".json"), append(b, '\n'))
}
