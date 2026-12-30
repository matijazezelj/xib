# Architecture

```mermaid
flowchart LR
  Y[iab.yaml] --> D[desired state]
  C[catalogue: manifests and dashboards] --> D
  D --> P[plan]
  S[.iab state] --> P
  G[Grafana now] --> P
  P --> A[apply] --> V[verify]
```

## Decisions

**Go, one executable.** The catalogue is built in, so `iab` needs no clone and no network besides your hosts and Grafana. The `feat/shared-grafana` branch solves part of this in Python. Its rules are kept: namespaced UIDs, no silent replacement, no implicit removal.

**Dashboards are pinned.** Each manifest names a commit, and each dashboard has a checksum that is checked at start. To update a product, change `version` and `revision` in `catalogue/<product>/in-a-box.yaml`, then run `go run ./tools/catalogue -repos DIR` with fresh clones of the products. It refuses to finish if a product has a newer release.

**Older versions stay while they are in use.** `catalogue/<product>@<commit>` holds one. Discovery compares the installed files with every version, because new dashboards on an old product would show empty panels.

**Manifests are data.** They can't contain commands. An unknown field, data source type or path is an error.

**References are resolved, not replaced as text.** SIB and OIB both call their data sources `loki` and `prometheus`, so every reference is rewritten to a UID of that instance: panels, variables, annotations, links and Explore links. One that can't be resolved stops the plan. Library panels, exported dashboards with inputs and data source variables are refused.

**Ownership is recorded.** State keeps the hash of what Toolbox asked for and of what Grafana stored. If Grafana's copy differs later, somebody edited it, and that is a conflict.

**Grafana tests the connection.** Your laptop reaching a backend proves nothing about Grafana. After an update `iab` waits 6 seconds: Grafana 13.4.0 keeps using the previous address for 5, and a test in that time can pass for an address that no longer applies.

**Applying isn't atomic.** Each finished step is saved at once, and `apply` continues from there.

**Hosts are part of every identity** (`environment/host/product/instance`), but not of Grafana UIDs, so moving a product to another machine keeps its dashboards.

## Renaming

The product is In-a-Box Toolbox, the command is `iab`, and the repository and module path are `matijazezelj/toolbox`. They were XIB and `matijazezelj/xib`. GitHub redirects the old address.

XIB's containers, volumes, variables, `make` commands and dashboard keep their names, because running installations depend on them.

**Keep the folder name of an existing XIB.** Compose names the project after the folder, and the volumes after the project: `xib/` has `xib_xib-grafana-data`. From another folder, `make up` creates new, empty volumes. The old data is still there, but not in use. To use the new address in an existing clone:

```bash
git remote set-url origin https://github.com/matijazezelj/toolbox.git
```
