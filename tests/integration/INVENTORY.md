# Repositories, 2026-12-29

Read from the local clones' default branches. "Fixed names" counts `container_name` lines, which stop a
second copy from running on the same Docker daemon unless they are overridden.

| Product | Commit | Release | Fixed names | CI | Role in the lab |
|---|---|---|---|---|---|
| SIB | 445ab69 | v0.11.0 | 13 | yes | events, alerts, sensors |
| OIB | daf895a | v1.5.0 | 21 | yes | logs, metrics, traces, MCP |
| HIB | 9809fab | v0.6.0 | 0 | yes | explains SIB and OIB data |
| VIB | 4347813 | v0.3.0 | 3 | yes | scans images |
| TIB | ba9dd05 | v0.2.1 | 4 | yes | KEV and EPSS |
| DEPS | 37a6c75 | v0.1.1 | 0 | yes | packages, asks TIB |
| AIB | 2a8de3a | v1.6.0 | 0 | yes | assets, receives VIB findings |
| CAIB | 2651677 | v0.2.1 | 0 | yes | not used yet |
| CIB | 6b547fb | none | 3 | yes | shared Grafana |
| IIB | 0c429da | none | 7 | yes | shared Grafana |
| PIB | e5ef276 | none | 4 | yes | shared Grafana |
| NIB | 701c41e | v0.1.0 | 7 | none | not used yet |
| DIB | e924440 | none | 27 | yes | not used yet |
| SIB for Kubernetes | c4c1e11 | v0.1.0 | 0 | yes | not used yet |
| MIB | b8f5862 | none | 0 | none | later reader of `results.json`, never a dependency |

AIB, CAIB and NIB had uncommitted work in their usual folders. The lab never touches those folders: it
exports a commit into its own working directory.
