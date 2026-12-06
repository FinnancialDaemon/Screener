"""A loopback fake EventHub: POST /v1/events with a bearer token. Dedupes on (source, kind, ref, subject) like the real one."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = "ehk_publishtoken_abcdef123456"


class FakeHub:
    def __init__(self):
        self.requests = []          # list of batches (list of event dicts) as received
        self.stored = []            # accepted, deduplicated events
        self.status = 200           # forced status for every request when not 200
        self.statuses = []          # one-shot statuses consumed first
        self.bad_refs = set()       # a batch containing one of these refs is answered 422
        self.auth_ok = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(n)
                outer.auth_ok.append(self.headers.get("Authorization") == "Bearer " + TOKEN)
                evs = json.loads(raw)["events"]
                outer.requests.append(evs)
                status = outer.statuses.pop(0) if outer.statuses else outer.status
                # the real EventHub (store._validate_fact) refuses a whole batch holding any field beyond these five:
                # the source is bound to the token, never sent in the fact
                if any(set(e) - {"kind", "subject", "ref", "event_time", "payload"} for e in evs):
                    status = 422
                if status == 200 and any(e["ref"] in outer.bad_refs for e in evs):
                    status = 422
                dup = 0
                if status == 200:
                    for e in evs:
                        key = ("screener", e["kind"], e["ref"], e["subject"])
                        if any((x["source"], x["kind"], x["ref"], x["subject"]) == key for x in outer.stored):
                            dup += 1
                        else:
                            outer.stored.append({**e, "source": "screener"})
                body = json.dumps({"stored": len(evs) - dup, "duplicates": dup, "unwatched": 0}).encode()
                self.send_response(status)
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
