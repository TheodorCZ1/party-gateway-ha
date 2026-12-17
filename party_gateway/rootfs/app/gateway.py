#!/usr/bin/env python3
"""Party Gateway – hosté posílají skladby ze svých aplikací do fronty Music Assistanta.

Kanály:
* AirPlay přijímač „🎉 Party“ (shairport-sync, bez zvuku): zachytí název a interpreta
  skladby, kterou host pustil z jakékoli aplikace na iPhonu / Macu, a pak mu přehrávání pozastaví.
* Webová stránka: odkaz z libovolné služby (název a interpret ze stránky služby, volitelně song.link
  s klíčem) nebo hledání v Apple Music.

Skladba se dohledá v katalogu Apple Music a HA akcí music_assistant.play_media
(enqueue: add) se zařadí na konec fronty vybraného přehrávače.
Každý host má v HA vlastní zařízení (MQTT Discovery).
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import secrets
import signal
import socket
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

import aiohttp
from aiohttp import web
import paho.mqtt.client as mqtt

import matching as m

VERSION = "0.2.1"
LOG = logging.getLogger("party_gateway")
DATA = Path(os.environ.get("PG_DATA", "/data"))
WEB_DIR = Path(__file__).parent / "web"
SUP = os.environ.get("PG_SUPERVISOR", "http://supervisor")
TOKEN = os.environ.get("SUPERVISOR_TOKEN", "")
SPS_BIN = os.environ.get("PG_SHAIRPORT", "shairport-sync")
HOST_IP = os.environ.get("PG_HOST_IP", "")
SPS_CONF = Path(os.environ.get("PG_SHAIRPORT_CONF", "/tmp/shairport-sync.conf"))
ROOT = "party_gateway"
SPS = f"{ROOT}/airplay"
DISC = "homeassistant"
ODESLI = "https://api.song.link/v1-alpha.1/links"
ITUNES_SEARCH = "https://itunes.apple.com/search"
ITUNES_LOOKUP = "https://itunes.apple.com/lookup"
HTTP_TIMEOUT = aiohttp.ClientTimeout(total=15)
DEFAULT_TARGET = "media_player.pro_ject_jukebox_e1"
NOT_STARTED = ("idle", "off", "standby", "on", "unknown")
CRAWLER_UA = "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)"
BROWSER_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Safari/605.1.15"


# ---------------------------------------------------------------- konfigurace a stav


@dataclass
class Config:
    party_name: str = "🎉 Party"
    interface: str = "end0"
    airplay_port: int = 5100
    udp_port_base: int = 6101
    web_port: int = 8099
    max_requests_per_guest: int = 10
    cooldown_seconds: int = 45
    pause_guest_after_capture: bool = True
    storefront: str = "cz"
    odesli_api_key: str = ""
    mdns_host_name: str = ""

    @classmethod
    def load(cls, path: Path) -> "Config":
        raw = json.loads(path.read_text()) if path.exists() else {}
        return cls(**{k: v for k, v in raw.items() if k in cls.__dataclass_fields__})


@dataclass
class Guest:
    gid: str
    name: str
    source: str  # AirPlay / Web
    count: int = 0
    allowed: bool = True
    last_request: str = ""
    last_at: float = 0.0


@dataclass
class Track:
    id: str | None
    title: str
    artist: str = ""
    album: str = ""
    artwork: str = ""

    def key(self) -> str:
        if self.id:
            return f"am:{self.id}"
        return f"q:{m.norm(self.artist)}|{m.norm(self.title)}"

    def label(self) -> str:
        return f"{self.artist} – {self.title}" if self.artist else self.title


class Store:
    """Stav, který přežije restart (/data/state.json)."""

    def __init__(self, path: Path, cfg: Config):
        self.path = path
        self.enabled = True
        self.autoplay = True
        self.target = DEFAULT_TARGET
        self.max_per_guest = cfg.max_requests_per_guest
        self.total = 0
        self.last_request = ""
        self.last_event = ""
        self.guests: dict[str, Guest] = {}
        self.recent: list[str] = []
        self.own_names: list[str] = ["🎉 Party"]
        if path.exists():
            try:
                raw = json.loads(path.read_text())
                self.enabled = raw.get("enabled", True)
                self.target = raw.get("target", self.target)
                self.autoplay = raw.get("autoplay", True)
                self.own_names = list(dict.fromkeys(["🎉 Party", *raw.get("own_names", [])]))
                self.max_per_guest = int(raw.get("max_per_guest", self.max_per_guest))
                self.total = int(raw.get("total", 0))
                self.last_request = raw.get("last_request", "")
                self.recent = list(raw.get("recent", []))[-200:]
                self.guests = {g["gid"]: Guest(**g) for g in raw.get("guests", [])}
            except (ValueError, TypeError, KeyError) as err:
                LOG.warning("Stav se nepodařilo načíst (%s), začínám načisto", err)

    def save(self) -> None:
        data = {
            "enabled": self.enabled,
            "target": self.target,
            "autoplay": self.autoplay,
            "own_names": self.own_names,
            "max_per_guest": self.max_per_guest,
            "total": self.total,
            "last_request": self.last_request,
            "recent": self.recent[-200:],
            "guests": [asdict(g) for g in self.guests.values()],
        }
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1))
        tmp.replace(self.path)


# ---------------------------------------------------------------- Home Assistant a hledání


class HomeAssistant:
    def __init__(self, session: aiohttp.ClientSession):
        self.session = session
        self.headers = {"Authorization": f"Bearer {TOKEN}"}

    async def mqtt_credentials(self) -> dict:
        async with self.session.get(f"{SUP}/services/mqtt", headers=self.headers, timeout=HTTP_TIMEOUT) as r:
            r.raise_for_status()
            return (await r.json())["data"]

    async def states(self) -> list[dict]:
        async with self.session.get(f"{SUP}/core/api/states", headers=self.headers, timeout=HTTP_TIMEOUT) as r:
            r.raise_for_status()
            return await r.json()

    async def state(self, entity_id: str) -> dict | None:
        async with self.session.get(
            f"{SUP}/core/api/states/{entity_id}", headers=self.headers, timeout=HTTP_TIMEOUT
        ) as r:
            return await r.json() if r.status == 200 else None

    async def call(self, domain: str, service: str, data: dict) -> bool:
        async with self.session.post(
            f"{SUP}/core/api/services/{domain}/{service}", headers=self.headers, json=data,
            timeout=aiohttp.ClientTimeout(total=40),
        ) as r:
            if r.status != 200:
                LOG.warning("%s.%s selhalo: HA %s %s", domain, service, r.status, (await r.text())[:200])
            return r.status == 200

    async def enqueue(self, player: str, track: Track) -> tuple[bool, str]:
        """Zařadí skladbu na konec fronty. Když selže ID z Apple Music, zkusí hledání podle jména."""
        attempts = []
        if track.id:
            attempts.append({"media_id": f"apple_music://track/{track.id}"})
        by_name = {"media_id": track.title}
        if track.artist:
            by_name["artist"] = track.artist
        attempts.append(by_name)
        error = ""
        for extra in attempts:
            payload = {"entity_id": player, "media_type": "track", "enqueue": "add", **extra}
            try:
                async with self.session.post(
                    f"{SUP}/core/api/services/music_assistant/play_media",
                    headers=self.headers,
                    json=payload,
                    timeout=aiohttp.ClientTimeout(total=40),
                ) as r:
                    if r.status == 200:
                        return True, ""
                    error = f"HA {r.status}: {(await r.text())[:200]}"
            except (aiohttp.ClientError, asyncio.TimeoutError) as err:
                error = f"HA nedostupný: {err}"
            LOG.warning("Zařazení %s selhalo (%s)", payload["media_id"], error)
        return False, error


class Resolver:
    """Převod odkazů a hledání v katalogu Apple Music (iTunes Search API)."""

    def __init__(self, session: aiohttp.ClientSession, cfg: Config):
        self.session = session
        self.cfg = cfg
        self.cache: dict[str, tuple[float, object]] = {}
        self.odesli_calls: list[float] = []

    def _cached(self, key: str):
        hit = self.cache.get(key)
        if hit and time.time() - hit[0] < 3600:
            return hit[1]
        return None

    async def _get_json(self, url: str, params: dict) -> dict:
        async with self.session.get(url, params=params, timeout=HTTP_TIMEOUT) as r:
            r.raise_for_status()
            return json.loads(await r.text())

    async def search(self, term: str, limit: int = 8) -> list[Track]:
        key = f"s:{term.lower()}:{limit}"
        if (hit := self._cached(key)) is not None:
            return hit
        data = await self._get_json(
            ITUNES_SEARCH,
            {"term": term, "media": "music", "entity": "song", "limit": limit, "country": self.cfg.storefront},
        )
        tracks = m.rank_for_query([Track(**t) for t in m.itunes_to_tracks(data)], term)
        self.cache[key] = (time.time(), tracks)
        return tracks

    async def lookup(self, apple_id: str) -> Track | None:
        data = await self._get_json(ITUNES_LOOKUP, {"id": apple_id, "country": self.cfg.storefront})
        tracks = m.itunes_to_tracks(data)
        return Track(**tracks[0]) if tracks else None

    async def from_metadata(self, title: str, artist: str) -> Track | None:
        """Skladba z AirPlay metadat (název + interpret) → nejlépe odpovídající skladba v katalogu."""
        for term in (f"{artist} {title}".strip(), title):
            if not term:
                continue
            try:
                results = await self.search(term, 10)
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as err:
                LOG.warning("Hledání v Apple Music selhalo: %s", err)
                return None
            best = m.best_match([asdict(t) for t in results], title, artist)
            if best:
                return Track(**best)
        return None

    async def _odesli(self, url: str) -> dict:
        """song.link funguje od 9/2026 jen s klíčem (veřejné API vrací 401)."""
        now = time.time()
        self.odesli_calls = [t for t in self.odesli_calls if now - t < 60]
        if len(self.odesli_calls) >= 9:
            raise RuntimeError("Převod odkazů je teď přetížený, zkus to za minutu.")
        self.odesli_calls.append(now)
        params = {"url": url, "userCountry": self.cfg.storefront.upper(), "key": self.cfg.odesli_api_key}
        return await self._get_json(ODESLI, params)

    async def _fetch_page(self, url: str, user_agent: str = BROWSER_UA) -> tuple[str, str]:
        """Stáhne stránku (max 1 MB) a vrátí (konečná URL po přesměrování, HTML)."""
        headers = {"User-Agent": user_agent, "Accept-Language": "cs,en;q=0.8"}
        async with self.session.get(url, headers=headers, timeout=HTTP_TIMEOUT, allow_redirects=True) as r:
            r.raise_for_status()
            raw = await r.content.read(1_000_000)
            return str(r.url), raw.decode(r.charset or "utf-8", errors="replace")

    async def _title_artist(self, kind: str, value: str, url: str, page: str | None = None) -> tuple[str, str]:
        if kind == "deezer":
            data = await self._get_json(f"https://api.deezer.com/track/{value}", {})
            return data.get("title", ""), (data.get("artist") or {}).get("name", "")
        if kind == "youtube":
            data = await self._get_json(
                "https://www.youtube.com/oembed",
                {"url": f"https://www.youtube.com/watch?v={value}", "format": "json"},
            )
            return m.youtube_from_oembed(data)
        if kind == "soundcloud":
            data = await self._get_json("https://soundcloud.com/oembed", {"url": url, "format": "json"})
            return m.soundcloud_from_oembed(data)
        if kind == "spotify":
            return await self._spotify(value)
        if page is None:
            _, page = await self._fetch_page(url)
        return m.generic_from_meta(m.parse_meta(page))

    async def _spotify(self, track_id: str) -> tuple[str, str]:
        """Spotify dává metadata jen náhledovým robotům a do embed stránky; běžný prohlížeč dostane prázdnou stránku."""
        for ua in (CRAWLER_UA, BROWSER_UA):
            try:
                _, page = await self._fetch_page(f"https://open.spotify.com/track/{track_id}", ua)
            except (aiohttp.ClientError, asyncio.TimeoutError):
                continue
            title, artist = m.spotify_from_meta(m.parse_meta(page))
            if title and artist:
                return title, artist
        try:
            _, page = await self._fetch_page(f"https://open.spotify.com/embed/track/{track_id}")
            title, artist = m.track_from_next_data(page)
            if title:
                return title, artist
        except (aiohttp.ClientError, asyncio.TimeoutError):
            pass
        data = await self._get_json(
            "https://open.spotify.com/oembed", {"url": f"https://open.spotify.com/track/{track_id}"}
        )
        return data.get("title", ""), ""

    async def _candidates(self, title: str, artist: str) -> list[Track]:
        """Výsledky hledání seřazené tak, že nejlepší shoda je první (zkusí i prohozené pořadí)."""
        results = await self.search(f"{artist} {title}".strip(), 10)
        dicts = [asdict(t) for t in results]
        best = m.best_match(dicts, title, artist) or m.best_match(dicts, artist, title)
        if best:
            first = Track(**best)
            return [first] + [t for t in results if t.id != first.id][:4]
        return results[:5]

    async def from_url(self, url: str) -> list[Track]:
        """Odkaz z jakékoli služby → kandidáti v Apple Music (první = nejlepší shoda).

        Chyby hlásí RuntimeError s českou zprávou pro hosta."""
        if (hit := self._cached(f"u:{url}")) is not None:
            return hit
        kind, value = m.classify_url(url)
        page = None
        try:
            if kind == "generic":
                # zkrácené odkazy (spotify.link, deezer.page.link…) → cílová adresa
                final, page = await self._fetch_page(url)
                if final != url:
                    kind2, value2 = m.classify_url(final)
                    if kind2 != "generic":
                        url, kind, value, page = final, kind2, value2, None
            if kind == "apple":
                track = await self.lookup(value)
                tracks = [track] if track else [Track(value, "Skladba z Apple Music")]
            else:
                tracks = []
                if self.cfg.odesli_api_key:
                    try:
                        info = m.parse_odesli(await self._odesli(url))
                        if info["apple_id"]:
                            tracks = [Track(info["apple_id"], info["title"], info["artist"], artwork=info["artwork"])]
                    except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as err:
                        LOG.warning("song.link selhal (%s), zkouším stránku služby", err)
                if not tracks:
                    title, artist = await self._title_artist(kind, value, url, page)
                    if not title:
                        raise RuntimeError("Z odkazu se nepodařilo zjistit název skladby.")
                    tracks = await self._candidates(title, artist)
                    if not tracks:
                        raise RuntimeError(f"„{artist} – {title}“ jsem v Apple Music nenašel.")
        except aiohttp.ClientResponseError as err:
            raise RuntimeError("Odkaz se nepodařilo otevřít.") from err
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise RuntimeError("Služba z odkazu teď neodpovídá.") from err
        self.cache[f"u:{url}"] = (time.time(), tracks)
        return tracks


# ---------------------------------------------------------------- MQTT


class Bus:
    """paho-mqtt ve vlastním vlákně, zprávy se předávají do asyncio fronty."""

    def __init__(self, loop: asyncio.AbstractEventLoop, creds: dict):
        self.loop = loop
        self.queue: asyncio.Queue = asyncio.Queue()
        self.connected = asyncio.Event()
        api = getattr(mqtt, "CallbackAPIVersion", None)
        self.client = (
            mqtt.Client(api.VERSION2, client_id="party_gateway") if api else mqtt.Client(client_id="party_gateway")
        )
        if creds.get("username"):
            self.client.username_pw_set(creds["username"], creds.get("password"))
        self.client.will_set(f"{ROOT}/status", "offline", retain=True)
        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message
        self.host, self.port = creds["host"], int(creds.get("port", 1883))

    def start(self) -> None:
        self.client.connect_async(self.host, self.port, keepalive=30)
        self.client.loop_start()

    def stop(self) -> None:
        self.publish(f"{ROOT}/status", "offline", retain=True)
        self.client.loop_stop()
        self.client.disconnect()

    def _on_connect(self, client, userdata, flags, reason, properties=None):
        client.subscribe([(f"{SPS}/#", 0), (f"{ROOT}/cmd/#", 0)])
        client.publish(f"{ROOT}/status", "online", retain=True)
        self.loop.call_soon_threadsafe(self.queue.put_nowait, ("__connected__", b""))

    def _on_message(self, client, userdata, msg):
        self.loop.call_soon_threadsafe(self.queue.put_nowait, (msg.topic, msg.payload))

    def publish(self, topic: str, payload, retain: bool = False) -> None:
        if isinstance(payload, (dict, list)):
            payload = json.dumps(payload, ensure_ascii=False)
        self.client.publish(topic, payload, retain=retain)


# ---------------------------------------------------------------- jádro


class Gateway:
    def __init__(self, cfg: Config, store: Store, ha: HomeAssistant, resolver: Resolver):
        self.cfg = cfg
        self.store = store
        self.ha = ha
        self.resolver = resolver
        self.bus: Bus | None = None
        self.lock = asyncio.Lock()
        # AirPlay relace
        self.ap: dict[str, str] = {}
        self.ap_captured: set[tuple[str, str]] = set()
        self.ap_task: asyncio.Task | None = None
        self.players: dict[str, str] = {}  # entity_id → popisek ve výběru
        self.names: dict[str, str] = {}  # IP → jméno telefonu z mDNS

    # -------- hosté

    def guest(self, gid: str, name: str, source: str) -> Guest:
        g = self.store.guests.get(gid)
        if g is None:
            g = Guest(gid=gid, name=name or "Host", source=source)
            self.store.guests[gid] = g
            self.store.save()
            self.publish_guest_discovery(g)
        elif name and name != g.name:
            g.name = name
            self.publish_guest_discovery(g)
        return g

    async def submit(self, guest: Guest, track: Track) -> tuple[bool, str]:
        async with self.lock:
            ok, msg = await self._submit(guest, track)
            self.store.last_event = f"{'✅' if ok else '⛔'} {guest.name}: {msg}"
            LOG.info("%s", self.store.last_event)
            self.publish_state()
            return ok, msg

    async def _submit(self, guest: Guest, track: Track) -> tuple[bool, str]:
        if not self.store.enabled:
            return False, "Party je teď pozastavená."
        if not guest.allowed:
            return False, "Přidávání skladeb máš vypnuté."
        wait = self.cfg.cooldown_seconds - (time.time() - guest.last_at)
        if guest.last_at and wait > 0:
            return False, f"Další skladbu můžeš přidat za {int(wait) + 1} s."
        if guest.count >= self.store.max_per_guest:
            return False, f"Vyčerpal(a) jsi limit {self.store.max_per_guest} skladeb na hosta."
        if track.key() in self.store.recent:
            return False, f"{track.label()} už dnes zařazená byla."
        ok, err = await self.ha.enqueue(self.store.target, track)
        if not ok:
            return False, "Skladbu se nepodařilo zařadit do fronty."
        await self._autoplay()
        guest.count += 1
        guest.last_at = time.time()
        guest.last_request = track.label()
        self.store.total += 1
        self.store.last_request = f"{track.label()} ({guest.name})"
        self.store.recent.append(track.key())
        self.store.recent = self.store.recent[-200:]
        self.store.save()
        self.publish_guest_state(guest)
        return True, f"Zařazeno: {track.label()}"

    async def _autoplay(self) -> None:
        """Když cílový reproduktor nehraje (a není ručně pozastavený), spustí frontu."""
        if not self.store.autoplay:
            return
        try:
            st = await self.ha.state(self.store.target)
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return
        if st and st.get("state") in NOT_STARTED:
            LOG.info("Spouštím přehrávání na %s (stav %s)", self.store.target, st.get("state"))
            await self.ha.call("media_player", "media_play", {"entity_id": self.store.target})

    # -------- přehrávače Music Assistanta

    async def refresh_players(self) -> None:
        """Najde přehrávače MA v HA (atribut mass_player_type) a nabídne je ve výběru podle jména."""
        try:
            states = await self.ha.states()
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as err:
            LOG.warning("Seznam přehrávačů se nepodařilo načíst: %s", err)
            return
        # vlastní přijímač (i pod dřívějšími jmény) není reproduktor
        found = m.ma_players(states, exclude_names=set(self.store.own_names) | {self.cfg.party_name})
        if not found:
            return
        if self.store.target not in found:
            self.store.target = DEFAULT_TARGET if DEFAULT_TARGET in found else next(iter(found))
            self.store.save()
        if found != self.players:
            self.players = found
            LOG.info("Přehrávače MA: %s", ", ".join(found.values()))
            if self.bus:
                self._publish_select()
        self.publish_state()

    def _publish_select(self) -> None:
        options = list(self.players.values()) or [self.store.target]
        self._entity("select", "target", "Cílový přehrávač", self.device, f"{ROOT}_target", options=options,
                     state_topic=f"{ROOT}/state/target", command_topic=f"{ROOT}/cmd/target", icon="mdi:speaker")

    def target_label(self) -> str:
        return self.players.get(self.store.target, self.store.target)

    async def lookup_name(self, ip: str) -> str:
        """Jméno telefonu podle IP přes mDNS (např. Theodors-iPhone.local → Theodors iPhone)."""
        if not ip:
            return ""
        if ip in self.names:
            return self.names[ip]
        name = ""
        try:
            proc = await asyncio.create_subprocess_exec(
                "avahi-resolve-address", ip, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
            )
            try:
                out, _ = await asyncio.wait_for(proc.communicate(), 4)
                parts = out.decode("utf-8", errors="replace").split()
                name = m.pretty_host(parts[1]) if len(parts) >= 2 else ""
            except asyncio.TimeoutError:
                proc.kill()
        except OSError:
            pass
        self.names[ip] = name
        return name

    # -------- AirPlay

    def on_airplay(self, sub: str, payload: str) -> None:
        value = payload.strip()
        if sub == "active_end":
            self.ap = {}
            self.ap_captured = set()
            if self.ap_task:
                self.ap_task.cancel()
        elif sub in ("client_name", "client_ip", "client_device_id"):
            old = self.ap.get(sub)
            if old and old != value:
                # jiný telefon převzal přijímač → nová relace
                self.ap = {}
                self.ap_captured = set()
            self.ap[sub] = value
        elif sub in ("title", "artist", "album"):
            self.ap[sub] = value
            if sub in ("title", "artist"):
                self._schedule_capture()
        elif sub in ("play_start", "play_resume"):
            self._schedule_capture()

    def _schedule_capture(self) -> None:
        if self.ap_task and not self.ap_task.done():
            self.ap_task.cancel()
        self.ap_task = asyncio.get_running_loop().create_task(self._capture_later())

    async def _capture_later(self, delay: float = 2.5) -> None:
        await asyncio.sleep(delay)  # počkat, až dorazí název i interpret
        title, artist = self.ap.get("title", ""), self.ap.get("artist", "")
        if not title:
            return
        if HOST_IP and self.ap.get("client_ip") == HOST_IP:
            # hraje sem Music Assistant (nebo jiná aplikace na HA) – nezachytávat, jinak smyčka
            if (m.norm(title), m.norm(artist)) not in self.ap_captured:
                self.ap_captured.add((m.norm(title), m.norm(artist)))
                LOG.warning("Ignoruji AirPlay z HA (%s): %s – %s. V MA nepoužívej „%s“ jako reproduktor.",
                            HOST_IP, artist, title, self.cfg.party_name)
            return
        key = (m.norm(title), m.norm(artist))
        if key in self.ap_captured:
            return
        self.ap_captured.add(key)
        ip = self.ap.get("client_ip", "")
        who = self.ap.get("client_device_id") or self.ap.get("client_name") or ip or "neznamy"
        name = self.ap.get("client_name") or await self.lookup_name(ip) or (f"AirPlay {ip}" if ip else "AirPlay host")
        guest = self.guest("ap_" + m.slug(who, 30), name, "AirPlay")
        track = await self.resolver.from_metadata(title, artist) or Track(None, title, artist, self.ap.get("album", ""))
        await self.submit(guest, track)
        if self.cfg.pause_guest_after_capture and self.bus:
            self.bus.publish(f"{SPS}/remote", "pause")

    # -------- příkazy z HA

    async def on_command(self, parts: list[str], payload: str) -> None:
        if parts == ["enabled"]:
            self.store.enabled = payload.upper() == "ON"
        elif parts == ["target"]:
            chosen = next((e for e, label in self.players.items() if label == payload), None)
            if chosen is None and payload in self.players:
                chosen = payload
            if chosen is None:
                return
            self.store.target = chosen
        elif parts == ["autoplay"]:
            self.store.autoplay = payload.upper() == "ON"
        elif parts == ["max_per_guest"]:
            try:
                self.store.max_per_guest = max(1, min(100, int(float(payload))))
            except ValueError:
                return
        elif parts == ["reset"]:
            for g in self.store.guests.values():
                g.count = 0
                g.last_at = 0.0
                self.publish_guest_state(g)
            self.store.recent = []
        elif len(parts) == 3 and parts[0] == "guest" and parts[1] in self.store.guests:
            g = self.store.guests[parts[1]]
            if parts[2] == "allowed":
                g.allowed = payload.upper() == "ON"
                self.publish_guest_state(g)
            elif parts[2] == "remove":
                self.remove_guest(g)
        else:
            return
        self.store.save()
        self.publish_state()

    def remove_guest(self, g: Guest) -> None:
        for component, key in self._guest_entities():
            self.bus.publish(f"{DISC}/{component}/{ROOT}/guest_{g.gid}_{key}/config", "", retain=True)
        for key in ("state",):
            self.bus.publish(f"{ROOT}/guest/{g.gid}/{key}", "", retain=True)
        self.store.guests.pop(g.gid, None)

    # -------- MQTT Discovery

    @property
    def device(self) -> dict:
        return {
            "identifiers": [ROOT],
            "name": "Party Gateway",
            "manufacturer": "Kutovi",
            "model": "Party Gateway",
            "sw_version": VERSION,
        }

    def _entity(self, component: str, key: str, name: str, device: dict, unique: str, **extra) -> None:
        cfg = {
            "name": name,
            "unique_id": unique,
            "device": device,
            "availability_topic": f"{ROOT}/status",
            **extra,
        }
        self.bus.publish(f"{DISC}/{component}/{ROOT}/{key}/config", cfg, retain=True)

    def publish_discovery(self) -> None:
        d, st = self.device, f"{ROOT}/state"
        self._entity("switch", "enabled", "Přijímat skladby", d, f"{ROOT}_enabled",
                     state_topic=f"{st}/enabled", command_topic=f"{ROOT}/cmd/enabled", icon="mdi:party-popper")
        self._publish_select()
        self._entity("switch", "autoplay", "Automaticky spustit přehrávání", d, f"{ROOT}_autoplay",
                     state_topic=f"{st}/autoplay", command_topic=f"{ROOT}/cmd/autoplay", icon="mdi:play-circle")
        self._entity("number", "max_per_guest", "Limit skladeb na hosta", d, f"{ROOT}_max_per_guest",
                     min=1, max=100, step=1, mode="box", state_topic=f"{st}/max_per_guest",
                     command_topic=f"{ROOT}/cmd/max_per_guest", icon="mdi:counter")
        self._entity("sensor", "last_request", "Poslední skladba", d, f"{ROOT}_last_request",
                     state_topic=f"{st}/last_request", icon="mdi:music-note-plus")
        self._entity("sensor", "last_event", "Poslední událost", d, f"{ROOT}_last_event",
                     state_topic=f"{st}/last_event", icon="mdi:message-text")
        self._entity("sensor", "total", "Zařazeno skladeb", d, f"{ROOT}_total",
                     state_topic=f"{st}/total", icon="mdi:playlist-music")
        self._entity("sensor", "guests", "Počet hostů", d, f"{ROOT}_guests",
                     state_topic=f"{st}/guests", icon="mdi:account-group")
        self._entity("sensor", "airplay_client", "AirPlay – připojený telefon", d, f"{ROOT}_airplay_client",
                     state_topic=f"{SPS}/client_name", icon="mdi:cellphone-sound")
        self._entity("button", "reset", "Vynulovat počty hostů", d, f"{ROOT}_reset",
                     command_topic=f"{ROOT}/cmd/reset", icon="mdi:restore")
        for g in self.store.guests.values():
            self.publish_guest_discovery(g)
        self.publish_state()

    @staticmethod
    def _guest_entities() -> list[tuple[str, str]]:
        return [("sensor", "last"), ("sensor", "count"), ("sensor", "source"), ("switch", "allowed"), ("button", "remove")]

    def publish_guest_discovery(self, g: Guest) -> None:
        if not self.bus:
            return
        dev = {"identifiers": [f"{ROOT}_guest_{g.gid}"], "name": f"Host {g.name}", "via_device": ROOT,
               "manufacturer": "Kutovi", "model": f"Party host ({g.source})"}
        base, cmd = f"{ROOT}/guest/{g.gid}/state", f"{ROOT}/cmd/guest/{g.gid}"
        uid = f"{ROOT}_guest_{g.gid}"
        self._entity("sensor", f"guest_{g.gid}_last", "Poslední skladba", dev, f"{uid}_last",
                     state_topic=base, value_template="{{ value_json.last }}", icon="mdi:music-note")
        self._entity("sensor", f"guest_{g.gid}_count", "Počet skladeb", dev, f"{uid}_count",
                     state_topic=base, value_template="{{ value_json.count }}", icon="mdi:counter")
        self._entity("sensor", f"guest_{g.gid}_source", "Zdroj", dev, f"{uid}_source",
                     state_topic=base, value_template="{{ value_json.source }}", icon="mdi:import")
        self._entity("switch", f"guest_{g.gid}_allowed", "Smí přidávat", dev, f"{uid}_allowed",
                     state_topic=base, value_template="{{ value_json.allowed }}", state_on="ON", state_off="OFF",
                     command_topic=f"{cmd}/allowed", icon="mdi:account-check")
        self._entity("button", f"guest_{g.gid}_remove", "Odebrat hosta", dev, f"{uid}_remove",
                     command_topic=f"{cmd}/remove", icon="mdi:account-remove")
        self.publish_guest_state(g)

    def publish_guest_state(self, g: Guest) -> None:
        if not self.bus:
            return
        self.bus.publish(
            f"{ROOT}/guest/{g.gid}/state",
            {"last": g.last_request or "—", "count": g.count, "source": g.source,
             "allowed": "ON" if g.allowed else "OFF"},
            retain=True,
        )

    def publish_state(self) -> None:
        if not self.bus:
            return
        st, s = f"{ROOT}/state", self.store
        self.bus.publish(f"{st}/enabled", "ON" if s.enabled else "OFF", retain=True)
        self.bus.publish(f"{st}/target", self.target_label(), retain=True)
        self.bus.publish(f"{st}/autoplay", "ON" if s.autoplay else "OFF", retain=True)
        self.bus.publish(f"{st}/max_per_guest", s.max_per_guest, retain=True)
        self.bus.publish(f"{st}/last_request", s.last_request[:250] or "—", retain=True)
        self.bus.publish(f"{st}/last_event", s.last_event[:250] or "—", retain=True)
        self.bus.publish(f"{st}/total", s.total, retain=True)
        self.bus.publish(f"{st}/guests", len(s.guests), retain=True)


# ---------------------------------------------------------------- web pro hosty


GUEST_COOKIE = "pg_guest"


def build_web(gw: Gateway) -> web.Application:
    lookups: dict[str, list[float]] = {}

    async def read_json(request: web.Request) -> dict:
        try:
            body = await request.json()
        except ValueError:
            raise web.HTTPBadRequest(text="Neplatný požadavek.")
        if not isinstance(body, dict):
            raise web.HTTPBadRequest(text="Neplatný požadavek.")
        return body

    @web.middleware
    async def guest_cookie(request: web.Request, handler):
        gid = request.cookies.get(GUEST_COOKIE, "")
        new = not (gid.isalnum() and len(gid) == 12)
        if new:
            gid = secrets.token_hex(6)
        request["gid"] = "web_" + gid
        response = await handler(request)
        if new:
            response.set_cookie(GUEST_COOKIE, gid, max_age=60 * 60 * 24 * 365, httponly=True, samesite="Lax")
        return response

    async def index(request: web.Request) -> web.Response:
        page = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        page = page.replace("{{PARTY_NAME}}", html.escape(gw.cfg.party_name))
        return web.Response(text=page, content_type="text/html", charset="utf-8")

    async def status(request: web.Request) -> web.Response:
        g = gw.store.guests.get(request["gid"])
        return web.json_response({
            "party": gw.cfg.party_name,
            "enabled": gw.store.enabled,
            "name": g.name if g else "",
            "count": g.count if g else 0,
            "max": gw.store.max_per_guest,
        })

    async def lookup(request: web.Request) -> web.Response:
        body = await read_json(request)
        q = str(body.get("q", "")).strip()[:300]
        if not q:
            return web.json_response({"error": "Napiš název nebo vlož odkaz."}, status=400)
        now = time.time()
        calls = [t for t in lookups.get(request["gid"], []) if now - t < 60]
        if len(calls) >= 20:
            return web.json_response({"error": "Moc hledání najednou, zkus to za chvíli."}, status=429)
        lookups[request["gid"]] = calls + [now]
        try:
            url = m.extract_url(q)
            tracks = await gw.resolver.from_url(url) if url else await gw.resolver.search(q, 8)
        except RuntimeError as err:
            return web.json_response({"error": str(err)}, status=422)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return web.json_response({"error": "Hledání teď nefunguje, zkus to znovu."}, status=502)
        return web.json_response({"results": [asdict(t) for t in tracks]})

    async def request_track(request: web.Request) -> web.Response:
        body = await read_json(request)
        name = str(body.get("name", "")).strip()[:40]
        track_id = str(body.get("id", "")).strip()
        if not name:
            return web.json_response({"ok": False, "message": "Napiš svoje jméno."}, status=400)
        if not track_id.isdigit():
            return web.json_response({"ok": False, "message": "Neplatná skladba."}, status=400)
        track = Track(track_id, str(body.get("title", ""))[:200] or "Skladba", str(body.get("artist", ""))[:200])
        guest = gw.guest(request["gid"], name, "Web")
        ok, msg = await gw.submit(guest, track)
        return web.json_response({"ok": ok, "message": msg, "count": guest.count, "max": gw.store.max_per_guest})

    app = web.Application(middlewares=[guest_cookie], client_max_size=16 * 1024)
    app.router.add_get("/", index)
    app.router.add_get("/api/status", status)
    app.router.add_post("/api/lookup", lookup)
    app.router.add_post("/api/request", request_track)
    return app


# ---------------------------------------------------------------- shairport-sync


def render_shairport_conf(cfg: Config, mqtt_host: str, creds: dict) -> str:
    q = m.conf_string
    lines = [
        "general = {",
        f"  name = {q(cfg.party_name)};",
        '  output_backend = "dummy";',
        '  mdns_backend = "avahi";',
        f"  interface = {q(cfg.interface)};",
        f"  port = {int(cfg.airplay_port)};",
        f"  udp_port_base = {int(cfg.udp_port_base)};",
        "  udp_port_range = 10;",
        '  ignore_volume_control = "yes";',
        "};",
        "sessioncontrol = {",
        '  allow_session_interruption = "yes";',
        "  session_timeout = 60;",
        "  active_state_timeout = 10.0;",
        "};",
        "metadata = {",
        '  enabled = "yes";',
        '  include_cover_art = "no";',
        "};",
        "mqtt = {",
        '  enabled = "yes";',
        f"  hostname = {q(mqtt_host)};",
        f"  port = {int(creds.get('port', 1883))};",
    ]
    if creds.get("username"):
        lines.append(f"  username = {q(creds['username'])};")
        lines.append(f"  password = {q(creds.get('password', ''))};")
    lines += [
        f"  topic = {q(SPS)};",
        '  publish_parsed = "yes";',
        '  publish_raw = "no";',
        '  publish_cover = "no";',
        '  enable_remote = "yes";',
        "};",
    ]
    return "\n".join(lines) + "\n"


async def run_shairport(conf: str) -> None:
    SPS_CONF.write_text(conf)
    SPS_CONF.chmod(0o600)
    backoff = 2
    while True:
        started = time.time()
        proc = await asyncio.create_subprocess_exec(
            SPS_BIN, "-v", "-c", str(SPS_CONF), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
        LOG.info("shairport-sync spuštěn (pid %s)", proc.pid)
        assert proc.stdout
        async for line in proc.stdout:
            LOG.info("shairport: %s", line.decode(errors="replace").rstrip())
        code = await proc.wait()
        backoff = 2 if time.time() - started > 120 else min(backoff * 2, 60)
        LOG.warning("shairport-sync skončil (kód %s), nový start za %s s", code, backoff)
        await asyncio.sleep(backoff)


async def mdns_self_check(cfg: Config, gw: "Gateway", delay: float = 12) -> None:
    """Po startu ověří přes avahi-browse, jestli se „Party“ v síti ohlašuje (a co dalšího je vidět)."""
    await asyncio.sleep(delay)
    try:
        proc = await asyncio.create_subprocess_exec(
            "avahi-browse", "-rpt", "_raop._tcp", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
        out, _ = await asyncio.wait_for(proc.communicate(), 30)
    except (OSError, asyncio.TimeoutError) as err:
        LOG.warning("mDNS kontrola: avahi-browse nešel spustit (%s)", err)
        return
    text = out.decode("utf-8", errors="replace")
    services = m.parse_avahi_browse(text)
    if not services and text.strip():
        LOG.warning("mDNS kontrola: avahi-browse hlásí: %s", text.strip()[:300])
    names = sorted({f"{s['name'].split('@', 1)[-1]} ({s['address']})" for s in services})
    LOG.info("mDNS kontrola: AirPlay (_raop._tcp) v síti: %s", ", ".join(names) or "nic")
    ours = [s for s in services if s["name"].split("@", 1)[-1] == cfg.party_name]
    if ours:
        LOG.info("mDNS kontrola: „%s“ se ohlašuje na %s:%s ✓", cfg.party_name, ours[0]["address"], ours[0]["port"])
        gw.store.last_event = f"AirPlay „{cfg.party_name}“ se ohlašuje v síti"
    else:
        LOG.warning("mDNS kontrola: „%s“ se v síti NEOHLAŠUJE", cfg.party_name)
        gw.store.last_event = f"Chyba: AirPlay „{cfg.party_name}“ se v síti neohlašuje (viz log)"
    gw.publish_state()


async def player_refresher(gw: "Gateway") -> None:
    """Seznam přehrávačů MA pro výběr v HA: hned po startu a pak každé 2 minuty."""
    await asyncio.sleep(3)
    while True:
        await gw.refresh_players()
        await asyncio.sleep(120)


def resolve_host(host: str) -> str:
    try:
        return socket.getaddrinfo(host, None, socket.AF_INET)[0][4][0]
    except OSError:
        LOG.warning("MQTT host %s nejde přeložit, používám 127.0.0.1", host)
        return "127.0.0.1"


# ---------------------------------------------------------------- start


async def pump(gw: Gateway, bus: Bus) -> None:
    while True:
        topic, raw = await bus.queue.get()
        payload = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
        try:
            if topic == "__connected__":
                gw.publish_discovery()
            elif topic.startswith(f"{SPS}/"):
                sub = topic[len(SPS) + 1:]
                if sub != "remote":
                    gw.on_airplay(sub, payload)
            elif topic.startswith(f"{ROOT}/cmd/"):
                await gw.on_command(topic[len(ROOT) + 5:].split("/"), payload)
        except Exception:  # noqa: BLE001 – jedna špatná zpráva nesmí zastavit gateway
            LOG.exception("Chyba při zpracování %s", topic)


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = Config.load(DATA / "options.json")
    store = Store(DATA / "state.json", cfg)
    if cfg.party_name not in store.own_names:
        store.own_names.append(cfg.party_name)
        store.save()
    loop = asyncio.get_running_loop()
    async with aiohttp.ClientSession(headers={"User-Agent": f"party-gateway/{VERSION}"}) as session:
        ha = HomeAssistant(session)
        gw = Gateway(cfg, store, ha, Resolver(session, cfg))
        creds = await ha.mqtt_credentials()
        mqtt_host = resolve_host(creds["host"])
        bus = Bus(loop, {**creds, "host": mqtt_host})
        gw.bus = bus
        bus.start()

        runner = web.AppRunner(build_web(gw))
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", cfg.web_port).start()
        LOG.info("Party Gateway %s: web na portu %s, AirPlay „%s“ na portu %s, cíl %s",
                 VERSION, cfg.web_port, cfg.party_name, cfg.airplay_port, store.target)

        stop = asyncio.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        tasks = [
            asyncio.create_task(pump(gw, bus)),
            asyncio.create_task(run_shairport(render_shairport_conf(cfg, mqtt_host, creds))),
            asyncio.create_task(mdns_self_check(cfg, gw)),
            asyncio.create_task(player_refresher(gw)),
        ]
        await stop.wait()
        for t in tasks:
            t.cancel()
        bus.stop()
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
