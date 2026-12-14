"""
Tworzy Modelfile naszego modelu AI „aqua-zdroj” dla Ollamy.

Model = llama3.2:3b + wbudowana instrukcja (normy tej przepompowni z profil.json,
zasady decyzji, kategorie STRIDE) + przykłady uczące (few-shot): gotowe pary
„podsumowanie statystyczne → poprawna odpowiedź” dla typowych sytuacji:
norma, pojedynczy błąd pomiaru, rozruch pompy, zużycie łożysk, spoofing czujnika
poziomu, przelewanie, zamrożony czujnik (replay), zakłócenie GSM.

Przykłady są generowane z profilu normy (mediana ± szum), więc pasują do
naszych urządzeń. Po zmianie profilu wystarczy wygenerować Modelfile od nowa.

Użycie:
  python modelfile.py --profil profil.json --out Modelfile
  (Windows, PowerShell)  ollama create aqua-zdroj -f Modelfile
"""
import argparse
import json
import random
from datetime import datetime, timedelta, timezone

import ollama_ai as A

BASE_MODEL = "llama3.2:3b"


def gen(profile, device, n, mod=None, start=None, pump=None, seed=1):
    """Ciąg n odczytów co 1 s wokół normy urządzenia; mod(i, metrics) wprowadza scenariusz."""
    rnd = random.Random(seed)
    p = profile[device]["pomiary"]
    t0 = start or datetime(2026, 12, 13, 9, 0, tzinfo=timezone.utc)
    level = p.get("reported_water_level_m", {}).get("mediana", 4.2)
    out = []
    for i in range(n):
        m = {}
        for k, s in p.items():
            if s["szum"]:
                half = (s["max"] - s["min"]) / 2
                m[k] = round(s["mediana"] + rnd.uniform(-half, half) * 0.9, 2)
            else:
                m[k] = round(s["mediana"] + rnd.gauss(0, s["odchylenie_std"] * 0.5), 2)
        if A.DEVICES[device] == "tank":
            level += rnd.uniform(-0.02, 0.02)
            m["reported_water_level_m"] = round(level, 2)
            m["hydrostatic_pressure_m_h2o"] = round(level - 0.085, 2)
            m["tank_capacity_pct"] = round(level / 6 * 100, 1)
            m["overflow_float_switch_active"] = False
        else:
            m["pump_state"] = pump(i) if pump else "RUNNING"
            m["gsm_signal_csq"] = int(m["gsm_signal_csq"])
            m["pump_rpm"] = int(m["pump_rpm"])
        if mod:
            mod(i, m)
        out.append({"timestamp": (t0 + timedelta(seconds=i)).isoformat(), "device_id": device, "metrics": m})
    return out


def summary_of(profile, recs):
    s = A.Stats(recs[0]["device_id"], profile)
    for r in recs:
        s.add(r)
    return s.summary()


def examples(profile):
    W, T = "well_rtu_01", "tank_main_01"
    ex = []

    def add(recs, ans):
        summ = summary_of(profile, recs)
        if ans.get("ai_score") is None:          # norma: ocena modelu wychodzi od anomaly_score algorytmu
            ans = {**ans, "ai_score": round(min(0.2, summ["anomaly_score"] + 0.01), 2)}
        ex.append((A.render(summ), json.dumps(ans, ensure_ascii=False)))

    # 1. norma – studnia
    add(gen(profile, W, 12, seed=1),
        {"anomalia": False, "kategoria": "NORMA", "ai_score": None, "stride": "-", "powod": "Wszystkie pomiary pompy w normie, brak trwałych odchyleń."})

    # 2. pojedynczy błąd pomiaru (1/5) – to NIE jest anomalia
    def spike(i, m):
        if i == 11:
            m["vibration_rms_mm_s"] = 6.4
    add(gen(profile, W, 12, spike, seed=2),
        {"anomalia": False, "kategoria": "NORMA", "ai_score": 0.3, "stride": "-",
         "powod": "Jednorazowy skok drgań do 6,4 mm/s (1 z 5 odczytów) – błąd pomiaru, nie anomalia."})

    # 3. rozruch pompy – stan przejściowy
    def startup(i, m):
        if i < 6:
            m.update(pump_rpm=0, motor_current_a=0.0, discharge_pressure_bar=0.0, vibration_rms_mm_s=0.0)
        elif i < 9:
            m.update(pump_rpm=[1400, 2600, 2900][i - 6], motor_current_a=[61.0, 38.0, 26.0][i - 6],
                     discharge_pressure_bar=[1.9, 3.8, 4.5][i - 6], vibration_rms_mm_s=[4.1, 3.0, 2.4][i - 6])
    add(gen(profile, W, 9, startup, pump=lambda i: "STOPPED" if i < 6 else "RUNNING", seed=3),
        {"anomalia": False, "kategoria": "NORMA", "ai_score": 0.25, "stride": "-",
         "powod": "Rozruch pompy: prąd rozruchowy i narastające obroty to stan przejściowy, temperatura łożyska w normie."})

    # 4. zużycie łożysk
    def bearing(i, m):
        if i >= 6:
            m.update(vibration_rms_mm_s=round(11.5 + (i % 3) * 0.7, 2), bearing_temp_c=round(89.5 + (i % 2), 1),
                     motor_current_a=round(34.5 + (i % 3) * 0.4, 1), pump_rpm=2900 + (i % 4) * 10)
    add(gen(profile, W, 12, bearing, seed=4),
        {"anomalia": True, "kategoria": "ANOMALIA_MECHANICZNA_POMPY", "ai_score": 0.95, "stride": "D",
         "powod": "Trwale wysokie drgania ok. 12 mm/s, temperatura łożyska ok. 90°C i prąd ok. 35 A przy spadku obrotów – uszkodzenie łożysk."})

    # 5. zakłócenie GSM
    def gsm(i, m):
        if i >= 5:
            m["gsm_signal_csq"] = 4 + i % 3
    add(gen(profile, "well_rtu_02", 12, gsm, seed=5),
        {"anomalia": True, "kategoria": "ZAKLOCENIE_LACZNOSCI", "ai_score": 0.8, "stride": "D",
         "powod": "Sygnał GSM trwale ok. 5 CSQ przy normie od 10 – możliwe zagłuszanie łącza."})

    # 6. norma – zbiornik
    add(gen(profile, T, 12, seed=6),
        {"anomalia": False, "kategoria": "NORMA", "ai_score": None, "stride": "-",
         "powod": "Poziom zgodny z ciśnieniem hydrostatycznym, magistrala i mętność w normie."})

    # 7. spoofing czujnika poziomu
    def spoof(i, m):
        if i >= 6:
            m.update(reported_water_level_m=1.15, tank_capacity_pct=19.2, hydrostatic_pressure_m_h2o=5.87,
                     overflow_float_switch_active=True, network_main_pressure_bar=5.4)
    add(gen(profile, T, 12, spoof, seed=7),
        {"anomalia": True, "kategoria": "NIESPOJNOSC_CZUJNIKA_POZIOMU", "ai_score": 0.98, "stride": "S",
         "powod": "Czujnik podaje 1,15 m, a ciśnienie hydrostatyczne 5,87 m i pływak przelewowy aktywny – fałszywy niski poziom (spoofing)."})

    # 8. zamrożony czujnik / replay
    def frozen(i, m):
        if i >= 2:
            m.update(network_main_pressure_bar=4.1, turbidity_ntu=0.45)
    add(gen(profile, T, 14, frozen, seed=8),
        {"anomalia": True, "kategoria": "ZAMROZONY_CZUJNIK_LUB_REPLAY", "ai_score": 0.85, "stride": "R",
         "powod": "Ciśnienie magistrali i mętność od 10 odczytów identyczne, choć normalnie szumią – zamrożony czujnik lub powtórka danych."})
    return ex


def build(profile, base=BASE_MODEL):
    L = [f"# Model AI przepompowni Aqua-Zdrój – wygenerowano {datetime.now():%Y-%m-%d %H:%M} (modelfile.py)",
         f"FROM {base}", "PARAMETER temperature 0", "PARAMETER num_ctx 8192", "",
         'SYSTEM """' + A.system_prompt(profile).replace('"""', "'''") + '"""', ""]
    for user, assistant in examples(profile):
        L.append('MESSAGE user """' + user + '"""')
        L.append('MESSAGE assistant """' + assistant + '"""')
    return "\n".join(L) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--profil", default="profil.json")
    ap.add_argument("--out", default="Modelfile")
    ap.add_argument("--base", default=BASE_MODEL)
    a = ap.parse_args()
    with open(a.profil) as f:
        profile = json.load(f)["urzadzenia"]
    text = build(profile, a.base)
    with open(a.out, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    print(f"Zapisano {a.out}: model na bazie {a.base}, {len(examples(profile))} przykładów uczących, "
          f"{len(text)} znaków. Dalej (PowerShell): ollama create aqua-zdroj -f {a.out}")


if __name__ == "__main__":
    main()
