"""Exercise snapshot routing without a Home Assistant installation."""

import ast
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp import web

SOURCE = Path(__file__).resolve().parents[1] / "custom_components" / "hikvision_plus" / "api.py"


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
        nvr.assert_not_awaited()
        self.assertEqual((await get(None, request, "nvr", "4")).body, b"nvr")
        nvr.assert_awaited_once_with(4, 2)

    async def test_explicit_stream_uses_nvr_without_requesting_camera(self):
        preview = AsyncMock()
        nvr = AsyncMock(return_value=b"nvr")
        coordinator = SimpleNamespace(
            camera_detections=SimpleNamespace(async_preview=preview),
            api=SimpleNamespace(async_snapshot=nvr),
        )
        request = SimpleNamespace(app={"hass": object()}, query={"stream": "1"})
        response = await snapshot_handler(coordinator)(None, request, "nvr", "4")
        self.assertEqual(response.body, b"nvr")
        preview.assert_not_awaited()
        nvr.assert_awaited_once_with(4, 1)
