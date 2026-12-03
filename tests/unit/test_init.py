"""Tests for __init__.py: runtime_data and the force_backfill service."""
from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import ServiceValidationError

from custom_components.aigues_de_reus.const import (
    CONF_CODIGO_CLIENTE,
    CONF_CONTADOR,
    CONF_CONTRATO,
    CONF_NIF,
    CONF_PASSWORD,
)

# tests/unit/conftest.py stubs the package so __init__.py never runs; load it
# as a submodule so its relative imports still resolve.
_INIT = Path(__file__).resolve().parents[2] / "custom_components/aigues_de_reus/__init__.py"
_spec = importlib.util.spec_from_file_location(
    "custom_components.aigues_de_reus._init", _INIT, submodule_search_locations=None
)
integration = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(integration)

DATA = {
    CONF_NIF: "12345678A",
    CONF_PASSWORD: "secret",
    CONF_CODIGO_CLIENTE: "1",
    CONF_CONTRATO: "9999999",
    CONF_CONTADOR: "X1",
}


def _entry(entry_id, state=ConfigEntryState.LOADED):
    return SimpleNamespace(
        entry_id=entry_id,
        data=DATA,
        state=state,
        runtime_data=SimpleNamespace(
            async_force_backfill=AsyncMock(), client=SimpleNamespace(async_close=AsyncMock())
        ),
        async_on_unload=MagicMock(),
        add_update_listener=MagicMock(),
    )


def _hass(entries):
    hass = MagicMock()
    hass.services.has_service.return_value = False
    hass.config_entries.async_entries.return_value = entries
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    return hass


async def _setup_and_get_service(hass, entry):
    coordinator = MagicMock(async_config_entry_first_refresh=AsyncMock())
    with patch.object(integration, "AiguesDeReusCoordinator", return_value=coordinator), \
         patch.object(integration, "AiguesDeReusClient"):
        assert await integration.async_setup_entry(hass, entry)
    assert entry.runtime_data is coordinator
    return hass.services.async_register.call_args[0][2]


@pytest.mark.asyncio
async def test_service_targets_all_loaded_entries():
    a, b = _entry("a"), _entry("b")
    off = _entry("off", state=ConfigEntryState.NOT_LOADED)
    handler = await _setup_and_get_service(_hass([a, b, off]), _entry("new"))
    await handler(SimpleNamespace(data={}))
    a.runtime_data.async_force_backfill.assert_awaited_once()
    b.runtime_data.async_force_backfill.assert_awaited_once()
    off.runtime_data.async_force_backfill.assert_not_awaited()


@pytest.mark.asyncio
async def test_service_unknown_entry_id_is_a_user_error():
    handler = await _setup_and_get_service(_hass([_entry("a")]), _entry("new"))
    with pytest.raises(ServiceValidationError):
        await handler(SimpleNamespace(data={"entry_id": "nope"}))


@pytest.mark.asyncio
async def test_setup_failure_closes_client_session():
    """A failed first refresh (e.g. reauth) must not leak the aiohttp session."""
    client = MagicMock(async_close=AsyncMock())
    coordinator = MagicMock(
        async_config_entry_first_refresh=AsyncMock(side_effect=RuntimeError("boom"))
    )
    with patch.object(integration, "AiguesDeReusCoordinator", return_value=coordinator), \
         patch.object(integration, "AiguesDeReusClient", return_value=client), \
         pytest.raises(RuntimeError):
        await integration.async_setup_entry(_hass([]), _entry("new"))
    client.async_close.assert_awaited_once()


@pytest.mark.asyncio
async def test_unload_removes_service_only_after_last_entry():
    a, b = _entry("a"), _entry("b")
    hass = _hass([a, b])
    assert await integration.async_unload_entry(hass, a)
    a.runtime_data.client.async_close.assert_awaited_once()
    hass.services.async_remove.assert_not_called()

    hass.config_entries.async_entries.return_value = [b]  # a is gone
    assert await integration.async_unload_entry(hass, b)
    hass.services.async_remove.assert_called_once()
