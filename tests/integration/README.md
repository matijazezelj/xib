# Integration lab

Starts real In-a-Box products next to each other, feeds them data with known answers, and checks that the shared Grafana shows those answers. Then it breaks things on purpose, to prove that the checks notice.

```bash
make lab-doctor PROFILE=smoke   # can this machine run it?
make lab-run PROFILE=smoke      # start, seed, test, report, remove
```

The report is in `artifacts/lab/<run>/report.md`. It ends in one of three decisions, and only for the profile that ran:

| Decision | Meaning | Exit code of `lab.py` |
|---|---|---|
| READY | Every required check passed | 0 |
| NOT READY | A check failed | 1 |
| INCOMPLETE | Nothing failed, but a required check didn't run or couldn't tell | 3 |

`make` turns every exit code but 0 into 2.

## Profiles

| Profile | Needs | Covers |
|---|---|---|
| `smoke` | Docker with 3 GB of memory, Go | SIB's storage, VIB's storage and TIB with made-up data. Dashboards, their numbers, parity with the products' own Grafanas, stale feed, outage and recovery, changed dashboards, removal of a product |

Other profiles are planned, see [STATUS.md](STATUS.md). `lab-doctor` refuses what isn't there.

## Step by step

`make lab-up`, `lab-seed`, `lab-test`, `lab-report` and `lab-down` do the parts of `lab-run`. `lab-test` can be repeated. `KEEP_LAB=1 make lab-run` leaves the lab running and prints its addresses. `make lab-clean` removes every run that is left, also after a crash.

## Testing a change before its release

By default the lab tests the versions in Toolbox's catalogue. `LAB_SOURCES` replaces some with a local commit:

```bash
LAB_SOURCES="sib=../sib@my-branch vib=../vib@HEAD" make lab-run
```

Toolbox is then built with the dashboards of those commits. Only commits are tested, never uncommitted files. Clones are looked for in the folder above this repository, or in `LAB_REPOS`, and otherwise fetched from GitHub.

## What it can and can't touch

- Each run has an ID, its own Compose projects, networks, volumes, images and working folder in `.lab/`.
- Products run from their own Compose files, with fixed names, ports and shared networks replaced. The lab refuses a service that wants the Docker socket, privileges, host namespaces, devices, or a folder outside the run.
- Ports are chosen by Docker, on 127.0.0.1 only.
- A resource is removed only if it has the run's label and is in the run's own records.
- Before and after a run, the lab compares all other containers, volumes and networks. A difference fails the run, also when somebody else made it.
- Passwords are made for each run. Artifacts are masked, then searched for them.
- It contacts GitHub and image registries. Threat feeds are made up and served locally.

## Files

| File | Purpose |
|---|---|
| `lab.py` | Commands, order of the steps, cleanup |
| `dock.py` | Isolation and removal |
| `stack.py` | Fetching and starting products, faults |
| `seed.py` | Made-up data, and the expected numbers counted from it |
| `checks.py` | The checks of each profile, and which are required |
| `report.py` | Artifacts, masking, decision |
| `test_lab.py` | Tests of the lab itself, without Docker: `make lab-self-test` |

Expected numbers must come from `seed.py` or another source outside the product, never from the query that is being tested.

`results.json`, `environment.json`, `versions.json` and `resource-usage.json` have a `schema_version`, so that other tools can read them.
