"""Tests for alert settings authorization, validation and legacy reset."""

import types
import unittest
from unittest.mock import AsyncMock

from aiohttp import web
from test_camera_detections import PACKAGE, load, module

http = module("homeassistant.components.http")


class View:
    def json(self, data):
        return data


http.HomeAssistantView = View
const = module("homeassistant.components.http.const")
const.KEY_HASS_USER = "user"
mobile = module("homeassistant.components.mobile_app.device_action")
mobile.async_get_actions = AsyncMock(return_value=[{"type": "notify"}])
registry = module("homeassistant.helpers.device_registry")
registry.async_get = lambda hass: hass.registry
api = module(f"{PACKAGE}.api")
api._get_coordinator = lambda hass, device_id: hass.coordinator
config = load("alert_config")


class Request(dict):
    def __init__(self, hass, admin=True, body=None):
        super().__init__(user=types.SimpleNamespace(is_admin=admin))
        self.app = {"hass": hass}
        self.body = body

    async def json(self):
        return self.body


def camera(**kwargs):
    return {
        "channel": "1", "enabled": True, "phones": ["phone"], "events": ["vmd"],
        "snapshot": True, "cooldown": 300, "tap_action": "camera",
        "dashboard_url": "/lovelace/cameras", "dark_only": False, "speakers": [],
        "suppress_cameras": ["2"], "suppression_window": 120, **kwargs,
    }


class ConfigApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.entry = types.SimpleNamespace(options={
            "alert_groups": [{"id": "legacy", "channels": ["1"], "enabled": True}],
            "camera_password": "secret",
        })
        devices = {"phone": types.SimpleNamespace(
            id="phone", config_entries={"mobile"}, name="Phone", name_by_user=None,
        )}
        self.hass = types.SimpleNamespace(
            data={"mobile_app": {}}, registry=types.SimpleNamespace(devices=devices),
            states=types.SimpleNamespace(async_all=lambda domain: []),
            config_entries=types.SimpleNamespace(
                async_entries=lambda domain: [types.SimpleNamespace(entry_id="mobile")],
                async_update_entry=self.update,
            ),
        )
        self.hass.coordinator = types.SimpleNamespace(
            config_entry=self.entry, api=types.SimpleNamespace(channels=[
                types.SimpleNamespace(id=1, name="Front"),
                types.SimpleNamespace(id=2, name="Back"),
            ]),
        )
        self.view = config.AlertConfigView()

    def update(self, entry, *, options):
        entry.options = options

    async def test_admin_only_and_safe_payload(self):
        with self.assertRaises(web.HTTPForbidden):
            await self.view.get(Request(self.hass, admin=False), "nvr")
        with self.assertRaises(web.HTTPForbidden):
            await self.view.post(Request(self.hass, admin=False), "nvr")
        data = await self.view.get(Request(self.hass), "nvr")
        self.assertTrue(data["legacy"])
        self.assertNotIn("secret", str(data))
        self.assertEqual(data["phones"][0]["id"], "phone")

    async def test_reset_requires_confirmation_and_preserves_other_options(self):
        revision = config._revision(self.entry.options["alert_groups"])
        body = {"revision": revision, "reset_legacy": False, "cameras": [camera()]}
        with self.assertRaises(web.HTTPConflict):
            await self.view.post(Request(self.hass, body=body), "nvr")
        body["reset_legacy"] = True
        await self.view.post(Request(self.hass, body=body), "nvr")
        self.assertEqual(self.entry.options["camera_password"], "secret")
        self.assertEqual(self.entry.options["alert_groups"][0]["channels"], ["1"])
        with self.assertRaises(web.HTTPConflict):
            await self.view.post(Request(self.hass, body=body), "nvr")

    async def test_rejects_bad_destinations_and_duplicate_cameras(self):
        revision = config._revision(self.entry.options["alert_groups"])
        for cameras in (
            [camera(phones=["unknown"])],
            [camera(suppress_cameras=["1"])],
            [camera(dashboard_url="//external")],
            [camera(tap_action="card", dashboard_url="/\\external")],
            [camera(card_dashboard_url="//external")],
            [camera(notification_channel=123)],
            [camera(), camera()],
        ):
            body = {"revision": revision, "reset_legacy": True, "cameras": cameras}
            with self.assertRaises(web.HTTPBadRequest):
                await self.view.post(Request(self.hass, body=body), "nvr")
        self.assertEqual(self.entry.options["alert_groups"][0]["id"], "legacy")

    async def test_notification_channel_is_persisted_and_returned(self):
        revision = config._revision(self.entry.options["alert_groups"])
        body = {
            "revision": revision, "reset_legacy": True,
            "cameras": [camera(notification_channel="Security cameras")],
        }
        await self.view.post(Request(self.hass, body=body), "nvr")
        data = await self.view.get(Request(self.hass), "nvr")
        self.assertEqual(data["cameras"]["1"]["notification_channel"], "Security cameras")

    async def test_reduced_cooldown_is_saved_and_out_of_range_is_rejected(self):
        body = {
            "revision": config._revision(self.entry.options["alert_groups"]),
            "reset_legacy": True,
            "cameras": [camera(cooldown=10)],
        }
        await self.view.post(Request(self.hass, body=body), "nvr")
        data = await self.view.get(Request(self.hass), "nvr")
        self.assertEqual(data["cameras"]["1"]["cooldown"], 10)
        body["revision"] = data["revision"]
        body["cameras"][0]["cooldown"] = 9
        with self.assertRaises(web.HTTPBadRequest):
            await self.view.post(Request(self.hass, body=body), "nvr")
        self.assertEqual(self.entry.options["alert_groups"][0]["cooldown"], 10)

    async def test_card_tap_destination_is_persisted(self):
        revision = config._revision(self.entry.options["alert_groups"])
        body = {
            "revision": revision, "reset_legacy": True,
            "cameras": [camera(
                tap_action="card", dashboard_url="/my/cameras",
                card_dashboard_url="/dashboard/security",
            )],
        }
        await self.view.post(Request(self.hass, body=body), "nvr")
        data = await self.view.get(Request(self.hass), "nvr")
        self.assertEqual(data["cameras"]["1"]["tap_action"], "card")
        self.assertEqual(data["cameras"]["1"]["card_dashboard_url"], "/dashboard/security")


if __name__ == "__main__":
    unittest.main()
