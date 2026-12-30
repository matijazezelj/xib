# Getting started

This walks through one real setup: XIB, OIB and SIB on a lab server, and `iab` on a laptop. The output and screenshots are from that machine. If your products run on the same machine as `iab`, leave out everything about SSH.

![Overview of seven products](images/overview.png)

## 1. Build iab

You need Go 1.27.

```sh
git clone https://github.com/matijazezelj/toolbox.git && cd toolbox
go build ./cmd/iab
```

For a server with another processor, for example from a Mac: `GOOS=linux GOARCH=amd64 go build ./cmd/iab`.

`./iab --version` shows what you built: a release such as `0.1.1` if you checked out its tag, otherwise `dev-` and the commit. `+dirty` means the folder had changes or new files that aren't committed, for example your own `iab.yaml`. Without Git it only says `dev`.

## 2. Write the configuration

**You run XIB:**

```sh
ssh lab.example.internal true          # the host key has to be known
iab import xib --ssh lab.example.internal --name lab \
  --dir /home/me/xib --grafana-url http://127.0.0.1:13000
```

**You don't:** run `iab init` and answer the questions, or write [the file](configuration.md) yourself.

The address in `--grafana-url` is how your laptop reaches Grafana. XIB's Grafana listens on the server's `127.0.0.1` only, so this example uses a tunnel. Keep it open while you use `iab`:

```sh
ssh -N -L 127.0.0.1:13000:127.0.0.1:3000 lab.example.internal
```

Only `iab` needs the tunnel. Grafana reads the products directly.

## 3. Give iab access to Grafana

In Grafana, open Administration, Users and access, Service accounts. Add one with the **Admin** role and create a token. Then:

```sh
mkdir -p secrets
(umask 077; cat > secrets/grafana-token)     # paste the token, Enter, Ctrl-D
```

## 4. Look, plan, apply

```console
$ iab discover
lab: reachable, Docker 29.10.1 linux/x86_64
  vib  running  version 0.0.0-501f9ad  registered as vib  high confidence
    metrics: published on loopback only (127.0.0.1:8429), other hosts can't reach it
  ...

$ iab plan
  CREATE  folder      Vulnerability Management (security-posture)   does not exist
  CREATE  datasource  security-posture / VIB / metrics              does not exist
  CREATE  dashboard   VIB — Vulnerability Overview                  does not exist
  ...
15 to create, 0 to update, 0 to import, 0 to remove, 0 conflicts

$ iab apply
  ...
tested    iab-security-posture-vib-default-metrics from Grafana: OK
Done. Check the dashboards' data with: iab verify
```

"Published on loopback only" is fine here, because XIB's Grafana shares Docker networks with the products.

## 5. Check the data

`iab verify` runs every panel's query. EMPTY means that the query works and there is nothing to show, which is normal right after an installation. FAILED needs a look.

The dashboards are in their own folders. What was there before stays, like XIB's overview here:

![Folders in Grafana](images/folders.png)

![Vulnerabilities found by VIB](images/vib.png)

![Known-exploited CVEs, matched by TIB](images/tib.png)

## 6. Add more products

OIB and SIB have Docker networks of their own. Connect Grafana to them on the server:

```sh
docker network connect oib-network xib-grafana
docker network connect sib-network xib-grafana
```

This lasts until the Grafana container is recreated, for example by `make up`. To keep it, put the networks into a `docker-compose.override.yml`.

Then add the products to `iab.yaml` and run `iab plan` and `iab apply` again:

```yaml
products:
  oib:
    host: lab
    endpoints:
      loki: {shared: "http://oib-loki:3100"}
      prometheus: {shared: "http://oib-prometheus:9090"}
      tempo: {shared: "http://oib-tempo:3200"}
      pyroscope: {shared: "http://oib-pyroscope:4040"}
  sib:
    host: lab
    endpoints:
      loki: {shared: "http://sib-loki:3100"}
      prometheus: {shared: "http://sib-prometheus:9090"}
```

![Runtime events from SIB](images/sib.png)

### Coding agents, with HIB

[HIB](https://github.com/matijazezelj/hib) runs Claude Code and Codex with approvals and an event log. SIB collects that log, and its Coding Agents dashboard shows it next to what Falco saw. The dashboard comes with SIB, so `iab` needs nothing extra. Set up the collection as [SIB describes](https://github.com/matijazezelj/sib/blob/main/docs/hib-integration.md), and turn on its Falco rules for coding agents.

![Coding agents watched by HIB and Falco](images/hib.png)

### Ports

XIB, OIB and SIB want some of the same ports. If they share a machine, set `GRAFANA_PORT`, `LOKI_PORT` and `PROMETHEUS_PORT` in the `.env` of OIB or SIB before you install them.

If something doesn't work, see [Troubleshooting](troubleshooting.md).
