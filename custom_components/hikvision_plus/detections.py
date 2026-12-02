"""Person / vehicle detections for the timeline (added by the fork).

The NVR's event search returns the same people and vehicle detections the
Hik-Connect app draws on its timeline, each with a snapshot. These views expose
them to the card. Read-only towards the NVR: searches and picture fetches.

Index: asking the NVR for a whole day of detections is slow (up to half a
minute on a busy camera), so the answers are kept here, one list per camera
per day, in memory and under <media>/hikvision_plus/index. A request only asks
the NVR for the minutes since the list was last brought up to date. A finished
day is never searched again.

Thumbnails: the NVR's stills are full size and slow to hand out, so a small
copy of each is kept under <media>/hikvision_plus/thumbs and served from there.

A background pass every few minutes brings today's lists up to date and makes
the missing thumbnails, so both are ready when someone opens History.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import re
import time
import uuid
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from aiohttp import web
from homeassistant.core import callback
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.util import dt as dt_util

from .api import _BaseView, _get_channel, _get_coordinator, _handle_errors, _time_range
from .const import DOMAIN
from .coordinator import async_coordinators
from .isapi import AuthError, HikvisionError, UnsupportedOperation


class DetectionsUnsupported(Exception):
    """The recorder has no person / vehicle search."""

_LOGGER = logging.getLogger(__name__)

KINDS = {"peopleDetection": "person", "vehicleMatchResult": "vehicle"}
PAGE = 50
MAX_PAGES = 40
SEARCH_PATH = "/ISAPI/ContentMgmt/eventRecordSearch?format=json"
SAFE_NAME = re.compile(r"^[A-Za-z0-9_]{8,120}$")
TRACK_IN_PATH = re.compile(r"/tracks/(\d{3,5})/?$")

THUMB_WIDTH = 320
THUMB_KEEP_SECONDS = 7 * 86400
INDEX_KEEP_SECONDS = 30 * 86400
PREFETCH_EVERY = timedelta(minutes=5)
# A recorder without the person / vehicle search (no AcuSense, older
# firmware) answers it with an HTTP error. It is then left alone for this long
# instead of being asked again on every pass and every page load.
UNSUPPORTED_RETRY = 6 * 3600
UNSUPPORTED_KEY = f"{DOMAIN}_detections_unsupported"
PREFETCH_MAX = 80
VISIT_GAP = 60

INDEX_KEY = f"{DOMAIN}_detection_index"
INDEX_CHUNK = timedelta(hours=3)
MIN_CHUNK = timedelta(minutes=10)
INDEX_OVERLAP = timedelta(minutes=3)
INDEX_FRESH_SECONDS = 45


def _stamp(value, zone) -> str:
    """The recorder's local time with its real offset, which this search expects."""
    return dt_util.as_utc(value).astimezone(zone).isoformat(timespec="seconds")


def _unsupported(hass, coordinator) -> bool:
    since = hass.data.get(UNSUPPORTED_KEY, {}).get(coordinator.device_id)
    return since is not None and time.time() - since < UNSUPPORTED_RETRY


def _mark(hass, coordinator, supported: bool) -> None:
    marks = hass.data.setdefault(UNSUPPORTED_KEY, {})
    if supported:
        marks.pop(coordinator.device_id, None)
    elif coordinator.device_id not in marks:
        _LOGGER.info(
            "%s has no person / vehicle search (no AcuSense, or older firmware): "
            "the timeline shows recordings without detection markers",
            coordinator.device_id,
        )
        marks[coordinator.device_id] = time.time()


def _picture_ref(url: str | None) -> str | None:
    """Turn the NVR's own picture URL into a path-safe 'track/name/size'."""
    if not url:
        return None
    try:
        parts = urlsplit(url)
        track = TRACK_IN_PATH.search(parts.path)
        query = parse_qs(parts.query)
        name = query.get("name", [""])[0]
        size = query.get("size", [""])[0]
        if track and SAFE_NAME.match(name) and size.isdigit():
            return f"{track.group(1)}/{name}/{size}"
    except ValueError:
        pass
    return None


def _valid_ref(track: str, name: str, size: str) -> bool:
    return bool(track.isdigit() and size.isdigit() and SAFE_NAME.match(name))


async def _search(coordinator, channel_id: int, start, end):
    """All person / vehicle detections for one channel in a time range."""
    search_id = str(uuid.uuid4())
    found = []
    position = 0
    truncated = False
    for _page in range(MAX_PAGES):
        body = json.dumps(
            {
                "EventSearchDescription": {
                    "searchID": search_id,
                    "searchResultPosition": position,
                    "maxResults": PAGE,
                    "timeSpanList": [
                        {
                            "startTime": _stamp(start, coordinator.api.local_tz),
                            "endTime": _stamp(end, coordinator.api.local_tz),
                        }
                    ],
                    "type": "all",
                    "channels": [channel_id],
                    "eventType": "all",
                }
            }
        )
        try:
            response = await coordinator.api.request("POST", SEARCH_PATH, data=body)
            result = json.loads(await response.text()).get("EventSearchResult", {})
        except (UnsupportedOperation, AuthError) as err:
            # Not offered, or not allowed for this account (an Operator may be
            # refused the smart search): either way, no markers from here.
            raise DetectionsUnsupported(str(err)) from err
        except HikvisionError as err:
            # The recorder refused the request itself (not a timeout or a
            # dropped connection, which are worth trying again).
            if type(err) is HikvisionError and re.search(r"HTTP (400|404|405|501)", str(err)):
                raise DetectionsUnsupported(str(err)) from err
            raise
        except (ValueError, AttributeError) as err:
            # An answer that is not the JSON search result: no such search here.
            raise DetectionsUnsupported(str(err)) from err
        targets = result.get("Targets") or []
        for item in targets:
            kind = KINDS.get(item.get("eventType"))
            if kind is None:
                continue
            raw = item.get("alarmStartTime") or item.get("startTime") or ""
            when = dt_util.parse_datetime(raw)
            if when is None:
                continue
            found.append(
                {
                    "time": dt_util.as_utc(when).isoformat(),
                    "kind": kind,
                    "picture": _picture_ref(item.get("pictureUrl")),
                }
            )
        position += len(targets)
        if not targets or result.get("responseStatusStrg") != "MORE":
            break
    else:
        truncated = True
    found.sort(key=lambda entry: entry["time"])
    return found, truncated


# ------------------------------------------------------------------ index


def _media_dir(hass) -> Path:
    media = Path(hass.config.media_dirs.get("local", hass.config.path("media")))
    return media / DOMAIN


def _index_path(hass, coordinator, channel_id: int, day) -> Path:
    return _media_dir(hass) / "index" / coordinator.slug / f"{channel_id}_{day.isoformat()}.json"


def _day_bounds(day):
    """Local midnight to the next local midnight."""
    start = dt_util.start_of_local_day(day)
    end = dt_util.start_of_local_day(day + timedelta(days=1))
    return dt_util.as_utc(start), dt_util.as_utc(end)


def _load_index(path: Path):
    """Runs in the executor."""
    try:
        if path.exists():
            return json.loads(path.read_text())
    except (OSError, ValueError):
        pass
    return None


def _save_index(path: Path, payload: dict) -> None:
    """Runs in the executor."""
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(f".{uuid.uuid4().hex}.part")
    partial.write_text(json.dumps(payload))
    partial.replace(path)


async def _day_detections(hass, coordinator, channel_id: int, day, max_age=INDEX_FRESH_SECONDS):
    """One camera's detections for one local day, from the kept list.

    Only the stretch since the list was last brought up to date is asked of
    the NVR, in chunks, and never anything for a day that is already complete.
    """
    store = hass.data.setdefault(INDEX_KEY, {})
    key = (coordinator.slug, channel_id, day.isoformat())
    entry = store.get(key)
    if entry is None:
        entry = {"items": [], "until": None, "loaded": False, "lock": asyncio.Lock()}
        store[key] = entry
    async with entry["lock"]:
        start, end = _day_bounds(day)
        path = _index_path(hass, coordinator, channel_id, day)
        if not entry["loaded"]:
            saved = await hass.async_add_executor_job(_load_index, path)
            if saved:
                entry["items"] = saved.get("items") or []
                entry["until"] = dt_util.parse_datetime(saved.get("until") or "")
            entry["loaded"] = True
        now = dt_util.utcnow()
        until = entry["until"]
        if until is not None and until >= end:
            return entry["items"]
        if until is not None and (now - until).total_seconds() < max_age:
            return entry["items"]
        if start >= now:
            return entry["items"]
        cursor = start if until is None else max(start, until - INDEX_OVERLAP)
        stop = min(end, now)
        seen = {(i["time"], i["kind"], i["picture"]) for i in entry["items"]}
        changed = False
        try:
            chunk = INDEX_CHUNK
            while cursor < stop:
                chunk_end = min(stop, cursor + chunk)
                found, truncated = await _search(coordinator, channel_id, cursor, chunk_end)
                if truncated and chunk > MIN_CHUNK:
                    # More results than one search returns: a busy stretch.
                    # Ask again for half as long rather than keep a gap.
                    chunk = chunk / 2
                    continue
                for item in found:
                    ident = (item["time"], item["kind"], item["picture"])
                    if ident in seen:
                        continue
                    seen.add(ident)
                    entry["items"].append(item)
                    changed = True
                entry["until"] = chunk_end
                cursor = chunk_end
                chunk = INDEX_CHUNK
        finally:
            if changed:
                entry["items"].sort(key=lambda i: i["time"])
            done = entry["until"] is not None and entry["until"] >= end
            if entry["until"] is not None and (changed or done or until is None):
                payload = {"until": entry["until"].isoformat(), "items": entry["items"]}
                try:
                    await hass.async_add_executor_job(_save_index, path, payload)
                except OSError as err:
                    _LOGGER.debug("Detection list not saved (%s): %r", path.name, err)
        return entry["items"]


def _forget_old_days(hass) -> None:
    """Keep only recent days in memory; the files stay on disk."""
    store = hass.data.get(INDEX_KEY) or {}
    cutoff = (dt_util.now().date() - timedelta(days=3)).isoformat()
    for key in [k for k in store if k[2] < cutoff]:  # (slug, channel, day)
        if not store[key]["lock"].locked():
            store.pop(key, None)


# ------------------------------------------------------------- thumbnails


def _thumb_dir(hass, coordinator=None) -> Path:
    base = _media_dir(hass) / "thumbs"
    return base if coordinator is None else base / coordinator.slug


def _thumb_path(hass, coordinator, track: str, name: str) -> Path:
    return _thumb_dir(hass, coordinator) / f"{track}_{name}.jpg"


def _make_thumb(data: bytes, target: Path) -> bytes:
    """Shrink a full-size still and keep the small copy. Runs in the executor."""
    from PIL import Image

    image = Image.open(io.BytesIO(data)).convert("RGB")
    height = max(1, round(image.height * THUMB_WIDTH / image.width))
    image = image.resize((THUMB_WIDTH, height))
    out = io.BytesIO()
    image.save(out, "JPEG", quality=72)
    small = out.getvalue()
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_suffix(f".{uuid.uuid4().hex}.part")
    partial.write_bytes(small)
    partial.replace(target)
    return small


def _read_if_present(target: Path) -> bytes | None:
    return target.read_bytes() if target.exists() else None


def _list_names(folder: Path) -> set:
    """Runs in the executor."""
    if not folder.exists():
        return set()
    return {file.name for file in folder.glob("*.jpg")}


def _prune(folder: Path, pattern: str, keep_seconds: int) -> int:
    """Drop files older than the keep period. Runs in the executor."""
    removed = []
    if not folder.exists():
        return 0
    now = time.time()
    for file in folder.glob(pattern):
        try:
            if now - file.stat().st_mtime > keep_seconds:
                file.unlink()
                removed.append(file)
        except OSError:
            continue
    return len(removed)


async def _thumb(hass, coordinator, track: str, name: str, size: str) -> bytes:
    target = _thumb_path(hass, coordinator, track, name)
    cached = await hass.async_add_executor_job(_read_if_present, target)
    if cached is not None:
        return cached
    path = f"/picture/Streaming/tracks/{track}/?name={name}&size={size}"
    data = await coordinator.api.get_bytes(path)
    return await hass.async_add_executor_job(_make_thumb, data, target)


def async_start_prefetch(hass) -> None:
    """Keep the detection lists and thumbnails ready. Idempotent."""
    key = f"{DOMAIN}_thumb_prefetch"
    if hass.data.get(key):
        return
    state = {"busy": False, "pruned": 0.0}

    async def run() -> None:
        if state["busy"]:
            return
        state["busy"] = True
        made = []
        try:
            today = dt_util.now().date()
            days = (today, today - timedelta(days=1))
            for coordinator in async_coordinators(hass).values():
                if coordinator.camera_detections.direct_detections:
                    continue
                have = await hass.async_add_executor_job(
                    _list_names, _thumb_dir(hass, coordinator)
                )
                for day in days:
                    if _unsupported(hass, coordinator):
                        break
                    channels = [c.id for c in coordinator.api.channels if c.online]
                    for channel_id in channels:
                        try:
                            found = await _day_detections(
                                hass, coordinator, channel_id, day, max_age=0
                            )
                            _mark(hass, coordinator, True)
                        except DetectionsUnsupported:
                            _mark(hass, coordinator, False)
                            break
                        except Exception as err:
                            _LOGGER.debug(
                                "Detection pass: search failed ch %s: %r", channel_id, err
                            )
                            continue
                        last = {}
                        for item in list(found):
                            ref = item.get("picture")
                            if not ref:
                                continue
                            when = dt_util.parse_datetime(item["time"]).timestamp()
                            previous = last.get(item["kind"])
                            last[item["kind"]] = when
                            # One per visit, the same rule the card uses.
                            if previous is not None and when - previous < VISIT_GAP:
                                continue
                            track, name, size = ref.split("/")
                            if f"{track}_{name}.jpg" in have:
                                continue
                            if len(made) >= PREFETCH_MAX:
                                break
                            try:
                                await _thumb(hass, coordinator, track, name, size)
                                made.append(ref)
                            except Exception as err:
                                _LOGGER.debug("Detection pass: fetch failed %s: %r", ref, err)
                            await asyncio.sleep(0.1)
            _forget_old_days(hass)
            if time.time() - state["pruned"] > 86400:
                state["pruned"] = time.time()
                await hass.async_add_executor_job(
                    _prune, _thumb_dir(hass), "**/*.jpg", THUMB_KEEP_SECONDS
                )
                await hass.async_add_executor_job(
                    _prune, _media_dir(hass) / "index", "*.json", INDEX_KEEP_SECONDS
                )
            if made:
                _LOGGER.debug("Detection pass: made %s thumbnails", len(made))
        except Exception as err:
            _LOGGER.warning("Detection pass failed: %r", err)
        finally:
            state["busy"] = False
        if len(made) >= PREFETCH_MAX:
            # More to make: carry on shortly instead of waiting for the next pass.
            async_call_later(hass, 20, kick)

    @callback
    def kick(now=None) -> None:
        # A background task, so a long first pass never holds up start-up.
        hass.async_create_background_task(run(), f"{DOMAIN}_detection_pass")

    hass.data[key] = async_track_time_interval(hass, kick, PREFETCH_EVERY)
    async_call_later(hass, 120, kick)


# ------------------------------------------------------------------ views


class DetectionsView(_BaseView):
    """GET /api/hikvision_plus/{device_id}/{channel}/detections (start, end).

    The first request starts the background pass that keeps today's lists and
    thumbnails ready, so installs that never use detections never search.
    """

    url = "/api/hikvision_plus/{device_id}/{channel}/detections"
    name = "api:hikvision_plus:detections"

    @_handle_errors
    async def get(self, request, device_id, channel):
        hass = request.app["hass"]
        coordinator = _get_coordinator(hass, device_id)
        chan = _get_channel(coordinator, channel)
        start, end = _time_range(request)
        truncated = False
        camera = coordinator.camera_detections
        if camera.direct_detections:
            return self.json(
                {
                    "channel": chan.id,
                    "start": start.isoformat(),
                    "end": end.isoformat(),
                    "truncated": False,
                    "supported": camera.supports(chan.id),
                    "detections": camera.between(chan.id, start, end),
                }
            )
        async_start_prefetch(hass)
        if _unsupported(hass, coordinator):
            return self.json(
                {
                    "channel": chan.id,
                    "start": start.isoformat(),
                    "end": end.isoformat(),
                    "truncated": False,
                    "supported": False,
                    "detections": [],
                }
            )
        try:
            if _unsupported(hass, coordinator):
                found = []
            else:
                day = dt_util.as_local(start).date()
                day_start, day_end = _day_bounds(day)
                if dt_util.as_utc(end) <= day_end:
                    # Within one local day: answer from the kept list.
                    low = dt_util.as_utc(start).replace(microsecond=0).isoformat()
                    high = dt_util.as_utc(end).replace(microsecond=0).isoformat()
                    items = await _day_detections(hass, coordinator, chan.id, day)
                    found = [i for i in items if low <= i["time"] <= high]
                else:
                    found, truncated = await _search(coordinator, chan.id, start, end)
                _mark(hass, coordinator, True)
        except DetectionsUnsupported:
            _mark(hass, coordinator, False)
            return self.json(
                {
                    "channel": chan.id,
                    "start": start.isoformat(),
                    "end": end.isoformat(),
                    "truncated": False,
                    "supported": False,
                    "detections": [],
                }
            )
        except Exception as err:
            _LOGGER.warning("Detection search failed for channel %s: %r", chan.id, err)
            raise
        return self.json(
            {
                "channel": chan.id,
                "start": start.isoformat(),
                "end": end.isoformat(),
                "truncated": truncated,
                "supported": True,
                "detections": found,
            }
        )


class DetectionPictureView(_BaseView):
    """GET .../{channel}/detection_picture/{track}/{name}/{size}.jpg

    The full-size snapshot the NVR saved for one detection. Everything is in
    the path so the card can sign it (auth/sign_path) and use it as an image.
    """

    url = (
        "/api/hikvision_plus/{device_id}/{channel}"
        "/detection_picture/{track}/{name}/{size}.jpg"
    )
    name = "api:hikvision_plus:detection_picture"

    @_handle_errors
    async def get(self, request, device_id, channel, track, name, size):
        coordinator = _get_coordinator(request.app["hass"], device_id)
        chan = _get_channel(coordinator, channel)
        if not _valid_ref(track, name, size):
            raise web.HTTPBadRequest(reason="bad picture reference")
        if track == "0" and size == "0":
            data = await coordinator.camera_detections.async_picture(chan.id, name)
            if data is None:
                raise web.HTTPNotFound(reason="camera detection picture not found")
        else:
            path = f"/picture/Streaming/tracks/{track}/?name={name}&size={size}"
            try:
                data = await coordinator.api.get_bytes(path)
            except Exception as err:
                _LOGGER.warning("Detection picture failed (%s): %r", track, err)
                raise
        return web.Response(
            body=data,
            content_type="image/jpeg",
            headers={"Cache-Control": "private, max-age=86400"},
        )


class DetectionThumbView(_BaseView):
    """GET .../{channel}/detection_thumb/{track}/{name}/{size}.jpg

    The small cached copy of a detection snapshot (made on first request, or
    ahead of time by the background pass).
    """

    url = (
        "/api/hikvision_plus/{device_id}/{channel}"
        "/detection_thumb/{track}/{name}/{size}.jpg"
    )
    name = "api:hikvision_plus:detection_thumb"

    @_handle_errors
    async def get(self, request, device_id, channel, track, name, size):
        hass = request.app["hass"]
        coordinator = _get_coordinator(hass, device_id)
        chan = _get_channel(coordinator, channel)
        if not _valid_ref(track, name, size):
            raise web.HTTPBadRequest(reason="bad picture reference")
        try:
            if track == "0" and size == "0":
                picture = await coordinator.camera_detections.async_picture(chan.id, name)
                if picture is None:
                    raise web.HTTPNotFound(reason="camera detection picture not found")
                target = _thumb_path(hass, coordinator, track, name)
                data = await hass.async_add_executor_job(_read_if_present, target)
                if data is None:
                    data = await hass.async_add_executor_job(_make_thumb, picture, target)
            else:
                data = await _thumb(hass, coordinator, track, name, size)
        except Exception as err:
            _LOGGER.warning("Detection thumbnail failed (%s): %r", track, err)
            raise
        return web.Response(
            body=data,
            content_type="image/jpeg",
            headers={"Cache-Control": "private, max-age=604800"},
        )
