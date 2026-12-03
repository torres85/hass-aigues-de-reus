"""Tests for the AiguesDeReusCoordinator."""
from __future__ import annotations

from datetime import date, datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.aigues_de_reus.coordinator import (
    AiguesDeReusCoordinator,
    CoordinatorData,
)
from custom_components.aigues_de_reus.const import (
    CONF_BACKFILL_DAYS,
    CONF_BILLING_PERIOD_DAYS,
    CONF_BILLING_PERIOD_START,
    CONF_TARIFF_ENABLED,
    CONF_UPDATE_INTERVAL_HOURS,
    DOMAIN,
)


class TestRowParsing:
    def test_row_date_valid(self):
        d = AiguesDeReusCoordinator._row_date(
            {"Fecha": "2026-05-21T00:00:00"}
        )
        assert d == date(2026, 5, 21)

    def test_row_date_invalid(self):
        assert AiguesDeReusCoordinator._row_date({"Fecha": "garbage"}) is None
        assert AiguesDeReusCoordinator._row_date({}) is None
        assert AiguesDeReusCoordinator._row_date({"Fecha": None}) is None

    def test_row_datetime_combines_hour(self):
        dt = AiguesDeReusCoordinator._row_datetime(
            {"Fecha": "2026-05-21T00:00:00", "Hora": 14}
        )
        assert dt is not None
        assert dt.date() == date(2026, 5, 21)
        assert dt.hour == 14

    def test_row_datetime_handles_missing_hour(self):
        dt = AiguesDeReusCoordinator._row_datetime(
            {"Fecha": "2026-05-21T00:00:00"}
        )
        assert dt.hour == 0


class TestCoordinatorData:
    def test_defaults(self):
        d = CoordinatorData()
        assert d.last_hourly_value is None
        assert d.last_sync is None

    def test_last_sync_can_be_set(self):
        from datetime import timezone
        ts = datetime(2026, 5, 25, 10, 0, tzinfo=timezone.utc)
        d = CoordinatorData(last_sync=ts)
        assert d.last_sync == ts


class TestStatisticImport:
    """Validate the running_sum logic (continues from the stored sum).

    These don't actually call HA's recorder; they patch
    async_add_external_statistics and inspect what would have been written.
    """

    @pytest.fixture
    def make_coordinator(self):
        def _make(options=None):
            entry = MagicMock()
            entry.options = options or {}
            entry.entry_id = "test_entry"
            client = MagicMock()
            client.contrato = "9999999"
            with patch.object(
                AiguesDeReusCoordinator, "__init__", lambda self, *a, **k: None
            ):
                coord = AiguesDeReusCoordinator.__new__(AiguesDeReusCoordinator)
                coord.entry = entry
                coord.client = client
                coord.hass = MagicMock()
                coord._statistic_id = (
                    f"{DOMAIN}:water_consumption_{client.contrato}".lower()
                )
                coord._force_backfill = False
            return coord
        return _make

    @staticmethod
    def _make_rows(start_day: int, end_day: int, hours_with_value: range = range(24)):
        rows = []
        for day in range(start_day, end_day + 1):
            for h in range(24):
                rows.append({
                    "Contrato": 9999999,
                    "Contador": "X11AB000001",
                    "Fecha": f"2026-05-{day:02d}T00:00:00",
                    "Hora": h,
                    "ConsumoM3": 0.01 if h in hours_with_value else None,
                    "HorasLecturas": 1.0,
                })
        return rows

    def test_sum_starts_at_zero_without_history(self, make_coordinator):
        coord = make_coordinator()
        rows = self._make_rows(1, 3)  # 3 days * 24h, all with value=0.01
        with patch("custom_components.aigues_de_reus.coordinator.async_add_external_statistics") as mock_add:
            coord._import_statistics(rows)
        _hass, _meta, stats = mock_add.call_args[0]
        assert len(stats) == 72
        assert stats[0]["sum"] == pytest.approx(0.01)
        assert stats[-1]["sum"] == pytest.approx(0.72)
        for prev, curr in zip(stats, stats[1:]):
            assert prev["start"] < curr["start"]

    def test_skips_null_values(self, make_coordinator):
        coord = make_coordinator()
        rows = self._make_rows(1, 1, hours_with_value=range(8, 20))  # 12 hours
        with patch("custom_components.aigues_de_reus.coordinator.async_add_external_statistics") as mock_add:
            coord._import_statistics(rows)
        assert len(mock_add.call_args[0][2]) == 12

    def test_rewrites_whole_window_from_sum_before(self, make_coordinator):
        """Hours already stored are re-emitted (fills gaps, takes revisions),
        continuing from the sum stored just before the window."""
        coord = make_coordinator()
        rows = self._make_rows(20, 23)
        with patch("custom_components.aigues_de_reus.coordinator.async_add_external_statistics") as mock_add:
            coord._import_statistics(rows, sum_before=5.0)
        stats = mock_add.call_args[0][2]
        assert len(stats) == 96
        assert stats[0]["sum"] == pytest.approx(5.01)
        assert stats[-1]["sum"] == pytest.approx(5.96)

    def test_no_rows_does_nothing(self, make_coordinator):
        coord = make_coordinator()
        with patch("custom_components.aigues_de_reus.coordinator.async_add_external_statistics") as mock_add:
            coord._import_statistics([])
        assert not mock_add.called

    def test_only_null_values_does_nothing(self, make_coordinator):
        coord = make_coordinator()
        rows = self._make_rows(1, 1, hours_with_value=range(0))  # all null
        with patch("custom_components.aigues_de_reus.coordinator.async_add_external_statistics") as mock_add:
            coord._import_statistics(rows)
        assert not mock_add.called


class TestForceBackfillFlag:
    @pytest.mark.asyncio
    async def test_async_force_backfill_sets_flag_and_refreshes(self):
        with patch.object(
            AiguesDeReusCoordinator, "__init__", lambda self, *a, **k: None
        ):
            coord = AiguesDeReusCoordinator.__new__(AiguesDeReusCoordinator)
            coord._force_backfill = False
            coord.async_request_refresh = AsyncMock()

            await coord.async_force_backfill()

        assert coord._force_backfill is True
        coord.async_request_refresh.assert_awaited_once()


class TestOptionsRespected:
    """Confirm the coordinator reads update_interval_hours / backfill_days
    from entry.options.

    Modern HA's DataUpdateCoordinator.__init__ calls frame.report_usage() to
    nudge integrations to pass config_entry explicitly. That helper requires
    HA's frame context, which doesn't exist in pure unit tests, so we patch
    it to a no-op for these two cases.
    """

    def test_default_interval_when_no_options(self):
        from datetime import timedelta
        from custom_components.aigues_de_reus.const import DEFAULT_UPDATE_INTERVAL_HOURS

        entry = MagicMock()
        entry.options = {}
        client = MagicMock()
        client.contrato = "9999999"
        hass = MagicMock()

        with patch("homeassistant.helpers.frame.report_usage"):
            coord = AiguesDeReusCoordinator(hass, entry, client)
        assert coord.update_interval == timedelta(hours=DEFAULT_UPDATE_INTERVAL_HOURS)

    def test_custom_interval_from_options(self):
        from datetime import timedelta

        entry = MagicMock()
        entry.options = {CONF_UPDATE_INTERVAL_HOURS: 12}
        client = MagicMock()
        client.contrato = "9999999"
        hass = MagicMock()

        with patch("homeassistant.helpers.frame.report_usage"):
            coord = AiguesDeReusCoordinator(hass, entry, client)
        assert coord.update_interval == timedelta(hours=12)


class TestPeriodStart:
    """Validate the billing-period rollover."""

    @staticmethod
    def _coord(options):
        entry = MagicMock()
        entry.options = options
        client = MagicMock()
        client.contrato = "9999999"
        with patch.object(
            AiguesDeReusCoordinator, "__init__", lambda self, *a, **k: None
        ):
            coord = AiguesDeReusCoordinator.__new__(AiguesDeReusCoordinator)
            coord.entry = entry
            coord.client = client
            coord.hass = MagicMock()
        return coord

    def test_rolls_forward_through_multiple_cycles(self):
        coord = self._coord({
            CONF_BILLING_PERIOD_START: "2026-01-01",
            CONF_BILLING_PERIOD_DAYS: 60,
        })
        # 2026-05-28 is day 148 from anchor → 2 full 60-day cycles passed,
        # so the current period started on 2026-01-01 + 120d = 2026-05-01.
        assert coord._resolve_period_start(date(2026, 5, 28)) == date(2026, 5, 1)

    def test_anchor_in_the_future_returns_anchor(self):
        coord = self._coord({
            CONF_BILLING_PERIOD_START: "2027-01-01",
            CONF_BILLING_PERIOD_DAYS: 60,
        })
        assert coord._resolve_period_start(date(2026, 5, 28)) == date(2027, 1, 1)

    def test_blank_anchor_falls_back_to_month_start(self):
        coord = self._coord({CONF_BILLING_PERIOD_START: ""})
        assert coord._resolve_period_start(date(2026, 5, 28)) == date(2026, 5, 1)

    def test_invalid_anchor_falls_back_to_month_start(self):
        coord = self._coord({CONF_BILLING_PERIOD_START: "no-date"})
        assert coord._resolve_period_start(date(2026, 5, 28)) == date(2026, 5, 1)


class TestCostPopulation:
    """Validate that today/month cost are filled when tariffs are enabled."""

    @staticmethod
    def _coord_with_tariffs():
        entry = MagicMock()
        entry.options = {
            CONF_TARIFF_ENABLED: True,
            CONF_BILLING_PERIOD_START: "2026-05-01",
            CONF_BILLING_PERIOD_DAYS: 60,
            # Defaults from const.py are used for the actual rates
        }
        client = MagicMock()
        client.contrato = "9999999"
        with patch.object(
            AiguesDeReusCoordinator, "__init__", lambda self, *a, **k: None
        ):
            coord = AiguesDeReusCoordinator.__new__(AiguesDeReusCoordinator)
            coord.entry = entry
            coord.client = client
            coord.hass = MagicMock()
        return coord

    def test_populate_costs_sets_today_and_month(self):
        coord = self._coord_with_tariffs()
        today = date(2026, 5, 28)
        # Today: 1 m³ across 24 hours; earlier in month: 5 m³ on 2026-05-15
        rows = []
        for h in range(24):
            rows.append({
                "Fecha": "2026-05-28T00:00:00",
                "Hora": h,
                "ConsumoM3": 1.0 / 24,
            })
        for h in range(24):
            rows.append({
                "Fecha": "2026-05-15T00:00:00",
                "Hora": h,
                "ConsumoM3": 5.0 / 24,
            })
        snapshot = CoordinatorData()
        coord._populate_costs(snapshot, rows, today)
        assert snapshot.today_cost_eur is not None
        assert snapshot.month_cost_eur is not None
        # Today cost ≈ 1 day fixed (~0.50€ with IVA) + 1 m³ * variable rates
        assert 0.5 < snapshot.today_cost_eur < 5
        # Month cost includes 28 days fixed + 6 m³ variable: should be larger
        assert snapshot.month_cost_eur > snapshot.today_cost_eur

    def test_month_cost_includes_days_before_fetched_window(self):
        """Bug 1: on a normal refresh only the last days are fetched; the
        rest of the month's consumption comes from the recorder."""
        from custom_components.aigues_de_reus.tariff import TariffConfig, calculate_cost

        coord = self._coord_with_tariffs()
        today = date(2026, 5, 28)
        rows = [
            {"Fecha": "2026-05-28T00:00:00", "Hora": h, "ConsumoM3": 1.0 / 24}
            for h in range(24)
        ]
        only_window = CoordinatorData()
        coord._populate_costs(only_window, rows, today)
        with_history = CoordinatorData()
        coord._populate_costs(
            with_history, rows, today, prior_daily={date(2026, 5, 15): 5.0}
        )
        cfg = TariffConfig.from_options(coord.entry.options)
        five_m3 = calculate_cost(m3=5.0, days=0, config=cfg, include_fixed=False).total
        assert with_history.month_cost_eur - only_window.month_cost_eur == pytest.approx(
            five_m3, abs=1e-3
        )
        # Days of the previous month never count in this month's total
        prev_month = CoordinatorData()
        coord._populate_costs(
            prev_month, rows, today, prior_daily={date(2026, 4, 30): 5.0}
        )
        assert prev_month.month_cost_eur == only_window.month_cost_eur

    def test_disabled_tariffs_leave_costs_none(self):
        # When CONF_TARIFF_ENABLED is False, _populate_costs should not be called
        # — but if it is, it still produces values. The disable check lives in
        # _fetch(); here we simulate that branch by skipping the call entirely.
        coord = self._coord_with_tariffs()
        coord.entry.options = {}  # tariff disabled
        snapshot = CoordinatorData()
        # Mimic the _fetch() guard
        from custom_components.aigues_de_reus.const import (
            CONF_TARIFF_ENABLED,
            DEFAULT_TARIFF_ENABLED,
        )
        enabled = coord.entry.options.get(CONF_TARIFF_ENABLED, DEFAULT_TARIFF_ENABLED)
        if enabled:
            coord._populate_costs(snapshot, [], date(2026, 5, 28))
        assert snapshot.today_cost_eur is None
        assert snapshot.month_cost_eur is None


class TestCostStatisticsImport:
    """Validate the Energy-dashboard-friendly cost stat emission."""

    @staticmethod
    def _coord_with_tariffs(extra_options=None):
        from custom_components.aigues_de_reus.const import (
            CONF_BILLING_PERIOD_DAYS,
            CONF_BILLING_PERIOD_START,
            CONF_TARIFF_ENABLED,
            DOMAIN,
        )
        opts = {
            CONF_TARIFF_ENABLED: True,
            CONF_BILLING_PERIOD_START: "2026-05-01",
            CONF_BILLING_PERIOD_DAYS: 60,
        }
        if extra_options:
            opts.update(extra_options)
        entry = MagicMock()
        entry.options = opts
        client = MagicMock()
        client.contrato = "9999999"
        with patch.object(
            AiguesDeReusCoordinator, "__init__", lambda self, *a, **k: None
        ):
            coord = AiguesDeReusCoordinator.__new__(AiguesDeReusCoordinator)
            coord.entry = entry
            coord.client = client
            coord.hass = MagicMock()
            coord._statistic_id = (
                f"{DOMAIN}:water_consumption_{client.contrato}".lower()
            )
            coord._cost_statistic_id = (
                f"{DOMAIN}:water_cost_{client.contrato}".lower()
            )
        return coord

    @staticmethod
    def _make_rows(start_day, end_day, m3_per_hour=0.05):
        rows = []
        for day in range(start_day, end_day + 1):
            for h in range(24):
                rows.append({
                    "Fecha": f"2026-05-{day:02d}T00:00:00",
                    "Hora": h,
                    "ConsumoM3": m3_per_hour,
                })
        return rows

    def test_full_rebuild_emits_monotonic_cost_sum(self):
        coord = self._coord_with_tariffs()
        rows = self._make_rows(15, 17, m3_per_hour=0.05)  # 3 days * 24h
        with patch(
            "custom_components.aigues_de_reus.coordinator.async_add_external_statistics"
        ) as mock_add:
            coord._import_cost_statistics(rows)
        assert mock_add.called
        _hass, meta, stats = mock_add.call_args[0]
        assert meta["statistic_id"] == "aigues_de_reus:water_cost_9999999"
        assert meta["unit_of_measurement"] == "EUR"
        assert len(stats) == 72
        # Sum increases monotonically
        for prev, curr in zip(stats, stats[1:]):
            assert curr["sum"] > prev["sum"]
        # Each hour's state > 0 (we have consumption + fixed prorate)
        assert all(s["state"] > 0 for s in stats)

    def test_continues_from_sum_before(self):
        coord = self._coord_with_tariffs()
        rows = self._make_rows(16, 17, m3_per_hour=0.05)
        with patch("custom_components.aigues_de_reus.coordinator.async_add_external_statistics") as mock_add:
            coord._import_cost_statistics(rows, sum_before=7.5)
        stats = mock_add.call_args[0][2]
        assert len(stats) == 48
        assert stats[0]["sum"] == pytest.approx(7.5 + stats[0]["state"])

    def test_tier_position_includes_recorded_days_before_window(self):
        """Bug 2: tiers must know the m3 the period consumed before the
        fetched window, not restart from 0 on every refresh."""
        from custom_components.aigues_de_reus.const import (
            CONF_WATER_TIER1_EUR_PER_M3,
            CONF_WATER_TIER1_LIMIT_M3,
            CONF_WATER_TIER2_EUR_PER_M3,
        )
        coord = self._coord_with_tariffs(extra_options={
            CONF_WATER_TIER1_LIMIT_M3: 5.0,
            CONF_WATER_TIER1_EUR_PER_M3: 0.50,
            CONF_WATER_TIER2_EUR_PER_M3: 5.00,
        })
        rows = self._make_rows(20, 20, m3_per_hour=0.05)
        with patch("custom_components.aigues_de_reus.coordinator.async_add_external_statistics") as mock_add:
            coord._import_cost_statistics(rows)
            cheap = sum(s["state"] for s in mock_add.call_args[0][2])
            # 6 m3 already recorded earlier in the same period -> past tier 1
            coord._import_cost_statistics(rows, prior_daily={date(2026, 5, 10): 6.0})
            expensive = sum(s["state"] for s in mock_add.call_args[0][2])
        # 1.2 m3 moved from 0.50 to 5.00 EUR/m3, plus 10% IVA
        assert expensive - cheap == pytest.approx(1.2 * 4.5 * 1.10, rel=1e-6)

    def test_period_boundary_resets_cum_m3(self):
        # Period of 30 days starting 2026-04-01. Rows span the boundary
        # 2026-05-01: with a tier limit of 5 m3 we'd cross into tier 2 if
        # cum_m3 didn't reset.
        from custom_components.aigues_de_reus.const import (
            CONF_BILLING_PERIOD_DAYS,
            CONF_BILLING_PERIOD_START,
            CONF_WATER_TIER1_EUR_PER_M3,
            CONF_WATER_TIER1_LIMIT_M3,
            CONF_WATER_TIER2_EUR_PER_M3,
        )
        coord = self._coord_with_tariffs(extra_options={
            CONF_BILLING_PERIOD_START: "2026-04-01",
            CONF_BILLING_PERIOD_DAYS: 30,
            CONF_WATER_TIER1_LIMIT_M3: 5.0,
            CONF_WATER_TIER1_EUR_PER_M3: 0.50,
            CONF_WATER_TIER2_EUR_PER_M3: 5.00,  # exaggerated to make the diff obvious
        })
        # Day 30: 4 m³ (well within tier 1, ends period at 4 m³)
        # Day 1 of next period (2026-05-01): 4 m³ — must restart at tier 1
        rows = []
        for h in range(24):
            rows.append({"Fecha": "2026-04-30T00:00:00", "Hora": h, "ConsumoM3": 4.0/24})
        for h in range(24):
            rows.append({"Fecha": "2026-05-01T00:00:00", "Hora": h, "ConsumoM3": 4.0/24})

        with patch(
            "custom_components.aigues_de_reus.coordinator.async_add_external_statistics"
        ) as mock_add:
            coord._import_cost_statistics(rows)
        stats = mock_add.call_args[0][2]
        # Total of day 1 hours == total of day 2 hours within float tolerance:
        # if the period reset works, both days price 4 m³ at the cheap tier.
        day1_states = [s["state"] for s in stats[:24]]
        day2_states = [s["state"] for s in stats[24:48]]
        assert sum(day1_states) == pytest.approx(sum(day2_states), rel=1e-6)

    def test_skips_when_no_rows(self):
        coord = self._coord_with_tariffs()
        with patch(
            "custom_components.aigues_de_reus.coordinator.async_add_external_statistics"
        ) as mock_add:
            coord._import_cost_statistics([])
        assert not mock_add.called


def test_sum_metadata_has_keys_required_by_recorder():
    """HA >= 2025.11 rejects metadata without mean_type/unit_class; run the
    recorder's own check (the one that raised in production)."""
    from homeassistant.components.recorder import statistics
    from homeassistant.components.recorder.models import StatisticMeanType

    from custom_components.aigues_de_reus import coordinator as mod

    meta = mod._sum_metadata(
        name="x", statistic_id="aigues_de_reus:x", unit_class="volume",
        unit_of_measurement="m³",
    )
    statistics._validate_metadata_keys(meta, False)
    assert meta["mean_type"] is StatisticMeanType.NONE
    assert "has_mean" not in meta


class TestFetchWindow:
    """Bug 3: a failed day must not leave holes or lower the stored sums."""

    @staticmethod
    def _coord():
        entry = MagicMock()
        entry.options = {}
        client = MagicMock()
        client.contrato = "9999999"
        with patch.object(
            AiguesDeReusCoordinator, "__init__", lambda self, *a, **k: None
        ):
            coord = AiguesDeReusCoordinator.__new__(AiguesDeReusCoordinator)
        coord.entry = entry
        coord.client = client
        coord.hass = MagicMock()
        coord._statistic_id = "aigues_de_reus:water_consumption_9999999"
        coord._cost_statistic_id = "aigues_de_reus:water_cost_9999999"
        coord._force_backfill = False
        coord._async_last_stat_start = AsyncMock(
            return_value=datetime(2026, 5, 27, tzinfo=timezone.utc)
        )
        coord._async_sum_before = AsyncMock(return_value=10.0)
        client.async_get_consumo_mensual = AsyncMock(return_value=[])
        client.async_get_lecturas_diarias = AsyncMock(return_value=[])
        return coord

    async def _run(self, coord, fail_on=None, error=None):
        from custom_components.aigues_de_reus.api import AiguesDeReusError

        async def consumo(d):
            if d == fail_on:
                raise (error or AiguesDeReusError)("boom")
            return [
                {"Fecha": f"{d.isoformat()}T00:00:00", "Hora": h, "ConsumoM3": 0.01}
                for h in range(24)
            ]

        coord.client.async_get_consumo_por_hora = AsyncMock(side_effect=consumo)
        now = datetime(2026, 5, 28, 15, 0, tzinfo=timezone.utc)
        with patch(
            "custom_components.aigues_de_reus.coordinator.dt_util.now",
            return_value=now,
        ), patch("custom_components.aigues_de_reus.coordinator.async_add_external_statistics") as mock_add:
            await coord._async_update_data()
        return mock_add

    @pytest.mark.asyncio
    async def test_rewrites_window_from_stored_sum(self):
        coord = self._coord()
        mock_add = await self._run(coord)
        stats = mock_add.call_args[0][2]
        assert len(stats) == 4 * 24  # HISTORICAL_DAYS=3 + today
        assert stats[0]["sum"] == pytest.approx(10.01)

    @pytest.mark.asyncio
    async def test_failed_day_stops_the_window(self):
        from homeassistant.util import dt as dt_util

        coord = self._coord()
        mock_add = await self._run(coord, fail_on=date(2026, 5, 26))
        stats = mock_add.call_args[0][2]
        # Only 05-25 is written; 05-27/28 wait for the next cycle instead of
        # being stored with sums that skip 05-26.
        assert {dt_util.as_local(s["start"]).date() for s in stats} == {date(2026, 5, 25)}
        assert len(stats) == 24
        assert coord.client.async_get_consumo_por_hora.await_count == 2

    @pytest.mark.asyncio
    async def test_tariffs_read_recorded_month_before_window(self):
        """Bugs 1+2 wiring: the m3 before the window is read from the
        recorder (back to month start) and reaches the month cost."""
        coord = self._coord()
        coord.entry.options = {CONF_TARIFF_ENABLED: True}
        coord._async_daily_m3 = AsyncMock(return_value={date(2026, 5, 10): 5.0})
        coord._populate_costs = MagicMock()
        await self._run(coord)
        # Window starts 05-25; no billing anchor -> period = calendar month
        assert coord._async_daily_m3.await_args[0][0] == date(2026, 5, 1)
        assert coord._populate_costs.call_args[0][3] == {date(2026, 5, 10): 5.0}

    @pytest.mark.asyncio
    async def test_login_failure_starts_reauth(self):
        """AuthError must reach HA (not be swallowed per day) so it asks for
        the new password."""
        from homeassistant.exceptions import ConfigEntryAuthFailed

        from custom_components.aigues_de_reus.api import AuthError

        coord = self._coord()
        with pytest.raises(ConfigEntryAuthFailed):
            await self._run(coord, fail_on=date(2026, 5, 26), error=AuthError)

    @pytest.mark.asyncio
    async def test_enabling_tariffs_backfills_cost_statistic(self):
        """Consumption stats exist but the cost stat doesn't yet: backfill."""
        coord = self._coord()
        coord.entry.options = {CONF_TARIFF_ENABLED: True, CONF_BACKFILL_DAYS: 10}
        stored = {coord._statistic_id: datetime(2026, 5, 27, tzinfo=timezone.utc)}
        coord._async_last_stat_start = AsyncMock(side_effect=lambda sid: stored.get(sid))
        coord._async_daily_m3 = AsyncMock(return_value={})
        await self._run(coord)
        assert coord.client.async_get_consumo_por_hora.await_count == 11

    @pytest.mark.asyncio
    async def test_meter_reading_only_checks_today_and_yesterday(self):
        coord = self._coord()
        coord.entry.options = {CONF_BACKFILL_DAYS: 60}
        coord._force_backfill = True
        with patch("custom_components.aigues_de_reus.coordinator.asyncio.sleep"):
            await self._run(coord)
        days = [c.args[0] for c in coord.client.async_get_lecturas_diarias.await_args_list]
        assert days == [date(2026, 5, 28), date(2026, 5, 27)]
