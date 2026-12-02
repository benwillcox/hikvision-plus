"""Offline tests for merging camera detections into the existing API."""

from __future__ import annotations

import asyncio
import json
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp import web
from test_camera_detections import PACKAGE, dt_util, load, module

core = module("homeassistant.core")
core.callback = lambda func: func
core.HomeAssistant = object
ha_const = module("homeassistant.const")
ha_const.CONF_HOST = "host"
ha_const.CONF_PASSWORD = "password"
ha_const.CONF_USERNAME = "username"
module("homeassistant.components")
ha_diagnostics = module("homeassistant.components.diagnostics")


def redact(data, keys):
    if isinstance(data, dict):
        return {
            key: "**REDACTED**" if key in keys else redact(value, keys)
            for key, value in data.items()
        }
    if isinstance(data, list):
        return [redact(value, keys) for value in data]
    return data


ha_diagnostics.async_redact_data = redact
event = module("homeassistant.helpers.event")
event.async_call_later = lambda *args: None
event.async_track_time_interval = lambda *args: None
dt_util.as_local = lambda value: value
dt_util.start_of_local_day = lambda day: datetime.combine(day, datetime.min.time(), tzinfo=UTC)

api = module(f"{PACKAGE}.api")


class BaseView:
    def json(self, data):
        return data


api._BaseView = BaseView
api._handle_errors = lambda func: func
api._get_channel = lambda coordinator, channel: SimpleNamespace(id=int(channel))
api._get_coordinator = lambda hass, device_id: hass.coordinator
api._time_range = lambda request: (request.start, request.end)
coordinator_module = module(f"{PACKAGE}.coordinator")
coordinator_module.async_coordinators = lambda hass: {}
coordinator_module.HikvisionConfigEntry = object
detections = load("detections")
diagnostics = load("diagnostics")


class RenamedIntegrationTests(unittest.TestCase):
    def test_domain_and_detection_routes_match(self):
        component = Path(__file__).resolve().parents[1] / "custom_components" / "hikvision_plus"
        manifest = json.loads((component / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["domain"], "hikvision_plus")
        for view in (
            detections.DetectionsView,
            detections.DetectionPictureView,
            detections.DetectionThumbView,
        ):
            self.assertTrue(view.url.startswith("/api/hikvision_plus/"), view.url)

    def test_basic_card_has_a_distinct_element_and_no_legacy_alias(self):
        component = Path(__file__).resolve().parents[1] / "custom_components" / "hikvision_plus"
        card = (component / "frontend" / "hikvision-plus-basic-card.js").read_text(
            encoding="utf-8"
        )
        self.assertIn('customElements.define("hikvision-plus-basic-card",', card)
        self.assertNotIn('customElements.define("hikvision-card",', card)
        self.assertIn('const API = "hikvision_plus"', card)


class DetectionViewTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.start = datetime(2026, 12, 1, 23, 0, tzinfo=UTC)
        self.end = self.start + timedelta(hours=2)
        self.camera_item = {"time": self.start.isoformat(), "kind": "person", "picture": None}
        camera = SimpleNamespace(
            direct_detections=True,
            supports=lambda channel: channel == 4,
            between=lambda channel, start, end: [self.camera_item] if channel == 4 else [],
        )
        self.hass = SimpleNamespace(
            coordinator=SimpleNamespace(camera_detections=camera),
        )
        self.request = SimpleNamespace(app={"hass": self.hass}, start=self.start, end=self.end)

    async def test_camera_mode_does_not_search_nvr(self):
        with (
            patch.object(detections, "async_start_prefetch") as prefetch,
            patch.object(detections, "_search", new=AsyncMock()) as search,
        ):
            result = await detections.DetectionsView().get(self.request, "nvr", "4")
        self.assertTrue(result["supported"])
        self.assertEqual(result["detections"], [self.camera_item])
        prefetch.assert_not_called()
        search.assert_not_awaited()

    async def test_nvr_mode_does_not_include_camera_events(self):
        self.hass.coordinator.camera_detections.direct_detections = False
        nvr_item = {
            "time": (self.start + timedelta(minutes=1)).isoformat(),
            "kind": "vehicle",
            "picture": "401/example/100",
        }
        with (
            patch.object(detections, "async_start_prefetch"),
            patch.object(detections, "_unsupported", return_value=False),
            patch.object(detections, "_mark"),
            patch.object(detections, "_search", new=AsyncMock(return_value=([nvr_item], False))),
        ):
            result = await detections.DetectionsView().get(self.request, "nvr", "4")
        self.assertEqual(result["detections"], [nvr_item])

    async def test_existing_unsupported_behavior_for_other_channels(self):
        self.hass.coordinator.camera_detections.direct_detections = False
        with (
            patch.object(detections, "async_start_prefetch"),
            patch.object(detections, "_unsupported", return_value=True),
        ):
            result = await detections.DetectionsView().get(self.request, "nvr", "1")
        self.assertFalse(result["supported"])
        self.assertEqual(result["detections"], [])

    async def test_camera_credentials_are_redacted_from_diagnostics(self):
        entry = SimpleNamespace(
            data={},
            options={"camera_username": "private-user", "camera_password": "private-password"},
            runtime_data=SimpleNamespace(
                api=SimpleNamespace(device_info={}, channels=[]),
                data={},
                active_events={},
                recent_events=[],
            ),
        )
        report = await diagnostics.async_get_config_entry_diagnostics(None, entry)
        self.assertEqual(report["entry"]["options"]["camera_username"], "**REDACTED**")
        self.assertEqual(report["entry"]["options"]["camera_password"], "**REDACTED**")

    async def test_camera_pictures_use_existing_endpoints_and_are_channel_scoped(self):
        image = b"camera image"
        name = "a" * 32
        self.hass.config = SimpleNamespace(
            media_dirs={}, path=lambda *args: "."
        )
        self.hass.async_add_executor_job = lambda func, *args: asyncio.to_thread(func, *args)
        camera = self.hass.coordinator.camera_detections
        camera.async_picture = AsyncMock(
            side_effect=lambda channel, name: image if channel == 4 else None
        )
        self.hass.coordinator.slug = "nvr"
        full = await detections.DetectionPictureView().get(self.request, "nvr", "4", "0", name, "0")
        self.assertEqual(full.body, image)
        with (
            patch.object(detections, "_read_if_present", return_value=None),
            patch.object(detections, "_make_thumb", return_value=b"thumbnail"),
        ):
            thumb = await detections.DetectionThumbView().get(
                self.request, "nvr", "4", "0", name, "0"
            )
        self.assertEqual(thumb.body, b"thumbnail")
        with self.assertRaises(web.HTTPNotFound):
            await detections.DetectionPictureView().get(self.request, "nvr", "1", "0", name, "0")

    async def test_nvr_pictures_still_fetch_from_recorder(self):
        self.hass.coordinator.api = SimpleNamespace(get_bytes=AsyncMock(return_value=b"nvr image"))
        result = await detections.DetectionPictureView().get(
            self.request, "nvr", "4", "401", "nvr_image_123", "100"
        )
        self.assertEqual(result.body, b"nvr image")
        self.hass.coordinator.api.get_bytes.assert_awaited_once_with(
            "/picture/Streaming/tracks/401/?name=nvr_image_123&size=100"
        )


if __name__ == "__main__":
    unittest.main()
