"""
Odbiornik SCADA dla przepompowni Aqua-Zdrój.

Subskrybuje telemetrię wszystkich urządzeń (ot/aqua_zdroj/+/telemetry)
oraz ich status (online/offline), rozpakowuje JSON i wypisuje najważniejsze
pomiary. O tym, czy odczyt jest anomalią, decyduje WYŁĄCZNIE lokalny model
językowy w Ollamie (ollama_ai.py), osobno dla każdego urządzenia, na podstawie
samych pomiarów z pola "metrics". Z wiadomości czytamy tylko pola z listy
KEEP_FIELDS – resztę odrzucamy.
Odrzuca też wiadomości, w których device_id nie zgadza się z tematem
(próba podszycia się – STRIDE: S).
"""
import csv
import json
import logging
import os
import ssl
import threading
import time
from collections import deque
from datetime import datetime, timezone

import paho.mqtt.client as mqtt

import ollama_ai

MQTT_HOST = os.environ.get("MQTT_HOST", "mosquitto")
MQTT_PORT = int(os.environ.get("MQTT_PORT", "8883"))
MQTT_CAFILE = os.environ.get("MQTT_CAFILE", "/certs/ca.crt")
MQTT_USER = os.environ.get("MQTT_USER", "scada_panel")
MQTT_PASSWORD = os.environ["MQTT_PASSWORD"]
CSV_DIR = os.environ.get("CSV_DIR", "")            # opcjonalnie: katalog na pliki CSV (jeden na urządzenie)
INCIDENT_DIR = os.environ.get("INCIDENT_DIR", "")  # opcjonalnie: katalog rejestru incydentów
# Odbiornik czyta tylko te pola; o anomalii decyduje wyłącznie AI (Ollama).
KEEP_FIELDS = ("timestamp", "sequence_id", "scenario_id", "scenario_code", "company", "device_id",
               "device_name", "device_type", "mqtt_topic", "security_metadata", "metrics")

logging.basicConfig(level=logging.INFO, format="%(asctime)s [scada] %(message)s")
log = logging.getLogger()

# Które pomiary pokazywać dla danego typu urządzenia
SHOW = {
    "RTU/GSM": ["pump_state", "pump_rpm", "motor_current_a", "discharge_pressure_bar",
                "vibration_rms_mm_s", "bearing_temp_c", "gsm_signal_csq"],
    "Telemetry": ["reported_water_level_m", "tank_capacity_pct", "network_main_pressure_bar",
                  "overflow_float_switch_active", "turbidity_ntu"],
}


# ---------- rejestr incydentów ----------
INCIDENT_FIELDS = ["czas_odbioru", "czas_urzadzenia", "id_incydentu", "device_id", "zdarzenie", "czas_trwania_s", "rodzaj",
                   "ai_kategoria", "ai_stride", "ai_powod", "anomaly_score", "ai_score",
                   "sequence_id", "pomiary", "temat"]
CONTEXT_S = float(os.environ.get("INCIDENT_CONTEXT_S", "5"))   # ile sekund danych przed i po incydencie
SUMMARY_FIELDS = ["id_incydentu", "device_id", "poczatek", "koniec", "czas_trwania_s", "rodzaj",
                  "opis_ai", "max_anomaly_score", "max_ai_score", "probek_przed", "probek_w_trakcie", "probek_po", "plik_szczegolow"]

active_incident = {}      # device_id -> słownik trwającego incydentu
closing_incident = {}     # device_id -> incydent po zakończeniu, zbierający dane "po"
history = {}              # device_id -> ostatnie odczyty (do danych "przed")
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
    ml = rec.get("ai", {})
    row = {
        "czas_odbioru": now_iso(),
        "czas_urzadzenia": rec.get("timestamp", ""),
        "id_incydentu": inc_id,
        "device_id": device,
        "zdarzenie": zdarzenie,
        "czas_trwania_s": duration,
        "rodzaj": rodzaj,
        "ai_kategoria": ml.get("ai_kategoria", ""),
        "ai_stride": ml.get("ai_stride", ""),
        "ai_powod": ml.get("ai_powod", ""),
        "anomaly_score": ml.get("anomaly_score", ""),
        "ai_score": ml.get("ai_score", ""),
        "sequence_id": rec.get("sequence_id", ""),
        "pomiary": "; ".join(f"{k}={v}" for k, v in rec.get("metrics", {}).items()),
        "temat": topic,
    }
    f, w = open_csv(os.path.join(INCIDENT_DIR, "incydenty.csv"), INCIDENT_FIELDS)
    with f:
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
            "metrics": rec.get("metrics", {}), "ai": rec.get("ai", {})}


def finish_incident(device):
    """Zapisuje plik szczegółów (przed / w trakcie / po) i wiersz podsumowania."""
    import csv
    with state_lock:
        inc = closing_incident.pop(device, None)
    if not inc or not INCIDENT_DIR:
        return
    opisy = [r["ai"].get("ai_powod") for r in inc["w_trakcie"] if r["ai"].get("ai_anomalia")]
    def top(key):
        vals = [r["ai"].get(key) for r in inc["w_trakcie"] if isinstance(r["ai"].get(key), (int, float))]
        return max(vals) if vals else ""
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
    f, w = open_csv(os.path.join(INCIDENT_DIR, "podsumowanie.csv"), SUMMARY_FIELDS)
    with f:
        w.writerow({"id_incydentu": inc["id"], "device_id": device, "poczatek": inc["start_iso"],
                    "koniec": inc["end_iso"], "czas_trwania_s": inc["duration"],
                    "rodzaj": ", ".join(sorted(inc["rodzaje"])),
                    "opis_ai": opisy[0] if opisy else "",
                    "max_anomaly_score": top("anomaly_score"), "max_ai_score": top("ai_score"),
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
        # dane "po" dla incydentu, który niedawno się zakończył
        closing = closing_incident.get(device)
        if closing:
            if t <= closing["end_t"] + CONTEXT_S and not kind_:
                closing["po"].append(snap)
            else:
                finish_now = device       # okno "po" minęło albo zaczął się nowy incydent
        inc = active_incident.get(device)
    if finish_now:
        finish_incident(finish_now)

    with state_lock:
        if kind_ and not inc:                                   # START
            start_iso = rec.get("timestamp") or datetime.now(timezone.utc).isoformat()
            inc = {"id": f"{device}_{datetime.fromtimestamp(t, timezone.utc):%Y%m%dT%H%M%S}",
                   "start_t": t, "start_iso": start_iso, "rodzaje": set(kind_.split(", ")),
                   "przed": [h for ht, h in hist if t - CONTEXT_S <= ht < t],
                   "w_trakcie": [snap], "po": []}
            active_incident[device] = inc
            event, duration = "START", 0.0
        elif kind_:                                             # TRWA
            inc["w_trakcie"].append(snap)
            inc["rodzaje"].update(kind_.split(", "))
            event, duration = "TRWA", round(t - inc["start_t"], 1)
        elif inc:                                               # KONIEC
            inc["end_t"], inc["end_iso"] = t, rec.get("timestamp")
            inc["duration"] = round(t - inc["start_t"], 1)
            inc["po"].append(snap)
            closing_incident[device] = active_incident.pop(device)
            event, duration = "KONIEC", inc["duration"]
            # gdyby dane przestały przychodzić – zamknij okno "po" po czasie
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
    """Decyzja AI (Ollama): kategoria incydentu albo None, gdy odczyt jest normalny."""
    ai = rec.get("ai", {})
    if ai.get("ai_anomalia"):
        return ai.get("ai_kategoria", "ANOMALIA")
    return None


def on_connect(client, userdata, flags, reason_code, properties):
    if reason_code != 0:
        log.error("Broker odrzucił połączenie: %s", reason_code)
        return
    log.info("Połączono jako %s (TLS). Subskrypcja ot/aqua_zdroj/#", MQTT_USER)
    client.subscribe([("ot/aqua_zdroj/+/telemetry", 1), ("ot/aqua_zdroj/+/status", 1)])


def on_message(client, userdata, msg):
    # każda wiadomość (a więc każde urządzenie) obsługiwana osobno –
    # błąd przy jednym urządzeniu nie zatrzymuje odbioru pozostałych
    try:
        handle_message(msg)
    except Exception:
        log.exception("Błąd obsługi wiadomości z %s", msg.topic)


def open_csv(path, fieldnames):
    """Otwiera CSV do dopisywania. Gdy stary plik ma inne kolumny (np. po
    aktualizacji programu), odkłada go jako *_stary_<czas>.csv i zaczyna nowy."""
    if os.path.exists(path):
        with open(path, newline="") as f:
            header = f.readline().strip().split(",")
        if header != list(fieldnames):
            old = path[:-4] + time.strftime("_stary_%Y%m%dT%H%M%S.csv")
            os.replace(path, old)
            log.warning("Zmieniły się kolumny – stary plik odłożono jako %s", os.path.basename(old))
    new = not os.path.exists(path)
    f = open(path, "a", newline="")
    w = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
    if new:
        w.writeheader()
    return f, w


# Stan połączenia KAŻDEGO urządzenia osobno, liczony zegarem SCADA (chwila odebrania
# wiadomości), a nie znacznikiem czasu z JSON-a – dashboard czyta to z status.json.
DEVICE_STATUS = {}


def update_status(device, **kw):
    st = DEVICE_STATUS.setdefault(device, {"status_mqtt": "", "ostatni_odbior": "", "odebrano": 0})
    st.update(kw)
    if not CSV_DIR:
        return
    tmp = os.path.join(CSV_DIR, ".status.json.tmp")
    with open(tmp, "w") as f:
        json.dump(DEVICE_STATUS, f, ensure_ascii=False)
    os.replace(tmp, os.path.join(CSV_DIR, "status.json"))


def handle_message(msg):
    parts = msg.topic.split("/")            # ot / aqua_zdroj / <device> / <typ>
    if len(parts) != 4:
        return
    device, kind = parts[2], parts[3]

    if kind == "status":
        state = msg.payload.decode(errors="replace")
        (log.warning if state == "offline" else log.info)("STATUS %s: %s", device, state)
        update_status(device, status_mqtt=state)
        if not msg.retain:
            ollama_ai.notify_status(device, state)   # powrót łączności = stan przejściowy
        if state == "offline" and not msg.retain:   # pomijamy stary stan zapamiętany przez broker
            log_incident(device, "OFFLINE", "UTRATA_LACZNOSCI", topic=msg.topic)
        return

    try:
        rec = json.loads(msg.payload)
    except json.JSONDecodeError:
        log.warning("ODRZUCONO %s: treść nie jest poprawnym JSON-em", msg.topic)
        log_incident(device, "ODRZUCONO", "NIEPOPRAWNY_JSON", topic=msg.topic,
                     raw=msg.payload.decode(errors="replace")[:500])
        return

    # etykiety generatora nie mogą wpływać na decyzje – usuwamy je od razu
    rec = {k: v for k, v in rec.items() if k in KEEP_FIELDS}

    if rec.get("device_id") != device:
        log.warning("ODRZUCONO %s: device_id=%r nie pasuje do tematu (możliwe podszycie)",
                    msg.topic, rec.get("device_id"))
        log_incident(device, "ODRZUCONO", "PODSZYCIE (device_id != temat)", rec=rec, topic=msg.topic)
        return

    rec["czas_odbioru"] = now_iso()
    update_status(device, ostatni_odbior=rec["czas_odbioru"],
                  odebrano=DEVICE_STATUS.get(device, {}).get("odebrano", 0) + 1,
                  status_mqtt=DEVICE_STATUS.get(device, {}).get("status_mqtt") or "online")
    m = rec.get("metrics", {})
    ollama_ai.add(rec)                       # odczyt trafia do bufora AI TEGO urządzenia
    rec["ai"] = ollama_ai.latest(device)     # obowiązująca (ostatnia) ocena AI dla urządzenia
    score = ollama_ai.live_score(device)     # anomaly_score liczony dla TEGO odczytu
    if score is not None:
        rec["ai"]["anomaly_score"] = score
    ai = rec["ai"]
    values = ", ".join(f"{k}={m[k]}" for k in SHOW.get(rec.get("device_type"), m) if k in m)
    log.info("%s | %s | AI: %s", device, values, ai.get("ai_kategoria", "czeka na pierwszą ocenę"))
    update_status(device, **{k: v for k, v in ai.items() if k.startswith("ai_") or k == "anomaly_score"})

    kind_ = incident_kind(rec)
    track_incident(device, rec, kind_, msg.topic)
    if m.get("public_ip_exposed"):
        log.warning("UWAGA %s: urządzenie zgłasza publiczny adres IP (public_ip_exposed)", device)

    if CSV_DIR:
        write_csv(rec)


def write_csv(rec):
    import csv
    ai = rec.get("ai", {})
    row = {"czas_odbioru": rec.get("czas_odbioru"), "timestamp": rec.get("timestamp"), "device_id": rec.get("device_id"), **rec.get("metrics", {}),
           "ai_anomalia": ai.get("ai_anomalia", ""), "ai_kategoria": ai.get("ai_kategoria", ""),
           "anomaly_score": ai.get("anomaly_score", ""), "ai_score": ai.get("ai_score", "")}
    f, w = open_csv(os.path.join(CSV_DIR, f"{rec['device_id']}.csv"), list(row))
    with f:
        w.writerow(row)


def main():
    log.info("AI: %s", ollama_ai.info())
    ollama_ai.start()
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="scada-consumer")
    c.username_pw_set(MQTT_USER, MQTT_PASSWORD)
    c.tls_set(ca_certs=MQTT_CAFILE, tls_version=ssl.PROTOCOL_TLS_CLIENT)
    c.on_connect = on_connect
    c.on_message = on_message
    # broker może jeszcze nie działać – próbujemy do skutku zamiast się wyłączać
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
