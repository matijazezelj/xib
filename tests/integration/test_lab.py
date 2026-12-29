"""The lab's own tests. No Docker, no network: make lab-self-test"""

import copy
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))
import checks  # noqa: E402
import dock  # noqa: E402
import report  # noqa: E402
import seed  # noqa: E402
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
        a = {"container x": [1, True], "volume y": [1], "volume z": [1]}
        self.assertEqual(dock.changed(a, dict(a) | {"volume new": [1]}), [])
        self.assertEqual(len(dock.changed(a, {"container x": [1, False], "volume y": [1]})), 2)


class TestDecision(unittest.TestCase):
    def check(self, name, result, required=True):
        return {"name": name, "result": result, "required": required}

    def test_ready_needs_everything(self):
        good = [self.check("a", "PASS"), self.check("b", "PASS")]
        self.assertEqual(report.decide(good, ["a", "b"]), "READY")
        self.assertEqual(report.decide(good, ["a", "b", "never ran"]), "INCOMPLETE")
        for result, want in (("FAIL", "NOT READY"), ("EMPTY_UNEXPECTED", "NOT READY"), ("SKIPPED", "INCOMPLETE"), ("UNKNOWN", "INCOMPLETE"), ("DEGRADED", "INCOMPLETE")):
            self.assertEqual(report.decide([good[0], self.check("b", result)], ["a", "b"]), want, result)
        self.assertEqual(report.decide([*good, self.check("extra", "SKIPPED", required=False)], ["a", "b"]), "READY")

    def test_every_profile_requires_the_cleanup(self):
        for p in checks.PROFILES:
            self.assertIn("cleanup", checks.required(p))
            self.assertGreater(len(checks.required(p)), len(checks.ALWAYS))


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
        c = seed.contract(1_800_000_000, stack.PRODUCTS)
        self.assertEqual({x["product"] for x in c["checks"]}, set(stack.PRODUCTS))
        self.assertTrue(all(x["reason"] for x in c["empty"]))

    def test_the_newest_scan_differs_from_the_older_ones(self):
        self.assertNotEqual(len(seed.FINDINGS), len(seed.FINDINGS[:5]))


if __name__ == "__main__":
    unittest.main()
