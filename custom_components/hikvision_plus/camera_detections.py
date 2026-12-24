"""Collect classified alerts and previews directly from cameras."""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

import aiohttp
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CONF_CAMERA_PASSWORD,
    CONF_CAMERA_USERNAME,
    CONF_DIRECT_CAMERA_DETECTIONS,
    CONF_DIRECT_CAMERA_PREVIEWS,
    DOMAIN,
    SIGNAL_DIRECT_ALERT_EVENT,
    STREAM_SUB,
)
from .isapi import AuthError, Event, HikvisionError, HikvisionISAPI

_LOGGER = logging.getLogger(__name__)
_KINDS = {"human": "person", "vehicle": "vehicle"}
_KEEP = timedelta(days=30)
_PICTURE_NAME = re.compile(r"^[0-9a-f]{32}$")


def _write_picture(folder: Path, name: str, data: bytes) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{name}.jpg"
    try:
        target.write_bytes(data)
    except OSError:
        target.unlink(missing_ok=True)
        raise


def _prune_pictures(folder: Path, keep: set[str]) -> None:
    if not folder.exists():
        return
    for path in folder.glob("*.jpg"):
        if _PICTURE_NAME.fullmatch(path.stem) and path.stem not in keep:
            path.unlink()


class CameraDetections:
    """Keep camera alerts separately from the NVR's historical search index."""

    def __init__(self, hass, entry, api: HikvisionISAPI) -> None:
        self._hass = hass
        self._entry = entry
        self._api = api
        self._store = Store(hass, 1, f"{DOMAIN}.camera_detections.{entry.entry_id}")
        self._items: list[dict[str, Any]] = []
        self._lock = asyncio.Lock()
        self._picture_dir = Path(
            hass.config.path(".storage", DOMAIN, "camera_detections", entry.entry_id)
        )
        self.direct_detections = entry.options.get(CONF_DIRECT_CAMERA_DETECTIONS, True)
        self.direct_previews = entry.options.get(CONF_DIRECT_CAMERA_PREVIEWS, True)
        self._cameras: dict[int, HikvisionISAPI] = {}
        self._preview_failures: set[tuple[int, int]] = set()

    async def async_start(self) -> None:
        data = await self._store.async_load()
        if data is not None:
            self._items = data["items"]
            retained = self._retained(self._items)
            if len(retained) != len(self._items):
                await self._store.async_save({"items": retained})
                self._items = retained
        await self._prune()
        self._entry.async_on_unload(
            async_track_time_interval(self._hass, self._expire, timedelta(days=1))
        )
        if not (self.direct_detections or self.direct_previews):
            return
        username = self._entry.options.get(CONF_CAMERA_USERNAME)
        password = self._entry.options.get(CONF_CAMERA_PASSWORD)
        if not username or not password:
            _LOGGER.error(
                "Direct camera access requires camera credentials in the integration options"
            )
            return
        for channel in self._api.channels:
            if not channel.ip_address:
                _LOGGER.warning(
                    "Camera channel %s has no address; direct camera access is unavailable",
                    channel.id,
                )
                continue
            camera = HikvisionISAPI(
                async_get_clientsession(self._hass),
                host=channel.ip_address,
                username=username,
                password=password,
            )
            camera.local_tz = self._api.local_tz
            self._cameras[channel.id] = camera
            if self.direct_detections:
                self._entry.async_create_background_task(
                    self._hass, self._listen(channel.id, camera),
                    f"{DOMAIN}-camera-detections-{channel.id}",
                )

    async def async_preview(self, channel_id: int, stream: int = STREAM_SUB) -> bytes | None:
        """Get a still from the selected stream of a configured camera."""
        camera = self._cameras.get(channel_id) if self.direct_previews else None
        if camera is None:
            return None
        key = (channel_id, stream)
        try:
            path = f"/ISAPI/Streaming/channels/{100 + stream}/picture?snapShotImageType=JPEG"
            if stream == STREAM_SUB:
                path += "&videoResolutionWidth=640&videoResolutionHeight=360"
            image = await camera.get_bytes(path)
            if not image.startswith(b"\xff\xd8\xff"):
                raise HikvisionError("Camera did not return a JPEG")
        except (HikvisionError, aiohttp.ClientError, OSError, TimeoutError) as err:
            if key not in self._preview_failures:
                _LOGGER.warning(
                    "Camera channel %s stream %s preview failed: %s; using the NVR snapshot",
                    channel_id, stream, err,
                )
                self._preview_failures.add(key)
            return None
        if key in self._preview_failures:
            _LOGGER.info("Camera channel %s stream %s preview recovered", channel_id, stream)
            self._preview_failures.discard(key)
        return image

    def supports(self, channel_id: int) -> bool:
        return channel_id in self._cameras or any(
            item["channel"] == channel_id for item in self._items
        )

    def between(self, channel_id: int, start, end) -> list[dict[str, Any]]:
        low = dt_util.as_utc(start).isoformat()
        high = dt_util.as_utc(end).isoformat()
        return [
            {
                "time": item["time"],
                "kind": item["kind"],
                "picture": f"0/{item['picture']}/0" if item.get("picture") else None,
            }
            for item in self._retained(self._items)
            if item["channel"] == channel_id and low <= item["time"] <= high
        ]

    @staticmethod
    def _retained(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        cutoff = dt_util.utcnow() - _KEEP
        retained = []
        for item in items:
            when = dt_util.parse_datetime(item["time"])
            if when is None or when.tzinfo is None:
                _LOGGER.warning("Ignoring stored camera detection with invalid time")
                continue
            if when >= cutoff:
                retained.append(item)
        return retained

    async def _prune(self) -> None:
        keep = {item["picture"] for item in self._items if item.get("picture")}
        try:
            await self._hass.async_add_executor_job(_prune_pictures, self._picture_dir, keep)
        except OSError:
            _LOGGER.exception("Could not prune camera detection pictures")
            return

    async def _expire(self, _now) -> None:
        async with self._lock:
            retained = self._retained(self._items)
            if len(retained) != len(self._items):
                try:
                    await self._store.async_save({"items": retained})
                except OSError:
                    _LOGGER.exception("Could not prune camera detection index")
                    return
                self._items = retained
            await self._prune()

    async def async_picture(self, channel_id: int, name: str) -> bytes | None:
        if not _PICTURE_NAME.fullmatch(name) or not any(
            item["channel"] == channel_id and item.get("picture") == name
            for item in self._retained(self._items)
        ):
            return None
        try:
            return await self._hass.async_add_executor_job(
                (self._picture_dir / f"{name}.jpg").read_bytes
            )
        except FileNotFoundError:
            _LOGGER.warning("Saved camera detection picture %s is missing", name)
            return None

    async def _listen(self, channel_id: int, camera: HikvisionISAPI) -> None:
        backoff = 5
        while True:
            try:
                async for event in camera.async_listen_camera_events():
                    backoff = 5
                    async_dispatcher_send(
                        self._hass,
                        f"{SIGNAL_DIRECT_ALERT_EVENT}_{self._entry.runtime_data.device_id}",
                        channel_id,
                        event,
                    )
                    await self._record(channel_id, event)
                _LOGGER.warning("Camera channel %s alert stream ended; reconnecting", channel_id)
            except asyncio.CancelledError:
                raise
            except AuthError:
                _LOGGER.error("Camera channel %s alert authentication failed", channel_id)
                return
            except (HikvisionError, aiohttp.ClientError, OSError, TimeoutError) as err:
                _LOGGER.warning(
                    "Camera channel %s alert stream failed: %s; retrying in %s seconds",
                    channel_id, err, backoff,
                )
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 300)

    async def _record(self, channel_id: int, event: Event) -> None:
        kind = _KINDS.get((event.detection_target or "").strip().lower())
        if not event.active or not kind:
            return
        if not event.timestamp_valid:
            _LOGGER.warning("Ignoring camera channel %s detection with invalid time", channel_id)
            return
        item = {
            "channel": channel_id,
            "time": dt_util.as_utc(event.timestamp).isoformat(timespec="seconds"),
            "kind": kind,
        }
        async with self._lock:
            if any(
                all(existing[key] == value for key, value in item.items())
                for existing in self._items
            ):
                return
            items = self._retained(self._items)
            expired = len(items) != len(self._items)
            picture_path = None
            if event.picture:
                name = uuid.uuid4().hex
                picture_path = self._picture_dir / f"{name}.jpg"
                try:
                    await self._hass.async_add_executor_job(
                        _write_picture, self._picture_dir, name, event.picture
                    )
                    item["picture"] = name
                except OSError:
                    _LOGGER.exception(
                        "Could not save camera channel %s detection picture", channel_id
                    )
            items.append(item)
            try:
                await self._store.async_save({"items": items})
            except OSError:
                _LOGGER.exception("Could not save camera channel %s detection", channel_id)
                if picture_path:
                    try:
                        await self._hass.async_add_executor_job(picture_path.unlink, True)
                    except OSError:
                        _LOGGER.exception("Could not remove unsaved detection picture")
                return
            self._items = items
            if expired:
                await self._prune()
