## Scenariusz 2: Mikro/Małe – Lokalna Przepompownia Wody ("Aqua-Zdrój")

- **Profil firmy:** Gminny zakład wodociągowy obsługujący 10 tysięcy mieszkańców. Mały zespół techniczny, ograniczony budżet publiczny, ale wysoka odpowiedzialność (zdrowie publiczne).
- **Infrastruktura (IT/OT):** Kilka rozproszonych studni głębinowych z modułami telemetrycznymi przesyłającymi dane po sieci komórkowej (GSM/LTE) do centralnego brokera MQTT. Płaska architektura, brak strefy DMZ. Urządzenia brzegowe wystawione częściowo na publiczne adresy IP.
- **Przetwarzane dane:** Poziom wody w zbiornikach, stany pomp, ciśnienie w sieci wodociągowej.
- **Kluczowe wyzwanie (Zadanie):** Zabezpieczenie komunikacji na duże odległości (VPN/TLS). Zaprojektowanie strefy DMZ do bezpiecznego odbioru danych z zewnątrz. Wykorzystanie metodyki STRIDE do analizy ryzyka sabotażu (np. *Spoofing* sygnału z czujnika poziomu wody). Model Edge AI ma wykrywać nietypowe wibracje pomp (predykcja awarii).
s
