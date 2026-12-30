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
| NOT READY | A required check failed, or its subject works only in part (DEGRADED) | 1 |
| INCOMPLETE | Nothing failed, but a required check didn't run or couldn't be judged (SKIPPED, UNKNOWN) | 3 |

`make` turns every exit code but 0 into 2.

## Profiles

| Profile | Needs | Covers |
|---|---|---|
| `smoke` | Docker with 3 GB of memory, Go | SIB's storage, VIB's storage and TIB with made-up data. Dashboards, their numbers, parity with the products' own Grafanas, stale feed, outage and recovery, changed dashboards, removal of a product |

| `integration` | About 20 minutes, 8 GB | Everything in smoke. OIB and its demo shop with real requests, logs and traces, DEPS, a real VIB scan whose packages reach DEPS and TIB. A stopped Redis, restarts of every store, lost and repeated alerts, sensor states, an apply that is killed halfway, a wrong token, an upgrade from the released dashboards, and one shared Grafana compared with one per product |
| `full` | Linux with `/dev/kvm`, 24 GB, a user with ID 1000 | Everything in integration, plus backup and restore of the products and the shared Grafana, and three virtual machines with real Falco and Alloy, installed by SIB's own playbook |
| `distributed` | Linux with `/dev/kvm`, 16 GB | SIB, VIB with TIB, and Grafana with Toolbox on three servers. One server is switched off and comes back |
| `soak` | As integration | Steady traffic: `make lab-soak DURATION=2h`. Looks for lost data, restarts and growing memory |

A pass says something only about its own profile. `lab-doctor` refuses what isn't there.

### Options

| Variable | Effect |
|---|---|
| `KEEP_LAB=1` | Leaves the lab running and prints its addresses |
| `LAB_SOURCES` | Tests local commits, see below |
| `LIVE_AI=1` | HIB explains a healthy stack, a stopped Redis, the recovery, and a question that the data can't answer. It needs `hib` and a login for Claude, and costs money. Without it, AI is not tested, and the report says so |
| `LAB_CLOCK=tsc` | Starts the virtual machines with `tsc=reliable clocksource=tsc` |

**`LAB_CLOCK`**: in a virtual machine inside another one, reading the clock can become a system call. Falco then records its own clock reads, uses a full core and loses events. The lab reports this as DEGRADED, so the run ends NOT READY. The option avoids it. It tells the guest to trust the processor's clock unchecked, so it is meant for these disposable machines and is never a recommendation for real ones.

## On GitHub

`.github/workflows/lab.yml` runs `smoke` for every pull request to `master`, also from forks, where GitHub may ask a maintainer to approve the run first. It takes two to three minutes. It uses the released products from the catalogue, GitHub's own runners, no secrets, and read-only permissions.

There is no path filter, so no change can skip the lab by mistake.

If the job is red, its log names the check that failed. The full report is in the run's artifact `lab-smoke`, kept for 14 days. A download from GitHub or an image registry that fails also makes it red: then the check `run` failed, or `lab-doctor` did.

To run `smoke` or `integration` by hand: Actions, Integration lab, Run workflow. `integration` takes about 14 minutes there. It skips the upgrade from the released dashboards, because the checkout has no release tags. `full` and `distributed` don't run on GitHub.

## Step by step

`make lab-up`, `lab-seed`, `lab-test`, `lab-report` and `lab-down` do the parts of `lab-run`. `lab-test` can be repeated. `make lab-clean` removes every run that is left, also after a crash.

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
- Networks are /24s from `10.213.0.0/16`, or from the range in `LAB_SUBNETS`. The lab skips what Docker, this machine's routes or an open connection already use. Docker's own choice can cover your network when many exist, and then the machine stops answering you.
- A resource is removed only if it has the run's label and is in the run's own records.
- Before and after a run, the lab compares all other containers, volumes and networks. A difference fails the run, also when somebody else made it.
- Passwords are made for each run. Artifacts are masked, then searched for them.
- Whatever needs a kernel or privileges (Falco, Alloy) runs only inside the lab's own virtual machines.
- The suspicious commands of the detection test do nothing: they name addresses, folders and modules that don't exist.
- It contacts GitHub and image registries. Threat feeds are made up and served locally.

## Backup and restore

The full profile runs each product's own `make backup` and `make restore`. It offers a damaged file first, which must change nothing. Then it deletes the volumes, checks that the data is really gone, restores, and compares the answers for one fixed moment with those from before.

These commands use fixed names such as `oib-loki`. While they run, `shim.py` takes the place of `docker`: it puts in the names of this run, and refuses every call it doesn't know. A refused call fails the test, so a change in a product's backup command may need a change there.

The shared Grafana goes through Toolbox's `make backup`. Afterwards its dashboards, data sources and a person's login must be back, and `iab plan` must have nothing to do.

Not covered: CIB, IIB and PIB, which the lab doesn't run. Each has its own `make test-backup`. The lab doesn't run SIB's own Grafana, so a volume with one known file stands in for it.

## Files

| File | Purpose |
|---|---|
| `lab.py` | Commands, order of the steps, cleanup |
| `dock.py` | Isolation and removal |
| `stack.py` | Fetching and starting products, faults |
| `seed.py` | Made-up data, and the expected numbers counted from it |
| `fakes.py` | A stand-in for Falco's metrics, and one for the Docker API with a few made-up images |
| `fleet.py`, `vm/` | Virtual machines, real sensors, detection tests, interruptions |
| `distributed.py` | Products on separate servers |
| `backup.py`, `shim.py` | Backup and restore, see below |
| `ai.py` | The scenarios with a live HIB |
| `checks.py` | The checks of each profile, and which are required |
| `report.py` | Artifacts, masking, decision |
| `test_lab.py` | Tests of the lab itself, without Docker: `make lab-self-test` |

Pictures of the dashboards are in `screenshots/`. They are for people. No check depends on them.

Expected numbers must come from `seed.py` or another source outside the product, never from the query that is being tested.

`results.json`, `environment.json`, `versions.json` and `resource-usage.json` have a `schema_version`, so that other tools can read them.
