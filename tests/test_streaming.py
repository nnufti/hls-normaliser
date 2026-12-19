"""Offline startup, completion and gateway regressions."""
import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from test_playlists import server


class StreamingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ch = server.Channel('#EXTINF:-1 tvg-id="test",Test', [], 'https://example.test/live')
        self.app = {"http": object(), "catalog": SimpleNamespace(classes={})}

    async def asyncTearDown(self):
        channels = list(server.HlsChannel.live.values())
        for hc in channels:
            hc.task.cancel()
            hc.watch.cancel()
        await asyncio.gather(*(t for hc in channels for t in (hc.task, hc.watch)), return_exceptions=True)
        server.HlsChannel.live.clear()

    async def test_one_segment_is_ready_without_waiting_for_three(self):
        async def run(session):
            await session.sink(b'ts', 6)
            await asyncio.Future()
        with patch.object(server.Session, 'run', run):
            hc = server.HlsChannel.get(self.app, self.ch)
            text = await asyncio.wait_for(hc.playlist(), 1)
            self.assertIn('/seg/test/0.ts', text)

    async def test_finished_clip_is_retained_and_not_restarted(self):
        async def run(session):
            session.endlist = True
            await session.sink(b'ts', 6)
        with patch.object(server.Session, 'run', run):
            hc = server.HlsChannel.get(self.app, self.ch)
            await asyncio.wait_for(hc.task, 1)
            self.assertIs(server.HlsChannel.get(self.app, self.ch), hc)
            self.assertIn('#EXT-X-ENDLIST', await hc.playlist())
            self.assertEqual(hc.segment(0), b'ts')

    async def test_passthrough_errors_are_safe_gateway_responses(self):
        request = SimpleNamespace(app=self.app, headers={})
        errors = ((RuntimeError('https://user:password@host/path?token=SECRET'), 502),
                  (TimeoutError('SECRET'), 504))
        for error, status in errors:
            with (self.subTest(status=status),
                  patch.object(server, 'fetch_text', side_effect=error),
                  patch.object(server, 'log') as log):
                with self.assertRaises(server.web.HTTPException) as caught:
                    await server.passthrough(request, self.ch, self.ch.url)
                self.assertEqual(caught.exception.status, status)
                self.assertNotIn('SECRET', caught.exception.text)
                self.assertNotIn('SECRET', str(log.call_args_list))

    async def test_bad_catalog_does_not_replace_previous_channels(self):
        cat = server.Catalog()
        cat.channels[self.ch.id] = self.ch
        response = MagicMock()
        response.text = AsyncMock(return_value='<html>Sign in</html>')
        http = MagicMock()
        http.get.return_value.__aenter__.return_value = response
        with self.assertRaises(server.web.HTTPBadGateway):
            await server.playlist(SimpleNamespace(app={'catalog': cat, 'http': http}))
        self.assertIs(cat.channels[self.ch.id], self.ch)

    async def test_failed_final_segment_is_not_an_empty_success(self):
        text = '#EXTM3U\n#EXTINF:2,\nclip.ts\n#EXT-X-ENDLIST\n'
        with patch.object(server, 'fetch_text', return_value=(self.ch.url, text, [])), \
                patch.object(server.Session, 'get_bytes', side_effect=TimeoutError('SECRET')):
            hc = server.HlsChannel.get(self.app, self.ch)
            with self.assertRaises(server.web.HTTPGatewayTimeout):
                await asyncio.wait_for(hc.playlist(), 1)
            self.assertNotIn(self.ch.id, server.HlsChannel.live)

    async def test_partly_failed_clip_is_not_cached_as_complete(self):
        text = '#EXTM3U\n#EXTINF:2,\na.ts\n#EXTINF:2,\nb.ts\n#EXT-X-ENDLIST\n'
        async def emit(session, seg, disc):
            if seg.seq == 0:
                await session.write(b'first', 2)
            else:
                session.error = server.web.HTTPBadGateway(text='Missing last segment')
        with patch.object(server, 'fetch_text', return_value=(self.ch.url, text, [])), \
                patch.object(server.Session, 'emit', emit):
            hc = server.HlsChannel.get(self.app, self.ch)
            with self.assertRaises(server.web.HTTPBadGateway) as caught:
                await asyncio.wait_for(hc.playlist(), 1)
            self.assertEqual(caught.exception.text, 'Missing last segment')
        self.assertNotIn(self.ch.id, server.HlsChannel.live)

    async def test_processing_exception_during_final_clip_does_not_restart_it(self):
        text = '#EXTM3U\n#EXTINF:2,\na.ts\n#EXTINF:2,\nb.ts\n#EXT-X-ENDLIST\n'

        async def emit(session, seg, disc):
            if seg.seq == 0:
                await session.write(b'first', 2)
            else:
                raise ValueError('bad media')

        with (patch.object(server, 'fetch_text', return_value=(self.ch.url, text, [])) as fetch,
              patch.object(server.Session, 'emit', emit)):
            hc = server.HlsChannel.get(self.app, self.ch)
            with self.assertRaises(server.web.HTTPBadGateway):
                await asyncio.wait_for(hc.playlist(), 1)
            fetch.assert_awaited_once()
            self.assertNotIn(self.ch.id, server.HlsChannel.live)

    async def test_endlist_retries_missing_live_tail_without_replaying_good_media(self):
        live = '#EXTM3U\n#EXTINF:2,\na.ts\n#EXTINF:2,\nb.ts\n'
        playlists = [(self.ch.url, live, []), (self.ch.url, live + '#EXT-X-ENDLIST\n', [])]
        calls = []

        async def emit(session, seg, disc):
            calls.append(seg.seq)
            if len(calls) == 2:
                session.error = server.web.HTTPBadGateway(text='Missing last segment')
            else:
                await session.write(str(seg.seq).encode(), 2)

        with (patch.object(server, 'fetch_text', side_effect=playlists),
              patch.object(server.Session, 'emit', emit),
              patch.object(server.asyncio, 'sleep', AsyncMock())):
            hc = server.HlsChannel.get(self.app, self.ch)
            hc.watch.cancel()
            await asyncio.wait_for(hc.task, 1)
            self.assertEqual(calls, [0, 1, 1])
            self.assertEqual(hc.segment(1), b'1')
            self.assertIn('#EXT-X-ENDLIST', await hc.playlist())

    async def test_slow_finalization_serves_available_media_at_deadline(self):
        async def run(session):
            session.endlist = True
            await session.sink(b'first', 2)
            await asyncio.Future()
        with patch.object(server.Session, 'run', run), patch.object(server.HlsChannel, 'STARTUP', .02):
            hc = server.HlsChannel.get(self.app, self.ch)
            result = await hc.playlist()
        self.assertIn('/seg/test/0.ts', result)
        self.assertNotIn('#EXT-X-ENDLIST', result)
        self.assertFalse(hc.task.done())

    async def test_direct_media_playlist_is_consumed_on_first_read(self):
        text = '#EXTM3U\n#EXTINF:2,\nclip.ts\n#EXT-X-ENDLIST\n'
        session = server.Session(self.app, self.ch, AsyncMock())
        async def emit(seg, disc):
            await session.write(b'clip', seg.duration)
        with patch.object(server, 'fetch_text', return_value=(self.ch.url, text, [])) as fetch, \
                patch.object(session, 'emit', emit):
            await asyncio.wait_for(session.run(), 1)
            self.assertTrue(session.endlist)
        fetch.assert_awaited_once()
        session.sink.assert_awaited_once_with(b'clip', 2)

    async def test_startup_deadline_has_retry_response_and_preserves_worker(self):
        async def run(session):
            await asyncio.Future()
        with patch.object(server.Session, 'run', run), patch.object(server.HlsChannel, 'STARTUP', .01):
            hc = server.HlsChannel.get(self.app, self.ch)
            with self.assertRaises(server.web.HTTPServiceUnavailable) as caught:
                await hc.playlist()
            self.assertEqual(caught.exception.headers['Retry-After'], '2')
            self.assertFalse(hc.task.done())
            self.assertEqual(hc.waiters, 0)

    async def test_hls_failure_returns_safe_gateway_error(self):
        with (patch.object(server.Session, 'open', side_effect=TimeoutError('SECRET')),
              patch.object(server, 'log') as log):
            hc = server.HlsChannel.get(self.app, self.ch)
            with self.assertRaises(server.web.HTTPGatewayTimeout) as caught:
                await asyncio.wait_for(hc.playlist(), 1)
            self.assertNotIn('SECRET', caught.exception.text)
            self.assertNotIn('SECRET', str(log.call_args_list))

    async def test_http_failure_logs_operation_and_status_without_upstream_details(self):
        error = server.aiohttp.ClientResponseError(
            SimpleNamespace(real_url='https://example.test?token=SECRET'), (), status=403, message='SECRET')
        with patch.object(server, 'log') as log:
            response = server.upstream_error('media playlist', error)
        self.assertEqual(response.status, 502)
        self.assertNotIn('SECRET', response.text)
        log.assert_called_once_with('media playlist failed: ClientResponseError (HTTP 403)')

    async def test_cancellation_is_not_translated_or_restarted(self):
        with patch.object(server, 'fetch_text', AsyncMock(side_effect=asyncio.CancelledError)):
            with self.assertRaises(asyncio.CancelledError):
                await server.passthrough(SimpleNamespace(app=self.app, headers={}), self.ch, self.ch.url)
        with patch.object(server.Session, 'open', AsyncMock(side_effect=asyncio.CancelledError)):
            hc = server.HlsChannel.get(self.app, self.ch)
            with self.assertRaises(asyncio.CancelledError):
                await hc.task
            self.assertNotIn(self.ch.id, server.HlsChannel.live)

    async def test_long_complete_playlist_is_bounded_and_published_atomically(self):
        text = '#EXTM3U\n' + ''.join(f'#EXTINF:6,\n{i}.ts\n' for i in range(30)) + '#EXT-X-ENDLIST\n'
        async def emit(session, seg, disc):
            await session.write(str(seg.seq).encode(), 6)
            await asyncio.sleep(0)
        with patch.object(server.Session, 'emit', emit), \
                patch.object(server, 'fetch_text', return_value=(self.ch.url, text, [])):
            hc = server.HlsChannel.get(self.app, self.ch)
            result = await asyncio.wait_for(hc.playlist(), 1)
            self.assertIn('#EXT-X-ENDLIST', result)
            self.assertEqual(len(hc.segs), hc.WINDOW)
            self.assertEqual(hc.segment(0), b'20')
            self.assertEqual(hc.segment(9), b'29')

    async def test_empty_final_channel_has_endlist(self):
        text = '#EXTM3U\n#EXT-X-ENDLIST\n'
        with patch.object(server, 'fetch_text', return_value=(self.ch.url, text, [])) as fetch:
            hc = server.HlsChannel.get(self.app, self.ch)
            self.assertIn('#EXT-X-ENDLIST', await asyncio.wait_for(hc.playlist(), 1))
            fetch.assert_awaited_once()

    async def test_completed_channel_expires_on_idle(self):
        text = '#EXTM3U\n#EXT-X-ENDLIST\n'
        with patch.object(server, 'fetch_text', return_value=(self.ch.url, text, [])):
            hc = server.HlsChannel.get(self.app, self.ch)
            await asyncio.wait_for(hc.task, 1)
            hc.watch.cancel()
            await asyncio.gather(hc.watch, return_exceptions=True)
            hc.last_access = 0
            with patch.object(server.asyncio, 'sleep', AsyncMock()):
                await hc._watch()
            self.assertNotIn(self.ch.id, server.HlsChannel.live)

    async def test_waiting_request_protects_slow_upstream_from_idle_expiry(self):
        async def run(session):
            await asyncio.Future()
        with patch.object(server.Session, 'run', run):
            hc = server.HlsChannel.get(self.app, self.ch)
            hc.watch.cancel()
            await asyncio.gather(hc.watch, return_exceptions=True)
            hc.waiters = 1
            hc.last_access = 0
            with patch.object(server.asyncio, 'sleep', AsyncMock(side_effect=[None, asyncio.CancelledError])):
                with self.assertRaises(asyncio.CancelledError):
                    await hc._watch()
            self.assertFalse(hc.task.cancelled())
            self.assertEqual(hc.task.cancelling(), 0)
            hc.waiters = 0

    async def test_catalog_timeout_has_bounded_request_and_safe_response(self):
        http = SimpleNamespace(get=Mock(side_effect=TimeoutError('SECRET')))
        cat = server.Catalog()
        with patch.object(server, 'log') as log:
            with self.assertRaises(server.web.HTTPGatewayTimeout):
                await cat.refresh(http)
            self.assertEqual(http.get.call_args.kwargs['timeout'].total, 15)
            self.assertNotIn('SECRET', str(log.call_args_list))

    async def test_interrupted_live_session_reconnects(self):
        calls = 0

        async def run(session):
            nonlocal calls
            calls += 1
            if calls == 1:
                await session.write(b'live', 6)
                session.error = server.web.HTTPBadGateway()
                return
            await session.write(b'reconnected', 6)
            await asyncio.Future()

        with patch.object(server.Session, 'run', run), patch.object(server.asyncio, 'sleep', AsyncMock()):
            hc = server.HlsChannel.get(self.app, self.ch)
            hc.watch.cancel()
            await asyncio.wait_for(hc.playlist(), 1)
            self.assertEqual(calls, 2)
            self.assertEqual(hc.segment(0), b'live')
            self.assertEqual(hc.segment(1), b'reconnected')
