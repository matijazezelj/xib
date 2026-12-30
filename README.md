# In-a-Box Toolbox

One Grafana for the In-a-Box products you already run, on one machine or several.

`iab` finds the products on the hosts you list, adds their dashboards to your Grafana, and checks that the panels return data. It runs when you call it. Nothing depends on it afterwards.

> This repository was XIB, Security in a Box. That stack still works the same way, see [Security Posture](docs/security-posture.md). The repository keeps its name for now.

![Overview of seven products](docs/images/overview.png)

**Status: early.** `iab` works with products and a Grafana that exist already. It can't install products or run its own Grafana yet. See [what is tested](docs/compatibility.md).

## Try it

You need Go 1.27, a Grafana, and at least one of VIB, TIB, SIB, OIB, DEPS, CIB, IIB or PIB.

```sh
go build ./cmd/iab
./iab init        # asks what runs where, writes iab.yaml
./iab discover    # looks for the products, read-only
./iab plan        # shows every change
./iab apply       # asks, then makes the changes
./iab verify      # runs each panel's query through Grafana
```

Grafana needs a service account token in a file only you can read (`chmod 600`). In Grafana OSS the account needs the Admin role, because only that role may manage data sources.

Already running XIB? `./iab import xib --dir ~/xib` writes the configuration for you, see [Security Posture](docs/security-posture.md#use-it-with-iab).

A minimal `iab.yaml`:

```yaml
schema_version: 1
environment:
  name: homelab
infrastructure:
  grafana:
    mode: external
    url: https://grafana.example.internal
    token_file: secrets/grafana-token
products:
  vib:
    endpoints:
      metrics:
        shared: http://vib.example.internal:8429
```

`shared` is the address **Grafana** uses, not the one your laptop uses. VIB, TIB and the others publish their metrics on `127.0.0.1` only, so a Grafana on another machine can't reach them until you open a path. `iab` tells you, but never opens a port itself.

## What it won't do

- Change without a plan and a confirmation.
- Touch a product, its containers, its volumes or its own Grafana.
- Replace something it didn't create, or that someone edited, unless you name it.
- Remove anything unless you pass `--remove`.
- Show a missing value as 0.
- Send telemetry, or listen on a port.

## Documentation

- [Getting started, step by step](docs/getting-started.md)
- [Configuration, commands and exit codes](docs/configuration.md)
- [Several hosts](docs/multi-host.md)
- [Architecture and decisions](docs/architecture.md)
- [Compatibility and what is tested](docs/compatibility.md)
- [Troubleshooting](docs/troubleshooting.md)
- [Security Posture (XIB)](docs/security-posture.md)

## License

MIT, see [LICENSING.md](LICENSING.md).
