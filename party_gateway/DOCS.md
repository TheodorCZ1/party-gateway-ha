# Party Gateway

Hosté posílají skladby ze svých telefonů do fronty Music Assistanta. Nikdo nepotřebuje účet ani aplikaci navíc.

## Jak hosté přidávají skladby

- **iPhone / Mac (jakákoli aplikace – Apple Music, Spotify i Free, YouTube Music…):** pustit skladbu a v AirPlay vybrat **🎉 Party**. Přijímač nic nehraje, jen přečte název a interpreta, skladbu dohledá v Apple Music, zařadí ji na konec fronty a přehrávání v telefonu pozastaví.
- **Android a cokoli jiného:** webová stránka `http://<IP Home Assistantu>:8099` (QR kód na TV). Host vloží odkaz (Spotify, YouTube Music, Deezer, SoundCloud, Apple Music, ostatní podle metadat stránky) nebo napíše název a vybere skladbu.

Skladba se zařadí akcí `music_assistant.play_media` (`enqueue: add`) na konec fronty přehrávače vybraného v HA. Gateway si pamatuje, kdo ji poslal, z jakého zařízení a z jaké služby, a pomocí `music_assistant.get_queue` ji sleduje ve skutečné frontě (Ve frontě → Hraje → Odehráno / Přeskočeno / Odebráno).

Pravidla:
- Stejná skladba se odmítne jen tehdy, když ještě čeká ve frontě nebo právě hraje. Po dohrání (nebo po smazání fronty v MA) jde poslat znovu. Když si host znovu pustí vlastní skladbu (obnovení po pauze), nic nového nevznikne.
- AirPlay: přidá se jen skladba spuštěná od začátku (nejvýš 6 s). Skladba, která hrála už při přepnutí na „🎉 Party“, se nepřidá.
- Odstup mezi skladbami jednoho hosta (`Odstup mezi skladbami hosta`, výchozí z volby `cooldown_seconds`): další skladba počká a přidá se sama.
- Když reproduktor stojí, gateway přehrávání spustí (přepínač *Automaticky spustit přehrávání*). Na dohrané frontě posune na další položku (`media_next_track`), aby MA nepouštěl celou frontu od začátku. Ručně pozastavenou party nespouští.

## TV přehled

`http://<IP Home Assistantu>:8099/tv` – živá fronta v pořadí, jak opravdu poběží (s odhadem času), právě hrající skladba, kdo co přidal a odkud, připojení hosté (nadpis = název zařízení) a jejich skladby se stavem, QR kód na web pro hosty. Psáno pro prohlížeč Samsung TV (Tizen), funguje i na telefonu. Stejný přehled je v HA jako panel **Party** (ingress).

## Volby

| Volba | Výchozí | Význam |
|---|---|---|
| `party_name` | 🎉 Party | Jméno přijímače v AirPlay a nadpis webu |
| `interface` | end0 | Síťové rozhraní HA pro AirPlay (mDNS) |
| `airplay_port` | 5100 | TCP port AirPlay (RTSP) |
| `udp_port_base` | 6101 | Začátek UDP portů AirPlay (10 portů) |
| `web_port` | 8099 | Port webu pro hosty a TV (panel Party v HA počítá s 8099) |
| `max_requests_per_guest` | 10 | Kolik skladeb smí host přidat (dá se měnit i v HA) |
| `cooldown_seconds` | 45 | Minimální odstup mezi skladbami jednoho hosta |
| `pause_guest_after_capture` | ano | Po zachycení poslat telefonu pauzu (AirPlay DACP) |
| `storefront` | cz | Obchod Apple Music pro hledání |
| `odesli_api_key` | prázdné | Jen když máš klíč od song.link (veřejné API bez klíče od 9/2026 nefunguje) |
| `mdns_host_name` | prázdné (= party-gateway) | Jméno, pod kterým se přijímač ohlašuje v síti (`<jméno>.local`) |

## Síť

Hosté jsou v jiné síti než HA, firewall routeru proto musí pustit jen porty gateway:

- Hostovská síť → IP HA: TCP 5100 a 8099, UDP 6101–6110
- IP HA → hostovská síť: vše (AirPlay posílá časování a pauzu zpět do telefonu)

AirPlay přijímač je klasický AirPlay 1 (kvůli souběhu s Music Assistantem na stejném stroji).

## Omezení

- Hledání páruje název + interpret; u neobvyklých verzí (live, remix) může vybrat jinou nahrávku. Když skladbu v Apple Music nenajde, předá MA hledání podle jména (prohledá i knihovnu na NASu).
- Zdroj u AirPlay: iOS název aplikace neposílá. „YouTube Music“ se pozná podle interpreta „… - Topic“, ostatní jsou „AirPlay“.
- TV v prohlížeči Samsung: celou obrazovku zapne OK na ovladači (když to prohlížeč dovolí).
- Pauzu z přijímače poslechne iOS jen u aplikací, které reagují na dálkové ovládání; jinak si host pauzne sám.
- Převod odkazů čte veřejné stránky služeb – když služba změní stránku, odkazy z ní přestanou fungovat (hledání podle názvu funguje dál).
