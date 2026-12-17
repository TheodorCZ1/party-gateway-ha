"""Čisté pomocné funkce: normalizace textu, párování skladeb a rozbor odkazů."""

from __future__ import annotations

import re
import unicodedata
from urllib.parse import parse_qs, urlparse

_PAREN = re.compile(r"[\(\[].*?[\)\]]")
_SUFFIX = re.compile(
    r"\s+-\s+(\d{4}\s+)?(remaster(ed)?|live|radio edit|single version|mono|stereo|"
    r"edit|version|mix|remix)\b.*$",
    re.IGNORECASE,
)
_FEAT = re.compile(r"\s+(feat\.|ft\.|featuring)\s+.*$", re.IGNORECASE)
_URL = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_APPLE_HOSTS = ("music.apple.com", "itunes.apple.com", "geo.itunes.apple.com")


def norm(text: str | None) -> str:
    """Malá písmena, bez diakritiky, bez závorek, přípon typu „Remastered“ a hostů (feat.)."""
    s = unicodedata.normalize("NFKD", text or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = _PAREN.sub(" ", s)
    s = _SUFFIX.sub("", s)
    s = _FEAT.sub("", s)
    s = s.lower().replace("&", " and ")
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return " ".join(s.split())


def _tokens(text: str) -> set[str]:
    return set(text.split())


def _jaccard(a: str, b: str) -> float:
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def _title_score(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b or a.replace(" ", "") == b.replace(" ", ""):
        return 1.0
    if a.startswith(b) or b.startswith(a):
        return 0.85
    return _jaccard(a, b)


def _artist_score(a: str, b: str) -> float:
    if not a:
        return 0.5  # interpret neznáme
    if not b:
        return 0.0
    if a == b or a.replace(" ", "") == b.replace(" ", ""):
        return 1.0
    if a in b or b in a:
        return 0.8
    return _jaccard(a, b)


_VARIANTS = ("live", "karaoke", "instrumental", "remix", "acoustic", "cover", "tribute", "sped up", "slowed")


def match_score(title: str, artist: str, cand_title: str, cand_artist: str) -> float:
    """0–1: jak dobře kandidát z katalogu odpovídá skladbě z telefonu hosta."""
    t = _title_score(norm(title), norm(cand_title))
    a = _artist_score(norm(artist), norm(cand_artist))
    score = 0.65 * t + 0.35 * a
    # živé verze, karaoke apod. jen když je host opravdu poslal
    asked, offered = (title or "").lower(), (cand_title or "").lower()
    if any(v in offered and v not in asked for v in _VARIANTS):
        score -= 0.1
    return score


def best_match(results: list[dict], title: str, artist: str, minimum: float = 0.6) -> dict | None:
    """Vybere nejlepší kandidát (dict s klíči title, artist) nebo None."""
    best, best_score = None, 0.0
    for cand in results:
        score = match_score(title, artist, cand.get("title", ""), cand.get("artist", ""))
        if score > best_score:
            best, best_score = cand, score
    return best if best_score >= minimum else None


def extract_url(text: str) -> str | None:
    """První odkaz v textu (hosté často vloží i doprovodný text)."""
    found = _URL.search(text or "")
    return found.group(0).rstrip(".,);]") if found else None


def apple_track_id_from_url(url: str) -> str | None:
    """ID skladby z odkazu Apple Music, jinak None (alba, playlisty, jiné služby)."""
    parsed = urlparse(url)
    if parsed.netloc.lower() not in _APPLE_HOSTS:
        return None
    parts = [p for p in parsed.path.split("/") if p]
    query = parse_qs(parsed.query)
    if len(parts) >= 3 and parts[1] == "album" and query.get("i", [""])[0].isdigit():
        return query["i"][0]
    if len(parts) >= 3 and parts[1] == "song":
        item = parts[-1][2:] if parts[-1].startswith("id") else parts[-1]
        return item if item.isdigit() else None
    return None


def parse_odesli(data: dict) -> dict:
    """Z odpovědi song.link vrátí {apple_id, title, artist, artwork, kind}."""
    entities = data.get("entitiesByUniqueId") or {}
    source = entities.get(data.get("entityUniqueId") or "") or {}
    links = data.get("linksByPlatform") or {}
    apple = links.get("appleMusic") or links.get("itunes") or {}
    uid = apple.get("entityUniqueId") or ""
    apple_id = None
    if uid.startswith("ITUNES_SONG::"):
        apple_id = uid.split("::", 1)[1]
    info = entities.get(uid) or source
    return {
        "apple_id": apple_id if apple_id and apple_id.isdigit() else None,
        "title": info.get("title") or source.get("title") or "",
        "artist": info.get("artistName") or source.get("artistName") or "",
        "artwork": info.get("thumbnailUrl") or source.get("thumbnailUrl") or "",
        "kind": source.get("type") or info.get("type") or "",
    }


def itunes_to_tracks(data: dict) -> list[dict]:
    """Výsledky iTunes Search API → seznam skladeb."""
    out = []
    for item in data.get("results") or []:
        if item.get("kind") != "song" or not item.get("trackId"):
            continue
        out.append(
            {
                "id": str(item["trackId"]),
                "title": item.get("trackName", ""),
                "artist": item.get("artistName", ""),
                "album": item.get("collectionName", ""),
                "artwork": item.get("artworkUrl100", ""),
            }
        )
    return out


def slug(text: str, limit: int = 40) -> str:
    """Bezpečný kus ID pro MQTT topic a unique_id."""
    s = unicodedata.normalize("NFKD", text or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = re.sub(r"[^a-z0-9]+", "_", s).strip("_")
    return (s or "host")[:limit]


def conf_string(value: str) -> str:
    """Řetězec pro konfiguraci shairport-sync (libconfig)."""
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


# ---------------------------------------------------------------- odkazy bez song.link

_YT_HOSTS = ("youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com")
_META = re.compile(
    r"<meta\s+[^>]*?(?:property|name)\s*=\s*[\"']([^\"']+)[\"'][^>]*?content\s*=\s*[\"']([^\"']*)[\"']"
    r"|<meta\s+[^>]*?content\s*=\s*[\"']([^\"']*)[\"'][^>]*?(?:property|name)\s*=\s*[\"']([^\"']+)[\"']",
    re.IGNORECASE,
)
_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)


def classify_url(url: str) -> tuple[str, str]:
    """Druh odkazu: apple / spotify / youtube / deezer / soundcloud / generic a k němu ID nebo URL."""
    parsed = urlparse(url)
    host = parsed.netloc.lower().split(":")[0]
    parts = [p for p in parsed.path.split("/") if p]
    query = parse_qs(parsed.query)
    if (apple := apple_track_id_from_url(url)):
        return "apple", apple
    if host == "open.spotify.com" and "track" in parts:
        idx = parts.index("track")
        if idx + 1 < len(parts):
            return "spotify", parts[idx + 1]
    if host in _YT_HOSTS:
        if query.get("v"):
            return "youtube", query["v"][0]
        if len(parts) >= 2 and parts[0] in ("shorts", "live"):
            return "youtube", parts[1]
    if host == "youtu.be" and parts:
        return "youtube", parts[0]
    if host.endswith("deezer.com") and "track" in parts:
        idx = parts.index("track")
        if idx + 1 < len(parts) and parts[idx + 1].isdigit():
            return "deezer", parts[idx + 1]
    if host in ("soundcloud.com", "www.soundcloud.com", "m.soundcloud.com", "on.soundcloud.com"):
        return "soundcloud", url
    return "generic", url


def parse_meta(page: str) -> dict:
    """Meta značky (og:*, music:*, twitter:*) a <title> ze stránky."""
    meta: dict[str, str] = {}
    for found in _META.finditer(page or ""):
        key = (found.group(1) or found.group(4) or "").lower()
        value = found.group(2) if found.group(1) else found.group(3)
        if key and key not in meta:
            meta[key] = html_unescape(value or "").strip()
    title = _TITLE.search(page or "")
    if title:
        meta.setdefault("title", html_unescape(" ".join(title.group(1).split())))
    return meta


def html_unescape(text: str) -> str:
    import html as _html

    return _html.unescape(text)


def spotify_from_meta(meta: dict) -> tuple[str, str]:
    """Spotify: og:title = skladba, music:musician_description nebo og:description = „Interpret · Album · Song · Rok“."""
    title = meta.get("og:title", "")
    artist = meta.get("music:musician_description", "")
    if not artist and " · " in meta.get("og:description", ""):
        artist = meta["og:description"].split(" · ")[0]
    if not title and (t := meta.get("title", "")):
        found = re.match(r"^(.*?) - (?:song|Song).*? by (.*?) \| Spotify$", t)
        if found:
            title, artist = found.group(1), artist or found.group(2)
    return title.strip(), artist.strip()


_YT_NOISE = re.compile(
    r"\s*[\(\[](official|oficiální|lyric|lyrics|audio|video|hd|hq|4k|visualizer|music video)[^\)\]]*[\)\]]",
    re.IGNORECASE,
)


def youtube_from_oembed(data: dict) -> tuple[str, str]:
    """YouTube / YouTube Music oEmbed: „Interpret - Název (Official Video)“, kanál „Interpret - Topic“."""
    title = _YT_NOISE.sub("", data.get("title") or "").strip()
    author = (data.get("author_name") or "").strip()
    if author.endswith(" - Topic"):
        return title, author[: -len(" - Topic")].strip()
    if " - " in title:
        artist, song = title.split(" - ", 1)
        return song.strip(), artist.strip()
    for suffix in ("VEVO", "Vevo", " Official", " - Official"):
        if author.endswith(suffix):
            author = author[: -len(suffix)].strip()
    return title, author


def soundcloud_from_oembed(data: dict) -> tuple[str, str]:
    """SoundCloud oEmbed: title = „Skladba by Interpret“."""
    title = data.get("title") or ""
    artist = data.get("author_name") or ""
    if " by " in title:
        song, by = title.rsplit(" by ", 1)
        return song.strip(), (by or artist).strip()
    return title.strip(), artist.strip()


def generic_from_meta(meta: dict) -> tuple[str, str]:
    """Obecná stránka: og:title / music:musician* / první část og:description."""
    title = meta.get("og:title") or meta.get("twitter:title") or meta.get("title", "")
    artist = (
        meta.get("music:musician_description")
        or meta.get("music:musician")
        or meta.get("twitter:audio:artist_name")
        or ""
    )
    if artist.startswith("http"):
        artist = ""
    if not artist:
        for sep in (" - ", " – ", " by "):
            if sep in title:
                left, right = title.split(sep, 1)
                if sep == " by ":
                    return left.strip(), right.strip()
                return right.strip(), left.strip()
    return title.strip(), artist.strip()


def find_track_in_json(obj, depth: int = 0) -> tuple[str, str]:
    """V JSONu stránky (např. Spotify embed __NEXT_DATA__) najde objekt s názvem a seznamem interpretů."""
    if depth > 12:
        return "", ""
    if isinstance(obj, dict):
        name = obj.get("name") or obj.get("title")
        artists = obj.get("artists")
        if isinstance(name, str) and isinstance(artists, list) and artists:
            first = artists[0]
            artist = first.get("name", "") if isinstance(first, dict) else str(first)
            if artist:
                return name, artist
        values = obj.values()
    elif isinstance(obj, list):
        values = obj
    else:
        return "", ""
    for value in values:
        found = find_track_in_json(value, depth + 1)
        if found[0]:
            return found
    return "", ""


_NEXT_DATA = re.compile(r'<script[^>]+id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.DOTALL)


def track_from_next_data(page: str) -> tuple[str, str]:
    """Název a interpret z bloku __NEXT_DATA__ (Spotify embed)."""
    import json as _json

    found = _NEXT_DATA.search(page or "")
    if not found:
        return "", ""
    try:
        return find_track_in_json(_json.loads(found.group(1)))
    except ValueError:
        return "", ""


def rank_for_query(tracks: list, query: str) -> list:
    """Studiové verze před live / remix / karaoke, pokud o ně host výslovně nežádal."""
    asked = (query or "").lower()

    def penalty(track) -> int:
        title = (getattr(track, "title", None) or track.get("title", "")).lower()
        return 1 if any(v in title and v not in asked for v in _VARIANTS) else 0

    return sorted(tracks, key=penalty)


def avahi_unescape(text: str) -> str:
    """avahi-browse -p zapisuje zvláštní bajty jako \\DDD (desítkově); vrátí čitelný UTF-8 text."""
    raw = bytearray()
    i = 0
    data = text.encode("utf-8", errors="replace")
    while i < len(data):
        if data[i:i + 1] == b"\\" and data[i + 1:i + 4].isdigit() and len(data[i + 1:i + 4]) == 3:
            raw.append(int(data[i + 1:i + 4]))
            i += 4
        elif data[i:i + 1] == b"\\" and i + 1 < len(data):
            raw.append(data[i + 1])
            i += 2
        else:
            raw.append(data[i])
            i += 1
    return raw.decode("utf-8", errors="replace")


def parse_avahi_browse(output: str) -> list[dict]:
    """Řádky „=“ z `avahi-browse -rpt` → [{name, interface, address, port}]."""
    found = []
    for line in output.splitlines():
        parts = line.split(";")
        if len(parts) >= 9 and parts[0] == "=":
            found.append({"interface": parts[1], "name": avahi_unescape(parts[3]),
                          "address": parts[7], "port": parts[8]})
    return found


def ma_players(states: list[dict], exclude_names: set[str] | None = None) -> dict[str, str]:
    """Přehrávače Music Assistanta ze stavů HA → {entity_id: popisek pro výběr}.

    MA entity mají atribut mass_player_type. Vynechá nedostupné a vlastní přijímač gateway."""
    exclude = {n.strip().lower() for n in (exclude_names or set()) if n}
    found: dict[str, str] = {}
    for st in states or []:
        eid = st.get("entity_id", "")
        attrs = st.get("attributes") or {}
        if not eid.startswith("media_player.") or "mass_player_type" not in attrs:
            continue
        if st.get("state") in ("unavailable", "unknown"):
            continue
        name = str(attrs.get("friendly_name") or eid).strip()
        if name.lower() in exclude:
            continue
        found[eid] = name
    # stejná jména rozlišit entitou, aby šel výběr přeložit zpět
    counts: dict[str, int] = {}
    for label in found.values():
        counts[label] = counts.get(label, 0) + 1
    return {e: (f"{n} ({e})" if counts[n] > 1 else n) for e, n in sorted(found.items(), key=lambda x: x[1].lower())}


def pretty_host(host: str) -> str:
    """mDNS jméno telefonu → čitelné jméno (Theodors-iPhone.local → Theodors iPhone)."""
    name = (host or "").strip().rstrip(".")
    if name.lower().endswith(".local"):
        name = name[: -len(".local")]
    name = re.sub(r"-\d+$", "", name)  # Annas-iPhone-2 → Annas-iPhone
    return " ".join(name.replace("-", " ").split())



# ---------------------------------------------------------------- zdroje, zařízení, fronta MA

_SOURCE_BY_KIND = {
    "apple": "Apple Music",
    "spotify": "Spotify",
    "deezer": "Deezer",
    "soundcloud": "SoundCloud",
}


def source_from_url(url: str) -> str:
    """Název služby, ze které host poslal odkaz."""
    kind, _ = classify_url(url)
    if kind == "youtube":
        return "YouTube Music" if "music.youtube.com" in url.lower() else "YouTube"
    if kind in _SOURCE_BY_KIND:
        return _SOURCE_BY_KIND[kind]
    host = urlparse(url).netloc.lower().split(":")[0]
    if "tidal" in host:
        return "Tidal"
    if "amazon" in host:
        return "Amazon Music"
    if "spotify" in host:
        return "Spotify"
    if "deezer" in host:
        return "Deezer"
    return host.removeprefix("www.") or "Odkaz"


KNOWN_SOURCES = (
    "Apple Music", "Spotify", "YouTube Music", "YouTube", "Deezer", "SoundCloud", "Tidal",
    "Amazon Music", "Hledání", "AirPlay",
)


def device_from_user_agent(ua: str) -> str:
    """Typ zařízení z User-Agent webového prohlížeče hosta."""
    ua = ua or ""
    for needle, label in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"),
                          ("Macintosh", "Mac"), ("Windows", "Windows"), ("Linux", "Linux")):
        if needle in ua:
            return label
    return "Prohlížeč"


def device_from_airplay(model: str, name: str) -> str:
    """Typ zařízení z AirPlay modelu (iPhone16,2) nebo z jeho jména."""
    for text in (model or "", name or ""):
        low = text.lower()
        for needle, label in (("iphone", "iPhone"), ("ipad", "iPad"), ("macbook", "Mac"),
                              ("imac", "Mac"), ("mac", "Mac"), ("ipod", "iPod")):
            if needle in low:
                return label
    return "AirPlay"


def queue_item_view(item: dict) -> dict:
    """Položka fronty z music_assistant.get_queue → jednoduchý slovník pro TV."""
    media = item.get("media_item") or {}
    artists = [a.get("name", "") for a in media.get("artists") or [] if a.get("name")]
    artist = ", ".join(artists[:2]) + (" a další" if len(artists) > 2 else "")
    album = media.get("album") or {}
    image = media.get("image") or album.get("image") or ""
    title = media.get("name") or item.get("name") or ""
    if not artist and " - " in (item.get("name") or ""):
        artist, title = item["name"].split(" - ", 1)
    return {
        "id": item.get("queue_item_id", ""),
        "title": title,
        "artist": artist,
        "album": album.get("name", ""),
        "image": image if isinstance(image, str) else "",
        "duration": int(item.get("duration") or 0),
        "uri": media.get("uri", ""),
    }


def same_track(uri_a: str, uri_b: str, title_a: str, artist_a: str, title_b: str, artist_b: str) -> bool:
    """Je to stejná skladba? Podle URI, jinak podle názvu a interpreta."""
    if uri_a and uri_b:
        return uri_a == uri_b
    return norm(title_a) == norm(title_b) and (
        not artist_a or not artist_b or norm(artist_a) in norm(artist_b) or norm(artist_b) in norm(artist_a)
    )


def big_artwork(url: str, size: int = 600) -> str:
    """Obal z iTunes (100x100bb) ve větším rozlišení pro TV."""
    if not url:
        return ""
    return re.sub(r"/\d+x\d+(bb|cc|sr)?\.(jpg|png|webp)$", f"/{size}x{size}bb.jpg", url)


def album_match(results: list[dict], title: str, album: str) -> dict | None:
    """Stejný název skladby ze stejného alba (klasika, kde telefon místo interpreta posílá skladatele)."""
    for cand in results:
        if _title_score(norm(title), norm(cand.get("title", ""))) >= 0.9 and \
                _jaccard(norm(album), norm(cand.get("album", ""))) >= 0.5:
            return cand
    return None


def airplay_artist(artist: str) -> tuple[str, str]:
    """(interpret bez přípony, zdroj) – YouTube Music posílá automatické kanály „Interpret - Topic“."""
    a = (artist or "").strip()
    for suffix in (" - Topic", " – Topic"):
        if a.endswith(suffix):
            return a[: -len(suffix)].strip(), "YouTube Music"
    if a.endswith("VEVO") and " " not in a:
        return a[:-4], "YouTube"
    return a, "AirPlay"


def progress_seconds(value: str, rate: int = 44100) -> float | None:
    """Pozice ve skladbě z AirPlay „progress“ (RTP start/aktuální/konec)."""
    try:
        start, current, _end = (int(x) for x in (value or "").strip().split("/")[:3])
    except ValueError:
        return None
    diff = (current - start) & 0xFFFFFFFF
    if diff >= 0x80000000:
        diff -= 0x100000000  # aktuální čas těsně před začátkem skladby (vyrovnávací paměť) = záporný
    return diff / rate


def progress_duration(value: str, rate: int = 44100) -> float | None:
    try:
        start, _current, end = (int(x) for x in (value or "").strip().split("/")[:3])
    except ValueError:
        return None
    return ((end - start) & 0xFFFFFFFF) / rate


_PIPE_ITEM = re.compile(
    r"<item><type>([0-9a-f]{8})</type><code>([0-9a-f]{8})</code><length>(\d+)</length>"
    r"(?:\s*<data encoding=\"base64\">\s*([^<]*?)\s*</data>)?\s*</item>",
    re.S,
)

PIPE_CODES = {
    ("core", "minm"): "title", ("core", "asar"): "artist", ("core", "asal"): "album",
    ("core", "mper"): "track_id",
    ("ssnc", "clip"): "client_ip", ("ssnc", "cdid"): "client_device_id", ("ssnc", "cmod"): "client_model",
    ("ssnc", "snam"): "client_name", ("ssnc", "snua"): "user_agent",
    ("ssnc", "abeg"): "active_start", ("ssnc", "aend"): "active_end",
    ("ssnc", "pbeg"): "play_start", ("ssnc", "pend"): "play_end", ("ssnc", "pfls"): "play_flush",
    ("ssnc", "prsm"): "play_resume", ("ssnc", "prgr"): "progress",
    ("ssnc", "mdst"): "metadata_start", ("ssnc", "mden"): "metadata_end",
}


def parse_pipe(buffer: str) -> tuple[list[tuple[str, str]], str]:
    """Rozparsuje proud z metadatové roury shairport-sync → ([(název, hodnota)], zbytek bufferu)."""
    import base64

    events = []
    last = 0
    for found in _PIPE_ITEM.finditer(buffer):
        last = found.end()
        try:
            kind = bytes.fromhex(found.group(1)).decode("ascii")
            code = bytes.fromhex(found.group(2)).decode("ascii")
        except (ValueError, UnicodeDecodeError):
            continue
        name = PIPE_CODES.get((kind, code))
        if not name:
            continue
        raw = base64.b64decode(found.group(4)) if found.group(4) else b""
        if name == "track_id":
            value = raw.hex().upper() if raw else ""
        else:
            value = raw.decode("utf-8", errors="replace")
        events.append((name, value))
    rest = buffer[last:]
    if len(rest) > 200_000:  # rozbitý proud – zahodit
        rest = rest[rest.rfind("<item>"):] if "<item>" in rest else ""
    return events, rest
