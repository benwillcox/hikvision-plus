"""Exercise ClipView's FFmpeg command without a Home Assistant installation."""

import ast
import asyncio
import sys
import types
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from test_audio import SOURCE, _function


class ClipAudioTests(unittest.IsolatedAsyncioTestCase):
    async def command_for(self, channel):
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        clip = next(
            node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "ClipView"
        )
        method = next(
            node
            for node in clip.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "get"
        )
        method.decorator_list = []
        future = ast.parse("from __future__ import annotations").body[0]
        stream = SimpleNamespace(prepare=AsyncMock(), write=AsyncMock(), write_eof=AsyncMock())
        process = SimpleNamespace(
            stdout=SimpleNamespace(read=AsyncMock(side_effect=[b"video", b""])), returncode=0
        )
        launch = AsyncMock(return_value=process)
        fake_ffmpeg = types.ModuleType("homeassistant.components.ffmpeg")
        fake_ffmpeg.get_ffmpeg_manager = lambda hass: SimpleNamespace(binary="ffmpeg")
        scope = {
            "asyncio": asyncio,
            "timedelta": timedelta,
            "dt_util": SimpleNamespace(
                utc_from_timestamp=lambda value: datetime.fromtimestamp(value, UTC),
                as_local=lambda value: value,
            ),
            "web": SimpleNamespace(StreamResponse=lambda **kwargs: stream),
            "_get_coordinator": lambda hass, device: SimpleNamespace(
                api=SimpleNamespace(playback_rtsp_url=lambda *args: "rtsp://test")
            ),
            "_get_channel": lambda coordinator, value: channel,
            "_audio_args": _function(),
        }
        exec(
            compile(ast.Module(body=[future, method], type_ignores=[]), str(SOURCE), "exec"), scope
        )
        request = SimpleNamespace(app={"hass": object()})
        with (
            patch.dict(sys.modules, {"homeassistant.components.ffmpeg": fake_ffmpeg}),
            patch.object(asyncio, "create_subprocess_exec", launch),
        ):
            await scope["get"](None, request, "nvr", "1", "1700000000", "1700000060")
        stream.write.assert_awaited_once_with(b"video")
        return launch.await_args.args

    async def test_supported_audio_is_transcoded_for_paced_clip(self):
        command = await self.command_for(
            SimpleNamespace(id=1, name="Courtyard", has_audio=True, audio_codec="G.711alaw")
        )
        self.assertIn("0:a:0?", command)
        self.assertIn("aac", command)
        self.assertNotIn("-an", command)
        self.assertEqual(command[command.index("-frag_duration") + 1], "1000000")
        self.assertNotIn("-fflags", command)

    async def test_unsupported_audio_remains_silent(self):
        command = await self.command_for(
            SimpleNamespace(id=1, name="Courtyard", has_audio=True, audio_codec="G.722.1")
        )
        self.assertIn("-an", command)
        self.assertNotIn("-c:a", command)


if __name__ == "__main__":
    unittest.main()
