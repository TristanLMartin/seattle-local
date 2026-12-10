"""Offline tests: config validation, stream finders, guide parsing, gap filling, playlist + EPG output."""
import http.client
import http.server
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import xml.etree.ElementTree as ET
from unittest import mock

import app

HERE = os.path.dirname(os.path.abspath(__file__))


def ffmpeg_skip_reason():
    """Why the real-ffmpeg test can't run here, or None if it can.

    app.py passes `-extension_picky 0` for remux channels, an HLS option that
    first appeared in ffmpeg 7; older builds reject the whole command line.
    """
    exe = shutil.which("ffmpeg")
    if not exe:
        return "ffmpeg not installed"
    try:
        out = subprocess.run([exe, "-hide_banner", "-h", "demuxer=hls"],
                             capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError) as e:
        return f"could not run ffmpeg: {e}"
    if "extension_picky" not in out:
        return ("needs ffmpeg 7 or later: this ffmpeg's HLS demuxer has no -extension_picky option "
                "(run the tests in the image instead, see README)")
    return None


def write_cfg(obj):
    f = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
    json.dump(obj, f)
    f.close()
    return f.name


class ConfigTests(unittest.TestCase):
    def test_shipped_configs_load(self):
        for name in os.listdir(os.path.join(HERE, "channels")):
            settings, channels = app.load_config(os.path.join(HERE, "channels", name))
            self.assertTrue(channels, name)
            self.assertTrue(settings["id_prefix"])

    def test_rejects_bad_configs(self):
        ok = {"key": "a", "number": 1, "name": "A", "source": {"type": "static", "url": "http://x/a.m3u8"}}
        cases = [
            {"channels": []},
            {"channels": [dict(ok, key="Bad Key")]},
            {"channels": [ok, ok]},
            {"channels": [dict(ok, source={"type": "nope"})]},
            {"channels": [dict(ok, guide={"type": "nope"})]},
            {"channels": [{k: v for k, v in ok.items() if k != "name"}]},
        ]
        for c in cases:
            with self.assertRaises(ValueError, msg=c):
                app.load_config(write_cfg(c))

    def test_number_becomes_string_and_defaults(self):
        settings, channels = app.load_config(write_cfg({"channels": [
            {"key": "a", "number": 12, "name": "A", "source": {"type": "static", "url": "http://x/a.m3u8"}}]}))
        self.assertEqual(channels[0]["number"], "12")
        self.assertEqual(settings["group"], "Local News")


class FinderTests(unittest.TestCase):
    def test_page_regex(self):
        html = '<div data-elvs-stream-url="https://cdn.example/live/master.m3u8?a=1&amp;b=2"></div>'
        with mock.patch.object(app, "page", return_value=html):
            got = app.find_page({"url": "https://station.example/watch",
                                 "pattern": 'data-elvs-stream-url="([^"]+\\.m3u8[^"]*)"'})
        self.assertEqual(got, ["https://cdn.example/live/master.m3u8?a=1&b=2"])

    def test_sinclair_prefers_fast_feed(self):
        s = ('[{"stream_identifier_name":"OTHER","distribution_url":"https://o.example/x.m3u8"},'
             '{"stream_identifier_name":"KXMP","distribution_url":"https://n.example/news.m3u8",'
             '"alternate_playback_url":"https://f.example/fast.m3u8"}],')
        with mock.patch.object(app, "page", return_value=s.replace('"', '\\"')):
            got = app.find_sinclair({"url": "https://station.example/watch", "stream": "KXMP"})
        self.assertEqual(got, ["https://f.example/fast.m3u8", "https://n.example/news.m3u8"])

    def test_iptv_org_lookup(self):
        m3u = '#EXTM3U\n#EXTINF:-1 tvg-id="ABC.us@KXMP",KXMP\nhttps://fast.example/kxmp.m3u8\n'
        app._iptv_cache.clear()
        with mock.patch.object(app, "page", return_value=m3u):
            self.assertEqual(app.find_iptv_org({"tvg_id": "ABC.us@KXMP"}), ["https://fast.example/kxmp.m3u8"])
            self.assertEqual(app.find_iptv_org({"tvg_id": "missing"}), [])


class GuideTests(unittest.TestCase):
    def test_xmltv(self):
        doc = b"""<tv><channel id="c1"><display-name>KXMP News</display-name><icon src="http://i/x.png"/></channel>
        <programme start="20260101120000 +0000" stop="20260101130000 +0000" channel="c1"><title>Noon News</title>
        </programme><programme start="20260101120000 +0000" stop="20260101130000 +0000" channel="c2">
        <title>Other</title></programme></tv>"""
        got = app.guide_xmltv(doc, ["KXMP News"])["KXMP News"]
        self.assertEqual(got["icon"], "http://i/x.png")
        self.assertEqual([p["title"] for p in got["progs"]], ["Noon News"])

    def test_sinclair_schedule(self):
        s = ('"endTimeBlock":{"x":1,"timestamp":1767272400000},"isFastChannel":true,"y":2,'
             '"startTimeBlock":{"timestamp":1767268800000},"timeBlock":"12 PM","title":"Noon &amp; News"')
        self.assertEqual(app.guide_sinclair(s), [{"start": 1767268800, "stop": 1767272400, "title": "Noon & News"}])

    def test_fill_gaps_covers_window_without_overlap(self):
        now = 1_767_270_000
        real = [{"start": now + 1800, "stop": now + 5400, "title": "Real Show"}]
        out = app.fill_gaps(real, "KXMP", now)
        self.assertLessEqual(out[0]["start"], now - 2 * 3600)
        self.assertGreaterEqual(out[-1]["stop"], now + app.GUIDE_HOURS * 3600 - 60)
        for a, b in zip(out, out[1:]):
            self.assertEqual(a["stop"], b["start"])
        self.assertIn("Real Show", [p["title"] for p in out])
        self.assertTrue(all(p["title"] == "KXMP" for p in out if p.get("filler")))


class OutputTests(unittest.TestCase):
    def setUp(self):
        app.SETTINGS, app.CHANNELS = app.load_config(write_cfg({"group": "Testville", "id_prefix": "tv.", "channels": [
            {"key": "a", "number": 2, "name": "A News", "source": {"type": "static", "url": "http://s/a.m3u8"}},
            {"key": "b", "number": 3, "name": "B News", "source": {"type": "static", "url": "http://s/b.m3u8"},
             "remux": True},
            {"key": "c", "number": 4, "name": "C News", "source": {"type": "static", "url": "http://s/c.m3u8"}}]}))
        app.state.update({"channels": {}, "epg": b"", "updated": None})
        app.STATE_FILE = os.path.join(tempfile.mkdtemp(), "state.json")

    def test_refresh_playlist_and_epg(self):
        alive = {"http://s/a.m3u8", "http://s/b.m3u8"}
        with mock.patch.object(app, "check_hls", side_effect=lambda u: u in alive), \
                mock.patch.object(app, "CONTENT_CHECK", False):
            app.refresh()
        m3u = app.playlist().decode()
        self.assertIn('tvg-id="tv.a" tvg-chno="2"', m3u)
        self.assertIn('group-title="Testville",A News\nhttp://s/a.m3u8', m3u)
        self.assertIn(f"{app.SELF}/stream/b", m3u)  # remux channel goes through the relay
        self.assertNotIn("C News", m3u)  # dead channel left out
        root = ET.fromstring(app.state["epg"])
        self.assertEqual([c.get("id") for c in root.findall("channel")], ["tv.a", "tv.b", "tv.c"])
        self.assertTrue(root.findall("programme"))
        self.assertTrue(os.path.exists(app.STATE_FILE))

    def test_keeps_last_good_url(self):
        app.state["channels"]["a"] = {"url": "http://s/old.m3u8", "ok": True}
        with mock.patch.object(app, "check_hls", side_effect=lambda u: u == "http://s/old.m3u8"), \
                mock.patch.object(app, "CONTENT_CHECK", False):
            app.refresh()
        self.assertEqual(app.state["channels"]["a"]["url"], "http://s/old.m3u8")
        self.assertTrue(app.state["channels"]["a"]["ok"])


class UpstreamUrlTests(unittest.TestCase):
    """S1: only http(s) upstream URLs, and ffmpeg may only speak http(s) to them."""

    def test_is_http(self):
        for u in ("http://a/x.m3u8", "https://a.example:8443/x"):
            self.assertTrue(app.is_http(u), u)
        for u in ("file:///etc/passwd", "concat:http://a/x|file:///etc/passwd", "ftp://a/x", "/etc/passwd",
                  "x.m3u8", "http:///x", "data:,#EXTM3U", "subfile,,start,0,end,0,,:/etc/passwd", ""):
            self.assertFalse(app.is_http(u), u)

    def test_fetch_refuses_other_schemes(self):
        with self.assertRaises(ValueError):
            app.fetch("file:///etc/passwd")
        self.assertFalse(app.check_hls("file:///etc/passwd"))

    def _master(self, body, url="https://cdn.example/live/master.m3u8"):
        r = mock.MagicMock()
        r.__enter__.return_value = r
        r.geturl.return_value = url
        r.read.return_value = body.encode()
        return mock.patch.object(app.urllib.request, "urlopen", return_value=r)

    def test_best_variant_skips_non_http_variants(self):
        body = ("#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=9000000\nfile:///etc/passwd\n"
                "#EXT-X-STREAM-INF:BANDWIDTH=8000000\nconcat:https://x/a.ts|file:///etc/hostname\n"
                "#EXT-X-STREAM-INF:BANDWIDTH=2000000\nlow/index.m3u8\n")
        with self._master(body):
            self.assertEqual(app.best_variant("https://cdn.example/live/master.m3u8"),
                             "https://cdn.example/live/low/index.m3u8")

    def test_best_variant_falls_back_to_master_when_no_http_variant(self):
        body = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=9000000\nfile:///etc/passwd\n"
        with self._master(body):
            self.assertEqual(app.best_variant("https://cdn.example/m.m3u8"), "https://cdn.example/m.m3u8")

    def test_best_variant_refuses_non_http_master(self):
        with self.assertRaises(ValueError):
            app.best_variant("file:///etc/passwd")
        with self._master("#EXTM3U\n", url="file:///etc/passwd"), self.assertRaises(ValueError):
            app.best_variant("https://cdn.example/m.m3u8")

    def test_pick_stream_ignores_non_http_candidates(self):
        ch = {"key": "a", "source": {"type": "static", "url": "file:///etc/passwd"}}
        with mock.patch.object(app, "check_hls") as check:
            self.assertEqual(app.pick_stream(ch), (None, None, "no candidate serves HLS"))
        check.assert_not_called()

    def test_every_ffmpeg_gets_the_whitelist(self):
        wl = ["-protocol_whitelist", "https,http,tls,tcp,crypto"]
        with mock.patch.object(app, "best_variant", side_effect=lambda u: u), \
                mock.patch.object(app.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stderr="mean_volume: -20.0 dB")
            app.content_ok("https://a/x.m3u8")
            app.content_ok("https://a/x.m3u8", lax_segments=True)
        plain, lax = (c.args[0] for c in run.call_args_list)
        for args in (plain, lax):
            i = args.index("-i")
            self.assertEqual(args[args.index("-protocol_whitelist"):][:2], wl)
            self.assertLess(args.index("-protocol_whitelist"), i)
        self.assertNotIn("-extension_picky", plain)
        self.assertIn("-extension_picky", lax)
        self.assertLess(lax.index("-extension_picky"), lax.index("-i"))

        # The relay: one ffmpeg run that ends immediately, then the client goes away.
        app.state["channels"]["r"] = {"url": "https://a/x.m3u8"}
        h = mock.Mock()
        h.wfile.write.side_effect = BrokenPipeError
        proc = mock.Mock(returncode=0)
        proc.stdout.read.return_value = b"x"
        with mock.patch.object(app, "best_variant", side_effect=lambda u: u), \
                mock.patch.object(app.subprocess, "Popen", return_value=proc) as popen:
            app.remux(h, "r")
        args = popen.call_args.args[0]
        self.assertEqual(args[args.index("-protocol_whitelist"):][:2], wl)
        self.assertLess(args.index("-protocol_whitelist"), args.index("-i"))
        self.assertIn("-extension_picky", args)

    def test_real_ffmpeg_applies_whitelist_to_segments(self):
        """A real ffmpeg reading a playlist from a local HTTP server whose segments use other protocols.
        ffmpeg's own default for HLS-over-HTTP still allows udp, rtp, data and httpproxy; ours doesn't."""
        reason = ffmpeg_skip_reason()
        if reason:
            self.skipTest(reason)
        segs = ["httpproxy://127.0.0.1:9/a.ts", "file:///etc/hostname"]
        playlist = "#EXTM3U\n#EXT-X-TARGETDURATION:2\n" + "".join(f"#EXTINF:2.0,\n{u}\n" for u in segs)
        playlist += "#EXT-X-ENDLIST\n"

        class P(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = playlist.encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), P)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        runs = []
        real_run = app.subprocess.run

        def spy(*a, **kw):
            runs.append(real_run(*a, **kw))
            return runs[-1]

        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}/live.m3u8"
            with mock.patch.object(app, "best_variant", side_effect=lambda u: u), \
                    mock.patch.object(app.subprocess, "run", side_effect=spy):
                ok, why = app.content_ok(url, seconds=2, lax_segments=True)
        finally:
            srv.shutdown()
        self.assertFalse(ok)
        self.assertIn("unreadable", why)
        self.assertIn("Protocol 'httpproxy' not on whitelist 'https,http,tls,tcp,crypto'", runs[0].stderr)


class StreamLimitTests(unittest.TestCase):
    """S2: at most MAX_STREAMS relays at once; the rest get 503."""

    def setUp(self):
        app.SETTINGS, app.CHANNELS = app.load_config(write_cfg({"channels": [
            {"key": "r", "number": 1, "name": "R", "source": {"type": "static", "url": "https://s/r.m3u8"},
             "remux": True}]}))
        app.state["channels"] = {"r": {"url": "https://s/r.m3u8", "ok": True}}
        self.release = threading.Event()
        self.running = []

        def fake_relay(handler, key, master):
            self.running.append(key)
            handler.send_response(200)
            handler.end_headers()
            self.release.wait(10)

        patches = [mock.patch.object(app, "_relay", side_effect=fake_relay),
                   mock.patch.object(app, "streams", threading.BoundedSemaphore(2)),
                   mock.patch.object(app, "MAX_STREAMS", 2)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.srv = app.ThreadingHTTPServer(("127.0.0.1", 0), app.H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.addCleanup(self.release.set)

    def get(self, path="/stream/r"):
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1], timeout=10)
        c.request("GET", path)
        return c, c.getresponse()

    def test_third_stream_is_refused_until_one_ends(self):
        first = [self.get() for _ in range(2)]
        self.assertEqual([r.status for _, r in first], [200, 200])
        _, third = self.get()
        self.assertEqual(third.status, 503)
        self.release.set()
        for c, _ in first:
            c.close()
        for _ in range(100):  # the semaphore is released when the relays return
            if app.streams._value == 2:
                break
            time.sleep(0.02)
        self.release.clear()
        c, again = self.get()
        self.assertEqual(again.status, 200)
        self.release.set()
        c.close()

    def test_unknown_or_non_remux_key_is_404(self):
        _, r = self.get("/stream/nope")
        self.assertEqual(r.status, 404)


if __name__ == "__main__":
    unittest.main()
