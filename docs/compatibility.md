# Compatibility

What was tested, and how. "Conversion" means the dashboards transform without an unresolved reference. It says nothing about live data.

| Product | Version | Data sources | Tested |
|---|---|---|---|
| VIB | 0.3.0 | VictoriaMetrics | Live, same data as in its own Grafana |
| TIB | 0.2.1 | VictoriaMetrics | Live, same data as in its own Grafana |
| DEPS | 0.1.1 | PostgreSQL, VictoriaMetrics | Live, same data as in its own Grafana |
| SIB | 0.6.0 | Loki, Prometheus | Live storage with made-up events, without Falco: dashboards added, no query errors. Not compared with SIB's own Grafana |
| OIB | 1.0.0 | Loki, Prometheus, Tempo, Pyroscope | Conversion |
| CIB, IIB, PIB | commits, no releases yet | VictoriaMetrics | Conversion |

Not in the catalogue: SIB with VictoriaLogs and NIB (they need a Grafana plugin), CAIB, DIB, AIB, SIB-K8s and HIB.

VIB, CIB, IIB and PIB use the `prometheus` type, but the backend must be VictoriaMetrics. So must TIB's: its queries use MetricsQL.

**Grafana:** 13.4.0, and 13.2.0 with XIB. Others are untested.

**XIB:** the last XIB commit before the Toolbox, imported into its own Grafana 13.2.0. 45 panels match the products' dashboards on XIB's data sources, 39 of them with data, most of it made up. Authentik and the products' own Grafanas weren't running. In a separate test with made-up data, all overview tiles and 54 of 59 panels had data. Import over SSH, and a full XIB with Authentik, are untested.

**Several hosts:** three Docker daemons with real SSH, in containers on one machine. Not separate machines, and not TLS between them.

**Two instances of one product:** VIB twice, but the second was only a metrics store with a few made-up values.

**Written but never run against a real service:** basic authentication, `ca_file`, and PostgreSQL over TLS.

**Product manifests:** the catalogue has its own. The `grafana-product.json` that DEPS ships is not read.

**Known behaviour:** some VIB tiles say "No data" for about 20 minutes after a fresh install, in VIB's own Grafana too. They use range queries over 7 days.
