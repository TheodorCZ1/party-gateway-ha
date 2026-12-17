#!/usr/bin/env python3
"""Party Gateway – hosté posílají skladby ze svých aplikací do fronty Music Assistanta.

Kanály:
* AirPlay přijímač (shairport-sync, bez zvuku): zachytí název a interpreta skladby, kterou host
  pustil z jakékoli aplikace na iPhonu / iPadu / Macu, a pak mu přehrávání pozastaví.
* Webová stránka: odkaz z libovolné služby nebo hledání v Apple Music.

Skladba se dohledá v katalogu Apple Music a HA akcí music_assistant.play_media (enqueue: add)
se zařadí na konec fronty vybraného přehrávače. Gateway si vede záznam každého požadavku
(kdo, z jakého zařízení a zdroje, kdy, s jakým výsledkem) a páruje ho se skutečnou frontou
Music Assistanta (music_assistant.get_queue). Z toho vzniká TV dashboard na /tv.
"""

from __future__ import annotations

import asyncio
import html
import io
import json
import logging
import os
import secrets
import signal
import socket
import threading
import time
from dataclasses import asdict, dataclass, fields
from pathlib import Path

import aiohttp
from aiohttp import web
import paho.mqtt.client as mqtt

import sys

sys.path.insert(0, str(Path(__file__).parent / "vendor"))

import matching as m  # noqa: E402

VERSION = "0.4.2"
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
REPLAY_WINDOW = 8  # s: opakovaná metadata stejné skladby ze stejného zařízení = tentýž pokus
ACTIVE_WINDOW = 30 * 60  # s: host je „připojený“, když byl aktivní v posledních 30 min
QUEUE_LIMIT = 40  # kolik položek fronty od právě hrající se načítá
STEP = 1.0  # s: krok čekání na start přehrávání (v testech se zkracuje)
NEW_SONG_MAX = 6.0  # s: skladba rozehraná déle při připojení přes AirPlay se nebere jako přání hosta
SPS_PIPE = Path(os.environ.get("PG_SHAIRPORT_PIPE", "/tmp/shairport-sync-metadata"))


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


def _from_dict(cls, data: dict):
    """Dataclass ze slovníku; neznámé klíče (starší / novější verze stavu) přeskočí."""
    names = {f.name for f in fields(cls)}
    return cls(**{k: v for k, v in data.items() if k in names})


@dataclass
class Guest:
    gid: str
    name: str  # název zařízení (AirPlay, z mDNS) nebo jméno zadané na webu
    source: str  # kanál: AirPlay / Web
    device: str = ""  # iPhone / iPad / Mac / Android …
    count: int = 0
    allowed: bool = True
    last_request: str = ""
    last_at: float = 0.0
    last_seen: float = 0.0
    ip: str = ""
    person: str = ""  # jméno zadané na webu


@dataclass
class Request:
    """Jeden požadavek hosta – i odmítnutý, aby bylo vidět proč."""

    rid: str
    gid: str
    title: str
    artist: str = ""
    album: str = ""
    artwork: str = ""
    apple_id: str | None = None
    source: str = ""  # Apple Music / Spotify / YouTube Music / AirPlay / Hledání …
    at: float = 0.0
    status: str = "queued"  # queued / playing / played / removed / rejected / failed
    reason: str = ""
    qid: str = ""  # queue_item_id v Music Assistantu
    code: str = ""  # proč nepřidáno: duplicate / limit / paused / blocked / failed

    @property
    def uri(self) -> str:
        return f"apple_music://track/{self.apple_id}" if self.apple_id else ""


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
        self.target = DEFAULT_TARGET  # hlavní reproduktor (jeho fronta), ostatní jsou k němu připojené
        self.targets: list[str] = []  # vybrané reproduktory; prázdné = ještě nenastaveno (převezme skupinu z MA)
        self.cooldown = cfg.cooldown_seconds
        self.max_per_guest = cfg.max_requests_per_guest
        self.total = 0
        self.last_request = ""
        self.last_event = ""
        self.guests: dict[str, Guest] = {}
        self.requests: list[Request] = []
        self.events: list[dict] = []
        self.aliases: dict[str, str] = {}  # další gid stejného zařízení → hlavní gid
        self.own_names: list[str] = ["🎉 Party"]
        if path.exists():
            try:
                raw = json.loads(path.read_text())
                self.enabled = raw.get("enabled", True)
                self.target = raw.get("target", self.target)
                self.targets = list(raw.get("targets", []))
                self.cooldown = int(raw.get("cooldown", self.cooldown))
                self.autoplay = raw.get("autoplay", True)
                self.own_names = list(dict.fromkeys(["🎉 Party", *raw.get("own_names", [])]))
                self.max_per_guest = int(raw.get("max_per_guest", self.max_per_guest))
                self.total = int(raw.get("total", 0))
                self.last_request = raw.get("last_request", "")
                self.guests = {g["gid"]: _from_dict(Guest, g) for g in raw.get("guests", [])}
                self.requests = [_from_dict(Request, r) for r in raw.get("requests", [])][-300:]
                self.events = list(raw.get("events", []))[-50:]
                self.aliases = dict(raw.get("aliases", {}))
            except (ValueError, TypeError, KeyError) as err:
                LOG.warning("Stav se nepodařilo načíst (%s), začínám načisto", err)

    def save(self) -> None:
        data = {
            "enabled": self.enabled,
            "target": self.target,
            "targets": self.targets,
            "cooldown": self.cooldown,
            "autoplay": self.autoplay,
            "own_names": self.own_names,
            "max_per_guest": self.max_per_guest,
            "total": self.total,
            "last_request": self.last_request,
            "guests": [asdict(g) for g in self.guests.values()],
            "requests": [asdict(r) for r in self.requests[-300:]],
            "events": self.events[-50:],
            "aliases": self.aliases,
        }
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1))
        tmp.replace(self.path)


# ---------------------------------------------------------------- Home Assistant a hledání


class HomeAssistant:
    def __init__(self, session: aiohttp.ClientSession):
        self.session = session
        self.headers = {"Authorization": f"Bearer {TOKEN}"}
        self.last_error = ""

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
                self.last_error = (await r.text())[:300]
                LOG.warning("%s.%s selhalo: HA %s %s", domain, service, r.status, self.last_error)
            return r.status == 200

    async def get_queue(self, entity_id: str, limit: int = 0, offset: int = 0) -> dict | None:
        """music_assistant.get_queue s odpovědí: stav fronty a (s limitem) její položky."""
        data = {"entity_id": entity_id, "limit": limit, "offset": offset}
        async with self.session.post(
            f"{SUP}/core/api/services/music_assistant/get_queue?return_response",
            headers=self.headers, json=data, timeout=HTTP_TIMEOUT,
        ) as r:
            if r.status != 200:
                LOG.debug("get_queue %s: HA %s", entity_id, r.status)
                return None
            body = await r.json()
        return (body.get("service_response") or {}).get(entity_id)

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

    async def from_metadata(self, title: str, artist: str, album: str = "") -> Track | None:
        """Skladba z AirPlay metadat (název + interpret, případně album) → nejlépe odpovídající skladba v katalogu."""
        terms = [f"{artist} {title}".strip(), title]
        if album:
            terms.append(f"{album} {title}")  # klasika: interpret v telefonu = skladatel, v katalogu = orchestr
        for term in dict.fromkeys(t for t in terms if t):
            try:
                results = await self.search(term, 10)
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as err:
                LOG.warning("Hledání v Apple Music selhalo: %s", err)
                return None
            dicts = [asdict(t) for t in results]
            best = m.best_match(dicts, title, artist) or (m.album_match(dicts, title, album) if album else None)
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


STATUS_TEXT = {
    "queued": "Ve frontě",
    "playing": "Hraje",
    "played": "Odehráno",
    "skipped": "Přeskočeno",
    "removed": "Odebráno z fronty",
    "rejected": "Nepřidáno",
    "failed": "Chyba",
    "waiting": "Čeká",
}
REJECT_TEXT = {
    "duplicate": "Už ve frontě",
    "limit": "Limit",
    "paused": "Pozastaveno",
    "blocked": "Zablokováno",
}
OPEN = ("queued", "playing")
ACTIVE = ("queued", "playing", "waiting", "pending")


class Gateway:
    def __init__(self, cfg: Config, store: Store, ha: HomeAssistant, resolver: Resolver):
        self.cfg = cfg
        self.store = store
        self.ha = ha
        self.resolver = resolver
        self.bus: Bus | None = None
        self.lock = asyncio.Lock()  # zařazování jednoho požadavku po druhém
        self.qlock = asyncio.Lock()  # čtení fronty
        # AirPlay relace
        self.ap: dict[str, str] = {}
        self.ap_last: dict[tuple, float] = {}  # (relace, skladba) → kdy naposledy zachycena
        self.ap_task: asyncio.Task | None = None
        self.ap_hello: set[str] = set()  # relace, kterým už TV ukázala „připojeno“
        self.captures: asyncio.Queue = asyncio.Queue()  # zachycené skladby ke zpracování (nikdy se neruší)
        self.players: dict[str, str] = {}  # entity_id → popisek (dostupné přehrávače MA)
        self.speaker_switches: set[str] = set()  # entity_id, pro které je v HA přepínač
        self.names: dict[str, str] = {}  # IP → jméno zařízení z mDNS
        self.lookup_ctx: dict[str, dict[str, tuple[str, float]]] = {}  # gid → id skladby → (zdroj, čas)
        # fronta Music Assistanta
        self.snap: dict = {}
        self.snap_changed = asyncio.Event()
        self.tv_seen = 0.0

    # -------- hosté

    def _resolve_gid(self, gid: str, ip: str) -> str:
        """Jeden telefon = jeden host, i když posílá přes AirPlay i přes web (podle IP)."""
        gid = self.store.aliases.get(gid, gid)
        if gid not in self.store.guests and ip:
            now = time.time()
            same = [g for g in self.store.guests.values() if g.ip == ip and now - g.last_seen < 6 * 3600]
            if same:
                self.store.aliases[gid] = same[0].gid
                gid = same[0].gid
        return gid

    def guest(self, gid: str, *, channel: str, ip: str = "", person: str = "", device_name: str = "",
              device: str = "") -> Guest:
        gid = self._resolve_gid(gid, ip)
        g = self.store.guests.get(gid)
        created = g is None
        if g is None:
            g = Guest(gid=gid, name=device_name or person or "Host", source=channel)
            self.store.guests[gid] = g
        changed = created
        if channel not in g.source.split(" + "):
            g.source = f"{g.source} + {channel}"
            changed = True
        if person and person != g.person:
            g.person = person
            changed = True
        if device_name and device_name != g.name:
            g.name = device_name
            changed = True
        elif not device_name and person and g.name in ("Host", ""):
            g.name = person
            changed = True
        if device and not g.device:
            g.device = device
        if ip:
            g.ip = ip
        g.last_seen = time.time()
        if changed:
            self.store.save()
            self.publish_guest_discovery(g)
        return g

    def label(self, g: Guest) -> str:
        if g.person and g.person.lower() not in g.name.lower():
            return f"{g.person} · {g.name}"
        return g.name

    def event(self, ok: bool | None, text: str) -> None:
        self.store.events.append({"at": time.time(), "ok": ok, "text": text})
        self.store.events = self.store.events[-50:]
        self.store.last_event = ("✅ " if ok else "⛔ " if ok is False else "") + text
        LOG.info("%s", self.store.last_event)

    # -------- požadavky

    async def submit(self, guest: Guest, track: Track, source: str) -> tuple[bool, str, Request | None]:
        """Požadavek hosta: hned do fronty, nebo počká na odstup mezi skladbami hosta."""
        async with self.lock:
            own = self.own_active(guest.gid, track)
            if own is not None:
                # host pustil znovu svoji skladbu (obnovení po pauze, opakované spuštění) → nic nového
                msg = f"{track.label()} už máš ve frontě." if own.status != "playing" else f"{track.label()} právě hraje."
                LOG.info("%s: %s (bez nového záznamu)", self.label(guest), msg)
                return False, msg, None
            req = Request(
                rid=secrets.token_hex(5), gid=guest.gid, title=track.title, artist=track.artist,
                album=track.album, artwork=m.big_artwork(track.artwork), apple_id=track.id,
                source=source, at=time.time(), status="pending",
            )
            self.store.requests.append(req)
            self.store.requests = self.store.requests[-300:]
            ok, msg = await self._admit(guest, track, req)
            self._finish(guest, req, ok, msg)
            return ok, msg, req

    def _finish(self, guest: Guest, req: Request, ok: bool, msg: str) -> None:
        if not ok:
            req.status = "failed" if req.code == "failed" else "rejected"
            label = f"{req.artist} – {req.title}" if req.artist else req.title
            reason = msg.replace(label, "", 1).strip()
            req.reason = (reason[:1].upper() + reason[1:]) if reason else msg
        self.event(ok, f"{self.label(guest)}: {msg}")
        self.store.save()
        self.publish_state()
        self.snap_changed.set()

    def own_active(self, gid: str, track: Track) -> Request | None:
        """Stejná skladba od stejného hosta, která ještě čeká, je ve frontě nebo hraje."""
        uri = f"apple_music://track/{track.id}" if track.id else ""
        for r in reversed(self.store.requests):
            if r.gid == gid and r.status in ACTIVE and m.same_track(r.uri, uri, r.title, r.artist,
                                                                    track.title, track.artist):
                return r
        return None

    def waiting_of(self, gid: str) -> list[Request]:
        return [r for r in self.store.requests if r.gid == gid and r.status == "waiting"]

    def cooldown_left(self, guest: Guest) -> float:
        return self.store.cooldown - (time.time() - guest.last_at) if guest.last_at else 0.0

    async def _admit(self, guest: Guest, track: Track, req: Request) -> tuple[bool, str]:
        if not self.store.enabled:
            req.code = "paused"
            return False, "Party je teď pozastavená."
        if not guest.allowed:
            req.code = "blocked"
            return False, "Přidávání skladeb máš vypnuté."
        await self.refresh_queue()
        dup = self.find_upcoming(req)
        if dup is not None:
            req.code = "duplicate"
            pos, playing = dup
            where = "právě hraje" if playing else (f"už je ve frontě (#{pos})" if pos else "už je ve frontě")
            return False, f"{track.label()} {where}."
        waiting = [r for r in self.waiting_of(guest.gid) if r is not req]
        if guest.count + len(waiting) >= self.store.max_per_guest:
            req.code = "limit"
            return False, f"Vyčerpal(a) jsi limit {self.store.max_per_guest} skladeb na hosta."
        wait = self.cooldown_left(guest)
        if waiting or wait > 0:
            # nepropadne: přidá se sama, až uplyne odstup (a před ní čekající skladby hosta)
            req.status = "waiting"
            eta = int(max(wait, 0) + self.store.cooldown * len(waiting)) + 1
            req.reason = f"Přidá se za {eta} s"
            return True, f"{track.label()} se přidá za {eta} s (odstup mezi skladbami)."
        return await self._enqueue(guest, track, req)

    async def _enqueue(self, guest: Guest, track: Track, req: Request) -> tuple[bool, str]:
        before = self.snap.get("total", 0) if self.snap.get("ok") else None
        ok, err = await self.ha.enqueue(self.store.target, track)
        if not ok:
            req.code = "failed"
            return False, "Skladbu se nepodařilo zařadit do fronty."
        req.status = "queued"
        req.reason = ""
        await self._attach_queue_item(req, before)
        guest.count += 1
        guest.last_at = time.time()
        guest.last_request = track.label()
        self.store.total += 1
        self.store.last_request = f"{track.label()} ({self.label(guest)})"
        self.publish_guest_state(guest)
        await self.refresh_queue()
        started = await self._autoplay(req)
        pos = self.position_of(req)
        now_playing = (self.snap.get("playing") or {}).get("id")
        if started and req.qid and now_playing == req.qid:
            tail = " a pouštím ji"
        elif pos:
            tail = f" · ve frontě #{pos}" + (" (spouštím frontu)" if started else "")
        else:
            tail = ""
        return True, f"Zařazeno: {track.label()}{tail}"

    async def release_waiting(self) -> None:
        """Čekající skladby, kterým uplynul odstup, zařadí do fronty (nejstarší první)."""
        if not self.store.enabled:
            return
        done: set[str] = set()
        for req in [r for r in self.store.requests if r.status == "waiting"]:
            guest = self.store.guests.get(req.gid)
            if guest is None:
                req.status, req.code, req.reason = "rejected", "blocked", "Host byl odebrán"
                continue
            if req.gid in done or self.cooldown_left(guest) > 0:
                continue
            done.add(req.gid)
            async with self.lock:
                if req.status != "waiting":
                    continue
                track = Track(req.apple_id, req.title, req.artist, req.album, req.artwork)
                if not guest.allowed:
                    req.code = "blocked"
                    ok, msg = False, "Přidávání skladeb máš vypnuté."
                else:
                    await self.refresh_queue()
                    req.status = "pending"
                    dup = self.find_upcoming(req)
                    if dup is not None:
                        req.code = "duplicate"
                        ok, msg = False, f"{track.label()} mezitím přidal někdo jiný."
                    else:
                        ok, msg = await self._enqueue(guest, track, req)
                self._finish(guest, req, ok, msg)

    async def _attach_queue_item(self, req: Request, before: int | None) -> None:
        """Najde položku, kterou MA právě přidal na konec fronty, a spáruje ji s požadavkem."""
        if before is None:
            return
        for _ in range(4):
            try:
                info = await self.ha.get_queue(self.store.target, 0)
                total = int((info or {}).get("items") or 0)
                if total > before:
                    got = await self.ha.get_queue(self.store.target, min(total - before, 20), before)
                    new = [m.queue_item_view(i) for i in (got or {}).get("queue_items") or []]
                    mine = [v for v in new if m.same_track(v["uri"], req.uri, v["title"], v["artist"],
                                                           req.title, req.artist)]
                    pick = (mine or new)[-1:] if (mine or new) else []
                    if pick:
                        req.qid = pick[0]["id"]
                        if pick[0]["image"] and not req.artwork:
                            req.artwork = pick[0]["image"]
                        return
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as err:
                LOG.debug("Párování s frontou: %s", err)
            await asyncio.sleep(0.7 * STEP)

    def find_upcoming(self, req: Request) -> tuple[int, bool] | None:
        """(pozice, hraje?) když stejná skladba ještě čeká ve frontě nebo právě hraje."""
        snap = self.snap
        if snap.get("ok"):
            if snap.get("playing") and self._same(snap["playing"], req):
                return 0, True
            for i, it in enumerate(snap.get("upcoming", []), 1):
                if self._same(it, req):
                    return i, False
        # ještě nespárované čerstvé požadavky
        now = time.time()
        for r in self.store.requests:
            if r is req:
                continue
            fresh_unpaired = r.status == "queued" and not r.qid and now - r.at < 120
            if (fresh_unpaired or r.status == "waiting") and m.same_track(
                    r.uri, req.uri, r.title, r.artist, req.title, req.artist):
                return 0, False
        return None

    @staticmethod
    def _same(item: dict, req: Request) -> bool:
        return m.same_track(item.get("uri", ""), req.uri, item.get("title", ""), item.get("artist", ""),
                            req.title, req.artist)

    def position_of(self, req: Request) -> int:
        for i, it in enumerate(self.snap.get("upcoming", []), 1):
            if req.qid and it["id"] == req.qid:
                return i
        return 0

    async def _autoplay(self, req: Request) -> bool:
        """Když cílový reproduktor nehraje (a host ho nepozastavil), spustí frontu od první nové skladby."""
        if not self.store.autoplay:
            return False
        snap = self.snap
        state = snap.get("state", "unknown")
        if state not in NOT_STARTED:
            return False
        target = self.store.target
        current = snap.get("current")
        current_req = self.request_by_qid(current["id"]) if current else None
        fresh = current is None or (current_req is not None and current_req.status == "queued")
        # Zastavená fronta stojí na poslední odehrané skladbě: „play“ by ji pustil znovu
        # (nebo celou frontu od začátku), proto se posune na další položku.
        service = "media_play" if fresh else "media_next_track"
        LOG.info("Spouštím přehrávání na %s (stav %s, %s)", target, state, service)
        await self.ha.call("media_player", service, {"entity_id": target})
        for _ in range(8):
            await asyncio.sleep(STEP)
            st = await self.ha.state(target)
            if st and st.get("state") == "playing":
                pos = (st.get("attributes") or {}).get("media_position") or 0
                if fresh and pos > 5:
                    # MA si u skladby pamatuje dřívější pozici a navázal by uprostřed; nová skladba hraje od začátku
                    LOG.info("Přehrávání začalo v %s s, vracím na začátek", pos)
                    await self.ha.call("media_player", "media_seek", {"entity_id": target, "seek_position": 0})
                await self.refresh_queue()
                return True
        if service == "media_next_track":
            LOG.info("Další skladba nezačala, zkouším media_play")
            await self.ha.call("media_player", "media_play", {"entity_id": target})
            await asyncio.sleep(2 * STEP)
        await self.refresh_queue()
        return self.snap.get("state") == "playing"

    def request_by_qid(self, qid: str) -> Request | None:
        if not qid:
            return None
        for r in reversed(self.store.requests):
            if r.qid == qid:
                return r
        return None

    # -------- fronta Music Assistanta

    async def refresh_queue(self) -> None:
        async with self.qlock:
            try:
                snap = await self._read_queue()
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, KeyError) as err:
                LOG.debug("Fronta MA nejde načíst: %s", err)
                snap = {"ok": False, "error": str(err)}
            prev = self.snap
            self.snap = snap
            if snap.get("ok"):
                if self._apply_snapshot(snap, prev):
                    self.store.save()

    async def _read_queue(self) -> dict:
        target = self.store.target
        st = await self.ha.state(target) or {}
        state = st.get("state", "unknown")
        info = await self.ha.get_queue(target, 0)
        snap = {"ok": True, "target": target, "state": state, "fetched": time.time(), "total": 0,
                "current": None, "playing": None, "upcoming": [], "more": 0, "elapsed": 0}
        if info is None:
            if state in ("unavailable",):
                return {"ok": False, "error": "Přehrávač je nedostupný.", "state": state}
            return snap  # bez aktivní fronty
        total = int(info.get("items") or 0)
        ci = info.get("current_index")
        offset = max(0, int(ci or 0))
        items: list[dict] = []
        if total and offset < total:
            got = await self.ha.get_queue(target, QUEUE_LIMIT, offset)
            if got and got.get("current_index") not in (None, ci):
                # mezitím se posunula další skladba
                ci = got.get("current_index")
                offset = max(0, int(ci or 0))
                got = await self.ha.get_queue(target, QUEUE_LIMIT, offset)
            items = [m.queue_item_view(i) for i in (got or {}).get("queue_items") or []]
        snap.update(total=total, elapsed=int(info.get("elapsed_time") or 0), queue_id=info.get("queue_id", ""),
                    more=max(0, total - offset - len(items)))
        current = items[0] if (ci is not None and items) else None
        rest = items[1:] if current else items
        snap["current"] = current
        if current and state in ("playing", "paused", "buffering"):
            snap["playing"] = current
            snap["upcoming"] = rest
        elif current:
            # stojí: aktuální položka je „další“, jen pokud ještě nehrála (nově zařazená)
            req = self.request_by_qid(current["id"])
            snap["upcoming"] = ([current] if req and req.status == "queued" else []) + rest
        else:
            snap["upcoming"] = rest
        snap["window"] = [it["id"] for it in items]
        return snap

    def _apply_snapshot(self, snap: dict, prev: dict) -> bool:
        """Stavy požadavků podle skutečné fronty. Vrací True, když se něco změnilo."""
        changed = False
        window = set(snap.get("window", []))
        playing_id = snap["playing"]["id"] if snap.get("playing") else ""
        current_id = snap["current"]["id"] if snap.get("current") else ""
        upcoming = {it["id"] for it in snap.get("upcoming", [])}
        shrunk = prev.get("ok") and snap.get("total", 0) < prev.get("total", 0)
        truncated = snap.get("more", 0) > 0
        now = time.time()
        # dodatečné spárování požadavků bez položky fronty (podle skladby)
        mapped = {r.qid for r in self.store.requests if r.qid}
        visible = ([snap["playing"]] if snap.get("playing") else []) + snap.get("upcoming", [])
        for it in visible:
            if it["id"] in mapped:
                continue
            for r in self.store.requests:
                if r.status == "queued" and not r.qid and now - r.at < 600 and self._same(it, r):
                    r.qid = it["id"]
                    mapped.add(r.qid)
                    changed = True
                    break
        for r in self.store.requests:
            if r.status not in OPEN or not r.qid:
                continue
            old = r.status
            if r.qid == playing_id:
                r.status = "playing"
            elif r.qid in upcoming:
                r.status = "queued"
            elif r.qid == current_id:
                # fronta stojí na položce, která už hrála
                r.status = "played" if old == "playing" else old
            elif r.qid in window or (truncated and old == "queued"):
                pass
            else:
                r.status = "played" if old == "playing" else ("removed" if shrunk else "skipped")
            if r.status != old:
                changed = True
                if r.status == "playing":
                    g = self.store.guests.get(r.gid)
                    self.event(None, f"▶ Hraje {r.artist + ' – ' if r.artist else ''}{r.title}"
                                     f" (přidal(a) {self.label(g) if g else 'host'})")
        return changed

    # -------- přehrávače Music Assistanta

    async def refresh_players(self) -> None:
        """Přehrávače MA v HA (atribut mass_player_type) → přepínače reproduktorů; hlídá i skupinu."""
        try:
            states = await self.ha.states()
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as err:
            LOG.warning("Seznam přehrávačů se nepodařilo načíst: %s", err)
            return
        # vlastní přijímač (i pod dřívějšími jmény) není reproduktor
        found = m.ma_players(states, exclude_names=set(self.store.own_names) | {self.cfg.party_name})
        if not found:
            return
        by_id = {st["entity_id"]: st for st in states}
        if not self.store.targets:
            # první start s více reproduktory: převzít skupinu, kterou už má hlavní reproduktor v MA
            leader = self.store.target if self.store.target in found else (
                DEFAULT_TARGET if DEFAULT_TARGET in found else next(iter(found)))
            members = (by_id.get(leader, {}).get("attributes") or {}).get("group_members") or []
            first = members[0] if members and members[0] in found else leader
            self.store.target = first
            self.store.targets = [first] + [e for e in members if e != first and e in found]
            self.store.save()
            LOG.info("Reproduktory převzaty z MA: %s", ", ".join(self.store.targets))
        # přepínač i pro vybraný reproduktor, který je zrovna vypnutý (vrátí se do skupiny, až naběhne)
        labels = dict(found)
        for e in self.store.targets:
            if e not in labels and e in by_id:
                labels[e] = (by_id[e].get("attributes") or {}).get("friendly_name", e)
        if labels != self.players:
            self.players = labels
            LOG.info("Přehrávače MA: %s", ", ".join(labels.values()))
            if self.bus:
                self.publish_speakers()
        await self.reconcile_group(by_id)
        self.publish_state()

    async def reconcile_group(self, by_id: dict | None = None) -> None:
        """Vybrané a dostupné reproduktory, které vypadly ze skupiny (vypnutý a zapnutý), připojí zpět."""
        if len(self.store.targets) < 2:
            return
        if by_id is None:
            by_id = {st["entity_id"]: st for st in await self.ha.states()}
        leader = by_id.get(self.store.target) or {}
        members = (leader.get("attributes") or {}).get("group_members") or []
        missing = [e for e in self.store.targets if e != self.store.target and e not in members
                   and (by_id.get(e) or {}).get("state") not in (None, "unavailable", "unknown")]
        if missing or leader.get("state") in (None, "unavailable", "unknown"):
            await self.apply_speakers(list(self.store.targets), quiet=True)

    async def apply_speakers(self, wanted: list[str], quiet: bool = False) -> bool:
        """Spojí vybrané reproduktory v MA do skupiny (media_player.join); fronta je na hlavním."""
        states = {st["entity_id"]: st for st in await self.ha.states()}

        def attrs(e: str) -> dict:
            return (states.get(e) or {}).get("attributes") or {}

        def usable(e: str) -> bool:
            return (states.get(e) or {}).get("state") not in (None, "unavailable", "unknown")

        avail = [e for e in wanted if usable(e)]
        if not avail:
            self.store.targets = wanted
            self.store.save()
            if not quiet:
                self.event(False, "Vybrané reproduktory teď nejsou dostupné")
            return False
        old = self.store.target
        leader = old if old in avail else avail[0]
        if leader != old and usable(old):
            # hlavní reproduktor se mění → fronta (i rozehraná skladba) se přesune na nový
            playing = (states.get(old) or {}).get("state") == "playing"
            if leader in (attrs(old).get("group_members") or []):
                await self.ha.call("media_player", "unjoin", {"entity_id": leader})
            info = await self.ha.get_queue(old, 0)
            if info and int(info.get("items") or 0):
                await self.ha.call("music_assistant", "transfer_queue",
                                   {"entity_id": leader, "source_player": old, "auto_play": playing})
            for e in attrs(old).get("group_members") or []:
                if e != old and e not in avail:
                    await self.ha.call("media_player", "unjoin", {"entity_id": e})
            if old not in avail:
                await self.ha.call("media_player", "unjoin", {"entity_id": old})
            states = {st["entity_id"]: st for st in await self.ha.states()}
        current = [e for e in attrs(leader).get("group_members") or [] if e != leader]
        for e in current:
            if e not in avail:
                await self.ha.call("media_player", "unjoin", {"entity_id": e})
        failed: list[str] = []
        to_join = [e for e in avail if e != leader and e not in current]
        if to_join:
            await self.ha.call("media_player", "join", {"entity_id": leader, "group_members": to_join})
            # MA nespojitelný reproduktor (jiný typ, např. Chromecast k AirPlay) tiše vynechá → ověřit
            joined: list[str] = []
            for _ in range(6):
                await asyncio.sleep(0.5 * STEP)
                st = await self.ha.state(leader) or {}
                joined = (st.get("attributes") or {}).get("group_members") or []
                if all(e in joined for e in to_join):
                    break
            failed = [e for e in to_join if e not in joined]
        self.store.target = leader
        self.store.targets = [e for e in wanted if e not in failed]
        self.store.save()
        self.snap = {}
        self.snap_changed.set()
        self.publish_speaker_states()
        names = " + ".join(self.players.get(e, e) for e in self.store.targets)
        if failed:
            bad = ", ".join(self.players.get(e, e) for e in failed)
            self.event(False, f"{bad} nejde spojit s {self.players.get(leader, leader)} "
                              f"(Music Assistant spojí jen reproduktory stejného typu, např. AirPlay)")
        elif not quiet:
            self.event(None, f"🔊 Hraje do: {names}")
        return not failed

    def speaker_key(self, entity_id: str) -> str:
        return "speaker_" + m.slug(entity_id.split(".", 1)[-1], 60)

    def publish_speakers(self) -> None:
        """Přepínač „Reproduktor …“ pro každý přehrávač MA (výběr více reproduktorů)."""
        if not self.bus:
            return
        # starý výběr jednoho přehrávače (do 0.3.2) zmizí
        self.bus.publish(f"{DISC}/select/{ROOT}/target/config", "", retain=True)
        for e in self.speaker_switches - set(self.players):
            self.bus.publish(f"{DISC}/switch/{ROOT}/{self.speaker_key(e)}/config", "", retain=True)
        for e, label in self.players.items():
            key = self.speaker_key(e)
            self._entity("switch", key, f"Reproduktor {label}", self.device, f"{ROOT}_{key}",
                         state_topic=f"{ROOT}/state/{key}", command_topic=f"{ROOT}/cmd/speaker/{e}",
                         icon="mdi:speaker")
        self.speaker_switches = set(self.players)
        self.publish_speaker_states()

    def publish_speaker_states(self) -> None:
        if not self.bus:
            return
        for e in self.players:
            self.bus.publish(f"{ROOT}/state/{self.speaker_key(e)}", "ON" if e in self.store.targets else "OFF",
                             retain=True)

    def target_label(self) -> str:
        targets = self.store.targets or [self.store.target]
        return " + ".join(self.players.get(e, e) for e in targets)

    @staticmethod
    def guest_ip(ip: str) -> str:
        """IP hosta, nebo "" když požadavek přišel ze samotného HA (ingress, proxy, Docker síť)."""
        if not ip or ip == HOST_IP or ip.startswith(("127.", "172.30.", "::1")):
            return ""
        return ip

    async def lookup_name(self, ip: str) -> str:
        """Jméno zařízení podle IP přes mDNS (např. Theodors-iPhone.local → Theodors iPhone)."""
        if not self.guest_ip(ip):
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

    def on_airplay(self, sub: str, value: str) -> None:
        """Události z metadatové roury shairport-sync (ve stejném pořadí, v jakém je posílá)."""
        value = value.strip()
        now = time.time()
        if sub in ("client_ip", "client_device_id"):
            old = self.ap.get(sub)
            if old != value:
                if old:
                    LOG.info("AirPlay: nové zařízení (%s %s → %s)", sub, old, value)
                # nová relace: dosavadní skladba patří předchozímu zařízení
                keep = {k: v for k, v in self.ap.items() if k in ("client_ip", "client_device_id",
                                                                    "client_model", "client_name")}
                self.ap = keep
                self.ap["session_at"] = str(now)
                self.ap["first"] = "1"
            self.ap[sub] = value
        elif sub in ("client_model", "client_name", "user_agent"):
            self.ap[sub] = value
        elif sub == "active_start":
            self.ap["first"] = "1"  # první skladba relace = ta, která hrála už před připojením
            LOG.info("AirPlay: připojeno %s (%s)", self.ap.get("client_name") or self.ap.get("client_ip", "?"),
                     self.ap.get("client_model", ""))
        elif sub == "active_end":
            LOG.info("AirPlay: odpojeno %s", self.ap.get("client_ip", "?"))
            if self.ap_task:
                self.ap_task.cancel()
            self.ap = {}
        elif sub == "progress":
            self.ap["progress"] = value
            self.ap["progress_at"] = str(now)
        elif sub in ("title", "artist", "album", "track_id"):
            if self.ap.get(sub) != value:
                self.ap[sub] = value
                self.ap["track_at"] = str(now)
            if sub in ("title", "artist"):
                self._schedule_capture()
        elif sub in ("play_start", "play_resume"):
            self._schedule_capture()

    def _schedule_capture(self) -> None:
        """Počká, až dorazí celá metadata; ruší se jen toto čekání, ne rozpracovaný požadavek."""
        if self.ap_task and not self.ap_task.done():
            self.ap_task.cancel()
        self.ap_task = asyncio.get_running_loop().create_task(self._debounce())

    async def _debounce(self, delay: float = 2.5) -> None:
        await asyncio.sleep(delay)
        snap = dict(self.ap)
        if not snap.get("title"):
            return
        ip = snap.get("client_ip", "")
        who = snap.get("client_device_id") or snap.get("client_name") or ip or "neznamy"
        key = (who, m.norm(snap["title"]), m.norm(snap.get("artist", "")))
        now = time.time()
        if now - self.ap_last.get(key, 0) < REPLAY_WINDOW:
            return  # stejná dávka metadat (iOS je posílá vícekrát)
        self.ap_last[key] = now
        snap["who"] = who
        self.captures.put_nowait(snap)

    async def capture_worker(self) -> None:
        """Zpracovává zachycené skladby jednu po druhé; nové AirPlay události je nepřeruší."""
        while True:
            snap = await self.captures.get()
            try:
                await self._capture(snap)
            except Exception:  # noqa: BLE001 – chyba jedné skladby nesmí zastavit zpracování
                LOG.exception("Zpracování AirPlay skladby selhalo")
            finally:
                self.captures.task_done()

    async def _capture(self, snap: dict) -> None:
        title, ip, who = snap["title"], snap.get("client_ip", ""), snap["who"]
        artist, source = m.airplay_artist(snap.get("artist", ""))
        if HOST_IP and ip == HOST_IP:
            # hraje sem Music Assistant (nebo jiná aplikace na HA) – nezachytávat, jinak smyčka
            LOG.warning("Ignoruji AirPlay z HA (%s): %s – %s. V MA nepoužívej „%s“ jako reproduktor.",
                        HOST_IP, artist, title, self.cfg.party_name)
            return
        device_name = snap.get("client_name") or await self.lookup_name(ip) or (
            f"AirPlay {ip}" if ip else "AirPlay host")
        device = m.device_from_airplay(snap.get("client_model", ""), device_name)
        guest = self.guest("ap_" + m.slug(who, 30), channel="AirPlay", ip=ip, device_name=device_name, device=device)
        position = m.progress_seconds(snap.get("progress", "")) if snap.get("progress") else None
        if position is not None and float(snap.get("progress_at", 0)) < float(snap.get("track_at", 0)) - 5:
            position = None  # pozice patří předchozí skladbě
        LOG.info("AirPlay od %s (%s): %s – %s, pozice %s, track_id=%s", device_name, ip, artist, title,
                 f"{position:.0f} s" if position is not None else "?", snap.get("track_id", "—"))
        duration = m.progress_duration(snap.get("progress", "")) if snap.get("progress") else None
        first = snap.get("first") == "1"
        self.ap.pop("first", None)
        # iOS posílá pozici nespolehlivě (záporné i větší než délka skladby) → věřit jen rozumné hodnotě
        sane = position is not None and duration and NEW_SONG_MAX < position < duration
        if first and sane:
            # při připojení k „Party“ už skladba hrála → host ji nevybral pro party; pauza uvolní přijímač
            LOG.info("AirPlay: %s – %s je rozehraná (%.0f s), nepřidávám", artist, title, position)
            if self.cfg.pause_guest_after_capture and self.bus:
                self.bus.publish(f"{SPS}/remote", "pause")
            session = snap.get("session_at", "") + who
            if session not in self.ap_hello:
                self.ap_hello.add(session)
                self.event(None, f"📱 {self.label(guest)} je připojený přes AirPlay – pusť skladbu, kterou chceš přidat")
                self.store.save()
                self.publish_state()
            return
        track = await self.resolver.from_metadata(title, artist, snap.get("album", "")) or Track(
            None, title, artist, snap.get("album", ""))
        await self.submit(guest, track, source)
        if self.cfg.pause_guest_after_capture and self.bus:
            self.bus.publish(f"{SPS}/remote", "pause")

    # -------- příkazy z HA

    async def on_command(self, parts: list[str], payload: str) -> None:
        if parts == ["enabled"]:
            self.store.enabled = payload.upper() == "ON"
        elif len(parts) == 2 and parts[0] == "speaker" and parts[1] in self.players:
            entity, on = parts[1], payload.upper() == "ON"
            wanted = list(self.store.targets or [self.store.target])
            if on and entity not in wanted:
                wanted.append(entity)
            elif not on and entity in wanted:
                if len(wanted) == 1:
                    self.event(False, "Aspoň jeden reproduktor musí hrát")
                    self.publish_speaker_states()
                    self.publish_state()
                    return
                wanted.remove(entity)
            else:
                self.publish_speaker_states()
                return
            async with self.lock:  # neměnit skupinu uprostřed zařazování skladby
                await self.apply_speakers(wanted)
        elif parts == ["cooldown"]:
            try:
                self.store.cooldown = max(0, min(600, int(float(payload))))
            except ValueError:
                return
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
            self.event(None, "Počty skladeb hostů vynulovány")
        elif parts == ["new_party"]:
            for g in list(self.store.guests.values()):
                self.remove_guest(g)
            self.store.requests = []
            self.store.events = []
            self.store.aliases = {}
            self.store.total = 0
            self.store.last_request = ""
            self.event(None, "Nová party – historie a hosté vymazáni")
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
        if self.bus:
            for component, key in self._guest_entities():
                self.bus.publish(f"{DISC}/{component}/{ROOT}/guest_{g.gid}_{key}/config", "", retain=True)
            self.bus.publish(f"{ROOT}/guest/{g.gid}/state", "", retain=True)
        self.store.guests.pop(g.gid, None)
        self.store.aliases = {k: v for k, v in self.store.aliases.items() if v != g.gid}

    # -------- MQTT Discovery

    @property
    def device(self) -> dict:
        return {
            "identifiers": [ROOT],
            "name": "Party Gateway",
            "manufacturer": "Kutovi",
            "model": "Party Gateway",
            "sw_version": VERSION,
            "configuration_url": f"http://{HOST_IP}:{self.cfg.web_port}/tv" if HOST_IP else None,
        }

    def _entity(self, component: str, key: str, name: str, device: dict, unique: str, **extra) -> None:
        cfg = {
            "name": name,
            "unique_id": unique,
            "device": {k: v for k, v in device.items() if v is not None},
            "availability_topic": f"{ROOT}/status",
            **extra,
        }
        self.bus.publish(f"{DISC}/{component}/{ROOT}/{key}/config", cfg, retain=True)

    def publish_discovery(self) -> None:
        d, st = self.device, f"{ROOT}/state"
        self._entity("switch", "enabled", "Přijímat skladby", d, f"{ROOT}_enabled",
                     state_topic=f"{st}/enabled", command_topic=f"{ROOT}/cmd/enabled", icon="mdi:party-popper")
        self.publish_speakers()
        self._entity("switch", "autoplay", "Automaticky spustit přehrávání", d, f"{ROOT}_autoplay",
                     state_topic=f"{st}/autoplay", command_topic=f"{ROOT}/cmd/autoplay", icon="mdi:play-circle")
        self._entity("number", "max_per_guest", "Limit skladeb na hosta", d, f"{ROOT}_max_per_guest",
                     min=1, max=100, step=1, mode="box", state_topic=f"{st}/max_per_guest",
                     command_topic=f"{ROOT}/cmd/max_per_guest", icon="mdi:counter")
        self._entity("number", "cooldown", "Odstup mezi skladbami hosta", d, f"{ROOT}_cooldown",
                     min=0, max=600, step=5, mode="box", unit_of_measurement="s", state_topic=f"{st}/cooldown",
                     command_topic=f"{ROOT}/cmd/cooldown", icon="mdi:timer-sand")
        self._entity("sensor", "speakers", "Hraje do", d, f"{ROOT}_speakers",
                     state_topic=f"{st}/target", icon="mdi:speaker-multiple")
        self._entity("sensor", "last_request", "Poslední skladba", d, f"{ROOT}_last_request",
                     state_topic=f"{st}/last_request", icon="mdi:music-note-plus")
        self._entity("sensor", "last_event", "Poslední událost", d, f"{ROOT}_last_event",
                     state_topic=f"{st}/last_event", icon="mdi:message-text")
        self._entity("sensor", "total", "Zařazeno skladeb", d, f"{ROOT}_total",
                     state_topic=f"{st}/total", icon="mdi:playlist-music")
        self._entity("sensor", "guests", "Počet hostů", d, f"{ROOT}_guests",
                     state_topic=f"{st}/guests", icon="mdi:account-group")
        self._entity("sensor", "queue", "Skladeb ve frontě", d, f"{ROOT}_queue",
                     state_topic=f"{st}/queue", icon="mdi:playlist-play")
        self._entity("sensor", "airplay_client", "AirPlay – připojený telefon", d, f"{ROOT}_airplay_client",
                     state_topic=f"{SPS}/client_name", icon="mdi:cellphone-sound")
        self._entity("button", "reset", "Vynulovat počty hostů", d, f"{ROOT}_reset",
                     command_topic=f"{ROOT}/cmd/reset", icon="mdi:restore")
        self._entity("button", "new_party", "Začít novou party", d, f"{ROOT}_new_party",
                     command_topic=f"{ROOT}/cmd/new_party", icon="mdi:broom")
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
        self.bus.publish(f"{st}/cooldown", s.cooldown, retain=True)
        self.bus.publish(f"{st}/last_request", s.last_request[:250] or "—", retain=True)
        self.bus.publish(f"{st}/last_event", s.last_event[:250] or "—", retain=True)
        self.bus.publish(f"{st}/total", s.total, retain=True)
        self.bus.publish(f"{st}/guests", len(s.guests), retain=True)
        self.bus.publish(f"{st}/queue", len(self.snap.get("upcoming", [])) + self.snap.get("more", 0), retain=True)

    # -------- data pro TV

    def tv_state(self) -> dict:
        now = time.time()
        snap = self.snap
        reqs_by_qid = {r.qid: r for r in self.store.requests if r.qid}

        def who(it: dict | None) -> dict | None:
            r = reqs_by_qid.get(it["id"]) if it else None
            if not r:
                return None
            g = self.store.guests.get(r.gid)
            return {"gid": r.gid, "name": g.name if g else "Host",
                    "person": g.person if g and g.person != g.name else "",
                    "device": g.device if g else "", "channels": g.source if g else "",
                    "source": r.source, "image": r.artwork}

        playing = None
        if snap.get("playing"):
            p = dict(snap["playing"])
            p["by"] = who(p)
            if not p["image"] and p["by"]:
                p["image"] = p["by"]["image"]
            p["elapsed"] = snap.get("elapsed", 0)
            p["paused"] = snap.get("state") != "playing"
            playing = p
        # odhad, kdy která skladba začne
        t = now + (max(0, playing["duration"] - playing["elapsed"]) if playing and playing["duration"] else 0)
        queue = []
        for i, it in enumerate(snap.get("upcoming", []), 1):
            row = dict(it, pos=i, by=who(it), eta=int(t) if (playing or i > 1) else 0)
            if not row["image"] and row["by"]:
                row["image"] = row["by"]["image"]
            queue.append(row)
            t += it["duration"] or 210
        positions = {row["id"]: row["pos"] for row in queue}

        # skladby čekající na odstup hosta: kdy se přidají
        waiting_eta: dict[str, int] = {}
        waiting = []
        for gid in dict.fromkeys(r.gid for r in self.store.requests if r.status == "waiting"):
            g = self.store.guests.get(gid)
            left = max(0.0, self.cooldown_left(g)) if g else 0.0
            for k, r in enumerate(self.waiting_of(gid)):
                at = int(now + left + k * self.store.cooldown) + 1
                waiting_eta[r.rid] = at
                waiting.append({
                    "title": r.title, "artist": r.artist, "image": r.artwork, "eta": at,
                    "by": {"gid": gid, "name": g.name if g else "Host",
                           "person": g.person if g and g.person != g.name else "",
                           "device": g.device if g else "", "channels": g.source if g else "",
                           "source": r.source, "image": r.artwork},
                })
        waiting.sort(key=lambda x: x["eta"])

        guests = []
        ap_now = self.ap.get("client_device_id") or self.ap.get("client_ip") or ""
        for g in self.store.guests.values():
            mine = [r for r in self.store.requests if r.gid == g.gid]
            items = []
            for r in mine[-12:]:
                text = STATUS_TEXT.get(r.status, r.status)
                if r.status == "rejected":
                    text = REJECT_TEXT.get(r.code, text)
                items.append({
                    "title": r.title, "artist": r.artist, "image": r.artwork, "source": r.source,
                    "status": r.status, "status_text": text, "reason": r.reason,
                    "pos": positions.get(r.qid, 0), "at": int(r.at), "eta": waiting_eta.get(r.rid, 0),
                })
            active = now - g.last_seen < ACTIVE_WINDOW
            connected = bool(ap_now) and g.gid == "ap_" + m.slug(ap_now, 30)
            if not (active or connected or any(r.status in ACTIVE for r in mine)):
                continue
            guests.append({
                "gid": g.gid, "name": g.name, "person": g.person if g.person != g.name else "",
                "device": g.device, "channels": g.source, "count": g.count, "max": self.store.max_per_guest,
                "allowed": g.allowed, "airplay_now": connected, "last_seen": int(g.last_seen),
                "requests": items,
            })
        guests.sort(key=lambda x: (not x["airplay_now"], -x["last_seen"]))
        return {
            "v": VERSION,
            "now": now,
            "party": self.cfg.party_name,
            "enabled": self.store.enabled,
            "target": self.target_label(),
            "state": snap.get("state", "unknown"),
            "ok": bool(snap.get("ok")),
            "error": snap.get("error", ""),
            "join": {"airplay": self.cfg.party_name,
                     "url": f"http://{HOST_IP}:{self.cfg.web_port}" if HOST_IP else ""},
            "playing": playing,
            "queue": queue,
            "waiting": waiting,
            "more": snap.get("more", 0),
            "guests": guests,
            "events": list(reversed(self.store.events[-8:])),
            "stats": {"total": self.store.total, "guests": len(self.store.guests)},
        }


# ---------------------------------------------------------------- web pro hosty a TV


GUEST_COOKIE = "pg_guest"


def qr_svg(text: str) -> str | None:
    """QR kód jako SVG (tmavé moduly, bílé pozadí). Knihovna segno je přibalená ve vendor/."""
    try:
        import segno
    except ImportError:
        return None
    buf = io.BytesIO()
    segno.make(text, error="m", micro=False).save(buf, kind="svg", scale=10, border=1, dark="#000", light="#fff",
                                                  xmldecl=False, svgns=True, omitsize=True)
    return buf.getvalue().decode("utf-8")


def build_web(gw: Gateway) -> web.Application:
    lookups: dict[str, list[float]] = {}
    qr_cache: dict[str, str | None] = {}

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

    def page(name: str) -> web.Response:
        text = (WEB_DIR / name).read_text(encoding="utf-8")
        text = text.replace("{{PARTY_NAME}}", html.escape(gw.cfg.party_name)).replace("{{VERSION}}", VERSION)
        return web.Response(text=text, content_type="text/html", charset="utf-8",
                            headers={"Cache-Control": "no-cache"})

    async def index(request: web.Request) -> web.Response:
        # přes HA (ingress panel) se otevře rovnou TV přehled
        if request.headers.get("X-Ingress-Path"):
            return page("tv.html")
        return page("index.html")

    async def tv(request: web.Request) -> web.Response:
        return page("tv.html")

    async def tv_api(request: web.Request) -> web.Response:
        gw.tv_seen = time.time()
        if time.time() - gw.snap.get("fetched", 0) > 6:
            gw.snap_changed.set()
        return web.json_response(gw.tv_state(), headers={"Cache-Control": "no-store"})

    async def qr(request: web.Request) -> web.Response:
        url = f"http://{HOST_IP}:{gw.cfg.web_port}/" if HOST_IP else ""
        if url not in qr_cache:
            qr_cache[url] = qr_svg(url) if url else None
        svg = qr_cache[url]
        if not svg:
            raise web.HTTPNotFound()
        return web.Response(text=svg, content_type="image/svg+xml", headers={"Cache-Control": "max-age=3600"})

    async def status(request: web.Request) -> web.Response:
        gid = gw.store.aliases.get(request["gid"], request["gid"])
        g = gw.store.guests.get(gid)
        mine = [r for r in gw.store.requests if g and r.gid == g.gid][-5:]
        return web.json_response({
            "party": gw.cfg.party_name,
            "enabled": gw.store.enabled,
            "name": (g.person or g.name) if g else "",
            "count": g.count if g else 0,
            "max": gw.store.max_per_guest,
            "mine": [{"title": r.title, "artist": r.artist, "status": STATUS_TEXT.get(r.status, r.status),
                      "pos": gw.position_of(r)} for r in reversed(mine)],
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
        source = m.source_from_url(url) if url else "Hledání"
        ctx = {k: v for k, v in gw.lookup_ctx.get(request["gid"], {}).items() if now - v[1] < 1800}
        for t in tracks:
            if t.id:
                ctx[t.id] = (source, now)
        gw.lookup_ctx[request["gid"]] = dict(list(ctx.items())[-60:])
        return web.json_response({"results": [asdict(t) for t in tracks], "source": source})

    async def request_track(request: web.Request) -> web.Response:
        body = await read_json(request)
        name = " ".join(str(body.get("name", "")).split())[:40]
        track_id = str(body.get("id", "")).strip()
        if not name:
            return web.json_response({"ok": False, "message": "Napiš svoje jméno."}, status=400)
        if not track_id.isdigit():
            return web.json_response({"ok": False, "message": "Neplatná skladba."}, status=400)
        source = gw.lookup_ctx.get(request["gid"], {}).get(track_id, ("Hledání", 0))[0]
        track = Track(track_id, str(body.get("title", ""))[:200] or "Skladba", str(body.get("artist", ""))[:200],
                      str(body.get("album", ""))[:200], str(body.get("artwork", ""))[:400]
                      if str(body.get("artwork", "")).startswith("https://") else "")
        ip = gw.guest_ip(request.remote or "")
        device_name = await gw.lookup_name(ip)
        guest = gw.guest(request["gid"], channel="Web", ip=ip, person=name, device_name=device_name,
                         device=m.device_from_user_agent(request.headers.get("User-Agent", "")))
        ok, msg, _ = await gw.submit(guest, track, source)
        return web.json_response({"ok": ok, "message": msg, "count": guest.count, "max": gw.store.max_per_guest})

    app = web.Application(middlewares=[guest_cookie], client_max_size=16 * 1024)
    app.router.add_get("/", index)
    app.router.add_get("/tv", tv)
    app.router.add_get("/qr.svg", qr)
    app.router.add_get("/api/tv", tv_api)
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


def pipe_reader(loop: asyncio.AbstractEventLoop, out: asyncio.Queue, path: Path = SPS_PIPE) -> None:
    """Vlákno: čte metadatovou rouru shairport-sync (zachovává pořadí událostí, má i pozici ve skladbě)."""
    while True:
        try:
            if not path.exists():
                os.mkfifo(path, 0o666)
            with open(path, "rb", buffering=0) as fifo:  # čeká, až shairport rouru otevře
                buffer = ""
                while True:
                    chunk = fifo.read(65536)
                    if not chunk:
                        break  # shairport rouru zavřel → otevřít znovu
                    buffer += chunk.decode("utf-8", errors="replace")
                    events, buffer = m.parse_pipe(buffer)
                    for event in events:
                        loop.call_soon_threadsafe(out.put_nowait, event)
        except OSError as err:
            LOG.warning("Metadatová roura shairport-sync: %s", err)
            time.sleep(2)


async def airplay_events(gw: "Gateway", events: asyncio.Queue) -> None:
    while True:
        sub, value = await events.get()
        try:
            gw.on_airplay(sub, value)
        except Exception:  # noqa: BLE001
            LOG.exception("Chyba při zpracování AirPlay události %s", sub)


async def waiting_releaser(gw: "Gateway") -> None:
    """Každou sekundu pustí do fronty čekající skladby, kterým uplynul odstup."""
    while True:
        await asyncio.sleep(1)
        try:
            await gw.release_waiting()
        except Exception:  # noqa: BLE001
            LOG.exception("Uvolnění čekajících skladeb selhalo")


async def player_refresher(gw: "Gateway") -> None:
    """Seznam přehrávačů MA pro výběr v HA: hned po startu a pak každé 2 minuty."""
    await asyncio.sleep(3)
    while True:
        await gw.refresh_players()
        await asyncio.sleep(120)


async def queue_refresher(gw: "Gateway") -> None:
    """Fronta MA: každé 3 s, když se dívá TV nebo něco hraje / čeká; jinak každých 30 s."""
    await asyncio.sleep(5)
    last_count = -1
    while True:
        await gw.refresh_queue()
        count = len(gw.snap.get("upcoming", [])) + gw.snap.get("more", 0)
        if count != last_count:
            last_count = count
            gw.publish_state()
        busy = (time.time() - gw.tv_seen < 60 or gw.snap.get("state") == "playing"
                or any(r.status in OPEN for r in gw.store.requests[-50:]))
        gw.snap_changed.clear()
        try:
            await asyncio.wait_for(gw.snap_changed.wait(), 3 if busy else 30)
        except asyncio.TimeoutError:
            pass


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
                pass  # AirPlay události čte gateway z metadatové roury (pořadí + pozice ve skladbě)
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

        runner = web.AppRunner(build_web(gw), access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", cfg.web_port).start()
        LOG.info("Party Gateway %s: web na portu %s (TV: /tv), AirPlay „%s“ na portu %s, cíl %s",
                 VERSION, cfg.web_port, cfg.party_name, cfg.airplay_port, store.target)

        stop = asyncio.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        ap_events: asyncio.Queue = asyncio.Queue()
        threading.Thread(target=pipe_reader, args=(loop, ap_events), daemon=True, name="sps-pipe").start()
        tasks = [
            asyncio.create_task(pump(gw, bus)),
            asyncio.create_task(airplay_events(gw, ap_events)),
            asyncio.create_task(gw.capture_worker()),
            asyncio.create_task(waiting_releaser(gw)),
            asyncio.create_task(run_shairport(render_shairport_conf(cfg, mqtt_host, creds))),
            asyncio.create_task(mdns_self_check(cfg, gw)),
            asyncio.create_task(player_refresher(gw)),
            asyncio.create_task(queue_refresher(gw)),
        ]
        await stop.wait()
        for t in tasks:
            t.cancel()
        bus.stop()
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
