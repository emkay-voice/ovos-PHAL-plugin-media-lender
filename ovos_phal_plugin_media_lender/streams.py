"""Streams a browser can play: every result's media at an address of the lender's own.

A result's uri may be a file here (a NAS share, a folder of music), an http
stream (radio), or a ``"{sei}//{uri}"`` that an OCP stream extractor resolves
when it is played (YouTube, SoundCloud, Bandcamp). None of them is something
a browser on another device can play: the file isn't there, the stream
doesn't allow a web page to read it (CORS) or isn't https, and YouTube's
addresses are made for one client and expire. So the lender gives each a
token, and serves ``<public_url>/<token>``: the file with Range (seeking), or
the stream fetched here and passed on - resolved only when it is asked for,
so it is fresh: by OCP's stream extractors, and for a page of YouTube,
SoundCloud or Bandcamp (as their providers give) by yt-dlp when installed
(the ``yt-dlp`` extra). YouTube's addresses are made for the address that
asked: here, and it is here that fetches. With CORS (and Private Network
Access), so any page may play it.

A token names one uri for a day; nothing about the share, the account or
the provider reaches the borrower.
"""
from __future__ import annotations

import mimetypes
import os
import secrets
import shutil
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

TOKEN_SECONDS = 24 * 3600
RESOLVED_SECONDS = 20 * 60          # an extractor's answer is fresh this long
TRIES = 5                           # YouTube refuses about every third address it gives; a new one is asked for
MAX_TOKENS = 5000
CHUNK = 64 * 1024
PASS_ON = ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges", "Last-Modified", "ETag")


class Tokens:
    def __init__(self, ttl: float = TOKEN_SECONDS):
        self.ttl = ttl
        self.lock = threading.Lock()
        self.by_token: dict[str, tuple[str, float]] = {}
        self.by_uri: dict[str, str] = {}
        self.resolved: dict[str, tuple[str, float]] = {}

    def token(self, uri: str) -> str:
        now = time.time()
        with self.lock:
            tok = self.by_uri.get(uri)
            if tok and tok in self.by_token and now - self.by_token[tok][1] < self.ttl:
                return tok
            self._forget_old(now)
            tok = secrets.token_urlsafe(18)
            self.by_token[tok] = (uri, now)
            self.by_uri[uri] = tok
            return tok

    def uri(self, token: str) -> Optional[str]:
        with self.lock:
            entry = self.by_token.get(token)
        if not entry or time.time() - entry[1] > self.ttl:
            return None
        return entry[0]

    def _forget_old(self, now: float) -> None:
        old = [t for t, (_, at) in self.by_token.items() if now - at > self.ttl]
        if len(self.by_token) - len(old) >= MAX_TOKENS:
            old += sorted(self.by_token, key=lambda t: self.by_token[t][1])[:MAX_TOKENS // 10]
        for t in set(old):
            uri, _ = self.by_token.pop(t, (None, 0))
            if uri is not None and self.by_uri.get(uri) == t:
                del self.by_uri[uri]
            self.resolved.pop(t, None)


def is_deferred(uri: str) -> bool:
    """ "youtube//https://…": for an OCP stream extractor (no scheme before the //)."""
    head = uri.split("//", 1)[0]
    return "//" in uri and not head.endswith(":")


def local_path(uri: str) -> Optional[str]:
    if uri.startswith("file://"):
        return urllib.parse.unquote(urllib.parse.urlparse(uri).path)
    if uri.startswith("/"):
        return uri
    return None


class Streams:
    """The tokens and the small server that plays them."""

    def __init__(self, public_url: str = "", host: str = "127.0.0.1", port: int = 8395,
                 resolver=None, allow_origin: str = "*"):
        self.tokens = Tokens()
        self.host, self.port = host, int(port)
        self.public_url = (public_url or f"http://{host}:{port}/media").rstrip("/")
        self.resolver = resolver            # (uri) -> playable uri; default: OCP's extractors
        self.allow_origin = allow_origin
        self.server: Optional[ThreadingHTTPServer] = None
        self._handler = None

    # ---- addresses -------------------------------------------------------------------
    def address(self, uri: str) -> str:
        if not uri:
            return uri
        name = os.path.basename(urllib.parse.urlparse(uri).path) if not is_deferred(uri) else ""
        ext = os.path.splitext(name)[1] if name else ""
        return f"{self.public_url}/{self.tokens.token(uri)}{ext if len(ext) <= 6 else ''}"

    def resolve(self, token: str) -> Optional[str]:
        """The uri behind a token, as something to fetch or a file."""
        uri = self.tokens.uri(token)
        if uri is None or local_path(uri) is not None:
            return uri
        cached = self.tokens.resolved.get(token)
        if cached and time.time() - cached[1] < RESOLVED_SECONDS:
            return cached[0]
        playable = (self.resolver or _extract)(uri)      # None: nothing to resolve it to
        if not playable:
            return None if is_deferred(uri) else uri
        self.tokens.resolved[token] = (playable, time.time())
        return playable

    def dead(self, token: str) -> bool:
        """The address a token was resolved to doesn't work: the next resolve() makes a new one.
        False when it was never resolved, so asking again gives the same."""
        return self.tokens.resolved.pop(token, None) is not None

    # ---- the server ------------------------------------------------------------------
    def start(self) -> None:
        streams = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _cors(self):
                self.send_header("Access-Control-Allow-Origin", streams.allow_origin)
                # a page from the internet (app.emkay.ai) playing from the house's LAN address
                self.send_header("Access-Control-Allow-Private-Network", "true")
                self.send_header("Access-Control-Allow-Headers", "Range")
                self.send_header("Access-Control-Expose-Headers", "Content-Length, Content-Range, Accept-Ranges")

            def do_OPTIONS(self):
                self.send_response(204)
                self._cors()
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_HEAD(self):
                self._serve(head=True)

            def do_GET(self):
                self._serve(head=False)

            def _fail(self, code):
                self.send_response(code)
                self._cors()
                self.send_header("Content-Length", "0")
                self.end_headers()

            def _serve(self, head):
                token = self.path.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1].split(".", 1)[0]
                try:
                    uri = streams.resolve(token)
                except Exception:
                    uri = None
                if not uri:
                    return self._fail(404)
                path = local_path(uri)
                try:
                    if path is not None:
                        self._file(path, head)
                    elif uri.startswith(("http://", "https://")):
                        self._proxy(uri, head, token)
                    else:
                        self._fail(404)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def _file(self, path, head):
                if not os.path.isfile(path):
                    return self._fail(404)
                size = os.path.getsize(path)
                start, end = 0, size - 1
                rng = self.headers.get("Range", "")
                partial = rng.startswith("bytes=")
                if partial:
                    a, _, b = rng[6:].split(",")[0].partition("-")
                    if a:
                        start = int(a)
                        end = int(b) if b else size - 1
                    elif b:                      # the last b bytes
                        start = max(0, size - int(b))
                    end = min(end, size - 1)
                    if start > end:
                        self.send_response(416)
                        self._cors()
                        self.send_header("Content-Range", f"bytes */{size}")
                        self.send_header("Content-Length", "0")
                        return self.end_headers()
                self.send_response(206 if partial else 200)
                self._cors()
                self.send_header("Content-Type", mimetypes.guess_type(path)[0] or "application/octet-stream")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(end - start + 1))
                if partial:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.end_headers()
                if head:
                    return
                with open(path, "rb") as f:
                    f.seek(start)
                    left = end - start + 1
                    while left > 0:
                        data = f.read(min(CHUNK, left))
                        if not data:
                            break
                        self.wfile.write(data)
                        left -= len(data)

            def _fetch(self, uri, head, token):
                for left in range(TRIES - 1, -1, -1):
                    req = urllib.request.Request(uri, method="HEAD" if head else "GET",
                                                 headers={"User-Agent": "OpenVoiceOS media lender"})
                    if self.headers.get("Range"):
                        req.add_header("Range", self.headers["Range"])
                    try:
                        return urllib.request.urlopen(req, timeout=20)
                    except urllib.error.HTTPError as e:
                        if not left or e.code not in (403, 404, 410) or not streams.dead(token):
                            raise
                        uri = streams.resolve(token) or uri

            def _proxy(self, uri, head, token):
                try:
                    up = self._fetch(uri, head, token)
                except urllib.error.HTTPError as e:
                    return self._fail(e.code if e.code in (404, 416) else 502)
                except Exception:
                    return self._fail(502)
                with up:
                    self.send_response(up.status)
                    self._cors()
                    for h in PASS_ON:
                        if up.headers.get(h):
                            self.send_header(h, up.headers[h])
                    live = not up.headers.get("Content-Length")
                    if live:                     # a radio stream: no length, sent until it stops
                        self.send_header("Connection", "close")
                        self.close_connection = True
                    self.end_headers()
                    if not head:
                        shutil.copyfileobj(up, self.wfile, CHUNK)

        self.server = ThreadingHTTPServer((self.host, self.port), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        if self.public_url.endswith(":0/media"):
            self.public_url = f"http://{self.host}:{self.port}/media"
        threading.Thread(target=self.server.serve_forever, name="media-lender", daemon=True).start()

    def stop(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None


_handler = None
#: pages yt-dlp makes a stream of, when no OCP extractor does
PAGES = ("youtube.com", "youtu.be", "soundcloud.com", "bandcamp.com")


def _extract(uri: str) -> Optional[str]:
    """What to fetch for a uri: OCP's stream extractors, as OCP uses them, then
    yt-dlp for a page of YouTube, SoundCloud or Bandcamp. None when neither
    makes anything else of it."""
    global _handler
    found = None
    try:
        if _handler is None:
            from ovos_plugin_manager.ocp import StreamHandler
            _handler = StreamHandler()
        found = (_handler.extract_stream(uri, video=False) or {}).get("uri")
    except Exception:
        found = None
    if found and found != uri and not is_deferred(found):
        return found
    page = uri.split("//", 1)[1] if is_deferred(uri) else uri
    host = urllib.parse.urlparse(page).hostname or ""
    if any(host == p or host.endswith("." + p) for p in PAGES):
        return _ytdlp(page)
    return None


def _ytdlp(page: str) -> Optional[str]:
    try:
        import yt_dlp
    except ImportError:
        return None
    try:
        with yt_dlp.YoutubeDL({"format": "bestaudio/best", "quiet": True, "no_warnings": True,
                               "noplaylist": True}) as ydl:
            info = ydl.extract_info(page, download=False) or {}
        if info.get("entries"):
            info = next((e for e in info["entries"] if e), {}) or {}
        return info.get("url")
    except Exception:
        return None
