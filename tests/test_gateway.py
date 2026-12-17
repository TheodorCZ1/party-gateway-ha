"""Testy Party Gateway bez sítě: párování, odkazy, limity, AirPlay relace, příkazy, web."""

import asyncio
import json
import sys
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "party_gateway" / "rootfs" / "app"))

import gateway as g  # noqa: E402
import matching as m  # noqa: E402


# ---------------------------------------------------------------- matching


def test_norm_strips_noise():
    assert m.norm("Bohemian Rhapsody - Remastered 2011") == "bohemian rhapsody"
    assert m.norm("Nahá Noc (Live)") == "naha noc"
    assert m.norm("Song feat. Someone") == "song"
    assert m.norm("Stay With Me") == "stay with me"
    assert m.norm("AC/DC") == "ac dc"


def test_best_match_prefers_exact_title_and_artist():
    results = [
        {"title": "Thunderstruck (Live)", "artist": "AC/DC"},
        {"title": "Thunderstruck", "artist": "2Cellos"},
        {"title": "Thunderstruck", "artist": "AC/DC"},
    ]
    best = m.best_match(results, "Thunderstruck", "ACDC")
    assert best == {"title": "Thunderstruck", "artist": "AC/DC"}


def test_best_match_rejects_unrelated():
    assert m.best_match([{"title": "Yesterday", "artist": "The Beatles"}], "Thunderstruck", "AC/DC") is None


def test_apple_url_parsing():
    assert m.apple_track_id_from_url("https://music.apple.com/cz/album/x/1440806041?i=1440806768") == "1440806768"
    assert m.apple_track_id_from_url("https://music.apple.com/us/song/thunderstruck/1440806768") == "1440806768"
    assert m.apple_track_id_from_url("https://music.apple.com/cz/album/x/1440806041") is None
    assert m.apple_track_id_from_url("https://open.spotify.com/track/57bgtoPSgt236HzfBOd8kj") is None


def test_extract_url_from_shared_text():
    text = "Poslechni si tohle! https://open.spotify.com/track/57bg?si=abc."
    assert m.extract_url(text) == "https://open.spotify.com/track/57bg?si=abc"
    assert m.extract_url("jen text") is None


def test_parse_odesli_song():
    data = {
        "entityUniqueId": "SPOTIFY_SONG::57bg",
        "entitiesByUniqueId": {
            "SPOTIFY_SONG::57bg": {"type": "song", "title": "Thunderstruck", "artistName": "AC/DC"},
            "ITUNES_SONG::1440806768": {"type": "song", "title": "Thunderstruck", "artistName": "AC/DC",
                                        "thumbnailUrl": "https://img"},
        },
        "linksByPlatform": {"appleMusic": {"entityUniqueId": "ITUNES_SONG::1440806768"}},
    }
    info = m.parse_odesli(data)
    assert info == {"apple_id": "1440806768", "title": "Thunderstruck", "artist": "AC/DC",
                    "artwork": "https://img", "kind": "song"}


def test_parse_odesli_without_apple():
    data = {
        "entityUniqueId": "YOUTUBE_VIDEO::x",
        "entitiesByUniqueId": {"YOUTUBE_VIDEO::x": {"type": "song", "title": "Píseň", "artistName": "Kapela"}},
        "linksByPlatform": {"youtubeMusic": {"entityUniqueId": "YOUTUBE_VIDEO::x"}},
    }
    info = m.parse_odesli(data)
    assert info["apple_id"] is None and info["title"] == "Píseň"


def test_conf_string_escapes():
    assert m.conf_string('a"b\\c') == '"a\\"b\\\\c"'


# ---------------------------------------------------------------- fakes


class FakeHA:
    def __init__(self, ok=True):
        self.calls = []
        self.services = []
        self.ok = ok
        self.player_state = "idle"

    async def enqueue(self, player, track):
        self.calls.append((player, track))
        return (True, "") if self.ok else (False, "chyba")

    async def state(self, entity_id):
        return {"entity_id": entity_id, "state": self.player_state}

    async def states(self):
        return STATES

    async def call(self, domain, service, data):
        self.services.append((domain, service, data))
        return True


STATES = [
    {"entity_id": "media_player.pro_ject_jukebox_e1", "state": "idle",
     "attributes": {"friendly_name": "Pro-Ject Jukebox E1", "mass_player_type": "player"}},
    {"entity_id": "media_player.maxxo_soundbar", "state": "idle",
     "attributes": {"friendly_name": "Maxxo Soundbar", "mass_player_type": "player"}},
    {"entity_id": "media_player.party", "state": "idle",
     "attributes": {"friendly_name": "🎉 Party", "mass_player_type": "player"}},
    {"entity_id": "media_player.theo_appletv_4k_2", "state": "unavailable",
     "attributes": {"friendly_name": "Theo - AppleTV 4K", "mass_player_type": "player"}},
    {"entity_id": "media_player.obyvak_pro_ject_jukebox_e1", "state": "idle",
     "attributes": {"friendly_name": "Pro-Ject Jukebox E1"}},
]


class FakeResolver:
    def __init__(self):
        self.catalog = {("thunderstruck", "ac dc"): g.Track("111", "Thunderstruck", "AC/DC")}

    async def from_metadata(self, title, artist):
        return self.catalog.get((m.norm(title), m.norm(artist)))

    async def search(self, term, limit=8):
        return [g.Track("222", "Yesterday", "The Beatles")] if "yesterday" in term.lower() else []

    async def from_url(self, url):
        if "spotify" in url:
            return [g.Track("333", "Bohemian Rhapsody", "Queen")]
        raise RuntimeError("Odkaz se nepodařilo otevřít.")


class FakeBus:
    def __init__(self):
        self.published = []

    def publish(self, topic, payload, retain=False):
        if isinstance(payload, (dict, list)):
            payload = json.dumps(payload, ensure_ascii=False)
        self.published.append((topic, payload, retain))

    def last(self, topic):
        for t, p, _ in reversed(self.published):
            if t == topic:
                return p
        return None


@pytest.fixture
def gw(tmp_path):
    cfg = g.Config(cooldown_seconds=30, max_requests_per_guest=2)
    store = g.Store(tmp_path / "state.json", cfg)
    gateway = g.Gateway(cfg, store, FakeHA(), FakeResolver())
    gateway.bus = FakeBus()
    asyncio.run(gateway.refresh_players())
    return gateway


# ---------------------------------------------------------------- pravidla


def test_submit_limits(gw):
    async def run():
        guest = gw.guest("web_a", "Anna", "Web")
        ok, msg = await gw.submit(guest, g.Track("1", "A", "X"))
        assert ok and msg == "Zařazeno: X – A"
        ok, msg = await gw.submit(guest, g.Track("2", "B", "X"))
        assert not ok and "za" in msg  # cooldown
        guest.last_at -= 31
        ok, _ = await gw.submit(guest, g.Track("2", "B", "X"))
        assert ok
        guest.last_at -= 31
        ok, msg = await gw.submit(guest, g.Track("3", "C", "X"))
        assert not ok and "limit" in msg
        other = gw.guest("web_b", "Bára", "Web")
        ok, msg = await gw.submit(other, g.Track("1", "A", "X"))
        assert not ok and "zařazená" in msg  # duplicita
        assert [c[0] for c in gw.ha.calls] == ["media_player.pro_ject_jukebox_e1"] * 2
        assert gw.store.total == 2

    asyncio.run(run())


def test_submit_paused_and_blocked(gw):
    async def run():
        guest = gw.guest("web_a", "Anna", "Web")
        await gw.on_command(["enabled"], "OFF")
        ok, msg = await gw.submit(guest, g.Track("1", "A"))
        assert not ok and "pozastavená" in msg
        await gw.on_command(["enabled"], "ON")
        await gw.on_command(["guest", "web_a", "allowed"], "OFF")
        ok, msg = await gw.submit(guest, g.Track("1", "A"))
        assert not ok and "vypnuté" in msg
        assert gw.ha.calls == []

    asyncio.run(run())


def test_failed_enqueue_does_not_count(gw):
    async def run():
        gw.ha.ok = False
        guest = gw.guest("web_a", "Anna", "Web")
        ok, _ = await gw.submit(guest, g.Track("1", "A"))
        assert not ok and guest.count == 0 and gw.store.recent == []

    asyncio.run(run())


def test_commands_target_max_reset(gw):
    async def run():
        await gw.on_command(["target"], "Maxxo Soundbar")
        assert gw.store.target == "media_player.maxxo_soundbar"
        await gw.on_command(["target"], "Neexistuje")
        assert gw.store.target == "media_player.maxxo_soundbar"
        await gw.on_command(["max_per_guest"], "5.0")
        assert gw.store.max_per_guest == 5
        guest = gw.guest("web_a", "Anna", "Web")
        await gw.submit(guest, g.Track("1", "A"))
        await gw.on_command(["reset"], "PRESS")
        assert guest.count == 0 and gw.store.recent == []
        assert gw.bus.last("party_gateway/state/target") == "Maxxo Soundbar"

    asyncio.run(run())


def test_state_persists(gw, tmp_path):
    async def run():
        guest = gw.guest("web_a", "Anna", "Web")
        await gw.submit(guest, g.Track("1", "A", "X"))

    asyncio.run(run())
    again = g.Store(tmp_path / "state.json", gw.cfg)
    assert again.guests["web_a"].count == 1 and again.total == 1 and again.recent == ["am:1"]


# ---------------------------------------------------------------- AirPlay


def test_airplay_capture_flow(gw):
    async def run():
        gw.on_airplay("client_name", "Annin iPhone")
        gw.on_airplay("client_device_id", "AA:BB:CC:DD:EE:FF")
        gw.on_airplay("active_start", "")
        gw.on_airplay("artist", "AC/DC")
        gw.on_airplay("title", "Thunderstruck")
        gw.on_airplay("play_start", "")
        await asyncio.sleep(2.7)
        assert len(gw.ha.calls) == 1
        assert gw.ha.calls[0][1].id == "111"
        assert gw.bus.last("party_gateway/airplay/remote") == "pause"
        guest = gw.store.guests["ap_aa_bb_cc_dd_ee_ff"]
        assert guest.name == "Annin iPhone" and guest.source == "AirPlay" and guest.count == 1
        # stejná skladba po pauze/obnovení se znovu nezařadí
        gw.on_airplay("play_resume", "")
        await asyncio.sleep(2.7)
        assert len(gw.ha.calls) == 1

    asyncio.run(run())


def test_airplay_unknown_song_falls_back_to_name(gw):
    async def run():
        gw.on_airplay("client_name", "Petrův iPhone")
        gw.on_airplay("title", "Neznámá píseň")
        gw.on_airplay("artist", "Garážovka")
        await asyncio.sleep(2.7)
        track = gw.ha.calls[0][1]
        assert track.id is None and track.title == "Neznámá píseň" and track.artist == "Garážovka"

    asyncio.run(run())


def test_airplay_new_phone_resets_session(gw):
    async def run():
        gw.on_airplay("client_name", "Annin iPhone")
        gw.on_airplay("title", "Thunderstruck")
        gw.on_airplay("artist", "AC/DC")
        await asyncio.sleep(2.7)
        gw.on_airplay("client_name", "Petrův iPhone")
        gw.on_airplay("title", "Thunderstruck")
        gw.on_airplay("artist", "AC/DC")
        await asyncio.sleep(2.7)
        # druhý host poslal stejnou skladbu → zachyceno, ale odmítnuto jako duplicita
        assert len(gw.ha.calls) == 1
        assert "Petr" in gw.store.last_event and "zařazená" in gw.store.last_event

    asyncio.run(run())


# ---------------------------------------------------------------- discovery


def test_discovery_and_guest_removal(gw):
    async def run():
        gw.guest("web_a", "Anna", "Web")
        gw.publish_discovery()
        topics = {t for t, p, r in gw.bus.published if t.endswith("/config") and p}
        assert "homeassistant/select/party_gateway/target/config" in topics
        assert "homeassistant/switch/party_gateway/guest_web_a_allowed/config" in topics
        cfg = json.loads(gw.bus.last("homeassistant/select/party_gateway/target/config"))
        assert cfg["options"] == ["Maxxo Soundbar", "Pro-Ject Jukebox E1"]
        await gw.on_command(["guest", "web_a", "remove"], "PRESS")
        assert gw.bus.last("homeassistant/switch/party_gateway/guest_web_a_allowed/config") == ""
        assert "web_a" not in gw.store.guests

    asyncio.run(run())


# ---------------------------------------------------------------- web


def test_web_flow(gw):
    async def run():
        client = TestClient(TestServer(g.build_web(gw)))
        await client.start_server()
        try:
            r = await client.get("/")
            assert r.status == 200 and "🎉 Party" in await r.text()
            assert "pg_guest" in r.cookies
            r = await client.post("/api/lookup", json={"q": "Yesterday"})
            assert (await r.json())["results"][0]["id"] == "222"
            r = await client.post("/api/lookup", json={"q": "koukni https://open.spotify.com/track/x"})
            assert (await r.json())["results"][0]["title"] == "Bohemian Rhapsody"
            r = await client.post("/api/lookup", json={"q": "https://example.com/x"})
            assert r.status == 422
            r = await client.post("/api/request", json={"id": "333", "title": "Bohemian Rhapsody", "artist": "Queen"})
            assert r.status == 400  # bez jména
            r = await client.post("/api/request",
                                  json={"id": "333", "title": "Bohemian Rhapsody", "artist": "Queen", "name": "Jakub"})
            data = await r.json()
            assert data["ok"] and data["count"] == 1
            r = await client.get("/api/status")
            assert (await r.json())["name"] == "Jakub"
            r = await client.post("/api/request", data="{nejson", headers={"Content-Type": "application/json"})
            assert r.status == 400
        finally:
            await client.close()

    asyncio.run(run())


def test_shairport_conf():
    cfg = g.Config(party_name='🎉 "Party"')  # noqa
    conf = g.render_shairport_conf(cfg, "172.30.32.1", {"port": 1883, "username": "addons", "password": "p\"w"})
    assert 'name = "🎉 \\"Party\\"";' in conf
    assert 'password = "p\\"w";' in conf
    assert 'topic = "party_gateway/airplay";' in conf
    assert 'enable_remote = "yes";' in conf


# ---------------------------------------------------------------- odkazy bez song.link


def test_classify_url():
    assert m.classify_url("https://open.spotify.com/intl-de/track/57bg?si=x") == ("spotify", "57bg")
    assert m.classify_url("https://music.youtube.com/watch?v=v2AC41dglnM&si=x") == ("youtube", "v2AC41dglnM")
    assert m.classify_url("https://youtu.be/v2AC41dglnM") == ("youtube", "v2AC41dglnM")
    assert m.classify_url("https://www.youtube.com/shorts/abc") == ("youtube", "abc")
    assert m.classify_url("https://www.deezer.com/cs/track/3135556") == ("deezer", "3135556")
    assert m.classify_url("https://music.apple.com/cz/album/x/1?i=2") == ("apple", "2")
    assert m.classify_url("https://soundcloud.com/a/b")[0] == "soundcloud"
    assert m.classify_url("https://spotify.link/abc")[0] == "generic"


SPOTIFY_PAGE = """<html><head><title>Thunderstruck - Song, Lyrics, and Music Video by AC/DC | Spotify</title>
<meta property="og:title" content="Thunderstruck"/>
<meta property="og:description" content="AC/DC · The Razors Edge · Song · 1990"/>
<meta name="music:musician_description" content="AC/DC"/></head></html>"""


def test_spotify_meta():
    meta = m.parse_meta(SPOTIFY_PAGE)
    assert m.spotify_from_meta(meta) == ("Thunderstruck", "AC/DC")
    no_musician = {"og:title": "Nahá noc", "og:description": "Aneta Langerová · Spousta andělů · Song · 2004"}
    assert m.spotify_from_meta(no_musician) == ("Nahá noc", "Aneta Langerová")


def test_youtube_oembed_variants():
    assert m.youtube_from_oembed({"title": "AC/DC - Thunderstruck (Official Video)", "author_name": "acdcVEVO"}) == (
        "Thunderstruck", "AC/DC")
    assert m.youtube_from_oembed({"title": "Thunderstruck", "author_name": "AC/DC - Topic"}) == ("Thunderstruck", "AC/DC")
    assert m.youtube_from_oembed({"title": "Forever Young [Lyrics]", "author_name": "AlphavilleVEVO"}) == (
        "Forever Young", "Alphaville")


def test_soundcloud_and_generic():
    assert m.soundcloud_from_oembed({"title": "Track X by DJ Y", "author_name": "DJ Y"}) == ("Track X", "DJ Y")
    meta = m.parse_meta('<meta content="Thunderstruck by AC/DC" property="og:title">')
    assert m.generic_from_meta(meta) == ("Thunderstruck", "AC/DC")
    assert m.generic_from_meta({"og:title": "AC/DC - Thunderstruck"}) == ("Thunderstruck", "AC/DC")


def _resolver(tmp_path):
    cfg = g.Config()
    r = g.Resolver(session=None, cfg=cfg)
    catalog = [g.Track("111", "Thunderstruck", "AC/DC"), g.Track("999", "Thunderstruck (Live)", "AC/DC")]

    async def search(term, limit=8):
        return [g.Track("999", "Thunderstruck (Live)", "AC/DC"), g.Track("111", "Thunderstruck", "AC/DC")] \
            if "thunderstruck" in term.lower() else []

    async def fetch_page(url, *args):
        if "spotify.link" in url:
            return "https://open.spotify.com/track/57bg", ""
        if "open.spotify.com" in url:
            return url, SPOTIFY_PAGE
        return url, "<title>Nic</title>"

    async def get_json(url, params):
        if "deezer" in url:
            return {"title": "Thunderstruck", "artist": {"name": "AC/DC"}}
        if "youtube" in url:
            return {"title": "AC/DC - Thunderstruck (Official Video)", "author_name": "acdcVEVO"}
        raise AssertionError(url)

    async def lookup(apple_id):
        return g.Track(apple_id, "Z Apple", "X")

    r.search, r._fetch_page, r._get_json, r.lookup = search, fetch_page, get_json, lookup
    return r


@pytest.mark.parametrize("url", [
    "https://open.spotify.com/track/57bg?si=1",
    "https://spotify.link/zkraceny",
    "https://www.deezer.com/track/3135556",
    "https://music.youtube.com/watch?v=v2AC41dglnM",
])
def test_resolver_links_pick_studio_version(tmp_path, url):
    tracks = asyncio.run(_resolver(tmp_path).from_url(url))
    assert tracks[0].id == "111" and len(tracks) == 2


def test_resolver_apple_and_unknown(tmp_path):
    r = _resolver(tmp_path)
    assert asyncio.run(r.from_url("https://music.apple.com/cz/album/x/1?i=42"))[0].id == "42"
    with pytest.raises(RuntimeError):
        asyncio.run(r.from_url("https://example.com/nic"))


def test_next_data_and_ranking():
    page = ('<html><script id="__NEXT_DATA__" type="application/json">'
            '{"props":{"pageProps":{"state":{"data":{"entity":{"type":"track","name":"Thunderstruck",'
            '"artists":[{"name":"AC/DC","uri":"spotify:artist:x"}]}}}}}}</script></html>')
    assert m.track_from_next_data(page) == ("Thunderstruck", "AC/DC")
    assert m.track_from_next_data("<html></html>") == ("", "")
    tracks = [g.Track("1", "Thunderstruck (Live)", "AC/DC"), g.Track("2", "Thunderstruck", "AC/DC")]
    assert [t.id for t in m.rank_for_query(tracks, "acdc thunderstruck")] == ["2", "1"]
    assert [t.id for t in m.rank_for_query(tracks, "thunderstruck live")] == ["1", "2"]


def test_spotify_falls_back_to_embed(tmp_path):
    r = _resolver(tmp_path)
    embed = ('<script id="__NEXT_DATA__" type="application/json">'
             '{"a":{"entity":{"name":"Thunderstruck","artists":[{"name":"AC/DC"}]}}}</script>')
    seen = []

    async def fetch_page(url, *args):
        seen.append((url, args[0] if args else "browser"))
        return url, embed if "/embed/" in url else "<html><title>Spotify</title></html>"

    r._fetch_page = fetch_page
    tracks = asyncio.run(r.from_url("https://open.spotify.com/track/57bg"))
    assert tracks[0].id == "111"
    assert seen[0][1].startswith("facebookexternalhit") and "/embed/track/57bg" in seen[-1][0]


def test_avahi_browse_parsing():
    out = ("+;eth0;IPv4;5CC1D7244FAC\\064\\240\\159\\142\\137\\032Party;_raop._tcp;local\n"
           "=;eth0;IPv4;5CC1D7244FAC\\064\\240\\159\\142\\137\\032Party;_raop._tcp;local;party-gateway.local;"
           "192.168.0.186;5100;\"md=0,1,2\"\n"
           "=;eth0;IPv4;34363BBBE87D\\064Pro-Ject Jukebox E1;_raop._tcp;local;x.local;192.168.0.207;7000;\"\"\n")
    found = m.parse_avahi_browse(out)
    assert [f["name"] for f in found] == ["5CC1D7244FAC@🎉 Party", "34363BBBE87D@Pro-Ject Jukebox E1"]
    assert found[0]["address"] == "192.168.0.186" and found[0]["port"] == "5100"


def test_airplay_from_ha_host_is_ignored(gw, monkeypatch):
    monkeypatch.setattr(g, "HOST_IP", "192.168.0.186")

    async def run():
        gw.on_airplay("client_ip", "192.168.0.186")
        gw.on_airplay("title", "Thunderstruck")
        gw.on_airplay("artist", "AC/DC")
        await asyncio.sleep(2.7)
        assert gw.ha.calls == [] and gw.store.guests == {}

    asyncio.run(run())


def test_ma_players_and_host_names():
    found = m.ma_players(STATES, exclude_names={"🎉 Party"})
    assert found == {"media_player.maxxo_soundbar": "Maxxo Soundbar",
                     "media_player.pro_ject_jukebox_e1": "Pro-Ject Jukebox E1"}
    dup = m.ma_players([
        {"entity_id": "media_player.a", "state": "idle", "attributes": {"friendly_name": "Obývák", "mass_player_type": "player"}},
        {"entity_id": "media_player.b", "state": "idle", "attributes": {"friendly_name": "Obývák", "mass_player_type": "group"}},
    ])
    assert set(dup.values()) == {"Obývák (media_player.a)", "Obývák (media_player.b)"}
    assert m.pretty_host("Theodors-iPhone.local") == "Theodors iPhone"
    assert m.pretty_host("Annas-iPhone-2.local.") == "Annas iPhone"


def test_default_target_and_autoplay(gw):
    assert gw.store.target == "media_player.pro_ject_jukebox_e1"
    assert gw.bus.last("party_gateway/state/target") == "Pro-Ject Jukebox E1"

    async def run():
        guest = gw.guest("web_a", "Anna", "Web")
        await gw.submit(guest, g.Track("1", "A"))
        assert gw.ha.services == [("media_player", "media_play", {"entity_id": "media_player.pro_ject_jukebox_e1"})]
        gw.ha.player_state = "playing"
        guest.last_at -= 31
        await gw.submit(guest, g.Track("2", "B"))
        gw.ha.player_state = "paused"
        other = gw.guest("web_b", "Bára", "Web")
        await gw.submit(other, g.Track("3", "C"))
        assert len(gw.ha.services) == 1  # hraje nebo ručně pozastaveno → nespouštět
        await gw.on_command(["autoplay"], "OFF")
        gw.ha.player_state = "idle"
        third = gw.guest("web_c", "Cyril", "Web")
        await gw.submit(third, g.Track("4", "D"))
        assert len(gw.ha.services) == 1 and gw.bus.last("party_gateway/state/autoplay") == "OFF"

    asyncio.run(run())


def test_airplay_guest_named_from_mdns(gw):
    gw.names["192.168.2.37"] = "Theodors iPhone"

    async def run():
        gw.on_airplay("client_ip", "192.168.2.37")
        gw.on_airplay("title", "Thunderstruck")
        gw.on_airplay("artist", "AC/DC")
        await asyncio.sleep(2.7)
        guest = gw.store.guests["ap_192_168_2_37"]
        assert guest.name == "Theodors iPhone"

    asyncio.run(run())


def test_old_receiver_names_excluded(tmp_path):
    cfg = g.Config(party_name="Party Platform Remix")
    store = g.Store(tmp_path / "state.json", cfg)
    store.own_names.append(cfg.party_name)
    gateway = g.Gateway(cfg, store, FakeHA(), FakeResolver())
    gateway.bus = FakeBus()
    asyncio.run(gateway.refresh_players())
    assert "media_player.party" not in gateway.players  # „🎉 Party“ = dřívější jméno přijímače
    store.save()
    assert "Party Platform Remix" in g.Store(tmp_path / "state.json", cfg).own_names
