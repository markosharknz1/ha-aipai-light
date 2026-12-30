<p align="center"><img src="assets/icon.png" width="128" alt="AIPAI Aquarium Light (unofficial)"></p>

# AIPAI Aquarium Light for Home Assistant

An unofficial Home Assistant custom integration for AIPAI-branded WiFi aquarium
LED controllers (sold under names including A8-SE8, A8SE Blue/Max, A8 PRO
Blue/Max, and A7 III). Built by
reverse-engineering the official AIPAI Android app, since that app is unreliable
and has no official local or cloud API.

**Not affiliated with, endorsed by, or supported by the manufacturer or the
AIPAI app developers.** Use at your own risk — see [Security](#security) below.

> This is the public install repo. Development happens in a separate private
> repository; only the integration itself is published here.

## Features

- One HA device per light, with a `number` control (0–100 %) per spectral
  channel — count and labels auto-detected from the light's model. (Channels are
  `number`, not `light`, so a fixture never floods the "Lights" summary.)
- A master **Power** switch and a **Control mode** select (Manual vs Scheduled).
- **The Reef Light card** (`type: custom:aipai-reef-card`) — the main UI, served
  and auto-registered by the integration (no token, no manual resource):
  - **Schedule designer** — the day is a set of **time points**, each carrying a
    level for *every* channel (white-heavy mornings, blue-heavy evenings). Drag
    points to re-time, tap to add; sunrise/sunset are implicit.
  - **Preview, then save** — edits show on the lights immediately; nothing is
    permanent until **Save settings**, and **Discard** reverts.
  - **Three blank preset slots** — tapping one *views* it; Apply/Edit/Delete are
    explicit buttons. **Import / Export** shareable, label-keyed configs.
  - **Night light** (simulated moonlight, works on every model), each light's
    current status, and one-tap **quick actions**: night feed, maintenance,
    viewing, storm.
- **Local control** — optional, per light: talk to the light on your LAN with
  no vendor cloud in the path.
- **Night feeding**, **scenes**, **lightning storms** and a **timed lights-off**,
  which always hand the light back to what it was doing.
- **Moon sync** (the night light follows the real moon) and an **acclimation
  ramp** for new corals.
- **Dropout alerts**, an uptime sensor, and a warning when something other than
  Home Assistant changes a light's schedule.
- **Automatic, DST-aware clock sync** (on connect + every 6 h) — the schedule
  stays on the right local time without ever opening the vendor app.
- Add as many lights as you own, each as its own config entry.

Details for all of these are under [Beyond the schedule](#beyond-the-schedule).

## Install

**Via HACS** (custom repository):

1. HACS → ⋮ (top right) → **Custom repositories**.
2. Repository: `https://github.com/markosharknz1/ha-aipai-light`,
   Type: **Integration** → **Add**.
3. Find **AIPAI Aquarium Light**, **Download**, then **restart** Home Assistant.

**Or manually:** copy `custom_components/aipai_light` into your
`config/custom_components/`, restart, then **Settings → Devices & Services → Add
Integration → "AIPAI Aquarium Light"**.

Then add each light: enter its serial (from the AIPAI app's device list, or the
unit itself) and keep the default **Light (verified)** type.

### Add the card

Any dashboard → **Edit** → **＋ Add card** → search **AIPAI Reef Light**. Or add
it manually:

```yaml
type: custom:aipai-reef-card
name: Display tank          # optional
# serials: ["12345678"]     # optional; omit = every light HA knows about
```

Editing the card previews **live on the real lights** and stays until you press
**Save settings** or **Discard** — it's not a sandbox.

## Beyond the schedule

Everything below is per light. The switches, buttons and sensors are on the
light's device page; the settings are under **Settings → Devices & Services →
AIPAI Aquarium Light → Configure** on that light.

### Local control (no cloud)

Turn on **Local control** under Configure and Home Assistant talks to the light
directly over your LAN instead of through the vendor's cloud broker. The light
is found by scanning your network for its serial, and its address is remembered
so later startups skip the scan. If it can't be found, the integration falls
back to the cloud and says so in the log. (The light's own firmware still keeps
its connection to the vendor cloud; blocking that is a job for your firewall.)

### Night light and moon sync

- **Night light** (the NIGHT LIGHT button on the card, or the `set_night_light`
  service) — a low level on the channels you pick, across an overnight window
  that can wrap midnight. It is written into the ordinary schedule, so it works
  on every model, including the A7-S line that has no moonlight timer of its
  own. Editing the day schedule keeps it.
- **Moon sync** switch — the night light follows the real lunar cycle. Full moon
  runs at the level you set for the night light; new moon runs at the
  **new-moon floor** from Configure (default 0 %); in between it is scaled
  smoothly. Recomputed every night. The **Moonlight tonight** sensor shows
  tonight's level, with the phase and illumination as attributes.
- **Moon card** — a small lunar widget:

  ```yaml
  type: custom:aipai-moon-card
  # serial: "12345678"      # optional; omit = the first light
  # name: Display moon      # optional heading
  ```

### Night feeding, scenes, storms and lights-off

These each take the light away from its normal behaviour for a while and then
give it back.

| What | How | What it does |
| --- | --- | --- |
| **Night feeding** | switch, or `night_feeding` service | Only the red channel(s), dim, so you can see the tank without waking it. Level and channels are set under Configure. |
| **Maintenance light** | button, or `scene` service | Every channel at 100 %. |
| **Viewing / photo** | button, or `scene` service | A bright, balanced look for viewing and phone photos. |
| **End scene** | button, or `scene` with `scene: end` | Hands the light back from a scene now. |
| **Lightning storm** | button, or `storm` service | Flickers the white and blue channels over the current look for 20 seconds (or the `duration` you give). |
| **Lights off (timer)** | `lights_off` service (`minutes:` or `until: "07:00"`), `cancel_lights_off` | Dark until the time is up. |

Scenes hand the light back by themselves after **Scene auto-return** minutes
(Configure; default 30, 0 = stay until you change it), so a forgotten
maintenance light can't run all night.

**One thing has the light at a time**, and whatever you stack or swap, it ends
up back where it started — on its schedule, or at the manual levels it was
holding:

- Night feeding, a scene and a storm replace one another; the latest wins.
- A timed lights-off sits underneath them. Feed or view the tank during a
  lights-off and it goes dark again afterwards until the timer ends.
- Picking a **Control mode**, applying a preset or saving from the schedule
  designer ends any of them — your choice is what the light does next.
- All of it survives a Home Assistant restart.

The **Controlled by** sensor says which one it is right now: Schedule, Manual,
Night feeding, Scene, Lightning storm or Lights off. Its attributes give the
scene, what the light returns to, and when a scene or lights-off ends.

The reef card shows the same thing on each light's line and has a row of quick
actions — NIGHT FEED, MAINTENANCE, VIEWING, STORM — that act on every light on
the card. The highlighted one is showing; tap it again to end it. Hide the row
with `quick_actions: false` (or the card editor).

A storm when it storms outside:

```yaml
automation:
  - alias: Tank storm with the weather
    triggers:
      - trigger: state
        entity_id: weather.home
        to: lightning
    actions:
      - action: aipai_light.storm
        data:
          duration: 30      # seconds; omit serial = every light
```

### Acclimation ramp

For new corals or a new tank. Turn the **Acclimation** switch on and the whole
schedule is dimmed to the **start level**, then climbs a little every night
until it is back at 100 % after the configured number of **weeks** (Configure;
default 40 % over 4 weeks). It then turns itself off. Turning it off early
returns straight to the full schedule. The **Acclimation level** sensor shows
where it is up to.

### Keeping watch

- **Connectivity** sensor — off when the light stops answering. After it has
  been gone for the **dropout alert delay** (Configure; default 120 seconds, so
  a WiFi blip stays quiet) you get a notification and an `aipai_light_dropout`
  event; `aipai_light_reconnected` fires when it is back, and its clock is
  re-synced in case it lost power.
- **Reliability (24h uptime)** sensor — uptime over the last 24 hours, with the
  7-day figure, outage count and longest outage as attributes.
- **Schedule out of sync** sensor — Home Assistant remembers the schedule it
  last wrote and compares it with what the light reports. If they stop
  matching you get a notification, an `aipai_light_schedule_drift` event, and a
  warning on the light's row of the card. **Re-apply schedule** puts Home
  Assistant's schedule back; **Keep light's schedule** accepts what is on the
  light. The usual cause is the vendor app saving its own copy — use one
  controller per light, and close the vendor app on lights Home Assistant runs.

### Services for automations

Each takes `serial` as one serial, a list, or nothing for every light.

| Service | Fields |
| --- | --- |
| `aipai_light.night_feeding` | `enable` |
| `aipai_light.scene` | `scene` (`maintenance`, `viewing`, `end`), optional `minutes` |
| `aipai_light.storm` | optional `duration` (seconds) |
| `aipai_light.lights_off` | `minutes` or `until` (`"HH:MM"`) |
| `aipai_light.cancel_lights_off` | — |
| `aipai_light.moon_sync` | `enable` |
| `aipai_light.set_night_light` | `start`, `end`, `level`, `channels`, `enable` |
| `aipai_light.reapply_schedule` | — |
| `aipai_light.accept_schedule` | — |

## Supported hardware

Channel layouts for the whole A7/A8 family are applied automatically from the
model each light reports (A8-SE8, A8-PRO5/6, A8-SEB/PROB, A8-SE/S, A8-HP, A8-X,
A7-S, A7-P, A7-P4, A46-P, …). Unknown models fall back to a channel count derived
from the light's own state. **The A8-SE8 and A7S III have been verified on real
hardware;** other mappings are transcribed from the app — please report back.

> **A7S III — knobs must be to the LEFT.** The A7S III has two physical knobs
> (**Bright** and **Colour**). They must both be turned **fully to the left**
> (minimum) for WiFi/automation control to work — otherwise the knobs override
> the schedule and the integration can't drive the light.

The config flow can also add **experimental, unverified** support for the
non-light AIPAI devices (pumps, doser, skimmer, ATO, chiller, …); only "Light"
is hardware-verified.

## License

MIT — see [LICENSE](LICENSE). Provided as-is with no warranty; you are
responsible for how you use it with your own hardware.
