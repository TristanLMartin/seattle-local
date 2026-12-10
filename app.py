"""seattle-local: free local-news streams as a Jellyfin Live TV M3U tuner + XMLTV guide.

Serves on :PORT (default 8080):
  /playlist.m3u   channels for Jellyfin's M3U tuner (channels without a working stream are left out)
  /epg.xml        guide for those channels (real listings where a source exists, hourly filler otherwise)
  /stream/<key>   ffmpeg remux for feeds Jellyfin's ffmpeg can't open directly (channels with "remux": true)
  /status         JSON health per channel
  /healthz        200 while refreshes are current

The channel list is a JSON file (CHANNELS_FILE, default channels/seattle.json). Stream URLs are re-discovered
every REFRESH_MIN minutes; the last good URL is kept when discovery fails, so a flaky source never empties the
playlist.
"""
import gzip
import html
import io
import json
import os
import re
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
UA = os.environ.get("USER_AGENT", "seattle-local/1.0 (+self-hosted Jellyfin tuner)")
CHANNELS_FILE = os.environ.get("CHANNELS_FILE", os.path.join(HERE, "channels", "seattle.json"))
REFRESH_MIN = int(os.environ.get("REFRESH_MIN", "30"))
GUIDE_HOURS = int(os.environ.get("GUIDE_HOURS", "48"))
SELF = os.environ.get("SELF_URL", "http://seattle-local:8080").rstrip("/")
STATE_FILE = os.environ.get("STATE_FILE", "/data/state.json")
PORT = int(os.environ.get("PORT", "8080"))
CONTENT_CHECK = os.environ.get("CONTENT_CHECK", "true").lower() not in ("0", "false", "no")
CONTENT_SECONDS = int(os.environ.get("CONTENT_SECONDS", "8"))
# Concurrent /stream relays (one ffmpeg each); further requests get 503.
MAX_STREAMS = max(1, int(os.environ.get("MAX_STREAMS", "4")))
DEFAULT_IPTV_ORG = "https://iptv-org.github.io/iptv/countries/us.m3u"

# Every ffmpeg that reads an upstream playlist gets this whitelist, so a hostile or hijacked playlist can't make
# ffmpeg open local files or other protocols (file:, concat:, subfile:, ...) for its segments or keys.
FFMPEG_WHITELIST = ["-protocol_whitelist", "https,http,tls,tcp,crypto"]


def ffmpeg_input(lax_segments=False):
    """ffmpeg input options for an upstream HLS feed. lax_segments adds -extension_picky 0 for feeds whose
    segment URLs carry no media extension (the "remux" channels); it is only ever used with the whitelist."""
    return FFMPEG_WHITELIST + (["-extension_picky", "0"] if lax_segments else [])


def is_http(url):
    """True for an absolute http(s) URL with a host."""
    try:
        u = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    return u.scheme in ("http", "https") and bool(u.netloc)


def load_config(path):
    """Read and validate the channels file. Returns (settings, channels)."""
    with open(path) as f:
        cfg = json.load(f)
    channels = cfg.get("channels") or []
    if not channels:
        raise ValueError(f"{path}: no channels")
    seen = set()
    for ch in channels:
        for field in ("key", "number", "name", "source"):
            if not ch.get(field):
                raise ValueError(f"{path}: channel {ch!r} is missing {field!r}")
        if not re.fullmatch(r"[a-z0-9_-]+", ch["key"]):
            raise ValueError(f"{path}: key {ch['key']!r} must be lowercase letters, digits, '-' or '_'")
        if ch["key"] in seen:
            raise ValueError(f"{path}: duplicate key {ch['key']!r}")
        seen.add(ch["key"])
        if ch["source"].get("type") not in FINDERS:
            raise ValueError(f"{path}: {ch['key']}: unknown source type {ch['source'].get('type')!r}")
        g = ch.get("guide")
        if g and g.get("type") not in ("sinclair", "xmltv"):
            raise ValueError(f"{path}: {ch['key']}: unknown guide type {g.get('type')!r}")
        ch["number"] = str(ch["number"])
    settings = {
        "group": cfg.get("group", "Local News"),
        "id_prefix": cfg.get("id_prefix", "local."),
        "filler_desc": cfg.get("filler_desc", "Live local news."),
        "category": cfg.get("category", "News"),
    }
    return settings, channels


lock = threading.Lock()
state = {"channels": {}, "epg": b"", "updated": None}
SETTINGS, CHANNELS = {}, []


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


def fetch(url, timeout=30):
    if not is_http(url):
        raise ValueError(f"not an http(s) URL: {url[:100]!r}")
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
    if url.endswith(".gz") or data[:2] == b"\x1f\x8b":
        data = gzip.decompress(data)
    return data


_page_cache = {}


def page(url, max_age=900):
    """Text of a web page, cached briefly so one refresh fetches each page once (stream + guide)."""
    hit = _page_cache.get(url)
    if hit and time.time() - hit[0] < max_age:
        return hit[1]
    text = fetch(url).decode("utf-8", "replace")
    _page_cache[url] = (time.time(), text)
    return text


# ---------- stream discovery: each finder returns candidate URLs, best first ----------

def find_static(src):
    return [src["url"]]


def find_page(src):
    """Any page whose HTML contains the stream URL; `pattern` is a regex whose first group is the URL."""
    s = page(src["url"])
    return [html.unescape(m.group(1)) for m in re.finditer(src["pattern"], s)][:3]


def find_sinclair(src):
    """Sinclair station sites (<station>.com/watch): the named stream's 24/7 FAST feed (alternate_playback_url) first,
    then its newscast feed (distribution_url), which can be black and silent between newscasts."""
    s = page(src["url"]).replace('\\"', '"')
    name = re.escape(src["stream"])
    m = re.search(rf'"stream_identifier_name":"{name}".{{0,2500}}?(?=\}}\s*,\s*\{{"_original"|\]\s*,)', s, re.S)
    block = m.group(0) if m else s
    out = []
    for key in ("alternate_playback_url", "distribution_url"):
        u = re.search(rf'"{key}":"([^"]+\.m3u8[^"]*)"', block)
        if u and u.group(1) not in out:
            out.append(u.group(1))
    return out


_iptv_cache = {}


def find_iptv_org(src):
    """Look a channel up by tvg-id in an iptv-org country playlist (an index of publicly available streams).
    Use it only to locate a station's own free feed (e.g. its official FAST channel)."""
    url = src.get("playlist", DEFAULT_IPTV_ORG)
    hit = _iptv_cache.get(url)
    if not hit or time.time() - hit[0] > 6 * 3600:
        hit = _iptv_cache[url] = (time.time(), page(url, max_age=0))
    lines = hit[1].splitlines()
    for i, line in enumerate(lines):
        if f'tvg-id="{src["tvg_id"]}"' in line and i + 1 < len(lines):
            return [lines[i + 1].strip()]
    return []


FINDERS = {"static": find_static, "page": find_page, "sinclair": find_sinclair, "iptv-org": find_iptv_org}


def check_hls(url):
    """True if url serves an HLS playlist right now."""
    try:
        return fetch(url, timeout=15)[:7] == b"#EXTM3U"
    except Exception:
        return False


def content_ok(url, seconds=None, lax_segments=False):
    """(True, None) if the stream shows a picture or has sound now; (False, why) if it's black and silent or
    unreadable. A playlist that answers can still be a black, silent feed (e.g. a newscast feed between shows)."""
    seconds = seconds or CONTENT_SECONDS
    try:
        src = best_variant(url)
        r = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-user_agent", UA, *ffmpeg_input(lax_segments),
                            "-t", str(seconds), "-i", src,
                            "-map", "0:v:0?", "-map", "0:a:0?", "-vf", "blackdetect=d=1:pix_th=0.10",
                            "-af", "volumedetect", "-f", "null", "-"], capture_output=True, text=True, timeout=60)
    except Exception as e:
        return False, f"unreadable: {e!r}"[:200]
    err = r.stderr
    black = sum(float(x) for x in re.findall(r"black_duration:([\d.]+)", err))
    vol = re.search(r"mean_volume: (-?[\d.]+) dB", err)
    if r.returncode != 0 and not vol:
        return False, "unreadable: " + (err.strip().splitlines() or ["ffmpeg failed"])[-1][:160]
    silent = vol is None or float(vol.group(1)) <= -70
    if black >= 0.9 * seconds and silent:
        return False, "black and silent"
    return True, None


def best_variant(master_url):
    """Highest-bandwidth http(s) variant URL of a master playlist (or the url itself). Raises ValueError if the
    master isn't http(s); variants that resolve to any other scheme are skipped."""
    if not is_http(master_url):
        raise ValueError(f"not an http(s) URL: {master_url[:100]!r}")
    req = urllib.request.Request(master_url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=15) as r:
        base, text = r.geturl(), r.read().decode("utf-8", "replace")
    if not is_http(base):
        raise ValueError(f"redirected to a non-http(s) URL: {base[:100]!r}")
    best, bw = None, -1
    lines = text.splitlines()
    for i, line in enumerate(lines):
        m = re.search(r"[:,]BANDWIDTH=(\d+)", line)
        if line.startswith("#EXT-X-STREAM-INF") and m and i + 1 < len(lines) and int(m.group(1)) > bw:
            url = urllib.parse.urljoin(base, lines[i + 1].strip())
            if is_http(url):
                bw, best = int(m.group(1)), url
    return best or master_url


def pick_stream(ch):
    """(url, content_note, error). The first candidate with a picture or sound; if none has one right now, the first
    that answers."""
    cands = [u for u in FINDERS[ch["source"]["type"]](ch["source"]) if is_http(u) and check_hls(u)]
    if not cands:
        return None, None, "no candidate serves HLS"
    if not CONTENT_CHECK:
        return cands[0], None, None
    checked = [(u,) + content_ok(u, lax_segments=bool(ch.get("remux"))) for u in cands]
    good = [c for c in checked if c[1]]
    u, _, why = (good or checked)[0]
    return u, why, None


# ---------- guide ----------

def xmltv_time(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y%m%d%H%M%S +0000")


def parse_xmltv_time(s):
    return datetime.strptime(s, "%Y%m%d%H%M%S %z").timestamp()


def guide_sinclair(s):
    """FAST-channel schedule rows embedded in a Sinclair /watch page."""
    s = s.replace('\\"', '"')
    progs = []
    pat = re.compile(r'"endTimeBlock":\{[^{}]*"timestamp":(\d+)\},"isFastChannel":true,[^{}]*?'
                     r'"startTimeBlock":\{[^{}]*"timestamp":(\d+)\},"timeBlock":"[^"]*","title":"([^"]+)"')
    seen = set()
    for m in pat.finditer(s):
        stop, start, title = int(m.group(1)) / 1000, int(m.group(2)) / 1000, m.group(3)
        if start < stop and start not in seen:
            seen.add(start)
            progs.append({"start": start, "stop": stop, "title": html.unescape(title)})
    return progs


def guide_xmltv(data, names):
    """{display-name: {"icon": url, "progs": [...]}} for the named channels of an XMLTV document."""
    want = {n: None for n in names}
    out = {n: {"icon": None, "progs": []} for n in names}
    for _, el in ET.iterparse(io.BytesIO(data), events=("end",)):
        if el.tag == "channel":
            dn = el.findtext("display-name")
            if dn in want:
                want[dn] = el.get("id")
                icon = el.find("icon")
                out[dn]["icon"] = icon.get("src") if icon is not None else None
            el.clear()
        elif el.tag == "programme":
            cid = el.get("channel")
            for dn, i in want.items():
                if i == cid:
                    out[dn]["progs"].append({
                        "start": parse_xmltv_time(el.get("start")),
                        "stop": parse_xmltv_time(el.get("stop")),
                        "title": el.findtext("title") or "",
                        "desc": el.findtext("desc") or "",
                    })
            el.clear()
    return out


def fill_gaps(progs, name, now, filler_desc="Live local news."):
    """Sorted programmes covering [now-2h, now+GUIDE_HOURS], gaps filled with hourly '<name>' blocks.
    Real listings win; the filler is honest ("live local news"), never a fake show title."""
    lo, hi = now - 2 * 3600, now + GUIDE_HOURS * 3600
    progs = sorted((p for p in progs if p["stop"] > lo and p["start"] < hi), key=lambda p: p["start"])
    out, t = [], lo - lo % 3600
    for p in progs + [{"start": hi, "stop": hi, "title": None}]:
        while p["start"] - t > 60:
            end = min(p["start"], t - t % 3600 + 3600)
            out.append({"start": t, "stop": end, "title": name, "desc": filler_desc, "filler": True})
            t = end
        if p["title"] is not None:
            if p["start"] < t:  # overlap: trim
                p = dict(p, start=t)
            if p["stop"] > p["start"]:
                out.append(p)
                t = p["stop"]
    return out


def channel_id(ch):
    return f"{SETTINGS['id_prefix']}{ch['key']}"


def build_epg(guides, icons):
    tv = ET.Element("tv", {"generator-info-name": "seattle-local"})
    for ch in CHANNELS:
        c = ET.SubElement(tv, "channel", {"id": channel_id(ch)})
        ET.SubElement(c, "display-name").text = ch["name"]
        if icons.get(ch["key"]):
            ET.SubElement(c, "icon", {"src": icons[ch["key"]]})
    for ch in CHANNELS:
        for p in guides.get(ch["key"], []):
            e = ET.SubElement(tv, "programme", {"start": xmltv_time(p["start"]), "stop": xmltv_time(p["stop"]),
                                                "channel": channel_id(ch)})
            ET.SubElement(e, "title").text = p["title"]
            if p.get("desc"):
                ET.SubElement(e, "desc").text = p["desc"]
            ET.SubElement(e, "category").text = SETTINGS["category"]
            if p.get("filler"):
                ET.SubElement(e, "live")
    return b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(tv, encoding="utf-8")


def fetch_guides():
    """({key: programmes}, {key: icon}) from every channel's guide source; failures are logged and skipped."""
    guides, icons = {}, {c["key"]: c.get("logo") for c in CHANNELS}
    xmltv_wanted = {}  # url -> [(channel, display name)]
    for c in CHANNELS:
        g = c.get("guide") or {}
        if g.get("type") == "sinclair":
            try:
                guides[c["key"]] = guide_sinclair(page(g.get("url") or c["source"]["url"]))
            except Exception as e:
                log(f"{c['key']}: guide failed:", e)
        elif g.get("type") == "xmltv":
            xmltv_wanted.setdefault(g["url"], []).append((c, g["channel"]))
    for url, items in xmltv_wanted.items():
        try:
            parsed = guide_xmltv(fetch(url, timeout=120), [n for _, n in items])
            for c, n in items:
                guides[c["key"]] = parsed[n]["progs"]
                icons[c["key"]] = icons[c["key"]] or parsed[n]["icon"]
        except Exception as e:
            log(f"guide {url} failed:", e)
    return guides, icons


# ---------- refresh loop ----------

def load_state():
    try:
        with open(STATE_FILE) as f:
            saved = json.load(f)
        keys = {c["key"] for c in CHANNELS}  # channels since removed are forgotten
        state["channels"] = {k: v for k, v in saved.get("channels", {}).items() if k in keys}
        log("loaded saved state:", {k: bool(v.get("url")) for k, v in state["channels"].items()})
    except FileNotFoundError:
        pass
    except Exception as e:
        log("state load failed:", e)


def save_state():
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"channels": state["channels"], "updated": state["updated"]}, f, indent=1)
        os.replace(tmp, STATE_FILE)
    except OSError as e:
        log("state save failed:", e)


def refresh():
    now = time.time()
    _page_cache.clear()
    for ch in CHANNELS:
        prev = state["channels"].get(ch["key"], {})
        url = err = content = None
        try:
            url, content, err = pick_stream(ch)
        except Exception as e:
            err = f"discovery failed: {e}"
        if not url and prev.get("url") and check_hls(prev["url"]):
            url = prev["url"]  # keep last good
            if CONTENT_CHECK:
                content = content_ok(url, lax_segments=bool(ch.get("remux")))[1]
        if content:
            log(f"{ch['key']}: playing but {content}")
        entry = {"url": url or prev.get("url"), "ok": bool(url), "checked": now,
                 "last_ok": now if url else prev.get("last_ok"), "error": None if url else (err or "no url found"),
                 "content": content or ("ok" if url else None)}
        if url and url != prev.get("url"):
            log(f"{ch['key']}: url {'changed' if prev.get('url') else 'found'}")
        if not entry["ok"]:
            log(f"{ch['key']}: NOT OK: {entry['error']}")
        with lock:
            state["channels"][ch["key"]] = entry

    guides, icons = fetch_guides()
    old_icons = state.get("icons", {})
    for k in icons:
        icons[k] = icons[k] or old_icons.get(k)
    # Keep the previous listings for a channel whose guide fetch failed this time.
    old_guides = state.get("guides", {})
    for c in CHANNELS:
        if not guides.get(c["key"]) and old_guides.get(c["key"]):
            guides[c["key"]] = [p for p in old_guides[c["key"]] if not p.get("filler")]
    filled = {c["key"]: fill_gaps(guides.get(c["key"], []), c["name"], now, SETTINGS["filler_desc"])
              for c in CHANNELS}
    epg = build_epg(filled, icons)
    with lock:
        state["epg"] = epg
        state["guides"] = guides
        state["icons"] = icons
        state["updated"] = now
    save_state()
    log("refreshed:", {k: v["ok"] for k, v in state["channels"].items()},
        "guide:", {k: sum(1 for p in v if not p.get("filler")) for k, v in filled.items()})


def loop():
    while True:
        time.sleep(REFRESH_MIN * 60)
        try:
            refresh()
        except Exception as e:
            log("refresh crashed:", repr(e))


def playlist():
    lines = ["#EXTM3U"]
    with lock:
        chans = dict(state["channels"])
        icons = dict(state.get("icons", {}))
    for ch in CHANNELS:
        entry = chans.get(ch["key"], {})
        url = entry.get("url")
        if not url or not entry.get("ok"):  # dead source: leave it out, Jellyfin drops it until it plays again
            continue
        if ch.get("remux"):
            url = f"{SELF}/stream/{ch['key']}"
        logo = icons.get(ch["key"]) or ""
        lines.append(f'#EXTINF:-1 tvg-id="{channel_id(ch)}" tvg-chno="{ch["number"]}" tvg-name="{ch["name"]}" '
                     f'tvg-logo="{logo}" group-title="{SETTINGS["group"]}",{ch["name"]}')
        lines.append(url)
    return ("\n".join(lines) + "\n").encode()


# ---------- remux ----------

streams = threading.BoundedSemaphore(MAX_STREAMS)


def remux(handler, key):
    """Relay a feed as one continuous MPEG-TS (-c copy). For feeds whose segment URLs Jellyfin's ffmpeg rejects
    (e.g. ad-beacon segment URLs without a media extension). At most MAX_STREAMS run at once."""
    with lock:
        master = state["channels"].get(key, {}).get("url")
    if not master or not is_http(master):
        handler.send_error(503, "no stream url")
        return
    if not streams.acquire(blocking=False):
        log(f"{key}: refused, {MAX_STREAMS} streams already running")
        handler.send_error(503, "too many streams")
        return
    try:
        _relay(handler, key, master)
    finally:
        streams.release()


def _relay(handler, key, master):
    handler.send_response(200)
    handler.send_header("Content-Type", "video/mp2t")
    handler.end_headers()
    started, failures = time.time(), 0
    log(f"{key}: remux start")
    while failures < 5:
        try:
            src = best_variant(master)
        except Exception as e:
            log(f"{key}: variant lookup failed: {e}")
            src = master
        p = subprocess.Popen(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-user_agent", UA, *ffmpeg_input(lax_segments=True),
             "-i", src, "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-f", "mpegts", "pipe:1"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        t0 = time.time()
        try:
            while True:
                chunk = p.stdout.read(65536)
                if not chunk:
                    break
                handler.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            p.kill()
            p.wait()
            log(f"{key}: remux client left after {int(time.time() - started)}s")
            return
        p.wait()
        failures = 0 if time.time() - t0 > 60 else failures + 1
        log(f"{key}: ffmpeg exited ({p.returncode}), restarting (failures={failures})")
        time.sleep(min(2 ** failures, 10))
    log(f"{key}: remux giving up")


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, body, ctype):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/playlist.m3u":
            self._send(playlist(), "audio/x-mpegurl")
        elif path == "/epg.xml":
            with lock:
                self._send(state["epg"], "application/xml")
        elif path == "/status":
            with lock:
                body = {"updated": state["updated"], "channels": {
                    c["key"]: {"name": c["name"], **{k: v for k, v in state["channels"].get(c["key"], {}).items()
                                                     if k != "url"}} for c in CHANNELS}}
            self._send(json.dumps(body, indent=1).encode(), "application/json")
        elif path.startswith("/stream/"):
            key = path[len("/stream/"):]
            if any(c["key"] == key and c.get("remux") for c in CHANNELS):
                remux(self, key)
            else:
                self.send_error(404)
        elif path == "/healthz":
            ok = state["updated"] is not None and time.time() - state["updated"] < 3 * REFRESH_MIN * 60
            self.send_response(200 if ok else 503)
            self.end_headers()
        else:
            self.send_error(404)


def main():
    global SETTINGS, CHANNELS
    SETTINGS, CHANNELS = load_config(CHANNELS_FILE)
    log(f"{len(CHANNELS)} channels from {CHANNELS_FILE}:", ", ".join(c["name"] for c in CHANNELS))
    load_state()
    try:
        refresh()  # first refresh before serving, so Jellyfin never sees an empty playlist on start
    except Exception as e:
        log("initial refresh crashed:", repr(e))
    threading.Thread(target=loop, daemon=True).start()
    log(f"serving on :{PORT}")
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()


if __name__ == "__main__":
    main()
