# Compatibility

What was tested, and how. "Conversion" means the dashboards transform without an unresolved reference. It says nothing about live data.

| Product | Version | Data sources | Tested |
|---|---|---|---|
| VIB | 0.3.0 | VictoriaMetrics | Live, same data as in its own Grafana |
| TIB | 0.2.1 | VictoriaMetrics | Live, same data as in its own Grafana |
| DEPS | 0.1.1 | PostgreSQL, VictoriaMetrics | Live, same data as in its own Grafana |
| OIB | 1.5.0 | Loki, Prometheus, Tempo, Pyroscope | Live, same data as in its own Grafana |
| SIB | 0.11.0 | Loki, Prometheus | Live with Falco, same data as in its own Grafana |
| VIB, TIB, CIB, IIB, PIB | the commits XIB pins | VictoriaMetrics | Live in XIB, same data as in their own Grafanas |
| CIB, PIB | newer commits | VictoriaMetrics | CIB's dashboard is the same file. PIB: conversion |
| OIB, SIB | 1.0.0, 0.6.0 | | OIB: conversion. SIB: made-up events |

Not in the catalogue: SIB with VictoriaLogs and NIB (they need a Grafana plugin), CAIB, DIB, AIB, SIB-K8s and HIB.

VIB, CIB, IIB and PIB use the `prometheus` type, but the backend must be VictoriaMetrics. So must TIB's: its queries use MetricsQL.

**Grafana:** 13.4.0, and 13.2.0 with XIB. Others are untested.

**Lab test:** everything on one Ubuntu 24.04 server (x86-64) with XIB, OIB and SIB, and `iab` on a Mac, over SSH. All 173 panels of the seven products return the same as in the products' own Grafanas, 135 of them with data. The others are empty in both, mostly because they need HIB (tested later, see below), SIB's agents or a load test. XIB ran complete with Authentik. Its overview and containers were the same afterwards.

**HIB 0.6.0:** real Claude Code sessions on the same server, collected by SIB. All 17 panels of SIB's Coding Agents dashboard had data. HIB's sandbox didn't run, because Ubuntu 24.04 blocks it by default. HIB has no entry of its own in the catalogue, its data is in SIB.

**Several hosts:** a separate server over SSH, and three Docker daemons in containers on one machine. A Grafana that reads products on another machine was tested through an SSH tunnel only, not directly over a network.

**TLS and passwords:** VictoriaMetrics behind a proxy with TLS and basic authentication, PostgreSQL with `verify-full` (the connection only, with an empty database), and Grafana itself behind TLS, all with a private certificate authority. Wrong passwords and an unknown authority were reported as such. Through an SSH tunnel.

**Two instances of one product:** VIB twice, but the second was only a metrics store with a few made-up values.

**Product manifests:** the catalogue has its own. The `grafana-product.json` that DEPS ships is not read.

**Known behaviour:** some VIB tiles say "No data" for about 20 minutes after a fresh install, in VIB's own Grafana too. They use range queries over 7 days.
