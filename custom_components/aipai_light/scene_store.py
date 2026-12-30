"""Persistence for a showing scene so it survives a Home Assistant restart.

A scene (Maintenance light, Viewing / photo) holds the light in manual mode at
a fixed look and hands it back on a timer. If HA restarts while one is showing
and that timer lived only in memory, the tank would sit at the scene - possibly
every channel at 100% - until someone noticed. So what to return to, and when,
is written to .storage; on startup the hub re-arms the timer or, if the
deadline passed while HA was down, hands the light back straight away.
"""
from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import DOMAIN

_STORE_VERSION = 1
_STORE_KEY = f"{DOMAIN}_scenes"
_DATA_KEY = f"{DOMAIN}_scene_store"


class SceneStore:
    """The showing scene per light, keyed by serial."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        self._store: Store = Store(hass, _STORE_VERSION, _STORE_KEY)
        self._data: dict[str, dict[str, Any]] = {}

    async def async_load(self) -> None:
        data = await self._store.async_load()
        self._data = (data or {}).get("scene", {})

    async def _async_write(self) -> None:
        await self._store.async_save({"scene": self._data})

    def get(self, serial: str) -> dict[str, Any] | None:
        return self._data.get(str(serial))

    # Both writers change memory at once and save in the background, so a
    # put() followed by a discard() (or the reverse) can never land out of order.

    def put(
        self, serial: str, name: str, until_iso: str | None,
        prev_mode: str, prev_pct: list[int],
    ) -> None:
        self._data[str(serial)] = {
            "name": name,
            "until": until_iso,          # None = stays until changed
            "prev_mode": prev_mode,
            "prev_pct": list(prev_pct),
        }
        self._hass.async_create_task(self._async_write())

    def discard(self, serial: str) -> None:
        if self._data.pop(str(serial), None) is not None:
            self._hass.async_create_task(self._async_write())


async def async_get_scene_store(hass: HomeAssistant) -> SceneStore:
    store: SceneStore | None = hass.data.get(_DATA_KEY)
    if store is None:
        store = SceneStore(hass)
        await store.async_load()
        hass.data[_DATA_KEY] = store
    return store
