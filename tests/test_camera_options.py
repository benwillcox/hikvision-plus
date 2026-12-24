"""Exercise global camera options without a Home Assistant installation."""

import ast
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

from test_camera_detections import PACKAGE

SOURCE = (
    Path(__file__).resolve().parents[1] / "custom_components" / "hikvision_plus" / "config_flow.py"
)
constants = sys.modules[f"{PACKAGE}.const"]


class FakeVol:
    def __init__(self):
        self.defaults = {}
        self.descriptions = {}

    def Required(self, key, **kwargs):
        self.defaults[key] = kwargs.get("default")
        self.descriptions[key] = kwargs.get("description")
        return key

    Optional = Required

    @staticmethod
    def In(values):
        return values

    @staticmethod
    def Schema(value):
        return value


def options_handler(vol):
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    flow = next(
        node for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "HikvisionOptionsFlow"
    )
    method = next(
        node for node in flow.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_step_init"
    )
    scope = {
        key: getattr(constants, key)
        for key in dir(constants)
        if key.startswith(("CONF_", "DEFAULT_", "STREAM_")) or key == "EVENT_CLASSES"
    }
    scope.update({
        "vol": vol,
        "_zone_unknown": lambda value: False,
        "SelectOptionDict": lambda **kwargs: kwargs,
        "SelectSelectorConfig": lambda **kwargs: kwargs,
        "SelectSelector": lambda value: value,
        "SelectSelectorMode": SimpleNamespace(LIST="list"),
        "BooleanSelector": lambda: bool,
        "TextSelector": lambda value: value,
        "TextSelectorConfig": lambda **kwargs: kwargs,
        "TextSelectorType": SimpleNamespace(PASSWORD="password"),
        "selector": lambda value: value,
    })
    future = ast.parse("from __future__ import annotations").body[0]
    exec(compile(ast.Module(body=[future, method], type_ignores=[]), str(SOURCE), "exec"), scope)
    return scope["async_step_init"]


class CameraOptionsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.vol = FakeVol()
        self.handler = options_handler(self.vol)
        self.entry = SimpleNamespace(
            options={},
            runtime_data=SimpleNamespace(
                api=SimpleNamespace(channels=[], event_capabilities={})
            ),
        )
        self.flow = SimpleNamespace(
            config_entry=self.entry,
            async_create_entry=lambda **kwargs: kwargs,
            async_show_form=lambda **kwargs: kwargs,
        )

    async def test_defaults_are_direct_for_both_sources(self):
        await self.handler(self.flow)
        self.assertIs(self.vol.defaults["direct_camera_detections"], True)
        self.assertIs(self.vol.defaults["direct_camera_previews"], True)

    async def test_global_sources_require_credentials_and_keep_saved_password(self):
        result = await self.handler(self.flow, {"direct_camera_detections": False})
        self.assertEqual(result["errors"]["base"], "camera_credentials_required")

        self.entry.options = {
            "camera_username": "user",
            "camera_password": "secret",
            "camera_detection_channels": ["4"],
        }
        result = await self.handler(self.flow, {
            "direct_camera_detections": False,
            "direct_camera_previews": True,
            "camera_password": "",
        })
        self.assertEqual(result["data"]["camera_username"], "user")
        self.assertEqual(result["data"]["camera_password"], "secret")
        self.assertNotIn("camera_detection_channels", result["data"])

    async def test_nvr_sources_do_not_require_camera_credentials(self):
        result = await self.handler(self.flow, {
            "direct_camera_detections": False,
            "direct_camera_previews": False,
        })
        self.assertFalse(result["data"]["direct_camera_detections"])
        self.assertFalse(result["data"]["direct_camera_previews"])

    async def test_tts_entity_can_be_selected_and_cleared(self):
        data = {"direct_camera_detections": False, "direct_camera_previews": False}
        result = await self.handler(self.flow, {**data, "tts_entity": "tts.piper"})
        self.assertEqual(result["data"]["tts_entity"], "tts.piper")
        self.entry.options = result["data"]
        form = await self.handler(self.flow)
        self.assertEqual(form["data_schema"]["tts_entity"], {"entity": {"domain": "tts"}})
        self.assertEqual(self.vol.descriptions["tts_entity"]["suggested_value"], "tts.piper")
        result = await self.handler(self.flow, data)
        self.assertNotIn("tts_entity", result["data"])

    async def test_tts_sample_rate_option_is_opt_in_and_persisted(self):
        await self.handler(self.flow)
        self.assertIs(self.vol.defaults["tts_44100"], False)
        result = await self.handler(self.flow, {
            "direct_camera_detections": False, "direct_camera_previews": False,
            "tts_entity": "tts.piper", "tts_44100": True,
        })
        self.entry.options = result["data"]
        await self.handler(self.flow)
        self.assertIs(self.vol.defaults["tts_44100"], True)
        self.assertIs(self.entry.options["tts_44100"], True)
