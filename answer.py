"""vinyl-answer: receives your replies to "unrecognised record" pushes (HA rest_command -> here).

POST /answer  {"id": <lookup id>, "action": "yes"|"name"|"guest"|"no"|"undo", "text": "<typed name>"}
with header X-Vinyl-Token: $ANSWER_TOKEN. Stores the answer in vinyl.db (lookups) and starts vinyl-sync, which
files the record and confirms by push. Bound to the LAN address only (ANSWER_BIND); NOT a Funnel path.
"""
import hmac, json, os, sqlite3, subprocess, sys
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DB = Path(os.environ.get("VINYL_DB", Path.home() / ".local/share/vinyl/vinyl.db"))
TOKEN = os.environ.get("ANSWER_TOKEN", "")
HOST, PORT = os.environ.get("ANSWER_BIND", "10.0.32.9:8096").rsplit(":", 1)
ACTIONS = {"yes", "name", "guest", "no", "undo"}          # undo: only for "Added" (committed) pushes


class H(BaseHTTPRequestHandler):
    server_version = "vinyl-answer"

    def log_message(self, *a):
        pass

    def reply(self, code, msg):
        body = json.dumps({"ok": code == 200, "message": msg}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path != "/answer":
            return self.reply(404, "not found")
        if not TOKEN or not hmac.compare_digest(self.headers.get("X-Vinyl-Token", ""), TOKEN):
            return self.reply(403, "bad token")
        try:
            d = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 2048)))
            lid, action = int(d["id"]), str(d["action"]).lower()
            text = str(d.get("text") or "")[:200].strip()
            assert action in ACTIONS and (action != "name" or text)
        except Exception:
            return self.reply(400, "expected {id, action: yes|name|guest|no|undo, text}")
        c = sqlite3.connect(DB, timeout=300)
        cur = c.execute("UPDATE lookups SET status='answered', answer=?, updated=? WHERE id=? AND status IN ('asked', 'committed')",
                        (json.dumps({"action": action, "text": text}), datetime.now(timezone.utc).isoformat(timespec="seconds"), lid))
        c.commit()
        c.close()
        if not cur.rowcount:
            return self.reply(409, "already answered (or no such lookup)")
        print(f"lookup #{lid}: {action}{' ' + json.dumps(text) if text else ''}", flush=True)
        subprocess.run(["systemctl", "--user", "start", "--no-block", "vinyl-sync.service"], check=False)
        self.reply(200, "thanks")


if __name__ == "__main__":
    if not TOKEN:
        sys.exit("ANSWER_TOKEN not set")
    print(f"vinyl-answer on {HOST}:{PORT}", file=sys.stderr, flush=True)
    ThreadingHTTPServer((HOST, int(PORT)), H).serve_forever()
