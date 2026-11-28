"""
Most API -> MQTT dla przepompowni Aqua-Zdrój.

Co kilka sekund pobiera dane telemetryczne z API generatora (JSON),
a każdy rekord publikuje na brokerze w jego temacie mqtt_topic,
np. ot/aqua_zdroj/well_rtu_01/telemetry.

Każde urządzenie (well_rtu_01, well_rtu_02, tank_main_01) łączy się
z brokerem osobnym połączeniem TLS i WŁASNYM kontem, tak jak prawdziwe RTU.
Dzięki temu ACL może ograniczyć każde urządzenie do jego własnych tematów.
"""
import json
import logging
import os
import ssl
import time
import urllib.request

import paho.mqtt.client as mqtt

API_URL = os.environ.get("API_URL", "")            
API_FILE = os.environ.get("API_FILE", "")          
DEVICE_IDS = [d.strip() for d in os.environ.get("DEVICE_IDS", "well_rtu_01,well_rtu_02,tank_main_01").split(",") if d.strip()]
POLL_INTERVAL = float(os.environ.get("POLL_INTERVAL", "5"))
MQTT_HOST = os.environ.get("MQTT_HOST", "mosquitto")
MQTT_PORT = int(os.environ.get("MQTT_PORT", "8883"))
MQTT_CAFILE = os.environ.get("MQTT_CAFILE", "/certs/ca.crt")
CREDENTIALS_FILE = os.environ.get("CREDENTIALS_FILE", "/run/secrets/devices.json")
TOPIC_PREFIX = "ot/aqua_zdroj/"
QOS = 1  

logging.basicConfig(level=logging.INFO, format="%(asctime)s [bridge] %(message)s")
log = logging.getLogger()

with open(CREDENTIALS_FILE) as f:
    CREDENTIALS = json.load(f)          

clients = {}                          
last_sequence = {}                      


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
    """Wyciąga listę rekordów urządzeń z odpowiedzi API (cała paczka albo pojedynczy rekord)."""
    if isinstance(payload, list):
        return payload
    if "device_id" in payload:
        return [payload]
    if payload.get("status") not in (None, "ok"):
        raise ValueError(f"API zwróciło status {payload.get('status')!r}")
    return payload.get("data") or payload.get("devices") or []


def handle_payload(payload):
    for rec in records_from(payload):
        publish_record(rec)


def read_api_once():
    """Jedno zapytanie GET do API. Obsługuje zwykły JSON oraz strumień (SSE / JSON w liniach)."""
    req = urllib.request.Request(API_URL, headers={"Accept": "application/json, text/event-stream"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        ctype = resp.headers.get_content_type()
        if ctype == "application/json":
            handle_payload(json.load(resp))
            return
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
    c.will_set(status_topic, "offline", qos=QOS, retain=True)

    def on_connect(client, userdata, flags, reason_code, properties):
        if reason_code == 0:
            log.info("%s: połączono z brokerem (TLS)", device_id)
            client.publish(status_topic, "online", qos=QOS, retain=True)
        else:
            log.error("%s: broker odrzucił połączenie: %s", device_id, reason_code)

    c.on_connect = on_connect
    c.connect(MQTT_HOST, MQTT_PORT, keepalive=60)
    c.loop_start()
    clients[device_id] = c
    return c


def publish_record(rec):
    device_id = rec.get("device_id", "")
    topic = rec.get("mqtt_topic", "")

    if topic != f"{TOPIC_PREFIX}{device_id}/telemetry":
        log.warning("Pominięto rekord: niezgodny temat %r dla urządzenia %r", topic, device_id)
        return
    if device_id not in CREDENTIALS:
        log.warning("Pominięto rekord: brak konta dla urządzenia %r", device_id)
        return

    seq = rec.get("sequence_id")
    if seq is not None and last_sequence.get(device_id) == seq:
        return

    info = get_client(device_id).publish(topic, json.dumps(rec, ensure_ascii=False), qos=QOS)
    info.wait_for_publish(timeout=10)
    last_sequence[device_id] = seq
    log.info("%s -> %s (seq %s, anomaly=%s)", device_id, topic, seq, rec.get("is_anomaly"))


def main():
    if not API_URL and not API_FILE:
        raise SystemExit("Ustaw API_URL (adres API) albo API_FILE (plik JSON).")
    log.info("Start: źródło=%s, broker=%s:%s", API_URL or API_FILE, MQTT_HOST, MQTT_PORT)
    while True:
        try:
            if API_FILE:
                with open(API_FILE) as f:
                    handle_payload(json.load(f))
            else:
                read_api_once()
        except Exception as e: 
            log.error("Błąd pobierania/publikacji: %s", e)
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
