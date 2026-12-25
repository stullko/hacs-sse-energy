"""DataUpdateCoordinator: fetch from SSE (executor) + compute + import statistics.

Prices and tariff are auto-loaded from the portal (delivery-point detail); the
options add what the API does not return (VAT, monthly fee, VT hours). Official
per-billing-year totals and costs come straight from SSE (consumption summary, without
VAT) - no local tariff math.
"""
from __future__ import annotations

import logging
from dataclasses import replace
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .client import SseAuthError, SseClient, SseError
from .const import (
    CONF_AUTH_BASE_URL,
    CONF_BASE_URL,
    CONF_ENABLE_STATISTICS,
    CONF_HTTP_TIMEOUT,
    CONF_IMPERSONATE,
    CONF_MONTHLY_FEE,
    CONF_PASSWORD,
    CONF_POINT,
    CONF_SCAN_INTERVAL,
    CONF_STATISTICS_SUFFIX,
    CONF_TIMEZONE,
    CONF_TOKEN_BUFFER,
    CONF_USERNAME,
    CONF_VAT,
    DEFAULTS,
    DOMAIN,
    vt_hours_for,
)
from . import portal
from .statistics import async_import_statistics
from .tariff import build_tariff, compute_period, month_summary

_LOGGER = logging.getLogger(__name__)

HISTORY_DAYS = 60  # how far back to pull 15-min profile for month totals + stats backfill
RECENT_DAYS = 30  # recent window = today - 30 d .. today = 31 days, the SHORT-mode maximum
STATUS_INCOMPLETE = "neúplné dáta"
# bump when the cost formula changes: the stored statistics are then rewritten once
COST_VERSION = 2


def price_store(hass: HomeAssistant, entry_id: str) -> Store[dict]:
    """Persistent {"prices": {"YYYY-MM": [vt, nt]}, "costs": <signature of written costs>}."""
    return Store(hass, 1, f"{DOMAIN}.{entry_id}")


def merged_options(entry: ConfigEntry) -> dict:
    return {**DEFAULTS, **entry.data, **entry.options}


def _collect_days(*profiles: dict | None) -> list[dict]:
    """Days of all profiles, oldest first; finalized values win over preliminary ones."""
    by_date: dict[str, dict] = {}
    for kind in ("preConsumption", "consumption"):
        for profile in profiles:
            for day in (((profile or {}).get("electricity") or {}).get(kind) or []):
                by_date[str(day.get("date"))] = day
    return [by_date[d] for d in sorted(by_date)]


def _day_start(value, tz: ZoneInfo) -> datetime | None:
    """Local midnight of an ISO date (or datetime string); None if unparsable."""
    try:
        d = date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None
    return datetime(d.year, d.month, d.day, tzinfo=tz)


def _safe(label: str, fn, default=None):
    try:
        return fn()
    except SseAuthError:  # rejected login: every further call would try it again
        raise
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("%s fetch failed: %s", label, err)
        return default


class SseEnergyCoordinator(DataUpdateCoordinator[dict]):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry):
        self.entry = entry
        self.opts = merged_options(entry)
        self.tz = ZoneInfo(self.opts[CONF_TIMEZONE])
        self.base_tariff = build_tariff(self.opts)   # config fallback
        self.currency = self.base_tariff.currency
        self.enable_statistics = bool(self.opts[CONF_ENABLE_STATISTICS])
        self.store = price_store(hass, entry.entry_id)
        self.stored: dict | None = None   # loaded on the first update
        self._last_good: dict[str, dict] = {}
        self.client = SseClient(
            username=self.opts[CONF_USERNAME],
            password=self.opts[CONF_PASSWORD],
            point=self.opts[CONF_POINT],
            base_url=self.opts[CONF_BASE_URL],
            auth_base_url=self.opts[CONF_AUTH_BASE_URL],
            timeout=int(self.opts[CONF_HTTP_TIMEOUT]),
            impersonate=self.opts[CONF_IMPERSONATE],
            token_buffer=int(self.opts[CONF_TOKEN_BUFFER]),
        )
        super().__init__(
            hass, _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=int(self.opts[CONF_SCAN_INTERVAL])),
        )

    def _fetch_stable(self, label: str, fn) -> dict | None:
        """Slowly changing contract data: a failed request falls back to the last reply."""
        reply = _safe(label, fn)
        if reply:
            self._last_good[label] = reply
        return self._last_good.get(label)

    def _effective_tariff(self, contract: portal.ContractInfo, dist_rate=None, tariff_code=None):
        """Build the effective tariff from the live API: energy prices from the contract
        and the calibrated distribution rate, both x configured VAT. VT/NT
        hours come from the user's option override (already in base_tariff) or, if
        unset, the preset for the contract tariff/product."""
        vat = float(self.opts[CONF_VAT])
        fields: dict = {"monthly_fee": float(self.opts[CONF_MONTHLY_FEE]) * vat}
        prices = tuple(
            (ym, vt / 1000.0 * vat, nt / 1000.0 * vat)
            for ym, (vt, nt) in sorted((self.stored or {}).get("prices", {}).items())
        )
        if prices:
            _, fields["price_vt"], fields["price_nt"] = prices[-1]
            fields["price_history"] = prices
        if dist_rate is not None:
            fields["dist_rate"] = dist_rate * vat
        if not self.base_tariff.vt_hours:  # no user override -> derive from tariff preset
            product = contract.product if contract else None
            distr = contract.distr_tariff if contract else None
            preset = vt_hours_for(tariff_code) or vt_hours_for(product) or vt_hours_for(distr)
            if preset:
                fields["vt_hours"] = preset
            else:
                _LOGGER.warning(
                    "VT hours of tariff %s are unknown, everything is counted as NT; "
                    "set them in the integration options", tariff_code or product or distr,
                )
        return replace(self.base_tariff, **fields)

    def _fetch_and_compute(self) -> dict:
        """Blocking; runs in executor."""
        self.client.ensure_login()  # one attempt; a rejected login must not be repeated per call
        today = datetime.now(self.tz).date()
        ym = today.strftime("%Y-%m")
        win_from = (today - timedelta(days=3 * 365)).isoformat()
        win_to = today.isoformat()

        # --- account profile: earliest available data bounds the history we request ---
        ui = portal.parse_user_info(self._fetch_stable("user-info", self.client.fetch_user_info) or {})
        if ui.min_date_from and ui.min_date_from > win_from:
            win_from = ui.min_date_from

        # --- contract (prices/product/distribution) + tariff / advance payment ---
        dp = self._fetch_stable("delivery-point", self.client.fetch_delivery_point)
        contract = portal.parse_delivery_point(dp or {})
        dpi_raw = self._fetch_stable("delivery-point-info", self.client.fetch_delivery_point_info)
        dpi = portal.parse_delivery_point_info(dpi_raw or {})
        if not dp and not dpi_raw and not self.base_tariff.vt_hours:
            # without the tariff the VT hours are unknown and all energy would be stored as NT
            raise SseError("contract data unavailable")
        self.stored["prices"] = portal.update_prices(
            self.stored.get("prices", {}), contract.price_vt_mwh, contract.price_nt_mwh, ym
        )

        # --- official per-year totals + costs (authoritative) ---
        cs = self._fetch_stable("consumption-summary", self.client.fetch_consumption_summary)
        years = portal.parse_consumption_summary(cs or {})
        year = portal.latest_year(years)

        # calibrate distribution to the last official year (distribution EUR / kWh, without VAT)
        calib_rate = None
        if year and year.total_kwh:
            calib_rate = year.distribution_eur / year.total_kwh
        tariff = self._effective_tariff(contract, calib_rate, dpi.tariff)

        # --- ongoing billing year (day after the last completed year) ---
        bill_from, bill_to = portal.current_billing_period(year.period_to if year else None, today)
        if ui.min_date_from and bill_from < ui.min_date_from:
            bill_from = ui.min_date_from
        # SHORT window (<= 31 days) returns current-month preConsumption; LONG window returns
        # finalized consumption up to the end of last month -> merge both for the whole year
        # to date. The recent window is a fixed 31 days: anchoring it to the 1st of the month
        # made it 32-33 days on the 30th/31st, the portal switched to LONG mode and the current
        # month vanished. 31 days also covers the previous month while the portal hasn't
        # finalized it yet (first days of a month).
        recent_from = (today - timedelta(days=RECENT_DAYS)).isoformat()
        profile_recent = self.client.fetch_profile(recent_from, win_to)   # core; may raise
        profile_year = _safe("year-profile", lambda: self.client.fetch_profile(bill_from, win_to))
        merged = _collect_days(profile_year, profile_recent)
        # the recent window may reach into the previous billing year
        ytd_days = [d for d in merged if str(d.get("date")) >= bill_from]
        ytd = compute_period({"electricity": {"consumption": ytd_days}}, None, tariff, bill_from, win_to)
        known = compute_period({"electricity": {"consumption": merged}}, None, tariff, recent_from, win_to)
        month = month_summary(known.year_months, ym, tariff)
        yest = known.daily_data[-1] if known.daily_data else None
        last_data_date = yest.date if yest else None
        stats_days = merged

        # --- plausibility: a LONG-mode or partial reply must not be published as valid
        # (month = 0, "yesterday" = end of last month) nor imported into statistics ---
        prev = self.data or {}
        prev_date = prev.get("last_data_date")
        month_missing = ym not in known.year_months and (today.day > 3 or not merged)
        # without the long profile the "year" would be just the last 31 days
        ytd_missing = not merged or (profile_year is None and bill_from < recent_from)
        problems = []
        if prev_date and (last_data_date is None or str(last_data_date) < str(prev_date)):
            problems.append(f"last data day {last_data_date} is older than previous {prev_date}")
        if month_missing:
            problems.append(f"current month {ym} missing (got {', '.join(sorted(known.year_months)) or 'none'})")
        if ytd_missing:
            problems.append(f"profile since {bill_from} missing")
        incomplete = bool(problems)
        if incomplete:
            _LOGGER.warning(
                "incomplete profile %s .. %s (%d days, last %s): %s; %s, statistics import skipped",
                recent_from, win_to, len(merged), last_data_date, "; ".join(problems),
                "keeping previous values" if prev else "incomplete totals unavailable",
            )
            stats_days = []
            if prev:
                state = {**prev, "last_update": datetime.now(self.tz), "last_fetch_status": STATUS_INCOMPLETE}
                return {"state": state, "days": stats_days, "tariff": tariff, "bill_from": bill_from}

        # --- finances ---
        balance = portal.parse_balance(_safe("balance", self.client.fetch_balance, {}) or {})
        invoices = portal.parse_invoices(_safe("invoices", lambda: self.client.fetch_invoices(win_from, win_to), {}) or {})
        payments_raw = _safe("payments", lambda: self.client.fetch_payments(win_from, win_to))
        payments = portal.parse_payments(payments_raw or {})
        meter = portal.parse_meter_info(_safe("meter", self.client.fetch_meter_info, {}) or {})
        outage = portal.parse_outage(_safe("outage", self.client.fetch_outage, {}) or {})
        advances_ytd = portal.sum_advances_since(payments_raw, bill_from) if payments_raw else None
        ytd_cost = None if ytd_missing else ytd.totals.total_eur
        if ytd_cost is not None and advances_ytd is not None:
            ytd_net = round(advances_ytd - ytd_cost, 2)
            ytd_status = portal.status_from_net(ytd_net)
        else:
            ytd_net = None
            ytd_status = None

        now = datetime.now(self.tz)
        exp = self.client.expires_at
        settlement = invoices.get("settlement") or {}
        last_pay = payments.get("last") or {}
        bal_status, bal_net = portal.classify_balance(balance.get("outstanding"), balance.get("excess"))

        state = {
            # live (current month, estimate from 15-min data + contract prices)
            "month_consumption": None if month_missing else month.total_kwh,
            "month_vt": None if month_missing else month.vt_kwh,
            "month_nt": None if month_missing else month.nt_kwh,
            "month_cost": None if month_missing else month.cost_eur,
            "yesterday_consumption": yest.total if yest else None,
            "yesterday_vt": yest.vt if yest else None,
            "yesterday_nt": yest.nt if yest else None,
            # period starts -> `last_reset` of the TOTAL energy sensors
            "month_start": datetime(today.year, today.month, 1, tzinfo=self.tz),
            "yesterday_start": _day_start(last_data_date, self.tz),
            "year_start": _day_start(year.period_from, self.tz) if year else None,
            "ytd_start": _day_start(bill_from, self.tz),
            # official latest completed billing year (from SSE, without VAT)
            "year_consumption": year.total_kwh if year else None,
            "year_vt": year.vt_kwh if year else None,
            "year_nt": year.nt_kwh if year else None,
            "year_energy_cost": year.energy_eur if year else None,
            "year_distribution_cost": year.distribution_eur if year else None,
            "year_total_cost": year.total_eur if year else None,
            "year_period": (f"{year.period_from} .. {year.period_to}" if year else None),
            # ongoing-year estimate (paid advances - running cost)
            "year_to_date_consumption": None if ytd_missing else ytd.totals.total_kwh,
            "year_to_date_cost": ytd_cost,
            "year_to_date_paid": advances_ytd,
            "year_estimate_net": ytd_net,
            "year_estimate_status": ytd_status,
            "current_billing_period": f"{bill_from} .. {bill_to}",
            # prices / contract (from API)
            "price_vt": round(tariff.price_vt, 4) if tariff.price_vt is not None else None,
            "price_nt": round(tariff.price_nt, 4) if tariff.price_nt is not None else None,
            "distribution_rate_calibrated": round(tariff.dist_rate, 5) if tariff.dist_rate else None,
            "advance_amount": dpi.advance_amount,
            "advance_frequency": dpi.advance_frequency,
            "product": contract.product,
            "distribution_tariff": contract.distr_tariff,
            "distribution_company": contract.distr_company,
            "main_breaker": contract.breaker_a,
            "phases": contract.phases,
            "meter_serial": contract.meter_serial or meter.get("serial"),
            "meter_type": meter.get("meter_type"),
            "contract_number": contract.contract_number,
            "invoice_cycle": contract.invoice_cycle,
            # finances
            "balance_outstanding": balance.get("outstanding"),
            "balance_excess": balance.get("excess"),
            "balance_status": bal_status,
            "balance_net": bal_net,
            "last_settlement_amount": settlement.get("amount"),
            "last_settlement_status": settlement.get("status"),
            "last_settlement_period": (
                f"{settlement.get('period_from')} .. {settlement.get('period_to')}" if settlement else None
            ),
            "last_settlement_due": settlement.get("due_date"),
            "last_payment_amount": last_pay.get("amount"),
            "last_payment_date": last_pay.get("date"),
            "payments_paid_sum": payments.get("paid_sum"),
            # diagnostics
            "token_expires_at": datetime.fromtimestamp(exp, self.tz) if exp else None,
            "last_update": now,
            "last_data_date": last_data_date,
            "last_fetch_status": STATUS_INCOMPLETE if incomplete else "ok",
            "portal_outage_active": outage.get("active"),
            "portal_outage_message": outage.get("title"),
        }
        return {"state": state, "days": stats_days, "tariff": tariff, "bill_from": bill_from}

    async def _async_update_data(self) -> dict:
        if self.stored is None:
            self.stored = await self.store.async_load() or {}
        prices = self.stored.get("prices")
        try:
            result = await self.hass.async_add_executor_job(self._fetch_and_compute)
        except SseAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except SseError as err:
            raise UpdateFailed(str(err)) from err
        except Exception as err:  # noqa: BLE001
            raise UpdateFailed(f"unexpected error: {err}") from err

        if self.stored["prices"] != prices:
            await self.store.async_save(self.stored)

        if self.enable_statistics:
            tariff, days = result["tariff"], result["days"]
            costs = f"{COST_VERSION}|{self.opts[CONF_VAT]}|{tariff.vt_hours}"
            full = self.stored.get("costs") != costs
            try:
                n = await async_import_statistics(
                    self.hass, tariff, days, self.opts[CONF_TIMEZONE],
                    suffix=self.opts.get(CONF_STATISTICS_SUFFIX, ""), full=full,
                )
                complete = days and str(days[0].get("date")) <= result["bill_from"]
                if full and complete and tariff.price_vt is not None and tariff.dist_rate is not None:
                    self.stored["costs"] = costs
                    await self.store.async_save(self.stored)
                if n:
                    _LOGGER.info("imported %d hourly statistics points", n)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("statistics import failed: %s", err)

        return result["state"]
