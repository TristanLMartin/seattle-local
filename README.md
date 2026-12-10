# seattle-local: free local-news channels for Jellyfin Live TV

Turns TV stations' own free, ad-supported **news** streams into regular channels in
[Jellyfin](https://jellyfin.org) Live TV, with a program guide. It ships with the
three Seattle stations (KOMO 4, KING 5, KIRO 7), and the channel
list is a small JSON file, so adding another city is a config change.

These are the stations' **news-only** streams (the 24/7 news channels they put on
their websites and FAST platforms such as Roku), not the full broadcast: there is no
network prime time or sports. For the full channels you still need an antenna and a
tuner, or a paid service.

```
station /watch pages, iptv-org index ──> seattle-local :8080 ──> /playlist.m3u ──> Jellyfin M3U tuner
FAST guide (XMLTV) ───────────────────┘                       ──> /epg.xml      ──> Jellyfin XMLTV guide
                                                               ──> /stream/<key> ──> ffmpeg relay (where needed)
                                                               ──> /status       ──> JSON health per channel
```

## How it works

- **Discovery.** Station stream URLs change, so they are never hard-coded. Every
  `REFRESH_MIN` minutes each channel's `source` is resolved again (scraped from the
  station's watch page, or looked up in an index), and the candidate must answer as
  HLS. If discovery fails, the last good URL is kept (`/data/state.json`), so a flaky
  page never empties the playlist. A channel with no working stream is left out of
  the playlist until it plays again.
- **Content check.** A playlist that answers can still be a black, silent slate
  (some newscast feeds go dark between shows). Each refresh samples ~8 s of every
  candidate with ffmpeg (`blackdetect` + `volumedetect`) and prefers one with a
  picture or sound. `/status` reports `"content": "black and silent"` when that's all
  there is.
- **Guide.** Real listings where a source exists (the schedule embedded in the
  station page, or any XMLTV feed), and honest hourly "<channel name> / Live local
  news" blocks for the gaps, so guide rows never sit empty.
- **Relay.** Some FAST feeds use ad-insertion segment URLs without a media
  extension, which Jellyfin's ffmpeg refuses (`is not in allowed_segment_extensions`).
  Channels marked `"remux": true` are served from `/stream/<key>` instead: one
  `ffmpeg -extension_picky 0 … -c copy -f mpegts` per stream. No re-encode, and with
  Jellyfin's stream sharing it is one relay per channel, not per viewer. At most
  `MAX_STREAMS` relays run at once; further requests get HTTP 503.
- **Upstream URLs.** Stream and variant URLs must be `http://` or `https://`;
  anything else found in a page or playlist is ignored. Every ffmpeg that reads an
  upstream playlist runs with `-protocol_whitelist https,http,tls,tcp,crypto`, so a
  playlist can't point its segments or keys at local files or other protocols.
  `-extension_picky 0` is only used, with that whitelist, for `remux` channels.

### The shipped Seattle stations

| Ch | Name | Source type | Where the stream comes from | Guide |
|---|---|---|---|---|
| 4 | KOMO 4 News | `sinclair` | komonews.com/watch: the 24/7 FAST feed, then the newscast feed | schedule on that page |
| 5 | KING 5 News | `page` | king5.com/watch: the KING 5+ 24/7 feed | filler only |
| 7 | KIRO 7 News | `iptv-org` | the station owner's "KIRO 7 Seattle" FAST channel, located through iptv-org | Roku FAST guide via i.mjh.nz |

## Quick start

Requires Docker with Compose v2.24+ and a Jellyfin server (10.9+).

```sh
cp .env.example .env
# set JELLYFIN_NETWORK to the Docker network your Jellyfin container is on (docker network ls)
docker compose up -d --build
docker compose logs -f          # "refreshed: {'komo': True, 'king': True, 'kiro': True}" after ~30 s
curl -s http://127.0.0.1:8930/status
```

Then add it to Jellyfin, either by hand (below) or with the helper:

```sh
JELLYFIN_URL=http://localhost:8096 JELLYFIN_API_KEY=<key from Dashboard -> API Keys> ./add-to-jellyfin.sh
```

If Jellyfin is **not** on the same Docker network, drop the `networks:` block from
`compose.yaml`, set `SELF_URL` to an address Jellyfin can reach (for example
`http://docker-host.example:8930`, and change the published port from
`127.0.0.1:` to the host's LAN address), and use that address in the tuner and guide
URLs below.

### Wiring it into Jellyfin Live TV by hand

1. Dashboard → **Live TV** → Tuner Devices → **+** → Tuner type **M3U Tuner**.
   File or URL: `http://seattle-local:8080/playlist.m3u`. Set **Simultaneous
   stream limit** to something above 0 (e.g. 4), enable stream sharing, save.
2. Dashboard → **Live TV** → TV Guide Data Providers → **+** → **XMLTV**.
   File or URL: `http://seattle-local:8080/epg.xml`. Untick "Enable for all tuner
   devices" and tick only this tuner. Save.
3. Dashboard → Scheduled Tasks → **Refresh Guide** → run. The channels appear under
   Live TV with their numbers (4, 5, 7) and guide.

## Configuration

Environment variables (in `.env`):

| Variable | Default | Purpose |
|---|---|---|
| `SELF_URL` | `http://seattle-local:8080` | How Jellyfin reaches this container; used for relayed (`remux`) channels |
| `CHANNELS_FILE` | `/app/channels/seattle.json` | Channel list (JSON, below) |
| `JELLYFIN_NETWORK` | `jellyfin_default` | Existing Docker network that Jellyfin is on (compose only) |
| `HOST_PORT` | `8930` | Port published on `127.0.0.1` (compose only) |
| `REFRESH_MIN` | `30` | Rediscover streams and rebuild the guide this often |
| `GUIDE_HOURS` | `48` | Guide length |
| `CONTENT_CHECK` | `true` | Sample feeds with ffmpeg and prefer one that isn't black and silent |
| `CONTENT_SECONDS` | `8` | Seconds sampled per feed |
| `MAX_STREAMS` | `4` | Most `/stream` relays (one ffmpeg each) at once; more get HTTP 503 |
| `STATE_FILE` | `/data/state.json` | Last good URLs and guide (named volume `state`) |
| `PORT` | `8080` | Listen port inside the container |
| `USER_AGENT` | `seattle-local/1.0 (+self-hosted Jellyfin tuner)` | User agent for page and stream requests (see below) |

By default requests identify themselves honestly as `seattle-local`. The bundled
Seattle stations answer that normally. If one of your own stations' pages only
serves its stream to browsers, you can opt in to a browser user agent by setting
`USER_AGENT` in `.env`; check that station's terms first.

### Channel file

```jsonc
{
  "group": "Local News",             // Jellyfin group-title
  "id_prefix": "seattle.",           // XMLTV channel ids: <prefix><key>
  "filler_desc": "Live local news.", // description of the hourly filler blocks
  "category": "News",
  "channels": [
    { "key": "komo", "number": "4", "name": "KOMO 4 News", "logo": "https://…/logo.png",
      "source": { … }, "guide": { … }, "remux": false }
  ]
}
```

`source.type` is one of:

| Type | Fields | Finds the stream |
|---|---|---|
| `static` | `url` | A fixed HLS URL |
| `page` | `url`, `pattern` | The first regex group matching in a page's HTML (e.g. TEGNA sites: `data-elvs-stream-url="([^"]+\.m3u8[^"]*)"`) |
| `sinclair` | `url`, `stream` | Sinclair station `/watch` pages: the named stream's 24/7 FAST feed, then its newscast feed |
| `iptv-org` | `tvg_id`, optional `playlist` | The URL listed for that `tvg-id` in an [iptv-org](https://github.com/iptv-org/iptv) playlist (default: the US list) |

`guide` (optional) is `{"type": "sinclair"}` (schedule from the `source` page, or
`"url"`) or `{"type": "xmltv", "url": "…xml[.gz]", "channel": "<display-name>"}`.
Without one, the channel gets filler blocks named after it.

### Adding another city

Copy `channels/template.json` to e.g. `channels/my-city.json`, fill in your
stations, mount it (see the comment in `compose.yaml`), set
`CHANNELS_FILE=/config/channels.json` and `docker compose up -d`. To find a station's
stream, open its "watch live" page with the browser's network tab filtered on
`m3u8`, then look for that URL (or the attribute holding it) in the page source.

Only use streams that the station or its owner offers free to the public. iptv-org
is an index of publicly available streams; use it to find a station's own FAST
channel, not unofficial re-streams. Streams behind DRM or signed players (Widevine,
Anvato tokens) won't work and should not be worked around.

## Operations

- `docker compose logs` prints `refreshed: {…}` each cycle and `url changed` when a
  station moves its stream.
- `/status` shows `ok`, `error`, `last_ok` and `content` per channel (URLs are
  not shown). `/healthz` turns 503 when refreshes stop.
- If a channel dies, check its `/status` error, open the station page and update
  that channel's `source` (usually the `pattern`).
- The container's root filesystem is read-only; only the `state` volume (`/data`)
  and an in-memory `/tmp` are writable.

## Tests

The tests are offline (no network access). One of them runs a real ffmpeg, which
must be version 7 or later: `app.py` passes `-extension_picky`, an option older
ffmpeg builds don't have. On a host with an older ffmpeg (or none) that test skips
itself and says why; the rest still run:

```sh
python3 -m unittest -v test_app
```

To run all of them against the ffmpeg the container actually uses, run them in the
image. `test_app.py` is left out of the image by `.dockerignore`, so mount it:

```sh
docker compose build
docker run --rm -v "$PWD/test_app.py:/app/test_app.py:ro" -w /app seattle-local:local \
  python -m unittest test_app
```

## License

MIT, see [LICENSE](LICENSE). Station names and logos belong to their owners; this
project only points Jellyfin at streams the stations publish themselves.
