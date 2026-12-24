"""Offline tests for classified camera alerts and their persistent index."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import tempfile
import types
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

COMPONENT = Path(__file__).resolve().parents[1] / "custom_components" / "hikvision_plus"
PACKAGE = "camera_test_component"


def module(name: str) -> types.ModuleType:
    result = types.ModuleType(name)
    sys.modules[name] = result
    return result


package = module(PACKAGE)
package.__path__ = [str(COMPONENT)]
homeassistant = module("homeassistant")
helpers = module("homeassistant.helpers")
client = module("homeassistant.helpers.aiohttp_client")
storage = module("homeassistant.helpers.storage")
ha_event = module("homeassistant.helpers.event")
dispatcher = module("homeassistant.helpers.dispatcher")
dispatcher.async_dispatcher_send = lambda *args: None
util = module("homeassistant.util")
dt_util = module("homeassistant.util.dt")
homeassistant.helpers = helpers
homeassistant.util = util
util.dt = dt_util
dt_util.as_utc = lambda value: value.astimezone(UTC)
dt_util.utcnow = lambda: datetime.now(UTC)
dt_util.parse_datetime = datetime.fromisoformat
client.async_get_clientsession = lambda hass: None
ha_event.async_track_time_interval = lambda *args: lambda: None


class Store:
    data: dict[str, dict] = {}

    def __init__(self, hass, version, key):
        self.key = key

    async def async_load(self):
        return self.data.get(self.key)

    async def async_save(self, value):
        self.data[self.key] = value


storage.Store = Store


def load(name: str):
    fullname = f"{PACKAGE}.{name}"
    spec = importlib.util.spec_from_file_location(fullname, COMPONENT / f"{name}.py")
    result = importlib.util.module_from_spec(spec)
    sys.modules[fullname] = result
    spec.loader.exec_module(result)
    return result


load("const")
isapi = load("isapi")
camera_detections = load("camera_detections")


class CameraDetectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        Store.data.clear()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.hass = types.SimpleNamespace(
            config=types.SimpleNamespace(
                path=lambda *parts: str(Path(self.temp.name).joinpath(*parts))
            ),
            async_add_executor_job=lambda func, *args: asyncio.to_thread(func, *args),
        )
        self.entry = types.SimpleNamespace(
            entry_id="test",
            options={},
            async_on_unload=lambda callback: None,
        )
        self.api = types.SimpleNamespace(channels=[], local_tz=UTC)
        self.index = camera_detections.CameraDetections(self.hass, self.entry, self.api)
        self.now = datetime.now(UTC).replace(microsecond=0)

    async def test_preview_uses_configured_camera_and_requests_small_widescreen_jpeg(self):
        image = b"\xff\xd8\xfftest"
        camera = types.SimpleNamespace(get_bytes=AsyncMock(return_value=image))
        self.index._cameras[4] = camera
        self.assertEqual(await self.index.async_preview(4), image)
        camera.get_bytes.assert_awaited_once_with(
            "/ISAPI/Streaming/channels/102/picture"
            "?snapShotImageType=JPEG&videoResolutionWidth=640&videoResolutionHeight=360"
        )
        self.assertIsNone(await self.index.async_preview(1))

    async def test_main_stream_preview_requests_native_camera_snapshot(self):
        image = b"\xff\xd8\xfftest"
        camera = types.SimpleNamespace(get_bytes=AsyncMock(return_value=image))
        self.index._cameras[4] = camera
        self.assertEqual(await self.index.async_preview(4, 1), image)
        camera.get_bytes.assert_awaited_once_with(
            "/ISAPI/Streaming/channels/101/picture?snapShotImageType=JPEG"
        )

    async def test_preview_failure_falls_back_and_reports_recovery(self):
        camera = types.SimpleNamespace(
            get_bytes=AsyncMock(
                side_effect=[isapi.HikvisionError("failed"), b"not a jpeg", b"\xff\xd8\xffok"]
            )
        )
        self.index._cameras[4] = camera
        with self.assertLogs(camera_detections._LOGGER, level="INFO") as logs:
            self.assertIsNone(await self.index.async_preview(4))
            self.assertIsNone(await self.index.async_preview(4))
            self.assertEqual(await self.index.async_preview(4), b"\xff\xd8\xffok")
        self.assertEqual(len(logs.output), 2)
        self.assertIn("using the NVR snapshot", logs.output[0])
        self.assertIn("recovered", logs.output[1])

    async def test_preview_recovery_is_tracked_separately_for_each_stream(self):
        image = b"\xff\xd8\xffok"
        camera = types.SimpleNamespace(get_bytes=AsyncMock(side_effect=[
            isapi.HikvisionError("failed"), image, isapi.HikvisionError("failed"), image,
        ]))
        self.index._cameras[4] = camera
        with self.assertLogs(camera_detections._LOGGER, level="INFO") as logs:
            self.assertIsNone(await self.index.async_preview(4, 1))
            self.assertEqual(await self.index.async_preview(4, 2), image)
            self.assertIsNone(await self.index.async_preview(4, 1))
            self.assertEqual(await self.index.async_preview(4, 1), image)
        self.assertEqual(len(logs.output), 2)
        self.assertIn("stream 1 preview failed", logs.output[0])
        self.assertIn("stream 1 preview recovered", logs.output[1])

    def event(self, target: str, *, state: str = "active", timestamp: str | None = None):
        stamp = timestamp if timestamp is not None else self.now.isoformat()
        xml = (
            '<EventNotificationAlert xmlns="http://www.hikvision.com/ver20/XMLSchema">'
            f"<dateTime>{stamp}</dateTime><eventType>linedetection</eventType>"
            f"<eventState>{state}</eventState><DetectionRegion><detectionTarget>{target}"
            "</detectionTarget></DetectionRegion></EventNotificationAlert>"
        )
        api = isapi.HikvisionISAPI(None, "test", "user", "password")
        return api._parse_event(xml.encode())

    async def test_classified_events_survive_reload_and_map_to_nvr_channel(self):
        await self.index._record(4, self.event("human"))
        await self.index._record(4, self.event("human"))
        await self.index._record(4, self.event("vehicle"))
        await self.index._record(4, self.event("human", state="inactive"))
        await self.index._record(4, self.event("human,vehicle"))
        await self.index._record(4, self.event("human", timestamp="not-a-time"))

        restored = camera_detections.CameraDetections(
            self.hass,
            types.SimpleNamespace(entry_id="test", options={}, async_on_unload=lambda cb: None),
            self.api,
        )
        await restored.async_start()
        found = restored.between(
            4, self.now - timedelta(seconds=1), self.now + timedelta(seconds=1)
        )
        self.assertEqual(
            found,
            [
                {"time": self.now.isoformat(), "kind": "person", "picture": None},
                {"time": self.now.isoformat(), "kind": "vehicle", "picture": None},
            ],
        )
        self.assertTrue(restored.supports(4))
        self.assertEqual(restored.between(1, self.now - timedelta(days=1), self.now), [])
        self.assertEqual(
            restored.between(4, self.now + timedelta(seconds=1), self.now + timedelta(days=1)),
            [],
        )

    async def test_concurrent_events_are_saved_without_losing_either(self):
        await asyncio.gather(
            self.index._record(4, self.event("human")),
            self.index._record(1, self.event("vehicle")),
        )
        self.assertEqual(len(Store.data[next(iter(Store.data))]["items"]), 2)

    async def test_expired_events_are_not_returned_and_are_pruned_on_reload(self):
        Store.data[f"{camera_detections.DOMAIN}.camera_detections.test"] = {
            "items": [
                {
                    "channel": 4,
                    "time": (self.now - timedelta(days=31)).isoformat(),
                    "kind": "person",
                }
            ]
        }
        restored = camera_detections.CameraDetections(
            self.hass,
            types.SimpleNamespace(entry_id="test", options={}, async_on_unload=lambda cb: None),
            self.api,
        )
        await restored.async_start()
        self.assertEqual(restored.between(4, self.now - timedelta(days=40), self.now), [])
        self.assertEqual(Store.data[next(iter(Store.data))]["items"], [])

    async def test_global_sources_use_all_cameras_and_can_disable_listeners(self):
        tasks = []

        def create_task(hass, coroutine, name):
            tasks.append(name)
            coroutine.close()

        entry = types.SimpleNamespace(
            entry_id="test",
            options={
                "camera_username": "user",
                "camera_password": "password",
            },
            async_create_background_task=create_task,
            async_on_unload=lambda cb: None,
        )
        api = types.SimpleNamespace(
            local_tz=UTC,
            channels=[
                types.SimpleNamespace(id=1, ip_address="192.0.2.1"),
                types.SimpleNamespace(id=4, ip_address="192.0.2.4"),
            ],
        )
        with patch.object(camera_detections, "HikvisionISAPI") as camera:
            index = camera_detections.CameraDetections(self.hass, entry, api)
            await index.async_start()
        self.assertEqual(
            tasks, ["hikvision_plus-camera-detections-1", "hikvision_plus-camera-detections-4"]
        )
        self.assertEqual([call.kwargs["host"] for call in camera.call_args_list], [
            "192.0.2.1", "192.0.2.4"
        ])
        self.assertEqual(set(index._cameras), {1, 4})

        tasks.clear()
        entry.options["direct_camera_detections"] = False
        with patch.object(camera_detections, "HikvisionISAPI"):
            index = camera_detections.CameraDetections(self.hass, entry, api)
            await index.async_start()
        self.assertEqual(tasks, [])
        self.assertEqual(set(index._cameras), {1, 4})

        entry.options["direct_camera_previews"] = False
        with patch.object(camera_detections, "HikvisionISAPI") as camera:
            await camera_detections.CameraDetections(self.hass, entry, api).async_start()
        camera.assert_not_called()

        entry.options["direct_camera_detections"] = True
        with patch.object(camera_detections, "HikvisionISAPI"):
            index = camera_detections.CameraDetections(self.hass, entry, api)
            await index.async_start()
        self.assertEqual(
            tasks, ["hikvision_plus-camera-detections-1", "hikvision_plus-camera-detections-4"]
        )
        self.assertIsNone(await index.async_preview(1))

    async def test_nvr_previews_do_not_call_camera(self):
        self.index.direct_previews = False
        camera = types.SimpleNamespace(get_bytes=AsyncMock())
        self.index._cameras[4] = camera
        self.assertIsNone(await self.index.async_preview(4))
        camera.get_bytes.assert_not_awaited()

    async def test_missing_camera_credentials_is_reported_without_stopping_setup(self):
        with self.assertLogs(camera_detections._LOGGER, level="ERROR") as logs:
            await self.index.async_start()
        self.assertIn("requires camera credentials", logs.output[0])
        self.assertFalse(self.index.supports(4))

    async def test_save_failure_is_logged_and_does_not_claim_persistence(self):
        with (
            patch.object(self.index._store, "async_save", side_effect=OSError("disk full")),
            self.assertLogs(camera_detections.__name__, level="ERROR"),
        ):
            await self.index._record(4, self.event("human"))
        self.assertEqual(self.index.between(4, self.now - timedelta(days=1), self.now), [])

    async def test_stream_keeps_alert_after_large_binary_and_split_opening_tag(self):
        xml = (
            b"<EventNotificationAlert><dateTime>2026-12-01T20:28:47+00:00</dateTime>"
            b"<eventType>linedetection</eventType><eventState>active</eventState>"
            b"<detectionTarget>human</detectionTarget></EventNotificationAlert>"
        )

        class Content:
            async def iter_chunked(self, size):
                yield b"x" * 65525 + xml[:12]
                yield xml[12:]

        response = types.SimpleNamespace(content=Content(), release=lambda: None)
        api = isapi.HikvisionISAPI(None, "test", "user", "password")
        api.request = AsyncMock(return_value=response)
        events = [event async for event in api.async_listen_events()]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].detection_target, "human")

    async def test_event_picture_is_saved_reloaded_and_pruned_with_its_event(self):
        image = b"\xff\xd8\xfftest\xff\xd9"
        event = self.event("human")
        event.picture = image
        await self.index._record(4, event)
        item = self.index.between(4, self.now - timedelta(seconds=1), self.now)[0]
        self.assertRegex(item["picture"], r"^0/[0-9a-f]{32}/0$")
        name = item["picture"].split("/")[1]
        self.assertEqual(await self.index.async_picture(4, name), image)
        self.assertIsNone(await self.index.async_picture(1, name))
        entry = types.SimpleNamespace(entry_id="test", options={}, async_on_unload=lambda cb: None)
        restored = camera_detections.CameraDetections(self.hass, entry, self.api)
        await restored.async_start()
        self.assertEqual(await restored.async_picture(4, name), image)
        restored._items[0]["time"] = (self.now - timedelta(days=31)).isoformat()
        await restored._expire(None)
        self.assertFalse((restored._picture_dir / f"{name}.jpg").exists())
        self.assertIsNone(await restored.async_picture(4, name))

    async def test_camera_stream_associates_only_the_immediately_following_image(self):
        stamp = self.now.isoformat()
        xml = (
            f"<EventNotificationAlert><dateTime>{stamp}</dateTime>"
            "<eventType>linedetection</eventType><eventState>active</eventState>"
            "<detectionTarget>human</detectionTarget><detectionPicturesNumber>1"
            "</detectionPicturesNumber></EventNotificationAlert>\r\n"
        ).encode()
        image = b"\xff\xd8\xff" + b"x" * 10000 + b"\xff\xd9" + b"camera trailer"

        def part(kind, data, separator=b""):
            return (f"--boundary\r\nContent-Type: {kind}\r\nContent-Length: {len(data)}\r\n\r\n"
                    .encode() + data + separator)

        payload = (
            part("application/xml", xml, b"\r\n\r\n")
            + part("image/jpeg", image, b"\r\n")
            + part("application/xml", xml)
            + part("application/xml", xml.replace(b"human", b"vehicle"))
            + part("image/jpeg", image)
            + part("application/xml", xml)
            + part("image/jpeg", b"not a JPEG")
            + b"--boundary--\r\n"
        )

        async def handler(request):
            response = web.StreamResponse(
                headers={"Content-Type": "multipart/mixed; boundary=boundary"}
            )
            await response.prepare(request)
            for offset in range(0, len(payload), 137):
                await response.write(payload[offset:offset + 137])
            await response.write_eof()
            return response

        app = web.Application()
        app.router.add_get("/events", handler)
        async with TestServer(app) as server, ClientSession() as session:
            response = await session.get(server.make_url("/events"))
            camera = isapi.HikvisionISAPI(None, "test", "user", "password")
            camera.request = AsyncMock(return_value=response)
            with self.assertLogs(isapi.__name__, level="WARNING"):
                events = [event async for event in camera.async_listen_camera_events()]
        self.assertEqual(
            [e.detection_target for e in events], ["human", "human", "vehicle", "human"]
        )
        self.assertEqual([e.picture for e in events], [image, None, image, None])

    async def test_camera_parts_support_arbitrary_network_chunk_boundaries(self):
        xml = b"<EventNotificationAlert></EventNotificationAlert>\r\n"
        image = b"\xff\xd8\xff" + b"x" * 1000 + b"\xff\xd9"
        payload = (
            b'--boundary\r\nContent-Type: application/xml; charset="UTF-8"\r\n'
            + f"Content-Length: {len(xml)}\r\n\r\n".encode()
            + xml
            + b'--boundary\r\nContent-Disposition: form-data; name="linedetection"; '
            + b'filename="linedetection"\r\nContent-Type: image/jpeg\r\n'
            + f"Content-Length: {len(image)}\r\n\r\n".encode()
            + image
            + b"\r\n--boundary--\r\n"
        )

        class Content:
            def __init__(self, size):
                self.size = size

            async def iter_chunked(self, _size):
                for offset in range(0, len(payload), self.size):
                    yield payload[offset:offset + self.size]

        for size in (1, 2, 3, 10, 11, 12, 13, 63, 137, 4096):
            response = types.SimpleNamespace(
                headers={"Content-Type": "multipart/mixed; boundary=boundary"},
                content=Content(size),
            )
            parts = [part async for part in isapi._camera_alert_parts(response)]
            self.assertEqual(parts, [("application/xml", xml), ("image/jpeg", image)])


if __name__ == "__main__":
    unittest.main()
