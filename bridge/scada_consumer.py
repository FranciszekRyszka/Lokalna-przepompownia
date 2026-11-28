"""
Odbiornik SCADA dla przepompowni Aqua-Zdrój.

Subskrybuje telemetrię wszystkich urządzeń (ot/aqua_zdroj/+/telemetry)
oraz ich status (online/offline), rozpakowuje JSON i wypisuje najważniejsze
pomiary. Sygnalizuje anomalie z Edge AI i odrzuca wiadomości, w których
device_id w treści nie zgadza się z tematem (próba podszycia się – STRIDE: S).
"""
import json
import logging
import os
import ssl
import threading
import time
from collections import deque
from datetime import datetime, timezone

import paho.mqtt.client as mqtt

MQTT_HOST = os.environ.get("MQTT_HOST", "mosquitto")
MQTT_PORT = int(os.environ.get("MQTT_PORT", "8883"))
MQTT_CAFILE = os.environ.get("MQTT_CAFILE", "/certs/ca.crt")
MQTT_USER = os.environ.get("MQTT_USER", "scada_panel")
MQTT_PASSWORD = os.environ["MQTT_PASSWORD"]
CSV_DIR = os.environ.get("CSV_DIR", "")           
INCIDENT_DIR = os.environ.get("INCIDENT_DIR", "") 

logging.basicConfig(level=logging.INFO, format="%(asctime)s [scada] %(message)s")
log = logging.getLogger()

SHOW = {
    "RTU/GSM": ["pump_state", "pump_rpm", "motor_current_a", "discharge_pressure_bar",
                "vibration_rms_mm_s", "bearing_temp_c", "gsm_signal_csq"],
    "Telemetry": ["reported_water_level_m", "tank_capacity_pct", "network_main_pressure_bar",
                  "overflow_float_switch_active", "turbidity_ntu"],
}


INCIDENT_FIELDS = ["czas_odbioru", "czas_urzadzenia", "id_incydentu", "device_id", "zdarzenie", "czas_trwania_s", "rodzaj",
                   "operation_mode", "is_anomaly", "ai_alert", "stride_threat", "ai_anomaly_score",
                   "sequence_id", "pomiary", "temat"]
CONTEXT_S = float(os.environ.get("INCIDENT_CONTEXT_S", "5"))  
SUMMARY_FIELDS = ["id_incydentu", "device_id", "poczatek", "koniec", "czas_trwania_s", "rodzaj",
                  "max_anomaly_score", "probek_przed", "probek_w_trakcie", "probek_po", "plik_szczegolow"]

active_incident = {}      
closing_incident = {}     
history = {}          
state_lock = threading.Lock()


def now_iso():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def log_incident(device, zdarzenie, rodzaj, rec=None, topic="", raw=None, inc_id="", duration=""):
    """Dopisuje incydent do incydenty.csv (tabela) i incydenty.jsonl (pełny dowód)."""
    if not INCIDENT_DIR:
        return
    import csv
    rec = rec or {}
    ai = rec.get("edge_ai", {})
    row = {
        "czas_odbioru": now_iso(),
        "czas_urzadzenia": rec.get("timestamp", ""),
        "id_incydentu": inc_id,
        "device_id": device,
        "zdarzenie": zdarzenie,
        "czas_trwania_s": duration,
        "rodzaj": rodzaj,
        "operation_mode": rec.get("operation_mode", ""),
        "is_anomaly": rec.get("is_anomaly", ""),
        "ai_alert": ai.get("alert", ""),
        "stride_threat": ai.get("stride_threat", ""),
        "ai_anomaly_score": ai.get("anomaly_score", ""),
        "sequence_id": rec.get("sequence_id", ""),
        "pomiary": "; ".join(f"{k}={v}" for k, v in rec.get("metrics", {}).items()),
        "temat": topic,
    }
    path = os.path.join(INCIDENT_DIR, "incydenty.csv")
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=INCIDENT_FIELDS)
        if new:
            w.writeheader()
        w.writerow(row)
    with open(os.path.join(INCIDENT_DIR, "incydenty.jsonl"), "a") as f:
        f.write(json.dumps({**row, "wiadomosc": rec or raw}, ensure_ascii=False) + "\n")



def rec_time(rec):
    """Czas odczytu z urządzenia (sekundy); gdy brak – czas odbioru."""
    try:
        return datetime.fromisoformat(rec["timestamp"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return time.time()


def snapshot(rec):
    """Zwięzły zapis odczytu do pliku szczegółów incydentu."""
    return {"timestamp": rec.get("timestamp"), "sequence_id": rec.get("sequence_id"),
            "operation_mode": rec.get("operation_mode"), "is_anomaly": rec.get("is_anomaly"),
            "metrics": rec.get("metrics", {}), "edge_ai": rec.get("edge_ai", {})}


def finish_incident(device):
    """Zapisuje plik szczegółów (przed / w trakcie / po) i wiersz podsumowania."""
    import csv
    with state_lock:
        inc = closing_incident.pop(device, None)
    if not inc or not INCIDENT_DIR:
        return
    scores = [r["edge_ai"].get("anomaly_score") for r in inc["w_trakcie"]
              if isinstance(r["edge_ai"].get("anomaly_score"), (int, float))]
    details_dir = os.path.join(INCIDENT_DIR, "szczegoly")
    os.makedirs(details_dir, exist_ok=True)
    fname = f"{inc['id']}.json"
    data = {
        "id_incydentu": inc["id"], "device_id": device,
        "poczatek": inc["start_iso"], "koniec": inc["end_iso"], "czas_trwania_s": inc["duration"],
        "rodzaj": sorted(inc["rodzaje"]), "okno_kontekstu_s": CONTEXT_S,
        f"dane_{int(CONTEXT_S)}s_przed": inc["przed"],
        "dane_w_trakcie": inc["w_trakcie"],
        f"dane_{int(CONTEXT_S)}s_po": inc["po"],
    }
    with open(os.path.join(details_dir, fname), "w") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    path = os.path.join(INCIDENT_DIR, "podsumowanie.csv")
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=SUMMARY_FIELDS)
        if new:
            w.writeheader()
        w.writerow({"id_incydentu": inc["id"], "device_id": device, "poczatek": inc["start_iso"],
                    "koniec": inc["end_iso"], "czas_trwania_s": inc["duration"],
                    "rodzaj": ", ".join(sorted(inc["rodzaje"])),
                    "max_anomaly_score": max(scores) if scores else "",
                    "probek_przed": len(inc["przed"]), "probek_w_trakcie": len(inc["w_trakcie"]),
                    "probek_po": len(inc["po"]), "plik_szczegolow": f"szczegoly/{fname}"})
    log.info("Zapisano incydent %s (%.1f s) -> szczegoly/%s", inc["id"], inc["duration"], fname)


def track_incident(device, rec, kind_, topic):
    """Prowadzi stan incydentu: START / TRWA / KONIEC oraz dane przed i po."""
    t = rec_time(rec)
    snap = snapshot(rec)
    finish_now = None
    with state_lock:
        hist = history.setdefault(device, deque(maxlen=500))
        closing = closing_incident.get(device)
        if closing:
            if t <= closing["end_t"] + CONTEXT_S and not kind_:
                closing["po"].append(snap)
            else:
                finish_now = device     
        inc = active_incident.get(device)
    if finish_now:
        finish_incident(finish_now)

    with state_lock:
        if kind_ and not inc:                               
            start_iso = rec.get("timestamp") or datetime.now(timezone.utc).isoformat()
            inc = {"id": f"{device}_{datetime.fromtimestamp(t, timezone.utc):%Y%m%dT%H%M%S}",
                   "start_t": t, "start_iso": start_iso, "rodzaje": set(kind_.split(", ")),
                   "przed": [h for ht, h in hist if t - CONTEXT_S <= ht < t],
                   "w_trakcie": [snap], "po": []}
            active_incident[device] = inc
            event, duration = "START", 0.0
        elif kind_:                                          
            inc["w_trakcie"].append(snap)
            inc["rodzaje"].update(kind_.split(", "))
            event, duration = "TRWA", round(t - inc["start_t"], 1)
        elif inc:                                              
            inc["end_t"], inc["end_iso"] = t, rec.get("timestamp")
            inc["duration"] = round(t - inc["start_t"], 1)
            inc["po"].append(snap)
            closing_incident[device] = active_incident.pop(device)
            event, duration = "KONIEC", inc["duration"]
            threading.Timer(CONTEXT_S + 2, finish_incident, args=(device,)).start()
        else:
            event = None
        hist.append((t, snap))

    if event == "START":
        log.warning("!!! ALARM %s: %s", device, kind_)
    if event:
        log_incident(device, event, kind_ or "POWROT_DO_NORMY", rec, topic,
                     inc_id=inc["id"], duration=duration)
        if event == "KONIEC":
            log.info("Koniec incydentu %s po %.1f s", device, duration)


def incident_kind(rec):
    """Zwraca opis incydentu albo None, gdy odczyt jest normalny."""
    ai = rec.get("edge_ai", {})
    parts = []
    if ai.get("stride_threat", "NONE") not in ("NONE", None):
        parts.append(f"STRIDE:{ai['stride_threat']}")
    if ai.get("alert", "NONE") not in ("NONE", None):
        parts.append(f"EDGE_AI:{ai['alert']}")
    if rec.get("is_anomaly") is True:
        parts.append("ANOMALIA")
    if rec.get("operation_mode") not in (None, "normal"):
        parts.append(f"TRYB:{rec.get('operation_mode')}")
    return ", ".join(parts) or None


def on_connect(client, userdata, flags, reason_code, properties):
    if reason_code != 0:
        log.error("Broker odrzucił połączenie: %s", reason_code)
        return
    log.info("Połączono jako %s (TLS). Subskrypcja ot/aqua_zdroj/#", MQTT_USER)
    client.subscribe([("ot/aqua_zdroj/+/telemetry", 1), ("ot/aqua_zdroj/+/status", 1)])


def on_message(client, userdata, msg):
    parts = msg.topic.split("/")           
    device, kind = parts[2], parts[3]

    if kind == "status":
        state = msg.payload.decode(errors="replace")
        (log.warning if state == "offline" else log.info)("STATUS %s: %s", device, state)
        if state == "offline" and not msg.retain:  
            log_incident(device, "OFFLINE", "UTRATA_LACZNOSCI", topic=msg.topic)
        return

    try:
        rec = json.loads(msg.payload)
    except json.JSONDecodeError:
        log.warning("ODRZUCONO %s: treść nie jest poprawnym JSON-em", msg.topic)
        log_incident(device, "ODRZUCONO", "NIEPOPRAWNY_JSON", topic=msg.topic,
                     raw=msg.payload.decode(errors="replace")[:500])
        return

    if rec.get("device_id") != device:
        log.warning("ODRZUCONO %s: device_id=%r nie pasuje do tematu (możliwe podszycie)",
                    msg.topic, rec.get("device_id"))
        log_incident(device, "ODRZUCONO", "PODSZYCIE (device_id != temat)", rec=rec, topic=msg.topic)
        return

    m = rec.get("metrics", {})
    ai = rec.get("edge_ai", {})
    values = ", ".join(f"{k}={m[k]}" for k in SHOW.get(rec.get("device_type"), m) if k in m)
    log.info("%s | %s | anomaly_score=%s", device, values, ai.get("anomaly_score"))

    kind_ = incident_kind(rec)
    if kind_ or active_incident.get(device) or closing_incident.get(device) or INCIDENT_DIR:
        track_incident(device, rec, kind_, msg.topic)
    if m.get("public_ip_exposed"):
        log.warning("UWAGA %s: urządzenie zgłasza publiczny adres IP (public_ip_exposed)", device)

    if CSV_DIR:
        write_csv(rec)


def write_csv(rec):
    import csv
    row = {"timestamp": rec.get("timestamp"), "device_id": rec.get("device_id"),
           "is_anomaly": rec.get("is_anomaly"), **rec.get("metrics", {}),
           **{f"ai_{k}": v for k, v in rec.get("edge_ai", {}).items()}}
    path = os.path.join(CSV_DIR, f"{rec['device_id']}.csv")
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(row), extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerow(row)


def main():
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="scada-consumer")
    c.username_pw_set(MQTT_USER, MQTT_PASSWORD)
    c.tls_set(ca_certs=MQTT_CAFILE, tls_version=ssl.PROTOCOL_TLS_CLIENT)
    c.on_connect = on_connect
    c.on_message = on_message
    while True:
        try:
            c.connect(MQTT_HOST, MQTT_PORT, keepalive=60)
            break
        except OSError as e:
            log.error("Brak połączenia z %s:%s (%s) – ponowna próba za 5 s", MQTT_HOST, MQTT_PORT, e)
            time.sleep(5)
    c.loop_forever(retry_first_connection=True)


if __name__ == "__main__":
    main()
