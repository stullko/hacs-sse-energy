"""HA config + options flow tests (pytest-homeassistant-custom-component).

Covers the new fully-dynamic flow: log in -> discover delivery points from
/user/v1/info -> auto-pick (1) or select (many); plus the trimmed options flow.
The SseClient is mocked, so no network / curl_cffi is touched.
"""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import voluptuous as vol

# These tests need Home Assistant, which only imports on Linux (fcntl/resource).
# On a host without the HA test harness (e.g. native Windows) the whole module is
# skipped so the pure-logic tests still run. Run these in WSL/Docker/CI.
pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant import config_entries  # noqa: E402
from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.data_entry_flow import FlowResultType, InvalidData  # noqa: E402
from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: E402

from custom_components.sse_energy.client import SseAuthError, SseError
from custom_components.sse_energy.const import (
    CONF_CURRENCY,
    CONF_ENABLE_STATISTICS,
    CONF_MONTHLY_FEE,
    CONF_PASSWORD,
    CONF_POINT,
    CONF_SCAN_INTERVAL,
    CONF_STATISTICS_SUFFIX,
    CONF_USERNAME,
    CONF_VAT,
    CONF_VT_HOURS,
    DOMAIN,
)

_CF = "custom_components.sse_energy.config_flow.SseClient"


@pytest.fixture(autouse=True)
def _enable(enable_custom_integrations):
    """Custom integration must be loadable for these tests (needs the hass fixture).

    Entry setup is stubbed: a created entry would otherwise start the real coordinator
    and try to log in to the live portal with the made-up credentials."""
    with patch("custom_components.sse_energy.async_setup_entry", return_value=True):
        yield


ONE = {
    "deliveryPoints": [
        {"id": "ELECTRICITY_24ZSS0000000000X", "commodityType": "ELECTRICITY",
         "name": "Mesto, Ulica", "city": "Mesto", "eic": "24ZSS0000000000X", "state": "ACTIVE"},
    ],
    "commodityTypes": ["ELECTRICITY"],
    "parameters": {"consumption": {"filterMinimalDateFrom": "2021-06-16"}},
}
TWO = {
    "deliveryPoints": [
        {"id": "ELECTRICITY_AAA", "commodityType": "ELECTRICITY", "name": "Dom A", "city": "A", "eic": "AAA"},
        {"id": "ELECTRICITY_BBB", "commodityType": "ELECTRICITY", "name": "Dom B", "city": "B", "eic": "BBB"},
    ],
    "commodityTypes": ["ELECTRICITY"],
}
GAS_ONLY = {
    "deliveryPoints": [{"id": "GAS_X", "commodityType": "GAS", "name": "Plyn", "city": "X", "eic": "X"}],
    "commodityTypes": ["GAS"],
}


def _mock_client(user_info, login_exc=None):
    client = MagicMock()
    if login_exc is not None:
        client.login.side_effect = login_exc
    client.fetch_user_info.return_value = user_info
    return client


async def test_user_single_point_creates_entry(hass: HomeAssistant):
    with patch(_CF, return_value=_mock_client(ONE)):
        res = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        assert res["type"] == FlowResultType.FORM
        assert res["step_id"] == "user"
        res = await hass.config_entries.flow.async_configure(
            res["flow_id"], {CONF_USERNAME: "a@b.sk", CONF_PASSWORD: "x"}
        )
    assert res["type"] == FlowResultType.CREATE_ENTRY
    assert res["data"][CONF_POINT] == "ELECTRICITY_24ZSS0000000000X"
    assert res["result"].unique_id == "ELECTRICITY_24ZSS0000000000X"
    assert res["data"][CONF_STATISTICS_SUFFIX] == ""  # first entry keeps the plain statistic ids


async def test_user_multiple_points_then_select(hass: HomeAssistant):
    with patch(_CF, return_value=_mock_client(TWO)):
        res = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        res = await hass.config_entries.flow.async_configure(
            res["flow_id"], {CONF_USERNAME: "a@b.sk", CONF_PASSWORD: "x"}
        )
        assert res["type"] == FlowResultType.FORM
        assert res["step_id"] == "select_point"
        res = await hass.config_entries.flow.async_configure(
            res["flow_id"], {CONF_POINT: "ELECTRICITY_BBB"}
        )
    assert res["type"] == FlowResultType.CREATE_ENTRY
    assert res["data"][CONF_POINT] == "ELECTRICITY_BBB"


async def test_invalid_auth(hass: HomeAssistant):
    with patch(_CF, return_value=_mock_client(ONE, login_exc=SseAuthError("bad creds"))):
        res = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        res = await hass.config_entries.flow.async_configure(
            res["flow_id"], {CONF_USERNAME: "a@b.sk", CONF_PASSWORD: "bad"}
        )
    assert res["type"] == FlowResultType.FORM
    assert res["errors"] == {"base": "invalid_auth"}


async def test_cannot_connect(hass: HomeAssistant):
    with patch(_CF, return_value=_mock_client(ONE, login_exc=SseError("waf"))):
        res = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        res = await hass.config_entries.flow.async_configure(
            res["flow_id"], {CONF_USERNAME: "a@b.sk", CONF_PASSWORD: "x"}
        )
    assert res["errors"] == {"base": "cannot_connect"}


async def test_no_electricity_points(hass: HomeAssistant):
    with patch(_CF, return_value=_mock_client(GAS_ONLY)):
        res = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        res = await hass.config_entries.flow.async_configure(
            res["flow_id"], {CONF_USERNAME: "a@b.sk", CONF_PASSWORD: "x"}
        )
    assert res["type"] == FlowResultType.FORM
    assert res["errors"] == {"base": "no_points"}


async def test_duplicate_point_aborts(hass: HomeAssistant):
    MockConfigEntry(
        domain=DOMAIN, unique_id="ELECTRICITY_24ZSS0000000000X",
        data={CONF_USERNAME: "a@b.sk", CONF_PASSWORD: "x", CONF_POINT: "ELECTRICITY_24ZSS0000000000X"},
    ).add_to_hass(hass)
    with patch(_CF, return_value=_mock_client(ONE)):
        res = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        res = await hass.config_entries.flow.async_configure(
            res["flow_id"], {CONF_USERNAME: "a@b.sk", CONF_PASSWORD: "x"}
        )
    assert res["type"] == FlowResultType.ABORT
    assert res["reason"] == "already_configured"


async def test_options_flow_drops_empty_vt_hours(hass: HomeAssistant):
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id="ELECTRICITY_X",
        data={CONF_USERNAME: "a@b.sk", CONF_PASSWORD: "x", CONF_POINT: "ELECTRICITY_X"},
    )
    entry.add_to_hass(hass)
    # OptionsFlowWithReload schedules an entry reload on submit; neutralize it so the
    # test exercises only the options-flow result (not a full coordinator/network setup).
    with patch("homeassistant.config_entries.ConfigEntries.async_reload", new=AsyncMock()):
        res = await hass.config_entries.options.async_init(entry.entry_id)
        assert res["type"] == FlowResultType.FORM
        assert res["step_id"] == "init"
        res = await hass.config_entries.options.async_configure(
            res["flow_id"],
            {CONF_VAT: 1.19, CONF_MONTHLY_FEE: 1.5, CONF_VT_HOURS: "", CONF_CURRENCY: "EUR",
             CONF_SCAN_INTERVAL: 21600, CONF_ENABLE_STATISTICS: True},
        )
        await hass.async_block_till_done()
    assert res["type"] == FlowResultType.CREATE_ENTRY
    assert res["data"][CONF_VAT] == 1.19
    assert CONF_VT_HOURS not in res["data"]  # empty -> coordinator uses tariff preset


async def test_options_flow_keeps_vt_hours_override(hass: HomeAssistant):
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id="ELECTRICITY_X",
        data={CONF_USERNAME: "a@b.sk", CONF_PASSWORD: "x", CONF_POINT: "ELECTRICITY_X"},
    )
    entry.add_to_hass(hass)
    with patch("homeassistant.config_entries.ConfigEntries.async_reload", new=AsyncMock()):
        res = await hass.config_entries.options.async_init(entry.entry_id)
        res = await hass.config_entries.options.async_configure(
            res["flow_id"],
            {CONF_VAT: 1.19, CONF_MONTHLY_FEE: 1.5, CONF_VT_HOURS: "0,1,10,15", CONF_CURRENCY: "EUR",
             CONF_SCAN_INTERVAL: 21600, CONF_ENABLE_STATISTICS: True},
        )
        await hass.async_block_till_done()
    assert res["data"][CONF_VT_HOURS] == "0,1,10,15"


VALID_OPTIONS = {
    CONF_VAT: 1.19, CONF_MONTHLY_FEE: 1.5, CONF_VT_HOURS: "", CONF_CURRENCY: "EUR",
    CONF_SCAN_INTERVAL: 21600, CONF_ENABLE_STATISTICS: True,
}


def _options_entry(hass, **options):
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id="ELECTRICITY_X", options=options,
        data={CONF_USERNAME: "a@b.sk", CONF_PASSWORD: "x", CONF_POINT: "ELECTRICITY_X"},
    )
    entry.add_to_hass(hass)
    return entry


async def test_options_flow_can_clear_vt_hours(hass: HomeAssistant):
    """The frontend omits a cleared text field; the stored value must not come back."""
    entry = _options_entry(hass, **{CONF_VT_HOURS: "0,1"})
    with patch("homeassistant.config_entries.ConfigEntries.async_reload", new=AsyncMock()):
        res = await hass.config_entries.options.async_init(entry.entry_id)
        cleared = {k: v for k, v in VALID_OPTIONS.items() if k != CONF_VT_HOURS}
        res = await hass.config_entries.options.async_configure(res["flow_id"], cleared)
        await hass.async_block_till_done()
    assert res["type"] == FlowResultType.CREATE_ENTRY
    assert CONF_VT_HOURS not in res["data"]


@pytest.mark.parametrize("hours", ["abc", "0,24", "-1", "10-11"])
async def test_options_flow_rejects_bad_vt_hours(hass: HomeAssistant, hours):
    entry = _options_entry(hass)
    res = await hass.config_entries.options.async_init(entry.entry_id)
    res = await hass.config_entries.options.async_configure(
        res["flow_id"], {**VALID_OPTIONS, CONF_VT_HOURS: hours}
    )
    assert res["type"] == FlowResultType.FORM
    assert res["errors"] == {CONF_VT_HOURS: "invalid_vt_hours"}


@pytest.mark.parametrize("bad", [{CONF_VAT: 19}, {CONF_SCAN_INTERVAL: 0}, {CONF_MONTHLY_FEE: -1}])
async def test_options_flow_rejects_out_of_range(hass: HomeAssistant, bad):
    entry = _options_entry(hass)
    res = await hass.config_entries.options.async_init(entry.entry_id)
    with pytest.raises((InvalidData, vol.Invalid)):
        await hass.config_entries.options.async_configure(res["flow_id"], {**VALID_OPTIONS, **bad})


async def test_second_point_gets_its_own_statistics(hass: HomeAssistant):
    _options_entry(hass)
    with patch(_CF, return_value=_mock_client(ONE)):
        res = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        res = await hass.config_entries.flow.async_configure(
            res["flow_id"], {CONF_USERNAME: "a@b.sk", CONF_PASSWORD: "x"}
        )
    assert res["data"][CONF_STATISTICS_SUFFIX] == "24zss0000000000x"
