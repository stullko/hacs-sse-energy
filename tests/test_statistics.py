"""Statistics import against a real (in-memory) recorder."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.components.recorder import get_instance  # noqa: E402
from homeassistant.components.recorder.statistics import statistics_during_period  # noqa: E402
from pytest_homeassistant_custom_component.components.recorder.common import (  # noqa: E402
    async_wait_recording_done,
)

from custom_components.sse_energy.statistics import async_import_statistics  # noqa: E402
from custom_components.sse_energy.tariff import TariffConfig  # noqa: E402

TZ = "Europe/Bratislava"
TODAY = datetime.now(ZoneInfo(TZ)).date()


def _tariff(price):
    return TariffConfig(price_vt=price, price_nt=price, dist_rate=0.0, vt_hours=(0,))


def _days(first, last, kw=1.0):
    """Days `first`..`last` days ago, 24 h with `kw` kWh each."""
    data = [{"periodFrom": f"{h:02d}:{m:02d}", "value": kw} for h in range(24) for m in (0, 15, 30, 45)]
    return [{"date": (TODAY - timedelta(days=n)).isoformat(), "data": data} for n in range(first, last - 1, -1)]


def _hours(days):
    """Real hours in the days (23/25 on DST changes are folded by the test data to >= 23)."""
    return sum(len(d["data"]) for d in days) / 4


async def _total(hass, stat="grid_consumption"):
    await async_wait_recording_done(hass)
    stat_id = f"sse_energy:{stat}"
    rows = await get_instance(hass).async_add_executor_job(
        statistics_during_period, hass, datetime(2000, 1, 1, tzinfo=timezone.utc), None,
        {stat_id}, "hour", None, {"sum"},
    )
    sums = [r["sum"] for r in rows.get(stat_id, [])]
    assert sums == sorted(sums), "running sum must never drop"
    return sums[-1] if sums else None


async def test_recent_first_import_is_revised(recorder_mock, hass):
    """A series that starts inside the revision window has nothing stored before it."""
    await async_import_statistics(hass, _tariff(0.1), _days(10, 2, kw=1.0), TZ)
    assert await _total(hass) == pytest.approx(9 * 24)
    final = _days(10, 1, kw=2.0)  # preliminary values were corrected and one day was added
    await async_import_statistics(hass, _tariff(0.1), final, TZ)
    assert await _total(hass) == pytest.approx(10 * 24 * 2)


async def test_full_rewrite_corrects_old_costs(recorder_mock, hass):
    days = _days(60, 1)
    await async_import_statistics(hass, _tariff(0.1), days, TZ)
    assert await _total(hass, "grid_cost") == pytest.approx(_hours(days) * 0.1, abs=0.1)
    # the regular run touches the last 30 days only, the full one everything
    await async_import_statistics(hass, _tariff(0.2), days, TZ)
    assert await _total(hass, "grid_cost") < _hours(days) * 0.17
    await async_import_statistics(hass, _tariff(0.2), days, TZ, full=True)
    assert await _total(hass, "grid_cost") == pytest.approx(_hours(days) * 0.2, abs=0.1)


async def test_full_rewrite_keeps_sum_of_older_history(recorder_mock, hass):
    await async_import_statistics(hass, _tariff(0.1), _days(60, 40), TZ)
    before = await _total(hass)
    # hole of 9 days, longer than a week
    await async_import_statistics(hass, _tariff(0.1), _days(30, 1), TZ, full=True)
    await async_import_statistics(hass, _tariff(0.1), _days(30, 1), TZ, full=True)
    assert await _total(hass) == pytest.approx(before + 30 * 24)


async def test_suffix_keeps_points_apart(recorder_mock, hass):
    await async_import_statistics(hass, _tariff(0.1), _days(3, 1), TZ)
    await async_import_statistics(hass, _tariff(0.1), _days(3, 1, kw=5.0), TZ, suffix="bbb")
    assert await _total(hass) == pytest.approx(72)
    assert await _total(hass, "grid_consumption_bbb") == pytest.approx(360)
