# Party Gateway

Hosté posílají skladby ze svých telefonů do fronty Music Assistanta. Nikdo nepotřebuje účet ani aplikaci navíc.

## Jak hosté přidávají skladby

- **iPhone / Mac (jakákoli aplikace – Apple Music, Spotify i Free, YouTube Music…):** pustit skladbu a v AirPlay vybrat **🎉 Party**. Přijímač nic nehraje, jen přečte název a interpreta, skladbu dohledá v Apple Music, zařadí ji na konec fronty a přehrávání v telefonu pozastaví.
- **Android a cokoli jiného:** webová stránka `http://<IP Home Assistantu>:8099` (QR kód na TV). Host vloží odkaz (Spotify, YouTube Music, Deezer, SoundCloud, Apple Music, ostatní podle metadat stránky) nebo napíše název a vybere skladbu.

Skladba se zařadí akcí `music_assistant.play_media` (`enqueue: add`) na přehrávač vybraný v HA. Fronta se přehrává popořadě; Party Gateway přehrávání sama nespouští.

## Entity v Home Assistantu (MQTT)

Zařízení **Party Gateway**: přepínač *Přijímat skladby*, výběr *Cílový přehrávač*, *Limit skladeb na hosta*, senzory *Poslední skladba*, *Poslední událost*, *Zařazeno skladeb*, *Počet hostů*, *AirPlay – připojený telefon*, tlačítko *Vynulovat počty hostů* (vynuluje i ochranu proti duplicitám).

Každý host dostane vlastní zařízení **Host …**: poslední skladba, počet skladeb, zdroj (AirPlay / Web), přepínač *Smí přidávat* a tlačítko *Odebrat hosta*.

## Volby

| Volba | Výchozí | Význam |
|---|---|---|
| `party_name` | 🎉 Party | Jméno přijímače v AirPlay a nadpis webu |
| `target_players` | AirPort obývák, AirPort Theo | Přehrávače MA, ze kterých se vybírá cíl |
| `interface` | end0 | Síťové rozhraní HA pro AirPlay (mDNS) |
| `airplay_port` | 5100 | TCP port AirPlay (RTSP) |
| `udp_port_base` | 6101 | Začátek UDP portů AirPlay (10 portů) |
| `web_port` | 8099 | Port webu pro hosty |
| `max_requests_per_guest` | 10 | Kolik skladeb smí host přidat (dá se měnit i v HA) |
| `cooldown_seconds` | 45 | Minimální odstup mezi skladbami jednoho hosta |
| `pause_guest_after_capture` | ano | Po zachycení poslat telefonu pauzu (AirPlay DACP) |
| `storefront` | cz | Obchod Apple Music pro hledání |
| `odesli_api_key` | prázdné | Jen když máš klíč od song.link (veřejné API bez klíče od 9/2026 nefunguje) |

## Síť

Hosté jsou v jiné síti než HA, firewall routeru proto musí pustit jen porty gateway:

- Hostovská síť → IP HA: TCP 5100 a 8099, UDP 6101–6110
- IP HA → hostovská síť: vše (AirPlay posílá časování a pauzu zpět do telefonu)

AirPlay přijímač je klasický AirPlay 1 (kvůli souběhu s Music Assistantem na stejném stroji).

## Omezení

- Hledání páruje název + interpret; u neobvyklých verzí (live, remix) může vybrat jinou nahrávku. Když skladbu v Apple Music nenajde, předá MA hledání podle jména (prohledá i knihovnu na NASu).
- Pauzu z přijímače poslechne iOS jen u aplikací, které reagují na dálkové ovládání; jinak si host pauzne sám.
- Převod odkazů čte veřejné stránky služeb – když služba změní stránku, odkazy z ní přestanou fungovat (hledání podle názvu funguje dál).
