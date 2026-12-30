"""Two stand-ins in one container: Falco's /metrics, and a Docker daemon that runs one image.

The daemon answers only what VIB and CIB ask. It refuses to export the image, so that Trivy reads the same
digest from the registry, as VIB does for daemons that can't export.
"""

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).parent
# Breaks four of CIB's rules: privileged, root, may gain privileges, writable. Its limits and namespaces are fine.
HOST_CONFIG = {"Privileged": True, "SecurityOpt": None, "ReadonlyRootfs": False, "Memory": 64 << 20, "NanoCpus": 10**9, "NetworkMode": "bridge", "PidMode": ""}
IMAGE = json.loads((HERE / "image.json").read_text())


class Base(BaseHTTPRequestHandler):
    def reply(self, code, body, kind="application/json"):
        body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


class Falco(Base):
    def do_GET(self):
        f = HERE / "metrics.txt"
        if self.path != "/metrics" or not f.exists():
            return self.reply(503, {})
        self.reply(200, f.read_bytes(), "text/plain; version=0.0.4")


class Docker(Base):
    def do_GET(self):
        path = re.sub(r"^/v[\d.]+", "", self.path).split("?")[0]
        if path == "/_ping":
            return self.reply(200, b"OK", "text/plain")
        if path == "/version":
            return self.reply(200, {"ApiVersion": "1.44", "MinAPIVersion": "1.24", "Version": "lab", "Os": "linux", "Arch": IMAGE["Architecture"]})
        if path == "/containers/json":
            return self.reply(200, [{"Id": "c" * 64, "Names": ["/lab"], "Image": IMAGE["RepoTags"][0], "ImageID": IMAGE["Id"], "State": "running", "Status": "Up"}])
        if path == f"/containers/{'c' * 64}/json":
            return self.reply(200, {"Id": "c" * 64, "Name": "/lab", "Image": IMAGE["Id"], "Config": {"Image": IMAGE["RepoTags"][0], "User": ""}, "HostConfig": HOST_CONFIG, "State": {"Status": "running"}})
        if path.startswith("/images/") and path.endswith("/json"):
            return self.reply(200, IMAGE)
        self.reply(501, {"message": "not in the lab"})


if __name__ == "__main__":
    threading.Thread(target=ThreadingHTTPServer(("", 8765), Falco).serve_forever, daemon=True).start()
    ThreadingHTTPServer(("", 2375), Docker).serve_forever()
