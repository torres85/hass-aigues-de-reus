"""The Aigües de Reus integration."""
from __future__ import annotations

import logging

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv

from .api import AiguesDeReusClient
from .const import (
    CONF_CODIGO_CLIENTE,
    CONF_CONTADOR,
    CONF_CONTRATO,
    CONF_NIF,
    CONF_PASSWORD,
    DOMAIN,
    SERVICE_FORCE_BACKFILL,
)
from .coordinator import AiguesDeReusConfigEntry, AiguesDeReusCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.SENSOR]

FORCE_BACKFILL_SCHEMA = vol.Schema(
    {vol.Optional("entry_id"): cv.string}
)


def _loaded_entries(hass: HomeAssistant) -> list[AiguesDeReusConfigEntry]:
    return [
        e
        for e in hass.config_entries.async_entries(DOMAIN)
        if e.state is ConfigEntryState.LOADED
    ]


async def async_setup_entry(hass: HomeAssistant, entry: AiguesDeReusConfigEntry) -> bool:
    """Set up Aigües de Reus from a config entry."""
    client = AiguesDeReusClient(
        entry.data[CONF_NIF],
        entry.data[CONF_PASSWORD],
        codigo_cliente=entry.data[CONF_CODIGO_CLIENTE],
        contrato=entry.data[CONF_CONTRATO],
        contador=entry.data[CONF_CONTADOR],
    )

    coordinator = AiguesDeReusCoordinator(hass, entry, client)
    try:
        await coordinator.async_config_entry_first_refresh()
    except Exception:
        await client.async_close()
        raise

    entry.runtime_data = coordinator

    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    if not hass.services.has_service(DOMAIN, SERVICE_FORCE_BACKFILL):
        async def _handle_force_backfill(call: ServiceCall) -> None:
            entries = _loaded_entries(hass)
            entry_id = call.data.get("entry_id")
            if entry_id:
                entries = [e for e in entries if e.entry_id == entry_id]
                if not entries:
                    raise ServiceValidationError(
                        f"No hi ha cap entrada d'Aigües de Reus carregada amb entry_id {entry_id}"
                    )
            for e in entries:
                await e.runtime_data.async_force_backfill()

        hass.services.async_register(
            DOMAIN,
            SERVICE_FORCE_BACKFILL,
            _handle_force_backfill,
            schema=FORCE_BACKFILL_SCHEMA,
        )

    return True


async def _async_update_listener(
    hass: HomeAssistant, entry: AiguesDeReusConfigEntry
) -> None:
    """Reload entry when options change so the new interval takes effect."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: AiguesDeReusConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        await entry.runtime_data.client.async_close()
        # This entry still counts as loaded while unloading
        if not [e for e in _loaded_entries(hass) if e.entry_id != entry.entry_id]:
            hass.services.async_remove(DOMAIN, SERVICE_FORCE_BACKFILL)
    return unload_ok
