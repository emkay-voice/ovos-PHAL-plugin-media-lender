"""ovos-PHAL-plugin-media-lender: a search of this OVOS's media, for other devices to play.

It answers ``ovos.media.search`` and ``ovos.media.featured`` (the contract in
ovos-PHAL-plugin-peers' docs/LENDING.md part 3) by asking the MediaProviders
installed here - local files, a NAS, radio, YouTube, SoundCloud, whatever
this OVOS has - and answers with their releases as JSON, each one's media at
an address of its own (streams.py), so a browser on another device can play
it. Lent with peers (the ``ovos.media`` preset), the borrower's
ovos-media-provider-peer makes them its results. Nothing is played here.

Configuration, in mycroft.conf:

    "PHAL": {
      "ovos-PHAL-plugin-media-lender": {
        "public_url": "https://house.local/media",  # where the devices reach the streams
        "host": "127.0.0.1", "port": 8395,          # the streams' server (behind a proxy)
        "max_results": 15,
        "timeout": 3.5,                             # seconds for the providers to answer
        "exclude": ["peer"]                         # never lend what this OVOS borrows
      }
    }

The providers' own settings are mycroft.conf's ``media_providers``, as OCP reads them.
"""
from __future__ import annotations

import concurrent.futures
import re
import time
from typing import Optional

from ovos_bus_client.message import Message
from ovos_plugin_manager.phal import PHALPlugin
from ovos_utils.log import LOG

from .streams import Streams, local_path

PLUGIN = "ovos-PHAL-plugin-media-lender"


def load_providers(config: Optional[dict] = None) -> dict:
    from ovos_plugin_manager.media_provider import load_media_providers
    return load_media_providers(config)


#: what a station's name has besides what one says: "P4 Fyn" is "DR P4 Fyn (AAC)"
STATION = {"dr", "radio", "fm", "dab", "live", "aac", "mp3", "hd", "hq", "128k", "192k", "320k"}


#: a song this short from the net is a clip: SoundCloud has the well-known ones as 30 seconds, for those who don't pay
CLIP_SECONDS = 31
#: with this many good answers the rest get only a moment more: one slow catalog is not what everybody waits for
GOOD, ENOUGH, GRACE = 0.7, 5, 0.6


def _clip(release) -> bool:
    kind = str(getattr(getattr(release.work, "media_type", ""), "value", getattr(release.work, "media_type", "")))
    return (kind == "music" and local_path(str(release.uri or "")) is None
            and 0 < (getattr(release.work, "runtime", None) or 0) <= CLIP_SECONDS)


def _words(text) -> set:
    return set(re.findall(r"\w+", str(text or "").lower()))


def scored(release, signals):
    """A release with how well it fits. A provider that doesn't say (YouTube's, SoundCloud's) gave 0, so a radio
    station with half the name in it came before every song – and the borrower, who only sees the best, played that.
    All the words asked for in the title or the artist: a good hit; a better one when it is the artist's own. A station
    called just what was asked for is best: "DR P3" is the radio, not a song on its channel."""
    if _clip(release):
        return release.model_copy(update={"match_confidence": 0.3})       # after every whole song
    asked = _words(getattr(signals, "title", "")) | _words(getattr(signals, "artist", ""))
    kind = str(getattr(getattr(release.work, "media_type", ""), "value", getattr(release.work, "media_type", "")))
    if asked and kind == "radio" and asked <= _words(release.work.title) <= asked | STATION:
        return release.model_copy(update={"match_confidence": max(0.95, release.match_confidence or 0)})
    if getattr(release, "match_confidence", 0):
        return release
    if not asked:
        return release
    names = [_words(getattr(getattr(c, "entity", None), "name", "")) for c in getattr(release.work, "credits", None) or []]
    found = _words(release.work.title).union(*names)
    share = len(asked & found) / len(asked)
    own = share == 1 and any(n and n <= asked for n in names)
    return release.model_copy(update={"match_confidence": round(0.85 if own else 0.7 * share, 2)})


class MediaLenderPlugin(PHALPlugin):
    def __init__(self, bus=None, config=None, providers: Optional[dict] = None, streams: Optional[Streams] = None):
        super().__init__(bus=bus, name=PLUGIN, config=config)
        self.max_results = int(self.config.get("max_results", 15))
        self.timeout = float(self.config.get("timeout", 3.5))
        exclude = set(self.config.get("exclude") or ["peer"])
        found = providers if providers is not None else load_providers(self.config.get("media_providers"))
        self.providers = {n: p for n, p in found.items() if n not in exclude}
        self.streams = streams or Streams(self.config.get("public_url", ""), self.config.get("host", "127.0.0.1"),
                                          int(self.config.get("port", 8395)),
                                          allow_origin=self.config.get("allow_origin", "*"))
        if self.streams.server is None:
            try:
                self.streams.start()
            except OSError as e:
                LOG.error(f"{PLUGIN}: the streams' server didn't start: {e}")
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=max(16, 4 * len(self.providers)))   # several searches at once
        self.bus.on("ovos.media.search", self.handle_search)
        self.bus.on("ovos.media.featured", self.handle_featured)
        LOG.info(f"{PLUGIN}: lending {', '.join(self.providers) or 'nothing'} at {self.streams.public_url}")

    # ---- asking the providers ------------------------------------------------------------
    def search(self, signals, lang: str = "en-us", **env) -> list:
        """Every provider's releases, best first, at most max_results."""
        futures = {self.pool.submit(self._one, name, p, signals, lang, env): name
                   for name, p in self.providers.items()}
        releases, waiting = [], set(futures)
        until = time.monotonic() + self.timeout
        while waiting and (left := until - time.monotonic()) > 0:
            done, waiting = concurrent.futures.wait(waiting, timeout=left,
                                                    return_when=concurrent.futures.FIRST_COMPLETED)
            for f in done:
                try:
                    releases += [(futures[f], scored(r, signals)) for r in f.result() or []]
                except Exception as e:
                    LOG.debug(f"{PLUGIN}: {futures[f]}: {e}")
            if sum((getattr(r, "match_confidence", 0) or 0) >= GOOD for _, r in releases) >= ENOUGH:
                until = min(until, time.monotonic() + GRACE)
        releases.sort(key=lambda nr: getattr(nr[1], "match_confidence", 0) or 0, reverse=True)
        return releases[:self.max_results]

    @staticmethod
    def _one(name, provider, signals, lang, env):
        return provider.search(signals, lang, **env)

    def to_json(self, name: str, release) -> dict:
        """A release as the borrower gets it: mediavocab's JSON, its media (and a
        picture kept here) at an address of the lender's."""
        data = release.model_dump(mode="json")
        data["uri"] = self.streams.address(data.get("uri") or "")
        image = data.get("image") or ""
        if image and local_path(image) is not None:
            data["image"] = self.streams.address(image)
        data.setdefault("extra", {})["lent_by_provider"] = name
        return data

    # ---- the bus -----------------------------------------------------------------
    def _signals(self, data: dict):
        from mediavocab import Signals
        raw = data.get("signals") or {}
        if isinstance(raw, str):
            raw = {"title": raw}
        return Signals.model_validate(raw)

    def _env(self, data: dict) -> dict:
        env = {}
        if data.get("supported_playback_types"):
            env["supported_playback_types"] = set(data["supported_playback_types"])
        if data.get("blocked_genres"):
            env["blocked_genres"] = set(data["blocked_genres"])
        if data.get("region"):
            env["region"] = data["region"]
        return env

    def _answer(self, message: Message, releases: list) -> None:
        results = []
        for name, r in releases:
            try:
                results.append(self.to_json(name, r))
            except Exception as e:
                LOG.debug(f"{PLUGIN}: a release from {name} left out: {e}")
        self.bus.emit(message.response({"ok": True, "results": results}))

    def handle_search(self, message: Message):
        try:
            signals = self._signals(message.data or {})
        except Exception as e:
            return self.bus.emit(message.response({"ok": False, "error": {"code": "invalid", "message": str(e)}}))
        self._answer(message, self.search(signals, message.data.get("lang") or "en-us", **self._env(message.data)))

    def handle_featured(self, message: Message):
        """ "Play something": what the providers give for no title at all (radio, news)."""
        from mediavocab import Signals
        data = message.data or {}
        raw = {"medium": data["media_type"]} if data.get("media_type") else {}
        try:
            signals = Signals.model_validate(raw)
        except Exception:
            signals = Signals()
        self._answer(message, self.search(signals, data.get("lang") or "en-us", **self._env(data)))

    def shutdown(self):
        self.streams.stop()
        self.pool.shutdown(wait=False)
        for p in self.providers.values():
            try:
                p.shutdown()
            except Exception:
                pass
        super().shutdown()
