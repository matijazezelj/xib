"""Turns a run into artifacts. Everything passes through scrub(), and is searched for secrets afterwards."""

import getpass
import json
import re
import shutil
import socket
import subprocess
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from xml.sax.saxutils import quoteattr

import dock

SCHEMA = 1
BLOCKS = ("FAIL", "EMPTY_UNEXPECTED")
OPEN = ("UNKNOWN", "SKIPPED", "DEGRADED")
SCOPE = {"distributed": "Distributed runs SIB, VIB and TIB with made-up data on three servers with their own kernels. It has no sensors and no OIB.",
         "full": "Full runs everything on one machine, with real Falco and Alloy in three virtual machines. VIB has no backup command, so its data isn't covered. The upgrade covers dashboards, not products with their data.",
         "soak": "Soak runs steady traffic for hours and looks for lost data, restarts and growing memory. It doesn't break anything on purpose.",
         "integration": "Integration runs real services on one Docker, without the collectors that need the host, and without real sensors or virtual machines. It says nothing about those.",
         "smoke": "Smoke uses made-up data and no real sensors, scanners, traffic or AI. It says nothing about those."}


def scrub(text, r=None):
    for s in sorted((r.s["secrets"].values() if r else ()), key=len, reverse=True):
        text = text.replace(s, "<secret>")
    text = text.replace(str(Path.home()), "~")
    for name, mask in ((socket.gethostname(), "<host>"), (socket.gethostname().split(".")[0], "<host>"), (getpass.getuser(), "<user>")):
        if len(name) > 2 and name != "root":
            text = re.sub(rf"\b{re.escape(name)}\b", mask, text)
    # Every address but loopback and the documentation ranges
    return re.sub(r"\b(?!127\.|0\.0\.0\.0|192\.0\.2\.|198\.51\.100\.|203\.0\.113\.)(?:\d{1,3}\.){3}\d{1,3}\b(?!\.\d)", "<ip>", text)


def put(r, name, text):
    f = r.artifacts / name
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(scrub(text if isinstance(text, str) else json.dumps(text, indent=1) + "\n", r))


def logs(r):
    for c in dock.owned(r.id, "container"):
        name = dock.name_of("container", c).replace(f"iab-lab-{r.id}-", "")
        x = subprocess.run(["docker", "logs", "--tail", "400", c], capture_output=True, text=True)
        put(r, f"logs/{name}.log", x.stdout + x.stderr)
    for f in (r.dir / "hib").glob("*.md"):
        put(r, f"hib/{f.name}", f.read_text())
    for f in (r.dir / "pictures").glob("*.png"):
        (r.artifacts / "screenshots").mkdir(parents=True, exist_ok=True)
        shutil.copy(f, r.artifacts / "screenshots")
    if (f := r.dir / "fleet/deploy.txt").exists():
        put(r, "logs/fleet-deploy.log", f.read_text())


def decide(checks, required):
    """READY needs a PASS for every required check. A check that never ran is not a pass."""
    results = {c["name"]: c["result"] for c in checks}
    if any(c["result"] in BLOCKS and (c["required"] or c["name"] in required) for c in checks):
        return "NOT READY"
    if any(results.get(n) != "PASS" for n in required) or any(c["required"] and c["result"] in OPEN for c in checks):
        return "INCOMPLETE"
    return "READY"


def table(head, rows):
    clean = lambda x: str(x).replace("|", "\\|").replace("\n", " ")
    return "\n".join(["| " + " | ".join(head) + " |", "|" + "---|" * len(head), *("| " + " | ".join(map(clean, x)) + " |" for x in rows)]) + "\n"


def write(r, required):
    s = r.s
    at = lambda t: datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    end = time.time()
    have = {c["name"] for c in s["checks"]}
    listed = s["checks"] + [{"name": n, "result": "UNKNOWN", "detail": "never ran", "required": True, "seconds": None, "at": None}
                            for n in required if n not in have and n != "no secrets in the artifacts"]
    env = {k: v for k, v in s.get("environment", {}).items()}
    put(r, "environment.json", {"schema_version": SCHEMA, **env, "profile": s["profile"], "workload": s.get("workload", {})})
    put(r, "versions.json", {"schema_version": SCHEMA, "products": s["versions"]})
    put(r, "resource-usage.json", {"schema_version": SCHEMA, "startup_seconds": s.get("startup_seconds"), "samples": s["usage"]})
    if s.get("verified"):
        put(r, "iab-verify.json", s["verified"])

    def body(decision, checks):
        put(r, "results.json", {"schema_version": SCHEMA, "run": r.id, "profile": s["profile"], "decision": decision, "started": at(s["started"]),
                                "finished": at(end), "seconds": round(end - s["started"]), "checks": checks, "timeline": s["timeline"]})
        failed = [c for c in checks if c["result"] in BLOCKS]
        skipped = [c for c in checks if c["result"] in OPEN]
        put(r, "junit.xml", f'<?xml version="1.0" encoding="UTF-8"?>\n<testsuite name="iab-lab-{s["profile"]}" tests="{len(checks)}" failures="{len(failed)}" '
            f'skipped="{len(skipped)}" time="{end - s["started"]:.0f}">\n' + "".join(
                f'  <testcase name={quoteattr(c["name"])} time="{c["seconds"] or 0}">' + (f'<failure message={quoteattr(c["detail"])}/>' if c in failed else
                f'<skipped message={quoteattr(c["result"] + " " + c["detail"])}/>' if c in skipped else "") + "</testcase>\n" for c in checks) + "</testsuite>\n")
        v = s.get("verified")
        ai = "" if s["profile"] not in ("integration", "full") else " HIB was asked live." if any(c["name"].startswith("HIB") for c in checks) else " AI was not tested, that needs LIVE_AI=1."
        text = f"# Lab run {r.id}: {decision}\n\n**{decision}** for the {s['profile']} profile. {SCOPE.get(s['profile'], '')}{ai}\n\n"
        text += table(["", ""], [["Started, UTC", at(s["started"])], ["Finished, UTC", at(end)], ["Duration", f"{end - s['started']:.0f} s"],
                                 ["Start of the services", f"{s.get('startup_seconds', '?')} s"], ["Results", ", ".join(f"{n} {k}" for k, n in Counter(c["result"] for c in checks).items())],
                                 ["Workload", ", ".join(f"{k} {v}" for k, v in s.get("workload", {}).items())],
                                 ["Machine", ", ".join(f"{k} {v}" for k, v in env.items())]])
        if failed or skipped:
            text += "\n## Needs attention\n\n" + table(["Result", "Check", "Detail"], [[c["result"], c["name"], c["detail"]] for c in failed + skipped])
        text += "\n## Checks\n\n" + table(["Result", "Check", "Seconds"], [[c["result"], c["name"], c["seconds"] or ""] for c in checks])
        if v:
            text += "\n## Dashboards\n\n" + table(["Product", "Results"], [[p, ", ".join(f"{n} {k}" for k, n in x.items())] for p, x in v["products"].items()])
            text += "\n" + table(["Panel", "Result", "Numbers"], [[f"{c['dashboard']} / {c['panel']}", c["result"], c.get("detail", "")] for c in v["checks"] if c["level"] == "correctness"])
        text += "\n## Versions\n\n" + table(["Product", "Version", "Commit"], [[p, x["version"], x["commit"][:12] + (" with uncommitted changes" if x.get("uncommitted_changes") else "")] for p, x in s["versions"].items()])
        if s["usage"]:
            text += "\n## Resources\n\n" + table(["Sample", "Containers", "Grafanas", "Memory", "CPU"], [[u["label"], u["running"], u["grafanas"], f"{u['memory_mib']} MiB", f"{u['cpu_percent']} %"] for u in s["usage"]])
            text += "\nLast sample:\n\n" + table(["Container", "CPU", "Memory"], [[c["name"], f"{c['cpu_percent']} %", f"{c['memory_mib']} MiB"] for c in s["usage"][-1]["containers"]])
        if s.get("traffic"):
            text += "\n## Traffic\n\n" + table(["Phase", "Requests", "Slowest order", "Answers"], [[k, x["requests"], f"{x['slowest_order_ms']} ms", ", ".join(f"{c}: {n}" for c, n in x["codes"].items())] for k, x in s["traffic"].items()])
        text += "\n## Timeline, UTC\n\n" + table(["Time", "Event"], [[e["at"], e["event"]] for e in s["timeline"]])
        put(r, "report.md", text)

    body(decide(listed, required), listed)
    leaks = [str(f.relative_to(r.artifacts)) for f in r.artifacts.rglob("*") if f.is_file() for x in s["secrets"].values() if x.encode() in f.read_bytes()]
    listed = [c for c in listed if c["name"] != "no secrets in the artifacts"]
    listed.append({"name": "no secrets in the artifacts", "result": "FAIL" if leaks else "PASS", "detail": ", ".join(leaks), "required": True, "seconds": None, "at": None})
    decision = decide(listed, required)
    body(decision, listed)
    return decision
