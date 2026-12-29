"""What each profile proves. A check function reports through r.check(name, result, detail)."""

import copy
import json
import time

import dock
import seed as data
import stack

FINE = ("PASS", "EMPTY_EXPECTED", "NOT_APPLICABLE")


def verify(r, contract=None, level="correctness", name="verify"):
    """iab's own verification against the contract."""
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
    others = lambda a: sorted((c["product"], c.get("dashboard", ""), c.get("panel", ""), c["result"]) for c in a["checks"]
                              if c["product"] in ("sib", "tib"))
    same = others(verify(r, k)[1]) == others(r.s["verified"])
    r.check("removing a product leaves the others alone", "PASS" if code == 0 and same else "FAIL", message[-300:] if code else "" if same else "the other products' results changed")
    stack.config(r)
    code, _, message = stack.iab(r, "apply", "--yes")
    back = others(verify(r)[1]) == others(r.s["verified"])
    r.check("adding it again works", "PASS" if code == 0 and back else "FAIL", message[-300:] if code else "")
    url, auth = r.s["urls"]["grafana-shared"], "Bearer " + r.s["secrets"]["token-shared"]
    now = stack.http(f"{url}/api/dashboards/uid/somebody-elses", auth=auth)
    r.check("somebody else's dashboard is untouched", "PASS" if now == r.s["foreign"] else "FAIL")


def resources(r):
    """One sample after the tests. A trend needs the soak test."""
    ids = dock.owned(r.id, "container")
    lines = dock.docker("stats", "--no-stream", "--format", "{{json .}}", *ids).splitlines()
    r.s["usage"].append({"at": time.time(), "containers": [
        {"name": x["Name"].replace(f"iab-lab-{r.id}-", ""), "cpu": x["CPUPerc"], "memory": x["MemUsage"].split(" / ")[0]} for x in map(json.loads, lines)]})
    dead = [dock.name_of("container", c) for c in ids if json.loads(dock.docker("inspect", c))[0]["State"].get("OOMKilled")]
    r.check("no container ran out of memory", "FAIL" if dead else "PASS", ", ".join(dead))


SMOKE = [("provision", provision), ("stale feed", stale_feed), ("dashboards", dashboards), ("self-test", self_test),
         ("outage", outage), ("removal", removal), ("resources", resources)]
PROFILES = {"smoke": SMOKE}
ALWAYS = ["cleanup", "isolation: nothing else on this Docker changed", "no secrets in the artifacts"]
REQUIRED = {"smoke": ["apply", "a second apply has nothing to do", "detects a stale feed", "dashboards: connectivity", "dashboards: parity",
                      "dashboards: correctness", "detects a wrong vulnerability count", "detects an unexpected empty panel",
                      "detects a dashboard that adds up running totals", "a changed dashboard needs a decision", "--overwrite restores it",
                      "detects an unavailable data source", "recovers when the data source is back", "removing a product leaves the others alone",
                      "adding it again works", "somebody else's dashboard is untouched", "no container ran out of memory"]}


def required(profile):
    return REQUIRED.get(profile, []) + ALWAYS
