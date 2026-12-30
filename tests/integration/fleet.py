"""Three disposable servers with their own kernels, watched by real Falco and Alloy.

They are virtual machines in containers of this run. SIB's own playbook installs the sensors. The lab
makes the servers' SSH keys, so it knows them and never accepts an unknown one.
"""

import hashlib
import json
import os
import shutil
import subprocess
import time
import urllib.parse
import urllib.request
from pathlib import Path

import dock
import stack

IMAGE = "https://cloud-images.ubuntu.com/minimal/releases/noble/release-20261211/ubuntu-24.04-minimal-cloudimg-amd64.img"
SHA256 = "998917f30f02a11770923b651ee0b8526b54096b375981b4b3d1fbf232e59b60"
SERVERS = ("web-1", "web-2", "db-1")
GATEWAY = """events {}
stream {
  server { listen 3100; proxy_pass sib-loki:3100; }
  server { listen 9090; proxy_pass sib-prometheus:9090; }
  server { listen 2801; proxy_pass sib-sidekick:2801; }
}
"""
# Harmless commands with a known result. Each of the first three is routine, and SIB leaves it out by an
# exact exception. The last three look almost the same, do nothing, and must still raise one alert each.
CHECK = '''exec 3<>/dev/tcp/127.0.0.1/12345 && echo -e "GET /-/ready HTTP/1.0\\r\\nHost: localhost\\r\\n\\r\\n" >&3 && grep -q "200 OK" <&3'''
ROUTINE = f"""for i in 1 2 3; do sh -c "bash -c '$CHECK'" 2>/dev/null; done
sudo modprobe -q -- binfmt-464c
sudo apt-get install -qq --reinstall -y hostname >/dev/null 2>&1
"""
SUSPICIOUS = """bash -c ': /dev/tcp/192.0.2.1/9'
rm -rf -- /var/lib/dpkg/tmp.ci /var/tmp/sib-canary-none 2>/dev/null
sudo modprobe -q -- sib-canary-none
"""
EXPECTED = {"Reverse Shell Spawned": 1, "File Deletion in Bulk": 1, "Kernel Module Loading": 1}


def base_image():
    """Downloaded once, and checked every time."""
    f = stack.ROOT / ".lab/cache" / f"{SHA256[:16]}.img"
    f.parent.mkdir(parents=True, exist_ok=True)
    if not f.exists():
        tmp = f.with_suffix(".part")
        urllib.request.urlretrieve(IMAGE, tmp)
        tmp.replace(f)
    h = hashlib.sha256()
    with f.open("rb") as x:
        while part := x.read(1 << 20):
            h.update(part)
    if h.hexdigest() != SHA256:
        f.unlink()
        raise RuntimeError("the Ubuntu image has the wrong checksum, it was removed")
    return f


def keygen(folder, name):
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "iab-lab", "-f", str(folder / name)], check=True, capture_output=True)
    return (folder / name).read_text(), (folder / f"{name}.pub").read_text().strip()


def start(r, servers, network, ports="", publish=(), memory=2048, extra=None):
    """servers in containers. The devices they get are /dev/kvm and nothing else."""
    d = r.dir / "fleet"
    d.mkdir(exist_ok=True, mode=0o700)
    client = keygen(d, "key")[1]
    known, services = [], {}
    clock = "quiet tsc=reliable clocksource=tsc" if os.getenv("LAB_CLOCK") == "tsc" else ""
    for name in servers:
        private, public = keygen(d, f"host-{name}")
        known.append(f"{name} {public}")
        seed = d / f"seed-{name}"
        seed.mkdir()
        (seed / "meta-data").write_text(f"instance-id: {name}\nlocal-hostname: {name}\n")
        run = [["usermod", "-aG", "docker", "ops"]]
        if clock:  # asked for by name, and only in these throw-away servers
            run += [["sh", "-c", f"echo 'GRUB_CMDLINE_LINUX=\"{clock}\"' > /etc/default/grub.d/99-lab.cfg && update-grub"]]
        run += [["touch", "/ready"]]
        config = {"ssh_keys": {"ed25519_private": private, "ed25519_public": public}, "package_update": True,
                  "packages": ["docker.io", "docker-compose-v2", "python3", "python3-requests", "rsyslog", "iptables"], "runcmd": run,
                  "users": [{"name": "ops", "groups": ["sudo"], "shell": "/bin/bash", "sudo": "ALL=(ALL) NOPASSWD:ALL", "ssh_authorized_keys": [client]}]}
        if clock:
            config["power_state"] = {"mode": "reboot", "condition": True}
        (seed / "user-data").write_text("#cloud-config\n" + json.dumps(config))
        services[name] = {
            "image": f"iab-lab-{r.id}/vm:lab", "build": {"context": str(Path(__file__).parent / "vm"), "labels": {dock.LABEL: r.id}}, "restart": "no",
            "labels": {dock.LABEL: r.id}, "devices": ["/dev/kvm"], "environment": {"MEMORY": str(memory), "PORTS": ports},
            "ports": [{"target": p, "host_ip": "127.0.0.1"} for p in (22, *publish)], "networks": {network: {"aliases": [name]}},
            "volumes": [{"type": "bind", "source": str(base_image()), "target": "/base.img", "read_only": True},
                        {"type": "bind", "source": str(seed), "target": "/seed", "read_only": True},
                        {"type": "volume", "source": name, "target": "/disk"}]}
    (d / "known_hosts").write_text("\n".join(known) + "\n")
    prefix = f"iab-lab-{r.id}"
    volumes = {n: {"name": f"{prefix}-fleet-{n}", "labels": {dock.LABEL: r.id}} for n in servers}
    networks = {network: {"name": f"{prefix}-{network}", "external": True}}
    for name, s in (extra or {}).items():
        services[name] = {"restart": "no", "labels": {dock.LABEL: r.id}} | s
        networks |= {n: {"name": f"{prefix}-{n}", "external": True} for n in s["networks"]}
    stack.write(r, "fleet", {"name": f"{prefix}-fleet", "volumes": volumes, "networks": networks, "services": services})
    stack.compose(r, "fleet", "up", "-d", "--build", "--quiet-pull")


def ssh(r, server, command, stdin=None, timeout=300):
    x = run(r, server, command, stdin, timeout)
    if x.returncode:
        raise RuntimeError(f"{server}: {command[:60]}: {(x.stderr or x.stdout).decode(errors='replace').strip()[-300:]}")
    return x.stdout.decode(errors="replace")


def run(r, server, command, stdin=None, timeout=300):
    port = dock.port(stack.container(r, "fleet", server), 22)
    d = r.dir / "fleet"
    return subprocess.run(["ssh", "-T", "-F", "/dev/null", "-i", str(d / "key"), "-p", str(port), "-o", f"UserKnownHostsFile={d / 'known_hosts'}", "-o", f"HostKeyAlias={server}",
                        "-o", "StrictHostKeyChecking=yes", "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=6", "ops@127.0.0.1", command],
                          input=stdin.encode() if isinstance(stdin, str) else stdin, capture_output=True, timeout=timeout)


def booted(r, servers):
    marker = "test -f /ready && docker version >/dev/null" + (" && grep -q clocksource=tsc /proc/cmdline" if os.getenv("LAB_CLOCK") == "tsc" else "")
    for s in servers:  # with LAB_CLOCK they restart once, and a connection from just before that never answers
        stack.wait(f"{s} to start", lambda: ssh(r, s, marker + " && echo yes", timeout=20).strip() == "yes", 600)


def address(r, service, network):
    x = json.loads(dock.docker("inspect", stack.container(r, "fleet", service)))[0]
    return x["NetworkSettings"]["Networks"][f"iab-lab-{r.id}-{network}"]["IPAddress"]


def deploy(r):
    """SIB's playbook, in SIB's Ansible image, with the SSH settings and mounts that SIB itself uses."""
    sib, d = r.dir / "src/sib", r.dir / "fleet"
    (d / "gateway.conf").write_text(GATEWAY)
    keys = sib / "ansible/ssh"
    keys.mkdir(exist_ok=True)
    shutil.copy(d / "key", keys / "id_ed25519")
    inventory = {"all": {"vars": {"sib_server": address(r, "gateway", "fleet"), "ansible_user": "ops", "ansible_ssh_private_key_file": "~/.ssh/id_ed25519"}, "children": {"fleet": {
        "vars": {"ansible_become": True}, "hosts": {s: {"ansible_host": s, "host_labels": {"role": s.split("-")[0], "environment": "lab"}} for s in SERVERS}}}}}
    (sib / "ansible/inventory/hosts.yml").write_text(json.dumps(inventory))
    image = f"iab-lab-{r.id}/ansible:lab"
    r.record("image", image)
    dock.docker("build", "-q", "--label", f"{dock.LABEL}={r.id}", "-t", image, str(sib / "ansible"), timeout=900)
    service = json.loads(dock.docker("compose", "-f", str(sib / "ansible/compose.yaml"), "config", "--format", "json"))["services"]["ansible"]
    # Whatever SIB asks for, its container gets nothing from outside this run
    mounts = {v["target"]: Path(v["source"]) for v in service["volumes"]}
    outside = [t for t, f in mounts.items() if not f.resolve().is_relative_to(r.dir.resolve())]
    r.check("fleet: SIB leaves your own SSH keys and agent alone", "FAIL" if outside else "PASS", f"it asks for {', '.join(outside)}" if outside else "")
    mounts = {t: f for t, f in mounts.items() if t not in outside} | {"/home/ansible/.ssh": keys}
    args = ["run", "--rm", "--label", f"{dock.LABEL}={r.id}", "--network", f"iab-lab-{r.id}-fleet", *(x for t, f in mounts.items() for x in ("-v", f"{f}:{t}:ro")),
            *(x for k, v in service["environment"].items() if k != "SSH_AUTH_SOCK" for x in ("-e", f"{k}={v}")), "-e", "ANSIBLE_FORCE_COLOR=false", "-e", "ANSIBLE_NOCOLOR=1"]

    # web-1 is unknown, web-2 shows another key than expected. Only db-1 may be reached.
    lines = {x.split()[0]: x.split(maxsplit=1)[1] for x in (d / "known_hosts").read_text().splitlines()}
    (keys / "known_hosts").write_text(f"web-2 {lines['db-1']}\ndb-1 {lines['db-1']}\n")
    x = subprocess.run(["docker", *args, "--entrypoint", "ansible", image, "-i", "inventory/hosts.yml", "fleet", "-m", "ping", "-o"],
                       capture_output=True, text=True, timeout=300, env=dock.compose_env({}))
    reached = {s for s in SERVERS if f"{s} | SUCCESS" in x.stdout}
    r.check("fleet: SIB refuses servers with an unknown or wrong SSH key", "PASS" if reached == {"db-1"} else "FAIL", f"it reached {', '.join(sorted(reached)) or 'none'}")
    shutil.copy(d / "known_hosts", keys / "known_hosts")
    out = dock.docker(*args, image, "-i", "inventory/hosts.yml", "-e", "sib_stack=grafana", "playbooks/deploy-fleet.yml", timeout=1500)
    (d / "deploy.txt").write_text(out)


def sensors(r):
    """State of every sensor, by SIB's own Sensor Health query: 2 healthy, 1 loses events, 0 silent."""
    f = r.dir / "src/sib/grafana/provisioning/dashboards/loki/sensor-health.json"
    table = next(p for p in json.loads(f.read_text())["panels"] if p["title"] == "Sensors")
    names = table["transformations"][1]["options"]["renameByName"]
    expression = next(t["expr"] for t in table["targets"] if names[f"Value #{t['refId']}"] == "State").replace("$host", ".*")
    x = stack.http(f"{r.s['urls']['sib-prometheus']}/api/v1/query?query=" + urllib.parse.quote(expression))
    return {m["metric"].get("host"): float(m["value"][1]) for m in x["data"]["result"]}


def loki(r, q):
    x = stack.http(r.s["urls"]["loki"] + "/loki/api/v1/query?query=" + urllib.parse.quote(q))["data"]["result"]
    return {next(iter(m["metric"].values()), ""): int(float(m["value"][1])) for m in x}


def up(r):
    extra = {"gateway": {"image": "nginx:1.29-alpine", "networks": {"fleet": {}, "sib-network": {}},
                         "volumes": [{"type": "bind", "source": str(r.dir / "fleet/gateway.conf"), "target": "/etc/nginx/nginx.conf", "read_only": True}]}}
    (r.dir / "fleet").mkdir(mode=0o700)
    (r.dir / "fleet/gateway.conf").write_text(GATEWAY)
    # stack.write() creates the network
    start(r, SERVERS, "fleet", extra=extra)


def check_deploy(r):
    t = time.time()
    r.event("three servers start")
    up(r)
    booted(r, SERVERS)
    kernels = {ssh(r, s, "cat /proc/sys/kernel/random/boot_id").strip() for s in SERVERS}
    r.check("fleet: three servers with their own kernels", "PASS" if len(kernels) == 3 else "FAIL", f"{len(kernels)} boot IDs", time.time() - t)
    t = time.time()
    deploy(r)
    r.check("fleet: SIB's playbook installs every sensor", "PASS", "", time.time() - t)
    want = set(SERVERS)
    seen = {}

    def everything():
        seen["logs"] = set(loki(r, 'sum by (host) (count_over_time({host=~".+",job!=""}[5m]))'))
        x = stack.http(f"{r.s['urls']['sib-prometheus']}/api/v1/query?query=node_memory_MemTotal_bytes")
        seen["metrics"] = {m["metric"].get("host") for m in x["data"]["result"]}
        seen["sensors"] = {s for s, v in sensors(r).items() if v >= 1}
        return all(want <= x for x in seen.values())
    try:
        stack.wait("logs, metrics and sensors", everything, 300)
        r.check("fleet: logs, metrics and sensor state arrive from every server", "PASS", "", time.time() - t)
    except RuntimeError:
        r.check("fleet: logs, metrics and sensor state arrive from every server", "FAIL", "; ".join(f"no {k} from {', '.join(sorted(want - v))}" for k, v in seen.items() if want - v))
    time.sleep(620)  # the state looks back ten minutes, and the installation is a storm of events
    state = {s: v for s, v in sensors(r).items() if s in want}
    losing = sorted(s for s, v in state.items() if v == 1)
    r.check("fleet: every sensor is healthy", "PASS" if set(state.values()) == {2} and len(state) == 3 else "DEGRADED" if losing else "FAIL",
            f"{', '.join(losing)} lose events. On a virtual machine inside another one, see LAB_CLOCK in README.md" if losing else state)


def detection(r):
    """Labelled commands on web-2: how many alerts must come, by rule."""
    q = 'sum by (rule) (count_over_time({source="syscall",hostname="web-2"} |~ "%s" [15m]))' % "|".join(
        ("192.0.2.1/9", "sib-canary-none", "/dev/tcp/127.0.0.1/12345", "tmp.ci", "binfmt-464c"))
    before = loki(r, q)
    ssh(r, "web-2", "bash -s", f"CHECK=$(cat <<'LAB'\n{CHECK}\nLAB\n)\n{ROUTINE}{SUSPICIOUS}true\n")
    counts = lambda: {k: v - before.get(k, 0) for k, v in loki(r, q).items() if v != before.get(k, 0)}
    try:
        stack.wait("the expected alerts", lambda: all(counts().get(k, 0) >= v for k, v in EXPECTED.items()), 60)
    except RuntimeError:
        pass
    time.sleep(15)
    got = counts()
    missed = {k: v for k, v in EXPECTED.items() if got.get(k, 0) < v}
    extra = {k: v - EXPECTED.get(k, 0) for k, v in got.items() if v > EXPECTED.get(k, 0)}
    # A sensor that loses events may miss an alert without any fault in the rules. The server is unprotected all the same.
    losing = bool(missed) and sensors(r).get("web-2") == 1
    if missed:
        r.check("detection: a sensor that misses alerts is shown as degraded", "PASS" if losing else "FAIL", required=False)
    r.check("detection: every suspicious command raises its alert", "DEGRADED" if losing else "FAIL" if missed else "PASS",
            f"missing {missed}" + (", and web-2's sensor loses events. See LAB_CLOCK in README.md" if losing else "") if missed else f"{sum(EXPECTED.values())} of {sum(EXPECTED.values())}")
    r.check("detection: routine commands raise none", "FAIL" if extra else "UNKNOWN" if missed else "PASS",
            f"unwanted {extra}" if extra else "the sensor missed alerts, so its silence proves nothing" if missed else "5 routine commands")


def interruptions(r):
    """Falco stops on one server, Alloy on another. Then a whole server is gone."""
    marker = f"lab-marker-{r.id}"
    t = time.time()
    r.event("fault: Falco stopped on web-1, Alloy on db-1")
    ssh(r, "web-1", "docker stop -t 5 sib-falco")
    ssh(r, "db-1", f"docker stop -t 5 sib-alloy && logger {marker}")
    silent = lambda *names: all(sensors(r).get(n) == 0 for n in names)
    try:
        stack.wait("both sensors to be unavailable", lambda: silent("web-1", "db-1"), 420)
        others = sensors(r).get("web-2", 0) >= 1
        r.check("fleet: a silent sensor is noticed, the others stay", "PASS" if others else "FAIL", "" if others else "web-2 is unavailable too", time.time() - t)
    except RuntimeError:
        r.check("fleet: a silent sensor is noticed, the others stay", "FAIL", sensors(r))
    ssh(r, "web-1", "docker start sib-falco")
    ssh(r, "db-1", "docker start sib-alloy")
    r.event("restored: Falco on web-1, Alloy on db-1")
    recovers(r, "fleet: sensors recover", ("web-1", "db-1"))
    arrived = lambda: loki(r, f'sum by (job) (count_over_time({{host="db-1"}} |= "{marker}" [20m]))')  # by source: the journal and syslog both have it
    try:
        stack.wait("the line that was written meanwhile", lambda: set(arrived().values()) == {1}, 120)
        r.check("fleet: a log line written while Alloy was down arrives once", "PASS")
    except RuntimeError:
        r.check("fleet: a log line written while Alloy was down arrives once", "FAIL", arrived())
    t = time.time()
    stack.fault(r, "fleet", "web-2")
    try:
        stack.wait("web-2 to be unavailable", lambda: silent("web-2"), 420)
        others = all(sensors(r).get(n, 0) >= 1 for n in ("web-1", "db-1"))
        r.check("fleet: a missing server is noticed, the others stay", "PASS" if others else "FAIL", "" if others else sensors(r), time.time() - t)
    except RuntimeError:
        r.check("fleet: a missing server is noticed, the others stay", "FAIL", sensors(r))
    stack.restore(r)
    booted(r, ["web-2"])
    recovers(r, "fleet: a server that returns reports again", ("web-2",))


def recovers(r, name, servers):
    t = time.time()
    try:
        stack.wait("the sensors", lambda: all(sensors(r).get(s, 0) >= 1 for s in servers), 300)
        r.check(name, "PASS", "", time.time() - t)
    except RuntimeError:
        r.check(name, "FAIL", sensors(r))


STEPS = [("fleet", check_deploy), ("detection", detection), ("interruptions", interruptions)]
REQUIRED = ["fleet: three servers with their own kernels", "fleet: SIB leaves your own SSH keys and agent alone",
            "fleet: SIB refuses servers with an unknown or wrong SSH key", "fleet: SIB's playbook installs every sensor", "fleet: logs, metrics and sensor state arrive from every server",
            "fleet: every sensor is healthy", "detection: every suspicious command raises its alert", "detection: routine commands raise none",
            "fleet: a silent sensor is noticed, the others stay", "fleet: sensors recover", "fleet: a log line written while Alloy was down arrives once",
            "fleet: a missing server is noticed, the others stay", "fleet: a server that returns reports again"]
