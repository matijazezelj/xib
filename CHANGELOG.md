# Changelog

## Unreleased

- XIB becomes In-a-Box Toolbox, with the command `iab`. The XIB stack is unchanged.
- `iab` adds the dashboards of VIB, TIB, SIB, OIB, DEPS, CIB, IIB and PIB to an existing Grafana, on one host or several.
- `iab import xib` writes a configuration from an existing XIB. The catalogue also has the older versions XIB pins.
- The catalogue has OIB 1.5.0 and SIB 0.11.0, and still knows OIB 1.0.0 and SIB 0.6.0.
- `iab` waits while Grafana replaces its built-in plugins after the first start.
- `make backup` and `make restore` for the shared Grafana: accounts, tokens, dashboards, settings and Toolbox's record of what it created.
- `iab verify` checks at three levels: data arrives, the shared copy shows the same as the product's own Grafana, and the numbers match a contract that you give it. A server that is switched off no longer makes it wait at every panel.
- `make lab-run` tests the products together, see `tests/integration/README.md`.
