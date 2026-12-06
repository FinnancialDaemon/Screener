"""A loopback fake DataFeeder: scripted per-path behaviour, records every request (path+query and whether auth matched)."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = "dfk_secrettoken_abcdef123456"


class FakeFeeder:
    def __init__(self):
        self.requests = []          # (path, {query}) in arrival order
        self.script = {}            # path -> list of behaviours consumed in order (last one repeats); else default handler
        self.handler = None         # callable(path, query) -> (status, obj)
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                from urllib.parse import parse_qs, urlsplit
                u = urlsplit(self.path)
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                ok = self.headers.get("Authorization") == "Bearer " + TOKEN
                outer.requests.append((u.path, q))
                steps = outer.script.get(u.path)
                if steps:
                    step = steps.pop(0) if len(steps) > 1 else steps[0]
                elif not ok:
                    step = ("status", 401)
                else:
                    status, obj = outer.handler(u.path, q)
                    step = ("json", status, obj)
                if step[0] == "status":
                    self._send(step[1], b'{"code":"x","reason":"y"}')
                elif step[0] == "raw":
                    self._send(200, step[1])
                elif step[0] == "truncated":
                    body = json.dumps({"bars": {}}).encode()
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body) + 50))
                    self.end_headers()
                    self.wfile.write(body)
                    self.wfile.flush()
                    self.close_connection = True
                else:
                    self._send(step[1], json.dumps(step[2]).encode() if not isinstance(step[2], bytes) else step[2])

            def _send(self, status, body):
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.005}, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *a):
        self.server.shutdown()
        self.server.server_close()
