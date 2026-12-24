"""Offline tests for opt-in camera alert delivery."""

from __future__ import annotations

import ast
import asyncio
import os
import tempfile
import types
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

from test_camera_detections import PACKAGE, isapi, load, module

core = module("homeassistant.core")
core.callback = lambda func: func
exceptions = module("homeassistant.exceptions")


class HomeAssistantError(Exception):
    pass


exceptions.HomeAssistantError = HomeAssistantError
dispatcher = module("homeassistant.helpers.dispatcher")
dispatcher.async_dispatcher_connect = lambda *args: lambda: None
mobile = module("homeassistant.components")
mobile_app = module("homeassistant.components.mobile_app")
mobile_action = module("homeassistant.components.mobile_app.device_action")
mobile_action.async_call_action_from_config = AsyncMock()
api = module(f"{PACKAGE}.api")
api._camera_entity_id = lambda hass, coordinator, channel: f"camera.channel_{channel}"
alerts = load("alerts")


def group(**overrides):
    return {
        "id": "group1", "name": "Home", "enabled": True,
        "channels": ["1", "2"], "events": ["vmd", "linedetection"],
        "phones": ["phone1", "phone2"], "snapshot": True, "cooldown": 300,
        "tap_action": "camera", "dashboard_url": "/lovelace/cameras",
        "dark_only": False, "speakers": [], "suppress_automations": [],
        "suppression_window": 120, **overrides,
    }


class States:
    def __init__(self):
        self.data = {}

    def get(self, entity_id):
        return self.data.get(entity_id)

    def is_state(self, entity_id, state):
        current = self.get(entity_id)
        return current is not None and current.state == state


class EventDispatchTests(unittest.TestCase):
    def test_alerts_receive_original_channel_while_sensors_keep_existing_mapping(self):
        source = Path(__file__).resolve().parents[1] / "custom_components" / "hikvision_plus"
        tree = ast.parse((source / "coordinator.py").read_text(encoding="utf-8"))
        cls = next(node for node in tree.body if isinstance(node, ast.ClassDef)
                   and node.name == "HikvisionCoordinator")
        method = next(node for node in cls.body if isinstance(node, ast.FunctionDef)
                      and node.name == "_handle_event")
        sent = []
        scope = {
            "callback": lambda fn: fn, "STORAGE_EVENTS": set(),
            "SIGNAL_ALERT_EVENT": "alerts", "SIGNAL_EVENT": "sensor",
            "async_dispatcher_send": lambda hass, signal, event: sent.append((signal, event)),
            "dt_util": types.SimpleNamespace(utcnow=lambda: datetime.now(UTC)),
            "replace": replace,
        }
        future = ast.parse("from __future__ import annotations").body[0]
        code = compile(ast.Module(body=[future, method], type_ignores=[]), str(source), "exec")
        exec(code, scope)
        coordinator = types.SimpleNamespace(
            recent_events=[], active_events={}, device_id="nvr", hass=object(),
            _channels_for=lambda event: [1, 2],
        )
        event = isapi.Event("VMD", "active", None, "", datetime.now(UTC))
        scope["_handle_event"](coordinator, event)
        self.assertEqual([(signal, item.channel) for signal, item in sent], [
            ("alerts_nvr", None), ("sensor_nvr", 1), ("sensor_nvr", 2),
        ])


class AlertTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.tasks = []
        self.states = States()
        self.hass = types.SimpleNamespace(
            states=self.states,
            config=types.SimpleNamespace(media_dirs={"local": self.temp.name}),
            async_add_executor_job=lambda func, *args: asyncio.to_thread(func, *args),
            services=types.SimpleNamespace(async_call=AsyncMock()),
        )

        def create_task(hass, coro, eager_start=False):
            task = asyncio.create_task(coro)
            self.tasks.append(task)
            return task

        self.entry = types.SimpleNamespace(
            options={"alert_groups": [group()]},
            async_create_task=create_task,
            async_on_unload=lambda callback: None,
        )
        self.channels = [
            types.SimpleNamespace(id=1, name="Front", streams=[1, 2]),
            types.SimpleNamespace(id=2, name="Rear", streams=[1]),
        ]
        self.api = types.SimpleNamespace(
            channels=self.channels, async_snapshot=AsyncMock(return_value=b"jpeg")
        )
        self.preview = AsyncMock(return_value=None)
        self.coordinator = types.SimpleNamespace(
            device_id="recorder", slug="recorder-slug", api=self.api,
            camera_detections=types.SimpleNamespace(
                async_preview=self.preview, direct_detections=False,
            ),
        )
        self.manager = alerts.AlertManager(self.hass, self.entry, self.coordinator)
        self.notify = AsyncMock()
        self.patch = patch.object(alerts, "async_call_action_from_config", self.notify)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    async def flush(self):
        tasks, self.tasks = self.tasks, []
        await asyncio.gather(*tasks)

    def event(self, channel=1, event_type="VMD", active=True, target=None):
        self.manager._event(types.SimpleNamespace(
            channel=channel, type=event_type, active=active, detection_target=target,
            timestamp_valid=True, timestamp=datetime.now(UTC),
        ))

    async def test_per_camera_cooldown_and_multiple_phones_with_unique_images(self):
        self.event()
        self.event()
        self.event(2)
        self.event(1, active=False)
        self.event(1, event_type="fielddetection")
        await self.flush()
        self.assertEqual(self.notify.await_count, 4)
        calls = [call.args[1] for call in self.notify.await_args_list]
        self.assertCountEqual(
            [(call["title"], call["device_id"]) for call in calls],
            [(f"{name} motion detected", phone)
             for name in ("Front", "Rear") for phone in ("phone1", "phone2")],
        )
        self.assertEqual(
            [(call["data"]["ttl"], call["data"]["priority"]) for call in calls],
            [(0, "high")] * 4,
        )
        images = {
            title: {call["data"]["image"] for call in calls if call["title"] == title}
            for title in ("Front motion detected", "Rear motion detected")
        }
        self.assertEqual([len(group_images) for group_images in images.values()], [1, 1])
        self.assertNotEqual(images["Front motion detected"], images["Rear motion detected"])
        for group_images in images.values():
            image = next(iter(group_images))
            self.assertTrue(
                (Path(self.temp.name) / image.removeprefix("/media/local/")).is_file()
            )
        self.api.async_snapshot.assert_any_await(1, 2)
        self.api.async_snapshot.assert_any_await(2, 1)

    async def test_failure_falls_back_to_text_and_phone_failure_does_not_stop_others(self):
        self.api.async_snapshot.side_effect = alerts.HikvisionError("failed")
        self.notify.side_effect = [HomeAssistantError("offline"), None]
        with self.assertLogs(alerts._LOGGER, level="ERROR"):
            self.event()
            await self.flush()
        self.assertEqual(self.notify.await_count, 2)
        data = self.notify.await_args.args[1]["data"]
        self.assertNotIn("image", data)
        self.assertEqual((data["ttl"], data["priority"]), (0, "high"))

    async def test_dark_suppression_and_independent_group_cooldowns(self):
        first = group(dark_only=True, snapshot=False, suppress_automations=["automation.other"])
        second = group(id="group2", snapshot=False, channels=["1"], phones=["phone3"])
        self.manager.groups = [first, second]
        self.states.data["sun.sun"] = types.SimpleNamespace(state="above_horizon")
        self.event()
        await self.flush()
        self.assertEqual(self.notify.await_count, 1)
        self.states.data["sun.sun"].state = "below_horizon"
        self.states.data["automation.other"] = types.SimpleNamespace(
            attributes={"last_triggered": datetime.now(UTC) - timedelta(seconds=20)}
        )
        self.event()
        await self.flush()
        self.assertEqual(self.notify.await_count, 1)
        self.states.data["automation.other"].attributes["last_triggered"] -= timedelta(minutes=5)
        self.event()
        await self.flush()
        self.assertEqual(self.notify.await_count, 3)

    async def test_camera_suppression_tracks_successful_alerts(self):
        first = group(channels=["1"], snapshot=False, phones=["phone1"])
        second = group(
            id="group2", channels=["2"], snapshot=False, phones=["phone2"],
            suppress_cameras=["1"], suppression_window=120,
        )
        self.manager.groups = [first, second]
        self.event(1)
        await self.flush()
        self.event(2)
        await self.flush()
        self.assertEqual(self.notify.await_count, 1)
        self.manager.last_camera_alert[1] -= 121
        self.event(2)
        await self.flush()
        self.assertEqual(self.notify.await_count, 2)

    async def test_failed_notification_does_not_suppress_other_camera(self):
        self.manager.groups = [
            group(channels=["1"], snapshot=False, phones=["phone1"]),
            group(id="group2", channels=["2"], snapshot=False, phones=["phone2"],
                  suppress_cameras=["1"]),
        ]
        self.notify.side_effect = [HomeAssistantError("offline"), None]
        with self.assertLogs(alerts._LOGGER, level="ERROR"):
            self.event(1)
            await self.flush()
        self.event(2)
        await self.flush()
        self.assertEqual(self.notify.await_count, 2)

    async def test_retention_only_removes_expired_owned_images(self):
        folder = Path(self.temp.name) / "hikvision_plus" / "alerts"
        folder.mkdir(parents=True)
        old = folder / ("a" * 32 + ".jpg")
        fresh = folder / ("b" * 32 + ".jpg")
        other = folder / "unrelated.jpg"
        for path in (old, fresh, other):
            path.write_bytes(b"image")
        past = (datetime.now(UTC) - timedelta(days=8)).timestamp()
        os.utime(old, (past, past))
        os.utime(other, (past, past))
        await self.manager._prune(None)
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())
        self.assertTrue(other.exists())

    async def test_dashboard_speakers_and_no_local_media(self):
        self.hass.config.media_dirs = {}
        self.manager.groups = [group(
            tap_action="dashboard", dashboard_url="/my/cameras", speakers=["media_player.kitchen"]
        )]
        with self.assertLogs(alerts._LOGGER, level="WARNING"):
            self.event()
            await self.flush()
        data = self.notify.await_args.args[1]["data"]
        self.assertEqual(data["url"], "/my/cameras")
        self.assertNotIn("image", data)
        self.hass.services.async_call.assert_awaited_once()

    async def test_speakers_do_not_wait_for_snapshot_and_classification_starts_in_parallel(self):
        snapshot_started = asyncio.Event()
        release_snapshot = asyncio.Event()
        classification_started = asyncio.Event()
        speakers_started = asyncio.Event()

        async def snapshot(_channel):
            snapshot_started.set()
            await release_snapshot.wait()
            return "/media/local/snapshot.jpg"

        async def subject(_event):
            classification_started.set()
            return "Person"

        async def announce(*args, **kwargs):
            speakers_started.set()

        self.manager._snapshot = snapshot
        self.manager._subject = subject
        self.hass.services.async_call.side_effect = announce
        self.manager.groups = [group(phones=["phone1"], speakers=["media_player.kitchen"])]
        try:
            self.event()
            await asyncio.wait_for(snapshot_started.wait(), 1)
            await asyncio.wait_for(classification_started.wait(), 1)
            await asyncio.wait_for(speakers_started.wait(), 1)
            self.notify.assert_not_awaited()
        finally:
            release_snapshot.set()
            await self.flush()
        self.assertEqual(self.notify.await_args.args[1]["data"]["image"],
                         "/media/local/snapshot.jpg")
        self.assertEqual(self.notify.await_args.args[1]["title"], "Front person detected")

    async def test_slow_phone_and_speaker_do_not_block_other_destinations(self):
        release = asyncio.Event()
        phones_started = set()
        speakers_started = set()
        other_destinations_started = asyncio.Event()

        async def notify(_hass, config, *_args):
            phones_started.add(config["device_id"])
            if config["device_id"] == "phone1":
                await release.wait()
            if config["device_id"] == "phone2":
                other_destinations_started.set()

        async def announce(_domain, _service, data, **_kwargs):
            speakers_started.add(data["entity_id"])
            if data["entity_id"] == "media_player.one":
                await release.wait()

        self.notify.side_effect = notify
        self.hass.services.async_call.side_effect = announce
        self.manager.groups = [group(
            snapshot=False, phones=["phone1", "phone2"],
            speakers=["media_player.one", "media_player.two", "media_player.three"],
        )]
        try:
            self.event(target="human")
            await asyncio.wait_for(other_destinations_started.wait(), 1)
            for _ in range(10):
                if len(speakers_started) == 3:
                    break
                await asyncio.sleep(0)
            self.assertEqual(phones_started, {"phone1", "phone2"})
            self.assertEqual(speakers_started, {
                "media_player.one", "media_player.two", "media_player.three",
            })
            self.assertIn(1, self.manager.last_camera_alert)
        finally:
            release.set()
            await self.flush()

    async def test_unexpected_recipient_failures_do_not_stop_other_destinations(self):
        async def notify(_hass, config, *_args):
            if config["device_id"] == "phone1":
                raise ValueError("phone failure")

        async def announce(_domain, _service, data, **_kwargs):
            if data["entity_id"] == "media_player.one":
                raise ValueError("speaker failure")

        self.notify.side_effect = notify
        self.hass.services.async_call.side_effect = announce
        self.manager.groups = [group(
            snapshot=False, phones=["phone1", "phone2"],
            speakers=["media_player.one", "media_player.two"],
        )]
        with self.assertLogs(alerts._LOGGER, level="ERROR") as logs:
            self.event(target="human")
            await self.flush()
        self.assertEqual(self.notify.await_count, 2)
        self.assertEqual(self.hass.services.async_call.await_count, 2)
        self.assertIn(1, self.manager.last_camera_alert)
        self.assertTrue(any("phone phone1 failed" in message for message in logs.output))
        self.assertTrue(any(
            "speaker media_player.one failed" in message for message in logs.output
        ))

    async def test_cancelling_alert_cancels_pending_snapshot(self):
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def snapshot(_channel):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        self.manager._snapshot = snapshot
        self.manager.groups = [group(phones=["phone1"], speakers=["media_player.one"])]
        self.event(target="human")
        await asyncio.wait_for(started.wait(), 1)
        self.tasks[0].cancel()
        with self.assertRaises(asyncio.CancelledError):
            await self.flush()
        self.assertTrue(cancelled.is_set())

    async def test_card_tap_link_preserves_dashboard_query_and_fragment(self):
        self.manager.groups = [group(
            snapshot=False, tap_action="card",
            dashboard_url="/my/cameras?theme=dark&hikvision_plus_channel=99#view",
        )]
        self.event(2)
        await self.flush()
        data = self.notify.await_args.args[1]["data"]
        url = urlsplit(data["url"])
        self.assertEqual(data["url"], data["clickAction"])
        self.assertEqual(url.path, "/my/cameras")
        self.assertEqual(url.fragment, "view")
        self.assertEqual(parse_qs(url.query), {
            "theme": ["dark"],
            "hikvision_plus_device": ["recorder-slug"],
            "hikvision_plus_channel": ["2"],
        })

    async def test_card_tap_uses_saved_card_dashboard(self):
        self.manager.groups = [group(
            snapshot=False, tap_action="card", dashboard_url="/other/dashboard",
            card_dashboard_url="/dashboard/security",
        )]
        self.event()
        await self.flush()
        data = self.notify.await_args.args[1]["data"]
        self.assertEqual(urlsplit(data["clickAction"]).path, "/dashboard/security")

    async def test_uses_direct_widescreen_preview_and_event_classification(self):
        self.preview.return_value = b"widescreen jpeg"
        self.event(target="human")
        await self.flush()
        self.api.async_snapshot.assert_not_awaited()
        self.assertEqual(self.notify.await_args.args[1]["title"], "Front person detected")

    async def test_substream_fallback_ignores_main_stream_snapshot_setting(self):
        self.entry.options["snapshot_stream"] = 1
        self.event(target="vehicle")
        await self.flush()
        self.api.async_snapshot.assert_awaited_once_with(1, 2)
        self.assertEqual(self.notify.await_args.args[1]["title"], "Front vehicle detected")

    async def test_unclassified_event_does_not_guess_a_subject(self):
        self.event(target="unknown")
        await self.flush()
        self.assertEqual(self.notify.await_args.args[1]["title"], "Front motion detected")

    async def test_speaker_announcements_use_the_same_classification_as_titles(self):
        self.manager.groups = [group(
            snapshot=False, phones=["phone1"],
            speakers=["media_player.kitchen", "media_player.hall"],
        )]
        for target, event_type, spoken in (
            ("Human", "VMD", "person"),
            ("vehicle", "VMD", "vehicle"),
            (None, "linedetection", "motion"),
        ):
            with self.subTest(target=target, event_type=event_type):
                self.manager.last_alert.clear()
                self.hass.services.async_call.reset_mock()
                self.event(event_type=event_type, target=target)
                await self.flush()
                calls = self.hass.services.async_call.await_args_list
                self.assertEqual(len(calls), 2)
                for call, speaker in zip(
                    calls, ["media_player.kitchen", "media_player.hall"], strict=True
                ):
                    self.assertEqual(call.args[:2], ("tts", "cloud_say"))
                    self.assertEqual(call.args[2], {
                        "entity_id": speaker,
                        "message": f"Front {spoken} detected",
                        "cache": True,
                    })
                if target:
                    self.assertEqual(self.notify.await_args.args[1]["title"],
                                     f"Front {spoken} detected")

    async def test_selected_tts_engine_is_used_for_all_cameras_and_speakers(self):
        self.entry.options["tts_entity"] = "tts.piper"
        self.states.data["tts.piper"] = types.SimpleNamespace(state="unknown")
        self.manager.groups = [group(
            snapshot=False, speakers=["media_player.kitchen", "media_player.hall"],
        )]
        self.event(channel=1, target="human")
        self.event(channel=2, target="vehicle")
        await self.flush()
        calls = self.hass.services.async_call.await_args_list
        self.assertEqual(len(calls), 4)
        self.assertCountEqual(
            [(call.args[0], call.args[1], call.args[2]["entity_id"],
              call.args[2]["media_player_entity_id"], call.args[2]["message"],
              call.args[2]["cache"]) for call in calls],
            [("tts", "speak", "tts.piper", speaker, f"{name} {subject} detected", True)
             for name, subject in (("Front", "person"), ("Rear", "vehicle"))
             for speaker in ("media_player.kitchen", "media_player.hall")],
        )
        self.assertTrue(all("options" not in call.args[2] for call in calls))

    async def test_opt_in_sample_rate_is_sent_to_selected_tts_for_each_speaker(self):
        self.entry.options.update({"tts_entity": "tts.piper", "tts_44100": True})
        self.states.data["tts.piper"] = types.SimpleNamespace(state="unknown")
        self.manager.groups = [group(
            snapshot=False, speakers=["media_player.kitchen", "media_player.hall"],
        )]
        self.event(target="human")
        await self.flush()
        calls = self.hass.services.async_call.await_args_list
        self.assertEqual(len(calls), 2)
        for call in calls:
            self.assertEqual(call.args[:2], ("tts", "speak"))
            self.assertEqual(call.args[2]["options"], {"preferred_sample_rate": 44100})
            self.assertTrue(call.args[2]["cache"])

    async def test_opt_in_sample_rate_does_not_change_legacy_cloud_calls(self):
        self.entry.options["tts_44100"] = True
        self.manager.groups = [group(snapshot=False, speakers=["media_player.kitchen"])]
        self.event(target="human")
        await self.flush()
        self.hass.services.async_call.assert_awaited_once_with(
            "tts", "cloud_say",
            {"entity_id": "media_player.kitchen", "message": "Front person detected",
             "cache": True},
            blocking=True,
        )

    async def test_unavailable_selected_tts_does_not_fall_back_or_block_phone(self):
        self.entry.options["tts_entity"] = "tts.piper"
        self.manager.groups = [group(
            snapshot=False, phones=["phone1"], speakers=["media_player.kitchen"],
        )]
        for state in (None, "unavailable"):
            with self.subTest(state=state):
                self.manager.last_alert.clear()
                if state:
                    self.states.data["tts.piper"] = types.SimpleNamespace(state=state)
                with self.assertLogs(alerts._LOGGER, level="ERROR") as logs:
                    self.event(target="human")
                    await self.flush()
                self.assertTrue(any("tts.piper is unavailable" in line for line in logs.output))
        self.hass.services.async_call.assert_not_awaited()
        self.assertEqual(self.notify.await_count, 2)

    async def test_speaker_uses_matching_direct_camera_classification(self):
        self.coordinator.camera_detections.direct_detections = True
        self.manager.groups = []
        direct = types.SimpleNamespace(
            type="linedetection", active=True, detection_target="human",
            timestamp_valid=True, timestamp=datetime.now(UTC),
        )
        self.manager._direct_event(1, direct)
        self.manager.groups = [group(
            snapshot=False, phones=["phone1"], speakers=["media_player.kitchen"],
        )]
        with patch.object(alerts.asyncio, "sleep", new=AsyncMock()):
            self.event(event_type="linedetection")
            await self.flush()
        self.assertEqual(
            self.hass.services.async_call.await_args.args[2]["message"],
            "Front person detected",
        )

    async def test_custom_notification_channel_and_legacy_default(self):
        self.manager.groups = [group(snapshot=False, notification_channel="Security cameras")]
        self.event()
        await self.flush()
        self.assertEqual(self.notify.await_args.args[1]["data"]["channel"], "Security cameras")
        self.manager.groups = [group(snapshot=False, notification_channel="")]
        self.event(2)
        await self.flush()
        self.assertEqual(self.notify.await_args.args[1]["data"]["channel"], "CCTV Rear")

    async def test_direct_classification_requires_matching_camera_event_and_time(self):
        self.coordinator.camera_detections.direct_detections = True
        self.manager.groups = []
        now = datetime.now(UTC)
        event = types.SimpleNamespace(
            channel=1, type="linedetection", active=True, detection_target=None,
            timestamp_valid=True, timestamp=now,
        )
        direct = types.SimpleNamespace(
            type="linedetection", active=True, detection_target="human",
            timestamp_valid=True, timestamp=now,
        )
        self.manager._direct_event(2, direct)
        with patch.object(alerts.asyncio, "sleep", new=AsyncMock()):
            self.assertIsNone(await self.manager._subject(event))
            self.manager._direct_event(1, direct)
            self.assertEqual(await self.manager._subject(event), "Person")
            direct_vehicle = types.SimpleNamespace(**vars(direct))
            direct_vehicle.detection_target = "vehicle"
            self.manager._direct_event(1, direct_vehicle)
            self.assertIsNone(await self.manager._subject(event))

    async def test_direct_event_alerts_and_recorder_copy_does_not_duplicate(self):
        self.manager.groups = [group(snapshot=False, phones=["phone1"])]
        event = isapi.Event(
            "linedetection", "active", None, "", datetime.now(UTC), detection_target="human"
        )
        with patch.object(alerts.asyncio, "sleep", new=AsyncMock()):
            self.manager._direct_event(1, event)
            self.event(1, "linedetection")
            await self.flush()
        self.assertEqual(self.notify.await_count, 1)

    async def test_hidden_camera_does_not_send_an_alert(self):
        self.entry.options["channels"] = ["2"]
        self.event(1)
        self.event(2)
        await self.flush()
        self.assertEqual(self.notify.await_count, 2)
        self.assertIn("Rear", self.notify.await_args.args[1]["title"])

    async def test_unattributed_events_are_not_sent_as_camera_alerts(self):
        with self.assertLogs(alerts._LOGGER, level="WARNING") as logs:
            self.event(None)
            self.event(None)
        self.assertEqual(len(logs.output), 1)
        await self.flush()
        self.notify.assert_not_awaited()

    async def test_missing_sun_reports_why_dark_only_alerts_are_suppressed(self):
        self.manager.groups = [group(dark_only=True)]
        with self.assertLogs(alerts._LOGGER, level="WARNING") as logs:
            self.event()
            self.event()
        self.assertEqual(len(logs.output), 1)
        await self.flush()
        self.notify.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
