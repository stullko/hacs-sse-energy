"""Tariff & cost math.

Pure Python (no Home Assistant imports); shared, unit-tested logic.

Notes:
  * profile-measurement returns 15-min readings; `value` is average power (kW),
    so energy = raw sum / 4, applied only at aggregation points (roundkwh).
  * distribucia() applies the calibrated distribution rate (EUR/kWh).
  * Monetary values use half-away-from-zero rounding via Decimal(ROUND_HALF_UP)
    on the shortest float repr, so totals match the official invoice.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from .models import DayTotals, MonthSummary, PeriodResult, Totals


def round_half_up(value: float, ndigits: int = 2) -> float:
    """Round to ndigits, half away from zero (matches the invoice rounding)."""
    q = Decimal(1).scaleb(-ndigits)
    return float(Decimal(repr(float(value))).quantize(q, rounding=ROUND_HALF_UP))


def roundkwh(power_sum: float) -> float:
    """15-min average power (kW) summed -> energy: round(power_sum / 4, 2)."""
    return round_half_up(power_sum / 4.0, 2)


@dataclass(frozen=True)
class TariffConfig:
    """Effective (VAT-inclusive) tariff parameters, sourced live from the API.

    `price_vt` / `price_nt` are EUR/kWh incl. VAT; `dist_rate` is the calibrated
    all-in distribution EUR/kWh incl. VAT (official yearly distribution fee / total kWh).
    `monthly_fee` is the fixed payment in EUR/month incl. VAT. `price_history` holds
    (first month "YYYY-MM", VT, NT) in ascending order, so that a price change does not
    alter the cost of the months before it.
    Any of them may be None when the API hasn't supplied the data yet - cost is
    then reported as unavailable while kWh are still counted. No prices are ever
    hardcoded; the coordinator fills these in from the live contract + calibration.
    """

    price_vt: float | None = None
    price_nt: float | None = None
    dist_rate: float | None = None
    vt_hours: tuple[int, ...] = ()
    currency: str = "EUR"
    monthly_fee: float = 0.0
    price_history: tuple[tuple[str, float, float], ...] = ()

    def prices(self, ym: str) -> tuple[float | None, float | None]:
        """(VT, NT) price valid in the month; the oldest known one for earlier months."""
        found = (self.price_vt, self.price_nt)
        for i, (since, vt, nt) in enumerate(self.price_history):
            if i == 0 or since <= ym:
                found = (vt, nt)
        return found

    def is_vt(self, hour: int) -> bool:
        return hour in self.vt_hours


def distribucia(vt_kwh: float, nt_kwh: float, t: TariffConfig) -> float | None:
    """Distribution charge for one month from the calibrated EUR/kWh rate.

    Returns None when no calibrated rate is available (e.g. no completed billing
    year yet) - there is no hardcoded distribution formula fallback."""
    if t.dist_rate is None:
        return None
    return round_half_up(t.dist_rate * (vt_kwh + nt_kwh), 2)


def _hour_of(period_from: str) -> int:
    return int(period_from.split(":")[0])


def compute_period(
    consumption_obj: dict,
    payment_obj: dict | None,
    tariff: TariffConfig,
    period_from: str,
    period_to: str,
    source: str = "consumption",
) -> PeriodResult:
    """Aggregate a consumption profile into period + per-month VT/NT totals and cost."""
    paid = 0.0
    if payment_obj:
        for adv in (payment_obj.get("advancePayments") or []):
            if adv.get("status") == "PAID":
                paid += float((adv.get("totalAmount") or {}).get("value") or 0.0)

    year_months: dict[str, dict[str, float]] = {}
    vt_power_total = 0.0
    nt_power_total = 0.0
    total_power = 0.0
    daily: list[DayTotals] = []

    electricity = (consumption_obj or {}).get("electricity") or {}
    for day in (electricity.get(source) or []):
        date = day.get("date")
        ym = str(date)[:7]
        day_sum = day_vt = day_nt = 0.0
        ym_bucket = year_months.setdefault(ym, {"vt": 0.0, "nt": 0.0, "sum": 0.0})

        for slot in (day.get("data") or []):
            hour = _hour_of(slot.get("periodFrom", "0:00"))
            value = float(slot.get("value") or 0.0)
            if tariff.is_vt(hour):
                day_vt += value
                vt_power_total += value
                ym_bucket["vt"] += value
            else:
                day_nt += value
                nt_power_total += value
                ym_bucket["nt"] += value
            day_sum += value
            total_power += value
            ym_bucket["sum"] += value

        daily.append(
            DayTotals(date=date, nt=roundkwh(day_nt), vt=roundkwh(day_vt), total=roundkwh(day_sum))
        )

    vt_kwh = roundkwh(vt_power_total)
    nt_kwh = roundkwh(nt_power_total)
    total_kwh = roundkwh(total_power)

    months = [month_summary(year_months, ym, tariff) for ym in year_months]
    vt_eur = nt_eur = None
    if tariff.price_vt is not None:
        vt_eur = round_half_up(sum(m.vt_eur for m in months), 2)
    if tariff.price_nt is not None:
        nt_eur = round_half_up(sum(m.nt_eur for m in months), 2)

    distribution_total: float | None = None
    if tariff.dist_rate is not None:
        distribution_total = round_half_up(sum(m.distribution_eur for m in months), 2)

    if vt_eur is not None and nt_eur is not None and distribution_total is not None:
        total_eur = round_half_up(
            vt_eur + nt_eur + distribution_total + len(months) * tariff.monthly_fee, 2
        )
        balance = paid - total_eur  # advances paid minus computed cost
    else:
        total_eur = None
        balance = None

    totals = Totals(
        nt_kwh=nt_kwh,
        nt_eur=nt_eur,
        vt_kwh=vt_kwh,
        vt_eur=vt_eur,
        total_kwh=total_kwh,
        total_eur=total_eur,
        distribucia_eur=distribution_total,
        paid_eur=paid,
        balance_eur=balance,
    )
    return PeriodResult(
        period_from=period_from,
        period_to=period_to,
        totals=totals,
        year_months=year_months,
        daily_data=daily,
    )


def month_summary(year_months: dict[str, dict[str, float]], ym: str, t: TariffConfig) -> MonthSummary:
    """kWh and cost of one month; the fixed fee is included once the month has data."""
    bucket = year_months.get(ym, {"vt": 0.0, "nt": 0.0, "sum": 0.0})
    vt_kwh = roundkwh(bucket["vt"])
    nt_kwh = roundkwh(bucket["nt"])
    total_kwh = roundkwh(bucket["sum"])
    price_vt, price_nt = t.prices(ym)
    fee = t.monthly_fee if ym in year_months else 0.0
    vt_eur = round_half_up(vt_kwh * price_vt, 2) if price_vt is not None else None
    nt_eur = round_half_up(nt_kwh * price_nt, 2) if price_nt is not None else None
    dist_eur = distribucia(vt_kwh, nt_kwh, t)  # None when no calibrated rate
    if vt_eur is not None and nt_eur is not None and dist_eur is not None:
        cost_eur = round_half_up(vt_eur + nt_eur + dist_eur + fee, 2)
    else:
        cost_eur = None
    return MonthSummary(
        ym=ym,
        vt_kwh=vt_kwh,
        nt_kwh=nt_kwh,
        total_kwh=total_kwh,
        vt_eur=vt_eur,
        nt_eur=nt_eur,
        distribution_eur=dist_eur,
        cost_eur=cost_eur,
    )


def hourly_energy(day: dict, tariff: TariffConfig) -> list[tuple[int, float, float, float]]:
    """Group a day's 15-min slots into hourly energy (kWh): (hour, total, vt, nt)."""
    buckets: dict[int, list[float]] = {}
    for slot in (day.get("data") or []):
        hour = _hour_of(slot.get("periodFrom", "0:00"))
        value = float(slot.get("value") or 0.0)
        buckets.setdefault(hour, [0.0, 0.0, 0.0])
        energy = value / 4.0
        buckets[hour][0] += energy
        if tariff.is_vt(hour):
            buckets[hour][1] += energy
        else:
            buckets[hour][2] += energy
    out: list[tuple[int, float, float, float]] = []
    for hour in sorted(buckets):
        tot, vt, nt = buckets[hour]
        out.append((hour, tot, vt, nt))
    return out


def parse_vt_hours(raw) -> tuple[int, ...]:
    """Normalise a VT-hours option (str '0,1,10,15' or list) to a tuple of ints.

    Raises ValueError for anything that is not an hour 0..23."""
    if raw is None or raw == "":
        return ()
    if isinstance(raw, str):
        raw = [p for p in raw.replace(";", ",").split(",") if p.strip() != ""]
    hours = tuple(int(h) for h in raw)
    if any(not 0 <= h <= 23 for h in hours):
        raise ValueError(f"VT hours must be 0-23: {hours}")
    return hours


def build_tariff(opts: dict) -> TariffConfig:
    """Skeleton tariff from options - carries only VT-hour windows and currency.

    Energy prices and the distribution rate are NOT taken from options (no hardcoded
    prices); the coordinator fills them from the live contract + yearly calibration."""
    from .const import CONF_CURRENCY, CONF_VT_HOURS

    return TariffConfig(
        vt_hours=parse_vt_hours(opts.get(CONF_VT_HOURS)),
        currency=str(opts.get(CONF_CURRENCY, "EUR")),
    )
