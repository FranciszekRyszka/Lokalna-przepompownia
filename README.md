# Aqua-Zdrój – bezpieczny broker MQTT, telemetria z API i dashboard SCADA

System dla lokalnej przepompowni wody (scenariusz 2). Pobiera telemetrię z API
generatora, przesyła ją przez zabezpieczony broker MQTT (TLS, konta,
ACL), wyświetla na żywo na dashboardzie i automatycznie rejestruje incydenty.

```
API generatora ──GET──▶ api-bridge ──MQTT/TLS 8883──▶ mosquitto ──▶ scada-consumer ──▶ CSV + incydenty
 (scenariusz_2)         (3 urządzenia,                (konta, ACL)                          │
                         osobne konta)                     │                                ▼
                                                      wireshark                         dashboard
                                                  (podgląd ruchu)                 http://localhost:8080
```

## Co jest w środku

| Kontener | Rola | Adres |
|---|---|---|
| `mosquitto` | broker MQTT: port 1883 (bez TLS, tylko do porównań), 8883 (TLS) | `127.0.0.1:1883`, `127.0.0.1:8883` |
| `wireshark` | analiza ruchu brokera w przeglądarce | http://localhost:3000 |
| `api-bridge` | pobiera JSON z API i publikuje go jako 3 urządzenia (`well_rtu_01`, `well_rtu_02`, `tank_main_01`) | – |
| `scada-consumer` | odbiera telemetrię, zapisuje CSV, wykrywa i rejestruje incydenty | – |
| `dashboard` | strona z wykresami na żywo i rejestrem incydentów | http://localhost:8080 |

```
mosquitto/                    (po rozpakowaniu i skopiowaniu do ~/mosquitto)
├── docker-compose.yml        wszystkie kontenery
├── .env.example              adres API i hasło SCADA (wzór)
├── przyklad_api.json         przykładowa odpowiedź API – do testu bez internetu
├── config/
│   ├── mosquitto.conf        konfiguracja brokera
│   └── acl.conf              uprawnienia kont do tematów
├── bridge/
│   ├── api_to_mqtt.py        most API → MQTT
│   ├── scada_consumer.py     odbiornik SCADA + rejestr incydentów
│   ├── dashboard.py          serwer dashboardu
│   ├── static/index.html     strona dashboardu
│   ├── Dockerfile
│   └── devices.json.example  hasła urządzeń (wzór)
├── certs/                    certyfikaty brokera (tworzysz w kroku 2)
├── ca-private/               klucz urzędu certyfikacji – poza brokerem
├── scada-data/               pomiary CSV (powstają same)
└── incydenty/                rejestr incydentów (powstaje sam)
```

Certyfikatów i haseł nie ma w paczce – to sekrety, każdy generuje własne.

---

## Wymagania

- Linux (Debian/Ubuntu) albo WSL2 na Windowsie
- Docker z Docker Compose (`docker --version`, `docker compose version`)
- OpenSSL (na Debianie zwykle jest: `openssl version`)
- Adres API generatora od prowadzącego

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

```bash
cp .env.example .env
nano .env
```

- `API_URL` – pełny adres API, np. `http://ADRES-SERWERA/api/stream?scenario=scenariusz_2`
- `SCADA_PASSWORD` – hasło konta `scada_panel`

Sprawdź, czy API odpowiada: `curl -s "TWÓJ_API_URL" | head -c 300`

### 5. Uprawnienia i foldery

Broker działa w kontenerze jako użytkownik 1883, a pozostałe programy jako 1000 – dlatego foldery i właścicieli ustawiamy sami.

```bash
chmod 600 bridge/devices.json .env
mkdir -p scada-data incydenty data log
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
sudo docker logs -f scada-consumer    # odbiór: well_rtu_01 | pump_state=RUNNING, ... 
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

Incydent powstaje, gdy API zgłasza `is_anomaly`, alert Edge AI, `stride_threat`
albo tryb inny niż `normal`. Długość okna przed/po ustawisz w `docker-compose.yml`
(`INCIDENT_CONTEXT_S=5`).

---

## Testy bezpieczeństwa

Pomocnicza komenda klienta MQTT (hasło wpisz swoje):

```bash
alias mq='sudo docker run --rm -i --network mosquitto_default -v ~/mosquitto/certs:/certs:ro eclipse-mosquitto:2'
```

**Test bez API**

```bash
sudo docker compose run --rm -e API_URL= -e API_FILE=/app/przyklad_api.json \
  -v "$PWD/przyklad_api.json:/app/przyklad_api.json:ro" api-bridge
```

**ACL** – urządzenie próbuje pisać do cudzego tematu:

```bash
mq mosquitto_pub -h mosquitto -p 8883 --cafile /certs/ca.crt -u well_rtu_01 -P 'HASLO' \
  -t ot/aqua_zdroj/tank_main_01/telemetry -m '{"device_id":"tank_main_01"}'
sudo docker logs mosquitto 2>&1 | grep Denied
```

**Podszycie się** – cudzy `device_id` we własnym temacie:

```bash
mq mosquitto_pub -h mosquitto -p 8883 --cafile /certs/ca.crt -u well_rtu_01 -P 'HASLO' \
  -t ot/aqua_zdroj/well_rtu_01/telemetry -m '{"device_id":"well_rtu_02","metrics":{}}'
cat incydenty/incydenty.csv
```

**Ruch jawny vs. szyfrowany** – w Wiresharku filtr `mqtt` (port 1883) i `tcp.port == 8883`.

---

## Zatrzymanie i sprzątanie

```bash
sudo docker compose stop            
sudo docker compose up -d           
sudo docker compose stop wireshark  
sudo docker compose down            
```

## Bezpieczeństwo – w skrócie

- TLS na porcie 8883, własny urząd certyfikacji, klucz CA poza brokerem
- osobne konto dla każdego urządzenia, brak dostępu anonimowego, ACL (najmniejsze uprawnienia)
- broker i programy w kontenerach nie działają jako root, sekrety z prawami 600
- wszystkie porty tylko na `127.0.0.1`; port 1883 bez TLS służy wyłącznie do demonstracji
- odrzucanie wiadomości z cudzym `device_id`, Last Will do wykrywania utraty łączności
- rejestr incydentów z danymi przed i po zdarzeniu
