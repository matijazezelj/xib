"""Made-up data and the numbers it must lead to.

Expected values are counted from the lists here, never read from a query or a dashboard.
"""

import gzip
import json
import random
import time
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone

SEED = 20261229
# cve, image, severity, package, fixed, CVSS
FINDINGS = [
    ("CVE-2099-0001", "shop/web:1", "CRITICAL", "libexample", True, 9.8),
    ("CVE-2099-0001", "shop/api:1", "CRITICAL", "libexample", True, 9.8),
    ("CVE-2099-0002", "shop/web:1", "HIGH", "libother", False, 8.1),
    ("CVE-2099-0004", "shop/web:1", "HIGH", "libthird", True, 7.5),
    ("CVE-2099-0004", "shop/api:1", "HIGH", "libthird", True, 7.5),
    ("CVE-2099-0004", "shop/db:1", "HIGH", "libthird", True, 7.5),
    ("CVE-2099-0003", "shop/db:1", "MEDIUM", "libfourth", False, 5.0),
    ("CVE-2099-0099", "shop/db:1", "LOW", "libfifth", False, 2.0),   # in no feed
]
CLEAN = ["shop/static:1"]
KEV = {"CVE-2099-0001": "Known", "CVE-2099-0002": "Unknown", "CVE-2099-0050": "Unknown"}
EPSS = {"CVE-2099-0001": 0.91, "CVE-2099-0002": 0.20, "CVE-2099-0003": 0.0, "CVE-2099-0004": 0.60, "CVE-2099-0050": 0.95}
SEVERITIES = ("UNKNOWN", "LOW", "MEDIUM", "HIGH", "CRITICAL")
HOSTS = ("web-1", "web-2", "db-1")
# Tile on SIB's MITRE dashboard: Falco tag
TACTICS = {"🚪 Initial Access": "initial_access", "⚡ Execution": "execution", "🔄 Persistence": "persistence",
           "⬆️ Privilege Escalation": "privilege_escalation", "🥷 Defense Evasion": "defense_evasion", "🔑 Credential Access": "credential_access",
           "🔍 Discovery": "discovery", "🔀 Lateral Movement": "lateral_movement", "📦 Collection": "collection",
           "📡 Command & Control": "command_and_control", "📤 Exfiltration": "exfiltration", "💥 Impact": "impact"}
PRIORITIES = ("Critical", "Error", "Warning", "Notice", "Notice")


def post(url, body, kind="application/json"):
    request = urllib.request.Request(url, body, {"Content-Type": kind})
    with urllib.request.urlopen(request, timeout=30) as r:
        return r.status


def vib_lines(findings, clean=(), now=None):
    """The lines VIB's scanner writes after a full scan. The integration profile compares them
    with a real scan, so a change in VIB can't leave this behind."""
    ts = (now or time.time()) - 60
    ms, out = int(ts * 1000), []
    images = sorted({f[1] for f in findings} | set(clean))
    for image in images:
        mine = [f for f in findings if f[1] == image]
        n = Counter((f[2], f[4]) for f in mine)
        for s in SEVERITIES:
            for fix in (True, False):
                out.append(f'vib_vulnerabilities_total{{image="{image}",severity="{s}",has_fix="{str(fix).lower()}",host="lab"}} {n[s, fix]} {ms}')
        for cve, _, s, package, fix, score in mine:
            out.append(f'vib_cve_info{{image="{image}",cve_id="{cve}",package="{package}",severity="{s}",has_fix="{str(fix).lower()}",host="lab"}} {score} {ms}')
        out += [f'vib_scan_timestamp{{image="{image}",host="lab"}} {ts} {ms}',
                f'vib_image_vulnerabilities_total{{image="{image}",host="lab"}} {len(mine)} {ms}',
                f'vib_scan_errors_total{{image="{image}",host="lab"}} 0 {ms}']
    return out + [f"vib_images_scanned_total {len(images)} {ms}", f"vib_total_vulnerabilities {len(findings)} {ms}",
                  f"vib_last_scan_timestamp {ts} {ms}"]


def feeds(folder, epss_age_days=0):
    """KEV and EPSS files in the shape of the real ones, with fictional entries."""
    now = datetime.now(timezone.utc)
    kev = {"title": "Made up for the lab", "catalogVersion": now.strftime("%Y.%m.%d"), "dateReleased": now.isoformat(),
           "count": len(KEV), "vulnerabilities": [
               {"cveID": cve, "vendorProject": "Example", "product": "Example", "vulnerabilityName": "Example",
                "dateAdded": (now - timedelta(days=10)).strftime("%Y-%m-%d"), "shortDescription": "Fictional.",
                "requiredAction": "None.", "dueDate": (now + timedelta(days=10)).strftime("%Y-%m-%d"),
                "knownRansomwareCampaignUse": ransomware, "notes": "", "cwes": []} for cve, ransomware in KEV.items()]}
    day = now - timedelta(days=epss_age_days)
    rows = "".join(f"{cve},{score:.5f},{score:.5f}\n" for cve, score in EPSS.items())
    csv = f"#model_version:lab,score_date:{day.strftime('%Y-%m-%dT%H:%M:%SZ')}\ncve,epss,percentile\n{rows}"
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o755)
    for name, data in (("kev.json", json.dumps(kev).encode()), ("epss.csv.gz", gzip.compress(csv.encode()))):
        (folder / name).write_bytes(data)
        (folder / name).chmod(0o644)


def events(seed=SEED, count=1000):
    """Security events as (age in seconds, host, priority, rule, tag), 600 of them in the last hour."""
    r = random.Random(seed)
    out = []
    for i in range(count):
        low, high = (60, 3540) if i < count * 6 // 10 else (3660, 86000)
        out.append((r.uniform(low, high), HOSTS[i % 3], PRIORITIES[i % 5], f"Lab rule {i % 7}", "mitre_" + list(TACTICS.values())[i % 12]))
    return out


def hib_events(count=60):
    """What HIB writes to its log, as (age, host, event, severity, fields). See SIB's hib-events-spec.md."""
    out = []
    for i in range(count):
        host, age = HOSTS[i % 2], 70 + i * 50
        session = f"w_{i:016x}"
        out.append((age, host, "daemon.alive", "info", {"hib_version": "0.0.0"}))
        if i % 4 == 0:
            out.append((age, host, "session.start", "info", {"session_id": session, "agent": "claude", "model": "none", "scope": f"hib-{session}-00000000.scope"}))
        if i % 10 == 0:
            out.append((age, host, "tool.permission", "warning", {"session_id": session, "decision": "deny"}))
        if i % 20 == 0:
            out.append((age, host, "protected.reverted", "critical", {"session_id": session}))
    return out


def push_events(loki, now, seed=SEED):
    streams = {}

    def add(age, line, **labels):
        streams.setdefault(tuple(sorted(labels.items())), []).append([str(int((now - age) * 1e9)), line])
    for n, (age, host, priority, rule, tag) in enumerate(sorted(events(seed), reverse=True)):
        add(age, f"{priority} {rule}: made up for the lab, number {n}", source="syscall", hostname=host, priority=priority, rule=rule, tags=tag)
    for age, host, event, severity, fields in hib_events():
        add(age, json.dumps({"event": event, "severity": severity} | fields), source="hib", hostname=host, event=event, severity=severity)
    for n in range(300):
        add(65 + n * 11, f"GET /items {n}", collector="alloy", host=HOSTS[n % 3], job="docker")
    body = {"streams": [{"stream": dict(k), "values": sorted(v)} for k, v in streams.items()]}
    post(f"{loki}/loki/api/v1/push", json.dumps(body).encode())


EMPTY = [
    ("vib", "vib-overview", "no scan failed", ["Failed Scans"]),
    ("tib", "tib-overview", "no file was imported", ["Oldest Import"]),
    ("tib", "tib-overview", "TIB started a moment ago, and one step of this graph is up to half an hour",
     ["Known-exploited CVEs Over Time", "CVEs With EPSS Above 50% Over Time"]),
    ("tib", "tib-feeds", "needs scores from two different days", ["Biggest EPSS Rises, Last 7 Days"]),
    ("sib", "sib-fleet-overview", "smoke has no servers", ["Hosts with Metrics", "CPU Usage by Host", "Memory Usage by Host", "Disk Usage by Host", "Network Traffic by Host"]),
    ("sib", "sib-coding-agents", "smoke has no sensor that sees coding agents",
     ["Falco coding-agent hits", "Falco coding-agent hits by rule", "Falco coding-agent hits by session", "Falco coding-agent alerts"]),
    ("sib", "sib-coding-agents", "no setup problem was made up", ["HIB setup problems"]),
]


def contract(now, products):
    """What the panels must show, for iab verify."""
    severity = Counter(f[2] for f in FINDINGS)
    mine = {f[0] for f in FINDINGS}
    checks = []
    empty = [{"product": p, "dashboard": d, "panel": t, "reason": why} for p, d, why, panels in EMPTY if p in products for t in panels]

    def add(product, dashboard, panel, **want):
        if product in products:
            checks.append({"product": product, "dashboard": dashboard, "panel": panel, **want})
    for s in ("Critical", "High", "Medium"):
        add("vib", "vib-overview", f"{s} CVEs", value=severity[s.upper()])
    add("vib", "vib-overview", "Images Scanned", value=len({f[1] for f in FINDINGS} | set(CLEAN)))
    add("vib", "vib-overview", "Scan Errors", value=0)
    add("tib", "tib-overview", "Your Known-exploited CVEs", value=len(mine & KEV.keys()))
    add("tib", "tib-overview", "Total KEV Catalog", value=len(KEV))
    add("tib", "tib-overview", "EPSS Above 50%", value=sum(EPSS.get(c, 0) > 0.5 for c in mine))
    add("tib", "tib-overview", "Feed Status", values={"cisa-kev": 1, "epss": 1})
    # Fixed bounds: with a moving hour, events would leave the window during the run.
    end = int(now * 1000)
    for window, seconds in (("1h", 3600), ("24h", 86400)):
        for host in (None, "web-1"):
            hits = [e for e in events() if e[0] < seconds and host in (None, e[1])]
            by = Counter(e[2] for e in hits)
            common = {"from": str(end - seconds * 1000), "to": str(end)} | ({"vars": {"hostname": host}} if host else {})
            board = "sib-security-overview"
            add("sib", board, "Total Events", value=len(hits), **common)
            add("sib", board, "Critical/Error Events", value=by["Critical"] + by["Error"], **common)
            add("sib", board, "Warning Events", value=by["Warning"], **common)
            add("sib", board, "Notice Events", value=by["Notice"], **common)
            add("sib", board, "Events by Priority", values=dict(by), **common)
            if not host:
                add("sib", "mitre-attack", "🚨 Critical", value=by["Critical"], **common)
                add("sib", "mitre-attack", "⚠️ Error", value=by["Error"], **common)
                for tile, tag in TACTICS.items():
                    add("sib", "mitre-attack", tile, value=sum(e[4] == "mitre_" + tag for e in hits), **common)
            add("sib", board, "Events by Rule", values=dict(Counter(e[3] for e in hits)), **common)
    hib = [e for e in hib_events() if e[0] < 3600]
    common = {"from": str(end - 3600 * 1000), "to": str(end)}
    kinds = Counter(e[2] for e in hib)
    for panel, n in (("HIB daemons up", 2), ("Critical HIB events", kinds["protected.reverted"]), ("Denied tool calls", kinds["tool.permission"])):
        add("sib", "sib-coding-agents", panel, value=n, **common)
    add("sib", "sib-fleet-overview", "Active Hosts", value=len(HOSTS), **common)
    add("sib", "sib-fleet-overview", "Logs Collected", value=300, **common)
    return {"schema_version": 1, "checks": checks, "empty": empty}
