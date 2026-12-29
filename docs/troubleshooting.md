# Troubleshooting

## Grafana can't use a data source

`apply` and `status` name the layer that failed. The test runs in Grafana, so check from Grafana's machine, not from yours.

| Shown | Usual cause |
|---|---|
| DNS | Grafana doesn't know the name. Container names only work on a shared Docker network |
| TCP | A firewall, a port published on `127.0.0.1` only, or the product is down |
| TLS | The certificate isn't trusted (set `ca_file`), or the address is `https` and the server isn't |
| AUTHENTICATION | Wrong user or password |
| AUTHORISATION | The login works, but may not read |

The dashboards of that product are held back, and the others are added. Fix the cause and run `iab apply` again.

## Panels are empty

- **Right after an installation:** VIB's tiles need about 20 minutes, in its own Grafana too. Choose "Last 1 hour" to see data sooner.
- **TIB shows no matches:** if TIB started before VIB finished its first scan, it looks again after 6 hours. `docker restart tib-collector` makes it look now. For IIB and Authentik, it's `iib-monitor` and 15 minutes.
- **SIB's Coding Agents** needs HIB and a collector for its events, see [Getting started](getting-started.md#coding-agents-with-hib), and **Fleet Overview** needs SIB's agents on other machines.
- **OIB's Request Latency** needs one of its load tests.

Compare with the product's own Grafana. If the panel is empty there too, the cause is in the product.

## Discovery finds the wrong version, or none

It compares dashboard files, so edited dashboards match nothing. If a product is older than the catalogue, `plan` tells you which `version` to set.

## Grafana isn't ready

The first start of XIB takes a minute or more, because six Grafanas set up their databases at once. Shortly after its first start, Grafana also replaces its built-in plugins, and queries fail for some seconds. `iab` waits up to 20 seconds for that.

## SIB: Falco keeps restarting

SIB 0.6.0 doesn't start Falco on some virtual machines (`can't open BPF probe`). SIB 0.11.0 does.
