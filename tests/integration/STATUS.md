# Integration lab: status

Resume from here. Updated after each slice. Nothing on these branches has been pushed.

| Slice | State |
|---|---|
| 1. Inventory, dashboard totals | Done. SIB `fix/lab-findings` 820eb0c. No similar mistake in the dashboards of the 14 repositories checked. |
| 2. Sensor health, event loss | Done. SIB 435f910. Seen live: degraded, unavailable, alert after 10 minutes. Recovery check in progress. |
| 3. Reproducible lab, smoke profile | In progress |
| 4. Detection noise, OIB ports, startup | Partly done. SIB 17a82aa (three exact exceptions), OIB cb88243 (ports, settings). |
| 5. Deeper `iab verify`, shared Grafana, resources | Not started |
| 6. HIB scenarios | Partly done. OIB verdict line and recovery question written, live run not finished. |
| 7. Contracts between products | Not started |
| 8. Full fleet, distributed, upgrade, soak | Not started |
| 9. CI, release readiness, docs, final report | Not started |

## Decisions

- The lab is one Python program with no packages, `lab.py`, called by `make lab-*`.
- Products run from their own Compose files. VIB, TIB, SIB, OIB and others set fixed container names and
  ports, so each run adds an override that removes both. Without it, a run could collide with an installation.
- Whatever needs a kernel or the Docker socket (Falco, VIB's scanner) runs only inside disposable VMs.
- A run deletes only what carries its label **and** is in its own state file.
- Results have one vocabulary everywhere. READY is impossible while a required check is SKIPPED or UNKNOWN: that is INCOMPLETE.
- Fixtures are made by hand. Smoke doesn't contact the internet except for image pulls.
- Guest clocks are left alone. If a sensor loses events, the result is DEGRADED.

## For the owner to decide

- HIB reports Claude Code's own skill sync as critical. Ignoring `skills/synced` would open a place to plant
  a skill unseen, so it is not changed.
- SIB reports `sshd` and `systemd` reading the shadow file as critical, a result of #112.
