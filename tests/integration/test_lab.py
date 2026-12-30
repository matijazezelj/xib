"""The lab's own tests. No Docker, no network: make lab-self-test"""

import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))
import ai  # noqa: E402
import checks  # noqa: E402
import dock  # noqa: E402
import report  # noqa: E402
import seed  # noqa: E402
import shim  # noqa: E402
import stack  # noqa: E402

RUN = "20260101-000000-abcd"


class TestIsolation(unittest.TestCase):
    def setUp(self):
        self.work = Path(tempfile.mkdtemp())
        self.config = {"name": "vib", "networks": {"vib": {"name": "vib"}}, "volumes": {"data": {"name": "vib_data"}}, "services": {
            "db": {"image": "x:1", "container_name": "vib-db", "restart": "unless-stopped", "networks": {"vib": None},
                   "ports": [{"target": 80, "published": "8429", "host_ip": "0.0.0.0", "protocol": "tcp"}],
                   "volumes": [{"type": "volume", "source": "data", "target": "/d"}]},
            "other": {"image": "y:1", "networks": {"vib": None}, "depends_on": {"db": {}, "gone": {}}, "build": {"context": "."}}}}

    def isolate(self, **service):
        c = copy.deepcopy(self.config)
        c["services"]["db"].update(service)
        return dock.isolate(c, RUN, "vib", self.work)

    def test_nothing_shared_is_left(self):
        c = self.isolate()
        text = json.dumps(c)
        db = c["services"]["db"]
        self.assertNotIn("container_name", text)
        self.assertNotIn("8429", text)
        self.assertEqual(db["ports"], [{"target": 80, "protocol": "tcp", "host_ip": "127.0.0.1"}])
        self.assertEqual(db["networks"], {"vib": {"aliases": ["vib-db"]}})
        self.assertEqual(db["restart"], "no")
        for name in [c["name"], c["volumes"]["data"]["name"], c["networks"]["vib"]["name"], c["services"]["other"]["image"]]:
            self.assertTrue(name.startswith(f"iab-lab-{RUN}"), name)
        self.assertTrue(all(s["labels"][dock.LABEL] == RUN for s in c["services"].values()))
        self.assertEqual(c["volumes"]["data"]["labels"], {dock.LABEL: RUN})

    def test_refuses_what_reaches_the_host(self):
        socket = {"type": "bind", "source": "/var/run/docker.sock", "target": "/s"}
        for bad in ({"privileged": True}, {"network_mode": "host"}, {"pid": "host"}, {"devices": ["/dev/kvm"]}, {"cap_add": ["SYS_ADMIN"]},
                    {"cap_add": ["cap_bpf"]}, {"security_opt": ["seccomp=unconfined"]}, {"volumes": [socket]}, {"network_mode": "container:x"},
                    {"volumes": [{"type": "bind", "source": f"{self.work}/../x", "target": "/s"}]}, {"volumes_from": ["x"]}):
            with self.assertRaises(dock.Refused, msg=bad):
                self.isolate(**bad)
        self.isolate(cap_add=["CHOWN"], volumes=[{"type": "bind", "source": f"{self.work}/x", "target": "/s"}])

    def test_a_link_can_not_lead_outside(self):
        (self.work / "link").symlink_to("/etc")
        with self.assertRaises(dock.Refused):
            self.isolate(volumes=[{"type": "bind", "source": f"{self.work}/link", "target": "/s"}])

    def test_existing_volume(self):
        self.config["volumes"]["data"] = {"name": "precious", "external": True}
        with self.assertRaises(dock.Refused):
            self.isolate()
        c = dock.isolate(self.config, RUN, "vib", self.work, empty=("data",))
        self.assertNotIn("precious", json.dumps(c))

    def test_unknown_service(self):
        with self.assertRaises(dock.Refused):
            dock.isolate(self.config, RUN, "vib", self.work, ["db", "typo"])

    def test_the_operators_shell_does_not_leak_in(self):
        with mock.patch.dict(os.environ, {"GRAFANA_PORT": "1", "AWS_SECRET_ACCESS_KEY": "x"}):
            self.assertLessEqual(set(dock.compose_env({"A": 1})), {"A", "PATH", "HOME", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "XDG_RUNTIME_DIR"})


class FakeDocker:
    """Volumes only: name -> labels."""
    def __init__(self, volumes):
        self.volumes = volumes

    def __call__(self, *a, check=True, **_):
        a = [str(x) for x in a]
        if a[:2] == ["volume", "ls"]:
            return "\n".join(n for n, l in self.volumes.items() if f"label={dock.LABEL}={l.get(dock.LABEL)}" in a)
        if a[:2] == ["volume", "inspect"]:
            return json.dumps([{"Name": a[2], "Labels": self.volumes[a[2]]}]) if a[2] in self.volumes else "[]"
        if a[:2] == ["volume", "rm"]:
            del self.volumes[a[2]]
        return "[]" if "inspect" in a else ""


class TestCleanup(unittest.TestCase):
    def test_needs_the_label_and_the_record(self):
        mine, theirs = {dock.LABEL: RUN}, {}
        d = FakeDocker({"ours": mine, "labelled-only": mine, "recorded-only": theirs, "stranger": theirs, "other-run": {dock.LABEL: "x"}})
        with mock.patch.object(dock, "docker", d):
            left = dock.remove(RUN, {"volume": ["ours", "recorded-only"]}, lambda _: None)
        self.assertEqual(set(d.volumes), {"labelled-only", "recorded-only", "stranger", "other-run"})
        self.assertEqual(len(left), 2)

    def test_changes_to_others_are_noticed(self):
        a = {"container x": ["id", "made", "10:00", True, 0], "volume y": [1], "volume z": [1]}
        self.assertEqual(dock.changed(a, dict(a) | {"volume new": [1]}), ([], []))
        self.assertEqual(len(dock.changed(a, {"container x": ["id", "made", "10:00", False, 0], "volume y": [1]})[0]), 2)

    def test_a_crash_is_not_an_interference(self):
        x = lambda *state: {"container x": ["id", "made", *state]}
        a = x("10:00", True, 0)
        self.assertEqual(dock.changed(a, x("10:05", True, 1)), ([], ["container x"]))
        for other in (x("10:05", True, 0), x("10:00", False, 0), x("10:05", False, 1), {"container x": ["new", "made", "10:05", True, 1]}):
            self.assertEqual(dock.changed(a, other), (["container x changed"], []))


class TestGrowth(unittest.TestCase):
    def test_only_steady_growth_is_reported(self):
        run = lambda f: [{"containers": [{"name": "a", "memory_mib": f(i)}, {"name": "b", "memory_mib": 100}]} for i in range(16)]
        self.assertEqual(len(checks.growth(run(lambda i: 100 + 20 * i))), 1)
        self.assertEqual(checks.growth(run(lambda i: min(100 + 100 * i, 400))), [])   # a warm-up
        self.assertEqual(checks.growth(run(lambda i: 500 if i == 14 else 200)), [])   # one peak
        self.assertIn("too short", checks.growth(run(lambda i: 1)[:5])[0])


class TestVerdict(unittest.TestCase):
    def test_only_one_clear_line_counts(self):
        for want, answer in {
            "none": "I searched the logs for Redis errors and timeouts.\nCAUSE=none",
            "oib-demo-redis": "Redis stopped.\n\n> **`CAUSE=oib-demo-redis`**\n",
            "unknown": "No data for it.\nCAUSE=<unknown>.",
            "missing": "I would say CAUSE=none here.",
        }.items():
            self.assertEqual(ai.verdict(answer), want)
        self.assertEqual(ai.verdict("CAUSE=none\nCAUSE=redis"), "missing")

    def test_a_wrong_verdict_fails(self):
        q = {k: v[1] for k, v in ai.QUESTIONS.items()}
        for v in ("oib-demo-redis", "missing", "unknown"):
            self.assertFalse(q["healthy"](v) or q["recovery"](v))
        for v in ("none", "missing", "oib-demo-postgres"):
            self.assertFalse(q["outage"](v) or q["insufficient evidence"](v))


class TestDecision(unittest.TestCase):
    def check(self, name, result, required=True):
        return {"name": name, "result": result, "required": required}

    def test_ready_needs_everything(self):
        good = [self.check("a", "PASS"), self.check("b", "PASS")]
        self.assertEqual(report.decide(good, ["a", "b"]), "READY")
        self.assertEqual(report.decide(good, ["a", "b", "never ran"]), "INCOMPLETE")
        for result, want in (("FAIL", "NOT READY"), ("EMPTY_UNEXPECTED", "NOT READY"), ("SKIPPED", "INCOMPLETE"), ("UNKNOWN", "INCOMPLETE"), ("DEGRADED", "NOT READY")):
            self.assertEqual(report.decide([good[0], self.check("b", result)], ["a", "b"]), want, result)
        self.assertEqual(report.decide([*good, self.check("extra", "SKIPPED", required=False)], ["a", "b"]), "READY")

    def test_every_profile_requires_the_cleanup(self):
        for p in checks.PROFILES:
            self.assertIn("cleanup", checks.required(p))
            self.assertGreater(len(checks.required(p)), len(checks.ALWAYS))


class TestNetworks(unittest.TestCase):
    ROUTES = """default via 192.0.2.1 dev eth0 proto dhcp
0.0.0.0/1 dev tun0
172.17.0.0/16 dev docker0 proto kernel scope link src 172.17.0.1
10.213.4.0/22 dev wg0 proto static
local 198.51.100.7 dev eth0 table local proto kernel scope host src 198.51.100.7
broadcast 198.51.100.255 dev eth0 table local
"""
    TCP = """  sl  local_address rem_address   st tx_queue
   0: 0100007F:0016 00000000:0000 0A 00000000:00000000
   1: 076433C6:0016 0500D50A:C350 01 00000000:00000000
   2: 076433C6:0016 0501D50A:C350 06 00000000:00000000
"""

    def free(self, used, pool=None):
        with mock.patch.dict(os.environ, {"LAB_SUBNETS": pool} if pool else {}):
            if not pool:
                os.environ.pop("LAB_SUBNETS", None)
            return [str(n) for n in dock.subnets(used)]

    def test_routes(self):
        self.assertEqual([str(n) for n in dock.routed(self.ROUTES)], ["172.17.0.0/16", "10.213.4.0/22", "198.51.100.7/32", "198.51.100.255/32"])

    def test_who_is_connected(self):
        self.assertEqual({str(n) for n in dock.peers(self.TCP)}, {"10.213.0.5/32"})
        six = "head\n 0: 0:0016 0000000000000000FFFF00000502D50A:C350 01 x\n 1: 0:0016 000080FE00000000FFFF00000502D50A:C350 01 x\n"
        self.assertEqual({str(n) for n in dock.peers(six)}, {"10.213.2.5/32"})

    def test_free_ranges_avoid_all_of_them(self):
        free = self.free(dock.routed(self.ROUTES) + list(dock.peers(self.TCP)))
        self.assertEqual(free[:4], ["10.213.1.0/24", "10.213.2.0/24", "10.213.3.0/24", "10.213.8.0/24"])

    def test_the_operator_is_only_known_by_the_connection(self):
        """A /20 of Docker's covered the operator, who came in through the default gateway: the server seemed dead."""
        with mock.patch.dict(os.environ, {"SSH_CONNECTION": "10.213.0.5 50000 198.51.100.7 22"}), \
                mock.patch.object(dock, "docker", return_value=""), mock.patch.object(dock.sys, "platform", "darwin"):
            self.assertEqual(self.free(dock.in_use())[0], "10.213.1.0/24")

    def test_a_faster_run_and_a_full_range(self):
        made = mock.Mock(side_effect=[RuntimeError("invalid pool request: Pool overlaps with other one on this address space"), "id"])
        with mock.patch.object(dock, "in_use", return_value=[]), mock.patch.object(dock, "docker", made):
            self.assertEqual(dock.network(RUN, "x"), "id")
            self.assertIn("10.213.1.0/24", made.call_args[0])
        with mock.patch.object(dock, "in_use", return_value=[dock.ipaddress.ip_network("10.0.0.0/8")]), self.assertRaises(dock.Refused):
            dock.network(RUN, "x")

    def test_unsafe_ranges_are_refused(self):
        for pool in ("8.8.0.0/16", "10.1.2.0/24"):
            with self.assertRaises(dock.Refused):
                self.free([], pool)


class TestWait(unittest.TestCase):
    def test_a_connection_that_hangs_is_tried_again(self):
        check = mock.Mock(side_effect=[subprocess.TimeoutExpired("ssh", 20), "yes"])
        with mock.patch.object(stack.time, "sleep"):
            self.assertEqual(stack.wait("the server", check, 5), "yes")


class TestShim(unittest.TestCase):
    """Products' backup commands may only reach this run."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        src = Path(self.tmp.name).resolve()
        for d in ("sib/storage", "sib/detection", "other"):
            (src / d).mkdir(parents=True)
        self.src = src
        self.m = {"prefix": "iab-lab-1", "label": "iab.lab.run=1", "stage": "iab-lab-1-stage", "src": str(src),
                  "volumes": {"storage_loki-data": "iab-lab-1-sib-loki"}, "containers": {"tib-collector": "iab-lab-1-tib-tib-collector-1"},
                  "projects": {"sib/storage": {"file": "/f.json", "name": "iab-lab-1-sib", "services": ["loki"]}, "sib/detection": ""}}

    def go(self, *args, cwd="."):
        return shim.translate(self.m, list(args), self.src / cwd)

    def test_names_become_those_of_the_run(self):
        self.assertEqual(self.go("run", "--rm", "-v", "storage_loki-data:/data:ro", "alpine", "tar"),
                         ["run", "--label", "iab.lab.run=1", "--rm", "-v", "iab-lab-1-sib-loki:/data:ro", "alpine", "tar"])
        self.assertEqual(self.go("exec", "-i", "tib-collector", "python"), ["exec", "-i", "iab-lab-1-tib-tib-collector-1", "python"])
        self.assertEqual(self.go("stop", "tib-collector"), ["stop", "iab-lab-1-tib-tib-collector-1"])
        self.assertEqual(self.go("run", "--rm", "--network", "none", "-v", "iab-lab-1-sib-loki:/data", "alpine:3.22", "tar")[4:8],
                         ["--network", "none", "-v", "iab-lab-1-sib-loki:/data"])
        self.assertEqual(self.go("volume", "create"), ["volume", "create", "--label", "iab.lab.run=1", "iab-lab-1-stage"])
        self.assertEqual(self.go("compose", "--env-file", "x", "-f", "compose-grafana.yaml", "stop", cwd="sib/storage"),
                         ["compose", "-f", "/f.json", "-p", "iab-lab-1-sib", "stop"])

    def test_parts_that_the_lab_leaves_out(self):
        self.assertIsNone(self.go("compose", "stop", cwd="sib/detection"))
        self.assertIsNone(self.go("compose", "up", "-d", "grafana", cwd="sib/storage"))

    def test_everything_else_is_refused(self):
        for args in (["run", "--rm", "-v", "somebody-elses:/data", "alpine", "rm"], ["run", "--rm", "-v", "/etc:/data", "alpine", "rm"],
                     ["run", "--rm", "-v", f"{self.src}/../../x:/data", "alpine", "rm"], ["run", "--privileged", "alpine", "sh"], ["run", "--rm", "ubuntu", "sh"],
                     ["exec", "sib-loki", "sh"], ["volume", "rm", "storage_loki-data"], ["volume", "prune", "-f"], ["system", "prune"], ["rm", "-f", "web-1"],
                     ["stop", "web-1"], ["container", "rm", "tib-collector"], ["run", "--rm", "--network", "host", "alpine", "sh"], ["ps", "-a"], ["compose", "stop"]):
            with self.subTest(args), self.assertRaises(shim.Refused):
                self.go(*args)
        for args in (["down", "-v"], ["-f", "other.yaml", "stop"], ["exec", "--privileged", "loki", "sh"], ["run", "-v", "/:/x", "loki"]):
            with self.subTest(args), self.assertRaises(shim.Refused):
                self.go("compose", *args, cwd="sib/storage")


class TestReport(unittest.TestCase):
    def test_scrub(self):
        r = SimpleNamespace(s={"secrets": {"a": "s3cret-value"}})
        with mock.patch.object(report.socket, "gethostname", return_value="box7.example"), mock.patch.object(report.getpass, "getuser", return_value="alice"):
            t = report.scrub(f"s3cret-value {Path.home()}/x 10.1.2.3 192.168.0.9:80 127.0.0.1 192.0.2.1 box7 alice v1.2.3 malice", r)
        self.assertEqual(t, "<secret> ~/x <ip> <ip>:80 127.0.0.1 192.0.2.1 <host> <user> v1.2.3 malice")


class TestData(unittest.TestCase):
    def test_events_are_repeatable_and_off_the_edges(self):
        self.assertEqual(seed.events(), seed.events())
        self.assertNotEqual(seed.events(), seed.events(seed=1))
        ages = [e[0] for e in seed.events()]
        self.assertEqual(sum(a < 3600 for a in ages), 600)
        self.assertFalse([a for a in ages if a < 60 or 3540 < a < 3660 or a > 86000])

    def test_contract_covers_every_product(self):
        c = seed.contract(1_800_000_000, stack.products("smoke"))
        self.assertEqual({x["product"] for x in c["checks"]}, set(stack.products("smoke")))
        self.assertTrue(all(x["reason"] for x in c["empty"]))

    def test_the_newest_scan_differs_from_the_older_ones(self):
        self.assertNotEqual(len(seed.FINDINGS), len(seed.FINDINGS[:5]))


if __name__ == "__main__":
    unittest.main()
