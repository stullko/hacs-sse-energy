"""SSE Energy integration setup."""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .const import (
    CONF_POINT,
    CONF_STATISTICS_SUFFIX,
    CONF_VAT,
    DEFAULT_VAT,
    DOMAIN,
    OLD_DEFAULT_VAT,
    statistics_suffix,
)
from .coordinator import SseEnergyCoordinator, price_store

PLATFORMS: list[Platform] = [Platform.SENSOR]


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """1.1 -> 1.2: correct the old default VAT, separate statistics of further points."""
    if entry.version > 1:
        return False
    if entry.minor_version < 2:
        def fix_vat(values) -> dict:
            values = dict(values)
            if values.get(CONF_VAT) == OLD_DEFAULT_VAT:  # saved by the options form
                values[CONF_VAT] = DEFAULT_VAT
            return values

        # entries are kept in the order of creation; the first one keeps its statistics
        first = hass.config_entries.async_entries(DOMAIN)[0].entry_id == entry.entry_id
        suffix = "" if first else statistics_suffix(entry.data[CONF_POINT])
        hass.config_entries.async_update_entry(
            entry,
            data={**fix_vat(entry.data), CONF_STATISTICS_SUFFIX: suffix},
            options=fix_vat(entry.options),
            minor_version=2,
        )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    coordinator = SseEnergyCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        coordinator = hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
        if coordinator is not None:
            await hass.async_add_executor_job(coordinator.client.close)
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await price_store(hass, entry.entry_id).async_remove()
