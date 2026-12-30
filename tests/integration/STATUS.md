# Integration lab: status

Resume from here. Updated after each slice.

| Slice | State |
|---|---|
| 1. Inventory, dashboard totals | Done. SIB `fix/lab-findings` 820eb0c. No similar mistake in the dashboards of the 14 repositories checked. |
| 2. Sensor health, event loss | Done. SIB 435f910, and 762fb75: a sensor on a full core that loses events is degraded even when the share looks small. |
| 3. Reproducible lab, smoke profile | Done. `make lab-run` takes about 80 seconds. With the fixes READY, with released versions NOT READY for the original mistakes. |
| 4. Detection noise, OIB ports, startup | Done. SIB 17a82aa and 375c6c8 (three exact exceptions), OIB cb88243, 65690ca, 313760f (ports, settings, clear verdict). |
| 5. Deeper `iab verify`, shared Grafana, resources | Done. Three levels in `iab verify`. One shared Grafana instead of four saved 892 to 1,331 MiB of 2,193 to 2,739 in three runs. |
| 6. HIB scenarios | Done. Healthy, not enough evidence, outage, recovery, guarded tools and privacy pass live, in integration and full. There is no offline test of HIB's answers. |
| 7. Contracts between products | Done for the integrations that exist, see below. |
| 8. Full fleet, distributed, upgrade, soak | With published versions only, on 2026-12-30: distributed READY (11 passed), full READY (73 passed, 3,349 s), both with LAB_CLOCK=tsc. Soak, 12 hours: NOT READY. VIB's own scan replaced the made-up findings (lab mistake, fixed), two shop requests got no answer (cause unknown), and OIB's demo app grows by 24 MiB an hour. |
| 10. Backup and restore | Done. SIB, TIB, OIB, DEPS, VIB and the shared Grafana in full. CIB, IIB and PIB with their own `make test-backup`. |
| 11. SIB's fleet SSH | Done, SIB e5439db. Full uses SIB's own SSH settings, and unknown or wrong host keys must be refused. |
| 9. CI, release readiness, docs, final report | Done. `lab.yml` runs smoke for every pull request, see "On GitHub's runners". |

## On GitHub's runners

Measured on 2026-12-30, on `ubuntu-latest` with 4 CPUs, 15.6 GB of memory, 86 GB of free disk, Docker 29.4.2 and Compose 5.1.3. Nothing in the lab had to change.

| Run | Result | Whole job |
|---|---|---|
| Smoke, pull request | READY | 2 min 43 s |
| Smoke, by hand | READY | 2 min 30 s |
| Smoke, with one wrong expected number (3 KEV entries, expected 4) | NOT READY, job red, only `dashboards: correctness` failed | 3 min 8 s |
| Smoke, wrong number taken out again | READY | 2 min 34 s |
| Integration, by hand | READY, upgrade and HIB skipped | 13 min 33 s |

No run failed by chance, but these are few runs on one day. Smoke's containers use about 1.2 GB.

## Decisions

- The lab is one Python program with no packages, `lab.py`, called by `make lab-*`.
- Products run from their own Compose files. VIB, TIB, SIB, OIB and others set fixed container names and
  ports, so the lab resolves the files and replaces both. It refuses what could reach another installation.
- Whatever needs a kernel or the Docker socket (Falco, VIB's scanner) runs only inside disposable VMs.
- A run deletes only what carries its label **and** is in its own state file.
- Results have one vocabulary everywhere. READY is impossible while a required check is SKIPPED or UNKNOWN: that is INCOMPLETE.
- Fixtures are made by hand. Smoke doesn't contact the internet except for image pulls.
- The smoke job has no path filter. A list of paths can miss one that matters, and a required check that is skipped blocks a pull request forever.
- Guest clocks are left alone. If a sensor loses events, the result is DEGRADED and the run is NOT READY: such a server isn't protected, whatever the reason.

## Found by the lab, and fixed on local branches

- VIB f845304 and later, CIB, IIB, PIB `fix/lab-findings`: tiles showed "No data" or old numbers after each scan, because they asked for a
  graph of the whole period and showed its last step.
- SIB 33fe1f9: Alloy in a container never sent the systemd journal, because it couldn't find it without the host's machine ID.
- OIB 4c3c733: tiles for active alerts said "No data" when there were none, and kept old ones. OIB 8ff588c: cAdvisor ran out of memory
  while measuring the disk use of 60 containers.
- SIB e5439db: the fleet deployment didn't check SSH host keys and mounted the operator's `~/.ssh` and agent. The lab had hidden this with settings of its own.
- VIB, CIB, IIB, PIB and the shared Grafana had no backup.
- VIB d94a636: the documentation promised findings in AIB. AIB has no address for them.
- SIB 29c832e: the MITRE graph searched the alert text instead of the tags, and showed 1 execution event of 1,996.

## Contracts between products

| From, to | Checked by |
|---|---|
| VIB to TIB | A CVE from VIB is known-exploited in TIB: integration, `supply chain` |
| VIB to DEPS to TIB | A real scan's packages reach DEPS, which gets KEV and EPSS from TIB: integration, `supply chain` |
| SIB to its stores | Alerts through Falcosidekick arrive once: integration, `delivery`. Real Falco: full |
| HIB to SIB | HIB emits all 12 events that SIB's dashboard and alerts read. Compared by hand on 2026-12-29, not in the lab |
| OIB to HIB | HIB asks OIB's MCP server through its guard: LIVE_AI=1 |
| SIB to HIB | Not in the lab. Tried by hand on real servers |
| VIB to AIB | Doesn't exist, AIB answers 404 |
| Toolbox to all | `iab verify` for all eight products |

## For the owner to decide

- Whether the job `lab` becomes a required check. Suggested after a week or two without a failure by chance.
- OIB's demo app leaks memory, see slice 8. Not fixed.
- HIB reports Claude Code's own skill sync as critical. Ignoring `skills/synced` would open a place to plant
  a skill unseen, so it is not changed.
- SIB reports `sshd` and `systemd` reading the shadow file as critical, a result of #112.
- SIB `collectors/config/vector.toml` has a `journald` source, but its image has no `journalctl`. Log files still arrive.
- VIB's `TRIVY_TIMEOUT` has the name of one of Trivy's own settings, with another unit. It affects only Trivy started by hand in the container.
- On a shared Docker network, common service names such as `postgres` or `metrics` can clash between products.
- NIB probably has the same slow tiles as VIB had. Not checked.

## Not covered

- Backup and restore of CIB, IIB and PIB in the lab. Each has its own `make test-backup`, which its CI runs.
- NIB, DIB, CAIB, AIB and SIB for Kubernetes have no running copy in the lab.
- SIB's VictoriaLogs stack in the lab. Its Sensor Health queries are tested in SIB.
- OIB, DEPS, CIB, IIB and PIB on servers of their own. Distributed has SIB, VIB and TIB.
- mTLS between servers and SIB, and servers without Docker (native Falco and Alloy).
- A missing product configuration as a fault. Toolbox's own tests cover invalid configurations.
- Full, distributed and soak on GitHub's runners.
- The smoke job for a pull request from a fork. It uses nothing that a fork lacks, but none has been opened yet.
