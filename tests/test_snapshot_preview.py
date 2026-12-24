"""Exercise snapshot routing without a Home Assistant installation."""

import ast
import logging
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp import web

SOURCE = Path(__file__).resolve().parents[1] / "custom_components" / "hikvision_plus" / "api.py"
CAMERA_SOURCE = SOURCE.with_name("camera.py")


def snapshot_handler(coordinator):
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    view = next(
        node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "SnapshotView"
    )
    method = next(
        node for node in view.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "get"
    )
    method.decorator_list = []
    scope = {
        "web": web,
        "_get_coordinator": lambda hass, device: coordinator,
        "_get_channel": lambda coordinator, channel: SimpleNamespace(id=int(channel)),
        "_int_param": lambda request, name, default, maximum: int(request.query.get(name, default)),
    }
    future = ast.parse("from __future__ import annotations").body[0]
    exec(compile(ast.Module(body=[future, method], type_ignores=[]), str(SOURCE), "exec"), scope)
    return scope["get"]


def camera_image_handler():
    tree = ast.parse(CAMERA_SOURCE.read_text(encoding="utf-8"))
    camera = next(
        node for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "HikvisionCamera"
    )
    method = next(
        node for node in camera.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_camera_image"
    )
    scope = {"HikvisionError": RuntimeError, "_LOGGER": logging.getLogger(__name__)}
    future = ast.parse("from __future__ import annotations").body[0]
    exec(
        compile(ast.Module(body=[future, method], type_ignores=[]), str(CAMERA_SOURCE), "exec"),
        scope,
    )
    return scope["async_camera_image"]


class SnapshotPreviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_prefers_camera_then_falls_back_to_nvr(self):
        preview = AsyncMock(side_effect=[b"camera", None])
        nvr = AsyncMock(return_value=b"nvr")
        coordinator = SimpleNamespace(
            camera_detections=SimpleNamespace(async_preview=preview),
            api=SimpleNamespace(async_snapshot=nvr),
        )
        get = snapshot_handler(coordinator)
        request = SimpleNamespace(app={"hass": object()}, query={})
        self.assertEqual((await get(None, request, "nvr", "4")).body, b"camera")
        preview.assert_awaited_once_with(4, 2)
        nvr.assert_not_awaited()
        self.assertEqual((await get(None, request, "nvr", "4")).body, b"nvr")
        nvr.assert_awaited_once_with(4, 2)

    async def test_explicit_stream_prefers_camera_then_uses_same_nvr_stream(self):
        preview = AsyncMock(side_effect=[b"camera", None])
        nvr = AsyncMock(return_value=b"nvr")
        coordinator = SimpleNamespace(
            camera_detections=SimpleNamespace(async_preview=preview),
            api=SimpleNamespace(async_snapshot=nvr),
        )
        request = SimpleNamespace(app={"hass": object()}, query={"stream": "1"})
        get = snapshot_handler(coordinator)
        self.assertEqual((await get(None, request, "nvr", "4")).body, b"camera")
        preview.assert_awaited_once_with(4, 1)
        nvr.assert_not_awaited()
        self.assertEqual((await get(None, request, "nvr", "4")).body, b"nvr")
        nvr.assert_awaited_once_with(4, 1)

    async def test_camera_entity_prefers_direct_and_falls_back_to_configured_stream(self):
        preview = AsyncMock(side_effect=[b"camera", None, None])
        nvr = AsyncMock(side_effect=[b"nvr", RuntimeError("offline")])
        camera = SimpleNamespace(
            channel=SimpleNamespace(id=4),
            _snapshot_stream=1,
            coordinator=SimpleNamespace(
                camera_detections=SimpleNamespace(async_preview=preview),
                api=SimpleNamespace(async_snapshot=nvr),
            ),
        )
        get = camera_image_handler()
        self.assertEqual(await get(camera), b"camera")
        preview.assert_awaited_once_with(4, 1)
        nvr.assert_not_awaited()
        self.assertEqual(await get(camera), b"nvr")
        nvr.assert_awaited_once_with(4, 1)
        self.assertIsNone(await get(camera))

    async def test_camera_entity_uses_configured_substream_directly(self):
        preview = AsyncMock(return_value=b"camera")
        nvr = AsyncMock()
        camera = SimpleNamespace(
            channel=SimpleNamespace(id=4),
            _snapshot_stream=2,
            coordinator=SimpleNamespace(
                camera_detections=SimpleNamespace(async_preview=preview),
                api=SimpleNamespace(async_snapshot=nvr),
            ),
        )
        self.assertEqual(await camera_image_handler()(camera), b"camera")
        preview.assert_awaited_once_with(4, 2)
        nvr.assert_not_awaited()
