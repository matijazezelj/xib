"""Backup and restore with the products' own commands: make backup, make restore.

For each product: back up, offer a damaged file, delete the data for real, see that it is gone, restore,
and see that it is back. What is compared are answers for one fixed moment, taken before the backup.
"""

import base64
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

import dock
import stack

NAMES = [f"backup: {p}: {x}" for p in ("SIB", "TIB", "OIB", "DEPS", "VIB", "Toolbox") for x in ("a damaged file changes nothing", "lost data comes back")] + [
    "backup: the dashboards are right afterwards", "backup: the products' commands stayed inside the lab"]
# What a product's commands call a volume or container, and what holds it in the lab: (unit, service)
VOLUMES = {"storage_loki-data": ("sib", "loki"), "storage_prometheus-data": ("sib", "prometheus"),
           "oib-prometheus-data": ("oib-metrics", "prometheus"), "oib-loki-data": ("oib-logging", "loki"),
           "oib-tempo-data": ("oib-telemetry", "tempo"), "oib-grafana-data": ("oib-grafana", "grafana")}
CONTAINERS = {"tib-collector": ("tib", "tib-collector"), "oib-prometheus": ("oib-metrics", "prometheus"), "oib-loki": ("oib-logging", "loki"),
              "oib-tempo": ("oib-telemetry", "tempo"), "oib-grafana": ("oib-grafana", "grafana"),
              **{f"vib-{x}": ("vib", f"vib-{x}") for x in ("scanner", "victoriametrics", "grafana")}, "xib-grafana": ("shared", "grafana")}
FOLDERS = {"sib/storage": "sib", "sib/alerting": "sib-alerting", "sib/detection": None, "sib/grafana": None, "deps": "deps",
           "oib/metrics": "oib-metrics", "oib/logging": "oib-logging", "oib/telemetry": "oib-telemetry", "oib/grafana": "oib-grafana"}


def project(r, unit):
    f = r.dir / "compose" / f"{unit}.json"
    return f, json.loads(f.read_text())


def volumes_of(r, unit, services):
    """Volumes that only these services use."""
    c = project(r, unit)[1]
    used = lambda names: {v["source"] for n in names for v in c["services"][n].get("volumes") or [] if v["type"] == "volume" and v.get("source")}
    return {c["volumes"][v]["name"] for v in used(services) - used(set(c["services"]) - set(services))}


def lose(r, unit, *services):
    """Deletes the data of these services, and starts them again with nothing."""
    names = volumes_of(r, unit, services)
    for n in names:
        if dock.docker("volume", "inspect", "-f", '{{index .Labels "' + dock.LABEL + '"}}', n) != r.id or n not in r.s["resources"]["volume"]:
            raise dock.Refused(f"the volume {n} doesn't belong to this run")
    if not names:
        raise RuntimeError(f"{unit}: no data to lose")
    stack.compose(r, unit, "rm", "-f", "-s", *services)
    for n in names:
        dock.docker("volume", "rm", n)
    stack.compose(r, unit, "up", "-d", *services)


class Commands:
    """Runs the products' own commands against this run."""
    def __init__(self, r):
        self.r, self.folder = r, r.dir / "shim"
        self.folder.mkdir(exist_ok=True)
        prefix = f"iab-lab-{r.id}"
        # The lab doesn't run SIB's own Grafana. Its backup wants that volume, so it gets one with a known file.
        self.grafana = f"{prefix}-sib-own-grafana"
        r.record("volume", self.grafana, f"{prefix}-stage")
        dock.docker("volume", "create", "--label", f"{dock.LABEL}={r.id}", self.grafana)
        self.log = self.folder / "refused.log"

        def data(unit, service):
            """The volume with the service's data. SIB's Prometheus has a second one, for certificates."""
            found = [v for v in volumes_of(r, unit, [service]) if v.endswith("-data")]
            if len(found) != 1:
                raise RuntimeError(f"{unit}/{service} has {len(found)} data volumes")
            return found[0]
        units = {u: project(r, u) for u in FOLDERS.values() if u in stack.units(r)}
        m = {"docker": shutil.which("docker"), "prefix": prefix, "label": f"{dock.LABEL}={r.id}", "stage": f"{prefix}-stage", "log": str(self.log), "src": str(r.dir / "src"),
             "volumes": {n: data(*where) for n, where in VOLUMES.items() if where[0] in units} | {"grafana_grafana-data": self.grafana}
             # VIB and Toolbox find their volumes through the containers
             | {v: v for u, s in CONTAINERS.values() if u in ("vib", "shared") for v in volumes_of(r, u, [s])},
             "containers": {n: f"{prefix}-{u}-{s}-1" for n, (u, s) in CONTAINERS.items()},
             "projects": {f: {"file": str(units[u][0]), "name": units[u][1]["name"], "services": list(units[u][1]["services"])} if u else "" for f, u in FOLDERS.items() if u in units or not u}}
        (self.folder / "map.json").write_text(json.dumps(m))
        f = self.folder / "docker"
        f.write_text("#!/bin/sh\nexec " + shlex.join([sys.executable, "-I", str(Path(__file__).parent / "shim.py"), str(self.folder / "map.json")]) + ' "$@"\n')
        f.chmod(0o755)

    def make(self, product, *args, answer=""):
        env = dock.compose_env({})
        env["PATH"] = f"{self.folder}{os.pathsep}{env['PATH']}"
        return subprocess.run(["make", "--no-print-directory", *args], cwd=self.r.dir / "src" / product, env=env, input=answer, capture_output=True, text=True, timeout=600)

    def must(self, product, *args, answer=""):
        x = self.make(product, *args, answer=answer)
        if x.returncode:
            raise RuntimeError(f"make {args[0]} in {product.upper()}: {(x.stderr + x.stdout)[-500:]}")


def get(url, token=None):
    """The answer, or None: a store that lost its data may not know the question."""
    try:
        return stack.http(url, auth=f"Bearer {token}" if token else None)
    except (RuntimeError, OSError):
        return None


def at(r, url, path, expression, moment):
    x = get(f"{url}{path}?query={urllib.parse.quote(expression)}&time={moment:.0f}")
    return sorted((json.dumps(s["metric"], sort_keys=True), s["value"][1]) for s in x["data"]["result"]) if x else None


def helper(r, *args):
    """A command on SIB's stand-in volume."""
    return dock.docker("run", "--rm", "--label", f"{dock.LABEL}={r.id}", "--network", "none", *args)


def damaged(path):
    raw = path.read_bytes()
    path.write_bytes(raw[:len(raw) * 6 // 10])


def newest(folder, pattern):
    found = sorted(folder.glob(pattern))
    if not found:
        raise RuntimeError(f"no {pattern} was written")
    return found[-1]


class SIB:
    name, path = "SIB", "sib"

    def __init__(self, r, c, now):
        self.r, self.c, self.now, self.dir = r, c, now, r.dir / "src/sib"
        group = 1000 if 1000 in os.getgroups() or os.getgid() == 1000 else os.getgid()
        (self.dir / ".env").write_text(f"STACK=grafana\nSIDECAR_CONFIG_GID={group}\n")
        helper(r, "-v", f"{c.grafana}:/data", "alpine", "sh", "-c", f"echo {r.id} > /data/marker")

    def state(self):
        u = self.r.s["urls"]
        return {"Loki": at(self.r, u["loki"], "/loki/api/v1/query", 'sum by (priority) (count_over_time({source="syscall"}[24h]))', self.r.s["seeded"]),
                "Prometheus": at(self.r, u["sib-prometheus"], "/api/v1/query", "count_over_time(up[10m])", self.now),
                "Grafana's volume": helper(self.r, "-v", f"{self.c.grafana}:/data:ro", "alpine", "sh", "-c", "cat /data/marker 2>/dev/null || true") or None}

    def back_up(self):
        self.c.must("sib", "backup")
        self.file = newest(self.dir / "backups", "sib_backup_*")

    def damage(self):
        bad = self.dir / "backups/damaged"
        shutil.copytree(self.file, bad)
        damaged(bad / "loki-data.tar.gz")
        return self.c.make("sib", "restore", f"BACKUP={bad.relative_to(self.dir)}", answer="y\n")

    def lose(self):
        lose(self.r, "sib", "loki", "prometheus")
        helper(self.r, "-v", f"{self.c.grafana}:/data", "alpine", "rm", "/data/marker")

    def restore(self):
        self.c.must("sib", "restore", f"BACKUP={self.file.relative_to(self.dir)}", answer="y\n")
        (self.dir / "alerting/config/config.yaml").chmod(0o644)  # nothing secret in it here, see stack.prepare
        for unit in ("sib", "sib-alerting"):  # what "make start" does
            stack.compose(self.r, unit, "start")


class TIB:
    name, path = "TIB", "tib"
    # Restoring also gets the current feeds, so the numbers alone would be right without any backup. The history can only come from it.
    HISTORY = ("import json,sqlite3,collector\nc=sqlite3.connect(f'file:{collector.DB_PATH}?mode=ro',uri=True)\n"
               "print(json.dumps([sorted(map(list,c.execute(q))) for q in ('select published from epss_snapshots','select cve_id,until,score from epss_history','select cve_id,at,change from kev_history')]))")

    def __init__(self, r, c, now):
        self.r, self.c, self.now, self.dir = r, c, now, r.dir / "src/tib"

    def state(self):
        try:
            history = json.loads(stack.compose(self.r, "tib", "exec", "-T", "tib-collector", "python", "-c", self.HISTORY))
        except RuntimeError:
            history = None
        return {"history": history if history and any(history) else None,
                "metrics": at(self.r, self.r.s["urls"]["tib"], "/api/v1/query", 'last_over_time({__name__=~"tib_.*"}[1d])', self.now)}

    def back_up(self):
        self.c.must("tib", "backup")
        self.file = newest(self.dir / "backups", "tib-*.tar.gz")

    def damage(self):
        bad = self.dir / "backups/damaged.tar.gz"
        shutil.copy(self.file, bad)
        damaged(bad)
        return self.c.make("tib", "restore", f"FILE={bad}")

    def lose(self):
        lose(self.r, "tib", "tib-data-owner", "tib-collector", "tib-victoriametrics")

    def restore(self):
        self.c.must("tib", "restore", f"FILE={self.file}")


class OIB:
    name, path = "OIB", "oib"
    PARTS = {"prometheus": "oib-metrics", "loki": "oib-logging", "tempo": "oib-telemetry", "grafana": "oib-grafana"}

    def __init__(self, r, c, now):
        self.r, self.c, self.now, self.dir = r, c, now, r.dir / "src/oib"
        shutil.copy(self.dir / ".env.example", self.dir / ".env")
        line = [str(int((now - 5) * 1e9)), f"backup marker of run {r.id}"]
        stack.http(self.loki() + "/loki/api/v1/push", {"streams": [{"stream": {"job": "lab-backup"}, "values": [line]}]})
        q = urllib.parse.quote('{ resource.service.name = "oib-demo-app" && name = "insert_order" }')
        self.trace = stack.wait("a trace in Tempo", lambda: stack.http(f"{r.s['urls']['tempo']}/api/search?limit=1&start={int(now) - 7200}&end={int(now)}&q={q}").get("traces"), 60)[0]["traceID"]

    def loki(self):
        return f"http://127.0.0.1:{dock.port(stack.container(self.r, 'oib-logging', 'loki'), 3100)}"

    def state(self):
        u = self.r.s["urls"]
        trace = get(f"{u['tempo']}/api/traces/{self.trace}")
        return {"Prometheus": at(self.r, u["oib-prometheus"], "/api/v1/query", "sum by (method) (app_requests_total)", self.now),
                "Loki": at(self.r, self.loki(), "/loki/api/v1/query", 'count_over_time({job="lab-backup"}[10m])', self.now),
                "Tempo": str(trace).count("spanId") or None,
                "Grafana": (get(f"{u['grafana-oib']}/api/org", self.r.s["secrets"]["token-oib"]) or {}).get("name")}

    def back_up(self):
        self.c.must("oib", "backup")
        self.stamp = newest(self.dir / "backups", "loki_*.tar.gz").name.removeprefix("loki_").removesuffix(".tar.gz")
        for part in self.PARTS:
            if not (self.dir / f"backups/{part}_{self.stamp}.tar.gz").exists():
                raise RuntimeError(f"the backup lacks {part}")

    def damage(self):
        bad = self.dir / "backups/damaged.tar.gz"
        shutil.copy(self.dir / f"backups/loki_{self.stamp}.tar.gz", bad)
        damaged(bad)
        return self.c.make("oib", "restore-loki", f"FILE={bad}", "YES=1")

    def lose(self):
        for part, unit in self.PARTS.items():
            lose(self.r, unit, part)

    def restore(self):
        self.c.must("oib", "restore-all", f"STAMP={self.stamp}", "YES=1")


class DEPS:
    name, path = "DEPS", "deps"
    # What must survive: the inventory, with the times of import and first sight, which only the backup has.
    # KEV and EPSS don't belong to it. DEPS asks TIB for them again after its start.
    KEEP = {"project", "group_name", "created_at", "release", "revision", "sha256", "format", "components", "imported",
            "document", "name", "version", "purl", "cve", "severity", "fixes", "first_seen"}

    def __init__(self, r, c, now):
        self.r, self.c, self.now, self.dir = r, c, now, r.dir / "src/deps"

    def state(self):
        out = {}
        for path in ("projects", "releases?project=lab-shop", "findings?project=lab-shop"):
            x = get(f"{self.r.s['urls']['deps']}/api/v1/{path}", self.r.s["secrets"]["deps-admin"])
            rows = next((v for v in x.values() if isinstance(v, list)), None) if isinstance(x, dict) else x
            out[path.split("?")[0]] = sorted(json.dumps({k: v for k, v in row.items() if k in self.KEEP}, sort_keys=True) for row in rows) if rows else None
        return out

    def back_up(self):
        self.c.must("deps", "backup")
        self.file = newest(self.dir / "backups", "deps-*.tar.gz")

    def damage(self):
        bad = self.dir / "backups/damaged.tar.gz"
        shutil.copy(self.file, bad)
        damaged(bad)
        return self.c.make("deps", "restore", "CONFIRM=yes", f"FILE={bad}")

    def lose(self):
        lose(self.r, "deps", "postgres", "deps")

    def restore(self):
        self.c.must("deps", "restore", "CONFIRM=yes", f"FILE={self.file}")


class VIB:
    name, path = "VIB", "vib"

    def __init__(self, r, c, now):
        self.r, self.c, self.now, self.dir = r, c, now, r.dir / "src/vib"

    def state(self):
        return {"metrics": at(self.r, self.r.s["urls"]["vib"], "/api/v1/query", 'last_over_time({__name__=~"vib_.*"}[1d])', self.now)}

    def back_up(self):
        self.c.must(self.path, "backup")
        self.file = newest(self.dir / "backups", "*-*[0-9]")

    def damage(self):
        bad = self.dir / "backups/damaged"
        shutil.copytree(self.file, bad)
        damaged(max(bad.glob("*.tar.gz"), key=lambda f: f.stat().st_size))
        return self.c.make(self.path, "restore", f"BACKUP={bad.relative_to(self.dir)}", "YES=1")

    def lose(self):
        lose(self.r, "vib", "vib-victoriametrics", "vib-grafana")

    def restore(self):
        self.c.must(self.path, "restore", f"BACKUP={self.file.relative_to(self.dir)}", "YES=1")


class Toolbox(VIB):
    """The shared Grafana: accounts, tokens, and what Toolbox and people made in it."""
    name, path = "Toolbox", "toolbox"

    def __init__(self, r, c, now):
        self.r, self.c, self.dir = r, c, r.dir / "src/toolbox"
        repo = Path(__file__).parents[2]
        (self.dir / "scripts").mkdir(parents=True)
        shutil.copy(repo / "Makefile", self.dir)
        shutil.copy(repo / "scripts/backup.sh", self.dir / "scripts")
        self.iab = r.dir / "iab"
        shutil.copy(self.iab / "iab.yaml", self.dir)
        shutil.copytree(self.iab / ".iab", self.dir / ".iab")
        # A person with a password, who isn't part of any configuration
        self.person = basic("lab-person", r.secret("lab-person"))
        stack.http(f"{r.s['urls']['grafana-shared']}/api/admin/users", {"name": "Lab person", "login": "lab-person", "password": r.secret("lab-person")},
                   basic("admin", r.secret("grafana-shared")))

    def state(self):
        u, token = self.r.s["urls"]["grafana-shared"], self.r.s["secrets"]["token-shared"]
        listed = lambda path: sorted(x["uid"] for x in get(f"{u}{path}", token) or []) or None
        plan = stack.iab(self.r, "plan")[1]
        try:
            person = stack.http(f"{u}/api/user", auth=self.person)["login"]
        except (RuntimeError, OSError):
            person = None
        return {"dashboards": listed("/api/search?limit=5000"), "data sources": listed("/api/datasources"), "a person's login": person,
                "Toolbox's record": "nothing to do" if plan and all(x["action"] == "UNCHANGED" for x in plan["changes"]) else None}

    def lose(self):
        lose(self.r, "shared", "grafana")
        shutil.rmtree(self.iab / ".iab")
        shutil.rmtree(self.dir / ".iab")

    def restore(self):
        super().restore()
        shutil.copytree(self.dir / ".iab", self.iab / ".iab")


def basic(user, password):
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def again(r):
    """New containers have new ports."""
    stack.refresh(r)
    stack.ready(r)


def differs(want, have):
    """What is missing, and what is there in its place."""
    out = []
    for k in [k for k in want if want[k] != have[k]]:
        if isinstance(want[k], list) and isinstance(have[k], list):
            out.append(f"{k}: {[x for x in want[k] if x not in have[k]][:2]} became {[x for x in have[k] if x not in want[k]][:2]}")
        else:
            out.append(f"{k}: {str(want[k])[:150]} became {str(have[k])[:150]}")
    return "; ".join(out)


def product(r, commands, kind):
    refused, back = f"backup: {kind.name}: a damaged file changes nothing", f"backup: {kind.name}: lost data comes back"
    now = time.time() - 60  # the stores have everything up to then
    p = kind(r, commands, now)
    want = {}

    def complete():
        want.update(p.state())
        return all(want.values())
    try:
        stack.wait("a complete state", complete, 90)
    except RuntimeError:
        raise RuntimeError(f"nothing to back up from {', '.join(k for k, v in want.items() if not v)}") from None
    r.event(f"{kind.name}: backup")
    p.back_up()
    x = p.damage()
    again(r)
    try:
        stack.wait("the same data", lambda: p.state() == want, 60)
        r.check(refused, "PASS" if x.returncode else "FAIL", "" if x.returncode else "the command reported success")
    except RuntimeError:
        r.check(refused, "FAIL", f"changed: {differs(want, p.state())}")
    t = time.time()
    r.event(f"fault: {kind.name}'s data is deleted")
    p.lose()
    again(r)
    left = [k for k, v in p.state().items() if v == want[k]]
    if left:
        return r.check(back, "FAIL", f"the test proves nothing, still there after deleting: {', '.join(left)}")
    p.restore()
    again(r)
    try:
        stack.wait("the restored data", lambda: p.state() == want, 90)
        r.check(back, "PASS", ", ".join(want), time.time() - t)
    except RuntimeError:
        r.check(back, "FAIL", f"not restored: {differs(want, p.state())}", time.time() - t)
    r.event(f"{kind.name}: restored")


def scenario(r):
    from checks import bad, verify
    commands = Commands(r)
    for kind in [k for k in (SIB, TIB, OIB, DEPS, VIB, Toolbox) if k.path in (*stack.products(r.s["profile"]), "toolbox")]:
        try:
            product(r, commands, kind)
        except (RuntimeError, OSError, KeyError, subprocess.SubprocessError) as e:
            for n in NAMES:
                if n.startswith(f"backup: {kind.name}:") and n not in {c["name"] for c in r.s["checks"]}:
                    r.check(n, "FAIL", str(e)[-900:])
            # The next product needs running services
            for unit in dict.fromkeys(u for f, u in [*FOLDERS.items(), ("vib", "vib"), ("toolbox", "shared")] if u and f.startswith(kind.path)):
                stack.compose(r, unit, "up", "-d")
            again(r)
    last = []

    def right():
        last[:] = bad(verify(r)[1], "correctness")
        return not last
    try:
        stack.wait("correct dashboards", right, 90)
        r.check(NAMES[-2], "PASS")
    except RuntimeError as e:
        r.check(NAMES[-2], "FAIL", "; ".join(last[:3]) or e)
    calls = commands.log.read_text().splitlines() if commands.log.exists() else []
    r.check(NAMES[-1], "FAIL" if calls else "PASS", "; ".join(sorted(set(calls))[:5]))
