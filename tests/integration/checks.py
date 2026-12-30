"""What each profile proves. A check function reports through r.check(name, result, detail)."""

import copy
import json
import os
import re
import statistics
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter

import ai
import backup
import distributed
import dock
import fleet
import seed as data
import stack

FINE = ("PASS", "EMPTY_EXPECTED", "NOT_APPLICABLE")


def verify(r, contract=None, level="correctness", name="verify"):
    """iab's own verification against the contract."""
    try:
        data.heartbeat(r.s["urls"]["loki"], time.time())
    except OSError:
        pass  # Loki may be stopped on purpose. The verification itself reports that
    f = r.dir / "iab" / f"{name}.yaml"
    f.write_text(json.dumps(contract or r.s["contract"], ensure_ascii=False))
    code, answer, message = stack.iab(r, "verify", "--level", level, "--contract", str(f))
    if answer is None:
        raise RuntimeError(f"iab verify gave no report (exit {code}): {message[:400]}")
    return code, answer


def bad(answer, level=None):
    return [f"{c.get('dashboard') or c['product']} / {c.get('panel', '')}: {c['result']} {c.get('detail', '')}"
            for c in answer["checks"] if c["result"] not in FINE and level in (None, c["level"])]


def must_fail(r, name, text, contract=None, level="correctness"):
    """The suite has to notice this. text must be in the reason, so that it fails for the right one."""
    code, answer = verify(r, contract, level, "must-fail")
    problems = bad(answer)
    seen = [p for p in problems if text in p]
    if code == 4 and seen:
        r.check(name, "PASS", seen[0])
    else:
        r.check(name, "FAIL", f"went unnoticed: exit {code}, {problems[:3]}")


def provision(r):
    url, auth = r.s["urls"]["grafana-shared"], "Bearer " + r.s["secrets"]["token-shared"]
    foreign = {"dashboard": {"uid": "somebody-elses", "title": "Somebody else's", "panels": []}, "overwrite": False}
    if "foreign" not in r.s:  # the tests can be repeated on one lab
        stack.http(f"{url}/api/dashboards/db", foreign, auth)
    r.s["foreign"] = stack.http(f"{url}/api/dashboards/uid/somebody-elses", auth=auth)
    code, answer, message = stack.iab(r, "apply", "--yes")
    if not r.check("apply", "PASS" if code == 0 else "FAIL", message[-600:] if code else ""):
        return
    code, plan, message = stack.iab(r, "plan")
    todo = [f"{s['action']} {s['title']}" for s in plan["changes"] if s["action"] != "UNCHANGED"] if plan else [message]
    r.check("a second apply has nothing to do", "PASS" if code == 0 and not todo else "FAIL", todo[:3] or "")


def stale_feed(r):
    """The lab starts with a 10 day old EPSS file."""
    must_fail(r, "detects a stale feed", "Feed Status")
    data.feeds(r.dir / "feeds")
    stack.sync_tib(r)
    r.event("the feed is fresh again")


def dashboards(r):
    def fresh():
        # VictoriaMetrics shows a new sample after 30 seconds.
        r.s["verified"] = verify(r)[1]
        return not bad(r.s["verified"], "correctness") or None
    t = time.time()
    try:
        stack.wait("correct dashboards", fresh, 60)
    except RuntimeError:
        pass  # reported below, panel by panel
    answer = r.s["verified"]
    for level in ("connectivity", "parity", "correctness"):
        problems, n = bad(answer, level), sum(c["level"] == level for c in answer["checks"])
        if not n:
            r.check(f"dashboards: {level}", "SKIPPED", "nothing to compare in this profile", required=False)
            continue
        worst = [c["result"] for c in answer["checks"] if c["level"] == level and c["result"] not in FINE]
        result = "FAIL" if {"FAIL", "EMPTY_UNEXPECTED"} & set(worst) else worst[0] if worst else "PASS"
        r.check(f"dashboards: {level}", result, f"{len(problems)} of {n}: " + "; ".join(problems[:12]) if problems else f"{n} checks", time.time() - t)


def self_test(r):
    """Known mistakes must be noticed. Otherwise a pass means nothing."""
    k = copy.deepcopy(r.s["contract"])
    wrong = next(c for c in k["checks"] if c["product"] == "vib")
    wrong["value"] += 1
    must_fail(r, "detects a wrong vulnerability count", wrong["panel"], k)

    k = copy.deepcopy(r.s["contract"])
    k["empty"] = [e for e in k["empty"] if e["panel"] != "Failed Scans"]
    must_fail(r, "detects an unexpected empty panel", "EMPTY_UNEXPECTED", k, "connectivity")

    # The mistake the original lab had: the panel adds up a total that every step already holds.
    url, auth = r.s["urls"]["grafana-shared"], "Bearer " + r.s["secrets"]["token-shared"]
    uid = next(c["uid"] for c in r.s["verified"]["checks"] if c["product"] == "sib" and c.get("panel") == "Total Events")
    d = stack.http(f"{url}/api/dashboards/uid/{uid}", auth=auth)
    for p in d["dashboard"]["panels"]:
        if p["title"] == "Total Events":
            p["options"]["reduceOptions"]["calcs"] = ["sum"]
            for t in p["targets"]:
                t["queryType"], t["instant"], t["range"] = "range", False, True
    stack.http(f"{url}/api/dashboards/db", {"dashboard": d["dashboard"], "folderUid": d["meta"]["folderUid"], "overwrite": True}, auth)
    r.event("fault: Total Events adds up running totals")
    must_fail(r, "detects a dashboard that adds up running totals", "Total Events")
    code, _, message = stack.iab(r, "apply", "--yes")
    r.check("a changed dashboard needs a decision", "PASS" if code == 3 else "FAIL", f"exit {code} {message[-200:]}")
    code, _, message = stack.iab(r, "apply", "--yes", "--overwrite", uid)
    r.event("dashboard restored")
    after = [p for p in bad(verify(r)[1], "correctness") if "Total Events" in p]
    before = [p for p in bad(r.s["verified"], "correctness") if "Total Events" in p]
    r.check("--overwrite restores it", "PASS" if code == 0 and after == before else "FAIL", message[-300:] if code else "; ".join(after))


def outage(r):
    stack.fault(r, "vib", "vib-victoriametrics")
    must_fail(r, "detects an unavailable data source", "data source", level="connectivity")
    t = time.time()
    stack.restore(r)
    try:
        stack.wait("VIB's dashboards", lambda: not [p for p in bad(verify(r)[1]) if "vib" in p.lower() or "Vulnerab" in p], 90)
        r.check("recovers when the data source is back", "PASS", f"after {time.time() - t:.0f} s", time.time() - t)
    except RuntimeError as e:
        r.check("recovers when the data source is back", "FAIL", e)


def removal(r):
    stack.config(r, ["sib", "tib"])
    code, _, message = stack.iab(r, "apply", "--yes", "--remove")
    k = copy.deepcopy(r.s["contract"])
    k["checks"] = [c for c in k["checks"] if c["product"] != "vib"]
    k["empty"] = [c for c in k["empty"] if c["product"] != "vib"]
    k["standalone"].pop("vib")
    # A graph that the contract allows to be empty may have its first point by now, so both count as fine.
    others = lambda a: sorted((c["product"], c.get("dashboard", ""), c.get("panel", ""), "fine" if c["result"] in FINE else c["result"]) for c in a["checks"]
                              if c["product"] in ("sib", "tib") and c["level"] != "parity")
    before = set(others(r.s["verified"]))

    def differs(answer):
        return "; ".join(" / ".join(x) for x in sorted(set(others(answer)) - before)[:5]) or ("panels are missing" if set(others(answer)) != before else "")
    changed = differs(verify(r, k)[1])
    r.check("removing a product leaves the others alone", "FAIL" if code or changed else "PASS", message[-300:] if code else changed)
    stack.config(r)
    code, _, message = stack.iab(r, "apply", "--yes")
    changed = differs(verify(r)[1])
    r.check("adding it again works", "FAIL" if code or changed else "PASS", message[-300:] if code else changed)
    url, auth = r.s["urls"]["grafana-shared"], "Bearer " + r.s["secrets"]["token-shared"]
    now = stack.http(f"{url}/api/dashboards/uid/somebody-elses", auth=auth)
    r.check("somebody else's dashboard is untouched", "PASS" if now == r.s["foreign"] else "FAIL")


def measure(r, label):
    """One sample of every running container. A trend needs the soak test."""
    lines = dock.docker("stats", "--no-stream", "--format", "{{json .}}", *dock.owned(r.id, "container")).splitlines()
    units = {"B": 2**-20, "KiB": 2**-10, "MiB": 1, "GiB": 2**10}
    rows = []
    for x in map(json.loads, lines):
        number, unit = re.match(r"([\d.]+)(\w+)", x["MemUsage"]).groups()
        if x["PIDs"] != "0":  # stopped ones are listed too
            rows.append({"name": x["Name"].replace(f"iab-lab-{r.id}-", ""), "cpu_percent": float(x["CPUPerc"].rstrip("%")), "memory_mib": round(float(number) * units[unit], 1)})
    out = {"label": label, "at": time.time(), "containers": rows, "running": len(rows), "grafanas": sum(x["name"].endswith("grafana-1") and "mcp" not in x["name"] for x in rows),
           "memory_mib": round(sum(x["memory_mib"] for x in rows)), "cpu_percent": round(sum(x["cpu_percent"] for x in rows), 1)}
    if "tempo" in r.s["urls"]:
        out["tempo"] = tempo(r)
    r.s["usage"].append(out)
    r.save()
    return out


def tempo(r):
    """Whether Tempo leaks shows in its live heap, not in the container's memory, which also holds garbage and file cache."""
    text = urllib.request.urlopen(r.s["urls"]["tempo"] + "/metrics", timeout=30).read().decode()
    total = lambda name: sum(float(v) for v in re.findall(rf"^{name}(?:\{{[^\n]*\}})? (\S+)$", text, re.M))
    limit = json.loads(dock.docker("inspect", stack.container(r, "oib-telemetry", "tempo")))[0]["HostConfig"]["Memory"]
    goal = total("go_gc_gogc_percent") or 100  # the next collection starts when the heap has grown by this much
    return {"live_heap_mib": round(total("go_memstats_next_gc_bytes") / (1 + goal / 100) / 2**20, 1), "limit_mib": limit // 2**20,
            "collections": int(total("go_gc_duration_seconds_count")), "spans_received": int(total("tempo_distributor_spans_received_total"))}


def resources(r):
    measure(r, "at the end")
    dead = [dock.name_of("container", c) for c in dock.owned(r.id, "container") if json.loads(dock.docker("inspect", c))[0]["State"].get("OOMKilled")]
    r.check("no container ran out of memory", "FAIL" if dead else "PASS", ", ".join(dead))


def shared_only(r):
    """The products' own Grafanas are stopped: the shared one must not need them. Also says what they cost."""
    name = "the shared Grafana works without the products' own"
    own = {p: u for p, u in stack.OWN_GRAFANA.items() if f"grafana-{p}" in r.s["urls"]}
    time.sleep(20)  # let the last test's load pass
    before = measure(r, "every product with its own Grafana, and the shared one")
    try:
        for unit, service in own.values():
            stack.fault(r, unit, service)
        time.sleep(20)
        after = measure(r, "only the shared Grafana")
        k = {x: v for x, v in r.s["contract"].items() if x != "standalone"}
        code, answer = verify(r, k)
        r.check(name, "PASS" if code == 0 else "FAIL",
                "; ".join(bad(answer)[:3]) or f"saves {len(own)} containers and {before['memory_mib'] - after['memory_mib']} MiB of {before['memory_mib']}")
    finally:
        stack.restore(r)
        stack.ready(r)


# ---------------------------------------------------------------- integration

def query(r, name, expression):
    x = stack.http(f"{r.s['urls'][name]}/api/v1/query?nocache=1&query=" + urllib.parse.quote(expression))
    return {", ".join(v for k, v in sorted(m["metric"].items()) if k != "__name__"): float(m["value"][1]) for m in x["data"]["result"]}


def requests(r, seconds, name):
    """Steady shop traffic: a fixed order of requests. Returns status codes and times per path."""
    out, n, end = [], 0, time.time() + seconds
    paths = [("GET", "/items", None), ("GET", "/items/2", None), ("GET", "/users", None), ("POST", "/orders", {"user_id": 1, "item_ids": [2]}), ("GET", "/no-such-page", None)]
    while time.time() < end:
        method, path, body = paths[n % len(paths)]
        n += 1
        t = time.time()
        q = urllib.request.Request(r.s["urls"]["shop"] + path, json.dumps(body).encode() if body else None, {"Content-Type": "application/json"}, method=method)
        try:
            with urllib.request.urlopen(q, timeout=30) as x:
                x.read()
                code = x.status
        except urllib.error.HTTPError as e:
            code = e.code
        except OSError as e:
            code = 0
            r.event(f"{method} {path} got no answer after {time.time() - t:.1f} s: {e}")
        out.append((method + " " + path, code, time.time() - t))
        time.sleep(0.05)
    r.s.setdefault("traffic", {})[name] = {"requests": len(out), "codes": dict(Counter(f"{p} {c}" for p, c, _ in out)),
                                           "slowest_order_ms": round(1000 * max((t for p, _, t in out if p == "POST /orders"), default=0))}
    r.save()
    return out


EXPECTED = {"GET /items": 200, "GET /items/2": 200, "GET /users": 200, "POST /orders": 201, "GET /no-such-page": 404}


def wrong(out):
    return dict(Counter(f"{p} answered {c}" for p, c, _ in out if c != EXPECTED[p]))


def shop(r):
    """The shop's own metric in Prometheus must match the requests that were sent."""
    stack.wait("the shop in Prometheus", lambda: query(r, "oib-prometheus", 'up{job="examples"} == 1'), 60)
    metric = 'sum(app_requests_total{method="POST"})'
    before = query(r, "oib-prometheus", metric).get("", 0)
    t = time.time()
    out = requests(r, 45, "healthy")
    orders = sum(p == "POST /orders" for p, _, _ in out)
    r.check("shop: every request gets its expected answer", "FAIL" if wrong(out) else "PASS", wrong(out) or f"{len(out)} requests")
    try:
        stack.wait(f"{orders} orders in Prometheus", lambda: query(r, "oib-prometheus", metric).get("", 0) - before == orders, 45)
        r.check("shop: orders in Prometheus match those sent", "PASS", f"{orders}", time.time() - t)
    except RuntimeError as e:
        r.check("shop: orders in Prometheus match those sent", "FAIL", f"sent {orders}, Prometheus counted {query(r, 'oib-prometheus', metric).get('', 0) - before}")

    def traced():
        q = urllib.parse.quote('{ resource.service.name = "oib-demo-app" && name = "insert_order" }')
        return stack.http(f"{r.s['urls']['tempo']}/api/search?limit=500&start={int(t)}&end={int(time.time()) + 5}&q={q}").get("traces")
    try:
        stack.wait("traces of orders in Tempo", lambda: len(traced() or []) >= orders, 90)
    except RuntimeError:
        pass
    found = len(traced() or [])
    r.check("shop: orders are traced", "PASS" if found == orders else "FAIL", f"{found} traces for {orders} orders")


def tiles(r):
    """OIB's own status tiles. Two collectors are left out, so two targets are down. Alerts are counted from Prometheus's own list."""
    known = {"Prometheus": 1, "Loki": 1, "Tempo": 1, "Grafana": 1, "Blackbox": 1, "cAdvisor": 0, "Failed Scrape Targets": 2}

    def problems():
        states = Counter(a["state"] for a in stack.http(r.s["urls"]["oib-prometheus"] + "/api/v1/alerts")["data"]["alerts"])
        now = known | {"Firing Alerts": states["firing"], "Pending Alerts": states["pending"]}
        k = {"schema_version": 1, "checks": [{"product": "oib", "dashboard": "oib-internals", "panel": p, "value": v} for p, v in now.items()]}
        return bad(verify(r, k)[1], "correctness")
    last = []

    def right():
        last[:] = problems()
        return not last
    try:
        stack.wait("OIB's tiles", right, 90)
        r.check("oib: status tiles are right", "PASS")
    except RuntimeError:
        r.check("oib: status tiles are right", "FAIL", "; ".join(last))


def redis_outage(r):
    """The shop must keep selling, slowly, and it must be visible."""
    quick = r.s["traffic"]["healthy"]["slowest_order_ms"]
    errors = 'sum(app_cache_operations_total{result="error"})'
    before = query(r, "oib-prometheus", errors).get("", 0)
    t = time.time()
    stack.fault(r, "oib-demo", "redis")
    out = requests(r, 45, "redis stopped")
    slow = r.s["traffic"]["redis stopped"]["slowest_order_ms"]
    orders = [c for p, c, _ in out if p == "POST /orders"]
    r.check("redis outage: orders still succeed", "PASS" if orders and set(orders) == {201} else "FAIL", f"{dict(Counter(orders))}")
    r.check("redis outage: orders get slower", "PASS" if slow > max(3 * quick, 500) else "FAIL", f"{quick} ms before, {slow} ms during")
    try:
        stack.wait("cache errors", lambda: query(r, "oib-prometheus", errors).get("", 0) > before, 45)
        r.check("redis outage: visible in Prometheus", "PASS")
    except RuntimeError as e:
        r.check("redis outage: visible in Prometheus", "FAIL", e)
    back = time.time()
    stack.restore(r)
    stack.healthy(r.s["urls"]["shop"] + "/health")

    def fast():
        out = requests(r, 5, "recovered")
        return not wrong(out) and r.s["traffic"]["recovered"]["slowest_order_ms"] < max(2 * quick, 300)
    try:
        stack.wait("fast orders", fast, 60)
        r.check("redis outage: recovers", "PASS", f"{time.time() - back:.0f} s after the restart", time.time() - t)
    except RuntimeError as e:
        r.check("redis outage: recovers", "FAIL", e)


def delivery(r):
    """Falco's alerts go through Falcosidekick to Loki, once each and soon."""
    n, t = 50, time.time()
    for i in range(n):
        stack.http(r.s["urls"]["sidekick"] + "/", data.falco_event(i))
    q = 'sum(count_over_time({source="syscall",rule="Lab delivery test",hostname="lab-sensor",tags=~".*mitre_discovery.*"}[10m]))'

    def count():
        x = stack.http(r.s["urls"]["loki"] + "/loki/api/v1/query?query=" + urllib.parse.quote(q))["data"]["result"]
        return int(x[0]["value"][1]) if x else 0
    try:
        stack.wait("alerts in Loki", lambda: count() >= n, 30)
    except RuntimeError:
        pass
    took = time.time() - t
    time.sleep(3)  # a duplicate would arrive about now
    r.s["ingestion_delay_seconds"] = round(took, 1)
    r.check("sib: every alert reaches Loki once", "PASS" if count() == n else "FAIL", f"{count()} of {n} after {took:.1f} s", took)


def sensors(r):
    """SIB's own Sensor Health query, against counters that the lab controls."""
    f = r.dir / "src/sib/grafana/provisioning/dashboards/loki/sensor-health.json"
    names = ["sib: a healthy sensor is healthy", "sib: a sensor that loses events is degraded", "sib: a silent sensor is unavailable"]
    if not f.exists():
        for n in names:
            r.check(n, "FAIL", "this SIB has no Sensor Health dashboard")
        return
    table = next(p for p in json.loads(f.read_text())["panels"] if p["title"] == "Sensors")
    names_by_ref = table["transformations"][1]["options"]["renameByName"]
    expression = next(t["expr"] for t in table["targets"] if names_by_ref[f"Value #{t['refId']}"] == "State").replace("$host", ".*")
    state = lambda: next(iter(query(r, "sib-prometheus", expression).values()), None)
    folder, counters = r.dir / "fakes", {"events": 0, "drops": 0}

    def shown(name, tile):
        """The same answer through Toolbox's copy of the dashboard. The counters go on, or the sensor would seem idle."""
        k = {"schema_version": 1, "checks": [{"product": "sib", "dashboard": "sib-sensor-health", "panel": tile, "value": 1}]}

        def step():
            counters["events"] += 1000
            data.falco(folder, **counters)
            return not bad(verify(r, k)[1], "correctness")
        try:
            stack.wait(name, step, 60)
            return True
        except RuntimeError:
            return False

    def run(name, want, drops, seconds):
        def step():
            counters["events"] += 1000
            counters["drops"] += drops
            data.falco(folder, **counters)
            time.sleep(1)
            return state() == want
        t = time.time()
        try:
            stack.wait(name, step, seconds)
            r.check(name, "PASS", "", time.time() - t)
        except RuntimeError:
            r.check(name, "FAIL", f"the state is {state()}, expected {want}", time.time() - t)
    run(names[0], 2, 0, 90)
    copy_ = "sib: the shared Sensor Health shows a healthy sensor"
    r.check(copy_, "PASS" if shown(copy_, "Healthy") else "FAIL")
    r.event("fault: the sensor loses 10% of its events")
    run(names[1], 1, 100, 120)
    r.event("fault: the sensor is silent")
    (folder / "metrics.txt").unlink()
    t = time.time()
    try:
        stack.wait(names[2], lambda: state() == 0, 240)
        r.check(names[2], "PASS", "", time.time() - t)
    except RuntimeError:
        r.check(names[2], "FAIL", f"the state is {state()}")


def real_scan(r):
    """VIB scans a real image. Trivy's own report, read here, says what the dashboard must show."""
    t = time.time()
    r.event(f"VIB scans {data.IMAGE}")
    stack.compose(r, "vib", "exec", "-T", "vib-scanner", "python", "scanner.py", "--once", timeout=900)
    raw = stack.compose(r, "vib", "exec", "-T", "vib-scanner", "trivy", "image", "--quiet", "--format", "json", "--skip-db-update", "--timeout", "5m",  # VIB's TRIVY_TIMEOUT has no unit
                        "--platform", "linux/amd64",
                        "--image-src", "remote", data.IMAGE_DIGEST, timeout=300)
    found = {(v["VulnerabilityID"], v["PkgName"], x["Target"]): v["Severity"] for x in json.loads(raw)["Results"] for v in x.get("Vulnerabilities") or []}
    real, made_up = Counter(found.values()), Counter(f[2] for f in data.FINDINGS)
    if not found:
        return r.check("vib: a real scan reaches the dashboard", "FAIL", "Trivy found nothing in an image that has known vulnerabilities")
    k = {"schema_version": 1, "checks": [{"product": "vib", "dashboard": "vib-overview", "panel": f"{s} CVEs", "value": real[s.upper()] + made_up[s.upper()]}
                                         for s in ("Critical", "High", "Medium")]}
    problems = lambda: bad(verify(r, k)[1], "correctness")
    try:
        stack.wait("the scan in the dashboard", lambda: not problems(), 60)
        r.check("vib: a real scan reaches the dashboard", "PASS", dict(real), time.time() - t)
    except RuntimeError:
        r.check("vib: a real scan reaches the dashboard", "FAIL", "; ".join(problems()), time.time() - t)
    shape = lambda host: {(m["metric"]["__name__"], *sorted(m["metric"].keys() - {"__name__"})) for m in stack.http(
        r.s["urls"]["vib"] + "/api/v1/query?nocache=1&query=" + urllib.parse.quote('last_over_time({__name__=~"vib_.*",host="%s"}[8h]) keep_metric_names' % host))["data"]["result"]}
    a, b = shape("lab"), shape("lab-docker")
    r.check("the made-up scan has the shape of a real one", "PASS" if a == b else "FAIL", sorted(a ^ b) or "")


def supply_chain(r):
    """VIB's SBOM of the scanned image goes into DEPS, which asks TIB about what it finds."""
    name = "VIB's SBOM leads DEPS to a known-exploited CVE from TIB"
    files = stack.compose(r, "vib", "exec", "-T", "vib-scanner", "sh", "-c", "ls /sboms/lab-docker--*").split()
    if len(files) != 1:
        return r.check(name, "FAIL", f"VIB wrote {len(files)} SBOMs for one image")
    sbom = json.loads(stack.compose(r, "vib", "exec", "-T", "vib-scanner", "cat", files[0]))
    stack.deps(r, "sboms?project=lab-image&release=1", sbom)
    stack.deps(r, "refresh", {})
    rows = stack.deps(r, "findings?project=lab-image")
    seen = [(x["cves"], x["name"], x["kev"], x["epss"]) for x in rows]
    want = [([data.IMAGE_CVE], "pip", True, data.EPSS[data.IMAGE_CVE])]
    r.check(name, "PASS" if seen == want else "FAIL", f"{len(sbom['components'])} components, {seen}")


def restarts(r):
    """Every store and the shared Grafana, one after another. Data and dashboards must survive."""
    for unit, service in (("shared", "grafana"), ("sib", "loki"), ("vib", "vib-victoriametrics"), ("tib", "tib-victoriametrics"), ("oib-metrics", "prometheus")):
        name, t = f"survives a restart: {unit}/{service}", time.time()
        try:
            stack.fault(r, unit, service)
            stack.restore(r)
            stack.ready(r)
            last = []

            def same():
                last[:] = [p for p in bad(verify(r)[1], "correctness")]
                return not last
            stack.wait("correct dashboards", same, 60)
            r.check(name, "PASS", "", time.time() - t)
        except RuntimeError as e:
            r.check(name, "FAIL", f"{e} {'; '.join(last[:3])}")


def interrupted(r):
    """Kill iab in the middle of an apply, then run it again."""
    stack.config(r, ["sib"])
    stack.iab(r, "apply", "--yes", "--remove")
    stack.config(r)
    p = subprocess.Popen([str(r.dir / "bin/iab"), "-c", str(r.dir / "iab/iab.yaml"), "--non-interactive", "apply", "--yes"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, env=dock.compose_env({}))
    for _ in range(3):
        p.stderr.readline()  # one line per finished step
    unfinished = p.poll() is None
    p.kill()
    p.wait()
    r.event("fault: iab apply was killed")
    code, _, message = stack.iab(r, "apply", "--yes")
    code2, plan, _ = stack.iab(r, "plan")
    done = code == 0 and code2 == 0 and all(c["action"] == "UNCHANGED" for c in plan["changes"])
    r.check("an interrupted apply can be finished", "PASS" if done and unfinished else "FAIL", message[-300:] if code else "" if unfinished else "iab was faster than the interruption")


def upgrade(r):
    """The released Toolbox installs its dashboards. The one under test must bring them up to date."""
    name = "an upgrade from the released dashboards gives the right numbers"
    tag = stack.released_tag()
    if not tag:
        return r.check(name, "SKIPPED", "this clone has no tag of a released Toolbox, get them with: git fetch --tags", required=False)
    stack.build_iab(r, "iab-released", released=tag)
    r.s["versions"]["toolbox, upgraded from"] = {"commit": stack.git(stack.ROOT, "rev-parse", tag + "^{commit}", text=True).strip(), "version": tag[1:]}
    stack.iab(r, "apply", "--yes", "--remove")
    stack.config(r, ["tib"])
    stack.iab(r, "apply", "--yes", "--remove")
    stack.config(r)
    code, _, message = stack.iab(r, "apply", "--yes", binary="iab-released")
    if code:
        return r.check(name, "FAIL", f"the released version: {message[-300:]}")
    old = len(bad(verify(r)[1], "correctness"))
    r.event(f"released dashboards are in place, {old} numbers are wrong")
    plan = stack.iab(r, "plan")[1]
    updates = sum(c["action"] == "UPDATE" for c in plan["changes"])
    code, _, message = stack.iab(r, "apply", "--yes")
    left = [] if code else bad(verify(r)[1], "correctness")
    r.check(name, "FAIL" if code or left or not updates else "PASS", message[-300:] if code else "; ".join(left[:3]) or f"{updates} dashboards updated, wrong numbers before: {old}, after: 0")


def bad_token(r):
    f = r.dir / "iab/token-shared"
    good = f.read_text()
    f.write_text("glsa_invalid0000000000000000000000_00000000")
    try:
        code, _, message = stack.iab(r, "apply", "--yes")
        r.check("a wrong token is refused clearly", "PASS" if code == 1 and "token was rejected" in message and "glsa_" not in message else "FAIL", f"exit {code}: {message[-200:]}")
    finally:
        f.write_text(good)


def growth(samples):
    """Containers that use more and more memory: the last quarter against the second one. The first is the warm-up."""
    out, q = [], len(samples) // 4
    if q < 2:
        return ["the run was too short to tell"]
    middle = lambda part, name: statistics.median(c["memory_mib"] for s in part for c in s["containers"] if c["name"] == name)
    for name in sorted(set.intersection(*({c["name"] for c in s["containers"]} for s in samples))):
        early, late = middle(samples[q:2 * q], name), middle(samples[-q:], name)
        if late > early * 1.3 and late - early > 50:
            out.append(f"{name}: {early:.0f} to {late:.0f} MiB")
    return out


def soak(r):
    """Steady traffic for DURATION. Every order, every alert and every known number must stay right."""
    seconds = stack.soak_seconds()
    r.event(f"soak for {seconds // 60} minutes")
    # SIB's numbers move with the clock, so only products whose numbers stay the same are compared
    k = {"schema_version": 1, "empty": r.s["contract"]["empty"], "checks": [c for c in r.s["contract"]["checks"] if c["product"] in ("vib", "tib", "deps")]}
    alive = {c: json.loads(dock.docker("inspect", c))[0]["State"]["StartedAt"] for c in dock.owned(r.id, "container")}
    bad_orders, wrong_numbers, sent, rounds, end = Counter(), Counter(), 0, 0, time.time() + seconds
    while time.time() < end:
        out = requests(r, 45, "soak")
        bad_orders.update(wrong(out))
        for _ in range(10):
            stack.http(r.s["urls"]["sidekick"] + "/", data.falco_event(sent))
            sent += 1
        if rounds % 5 == 0:
            stack.scan_vib(r, data.FINDINGS, time.time())
            measure(r, f"soak, minute {(seconds - (end - time.time())) / 60:.0f}")
            wrong_numbers.update(p for p in bad(verify(r, k)[1], "correctness"))
        rounds += 1
    time.sleep(10)
    x = stack.http(r.s["urls"]["loki"] + "/loki/api/v1/query?query=" + urllib.parse.quote(
        f'sum(count_over_time({{source="syscall",rule="Lab delivery test"}}[{seconds + 600}s]))'))["data"]["result"]
    got = int(x[0]["value"][1]) if x else 0
    r.check("soak: every request gets its expected answer", "FAIL" if bad_orders else "PASS", dict(bad_orders) or f"{rounds} rounds")
    r.check("soak: every alert reaches Loki once", "PASS" if got == sent else "FAIL", f"{got} of {sent}")
    r.check("soak: the numbers stay right", "FAIL" if wrong_numbers else "PASS", dict(wrong_numbers))
    restarted = [dock.name_of("container", c) for c, at in alive.items() if json.loads(dock.docker("inspect", c))[0]["State"]["StartedAt"] != at]
    r.check("soak: no container restarted", "FAIL" if restarted else "PASS", ", ".join(restarted))
    more = growth([u for u in r.s["usage"] if u["label"].startswith("soak")])
    r.check("soak: memory doesn't keep growing", "UNKNOWN" if more else "PASS", "; ".join(more))


def pictures(r):
    """What an operator sees, made by Grafana itself. For the report: nothing is judged by a picture."""
    name = "pictures of the dashboards"
    stack.compose(r, "shared", "up", "-d", "--quiet-pull", "renderer")
    url, auth = r.s["urls"]["grafana-shared"], {"Authorization": "Bearer " + r.s["secrets"]["token-shared"]}
    folder, missing = r.dir / "pictures", []
    folder.mkdir(exist_ok=True)
    wanted = [("sib", "risk-scores", 1400), ("sib", "mitre-attack", 1200), ("vib", "overview", 1400),
              ("tib", "overview", 1200), ("deps", "exposure", 1200), ("oib", "internals", 1400)]
    # Toolbox gives its copies IDs of their own, such as iab-lab-vib-default-overview
    have = [d["uid"] for d in stack.http(f"{url}/api/search?type=dash-db&limit=500", auth=auth["Authorization"])]
    for product, board, height in [w for w in wanted if w[0] in r.s["configured"]]:
        uid = f"{product}-{board}"
        real = next((x for x in have if f"-{product}-" in x and x.endswith("-" + board)), None)
        if not real:
            missing.append(f"no dashboard {uid}")
            continue

        def shoot():
            q = urllib.request.Request(f"{url}/render/d/{real}?width=1500&height={height}&kiosk=true&tz=UTC", headers=auth)
            with urllib.request.urlopen(q, timeout=90) as x:
                body = x.read()
            return body if body[:4] == b"\x89PNG" else None
        try:
            (folder / f"{uid}.png").write_bytes(stack.wait(f"a picture of {uid}", shoot, 60))
        except RuntimeError as e:
            missing.append(str(e)[:150])
    stack.compose(r, "shared", "stop", "renderer")
    pictures = [f.read_bytes() for f in folder.glob("*.png")]
    made = len(pictures)
    if len(set(pictures)) != made:
        missing.append("some pictures are the same, probably an error page")
    r.check(name, "UNKNOWN" if missing or not made else "PASS", "; ".join(missing) or f"{made} in screenshots/", required=False)


SMOKE = [("provision", provision), ("stale feed", stale_feed), ("dashboards", dashboards), ("self-test", self_test),
         ("outage", outage), ("removal", removal), ("resources", resources)]
INTEGRATION = SMOKE[:-1] + [("shop", shop), ("tiles", tiles), ("HIB", ai.scenarios), ("redis outage", redis_outage), ("delivery", delivery), ("sensors", sensors), ("pictures", pictures), ("restarts", restarts),
                            ("shared only", shared_only), ("interrupted apply", interrupted), ("wrong token", bad_token), ("upgrade", upgrade),
                            ("real scan", real_scan),  # last, it changes VIB's numbers
                            ("supply chain", supply_chain), ("resources", resources)]
SOAK = [("provision", provision), ("stale feed", stale_feed), ("soak", soak), ("resources", resources)]
FULL = [s for s in INTEGRATION if s[0] not in ("real scan", "supply chain", "resources")] + [("backup", backup.scenario)] + fleet.STEPS + INTEGRATION[-3:]
PROFILES = {"smoke": SMOKE, "integration": INTEGRATION, "soak": SOAK, "full": FULL,
            "distributed": [("provision", provision), ("separate", distributed.separate), ("dashboards", dashboards), ("server lost", distributed.server_lost)]}
ALWAYS = ["cleanup", "isolation: nothing else on this Docker changed", "no secrets in the artifacts"]
REQUIRED = {"smoke": ["apply", "a second apply has nothing to do", "detects a stale feed", "dashboards: connectivity", "dashboards: parity",
                      "dashboards: correctness", "detects a wrong vulnerability count", "detects an unexpected empty panel",
                      "detects a dashboard that adds up running totals", "a changed dashboard needs a decision", "--overwrite restores it",
                      "detects an unavailable data source", "recovers when the data source is back", "removing a product leaves the others alone",
                      "adding it again works", "somebody else's dashboard is untouched", "no container ran out of memory"]}
REQUIRED["integration"] = REQUIRED["smoke"] + (ai.NAMES if os.getenv("LIVE_AI") == "1" else []) + [
    "shop: every request gets its expected answer", "shop: orders in Prometheus match those sent", "shop: orders are traced", "oib: status tiles are right",
    "redis outage: orders still succeed", "redis outage: orders get slower", "redis outage: visible in Prometheus", "redis outage: recovers",
    "sib: every alert reaches Loki once", "sib: a healthy sensor is healthy", "sib: a sensor that loses events is degraded", "sib: a silent sensor is unavailable", "sib: the shared Sensor Health shows a healthy sensor",
    "VIB's SBOM leads DEPS to a known-exploited CVE from TIB", "vib: a real scan reaches the dashboard", "the made-up scan has the shape of a real one",
    *(f"survives a restart: {x}" for x in ("shared/grafana", "sib/loki", "vib/vib-victoriametrics", "tib/tib-victoriametrics", "oib-metrics/prometheus")),
    "the shared Grafana works without the products' own",
    "an interrupted apply can be finished", "a wrong token is refused clearly"]


REQUIRED["full"] = REQUIRED["integration"] + backup.NAMES + fleet.REQUIRED
REQUIRED["distributed"] = distributed.REQUIRED
REQUIRED["soak"] = ["apply", "soak: every request gets its expected answer", "soak: every alert reaches Loki once", "soak: the numbers stay right",
                    "soak: no container restarted", "soak: memory doesn't keep growing", "no container ran out of memory"]


def required(profile):
    return REQUIRED.get(profile, []) + ALWAYS
