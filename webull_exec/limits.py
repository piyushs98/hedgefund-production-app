"""Hard caps. They do not change paper sizing."""

from __future__ import annotations

import os

TICKERS = (
    "SPY",
    "QQQ",
    "IWM",
    "AAPL",
    "MSFT",
    "NVDA",
    "AMZN",
    "META",
    "GOOGL",
    "TSLA",
)
MAX_QTY = 1
MAX_OPEN = 3
MAX_PREMIUM = 7.50
DAILY_STOP_R = -3.0
CUMULATIVE_LOSS = -1000.0
START_EQUITY_DEFAULT = 10000.0
MIN_SCORE_DEFAULT = 80
LIVE_MIN_SCORE = 80
RISK_PER_TRADE = 0.015
CUMULATIVE_LOSS_FRACTION = 0.10
REVIEW_FRACTION = 0.85
FLOOR_FRACTION = 0.75
ENTRY_WAIT_S = 90
ENTRY_CAP_S = 240
CANCEL_RETRY_S = 5
CANCEL_BUDGET_S = 60
EXIT_REPRICE_S = 30
EXIT_CRITICAL_S = 120
STOP_UNPROTECTED_S = 60
STOP_TYPES = ("STOP_LOSS_LIMIT", "STOP_LOSS")


def configured_stop_type() -> str:
    """WEBULL_STOP_TYPE. Anything else, including unset, is STOP_LOSS_LIMIT."""
    raw = (os.environ.get("WEBULL_STOP_TYPE") or "").strip().upper()
    if raw in STOP_TYPES:
        return raw
    return "STOP_LOSS_LIMIT"


def other_stop_type(kind: str) -> str:
    if kind == "STOP_LOSS":
        return "STOP_LOSS_LIMIT"
    return "STOP_LOSS"


def stop_limit_price(stop: float) -> float:
    """Limit one paper spread-cap (8%) through the stop, floored at one cent."""
    price = round(float(stop) * 0.92, 2)
    if price > float(stop):
        price = round(float(stop), 2)
    return max(0.01, price)


def money(price: float) -> str:
    return f"{float(price):.2f}"


def entry_limit_price(paper_ask: float, webull_ask: float | None) -> tuple[str | None, str | None]:
    """Limit is max(paper ask, Webull ask) + $0.05, capped at paper ask × 1.05.

    Returns (limit_text, None). Returns (None, "price_gap") when the Webull
    ask is missing or the cap is below that ask. The caller must not send.
    """
    try:
        paper = float(paper_ask)
    except (TypeError, ValueError):
        return None, "price_gap"
    if paper <= 0:
        return None, "price_gap"
    try:
        ask = float(webull_ask) if webull_ask is not None else None
    except (TypeError, ValueError):
        ask = None
    if ask is None or ask <= 0:
        return None, "price_gap"
    cap = float(money(paper * 1.05))
    if cap < ask:
        return None, "price_gap"
    raw = max(paper, ask) + 0.05
    limit = min(float(money(raw)), cap)
    if limit < ask:
        return None, "price_gap"
    return money(limit), None


def min_score() -> float:
    """EXECUTOR_MIN_SCORE. Blank, non-numeric, and non-positive fall back to 80."""
    raw = (os.environ.get("EXECUTOR_MIN_SCORE") or "").strip()
    if not raw:
        return float(MIN_SCORE_DEFAULT)
    try:
        value = float(raw)
    except ValueError:
        return float(MIN_SCORE_DEFAULT)
    if value <= 0:
        return float(MIN_SCORE_DEFAULT)
    return value


def min_score_text() -> str:
    value = min_score()
    if abs(value - round(value)) < 1e-9:
        return str(int(round(value)))
    return f"{value:.1f}"


def start_equity() -> float:
    """EXECUTOR_START_EQUITY. Blank, non-numeric, and non-positive fall back to 10000."""
    raw = (os.environ.get("EXECUTOR_START_EQUITY") or "").strip()
    if not raw:
        return START_EQUITY_DEFAULT
    try:
        value = float(raw)
    except ValueError:
        return START_EQUITY_DEFAULT
    if value <= 0:
        return START_EQUITY_DEFAULT
    return value


def account_equity(realized_pnl: float) -> float:
    return start_equity() + float(realized_pnl)


def daily_loss_limit() -> float:
    """Dollar −3R on the tracked book. −$450 at a $10,000 start."""
    one_r = round(start_equity() * RISK_PER_TRADE, 2)
    return round(DAILY_STOP_R * one_r, 2)


def cumulative_loss_cap() -> float:
    """−10% of the start. −$1,000 at $10,000. CUMULATIVE_LOSS is that base only."""
    return round(-CUMULATIVE_LOSS_FRACTION * start_equity(), 2)


def review_level() -> float:
    return round(REVIEW_FRACTION * start_equity(), 2)


def floor_level() -> float:
    return round(FLOOR_FRACTION * start_equity(), 2)


def _book_dollars(amount: float) -> str:
    rounded = round(float(amount), 2)
    if abs(rounded - round(rounded)) < 1e-9:
        return f"${round(rounded):,}"
    return f"${rounded:,.2f}"


def equity_line(realized_pnl: float = 0.0) -> str:
    """equity $10,000 → $X (+/−Y%). Whole dollars, one decimal percent."""
    start = start_equity()
    equity = account_equity(realized_pnl)
    pct = 0.0 if not start else (equity - start) / start * 100.0
    return f"equity {_book_dollars(start)} → {_book_dollars(equity)} ({pct:+.1f}%)"
