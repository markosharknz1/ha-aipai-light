"""Per-light state hub: owns the MQTT connection and shared entity state."""
from __future__ import annotations

import logging
import time
from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.event import (
    async_track_point_in_time,
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.util import dt as dt_util

from .const import (
    DEFAULT_LABELS,
    DOMAIN,
    SCENE_MAINTENANCE,
    SCENE_VIEWING,
    OWNER_LIGHTS_OFF,
    OWNER_MANUAL,
    OWNER_NIGHT_FEED,
    OWNER_SCENE,
    OWNER_SCHEDULE,
    OWNER_STORM,
)
from .mqtt_client import AipaiMqttClient
from .protocol import LightState, build_saveconfig, cmd_to_pct, parse_readconfig, pct_to_cmd

_LOGGER = logging.getLogger(__name__)

POLL_INTERVAL = 45              # default seconds between readconfig polls
CLOCK_CHECK_INTERVAL = 3600    # check the UTC offset this often (catches DST fast)
CLOCK_RESYNC_INTERVAL = 6 * 3600  # force a clock re-sync at least this often (drift)
# Schedule-drift detection: ignore readbacks this soon after one of our own
# writes (a reply already in flight still shows the old schedule), and only
# flag a mismatch seen on this many readbacks in a row.
DRIFT_SETTLE = 30
DRIFT_READS = 2


class AipaiLightHub:
    """Holds live state for one AIPAI light and fans out updates to entities."""

    def __init__(
        self, hass: HomeAssistant, serial: str, model_hint: str | None = None,
        poll_interval: int = POLL_INTERVAL, name: str | None = None,
        local_ip: str | None = None, dropout_debounce: int = 120,
    ) -> None:
        self.hass = hass
        self.serial = serial
        # Friendly device name (from the config flow). The user can still rename
        # the device in the HA UI afterwards - that override wins in the registry.
        self.name = (name or "").strip() or f"AIPAI Light {serial}"
        self._poll_interval = max(10, int(poll_interval))
        self._connected = False
        self._last_reply = 0.0  # monotonic time of the last device reply
        self.last_seen = None            # wall-clock (UTC) of the last device reply
        self._was_available: bool | None = None  # for dropout edge detection
        self._dropout_active = False     # a dropout notification is outstanding
        # Reliability tracking + alert debounce (don't cry wolf on a brief blip).
        from .dropout_tracker import DropoutTracker

        self.dropouts = DropoutTracker()
        self._dropout_debounce = max(0, int(dropout_debounce))  # seconds
        self._dropout_timer = None       # pending debounced-announce handle
        self._poll_unsub = None
        self._clock_unsub = None
        self._last_offset: float | None = None   # UTC offset at the last clock sync
        self._last_clock_sync = 0.0              # monotonic time of the last sync
        self._resync_on_state = False            # re-sync clock on next state after a reconnect
        self.last_ack: dict[str, Any] | None = None  # last saveconfig/clock/moon ack

        # Best-effort defaults until the first readconfig arrives.
        self.state = LightState(
            roads=8, roads_real=8, labels=list(DEFAULT_LABELS),
            road_val_pct=[0] * 8, road_data=[",".join(["0"] * 24)] * 8,
            model=model_hint,
        )
        self.has_state = False
        self.moon: dict[str, Any] = {}
        # Live channel values in command scale (0..1023), indexed by channel.
        self.channels: list[int] = [0] * self.state.roads
        # Remembered non-zero levels so the master switch can restore them.
        self._restore: list[int] = [pct_to_cmd(50)] * self.state.roads

        self._entities: list[Any] = []
        # Schedule layers: the daytime curves (from the editor) and the night
        # light config, kept apart so every save rebuilds device = day + night.
        self.day_curves: list[list[int]] | None = None
        self.night_config: dict[str, Any] | None = None
        self._night_store = None
        # Acclimation ramp: {"started": iso-date, "start_pct": int, "weeks": int}
        # or None. Scales the whole composed schedule, climbing to 100% daily.
        self.acclim: dict[str, Any] | None = None
        self._daily_unsub = None          # shared 00:05 tick (acclimation + moon sync)
        # Moon sync: scale the simulated night light by tonight's lunar illumination.
        self.moon_sync = False
        self.moon_floor = 0               # new-moon level % (floor under the ramp)
        # Override arbiter (see "override arbiter" below). One look on top
        # (night feeding / scene / storm), a timed lights-off underneath, and the
        # base - what the light was doing before any of them - to return to.
        self._look: str | None = None
        self._scene: str | None = None    # which scene, when the look is a scene
        self.scene_until = None           # when the scene hands the light back, or None
        self._scene_unsub = None
        self._scene_store = None
        self._base: tuple[str, list[int]] | None = None   # (mode, manual levels %)
        self._restore_deferred = False    # base restore waiting for first state
        self._republish_pending = False   # schedule write waiting for the base
        self._off_store = None
        self._off_unsub = None
        self.off_until = None             # timed lights-off deadline, or None
        # Schedule-drift detection (see "schedule drift" below).
        self._expected_rows: list[list[int]] | None = None  # curves HA last wrote
        self._last_write = 0.0            # monotonic time of our last saveconfig
        self._drift_reads = 0             # mismatched readbacks in a row
        self.schedule_drift = False       # the light's schedule isn't what HA wrote
        self.drift_since = None
        self._nf_store = None
        # Transport: local HTTP (cloud-free) when an IP is supplied, else the
        # vendor cloud broker. Both feed the same on_message/on_connection_change.
        self.local = bool(local_ip)
        if local_ip:
            from .local_client import AipaiLocalClient

            self.client = AipaiLocalClient(
                hass, serial, local_ip,
                on_message=self._handle_message,
                on_connection_change=self._handle_connection_change,
                on_ip_changed=self._persist_ip,
            )
        else:
            self.client = AipaiMqttClient(
                serial,
                on_message=self._handle_message,
                on_connection_change=self._handle_connection_change,
            )

    # -- lifecycle ---------------------------------------------------------

    def register_entity(self, entity: Any) -> None:
        self._entities.append(entity)

    async def async_connect(self) -> None:
        await self.hass.async_add_executor_job(self.client.connect)
        self._poll_unsub = async_track_time_interval(
            self.hass, self._async_poll, timedelta(seconds=self._poll_interval)
        )
        self._clock_unsub = async_track_time_interval(
            self.hass, self._async_clock_tick, timedelta(seconds=CLOCK_CHECK_INTERVAL)
        )

    async def async_disconnect(self) -> None:
        for unsub in (self._poll_unsub, self._clock_unsub, self._off_unsub,
                      self._scene_unsub):
            if unsub:
                unsub()
        self._poll_unsub = self._clock_unsub = self._off_unsub = None
        self._scene_unsub = None
        self._cancel_dropout_timer()
        self._cancel_daily_tick()
        await self.hass.async_add_executor_job(self.client.disconnect)

    async def _async_clock_tick(self, _now) -> None:  # noqa: ANN001
        """Hourly: re-sync if the UTC offset changed (DST) or a full re-sync is due.

        Catching an offset change means a DST changeover (or the half-hour Adelaide
        transition) is corrected within the hour instead of waiting up to 6h - and
        we only send an extra command on the day it actually changes.
        """
        if not self._connected:
            return
        from .schedule import clock_needs_resync

        offset = self._current_offset()
        elapsed = time.monotonic() - self._last_clock_sync
        if clock_needs_resync(offset, self._last_offset, elapsed, CLOCK_RESYNC_INTERVAL):
            _LOGGER.debug(
                "clock sync for %s (offset now=%s, was=%s, elapsed=%ds)",
                self.serial, offset, self._last_offset, int(elapsed),
            )
            self.auto_sync_clock()

    @staticmethod
    def _current_offset() -> float | None:
        off = dt_util.now().utcoffset()
        return off.total_seconds() if off is not None else None

    def _compensated_epoch(self) -> int:
        """Epoch that makes the device show HA's local time.

        Compensates for the device storing only a WHOLE-HOUR timezone, so
        half-hour zones (e.g. Adelaide UTC+9:30) and DST come out right. Falls
        back to raw UTC only before the first state read (device tz unknown).
        """
        from .schedule import clock_epoch

        now = time.time()
        if self.has_state:
            ha_offset = dt_util.now().utcoffset()
            if ha_offset is not None:
                return clock_epoch(
                    now, ha_offset.total_seconds(), _safe_int(self.state.timezone)
                )
        return int(now)

    def auto_sync_clock(self) -> None:
        """Keep the device clock right automatically (no vendor-app popup needed)."""
        self.client.sync_clock(self._compensated_epoch())
        # Remember the offset/time we just synced for, so the hourly tick can tell
        # when DST (or the half-hour Adelaide flip) has changed it.
        self._last_offset = self._current_offset()
        self._last_clock_sync = time.monotonic()

    def request_refresh(self) -> None:
        self.client.request_state()

    async def _async_poll(self, _now) -> None:  # noqa: ANN001
        if self._connected:
            self.request_refresh()
        self._notify()  # re-evaluate availability even if the reply never comes

    # -- derived views for entities ---------------------------------------

    @property
    def available(self) -> bool:
        """True only while the broker is connected AND the device is replying."""
        grace = self._poll_interval * 3 + 15
        return self._connected and (time.monotonic() - self._last_reply) < grace

    @property
    def roads(self) -> int:
        return self.state.roads

    @property
    def moon_capable(self) -> bool:
        """Whether this model has a moonlight timer (A7-S line does not)."""
        from .const import model_has_moon

        return model_has_moon(self.state.model or "")

    @property
    def labels(self) -> list[str]:
        return self.state.labels

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self.serial)},
            name=self.name,
            manufacturer="AIPAI (Doseen)",
            model=self.state.model or "AIPAI Light",
            serial_number=self.serial,
        )

    @property
    def is_on(self) -> bool:
        return any(v > 0 for v in self.channels[: self.roads])

    # -- commands ----------------------------------------------------------

    def set_channel(self, index: int, value_cmd: int) -> None:
        value_cmd = max(0, min(1023, int(value_cmd)))
        _LOGGER.debug("WRITE %s set_channel ch%d = %d", self.serial, index, value_cmd)
        self.channels[index] = value_cmd
        if value_cmd > 0:
            self._restore[index] = value_cmd
        self.client.set_channel(_road_code(index), value_cmd)
        self._notify()

    def turn_all_off(self) -> None:
        _LOGGER.debug("WRITE %s turn_all_off", self.serial)
        for i in range(self.roads):
            if self.channels[i] > 0:
                self._restore[i] = self.channels[i]
            self.channels[i] = 0
            self.client.set_channel(_road_code(i), 0)
        self._notify()

    def turn_all_on(self) -> None:
        for i in range(self.roads):
            value = self._restore[i] or pct_to_cmd(50)
            self.channels[i] = value
            self.client.set_channel(_road_code(i), value)
        self._notify()

    def persist_levels(self) -> bool:
        """Save current live levels to the device so they survive a reboot.

        Preserves the existing schedule verbatim. Requires a prior readconfig
        (so we never overwrite the schedule with defaults). Note: a saveconfig
        always powers the light on - that is how the firmware behaves.
        """
        if not self.has_state:
            _LOGGER.warning("persist_levels skipped for %s: no state read yet", self.serial)
            return False
        road_val = list(self.state.road_val_pct)
        for i in range(min(self.roads, len(road_val))):
            road_val[i] = cmd_to_pct(self.channels[i])
        self.state.road_val_pct = road_val
        self._save()
        return True

    def restart(self) -> None:
        self.client.restart()

    def _save(self) -> None:
        """Send the current state to the light as one saveconfig."""
        self._last_write = time.monotonic()
        self.client.save_config(build_saveconfig(self.state))

    # -- override arbiter --------------------------------------------------
    #
    # Several features take the light away from its normal behaviour for a
    # while. Exactly one of them controls the output at any moment:
    #
    #   look - night feeding, a scene or a storm. On top. The latest one
    #          replaces the one before it; there is never more than one.
    #   hold - a timed lights-off. Sits under the look: a look shown during a
    #          lights-off window gives way to dark again, not to the schedule.
    #   base - what the light was doing before any of that: its schedule, or
    #          manual levels. Captured once, when the first override starts,
    #          and handed on unchanged when one override replaces another - so
    #          however they are stacked or swapped, the light always ends up
    #          back where it began.
    #
    # An explicit choice by the user (Control mode, a preset, the schedule
    # designer) ends every override and becomes the new base.

    @property
    def owner(self) -> str:
        """What controls the light's output right now (an ``OWNER_*`` value)."""
        if self._look is not None:
            return self._look
        if self.off_until is not None:
            return OWNER_LIGHTS_OFF
        return OWNER_SCHEDULE if self.state.mode == "1" else OWNER_MANUAL

    @property
    def scene_name(self) -> str | None:
        return self._scene if self._look == OWNER_SCENE else None

    @property
    def returns_to(self) -> str | None:
        """What the light goes back to when the current override ends."""
        if self._look is not None and self.off_until is not None:
            return OWNER_LIGHTS_OFF
        if self._base is None:
            return None
        return OWNER_SCHEDULE if self._base[0] == "1" else OWNER_MANUAL

    def _capture_base(self) -> None:
        """Remember what to return to - only if nothing has been taken over yet."""
        if self._base is not None:
            return
        if self.has_state:
            self._base = (self.state.mode or "1", list(self.state.road_val_pct))
        else:
            self._base = ("1", [])  # unknown: resume the schedule, levels as stored

    def _write_manual(self, levels_pct: list[int]) -> None:
        """Hold a fixed per-channel look in manual mode, in ONE saveconfig.

        One atomic write is the reliable path: the device overrides live channel
        writes while its schedule runs, and separate requests can land out of
        order. The schedule curves are carried through untouched.
        """
        n = self.state.roads_real
        vec = ([max(0, min(100, int(v))) for v in levels_pct] + [0] * n)[:n]
        self.state.road_val_pct = vec
        self.state.mode = "0"
        self._save()
        self.channels = [pct_to_cmd(vec[i]) for i in range(self.roads)]

    def _write_dark(self) -> None:
        if self.has_state:
            self._write_manual([0] * self.state.roads_real)
            return
        # No state yet, so no saveconfig can be built - live zeros are the best
        # available (they hold once the device is in manual mode).
        for i in range(self.roads):
            self.channels[i] = 0
            self.client.set_channel(_road_code(i), 0)

    def _drop_look(self) -> str | None:
        """Forget the current look WITHOUT restoring anything - it is being
        replaced, or the user took the light back. A running storm sees that it
        no longer owns the light and stops by itself."""
        look, self._look, self._scene = self._look, None, None
        if look == OWNER_NIGHT_FEED and self._nf_store is not None:
            self._nf_store.discard(self.serial)
        if look == OWNER_SCENE:
            self._cancel_scene_timer()
            self.scene_until = None
            if self._scene_store is not None:
                self._scene_store.discard(self.serial)
        return look

    def _drop_hold(self) -> bool:
        """Forget a timed lights-off without restoring anything."""
        had = self.off_until is not None or self._off_unsub is not None
        self._cancel_off_timer()
        self.off_until = None
        if self._off_store is not None:
            self._off_store.discard(self.serial)
        return had

    def _restore_base(self) -> None:
        """Hand the light back to whatever sits underneath the override that
        just ended: dark if a lights-off window is still running, otherwise the
        base (one saveconfig, carrying any schedule update that was waiting)."""
        if self.off_until is not None:
            self._write_dark()
            return
        base = self._base
        if base is None:
            return
        if not self.has_state:
            # Can't build a saveconfig yet; do it on the first readconfig.
            self._restore_deferred = True
            return
        self._base = None
        self._restore_deferred = False
        mode, pct = base
        self.state.mode = "1" if str(mode) == "1" else "0"
        if pct:
            n = self.state.roads_real
            self.state.road_val_pct = (list(pct) + [0] * n)[:n]
        if self.state.mode == "1":
            self._fold_pending_curves()
        _LOGGER.info("WRITE %s override ended -> back to %s", self.serial,
                     "the schedule" if self.state.mode == "1" else "manual levels")
        self._save()
        self.channels = [
            pct_to_cmd(self.state.road_val_pct[i]) for i in range(self.roads)
        ]
        # Pull fresh state so a resumed schedule's live levels catch up promptly.
        self.request_refresh()

    def restore_base_when_ready(self) -> None:
        """Hand the light back to its base now - or, before the light's state is
        known (startup), as soon as its first readconfig arrives."""
        self._restore_base()

    def _user_takes_over(self) -> None:
        """An explicit mode / preset / schedule choice ends every override.
        Nothing is restored - what the user just chose is the new base."""
        if self._look is None and self._base is None and self.off_until is None:
            return
        look = self._drop_look()
        held = self._drop_hold()
        self._base = None
        self._restore_deferred = False
        _LOGGER.info("%s: user took control - ended %s", self.serial,
                     look or (OWNER_LIGHTS_OFF if held else "override"))

    # -- timed lights-off --------------------------------------------------

    def attach_off_store(self, store) -> None:  # noqa: ANN001
        self._off_store = store

    async def async_lights_off(self, revert_at, *, persist: bool = True) -> None:
        """Turn the tank off now and schedule its return at ``revert_at``.

        Ends any night feed, scene or storm (lights-off is the newer request)
        and holds the tank dark. On the deadline the light returns to its base:
        the schedule if it was following one, its manual levels otherwise.
        Calling it again while already off just moves the deadline. Persisted
        so a restart re-arms or reverts (see off_store).
        """
        from datetime import datetime

        self._drop_look()
        self._capture_base()
        self._cancel_off_timer()
        self._write_dark()

        self.off_until = revert_at
        self._off_unsub = async_track_point_in_time(
            self.hass, self._on_off_expired, revert_at
        )
        if persist and self._off_store is not None:
            iso = revert_at.isoformat() if isinstance(revert_at, datetime) else str(revert_at)
            await self._off_store.async_set(self.serial, iso, *self._base)
        _LOGGER.info("Lights off for %s until %s", self.serial, self.off_until)
        self._notify()

    async def async_cancel_off(self, *, revert: bool = True) -> None:
        """Cancel a pending timed-off; by default restore the tank now.

        If a night feed or scene is showing on top, it stays - the lights-off
        underneath it is simply gone, so it will return to the base when it ends.
        """
        if not self._drop_hold():
            return
        if self._look is None:
            if revert:
                self._restore_base()
            else:
                self._base = None
        self._notify()

    async def async_restore_off(self, entry: dict, *, covered: bool = False) -> None:
        """On startup, re-arm or immediately revert a persisted timed-off.

        ``covered`` means a night feed was showing on top of it when HA went
        down - the device still holds that look, so nothing is written here.
        """
        try:
            revert_at = dt_util.parse_datetime(entry["revert_at"])
        except (KeyError, TypeError):
            revert_at = None
        self._base = (str(entry.get("prev_mode", "1")), list(entry.get("prev_pct", [])))
        if revert_at is None or revert_at <= dt_util.utcnow():
            # Deadline already passed while HA was down - bring the tank back
            # (as soon as the light's state is known).
            _LOGGER.info("Timed-off for %s already expired; restoring", self.serial)
            if self._off_store is not None:
                self._off_store.discard(self.serial)
            if not covered:
                self._restore_base()
            return
        # Still within the window - hold off and re-arm for the remainder.
        self.off_until = revert_at
        if not covered:
            self._write_dark()
        self._off_unsub = async_track_point_in_time(
            self.hass, self._on_off_expired, revert_at
        )
        _LOGGER.info("Re-armed timed-off for %s until %s", self.serial, revert_at)
        self._notify()

    def _cancel_off_timer(self) -> None:
        if self._off_unsub:
            self._off_unsub()
            self._off_unsub = None

    @callback
    def _on_off_expired(self, _now) -> None:  # noqa: ANN001
        # @callback => runs in the event loop, so async_create_task is safe.
        self.hass.async_create_task(self.async_cancel_off(revert=True))

    # -- night feeding -----------------------------------------------------

    def attach_nf_store(self, store) -> None:  # noqa: ANN001
        self._nf_store = store

    @property
    def is_night_feeding(self) -> bool:
        return self._look == OWNER_NIGHT_FEED

    def red_channels(self) -> list[int]:
        """Channel indices whose label looks like red - the night-feeding default."""
        red = [i for i, lab in enumerate(self.labels) if "red" in str(lab).lower()]
        return red

    def _nf_vector(self, level: int, channels: list[int] | None) -> list[int]:
        """A full-length road_val vector: `level` on the chosen channels, 0 elsewhere."""
        chans = [int(c) for c in channels] if channels else self.red_channels()
        lvl = max(1, min(100, int(level)))
        vec = [0] * self.state.roads_real
        for i in chans:
            if 0 <= i < len(vec):
                vec[i] = lvl
        return vec

    async def async_start_night_feeding(
        self, level: int, channels: list[int] | None = None, *, persist: bool = True
    ) -> bool:
        """Drop the light into manual mode showing only a dim red (one saveconfig).

        Replaces a scene or storm if one is showing. What the light was doing
        before any override is remembered, so turning the switch off restores
        it. The schedule curve (road_data) is preserved verbatim.
        """
        if not self.has_state:
            _LOGGER.warning("night feeding skipped for %s: no state read yet", self.serial)
            return False

        self._drop_look()
        self._capture_base()
        vec = self._nf_vector(level, channels)
        _LOGGER.info("WRITE %s night feeding ON (manual, levels=%s)", self.serial, vec[: self.roads])
        self._write_manual(vec)
        self._look = OWNER_NIGHT_FEED
        if persist and self._nf_store is not None:
            await self._nf_store.async_set(self.serial, *self._base)
        self._notify()
        return True

    async def async_stop_night_feeding(self, *, persist: bool = True) -> bool:
        """End the night feed and hand the light back (one saveconfig).

        By default that means resuming the schedule; if the light was in manual
        mode before, its manual levels come back; and if a timed lights-off is
        still running underneath, the tank goes dark again until its deadline.
        Does nothing when no night feed is showing.
        """
        if self._look != OWNER_NIGHT_FEED:
            return False
        self._drop_look()
        self._restore_base()
        self._notify()
        return True

    async def async_restore_night_feed(self, entry: dict) -> None:
        """On startup, re-adopt a night-feeding that was active before the restart.

        The device already holds the manual red look (it was saved to the light),
        so nothing is written - we just remember what to restore and mark the
        switch on so the user can turn it off cleanly.
        """
        self._base = (str(entry.get("prev_mode", "1")), list(entry.get("prev_pct", [])))
        self._look = OWNER_NIGHT_FEED
        _LOGGER.info("Re-adopted active night feeding for %s", self.serial)
        self._notify()

    # -- time / schedule / moon -------------------------------------------

    def sync_clock(self, epoch: int | None = None) -> None:
        """Set the device clock. With no epoch, compute the compensated one so the
        manual SYNC CLOCK matches auto-sync (correct on half-hour zones like
        Adelaide) instead of sending raw UTC."""
        self.client.sync_clock(epoch if epoch is not None else self._compensated_epoch())

    def apply_preset(self, preset: dict[str, Any]) -> bool:
        """Apply a named preset (see presets.py) to this fixture.

        A `levels` preset sets the channels now and drops the light into manual
        mode so its stored day schedule doesn't override the look. A `schedule`
        preset writes curves and switches to scheduled mode.
        """
        from .presets import build_curves, build_levels

        labels = self.labels[: self.roads]
        kind = preset.get("kind", "levels")
        self._user_takes_over()  # a preset is the user's choice: ends any override

        if kind == "schedule":
            if not self.has_state:
                _LOGGER.warning("preset skipped for %s: no state read yet", self.serial)
                return False
            curves = build_curves(preset, labels)
            rows = [",".join(str(v) for v in c) for c in curves]
            return self.apply_schedule(road_data=rows, mode="1")

        levels = build_levels(preset, labels)
        _LOGGER.debug(
            "WRITE %s apply_preset (levels) -> MANUAL mode, levels=%s",
            self.serial, levels,
        )
        # Manual mode first, so the schedule doesn't fight the look. Needs a
        # saveconfig, which the firmware always powers on - harmless here since
        # we immediately set the levels (including all-zero for "All off").
        if self.has_state and self.state.mode != "0":
            self.apply_schedule(mode="0")
        for i, pct in enumerate(levels):
            self.set_channel(i, pct_to_cmd(pct))
        return True

    def set_mode(self, mode: str) -> bool:
        """Set control mode: '0' manual, '1' scheduled (sunrise/sunset)."""
        if not self.has_state:
            _LOGGER.warning("set_mode skipped for %s: no state read yet", self.serial)
            return False
        self._user_takes_over()  # picking a mode ends any override
        self.state.mode = "1" if str(mode) == "1" else "0"
        if self.state.mode == "1":
            self._fold_pending_curves()
        _LOGGER.debug("WRITE %s set_mode -> %s", self.serial, self.state.mode)
        self._save()
        self._notify()
        return True

    @property
    def mode(self) -> str:
        return self.state.mode

    def set_timezone(self, tz: int) -> bool:
        """Set the device timezone (UTC offset). Persisted via saveconfig."""
        if not self.has_state:
            _LOGGER.warning("set_timezone skipped for %s: no state read yet", self.serial)
            return False
        self.state.timezone = str(int(tz))
        self._save()
        return True

    def apply_schedule(
        self,
        road_data: list[str] | None = None,
        open_hour: int | None = None,
        close_hour: int | None = None,
        mode: str | None = None,
    ) -> bool:
        """Write new per-channel schedule curves (and optional auto on/off hours).

        `road_data` is a list of 24-value CSV strings, one per firmware road.
        Requires a prior readconfig so untouched fields are preserved.

        Passing ``mode`` is an explicit choice of how the light should run, so
        it ends any override (night feed, scene, storm, timed-off). Curves alone
        can be written underneath an override without disturbing it.
        """
        if not self.has_state:
            _LOGGER.warning("apply_schedule skipped for %s: no state read yet", self.serial)
            return False
        if road_data is not None:
            n = self.state.roads_real
            rows = list(road_data)[:n] + [",".join(["0"] * 24)] * max(0, n - len(road_data))
            self.state.road_data = rows
            self._expect_current_rows()  # this is now the schedule HA wrote
        if open_hour is not None:
            self.state.open_hour = int(open_hour)
        if close_hour is not None:
            self.state.close_hour = int(close_hour)
        if mode is not None:
            self._user_takes_over()
            self.state.mode = "1" if str(mode) == "1" else "0"
            if road_data is None and self.state.mode == "1":
                self._fold_pending_curves()
        _LOGGER.debug(
            "WRITE %s apply_schedule mode=%s curves=%s (saveconfig forces power on)",
            self.serial, self.state.mode, "yes" if road_data is not None else "unchanged",
        )
        self._save()
        return True

    def apply_night_light(
        self,
        start_hour: int,
        end_hour: int,
        level_pct: int,
        channels: list[int],
        enable: bool,
    ) -> bool:
        """Simulated moonlight: low level on chosen channels across a night window.

        Written into the ordinary schedule curves and persisted via saveconfig -
        so it works on every model, including those with no native moon timer
        (e.g. the A7-S line). Requires a prior readconfig.
        """
        if not self.has_state:
            _LOGGER.warning("apply_night_light skipped for %s: no state read yet", self.serial)
            return False
        from .schedule import curve_to_csv

        # Rebuild from the clean daytime layer, so this write is exactly the day
        # schedule plus the current night light - any earlier night residue (from
        # other windows/channels/levels) is wiped, not stacked on.
        day = self._day_base()
        self.day_curves = day                 # lock in the base we rebuilt from
        self.night_config = (
            {
                "enable": True,
                "start_hour": int(start_hour) % 24,
                "end_hour": int(end_hour) % 24,
                "level": int(level_pct),
                "channels": list(channels),
            }
            if enable
            else None
        )
        merged = self._compose(day)
        _LOGGER.debug(
            "WRITE %s night_light %02d:00-%02d:00 level=%d ch=%s enable=%s",
            self.serial, int(start_hour) % 24, int(end_hour) % 24, level_pct, channels, enable,
        )
        ok = self.apply_schedule(road_data=[curve_to_csv(r) for r in merged])
        self._persist_night()
        self._persist_day()
        self._notify()  # push the new curves so the card chart updates immediately
        return ok

    def attach_night_store(self, store) -> None:  # noqa: ANN001
        """Wire up schedule-layer persistence and restore the saved layers."""
        self._night_store = store
        saved = store.get_night(self.serial)
        if saved:
            self.night_config = saved
        day = store.get_day(self.serial)
        if day:
            self.day_curves = [list(c) for c in day]
        expected = store.get_expected(self.serial)
        if expected:
            self._expected_rows = [list(c) for c in expected]

    def _persist_night(self) -> None:
        if self._night_store is None:
            return
        cfg = self.night_config
        coro = (
            self._night_store.async_set_night(self.serial, cfg)
            if cfg
            else self._night_store.async_clear_night(self.serial)
        )
        self.hass.async_create_task(coro)

    def _persist_day(self) -> None:
        if self._night_store is not None and self.day_curves is not None:
            self.hass.async_create_task(
                self._night_store.async_set_day(self.serial, self.day_curves)
            )

    def _persist_ip(self, ip: str) -> None:
        """Remember a local light's IP so the next startup skips the subnet scan."""
        if self._night_store is not None:
            self.hass.async_create_task(self._night_store.async_set_ip(self.serial, ip))

    def _device_rows(self) -> list[list[int]]:
        """Current on-device curves as int rows (per firmware road)."""
        rows: list[list[int]] = []
        for row in self.state.road_data:
            vals = [_safe_int(x) for x in str(row).split(",") if x != ""]
            rows.append((vals + [0] * 24)[:24])
        return rows

    def _day_base(self) -> list[list[int]]:
        """The daytime layer to build on.

        Prefer the stored clean day layer (captured from the schedule editor). If
        we don't have one yet, reconstruct it from the device by clearing the
        tracked night window - correct once a clean baseline exists.
        """
        from .schedule import overlay_night

        if self.day_curves is not None:
            return [list(c) for c in self.day_curves]
        rows = self._device_rows()
        prev = self.night_config
        if prev and prev.get("enable"):
            rows = overlay_night(rows, prev["start_hour"], prev["end_hour"], [], 0, False)
        return rows

    def _compose(self, day: list[list[int]]) -> list[list[int]]:
        """Full device curves = day + night light, then the acclimation ramp
        dims the whole thing uniformly (1.0 when no ramp is active).

        When moon sync is on, the night light's level is replaced by tonight's
        moon-scaled level (its configured level is the full-moon maximum), so the
        blues track the lunar cycle while the day schedule is untouched."""
        from .schedule import overlay_night, scale_curves

        cfg = self.night_config
        if cfg and cfg.get("enable"):
            level = cfg["level"]
            if self.moon_sync:
                level = self._moon_scaled_level(cfg["level"])
            composed = overlay_night(
                day, cfg["start_hour"], cfg["end_hour"],
                cfg["channels"], level, True,
            )
        else:
            composed = [list(c) for c in day]
        return scale_curves(composed, self.acclimation_factor())

    # -- acclimation ramp --------------------------------------------------

    def acclimation_factor(self) -> float:
        """Current schedule multiplier (0..1): climbs from start% to 100% over
        the configured weeks. 1.0 when no ramp is active."""
        cfg = self.acclim
        if not cfg:
            return 1.0
        from datetime import date

        try:
            started = date.fromisoformat(cfg["started"])
        except (ValueError, KeyError, TypeError):
            return 1.0
        weeks = max(1, int(cfg.get("weeks", 4)))
        start_pct = max(1, min(100, int(cfg.get("start_pct", 40))))
        total_days = weeks * 7
        elapsed = (dt_util.now().date() - started).days
        progress = max(0.0, min(1.0, elapsed / total_days)) if total_days else 1.0
        frac = start_pct / 100.0 + progress * (1.0 - start_pct / 100.0)
        return max(0.0, min(1.0, frac))

    @property
    def is_acclimating(self) -> bool:
        return self.acclim is not None

    def acclimation_percent(self) -> int:
        return round(self.acclimation_factor() * 100)

    def acclimation_days_remaining(self) -> int:
        cfg = self.acclim
        if not cfg:
            return 0
        from datetime import date

        try:
            started = date.fromisoformat(cfg["started"])
        except (ValueError, KeyError, TypeError):
            return 0
        total = max(1, int(cfg.get("weeks", 4))) * 7
        return max(0, total - (dt_util.now().date() - started).days)

    def _composed_rows(self) -> list[str]:
        """Today's full device curves (day + night light, moon- and
        acclimation-scaled) as saveconfig rows."""
        from .schedule import curve_to_csv

        # Lock in the clean day layer BEFORE the first scaled write. Without a
        # stored layer (a schedule made in the vendor app, never saved from the
        # designer) _day_base() falls back to the device curves - which this
        # write is about to replace with dimmed ones. The next step would then
        # scale its own output, compounding downward, and "off" could never
        # bring the original schedule back.
        if self.day_curves is None:
            self.day_curves = self._day_base()
            self._persist_day()
        rows = [curve_to_csv(c) for c in self._compose(self._day_base())]
        n = self.state.roads_real
        return rows[:n] + [",".join(["0"] * 24)] * max(0, n - len(rows))

    def _fold_pending_curves(self) -> None:
        """If a schedule update was held back (see _republish_schedule), put
        today's curves into state so the saveconfig about to be sent carries
        them - the light resumes its schedule already up to date."""
        if not self._republish_pending:
            return
        self._republish_pending = False
        self.state.road_data = self._composed_rows()
        self._expect_current_rows()

    def _republish_schedule(self) -> None:
        """Re-write the device curves for today's acclimation factor and moon
        level - but only while the light is actually following its schedule.

        While an override owns the light (night feed, scene, storm, timed-off)
        or the user has it in manual mode, the write is held back and marked
        pending; it goes out with the saveconfig that returns the light to its
        schedule, so nothing is lost and no override is disturbed."""
        if not self.has_state:
            return  # the first readconfig catches up
        if self._look is not None or self.off_until is not None or self.state.mode != "1":
            self._republish_pending = True
            return
        self._republish_pending = False
        self.apply_schedule(road_data=self._composed_rows())  # mode unchanged

    async def async_start_acclimation(self, start_pct: int, weeks: int) -> bool:
        self.acclim = {
            "started": dt_util.now().date().isoformat(),
            "start_pct": max(1, min(100, int(start_pct))),
            "weeks": max(1, int(weeks)),
        }
        _LOGGER.info("Acclimation started for %s: %d%% -> 100%% over %d weeks",
                     self.serial, self.acclim["start_pct"], self.acclim["weeks"])
        if self._night_store is not None:
            await self._night_store.async_set_acclim(self.serial, self.acclim)
        self._start_daily_tick()
        self._republish_schedule()
        self._notify()
        return True

    async def async_stop_acclimation(self, *, completed: bool = False) -> bool:
        if self.acclim is None:
            return False
        self.acclim = None
        self._maybe_cancel_daily_tick()
        if self._night_store is not None:
            await self._night_store.async_clear_acclim(self.serial)
        _LOGGER.info("Acclimation %s for %s - back to full schedule",
                     "completed" if completed else "stopped", self.serial)
        self._republish_schedule()  # factor is now 1.0 -> full brightness
        self._notify()
        return True

    async def async_restore_acclimation(self, cfg: dict[str, Any]) -> None:
        """Re-adopt an in-progress ramp after a restart. The catch-up write
        happens on the first readconfig, once device state is known."""
        self.acclim = dict(cfg)
        self._start_daily_tick()

    def _start_daily_tick(self) -> None:
        """One daily 00:05 tick, shared by the acclimation ramp and moon sync."""
        if self._daily_unsub is None:
            self._daily_unsub = async_track_time_change(
                self.hass, self._async_daily, hour=0, minute=5, second=0
            )

    def _cancel_daily_tick(self) -> None:
        if self._daily_unsub is not None:
            self._daily_unsub()
            self._daily_unsub = None

    def _maybe_cancel_daily_tick(self) -> None:
        """Stop the shared tick only when neither feature still needs it."""
        if self.acclim is None and not self.moon_sync:
            self._cancel_daily_tick()

    @callback
    def _async_daily(self, _now) -> None:  # noqa: ANN001
        # Acclimation complete: stop (its own republish restores full brightness).
        if self.acclim and self.acclimation_factor() >= 1.0:
            self.hass.async_create_task(self.async_stop_acclimation(completed=True))
            return
        # One republish covers both: _compose folds in today's acclim factor AND
        # tonight's moon level.
        if self.acclim or self.moon_sync:
            self._republish_schedule()
            self._notify()

    # -- moon sync ---------------------------------------------------------

    @property
    def is_moon_sync(self) -> bool:
        return self.moon_sync

    def moon_illumination(self) -> float:
        """Tonight's illuminated fraction of the moon, 0.0 (new) .. 1.0 (full)."""
        import math

        from astral import moon

        phase = moon.phase(dt_util.now().date())  # 0..27.99 (0 new, 14 full)
        return (1 - math.cos(2 * math.pi * phase / 28)) / 2

    def moon_phase_name(self) -> str:
        from astral import moon

        p = moon.phase(dt_util.now().date())
        names = [
            (1.0, "New moon"), (6.0, "Waxing crescent"), (8.0, "First quarter"),
            (13.0, "Waxing gibbous"), (15.0, "Full moon"), (20.0, "Waning gibbous"),
            (22.0, "Last quarter"), (27.0, "Waning crescent"),
        ]
        for edge, name in names:
            if p < edge:
                return name
        return "New moon"

    def _moon_scaled_level(self, max_level: int) -> int:
        """Tonight's night-light level: floor at new moon, max_level at full."""
        floor = max(0, min(int(max_level), int(self.moon_floor)))
        return floor + round(self.moon_illumination() * (int(max_level) - floor))

    def moonlight_tonight(self) -> int | None:
        """The blue level the night light will run at tonight, or None if moon
        sync is off or no night light is configured."""
        cfg = self.night_config
        if not self.moon_sync or not (cfg and cfg.get("enable")):
            return None
        return self._moon_scaled_level(cfg["level"])

    async def async_set_moon_sync(self, on: bool, floor: int | None = None) -> bool:
        self.moon_sync = bool(on)
        if floor is not None:
            self.moon_floor = max(0, min(100, int(floor)))
        _LOGGER.info("Moon sync %s for %s (floor %d%%)",
                     "on" if on else "off", self.serial, self.moon_floor)
        if self._night_store is not None:
            await self._night_store.async_set_moon(
                self.serial, {"sync": self.moon_sync, "floor": self.moon_floor}
            )
        if self.moon_sync:
            self._start_daily_tick()
        else:
            self._maybe_cancel_daily_tick()
        self._republish_schedule()  # apply (or clear) tonight's moon level now
        self._notify()
        return True

    async def async_restore_moon(self, cfg: dict[str, Any]) -> None:
        """Re-adopt moon sync after a restart; catch-up write is on first state."""
        self.moon_sync = bool(cfg.get("sync"))
        self.moon_floor = max(0, min(100, int(cfg.get("floor", 0))))
        if self.moon_sync:
            self._start_daily_tick()

    # -- scenes ------------------------------------------------------------

    def attach_scene_store(self, store) -> None:  # noqa: ANN001
        self._scene_store = store

    def scene_levels(self, name: str) -> list[int] | None:
        """Per-channel levels for a built-in scene on this fixture, or None for
        an unknown name."""
        if name == SCENE_MAINTENANCE:
            # All channels full - maximum visibility for tank maintenance.
            return [100] * self.roads
        if name == SCENE_VIEWING:
            # A bright, spectrally balanced look for viewing / phone photos -
            # the same channel weighting the schedule presets use.
            from .presets import channel_weight

            return [round(100 * channel_weight(lab)) for lab in self.labels[: self.roads]]
        return None

    def status(self) -> dict[str, Any]:
        """Everything a dashboard needs to say what this light is doing, in one
        place (exposed on the Schedule sensor as ``aipai_status``)."""
        drift = None
        if self.schedule_drift:
            drift = [str(self.labels[i]) for i in self.drift_channels() if i < len(self.labels)]
        return {
            "owner": self.owner,
            "scene": self.scene_name,
            "scene_until": self.scene_until.isoformat() if self.scene_until else None,
            "off_until": self.off_until.isoformat() if self.off_until else None,
            "returns_to": self.returns_to,
            "acclimation": self.acclimation_percent() if self.is_acclimating else None,
            "moon_sync": self.is_moon_sync,
            "drift": drift,
        }

    def apply_scene(
        self, levels_pct: list[int], name: str = "scene", return_minutes: int = 0
    ) -> bool:
        """Show a fixed per-channel look now (manual mode, one saveconfig).

        A utility scene (e.g. all-white for maintenance). It replaces a night
        feed or storm if one is showing. With ``return_minutes`` > 0 it hands
        the light back by itself after that long; otherwise it stays until
        End scene is pressed, the user picks a Control mode / preset, or another
        override takes over. Pressing a scene again restarts its timer.

        What the light was doing before is remembered, so the scene (or a night
        feed started from it) returns to the schedule - or to dark, if a timed
        lights-off is still running underneath. Persisted so a restart can't
        strand the tank at the scene.
        """
        if not self.has_state:
            _LOGGER.warning("apply_scene skipped for %s: no state read yet", self.serial)
            return False
        self._drop_look()
        self._capture_base()
        _LOGGER.info("WRITE %s apply_scene %s (manual) levels=%s",
                     self.serial, name, list(levels_pct)[: self.roads])
        self._write_manual(levels_pct)
        self._look = OWNER_SCENE
        self._scene = name
        minutes = max(0, int(return_minutes or 0))
        if minutes:
            self.scene_until = dt_util.utcnow() + timedelta(minutes=minutes)
            self._scene_unsub = async_track_point_in_time(
                self.hass, self._on_scene_expired, self.scene_until
            )
        if self._scene_store is not None:
            self._scene_store.put(
                self.serial, name,
                self.scene_until.isoformat() if self.scene_until else None,
                *self._base,
            )
        self._notify()
        return True

    async def async_end_scene(self) -> bool:
        """Hand the light back from a scene (its timer, or the End scene button).
        Does nothing when no scene is showing."""
        if self._look != OWNER_SCENE:
            return False
        self._drop_look()
        self._restore_base()
        self._notify()
        return True

    async def async_restore_scene(self, entry: dict) -> bool:
        """On startup, re-adopt a scene that was showing before the restart.

        The device still holds the look, so nothing is written: the timer is
        re-armed for what is left of it. Returns False if its deadline passed
        while HA was down - the caller then hands the light back instead.
        """
        until = None
        if entry.get("until"):
            until = dt_util.parse_datetime(str(entry["until"]))
        self._base = (str(entry.get("prev_mode", "1")), list(entry.get("prev_pct", [])))
        if entry.get("until") and (until is None or until <= dt_util.utcnow()):
            _LOGGER.info("Scene on %s ended while HA was down; restoring", self.serial)
            if self._scene_store is not None:
                self._scene_store.discard(self.serial)
            return False
        self._look = OWNER_SCENE
        self._scene = str(entry.get("name") or "scene")
        self.scene_until = until
        if until is not None:
            self._scene_unsub = async_track_point_in_time(
                self.hass, self._on_scene_expired, until
            )
        _LOGGER.info("Re-adopted scene %s on %s", self._scene, self.serial)
        self._notify()
        return True

    def _cancel_scene_timer(self) -> None:
        if self._scene_unsub:
            self._scene_unsub()
            self._scene_unsub = None

    @callback
    def _on_scene_expired(self, _now) -> None:  # noqa: ANN001
        self.hass.async_create_task(self.async_end_scene())

    def blue_channels(self) -> list[int]:
        """Channel indices whose label looks like blue - the moonlight default."""
        blue = [i for i, lab in enumerate(self.labels) if "blue" in str(lab).lower()]
        if blue:
            return blue
        # No blue label (unusual): fall back to channel 2 (index 1), the usual blue.
        return [1] if self.roads > 1 else [0]

    def white_channels(self) -> list[int]:
        """Channel indices whose label looks like white (the storm flash, with blue)."""
        return [i for i, lab in enumerate(self.labels) if "white" in str(lab).lower()]

    # -- storm / lightning effect -----------------------------------------

    async def async_run_storm(self, duration_s: int = 20) -> bool:
        """Run a lightning storm for ``duration_s`` seconds, then hand the light
        back.

        The device overrides live writes while its schedule runs, so the effect
        briefly takes the light into manual mode at its *current* brightness (no
        visible jump), flickers the white+blue channels on top, and always
        restores what the light was doing in a finally - a crash can't strand
        the tank in manual. Occasional use by design (each run is two saveconfigs).

        A storm only starts when nothing else has the light (no night feed,
        scene or timed-off). If one of those - or the user - takes the light
        while it is running, the storm stops at once and restores nothing: the
        light now belongs to whoever took it.
        """
        import asyncio
        import random

        if not self.has_state:
            return False
        if self._look is not None or self.off_until is not None:
            _LOGGER.debug("storm skipped for %s: %s has the light", self.serial, self.owner)
            return False

        self._capture_base()
        self._look = OWNER_STORM
        base_mode, base_pct = self._base
        if base_mode == "1":
            # Ambient = the schedule's current look, so entering manual doesn't jump.
            composed = self._compose(self._day_base())
            hour = dt_util.now().hour
            ambient = [
                composed[i][hour] if i < len(composed) and hour < len(composed[i]) else 0
                for i in range(self.roads)
            ]
        else:
            # Already in manual: flash over the levels it is holding.
            ambient = [base_pct[i] if i < len(base_pct) else 0 for i in range(self.roads)]
        flash = sorted(set(self.blue_channels()) | set(self.white_channels()))
        if not flash:
            flash = list(range(self.roads))
        _LOGGER.info("Storm on %s for %ss (flash channels %s)", self.serial, duration_s, flash)

        def mine() -> bool:
            return self._look == OWNER_STORM

        try:
            # Enter manual at the ambient look (road_data/schedule untouched).
            self._write_manual(ambient)
            self._notify()
            await asyncio.sleep(0.6)  # let the mode change land before flashing

            end = time.monotonic() + max(2, int(duration_s))
            while mine() and time.monotonic() < end:
                # One strike = a short burst of 1-3 quick flickers.
                for _ in range(random.randint(1, 3)):
                    for i in flash:
                        self.client.set_channel(_road_code(i), pct_to_cmd(100))
                    await asyncio.sleep(random.uniform(0.06, 0.16))
                    if not mine():
                        break
                    for i in flash:
                        self.client.set_channel(_road_code(i), pct_to_cmd(ambient[i]))
                    await asyncio.sleep(random.uniform(0.05, 0.14))
                    if not mine():
                        break
                # Quiet gap until the next strike.
                if mine():
                    await asyncio.sleep(random.uniform(0.8, 3.5))
        finally:
            if mine():
                self._drop_look()
                self._restore_base()
                _LOGGER.info("Storm on %s finished - light handed back", self.serial)
            else:
                _LOGGER.info("Storm on %s stopped - %s took the light", self.serial, self.owner)
            self._notify()
        return True

    # -- schedule drift ----------------------------------------------------
    #
    # Home Assistant remembers the curves it last wrote to the light. Every
    # readback is compared with them; if the light's stored schedule stops
    # matching - something else changed it (usually the vendor app saving its
    # own copy over ours), or one of our writes never arrived - the user is
    # told, and can put HA's schedule back with one press or keep the light's.

    def _expect_current_rows(self) -> None:
        """What is in state.road_data is the schedule HA means the light to have."""
        self._expected_rows = self._device_rows()
        self._drift_reads = 0
        self._clear_drift()
        if self._night_store is not None:
            self._night_store.put_expected(self.serial, self._expected_rows)

    def drift_channels(self) -> list[int]:
        """Channels whose stored curve differs from what HA last wrote."""
        from .schedule import differing_channels

        if self._expected_rows is None or not self.has_state:
            return []
        n = self.state.roads_real
        return differing_channels(self._expected_rows[:n], self._device_rows()[:n])

    def _check_drift(self) -> None:
        """Run on every readconfig: has the light's schedule left ours?"""
        rows = self._device_rows()
        if self._expected_rows is None or len(self._expected_rows) != len(rows):
            # First sight of this light (or its channel count changed): what it
            # holds now is the baseline.
            self._expect_current_rows()
            return
        if time.monotonic() - self._last_write < DRIFT_SETTLE:
            return  # this reply may predate a write of ours
        if not self.drift_channels():
            self._drift_reads = 0
            self._clear_drift()   # it matches again (e.g. fixed from the app)
            return
        self._drift_reads += 1
        if self._drift_reads >= DRIFT_READS and not self.schedule_drift:
            self._announce_drift()

    def _announce_drift(self) -> None:
        from homeassistant.components import persistent_notification

        self.schedule_drift = True
        self.drift_since = dt_util.utcnow()
        labels = [
            str(self.labels[i]) for i in self.drift_channels() if i < len(self.labels)
        ]
        _LOGGER.warning("AIPAI %s (%s): stored schedule no longer matches what "
                        "Home Assistant wrote (channels: %s)",
                        self.name, self.serial, ", ".join(labels) or "?")
        self.hass.bus.async_fire(
            f"{DOMAIN}_schedule_drift",
            {"serial": self.serial, "name": self.name, "channels": labels},
        )
        persistent_notification.async_create(
            self.hass,
            f"The schedule stored on {self.name} (serial {self.serial}) no longer "
            "matches what Home Assistant last wrote to it"
            + (f" (channels: {', '.join(labels)})" if labels else "")
            + ". Something else changed it - usually the vendor app saving its own "
            "copy - or a write did not reach the light.\n\n"
            "On the light's device page, press **Re-apply schedule** to put Home "
            "Assistant's schedule back, or **Keep light's schedule** to accept "
            "what is on the light now.",
            title="Aquarium light schedule changed",
            notification_id=f"{DOMAIN}_drift_{self.serial}",
        )

    def _clear_drift(self) -> None:
        if not self.schedule_drift:
            return
        from homeassistant.components import persistent_notification

        self.schedule_drift = False
        self.drift_since = None
        persistent_notification.async_dismiss(
            self.hass, f"{DOMAIN}_drift_{self.serial}"
        )

    async def async_reapply_schedule(self) -> bool:
        """Write the schedule HA last wrote back to the light (mode unchanged).
        Safe under an override: curves alone never disturb the showing look."""
        from .schedule import curve_to_csv

        if not self.has_state or self._expected_rows is None:
            return False
        _LOGGER.info("WRITE %s re-applying Home Assistant's schedule", self.serial)
        ok = self.apply_schedule(
            road_data=[curve_to_csv(c) for c in self._expected_rows]
        )
        self._notify()
        return ok

    async def async_accept_schedule(self) -> bool:
        """Keep what is on the light: its curves become the schedule HA tracks,
        and the day layer the designer edits (with the night-light window
        cleared, as HA adds that back itself)."""
        if not self.has_state:
            return False
        _LOGGER.info("%s: keeping the light's own schedule as the new baseline", self.serial)
        self.day_curves = None
        self.day_curves = self._day_base()
        self._persist_day()
        self._expect_current_rows()
        self._notify()
        return True

    # -- preview / save / discard -----------------------------------------

    def capture_snapshot(self) -> dict[str, Any] | None:
        """The light's current *settings* - the thing Save commits.

        Deliberately excludes live state (channel values, temperature): those
        change constantly and must never register as an unsaved change.
        """
        if not self.has_state:
            return None
        return {
            "road_data": list(self.state.road_data),
            "mode": self.state.mode,
            "moon": dict(self.moon),
        }

    def apply_points(self, points: list[dict]) -> bool:
        """Preview a time-point schedule on the fixture straight away.

        `points` is [{"hour": 7, "levels": [..per channel..]}, ...]. Writing is
        immediate by design - the whole reason to preview is to judge it in the
        water. Roll-back safety comes from the saved baseline in draft_store.
        """
        from .schedule import build_curves_from_points, curve_to_csv

        if not self.has_state:
            _LOGGER.warning("apply_points skipped for %s: no state read yet", self.serial)
            return False
        _LOGGER.debug("WRITE %s apply_points (preview) %d points -> AUTO mode",
                      self.serial, len(points))
        self._user_takes_over()
        self._republish_pending = False  # this write carries today's curves
        # These points ARE the daytime layer (the editor edits the day layer, not
        # the composed curves). Capture it clean, then write day + night light so
        # editing the day schedule keeps the night light instead of wiping it.
        day = build_curves_from_points(points, self.state.roads_real)
        self.day_curves = [list(c) for c in day]
        self._persist_day()
        rows = [curve_to_csv(c) for c in self._compose(day)]
        return self.apply_schedule(road_data=rows, mode="1")

    def restore_snapshot(self, snapshot: dict[str, Any]) -> bool:
        """Write a previously saved configuration back to the light (Discard)."""
        from .draft import normalise_snapshot
        from .schedule import hhmm_dotted

        if not self.has_state:
            _LOGGER.warning("restore skipped for %s: no state read yet", self.serial)
            return False
        norm = normalise_snapshot(snapshot)
        _LOGGER.debug("WRITE %s restore_snapshot (discard) -> mode=%s",
                      self.serial, norm["mode"] or "unchanged")
        self._user_takes_over()
        rows = [",".join(str(v) for v in row) for row in norm["road_data"]]
        ok = self.apply_schedule(
            road_data=rows or None, mode=norm["mode"] or None
        )
        moon = norm.get("moon") or {}
        if moon and "start" in moon and "end" in moon:
            # Already literal HH.MM in the snapshot; hhmm_dotted is a no-op on
            # floats but keeps the one true conversion point in schedule.py.
            self.set_moon(
                color_hex=moon.get("color", "00A0E9"),
                level_pct=int(moon.get("level", 0)),
                start_hhmm=hhmm_dotted(moon["start"]),
                end_hhmm=hhmm_dotted(moon["end"]),
                enable=bool(moon.get("run", False)),
            )
        return ok

    def set_moon(
        self,
        color_hex: str,
        level_pct: int,
        start_hhmm: float,
        end_hhmm: float,
        enable: bool,
        save: bool = True,
    ) -> None:
        """Configure the native moonlight timer (spawning trigger).

        color_hex like '#00A0E9'; level_pct 0-100; start/end as literal HH.MM
        (6.30 == 06:30), i.e. the output of schedule.hhmm_dotted - NOT decimal
        hours. Passing 6.5 here would set 06:50 on the device.
        """
        color = "0x" + color_hex.lstrip("#").upper()
        level_255 = round(max(0, min(100, level_pct)) * 255 / 100)
        _LOGGER.debug("WRITE %s set_moon %s-%s level=%d enable=%s",
                      self.serial, start_hhmm, end_hhmm, level_pct, enable)
        self.client.set_moon(color, level_255, start_hhmm, end_hhmm, enable, save)
        self.moon = {
            "color": color_hex, "level": level_pct,
            "start": start_hhmm, "end": end_hhmm, "run": enable,
        }
        self._notify()

    # -- MQTT thread callbacks --------------------------------------------

    def _handle_connection_change(self, connected: bool) -> None:
        was_connected = self._connected
        self._connected = connected
        self.hass.loop.call_soon_threadsafe(self._notify)
        if connected:
            # A light that just came back (e.g. after a power blip) has no
            # battery-backed clock, so it may return with the wrong time. Re-sync
            # once fresh state (and thus its timezone) has arrived. The very first
            # connect is handled by the `first` readconfig path instead.
            if not was_connected and self.has_state:
                self._resync_on_state = True
            self.hass.loop.call_soon_threadsafe(self.request_refresh)

    def _handle_message(self, payload: dict[str, Any]) -> None:
        self.hass.loop.call_soon_threadsafe(self._process_message, payload)

    def _process_message(self, payload: dict[str, Any]) -> None:
        msg_type = payload.get("type", "")
        msg = payload.get("msg", "")

        self._last_reply = time.monotonic()  # any reply proves the device is online
        self.last_seen = dt_util.utcnow()

        if msg_type == "readconfig":
            first = not self.has_state
            state = parse_readconfig(msg)
            self.state = state
            self.has_state = True
            # Resize live arrays to match the resolved channel count.
            if len(self.channels) != state.roads:
                self.channels = [0] * state.roads
                self._restore = [pct_to_cmd(50)] * state.roads
            for i, cmd in enumerate(state.channel_cmd_values()):
                self.channels[i] = cmd
                if cmd > 0:
                    self._restore[i] = cmd
            self._check_drift()
            self._notify()
            if first:
                # We now know the device's timezone: sync its clock immediately.
                self.auto_sync_clock()
                # Catch the acclimation ramp / moon level up to today after a restart
                # (held back as pending if an override still has the light).
                if self.acclim is not None or self.moon_sync:
                    self._republish_schedule()
                # A timed-off that expired while HA was down: restore now that a
                # saveconfig can be built (carries any pending curves with it).
                if self._restore_deferred:
                    self._restore_base()
                    self._notify()
            elif self._resync_on_state:
                # The light just reconnected (e.g. after losing power). Its clock
                # may have reset, so correct it now that its timezone is known.
                self._resync_on_state = False
                _LOGGER.info("%s reconnected - re-syncing clock", self.serial)
                self.auto_sync_clock()
        elif msg_type == "online":
            self._notify()
            self.request_refresh()
        elif msg_type in ("saveconfig", "clock", "moonSet"):
            # Confirmation that a write landed on the device.
            self.last_ack = {"type": msg_type, "msg": msg, "at": dt_util.utcnow().isoformat()}
            _LOGGER.debug("%s ack for %s: %s", msg_type, self.serial, msg)
            self._notify()

        # Moon state may arrive in its own reply; capture it if present.
        if "moonColor" in payload:
            self.moon = {
                "color": "#" + str(payload.get("moonColor", "0x")).replace("0x", ""),
                "level": round(int(payload.get("moonLevel", 0)) * 100 / 255),
                "start": payload.get("moonStart"),
                "end": payload.get("moonEnd"),
                "run": payload.get("moonRun") == 1,
            }
            self._notify()

    def _notify(self) -> None:
        self._check_dropout_edge()
        for entity in self._entities:
            entity.async_write_ha_state()

    def _check_dropout_edge(self) -> None:
        """Detect a drop/recover transition, feed the reliability tracker, and
        fire a (debounced) event + notification.

        Driven off `available` (connected AND replying within grace), re-evaluated
        on every poll tick, reply and connection change. Only acts on an actual
        edge, so it never spams - the first evaluation just records the baseline.
        The reliability tracker sees the real edge immediately; the user-facing
        alert waits out a debounce window so a brief blip stays quiet.
        """
        now_available = self.available
        prev = self._was_available
        if prev is None:
            self._was_available = now_available
            return
        if now_available == prev:
            return
        self._was_available = now_available

        now = dt_util.utcnow()
        if not now_available:
            self.dropouts.record_offline(now)
            self._schedule_dropout_announce()
        else:
            self.dropouts.record_online(now)
            self._cancel_dropout_timer()
            if self._dropout_active:
                # Only announce recovery if a dropout was actually announced -
                # avoids a spurious "reconnected" after a debounced blip or the
                # first connect at startup.
                self._dropout_active = False
                self._announce_reconnected()

    def _schedule_dropout_announce(self) -> None:
        """Announce the dropout only after it has persisted for the debounce
        window - a short blip (e.g. a WiFi hiccup) never raises an alert."""
        self._cancel_dropout_timer()
        if self._dropout_debounce <= 0:
            self._announce_dropout()
            return
        from homeassistant.helpers.event import async_call_later

        self._dropout_timer = async_call_later(
            self.hass, self._dropout_debounce, self._on_dropout_timer
        )

    @callback
    def _on_dropout_timer(self, _now) -> None:  # noqa: ANN001
        self._dropout_timer = None
        if not self.available:  # still down after the debounce window
            self._announce_dropout()

    def _cancel_dropout_timer(self) -> None:
        if self._dropout_timer is not None:
            self._dropout_timer()
            self._dropout_timer = None

    def _announce_dropout(self) -> None:
        from homeassistant.components import persistent_notification

        self._dropout_active = True
        _LOGGER.warning("AIPAI %s (%s) dropped off the network", self.name, self.serial)
        self.hass.bus.async_fire(
            f"{DOMAIN}_dropout",
            {
                "serial": self.serial,
                "name": self.name,
                "last_seen": self.last_seen.isoformat() if self.last_seen else None,
            },
        )
        persistent_notification.async_create(
            self.hass,
            f"{self.name} (serial {self.serial}) has dropped off the network - "
            "it stopped responding. Check its power and WiFi.",
            title="Aquarium light offline",
            notification_id=f"{DOMAIN}_dropout_{self.serial}",
        )

    def _announce_reconnected(self) -> None:
        from homeassistant.components import persistent_notification

        _LOGGER.info("AIPAI %s (%s) is back online", self.name, self.serial)
        self.hass.bus.async_fire(
            f"{DOMAIN}_reconnected", {"serial": self.serial, "name": self.name}
        )
        persistent_notification.async_dismiss(
            self.hass, f"{DOMAIN}_dropout_{self.serial}"
        )


def _road_code(index: int) -> str:
    from .const import ROAD_CODES

    return ROAD_CODES[index]


def _safe_int(value) -> int:  # noqa: ANN001
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0
