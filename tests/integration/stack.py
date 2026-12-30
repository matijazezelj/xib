"""Fetches, isolates and starts the products, and talks to the shared Grafana."""

import base64
import json
import os
import re
import shutil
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
RENDERER = "grafana/grafana-image-renderer:v5.12.15"
FEEDS = "python:3.15-alpine"
GO = "golang:1.27-alpine"  # when the machine has no Go


class Unit:
    """One Compose project of a product, as the product's own Makefile starts it."""
    def __init__(self, product, files, services=None, env=None, empty=(), without=(), aliases=None, join=None):
        self.product, self.files, self.services, self.env = product, files, services, env or {}
        self.empty, self.without = empty, without
        self.aliases = aliases or {}  # service: a name that is unique among all products
        self.join = join or {}        # service: another product's network


# A scan on VIB's own schedule would replace the made-up findings after six hours
VIB = {"SCAN_ON_STARTUP": "false", "SCAN_INTERVAL_HOURS": "48"}
SOCKET = "/var/run/docker.sock"
SMOKE = {
    # The volume holds client certificates, which are only used with MTLS_ENABLED=true
    "sib": Unit("sib", ["storage/compose-grafana.yaml"], ["loki", "prometheus"], empty=("sib-scraper-tls-grafana",)),
    "vib": Unit("vib", ["docker-compose.yml"], ["vib-victoriametrics", "vib-grafana"], VIB),
    "tib": Unit("tib", ["docker-compose.yml", "docker-compose.vib.yml"], None, {
        "SYNC_ON_STARTUP": "false", "KEV_FEED_URL": "http://lab-feeds:8000/kev.json", "EPSS_FEED_URL": "http://lab-feeds:8000/epss.csv.gz"}),
}
INTEGRATION = SMOKE | {
    "sib-alerting": Unit("sib", ["alerting/compose.yaml"]),
    # fakes.py answers as a Docker daemon with one running image, so the scanner needs no socket
    "vib": Unit("vib", ["docker-compose.yml"], None, VIB | {"DOCKER_HOSTS": "lab-docker=tcp://lab-fakes:2375", "SBOM_FORMAT": "cyclonedx"}, without=(SOCKET,)),
    # Without the collectors, which read the host through the Docker socket and /proc
    "oib-logging": Unit("oib", ["logging/compose.yaml"], ["loki"]),
    "oib-metrics": Unit("oib", ["metrics/compose.yaml"], ["prometheus", "blackbox-exporter"]),
    "oib-telemetry": Unit("oib", ["telemetry/compose.yaml"]),
    "oib-grafana": Unit("oib", ["grafana/compose.yaml"]),
    "deps": Unit("deps", ["compose.yaml"], ["postgres", "deps", "metrics"], {"TIB_URL": "http://tib-collector:8080"},
                 aliases={"postgres": "deps-postgres", "metrics": "deps-metrics"}, join={"deps": "tib"}),
    "cib": Unit("cib", ["docker-compose.yml"], None, {"SCAN_ON_STARTUP": "false", "DOCKER_HOSTS": "lab-docker=tcp://lab-fakes:2375"}, without=(SOCKET,)),
    "iib": Unit("iib", ["docker-compose.yml"], None, {"SYNC_ON_STARTUP": "false", "SYNC_INTERVAL_MINUTES": "1440"}),
    "pib": Unit("pib", ["docker-compose.yml"], None, {"SCAN_ON_STARTUP": "false", "MONITOR_HOSTS": "pib-ca:9000,lab-nowhere:443"}),
    "oib-demo": Unit("oib", ["examples/demo-app/compose.yaml"], None, {"PYROSCOPE_ENABLED": "false"}),
}
UNITS = {"smoke": SMOKE, "integration": INTEGRATION, "soak": INTEGRATION, "full": INTEGRATION, "distributed": SMOKE}
ENDPOINTS = {"sib": {"loki": "http://sib-loki:3100", "prometheus": "http://sib-prometheus:9090"},
             "vib": {"metrics": "http://vib-victoriametrics:8428"}, "tib": {"metrics": "http://tib-victoriametrics:8428"},
             "oib": {"loki": "http://oib-loki:3100", "prometheus": "http://oib-prometheus:9090", "tempo": "http://oib-tempo:3200"},
             "deps": {"inventory": {"shared": "deps-postgres:5432", "user": "deps_report", "password_file": "deps-report", "sslmode": "disable"},
                      "metrics": "http://deps-metrics:8428"},
             **{p: {"metrics": f"http://{p}-victoriametrics:8428"} for p in ("cib", "iib", "pib")}}
OWN_GRAFANA = {"oib": ("oib-grafana", "grafana"), **{p: (p, f"{p}-grafana") for p in ("vib", "tib", "cib", "iib", "pib")}}
# name: (unit, service, port in the container)
URLS = {"grafana-shared": ("shared", "grafana", 3000), "loki": ("sib", "loki", 3100), "sib-prometheus": ("sib", "prometheus", 9090),
        "vib": ("vib", "vib-victoriametrics", 8428), "tib": ("tib", "tib-victoriametrics", 8428), "sidekick": ("sib-alerting", "sidekick", 2801),
        "shop": ("oib-demo", "demo-app", 5000), "oib-prometheus": ("oib-metrics", "prometheus", 9090), "tempo": ("oib-telemetry", "tempo", 3200),
        "deps": ("deps", "deps", 8080), "authentik": ("iib", "iib-server", 9000), **{p: (p, f"{p}-victoriametrics", 8428) for p in ("cib", "iib", "pib")}}
READY = {"loki": "/ready", "vib": "/health", "tib": "/health", "sib-prometheus": "/-/ready", "sidekick": "/ping", "shop": "/health",
         "oib-prometheus": "/-/ready", "tempo": "/ready", "deps": "/readyz", "cib": "/health", "iib": "/health", "pib": "/health"}


def units(r):
    return UNITS[r.s["profile"]]


def products(profile):
    return list(dict.fromkeys(u.product for u in UNITS.get(profile, SMOKE).values()))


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
    for name in (product, product.upper()):
        folder = Path(os.getenv("LAB_REPOS", ROOT.parent)) / name
        if (folder / ".git").exists() and subprocess.run(["git", "-C", str(folder), "cat-file", "-e", commit + "^{commit}"], capture_output=True).returncode == 0:
            return folder


def missing_sources(profile):
    out = []
    for product, (folder, ref) in candidates().items():
        if product not in products("integration"):
            out.append(f"LAB_SOURCES: {product} is not in the lab")
        elif subprocess.run(["git", "-C", str(folder), "rev-parse", "--verify", ref + "^{commit}"], capture_output=True).returncode:
            out.append(f"LAB_SOURCES: {folder} has no commit {ref}")
    for product in sorted(set(products(profile)) - candidates().keys()):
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


def released_tag():
    """The newest release that isn't the commit under test."""
    tags = git(ROOT, "tag", "--sort=-v:refname", "--list", "v*", text=True).split()
    here = git(ROOT, "tag", "--points-at", "HEAD", text=True).split()
    return next((t for t in tags if t not in here), None)


def build_iab(r, name="iab", released=None):
    """Toolbox with a catalogue that has the dashboards of the versions under test. Or a released Toolbox, by its tag."""
    root = ROOT
    if released:
        root = r.dir / "build-released"
        root.mkdir()
        subprocess.run(["tar", "-xf", "-", "-C", str(root)], input=git(ROOT, "archive", "--format=tar", released, "go.mod", "go.sum", "cmd", "internal", "catalogue"), check=True)
    elif candidates():
        root = r.dir / "build"
        root.mkdir()
        subprocess.run(["cp", "-R", *(str(ROOT / x) for x in ("go.mod", "go.sum", "cmd", "internal", "catalogue")), str(root)], check=True)
        for product in set(candidates()) & set(r.s["versions"]):
            retarget(root / "catalogue" / product, r.dir / "src" / product, r.s["versions"][product]["commit"])
    out = r.dir / "bin" / name
    out.parent.mkdir(exist_ok=True)
    if shutil.which("go"):
        # A copy lies inside this checkout, and Go would give it the checkout's version.
        command = ["go", "build", *(["-buildvcs=false"] if root != ROOT else []), "-o", str(out), "./cmd/iab"]
    else:
        command = ["docker", "run", "--rm", "--label", f"{dock.LABEL}={r.id}", "--user", f"{os.getuid()}:{os.getgid()}", "-e", "CGO_ENABLED=0", "-e", "GOCACHE=/tmp/c",
                   "-e", "GOPATH=/tmp/p", "-v", f"{root}:/src:ro", "-v", f"{out.parent}:/out", "-w", "/src", GO, "go", "build", "-buildvcs=false", "-o", f"/out/{name}", "./cmd/iab"]
    b = subprocess.run(command, cwd=root, capture_output=True, text=True, env=os.environ | {"CGO_ENABLED": "0"})
    if b.returncode:
        raise RuntimeError("iab doesn't build: " + b.stderr[-800:])
    if released:
        return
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
            dock.network(r.id, n["name"])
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
        except (OSError, RuntimeError, ValueError, KeyError, subprocess.TimeoutExpired) as e:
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


def soak_seconds():
    number, unit = re.fullmatch(r"(\d+)([mh])", os.getenv("DURATION", "2h")).groups()
    return int(number) * {"m": 60, "h": 3600}[unit]


def token(r, name, url):
    """A service account that expires on its own, in a file only we can read."""
    auth = "Basic " + base64.b64encode(f"admin:{r.secret('grafana-' + name)}".encode()).decode()
    account = http(f"{url}/api/serviceaccounts", {"name": f"lab-{r.id}", "role": "Admin"}, auth)
    key = http(f"{url}/api/serviceaccounts/{account['id']}/tokens", {"name": "lab", "secondsToLive": int(6 * 3600 + soak_seconds())}, auth)["key"]
    r.s["secrets"]["token-" + name] = key
    r.save()
    secret_file(r, f"token-{name}", key)


def secret_file(r, name, value):
    f = r.dir / "iab" / name
    f.parent.mkdir(exist_ok=True, mode=0o700)
    with open(os.open(f, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as out:
        out.write(value)


def healthy(url):
    return wait(url, lambda: http(url) is not None, 120)


def prepare(r):
    """What the products' Makefiles generate before they start something."""
    src = r.dir / "src"
    storage = src / "sib/storage/config"
    (storage / "generated").mkdir(exist_ok=True)
    (storage / "generated/prometheus-grafana.yml").write_text((storage / "prometheus.yml").read_text())
    if "sib-alerting" in units(r):
        (src / "sib/certs").mkdir(exist_ok=True)
        subprocess.run(["bash", "scripts/generate-sidekick-config.sh"], cwd=src / "sib", env=dock.compose_env({"STACK": "grafana"}), check=True, capture_output=True)
        (src / "sib/alerting/config/config.yaml").chmod(0o644)  # nothing secret in it here
    if "deps" in units(r):
        deps, own = src / "deps", {"POSTGRES_PASSWORD": "postgres", "APP_PASSWORD": "deps-app", "REPORT_PASSWORD": "deps-report", "GRAFANA_PASSWORD": "grafana-deps"}
        with open(os.open(deps / ".env", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            f.write((deps / ".env.example").read_text() + "".join(f"{k}={r.secret(v)}\n" for k, v in own.items()))
        subprocess.run(["python3", "-I", "scripts/setup.py"], cwd=deps, check=True, capture_output=True)
        (deps / ".secrets/server/tib.token").write_text(r.secret("tib-api"))
        for name in ("admin", "reader"):
            r.s["secrets"]["deps-" + name] = (deps / f".secrets/{name}.token").read_text().strip()
        r.save()
    if "pib" in units(r):  # step-ca reads it as another user, and the run's folder is closed to others
        (src / "pib/ca/password.txt").write_text(r.secret("pib-ca"))
        (src / "pib/ca/password.txt").chmod(0o644)
    if "oib-metrics" in units(r):
        (src / "oib/metrics/config/targets/examples.json").write_text('[{"targets": ["oib-demo-app:5000"]}]')


def up(r):
    if r.s["profile"] == "distributed":
        return distributed().up(r)
    r.say("Fetching the products")
    for p in products(r.s["profile"]):
        fetch(r, p)
    prepare(r)
    build_iab(r)
    r.save()
    data.feeds(r.dir / "feeds", epss_age_days=10)  # stale on purpose, see checks.stale_feed
    prefix = f"iab-lab-{r.id}"
    networks = {}
    for name, u in units(r).items():
        env = {"GRAFANA_ADMIN_PASSWORD": r.secret("grafana-" + u.product), "POSTGRES_PASSWORD": r.secret("postgres"), "TIB_API_TOKEN": r.secret("tib-api")} | u.env
        if u.product == "iib":
            env |= {k: r.secret(k.lower().replace("_", "-")) for k in ("AUTHENTIK_SECRET_KEY", "AUTHENTIK_BOOTSTRAP_PASSWORD", "AUTHENTIK_BOOTSTRAP_TOKEN")}
        if u.product == "deps":
            env = dict(x.split("=", 1) for x in (r.dir / "src/deps/.env").read_text().splitlines() if "=" in x and x[0] != "#") | env
        c = dock.isolate(dock.resolve(r.dir / "src" / u.product, u.files, env), r.id, name, r.dir, u.services, empty=u.empty, without=u.without)
        for service, alias in u.aliases.items():
            for n in c["services"][service]["networks"].values():
                n["aliases"].append(alias)
        for service, other in u.join.items():
            c["services"][service]["networks"][other] = {}
            c["networks"][other] = {"name": f"{prefix}-{other}", "external": True}
        write(r, name, c)
        networks |= {n["name"].removeprefix(prefix + "-"): {"name": n["name"], "external": True} for n in c["networks"].values()}
    base = {"restart": "no", "labels": {dock.LABEL: r.id}, "security_opt": ["no-new-privileges:true"]}
    small = base | {"image": FEEDS, "read_only": True, "user": "65534:65534"}
    bind = lambda folder, target: {"type": "bind", "source": str(folder), "target": target, "read_only": True}
    services = {
        "grafana": base | {"image": GRAFANA, "ports": [{"target": 3000, "host_ip": "127.0.0.1"}], "networks": {n: {} for n in networks},
                           "volumes": [{"type": "volume", "source": "grafana", "target": "/var/lib/grafana"}],
                           "environment": {"GF_SECURITY_ADMIN_PASSWORD": r.secret("grafana-shared"), "GF_ANALYTICS_REPORTING_ENABLED": "false",
                                           "GF_ANALYTICS_CHECK_FOR_UPDATES": "false", "GF_ANALYTICS_CHECK_FOR_PLUGIN_UPDATES": "false",
                                           "GF_RENDERING_SERVER_URL": "http://renderer:8081/render", "GF_RENDERING_CALLBACK_URL": "http://grafana:3000/",
                                           "GF_RENDERING_RENDERER_TOKEN": r.secret("renderer")}},
        "feeds": small | {"command": ["python", "-m", "http.server", "8000", "--directory", "/feeds"], "volumes": [bind(r.dir / "feeds", "/feeds")],
                          "networks": {"tib": {"aliases": ["lab-feeds"]}}}}
    if r.s["profile"] != "smoke":
        # Grafana's own renderer. The profile keeps it off until pictures() starts it.
        services["renderer"] = base | {"image": RENDERER, "profiles": ["pictures"], "networks": {"vib": {}}, "environment": {"AUTH_TOKEN": r.secret("renderer")}}
        (r.dir / "fakes").mkdir()
        shutil.copy(Path(__file__).parent / "fakes.py", r.dir / "fakes")
        data.falco(r.dir / "fakes", events=0, drops=0)
        services["fakes"] = small | {"command": ["python", "/fakes/fakes.py"], "volumes": [bind(r.dir / "fakes", "/fakes")],
                                     "networks": {**{n: {"aliases": ["lab-fakes"]} for n in ("vib", "cib")}, "sib-network": {"aliases": ["sib-falco"]}}}
    write(r, "shared", {"name": f"{prefix}-shared", "volumes": {"grafana": {"name": f"{prefix}-shared-grafana", "labels": {dock.LABEL: r.id}}},
                        "networks": networks, "services": services})
    started = [*units(r), "shared"]
    r.event("starting " + ", ".join(started))
    t = time.time()

    def start(p):
        compose(r, p, "up", "-d", "--build", "--quiet-pull")
        r.say(f"{p} started")
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(start, started))
    find_urls(r)
    ready(r)
    for g in r.s["urls"]:
        if g.startswith("grafana-"):
            token(r, g.removeprefix("grafana-"), r.s["urls"][g])
    r.s["startup_seconds"] = round(time.time() - t, 1)
    r.event("all services answer")
    config(r)


def ready(r):
    for name, path in ({k: "/api/health" for k in r.s["urls"] if k.startswith("grafana-")} | READY).items():
        if name in r.s["urls"]:
            healthy(r.s["urls"][name] + path)


def find_urls(r):
    """Docker chooses the ports again whenever a container restarts."""
    if r.s["profile"] == "distributed":
        return distributed().find_urls(r)
    have = {**units(r), "shared": None}
    wanted = URLS | {f"grafana-{p}": (u, s, 3000) for p, (u, s) in OWN_GRAFANA.items()}
    r.s["urls"] = {name: f"http://127.0.0.1:{dock.port(container(r, u, s), port)}" for name, (u, s, port) in wanted.items() if u in have}
    r.save()


def config(r, only=None):
    """iab.yaml, as JSON, which is YAML too."""
    if r.s["profile"] == "distributed":
        return distributed().config(r)
    chosen = r.s["configured"] = list(only or products(r.s["profile"]))
    c = {"schema_version": 1, "environment": {"name": "lab"},
         "infrastructure": {"grafana": {"mode": "external", "url": r.s["urls"]["grafana-shared"], "token_file": "token-shared"}},
         "products": {p: {"endpoints": {k: v if isinstance(v, dict) else {"shared": v} for k, v in ENDPOINTS[p].items()}} for p in chosen}}
    if "deps" in chosen:
        secret_file(r, "deps-report", r.secret("deps-report"))
    (r.dir / "iab" / "iab.yaml").write_text(json.dumps(c))


def iab(r, *args, timeout=300, binary="iab"):
    """Exit code, JSON answer, and messages."""
    if r.s["profile"] == "distributed":
        return distributed().iab(r, *args, timeout=timeout)
    x = subprocess.run([str(r.dir / "bin" / binary), "-c", str(r.dir / "iab/iab.yaml"), "--non-interactive", "--json", *args],
                       capture_output=True, text=True, timeout=timeout, env=dock.compose_env({}))
    try:
        answer = json.loads(x.stdout)
    except ValueError:
        answer = None
    return x.returncode, answer, x.stderr.strip()


def distributed():
    import distributed as d  # it needs this module first
    return d


def sync_tib(r):
    if r.s["profile"] == "distributed":
        return distributed().sync_tib(r)
    compose(r, "tib", "exec", "-T", "tib-collector", "python", "collector.py", "--once")


def deps(r, path, body=None):
    return http(f"{r.s['urls']['deps']}/api/v1/{path}", body, "Bearer " + r.s["secrets"]["deps-admin"])


def scan_vib(r, findings, at):
    """What VIB's scanner writes after a scan. Its dashboard looks back eight hours, so a long run repeats it."""
    data.post(r.s["urls"]["vib"] + "/api/v1/import/prometheus", "\n".join(data.vib_lines(findings, data.CLEAN, at)).encode(), "text/plain")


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
        scan_vib(r, data.FINDINGS if age == 0 else data.FINDINGS[:5], now - age)
    wait("VIB's scan", lambda: http(r.s["urls"]["vib"] + "/api/v1/query?nocache=1&query=last_over_time(vib_images_scanned_total[8h])")["data"]["result"])
    sync_tib(r)
    if "deps" in units(r):
        for release, sbom in data.sboms():
            deps(r, f"sboms?project=lab-shop&release={release}", sbom)
        deps(r, "osv", data.advisories())
        deps(r, "refresh", {})
    known = small_products(r) if "iib" in units(r) else {}
    contract = data.contract(now, products(r.s["profile"]), known)
    contract["standalone"] = standalone(r)
    r.s["contract"] = contract
    r.s["workload"] = {"seed": data.SEED, "events": 1000, "findings": len(data.FINDINGS), "kev": len(data.KEV), "epss": len(data.EPSS)}
    r.save()


def small_products(r):
    """One scan each by CIB, IIB and PIB. IIB's counts are compared with what Authentik says itself."""
    auth = "Bearer " + r.secret("authentik-bootstrap-token")
    count = lambda path: http(f"{r.s['urls']['authentik']}/api/v3/core/{path}/?page_size=1", auth=auth)["pagination"]["count"]
    counts = lambda: {"users": count("users"), "groups": count("groups")}
    scan = lambda p, service, script: compose(r, p, "exec", "-T", service, "python", script, "--once", timeout=600)
    wait("Authentik", counts, 420)
    r.event("Authentik answers")

    def synced():  # Authentik adds accounts and groups for minutes after its first start
        before = counts()
        scan("iib", "iib-monitor", "monitor.py")
        return before == counts() and before
    with ThreadPoolExecutor(3) as pool:
        jobs = [pool.submit(scan, "cib", "cib-checker", "checker.py"), pool.submit(scan, "pib", "pib-monitor", "monitor.py")]
        known = wait("the same accounts before and after IIB's sync", synced, 180)
        for j in jobs:
            j.result()
    r.event("CIB, IIB and PIB have scanned")
    return known


def standalone(r):
    return {p: {"url": r.s["urls"][f"grafana-{p}"], "token_file": f"token-{p}"} for p in OWN_GRAFANA if f"grafana-{p}" in r.s["urls"]}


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


def refresh(r):
    """Ports are new after a container restarted."""
    find_urls(r)
    config(r, r.s.get("configured"))
    if "contract" in r.s:
        r.s["contract"]["standalone"] = standalone(r)


def restore(r):
    """Starts everything that a fault stopped. All of it first: a stopped container has no port to look up."""
    names = list(r.s.get("faults", {}))
    for name in names:
        dock.docker("start", container(r, *name.split("/")))
    if not names:
        return
    r.s["faults"] = {}
    refresh(r)
    r.event(f"restored: {', '.join(names)}")
