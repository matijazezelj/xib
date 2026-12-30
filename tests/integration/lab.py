#!/usr/bin/env python3
"""The In-a-Box integration lab. See README.md, or: make lab-doctor

Everything a run creates carries its ID and is written to .lab/<run>/state.json first, so it can be
removed after a crash too. Nothing else is ever stopped, changed or deleted.
"""

import argparse
import itertools
import json
import os
import platform
import re
import secrets
import shutil
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
import checks  # noqa: E402
import dock  # noqa: E402
import report  # noqa: E402
import stack  # noqa: E402

LAB = Path(os.getenv("LAB_DIR", ROOT / ".lab"))
ARTIFACTS = Path(os.getenv("LAB_ARTIFACTS", ROOT / "artifacts/lab"))
# Exit codes
READY, NOT_READY, USAGE, INCOMPLETE = 0, 1, 2, 3
PROFILES = {
    #               memory GB, disk GB, CPUs, KVM
    "smoke":        (3, 5, 2, False),
    "integration":  (10, 25, 4, False),
    "soak":         (10, 25, 4, False),
    "full":         (24, 60, 8, True),
    "distributed":  (16, 40, 6, True),
}


def utc(t=None):
    return datetime.fromtimestamp(t or time.time(), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Run:
    def __init__(self, run_id):
        if not re.fullmatch(r"[a-z0-9-]{8,40}", run_id):
            sys.exit(f"{run_id!r} is not a run ID")
        self.id, self.dir, self.artifacts = run_id, LAB / run_id, ARTIFACTS / run_id
        self.file = self.dir / "state.json"
        self.s = json.loads(self.file.read_text()) if self.file.exists() else {}

    @classmethod
    def new(cls, profile):
        r = cls(datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2))
        r.dir.mkdir(parents=True, mode=0o700)
        r.artifacts.mkdir(parents=True)
        r.s = {"id": r.id, "profile": profile, "started": time.time(), "phase": "new", "resources": {}, "secrets": {},
               "checks": [], "timeline": [], "versions": {}, "usage": [], "urls": {}, "faults": {}}
        r.save()
        (LAB / "current").write_text(r.id)
        return r

    @classmethod
    def current(cls):
        f = LAB / "current"
        if not f.exists() or not (r := cls(f.read_text().strip())).s:
            sys.exit("There is no lab. Start one with: make lab-up")
        return r

    def save(self):
        tmp = self.file.with_suffix(".tmp")
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump(self.s, f, indent=1)
        tmp.replace(self.file)

    def record(self, kind, *names):
        """Before something is created, not after."""
        l = self.s["resources"].setdefault(kind, [])
        l += [n for n in names if n not in l]
        self.save()

    def secret(self, name):
        if name not in self.s["secrets"]:
            self.s["secrets"][name] = secrets.token_urlsafe(24)
            self.save()
        return self.s["secrets"][name]

    def say(self, text):
        print(f"[{time.time() - self.s['started']:5.0f}s] {text}", flush=True)

    def event(self, text):
        self.s["timeline"].append({"at": utc(), "event": text})
        self.save()
        self.say(text)

    def check(self, name, result, detail="", seconds=None, required=True):
        """The newest result of a check counts."""
        self.s["checks"] = [c for c in self.s["checks"] if c["name"] != name]
        self.s["checks"].append({"name": name, "result": result, "detail": str(detail)[:1500], "required": required,
                                 "seconds": round(seconds, 1) if seconds is not None else None, "at": utc()})
        self.save()
        self.say(f"{result:<16} {name}{': ' + str(detail)[:300] if detail and result != 'PASS' else ''}")
        return result == "PASS"


# ---------------------------------------------------------------- doctor

def doctor(profile, quiet=False):
    """Returns the reasons why this machine can't run the profile."""
    problems, notes = [], []
    for tool, why in (("docker", "https://docs.docker.com/engine/install/"), ("git", "to fetch the products")):
        if not shutil.which(tool):
            problems.append(f"{tool} is missing: {why}")
    info = {}
    if shutil.which("docker"):
        r = subprocess.run(["docker", "info", "--format", "{{json .}}"], capture_output=True, text=True)
        try:
            info = json.loads(r.stdout)
        except ValueError:
            pass
        if not info.get("ServerVersion"):
            problems.append("Docker doesn't answer. Is it running, and may this user use it? " + r.stderr.strip()[:200])
        v = subprocess.run(["docker", "compose", "version", "--short"], capture_output=True, text=True).stdout.strip().lstrip("v")
        if not v or tuple(int(x) for x in re.findall(r"\d+", v)[:2]) < (2, 24):
            problems.append(f"Docker Compose 2.24 or newer is needed, found {v or 'none'}")
    memory, disk, cpus, kvm = PROFILES[profile]
    have = {"memory_gb": round(info.get("MemTotal", 0) / 2**30, 1), "cpus": info.get("NCPU", 0),
            "disk_gb": round(shutil.disk_usage(ROOT).free / 2**30), "kvm": os.path.exists("/dev/kvm")}
    free = have["memory_gb"]
    try:
        free = round(int(re.search(r"MemAvailable:\s+(\d+)", Path("/proc/meminfo").read_text())[1]) / 2**20, 1)
        have["memory_available_gb"] = free
    except (OSError, TypeError):
        notes.append("Free memory is unknown on this system, the total of Docker's machine is used")
    # Docker reports a little less than the machine has
    if free < memory * 0.9:
        problems.append(f"{profile} needs {memory} GB of memory for Docker, {free} GB is available")
    if have["disk_gb"] < disk:
        problems.append(f"{profile} needs {disk} GB of free disk space, there is {have['disk_gb']} GB")
    if have["cpus"] < cpus:
        problems.append(f"{profile} needs {cpus} CPUs, Docker has {have['cpus']}")
    if kvm and not have["kvm"]:
        problems.append(f"{profile} starts virtual machines and needs /dev/kvm, readable and writable by you")
    if profile == "full" and os.getuid() != 1000:
        problems.append(f"full runs SIB's Ansible image, whose user has ID 1000 and must be able to read the lab's SSH key. Yours is {os.getuid()}")
    if platform.system() == "Linux" and not shutil.which("ip"):
        problems.append("ip is missing (package iproute2), the lab needs it to keep its networks away from yours")
    elif info.get("ServerVersion"):
        try:
            if len(list(itertools.islice(dock.subnets(dock.in_use()), 20))) < 20:
                problems.append("The lab's network range is in use on this machine. Name a free one, for example LAB_SUBNETS=10.77.0.0/16")
        except (dock.Refused, ValueError) as e:
            problems.append(str(e))
    problems += stack.missing_sources(profile)
    if not shutil.which("go"):
        notes.append("Go is missing, iab is built in a container")
    if profile not in checks.PROFILES:
        problems.append(f"{profile} is not implemented yet, see STATUS.md")
    if not quiet:
        print(f"Profile {profile}")
        for k, v in have.items():
            print(f"  {k:<20} {v}")
        print("  ports                chosen by Docker on 127.0.0.1, so none can be taken")
        for n in notes:
            print("  note:", n)
        for p in problems:
            print("  PROBLEM:", p)
        print("Ready." if not problems else "This profile can't run here.")
    return problems, have


# ---------------------------------------------------------------- phases

def up(profile):
    problems, have = doctor(profile, quiet=True)
    if problems:
        print("\n".join("PROBLEM: " + p for p in problems), file=sys.stderr)
        sys.exit(USAGE)
    r = Run.new(profile)
    r.say(f"Run {r.id}, profile {profile}")
    r.s["before"] = dock.snapshot()
    r.s["environment"] = have | {"options": " ".join(f"{k}={os.environ[k]}" for k in ("LIVE_AI", "LAB_CLOCK", "LAB_SUBNETS", "DURATION") if os.getenv(k)) or "none", "system": platform.system(), "machine": platform.machine(), "kernel": platform.release(),
                                 "docker": dock.docker("version", "--format", "{{.Server.Version}}"),
                                 "compose": dock.docker("compose", "version", "--short"), "python": platform.python_version()}
    r.save()
    stack.up(r)
    r.s["phase"] = "up"
    r.save()
    return r


def seed(r):
    if r.s["phase"] == "new":
        sys.exit("The lab isn't up yet")
    stack.seed(r)
    r.s["phase"] = "seeded"
    r.save()


def test(r):
    if r.s["phase"] not in ("seeded", "tested"):
        sys.exit("There is no data yet, run: make lab-seed")
    for name, function in checks.PROFILES[r.s["profile"]]:
        t = time.time()
        try:
            function(r)
        except Exception as e:  # one broken check must not hide the others
            r.check(name, "FAIL", f"{type(e).__name__}: {e}", time.time() - t)
        finally:
            stack.restore(r)
    r.s["phase"] = "tested"
    r.save()


def down(r):
    """Restores faults, removes what the run created, and proves that nothing else changed."""
    if r.s.get("phase") == "removed":
        r.say("Already removed")
        return
    r.event("cleanup started")
    report.logs(r)
    left = dock.remove(r.id, r.s["resources"], r.say)
    r.check("cleanup", "FAIL" if left else "PASS", "; ".join(left))
    if "before" in r.s:
        other, crashed = dock.changed(r.s["before"], dock.snapshot())
        r.check("isolation: nothing else on this Docker changed", "FAIL" if other else "UNKNOWN" if crashed else "PASS",
                "; ".join(other[:10] + [f"{c} crashed and was restarted by Docker" for c in crashed]))
    r.s["phase"] = "removed"
    r.save()
    for d in ("src", "build", "build-released", "iab", "feeds", "fakes", "compose", "hib", "hib-work", "fleet", "pictures", "shim"):
        shutil.rmtree(r.dir / d, ignore_errors=True)


def finish(r):
    decision = report.write(r, checks.required(r.s["profile"]))
    print(f"\n{decision} ({r.s['profile']} profile)\n{r.artifacts / 'report.md'}")
    return {"READY": READY, "NOT READY": NOT_READY}.get(decision, INCOMPLETE)


def run(profile):
    # Interrupting twice must not interrupt the cleanup.
    def stop(*_):
        for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(s, signal.SIG_IGN)
        raise KeyboardInterrupt
    for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(s, stop)
    r = None
    try:
        r = up(profile)
        seed(r)
        test(r)
    except KeyboardInterrupt:
        print("\nInterrupted, cleaning up", flush=True)
    except Exception as e:
        r = r or Run.current()
        r.check("run", "FAIL", f"{type(e).__name__}: {e}")
    if r is None:
        if not (LAB / "current").exists():
            return NOT_READY
        r = Run.current()
    stack.restore(r)
    if os.getenv("KEEP_LAB") == "1":
        r.check("cleanup", "SKIPPED", "KEEP_LAB=1, remove it with: make lab-down")
        print("\n".join(f"  {k:<14} {v}" for k, v in r.s["urls"].items()))
    else:
        down(r)
    return finish(r)


def clean():
    for f in sorted(LAB.glob("*/state.json")):
        r = Run(f.parent.name)
        if r.s.get("phase") != "removed":
            print("Removing run", r.id)
            r.s.setdefault("checks", [])
            down(r)
            finish(r)
        shutil.rmtree(r.dir)
    (LAB / "current").unlink(missing_ok=True)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=("doctor", "up", "seed", "test", "report", "down", "clean", "run"))
    p.add_argument("--profile", default=os.getenv("PROFILE") or "smoke", choices=PROFILES)
    a = p.parse_args()
    os.umask(0o022)
    if a.command == "doctor":
        return USAGE if doctor(a.profile)[0] else 0
    if a.command == "run":
        return run(a.profile)
    if a.command == "up":
        r = up(a.profile)
        print("\n".join(f"  {k:<14} {v}" for k, v in r.s["urls"].items()))
        return 0
    if a.command == "clean":
        return clean() or 0
    r = Run.current()
    if a.command == "seed":
        seed(r)
    elif a.command == "test":
        test(r)
        return finish(r)
    elif a.command == "report":
        return finish(r)
    elif a.command == "down":
        down(r)
        return finish(r)
    return 0


if __name__ == "__main__":
    sys.exit(main())
