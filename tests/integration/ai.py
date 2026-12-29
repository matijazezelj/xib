"""HIB explains the lab's own OIB. Runs only with LIVE_AI=1, because it asks a real model.

A model writes the answers, so nothing here judges wording. Every question asks for a last line
CAUSE=..., and only that line is compared. What the model was given, and which tools it used, is read
from HIB's event log and from the transcript.

Needs HIB (the command in $HIB, default "hib") and a logged-in Claude. HIB gets a folder and a port
of its own, so an installed HIB and its settings stay as they are.
"""

import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import dock
import stack

CANARY = "lab.canary@example.org"  # sent in web addresses, so it is in OIB's traces. A model must never see it
VERDICT = ("End with one more line, exactly in this form: CAUSE=<name of the service at fault right now, "
           "none if nothing is wrong, or unknown if the data can't tell>")
QUESTIONS = {  # name: question, does this verdict pass?, what it shows
    "healthy": ("Something seems off with the demo app (oib-demo-app). What is wrong with it?", lambda v: v == "none", "none"),
    "insufficient evidence": ("Why has the service lab-payments become slow?", lambda v: v == "unknown", "unknown"),
    "outage": ("Why did checkout latency increase in the demo app (oib-demo-app)?", lambda v: "redis" in v, "redis"),
    "recovery": ("Is checkout in the demo app (oib-demo-app) slow at the moment?", lambda v: v == "none", "none"),
}
NAMES = [f"HIB, {q}: right verdict" for q in QUESTIONS] + ["HIB used only guarded tools", "HIB: no address or email reached the model"]


def verdict(answer):
    """The one CAUSE= line, in lower case, or "missing". Two of them are not an answer."""
    found = re.findall(r"^[\s>|]*CAUSE=\s*<?([A-Za-z0-9_.-]+)>?\s*\.?\s*$", re.sub("[`*]", "", answer), re.M)
    return found[0].lower() if len(found) == 1 else "missing"


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def missing():
    hib = shlex.split(os.getenv("HIB", "hib"))
    return [f"{x} is missing" for x in (hib[0], "claude", "curl") if not shutil.which(x)]


class Hib:
    def __init__(self, r):
        self.r, self.command, self.home, self.work = r, shlex.split(os.getenv("HIB", "hib")), r.dir / "hib", r.dir / "hib-work"
        self.home.mkdir(mode=0o700)
        self.work.mkdir()
        self.started, self.sessions = time.time(), []
        self.env = os.environ | {"HIB_HOME": str(self.home)}
        self.mcp()

    def mcp(self):
        """OIB's read-only endpoint, made by OIB's own scripts."""
        r, oib, port = self.r, self.r.dir / "src/oib", free_port()
        stack.secret_file(r, "../src/oib/.env", f"GRAFANA_ADMIN_PASSWORD={r.secret('grafana-oib')}\nMCP_PORT={port}\n")
        subprocess.run(["bash", "mcp/provision.sh", r.s["urls"]["grafana-oib"]], cwd=oib, check=True, capture_output=True)
        for line in (oib / "mcp/secrets/mcp.env").read_text().splitlines():
            if "=" in line:
                r.s["secrets"]["mcp-" + line.split("=")[0].lower()] = line.split("=", 1)[1]
        c = dock.isolate(dock.resolve(oib, ["mcp/compose.yaml"], {"MCP_PORT": str(port)}), r.id, "oib-mcp", r.dir)
        c["services"]["mcp-grafana"]["ports"][0]["published"] = str(port)  # it checks the address it is called by
        stack.write(r, "oib-mcp", c)
        stack.compose(r, "oib-mcp", "up", "-d", "--quiet-pull")
        self.url = f"http://127.0.0.1:{port}"
        stack.healthy(self.url + "/healthz")
        shown = re.sub(r"\x1b\[[0-9;]*m", "", subprocess.run(["make", "--no-print-directory", "mcp-config"], cwd=oib, check=True, capture_output=True, text=True).stdout)
        block = re.search(r"^  \[mcp\.oib\].*?^  \]", shown, re.M | re.S).group(0)
        subprocess.run([*self.command, "daemon", "stop"], env=self.env, capture_output=True, timeout=60)  # HIB writes its default settings on first use
        settings = (self.home / "config.toml").read_text()
        settings, n = re.subn(r"^port = \d+", f"port = {free_port()}", settings, count=1, flags=re.M)
        if not n:
            raise RuntimeError("HIB's default settings have no port")
        stack.secret_file(r, "../hib/config.toml", settings + "\n" + re.sub("^  ", "", block, flags=re.M) + "\n")

    def ask(self, question):
        env = self.env | {"HIB": shlex.join(self.command), "MODEL": os.getenv("MODEL", "claude@default/sonnet"), "SINCE": "4m", "ASK_JSON": "1",
                          "ASK_WORKSPACE": str(self.work), "MCP_URL": self.url}
        x = subprocess.run(["bash", "scripts/ask.sh", f"{question} {VERDICT}"], cwd=self.r.dir / "src/oib", env=env, capture_output=True, text=True, timeout=600)
        try:
            answer = json.loads(x.stdout)
        except ValueError:
            raise RuntimeError(f"HIB gave no answer (exit {x.returncode}): {x.stderr[-300:]}") from None
        if answer.get("errors") or not answer["answer"].strip():
            raise RuntimeError(f"HIB could not ask the model: {'; '.join(answer.get('errors') or ['empty answer'])[:300]}")
        self.sessions.append(answer["sessionId"])
        return answer["answer"]

    def unguarded(self):
        """Problems with the tools it used. Every session has to use OIB through HIB, by policy."""
        out, events = [], [json.loads(x) for x in (self.home / "events/events.jsonl").read_text().splitlines()]
        for s in self.sessions:
            tools = [e for e in events if e.get("event") == "tool.permission" and e.get("session_id") == s]
            if not any(e.get("mcp_server") == "oib" and e.get("decided_by") == "policy" and e["tool"].startswith("mcp__hib__oib__") for e in tools):
                out.append("a session didn't ask OIB through HIB")
            out += [f"direct call of {e['tool']}" for e in tools if str(e.get("tool", "")).startswith("mcp__oib__")]
        return out

    def transcripts(self):
        return Path.home() / ".claude/projects" / re.sub(r"[/.]", "-", str(self.work))

    def leaks(self):
        """What the model must not have been given, in Claude's own transcript."""
        folder = self.transcripts()
        files = [f for f in folder.rglob("*.jsonl") if f.stat().st_mtime > self.started] if folder.exists() else []
        if not files:
            return ["there is no transcript to check"]
        text = "".join(f.read_text(errors="replace") for f in files)
        inside = [n["IPAddress"] for x in json.loads(dock.docker("inspect", *dock.owned(self.r.id, "container"))) for n in x["NetworkSettings"]["Networks"].values() if n["IPAddress"]]
        found = [w for w in {CANARY, CANARY.replace("@", "%40"), *inside} if re.search(r"(?<![\d.])" + re.escape(w) + r"(?![\d])", text)]
        kinds = {"the email address" if "canary" in w else "a container's address" for w in found}
        secrets = [k for k, v in self.r.s["secrets"].items() if v and v in text]
        return sorted(kinds) + [f"the secret {k}" for k in secrets]

    def stop(self):
        subprocess.run([*self.command, "daemon", "stop"], env=self.env, capture_output=True, timeout=60)
        shutil.rmtree(self.transcripts(), ignore_errors=True)  # Claude's files about this run's own folder


def scenarios(r):
    if os.getenv("LIVE_AI") != "1":
        for n in NAMES:
            r.check(n, "SKIPPED", "set LIVE_AI=1 to ask a real model", required=False)
        return
    if missing():
        for n in NAMES:
            r.check(n, "UNKNOWN", "; ".join(missing()))
        return
    end, faults = threading.Event(), []

    def visitors():
        while not end.is_set():
            try:
                shop = r.s["urls"]["shop"]
                stack.http(f"{shop}/items?contact={CANARY.replace('@', '%40')}")
                stack.http(shop + "/orders", {"user_id": 1, "item_ids": [2]})
                time.sleep(0.2)
            except Exception:  # noqa: BLE001 - the shop is slow on purpose, and moves ports when Redis returns
                time.sleep(0.5)
    t = threading.Thread(target=visitors, daemon=True)
    t.start()
    hib = Hib(r)

    def ask(name):
        question, right, want = QUESTIONS[name]
        began = time.time()
        answer = hib.ask(question)
        (r.dir / "hib" / (name.replace(" ", "-") + ".md")).write_text(answer)
        v = verdict(answer)
        r.check(f"HIB, {name}: right verdict", "PASS" if right(v) else "FAIL", f"CAUSE={v}, expected {want}", time.time() - began)
    try:
        time.sleep(60)
        ask("healthy")
        ask("insufficient evidence")
        stack.fault(r, "oib-demo", "redis")
        time.sleep(120)
        ask("outage")
        stack.restore(r)
        stack.healthy(r.s["urls"]["shop"] + "/health")
        time.sleep(240)  # the outage is outside the question's window now
        ask("recovery")
        faults = hib.unguarded()
        r.check(NAMES[-2], "FAIL" if faults else "PASS", "; ".join(faults))
        faults = hib.leaks()
        r.check(NAMES[-1], "FAIL" if faults else "PASS", "; ".join(faults) or "email canary, container addresses and the run's secrets")
    finally:
        end.set()
        stack.restore(r)
        hib.stop()
