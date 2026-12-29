"""Products on different servers. SIB on host-a, VIB and TIB on host-b, Grafana and Toolbox on host-c.

Every server is a virtual machine with its own kernel, Docker and network. Grafana can reach the
products only through the ports that their servers open to the lab's network.
"""

import json
import subprocess
import time

import dock
import fleet
import seed as data
import stack

HOSTS = {"host-a": ["sib"], "host-b": ["feeds", "vib", "tib"], "host-c": ["shared"]}
# name: (server, port on the server, project, service, port in the container)
PORTS = {"loki": ("host-a", 3100, "sib", "loki", 3100), "sib-prometheus": ("host-a", 9090, "sib", "prometheus", 9090),
         "vib": ("host-b", 8428, "vib", "vib-victoriametrics", 8428), "tib": ("host-b", 8430, "tib", "tib-victoriametrics", 8428),
         "grafana-shared": ("host-c", 3000, "shared", "grafana", 3000)}
UNITS = {k: stack.Unit(u.product, u.files, [s for s in {"sib": ["loki", "prometheus"], "vib": ["vib-victoriametrics"], "tib": ["tib-data-owner", "tib-collector", "tib-victoriametrics"]}[k]],
                       u.env, u.empty, u.without) for k, u in stack.SMOKE.items()}
ENDPOINTS = {"sib": {"loki": "loki", "prometheus": "sib-prometheus"}, "vib": {"metrics": "vib"}, "tib": {"metrics": "tib"}}


def send(r, host, source, target):
    """Copies a folder or file to a server, over SSH."""
    tar = subprocess.run(["tar", "-C", str(source.parent), "-czf", "-", source.name], check=True, capture_output=True).stdout
    fleet.ssh(r, host, f"mkdir -p {target} && tar -xzf - -C {target}", stdin=tar)


def remote(config, project):
    """The same isolated project, for a server of its own: fixed ports, and it makes its own networks."""
    c = json.loads(json.dumps(config))
    for name, s in c["services"].items():
        s.pop("build", None)
        s["ports"] = [{"target": t, "published": str(p), "host_ip": "0.0.0.0"} for h, p, u, x, t in PORTS.values() if (u, x) == (project, name)]
    c["networks"] = {k: {"name": v["name"]} for k, v in c["networks"].items()}
    return c


def up(r):
    for p in stack.products("distributed"):
        stack.fetch(r, p)
    stack.prepare(r)
    stack.build_iab(r)
    data.feeds(r.dir / "feeds")
    prefix = f"iab-lab-{r.id}"
    configs = {}
    for name, u in UNITS.items():
        env = {"GRAFANA_ADMIN_PASSWORD": r.secret("grafana-" + u.product), "TIB_API_TOKEN": r.secret("tib-api")} | u.env
        configs[name] = dock.isolate(dock.resolve(r.dir / "src" / u.product, u.files, env), r.id, name, r.dir, u.services, empty=u.empty, without=u.without)
        stack.write(r, name, configs[name])
    base = {"restart": "no", "labels": {dock.LABEL: r.id}, "security_opt": ["no-new-privileges:true"]}
    configs["shared"] = {"name": f"{prefix}-shared", "volumes": {"grafana": {}}, "networks": {}, "services": {"grafana": base | {
        "image": stack.GRAFANA, "volumes": [{"type": "volume", "source": "grafana", "target": "/var/lib/grafana"}],
        "environment": {"GF_SECURITY_ADMIN_PASSWORD": r.secret("grafana-shared"), "GF_ANALYTICS_REPORTING_ENABLED": "false", "GF_ANALYTICS_CHECK_FOR_UPDATES": "false"}}}}
    configs["feeds"] = {"name": f"{prefix}-feeds", "volumes": {}, "networks": {"tib": {"name": f"{prefix}-tib"}}, "services": {"feeds": base | {
        "image": stack.FEEDS, "command": ["python", "-m", "http.server", "8000", "--directory", "/feeds"], "networks": {"tib": {"aliases": ["lab-feeds"]}},
        "volumes": [{"type": "bind", "source": str(r.dir / "feeds"), "target": "/feeds", "read_only": True}]}}}
    r.event("three servers start")
    t = time.time()
    fleet.start(r, tuple(HOSTS), "fleet", ports=" ".join(str(p[1]) for p in PORTS.values()), publish=[p[1] for p in PORTS.values()])
    built = {}
    for name, u in UNITS.items():
        if images := [s["image"] for s in configs[name]["services"].values() if s.get("build")]:
            stack.compose(r, name, "build")
            built[name] = sorted(set(images))
    fleet.booted(r, HOSTS)
    for host, projects in HOSTS.items():
        fleet.ssh(r, host, f"sudo mkdir -p {r.dir} && sudo chown ops {r.dir}")
        for p in projects:
            for f in {"feeds": ["feeds"], "shared": []}.get(p, [f"src/{p}"]):
                send(r, host, r.dir / f, (r.dir / f).parent)
            for image in built.get(p, []):
                data_ = subprocess.run(["docker", "save", image], check=True, capture_output=True).stdout
                fleet.ssh(r, host, "docker load -q", stdin=data_, timeout=600)
        # feeds comes before tib, and makes the network they share
        for p in projects:
            c = remote(configs[p], p)
            if p == "tib":
                c["networks"] = {k: v | {"external": True} for k, v in c["networks"].items()}
            fleet.ssh(r, host, f"umask 077; cat > {r.dir}/{p}.json && docker compose -f {r.dir}/{p}.json -p {c['name']} up -d --quiet-pull", stdin=json.dumps(c).encode(), timeout=900)
            r.say(f"{p} started on {host}")
    find_urls(r)
    stack.ready(r)
    r.s["startup_seconds"] = round(time.time() - t, 1)
    stack.token(r, "shared", r.s["urls"]["grafana-shared"])
    config(r)
    fleet.ssh(r, "host-c", "mkdir -p -m 700 toolbox")
    send(r, "host-c", r.dir / "bin", "toolbox")


def find_urls(r):
    """How the lab itself reaches the servers: through ports on 127.0.0.1."""
    r.s["urls"] = {n: f"http://127.0.0.1:{dock.port(stack.container(r, 'fleet', h), p)}" for n, (h, p, *_) in PORTS.items()}
    r.save()


def config(r):
    """What an operator would write: Grafana next to Toolbox, products at the addresses of their servers."""
    at = lambda name: f"http://{fleet.address(r, PORTS[name][0], 'fleet')}:{PORTS[name][1]}"
    c = {"schema_version": 1, "environment": {"name": "lab"},
         "hosts": {h: {"transport": "local" if h == "host-c" else "external"} for h in HOSTS},
         "infrastructure": {"grafana": {"host": "host-c", "mode": "external", "url": "http://127.0.0.1:3000", "token_file": "token-shared"}},
         "products": {p: {"host": PORTS[next(iter(e.values()))][0], "endpoints": {k: {"shared": at(v)} for k, v in e.items()}} for p, e in ENDPOINTS.items()}}
    r.s["configured"] = list(ENDPOINTS)
    (r.dir / "iab/iab.yaml").write_text(json.dumps(c))


def iab(r, *args, timeout=300):
    """Toolbox runs on host-c. Its folder is sent along each time, and the state it writes stays there."""
    files = [f for f in (r.dir / "iab").iterdir() if f.is_file()]
    for f in files:
        fleet.ssh(r, "host-c", f"umask 077; cat > toolbox/{f.name}", stdin=f.read_bytes())
    args = [a.replace(str(r.dir / "iab") + "/", "") for a in args]
    x = fleet.run(r, "host-c", "cd toolbox && ./bin/iab -c iab.yaml --non-interactive --json " + " ".join(args), timeout=timeout)
    try:
        answer = json.loads(x.stdout)
    except ValueError:
        answer = None
    return x.returncode, answer, x.stderr.decode().strip()


def sync_tib(r):
    fleet.ssh(r, "host-b", f"docker compose -f {r.dir}/tib.json -p iab-lab-{r.id}-tib exec -T tib-collector python collector.py --once")


def separate(r):
    """Which products run where, read from the servers themselves."""
    seen = {h: sorted({n.split("-")[5] for n in fleet.ssh(r, h, "docker ps --format '{{.Names}}'").split()}) for h in HOSTS}
    kernels = {fleet.ssh(r, h, "cat /proc/sys/kernel/random/boot_id").strip() for h in HOSTS}
    want = {h: sorted(p) for h, p in HOSTS.items()}
    r.check("distributed: every product runs on its own server only", "PASS" if seen == want and len(kernels) == 3 else "FAIL", seen)


def server_lost(r):
    """host-b is switched off: VIB and TIB fail, and SIB's panels must not."""
    from checks import bad, verify
    name, t = "distributed: a lost server affects only its own products", time.time()
    stack.fault(r, "fleet", "host-b")
    answer = verify(r)[1]
    failed = [c for c in answer["checks"] if c["result"] not in ("PASS", "EMPTY_EXPECTED", "NOT_APPLICABLE")]
    broken = {c["product"] for c in failed}
    # Toolbox's overview has a tile for every product. Only those of the lost ones may fail.
    others = [c["panel"] for c in failed if c["product"] == "toolbox" and not c["panel"].startswith(("VIB", "TIB"))]
    r.check(name, "PASS" if broken - {"toolbox"} == {"vib", "tib"} and not others else "FAIL",
            f"affected: {', '.join(sorted(broken)) or 'none'}" + (f", on the overview {', '.join(others)}" if others else ""), time.time() - t)
    stack.restore(r)
    fleet.booted(r, ["host-b"])
    # The lab's containers don't start by themselves, so that nothing outlives a run.
    for p in HOSTS["host-b"]:
        fleet.ssh(r, "host-b", f"docker compose -f {r.dir}/{p}.json -p iab-lab-{r.id}-{p} up -d", timeout=300)
    config(r)  # the server may have a new address
    stack.iab(r, "apply", "--yes")
    last = []

    def right():
        last[:] = bad(verify(r)[1], "correctness")
        return not last
    try:
        stack.wait("correct dashboards", right, 120)
        r.check("distributed: it works again when the server is back", "PASS", "", time.time() - t)
    except RuntimeError as e:
        r.check("distributed: it works again when the server is back", "FAIL", f"{e} {'; '.join(last[:3])}")


REQUIRED = ["apply", "a second apply has nothing to do", "distributed: every product runs on its own server only", "dashboards: connectivity", "dashboards: correctness",
            "distributed: a lost server affects only its own products", "distributed: it works again when the server is back"]
