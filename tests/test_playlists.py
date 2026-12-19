"""Offline playlist regressions; run with python -m unittest discover -s tests."""
import asyncio
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import unquote

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
with tempfile.TemporaryDirectory() as data_dir:
    with patch.dict(os.environ, {"DATA_DIR": data_dir}):
        import server


class FragmentedBody:
    def __init__(self, body, fragment_size):
        self.body = body
        self.fragment_size = fragment_size
        self.offset = 0
        self.read_sizes = []

    async def read(self, size):
        if size <= 0:
            raise AssertionError("reads must be bounded and positive")
        self.read_sizes.append(size)
        end = min(len(self.body), self.offset + min(size, self.fragment_size))
        result = self.body[self.offset:end]
        self.offset = end
        await asyncio.sleep(0)
        return result


class Response:
    def __init__(self, content):
        self.content = content
        self.url = "https://cdn.example/live/master.m3u8"
        self.history = [SimpleNamespace(url="https://origin.example/live")]

    def raise_for_status(self):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass


class FetchTextTests(unittest.IsolatedAsyncioTestCase):
    async def fetch(self, body, fragment_size):
        content = FragmentedBody(body, fragment_size)
        http = SimpleNamespace(get=lambda *args, **kwargs: Response(content))
        return await server.fetch_text(http, "https://origin.example/live", {}), content

    async def test_fragmented_playlist_is_complete_and_preserves_redirect_chain(self):
        body = '#EXTM3U\n#EXTINF:6,\nsegment-\N{SNOWMAN}.ts\n'.encode()
        (final, text, chain), content = await self.fetch(body, 1)
        self.assertEqual(text, body.decode())
        self.assertEqual(final, chain[-1])
        self.assertEqual(chain[0], "https://origin.example/live")
        self.assertGreater(len(content.read_sizes), 1)

    async def test_exact_limit_and_empty_body_are_accepted(self):
        for body in (b"", b"#EXTM3U\n".ljust(4 * 1024 * 1024, b"x")):
            with self.subTest(size=len(body)):
                (_, text, _), content = await self.fetch(body, 16381)
                self.assertEqual(text.encode(), body)
                self.assertLessEqual(max(content.read_sizes), 64 * 1024)

    async def test_oversize_is_rejected_after_one_extra_byte(self):
        limit = 4 * 1024 * 1024
        content = FragmentedBody(b"#EXTM3U\n".ljust(limit + 100000, b"x"), 16381)
        http = SimpleNamespace(get=lambda *args, **kwargs: Response(content))
        with self.assertRaisesRegex(ValueError, "4 MiB"):
            await server.fetch_text(http, "https://origin.example/live", {})
        self.assertEqual(content.offset, limit + 1)
        self.assertLessEqual(max(content.read_sizes), 64 * 1024)

    async def test_continuous_transport_stream_stays_direct_without_waiting_for_eof(self):
        packet = b"\x47" + bytes(187)
        content = SimpleNamespace(read=AsyncMock(side_effect=[packet * 7, AssertionError("read past prefix")]))
        http = SimpleNamespace(get=lambda *args, **kwargs: Response(content))
        ch = server.Channel('#EXTINF:-1 tvg-id="ts",TS', [], "https://origin.example/live.ts")
        self.assertEqual(await server.classify(http, ch), ("direct", "not hls"))


class SessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_damaged_segment_does_not_use_up_first_video_probe(self):
        app = {"http": None, "catalog": SimpleNamespace(classes={})}
        ch = server.Channel('#EXTINF:-1 tvg-id="one",One', [], "https://example.org/")
        sink = AsyncMock()
        session = server.Session(app, ch, sink)
        seg = server.parse_media("#EXTM3U\n#EXTINF:6,\n1.ts", ch.url).segments[0]
        video = session.mux._pat_pmt({"v": (0x1B, b"")})
        video += session.mux._packetize(0x100, b"\x00\x00\x01\xe0\x00\x00\x80\x80\x05\x21\x00\x01\x00\x01")
        session.get_bytes = AsyncMock(side_effect=[bytes(188), video])
        session.probe = AsyncMock()
        await session.emit(seg, True)
        session.probe.assert_not_awaited()
        sink.assert_not_awaited()
        self.assertTrue(session.pending_disc)
        await session.emit(seg, False)
        session.probe.assert_awaited_once_with(video)
        sink.assert_awaited_once()


class PassthroughTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ch = SimpleNamespace(id="channel /one", headers={"User-Agent": "source-agent",
                                                            "Referer": "https://origin.example/"})
        self.request = SimpleNamespace(app={"http": object()}, headers={"User-Agent": "player"})

    async def test_upstream_sign_in_page_is_not_a_playlist(self):
        url = "https://cdn.example/live.m3u8?sig=private"
        page = "<html>Sign in</html>"
        with patch.object(server, "fetch_text", AsyncMock(return_value=(url, page, []))):
            with self.assertRaises(server.web.HTTPBadGateway) as caught:
                await server.passthrough(self.request, self.ch, url)
        self.assertNotIn("private", caught.exception.text)
        self.assertNotIn(page, caught.exception.text)

    async def test_nested_variants_and_audio_keep_working_across_cdns(self):
        master = ('#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,URI="https://audio.example/live.m3u8?x=1"\n'
                  '#EXT-X-STREAM-INF:BANDWIDTH=100\n../video/low.m3u8?sig=abc\n')
        final = "https://cdn.example/live/master.m3u8"
        with patch.object(server, "fetch_text", AsyncMock(return_value=(final, master, []))) as fetch:
            response = await server.passthrough(self.request, self.ch, self.ch.id)
        self.assertEqual(fetch.call_args.args[2], {"User-Agent": "player", "Referer": "https://origin.example/"})
        lines = response.text.splitlines()
        links = [server.URI_ATTR_RE.search(lines[1]).group(1), lines[3]]
        urls = ["https://audio.example/live.m3u8?x=1", "https://cdn.example/video/low.m3u8?sig=abc"]
        media = '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="key.bin"\n#EXT-X-MAP:URI="init.mp4"\n#EXTINF:6,\nseg.ts\n'
        for link, url in zip(links, urls):
            cid, token = link[len("/pt/"):].rsplit("/", 1)
            request = SimpleNamespace(app=self.request.app, headers={},
                                      match_info={"cid": unquote(cid), "token": token[:-5]})
            with patch.object(server, "lookup", AsyncMock(return_value=self.ch)), \
                    patch.object(server.Orphans, "admit", AsyncMock()), \
                    patch.object(server, "fetch_text", AsyncMock(return_value=(url, media, []))) as fetch:
                nested = await server.nested_playlist(request)
            self.assertEqual(fetch.call_args.args[1], url)
            self.assertIn('URI="' + server.urljoin(url, "key.bin") + '"', nested.text)
            self.assertIn('URI="' + server.urljoin(url, "init.mp4") + '"', nested.text)
            self.assertIn(server.urljoin(url, "seg.ts"), nested.text)

    async def test_invalid_tokens_are_rejected_before_lookup_or_requests(self):
        url = "https://cdn.example/media.m3u8"
        valid = server.playlist_token(self.ch.id, url)
        payload, signature = valid.rsplit(".", 1)
        tokens = [server.b64(url), "", ".", valid + "x", valid + "\N{SNOWMAN}", "!" + valid,
                  payload + "." + ("0" if signature[0] != "0" else "1") + signature[1:],
                  server.playlist_token("another-channel", url),
                  server.b64("https://other.example/") + "." + signature]
        with patch.object(server, "lookup", AsyncMock()) as lookup, \
                patch.object(server.Orphans, "admit", AsyncMock()) as admit, \
                patch.object(server, "fetch_text", AsyncMock()) as fetch:
            for token in tokens:
                request = SimpleNamespace(match_info={"cid": self.ch.id, "token": token})
                with self.subTest(token=token), self.assertRaises(server.web.HTTPNotFound):
                    await server.nested_playlist(request)
            lookup.assert_not_awaited()
            admit.assert_not_awaited()
            fetch.assert_not_awaited()

    def test_restart_invalidates_nested_links(self):
        token = server.playlist_token(self.ch.id, "https://cdn.example/live.m3u8")
        with patch.object(server, "_PLAYLIST_TOKEN_KEY", os.urandom(32)):
            with self.assertRaises(ValueError):
                server.playlist_url(self.ch.id, token)


if __name__ == "__main__":
    unittest.main()
