"""Constants and defaults for the SSE Energy integration.

No prices or rates are hardcoded: energy prices, the distribution rate, the
delivery point and billing period are all loaded live from the API. The only
price-affecting values the API never returns are VAT and the fixed monthly fee, so
they stay configurable; VT/NT hour windows (also not in the API) are derived from a small verified preset
map keyed by the contract tariff, overridable in the options.
"""
from __future__ import annotations

from homeassistant.const import CONF_PASSWORD, CONF_USERNAME  # noqa: F401 (re-export)
from homeassistant.util import slugify

DOMAIN = "sse_energy"
DEFAULT_NAME = "SSE Energy"
MANUFACTURER = "Stredoslovenska energetika"
MODEL = "eZona profile-measurement"

# config / option keys
CONF_POINT = "point"          # set per-entry from the picker; no hardcoded default
CONF_BASE_URL = "base_url"
CONF_AUTH_BASE_URL = "auth_base_url"
CONF_HTTP_TIMEOUT = "http_timeout"
CONF_IMPERSONATE = "impersonate"
CONF_TIMEZONE = "timezone"
CONF_VAT = "vat"
CONF_MONTHLY_FEE = "monthly_fee"
CONF_VT_HOURS = "vt_hours"
CONF_CURRENCY = "currency"
CONF_SCAN_INTERVAL = "scan_interval_seconds"
CONF_ENABLE_STATISTICS = "enable_statistics"
CONF_TOKEN_BUFFER = "token_expiry_buffer_seconds"
# "" for the first entry (plain statistic ids), else a per-point suffix; set once per entry
CONF_STATISTICS_SUFFIX = "statistics_suffix"

# Electricity has the reduced 19% VAT since 2025-01-01 (was 20%); the 23% standard rate
# does not apply to it. All API prices and yearly fees are without VAT.
DEFAULT_VAT = 1.19
OLD_DEFAULT_VAT = 1.23  # wrong default up to v0.3.2, replaced by the entry migration

# Fixed monthly payment for the supply point, EUR without VAT (SSE price list). The API
# includes it in the yearly energy fee but never returns it separately.
DEFAULT_MONTHLY_FEE = 1.50

# VT/NT hour windows are not in the API and the 15-min profile carries no tariff
# band, so they're derived from the contract tariff/product via this preset map
# (verified values only). Unknown tariff -> empty window (all NT) + options override.
VT_HOURS_PRESETS: dict[str, tuple[int, ...]] = {
    # DD5 supply / D5 distribution: VT 00:00-02:00, 10:00-11:00, 15:00-16:00
    "DD5": (0, 1, 10, 15),
    "D5": (0, 1, 10, 15),
    "SSE_D5": (0, 1, 10, 15),
}


def vt_hours_for(tariff_or_product: str | None) -> tuple[int, ...] | None:
    """VT-hour preset for an API tariff/product code (case-insensitive).
    Returns None if unknown (caller then relies on a user-set override)."""
    if not tariff_or_product:
        return None
    return VT_HOURS_PRESETS.get(str(tariff_or_product).strip().upper())


def statistics_suffix(point: str) -> str:
    """Statistic id suffix of a delivery point: ELECTRICITY_24ZSS... -> 24zss..."""
    return slugify(point.removeprefix("ELECTRICITY_"))


DEFAULTS: dict = {
    CONF_BASE_URL: "https://ezona-zds.sse.sk/sse-gw/api/public",
    CONF_AUTH_BASE_URL: "https://ezona-zds.sse.sk/sse-gw/auth/api/public",
    CONF_HTTP_TIMEOUT: 30,
    CONF_IMPERSONATE: "chrome",
    CONF_TIMEZONE: "Europe/Bratislava",
    CONF_VAT: DEFAULT_VAT,
    CONF_MONTHLY_FEE: DEFAULT_MONTHLY_FEE,
    CONF_CURRENCY: "EUR",
    CONF_SCAN_INTERVAL: 21600,
    CONF_ENABLE_STATISTICS: True,
    CONF_TOKEN_BUFFER: 60,
}
