# Aqua-Zdrój – bezpieczny broker MQTT, telemetria z API i dashboard SCADA

System dla lokalnej przepompowni wody (scenariusz 2). Pobiera telemetrię z API
generatora prowadzącego, przesyła ją przez zabezpieczony broker MQTT (TLS, konta,
ACL), wyświetla na żywo na dashboardzie i automatycznie rejestruje incydenty.
Z API brane są tylko dane urządzenia i jego pomiary (`metrics`) – żadnych gotowych
ocen. O anomaliach decyduje nasz model AI **aqua-zdroj** (llama3.2:3b w Ollamie),
osobno dla każdego urządzenia (RTU-01, RTU-02, zbiornik).

```
API generatora ──GET──▶ api-bridge ──MQTT/TLS 8883──▶ mosquitto ──▶ scada-consumer ──▶ CSV + incydenty
 (scenariusz_2)         (3 urządzenia,                (konta, ACL)    (AI: Ollama 3B)         │
                         osobne konta,                     │                                ▼
                         bez etykiet)                      │
                                                      wireshark                         dashboard
                                                  (podgląd ruchu)                 http://localhost:8080
```

## Co jest w środku

| Kontener | Rola | Adres |
|---|---|---|
| `mosquitto` | broker MQTT: port 1883 (bez TLS, tylko do porównań), 8883 (TLS) | `127.0.0.1:1883`, `127.0.0.1:8883` |
| `wireshark` | analiza ruchu brokera w przeglądarce | http://localhost:3000 |
| `api-bridge` | pobiera JSON z API i publikuje go jako 3 urządzenia (`well_rtu_01`, `well_rtu_02`, `tank_main_01`) | – |
| `scada-consumer` | odbiera telemetrię, co kilka sekund oddaje każde urządzenie do oceny AI (Ollama), zapisuje CSV i rejestruje incydenty | – |
| Ollama (na Windowsie, poza Dockerem) | nasz model `aqua-zdroj` (na bazie `llama3.2:3b`) | port 11434 |
| `dashboard` | strona z wykresami na żywo i rejestrem incydentów | http://localhost:8080 |

```
mosquitto/                    (po rozpakowaniu i skopiowaniu do ~/mosquitto)
├── docker-compose.yml        wszystkie kontenery
├── env.example              adres API i hasło SCADA (wzór)
├── przyklad_api.json         przykładowa odpowiedź API – do testu bez internetu
├── config/
│   ├── mosquitto.conf        konfiguracja brokera
│   └── acl.conf              uprawnienia kont do tematów
├── bridge/
│   ├── api_to_mqtt.py        most API → MQTT
│   ├── scada_consumer.py     odbiornik SCADA + rejestr incydentów
│   ├── dashboard.py          serwer dashboardu
│   ├── static/index.html     strona dashboardu
│   ├── ollama_ai.py          ocena AI: statystyka + zapytania do Ollamy, osobno dla każdego urządzenia
│   ├── profil.py             liczy normy (warunki brzegowe) z danych normalnej pracy
│   ├── profil.json           normy wyliczone z naszych danych (41 min pracy, 13.12.2026)
│   ├── modelfile.py          buduje Modelfile naszego modelu aqua-zdroj
│   ├── Modelfile             gotowy przepis modelu dla Ollamy
│   ├── Dockerfile
│   └── devices.json.example  hasła urządzeń (wzór)
└── (tworzone w kroku 1 komendą mkdir)
    certs/  ca-private/  data/  log/  scada-data/  incydenty/  wireshark/
```

Certyfikatów i haseł nie ma w paczce – to sekrety, każdy generuje własne.

---

## Wymagania

- Linux (Debian/Ubuntu) albo WSL2 na Windowsie
- Docker z Docker Compose (`docker --version`, `docker compose version`)
- OpenSSL (na Debianie zwykle jest: `openssl version`)
- Adres API generatora od prowadzącego

Jeśli `docker` wymaga `sudo`, możesz się dopisać do grupy: `sudo usermod -aG docker $USER`, potem zamknij i otwórz terminal.

---

## Uruchomienie krok po kroku

Wszystkie komendy wykonuj z folderu projektu. Komendy wklejaj **po jednej**.

### 1. Rozpakuj projekt

```bash
cd ~
unzip Aqua-Zdroj_oprogramowanie.zip
cp -r Aqua-Zdroj ~/mosquitto
cd ~/mosquitto
```

Utwórz foldery na certyfikaty, dane, logi i incydenty (w repozytorium ich nie ma, bo są puste):

```bash
mkdir -p certs ca-private data log scada-data incydenty wireshark
```

Jeśli wcześniej działała stara wersja, najpierw usuń jej kontenery:

```bash
sudo docker rm -f mosquitto wireshark api-bridge scada-consumer dashboard 2>/dev/null
```

### 2. Certyfikaty TLS

```bash
cd ~/mosquitto/certs
openssl req -x509 -new -nodes -newkey rsa:4096 -sha256 -days 3650 \
  -keyout ../ca-private/ca.key -out ca.crt -subj "/CN=Stacja Pomp CA"
openssl req -new -nodes -newkey rsa:2048 -keyout server.key -out server.csr -subj "/CN=mosquitto"
printf "subjectAltName=DNS:mosquitto,DNS:localhost\nextendedKeyUsage=serverAuth\n" > server.ext
openssl x509 -req -in server.csr -CA ca.crt -CAkey ../ca-private/ca.key \
  -CAcreateserial -CAserial ../ca-private/ca.srl -out server.crt -days 825 -sha256 -extfile server.ext
rm server.csr server.ext
openssl verify -CAfile ca.crt server.crt
cd ~/mosquitto
```

Ma się pojawić: `server.crt: OK`.

### 3. Konta MQTT

Zamiast `HASLO` wpisz własne hasła i **zapisz je** – przydadzą się w kroku 4.
Pierwsza komenda ma `-c` (tworzy plik), kolejne już nie.

```bash
sudo docker run --rm -v "$PWD/config:/c" eclipse-mosquitto:2 mosquitto_passwd -c -b /c/passwd czujnik_temp 'HASLO'
sudo docker run --rm -v "$PWD/config:/c" eclipse-mosquitto:2 mosquitto_passwd -b /c/passwd scada_panel 'HASLO'
sudo docker run --rm -v "$PWD/config:/c" eclipse-mosquitto:2 mosquitto_passwd -b /c/passwd well_rtu_01 'HASLO'
sudo docker run --rm -v "$PWD/config:/c" eclipse-mosquitto:2 mosquitto_passwd -b /c/passwd well_rtu_02 'HASLO'
sudo docker run --rm -v "$PWD/config:/c" eclipse-mosquitto:2 mosquitto_passwd -b /c/passwd tank_main_01 'HASLO'
sudo cat config/passwd
```

Ma być 5 linii. Ostrzeżenie `owner is not root` jest normalne – ignoruj je.

| Konto | Kto | Uprawnienia (ACL) |
|---|---|---|
| `scada_panel` | panel SCADA | czyta wszystko, pisze tylko do sterowania pompą |
| `well_rtu_01`, `well_rtu_02`, `tank_main_01` | urządzenia z API | piszą tylko do swoich tematów |
| `czujnik_temp` | czujnik z Etapu 3 | pisze tylko pomiar temperatury |

### 4. Hasła dla mostu i adres API

```bash
cp bridge/devices.json.example bridge/devices.json
nano bridge/devices.json
```

Wpisz hasła kont `well_rtu_01`, `well_rtu_02`, `tank_main_01` z kroku 3 (cudzysłowy zostaw).
Zapis: `Ctrl+O`, `Enter`, wyjście: `Ctrl+X`.

```bash
cp env.example .env
nano .env
```

- `API_URL` – pełny adres API, np. `http://ADRES-SERWERA/api/stream?scenario=scenariusz_2`
- `SCADA_PASSWORD` – hasło konta `scada_panel`

Sprawdź, czy API odpowiada: `curl -s "TWÓJ_API_URL" | head -c 300` – ma pokazać JSON.

### 5. Uprawnienia i foldery

Broker działa w kontenerze jako użytkownik 1883, a pozostałe programy jako 1000 – dlatego foldery i właścicieli ustawiamy sami.

```bash
chmod 600 bridge/devices.json .env
sudo chown -R 1883:1883 config certs data log
sudo chmod 600 config/passwd config/acl.conf certs/server.key
sudo chmod 644 config/mosquitto.conf certs/ca.crt certs/server.crt
chmod 700 ca-private && chmod 600 ca-private/*
```

### 6. Start

```bash
sudo docker compose up -d --build
sudo docker compose ps
```

Ma być **5 kontenerów** ze statusem `Up`. Sprawdź broker:

```bash
sudo docker logs mosquitto 2>&1 | grep -i -E "listen socket|error"
```

Mają być linie `Opening ipv4 listen socket on port 1883.` i `... 8883.` – bez błędów.

### 7. Sprawdź, czy dane płyną

```bash
sudo docker logs -f api-bridge        # wysyłanie: well_rtu_01 -> ot/aqua_zdroj/well_rtu_01/telemetry ...
sudo docker logs -f scada-consumer    # odbiór: well_rtu_01 | pump_state=RUNNING, ... (Ctrl+C kończy podgląd)
ls scada-data/                        # tank_main_01.csv  well_rtu_01.csv  well_rtu_02.csv
```

### 8. Otwórz w przeglądarce

- **Dashboard SCADA:** http://localhost:8080
- **Wireshark:** http://localhost:3000 (interfejs `eth0`)

---

## Rejestr incydentów

Odbiornik SCADA sam zapisuje każde zdarzenie bezpieczeństwa w folderze `incydenty/`:

| Plik | Zawartość |
|---|---|
| `incydenty.csv` | dziennik zdarzeń: START / TRWA / KONIEC, OFFLINE (utrata łączności), ODRZUCONO (podszycie się, zły JSON) |
| `podsumowanie.csv` | jeden wiersz na incydent: początek, koniec, czas trwania, rodzaj |
| `szczegoly/<id>.json` | dane 5 s przed, w trakcie i 5 s po incydencie |
| `incydenty.jsonl` | pełna wiadomość przy każdym wpisie |

Incydent anomalii powstaje, gdy AI uzna ostatnie pomiary danego urządzenia za
anomalię. Gdy Ollama nie działa, rejestrowane są tylko OFFLINE i ODRZUCONO.
Długość okna przed/po ustawisz w `docker-compose.yml` (`INCIDENT_CONTEXT_S=5`).

> Po aktualizacji z wersji z etykietami API zmieniły się kolumny plików.
> Przenieś stare pliki, zanim uruchomisz nową wersję:
> `mkdir -p stare && sudo mv scada-data/*.csv incydenty/*.csv incydenty/*.jsonl stare/ 2>/dev/null`

---

## AI – jak wykrywamy anomalie (model aqua-zdroj w Ollamie)

Z API do systemu trafiają tylko dane urządzenia i pomiary – żadnych gotowych ocen.
Każde urządzenie (RTU-01, RTU-02, zbiornik) jest oceniane osobno, w dwóch krokach:

**1. Statystyka względem normy (`profil.json`).** Normy policzyliśmy z 41 minut
normalnej pracy (`profil.py`): mediana, średnia, odchylenie standardowe, odporne
odchylenie (1,4826·MAD), pas normy (mediana ± 4σ), maksymalne tempo zmian, a dla
zbiornika zależności fizyczne (poziom − ciśnienie hydrostatyczne ≈ 0,08 m,
zapełnienie = poziom/6 m·100 %). Odczyty odstające (np. epizod zużycia łożysk w
danych) zostały automatycznie odrzucone przy liczeniu normy.

Na bieżąco liczona jest średnia i zmienność z 10 s oraz:
- **trwałość** – odchylenie liczy się, gdy co najmniej 3 z 5 ostatnich odczytów są
  poza normą; pojedynczy skok to błąd statystyczny,
- **rozruch / wyłączenie / powrót łączności** – przez 5 s obroty, prąd, ciśnienie i
  drgania nie są porównywane z normą; przy zatrzymanej pompie też nie,
- **zamrożony czujnik** – pomiar, który normalnie szumi, a stoi w miejscu
  (możliwa powtórka danych – replay),
- **skok poziomu** szybszy niż fizycznie możliwy.

**2. Decyzja modelu AI.** Co 5 s podsumowanie trafia do modelu `aqua-zdroj`, który
odpowiada JSON-em: anomalia, kategoria, STRIDE i powód po polsku. Anomalia AI
bez trwałego odchylenia w statystyce jest odrzucana (ochrona przed pomyłką modelu).

**Model `aqua-zdroj`** to `llama3.2:3b` z wbudowaną instrukcją (normy z `profil.json`,
zasady, kategorie STRIDE) i 8 przykładami uczącymi (norma, błąd pomiaru, rozruch,
zużycie łożysk, zakłócenie GSM, spoofing poziomu, zamrożony czujnik). Tworzy się go
na Windowsie z pliku `bridge/Modelfile`:

```powershell
ollama create aqua-zdroj -f Modelfile
```

**Nowe normy z nowych danych** (np. po dłuższej pracy):

```bash
sudo docker compose run --rm scada-consumer python profil.py --csv-dir /data --out /data/profil.json
sudo docker compose run --rm -v "$PWD/scada-data/profil.json:/app/profil.json:ro" scada-consumer \
  python modelfile.py --profil /app/profil.json --out /data/Modelfile
cp scada-data/profil.json bridge/ && cp scada-data/Modelfile bridge/
```
Potem `ollama create aqua-zdroj -f Modelfile` na Windowsie i `sudo docker compose up -d --build`.

**Bezpieczeństwo.** Do modelu trafiają tylko liczby wyliczone z pomiarów, nigdy teksty
z API (brak prompt injection). Ollama działa lokalnie; port 11434 w zaporze Windows
tylko dla sieci prywatnej.

---

## Testy bezpieczeństwa

Pomocnicza komenda klienta MQTT (hasło wpisz swoje):

```bash
alias mq='sudo docker run --rm -i --network mosquitto_default -v ~/mosquitto/certs:/certs:ro eclipse-mosquitto:2'
```

**Test bez API** – wyślij przykładowe dane z pliku:

```bash
sudo docker compose run --rm -e API_URL= -e API_FILE=/app/przyklad_api.json \
  -v "$PWD/przyklad_api.json:/app/przyklad_api.json:ro" api-bridge
```

**ACL** – urządzenie próbuje pisać do cudzego tematu (w logach brokera: `Denied PUBLISH`):

```bash
mq mosquitto_pub -h mosquitto -p 8883 --cafile /certs/ca.crt -u well_rtu_01 -P 'HASLO' \
  -t ot/aqua_zdroj/tank_main_01/telemetry -m '{"device_id":"tank_main_01"}'
sudo docker logs mosquitto 2>&1 | grep Denied
```

**Podszycie się** – cudzy `device_id` we własnym temacie (w rejestrze: ODRZUCONO):

```bash
mq mosquitto_pub -h mosquitto -p 8883 --cafile /certs/ca.crt -u well_rtu_01 -P 'HASLO' \
  -t ot/aqua_zdroj/well_rtu_01/telemetry -m '{"device_id":"well_rtu_02","metrics":{}}'
cat incydenty/incydenty.csv
```

**Ruch jawny vs. szyfrowany** – w Wiresharku filtr `mqtt` (port 1883) i `tcp.port == 8883`.

---

## Najczęstsze problemy

| Objaw | Przyczyna | Rozwiązanie |
|---|---|---|
| `Connection refused` w `scada-consumer` | broker nie działa albo nie słucha na 8883 | `sudo docker logs mosquitto`, sprawdź `config/mosquitto.conf` i uprawnienia (krok 5) |
| `Not authorized` w `api-bridge` | hasło w `devices.json` ≠ hasło w `config/passwd` | ustaw hasło ponownie (krok 3), popraw `devices.json`, potem `sudo chown 1883:1883 config/passwd` i `sudo docker compose restart mosquitto api-bridge` |
| `Error: Empty password` | wklejono kilka komend naraz | wklejaj po jednej, używaj wersji z `-b` |
| `Unable to open ... for writing. File exists` | `-c` przy istniejącym pliku `passwd` | `sudo rm config/passwd` i utwórz konta od nowa |
| `Unable to open log file` / `Unable to load server key` | pliki nie należą do UID 1883 | `sudo chown -R 1883:1883 config certs data log` |
| `cannot access '.env'` | nie utworzono `.env` | krok 4 |
| `Found multiple config files` | stary `docker-compose.yaml` obok nowego `.yml` | `mv docker-compose.yaml docker-compose.yaml.old` |
| `not a directory: Are you trying to mount a directory onto a file` | Docker utworzył katalog zamiast brakującego pliku | usuń ten katalog i utwórz właściwy plik |
| `Permission denied` przy zapisie CSV/incydentów | folder utworzony przez Dockera jako root | `sudo chown -R $USER: scada-data incydenty` |
| dashboard: „Brak łączności” | SCADA od 15 s nic nie odebrała od tego urządzenia (stan liczony osobno dla każdego urządzenia, zegarem SCADA – nie czasem z JSON-a) | `sudo docker compose ps`, potem `sudo docker logs --tail 30 api-bridge` i `sudo docker logs --tail 30 scada-consumer` – każde urządzenie ma w logach swoje wpisy |
| `KeyError` / dziwne kolumny w CSV po aktualizacji | stare pliki CSV z poprzednimi kolumnami | przenieś stare pliki (sekcja „Rejestr incydentów”) |
| „AI niedostępne” na dashboardzie / `Ollama niedostępna` w logach | Ollama nie działa albo nie słucha na 0.0.0.0 | uruchom Ollamę, `setx OLLAMA_HOST "0.0.0.0:11434"`, restart Ollamy, popraw `OLLAMA_URL` w `.env`, `sudo docker compose up -d scada-consumer` |

---

## Zatrzymanie i sprzątanie

```bash
sudo docker compose stop            # zatrzymaj (dane zostają)
sudo docker compose up -d           # uruchom ponownie
sudo docker compose stop wireshark  # wyłącz podgląd ruchu, gdy niepotrzebny
sudo docker compose down            # usuń kontenery (pliki projektu zostają)
```

## Bezpieczeństwo – w skrócie

- TLS na porcie 8883, własny urząd certyfikacji, klucz CA poza brokerem
- osobne konto dla każdego urządzenia, brak dostępu anonimowego, ACL (najmniejsze uprawnienia)
- broker i programy w kontenerach nie działają jako root, sekrety z prawami 600
- wszystkie porty tylko na `127.0.0.1`; port 1883 bez TLS służy wyłącznie do demonstracji
- odrzucanie wiadomości z cudzym `device_id`, Last Will do wykrywania utraty łączności
- wykrywanie anomalii lokalnym AI (Ollama), osobno dla każdego urządzenia, niezależnie od etykiet z zewnątrz
- rejestr incydentów z danymi przed i po zdarzeniu
