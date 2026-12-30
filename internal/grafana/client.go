package grafana

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"strings"
	"time"
)

type Client struct {
	base, token string
	http        *http.Client
	patience    time.Duration // left for waiting while Grafana replaces a plugin
}

// Error is an unexpected answer from Grafana.
type Error struct {
	Status  int
	Op      string
	Message string
	id      string
}

func (e *Error) Error() string {
	hint := ""
	switch e.Status {
	case 401:
		hint = " (the token was rejected)"
	case 403:
		hint = " (the service account lacks permission; managing data sources needs the Admin role in Grafana OSS)"
	}
	return fmt.Sprintf("Grafana: %s: %d %s%s", e.Op, e.Status, e.Message, hint)
}

func Status(err error) int {
	var e *Error
	if errors.As(err, &e) {
		return e.Status
	}
	return 0
}

func NewClient(base, token, caFile string) (*Client, error) {
	t := http.DefaultTransport.(*http.Transport).Clone()
	t.Proxy = nil // an ambient proxy must not see the token
	if caFile != "" {
		pem, err := os.ReadFile(caFile)
		if err != nil {
			return nil, fmt.Errorf("ca_file: %w", err)
		}
		pool := x509.NewCertPool()
		if !pool.AppendCertsFromPEM(pem) {
			return nil, errors.New("ca_file holds no certificate")
		}
		t.TLSClientConfig = &tls.Config{RootCAs: pool, MinVersion: tls.VersionTLS12}
	}
	return &Client{strings.TrimRight(base, "/"), token, &http.Client{
		Timeout: 45 * time.Second, Transport: t,
		// A redirect could carry the token elsewhere.
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}, 20 * time.Second}, nil
}

// do waits while a plugin is missing. Shortly after its first start, Grafana replaces the
// data source plugins it came with, and for some seconds every query and test fails.
func (c *Client) do(ctx context.Context, method, path string, in, out any) error {
	for {
		err := c.once(ctx, method, path, in, out)
		var e *Error
		if !errors.As(err, &e) || (e.id != "plugin.notRegistered" && e.id != "plugin.healthCheck") || c.patience <= 0 {
			return err
		}
		c.patience -= time.Second
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(time.Second):
		}
	}
}

func (c *Client) once(ctx context.Context, method, path string, in, out any) error {
	var body io.Reader
	if in != nil {
		b, err := json.Marshal(in)
		if err != nil {
			return err
		}
		body = bytes.NewReader(b)
	}
	r, err := http.NewRequestWithContext(ctx, method, c.base+path, body)
	if err != nil {
		return err
	}
	r.Header.Set("Authorization", "Bearer "+c.token)
	r.Header.Set("Content-Type", "application/json")
	res, err := c.http.Do(r)
	if err != nil {
		return err
	}
	defer res.Body.Close()
	b, err := io.ReadAll(io.LimitReader(res.Body, 64<<20))
	if err != nil {
		return err
	}
	op, _, _ := strings.Cut(method+" "+path, "?")
	if res.StatusCode/100 != 2 {
		var m struct {
			Message string `json:"message"`
			ID      string `json:"messageId"`
		}
		_ = json.Unmarshal(b, &m)
		if len(m.Message) > 300 {
			m.Message = m.Message[:300]
		}
		// Health and query endpoints describe the failure in the body.
		if out != nil {
			_ = json.Unmarshal(b, out)
		}
		return &Error{res.StatusCode, op, m.Message, m.ID}
	}
	if out == nil {
		return nil
	}
	d := json.NewDecoder(bytes.NewReader(b))
	d.UseNumber()
	if err := d.Decode(out); err != nil {
		return fmt.Errorf("Grafana: %s: unexpected answer", op)
	}
	return nil
}

func (c *Client) Version(ctx context.Context) (string, error) {
	var h struct {
		Version string `json:"version"`
	}
	return h.Version, c.do(ctx, "GET", "/api/health", nil, &h)
}

// Datasources also proves that the token works.
func (c *Client) Datasources(ctx context.Context) ([]map[string]any, error) {
	var l []map[string]any
	return l, c.do(ctx, "GET", "/api/datasources", nil, &l)
}

// Datasource, Folder and Dashboard return nil when there is none.
func (c *Client) Datasource(ctx context.Context, uid string) (map[string]any, error) {
	return c.get(ctx, "/api/datasources/uid/"+url.PathEscape(uid))
}

func (c *Client) Folder(ctx context.Context, uid string) (map[string]any, error) {
	return c.get(ctx, "/api/folders/"+url.PathEscape(uid))
}

// Dashboard returns {"dashboard": …, "meta": …}.
func (c *Client) Dashboard(ctx context.Context, uid string) (map[string]any, error) {
	return c.get(ctx, "/api/dashboards/uid/"+url.PathEscape(uid))
}

func (c *Client) get(ctx context.Context, path string) (map[string]any, error) {
	var m map[string]any
	err := c.do(ctx, "GET", path, nil, &m)
	if Status(err) == 404 {
		return nil, nil
	}
	return m, err
}

func (c *Client) CreateFolder(ctx context.Context, uid, title string) error {
	return c.do(ctx, "POST", "/api/folders", map[string]any{"uid": uid, "title": title}, nil)
}

func (c *Client) CreateDatasource(ctx context.Context, d map[string]any) error {
	return c.do(ctx, "POST", "/api/datasources", d, nil)
}

func (c *Client) UpdateDatasource(ctx context.Context, uid string, d map[string]any) error {
	return c.do(ctx, "PUT", "/api/datasources/uid/"+url.PathEscape(uid), d, nil)
}

// SaveDashboard never forces: version must be the one that was read, so an edit made
// in between is refused by Grafana (412). A new dashboard has version 0.
func (c *Client) SaveDashboard(ctx context.Context, folder string, d map[string]any, version any) error {
	b := map[string]any{}
	for k, v := range d {
		b[k] = v
	}
	if version != nil {
		b["version"] = version
	}
	return c.do(ctx, "POST", "/api/dashboards/db", map[string]any{
		"dashboard": b, "folderUid": folder, "overwrite": false, "message": "In-a-Box Toolbox"}, nil)
}

func (c *Client) DeleteDashboard(ctx context.Context, uid string) error {
	return c.do(ctx, "DELETE", "/api/dashboards/uid/"+url.PathEscape(uid), nil, nil)
}

func (c *Client) DeleteDatasource(ctx context.Context, uid string) error {
	return c.do(ctx, "DELETE", "/api/datasources/uid/"+url.PathEscape(uid), nil, nil)
}

func (c *Client) DeleteFolder(ctx context.Context, uid string) error {
	return c.do(ctx, "DELETE", "/api/folders/"+url.PathEscape(uid), nil, nil)
}

// InFolder counts everything directly in a folder: dashboards, folders and alert rules.
func (c *Client) InFolder(ctx context.Context, uid string) (int, error) {
	var n map[string]json.Number
	if err := c.do(ctx, "GET", "/api/folders/"+url.PathEscape(uid)+"/counts", nil, &n); err != nil {
		return 0, err
	}
	total := 0
	for _, v := range n {
		i, _ := v.Int64()
		total += int(i)
	}
	return total, nil
}

// Check is the result of Grafana itself trying to reach a data source.
type Check struct {
	OK      bool   `json:"ok"`
	Kind    string `json:"kind"`
	Message string `json:"message"`
}

// Health asks Grafana to test a data source. This is the network path that matters:
// Toolbox reaching a backend says nothing about Grafana reaching it.
func (c *Client) Health(ctx context.Context, uid string) (Check, error) {
	var h struct{ Status, Message string }
	err := c.do(ctx, "GET", "/api/datasources/uid/"+url.PathEscape(uid)+"/health", nil, &h)
	switch s := Status(err); {
	case err != nil && s == 0:
		return Check{}, err
	case s == 401 || s == 403:
		return Check{}, err
	case s == 404:
		return Check{Kind: "UNVERIFIED", Message: "this Grafana can't test the data source"}, nil
	}
	if strings.EqualFold(h.Status, "OK") {
		return Check{OK: true, Kind: "OK", Message: h.Message}, nil
	}
	return Check{Kind: Classify(h.Message), Message: h.Message}, nil
}

// Classify names the layer that failed, from the backend's error text.
func Classify(m string) string {
	m = strings.ToLower(m)
	has := func(s ...string) bool {
		for _, x := range s {
			if strings.Contains(m, x) {
				return true
			}
		}
		return false
	}
	switch {
	case has("no such host", "name resolution", "server misbehaving", "lookup "):
		return "DNS"
	case has("x509", "certificate", "tls:", "http response to https"):
		return "TLS"
	case has("401", "unauthorized", "password authentication failed", "authentication"):
		return "AUTHENTICATION"
	case has("403", "forbidden", "permission denied"):
		return "AUTHORISATION"
	case has("connection refused", "timeout", "deadline exceeded", "no route", "unreachable", "connection reset", "eof"):
		return "TCP"
	}
	return "HEALTH"
}

// Query runs panel queries through Grafana and returns the answer per refId.
func (c *Client) Query(ctx context.Context, from, to string, queries []any) (map[string]Result, error) {
	var out struct {
		Results map[string]struct {
			Error  string `json:"error"`
			Frames []struct {
				Schema struct {
					Fields []Field `json:"fields"`
				} `json:"schema"`
				Data struct {
					Values [][]any `json:"values"`
				} `json:"data"`
			} `json:"frames"`
		} `json:"results"`
	}
	err := c.do(ctx, "POST", "/api/ds/query", map[string]any{"from": from, "to": to, "queries": queries}, &out)
	if err != nil && len(out.Results) == 0 {
		return nil, err
	}
	res := map[string]Result{}
	for id, r := range out.Results {
		x := Result{Error: r.Error}
		for _, f := range r.Frames {
			if len(f.Data.Values) > 0 {
				x.Rows += len(f.Data.Values[0])
			}
			for i := range min(len(f.Schema.Fields), len(f.Data.Values)) {
				f.Schema.Fields[i].Values = f.Data.Values[i]
			}
			x.Frames = append(x.Frames, f.Schema.Fields)
		}
		res[id] = x
	}
	return res, nil
}

type Result struct {
	Rows   int
	Error  string
	Frames [][]Field
}

// Field is one column of an answer.
type Field struct {
	Name   string            `json:"name"`
	Type   string            `json:"type"` // number, string, time, …
	Labels map[string]string `json:"labels"`
	Values []any             `json:"-"`
}
