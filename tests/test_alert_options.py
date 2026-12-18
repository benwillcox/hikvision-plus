"""Offline tests of the alert-group options flow."""

import ast
import types
import unittest
import uuid
from unittest.mock import AsyncMock

from test_camera_options import SOURCE, FakeVol, constants


class Vol(FakeVol):
    All = staticmethod(lambda *args: args)
    Coerce = staticmethod(lambda value: value)
    Range = staticmethod(lambda **kwargs: kwargs)


def flow_class():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    flow = next(
        node for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "HikvisionOptionsFlow"
    )
    scope = {
        key: getattr(constants, key)
        for key in dir(constants)
        if key.startswith(("CONF_", "DEFAULT_", "STREAM_")) or key == "EVENT_CLASSES"
    }
    scope.update({
        "OptionsFlow": object, "vol": Vol(), "uuid": uuid,
        "_zone_unknown": lambda value: False,
        "SelectOptionDict": lambda **kwargs: kwargs,
        "SelectSelectorConfig": lambda **kwargs: kwargs,
        "SelectSelector": lambda value: value,
        "SelectSelectorMode": types.SimpleNamespace(LIST="list"),
        "BooleanSelector": lambda: bool,
        "TextSelector": lambda value: value,
        "TextSelectorConfig": lambda **kwargs: kwargs,
        "TextSelectorType": types.SimpleNamespace(PASSWORD="password"),
        "selector": lambda value: value,
        "async_get_actions": AsyncMock(return_value=[{"type": "notify"}]),
    })
    future = ast.parse("from __future__ import annotations").body[0]
    exec(compile(ast.Module(body=[future, flow], type_ignores=[]), str(SOURCE), "exec"), scope)
    return scope["HikvisionOptionsFlow"], scope


def alert_data(**kwargs):
    return {
        "name": "Home", "enabled": True, "channels": ["1"], "phones": ["phone1"],
        "events": ["vmd"], "snapshot": True, "cooldown": 300, "tap_action": "camera",
        "dashboard_url": "/lovelace/cameras", "dark_only": False, "speakers": [],
        "suppress_automations": [], "suppression_window": 120, **kwargs,
    }


class ListenerOptionsTests(unittest.TestCase):
    def test_alerts_start_event_stream_without_exposing_sensors(self):
        source = SOURCE.parent / "__init__.py"
        tree = ast.parse(source.read_text(encoding="utf-8"))
        method = next(
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "_events_wanted"
        )
        scope = {"CONF_EVENTS": "events", "CONF_ALERT_GROUPS": "alert_groups"}
        future = ast.parse("from __future__ import annotations").body[0]
        code = compile(ast.Module(body=[future, method], type_ignores=[]), str(source), "exec")
        exec(code, scope)
        wanted = scope["_events_wanted"]
        self.assertFalse(wanted(types.SimpleNamespace(options={"events": []})))
        self.assertTrue(wanted(types.SimpleNamespace(options={
            "events": [], "alert_groups": [{"enabled": True}],
        })))
        self.assertFalse(wanted(types.SimpleNamespace(options={
            "events": [], "alert_groups": [{"enabled": False}],
        })))
        self.assertTrue(wanted(types.SimpleNamespace(options={})))


class AlertOptionsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        cls, self.scope = flow_class()
        self.flow = cls()
        self.flow.hass = object()
        self.flow.config_entry = types.SimpleNamespace(
            options={"camera_password": "secret", "camera_username": "user"},
            runtime_data=types.SimpleNamespace(api=types.SimpleNamespace(
                channels=[types.SimpleNamespace(id=1, name="Front")],
                event_capabilities={},
            )),
        )
        self.flow.async_show_menu = lambda **kwargs: {"type": "menu", **kwargs}
        self.flow.async_show_form = lambda **kwargs: {"type": "form", **kwargs}
        self.flow.async_create_entry = lambda **kwargs: {"type": "create_entry", **kwargs}
        self.flow.async_abort = lambda **kwargs: {"type": "abort", **kwargs}
        result = await self.flow.async_step_init({
            "manage_alerts": True, "direct_camera_detections": False,
            "direct_camera_previews": False,
        })
        self.assertEqual(result["step_id"], "alerts")

    async def test_add_edit_remove_and_save_keeps_existing_options(self):
        result = await self.flow.async_step_add_alert()
        self.assertEqual(result["step_id"], "alert_group")
        await self.flow.async_step_alert_group(alert_data())
        groups = self.flow._pending_options["alert_groups"]
        group_id = groups[0]["id"]
        result = await self.flow.async_step_edit_alert({"group": group_id})
        self.assertEqual(result["step_id"], "alert_group")
        await self.flow.async_step_alert_group(alert_data(name="Driveway", phones=["p1", "p2"]))
        self.assertEqual(self.flow._pending_options["alert_groups"][0]["id"], group_id)
        self.assertEqual(self.flow._pending_options["alert_groups"][0]["phones"], ["p1", "p2"])
        await self.flow.async_step_add_alert()
        await self.flow.async_step_alert_group(alert_data(name="Garden"))
        await self.flow.async_step_remove_alert({"group": group_id})
        await self.flow.async_step_confirm_remove_alert({})
        result = await self.flow.async_step_save_alerts()
        self.assertEqual(result["data"]["camera_password"], "secret")
        self.assertNotIn("manage_alerts", result["data"])
        self.assertEqual([g["name"] for g in result["data"]["alert_groups"]], ["Garden"])

    async def test_invalid_inputs_are_reported_without_saving(self):
        await self.flow.async_step_add_alert()
        for data, key in (
            (alert_data(name=" "), "name"),
            (alert_data(channels=[]), "base"),
            (alert_data(dashboard_url="//external.example"), "dashboard_url"),
        ):
            result = await self.flow.async_step_alert_group(data)
            self.assertIn(key, result["errors"])
        self.scope["async_get_actions"].return_value = []
        result = await self.flow.async_step_alert_group(alert_data())
        self.assertIn("phones", result["errors"])
        self.assertNotIn("alert_groups", self.flow._pending_options)


if __name__ == "__main__":
    unittest.main()
