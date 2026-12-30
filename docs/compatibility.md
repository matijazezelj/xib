# Compatibility

What was tested, and how. "Conversion" means the dashboards transform without an unresolved reference. It says nothing about live data.

## Toolbox 0.1.1

These versions were tested together on 2026-12-30, on one Ubuntu 24.04 server (x86-64, Docker 29.10, Compose 5.8) with Grafana 13.4.0. Everything came from GitHub as published, with no local sources. The commits are those of the release tags.

| Product | Version | Commit | Data sources | Same as its own Grafana | Known numbers checked | Upgrade from Toolbox 0.1.0 | Backup and restore | On a server of its own |
|---|---|---|---|---|---|---|---|---|
| SIB | 0.12.0 | 53d7f9f | Loki, Prometheus | **Not compared** | 57 | Yes | Yes | Yes |
| OIB | 1.6.0 | cb1419f | Loki, Prometheus, Tempo, Pyroscope | Yes, 61 checks | Status tiles and orders, checked separately | Yes | Yes | Not tested |
| VIB | 0.4.0 | 1f2277a | VictoriaMetrics | Yes, 11 | 5 | Yes | Yes | Yes, together with TIB |
| TIB | 0.2.1 | ba9dd05 | VictoriaMetrics | Yes, 21 | 4 | No new version | Yes | Yes, together with VIB |
| DEPS | 0.1.1 | acaddc1 | PostgreSQL, VictoriaMetrics | **Not compared** | 8 | No new version | Yes | Not tested |
| CIB | 0.2.0 | b0a3f90 | VictoriaMetrics | Yes, 9 | 3 | Yes | Own test | Not tested |
| IIB | 0.2.0 | af9fd48 | VictoriaMetrics | Yes, 11 | 2 | Yes | Own test | Not tested |
| PIB | 0.2.0 | b6fca51 | VictoriaMetrics | Yes, 8 | 5 | Yes | Own test | Not tested |
| Shared Grafana | 13.4.0 | | | | | Yes | Yes | Yes |

"Own test" is the product's `make test-backup` at the release tag, on a Mac, not in the lab.

| Run | Result | What it covers |
|---|---|---|
| `full` | READY: 73 passed, 6 skipped | All eight products, faults, restarts, upgrade, backups, and SIB's sensors on three virtual machines |
| `distributed` | READY: 11 passed | SIB, VIB with TIB, and the shared Grafana on three virtual machines. One machine lost and back |
| `soak`, 12 hours | **NOT READY** | On the state before the releases, not on these versions. See below |

The upgrade is to these dashboards from those of Toolbox 0.1.0, with the products already updated. Before it, 30 numbers were wrong, after it none. **So update Toolbox together with the products.** `iab` itself is the same as in 0.1.0, only its catalogue changed.

**What this doesn't show:**

- SIB's and DEPS' dashboards weren't compared with their own Grafanas, because the lab doesn't start those two. All their panels answered, and the known numbers were right. The first version of this page said that all eight were compared. That was wrong. With Toolbox 0.1.0 they were compared by hand.
- The six skipped checks ask a real model through HIB. HIB was not tested with these versions.
- The virtual machines ran with `LAB_CLOCK=tsc`, a setting for the lab's nested virtualisation. Without it Falco loses events there, and such a server is reported as degraded.
- The 12-hour run failed on two counts. VIB's own scan replaced the lab's made-up findings, which was the lab's mistake. And two of the requests to OIB's demo app got no answer, for a reason that isn't known. The demo app's memory also grew by about 24 MiB an hour until it reached its limit of 256 MiB. No alert was lost, no container restarted, and Tempo's memory didn't grow.
- XIB still pins older commits of VIB, TIB, CIB, IIB and PIB. `iab` recognises them.
- SIB with VictoriaLogs, ARM servers, and other versions of Grafana.

### Older versions

`iab` still recognises these, so an installation can be updated later. They were tested with Toolbox 0.1.0, not again.

| Product | Version | Tested |
|---|---|---|
| VIB, OIB, SIB | 0.3.0, 1.5.0, 0.11.0 | Live, same data as in their own Grafanas |
| VIB, TIB, CIB, IIB, PIB | the commits XIB pins | Live in XIB, same data as in their own Grafanas |
| OIB, SIB | 1.0.0, 0.6.0 | OIB: conversion. SIB: made-up events |

## Limits and earlier tests

Not in the catalogue: SIB with VictoriaLogs and NIB (they need a Grafana plugin), CAIB, DIB, AIB, SIB-K8s and HIB.

VIB, CIB, IIB and PIB use the `prometheus` type, but the backend must be VictoriaMetrics. So must TIB's: its queries use MetricsQL.

**Grafana:** 13.4.0, and 13.2.0 with XIB (Toolbox 0.1.0). Others are untested.

**First test, with Toolbox 0.1.0:** everything on one Ubuntu 24.04 server (x86-64) with XIB, OIB and SIB, and `iab` on a Mac, over SSH. All 173 panels of the seven products return the same as in the products' own Grafanas, 135 of them with data. The others are empty in both, mostly because they need HIB (tested later, see below), SIB's agents or a load test. XIB ran complete with Authentik. Its overview and containers were the same afterwards.

**HIB 0.6.0:** real Claude Code sessions on the same server, collected by SIB. All 17 panels of SIB's Coding Agents dashboard had data. HIB's sandbox didn't run, because Ubuntu 24.04 blocks it by default. HIB has no entry of its own in the catalogue, its data is in SIB.

**Several hosts:** a separate server over SSH, and three Docker daemons in containers on one machine. A Grafana that reads products on another machine was tested through an SSH tunnel only, not directly over a network.

**TLS and passwords:** VictoriaMetrics behind a proxy with TLS and basic authentication, PostgreSQL with `verify-full` (the connection only, with an empty database), and Grafana itself behind TLS, all with a private certificate authority. Wrong passwords and an unknown authority were reported as such. Through an SSH tunnel.

**Two instances of one product:** VIB twice, but the second was only a metrics store with a few made-up values.

**Product manifests:** the catalogue has its own. The `grafana-product.json` that DEPS ships is not read.

**Known behaviour:** some VIB tiles say "No data" for about 20 minutes after a fresh install, in VIB's own Grafana too. They use range queries over 7 days.
