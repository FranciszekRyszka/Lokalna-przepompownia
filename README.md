# Aqua-Zdrój - bezpieczna telemetria i wykrywanie anomalii dla lokalnej przepompowni wody

System dla lokalnej przepompowni wody (scenariusz 2). Pobiera telemetrię z API
generatora, przesyła ją przez zabezpieczony broker MQTT (TLS, konta, ACL),
wyświetla na żywo na dashboardzie i automatycznie rejestruje incydenty.
Z API brane są wyłącznie dane urządzenia i jego pomiary (`metrics`). O anomaliach
decyduje lokalny model AI **aqua-zdroj** (llama3.2:3b w Ollamie), osobno dla każdego
urządzenia: studni RTU-01, studni RTU-02 i zbiornika centralnego.

```
API generatora ──GET──▶ api-bridge ──MQTT/TLS 8883──▶ mosquitto ──▶ scada-consumer ──▶ CSV + incydenty
 (scenariusz_2)         (3 urządzenia,                (konta, ACL)          │                   │
                         osobne konta)                     │                ▼                   ▼
                                                      wireshark      Ollama: aqua-zdroj     dashboard
                                                  (podgląd ruchu)    (ocena AI)        http://localhost:8080
```

## Składniki

| Element | Rola | Adres |
|---|---|---|
| `mosquitto` | broker MQTT: port 8883 (TLS) oraz 1883 (bez TLS, tylko do porównań) | `127.0.0.1:8883`, `127.0.0.1:1883` |
| `wireshark` | analiza ruchu brokera w przeglądarce | http://localhost:3000 |
| `api-bridge` | pobiera dane z API i publikuje je jako 3 urządzenia (`well_rtu_01`, `well_rtu_02`, `tank_main_01`), każde z własnym kontem | - |
| `scada-consumer` | odbiera telemetrię, przekazuje ją do oceny AI, zapisuje CSV i rejestr incydentów | - |
| `dashboard` | wykresy na żywo, stan urządzeń, ocena AI i rejestr incydentów | http://localhost:8080 |
| Ollama (poza Dockerem) | model `aqua-zdroj` oceniający pomiary | port 11434 |

```
aqua-zdroj/
├── docker-compose.yml        definicja kontenerów
├── env.example               wzór pliku .env (adres API, hasło SCADA, adres Ollamy)
├── przyklad_api.json         przykładowa odpowiedź API - test bez dostępu do API
├── config/
│   ├── mosquitto.conf        konfiguracja brokera
│   └── acl.conf              uprawnienia kont do tematów
├── bridge/
│   ├── api_to_mqtt.py        most API → MQTT
│   ├── scada_consumer.py     odbiornik SCADA i rejestr incydentów
│   ├── ollama_ai.py          ocena AI: statystyka i zapytania do Ollamy, osobno dla każdego urządzenia
│   ├── dashboard.py          serwer dashboardu
│   ├── static/index.html     strona dashboardu
│   ├── profil.py             obliczanie norm pracy z danych
│   ├── profil.json           normy pracy urządzeń
│   ├── modelfile.py          generowanie Modelfile z norm
│   ├── Modelfile             definicja modelu aqua-zdroj dla Ollamy
│   ├── Dockerfile
│   └── devices.json.example  wzór pliku z hasłami urządzeń
└── documentation/            dokumentacja projektu
```

Certyfikaty, hasła i plik `.env` nie są częścią repozytorium - każda instalacja tworzy własne.

---

## Wymagania

- Linux (np. Debian, Ubuntu) albo Windows z WSL2
- Docker z Docker Compose (`docker --version`, `docker compose version`)
- OpenSSL (`openssl version`)
- [Ollama](https://ollama.com/download) na tym samym komputerze
- Adres API generatora telemetrii

Jeśli `docker` wymaga `sudo`, można dodać użytkownika do grupy `docker`:
`sudo usermod -aG docker $USER`, a następnie zalogować się ponownie.

---

## Instalacja i uruchomienie

Wszystkie komendy wykonuje się w folderze projektu `aqua-zdroj`, po jednej.

### 1. Pobranie projektu

```bash
git clone https://github.com/FranciszekRyszka/Lokalna-przepompownia.git aqua-zdroj
cd aqua-zdroj
```

Albo: pobierz ZIP z GitHuba, rozpakuj, zmień nazwę folderu na `aqua-zdroj` i przejdź do niego.

Utwórz foldery na certyfikaty, dane, logi i incydenty:

```bash
mkdir -p certs ca-private data log scada-data incydenty wireshark
```

### 2. Certyfikaty TLS

Własny urząd certyfikacji (CA) i certyfikat brokera:

```bash
openssl req -x509 -new -nodes -newkey rsa:4096 -sha256 -days 3650 \
  -keyout ca-private/ca.key -out certs/ca.crt -subj "/CN=Stacja Pomp CA"
openssl req -new -nodes -newkey rsa:2048 -keyout certs/server.key -out certs/server.csr -subj "/CN=mosquitto"
printf "subjectAltName=DNS:mosquitto,DNS:localhost\nextendedKeyUsage=serverAuth\n" > certs/server.ext
openssl x509 -req -in certs/server.csr -CA certs/ca.crt -CAkey ca-private/ca.key \
  -CAcreateserial -CAserial ca-private/ca.srl -out certs/server.crt -days 825 -sha256 -extfile certs/server.ext
rm certs/server.csr certs/server.ext
openssl verify -CAfile certs/ca.crt certs/server.crt
```

Wynik ostatniej komendy: `certs/server.crt: OK`.

### 3. Konta MQTT

Zamiast `HASLO` wpisz własne hasła i zapisz je - będą potrzebne w kroku 4.
Pierwsza komenda tworzy plik (`-c`), kolejne dopisują konta.

```bash
sudo docker run --rm -v "$PWD/config:/c" eclipse-mosquitto:2 mosquitto_passwd -c -b /c/passwd czujnik_temp 'HASLO'
sudo docker run --rm -v "$PWD/config:/c" eclipse-mosquitto:2 mosquitto_passwd -b /c/passwd scada_panel 'HASLO'
sudo docker run --rm -v "$PWD/config:/c" eclipse-mosquitto:2 mosquitto_passwd -b /c/passwd well_rtu_01 'HASLO'
sudo docker run --rm -v "$PWD/config:/c" eclipse-mosquitto:2 mosquitto_passwd -b /c/passwd well_rtu_02 'HASLO'
sudo docker run --rm -v "$PWD/config:/c" eclipse-mosquitto:2 mosquitto_passwd -b /c/passwd tank_main_01 'HASLO'
sudo cut -d: -f1 config/passwd
```

Ostatnia komenda wyświetla 5 nazw kont. Ostrzeżenie `owner is not root` można pominąć.

| Konto | Użytkownik | Uprawnienia (ACL) |
|---|---|---|
| `scada_panel` | panel SCADA | odczyt wszystkich tematów, zapis tylko do sterowania pompą |
| `well_rtu_01`, `well_rtu_02`, `tank_main_01` | urządzenia | zapis tylko do własnych tematów |
| `czujnik_temp` | czujnik temperatury | zapis tylko pomiaru temperatury |

### 4. Model AI w Ollamie

Pobierz model bazowy i utwórz model `aqua-zdroj` z pliku `bridge/Modelfile`
(Windows: PowerShell w folderze z plikiem `Modelfile`; Linux: terminal w folderze `bridge`):

```bash
ollama pull llama3.2:3b
ollama create aqua-zdroj -f Modelfile
ollama list
```

Na liście ma być `aqua-zdroj` (ok. 2 GB).

Kontenery łączą się z Ollamą przez sieć, dlatego Ollama musi przyjmować połączenia
spoza `localhost`:

| System | Ustawienie | `OLLAMA_URL` w `.env` |
|---|---|---|
| Windows + WSL2 | PowerShell: `setx OLLAMA_HOST "0.0.0.0:11434"`, potem zamknij i uruchom Ollamę ponownie; w zaporze Windows zezwól tylko na sieci prywatne | `http://<adres Windowsa z WSL>:11434` - adres: `ip route show default \| awk '{print $3}'` |
| Linux | `sudo systemctl edit ollama` → `Environment="OLLAMA_HOST=0.0.0.0:11434"`, potem `sudo systemctl restart ollama` | `http://host.docker.internal:11434` |

Sprawdzenie połączenia z kontenera - w miejsce `http://host.docker.internal:11434` wstaw swój `OLLAMA_URL`:

```bash
sudo docker run --rm --add-host host.docker.internal:host-gateway curlimages/curl \
  -s --max-time 3 http://host.docker.internal:11434/api/tags
```

Wynik ma zawierać `aqua-zdroj`.

### 5. Konfiguracja

Hasła urządzeń dla mostu (z kroku 3):

```bash
cp bridge/devices.json.example bridge/devices.json
nano bridge/devices.json
```

Plik `.env`:

```bash
cp env.example .env
nano .env
```

| Zmienna | Wartość |
|---|---|
| `API_URL` | pełny adres API, np. `http://ADRES-SERWERA/api/stream?scenario=scenariusz_2` |
| `SCADA_PASSWORD` | hasło konta `scada_panel` |
| `OLLAMA_URL` | adres Ollamy z kroku 4 |
| `OLLAMA_MODEL` | `aqua-zdroj` |
| `AI_INTERVAL_S` | co ile sekund AI ocenia każde urządzenie (domyślnie 5) |

Sprawdzenie API: `curl -s --max-time 5 "ADRES_API" | head -c 300` - ma wyświetlić JSON.

### 6. Uprawnienia

Broker działa w kontenerze jako użytkownik o UID 1883, pozostałe programy jako UID 1000.

```bash
chmod 600 bridge/devices.json .env
sudo chown -R 1883:1883 config certs data log
sudo chmod 600 config/passwd config/acl.conf certs/server.key
sudo chmod 644 config/mosquitto.conf certs/ca.crt certs/server.crt
chmod 700 ca-private && chmod 600 ca-private/*
```

### 7. Start

```bash
sudo docker compose up -d --build
sudo docker compose ps
```

Wszystkie 5 kontenerów ma status `Up`. Broker:

```bash
sudo docker logs mosquitto 2>&1 | grep -i -E "listen socket|error"
```

Wynik: `Opening ipv4 listen socket on port 1883.` i `... 8883.`, bez błędów.

### 8. Sprawdzenie działania

```bash
sudo docker logs --tail 20 api-bridge       # well_rtu_01 -> ot/aqua_zdroj/well_rtu_01/telemetry ...
sudo docker logs --tail 20 scada-consumer   # odczyty urządzeń i oceny: AI well_rtu_01: NORMA ...
ls scada-data/                              # tank_main_01.csv  well_rtu_01.csv  well_rtu_02.csv
```

### 9. Panele

- **Dashboard SCADA:** http://localhost:8080
- **Wireshark:** http://localhost:3000 (interfejs `eth0`)

---

## Rejestr incydentów

Odbiornik SCADA zapisuje zdarzenia bezpieczeństwa w folderze `incydenty/`:

| Plik | Zawartość |
|---|---|
| `incydenty.csv` | dziennik zdarzeń: START / TRWA / KONIEC, OFFLINE (utrata łączności), ODRZUCONO (podszycie się, niepoprawny JSON) |
| `podsumowanie.csv` | jeden wiersz na incydent: początek, koniec, czas trwania, rodzaj, opis AI |
| `szczegoly/<id>.json` | dane 5 s przed, w trakcie i 5 s po incydencie |
| `incydenty.jsonl` | pełna wiadomość przy każdym wpisie |

Incydent anomalii powstaje, gdy AI uzna ostatnie pomiary urządzenia za anomalię.
Gdy Ollama jest niedostępna, rejestrowane są zdarzenia OFFLINE i ODRZUCONO.
Długość okna przed i po incydencie: `INCIDENT_CONTEXT_S` w `docker-compose.yml`.

---

## Wykrywanie anomalii (model aqua-zdroj)

Każde urządzenie jest oceniane osobno, w dwóch krokach.

**1. Statystyka względem norm (`profil.json`).** Normy wyznaczono z 41 minut normalnej
pracy (13.12.2026) skryptem `profil.py`:

- średnia μ = (1/n)·Σx i odchylenie standardowe σ = √((1/n)·Σ(x−μ)²),
- mediana i MAD = mediana(|x − mediana|), odporne odchylenie σr = 1,4826·MAD,
- odczyty dalej niż 6·σr od mediany (epizody awarii) odrzucone przed obliczeniem normy,
- norma = mediana ± 4·σr, nie węższa niż zakres danych normalnej pracy,
- zbiornik: różnica poziom − ciśnienie hydrostatyczne (≈ 0,08 m) oraz zapełnienie = poziom / 6 m · 100 %.

Na bieżąco liczone są średnia i odchylenie standardowe z ostatnich 10 s oraz:

- **trwałość** - odchylenie liczy się, gdy co najmniej 3 z 5 ostatnich odczytów są poza normą;
  pojedynczy odczyt poza normą traktowany jest jako błąd pomiaru,
- **stan przejściowy** - przez 5 s po rozruchu lub wyłączeniu pompy i po powrocie łączności
  obroty, prąd, ciśnienie i drgania nie są porównywane z normą; przy zatrzymanej pompie również nie,
- **zamrożony czujnik** - pomiar, który normalnie się zmienia, a pozostaje stały (możliwa powtórka danych),
- **skok poziomu** - zmiana szybsza niż fizycznie możliwa.

**2. Decyzja modelu AI.** Co `AI_INTERVAL_S` sekund podsumowanie trafia do modelu
`aqua-zdroj`, który odpowiada w formacie JSON: anomalia, kategoria, zagrożenie STRIDE i
powód. Anomalia zgłoszona przez AI bez trwałego odchylenia w statystyce jest odrzucana.

Model `aqua-zdroj` to `llama3.2:3b` z instrukcją zawierającą normy wszystkich urządzeń,
zasady decyzji, kategorie STRIDE i przykłady (`bridge/Modelfile`).

| Kategoria | STRIDE |
|---|---|
| `ANOMALIA_MECHANICZNA_POMPY` - drgania, temperatura łożyska, prąd silnika | D |
| `ANOMALIA_HYDRAULICZNA` - ciśnienie tłoczenia, obroty | T |
| `ZAKLOCENIE_LACZNOSCI` - słaby sygnał GSM | D |
| `NIESPOJNOSC_CZUJNIKA_POZIOMU` - poziom niezgodny z ciśnieniem hydrostatycznym (spoofing) | S |
| `PRZELEWANIE_ZBIORNIKA` - aktywny pływak przelewowy | D |
| `ANOMALIA_MAGISTRALI` - ciśnienie w magistrali | T |
| `JAKOSC_WODY` - mętność | T |
| `ZAMROZONY_CZUJNIK_LUB_REPLAY` - pomiar stoi w miejscu | R |

### Przeliczenie norm z nowych danych

```bash
sudo docker compose run --rm scada-consumer python profil.py --csv-dir /data --out /data/profil.json
sudo docker compose run --rm -v "$PWD/scada-data/profil.json:/app/profil.json:ro" scada-consumer \
  python modelfile.py --profil /app/profil.json --out /data/Modelfile
cp scada-data/profil.json scada-data/Modelfile bridge/
```

Następnie `ollama create aqua-zdroj -f Modelfile` i `sudo docker compose up -d --build`.

---

## Testy bezpieczeństwa

Klient MQTT w kontenerze (hasła wpisz własne):

```bash
alias mq='sudo docker run --rm -i --network mosquitto_default -v "$PWD/certs:/certs:ro" eclipse-mosquitto:2'
```

**Test bez API** - wysłanie przykładowych danych z pliku:

```bash
sudo docker compose run --rm -e API_URL= -e API_FILE=/app/przyklad_api.json \
  -v "$PWD/przyklad_api.json:/app/przyklad_api.json:ro" api-bridge
```

**ACL** - urządzenie próbuje pisać do cudzego tematu (w logach brokera: `Denied PUBLISH`):

```bash
mq mosquitto_pub -h mosquitto -p 8883 --cafile /certs/ca.crt -u well_rtu_01 -P 'HASLO' \
  -t ot/aqua_zdroj/tank_main_01/telemetry -m '{"device_id":"tank_main_01"}'
sudo docker logs mosquitto 2>&1 | grep Denied
```

**Podszycie się** - cudzy `device_id` we własnym temacie (w rejestrze: ODRZUCONO):

```bash
mq mosquitto_pub -h mosquitto -p 8883 --cafile /certs/ca.crt -u well_rtu_01 -P 'HASLO' \
  -t ot/aqua_zdroj/well_rtu_01/telemetry -m '{"device_id":"well_rtu_02","metrics":{}}'
cat incydenty/incydenty.csv
```

**Ruch jawny i szyfrowany** - w Wiresharku filtr `mqtt` (port 1883) oraz `tcp.port == 8883`.

---

## Rozwiązywanie problemów

| Objaw | Przyczyna | Rozwiązanie |
|---|---|---|
| `Connection refused` w `scada-consumer` | broker nie działa lub nie słucha na 8883 | `sudo docker logs mosquitto`, sprawdzić `config/mosquitto.conf` i uprawnienia (krok 6) |
| `Not authorized` w `api-bridge` | hasło w `devices.json` różne od hasła w `config/passwd` | ustawić hasło ponownie (krok 3), poprawić `devices.json`, `sudo chown 1883:1883 config/passwd`, `sudo docker compose restart mosquitto api-bridge` |
| `Error: Empty password` | kilka komend wklejonych naraz | wklejać komendy po jednej |
| `Unable to open ... for writing. File exists` | `-c` przy istniejącym pliku `passwd` | `sudo rm config/passwd` i utworzyć konta od nowa |
| `Unable to open log file` / `Unable to load server key` | pliki nie należą do UID 1883 | `sudo chown -R 1883:1883 config certs data log` |
| `cannot access '.env'` | brak pliku `.env` | krok 5 |
| `not a directory: Are you trying to mount a directory onto a file` | Docker utworzył katalog w miejscu brakującego pliku | usunąć katalog i utworzyć właściwy plik |
| `Permission denied` przy zapisie CSV lub incydentów | folder utworzony przez Dockera jako root | `sudo chown -R $USER: scada-data incydenty` |
| dashboard: „Brak łączności” | od 15 s brak wiadomości od urządzenia | `sudo docker compose ps`, `sudo docker logs --tail 30 api-bridge`, `sudo docker logs --tail 30 scada-consumer` |
| dashboard: „AI niedostępne” | Ollama nie działa, nie przyjmuje połączeń z sieci lub zły `OLLAMA_URL` | krok 4, poprawić `OLLAMA_URL` w `.env`, `sudo docker compose up -d scada-consumer` |
| błąd 404 od Ollamy | model `aqua-zdroj` nie istnieje | `ollama list`, w razie potrzeby `ollama create aqua-zdroj -f Modelfile` |

---

## Zatrzymanie

```bash
sudo docker compose stop            # zatrzymanie (dane zostają)
sudo docker compose up -d           # ponowne uruchomienie
sudo docker compose stop wireshark  # wyłączenie podglądu ruchu
sudo docker compose down            # usunięcie kontenerów (pliki projektu zostają)
```

## Bezpieczeństwo

- TLS na porcie 8883, własny urząd certyfikacji, klucz CA poza brokerem
- osobne konto dla każdego urządzenia, brak dostępu anonimowego, ACL według zasady najmniejszych uprawnień
- broker i programy w kontenerach nie działają jako root, sekrety z prawami 600
- porty dostępne tylko na `127.0.0.1`; port 1883 bez TLS służy wyłącznie do demonstracji
- odrzucanie wiadomości z cudzym `device_id`, Last Will do wykrywania utraty łączności
- wykrywanie anomalii lokalnym modelem AI, osobno dla każdego urządzenia, bez etykiet z zewnątrz
- do modelu trafiają tylko liczby wyliczone z pomiarów (brak możliwości wstrzyknięcia poleceń przez dane)
- Ollama działa lokalnie; port 11434 dostępny tylko w sieci prywatnej
- rejestr incydentów z danymi przed i po zdarzeniu
