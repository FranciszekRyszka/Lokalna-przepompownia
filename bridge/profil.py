"""
Budowa profilu normalnej pracy (warunki brzegowe) dla każdego urządzenia osobno.

Wejście: pliki CSV zapisywane przez SCADA (scada-data/<urządzenie>.csv) z okresu
normalnej pracy. Wyjście: profil.json, z którego korzysta ocena AI.

Jak liczymy normę (odporną na błędy statystyczne):
  1. Mediana i MAD (mediana odchyleń) zamiast średniej i odchylenia standardowego,
     bo pojedyncze skoki i krótkie incydenty w danych prawie ich nie zmieniają.
     sigma_r = 1,4826 · MAD (dla rozkładu normalnego równa odchyleniu std).
  2. Czyszczenie: odrzucamy odczyty, w których któryś pomiar odbiega od mediany
     o więcej niż 6·sigma_r (np. epizod zużycia łożysk w danych), i liczymy jeszcze raz.
  3. Pas normy = mediana ± K·sigma_r (K=4), ale nie węższy niż zakres
     faktycznie zaobserwowany w czystych danych (percentyl 0,1-99,9).
  4. Szybkość zmian: maksymalna zmiana na sekundę w czystych danych (bez przerw w łączności).
  5. Zbiornik: zależności fizyczne - poziom − ciśnienie hydrostatyczne
     oraz zapełnienie[%] ≈ poziom/H·100.
  6. Pomiary „szumiące” (zmieniają się co odczyt) - jeśli nagle stoją w miejscu,
     to podejrzenie zamrożenia czujnika lub powtórki starych danych (replay).

Użycie:
  python profil.py --csv-dir /data --out profil.json
"""
import argparse
import csv
import glob
import json
import math
import os
import statistics as st
from datetime import datetime

DEVICES = {"well_rtu_01": "well", "well_rtu_02": "well", "tank_main_01": "tank"}
METRICS = {
    "well": ["pump_rpm", "motor_current_a", "discharge_pressure_bar", "vibration_rms_mm_s",
             "bearing_temp_c", "gsm_signal_csq"],
    "tank": ["reported_water_level_m", "hydrostatic_pressure_m_h2o", "tank_capacity_pct",
             "network_main_pressure_bar", "turbidity_ntu"],
}
# poziom zbiornika zmienia się w czasie (napełnianie/opróżnianie) - pas = zakres pracy ± zapas
LEVEL_MARGIN_M = 0.5
K = 4.0          # szerokość pasa normy w sigma_r
CLEAN_K = 6.0    # próg odrzucania podczas czyszczenia
GAP_S = 3.0      # przerwa dłuższa niż tyle = utrata łączności (nie liczymy tempa zmian przez nią)


def quantile(v, q):
    v = sorted(v)
    if not v:
        return float("nan")
    i = (len(v) - 1) * q
    lo, hi = math.floor(i), math.ceil(i)
    return v[lo] + (v[hi] - v[lo]) * (i - lo)


def robust(v):
    med = st.median(v)
    mad = st.median([abs(x - med) for x in v])
    return med, 1.4826 * mad


def step(v):
    u = sorted(set(round(x, 6) for x in v))
    d = [b - a for a, b in zip(u, u[1:]) if b - a > 1e-9]
    return min(d) if d else 0.0


def load(path):
    rows = []
    with open(path) as f:
        for r in csv.DictReader(f):
            try:
                # czas z urządzenia - odczyty co ~1 s (czas odbioru bywa „ściśnięty” po przerwach)
                t = datetime.fromisoformat(r.get("timestamp") or r["czas_odbioru"]).timestamp()
            except (KeyError, ValueError):
                continue
            rows.append((t, r))
    rows.sort(key=lambda x: x[0])
    return rows


def num(r, k):
    try:
        return float(r[k])
    except (KeyError, TypeError, ValueError):
        return None


def build_device(device, rows):
    kind = DEVICES[device]
    mets = METRICS[kind]
    data = {m: [num(r, m) for _, r in rows] for m in mets}
    ok = [all(data[m][i] is not None for m in mets) for i in range(len(rows))]
    # 1. pierwsze przybliżenie normy
    base = {m: robust([x for x, o in zip(data[m], ok) if o]) for m in mets}
    # 2. czyszczenie: odrzucamy odczyty z dużym odchyleniem w którymkolwiek pomiarze
    clean = []
    for i, o in enumerate(ok):
        if not o:
            continue
        bad = False
        for m in mets:
            med, sr = base[m]
            sr = max(sr, step(data[m]) or 1e-6)
            # poziom zbiornika zmienia się w czasie - nie czyścimy go po odchyleniu od mediany
            if m not in ("reported_water_level_m", "hydrostatic_pressure_m_h2o", "tank_capacity_pct") \
                    and abs(data[m][i] - med) > CLEAN_K * sr:
                bad = True
        clean.append(not bad)
    idx = [i for i, c in zip([i for i in range(len(rows)) if ok[i]], clean) if c]
    prof = {"typ": kind, "probek": len(rows), "probek_czystych": len(idx),
            "odrzucone_jako_odstajace": len([c for c in clean if not c]), "pomiary": {}}
    times = [rows[i][0] for i in idx]
    for m in mets:
        v = [data[m][i] for i in idx]
        med, sr = robust(v)
        q = step(v)
        sr = max(sr, q)                                   # nie mniej niż krok pomiaru
        p_lo, p_hi = quantile(v, 0.001), quantile(v, 0.999)
        lo, hi = min(med - K * sr, p_lo), max(med + K * sr, p_hi)
        if m in ("reported_water_level_m", "hydrostatic_pressure_m_h2o"):
            lo, hi = p_lo - LEVEL_MARGIN_M, p_hi + LEVEL_MARGIN_M
        if m == "gsm_signal_csq":
            lo = max(lo, 10.0)                            # CSQ < 10 = słabe łącze (dokumentacja modemów)
        if m == "tank_capacity_pct":
            lo, hi = p_lo - LEVEL_MARGIN_M / 6 * 100, p_hi + LEVEL_MARGIN_M / 6 * 100
        # tempo zmian między kolejnymi odczytami (bez przerw w łączności)
        rates = [abs(v[j] - v[j - 1]) / (times[j] - times[j - 1])
                 for j in range(1, len(v)) if 0.5 <= times[j] - times[j - 1] <= GAP_S]
        diffs = [v[j] - v[j - 1] for j in range(1, len(v)) if 0 < times[j] - times[j - 1] <= GAP_S]
        lag1 = None
        if len(diffs) > 10 and st.pstdev(v) > 0:
            mu = st.mean(v)
            lag1 = sum((v[j] - mu) * (v[j - 1] - mu) for j in range(1, len(v))) / (len(v) * st.pvariance(v))
        prof["pomiary"][m] = {
            "srednia": round(st.mean(v), 4), "odchylenie_std": round(st.pstdev(v), 4),
            "mediana": round(med, 4), "sigma_r": round(sr, 4), "krok": round(q, 4),
            "min": round(min(v), 4), "max": round(max(v), 4),
            "norma_od": round(lo, 3), "norma_do": round(hi, 3),
            "max_zmiana_na_s": round(max(rates) * 2, 3) if rates else None,   # z zapasem ×2
            "szum": bool(lag1 is not None and lag1 < 0.5),   # zmienia się losowo co odczyt
        }
    if kind == "tank":
        g = [data["reported_water_level_m"][i] - data["hydrostatic_pressure_m_h2o"][i] for i in idx]
        med, sr = robust(g)
        sr = max(sr, 0.01)
        prof["zaleznosci"] = {
            "poziom_minus_hydro": {"mediana": round(med, 4), "sigma_r": round(sr, 4),
                                   "norma_od": round(min(med - K * sr, quantile(g, 0.001)) - 0.02, 3),
                                   "norma_do": round(max(med + K * sr, quantile(g, 0.999)) + 0.02, 3)},
        }
        lv = [data["reported_water_level_m"][i] for i in idx]
        cp = [data["tank_capacity_pct"][i] for i in idx]
        mx, my = st.mean(lv), st.mean(cp)
        slope = sum((a - mx) * (b - my) for a, b in zip(lv, cp)) / sum((a - mx) ** 2 for a in lv)
        res = [b - (my + slope * (a - mx)) for a, b in zip(lv, cp)]
        prof["zaleznosci"]["zapelnienie_vs_poziom"] = {
            "procent_na_metr": round(slope, 3), "wysokosc_zbiornika_m": round(100 / slope, 2),
            "odchylka_max": round(max(abs(r) for r in res) + 0.3, 2)}
    return prof


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv-dir", default=os.environ.get("CSV_DIR", "/data"))
    ap.add_argument("--out", default="profil.json")
    a = ap.parse_args()
    out = {"utworzono": datetime.now().isoformat(timespec="seconds"),
           "zrodlo": "normalna praca z plików SCADA", "K_sigma": K, "urzadzenia": {}}
    for dev in DEVICES:
        files = sorted(glob.glob(os.path.join(a.csv_dir, f"{dev}*.csv")))
        rows = [r for f in files for r in load(f)]
        if not rows:
            print(f"{dev}: brak danych - pomijam")
            continue
        p = build_device(dev, rows)
        out["urzadzenia"][dev] = p
        print(f"{dev}: {p['probek']} odczytów, odrzucone jako odstające: {p['odrzucone_jako_odstajace']}")
        for m, s in p["pomiary"].items():
            print(f"   {m:28s} śr {s['srednia']:>9} std {s['odchylenie_std']:>7}  mediana {s['mediana']:>9} "
                  f"sigma_r {s['sigma_r']:>6}  norma {s['norma_od']} … {s['norma_do']}  "
                  f"max zmiana/s {s['max_zmiana_na_s']}  szum={s['szum']}")
        if "zaleznosci" in p:
            print("   ", json.dumps(p["zaleznosci"], ensure_ascii=False))
    with open(a.out, "w") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print("Zapisano", a.out)


if __name__ == "__main__":
    main()
