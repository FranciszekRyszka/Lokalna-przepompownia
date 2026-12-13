"""
Dashboard SCADA (czas rzeczywisty) dla przepompowni Aqua-Zdrój.

Czyta pliki CSV zapisywane przez scada_consumer (well_rtu_01.csv, well_rtu_02.csv,
tank_main_01.csv) i udostępnia:
  /            stronę dashboardu (static/index.html)
  /api/data    ostatnie N pomiarów każdego urządzenia w formacie JSON
  /api/incidents  ostatnie incydenty z incydenty/incydenty.csv
  /api/status     stan połączenia każdego urządzenia osobno (status.json)
  /api/summary    zakończone incydenty z czasem trwania (incydenty/podsumowanie.csv)
Strona odpytuje /api/data co sekundę, więc wykresy odświeżają się na bieżąco.
"""
import csv
import io
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

DATA_DIR = os.environ.get("CSV_DIR", "/data")
INCIDENT_DIR = os.environ.get("INCIDENT_DIR", "/incidents")
PORT = int(os.environ.get("DASHBOARD_PORT", "8080"))
STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
DEVICES = ["well_rtu_01", "well_rtu_02", "tank_main_01"]
TAIL_BYTES = 256 * 1024          # czytamy tylko koniec pliku – CSV ciągle rośnie


def convert(v):
    if v in ("True", "False"):
        return v == "True"
    try:
        return float(v)
    except (TypeError, ValueError):
        return v


def tail_rows(device, n, path=None):
    path = path or os.path.join(DATA_DIR, f"{device}.csv")
    if not os.path.exists(path):
        return []
    with open(path, "rb") as f:
        header = f.readline().decode("utf-8", "replace")
        size = os.path.getsize(path)
        f.seek(max(len(header.encode()), size - TAIL_BYTES))
        chunk = f.read().decode("utf-8", "replace")
    lines = chunk.splitlines()
    if size > TAIL_BYTES:
        lines = lines[1:]            # pierwsza linia może być ucięta
    reader = csv.DictReader(io.StringIO(header + "\n".join(lines[-n:])))
    return [{k: convert(v) for k, v in row.items()} for row in reader]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/api/data":
            n = min(int(parse_qs(url.query).get("n", ["120"])[0]), 2000)
            body = json.dumps({d: tail_rows(d, n) for d in DEVICES}).encode()
            self.send(200, body, "application/json")
        elif url.path == "/api/status":
            try:
                with open(os.path.join(DATA_DIR, "status.json")) as f:
                    body = f.read().encode()
            except (OSError, ValueError):
                body = b"{}"
            self.send(200, body, "application/json")
        elif url.path == "/api/incidents":
            rows = tail_rows(None, 50, os.path.join(INCIDENT_DIR, "incydenty.csv"))
            self.send(200, json.dumps(rows[::-1]).encode(), "application/json")
        elif url.path == "/api/summary":
            rows = tail_rows(None, 50, os.path.join(INCIDENT_DIR, "podsumowanie.csv"))
            self.send(200, json.dumps(rows[::-1]).encode(), "application/json")
        elif url.path in ("/", "/index.html"):
            with open(os.path.join(STATIC, "index.html"), "rb") as f:
                self.send(200, f.read(), "text/html; charset=utf-8")
        else:
            self.send(404, b"not found", "text/plain")


if __name__ == "__main__":
    print(f"Dashboard: http://0.0.0.0:{PORT}  (CSV z {DATA_DIR})", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
