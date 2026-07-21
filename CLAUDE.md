# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Repository

Home Assistant **custom integration** (HACS, `integration_type: service`, `iot_class: cloud_polling`) that scrapes the Aigües de Reus customer portal (a DotNetNuke / ASP.NET WebForms site) and surfaces hourly water consumption to the HA Energy dashboard. Single-domain repo — the integration lives under `custom_components/aigues_de_reus/`.

User-facing strings (README, sensor names, `strings.json`) are in **Catalan**; code, comments, and log messages are mixed Catalan/English. Keep that style when editing.

## Commands

```bash
pip install -r requirements_test.txt   # one-time setup
pytest                                  # full suite + coverage (configured via pytest.ini)
pytest tests/unit/test_api.py           # one file
pytest tests/unit/test_api.py::test_login_succeeds_with_dnn_form  # one test
pytest -k "backfill"                    # by name
```

`pytest.ini` runs with `-p no:homeassistant`, i.e. **the `pytest-homeassistant-custom-component` plugin is disabled for the unit tests**. `tests/unit/conftest.py` stubs the `custom_components.aigues_de_reus` package so submodules can be imported without executing `__init__.py` (which pulls in voluptuous and HA service plumbing). If you add an integration-style test that needs a real `hass`, put it in a sibling directory (e.g. `tests/integration/`) — it will not inherit the unit conftest stub.

CI (`.github/workflows/test.yml`) runs pytest on Python 3.12 + 3.13, plus `home-assistant/actions/hassfest` and `hacs/action` validation. There is no separate lint step.

## Architecture

Three layers, each with a focused responsibility:

- **`api.py` — `AiguesDeReusClient`**: async HTTP client owning a private `aiohttp.ClientSession` + private `CookieJar` (deliberately not the shared HA session, so the `.DOTNETNUKE` auth cookie can't be clobbered). `async_login()` performs a DNN/ASP.NET WebForms POST: GET the login page, harvest `__VIEWSTATE` / `__EVENTVALIDATION` / `__RequestVerificationToken` hidden inputs via BeautifulSoup, then POST with `__EVENTTARGET` set to the login button name and `X-Requested-With: XMLHttpRequest`. Some DNN tenants only emit the auth cookie on the post-login GET, so there's a follow-up `GET CONTADORES_URL` fallback. `_api_get` retries once on 301/302/401/403 or non-JSON responses (signs of session expiry) by clearing `_authed` and re-logging in.
- **`coordinator.py` — `AiguesDeReusCoordinator`**: `DataUpdateCoordinator` polling on the configured interval. Two modes: incremental (default, last `HISTORICAL_DAYS=3` days) vs. backfill (first run when no statistics exist, or via `force_backfill` service — uses the configured `backfill_days`, default 60). Pushes hourly rows into HA's recorder via `async_add_external_statistics` under `statistic_id = "aigues_de_reus:water_consumption_<contrato>"`. The Energy dashboard reads this external statistic; the regular `sensor.*` entities are informational. **Critical invariant**: `running_sum` is rebuilt from `sum=0` on full rebuild, but on incremental updates it continues from the last stored stat's `sum` and rows ≤ `cutoff` are skipped — `async_add_external_statistics` upserts by `(statistic_id, start)`.
- **`sensor.py` — `AdrSensor`**: thin `CoordinatorEntity` wrappers reading off `CoordinatorData`. All sensors share one `DeviceInfo` keyed by `contrato`. Sensor names are in Catalan and live in `translations/`.
- **`tariff.py`** (pure, no HA deps — unit-testable in isolation): mirrors a real Reus invoice. `total = water + sewer + canon + iva`, each component `= fixed_per_day * days + Σ(tier_price * m3_in_tier)`; IVA applies to water + sewer only (cànon exempt). `TariffConfig.from_options()` flattens the many `CONF_*_TIER*` option keys into ordered `(limit_m3, eur_per_m3)` tuples — `limit==0` means open-ended catch-all, sorted last; a tier with price ≤ 0 is dropped. `calculate_cost(..., cum_m3_before=...)` computes the *marginal* cost of a slice given the period's running cumulative m³, so tier crossings are honored as the billing period fills up.

Cost is opt-in (tariffs enabled in `OptionsFlow`). When on, the coordinator emits a **second external statistic** `aigues_de_reus:water_cost_<contrato>` for the Energy dashboard's "cost" slot, and the `Cost d'avui`/`Cost d'aquest mes` sensors for regular cards. **Important**: those two sensors report the *current* value regardless of window, so only the external `water_cost_*` statistic is window-recalculable — never wire the sensors into the Energy dashboard. Hourly cost stats spread the fixed daily quota across the day (`fixed_per_hour`) plus each hour's marginal variable cost, walking rows chronologically to track `cum_m3_before`.

`config_flow.py` performs a real login during config to discover contracts (`async_get_contracts` parses `<input id="hidContador">` and the `Contrato` `<select>`). Single-contract → entry created directly; multi-contract → second `contract` step. `OptionsFlow` lets the user re-tune `update_interval_hours` (1–24, default 4) and `backfill_days` (7–365, default 60); the update listener in `__init__.py` reloads the entry so changes take effect.

The `force_backfill` service is registered once for the domain (not per-entry) in `async_setup_entry` and removed when the last entry is unloaded; with no `entry_id` argument it triggers backfill on every loaded coordinator.

## Known limitation worth keeping in mind

Multi-contract accounts: the portal exposes only one "active" contract per session — the others appear in the `<select>` but without `codigo_cliente`/`contador`, so they're filtered out at config time. Adding another contract currently requires switching it active in the portal first. A future fix would replay the `__doPostBack` to switch contracts inside `async_get_contracts`.
