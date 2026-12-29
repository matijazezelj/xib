# Compatibility

What was tested, and how. "Conversion" means the dashboards transform without an unresolved reference. It says nothing about live data.

| Product | Version | Data sources | Tested |
|---|---|---|---|
| VIB | 0.3.0 | VictoriaMetrics | Live, same data as in its own Grafana |
| TIB | 0.2.1 | VictoriaMetrics | Live, same data as in its own Grafana |
| DEPS | 0.1.1 | PostgreSQL, VictoriaMetrics | Live, same data as in its own Grafana |
| SIB | 0.6.0 | Loki, Prometheus | Live storage with made-up events, without Falco |
| OIB | 1.0.0 | Loki, Prometheus, Tempo, Pyroscope | Conversion |
| CIB, IIB, PIB | commits, no releases yet | VictoriaMetrics | Conversion |

Not in the catalogue: SIB with VictoriaLogs and NIB (they need a Grafana plugin), CAIB, DIB, AIB, SIB-K8s and HIB.

VIB, CIB, IIB and PIB use the `prometheus` type, but the backend must be VictoriaMetrics. So must TIB's: its queries use MetricsQL.

**Grafana:** 13.4.0. Others are untested.

**Several hosts:** three Docker daemons with real SSH, in containers on one machine. Not separate machines, and not TLS between them.

**Known behaviour:** some VIB tiles say "No data" for about 20 minutes after a fresh install, in VIB's own Grafana too. They use range queries over 7 days.
