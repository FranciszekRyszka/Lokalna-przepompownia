"""
Most API -> MQTT dla przepompowni Aqua-Zdrój.

Co kilka sekund pobiera dane telemetryczne z API generatora (JSON),
a każdy rekord publikuje na brokerze w jego temacie mqtt_topic,
np. ot/aqua_zdroj/well_rtu_01/telemetry.

Każde urządzenie (well_rtu_01, well_rtu_02, tank_main_01) łączy się
z brokerem osobnym połączeniem TLS i WŁASNYM kontem, tak jak prawdziwe RTU.
Dzięki temu ACL może ograniczyć każde urządzenie do jego własnych tematów.

Każde urządzenie ma też WŁASNY wątek i kolejkę: odczyt z API tylko rozdziela
rekordy, a publikacją zajmuje się wątek danego urządzenia. Problem z jednym
urządzeniem (np. złe hasło, rozłączenie) nie zatrzymuje pozostałych.
"""
import json
import logging
import os
import queue
import ssl
import threading
import time
import urllib.request

import paho.mqtt.client as mqtt

API_URL = os.environ.get("API_URL", "")            # adres API od prowadzącego
API_FILE = os.environ.get("API_FILE", "")          # albo lokalny plik JSON (do testów)
DEVICE_IDS = [d.strip() for d in os.environ.get("DEVICE_IDS", "well_rtu_01,well_rtu_02,tank_main_01").split(",") if d.strip()]
POLL_INTERVAL = float(os.environ.get("POLL_INTERVAL", "5"))
MQTT_HOST = os.environ.get("MQTT_HOST", "mosquitto")
MQTT_PORT = int(os.environ.get("MQTT_PORT", "8883"))
MQTT_CAFILE = os.environ.get("MQTT_CAFILE", "/certs/ca.crt")
CREDENTIALS_FILE = os.environ.get("CREDENTIALS_FILE", "/run/secrets/devices.json")
TOPIC_PREFIX = "ot/aqua_zdroj/"
# Do brokera przekazujemy TYLKO te pola (identyfikacja urządzenia + pomiary).
# Wszystko inne z API jest odrzucane – system nie korzysta z ocen generatora.
KEEP_FIELDS = ("timestamp", "sequence_id", "scenario_id", "scenario_code", "company", "device_id",
               "device_name", "device_type", "mqtt_topic", "security_metadata", "metrics")
QOS = 1  # zgodnie z recommended_qos w danych z API

logging.basicConfig(level=logging.INFO, format="%(asctime)s [bridge] %(message)s")
log = logging.getLogger()

with open(CREDENTIALS_FILE) as f:
    CREDENTIALS = json.load(f)          # {"well_rtu_01": "haslo", ...}

clients = {}                            # device_id -> mqtt.Client
last_sequence = {}                      # device_id -> ostatnio wysłany sequence_id
queues = {}                             # device_id -> kolejka rekordów do wysłania


def _get_json(url):
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.load(resp)


def _records_from(payload):
    """Wyciąga rekordy urządzeń z odpowiedzi API (lista, {data:[...]} albo pojedynczy rekord)."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        if payload.get("status") not in (None, "ok"):
            raise ValueError(f"API zwróciło status {payload.get('status')!r}")
        if "device_id" in payload:
            return [payload]
        return payload.get("data") or payload.get("devices") or []
    return []


def records_from(payload):
    """Wyciąga rekordy urządzeń z odpowiedzi API. Obsługuje: listę rekordów,
    pojedynczy rekord, {"data": [...]}, {"devices": [...]} oraz słownik
    {"well_rtu_01": {...}, ...} – każde urządzenie może przyjść osobno."""
    if isinstance(payload, list):
        out = []
        for p in payload:
            out += records_from(p)
        return out
    if not isinstance(payload, dict):
        return []
    if "device_id" in payload:
        return [payload]
    if payload.get("status") not in (None, "ok"):
        raise ValueError(f"API zwróciło status {payload.get('status')!r}")
    for key in ("data", "devices", "records", "telemetry"):
        if key in payload:
            return records_from(payload[key])
    # słownik urządzeń: {"well_rtu_01": {...}}
    out = []
    for dev, rec in payload.items():
        if isinstance(rec, dict) and dev in DEVICE_IDS:
            out.append({"device_id": dev, **rec})
    return out


_seen_format = False


def handle_payload(payload):
    """Rozdziela rekordy do kolejek urządzeń – nic tu nie czeka na broker."""
    global _seen_format
    recs = records_from(payload)
    if not _seen_format:                 # raz pokazujemy, jak wygląda JSON z API (pomoc w diagnozie)
        _seen_format = True
        log.info("Format API: %s", ", ".join(f"{r.get('device_id')}: pola {sorted(r)}" for r in recs[:3])
                 or f"brak rekordów, klucze odpowiedzi: {sorted(payload) if isinstance(payload, dict) else type(payload).__name__}")
    for rec in recs:
        device_id = rec.get("device_id", "")
        q = queues.get(device_id)
        if q is None:
            log.warning("Pominięto rekord: nieznane urządzenie %r", device_id)
            continue
        if q.full():                     # urządzenie nie nadąża – wyrzucamy najstarszą próbkę
            try:
                q.get_nowait()
            except queue.Empty:
                pass
        q.put(rec)


sent = {}                               # device_id -> liczba wysłanych od ostatniego raportu


def device_worker(device_id):
    """Osobny wątek jednego urządzenia: publikuje jego rekordy niezależnie od innych."""
    q = queues[device_id]
    while True:
        try:
            rec = q.get(timeout=30)
        except queue.Empty:
            log.warning("%s: od 30 s brak danych z API dla tego urządzenia", device_id)
            continue
        try:
            if publish_record(rec):
                sent[device_id] = sent.get(device_id, 0) + 1
        except Exception as e:           # błąd jednego urządzenia nie dotyka pozostałych
            log.error("%s: błąd publikacji: %s", device_id, e)
            if device_id in clients and not clients[device_id].is_connected():
                time.sleep(1)


def read_api_once():
    """Jedno zapytanie GET do API. Obsługuje zwykły JSON oraz strumień (SSE / JSON w liniach)."""
    req = urllib.request.Request(API_URL, headers={"Accept": "application/json, text/event-stream"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        ctype = resp.headers.get_content_type()
        if ctype == "application/json":
            handle_payload(json.load(resp))
            return
        # strumień: każda linia to "data: {...}" (SSE) albo sam JSON
        for raw in resp:
            line = raw.decode("utf-8", errors="replace").strip()
            if line.startswith("data:"):
                line = line[5:].strip()
            if line.startswith("{") or line.startswith("["):
                try:
                    handle_payload(json.loads(line))
                except json.JSONDecodeError:
                    log.warning("Pominięto niepoprawną linię strumienia")


def get_client(device_id):
    """Zwraca połączonego klienta MQTT dla urządzenia (tworzy go przy pierwszym użyciu)."""
    if device_id in clients:
        return clients[device_id]

    status_topic = f"{TOPIC_PREFIX}{device_id}/status"
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"{device_id}-rtu")
    c.username_pw_set(device_id, CREDENTIALS[device_id])
    c.tls_set(ca_certs=MQTT_CAFILE, tls_version=ssl.PROTOCOL_TLS_CLIENT)
    # Last Will: gdy RTU zniknie bez rozłączenia, broker sam opublikuje "offline"
    c.will_set(status_topic, "offline", qos=QOS, retain=True)

    def on_connect(client, userdata, flags, reason_code, properties):
        if reason_code == 0:
            log.info("%s: połączono z brokerem (TLS)", device_id)
            client.publish(status_topic, "online", qos=QOS, retain=True)
        else:
            log.error("%s: broker odrzucił połączenie: %s", device_id, reason_code)

    def on_disconnect(client, userdata, flags, reason_code, properties):
        log.warning("%s: rozłączono z brokerem (%s) – ponawiam", device_id, reason_code)

    c.on_connect = on_connect
    c.on_disconnect = on_disconnect
    c.reconnect_delay_set(min_delay=1, max_delay=10)
    c.connect_async(MQTT_HOST, MQTT_PORT, keepalive=60)   # łączy się i wznawia połączenie w tle
    c.loop_start()
    clients[device_id] = c
    return c


def publish_record(rec):
    device_id = rec.get("device_id", "")
    topic = rec.get("mqtt_topic") or f"{TOPIC_PREFIX}{device_id}/telemetry"
    rec["mqtt_topic"] = topic

    # Kontrola wejścia: temat musi pasować do urządzenia i znanego prefiksu
    if topic != f"{TOPIC_PREFIX}{device_id}/telemetry":
        log.warning("Pominięto rekord: niezgodny temat %r dla urządzenia %r", topic, device_id)
        return False
    if device_id not in CREDENTIALS:
        log.warning("Pominięto rekord: brak konta dla urządzenia %r", device_id)
        return False

    # Nie wysyłamy dwa razy tej samej próbki
    seq = rec.get("sequence_id")
    if seq is not None and last_sequence.get(device_id) == seq:
        return False

    clean = {k: v for k, v in rec.items() if k in KEEP_FIELDS}
    c = get_client(device_id)
    info = c.publish(topic, json.dumps(clean, ensure_ascii=False), qos=QOS)
    info.wait_for_publish(timeout=5)
    if not info.is_published():
        raise RuntimeError("broker nie potwierdził wiadomości (brak połączenia?)")
    last_sequence[device_id] = seq
    log.info("%s -> %s (seq %s)", device_id, topic, seq)
    return True


def report_loop():
    """Co 30 s jedna linia na urządzenie: ile wysłano i czy jest połączone z brokerem."""
    while True:
        time.sleep(30)
        for d in queues:
            c = clients.get(d)
            log.info("%s: wysłano %d wiadomości w 30 s, broker: %s", d, sent.pop(d, 0),
                     "połączone" if c and c.is_connected() else "BRAK POŁĄCZENIA")


def main():
    if not API_URL and not API_FILE:
        raise SystemExit("Ustaw API_URL (adres API) albo API_FILE (plik JSON).")
    log.info("Start: źródło=%s, broker=%s:%s", API_URL or API_FILE, MQTT_HOST, MQTT_PORT)
    for device_id in DEVICE_IDS:
        if device_id not in CREDENTIALS:
            log.error("%s: brak hasła w devices.json – urządzenie pominięte", device_id)
            continue
        queues[device_id] = queue.Queue(maxsize=100)
        get_client(device_id)
        threading.Thread(target=device_worker, args=(device_id,), daemon=True,
                         name=device_id).start()
        log.info("%s: wątek urządzenia uruchomiony", device_id)
    threading.Thread(target=report_loop, daemon=True, name="raport").start()
    while True:
        try:
            if API_FILE:
                with open(API_FILE) as f:
                    handle_payload(json.load(f))
            else:
                read_api_once()
        except Exception as e:  # błąd API lub sieci nie może zatrzymać mostu
            log.error("Błąd pobierania/publikacji: %s", e)
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
