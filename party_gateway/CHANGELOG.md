# Změny

## 0.4.2
- Rozehraná skladba se přeskočí jen jako první skladba po připojení a jen při rozumné pozici (iOS posílá i nesmyslné hodnoty → 0.4.1 přeskakovala i nové skladby).
- Telefon se pozastaví i po přeskočení, aby uvolnil přijímač pro další zařízení.

## 0.4.1
- Nespojitelný reproduktor se pozná podle skutečné skupiny (MA ho vynechá bez chyby), přepínač se vrátí na vypnuto.

## 0.4.0
- **Více reproduktorů:** místo výběru jednoho přehrávače přepínač „Reproduktor …“ pro každý přehrávač MA. Vybrané se spojí do skupiny (`media_player.join`), fronta je na hlavním; při vypnutí hlavního se fronta přesune (`music_assistant.transfer_queue`). Skupinu, kterou už má hlavní reproduktor v MA, převezme. Reproduktor, který vypadne a znovu naběhne, připojí zpět.
- **AirPlay:** události čte z metadatové roury shairport-sync (zachované pořadí + pozice ve skladbě). Skladba rozehraná už při připojení k „Party“ (víc než 6 s) se nepřidá, TV jen ukáže, že je host připojený.
- **Oprava:** nové AirPlay události rušily rozpracované zařazení (skladba skončila ve frontě bez záznamu, chyběla hláška).
- **Odstup mezi skladbami:** skladba se neodmítne, počká a přidá se sama (TV „Čeká · za 24 s“). Odstup se nastavuje v HA (`Odstup mezi skladbami hosta`).
- Opakované spuštění vlastní skladby (obnovení po pauze) už nepřidává řádky „Nepřidáno“.
- Zdroj u AirPlay: „YouTube Music“ podle interpreta „… - Topic“ (přípona se před hledáním odstraní), jinak „AirPlay“ (dřív chybně „Apple Music“ u všeho).
- Klasika: hledání i podle alba (skladatel místo interpreta).
- TV: celé rozhraní se vejde i pod lištu prohlížeče (měřítko podle výšky), OK na ovladači = celá obrazovka, kurzor se skryje, čekající skladby a jasné důvody (Už ve frontě, Limit…).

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
