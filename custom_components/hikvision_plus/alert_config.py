"""Administrator-only configuration API for camera alerts."""

from __future__ import annotations

import hashlib
import json

import voluptuous as vol
from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.http.const import KEY_HASS_USER
from homeassistant.components.mobile_app.device_action import async_get_actions
from homeassistant.helpers import device_registry as dr

from .api import _get_coordinator
from .const import CONF_ALERT_GROUPS, CONF_CHANNELS

_GROUP = vol.Schema({
    vol.Required("channel"): str,
    vol.Required("enabled"): bool,
    vol.Required("phones"): [str],
    vol.Optional("notification_channel"): str,
    vol.Required("events"): [vol.In(["vmd", "linedetection", "fielddetection"])],
    vol.Required("snapshot"): bool,
    vol.Required("cooldown"): vol.All(int, vol.Range(min=10, max=3600)),
    vol.Required("tap_action"): vol.In(["camera", "dashboard", "card"]),
    vol.Required("dashboard_url"): str,
    vol.Optional("card_dashboard_url"): str,
    vol.Required("dark_only"): bool,
    vol.Required("speakers"): [str],
    vol.Required("suppress_cameras"): [str],
    vol.Required("suppression_window"): vol.All(int, vol.Range(min=5, max=1800)),
})
_BODY = vol.Schema({
    vol.Required("revision"): str,
    vol.Required("reset_legacy"): bool,
    vol.Required("cameras"): [_GROUP],
})


def _revision(groups) -> str:
    return hashlib.sha256(json.dumps(groups, sort_keys=True).encode()).hexdigest()


def _local_path(path: str) -> bool:
    return (
        path.startswith("/")
        and not path.startswith("//")
        and "\\" not in path
        and not any(ord(char) < 32 or ord(char) == 127 for char in path)
    )


def _admin(request) -> None:
    user = request.get(KEY_HASS_USER)
    if user is None or not user.is_admin:
        raise web.HTTPForbidden(reason="Administrator access required")


async def _phones(hass) -> list[dict[str, str]]:
    entries = {entry.entry_id for entry in hass.config_entries.async_entries("mobile_app")}
    if not entries or "mobile_app" not in hass.data:
        return []
    result = []
    for device in dr.async_get(hass).devices.values():
        if not entries.intersection(device.config_entries):
            continue
        if await async_get_actions(hass, device.id):
            result.append({
                "id": device.id, "name": device.name_by_user or device.name or device.id,
            })
    return sorted(result, key=lambda item: item["name"].lower())


class AlertConfigView(HomeAssistantView):
    """Read or atomically replace alert settings for a recorder."""

    url = "/api/hikvision_plus/{device_id}/alert_config"
    name = "api:hikvision_plus:alert_config"
    requires_auth = True

    async def get(self, request: web.Request, device_id: str) -> web.Response:
        _admin(request)
        hass = request.app["hass"]
        coordinator = _get_coordinator(hass, device_id)
        entry = coordinator.config_entry
        groups = entry.options.get(CONF_ALERT_GROUPS, [])
        exposed = entry.options.get(CONF_CHANNELS)
        channels = [
            {"id": str(channel.id), "name": channel.name}
            for channel in coordinator.api.channels
            if exposed is None or str(channel.id) in exposed
        ]
        configured = {
            group["channels"][0]: group
            for group in groups
            if group.get("id", "").startswith("camera:") and len(group.get("channels", [])) == 1
        }
        return self.json({
            "revision": _revision(groups),
            "legacy": len(configured) != len(groups),
            "channels": channels,
            "phones": await _phones(hass),
            "speakers": [
                {"id": state.entity_id, "name": state.name}
                for state in hass.states.async_all("media_player")
            ],
            "cameras": configured,
        })

    async def post(self, request: web.Request, device_id: str) -> web.Response:
        _admin(request)
        hass = request.app["hass"]
        coordinator = _get_coordinator(hass, device_id)
        entry = coordinator.config_entry
        try:
            body = _BODY(await request.json())
        except (ValueError, vol.Invalid) as err:
            raise web.HTTPBadRequest(reason=str(err)) from err
        old = entry.options.get(CONF_ALERT_GROUPS, [])
        if body["revision"] != _revision(old):
            raise web.HTTPConflict(reason="Alert settings changed; reload before saving")
        if (
            any(not group.get("id", "").startswith("camera:") for group in old)
            and not body["reset_legacy"]
        ):
            raise web.HTTPConflict(reason="Confirm removal of existing alert groups")
        exposed = entry.options.get(CONF_CHANNELS)
        channels = {
            str(channel.id) for channel in coordinator.api.channels
            if exposed is None or str(channel.id) in exposed
        }
        phones = {phone["id"] for phone in await _phones(hass)}
        speakers = {state.entity_id for state in hass.states.async_all("media_player")}
        seen = set()
        groups = []
        for camera in body["cameras"]:
            channel = camera["channel"]
            if channel not in channels or channel in seen:
                raise web.HTTPBadRequest(reason="Invalid or duplicate camera")
            if not set(camera["phones"]) <= phones or not set(camera["speakers"]) <= speakers:
                raise web.HTTPBadRequest(reason="A selected phone or speaker is unavailable")
            if not set(camera["suppress_cameras"]) <= channels - {channel}:
                raise web.HTTPBadRequest(reason="Invalid suppression camera")
            if camera["enabled"] and (not camera["phones"] or not camera["events"]):
                raise web.HTTPBadRequest(reason="Enabled alerts need phones and event types")
            if not _local_path(camera["dashboard_url"]) or (
                "card_dashboard_url" in camera and not _local_path(camera["card_dashboard_url"])
            ):
                raise web.HTTPBadRequest(reason="Dashboard path must be a local path")
            seen.add(channel)
            groups.append({
                **{key: value for key, value in camera.items() if key != "channel"},
                "id": f"camera:{channel}", "name": f"Camera {channel}", "channels": [channel],
                "suppress_automations": [],
            })
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, CONF_ALERT_GROUPS: groups}
        )
        return self.json({"revision": _revision(groups)})
