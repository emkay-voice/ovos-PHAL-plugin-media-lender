# <img src='https://raw.githubusercontent.com/emkay-voice/ovos-PHAL-plugin-media-lender/main/icon.png' card_color='#000000' width='50' height='50' style='vertical-align:bottom'/> ovos-PHAL-plugin-media-lender

A search of this OpenVoiceOS's media, for other devices to play. "Play Kim
Larsen" said to a tablet: the tablet's OCP asks the house too, the house
searches *its* media – the music on its NAS, radio, YouTube, SoundCloud,
whatever MediaProviders it has – and the tablet plays the one it picks,
itself.

```
pip install ovos-PHAL-plugin-media-lender
```

## How

- It answers `ovos.media.search` (and `ovos.media.featured`, for "play
  something") by asking the MediaProviders installed here – the new OCP way,
  no OCP skill – and answers with their releases as JSON (mediavocab's own),
  best first.
- **Every result at an address of its own**, `<public_url>/<token>`, served by
  a small server in the plugin: a file here with Range (so seeking works), a
  stream fetched here and passed on, with CORS – so a browser on another
  device can play what it couldn't reach itself. YouTube, SoundCloud,
  Bandcamp and other results that need resolving are resolved only when they
  are played, so the address is fresh: by OCP's stream extractors, and for
  their pages by [yt-dlp](https://github.com/yt-dlp/yt-dlp) when installed
  (`pip install ovos-PHAL-plugin-media-lender[yt-dlp]`). YouTube's addresses
  are made for the address that asked – the house – and it is the house that
  fetches.
- CORS and Private Network Access headers, so a page from the internet (as
  app.emkay.ai) may play from the house's LAN address.
- A token names one track for a day. No share, key, account or provider
  reaches the device that plays it.
- Nothing is played here.

Lent with [peers](https://github.com/emkay-voice/ovos-PHAL-plugin-peers) (the
`ovos.media` preset) – the borrower's
[ovos-media-provider-peer](https://github.com/emkay-voice/ovos-media-provider-peer)
makes the house's releases its own results. The contract is peers'
[docs/LENDING.md](https://github.com/emkay-voice/ovos-PHAL-plugin-peers/blob/main/docs/LENDING.md),
part 3.

## Configuration

```json
"PHAL": {
  "ovos-PHAL-plugin-media-lender": {
    "public_url": "https://house.local/media",
    "host": "127.0.0.1",
    "port": 8395,
    "max_results": 15,
    "timeout": 3.5,
    "exclude": ["peer"]
  }
}
```

`public_url` is where the other devices reach the streams – usually a path a
reverse proxy (with the address and certificate they already trust) sends to
`host:port`. Without it, `http://<host>:<port>/media`. `exclude`: providers
never lent (never what this OVOS borrows itself). The providers' own settings
are `media_providers`, as OCP reads them.

Made for [Emkay Home](https://github.com/emkay-voice/emkay-home), meant for
any OpenVoiceOS.

## Questions and ideas

Ask, share an idea or show what you made in [Emkay's discussions](https://github.com/orgs/emkay-voice/discussions) – reading needs no account. Something that doesn't work goes in this repo's [issues](https://github.com/emkay-voice/ovos-PHAL-plugin-media-lender/issues).

## License

Apache-2.0. Made by [emkay-voice](https://github.com/emkay-voice), maintained by Andreas Lorensen.
