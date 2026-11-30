import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import urllib.request
import urllib.error
import google.auth.transport.requests
from google.oauth2 import id_token

TARGET_URL = os.environ["TARGET_URL"].rstrip("/")
creds = id_token.fetch_id_token_credentials(TARGET_URL)
auth_req = google.auth.transport.requests.Request()
lock = threading.Lock()

def get_token():
    with lock:
        if not creds.valid:
            creds.refresh(auth_req)
        return creds.token

class ProxyHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self._forward()

    def do_POST(self):
        self._forward()

    def _forward(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length) if length > 0 else None
        headers = {
            "Authorization": f"Bearer {get_token()}",
        }
        if "Content-Type" in self.headers:
            headers["Content-Type"] = self.headers["Content-Type"]

        req = urllib.request.Request(
            f"{TARGET_URL}{self.path}",
            data=body,
            headers=headers,
            method=self.command,
        )
        try:
            with urllib.request.urlopen(req, timeout=300) as resp:
                resp_body = resp.read()
                self.send_response(resp.status)
                if "Content-Type" in resp.headers:
                    self.send_header("Content-Type", resp.headers["Content-Type"])
                self.send_header("Content-Length", str(len(resp_body)))
                self.end_headers()
                self.wfile.write(resp_body)
        except urllib.error.HTTPError as e:
            err_body = e.read()
            self.send_response(e.code)
            self.send_header("Content-Length", str(len(err_body)))
            self.end_headers()
            self.wfile.write(err_body)
        except Exception as e:
            msg = str(e).encode()
            self.send_response(502)
            self.send_header("Content-Length", str(len(msg)))
            self.end_headers()
            self.wfile.write(msg)

    def log_message(self, format, *args):
        pass

if __name__ == "__main__":
    server = ThreadingHTTPServer(("0.0.0.0", 3003), ProxyHandler)
    print(f"GCP IAM proxy listening on :3003 -> {TARGET_URL}", flush=True)
    server.serve_forever()
