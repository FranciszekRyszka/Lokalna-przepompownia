"""
Ocena telemetrii przez nasz model AI w Ollamie (domyślnie „aqua-zdroj”,
zbudowany na llama3.2:3b – patrz modelfile.py).

Przebieg dla KAŻDEGO urządzenia osobno (RTU-01, RTU-02, zbiornik):
  1. Statystyka (klasa Stats) na bieżąco porównuje odczyty z profilem normalnej
     pracy (profil.json – mediana, odchylenie, pas normy, tempo zmian):
       * odchylenie każdego pomiaru w sigma od mediany,
       * średnia i zmienność (odchylenie std) z ostatnich 10 s,
       * trwałość: ile z 5 ostatnich odczytów jest poza normą
         (pojedynczy skok = błąd statystyczny, nie anomalia),
       * rozruch / wyłączenie / powrót łączności: przez GRACE_S sekund
         pomiary przejściowe (obroty, prąd, ciśnienie, drgania) nie są brane pod uwagę,
       * zbiornik: poziom − ciśnienie hydrostatyczne, zapełnienie vs poziom,
         pływak przelewowy, za szybkie zmiany poziomu,
       * „zamrożony” czujnik: pomiar, który normalnie szumi, stoi w miejscu
         (możliwa powtórka starych danych – replay).
  2. Co AI_INTERVAL_S sekund to podsumowanie trafia do modelu w Ollamie,
     który decyduje: anomalia / norma, kategoria, STRIDE i powód.
  3. Ochrona przed błędami modelu: anomalia zgłoszona przez AI bez żadnego
     trwałego odchylenia w statystyce jest odrzucana (oznaczona jako niepotwierdzona).

Dwa wskaźniki w skali 0–1 (jak anomaly_score w standardowych systemach wykrywania anomalii):
  * anomaly_score – liczony algorytmem (wzór w Stats.anomaly_score), próg 0,5 = trwałe odchylenie,
  * ai_score      – ocena modelu AI, jak bardzo sytuacja jest anomalią.

Do modelu trafiają wyłącznie liczby wyliczone z pomiarów – żadnych tekstów z API –
więc nie da się przemycić poleceń przez dane (prompt injection).
"""
import json
import logging
import os
import statistics as st
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from datetime import datetime, timezone

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://host.docker.internal:11434").rstrip("/")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "aqua-zdroj")
AI_INTERVAL_S = float(os.environ.get("AI_INTERVAL_S", "5"))
AI_TIMEOUT_S = float(os.environ.get("AI_TIMEOUT_S", "60"))
PROFIL_FILE = os.environ.get("PROFIL_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "profil.json"))
GRACE_S = float(os.environ.get("AI_GRACE_S", "5"))      # rozruch / wyłączenie / powrót łączności
WINDOW_S = 10.0                                         # okno średniej i zmienności
PERSIST_N, PERSIST_K = 5, 3                             # anomalia trwała: ≥3 z 5 ostatnich odczytów
GAP_S = 3.0                                             # dłuższa przerwa = utrata łączności
STUCK_N = 10                                            # tyle identycznych odczytów „szumiącego” pomiaru = zamrożenie
SCORE_FULL_SIGMA = 8.0                                  # odczyt 8 σr za granicą normy = pełna waga 1
SCORE_FULL_COUNT = 3                                    # suma wag z 3 odczytów = anomaly_score 1,0
SCORE_THRESHOLD = 0.5                                   # granica trwałego odchylenia (3 z 5 odczytów)
SCORE_IN_NORM = 0.3                                     # odczyt w normie: część bazowa = 0,3 · p², najwyżej 0,3

log = logging.getLogger()

DEVICES = {"well_rtu_01": "well", "well_rtu_02": "well", "tank_main_01": "tank"}
# pomiary, które w czasie rozruchu/wyłączenia pompy zmieniają się gwałtownie (stan przejściowy)
TRANSIENT = {"pump_rpm", "motor_current_a", "discharge_pressure_bar", "vibration_rms_mm_s",
             "network_main_pressure_bar"}
NAMES = {
    "pump_rpm": "obroty pompy [obr/min]", "motor_current_a": "prąd silnika [A]",
    "discharge_pressure_bar": "ciśnienie tłoczenia [bar]", "vibration_rms_mm_s": "drgania RMS [mm/s]",
    "bearing_temp_c": "temperatura łożyska [°C]", "gsm_signal_csq": "sygnał GSM [CSQ]",
    "reported_water_level_m": "poziom z czujnika [m]", "hydrostatic_pressure_m_h2o": "ciśnienie hydrostatyczne [m H2O]",
    "tank_capacity_pct": "zapełnienie [%]", "network_main_pressure_bar": "ciśnienie magistrali [bar]",
    "turbidity_ntu": "mętność [NTU]",
}

KATEGORIE = ["NORMA", "ANOMALIA_MECHANICZNA_POMPY", "ANOMALIA_HYDRAULICZNA", "ZAKLOCENIE_LACZNOSCI",
             "NIESPOJNOSC_CZUJNIKA_POZIOMU", "PRZELEWANIE_ZBIORNIKA", "ANOMALIA_MAGISTRALI",
             "JAKOSC_WODY", "ZAMROZONY_CZUJNIK_LUB_REPLAY"]
STRIDE = ["-", "S", "T", "R", "I", "D", "E"]
SCHEMA = {
    "type": "object",
    "properties": {
        "anomalia": {"type": "boolean"},
        "kategoria": {"type": "string", "enum": KATEGORIE},
        "stride": {"type": "string", "enum": STRIDE},
        "powod": {"type": "string"},
        "ai_score": {"type": "number", "minimum": 0, "maximum": 1},
    },
    "required": ["anomalia", "kategoria", "stride", "powod", "ai_score"],
}


def load_profile(path=PROFIL_FILE):
    try:
        with open(path) as f:
            return json.load(f).get("urzadzenia", {})
    except (OSError, ValueError) as e:
        log.error("Brak profilu normy %s (%s) – ocena AI bez norm z danych", path, e)
        return {}


PROFILE = load_profile()


def _num(v):
    if isinstance(v, bool):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _t(rec):
    try:
        return datetime.fromisoformat(rec["timestamp"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return time.time()


def f(v, d=2):
    return "–" if v is None else f"{v:.{d}f}"


# ====================================================================== anomaly_score
def _beyond(x, lo, hi, unit):
    """O ile σ (unit) odczyt leży poza normą lo–hi (0, gdy w normie)."""
    if x is None or unit <= 0:
        return 0.0
    return max(lo - x, x - hi, 0.0) / unit


def severity(d):
    """Waga jednego odczytu poza normą: w = 0,5 + 0,5 · min(1, d / 8), gdzie d – odległość od
    granicy normy w σr. Odczyt tuż za granicą = 0,5, odczyt 8 σr lub dalej za granicą = 1."""
    return 0.5 + 0.5 * min(1.0, d / SCORE_FULL_SIGMA)


# ====================================================================== statystyka
class Stats:
    """Statystyka jednego urządzenia względem jego profilu normy."""

    def __init__(self, device, profile=None):
        self.device, self.kind = device, DEVICES[device]
        self.p = (profile if profile is not None else PROFILE).get(device, {})
        self.hist = deque(maxlen=120)        # (t, pomiary, stan pompy, flagi)
        self.grace_until = 0.0
        self.grace_reason = ""

    # -- zdarzenia
    def notify_status(self, state):
        if state == "online":
            self.grace_until = time.time() + GRACE_S
            self.grace_reason = "powrót łączności"

    def add(self, rec):
        t = _t(rec)
        m = rec.get("metrics") or {}
        pump = m.get("pump_state")
        if self.hist:
            pt, _, ppump, _ = self.hist[-1]
            if t - pt > GAP_S:
                self.grace_until, self.grace_reason = t + GRACE_S, f"powrót łączności po {t - pt:.0f} s przerwy"
            elif pump != ppump:
                self.grace_until, self.grace_reason = t + GRACE_S, f"zmiana stanu pompy {ppump} → {pump}"
        vals = {k: _num(v) for k, v in m.items() if _num(v) is not None}
        vals["_overflow"] = 1.0 if m.get("overflow_float_switch_active") is True else 0.0
        self.hist.append((t, vals, pump, self._flags(t, vals, pump)))

    # -- flagi jednego odczytu
    def _flags(self, t, v, pump=None):
        fl = set()
        # rozruch/wyłączenie/powrót łączności albo pompa zatrzymana: obroty, prąd, ciśnienie
        # i drgania nie są porównywane z normą pracy (pompa stoi = wartości bliskie zera to norma)
        transient = t < self.grace_until or (pump is not None and pump != "RUNNING")
        for k, s in self.p.get("pomiary", {}).items():
            x = v.get(k)
            if x is None or (transient and k in TRANSIENT):
                continue
            if x < s["norma_od"] or x > s["norma_do"]:
                fl.add(k)
        if self.kind == "tank":
            z = self.p.get("zaleznosci", {})
            lvl, hyd, cap = (v.get("reported_water_level_m"), v.get("hydrostatic_pressure_m_h2o"),
                             v.get("tank_capacity_pct"))
            g = z.get("poziom_minus_hydro")
            if g and lvl is not None and hyd is not None and not (g["norma_od"] <= lvl - hyd <= g["norma_do"]):
                fl.add("poziom_minus_hydro")
            c = z.get("zapelnienie_vs_poziom")
            if c and lvl is not None and cap is not None and abs(cap - lvl * c["procent_na_metr"]) > c["odchylka_max"]:
                fl.add("zapelnienie_vs_poziom")
            if v.get("_overflow"):
                fl.add("plywak_przelewowy")
            if self.hist and lvl is not None:
                pt, pv, _, _ = self.hist[-1]
                lim = self.p.get("pomiary", {}).get("reported_water_level_m", {}).get("max_zmiana_na_s")
                if lim and pv.get("reported_water_level_m") is not None and 0.5 <= t - pt <= GAP_S:
                    if abs(lvl - pv["reported_water_level_m"]) / (t - pt) > lim:
                        fl.add("skok_poziomu")
        return fl

    # -- podsumowanie dla AI
    def summary(self):
        if not self.hist:
            return None
        t_now, v_now, pump, _ = self.hist[-1]
        win = [h for h in self.hist if t_now - h[0] <= WINDOW_S]
        # ostatnie 5 odczytów, ale tylko z ostatnich 10 s – odczyty sprzed przerwy w łączności
        # nie mogą potwierdzać odchylenia po jej powrocie
        last = [h for h in list(self.hist)[-PERSIST_N:] if t_now - h[0] <= 2 * PERSIST_N]
        count = lambda name: sum(1 for h in last if name in h[3])
        out = {"device": self.device, "typ": self.kind, "pompa": pump,
               "rozruch": t_now < self.grace_until, "rozruch_powod": self.grace_reason if t_now < self.grace_until else "",
               "odczytow_w_oknie": len(win), "pomiary": {}, "zaleznosci": {}, "zamrozone": [], "potwierdzone": []}
        for k, s in self.p.get("pomiary", {}).items():
            xs = [h[1][k] for h in win if k in h[1]]
            if not xs:
                continue
            x = v_now.get(k)
            sr = s["sigma_r"] or 1e-6
            n_out = count(k)
            out["pomiary"][k] = {
                "teraz": x, "srednia": st.mean(xs), "std": st.pstdev(xs) if len(xs) > 1 else 0.0,
                "norma_od": s["norma_od"], "norma_do": s["norma_do"], "mediana": s["mediana"],
                "z": (x - s["mediana"]) / sr if x is not None else None, "poza": n_out,
            }
            if n_out >= PERSIST_K:
                out["potwierdzone"].append(k)
            # zamrożony czujnik: pomiar normalnie szumi, a ostatnie STUCK_N odczytów jest identycznych
            lastn = [h[1].get(k) for h in list(self.hist)[-STUCK_N:]]
            stopped = pump is not None and pump != "RUNNING" and k in TRANSIENT
            if s.get("szum") and not stopped and len(lastn) == STUCK_N and len(set(lastn)) == 1:
                out["zamrozone"].append(k)
        if self.kind == "tank":
            z = self.p.get("zaleznosci", {})
            lvl, hyd, cap = (v_now.get("reported_water_level_m"), v_now.get("hydrostatic_pressure_m_h2o"),
                             v_now.get("tank_capacity_pct"))
            if lvl is not None and hyd is not None and "poziom_minus_hydro" in z:
                g = z["poziom_minus_hydro"]
                out["zaleznosci"]["poziom_minus_hydro"] = {"teraz": lvl - hyd, "norma_od": g["norma_od"],
                                                           "norma_do": g["norma_do"], "poza": count("poziom_minus_hydro")}
            if lvl is not None and cap is not None and "zapelnienie_vs_poziom" in z:
                c = z["zapelnienie_vs_poziom"]
                out["zaleznosci"]["zapelnienie_vs_poziom"] = {"teraz": cap - lvl * c["procent_na_metr"],
                                                              "norma_do": c["odchylka_max"],
                                                              "poza": count("zapelnienie_vs_poziom")}
            out["zaleznosci"]["plywak_przelewowy"] = {"teraz": bool(v_now.get("_overflow")),
                                                      "poza": count("plywak_przelewowy")}
            # skok poziomu to zdarzenie chwilowe – liczy się tylko w 2 ostatnich odczytach
            out["zaleznosci"]["skok_poziomu"] = {"poza": sum(1 for h in last[-2:] if "skok_poziomu" in h[3])}
            for k, d in out["zaleznosci"].items():
                if d["poza"] >= PERSIST_K or (k == "skok_poziomu" and d["poza"] >= 1):
                    out["potwierdzone"].append(k)
        if out["zamrozone"]:
            out["potwierdzone"].append("zamrozony_czujnik")
        transient = t_now < self.grace_until or (pump is not None and pump != "RUNNING")
        out["anomaly_score"], out["anomaly_score_glowny"] = self.anomaly_score(last, out["zamrozone"], transient)
        return out

    def _position(self, k, v):
        """Położenie odczytu w pasie normy: p = |x − mediana| / (odległość mediany od granicy normy
        po tej samej stronie). p = 0 – odczyt równy medianie, p = 1 – na granicy normy."""
        pom, z = self.p.get("pomiary", {}), self.p.get("zaleznosci", {})
        if k in pom:
            s = pom[k]
            x, med, lo, hi = v.get(k), s.get("mediana", s["srednia"]), s["norma_od"], s["norma_do"]
        elif k == "poziom_minus_hydro" and k in z:
            g = z[k]
            lvl, hyd = v.get("reported_water_level_m"), v.get("hydrostatic_pressure_m_h2o")
            x = None if lvl is None or hyd is None else lvl - hyd
            med, lo, hi = g.get("mediana", g.get("srednia", 0.0)), g["norma_od"], g["norma_do"]
        elif k == "zapelnienie_vs_poziom" and k in z:
            c = z[k]
            lvl, cap = v.get("reported_water_level_m"), v.get("tank_capacity_pct")
            x = None if lvl is None or cap is None else cap - lvl * c["procent_na_metr"]
            med, lo, hi = 0.0, -c["odchylka_max"], c["odchylka_max"]
        else:
            return None
        if x is None:
            return None
        half = (hi - med) if x >= med else (med - lo)
        return abs(x - med) / half if half > 0 else None

    def anomaly_score(self, last, zamrozone, transient=False):
        """anomaly_score (0–1) – ciągła miara, liczona dla każdego pomiaru i zależności z 5 ostatnich
        odczytów; wynik to wartość najgorszego z nich.

        1) Odczyty w normie (część bazowa, 0–0,3): p = położenie odczytu w pasie normy (0 = mediana,
           1 = granica normy); s = 0,3 · p², uśrednione po 5 odczytach. Normalna praca daje małe,
           zmienne wartości (zwykle 0,01–0,10), rosnące, gdy pomiary zbliżają się do granicy normy.
        2) Odczyty poza normą: w = 0,5 + 0,5 · min(1, d / 8), d – odległość od granicy normy w σr;
           wynik = min(1, Σw / 3). Jeden skrajny odczyt = 0,333, 3 odczyty tuż za granicą = 0,5
           (próg – trwałe odchylenie 3 z 5), 3 skrajne = 1,0. Zamrożony czujnik = 1,0.
        W stanie przejściowym (rozruch, powrót łączności, zatrzymana pompa) obroty, prąd, ciśnienie
        i drgania nie są liczone."""
        pom = self.p.get("pomiary", {})
        z = self.p.get("zaleznosci", {})
        scores = {}
        # 1) część bazowa – położenie w pasie normy
        keys = [k for k in pom if not (transient and k in TRANSIENT)] + \
               [k for k in ("poziom_minus_hydro", "zapelnienie_vs_poziom") if k in z]
        for k in keys:
            ps = [self._position(k, v) for _, v, _, _ in last]
            ps = [min(1.0, p) for p in ps if p is not None]
            if ps:
                scores[k] = SCORE_IN_NORM * sum(p * p for p in ps) / len(ps)
        # 2) odczyty poza normą
        sums = {}
        for _, v, _, fl in last:
            for k in fl:
                if k in pom:
                    s = pom[k]
                    w = severity(_beyond(v.get(k), s["norma_od"], s["norma_do"], s.get("sigma_r") or s["odchylenie_std"]))
                elif k == "poziom_minus_hydro" and k in z:
                    g = z[k]
                    lvl, hyd = v.get("reported_water_level_m"), v.get("hydrostatic_pressure_m_h2o")
                    w = severity(_beyond(None if lvl is None or hyd is None else lvl - hyd,
                                         g["norma_od"], g["norma_do"], g.get("sigma_r") or g.get("odchylenie_std") or 0.01))
                elif k == "zapelnienie_vs_poziom" and k in z:
                    c = z[k]
                    lvl, cap = v.get("reported_water_level_m"), v.get("tank_capacity_pct")
                    r = None if lvl is None or cap is None else cap - lvl * c["procent_na_metr"]
                    w = severity(_beyond(r, -c["odchylka_max"], c["odchylka_max"], c["odchylka_max"] / 4))
                else:                                   # pływak przelewowy, skok poziomu
                    w = 1.0
                sums[k] = sums.get(k, 0.0) + w
        for k, total in sums.items():
            scores[k] = max(scores.get(k, 0.0), min(1.0, total / SCORE_FULL_COUNT))
        if zamrozone:
            scores["zamrozony_czujnik"] = 1.0
        if not scores:
            return 0.0, ""
        k = max(scores, key=scores.get)
        return round(scores[k], 3), k


def render(s):
    """Podsumowanie statystyki jako tekst dla modelu (tylko liczby)."""
    name = {"well": "studnia głębinowa (pompa + modem RTU)", "tank": "zbiornik centralny"}[s["typ"]]
    L = [f"Urządzenie: {s['device']} – {name}"]
    if s["typ"] == "well":
        L.append(f"Stan pompy: {s['pompa']}")
    L.append("Stan: " + (f"ROZRUCH/STAN PRZEJŚCIOWY ({s['rozruch_powod']}) – skoki obrotów, prądu, ciśnienia i drgań są normalne"
                         if s["rozruch"] else "praca ustalona"))
    L.append(f"Okno: ostatnie {WINDOW_S:.0f} s ({s['odczytow_w_oknie']} odczytów). Trwałe odchylenie = co najmniej "
             f"{PERSIST_K} z {PERSIST_N} ostatnich odczytów poza normą.")
    L.append("Pomiary (teraz | średnia ± std z okna | norma | odchylenie od mediany w sigma | poza normą w 5 ost.):")
    for k, m in s["pomiary"].items():
        L.append(f"- {k}: {f(m['teraz'])} | {f(m['srednia'])} ± {f(m['std'])} | {f(m['norma_od'])}–{f(m['norma_do'])} | "
                 f"{'+' if (m['z'] or 0) >= 0 else ''}{f(m['z'], 1)}σ | {m['poza']}/5")
    if s["zaleznosci"]:
        z = s["zaleznosci"]
        L.append("Zależności fizyczne:")
        if "poziom_minus_hydro" in z:
            d = z["poziom_minus_hydro"]
            L.append(f"- poziom − ciśnienie hydrostatyczne: {f(d['teraz'])} m (norma {f(d['norma_od'])}–{f(d['norma_do'])}) | {d['poza']}/5")
        if "zapelnienie_vs_poziom" in z:
            d = z["zapelnienie_vs_poziom"]
            L.append(f"- zapełnienie vs poziom: odchyłka {f(d['teraz'])} % (norma do ±{f(d['norma_do'])}) | {d['poza']}/5")
        d = z.get("plywak_przelewowy", {})
        L.append(f"- pływak przelewowy: {'AKTYWNY' if d.get('teraz') else 'nieaktywny'} | {d.get('poza', 0)}/5")
        L.append(f"- skok poziomu szybszy niż fizycznie możliwy (2 ost. odczyty): {z.get('skok_poziomu', {}).get('poza', 0)}/2")
    L.append("Zamrożone czujniki (brak normalnego szumu): " + (", ".join(s["zamrozone"]) or "brak"))
    L.append("Trwałe odchylenia wg statystyki: " + (", ".join(s["potwierdzone"]) or "BRAK"))
    L.append(f"anomaly_score (algorytm): {s['anomaly_score']:.3f}" +
             (f" – główny: {s['anomaly_score_glowny']}" if s["anomaly_score_glowny"] else ""))
    return "\n".join(L)


# ====================================================================== instrukcja dla modelu
def system_prompt(profile=None):
    """Instrukcja modelu – wbudowywana w model aqua-zdroj (Modelfile) albo wysyłana z zapytaniem."""
    prof = profile if profile is not None else PROFILE
    L = [
        "Jesteś modułem wykrywania anomalii systemu SCADA lokalnej przepompowni wody Aqua-Zdrój "
        "(2 studnie głębinowe z pompami i modemami RTU GSM/LTE oraz zbiornik centralny).",
        "Dostajesz podsumowanie statystyczne ostatnich odczytów JEDNEGO urządzenia: wartości bieżące, "
        "średnią i odchylenie std z 10 s, normy wyliczone z normalnej pracy tej przepompowni, "
        "odchylenie w sigma oraz ile z 5 ostatnich odczytów jest poza normą.",
        "",
        "Zasady decyzji:",
        "1. Anomalia tylko wtedy, gdy odchylenie jest TRWAŁE: co najmniej 3 z 5 ostatnich odczytów poza normą, "
        "naruszona zależność fizyczna, skok poziomu albo zamrożony czujnik.",
        "2. Pojedynczy odczyt poza normą (1/5 lub 2/5) to błąd statystyczny lub zakłócenie – to jest NORMA.",
        "3. W stanie ROZRUCH/STAN PRZEJŚCIOWY (3–5 s po włączeniu/wyłączeniu pompy lub po powrocie łączności) "
        "skoki obrotów, prądu, ciśnienia i drgań są normalne.",
        "4. Jeśli wiersz 'Trwałe odchylenia wg statystyki' mówi BRAK, odpowiedz NORMA.",
        "",
        "Kategorie i STRIDE:",
        "- wysokie drgania, temperatura łożyska lub prąd silnika (zwykle razem, obroty spadają) → ANOMALIA_MECHANICZNA_POMPY, STRIDE D",
        "- nietypowe ciśnienie tłoczenia lub obroty przy normalnej mechanice → ANOMALIA_HYDRAULICZNA, STRIDE T",
        "- trwale słaby sygnał GSM (CSQ poniżej normy) → ZAKLOCENIE_LACZNOSCI, STRIDE D",
        "- poziom z czujnika niezgodny z ciśnieniem hydrostatycznym albo skok poziomu → NIESPOJNOSC_CZUJNIKA_POZIOMU, STRIDE S (możliwy spoofing czujnika)",
        "- aktywny pływak przelewowy przy zgodnych czujnikach → PRZELEWANIE_ZBIORNIKA, STRIDE D",
        "- ciśnienie magistrali poza normą → ANOMALIA_MAGISTRALI, STRIDE T",
        "- mętność powyżej normy → JAKOSC_WODY, STRIDE T",
        "- pomiar, który normalnie szumi, stoi w miejscu → ZAMROZONY_CZUJNIK_LUB_REPLAY, STRIDE R",
        "- brak anomalii → NORMA, STRIDE \"-\"",
        "",
        "anomaly_score (0–1) w podsumowaniu liczy algorytm dla najgorszego pomiaru z 5 ostatnich odczytów. "
        "Odczyty w normie: 0,3·p², gdzie p to położenie w pasie normy (0 = mediana, 1 = granica) – w normalnej "
        "pracy zwykle 0,01–0,10, rośnie, gdy pomiary zbliżają się do granicy. Odczyty poza normą: waga "
        "w = 0,5 + 0,5·min(1, d/8), d – odległość od granicy w σr, wynik min(1, Σw/3): do 0,33 = pojedynczy "
        "odczyt (błąd pomiaru), 0,5 = próg trwałego odchylenia (3 z 5), 1,0 = trwała, wyraźna anomalia.",
        "ai_score (0–1, dwa miejsca po przecinku) to TWOJA ocena, jak bardzo sytuacja jest anomalią, biorąc pod "
        "uwagę wszystkie pomiary, zależności i stan przejściowy: 0,00–0,20 norma, 0,21–0,50 pojedyncze "
        "odchylenia lub stan przejściowy (norma), 0,51–0,80 trwałe odchylenie jednego pomiaru, 0,81–1,00 kilka "
        "pomiarów trwale i wyraźnie poza normą albo naruszona zależność fizyczna. Przy anomalia=false "
        "ai_score nie przekracza 0,50. Licz ai_score za każdym razem od nowa: wyjdź od anomaly_score i "
        "skoryguj go o to, co widzisz w pomiarach (ile pomiarów odbiega, jak daleko w sigmach, czy razem, "
        "zależności fizyczne, stan przejściowy). Wartość ma się zmieniać razem z pomiarami.",
        "",
        "Jak policzono normy (osobno dla każdego urządzenia):",
        "- średnia μ = (1/n)·Σx, odchylenie standardowe σ = √((1/n)·Σ(x−μ)²),",
        "- mediana = środkowy odczyt, MAD = mediana(|x − mediana|), odporne odchylenie σr = 1,4826·MAD,",
        "- odczyty dalej niż 6·σr od mediany (epizody awarii) odrzucono przed liczeniem normy,",
        "- norma = mediana ± 4·σr (nie węższa niż zakres czystych danych); odchylenie odczytu z = (x − mediana)/σr,",
        "- wyjątki: poziom i ciśnienie hydrostatyczne = zakres pracy ± 0,5 m, zapełnienie = zakres pracy ± 8,3 %, "
        "sygnał GSM ≥ 10 CSQ.",
        "",
        "Normy tej przepompowni (μ ± σ | mediana | MAD | σr | norma | max zmiana na sekundę):",
    ]
    for dev, p in prof.items():
        L.append(f"{dev}:")
        for k, s in p.get("pomiary", {}).items():
            sr = s.get("sigma_r", s["odchylenie_std"])
            L.append(f"  - {k} ({NAMES.get(k, k)}): μ={s['srednia']:.2f} ± σ={s['odchylenie_std']:.2f} | "
                     f"mediana {s.get('mediana', s['srednia']):g} | MAD {sr / 1.4826:.2f} | σr {sr:.2f} | "
                     f"norma {s['norma_od']:.2f}–{s['norma_do']:.2f} | max zmiana {s.get('max_zmiana_na_s') or 0:.3g}/s")
        z = p.get("zaleznosci", {})
        if "poziom_minus_hydro" in z:
            g = z["poziom_minus_hydro"]
            L.append(f"  - poziom − ciśnienie hydrostatyczne: mediana {g.get('mediana', g.get('srednia', 0)):g} m | "
                     f"σr {g.get('sigma_r', g.get('odchylenie_std', 0)):g} | norma {g['norma_od']:g}–{g['norma_do']:g} m")
        if "zapelnienie_vs_poziom" in z:
            c = z["zapelnienie_vs_poziom"]
            L.append(f"  - zapełnienie = {c['procent_na_metr']:g} % × poziom (zbiornik {c['wysokosc_zbiornika_m']:g} m), "
                     f"dopuszczalna odchyłka ±{c['odchylka_max']:g} %")
            L.append("  - pływak przelewowy: w normie zawsze nieaktywny")
    L += ["",
          "Odpowiadasz WYŁĄCZNIE obiektem JSON: {\"anomalia\": true/false, \"kategoria\": ..., \"stride\": ..., "
          "\"powod\": jedno krótkie zdanie po polsku z wartościami, które zdecydowały, \"ai_score\": 0–1}."]
    return "\n".join(L)


# ====================================================================== zapytanie do Ollamy
def ask_ollama(prompt, with_system):
    msgs = ([{"role": "system", "content": system_prompt()}] if with_system else []) + \
           [{"role": "user", "content": prompt}]
    body = json.dumps({"model": OLLAMA_MODEL, "messages": msgs, "format": SCHEMA, "stream": False,
                       "options": {"temperature": 0}, "keep_alive": "30m"}).encode()
    req = urllib.request.Request(f"{OLLAMA_URL}/api/chat", data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=AI_TIMEOUT_S) as resp:
        reply = json.load(resp)
    return json.loads(reply["message"]["content"])


def _score(v):
    """ai_score w skali 0–1 (2 miejsca); gdyby model podał procent (np. 95), przeliczamy na 0,95."""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    if x > 1:
        x /= 100
    return round(max(0.0, min(1.0, x)), 2)


def decide(ans, s):
    """Łączy decyzję AI ze statystyką (ochrona przed pomyłkami małego modelu)."""
    kat = ans.get("kategoria") if ans.get("kategoria") in KATEGORIE else "NORMA"
    stride = ans.get("stride") if ans.get("stride") in STRIDE else "-"
    ai_says = bool(ans.get("anomalia")) and kat != "NORMA"
    potw = bool(s["potwierdzone"])
    v = {"ai_anomalia": ai_says and potw, "ai_kategoria": kat if ai_says and potw else "NORMA",
         "ai_stride": stride if ai_says and potw else "-", "ai_powod": str(ans.get("powod", ""))[:300],
         "ai_statystyka": ", ".join(s["potwierdzone"]) or "brak trwałych odchyleń",
         "ai_rozruch": s["rozruch"], "ai_uwaga": "",
         "anomaly_score": s["anomaly_score"], "ai_score": _score(ans.get("ai_score"))}
    if ai_says and not potw:
        v["ai_uwaga"] = f"AI zgłosiło {kat}, ale statystyka nie potwierdza trwałego odchylenia – odrzucone"
    elif potw and not ai_says:
        v["ai_uwaga"] = f"statystyka: trwałe odchylenie ({v['ai_statystyka']}), AI uznało za normę"
    return v


class DeviceAnalyzer(threading.Thread):
    """Osobny wątek oceny AI dla jednego urządzenia."""

    def __init__(self, device):
        super().__init__(daemon=True, name=f"ai-{device}")
        self.device = device
        self.stats = Stats(device)
        self.lock = threading.Lock()
        self.new_data = threading.Event()
        self.verdict = {}
        self.with_system = not OLLAMA_MODEL.startswith("aqua")   # model aqua-zdroj ma instrukcję w sobie

    def add(self, rec):
        with self.lock:
            self.stats.add(rec)
        self.new_data.set()

    def notify_status(self, state):
        with self.lock:
            self.stats.notify_status(state)

    def latest(self):
        with self.lock:
            v = dict(self.verdict)
        if v and time.time() - v.get("_t", 0) > max(4 * AI_INTERVAL_S, AI_TIMEOUT_S + AI_INTERVAL_S):
            v.update(ai_anomalia=False, ai_kategoria="BRAK_OCENY", ai_stride="-",
                     ai_powod="ocena AI nieaktualna – " + v.get("ai_powod", ""))
        v.pop("_t", None)
        return v

    def run(self):
        while True:
            self.new_data.wait()
            self.new_data.clear()
            with self.lock:
                s = self.stats.summary()
            if not s:
                continue
            t0 = time.time()
            try:
                v = decide(ask_ollama(render(s), self.with_system), s)
                v["ai_status"] = "ok"
            except urllib.error.HTTPError as e:      # Ollama działa, ale np. nie ma takiego modelu
                v = {"ai_anomalia": False, "ai_kategoria": "BRAK_OCENY", "ai_stride": "-", "ai_status": "blad",
                     "ai_powod": f"Ollama: błąd {e.code} – {e.read()[:150].decode(errors='replace')} "
                                 f"(czy model {OLLAMA_MODEL} jest utworzony? ollama list)",
                     "ai_statystyka": ", ".join(s["potwierdzone"]) or "brak trwałych odchyleń",
                     "anomaly_score": s["anomaly_score"], "ai_score": None}
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                v = {"ai_anomalia": False, "ai_kategoria": "BRAK_OCENY", "ai_stride": "-", "ai_status": "blad",
                     "ai_powod": f"Ollama niedostępna ({OLLAMA_URL}): {getattr(e, 'reason', e)}",
                     "ai_statystyka": ", ".join(s["potwierdzone"]) or "brak trwałych odchyleń",
                     "anomaly_score": s["anomaly_score"], "ai_score": None}
            except (ValueError, KeyError) as e:
                v = {"ai_anomalia": False, "ai_kategoria": "BRAK_OCENY", "ai_stride": "-", "ai_status": "blad",
                     "ai_powod": f"niepoprawna odpowiedź modelu: {e}",
                     "ai_statystyka": ", ".join(s["potwierdzone"]) or "brak trwałych odchyleń",
                     "anomaly_score": s["anomaly_score"], "ai_score": None}
            v.update(ai_czas_odpowiedzi_s=round(time.time() - t0, 1),
                     ai_ocena_o=datetime.now(timezone.utc).isoformat(), _t=time.time())
            with self.lock:
                self.verdict = v
            (log.warning if v["ai_anomalia"] or v.get("ai_uwaga") or v["ai_status"] != "ok" else log.info)(
                "AI %s: %s %s score=%s ai_score=%s (%.1f s) %s %s", self.device, v["ai_kategoria"], v["ai_stride"],
                v.get("anomaly_score"), v.get("ai_score"),
                v["ai_czas_odpowiedzi_s"], v["ai_powod"], v.get("ai_uwaga", ""))
            time.sleep(max(0.0, AI_INTERVAL_S - (time.time() - t0)))


_analyzers = {}


def start():
    for d in DEVICES:
        _analyzers[d] = DeviceAnalyzer(d)
        _analyzers[d].start()


def add(rec):
    a = _analyzers.get(str(rec.get("device_id", "")))
    if a:
        a.add(rec)


def notify_status(device, state):
    a = _analyzers.get(device)
    if a:
        a.notify_status(state)


def latest(device):
    a = _analyzers.get(device)
    return a.latest() if a else {}


def live_score(device):
    """anomaly_score policzony dla najnowszego odczytu (zmienia się co odczyt, niezależnie od tego,
    jak często odpowiada model)."""
    a = _analyzers.get(device)
    if not a:
        return None
    with a.lock:
        s = a.stats.summary()
    return s["anomaly_score"] if s else None


def info():
    prof = ", ".join(f"{d}: {p.get('probek_czystych', '?')} próbek" for d, p in PROFILE.items()) or "BRAK PROFILU"
    return (f"Ollama {OLLAMA_URL}, model {OLLAMA_MODEL}, ocena co {AI_INTERVAL_S:g} s osobno dla "
            f"{', '.join(DEVICES)}; profil normy: {prof}")
