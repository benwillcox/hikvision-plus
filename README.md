# Hikvision Plus

**Your Hikvision recorder in Home Assistant.** Live view, playback from the
NVR's disks, person and vehicle detections from compatible cameras or
recorders, and PTZ controls. Added from the UI, no YAML.

[![Validate](https://github.com/benwillcox/hikvision-plus/actions/workflows/validate.yml/badge.svg)](https://github.com/benwillcox/hikvision-plus/actions/workflows/validate.yml)
[![Release](https://img.shields.io/github/v/release/benwillcox/hikvision-plus?sort=semver)](https://github.com/benwillcox/hikvision-plus/releases)
[![HACS: custom](https://img.shields.io/badge/HACS-custom-41BDF5.svg)](https://hacs.xyz/)

<p align="center"><img src="https://raw.githubusercontent.com/benwillcox/hikvision-plus-card/main/docs/wall.jpg" alt="Hikvision Plus Card with simulated cameras and detections"><br><sub><a href="https://github.com/benwillcox/hikvision-plus-card">Hikvision Plus Card</a> preview using simulated cameras and detections.</sub></p>

> Not affiliated with or endorsed by Hikvision. "Hikvision" is their trademark. Use at your own risk.

- **Every camera as a Home Assistant camera**, with live view in the app, on the web and on a Chromecast.
- **Playback from the NVR itself.** Scrub a day, play any moment, save a clip. No second copy of your footage.
- **Person and vehicle detections** from a compatible recorder or directly from AcuSense cameras, with photos when available.
- **PTZ tap-to-aim** and your named presets.
- **Recorder health:** disks, free space, uptime, and which cameras are online.

> **Want the wall in the picture?** Add the
> **[Hikvision Plus Card](https://github.com/benwillcox/hikvision-plus-card)**.
> This integration is the recorder side; the card is the wall.

A fork of [Ultimate Hikvision NVR](https://github.com/deekay2153/ultimate-hikvision-nvr)
by deekay2153, itself based on [hikvision-nvr-ha](https://github.com/techmarkai/hikvision-nvr-ha)
by techmarkai. See [Acknowledgements](#acknowledgements). Hikvision Plus uses a
different domain (`hikvision_plus`) and does not replace or migrate the
original in place.

## What you get

| | |
|---|---|
| **Live view** | One `camera` entity per channel, RTSP → HLS through Home Assistant's own stream engine. Works in the app, on the web, on Chromecast. |
| **Playback** | Scrub a day of recordings on a timeline and play any moment, straight from the NVR's disks. No local copy, no re-recording. |
| **Media browser** | Recordings appear under **Media → Hikvision Plus → camera → day**. |
| **Events** | Motion, line crossing, intrusion, tamper, video loss, face detection and more — pushed over ISAPI's alert stream, not polled. The integration asks the NVR which events each channel actually supports and creates exactly those, so nothing dead appears and nothing real is missed. |
| **NVR health** | Uptime, CPU, memory, per-disk usage, free space and health, online channel count, plus disk / network / illegal-login / recording-failure sensors. |
| **Camera health** | A connectivity sensor per channel, from the NVR's own per-channel probe — truer than an ICMP ping, and it works even when the cameras sit on the NVR's PoE subnet. |
| **REST API** | `/api/hikvision_plus/…` for third-party mobile apps, using ordinary Home Assistant tokens. |
| **Detections** | Person and vehicle detections per channel and day, with thumbnails when available, for timelines (`/api/hikvision_plus/{device}/{channel}/detections`). |
| **Services** | Search recordings, export a clip to MP4, PTZ move / aim / presets, enable notifications, reboot. |

## AcuSense camera detections without an AcuSense NVR

Hikvision Plus can receive person and vehicle alerts **directly from compatible
AcuSense cameras**, even when the NVR cannot provide those classifications
through its own smart search. The camera's alerts can appear on the timeline
and in the detection list; a JPEG attached to an alert can be saved and shown
alongside it.

**An NVR is still required.** The integration uses it to discover channels,
provide live streams and play recordings. Camera-only installations without an
NVR are not supported.

To use direct detections:

1. Configure human and/or vehicle smart events on the cameras so that their
   ISAPI alert streams report the classifications.
2. Add the NVR to Hikvision Plus, then open its **Configure** options.
3. Enable **Read detections directly from cameras** and enter a shared camera
   username and password. This option applies to all channels and is on by
   default.
4. Ensure Home Assistant can reach the camera IP addresses reported by the NVR
   on HTTP port 80. Cameras isolated on an NVR's PoE network may not be
   directly reachable from Home Assistant.

Direct detections are collected only while the integration is connected; missed
alerts cannot be recovered. The integration keeps alerts and any attached
photos for 30 days. Photos are available only when the camera sends a JPEG with
the alert. Direct camera detections replace NVR smart-search results rather
than combining with them; turn the option off to use NVR search instead.

**Read previews directly from cameras** is a separate, global option, also on
by default. It applies to card previews, camera entity images, and alert
snapshots. Sub-stream previews request 640 × 360; main-stream requests use the
camera's native snapshot size. If direct access fails, the NVR snapshot is used.
The actual dimensions depend on the device.

The direct-detection approach has been tested with a DS-7616NI-I2/16P running
V4.61.030 build 240123 and DS-2CD2386G2-ISU/SL cameras. Other models and
firmware may report events differently and have not necessarily been tested.

## What Hikvision Plus changes

- Reads classified detections and optional event photos directly from cameras.
- Adds the option to fetch widescreen camera previews directly.
- Uses the `hikvision_plus` domain and works with the separately renamed
  Hikvision Plus Card.

## Features inherited from Ultimate Hikvision NVR

| | |
|---|---|
| **Recordings in the right time zone** | Hikvision search and playback times are the recorder's own clock time, even with a trailing `Z`. The earlier hikvision-nvr-ha 1.0.0 read them as UTC; Home Assistant's time zone is used, or set *Recorder time zone*. |
| **Works on Home Assistant 2026.10+** | On 2026.10 the original's camera entities failed to load ([issue 2](https://github.com/techmarkai/hikvision-nvr-ha/issues/2)); the fork drops the `via_device` link that triggered it, so cameras are no longer grouped under the recorder. |
| **Person / vehicle detections** | Compatible recorder smart search, with a cached index and thumbnails. |
| **PTZ tap-to-aim and presets** | `ptz_aim` points the camera at a spot in its picture or zooms in to a box; `ptz_presets` lists named presets and never offers the command numbers (94 is *Remote reboot*). |
| **Smoother replays on iPhone / iPad** | One playback stream per viewer: a clip you leave is stopped at once instead of idling and competing with the next. |
| **Events are opt-in** | The alert stream is one long-lived connection to the recorder; it only opens when you choose events. |
| **No sidebar panel, no injected script** | The card is a dashboard resource. The injected copy never registered in Firefox. |


Ultimate Hikvision NVR was tested on a 10-channel Hikvision NVR with a
dual-lens PTZ, H.265 main streams and H.264 sub streams, on Home Assistant
2026.11; hikvision-nvr-ha was developed on a DS-7608NI-K2/8P, firmware
V4.40.015. Capabilities are read from the device rather than assumed, so other
ISAPI models work to the extent their firmware exposes the same surfaces.
Reports from other models are welcome.

## Install

### HACS (recommended)

1. HACS → ⋮ → **Custom repositories** → add `https://github.com/benwillcox/hikvision-plus`,
   category **Integration**.
2. Install **Hikvision Plus**, then restart Home Assistant.
3. **Settings → Devices & Services → Add Integration → Hikvision Plus**.

Existing installations of the original integration are not migrated automatically.
Back up Home Assistant before changing an existing setup. Configuration, entity
IDs, dashboard resources, automations, saved detections and photos may need a
separate migration; do not remove the old integration or its data until that
migration has been planned and verified.

### Manual

Copy `custom_components/hikvision_plus/` into your `config/custom_components/`
directory and restart Home Assistant.

### The camera wall

For the wall in the screenshot (live tiles, person / vehicle timeline,
detections list, PTZ joystick), install the
[Hikvision Plus Card](https://github.com/benwillcox/hikvision-plus-card)
from HACS (category **Dashboard**) and add `type: custom:hikvision-plus-card`.
It finds this integration's recorder and cameras by itself.

### The built-in card (basic)

Nothing to do. The integration ships its own, simpler card and adds it to the dashboard
resources on startup, so it is available on any dashboard:

Add it from **Add card → Hikvision Plus Basic** and pick everything from dropdowns — the
NVR, which cameras to show, whether it opens on live or history, live quality
and the grid width. No YAML, no entity ids to look up.

The equivalent YAML, if you prefer it:

```yaml
type: custom:hikvision-plus-basic-card
device: DS-7608NI-…      # optional, defaults to the first NVR
channels: [1, 2, 4]      # optional, defaults to all
default_mode: live       # or: playback
live_stream: 1           # 1 = main, 2 = sub
columns: 4
```

In **History**, the **Clip** dropdown sets how much video a click on the timeline
plays — and therefore how much **Download** saves, so the two never disagree.

The timeline zooms: **scroll** on it (or **pinch** on a touchscreen) to zoom
around the pointer. Once zoomed, move around with the **◀ ▶** buttons, by
**dragging**, or with the arrow keys; **Whole day** goes back out. Tick labels
get finer as you zoom in. All of it works on the day already loaded, so zooming
never waits on the NVR.

If the card does not appear right after an update, hard-refresh the browser
(Ctrl-Shift-R) — the frontend caches by version.

## Setup

| Field | Notes |
|---|---|
| Host | IP or hostname of the **NVR** (not a camera). |
| Username / password | A device account. Operator is enough; admin is only needed for `reboot`. |
| HTTP port | 80 by default, 443 with HTTPS. |
| RTSP port | 554 by default. |

On the NVR, make sure **Hikvision-CGI / ISAPI** is enabled
(*Configuration → System → Security → Authentication*) and that the account is
not locked out from earlier failed logins.

## Options

**Settings → Devices & Services → Hikvision Plus → Configure**

- **Channels to expose** — hide unused channels.
- **Events to expose** — which detections become binary sensors. Only what your
  device actually reports is offered, and unticking one removes its entities
  rather than leaving them behind. A capable NVR reports far more than most
  people want.
- **Live view stream** — main (full resolution) or sub (light, starts faster).
- **Snapshot stream** — sub stream keeps thumbnails cheap on large systems.
- **Recorder time zone** — leave empty when the recorder's clock is set to the
  same time zone as Home Assistant; otherwise its IANA name, e.g. `Europe/London`.
- **Read detections directly from cameras** and **Read previews directly from
  cameras** — separate global settings, both on by default. Enter the shared
  camera username and password; Home Assistant must be able to reach the
  NVR-reported camera IP addresses on HTTP port 80. Leave the password blank
  when changing other options to retain it. If credentials are missing, direct
  access is unavailable and an error is logged.
  Camera detections are kept for 30 days and do not include NVR search results.
  Only alerts received while connected are available; this cannot backfill past
  detections. When the camera sends a JPEG with an alert, it is saved in Home
  Assistant's private storage for the same 30 days and appears in the card's
  photo list. Earlier alerts and alerts without a JPEG have no photo.
  Disk usage depends on the number and size of camera images.
  Direct sub-stream previews request 640 × 360 JPEGs; main-stream previews use
  the camera's native snapshot size. If unavailable, the NVR snapshot is used
  and a warning is logged. Turn either setting off to use the NVR instead.
- **Alert text-to-speech engine** — optionally select a Home Assistant TTS
  entity, such as [Piper](https://www.home-assistant.io/integrations/piper/), for
  all camera announcements on this recorder. Leave it empty for Home Assistant
  Cloud TTS, the existing default. Install and configure Piper separately before
  selecting it; clearing the selection restores Cloud TTS.
- **Use 44.1 kHz announcement audio** — opt in if Google Cast speakers cut off
  the start of announcements. This requests 44,100 Hz for every speaker using
  the selected TTS entity; it does not affect the default Cloud TTS action.
  Home Assistant may transcode the audio, which can add processing time.
- Configure optional phone alerts in the companion card; see below.

## Camera alerts

Hikvision Plus can send opt-in notifications without the dashboard being open.
An administrator can open the **camera alert settings** cog in Hikvision Plus
Card and configure each camera separately. The first save replaces any old
alert groups with these camera settings. Each camera on that recorder can have
its own:

- Companion App phones and motion, line-crossing or intrusion events;
- an Android notification channel, whose sound can be configured in Android's
  notification settings after the channel is created by a notification;
- snapshot, minimum time between alerts per camera (default five minutes),
  dark-only restriction, and a camera, dashboard, or live-card tap destination;
- optional TTS speaker announcements and suppression after selected
  cameras have alerted.

The recorder must send the chosen events to Home Assistant; see
[Motion sensors staying off](#motion-sensors-staying-off). The alert groups
open the recorder's event stream even when no event sensors are exposed. A
camera or recorder must support and report the chosen event type. Direct
classified-camera detections also trigger alerts when enabled and reachable.
Events without a camera channel are logged and skipped rather than attributed
to the wrong camera.
Cooldowns reset when the integration reloads or Home Assistant restarts.

To open an alert in Hikvision Plus Card, choose **Hikvision Plus Card (live)**
under **Notification tap opens** while viewing the dashboard containing the
card. The editor saves that dashboard's path and displays the destination.
To change it, open the editor on the desired dashboard and choose **Use this
dashboard instead**. The card selects the triggering camera in live view. It
must include that camera in its configured and exposed channels; otherwise it
keeps its current selection. Existing card alerts need to be saved again to
capture the dashboard. The camera and dashboard tap options retain their
previous behaviour.

The camera suppression window starts after a notification is accepted for
delivery to at least one selected phone; it resets on integration reload.
Snapshots are taken after the event, not necessarily at the event instant.
When direct previews are enabled and available, alerts use the camera's
640 × 360 preview; otherwise they use the recorder's substream snapshot, with
the recorder's normal fallback if that stream fails. A notification title
includes Person or Vehicle when the event supplies that classification, or
when a matching direct-camera event arrives in time. When classification is
unavailable or ambiguous, the title uses the event type instead. Leave the
notification channel blank to retain the default `CCTV <camera name>` channel.
Speaker announcements say person or vehicle when classified, and otherwise
retain the generic motion announcement.
Snapshot retrieval and classification run concurrently. Once classified, each
speaker is requested independently; each phone is notified independently as soon
as the snapshot (if enabled) is ready. A slow destination does not delay others.
The phone must be able to reach Home Assistant to load the image. Alert images
are stored under the local media directory in `hikvision_plus/alerts`, served
through authenticated media URLs, and removed after seven days by a daily
cleanup. If a snapshot cannot be obtained or local media is unavailable, the
notification is sent without an image and a warning is logged. A failed phone
notification or announcement is logged without preventing the other recipients.
Dark-only requires `sun.sun` and suppresses alerts while it is unavailable;
speaker announcements require the selected TTS entity, or Home Assistant Cloud
TTS when no entity is selected. An unavailable selected engine is logged; it
does not fall back to the cloud. Mobile delivery depends on the Companion App
and its notification settings.
Android notifications request high-priority delivery (`ttl: 0` and
`priority: high`), matching the original blueprint. This does not guarantee immediate
delivery: snapshot retrieval can take time, and direct detections or matching
their classification may add a two-second wait. It does not override Do Not
Disturb or notification channel settings.

Nothing is ticked under **Events to expose** at first: playback, the timeline
and its person / vehicle markers need no events, and each event sensor keeps a
connection to the recorder open.

## Documentation

- [docs/API.md](docs/API.md) — the REST API, endpoint by endpoint, with examples.
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — how it is built, verified device
  behaviour, operations and troubleshooting.
- [CHANGELOG.md](CHANGELOG.md) — Hikvision Plus releases and preserved upstream
  release history.

## A note on H.265

If your channels record in H.265/HEVC, playback works in Safari, iOS and most
Android devices, but desktop Chrome and Firefox cannot decode HEVC in HLS. Set
the recording or sub-stream codec to **H.264** on the NVR for universal
playback, or put go2rtc in front to transcode. `export_recording` produces a
plain MP4 that plays everywhere either way.

**H.265+ (Hikvision "SmartCodec") freezes live video in Firefox** a few seconds
in, while Chrome, Edge and Safari carry on. If a camera's live picture freezes
in Firefox only, turn **H.265+** off for that camera's stream on the recorder
(plain H.265 is fine). It costs some disk: SmartCodec saves roughly 30-50 %.

## Motion sensors staying off

First, choose the events you want under **Configure → Events to expose**: none
are chosen at first.

A Hikvision trigger can record, notify, both, or neither — and "record only" is
a common factory default. A channel set that way fills the disk with motion
clips while Home Assistant never hears a thing, because only *Notify
Surveillance Center* pushes an event to the alert stream this integration
listens on.

Check with the service, which reports what it changed:

```yaml
action: hikvision_plus.enable_notifications
response_variable: result      # {"changed": ["VMD-1", ...], "count": 8}
```

It only ever adds the notification; recording and every other linkage is left
exactly as it was. Narrow it with `event_type:` and `channel:` if you want.

## Branding

The mark in `brand/` is original artwork for this project, not the Hikvision
logo — that is Hikvision's trademark and not ours to redistribute. "Hikvision"
appears here only to say which hardware this integration talks to.

The icon on **Settings → Devices & Services** comes from
`custom_components/hikvision_plus/brand/`. Home Assistant serves brand images
straight from any integration that has a `brand` directory, so nothing needs to
be published anywhere for it to appear. Only `icon.png` is required — Home
Assistant falls back through it for the `@2x` and dark variants.

To use your own artwork, edit `brand/icon.svg` and run `python brand/render.py`,
or drop your own PNGs into `custom_components/hikvision_plus/brand/`.

Submitting to [home-assistant/brands](https://github.com/home-assistant/brands)
is therefore optional; it would only matter if this integration were ever
accepted into Home Assistant core. Assets and instructions for that are in
[`brand/home-assistant-brands/`](brand/home-assistant-brands/README.md).

## Contributing

Pull requests are welcome — see [CONTRIBUTING.md](CONTRIBUTING.md) for the
checks CI runs and the one structural rule (`isapi.py` never imports Home
Assistant). Report anything exploitable through
[SECURITY.md](SECURITY.md) rather than a public issue.

## Acknowledgements

Thanks to [deekay2153](https://github.com/deekay2153/ultimate-hikvision-nvr)
for Ultimate Hikvision NVR, which this integration builds on, and to
[techmarkai](https://github.com/techmarkai/hikvision-nvr-ha) for the original
Hikvision NVR integration. Their copyright and licence notices are preserved in
[LICENSE](LICENSE).

This project is not affiliated with or endorsed by Hikvision.

## Licence

MIT — see [LICENSE](LICENSE).
