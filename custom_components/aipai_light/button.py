"""Button platform: persist-levels, restart, and force-refresh."""
from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_SCENE_RETURN, DEFAULT_SCENE_RETURN, DOMAIN
from .hub import AipaiLightHub


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    hub = hass.data[DOMAIN][entry.entry_id]
    if isinstance(hub, AipaiLightHub):
        async_add_entities([
            AipaiPersistButton(hub),
            AipaiRestartButton(hub),
            AipaiRefreshButton(hub),
            AipaiReapplyScheduleButton(hub),
            AipaiAcceptScheduleButton(hub),
            AipaiMaintenanceSceneButton(hub, entry),
            AipaiViewingSceneButton(hub, entry),
            AipaiEndSceneButton(hub, entry),
            AipaiStormButton(hub, entry),
        ])
        return
    from .experimental import ExperimentalDeviceHub
    from .experimental_entities import build_entities

    if isinstance(hub, ExperimentalDeviceHub):
        entities = build_entities(hub, "button")
        entities.append(ExpRefreshButton(hub))
        async_add_entities(entities)


class _AipaiButtonBase(ButtonEntity):
    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG  # keep out of the main dashboard

    def __init__(self, hub: AipaiLightHub) -> None:
        self._hub = hub
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, hub.serial)})
        hub.register_entity(self)

    @property
    def available(self) -> bool:
        return self._hub.available


class AipaiPersistButton(_AipaiButtonBase):
    _attr_name = "Save levels to device"
    _attr_icon = "mdi:content-save"

    def __init__(self, hub: AipaiLightHub) -> None:
        super().__init__(hub)
        self._attr_unique_id = f"{hub.serial}_persist"

    async def async_press(self) -> None:
        self._hub.persist_levels()


class AipaiRestartButton(_AipaiButtonBase):
    _attr_name = "Restart"
    _attr_icon = "mdi:restart"

    def __init__(self, hub: AipaiLightHub) -> None:
        super().__init__(hub)
        self._attr_unique_id = f"{hub.serial}_restart"

    async def async_press(self) -> None:
        self._hub.restart()


class AipaiRefreshButton(_AipaiButtonBase):
    _attr_name = "Refresh state"
    _attr_icon = "mdi:refresh"

    def __init__(self, hub: AipaiLightHub) -> None:
        super().__init__(hub)
        self._attr_unique_id = f"{hub.serial}_refresh"

    async def async_press(self) -> None:
        self._hub.request_refresh()


class AipaiReapplyScheduleButton(_AipaiButtonBase):
    """Put the schedule Home Assistant last wrote back on the light - the fix
    when "Schedule out of sync" is on and the change was not wanted."""

    _attr_name = "Re-apply schedule"
    _attr_icon = "mdi:calendar-sync"

    def __init__(self, hub: AipaiLightHub) -> None:
        super().__init__(hub)
        self._attr_unique_id = f"{hub.serial}_schedule_reapply"

    async def async_press(self) -> None:
        await self._hub.async_reapply_schedule()


class AipaiAcceptScheduleButton(_AipaiButtonBase):
    """Accept the schedule that is on the light now as the one Home Assistant
    tracks - for when it was changed on purpose from outside."""

    _attr_name = "Keep light's schedule"
    _attr_icon = "mdi:calendar-check"

    def __init__(self, hub: AipaiLightHub) -> None:
        super().__init__(hub)
        self._attr_unique_id = f"{hub.serial}_schedule_accept"

    async def async_press(self) -> None:
        await self._hub.async_accept_schedule()


class _AipaiSceneButton(ButtonEntity):
    """Base for the user-facing scene buttons (shown on the dashboard, not under
    diagnostics). Each sets a fixed look in manual mode and hands the light back
    by itself after the "Scene auto-return" time set under Configure (or when
    End scene is pressed)."""

    _attr_should_poll = False
    _attr_has_entity_name = True

    def __init__(self, hub: AipaiLightHub, entry: ConfigEntry) -> None:
        self._hub = hub
        self._entry = entry
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, hub.serial)})
        hub.register_entity(self)

    @property
    def available(self) -> bool:
        return self._hub.available

    _scene = "scene"   # reported by the Controlled by sensor while it shows

    def _levels(self) -> list[int]:
        raise NotImplementedError

    async def async_press(self) -> None:
        minutes = int(self._entry.options.get(CONF_SCENE_RETURN, DEFAULT_SCENE_RETURN))
        self._hub.apply_scene(self._levels(), self._scene, minutes)


class AipaiMaintenanceSceneButton(_AipaiSceneButton):
    """All channels full - maximum visibility for tank maintenance."""

    _attr_name = "Maintenance light"
    _attr_icon = "mdi:wrench"
    _scene = "maintenance"

    def __init__(self, hub: AipaiLightHub, entry: ConfigEntry) -> None:
        super().__init__(hub, entry)
        self._attr_unique_id = f"{hub.serial}_scene_maintenance"

    def _levels(self) -> list[int]:
        return self._hub.scene_levels(self._scene)


class AipaiViewingSceneButton(_AipaiSceneButton):
    """A bright, spectrally balanced look for viewing / phone photos - derived
    from the same channel weighting the schedule presets use, not a canned guess."""

    _attr_name = "Viewing / photo"
    _attr_icon = "mdi:camera"
    _scene = "viewing"

    def __init__(self, hub: AipaiLightHub, entry: ConfigEntry) -> None:
        super().__init__(hub, entry)
        self._attr_unique_id = f"{hub.serial}_scene_viewing"

    def _levels(self) -> list[int]:
        return self._hub.scene_levels(self._scene)


class AipaiEndSceneButton(_AipaiSceneButton):
    """Hand the light back from a scene now, without waiting for its timer:
    to the schedule, the manual levels it had, or dark if a timed lights-off is
    still running. Does nothing when no scene is showing."""

    _attr_name = "End scene"
    _attr_icon = "mdi:restore"

    def __init__(self, hub: AipaiLightHub, entry: ConfigEntry) -> None:
        super().__init__(hub, entry)
        self._attr_unique_id = f"{hub.serial}_scene_end"

    def _levels(self) -> list[int]:  # unused; async_press is overridden
        return []

    async def async_press(self) -> None:
        await self._hub.async_end_scene()


class AipaiStormButton(_AipaiSceneButton):
    """Run a brief lightning storm now, then resume the schedule."""

    _attr_name = "Lightning storm"
    _attr_icon = "mdi:weather-lightning"

    def __init__(self, hub: AipaiLightHub, entry: ConfigEntry) -> None:
        super().__init__(hub, entry)
        self._attr_unique_id = f"{hub.serial}_storm"

    def _levels(self) -> list[int]:  # unused; async_press is overridden
        return []

    async def async_press(self) -> None:
        # Background task: the storm runs for ~20s and must not block the press.
        self._hub.hass.async_create_background_task(
            self._hub.async_run_storm(), name=f"aipai_storm_{self._hub.serial}"
        )


class ExpRefreshButton(ButtonEntity):
    """Refresh button for experimental (non-light) devices."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_name = "Refresh state"
    _attr_icon = "mdi:refresh"

    def __init__(self, hub) -> None:  # noqa: ANN001
        self._hub = hub
        self._attr_unique_id = f"{hub.serial}_refresh"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, hub.serial)})
        hub.register_entity(self)

    @property
    def available(self) -> bool:
        return self._hub.available

    async def async_press(self) -> None:
        self._hub.request_refresh()
