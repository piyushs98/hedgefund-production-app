"""Shadow fill math. Missing inputs stay None. Nothing here trades."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

CT = ZoneInfo("America/Chicago")
OPEN_HOUR = 8
OPEN_MINUTE = 30


def _float(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _moment(value):
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _minute(value):
    moment = _moment(value)
    if moment is None:
        return None
    local = moment.astimezone(CT).replace(second=0, microsecond=0)
    return local


def _bar_ts(bar):
    if isinstance(bar, dict):
        for key in ("ts", "time", "datetime"):
            if key in bar:
                return _moment(bar.get(key))
        return None
    if isinstance(bar, (tuple, list)) and bar:
        return _moment(bar[0])
    return None


def _bar_field(bar, names):
    if isinstance(bar, dict):
        for key in names:
            if key in bar:
                return _float(bar.get(key))
        return None
    if isinstance(bar, (tuple, list)) and len(bar) > 1:
        return _float(bar[1])
    return None


def price_at(bars, moment):
    """Close of the 1-minute bar at this timestamp. A neighbor is not a stand-in."""
    target = _minute(moment)
    if target is None or not bars:
        return None
    for bar in bars:
        ts = _bar_ts(bar)
        if ts is None or _minute(ts) != target:
            continue
        close = _bar_field(bar, ("close", "Close"))
        if close is not None and close > 0:
            return close
    return None


def session_open(bars):
    """Open of the 08:30 CT minute. A later minute is not the open."""
    if not bars:
        return None
    for bar in bars:
        ts = _bar_ts(bar)
        if ts is None:
            continue
        local = ts.astimezone(CT)
        if local.hour != OPEN_HOUR or local.minute != OPEN_MINUTE:
            continue
        opened = _bar_field(bar, ("open", "Open"))
        if opened is not None and opened > 0:
            return opened
    return None


def est_real_price(quote_used, delta, spot_now, spot_then):
    """Option quote plus delta times the spot move since that quote."""
    quote = _float(quote_used)
    got = _float(delta)
    now = _float(spot_now)
    then = _float(spot_then)
    if quote is None or got is None or now is None or then is None:
        return None
    return quote + got * (now - then)


def relative_strength(spot, opened, spy_move_pct, direction):
    """Ticker percent since the open, minus SPY percent since the open.

    A call matches a positive result. A put matches a negative one.
    Zero and an unknown direction leave the match empty.
    """
    price = _float(spot)
    base = _float(opened)
    spy = _float(spy_move_pct)
    if price is None or base is None or base == 0 or spy is None or price <= 0:
        return None, None
    rs = (price - base) / base * 100.0 - spy
    text = str(direction or "").upper()
    if text.startswith("P"):
        side = "PUT"
    elif text.startswith("C"):
        side = "CALL"
    else:
        return rs, None
    if rs == 0:
        return rs, None
    match = (rs > 0 and side == "CALL") or (rs < 0 and side == "PUT")
    return rs, 1 if match else 0


def _norm_cdf(value: float) -> float:
    return 0.5 * (1.0 + math.erf(value / math.sqrt(2.0)))


def _norm_pdf(value: float) -> float:
    return math.exp(-0.5 * value * value) / math.sqrt(2.0 * math.pi)


def black_scholes_greeks(spot, strike, iv, dte_days, rate, *, put=False):
    """Delta, gamma, theta per calendar day, and vega. Missing inputs stay None."""
    price = _float(spot)
    strike_px = _float(strike)
    sigma = _float(iv)
    days = _float(dte_days)
    borrow = _float(rate)
    if (
        price is None
        or strike_px is None
        or sigma is None
        or days is None
        or borrow is None
        or price <= 0
        or strike_px <= 0
        or sigma <= 0
        or days <= 0
    ):
        return None
    expiry = days / 365.0
    root = math.sqrt(expiry)
    d1 = (math.log(price / strike_px) + (borrow + 0.5 * sigma * sigma) * expiry) / (sigma * root)
    d2 = d1 - sigma * root
    density = _norm_pdf(d1)
    call_delta = _norm_cdf(d1)
    delta = call_delta - 1.0 if put else call_delta
    gamma = density / (price * sigma * root)
    vega = price * density * root
    theta_year = -price * density * sigma / (2.0 * root)
    discount = borrow * strike_px * math.exp(-borrow * expiry)
    if put:
        theta_year += discount * _norm_cdf(-d2)
    else:
        theta_year -= discount * _norm_cdf(d2)
    return {
        "delta": delta,
        "gamma": gamma,
        "theta": theta_year / 365.0,
        "vega": vega,
    }
