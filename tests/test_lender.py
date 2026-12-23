import json
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from mediavocab import MediaType, Release, Signals, Work
from ovos_bus_client.message import Message
from ovos_utils.fakebus import FakeBus

from ovos_phal_plugin_media_lender import MediaLenderPlugin
from ovos_phal_plugin_media_lender.streams import Streams, is_deferred


class Provider:
    def __init__(self, releases, delay=0.0):
        self.releases, self.delay, self.asked = releases, delay, []

    def search(self, signals, lang="en-us", **env):
        self.asked.append((signals, lang, env))
        time.sleep(self.delay)
        return list(self.releases)

    def shutdown(self):
        pass


def release(title, uri, conf, image=""):
    return Release(work=Work(title=title, media_type=MediaType.MUSIC), uri=uri, match_confidence=conf, image=image)


@pytest.fixture
def upstream():
    """A radio station and a CDN on the internet: no CORS, a Range-able file."""
    body = bytes(range(256)) * 40

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            rng = self.headers.get("Range")
            if rng:
                a, b = rng[6:].split("-")
                part = body[int(a):int(b) + 1]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {a}-{b}/{len(body)}")
            else:
                part = body
                self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Content-Length", str(len(part)))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            self.wfile.write(part)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", body
    srv.shutdown()


@pytest.fixture
def streams():
    s = Streams("", "127.0.0.1", 0, resolver=lambda uri: None)
    s.start()
    yield s
    s.stop()


def get(url, rng=None, method="GET"):
    req = urllib.request.Request(url, method=method, headers={"Origin": "https://app.emkay.ai"})
    if rng:
        req.add_header("Range", rng)
    return urllib.request.urlopen(req, timeout=5)


def test_a_deferred_uri_is_one():
    assert is_deferred("youtube//https://www.youtube.com/watch?v=x")
    assert not is_deferred("https://radio.example/stream.mp3")
    assert not is_deferred("file:///music/a.mp3")


def test_a_file_here_with_range_and_cors(streams, tmp_path):
    f = tmp_path / "Susan Himmelblå.mp3"
    f.write_bytes(b"0123456789" * 100)
    url = streams.address(f.as_uri())
    assert url.endswith(".mp3") and "Susan" not in url             # nothing about the share
    r = get(url)
    assert r.status == 200 and r.headers["Access-Control-Allow-Origin"] == "*" and len(r.read()) == 1000
    r = get(url, "bytes=10-19")
    assert r.status == 206 and r.read() == b"0123456789" and r.headers["Content-Range"] == "bytes 10-19/1000"
    assert streams.address(f.as_uri()) == url                         # one token per uri


def test_a_stream_passed_on(streams, upstream):
    base, body = upstream
    url = streams.address(base + "/track.mp3")
    r = get(url, "bytes=0-9")
    assert r.status == 206 and r.read() == body[:10]
    assert r.headers["Access-Control-Allow-Origin"] == "*" and r.headers["Content-Type"] == "audio/mpeg"


def test_a_deferred_uri_is_resolved_when_played(upstream):
    base, body = upstream
    asked = []

    def resolver(uri):
        asked.append(uri)
        return base + "/resolved.mp3"
    s = Streams("", "127.0.0.1", 0, resolver=resolver)
    s.start()
    try:
        url = s.address("youtube//https://www.youtube.com/watch?v=abc")
        assert asked == []                                             # not at search time
        assert get(url).read() == body
        get(url).read()
        assert asked == ["youtube//https://www.youtube.com/watch?v=abc"]   # fresh for a while
    finally:
        s.stop()


def test_an_unknown_token(streams):
    with pytest.raises(urllib.error.HTTPError) as e:
        get(f"{streams.public_url}/nope")
    assert e.value.code == 404


# ---- the plugin on the bus -------------------------------------------------------------

def lender(streams, providers, **config):
    bus = FakeBus()
    return bus, MediaLenderPlugin(bus=bus, config=config, providers=providers, streams=streams)


def ask(bus, msg_type, data):
    return bus.wait_for_response(Message(msg_type, data), msg_type + ".response", 5).data


def test_search_every_provider_best_first(streams, tmp_path):
    f = tmp_path / "a.mp3"
    f.write_bytes(b"x")
    local = Provider([release("Susan Himmelblå", f.as_uri(), 0.9, image=(tmp_path / "cover.jpg").as_uri())])
    radio = Provider([release("Radio 100", "https://radio.example/live", 0.5)])
    slow = Provider([release("Too late", "https://x", 1.0)], delay=2)
    peer = Provider([release("Borrowed", "https://house/x", 1.0)])
    bus, p = lender(streams, {"local": local, "radio": radio, "slow": slow, "peer": peer}, timeout=0.5)
    got = ask(bus, "ovos.media.search", {"signals": {"title": "susan himmelblå"}, "lang": "da-dk",
                                         "supported_playback_types": ["audio"]})
    titles = [r["work"]["title"] for r in got["results"]]
    assert titles == ["Susan Himmelblå", "Radio 100"]                  # not the slow one, nor what's borrowed
    first = got["results"][0]
    assert first["uri"].startswith(streams.public_url) and first["image"].startswith(streams.public_url)
    assert first["extra"]["lent_by_provider"] == "local"
    signals, lang, env = local.asked[0]
    assert signals.title == "susan himmelblå" and lang == "da-dk" and env == {"supported_playback_types": {"audio"}}
    # the borrower can make a Release of it again
    assert Release.model_validate(first).work.title == "Susan Himmelblå"
    json.dumps(got)


def test_max_results_and_a_bad_query(streams):
    many = Provider([release(f"Song {i}", f"https://x/{i}", i / 100) for i in range(1, 30)])
    bus, p = lender(streams, {"many": many}, max_results=5)
    got = ask(bus, "ovos.media.search", {"signals": {"title": "song"}})
    assert [r["work"]["title"] for r in got["results"]] == ["Song 29", "Song 28", "Song 27", "Song 26", "Song 25"]
    assert ask(bus, "ovos.media.search", {"signals": {"medium": "nonsense"}})["error"]["code"] == "invalid"


def test_featured(streams):
    radio = Provider([release("Radio 100", "https://radio.example/live", 0.5)])
    bus, p = lender(streams, {"radio": radio})
    got = ask(bus, "ovos.media.featured", {"media_type": "radio"})
    assert [r["work"]["title"] for r in got["results"]] == ["Radio 100"]
    assert radio.asked[0][0].medium == MediaType.RADIO


def test_a_page_is_resolved_too_and_a_plain_stream_is_passed_as_it_is(upstream):
    base, body = upstream
    resolved = {"https://www.youtube.com/watch?v=abc": base + "/audio.webm"}
    s = Streams("", "127.0.0.1", 0, resolver=lambda uri: resolved.get(uri))
    s.start()
    try:
        assert get(s.address("https://www.youtube.com/watch?v=abc")).read() == body
        assert get(s.address(base + "/radio.mp3")).read() == body
        r = urllib.request.urlopen(urllib.request.Request(s.address(base + "/x"), method="OPTIONS"), timeout=5)
        assert r.headers["Access-Control-Allow-Private-Network"] == "true"
    finally:
        s.stop()


def test_pages_for_yt_dlp():
    from ovos_phal_plugin_media_lender import streams
    asked = []
    streams._handler = type("H", (), {"extract_stream": lambda self, uri, video=True: {"uri": uri}})()
    real = streams._ytdlp
    streams._ytdlp = lambda page: asked.append(page) or "https://cdn/audio"
    try:
        assert streams._extract("https://www.youtube.com/watch?v=abc") == "https://cdn/audio"
        assert streams._extract("youtube//https://youtu.be/abc") == "https://cdn/audio"
        assert streams._extract("https://radio.example/live.mp3") is None
        assert asked == ["https://www.youtube.com/watch?v=abc", "https://youtu.be/abc"]
    finally:
        streams._ytdlp = real
        streams._handler = None


def test_a_dead_address_is_made_anew(tmp_path):
    """YouTube refuses some of the addresses it gives: the next one is asked for, and a dead one isn't kept."""
    import http.server
    import threading

    class Up(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            ok = self.path == "/3"
            self.send_response(200 if ok else 403)
            self.send_header("Content-Length", "4" if ok else "0")
            self.end_headers()
            if ok:
                self.wfile.write(b"song")
    up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Up)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    asked = []

    def resolver(uri):
        asked.append(uri)
        return f"http://127.0.0.1:{up.server_address[1]}/{len(asked)}"
    s = Streams("", "127.0.0.1", 0, resolver=resolver)
    s.start()
    try:
        assert get(s.address("youtube//https://www.youtube.com/watch?v=x")).read() == b"song"
        assert get(s.address("youtube//https://www.youtube.com/watch?v=x")).read() == b"song"
        assert len(asked) == 3                       # the good one is kept
    finally:
        s.stop()
        up.shutdown()


def test_songs_nobody_scored_come_before_a_station_with_half_the_name():
    from mediavocab import MediaType, Release, Signals, Work

    from ovos_phal_plugin_media_lender import scored

    def r(title, conf=0.0):
        return Release(work=Work(title=title, media_type=MediaType.MUSIC), uri="https://x/" + title, match_confidence=conf)
    q = Signals(title="kim larsen")
    assert scored(r("Kim Larsen - Papirsklip"), q).match_confidence == 0.7 > scored(r("100% Kim Larsen", 0.51), q).match_confidence == 0.51
    assert scored(r("Kim Wilde - Cambodia"), q).match_confidence == 0.35
    assert scored(r("Rave"), q).match_confidence == 0
    assert scored(r("Rave"), Signals()).match_confidence == 0
    station = Release(work=Work(title="DR P3", media_type=MediaType.RADIO), uri="https://x/p3", match_confidence=0.6)
    assert scored(station, Signals(title="dr p3")).match_confidence == 0.95
    assert scored(station, Signals(title="p3")).match_confidence == 0.95
    assert scored(station, Signals(title="p3 fyn")).match_confidence == 0.6


def test_a_clip_comes_after_the_whole_songs(streams, tmp_path):
    """SoundCloud has the well-known songs as 30 seconds: they were the artist's own, so they came first."""
    def song(title, uri, seconds):
        work = Work(title=title, media_type=MediaType.MUSIC, runtime=seconds)
        return Release(work=work, uri=uri)
    own = tmp_path / "jingle.mp3"
    own.write_bytes(b"x")
    clips = Provider([song("Kim Larsen - Papirsklip", "soundcloud//https://soundcloud.com/k/p", 30)])
    songs = Provider([song("Kim Larsen - Rita", "youtube//https://youtube.com/watch?v=1", 200),
                      song("Kim Larsen jingle", own.as_uri(), 12)])
    bus, p = lender(streams, {"soundcloud": clips, "youtube": songs})
    got = ask(bus, "ovos.media.search", {"signals": {"title": "kim larsen"}})["results"]
    assert got[-1]["work"]["title"] == "Kim Larsen - Papirsklip" and got[-1]["match_confidence"] < 0.5
    assert {r["match_confidence"] for r in got[:-1]} == {0.7}


def test_several_searches_at_once_do_not_wait_in_line(streams):
    import time
    from concurrent.futures import ThreadPoolExecutor
    from mediavocab import Signals

    class Slow(Provider):
        def search(self, *a, **k):
            time.sleep(0.3)
            return super().search(*a, **k)
    bus, p = lender(streams, {"a": Slow([]), "b": Slow([])})
    began = time.monotonic()
    with ThreadPoolExecutor(5) as pool:
        list(pool.map(lambda t: p.search(Signals(title=t)), "abcde"))
    assert time.monotonic() - began < 0.8


def test_with_enough_good_songs_the_slow_one_is_not_waited_for(streams):
    import time

    class Slow(Provider):
        def search(self, *a, **k):
            time.sleep(1.5)
            return super().search(*a, **k)
    slow = Slow([release("Late", "https://x/late", 1.0)])
    many = Provider([release(f"Song {i}", f"https://x/{i}", 0.8) for i in range(5)])
    few = Provider([release("Song", "https://x/1", 0.8)])
    began = time.monotonic()
    bus, p = lender(streams, {"many": many, "slow": slow})
    got = ask(bus, "ovos.media.search", {"signals": {"title": "song"}})["results"]
    assert time.monotonic() - began < 1.2 and len(got) == 5
    bus, p = lender(streams, {"few": few, "slow": slow})
    got = ask(bus, "ovos.media.search", {"signals": {"title": "song"}})["results"]
    assert [r["work"]["title"] for r in got] == ["Late", "Song"]          # not enough: worth the wait
