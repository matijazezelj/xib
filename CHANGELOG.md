# Changelog

## Unreleased

- `iab --version` shows the release when you build from its tag, for example `0.1.1`. Other commits show as `dev-` and the commit, and `+dirty` means there were uncommitted changes. It always said `dev` before.

## 0.1.1 - 2026-12-30

- The catalogue has SIB 0.12.0, OIB 1.6.0, VIB 0.4.0, and CIB, IIB and PIB 0.2.0. The versions they replace are still known, so `iab` recognises installations that aren't updated yet.
- SIB's *Sensor Health* dashboard is in the shared Grafana.
- PIB's tile on the overview is called *Expiring soon*. Since PIB 0.2.0 the limit depends on how long a certificate lives.
- The lab runs CIB, IIB and PIB too. It tests the dashboard upgrade from the last released Toolbox, also without `LAB_SOURCES`.
- `docs/compatibility.md` lists the versions that were tested together, and what wasn't tested.

## 0.1.0 - 2026-12-30

- The repository is now `matijazezelj/toolbox`. Old links and clones keep working. **Don't rename the folder of an existing XIB**: Docker names its volumes after it, and under a new name it would start empty. See [Renaming](docs/architecture.md#renaming).
- XIB becomes In-a-Box Toolbox, with the command `iab`. The XIB stack is unchanged.
- `iab` adds the dashboards of VIB, TIB, SIB, OIB, DEPS, CIB, IIB and PIB to an existing Grafana, on one host or several.
- `iab import xib` writes a configuration from an existing XIB. The catalogue also has the older versions XIB pins.
- The catalogue has OIB 1.5.0 and SIB 0.11.0, and still knows OIB 1.0.0 and SIB 0.6.0.
- `iab` waits while Grafana replaces its built-in plugins after the first start.
- `make backup` and `make restore` for the shared Grafana: accounts, tokens, dashboards, settings and Toolbox's record of what it created.
- `iab verify` checks at three levels: data arrives, the shared copy shows the same as the product's own Grafana, and the numbers match a contract that you give it. A server that is switched off no longer makes it wait at every panel.
- `make lab-run` tests the products together, see `tests/integration/README.md`.
