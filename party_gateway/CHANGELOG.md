# Změny

## 0.3.2
- Nově spuštěná skladba hraje od začátku (MA navazoval na dřívější pozici stejné skladby).
- Přesnější hláška, když automatický start pustí dřívější skladbu z fronty.

## 0.3.1
- Požadavky ze samotného HA (ingress, proxy) se nespojují do jednoho hosta a nedostanou jméno Homebridge z mDNS.

## 0.3.0
- TV přehled `/tv` (a panel Party v HA): živá fronta MA, kdo co přidal, zdroj, hosté podle zařízení, QR kód.
- Požadavky se párují se skutečnou frontou Music Assistanta (`music_assistant.get_queue`).
- Duplicita = jen skladba, která ještě čeká nebo hraje; opakované spuštění přes AirPlay je nový pokus.
- Automatický start na dohrané frontě posune na další skladbu místo přehrání fronty od začátku.
- Zdroj požadavku (Spotify, YouTube Music, Deezer, SoundCloud, Apple Music, Hledání, AirPlay).
- Tlačítko *Začít novou party*, senzor *Skladeb ve frontě*.

## 0.2.1
- Vlastní AirPlay přijímač se nenabízí jako cílový reproduktor.
