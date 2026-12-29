"""Everything that touches Docker. A run owns what carries its label and is in its state file."""

import copy
import json
import os
import subprocess
from pathlib import Path

LABEL = "iab.lab.run"
SAFE_CAPS = {"CHOWN", "DAC_OVERRIDE", "FOWNER", "SETGID", "SETUID", "NET_BIND_SERVICE", "KILL"}
KINDS = ("container", "volume", "network", "image")


class Refused(Exception):
    """The lab can't do this without risk for something it doesn't own."""


def docker(*args, check=True, timeout=600, **kw):
    r = subprocess.run(["docker", *map(str, args)], capture_output=True, text=True, timeout=timeout, **kw)
    if check and r.returncode:
        raise RuntimeError(f"docker {args[0]} {args[1] if len(args) > 1 else ''}: {r.stderr.strip()[-600:]}")
    return r.stdout.strip()


def compose_env(extra):
    """Only what Docker needs plus the product's settings: the operator's shell must not leak in."""
    keep = ("PATH", "HOME", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "XDG_RUNTIME_DIR")
    return {k: os.environ[k] for k in keep if k in os.environ} | {k: str(v) for k, v in extra.items()}


def resolve(source: Path, files, env):
    """The product's own Compose files with every variable filled in."""
    args = [x for f in files for x in ("-f", str(source / f))]
    out = docker("compose", "--env-file", os.devnull, "--project-directory", source / Path(files[0]).parent, *args,
                 "config", "--format", "json", env=compose_env(env))
    return json.loads(out)


def inside(path, root: Path):
    return Path(path).resolve().is_relative_to(root.resolve())


def isolate(config, run_id, product, work: Path, services=None, environment=None, empty=(), without=()):
    """A copy of a Compose configuration that can't collide with, or reach, another installation.

    Fixed names, ports and shared networks are replaced. What can't be made safe is refused.
    empty names shared volumes that the run replaces with an empty one of its own.
    without names host paths a service can do without, their mounts are dropped.
    Containers stay reachable under their old name, on networks of this run only.
    """
    c = copy.deepcopy(config)
    prefix = f"iab-lab-{run_id}"
    c["name"] = f"{prefix}-{product}"
    unknown = set(services or ()) - set(c["services"])
    if unknown:
        raise Refused(f"{product} has no service {', '.join(sorted(unknown))}")
    c["services"] = {k: v for k, v in c["services"].items() if services is None or k in services}
    networks = {}
    for name, s in c["services"].items():
        where = f"{product}/{name}"
        for key in ("pid", "ipc", "uts", "userns_mode", "cgroup"):
            if str(s.get(key, "")).startswith("host"):
                raise Refused(f"{where} uses the host's {key} namespace")
        if s.get("network_mode") not in (None, "none"):
            raise Refused(f"{where} uses network_mode {s['network_mode']}")
        for key in ("privileged", "devices", "device_cgroup_rules", "volumes_from", "external_links"):
            if s.get(key):
                raise Refused(f"{where} asks for {key}")
        caps = {x.upper().removeprefix("CAP_") for x in s.get("cap_add") or []} - SAFE_CAPS
        if caps:
            raise Refused(f"{where} asks for the capabilities {', '.join(sorted(caps))}")
        if any("unconfined" in str(o) for o in s.get("security_opt") or []):
            raise Refused(f"{where} turns off a security profile")
        s["volumes"] = [v for v in s.get("volumes") or [] if v.get("source") not in without]
        for v in s["volumes"]:
            if v["type"] == "bind" and not inside(v["source"], work):
                raise Refused(f"{where} mounts {v['source']}, which is outside this run")
        s["ports"] = [{"target": p["target"], "protocol": p.get("protocol", "tcp"), "host_ip": "127.0.0.1"}
                      for p in s.get("ports") or []]
        alias = s.pop("container_name", None)
        if s.get("network_mode") != "none":
            joined = s.get("networks") or {"default": None}
            s["networks"] = {}
            for n, options in joined.items():
                real = (c.get("networks") or {}).get(n) or {}
                full = f"{prefix}-{real['name'] if real.get('external') or real.get('name') else product + '-' + n}"
                networks[n] = full
                s["networks"][n] = {"aliases": sorted(set((options or {}).get("aliases") or []) | ({alias} if alias else set()))}
        labels = s.get("labels") or {}
        s["labels"] = (labels if isinstance(labels, dict) else dict(x.split("=", 1) for x in labels)) | {LABEL: run_id}
        s["restart"] = "no"
        if s.get("build"):
            s["image"] = f"{prefix}/{product}-{name}:lab".lower()
            s["build"]["labels"] = {LABEL: run_id}
            s.pop("pull_policy", None)
        if s.get("depends_on"):
            s["depends_on"] = {k: v for k, v in s["depends_on"].items() if k in c["services"]}
        s["environment"] = (s.get("environment") or {}) | (environment or {}).get(name, {})
    for kind in ("configs", "secrets"):
        for n, x in (c.get(kind) or {}).items():
            if x.get("external") or (x.get("file") and not inside(x["file"], work)):
                raise Refused(f"{product} reads {kind} {n} from outside this run")
    used = {v["source"] for s in c["services"].values() for v in s.get("volumes") or [] if v["type"] == "volume" and v.get("source")}
    volumes = {}
    for n in used:
        if ((c.get("volumes") or {}).get(n) or {}).get("external") and n not in empty:
            raise Refused(f"{product} uses the existing volume {n}")
        volumes[n] = {"name": f"{prefix}-{product}-{n}", "labels": {LABEL: run_id}}
    c["volumes"] = volumes
    c["networks"] = {n: {"name": full, "external": True} for n, full in networks.items()}
    return c


def owned(run_id, kind):
    """What Docker says belongs to the run."""
    args = {"container": ("ps", "-aq", "--no-trunc"), "volume": ("volume", "ls", "-q"),
            "network": ("network", "ls", "-q", "--no-trunc"), "image": ("images", "-q", "--no-trunc")}[kind]
    return sorted(set(docker(*args, "--filter", f"label={LABEL}={run_id}").split()))


def name_of(kind, ref):
    x = json.loads(docker(kind, "inspect", ref))[0]
    if kind == "image":
        return (x.get("RepoTags") or [""])[0]
    return x["Name"].lstrip("/")


def remove(run_id, recorded, log=print):
    """Remove the run's resources. Something that is labelled but not recorded, or recorded but
    not labelled, stays and is returned: it isn't certain that it is ours."""
    left = []
    projects = set(recorded.get("project", []))
    for kind in KINDS:
        for ref in owned(run_id, kind):
            x = json.loads(docker(kind, "inspect", ref, check=False) or "[]")
            if not x:
                continue
            x = x[0]
            name = name_of(kind, ref)
            ok = name in recorded.get(kind, [])
            if kind == "container":
                ok = ok or (x["Config"]["Labels"] or {}).get("com.docker.compose.project") in projects
            if not ok:
                left.append(f"{kind} {name}: labelled, but this run didn't record it")
                continue
            try:
                docker(*{"container": ("rm", "-f", "-v"), "volume": ("volume", "rm"), "network": ("network", "rm"),
                         "image": ("image", "rm", "-f")}[kind], ref)
            except RuntimeError as e:
                left.append(f"{kind} {name}: {e}")
        for name in recorded.get(kind, []):
            x = json.loads(docker(kind, "inspect", name, check=False) or "[]")
            if x:
                labels = x[0].get("Labels") or (x[0].get("Config") or {}).get("Labels") or {}
                why = "still there" if labels.get(LABEL) == run_id else "has this run's name, but not its label"
                left.append(f"{kind} {name}: {why}")
    for x in left:
        log(f"  left alone: {x}")
    return left


def snapshot(run_id=None):
    """Everything on this Docker that the run doesn't own, to prove afterwards that it is unchanged."""
    out = {}
    ids = docker("ps", "-aq", "--no-trunc").split()
    for x in json.loads(docker("inspect", *ids)) if ids else []:
        if LABEL not in (x["Config"]["Labels"] or {}):
            out["container " + x["Name"].lstrip("/")] = [x["Id"], x["Created"], x["State"]["StartedAt"], x["State"]["Running"], x["RestartCount"]]
    for kind in ("volume", "network"):
        refs = docker(kind, "ls", "-q").split()
        for x in json.loads(docker(kind, "inspect", *refs, check=False) or "[]") if refs else []:
            if LABEL not in (x.get("Labels") or {}) and x["Name"] not in ("bridge", "host", "none"):  # Docker's own
                out[f"{kind} {x['Name']}"] = [x.get("CreatedAt") or x.get("Created")]
    return out


def changed(before, after):
    """What is gone or different, and which containers only crashed. Docker raises a container's restart
    count when it restarts a crashed one by itself, never for a command, so that wasn't the lab. But the
    lab's load may be the reason."""
    gone = [f"{k} is gone" for k in before.keys() - after.keys()]
    both = {k for k in before.keys() & after.keys() if before[k] != after[k]}
    crashed = {k for k in both if k.startswith("container ") and before[k][:2] == after[k][:2] and before[k][3] and after[k][3] and before[k][4] < after[k][4]}
    return sorted(gone + [f"{k} changed" for k in both - crashed]), sorted(crashed)


def port(container, target):
    return int(docker("port", container, target).splitlines()[0].rsplit(":", 1)[1])
