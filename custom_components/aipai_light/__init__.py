"""The AIPAI Aquarium Light integration.

The 'light' device type is verified against real hardware. All other device
types are EXPERIMENTAL / UNVERIFIED - transcribed from the decrypted app but
never tested on a physical unit. See experimental.py and PROTOCOL.md.
"""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady

from .const import (
    CONF_DEVICE_TYPE,
    CONF_DROPOUT_DEBOUNCE,
    CONF_LOCAL_CONTROL,
    CONF_MODEL,
    CONF_NAME,
    CONF_POLL_INTERVAL,
    CONF_SERIAL,
    DEFAULT_DROPOUT_DEBOUNCE,
    DEFAULT_POLL_INTERVAL,
    DEVICE_TYPE_LIGHT,
    DOMAIN,
)
from .experimental import ExperimentalDeviceHub
from .hub import AipaiLightHub

# All platforms are forwarded; each platform decides what (if anything) to
# create for the hub type behind this entry.
PLATFORMS = ["switch", "sensor", "binary_sensor", "number", "select", "button"]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    serial = entry.data[CONF_SERIAL]
    device_type = entry.data.get(CONF_DEVICE_TYPE, DEVICE_TYPE_LIGHT)
    poll = entry.options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL)
    debounce = entry.options.get(CONF_DROPOUT_DEBOUNCE, DEFAULT_DROPOUT_DEBOUNCE)

    if device_type == DEVICE_TYPE_LIGHT:
        # Local (cloud-free) control: if enabled, find the light's LAN IP by
        # serial. If it can't be found, fall back to the cloud so the light still
        # works (with a clear log) rather than failing setup.
        local_ip = None
        if entry.options.get(CONF_LOCAL_CONTROL):
            import logging as _logging

            from .discovery import async_find_ip
            from .night_store import async_get_night_store

            _log = _logging.getLogger(__name__)
            store = await async_get_night_store(hass)
            # Use the last-known IP if we have one (fast startup - no scan). It
            # self-heals: if the light moved, the client re-scans on first failure
            # and caches the new IP. Only scan here when there's nothing cached.
            local_ip = store.get_ip(serial)
            if local_ip:
                _log.info("AIPAI %s: local control at %s (cached)", serial, local_ip)
            else:
                local_ip = await async_find_ip(hass, serial)
                if local_ip:
                    await store.async_set_ip(serial, local_ip)
                    _log.info("AIPAI %s: local control at %s (found)", serial, local_ip)
                else:
                    _log.warning(
                        "AIPAI %s: local control is on but the light wasn't found on "
                        "the network - falling back to cloud for now.", serial
                    )
        hub: AipaiLightHub | ExperimentalDeviceHub = AipaiLightHub(
            hass, serial, model_hint=entry.data.get(CONF_MODEL) or None,
            poll_interval=poll, name=entry.data.get(CONF_NAME) or None,
            local_ip=local_ip, dropout_debounce=debounce,
        )
    else:
        hub = ExperimentalDeviceHub(hass, serial, device_type, poll_interval=poll)

    try:
        await hub.async_connect()
    except OSError as err:
        # Broker unreachable right now — let HA retry setup later.
        raise ConfigEntryNotReady(f"Cannot reach AIPAI broker: {err}") from err

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = hub

    # Re-arm (or revert) any timed lights-off that was pending across a restart -
    # never leave a tank dark because the in-memory timer was lost.
    if device_type == DEVICE_TYPE_LIGHT:
        from .off_store import async_get_off_store

        from .nf_store import async_get_nf_store

        off_store = await async_get_off_store(hass)
        hub.attach_off_store(off_store)
        nf_store = await async_get_nf_store(hass)
        hub.attach_nf_store(nf_store)
        nf_pending = nf_store.get(serial)

        # A scene that was showing: re-adopt it (and its return timer). If its
        # deadline passed while HA was down, the light is handed back below.
        from .scene_store import async_get_scene_store

        scene_store = await async_get_scene_store(hass)
        hub.attach_scene_store(scene_store)
        scene_pending = scene_store.get(serial)
        scene_live = bool(scene_pending) and await hub.async_restore_scene(scene_pending)

        pending = off_store.get(serial)
        if pending:
            # A night feed or scene showing on top of the lights-off must not be
            # blanked.
            await hub.async_restore_off(
                pending, covered=bool(nf_pending) or scene_live
            )
        elif scene_pending and not scene_live:
            hub.restore_base_when_ready()

        from .night_store import async_get_night_store

        night_store = await async_get_night_store(hass)
        hub.attach_night_store(night_store)

        # Re-adopt an in-progress acclimation ramp across a restart.
        acclim_pending = night_store.get_acclim(serial)
        if acclim_pending:
            await hub.async_restore_acclimation(acclim_pending)

        # Re-adopt moon sync across a restart.
        moon_pending = night_store.get_moon(serial)
        if moon_pending and moon_pending.get("sync"):
            await hub.async_restore_moon(moon_pending)

        # Re-adopt an active night-feeding (manual red look) across a restart, so
        # the switch state is right and turning it off restores the prior look.
        if nf_pending:
            await hub.async_restore_night_feed(nf_pending)

    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    if device_type == DEVICE_TYPE_LIGHT:
        from .panel import async_register_card, async_register_panel
        from .services import async_register_services

        async_register_services(hass)
        await async_register_panel(hass)
        await async_register_card(hass)
    return True


async def _async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the entry when its options (e.g. poll interval) change."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hub = hass.data[DOMAIN].pop(entry.entry_id)
        await hub.async_disconnect()
    return unload_ok
