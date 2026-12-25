"""HA coordinator test: full fetch chain with a mocked SseClient.

Proves the coordinator builds the tariff entirely from the live API (energy price x
VAT, calibrated distribution), resolves VT/NT hours from the tariff preset, surfaces
the advance payment, and degrades gracefully (cost None, kWh still counted) when the
API returns no prices. No network / curl_cffi / recorder is touched.
"""
from datetime import date, datetime
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.exceptions import ConfigEntryAuthFailed  # noqa: E402
from homeassistant.helpers.update_coordinator import UpdateFailed  # noqa: E402
from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: E402

from custom_components.sse_energy.const import (  # noqa: E402
    CONF_PASSWORD,
    CONF_POINT,
    CONF_USERNAME,
    DOMAIN,
)
from custom_components.sse_energy.client import SseAuthError, SseError  # noqa: E402
from custom_components.sse_energy.coordinator import SseEnergyCoordinator  # noqa: E402

_COORD = "custom_components.sse_energy.coordinator"

# today's date so the 15-min profile lands in the current month bucket
_TODAY = datetime.now(ZoneInfo("Europe/Bratislava")).date().isoformat()

USER_INFO = {
    "deliveryPoints": [
        {"id": "ELECTRICITY_X", "commodityType": "ELECTRICITY", "eic": "X", "name": "Dom", "city": "C"},
    ],
    "commodityTypes": ["ELECTRICITY"],
    "parameters": {"consumption": {"filterMinimalDateFrom": "2021-06-16"}},
}
DELIVERY_POINT = {
    "merchant": {
        "price": [{"value": 201.92, "remark1": "VT:"}, {"value": 107.33, "remark1": "NT:"}],
        "productName": {"value": "DD5"},
        "contractNumber": {"value": 123},
    },
    "distribution": {
        "distrTariff": {"value": "SSE_D5", "description": "D5"},
        "mainCircuitBreakerValue": {"value": "32.0"},
        "phaseNumber": {"value": 3},
        "distrCompany": {"value": "SSD"},
        "meteringDevice": [{"serialNumber": {"value": "100000"}}],
    },
}
DP_INFO = {
    "tariff": "DD5",
    "advancedPayment": {"amount": {"value": 190.0}, "frequency": "monthly"},
    "owedAmount": {"value": 190.0},
}
CONSUMPTION = {"consumption": [
    {"periodFrom": "2024-07-01", "periodTo": "2025-06-30",
     "electricity": {"lowTariff": {"value": 10.022}, "highTariff": {"value": 0.815}, "total": {"value": 10.837}},
     "fees": {"distribution": {"value": 560.18}, "powerEnergy": {"value": 815.34}, "totalSum": {"value": 1375.52}}},
]}
# hour 0 -> VT (preset 0,1,10,15), hour 5 -> NT
PROFILE = {"electricity": {"consumption": [
    {"date": _TODAY, "data": [
        {"periodFrom": "00:00", "value": 4.0},
        {"periodFrom": "05:00", "value": 8.0},
    ]},
], "preConsumption": []}}


@pytest.fixture(autouse=True)
def _enable(enable_custom_integrations):
    yield


def _mock_client(delivery_point=DELIVERY_POINT):
    c = MagicMock()
    c.expires_at = 0
    c.fetch_user_info.return_value = USER_INFO
    c.fetch_delivery_point.return_value = delivery_point
    c.fetch_delivery_point_info.return_value = DP_INFO
    c.fetch_consumption_summary.return_value = CONSUMPTION
    c.fetch_profile.return_value = PROFILE
    c.fetch_balance.return_value = {"outstanding": {"value": 190.0}, "excess": {"value": 0.0}}
    c.fetch_invoices.return_value = {"invoices": []}
    c.fetch_payments.return_value = {"paidSum": {"value": 1000.0}, "payments": []}
    c.fetch_meter_info.return_value = {"type": "TWO_RATE", "meters": [{"serialNumber": "100000"}]}
    c.fetch_outage.return_value = {"enabled": False, "active": False}
    return c


def _entry(hass):
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id="ELECTRICITY_X",
        data={CONF_USERNAME: "a@b.sk", CONF_PASSWORD: "x", CONF_POINT: "ELECTRICITY_X"},
    )
    entry.add_to_hass(hass)
    return entry


async def _run(hass, client):
    with patch(f"{_COORD}.SseClient", return_value=client), \
         patch(f"{_COORD}.async_import_statistics", new=AsyncMock(return_value=0)):
        coord = SseEnergyCoordinator(hass, _entry(hass))
        return await coord._async_update_data()


async def test_coordinator_builds_everything_from_api(hass: HomeAssistant):
    state = await _run(hass, _mock_client())

    # energy price = live contract price (EUR/MWh) / 1000 * default VAT 1.19
    assert state["price_vt"] == pytest.approx(0.2403, abs=1e-4)   # price list: 240.28 EUR/MWh incl. VAT
    assert state["price_nt"] == pytest.approx(0.1277, abs=1e-4)   # price list: 127.72 EUR/MWh incl. VAT
    # distribution calibrated from the official year (fees are without VAT): 560.18 / 10837 * 1.19
    assert state["distribution_rate_calibrated"] == pytest.approx(0.06151, abs=1e-5)
    # advance payment + contract surfaced from the API
    assert state["advance_amount"] == 190.0
    assert state["advance_frequency"] == "monthly"
    assert state["product"] == "DD5"
    assert state["distribution_tariff"] == "D5"
    # official billing year straight from the API
    assert state["year_consumption"] == 10837.0
    assert state["year_total_cost"] == 1375.52
    # VT-hour preset (0,1,10,15) resolved from tariff -> hour 0 = VT, hour 5 = NT
    assert state["month_vt"] == pytest.approx(1.0)   # roundkwh(4)
    assert state["month_nt"] == pytest.approx(2.0)   # roundkwh(8)
    assert state["month_consumption"] == pytest.approx(3.0)
    # 1 kWh VT + 2 kWh NT + distribution of 3 kWh + monthly fee 1.50 * 1.19
    assert state["month_cost"] == pytest.approx(0.24 + 0.26 + 0.18 + 1.79, abs=0.011)


async def test_coordinator_no_prices_degrades_gracefully(hass: HomeAssistant):
    """API returns no energy prices -> cost is None but kWh are still counted, and the
    official yearly figures (independent of local pricing) are unaffected."""
    dp_no_price = {**DELIVERY_POINT, "merchant": {**DELIVERY_POINT["merchant"], "price": []}}
    state = await _run(hass, _mock_client(dp_no_price))

    assert state["price_vt"] is None
    assert state["price_nt"] is None
    assert state["month_cost"] is None
    assert state["month_consumption"] == pytest.approx(3.0)   # kWh still counted
    assert state["year_total_cost"] == 1375.52                # official year unaffected
    assert state["distribution_rate_calibrated"] == pytest.approx(0.06151, abs=1e-5)


def _day(iso, kwh, hour=5):
    return {"date": iso, "data": [{"periodFrom": f"{hour:02d}:00", "value": kwh * 4.0}]}


def _profile(final=(), preliminary=()):
    return {"electricity": {"consumption": list(final), "preConsumption": list(preliminary)}}


def _by_range(recent, year):
    """fetch_profile stub: the recent window is 30 days long, anything else is the year.

    A value may be an exception."""
    def fetch(period_from, period_to):
        length = (date.fromisoformat(period_to) - date.fromisoformat(period_from)).days
        value = recent if length == 30 else year
        if isinstance(value, Exception):
            raise value
        return value
    return fetch


def _at(iso):
    """Freeze the coordinator's clock at noon of the day."""
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(*(int(x) for x in iso.split("-")), 12, tzinfo=tz)
    return patch(f"{_COORD}.datetime", Frozen)


async def _coordinator(hass, client, entry=None):
    with patch(f"{_COORD}.SseClient", return_value=client):
        return SseEnergyCoordinator(hass, entry or _entry(hass))


async def _update(coord, today):
    with _at(today), patch(f"{_COORD}.async_import_statistics", new=AsyncMock(return_value=0)) as imp:
        coord.data = await coord._async_update_data()
    return coord.data, imp


async def test_previous_billing_year_is_not_counted(hass):
    """In July the recent window reaches back into June, i.e. into the previous billing year."""
    client = _mock_client()
    recent = _profile([_day("2025-06-20", 100.0)], [_day("2025-07-05", 7.0)])
    client.fetch_profile.side_effect = _by_range(recent, _profile())
    state, imp = await _update(await _coordinator(hass, client), "2025-07-06")
    assert state["current_billing_period"] == "2025-07-01 .. 2026-06-30"
    assert state["year_to_date_consumption"] == 7.0
    assert len(imp.call_args.args[2]) == 2  # statistics still get both days


async def test_final_values_win_over_preliminary(hass):
    client = _mock_client()
    client.fetch_profile.side_effect = _by_range(
        _profile([], [_day("2025-09-01", 1.0), _day("2025-10-02", 2.0)]), _profile([_day("2025-09-01", 5.0)])
    )
    state, _ = await _update(await _coordinator(hass, client), "2025-10-03")
    assert state["year_to_date_consumption"] == 7.0


async def test_failed_year_profile_is_not_published_as_a_year(hass):
    client = _mock_client()
    recent = _profile([], [_day("2026-03-05", 7.0)])
    client.fetch_profile.side_effect = _by_range(recent, SseError("waf"))
    coord = await _coordinator(hass, client)
    state, imp = await _update(coord, "2026-03-06")
    assert state["month_consumption"] == 7.0
    for key in ("year_to_date_consumption", "year_to_date_cost", "year_estimate_net", "year_estimate_status"):
        assert state[key] is None
    assert state["last_fetch_status"] != "ok"
    assert imp.call_args.args[2] == []

    # once it was complete, a later failure keeps the previous values
    client.fetch_profile.side_effect = _by_range(recent, _profile([_day("2025-08-01", 100.0)]))
    state, _ = await _update(coord, "2026-03-06")
    assert state["year_to_date_consumption"] == 107.0
    client.fetch_profile.side_effect = _by_range(recent, SseError("waf"))
    state, _ = await _update(coord, "2026-03-06")
    assert state["year_to_date_consumption"] == 107.0


async def test_no_data_at_all_is_unknown(hass):
    client = _mock_client()
    client.fetch_profile.return_value = _profile()
    client.fetch_profile.side_effect = None
    state, _ = await _update(await _coordinator(hass, client), "2025-10-01")
    for key in ("yesterday_consumption", "month_consumption", "year_to_date_cost", "year_estimate_net"):
        assert state[key] is None


async def test_failed_finance_calls_are_unknown(hass):
    client = _mock_client()
    client.fetch_balance.side_effect = SseError("waf")
    client.fetch_payments.side_effect = SseError("waf")
    state = await _run(hass, client)
    for key in ("balance_outstanding", "balance_status", "balance_net", "year_to_date_paid",
                "year_estimate_net", "year_estimate_status", "payments_paid_sum"):
        assert state[key] is None


async def test_contract_survives_a_temporary_failure(hass):
    client = _mock_client()
    client.fetch_profile.return_value = _profile([], [_day("2025-10-02", 4.0, hour=0)])
    coord = await _coordinator(hass, client)
    good, _ = await _update(coord, "2025-10-03")
    for call in ("fetch_delivery_point", "fetch_delivery_point_info", "fetch_consumption_summary", "fetch_user_info"):
        getattr(client, call).side_effect = SseError("waf")
    state, _ = await _update(coord, "2025-10-03")
    assert state["month_vt"] == 4.0
    for key in ("price_vt", "month_cost", "year_total_cost", "current_billing_period", "product"):
        assert state[key] == good[key] is not None


async def test_unknown_contract_at_startup_is_retried(hass):
    """Without the contract nobody knows the VT hours: everything would be stored as NT."""
    client = _mock_client()
    client.fetch_delivery_point.side_effect = SseError("waf")
    client.fetch_delivery_point_info.side_effect = SseError("waf")
    with pytest.raises(UpdateFailed):
        await _run(hass, client)


async def test_rejected_credentials_stop_after_one_login(hass):
    client = _mock_client()
    client.ensure_login.side_effect = SseAuthError("bad password")
    with pytest.raises(ConfigEntryAuthFailed):
        await _run(hass, client)
    client.fetch_user_info.assert_not_called()


def _with_price(vt, nt):
    return {**DELIVERY_POINT, "merchant": {**DELIVERY_POINT["merchant"],
            "price": [{"value": vt, "remark1": "VT:"}, {"value": nt, "remark1": "NT:"}]}}


async def test_price_change_does_not_rewrite_older_months(hass):
    client = _mock_client(_with_price(100.0, 100.0))
    client.fetch_profile.return_value = _profile([], [_day("2025-12-20", 100.0)])
    entry = _entry(hass)
    first, _ = await _update(await _coordinator(hass, client, entry), "2025-12-21")

    client.fetch_delivery_point.return_value = _with_price(200.0, 200.0)
    client.fetch_profile.return_value = _profile([], [_day("2025-12-20", 100.0), _day("2026-01-05", 100.0)])
    # a new coordinator = Home Assistant restart: the history is persistent
    state, imp = await _update(await _coordinator(hass, client, entry), "2026-01-06")
    assert state["price_nt"] == pytest.approx(0.238)
    december = first["year_to_date_cost"]
    january = state["month_cost"]
    assert january - december == pytest.approx(100 * 0.119, abs=0.02)
    assert state["year_to_date_cost"] == pytest.approx(december + january, abs=0.02)
    assert imp.call_args.args[1].prices("2025-12") == pytest.approx((0.119, 0.119))


async def test_costs_are_fully_rewritten_once_per_calculation(hass):
    client = _mock_client()
    client.fetch_profile.return_value = _profile([_day("2025-07-01", 1.0)], [_day("2025-10-02", 4.0)])
    entry = _entry(hass)
    flags = []
    for options in ({}, {}, {"vat": 1.2}, {"vat": 1.2}):
        hass.config_entries.async_update_entry(entry, options=options)
        _, imp = await _update(await _coordinator(hass, client, entry), "2025-10-03")
        flags.append(imp.call_args.kwargs["full"])
    assert flags == [True, False, True, False]
