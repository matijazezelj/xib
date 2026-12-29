# Several hosts

Toolbox has two views of a host, and keeps them apart:

- **Management:** how `iab` looks at the machine, over SSH. Only `discover` and `status` use it.
- **Service:** the address Grafana uses to read a product's data, `endpoints.*.shared`.

```mermaid
flowchart LR
  T[iab on your laptop] -. SSH, read-only .-> A[security-01: SIB]
  T -. SSH, read-only .-> B[security-02: VIB, TIB]
  T -- Grafana API --> G[monitoring-01: Grafana]
  G -- queries --> A
  G -- queries --> B
```

After `apply`, only the two query arrows matter. No tunnel and no agent is left behind.

## SSH

Toolbox calls the `ssh` program, so `~/.ssh/config`, the agent, certificates, hardware keys and jump hosts work as usual. It always sets strict host key checking, no agent forwarding and no password prompts. The host key must be known already.

The login needs permission to use Docker. That amounts to root on most machines, so use a separate account. Toolbox can run only a fixed set of commands: `uname`, `docker info`, `docker compose version`, `docker ps` with chosen fields, `sha256sum` on the dashboard files, and for `import xib` a `grep` for the address and port in XIB's `.env`. It never reads container environments. Compose projects it doesn't recognise are counted, not named.

## Connections

`apply` creates a data source, asks Grafana to test it, and adds its dashboards only if that works. A failure names the layer: DNS, TCP, TLS, AUTHENTICATION, AUTHORISATION or HEALTH.

If `discover` says a port is published on loopback only, other machines can't reach it. Open a path you trust: a private network address in the product's `BIND_ADDR`, a VPN, or a reverse proxy with TLS and a password. VictoriaMetrics, Prometheus and Loki have no login of their own, so never publish them openly.

## When a host doesn't answer

Its products are shown as stale, with the time they were last seen. Grafana keeps working, and nothing is removed. If a different Docker installation answers, Toolbox says so and keeps the old record until you run `iab discover --trust HOST`.

## Trust boundaries

Use one environment per trust boundary, each with its own Grafana or organisation. Folder permissions don't isolate data: in Grafana OSS, anyone who can query a data source can read everything in it.
