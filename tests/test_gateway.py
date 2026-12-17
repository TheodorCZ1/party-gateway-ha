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
    """Home Assistant + Music Assistant: fronta hlavního reproduktoru, skupiny, přesun fronty."""

    def __init__(self, ok=True):
        self.calls = []
        self.services = []
        self.ok = ok
        self.player_state = "idle"
        self.items = []  # položky fronty (dict jako v music_assistant.get_queue)
        self.ci = None  # current_index
        self.ended = False
        self.elapsed = 0
        self.position = 0
        self.n = 0
        self.groups = {}  # leader → [členové]
        self.unavailable = set()
        self.no_group = {"media_player.google_home_mini_2"}  # jiný protokol než AirPlay
        self.last_error = ""

    # fronta
    def _item(self, track):
        self.n += 1
        artists = [{"name": track.artist, "uri": "", "media_type": "artist"}] if track.artist else []
        return {"queue_item_id": f"q{self.n}", "name": f"{track.artist} - {track.title}", "duration": 200,
                "media_item": {"media_type": "track", "uri": f"apple_music://track/{track.id}" if track.id else
                               f"apple_music://track/x{self.n}", "name": track.title, "version": "",
                               "image": f"http://ma/img/{self.n}.jpg", "artists": artists,
                               "album": {"name": track.album or "Album", "uri": "", "image": None}}}

    async def enqueue(self, player, track):
        self.calls.append((player, track))
        if not self.ok:
            return False, "chyba"
        self.items.append(self._item(track))
        return True, ""

    async def get_queue(self, entity_id, limit=0, offset=0):
        out = {"queue_id": "pl1", "active": True, "name": "Pro-Ject", "items": len(self.items),
               "shuffle_enabled": False, "repeat_mode": "off", "current_index": self.ci,
               "elapsed_time": self.elapsed,
               "current_item": self.items[self.ci] if self.ci is not None else None, "next_item": None}
        if limit:
            out["queue_items"] = self.items[offset:offset + limit]
        return out

    def finish(self):
        """Aktuální skladba dohrála; na konci fronty MA zůstane stát na poslední položce."""
        if self.ci is not None and self.ci + 1 < len(self.items):
            self.ci += 1
        else:
            self.player_state = "idle"
            self.ended = True

    def clear(self):
        self.items, self.ci, self.ended, self.player_state = [], None, False, "idle"

    def members(self, e):
        for leader, ms in self.groups.items():
            if e == leader or e in ms:
                return [leader] + ms
        return []

    async def state(self, entity_id):
        return {"entity_id": entity_id, "state": self.player_state,
                "attributes": {"media_position": self.position, "group_members": self.members(entity_id)}}

    async def states(self):
        out = []
        for st in STATES:
            st = json.loads(json.dumps(st))
            st["attributes"]["group_members"] = self.members(st["entity_id"])
            if st["entity_id"] in self.unavailable:
                st["state"] = "unavailable"
            elif st["entity_id"] == "media_player.pro_ject_jukebox_e1" or self.members(st["entity_id"]):
                st["state"] = self.player_state
            out.append(st)
        return out

    async def call(self, domain, service, data):
        self.services.append((domain, service, data))
        e = data.get("entity_id")
        if service == "media_play" and self.items:
            if self.ended or self.ci is None:
                self.ci = 0  # MA: skončená fronta hraje znovu od začátku
            self.ended = False
            self.player_state = "playing"
        elif service == "media_next_track" and self.ci is not None and self.ci + 1 < len(self.items):
            self.ci += 1
            self.ended = False
            self.player_state = "playing"
        elif service == "join":
            # jako MA: nespojitelný reproduktor tiše vynechá, služba skončí bez chyby
            ms = self.groups.setdefault(e, [])
            ms += [x for x in data["group_members"] if x not in ms and x not in self.no_group]
        elif service == "unjoin":
            for leader, ms in list(self.groups.items()):
                if e in ms:
                    ms.remove(e)
                if e == leader:
                    del self.groups[leader]
        return True


STATES = [
    {"entity_id": "media_player.pro_ject_jukebox_e1", "state": "idle",
     "attributes": {"friendly_name": "Pro-Ject Jukebox E1", "mass_player_type": "player"}},
    {"entity_id": "media_player.maxxo_soundbar", "state": "idle",
     "attributes": {"friendly_name": "Maxxo Soundbar", "mass_player_type": "player"}},
    {"entity_id": "media_player.google_home_mini_2", "state": "idle",
     "attributes": {"friendly_name": "Google Home Mini", "mass_player_type": "player"}},
    {"entity_id": "media_player.party", "state": "idle",
     "attributes": {"friendly_name": "🎉 Party", "mass_player_type": "player"}},
    {"entity_id": "media_player.theo_appletv_4k_2", "state": "unavailable",
     "attributes": {"friendly_name": "Theo - AppleTV 4K", "mass_player_type": "player"}},
    {"entity_id": "media_player.obyvak_pro_ject_jukebox_e1", "state": "idle",
     "attributes": {"friendly_name": "Pro-Ject Jukebox E1"}},
]


class FakeResolver:
    def __init__(self):
        self.catalog = {("thunderstruck", "ac dc"): g.Track("111", "Thunderstruck", "AC/DC"),
                        ("nezvladam", "gufrau marie april"): g.Track("555", "nezvládám", "GUFRAU & Marie April"),
                        ("mockingbird", "eminem"): g.Track("777", "Mockingbird", "Eminem")}

    async def from_metadata(self, title, artist, album=""):
        return self.catalog.get((m.norm(title), m.norm(artist)))

    async def search(self, term, limit=8):
        return [g.Track("222", "Yesterday", "The Beatles")] if "yesterday" in term.lower() else []

    async def from_url(self, url):
        if "spotify" in url:
            return [g.Track("333", "Bohemian Rhapsody", "Queen",
                            artwork="https://is1-ssl.mzstatic.com/a/100x100bb.jpg")]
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


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(g, "STEP", 0.01)
    monkeypatch.setattr(g, "REPLAY_WINDOW", 1.0)


@pytest.fixture
def gw(tmp_path):
    cfg = g.Config(cooldown_seconds=30, max_requests_per_guest=3)
    store = g.Store(tmp_path / "state.json", cfg)
    gateway = g.Gateway(cfg, store, FakeHA(), FakeResolver())
    gateway.bus = FakeBus()
    asyncio.run(gateway.refresh_players())
    return gateway


def web_guest(gw, gid="web_a", person="Anna", ip=""):
    return gw.guest(gid, channel="Web", person=person, ip=ip, device="iPhone")


def statuses(gw):
    return [(r.title, r.status) for r in gw.store.requests]


def progress(seconds):
    start = 1_000_000
    return f"{start}/{start + int(seconds * 44100)}/{start + 200 * 44100}"


async def drain(gw):
    if not getattr(gw, "_worker", None) or gw._worker.done():
        gw._worker = asyncio.create_task(gw.capture_worker())
    await asyncio.sleep(2.7)
    await asyncio.wait_for(gw.captures.join(), 10)


async def capture(gw, title, artist, ip="192.168.2.37", device_id="AA:BB", name="Annin iPhone", position=0.3,
                  album=""):
    """Stejné pořadí jako metadatová roura: klient, metadata skladby, pozice, start přehrávání."""
    gw.on_airplay("client_ip", ip)
    gw.on_airplay("client_device_id", device_id)
    gw.on_airplay("client_name", name)
    gw.on_airplay("active_start", "")
    gw.on_airplay("metadata_start", "")
    gw.on_airplay("artist", artist)
    gw.on_airplay("title", title)
    gw.on_airplay("album", album)
    gw.on_airplay("metadata_end", "")
    if position is not None:
        gw.on_airplay("progress", progress(position))
    gw.on_airplay("play_start", "")
    await drain(gw)


# ---------------------------------------------------------------- pravidla


def test_cooldown_waits_instead_of_rejecting(gw):
    async def run():
        anna = web_guest(gw)
        ok, msg, req = await gw.submit(anna, g.Track("1", "A", "X"), "Spotify")
        assert ok and msg.startswith("Zařazeno: X – A") and req.qid == "q1" and req.source == "Spotify"
        ok, msg, req_b = await gw.submit(anna, g.Track("2", "B", "X"), "Hledání")
        assert ok and "se přidá za" in msg and req_b.status == "waiting"
        ok, msg, req_c = await gw.submit(anna, g.Track("3", "C", "X"), "Hledání")
        assert ok and req_c.status == "waiting"
        ok, msg, _ = await gw.submit(anna, g.Track("4", "D", "X"), "Hledání")
        assert not ok and "limit" in msg  # 1 ve frontě + 2 čekají = limit 3
        tv = gw.tv_state()
        assert [w["title"] for w in tv["waiting"]] == ["B", "C"] and tv["waiting"][1]["eta"] > tv["waiting"][0]["eta"]
        await gw.release_waiting()
        assert req_b.status == "waiting"  # odstup ještě neuplynul
        anna.last_at -= 31
        await gw.release_waiting()
        assert req_b.status == "queued" and req_c.status == "waiting"
        anna.last_at -= 31
        await gw.release_waiting()
        assert req_c.status == "queued" and gw.store.total == 3
        assert [c[1].title for c in gw.ha.calls] == ["A", "B", "C"]

    asyncio.run(run())


def test_duplicates(gw):
    async def run():
        anna, bara = web_guest(gw), web_guest(gw, "web_b", "Bára")
        await gw.submit(anna, g.Track("1", "A", "X"), "Spotify")  # hraje
        anna.last_at -= 31
        await gw.submit(anna, g.Track("2", "B", "X"), "Spotify")  # ve frontě #1
        ok, msg, req = await gw.submit(bara, g.Track("2", "B", "X"), "Hledání")
        assert not ok and "už je ve frontě (#1)" in msg and req.code == "duplicate"
        ok, msg, req = await gw.submit(bara, g.Track("1", "A", "X"), "Hledání")
        assert not ok and "právě hraje" in msg
        # vlastní skladba znovu (obnovení po pauze) → žádný nový záznam
        n = len(gw.store.requests)
        ok, msg, req = await gw.submit(anna, g.Track("2", "B", "X"), "Spotify")
        assert not ok and req is None and len(gw.store.requests) == n
        tv = gw.tv_state()
        bara_tv = next(x for x in tv["guests"] if x["gid"] == "web_b")
        assert bara_tv["requests"][-1]["status_text"] == "Už ve frontě"
        # po dohrání jde stejná skladba přidat znovu
        gw.ha.finish()
        await gw.refresh_queue()
        gw.ha.finish()
        await gw.refresh_queue()
        ok, msg, _ = await gw.submit(bara, g.Track("1", "A", "X"), "Hledání")
        assert ok

    asyncio.run(run())


def test_waiting_song_queued_by_someone_else_meanwhile(gw):
    async def run():
        anna, bara = web_guest(gw), web_guest(gw, "web_b", "Bára")
        await gw.submit(anna, g.Track("1", "A"), "Hledání")
        _, _, req = await gw.submit(anna, g.Track("2", "B"), "Hledání")
        assert req.status == "waiting"
        ok, msg, _ = await gw.submit(bara, g.Track("2", "B"), "Hledání")
        assert not ok and "ve frontě" in msg  # čekající skladba se počítá jako zabraná

    asyncio.run(run())


def test_submit_paused_and_blocked(gw):
    async def run():
        guest = web_guest(gw)
        await gw.on_command(["enabled"], "OFF")
        ok, msg, req = await gw.submit(guest, g.Track("1", "A"), "Hledání")
        assert not ok and "pozastavená" in msg and req.status == "rejected"
        assert gw.tv_state()["guests"][0]["requests"][-1]["status_text"] == "Pozastaveno"
        await gw.on_command(["enabled"], "ON")
        await gw.on_command(["guest", "web_a", "allowed"], "OFF")
        ok, msg, _ = await gw.submit(guest, g.Track("1", "A"), "Hledání")
        assert not ok and "vypnuté" in msg
        assert gw.ha.calls == []

    asyncio.run(run())


def test_failed_enqueue_does_not_count(gw):
    async def run():
        gw.ha.ok = False
        guest = web_guest(gw)
        ok, _, req = await gw.submit(guest, g.Track("1", "A"), "Hledání")
        assert not ok and guest.count == 0 and req.status == "failed"

    asyncio.run(run())


def test_commands_max_cooldown_reset_new_party(gw):
    async def run():
        await gw.on_command(["max_per_guest"], "5.0")
        assert gw.store.max_per_guest == 5
        await gw.on_command(["cooldown"], "10")
        assert gw.store.cooldown == 10 and gw.bus.last("party_gateway/state/cooldown") == 10
        guest = web_guest(gw)
        await gw.submit(guest, g.Track("1", "A"), "Hledání")
        await gw.on_command(["reset"], "PRESS")
        assert guest.count == 0 and guest.last_at == 0
        await gw.on_command(["new_party"], "PRESS")
        assert gw.store.guests == {} and gw.store.requests == [] and gw.store.total == 0
        assert gw.bus.last("homeassistant/switch/party_gateway/guest_web_a_allowed/config") == ""

    asyncio.run(run())


def test_state_persists(gw, tmp_path):
    async def run():
        guest = web_guest(gw)
        await gw.submit(guest, g.Track("1", "A", "X"), "Deezer")
        await gw.submit(guest, g.Track("2", "B", "X"), "Deezer")

    asyncio.run(run())
    again = g.Store(tmp_path / "state.json", gw.cfg)
    assert again.guests["web_a"].count == 1 and again.total == 1 and again.cooldown == 30
    assert [(r.title, r.source, r.status) for r in again.requests] == [("A", "Deezer", "playing"),
                                                                      ("B", "Deezer", "waiting")]
    assert again.targets == ["media_player.pro_ject_jukebox_e1"]


def test_old_state_file_loads(tmp_path):
    (tmp_path / "state.json").write_text(json.dumps({
        "enabled": True, "target": "media_player.pro_ject_jukebox_e1", "recent": ["am:1"],
        "guests": [{"gid": "ap_x", "name": "Theo  iPhone", "source": "AirPlay", "count": 2, "allowed": True,
                    "last_request": "", "last_at": 0}]}))
    store = g.Store(tmp_path / "state.json", g.Config())
    assert store.guests["ap_x"].count == 2 and store.requests == [] and store.targets == []


# ---------------------------------------------------------------- reproduktory


def test_speakers_take_over_existing_ma_group(tmp_path):
    ha = FakeHA()
    ha.groups = {"media_player.maxxo_soundbar": ["media_player.pro_ject_jukebox_e1"]}
    store = g.Store(tmp_path / "state.json", g.Config())
    store.target = "media_player.maxxo_soundbar"
    gateway = g.Gateway(g.Config(), store, ha, FakeResolver())
    gateway.bus = FakeBus()
    asyncio.run(gateway.refresh_players())
    assert store.targets == ["media_player.maxxo_soundbar", "media_player.pro_ject_jukebox_e1"]
    assert gateway.target_label() == "Maxxo Soundbar + Pro-Ject Jukebox E1"
    assert gateway.bus.last("party_gateway/state/speaker_pro_ject_jukebox_e1") == "ON"
    assert gateway.bus.last("party_gateway/state/speaker_google_home_mini_2") == "OFF"
    assert gateway.bus.last("homeassistant/select/party_gateway/target/config") == ""


def test_speaker_switches_join_and_unjoin(gw):
    async def run():
        pro, maxxo = "media_player.pro_ject_jukebox_e1", "media_player.maxxo_soundbar"
        await gw.on_command(["speaker", maxxo], "ON")
        assert gw.ha.groups == {pro: [maxxo]} and gw.store.targets == [pro, maxxo]
        assert gw.bus.last("party_gateway/state/target") == "Pro-Ject Jukebox E1 + Maxxo Soundbar"
        # Google Home Mini (Chromecast) s AirPlay spojit nejde
        await gw.on_command(["speaker", "media_player.google_home_mini_2"], "ON")
        assert gw.store.targets == [pro, maxxo] and "nejde spojit" in gw.store.last_event
        assert gw.bus.last("party_gateway/state/speaker_google_home_mini_2") == "OFF"
        await gw.on_command(["speaker", maxxo], "OFF")
        assert gw.ha.groups.get(pro, []) == [] and gw.store.targets == [pro]
        await gw.on_command(["speaker", pro], "OFF")  # poslední vypnout nejde
        assert gw.store.targets == [pro] and "Aspoň jeden" in gw.store.last_event

    asyncio.run(run())


def test_removing_leader_moves_queue(gw):
    async def run():
        pro, maxxo = "media_player.pro_ject_jukebox_e1", "media_player.maxxo_soundbar"
        await gw.on_command(["speaker", maxxo], "ON")
        await gw.submit(web_guest(gw), g.Track("1", "A"), "Hledání")
        await gw.on_command(["speaker", pro], "OFF")
        assert gw.store.target == maxxo and gw.store.targets == [maxxo]
        transfer = [s for s in gw.ha.services if s[1] == "transfer_queue"]
        assert transfer and transfer[0][2] == {"entity_id": maxxo, "source_player": pro, "auto_play": True}

    asyncio.run(run())


def test_member_back_online_rejoins(gw):
    async def run():
        pro, maxxo = "media_player.pro_ject_jukebox_e1", "media_player.maxxo_soundbar"
        await gw.on_command(["speaker", maxxo], "ON")
        gw.ha.groups[pro].remove(maxxo)  # Maxxo se vypnul a vypadl ze skupiny
        gw.ha.unavailable.add(maxxo)
        await gw.refresh_players()
        assert gw.ha.groups[pro] == [] and maxxo in gw.store.targets
        gw.ha.unavailable.discard(maxxo)
        await gw.refresh_players()
        assert gw.ha.groups[pro] == [maxxo]

    asyncio.run(run())


# ---------------------------------------------------------------- fronta MA


def test_queue_statuses_follow_music_assistant(gw):
    async def run():
        anna, bara = web_guest(gw), web_guest(gw, "web_b", "Bára")
        await gw.submit(anna, g.Track("1", "A", "X"), "Spotify")  # spustí se
        await gw.submit(bara, g.Track("2", "B", "Y"), "YouTube Music")
        assert gw.snap["playing"]["title"] == "A" and [i["title"] for i in gw.snap["upcoming"]] == ["B"]
        assert statuses(gw) == [("A", "playing"), ("B", "queued")]
        gw.ha.finish()
        await gw.refresh_queue()
        assert statuses(gw) == [("A", "played"), ("B", "playing")]
        gw.ha.clear()
        await gw.refresh_queue()
        assert statuses(gw) == [("A", "played"), ("B", "played")]
        anna.last_at -= 31
        await gw.submit(anna, g.Track("3", "C", "X"), "Spotify")
        assert gw.ha.services[-1][1] == "media_play" and statuses(gw)[-1] == ("C", "playing")

    asyncio.run(run())


def test_removed_from_queue(gw):
    async def run():
        gw.ha.player_state = "playing"
        gw.ha.items.append(gw.ha._item(g.Track("9", "Z", "Q")))
        gw.ha.ci = 0
        await gw.submit(web_guest(gw), g.Track("1", "A", "X"), "Spotify")
        assert statuses(gw) == [("A", "queued")] and gw.store.requests[0].qid == "q2"
        await gw.refresh_queue()
        gw.ha.items.pop()
        await gw.refresh_queue()
        assert statuses(gw) == [("A", "removed")]

    asyncio.run(run())


def test_autoplay_after_queue_ended_does_not_restart_history(gw):
    async def run():
        anna = web_guest(gw)
        await gw.submit(anna, g.Track("1", "A"), "Hledání")
        gw.ha.finish()
        assert gw.ha.ended and gw.ha.player_state == "idle"
        await gw.refresh_queue()
        assert statuses(gw) == [("A", "played")]
        bara = web_guest(gw, "web_b", "Bára")
        ok, msg, req = await gw.submit(bara, g.Track("2", "B"), "Hledání")
        assert ok and "pouštím" in msg
        assert gw.ha.services[-1][1] == "media_next_track"
        assert gw.ha.items[gw.ha.ci]["media_item"]["name"] == "B" and req.status == "playing"

    asyncio.run(run())


def test_autoplay_respects_pause_and_switch(gw):
    async def run():
        guest = web_guest(gw)
        await gw.submit(guest, g.Track("1", "A"), "Hledání")
        assert [s[1] for s in gw.ha.services] == ["media_play"]
        gw.ha.player_state = "paused"
        other = web_guest(gw, "web_b", "Bára")
        await gw.submit(other, g.Track("3", "C"), "Hledání")
        assert len(gw.ha.services) == 1
        await gw.on_command(["autoplay"], "OFF")
        gw.ha.player_state = "idle"
        third = web_guest(gw, "web_c", "Cyril")
        await gw.submit(third, g.Track("4", "D"), "Hledání")
        assert len(gw.ha.services) == 1 and gw.bus.last("party_gateway/state/autoplay") == "OFF"

    asyncio.run(run())


def test_tv_state(gw):
    async def run():
        gw.names["192.168.2.37"] = "Annin iPhone"
        await capture(gw, "Thunderstruck", "AC/DC")
        web = gw.guest("web_b", channel="Web", person="Bára", ip="192.168.2.50", device="Android")
        await gw.submit(web, g.Track("333", "Bohemian Rhapsody", "Queen",
                                     artwork="https://is1-ssl.mzstatic.com/a/100x100bb.jpg"), "Spotify")
        tv = gw.tv_state()
        assert tv["playing"]["title"] == "Thunderstruck" and tv["playing"]["by"]["name"] == "Annin iPhone"
        assert tv["playing"]["by"]["source"] == "AirPlay"
        q = tv["queue"][0]
        assert q["title"] == "Bohemian Rhapsody" and q["pos"] == 1 and q["by"]["name"] == "Bára"
        assert q["by"]["source"] == "Spotify" and q["eta"] > tv["now"]
        assert {x["name"] for x in tv["guests"]} == {"Annin iPhone", "Bára"}
        anna = next(x for x in tv["guests"] if x["name"] == "Annin iPhone")
        assert anna["airplay_now"] and anna["requests"][0]["status"] == "playing"
        assert gw.store.requests[1].artwork.endswith("/600x600bb.jpg")

    asyncio.run(run())


# ---------------------------------------------------------------- AirPlay


def test_airplay_capture_flow(gw):
    async def run():
        await capture(gw, "Thunderstruck", "AC/DC", device_id="AA:BB:CC:DD:EE:FF")
        assert len(gw.ha.calls) == 1 and gw.ha.calls[0][1].id == "111"
        assert gw.bus.last("party_gateway/airplay/remote") == "pause"
        guest = gw.store.guests["ap_aa_bb_cc_dd_ee_ff"]
        assert guest.name == "Annin iPhone" and guest.source == "AirPlay" and guest.count == 1

    asyncio.run(run())


def test_airplay_song_already_playing_when_connecting_is_ignored(gw):
    """Připojení k „Party“ uprostřed skladby: ta se nepřidá, až nově spuštěná ano."""
    async def run():
        await capture(gw, "Thunderstruck", "AC/DC", position=74)
        assert gw.ha.calls == [] and gw.store.requests == []
        assert "je připojený přes AirPlay" in gw.store.last_event
        assert gw.bus.last("party_gateway/airplay/remote") == "pause"  # uvolnit přijímač
        # host pustí jinou skladbu od začátku
        gw.on_airplay("metadata_start", "")
        gw.on_airplay("title", "nezvládám")
        gw.on_airplay("artist", "GUFRAU & Marie April")
        gw.on_airplay("metadata_end", "")
        gw.on_airplay("progress", progress(0.1))
        await drain(gw)
        assert [c[1].title for c in gw.ha.calls] == ["nezvládám"]

    asyncio.run(run())


def test_new_events_do_not_cancel_running_capture(gw):
    """Do 0.3.2 nová metadata zrušila rozpracované zařazení (Karel 16:36, Mockingbird 16:32)."""
    async def run():
        slow = gw.ha.enqueue

        async def slow_enqueue(player, track):
            await asyncio.sleep(3)
            return await slow(player, track)

        gw.ha.enqueue = slow_enqueue
        gw._worker = asyncio.create_task(gw.capture_worker())
        gw.on_airplay("client_ip", "192.168.2.37")
        gw.on_airplay("title", "Thunderstruck")
        gw.on_airplay("artist", "AC/DC")
        gw.on_airplay("progress", progress(0))
        await asyncio.sleep(3.0)  # zachyceno, zařazování běží
        gw.on_airplay("play_resume", "")  # iOS po pauze pošle další události
        gw.on_airplay("title", "Thunderstruck")
        await asyncio.sleep(3.5)
        await asyncio.wait_for(gw.captures.join(), 10)
        assert statuses(gw) == [("Thunderstruck", "playing")]
        assert gw.store.last_event.startswith("✅")

    asyncio.run(run())


def test_airplay_resume_of_own_song_adds_no_row(gw):
    async def run():
        await capture(gw, "nezvládám", "GUFRAU & Marie April")
        await asyncio.sleep(1.1)
        gw.on_airplay("progress", progress(3))
        gw.on_airplay("play_resume", "")
        await drain(gw)
        assert len(gw.ha.calls) == 1 and statuses(gw) == [("nezvládám", "playing")]

    asyncio.run(run())


def test_airplay_youtube_topic_artist(gw):
    async def run():
        await capture(gw, "Mockingbird", "Eminem - Topic")
        assert gw.ha.calls[0][1].id == "777" and gw.store.requests[0].source == "YouTube Music"

    asyncio.run(run())


def test_airplay_unknown_song_falls_back_to_name(gw):
    async def run():
        await capture(gw, "Neznámá píseň", "Garážovka", name="Petrův iPhone")
        track = gw.ha.calls[0][1]
        assert track.id is None and track.title == "Neznámá píseň" and track.artist == "Garážovka"

    asyncio.run(run())


def test_airplay_new_phone_resets_session(gw):
    async def run():
        await capture(gw, "Thunderstruck", "AC/DC")
        await capture(gw, "Thunderstruck", "AC/DC", ip="192.168.2.40", device_id="CC:DD", name="Petrův iPhone")
        assert len(gw.ha.calls) == 1
        assert "Petrův iPhone" in gw.store.last_event and "právě hraje" in gw.store.last_event

    asyncio.run(run())


def test_web_and_airplay_from_same_phone_merge(gw):
    async def run():
        gw.names["192.168.2.37"] = "Annin iPhone"
        await capture(gw, "Thunderstruck", "AC/DC")
        web = gw.guest("web_zz", channel="Web", person="Anna", ip="192.168.2.37", device="iPhone")
        assert web.gid == "ap_aa_bb" and web.source == "AirPlay + Web" and web.person == "Anna"
        assert gw.guest("web_zz", channel="Web").gid == "ap_aa_bb"
        assert len(gw.store.guests) == 1

    asyncio.run(run())


# ---------------------------------------------------------------- discovery


def test_discovery_and_guest_removal(gw):
    async def run():
        web_guest(gw)
        gw.publish_discovery()
        topics = {t for t, p, r in gw.bus.published if t.endswith("/config") and p}
        assert "homeassistant/switch/party_gateway/speaker_maxxo_soundbar/config" in topics
        assert "homeassistant/number/party_gateway/cooldown/config" in topics
        assert "homeassistant/button/party_gateway/new_party/config" in topics
        assert "homeassistant/switch/party_gateway/guest_web_a_allowed/config" in topics
        assert "homeassistant/switch/party_gateway/speaker_party/config" not in topics
        cfg = json.loads(gw.bus.last("homeassistant/switch/party_gateway/speaker_maxxo_soundbar/config"))
        assert cfg["name"] == "Reproduktor Maxxo Soundbar"
        assert cfg["command_topic"] == "party_gateway/cmd/speaker/media_player.maxxo_soundbar"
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
            data = await r.json()
            assert data["results"][0]["id"] == "222" and data["source"] == "Hledání"
            r = await client.post("/api/lookup", json={"q": "koukni https://open.spotify.com/track/x"})
            data = await r.json()
            assert data["results"][0]["title"] == "Bohemian Rhapsody" and data["source"] == "Spotify"
            r = await client.post("/api/lookup", json={"q": "https://example.com/x"})
            assert r.status == 422
            r = await client.post("/api/request", json={"id": "333", "title": "Bohemian Rhapsody", "artist": "Queen"})
            assert r.status == 400
            r = await client.post("/api/request", json={
                "id": "333", "title": "Bohemian Rhapsody", "artist": "Queen", "name": "  Jakub ",
                "artwork": "https://is1-ssl.mzstatic.com/a/100x100bb.jpg"})
            data = await r.json()
            assert data["ok"] and data["count"] == 1
            req = gw.store.requests[-1]
            assert req.source == "Spotify" and req.artwork.endswith("600x600bb.jpg")
            r = await client.post("/api/request", json={"id": "222", "title": "Yesterday", "artist": "The Beatles",
                                                        "name": "Jakub"})
            data = await r.json()
            assert data["ok"] and "se přidá za" in data["message"]
            r = await client.get("/api/status")
            st = await r.json()
            assert st["name"] == "Jakub" and [x["status"] for x in st["mine"]] == ["Čeká", "Hraje"]
            r = await client.post("/api/request", data="{nejson", headers={"Content-Type": "application/json"})
            assert r.status == 400
            r = await client.get("/tv")
            assert r.status == 200 and "api/tv" in await r.text()
            r = await client.get("/", headers={"X-Ingress-Path": "/api/hassio_ingress/abc"})
            assert "api/tv" in await r.text()
            r = await client.get("/api/tv")
            tv = await r.json()
            assert tv["playing"]["title"] == "Bohemian Rhapsody" and tv["guests"][0]["name"] == "Jakub"
            assert tv["waiting"][0]["title"] == "Yesterday"
        finally:
            await client.close()

    asyncio.run(run())


def test_qr_svg(monkeypatch):
    svg = g.qr_svg("http://192.168.0.186:8099/")
    assert svg.startswith("<svg") and "viewBox" in svg


def test_helpers():
    assert m.pretty_host("Theo--iPhone-19-Pro.local") == "Theo iPhone 19 Pro"
    assert m.source_from_url("https://music.youtube.com/watch?v=x") == "YouTube Music"
    assert m.source_from_url("https://youtu.be/x") == "YouTube"
    assert m.source_from_url("https://spotify.link/abc") == "Spotify"
    assert m.source_from_url("https://tidal.com/browse/track/1") == "Tidal"
    assert m.device_from_user_agent("Mozilla/5.0 (iPhone; CPU iPhone OS 26_1 like Mac OS X)") == "iPhone"
    assert m.device_from_user_agent("Mozilla/5.0 (Linux; Android 15; Pixel 9)") == "Android"
    assert m.big_artwork("https://x/a/100x100bb.jpg") == "https://x/a/600x600bb.jpg"
    v = m.queue_item_view({"queue_item_id": "q", "name": "A - B", "duration": None, "media_item": None})
    assert (v["title"], v["artist"], v["duration"]) == ("B", "A", 0)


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


def test_ma_players_and_host_names():
    found = m.ma_players(STATES, exclude_names={"🎉 Party"})
    assert found == {"media_player.google_home_mini_2": "Google Home Mini",
                     "media_player.maxxo_soundbar": "Maxxo Soundbar",
                     "media_player.pro_ject_jukebox_e1": "Pro-Ject Jukebox E1"}
    dup = m.ma_players([
        {"entity_id": "media_player.a", "state": "idle", "attributes": {"friendly_name": "Obývák", "mass_player_type": "player"}},
        {"entity_id": "media_player.b", "state": "idle", "attributes": {"friendly_name": "Obývák", "mass_player_type": "group"}},
    ])
    assert set(dup.values()) == {"Obývák (media_player.a)", "Obývák (media_player.b)"}
    assert m.pretty_host("Theodors-iPhone.local") == "Theodors iPhone"
    assert m.pretty_host("Annas-iPhone-2.local.") == "Annas iPhone"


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


def test_requests_from_ha_host_are_not_merged(gw, monkeypatch):
    monkeypatch.setattr(g, "HOST_IP", "192.168.0.186")
    assert gw.guest_ip("192.168.0.186") == "" and gw.guest_ip("172.30.32.2") == ""
    assert gw.guest_ip("192.168.2.21") == "192.168.2.21"
    assert asyncio.run(gw.lookup_name("192.168.0.186")) == ""


def test_autoplay_starts_fresh_song_from_beginning(gw):
    async def run():
        gw.ha.position = 107  # MA navázal na dřívější pozici stejné skladby
        ok, msg, _ = await gw.submit(web_guest(gw), g.Track("1", "A"), "Hledání")
        assert ok and msg.endswith("a pouštím ji")
        assert ("media_player", "media_seek", {"entity_id": "media_player.pro_ject_jukebox_e1", "seek_position": 0}) \
            in gw.ha.services

    asyncio.run(run())


def test_autoplay_message_when_older_item_starts(gw):
    async def run():
        await gw.on_command(["autoplay"], "OFF")
        await gw.submit(web_guest(gw), g.Track("1", "A"), "Hledání")
        await gw.on_command(["autoplay"], "ON")
        ok, msg, _ = await gw.submit(web_guest(gw, "web_b", "Bára"), g.Track("2", "B"), "Hledání")
        assert ok and msg.endswith("ve frontě #1 (spouštím frontu)")

    asyncio.run(run())


def test_airplay_from_ha_host_is_ignored(gw, monkeypatch):
    monkeypatch.setattr(g, "HOST_IP", "192.168.0.186")

    async def run():
        await capture(gw, "Thunderstruck", "AC/DC", ip="192.168.0.186")
        assert gw.ha.calls == [] and gw.store.guests == {}

    asyncio.run(run())


def test_airplay_guest_named_from_mdns(gw):
    gw.names["192.168.2.37"] = "Theodors iPhone"

    async def run():
        gw.on_airplay("client_ip", "192.168.2.37")
        gw.on_airplay("title", "Thunderstruck")
        gw.on_airplay("artist", "AC/DC")
        await drain(gw)
        guest = gw.store.guests["ap_192_168_2_37"]
        assert guest.name == "Theodors iPhone" and guest.device == "iPhone"

    asyncio.run(run())


def test_pipe_parsing_and_progress():
    import base64
    items = "".join(
        f"<item><type>{t.encode().hex()}</type><code>{c.encode().hex()}</code><length>{len(d)}</length>"
        + (f'\n<data encoding="base64">\n{base64.b64encode(d).decode()}</data>' if d else "") + "</item>\n"
        for t, c, d in [("ssnc", "clip", b"192.168.0.34"), ("core", "minm", "Óda na radost".encode()),
                        ("core", "mper", bytes.fromhex("0000000000000C85")), ("ssnc", "prgr", b"100/441100/900000"),
                        ("ssnc", "PICT", b""), ("core", "asgn", b"Classical")])
    events, rest = m.parse_pipe(items + "<item><type>636f")
    assert events == [("client_ip", "192.168.0.34"), ("title", "Óda na radost"), ("track_id", "0000000000000C85"),
                      ("progress", "100/441100/900000")]
    assert rest.strip() == "<item><type>636f" and m.progress_seconds("100/441100/900000") == 10.0
    assert m.progress_seconds(f"{2**32 - 44100}/44100/0") == 2.0  # přetečení RTP času
    assert m.progress_seconds(f"{2 * 44100}/{44100}/0") == -1.0  # iOS: těsně před začátkem skladby
    assert m.airplay_artist("Eminem - Topic") == ("Eminem", "YouTube Music")
    assert m.airplay_artist("AC/DC") == ("AC/DC", "AirPlay")
    cands = [{"title": "Ode to Joy (Arr. Peter Schindler)", "artist": "Lang Lang", "album": "Beethoven: The Piano Concertos"}]
    assert m.album_match(cands, "Ode to Joy (Arr. Peter Schindler)", "Beethoven - The Piano Concertos")


def test_airplay_bogus_progress_is_new_song(gw):
    """iOS 17. 12.: Mockingbird „97391 s“ (záporná pozice) a Óda „1548 s“ (víc než délka) = nové skladby."""
    async def run():
        await capture(gw, "Mockingbird", "Eminem", position=-2)
        assert [c[1].title for c in gw.ha.calls] == ["Mockingbird"]
        await capture(gw, "Thunderstruck", "AC/DC", ip="192.168.2.40", device_id="CC:DD", position=1548)
        assert len(gw.ha.calls) == 2

    asyncio.run(run())
