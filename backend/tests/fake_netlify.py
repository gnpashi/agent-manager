"""Minimal fake of the Netlify API used by the publishing tests."""

import io
import json
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

GOOD_TOKEN = "nfp_good_token_123456"


class FakeNetlify:
    def __init__(self):
        self.sites: dict[str, dict] = {}
        self.taken = {"me-taken-agent"}  # names owned by someone else
        self.deploys: dict[str, dict] = {}
        self.calls: list[tuple[str, str]] = []
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body=None):
                data = json.dumps(body if body is not None else {}).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _route(self, method):
                path = self.path.removeprefix("/api/v1")
                fake.calls.append((method, path))
                if self.headers.get("Authorization") != f"Bearer {GOOD_TOKEN}":
                    return self._send(401, {"message": "Access Denied"})
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                parts = path.strip("/").split("/")
                if method == "GET" and parts == ["user"]:
                    return self._send(200, {"full_name": "Test User"})
                if method == "POST" and parts == ["sites"]:
                    name = json.loads(body)["name"]
                    if name in fake.taken or any(s["name"] == name for s in fake.sites.values()):
                        return self._send(422, {"errors": {"subdomain": ["must be unique"]}})
                    sid = f"site-{len(fake.sites) + 1}"
                    fake.sites[sid] = {"id": sid, "name": name, "ssl_url": f"https://{name}.netlify.app",
                                       "admin_url": f"https://app.netlify.com/sites/{name}", "files": {}}  # fmt: skip
                    return self._send(201, fake.public(sid))
                if parts[:1] == ["sites"] and len(parts) == 2:
                    sid = parts[1]
                    if sid not in fake.sites:
                        return self._send(404, {"message": "Not Found"})
                    if method == "GET":
                        return self._send(200, fake.public(sid))
                    if method == "DELETE":
                        del fake.sites[sid]
                        return self._send(204)
                if method == "POST" and parts[:1] == ["sites"] and parts[2:] == ["deploys"]:
                    sid = parts[1]
                    if sid not in fake.sites:
                        return self._send(404, {"message": "Not Found"})
                    assert self.headers.get("Content-Type") == "application/zip"
                    with zipfile.ZipFile(io.BytesIO(body)) as z:
                        files = {n: z.read(n) for n in z.namelist()}
                    did = f"deploy-{len(fake.deploys) + 1}"
                    fake.deploys[did] = {"id": did, "site_id": sid, "state": "uploaded", "files": files}
                    return self._send(200, {"id": did, "state": "uploaded"})
                if method == "GET" and parts[:1] == ["deploys"]:
                    d = fake.deploys[parts[1]]
                    d["state"] = "ready"  # processing finishes by the first poll
                    fake.sites[d["site_id"]]["files"] = d["files"]
                    return self._send(200, {"id": d["id"], "state": "ready"})
                return self._send(404, {"message": f"no route {method} {path}"})

            def do_GET(self):
                self._route("GET")

            def do_POST(self):
                self._route("POST")

            def do_DELETE(self):
                self._route("DELETE")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/api/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def public(self, sid: str) -> dict:
        return {k: v for k, v in self.sites[sid].items() if k != "files"}

    def close(self):
        self.server.shutdown()
