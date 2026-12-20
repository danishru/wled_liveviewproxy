"""Loopback-only tests using the real proxy view and a simulated WLED endpoint."""

import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from custom_components.wled_liveviewproxy import async_unload_entry, views
from custom_components.wled_liveviewproxy.const import DOMAIN


async def eventually(predicate):
    async with asyncio.timeout(2):
        while not predicate():
            await asyncio.sleep(0.005)


class PreviewTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.opened = 0
        self.streams = set()
        device = web.Application()
        device.router.add_get("/ws", self.device)
        server = TestServer(device)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        self.connections = {"client_ws_list": [], "wled_ws": None, "wled_task": None}
        self.entry = {
            "entry_id": "test",
            "wled_ip": f"{server.host}:{server.port}",
            "connections": self.connections,
        }
        self.domain = {"test": self.entry}
        self.hass = SimpleNamespace(data={DOMAIN: self.domain})
        app = web.Application()
        app["hass"] = self.hass

        async def handler(request):
            return await views.WledWSView().get(request, "test")

        app.router.add_get("/view", handler)
        self.browser = TestClient(TestServer(app))
        await self.browser.start_server()
        self.addAsyncCleanup(self.browser.close)
        self.addAsyncCleanup(views.shutdown_preview, self.entry)
        if self._testMethodName != "test_real_grace_after_browser_network_loss":
            self.enterContext(patch.object(views, "PREVIEW_GRACE_SECONDS", 0.15))

    async def device(self, request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        command = await ws.receive_json()
        if command == {"v": True}:
            await ws.send_json({"state": {"on": False}, "info": {}})
            return ws
        self.assertEqual(command, {"lv": True})
        self.opened += 1
        self.streams.add(ws)
        try:
            async for _ in ws:
                pass
        finally:
            self.streams.discard(ws)
        return ws

    async def connect(self):
        ws = await self.browser.ws_connect("/view")
        await eventually(lambda: self.streams)
        return ws

    async def frame(self, *viewers):
        for stream in list(self.streams):
            await stream.send_bytes(b"L\x01\x01\x02\x03")
        for ws in viewers:
            self.assertEqual(await ws.receive_str(timeout=1), "rgb(1,2,3)")

    async def test_last_viewer_stops_busy_stream(self):
        first = await self.connect()
        second = await self.connect()
        await self.frame(first, second)
        await first.close()
        await asyncio.sleep(0.2)
        await self.frame(second)
        self.assertEqual(self.opened, 1)
        await second.close()
        await eventually(lambda: "preview_expiry" in self.entry)
        for _ in range(3):
            await self.frame()
            await asyncio.sleep(0.02)
        await eventually(lambda: not self.streams and not self.connections["wled_task"])
        self.assertIsNone(self.connections["wled_ws"])

    async def test_return_during_grace_reuses_stream(self):
        first = await self.connect()
        await first.close()
        await eventually(lambda: "preview_expiry" in self.entry)
        second = await self.connect()
        await asyncio.sleep(0.2)
        await self.frame(second)
        self.assertEqual(self.opened, 1)
        await second.close()

    async def test_return_during_cancellation_restarts_once(self):
        first = await self.connect()
        await first.close()
        await eventually(lambda: "preview_expiry" in self.entry)
        views._cancel_expiry(self.entry)
        views._expire_preview(self.entry)
        viewer = AsyncMock()
        self.connections["client_ws_list"].append(viewer)
        views._start_preview(self.entry)
        await eventually(lambda: self.opened == 2 and len(self.streams) == 1)
        await self.frame()
        await eventually(lambda: viewer.send_str.await_count == 1)

    async def test_unload_closes_viewers_stream_and_timer(self):
        ws = await self.connect()
        await self.frame(ws)
        views.schedule_update_state(self.entry["wled_ip"], self.entry)
        timer = self.entry["update_timer"]
        await async_unload_entry(self.hass, SimpleNamespace(entry_id="test"))
        await ws.receive(timeout=1)
        self.assertTrue(ws.closed)
        await eventually(lambda: not self.streams)
        self.assertTrue(timer.cancelled())
        self.assertNotIn("test", self.domain)
        self.assertNotIn("preview_expiry", self.entry)
        self.assertFalse(self.connections["client_ws_list"])

    async def test_unload_during_grace(self):
        ws = await self.connect()
        await ws.close()
        await eventually(lambda: "preview_expiry" in self.entry)
        expiry = self.entry["preview_expiry"]
        await views.shutdown_preview(self.entry)
        self.assertTrue(expiry.cancelled())
        await eventually(lambda: not self.streams)
        self.assertFalse(self.entry["updates"])

    async def test_failed_viewer_send_also_starts_cleanup(self):
        viewer = AsyncMock()
        viewer.send_str.side_effect = ConnectionError()
        self.connections["client_ws_list"].append(viewer)
        views._start_preview(self.entry)
        await eventually(lambda: self.streams)
        await self.frame()
        await eventually(lambda: not self.streams)
        self.assertFalse(self.connections["client_ws_list"])
        viewer.close.assert_awaited_once()

    async def test_real_grace_after_browser_network_loss(self):
        ws = await self.connect()
        await self.frame(ws)
        start = asyncio.get_running_loop().time()
        ws._response.connection.transport.abort()
        await eventually(lambda: "preview_expiry" in self.entry)
        async with asyncio.timeout(7):
            while self.streams:
                await self.frame()
                await asyncio.sleep(0.05)
        self.assertGreaterEqual(asyncio.get_running_loop().time() - start, 4.95)
        self.assertFalse(self.connections["client_ws_list"])
        await ws.close()

    async def test_unload_during_handshake(self):
        started = asyncio.Event()

        async def pending(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()

        with patch.object(views.ClientSession, "ws_connect", pending):
            viewer = AsyncMock()
            self.connections["client_ws_list"].append(viewer)
            views._start_preview(self.entry)
            await asyncio.wait_for(started.wait(), 1)
            await views.shutdown_preview(self.entry)
            viewer.close.assert_awaited_once()
            self.assertIsNone(self.connections["wled_task"])
            self.assertIsNone(self.connections["wled_ws"])
