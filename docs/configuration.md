# Configuration

`iab init` writes this file, and every command reads it. Unknown and duplicate keys are errors.

```yaml
schema_version: 1
environment:
  name: production        # one per trust boundary
hosts:                    # leave out for a single machine
  security-01:
    transport: ssh        # ssh, local or external (never contacted)
    ssh_host: security-01 # alias from ~/.ssh/config, or user@address
    groups: [security]
  monitoring-01:
    transport: external
infrastructure:
  grafana:
    host: monitoring-01
    mode: external
    url: https://grafana.example.internal
    token_file: secrets/grafana-token
    ca_file: ca.pem       # for a private certificate authority
products:
  vib:
    host: security-01
    endpoints:
      metrics:
        shared: https://vib-metrics.example.internal
  vib-lab:                # a second VIB
    product: vib
    instance: lab
    host: security-01
    endpoints:
      metrics:
        shared: http://vib-lab.example.internal:8429
  deps:
    host: security-01
    endpoints:
      inventory:
        shared: db.example.internal:5432
        user: deps_report # read-only role
        password_file: secrets/deps-report
        sslmode: verify-full
      metrics:
        shared: http://deps.example.internal:8428
```

`iab info PRODUCT` lists the endpoints of a product. Dashboards of an endpoint you leave out are skipped, and the plan says so. `version` picks an older version from the catalogue, if you don't run the newest. Paths are relative to the file.

## Secrets

The file holds paths, never values. A secret file that others can read is refused. A web endpoint can have `user` and `password_file` for basic authentication. Passwords go to Grafana and nowhere else: plans, state, backups and the audit log don't contain them. The state holds a keyed fingerprint, to notice a changed password.

## Commands

| Command | What it does |
|---|---|
| `init` | Asks questions and writes the file. `--plain` works line by line |
| `import xib` | Writes the file from an existing XIB. `--dir`, `--ssh`, `--grafana-url` |
| `validate` | Checks the file without contacting anything |
| `list`, `info PRODUCT` | Show the catalogue |
| `discover` | Looks for products. `--host`, `--group`, `--trust HOST` for a replaced machine |
| `plan` | Shows every change. `--out FILE` saves it |
| `apply` | Makes the changes. `--plan FILE` only if that plan is still exact, `--dry-run`, `--yes` |
| `status` | Hosts, products, and Grafana's connection to each |
| `verify` | Runs every panel's query through Grafana. EMPTY means a valid query without data. `--level` and `--contract` check deeper, see below |
| `completion` | Shell completion |

All take `--config`, `--environment` (refuses a file for another environment), `--json` and `--non-interactive`. Diagnostics go to standard error.

`plan` and `apply` also take `--remove`, to remove what is no longer in the file, and `--overwrite UID`, to replace one resource that was changed outside Toolbox.

## Deeper verification

Plain `iab verify` shows that every query runs. That doesn't prove the numbers are right. `iab verify --level LEVEL` goes further, and each level includes the ones before it:

| Level | Question |
|---|---|
| `connectivity` | Does every data source answer, and does every panel return data? |
| `parity` | Does the shared Grafana show the same as the product's own Grafana, over the same period? |
| `correctness` | Does a panel show the number you know to be right? |

`correctness` applies the panel's own reducer, so it notices a correct query that the panel then adds up wrongly. It doesn't apply transformations.

The expected values come from a file you pass with `--contract`:

```yaml
schema_version: 1
empty:                  # panels that may have no data, and why
  - {product: sib, dashboard: sib-mitre-attack, panel: Exfiltration, reason: no such event was made}
varies:                 # panels that differ between two queries, left out of parity
  - {product: oib, dashboard: oib-logs, panel: Live, reason: shows the newest lines}
standalone:             # the products' own Grafanas, for parity
  sib: {url: "http://127.0.0.1:3000", token_file: secrets/sib-grafana}
checks:
  - {product: sib, dashboard: sib-security-overview, panel: Total Events, from: now-1h, value: 600}
  - {product: vib, dashboard: vib-overview, panel: By severity, values: {CRITICAL: 2, HIGH: 5}, tolerance: 0}
```

`dashboard` is the UID in the product's own files. A check has one of `value` (the one number shown), `values` (by label) or `rows`, and can set `from`, `to` and `vars`. A check that names a panel that doesn't exist fails.

Results are PASS, FAIL, EMPTY_EXPECTED, EMPTY_UNEXPECTED, DEGRADED (a data source took over 5 seconds), UNKNOWN, SKIPPED and NOT_APPLICABLE. Without a contract, an empty panel is UNKNOWN. FAIL or EMPTY_UNEXPECTED gives exit code 4. DEGRADED, UNKNOWN or SKIPPED gives 7. `--json` prints totals per product and dashboard, and every check with its period.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Done |
| 1 | Something didn't work, nothing was changed |
| 2 | Configuration or usage |
| 3 | Conflicts need a decision |
| 4 | Some changes weren't made, or a check failed |
| 5 | Confirmation is missing |
| 6 | The saved plan is out of date |
| 7 | `verify --level`: nothing failed, but something could not be checked |

## Files

`.iab/<environment>/` next to the file holds `state.json` (what Toolbox created), `audit.jsonl` (every change) and `backups/` (definitions before they were replaced). Keep it out of Git. If it is lost, resources with the same content are offered as IMPORT. Data sources with a password become conflicts, because Grafana doesn't give the password back.

A lock stops two `iab` processes on one machine. It doesn't stop two people on two machines. Grafana refuses a dashboard save based on an old version, but data sources have no such protection.

## Backing up the shared Grafana

One Grafana for all products is also one thing to lose.

```bash
make backup                                    # writes backups/grafana-<time>
make restore BACKUP=backups/grafana-<time>
```

The backup holds Grafana's database with its accounts, tokens and dashboards, plus `.env`, `iab.yaml`, `iab.lock`, `secrets/` and `.iab/` from this folder. Grafana stops for a few seconds. For a Grafana in another container, set `GRAFANA_CONTAINER=name`. If it keeps its data in PostgreSQL or MySQL, back up that database instead.

- **It contains secrets.** Only your user can read it. Encrypt it before you copy it to another machine.
- A damaged backup is refused before anything changes. An existing `.env`, `iab.yaml`, `iab.lock` or `secrets/` is never overwritten: if yours differs, the restore stops.
- `.iab/` goes back together with the database. Yours is kept as `.iab.before-<time>`.
- The products' data isn't in it. Each product has its own `make backup`.
