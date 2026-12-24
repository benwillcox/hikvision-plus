"""Opt-in mobile alerts for recorder events."""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

import aiohttp
from homeassistant.components.mobile_app.device_action import async_call_action_from_config
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from .api import _camera_entity_id
from .const import (
    CONF_ALERT_GROUPS,
    CONF_CHANNELS,
    CONF_TTS_44100,
    CONF_TTS_ENTITY,
    DOMAIN,
    SIGNAL_ALERT_EVENT,
    SIGNAL_DIRECT_ALERT_EVENT,
    STREAM_SUB,
)
from .isapi import HikvisionError

_LOGGER = logging.getLogger(__name__)
_EVENT_NAMES = {"vmd": "Motion", "linedetection": "Line crossing", "fielddetection": "Intrusion"}
_IMAGE_NAME = re.compile(r"^[0-9a-f]{32}\.jpg$")
_IMAGE_RETENTION = timedelta(days=7)


def _card_url(dashboard_url: str, device_id: str, channel_id: int) -> str:
    parts = urlsplit(dashboard_url)
    keys = {"hikvision_plus_device", "hikvision_plus_channel"}
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
             if key not in keys]
    query.extend([
        ("hikvision_plus_device", device_id),
        ("hikvision_plus_channel", str(channel_id)),
    ])
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _write_image(folder: Path, name: str, image: bytes) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_bytes(image)


def _prune_images(folder: Path, cutoff: float) -> None:
    if not folder.exists():
        return
    for path in folder.iterdir():
        if _IMAGE_NAME.fullmatch(path.name) and path.is_file() and path.stat().st_mtime < cutoff:
            path.unlink()


class AlertManager:
    """Deliver separately configured alert groups for one recorder."""

    def __init__(self, hass, entry, coordinator) -> None:
        self.hass = hass
        self.entry = entry
        self.coordinator = coordinator
        self.groups = [
            group for group in entry.options.get(CONF_ALERT_GROUPS, []) if group["enabled"]
        ]
        self.last_alert: dict[tuple[str, int], float] = {}
        self.last_camera_alert: dict[int, float] = {}
        self._unattributed: set[str] = set()
        self._sun_missing = False
        self._direct_events: list[tuple[int, object, float]] = []

    async def async_start(self) -> None:
        self.entry.async_on_unload(
            async_dispatcher_connect(
                self.hass, f"{SIGNAL_ALERT_EVENT}_{self.coordinator.device_id}", self._event
            )
        )
        self.entry.async_on_unload(
            async_dispatcher_connect(
                self.hass, f"{SIGNAL_DIRECT_ALERT_EVENT}_{self.coordinator.device_id}",
                self._direct_event,
            )
        )
        self.entry.async_on_unload(
            async_track_time_interval(self.hass, self._prune, timedelta(days=1))
        )
        await self._prune(None)

    @callback
    def _direct_event(self, channel_id, event) -> None:
        if not event.active or not event.timestamp_valid:
            return
        if (event.detection_target or "").strip().lower() not in ("human", "vehicle"):
            return
        now = time.monotonic()
        self._direct_events = [
            item for item in self._direct_events if now - item[2] < 15
        ][-99:]
        self._direct_events.append((channel_id, event, now))
        if self.groups:
            self.entry.async_create_task(
                self.hass, self._deliver_direct(channel_id, event), eager_start=False
            )

    async def _deliver_direct(self, channel_id, event) -> None:
        # Allow the recorder's copy to arrive first; the camera cooldown then
        # prevents the direct and recorder streams from notifying twice.
        await asyncio.sleep(2)
        self._event(replace(event, channel=channel_id))

    async def _subject(self, event) -> str | None:
        subjects = {"human": "Person", "vehicle": "Vehicle"}
        target = (event.detection_target or "").strip().lower()
        if target in subjects:
            return subjects[target]
        if not event.timestamp_valid or not self.coordinator.camera_detections.direct_detections:
            return None
        await asyncio.sleep(2)
        now = time.monotonic()
        matches = {
            subjects[direct.detection_target.strip().lower()]
            for channel, direct, received in self._direct_events
            if channel == event.channel
            and direct.type.lower() == event.type.lower()
            and now - received < 15
            and abs((direct.timestamp - event.timestamp).total_seconds()) <= 1
        }
        return next(iter(matches)) if len(matches) == 1 else None

    def _image_folder(self) -> Path | None:
        local = self.hass.config.media_dirs.get("local")
        return Path(local) / DOMAIN / "alerts" if local else None

    async def _prune(self, _now) -> None:
        folder = self._image_folder()
        if folder is None:
            return
        try:
            await self.hass.async_add_executor_job(
                _prune_images, folder, time.time() - _IMAGE_RETENTION.total_seconds()
            )
        except OSError:
            _LOGGER.exception("Could not clean up expired alert images")

    @callback
    def _event(self, event) -> None:
        if not event.active:
            return
        if not event.channel:
            event_type = event.type.lower()
            if event_type not in self._unattributed and any(
                event_type in group["events"] for group in self.groups
            ):
                _LOGGER.warning(
                    "Cannot send %s alert: recorder did not identify a camera", event.type
                )
                self._unattributed.add(event_type)
            return
        exposed = self.entry.options.get(CONF_CHANNELS)
        if exposed is not None and str(event.channel) not in exposed:
            return
        event_type = event.type.lower()
        now = time.monotonic()
        for group in self.groups:
            if str(event.channel) not in group["channels"] or event_type not in group["events"]:
                continue
            key = (group["id"], event.channel)
            if now - self.last_alert.get(key, float("-inf")) < group["cooldown"]:
                continue
            if group["dark_only"]:
                sun = self.hass.states.get("sun.sun")
                if sun is None or sun.state in ("unknown", "unavailable"):
                    if not self._sun_missing:
                        _LOGGER.warning("Dark-only alerts suppressed: sun.sun is unavailable")
                        self._sun_missing = True
                    continue
                self._sun_missing = False
                if sun.state != "below_horizon":
                    continue
            if self._suppressed(group):
                continue
            if any(
                now - self.last_camera_alert.get(int(channel), float("-inf"))
                < group["suppression_window"]
                for channel in group.get("suppress_cameras", [])
            ):
                continue
            self.last_alert[key] = now
            self.entry.async_create_task(
                self.hass, self._send(group, event), eager_start=False
            )

    def _suppressed(self, group) -> bool:
        now = dt_util.utcnow()
        for entity_id in group["suppress_automations"]:
            state = self.hass.states.get(entity_id)
            if state is None:
                _LOGGER.warning("Alert suppression automation %s is unavailable", entity_id)
                continue
            last = state.attributes.get("last_triggered")
            if last and (now - last).total_seconds() < group["suppression_window"]:
                return True
        return False

    async def _snapshot(self, channel_id: int) -> str | None:
        folder = self._image_folder()
        if folder is None:
            _LOGGER.warning("Alert image unavailable: no local media directory configured")
            return None
        try:
            channel = next(c for c in self.coordinator.api.channels if c.id == channel_id)
            image = await self.coordinator.camera_detections.async_preview(channel_id)
            stream = STREAM_SUB
            if stream not in channel.streams:
                stream = channel.streams[0]
            if image is None:
                image = await self.coordinator.api.async_snapshot(channel_id, stream)
            if not image:
                raise HikvisionError("Empty snapshot")
            name = f"{uuid.uuid4().hex}.jpg"
            await self.hass.async_add_executor_job(_write_image, folder, name, image)
        except (HikvisionError, aiohttp.ClientError, OSError, TimeoutError, StopIteration):
            _LOGGER.exception("Could not obtain an alert snapshot for channel %s", channel_id)
            return None
        return f"/media/local/{DOMAIN}/alerts/{name}"

    async def _send(self, group, event) -> None:
        channel_id = event.channel
        event_type = event.type.lower()
        channel = next((c for c in self.coordinator.api.channels if c.id == channel_id), None)
        if channel is None:
            _LOGGER.warning("Cannot send alert for unknown channel %s", channel_id)
            return
        camera_id = _camera_entity_id(self.hass, self.coordinator, channel_id)
        state = self.hass.states.get(camera_id) if camera_id else None
        name = state.name if state else channel.name
        if group["tap_action"] == "card":
            url = _card_url(
                group.get("card_dashboard_url", group["dashboard_url"]),
                self.coordinator.slug,
                channel_id,
            )
        elif group["tap_action"] == "dashboard":
            url = group["dashboard_url"]
        elif camera_id:
            url = f"/?more-info-entity-id={quote(camera_id, safe='.')}"
        else:
            _LOGGER.warning("Camera entity missing for alert channel %s", channel_id)
            url = "/"
        data = {
            "channel": group.get("notification_channel", "").strip() or f"CCTV {name}",
            "clickAction": url, "url": url,
            "ttl": 0, "priority": "high",
        }
        if not group["phones"] and not group["speakers"]:
            return
        subject_task = asyncio.create_task(self._subject(event))
        snapshot_task = (
            asyncio.create_task(self._snapshot(channel_id))
            if group["snapshot"] and group["phones"] else None
        )
        sent = False

        async def send_phone(phone):
            nonlocal sent
            subject = await subject_task
            image = await snapshot_task if snapshot_task else None
            detected = subject.lower() if subject else _EVENT_NAMES[event_type].lower()
            phone_data = {**data, **({"image": image} if image else {})}
            try:
                await async_call_action_from_config(
                    self.hass,
                    {
                        "domain": "mobile_app", "type": "notify", "device_id": phone,
                        "title": f"{name} {detected} detected",
                        "message": f"{_EVENT_NAMES[event_type]} detected!",
                        "data": phone_data,
                    },
                    {},
                    None,
                )
            except HomeAssistantError:
                _LOGGER.exception(
                    "Could not send alert for channel %s to phone %s", channel_id, phone
                )
            else:
                if not sent:
                    self.last_camera_alert[channel_id] = time.monotonic()
                    sent = True

        async def announce(speaker):
            subject = await subject_task
            engine = self.entry.options.get(CONF_TTS_ENTITY)
            message = f"{name} {subject.lower() if subject else 'motion'} detected"
            if engine:
                state = self.hass.states.get(engine)
                if state is None or state.state == "unavailable":
                    _LOGGER.error(
                        "Could not announce alert on %s: TTS entity %s is unavailable",
                        speaker, engine,
                    )
                    return
                service = "speak"
                service_data = {
                    "entity_id": engine, "media_player_entity_id": speaker,
                    "message": message, "cache": True,
                }
                if self.entry.options.get(CONF_TTS_44100, False):
                    service_data["options"] = {"preferred_sample_rate": 44100}
            else:
                service = "cloud_say"
                service_data = {"entity_id": speaker, "message": message, "cache": True}
            try:
                await self.hass.services.async_call(
                    "tts", service, service_data, blocking=True,
                )
            except HomeAssistantError:
                _LOGGER.exception("Could not announce alert on %s", speaker)

        destinations = [
            *(("phone", phone, send_phone(phone)) for phone in group["phones"]),
            *(("speaker", speaker, announce(speaker)) for speaker in group["speakers"]),
        ]
        shared_tasks = [("classification", subject_task)]
        if snapshot_task:
            shared_tasks.append(("snapshot", snapshot_task))
        results = await asyncio.gather(
            *(task for _, _, task in destinations),
            *(task for _, task in shared_tasks),
            return_exceptions=True,
        )
        labels = [
            *(f"{kind} {destination}" for kind, destination, _ in destinations),
            *(name for name, _ in shared_tasks),
        ]
        for label, result in zip(labels, results, strict=True):
            if isinstance(result, BaseException) and not isinstance(result, Exception):
                raise result
            if isinstance(result, Exception):
                _LOGGER.error(
                    "Alert for channel %s: %s failed",
                    channel_id, label,
                    exc_info=(type(result), result, result.__traceback__),
                )
