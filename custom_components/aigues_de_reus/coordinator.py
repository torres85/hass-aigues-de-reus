"""DataUpdateCoordinator for Aigües de Reus."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any

from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistic_during_period,
    statistics_during_period,
)
from homeassistant.components.recorder import get_instance
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import AiguesDeReusClient, AiguesDeReusError, AuthError
from .const import (
    CONF_BACKFILL_DAYS,
    CONF_BILLING_PERIOD_DAYS,
    CONF_BILLING_PERIOD_START,
    CONF_TARIFF_ENABLED,
    CONF_UPDATE_INTERVAL_HOURS,
    DEFAULT_BACKFILL_DAYS,
    DEFAULT_BILLING_PERIOD_DAYS,
    DEFAULT_TARIFF_ENABLED,
    DEFAULT_UPDATE_INTERVAL_HOURS,
    DOMAIN,
    HISTORICAL_DAYS,
)
from .tariff import TariffConfig, calculate_cost

_LOGGER = logging.getLogger(__name__)


@dataclass
class CoordinatorData:
    """Snapshot exposed to entities."""

    last_hourly_value: float | None = None
    last_hourly_at: datetime | None = None
    today_consumption_m3: float | None = None
    month_consumption_m3: float | None = None
    last_meter_reading: float | None = None
    last_meter_reading_at: datetime | None = None
    last_sync: datetime | None = None
    today_cost_eur: float | None = None
    month_cost_eur: float | None = None


type AiguesDeReusConfigEntry = ConfigEntry[AiguesDeReusCoordinator]


def _sum_metadata(
    *, name: str, statistic_id: str, unit_class: str | None, unit_of_measurement: str
) -> StatisticMetaData:
    """Metadata for a sum-only external statistic (HA >= 2025.11 requires
    mean_type and unit_class)."""
    return StatisticMetaData(
        has_sum=True,
        mean_type=StatisticMeanType.NONE,
        name=name,
        source=DOMAIN,
        statistic_id=statistic_id,
        unit_class=unit_class,
        unit_of_measurement=unit_of_measurement,
    )


class AiguesDeReusCoordinator(DataUpdateCoordinator[CoordinatorData]):
    """Polls the API and pushes hourly statistics into the recorder."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: AiguesDeReusClient,
    ) -> None:
        interval_hours = entry.options.get(
            CONF_UPDATE_INTERVAL_HOURS, DEFAULT_UPDATE_INTERVAL_HOURS
        )
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(hours=interval_hours),
        )
        self.entry = entry
        self.client = client
        self._statistic_id = (
            f"{DOMAIN}:water_consumption_{client.contrato}".lower()
        )
        self._cost_statistic_id = (
            f"{DOMAIN}:water_cost_{client.contrato}".lower()
        )
        self._force_backfill = False

    @property
    def statistic_id(self) -> str:
        return self._statistic_id

    async def async_force_backfill(self) -> None:
        """Trigger a full backfill on the next refresh."""
        self._force_backfill = True
        await self.async_request_refresh()

    async def _async_update_data(self) -> CoordinatorData:
        try:
            return await self._fetch()
        except AuthError as err:
            # Makes HA start the reauth flow (new password) instead of retrying
            raise ConfigEntryAuthFailed(str(err)) from err
        except AiguesDeReusError as err:
            raise UpdateFailed(str(err)) from err

    async def _fetch(self) -> CoordinatorData:
        today = dt_util.now().date()
        tariffs_on = self.entry.options.get(CONF_TARIFF_ENABLED, DEFAULT_TARIFF_ENABLED)

        # On first run (no statistics yet), when tariffs were just enabled (no
        # cost statistic yet), or when explicitly forced via service, backfill
        # the configured window. Otherwise refresh the last HISTORICAL_DAYS.
        is_backfill = (
            self._force_backfill
            or await self._async_last_stat_start(self._statistic_id) is None
            or (
                tariffs_on
                and await self._async_last_stat_start(self._cost_statistic_id)
                is None
            )
        )
        self._force_backfill = False
        if is_backfill:
            backfill_days = self.entry.options.get(
                CONF_BACKFILL_DAYS, DEFAULT_BACKFILL_DAYS
            )
            _LOGGER.info("Aigües de Reus: backfill de %d dies", backfill_days)
        else:
            backfill_days = HISTORICAL_DAYS

        days = [today - timedelta(days=i) for i in range(backfill_days, -1, -1)]

        # Every cycle rewrites the whole fetched window (the recorder upserts
        # by start), continuing from the sum stored just before it. That
        # refills hours a previous cycle missed and picks up portal revisions.
        window_start = dt_util.as_utc(dt_util.start_of_local_day(days[0]))

        hourly_rows: list[dict[str, Any]] = []
        for d in days:
            try:
                rows = await self.client.async_get_consumo_por_hora(d)
            except AuthError:
                raise
            except AiguesDeReusError as err:
                _LOGGER.warning("No s'ha pogut llegir consum de %s: %s", d, err)
                # Days before the contract existed can fail on a backfill;
                # skip them. Any other gap stops here: writing later hours
                # without this day would store sums below the ones already
                # recorded. The next cycle retries the same window.
                if is_backfill and not hourly_rows:
                    continue
                break
            hourly_rows.extend(rows)
            # Be polite to the portal during backfill
            if backfill_days > HISTORICAL_DAYS:
                await asyncio.sleep(0.3)

        # Read what's already in the recorder before queueing new writes.
        sum_before = await self._async_sum_before(self._statistic_id, window_start)
        cost_sum_before = 0.0
        prior_daily: dict[date, float] = {}
        if tariffs_on:
            cost_sum_before = await self._async_sum_before(
                self._cost_statistic_id, window_start
            )
            # m³ already recorded before the window, back to the start of the
            # month or of the billing period: needed for the month total and
            # to know which tier the window starts in.
            lookback = min(today.replace(day=1), self._resolve_period_start(days[0]))
            if lookback < days[0]:
                prior_daily = await self._async_daily_m3(lookback, window_start)

        # Monthly
        month_rows: list[dict[str, Any]] = []
        try:
            month_rows = await self.client.async_get_consumo_mensual(
                today.year, today.month
            )
        except AiguesDeReusError as err:
            _LOGGER.warning("Consum mensual fallit: %s", err)

        # Latest reading: today's, or yesterday's if today has none yet
        last_reading: float | None = None
        last_reading_at: datetime | None = None
        for d in (today, today - timedelta(days=1)):
            try:
                lect = await self.client.async_get_lecturas_diarias(d)
            except AiguesDeReusError:
                continue
            if lect:
                # Pick last non-null reading from list
                for row in lect:
                    val = row.get("Lectura") or row.get("LecturaM3")
                    if val is not None:
                        last_reading = float(val)
                        ts = row.get("Fecha")
                        if ts:
                            try:
                                last_reading_at = dt_util.as_local(
                                    datetime.fromisoformat(ts)
                                )
                            except ValueError:
                                last_reading_at = None
                if last_reading is not None:
                    break

        self._import_statistics(hourly_rows, sum_before)
        if tariffs_on:
            self._import_cost_statistics(hourly_rows, cost_sum_before, prior_daily)

        # Compose snapshot
        snapshot = CoordinatorData()
        snapshot.last_meter_reading = last_reading
        snapshot.last_meter_reading_at = last_reading_at

        valid_rows = self._sorted_rows(hourly_rows)
        today_values = [
            float(r["ConsumoM3"]) for r in valid_rows if self._row_date(r) == today
        ]
        snapshot.today_consumption_m3 = sum(today_values) if today_values else None

        # Month total
        if month_rows:
            month_total = sum(
                float(r["ConsumoM3"]) for r in month_rows if r.get("ConsumoM3") is not None
            )
            snapshot.month_consumption_m3 = round(month_total, 4)

        if valid_rows:
            snapshot.last_hourly_value = float(valid_rows[-1]["ConsumoM3"])
            snapshot.last_hourly_at = self._row_datetime(valid_rows[-1])

        if tariffs_on:
            self._populate_costs(snapshot, hourly_rows, today, prior_daily)

        snapshot.last_sync = dt_util.utcnow()
        return snapshot

    def _iter_variable_costs(
        self,
        config: TariffConfig,
        hourly_rows: list[dict[str, Any]],
        prior_daily: dict[date, float],
    ) -> Iterator[tuple[date, datetime | None, float]]:
        """Yield (date, hour_start_utc | None, variable €) in time order.

        `prior_daily` holds m³ per day already in the recorder before the
        fetched window; those chunks yield start=None and are there so the
        tiers know how much the billing period had already consumed.
        cum_m3 restarts at each billing-period boundary.
        """
        chunks: list[tuple[date, datetime | None, float]] = [
            (d, None, m3) for d, m3 in sorted(prior_daily.items())
        ]
        for row in self._sorted_rows(hourly_rows):
            start = self._row_start_utc(row)
            if start is not None:
                chunks.append((self._row_date(row), start, float(row["ConsumoM3"])))

        cum_m3 = 0.0
        period: date | None = None
        for day, start, m3 in chunks:
            row_period = self._resolve_period_start(day)
            if row_period != period:
                cum_m3, period = 0.0, row_period
            m3 = max(m3, 0.0)
            variable = calculate_cost(
                m3=m3, days=0, config=config, cum_m3_before=cum_m3, include_fixed=False
            ).total
            cum_m3 += m3
            yield day, start, variable

    def _populate_costs(
        self,
        snapshot: CoordinatorData,
        hourly_rows: list[dict[str, Any]],
        today: date,
        prior_daily: dict[date, float] | None = None,
    ) -> None:
        """Compute today/month cost in € (variable by tier + fixed per day).

        The month's variable part needs the days before the fetched window,
        which come from the recorder via `prior_daily`.
        """
        config = TariffConfig.from_options(self.entry.options)
        variable_by_day: dict[date, float] = {}
        for day, _start, variable in self._iter_variable_costs(
            config, hourly_rows, prior_daily or {}
        ):
            variable_by_day[day] = variable_by_day.get(day, 0.0) + variable

        fixed_one_day = calculate_cost(m3=0, days=1, config=config).total

        if today in variable_by_day:
            snapshot.today_cost_eur = round(variable_by_day[today] + fixed_one_day, 4)

        month_variable = sum(
            v
            for d, v in variable_by_day.items()
            if (d.year, d.month) == (today.year, today.month)
        )
        # Fixed quota for every elapsed day of this month (regardless of data)
        snapshot.month_cost_eur = round(month_variable + fixed_one_day * today.day, 4)

    def _resolve_period_start(self, today: date) -> date:
        """Return the start date of the current billing cycle.

        Anchored on a user-supplied date and a length in days; rolls forward
        if today is past anchor + length. If no anchor is configured, falls
        back to the first day of the current calendar month so the model
        still works (just less accurate for tier carry-over).
        """
        anchor_str = self.entry.options.get(CONF_BILLING_PERIOD_START, "")
        length = int(
            self.entry.options.get(
                CONF_BILLING_PERIOD_DAYS, DEFAULT_BILLING_PERIOD_DAYS
            )
        )
        if not anchor_str:
            return date(today.year, today.month, 1)
        try:
            anchor = date.fromisoformat(anchor_str)
        except ValueError:
            return date(today.year, today.month, 1)
        if length <= 0:
            return anchor
        start = anchor
        while start + timedelta(days=length) <= today:
            start = start + timedelta(days=length)
        return start

    @staticmethod
    def _row_date(row: dict[str, Any]) -> date | None:
        f = row.get("Fecha")
        if not f:
            return None
        try:
            return datetime.fromisoformat(f).date()
        except ValueError:
            return None

    @staticmethod
    def _row_datetime(row: dict[str, Any]) -> datetime | None:
        d = AiguesDeReusCoordinator._row_date(row)
        if d is None:
            return None
        h = int(row.get("Hora") or 0)
        return dt_util.as_local(
            datetime.combine(d, datetime.min.time()).replace(hour=h)
        )

    @staticmethod
    def _row_start_utc(row: dict[str, Any]) -> datetime | None:
        start = AiguesDeReusCoordinator._row_datetime(row)
        return dt_util.as_utc(start) if start is not None else None

    @staticmethod
    def _sorted_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Rows with a published value, in chronological order."""
        return sorted(
            (r for r in rows if r.get("ConsumoM3") is not None),
            key=lambda r: (
                AiguesDeReusCoordinator._row_date(r) or date.min,
                int(r.get("Hora") or 0),
            ),
        )

    @staticmethod
    def _ts_to_datetime(ts: Any) -> datetime | None:
        if isinstance(ts, datetime):
            return ts
        if isinstance(ts, (int, float)):
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        if isinstance(ts, str):
            return datetime.fromisoformat(ts)
        return None

    async def _async_recorder_job(self, func: Any, *args: Any) -> Any:
        return await get_instance(self.hass).async_add_executor_job(
            func, self.hass, *args
        )

    async def _async_last_stat_start(self, sid: str) -> datetime | None:
        last = await self._async_recorder_job(
            get_last_statistics, 1, sid, True, {"sum"}
        )
        if last and last.get(sid):
            return self._ts_to_datetime(last[sid][0].get("start"))
        return None

    async def _async_sum_before(self, statistic_id: str, end: datetime) -> float:
        """Stored `sum` of the last hour before `end` (0 if there is none)."""
        result = await self._async_recorder_job(
            statistic_during_period, None, end, statistic_id, {"change"}, None
        )
        return float(result.get("change") or 0.0)

    async def _async_daily_m3(self, start: date, end: datetime) -> dict[date, float]:
        """m³ per local day already in the recorder, from `start` up to `end`."""
        result = await self._async_recorder_job(
            statistics_during_period,
            dt_util.as_utc(dt_util.start_of_local_day(start)),
            end,
            {self._statistic_id},
            "day",
            None,
            {"change"},
        )
        daily: dict[date, float] = {}
        for row in result.get(self._statistic_id, []):
            day_start = self._ts_to_datetime(row.get("start"))
            if day_start is not None and row.get("change"):
                daily[dt_util.as_local(day_start).date()] = float(row["change"])
        return daily

    def _import_statistics(
        self, hourly_rows: list[dict[str, Any]], sum_before: float = 0.0
    ) -> None:
        """Write hourly m³ to long-term statistics for the Energy dashboard.

        Sums continue from `sum_before`, the stored sum just before the
        first row, so rewriting hours already in the recorder is safe.
        """
        stats: list[StatisticData] = []
        running_sum = sum_before
        for row in self._sorted_rows(hourly_rows):
            start = self._row_start_utc(row)
            if start is None:
                continue
            value = float(row["ConsumoM3"])
            running_sum += value
            stats.append(StatisticData(start=start, state=value, sum=running_sum))

        if not stats:
            return

        metadata = _sum_metadata(
            name=f"Consum d'aigua ({self.client.contrato})",
            statistic_id=self._statistic_id,
            unit_class="volume",
            unit_of_measurement=UnitOfVolume.CUBIC_METERS,
        )
        async_add_external_statistics(self.hass, metadata, stats)
        _LOGGER.info(
            "Imported %d hourly water statistics (first=%s, last=%s)",
            len(stats),
            stats[0]["start"].isoformat(),
            stats[-1]["start"].isoformat(),
        )

    def _import_cost_statistics(
        self,
        hourly_rows: list[dict[str, Any]],
        sum_before: float = 0.0,
        prior_daily: dict[date, float] | None = None,
    ) -> None:
        """Write hourly € so the Energy dashboard can recalculate cost for any
        window (sum_final − sum_initial). Each hour = variable cost at the
        tier the billing period is in + 1/24 of the daily fixed quotas (IVA
        included). `prior_daily` gives the period's m³ before the window.
        """
        config = TariffConfig.from_options(self.entry.options)
        fixed_per_hour = calculate_cost(m3=0, days=1 / 24, config=config).total

        stats: list[StatisticData] = []
        running_sum = sum_before
        for _day, start, variable in self._iter_variable_costs(
            config, hourly_rows, prior_daily or {}
        ):
            if start is None:
                continue
            hour_value = variable + fixed_per_hour
            running_sum += hour_value
            stats.append(StatisticData(start=start, state=hour_value, sum=running_sum))

        if not stats:
            return

        metadata = _sum_metadata(
            name=f"Cost d'aigua ({self.client.contrato})",
            statistic_id=self._cost_statistic_id,
            unit_class=None,
            unit_of_measurement="EUR",
        )
        async_add_external_statistics(self.hass, metadata, stats)
        _LOGGER.info(
            "Imported %d hourly cost statistics (first=%s, last=%s)",
            len(stats),
            stats[0]["start"].isoformat(),
            stats[-1]["start"].isoformat(),
        )
