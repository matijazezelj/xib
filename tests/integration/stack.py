"""Fetches, isolates and starts the products, and talks to the shared Grafana."""

import base64
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import dock
import seed as data

ROOT = Path(__file__).resolve().parents[2]
GRAFANA = "grafana/grafana:13.4.0"
FEEDS = "python:3.15-alpine"
# product: Compose files, services that are started, settings, networks of other products it joins
PRODUCTS = {
    "sib": (["storage/compose-grafana.yaml"], ["loki", "prometheus"], {}),
    "vib": (["docker-compose.yml"], ["vib-victoriametrics", "vib-grafana"], {"SCAN_ON_STARTUP": "false"}),
    "tib": (["docker-compose.yml", "docker-compose.vib.yml"], None, {
        "SYNC_ON_STARTUP": "false", "KEV_FEED_URL": "http://lab-feeds:8000/kev.json", "EPSS_FEED_URL": "http://lab-feeds:8000/epss.csv.gz"}),
}
ENDPOINTS = {"sib": {"loki": "http://sib-loki:3100", "prometheus": "http://sib-prometheus:9090"},
             "vib": {"metrics": "http://vib-victoriametrics:8428"}, "tib": {"metrics": "http://tib-victoriametrics:8428"}}
EMPTY = {"sib": ("sib-scraper-tls-grafana",)}  # client certificates, only used with MTLS_ENABLED=true
OWN_GRAFANA = {"vib": "vib-grafana", "tib": "tib-grafana"}


# ---------------------------------------------------------------- sources

def candidates():
    """LAB_SOURCES="sib=../sib@my-branch" tests that commit in place of the released one."""
    out = {}
    for item in os.getenv("LAB_SOURCES", "").split():
        m = re.fullmatch(r"([a-z0-9-]+)=(.+)@([^@]+)", item)
        if not m:
            sys.exit(f"LAB_SOURCES: {item!r} is not product=folder@commit")
        out[m[1]] = (Path(m[2]).expanduser().resolve(), m[3])
    return out


def pinned(product):
    """Repository and commit from Toolbox's own catalogue."""
    text = (ROOT / f"catalogue/{product}/in-a-box.yaml").read_text()
    return re.search(r"repository: (\S+)", text)[1], re.search(r"revision: (\w+)", text)[1], re.search(r"version: (\S+)", text[text.index("source:"):])[1]


def git(folder, *args, **kw):
    return subprocess.run(["git", "-C", str(folder), *args], capture_output=True, check=True, **kw).stdout


def clone_of(product, commit):
    """A local clone that has the commit, if there is one. LAB_REPOS is a folder with clones."""
    folder = Path(os.getenv("LAB_REPOS", ROOT.parent)) / product
    if (folder / ".git").exists() and subprocess.run(["git", "-C", str(folder), "cat-file", "-e", commit + "^{commit}"], capture_output=True).returncode == 0:
        return folder


def missing_sources(profile):
    out = []
    for product, (folder, ref) in candidates().items():
        if product not in PRODUCTS:
            out.append(f"LAB_SOURCES: {product} is not in the lab")
        elif subprocess.run(["git", "-C", str(folder), "rev-parse", "--verify", ref + "^{commit}"], capture_output=True).returncode:
            out.append(f"LAB_SOURCES: {folder} has no commit {ref}")
    for product in PRODUCTS.keys() - candidates().keys():
        repo, commit, _ = pinned(product)
        if not clone_of(product, commit) and subprocess.run(["git", "ls-remote", "-q", repo, "HEAD"], capture_output=True, timeout=30).returncode:
            out.append(f"{product}: neither a local clone in LAB_REPOS nor {repo} is available")
    return out


def fetch(r, product):
    """Exports one commit. Working folders are never used, so uncommitted work is neither tested nor touched."""
    target = r.dir / "src" / product
    target.mkdir(parents=True)
    if product in candidates():
        folder, ref = candidates()[product]
        commit, version = git(folder, "rev-parse", ref + "^{commit}", text=True).strip(), "candidate"
    else:
        repo, commit, version = pinned(product)
        folder = clone_of(product, commit)
        if not folder:
            folder = r.dir / "src" / f".{product}.git"
            subprocess.run(["git", "clone", "-q", "--bare", repo, str(folder)], check=True, capture_output=True, timeout=300)
    subprocess.run(["tar", "-xf", "-", "-C", str(target)], input=git(folder, "archive", "--format=tar", commit), check=True)
    r.s["versions"][product] = {"commit": commit, "version": version}
    return target


def build_iab(r):
    """Toolbox with a catalogue that has the dashboards of the commits under test."""
    root = ROOT
    if candidates():
        root = r.dir / "build"
        root.mkdir()
        subprocess.run(["cp", "-R", *(str(ROOT / x) for x in ("go.mod", "go.sum", "cmd", "internal", "catalogue")), str(root)], check=True)
        for product in candidates():
            retarget(root / "catalogue" / product, r.dir / "src" / product, r.s["versions"][product]["commit"])
    out = r.dir / "bin" / "iab"
    out.parent.mkdir()
    b = subprocess.run(["go", "build", "-o", str(out), "./cmd/iab"], cwd=root, capture_output=True, text=True)
    if b.returncode:
        raise RuntimeError("iab doesn't build: " + b.stderr[-800:])
    commit = git(ROOT, "rev-parse", "HEAD", text=True).strip()
    dirty = bool(git(ROOT, "status", "--porcelain", "--", "cmd", "internal", "catalogue", text=True).strip())
    r.s["versions"]["toolbox"] = {"commit": commit, "version": "candidate", "uncommitted_changes": dirty}


def retarget(entry, source, commit):
    import hashlib
    manifest = entry / "in-a-box.yaml"
    text = manifest.read_text()
    text = re.sub(r"(?m)^(  revision: )\w+", rf"\g<1>{commit}", text)
    for path in re.findall(r"- path: (\S+)", text):
        body = (source / path).read_bytes()
        (entry / path).write_bytes(body)
        text = re.sub(rf"(- path: {re.escape(path)}\n\s+sha256:)[^\n]*", rf"\g<1> {hashlib.sha256(body).hexdigest()}", text)
    manifest.write_text(text)


# ---------------------------------------------------------------- start

def compose(r, product, *args, **kw):
    f = r.dir / "compose" / f"{product}.json"
    return dock.docker("compose", "-f", f, "-p", f"iab-lab-{r.id}-{product}", *args, env=dock.compose_env({}), **kw)


def write(r, product, config):
    """Records every resource, then writes the file that will create them."""
    f = r.dir / "compose" / f"{product}.json"
    f.parent.mkdir(exist_ok=True)
    r.record("project", config["name"])
    r.record("volume", *(v["name"] for v in config["volumes"].values()))
    r.record("image", *(s["image"] for s in config["services"].values() if s.get("build")))
    for n in config["networks"].values():
        if n["name"] not in r.s["resources"].get("network", []):
            r.record("network", n["name"])
            dock.docker("network", "create", "--label", f"{dock.LABEL}={r.id}", n["name"])
    with open(os.open(f, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as out:
        json.dump(config, out)


def container(r, product, service):
    ref = compose(r, product, "ps", "-aq", service)
    if not ref:
        raise RuntimeError(f"{product}/{service} has no container")
    return ref


def wait(what, check, seconds=90):
    """Runs check until it returns something. Its last error is the message."""
    end, last = time.time() + seconds, "no answer"
    while time.time() < end:
        try:
            if x := check():
                return x
        except (OSError, RuntimeError, ValueError, KeyError) as e:
            last = str(e)
        time.sleep(1)
    raise RuntimeError(f"{what} is not ready after {seconds} s: {last}")


def http(url, body=None, auth=None, method=None):
    headers = {"Content-Type": "application/json"} | ({"Authorization": auth} if auth else {})
    request = urllib.request.Request(url, json.dumps(body).encode() if body is not None else None, headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=30) as x:
            raw = x.read()
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"{e.code} {e.read()[:300].decode(errors='replace')}") from None
    return json.loads(raw) if raw[:1] in b"{[" and raw else raw


def token(r, name, url):
    """A service account that expires on its own, in a file only we can read."""
    auth = "Basic " + base64.b64encode(f"admin:{r.secret('grafana-' + name)}".encode()).decode()
    account = http(f"{url}/api/serviceaccounts", {"name": f"lab-{r.id}", "role": "Admin"}, auth)
    key = http(f"{url}/api/serviceaccounts/{account['id']}/tokens", {"name": "lab", "secondsToLive": 6 * 3600}, auth)["key"]
    r.s["secrets"]["token-" + name] = key
    r.save()
    f = r.dir / "iab" / f"token-{name}"
    f.parent.mkdir(exist_ok=True, mode=0o700)
    with open(os.open(f, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as out:
        out.write(key)


def healthy(url):
    return wait(url, lambda: http(url) is not None, 120)


def up(r):
    r.say("Fetching the products")
    for p in PRODUCTS:
        fetch(r, p)
    # What SIB's `make install-storage-grafana` generates without MTLS_ENABLED
    storage = r.dir / "src/sib/storage/config"
    (storage / "generated").mkdir(exist_ok=True)
    (storage / "generated/prometheus-grafana.yml").write_text((storage / "prometheus.yml").read_text())
    build_iab(r)
    r.save()
    data.feeds(r.dir / "feeds", epss_age_days=10)  # stale on purpose, see checks.stale_feed
    prefix = f"iab-lab-{r.id}"
    configs = {}
    for p, (files, services, settings) in PRODUCTS.items():
        env = {"GRAFANA_ADMIN_PASSWORD": r.secret("grafana-" + p)} | settings
        configs[p] = dock.isolate(dock.resolve(r.dir / "src" / p, files, env), r.id, p, r.dir, services, empty=EMPTY.get(p, ()))
        write(r, p, configs[p])
    networks = {f"{p}-{k}": {"name": n["name"], "external": True} for p in PRODUCTS for k, n in configs[p]["networks"].items()}
    base = {"restart": "no", "labels": {dock.LABEL: r.id}, "security_opt": ["no-new-privileges:true"]}
    write(r, "shared", {"name": f"{prefix}-shared", "volumes": {"grafana": {"name": f"{prefix}-shared-grafana", "labels": {dock.LABEL: r.id}}},
                        "networks": networks, "services": {
        "grafana": base | {"image": GRAFANA, "ports": [{"target": 3000, "host_ip": "127.0.0.1"}], "networks": {n: {} for n in networks},
                           "volumes": [{"type": "volume", "source": "grafana", "target": "/var/lib/grafana"}],
                           "environment": {"GF_SECURITY_ADMIN_PASSWORD": r.secret("grafana-shared"), "GF_ANALYTICS_REPORTING_ENABLED": "false",
                                           "GF_ANALYTICS_CHECK_FOR_UPDATES": "false", "GF_ANALYTICS_CHECK_FOR_PLUGIN_UPDATES": "false"}},
        "feeds": base | {"image": FEEDS, "command": ["python", "-m", "http.server", "8000", "--directory", "/feeds"], "read_only": True, "user": "65534:65534",
                         "volumes": [{"type": "bind", "source": str(r.dir / "feeds"), "target": "/feeds", "read_only": True}],
                         "networks": {n: {"aliases": ["lab-feeds"]} for n in networks if n.startswith("tib-")}}}})
    r.event("starting " + ", ".join([*PRODUCTS, "shared"]))
    t = time.time()

    def start(p):
        compose(r, p, "up", "-d", "--build", "--quiet-pull")
        r.say(f"{p} started")
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(start, [*PRODUCTS, "shared"]))
    find_urls(r)
    for u in ("/ready",):
        healthy(r.s["urls"]["loki"] + u)
    healthy(r.s["urls"]["vib"] + "/health")
    for g in ("shared", *OWN_GRAFANA):
        healthy(r.s["urls"][f"grafana-{g}"] + "/api/health")
        token(r, g, r.s["urls"][f"grafana-{g}"])
    r.s["startup_seconds"] = round(time.time() - t, 1)
    r.event("all services answer")
    config(r)


def find_urls(r):
    """Docker chooses the ports again whenever a container restarts."""
    at = lambda p, s, target: f"http://127.0.0.1:{dock.port(container(r, p, s), target)}"
    u = {"grafana-shared": at("shared", "grafana", 3000), "loki": at("sib", "loki", 3100), "vib": at("vib", "vib-victoriametrics", 8428),
         "tib": at("tib", "tib-victoriametrics", 8428)}
    r.s["urls"] = u | {f"grafana-{p}": at(p, s, 3000) for p, s in OWN_GRAFANA.items()}
    r.save()


def config(r, products=None):
    """iab.yaml, as JSON, which is YAML too."""
    r.s["configured"] = list(products or PRODUCTS)
    c = {"schema_version": 1, "environment": {"name": "lab"},
         "infrastructure": {"grafana": {"mode": "external", "url": r.s["urls"]["grafana-shared"], "token_file": "token-shared"}},
         "products": {p: {"endpoints": {k: {"shared": v} for k, v in ENDPOINTS[p].items()}} for p in products or PRODUCTS}}
    (r.dir / "iab" / "iab.yaml").write_text(json.dumps(c))


def iab(r, *args, timeout=300):
    """Exit code, JSON answer, and messages."""
    x = subprocess.run([str(r.dir / "bin/iab"), "-c", str(r.dir / "iab/iab.yaml"), "--non-interactive", "--json", *args],
                       capture_output=True, text=True, timeout=timeout, env=dock.compose_env({}))
    try:
        answer = json.loads(x.stdout)
    except ValueError:
        answer = None
    return x.returncode, answer, x.stderr.strip()


def sync_tib(r):
    compose(r, "tib", "exec", "-T", "tib-collector", "python", "collector.py", "--once")


def seed(r):
    now = r.s["seeded"] = time.time()
    r.event(f"workload with seed {data.SEED}")
    data.push_events(r.s["urls"]["loki"], now)
    # Loki writes a chunk away when a line is two hours newer, and can't find its lines for a while.
    # Live events never do that, but these are backfilled.
    http(r.s["urls"]["loki"] + "/flush", method="POST")
    count = 'query=sum(count_over_time({source="syscall"}[25h]))'.replace(" ", "")
    wait("all events in Loki", lambda: http(r.s["urls"]["loki"] + "/loki/api/v1/query?" + urllib.parse.quote(count, safe="="))["data"]["result"][0]["value"][1] == str(len(data.events())), 60)
    for age in (2 * 86400, 86400, 0):  # older scans found less, so a tile that shows an old value is wrong
        data.post(r.s["urls"]["vib"] + "/api/v1/import/prometheus", "\n".join(data.vib_lines(data.FINDINGS if age == 0 else data.FINDINGS[:5], data.CLEAN, now - age)).encode(), "text/plain")
    wait("VIB's scan", lambda: http(r.s["urls"]["vib"] + "/api/v1/query?nocache=1&query=last_over_time(vib_images_scanned_total[8h])")["data"]["result"])
    sync_tib(r)
    contract = data.contract(now, PRODUCTS)
    contract["standalone"] = {p: {"url": r.s["urls"][f"grafana-{p}"], "token_file": f"token-{p}"} for p in OWN_GRAFANA}
    r.s["contract"] = contract
    r.s["workload"] = {"seed": data.SEED, "events": 1000, "findings": len(data.FINDINGS), "kev": len(data.KEV), "epss": len(data.EPSS)}
    r.save()


# ---------------------------------------------------------------- faults

def fault(r, product, service):
    """Stops one container of this run. It is written down first, so restore() can always undo it."""
    ref = container(r, product, service)
    label = dock.docker("inspect", "-f", "{{index .Config.Labels \"" + dock.LABEL + "\"}}", ref)
    if label != r.id:
        raise dock.Refused(f"{product}/{service} doesn't belong to this run")
    r.s["faults"][f"{product}/{service}"] = time.time()
    r.save()
    dock.docker("stop", "-t", "5", ref)
    r.event(f"fault: {product}/{service} stopped")


def restore(r):
    for name in list(r.s.get("faults", {})):
        product, service = name.split("/")
        dock.docker("start", container(r, product, service))
        del r.s["faults"][name]
        find_urls(r)
        config(r, r.s.get("configured"))
        r.event(f"restored: {name}")
