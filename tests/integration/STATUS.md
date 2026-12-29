# Integration lab: status

Resume from here. Updated after each slice. Nothing on these branches has been pushed.

| Slice | State |
|---|---|
| 1. Inventory, dashboard totals | Done. SIB `fix/lab-findings` 820eb0c. No similar mistake in the dashboards of the 14 repositories checked. |
| 2. Sensor health, event loss | Done. SIB 435f910. Seen live: degraded, unavailable, alert after 10 minutes, and recovery. |
| 3. Reproducible lab, smoke profile | Done. `make lab-run` takes about 80 seconds. With the fixes READY, with released versions NOT READY for the original mistakes. |
| 4. Detection noise, OIB ports, startup | Partly done. SIB 17a82aa (three exact exceptions), OIB cb88243 (ports, settings). |
| 5. Deeper `iab verify`, shared Grafana, resources | Partly done. Three levels in `iab verify`. Resource comparison and shared-only mode are open. |
| 6. HIB scenarios | Partly done. Healthy, outage and recovery pass live, 12 of 12. Insufficient evidence and offline tests are open. |
| 7. Contracts between products | Not started |
| 8. Full fleet, distributed, upgrade, soak | Not started |
| 9. CI, release readiness, docs, final report | Not started |

## Decisions

- The lab is one Python program with no packages, `lab.py`, called by `make lab-*`.
- Products run from their own Compose files. VIB, TIB, SIB, OIB and others set fixed container names and
  ports, so the lab resolves the files and replaces both. It refuses what could reach another installation.
- Whatever needs a kernel or the Docker socket (Falco, VIB's scanner) runs only inside disposable VMs.
- A run deletes only what carries its label **and** is in its own state file.
- Results have one vocabulary everywhere. READY is impossible while a required check is SKIPPED or UNKNOWN: that is INCOMPLETE.
- Fixtures are made by hand. Smoke doesn't contact the internet except for image pulls.
- Guest clocks are left alone. If a sensor loses events, the result is DEGRADED.

## Found by the lab, and fixed on local branches

- VIB f845304 and later, CIB, IIB, PIB `fix/lab-findings`: tiles showed "No data" or old numbers after each scan, because they asked for a
  graph of the whole period and showed its last step.
- SIB 29c832e: the MITRE graph searched the alert text instead of the tags, and showed 1 execution event of 1,996.

## For the owner to decide

- HIB reports Claude Code's own skill sync as critical. Ignoring `skills/synced` would open a place to plant
  a skill unseen, so it is not changed.
- SIB reports `sshd` and `systemd` reading the shadow file as critical, a result of #112.
