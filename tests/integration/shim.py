"""Stands in for "docker" while a product's own backup or restore command runs.

Those commands use fixed names, such as tib-collector or storage_loki-data. Here they reach only the
containers and volumes of this run. Every call that isn't known is refused, written down, and fails the test.

Called as: shim.py MAP.json ARGUMENTS
"""

import json
import os
import re
import sys
from pathlib import Path

IMAGES = ("alpine", "alpine:3.20", "alpine:3.22")
ABSENT = ""  # a part of the product that the lab doesn't run


class Refused(Exception):
    pass


def lookup(table, name, what):
    if name not in table:
        raise Refused(f"{what} {name!r} isn't part of this run")
    return table[name]


def tool(m, name):
    """Helper containers of the products get a name of this run."""
    if not re.fullmatch(r"oib-(backup|restore)-[a-z]+", name):
        raise Refused(f"container name {name!r}")
    return f"{m['prefix']}-tool-{name}"


def mount(m, spec):
    source, _, rest = spec.partition(":")
    if source.startswith("/"):
        if not Path(source).resolve().is_relative_to(Path(m["src"]).resolve()):
            raise Refused(f"the folder {source} is outside this run")
        return spec
    if source in m["volumes"].values():  # found through its container
        return spec
    return lookup(m["volumes"], source, "volume") + ":" + rest


def run(m, args):
    out, label = ["run"], m["label"]
    out += ["--label", label]
    while args:
        a = args.pop(0)
        if a in ("--rm", "-i"):
            out.append(a)
        elif a == "--name":
            out += [a, tool(m, args.pop(0))]
        elif a == "-v":
            out += [a, mount(m, args.pop(0))]
        elif a == "--network" and args[0] == "none":
            out += [a, args.pop(0)]
        elif a in IMAGES:
            return out + [a, *args]
        else:
            break
    raise Refused("run with " + a)


def compose(m, args, cwd):
    while args and args[0] in ("-f", "--env-file"):
        if args[0] == "-f" and Path(args[1]).name not in ("compose-grafana.yaml", "compose.yaml"):
            raise Refused("compose file " + args[1])
        args = args[2:]
    where = str(Path(cwd).resolve().relative_to(Path(m["src"]).resolve()))
    project = lookup(m["projects"], where, "folder")
    if project == ABSENT:
        return None
    action, rest = args[0], args[1:]
    if action in ("stop", "start", "kill", "up"):
        names = [a for a in rest if not a.startswith("-")]
        here = [a for a in names if a in project["services"]]
        if names and not here:
            return None
        rest = [a for a in rest if a.startswith("-")] + here
    elif action in ("exec", "run"):
        service = next((n for n, a in enumerate(rest) if a in project["services"]), None)
        if service is None or set(rest[:service]) - {"-T", "--rm", "--no-deps", "--entrypoint", "sh"}:
            raise Refused(f"compose {action} {' '.join(rest)[:80]}")
    else:
        raise Refused("compose " + action)
    return ["compose", "-f", project["file"], "-p", project["name"], action, *rest]


def translate(m, args, cwd):
    """The real arguments, or None if there is nothing to do."""
    a, rest = args[0], list(args[1:])
    if a == "compose":
        return compose(m, rest, cwd)
    if a == "run":
        return run(m, rest)
    if args[:2] == ["volume", "inspect"] and len(args) == 3:
        if args[2] not in m["volumes"]:
            print(f"no such volume: {args[2]}", file=sys.stderr)
            sys.exit(1)  # what Docker would say about a part that isn't installed
        return [*args[:2], m["volumes"][args[2]]]
    if args == ["volume", "create"]:
        return ["volume", "create", "--label", m["label"], m["stage"]]
    if args == ["volume", "rm", m["stage"]]:
        return args
    if a == "exec":
        flags = [x for x in rest[:1] if x == "-i"]
        rest = rest[len(flags):]
        return ["exec", *flags, lookup(m["containers"], rest[0], "container"), *rest[1:]]
    if args[:3] == ["container", "inspect", "-f"] and len(args) == 5:
        return [*args[:4], lookup(m["containers"], args[4], "container")]
    if a in ("inspect", "pause", "unpause", "stop", "start") and len(rest) == 1:
        return [a, lookup(m["containers"], rest[0], "container")]
    if args[:2] == ["rm", "-f"] and len(args) == 3:
        return ["rm", "-f", tool(m, args[2])]
    if args[:2] == ["ps", "-q"]:
        found = re.fullmatch(r"-f name=\^([\w-]+)\$ -f status=(running|paused)", " ".join(rest[1:]))
        if found:
            if found[1] not in m["containers"]:
                return None
            return ["ps", "-q", "-f", f"name=^{m['containers'][found[1]]}$", "-f", f"status={found[2]}"]
    raise Refused(" ".join(args)[:120])


def main():
    m = json.loads(Path(sys.argv[1]).read_text())
    # A stage is a volume of its own, and the only one that a product may remove.
    m["volumes"] = m["volumes"] | {m["stage"]: m["stage"]}
    try:
        real = translate(m, sys.argv[2:], os.getcwd())
    except (Refused, IndexError, ValueError) as e:
        with open(m["log"], "a") as f:
            f.write(f"{e}\n")
        print(f"the lab refused: docker {' '.join(sys.argv[2:])[:200]}", file=sys.stderr)
        sys.exit(97)
    if real is not None:
        keep = ("PATH", "HOME", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "XDG_RUNTIME_DIR")
        os.execve(m["docker"], ["docker", *real], {k: v for k, v in os.environ.items() if k in keep})


if __name__ == "__main__":
    main()
