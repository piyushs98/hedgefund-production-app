"""
master_bot.py — Macro trading loop only (no web server).

This module is pure trading logic: portfolio scans, CEO synthesis, and
`run_macro_loop()`. Flask / keep_alive / PORT binding live exclusively in
`main.py` (the Render orchestrator). Do not reintroduce app.run() here or
in modules imported at the top level of this file.

Key design notes:
  * Single run_portfolio_scan() used by the live 30-min market-hours loop
    and the optional BYPASS_MARKET_HOURS developer one-shot.
  * scoring_engine.py grades pillars from raw numbers + dynamic weights.
  * CEO output uses a strict per-ticker Markdown schema; DeepSeek primary
    (Gemini backup) falls back to a deterministic numeric formatter.
  * Pre-market CoS uses Gemini primary; midday macro uses DeepSeek primary
    (Gemini reserved for the morning brief). Trade scans use DeepSeek.
  * CircuitBreaker, telemetry, and strike_selector handle resilience,
    backtest logging, and contract selection on EXECUTE.
  * Secrets are env-only (config.assert_secrets crashes early).
"""

import json
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from datetime import datetime, timezone

import pytz
import requests
import yfinance as yf
from google import genai

import config
import broadcaster
import telemetry
import scoring_engine
import strike_selector
import signal_gate
import virtual_broker
import llm_chain
from circuit_breaker import CircuitBreaker
from yf_client import SESSION

# ---------------------------------------------------------------------------
# Network / LLM hard limits
# ---------------------------------------------------------------------------
# Wall-clock budget per external call. Keep well under gunicorn --timeout 120
# so a hung Yahoo/Gemini request cannot pin a gthread until worker kill.
API_CALL_TIMEOUT_S = 20

# Unix time of the last macro-loop iteration. /status reads this.
# /health stays HTTP 200 so a slow iteration cannot restart-loop the host.
_macro_heartbeat_at: float | None = None


def note_macro_heartbeat() -> None:
    global _macro_heartbeat_at
    _macro_heartbeat_at = time.time()
# google-genai HttpOptions.timeout is in milliseconds.
LLM_HTTP_TIMEOUT_MS = 20_000
# Provider chain may use two sequential attempts (primary + backup).
LLM_CHAIN_TIMEOUT_S = API_CALL_TIMEOUT_S
LLM_CHAIN_WALL_CLOCK_S = API_CALL_TIMEOUT_S * 2


class MasterBotScanError(Exception):
    """
    Hard failure during a Master Bot scan step (timeout or unrecoverable).

    Attributes:
        step: Pipeline stage name for ops JSON (``Scan failed at: <step>``).
        is_timeout: True when the failure was a wall-clock / network timeout.
        message: Human-readable diagnostic string.
    """

    def __init__(self, message, *, step="unknown", is_timeout=False):
        super().__init__(message)
        self.message = message
        self.step = step or "unknown"
        self.is_timeout = bool(is_timeout)


# Employee tier
from data_engineer import fetch_options_data
from math_agent import calculate_swing_targets

# Memory
from news_memory import (
    SQUAWK_PUBLISHER,
    get_historical_context,
    save_headline,
    clear_expired_news,
)
import squawk_shadow
import sqlite3

# Executive briefing — scheduled 09:15–09:29 EST prep meeting.
from pre_market_meeting import generate_morning_briefing

# Scrapers
from sector_scrapers import (
    scrape_tech_sector, scrape_macro_finance,
    scrape_politics_government, fetch_overnight_futures,
    extract_article_info,
)
from gov_policy_scraper import scrape_gov_policy
from china_macro_scraper import scrape_china_macro
from earnings_calendar_scraper import scrape_earnings_calendar
import night_mode
from innovation_manager import generate_macro_catalyst_vector

# Manager tier
from managers import generate_risk_report, generate_sentiment_report, generate_ticker_manager_report
from ticker_desk import get_aggregated_briefings, fetch_pivot_data
from adversarial_agent import DevilsAdvocate

# Shared durable state with the micro Tracker (atomic load/append/write).
# save_active_trade dual-writes JSON + SQLite active_trades_store (news_room.db).
from tracker_agent import save_active_trade, load_active_trades

TICKERS = config.TICKERS
GEMINI_API_KEY = config.GEMINI_API_KEY
DEEPSEEK_API_KEY = getattr(config, "DEEPSEEK_API_KEY", "") or os.environ.get("DEEPSEEK_API_KEY", "")
BYPASS_MARKET_HOURS = os.environ.get("BYPASS_MARKET_HOURS", "false").lower() == "true"


def _gemini_client():
    """
    Gemini client with a strict per-request HTTP timeout.

    The google-genai SDK accepts timeout via Client ``http_options``
    (milliseconds). Do NOT pass ``request_options=`` to generate_content —
    that kwarg is not part of the current SDK surface and is silently
    ignored or TypeError'd depending on version.

    Prefer ``_llm_generate_text`` for new call sites — it adds DeepSeek failover.
    """
    return genai.Client(
        api_key=GEMINI_API_KEY,
        http_options={"timeout": LLM_HTTP_TIMEOUT_MS},
    )


def _llm_generate_text(
    prompt,
    *,
    step,
    system=None,
    timeout_s=LLM_CHAIN_TIMEOUT_S,
    primary="deepseek",
):
    """
    High-availability LLM text for trade-path calls.

    Default ``primary="deepseek"`` (CEO / quant / CoS ticker work).
    Meetings use llm_chain.generate_text(..., primary="gemini") directly
    (pre_market_meeting / midday_delta).

    Integrates with existing SRE envelopes:
      * Each provider attempt is wall-clock bounded (same ``timeout_s``).
      * Raises ``MasterBotScanError`` so ticker isolation / immortal loop
        paths continue to work unchanged.
      * Does not alter scoring or execution criteria — text generation only.
    """
    try:
        return llm_chain.generate_text(
            prompt,
            step=step,
            system=system,
            timeout_s=timeout_s,
            primary=primary,
        )
    except llm_chain.LLMChainError as exc:
        raise MasterBotScanError(
            exc.message,
            step=exc.step or step,
            is_timeout=exc.is_timeout,
        ) from exc
    except MasterBotScanError:
        raise
    except Exception as exc:
        name = type(exc).__name__.lower()
        msg = str(exc).lower()
        is_timeout = (
            "timeout" in name
            or "timed out" in msg
            or "timeout" in msg
            or isinstance(exc, (TimeoutError, requests.Timeout))
        )
        raise MasterBotScanError(
            str(exc) or f"LLM failed at {step}",
            step=step,
            is_timeout=is_timeout,
        ) from exc


def _call_with_timeout(fn, *, timeout_s=API_CALL_TIMEOUT_S, step="api_call"):
    """
    Run ``fn()`` under a hard wall-clock timeout.

    HTTP adapters (yf_client SESSION, Gemini HttpOptions) handle most hangs,
    but yfinance multi-request sequences and SDK edge cases can still stall.
    This wrapper guarantees the trading thread resumes within ``timeout_s``.

    IMPORTANT: do not use ``with ThreadPoolExecutor`` — its __exit__ calls
    shutdown(wait=True) and will block forever on a hung Yahoo thread after
    Future.result has already timed out.

    Raises:
        MasterBotScanError: on wall-clock timeout (is_timeout=True) or when
            the underlying call raises a requests/timeout-class error.
    """
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        future = pool.submit(fn)
        try:
            return future.result(timeout=timeout_s)
        except FuturesTimeoutError as exc:
            print(
                f"[master_bot] TIMEOUT step={step} after {timeout_s}s — "
                "aborting this call cleanly (worker not joined)"
            )
            raise MasterBotScanError(
                f"Timed out after {timeout_s}s",
                step=step,
                is_timeout=True,
            ) from exc
        except MasterBotScanError:
            raise
        except Exception as exc:
            name = type(exc).__name__.lower()
            msg = str(exc).lower()
            is_timeout = (
                "timeout" in name
                or "timed out" in msg
                or "timeout" in msg
                or isinstance(exc, (TimeoutError, requests.Timeout))
            )
            if is_timeout:
                print(f"[master_bot] TIMEOUT step={step}: {exc}")
                raise MasterBotScanError(
                    str(exc) or f"Timeout at {step}",
                    step=step,
                    is_timeout=True,
                ) from exc
            raise
    finally:
        try:
            pool.shutdown(wait=False, cancel_futures=True)
        except TypeError:
            pool.shutdown(wait=False)

# Shared with main.py / tracker_agent.py — absolute path so cwd cannot desync.
ACTIVE_TRADES_PATH = os.environ.get(
    "ACTIVE_TRADES_PATH",
    os.path.abspath(os.path.join(os.path.dirname(__file__), "active_trades.json")),
)

# Full-day NYSE closures (observed dates). Early-close days are NOT included —
# those still run the normal trading window with thinner liquidity.
# Source: NYSE Holidays & Trading Hours calendar (2026–2027).
NYSE_HOLIDAYS = {
    # ---- 2026 ----
    "2026-01-01",  # New Year's Day
    "2026-01-19",  # Martin Luther King, Jr. Day
    "2026-02-16",  # Washington's Birthday (Presidents' Day)
    "2026-04-03",  # Good Friday
    "2026-05-25",  # Memorial Day
    "2026-06-19",  # Juneteenth National Independence Day
    "2026-07-03",  # Independence Day (observed; July 4 is Saturday)
    "2026-09-07",  # Labor Day
    "2026-11-26",  # Thanksgiving Day
    "2026-12-25",  # Christmas Day
    # ---- 2027 ----
    "2027-01-01",  # New Year's Day
    "2027-01-18",  # Martin Luther King, Jr. Day
    "2027-02-15",  # Washington's Birthday (Presidents' Day)
    "2027-03-26",  # Good Friday
    "2027-05-31",  # Memorial Day
    "2027-06-18",  # Juneteenth (observed; June 19 is Saturday)
    "2027-07-05",  # Independence Day (observed; July 4 is Sunday)
    "2027-09-06",  # Labor Day
    "2027-11-25",  # Thanksgiving Day
    "2027-12-24",  # Christmas Day (observed; Dec 25 is Saturday)
}

broadcaster.WEBHOOK_URL = config.DISCORD_WEBHOOK or broadcaster.WEBHOOK_URL


# ==========================================
# 📁 ACTIVE TRADE PERSISTENCE (Tracker handoff)
# ==========================================

def record_executed_trade(ticker, contract, scan_id=None, card=None, pivot_data=None):
    """
    Append a confirmed EXECUTE position to active_trades.json via the
    Tracker agent's atomic save helper (temp file + os.replace).

    Also mirrors the position into SQLite `active_trades_store` inside
    news_room.db (via save_active_trade) so open trades survive restarts
    when the JSON file is empty.

    Stores entry_score / entry_pivot for morning carry review vs next-day
    static pivot. Does not alter scoring or execution criteria.
    Returns True on successful write.
    """
    if not contract or "error" in contract:
        return False

    entry_time = datetime.utcnow().replace(microsecond=0).isoformat() + "Z"
    entry_price = contract.get("entry_premium")
    target_price = contract.get("take_profit")
    stop_loss = contract.get("stop_loss")

    option_contract = {
        "direction": contract.get("direction"),
        "strike": contract.get("strike"),
        "expiration": contract.get("expiration"),
        "days_to_expiration": contract.get("days_to_expiration"),
        "implied_volatility": contract.get("implied_volatility"),
        "bid_ask_spread_pct": contract.get("bid_ask_spread_pct"),
        "bid": contract.get("bid"),
        "ask": contract.get("ask"),
        "quantity": int(contract.get("quantity") or 1),
    }

    notes_parts = [f"scan_id={scan_id}"] if scan_id else []
    if card is not None:
        notes_parts.append(f"score={getattr(card, 'total_score', None)}")
        notes_parts.append(f"flag={getattr(card, 'action_flag', None)}")
    if contract.get("rationale"):
        notes_parts.append(str(contract["rationale"])[:240])

    entry_score = None
    if card is not None:
        try:
            entry_score = float(getattr(card, "total_score", None))
        except (TypeError, ValueError):
            entry_score = None
    entry_pivot = None
    entry_spot = None
    if isinstance(pivot_data, dict):
        try:
            if pivot_data.get("pivot") is not None:
                entry_pivot = float(pivot_data["pivot"])
        except (TypeError, ValueError):
            entry_pivot = None
        try:
            if pivot_data.get("close") is not None:
                entry_spot = float(pivot_data["close"])
        except (TypeError, ValueError):
            entry_spot = None
    if entry_spot is None and contract.get("spot") is not None:
        try:
            entry_spot = float(contract["spot"])
        except (TypeError, ValueError):
            pass

    trade_payload = {
        # Tracker-compatible core fields
        "trade_id": str(uuid.uuid4()),
        "ticker": ticker,
        "direction": contract.get("direction"),
        "entry_price": entry_price,
        "entry_premium": entry_price,
        "entry_mid": contract.get("entry_mid") or entry_price,
        "entry_ask": contract.get("entry_ask") or contract.get("ask"),
        "bid": contract.get("bid"),
        "ask": contract.get("ask"),
        "entry_timestamp": entry_time,
        "entry_time": entry_time,
        "strike": contract.get("strike"),
        "expiration": contract.get("expiration"),
        "stop_loss": stop_loss,
        "take_profit": target_price,
        "target_price": target_price,
        "trailing_stop": None,
        "option_contract": option_contract,
        "notes": "; ".join(notes_parts),
        # Carry-review baseline (judged next day against new static pivot)
        "entry_score": entry_score,
        "entry_pivot": entry_pivot,
        "entry_spot": entry_spot,
        "entry_calendar_dte": contract.get("calendar_dte"),
        "entry_dte": contract.get("days_to_expiration"),
        "quantity": int(contract.get("quantity") or 1),
        "delta": contract.get("delta"),
        "spot": contract.get("spot"),
    }
    if contract.get("delta") is not None:
        option_contract["delta"] = contract.get("delta")
    if contract.get("spot") is not None:
        trade_payload["stop_entry_spot"] = contract.get("spot")
        option_contract["spot"] = contract.get("spot")
    try:
        import position_exits as _pex
        _pex.ensure_underlying_levels(trade_payload)
    except Exception as _und_err:
        print(f"[CEO] underlying stop_spot stamp warn {ticker}: {_und_err}")

    # Dual-write: active_trades.json + news_room.db active_trades_store
    ok = save_active_trade(trade_payload, path=ACTIVE_TRADES_PATH)
    if ok:
        try:
            import write_guard
            write_guard.record_write_ok("active_trades")
        except Exception:
            pass
        print(
            "[CEO] Successfully recorded new position to active_trades.json "
            "and SQLite active_trades_store"
        )
    else:
        try:
            import write_guard
            write_guard.record_write_fail(
                "active_trades", detail=f"{ticker} path={ACTIVE_TRADES_PATH}"
            )
        except Exception:
            pass
        print(f"[CEO] WARNING: failed to record {ticker} to {ACTIVE_TRADES_PATH}")
    return ok


def commit_open_position(
    ticker,
    contract,
    *,
    scan_id=None,
    card=None,
    pivot_data=None,
    entry_price=None,
    quantity=None,
) -> bool:
    """
    Persist a filled paper buy. If the position record does not land, reverse
    the cash debit and the gate admit. JSON is a projection of that record.
    """
    persisted = False
    try:
        persisted = bool(
            record_executed_trade(
                ticker,
                contract,
                scan_id=scan_id,
                card=card,
                pivot_data=pivot_data,
            )
        )
    except Exception as pe:
        print(f"[CEO] persist warn {ticker}: {pe}")
        persisted = False
    if persisted:
        return True
    px = entry_price
    if px is None and isinstance(contract, dict):
        px = contract.get("entry_premium")
    qty = quantity
    if qty is None and isinstance(contract, dict):
        qty = contract.get("quantity")
    print(
        f"[CEO] CRITICAL: {ticker} debit has no position record — "
        "reversing the paper buy"
    )
    try:
        undone = virtual_broker.void_unpersisted_buy(
            contract, px, quantity=qty
        )
        if not undone.get("ok"):
            print(f"[CEO] CRITICAL: void failed {ticker}: {undone}")
    except Exception as ve:
        print(f"[CEO] CRITICAL: void raised {ticker}: {ve}")
    try:
        signal_gate.get_gate().rollback_admit(ticker)
    except Exception as ge:
        print(f"[CEO] rollback_admit warn {ticker}: {ge}")
    return False


# ==========================================
# 📈 DATA HELPERS
# ==========================================

def get_latest_futures_pct(symbol="ES=F"):
    """Latest overnight futures % change captured by the futures scraper
    (stored in headlines.sentiment_score). None if nothing recent."""
    try:
        with sqlite3.connect(config.NEWS_DB_PATH, timeout=30.0) as conn:
            row = conn.execute(
                """SELECT sentiment_score FROM headlines
                   WHERE ticker = ? AND sentiment_score IS NOT NULL
                     AND timestamp >= datetime('now', '-18 hours')
                   ORDER BY timestamp DESC LIMIT 1""",
                (symbol,),
            ).fetchone()
        return float(row[0]) if row and row[0] is not None else None
    except Exception:
        return None


def fetch_atr(ticker, breaker=None):
    """ATR(14) via 1-month daily history. Returns (atr_abs, atr_pct).

    yfinance is wall-clock bounded so a hung Yahoo socket cannot stall the
    portfolio scan indefinitely.
    """
    try:
        def _fetch():
            hist = yf.Ticker(ticker, session=SESSION).history(period="1mo")
            return strike_selector.compute_atr(hist)

        atr_abs, atr_pct = _call_with_timeout(
            _fetch, timeout_s=API_CALL_TIMEOUT_S, step=f"yfinance_atr:{ticker}"
        )
        if breaker and atr_abs is not None:
            breaker.record_success(f"atr:{ticker}")
        return atr_abs, atr_pct
    except MasterBotScanError as e:
        print(f"[{ticker}] ATR fetch failed at {e.step}: {e.message}")
        if breaker:
            breaker.record_failure(f"atr:{ticker}")
        return None, None
    except Exception as e:
        print(f"[{ticker}] ATR fetch failed: {e}")
        if breaker:
            breaker.record_failure(f"atr:{ticker}")
        return None, None


def fetch_intraday_drift(ticker, breaker=None):
    """30-minute signed return (%). None in the first ~30m of RTH."""
    try:
        import ticker_desk as _td

        def _fetch():
            return _td.session_drift_pct(ticker)

        drift = _call_with_timeout(
            _fetch, timeout_s=API_CALL_TIMEOUT_S, step=f"yf_drift:{ticker}"
        )
        if breaker and drift is not None:
            breaker.record_success(f"drift:{ticker}")
        return drift
    except MasterBotScanError as e:
        print(f"[{ticker}] drift fetch failed at {e.step}: {e.message}")
        if breaker:
            breaker.record_failure(f"drift:{ticker}")
        return None
    except Exception as e:
        print(f"[{ticker}] drift fetch failed: {e}")
        if breaker:
            breaker.record_failure(f"drift:{ticker}")
        return None


def _note_news_ok() -> None:
    try:
        import fill_accounting
        fill_accounting.note_news_ok()
    except Exception:
        pass


def _split_squawk(text: str) -> tuple[str, str]:
    """Return (scored lines, First Squawk lines). Other publishers stay."""
    scored: list[str] = []
    squawk: list[str] = []
    suffix = f"({SQUAWK_PUBLISHER})"
    for line in (text or "").splitlines():
        if line.rstrip().endswith(suffix):
            squawk.append(line)
        elif line.strip():
            scored.append(line)
    return "\n".join(scored), "\n".join(squawk)


def _headline_stamp(line: str) -> str | None:
    if "[" not in line or "]" not in line:
        return None
    inner = line.split("[", 1)[1].split("]", 1)[0].strip()
    if len(inner) < 19:
        return None
    return inner[:19]


def _stage_squawk(ticker: str, squawk_text: str) -> None:
    """Stage this session's Squawk lines. The score string does not get them."""
    start, end = night_mode.squawk_window(None, NYSE_HOLIDAYS)
    since = night_mode.sqlite_utc(start)
    until = night_mode.sqlite_utc(end)
    kept = []
    for line in (squawk_text or "").splitlines():
        stamp = _headline_stamp(line)
        if stamp is not None and since <= stamp < until:
            kept.append(line)
    squawk_shadow.stage(ticker, "\n".join(kept))


_news_fallback_notes: list[str] = []


def _note_news_fallback(ticker: str, detail: str) -> None:
    _news_fallback_notes.append(f"{ticker}: {detail}")


def flush_news_fallback_errors(where: str) -> None:
    """One line for the whole pass. The score string is unchanged."""
    notes = list(_news_fallback_notes)
    _news_fallback_notes.clear()
    if not notes:
        return
    print(
        f"[news] yfinance fallback failed for {len(notes)} ticker(s) "
        f"during {where}; first: {notes[0]}"
    )


# Measured news-off input. Nov 12 and Nov 16 scored this sentence.
# Nightly Tech/Macro/Politics rows stay in the database with shadow=1.
NEWS_PARITY_TEXT = "No recent headlines or historical news found."


def ensure_news_context(ticker, breaker=None):
    """The string the scorer receives. Always the measured placeholder.

    Database contents do not change the return. This does not call Yahoo.
    First Squawk lines are still staged for the shadow log. Company
    headlines, including shadow-tagged nightly scraper rows, are not
    returned and are not passed to the scorer.
    """
    _ = breaker
    try:
        raw = get_historical_context(ticker, days=90)
        _company, squawk = _split_squawk(raw)
        _stage_squawk(ticker, squawk)
    except Exception as exc:
        print(f"[{ticker}] squawk stage skipped: {type(exc).__name__}: {exc}")
    return NEWS_PARITY_TEXT


def check_news_parity(tickers) -> bool:
    """Boot guard. Every name must return the placeholder, or no full scan runs."""
    names = list(tickers or [])
    bad = []
    for ticker in names:
        got = ensure_news_context(ticker)
        if got != NEWS_PARITY_TEXT:
            bad.append(str(ticker))
    if bad:
        print(f"[news] CRITICAL: NEWS PARITY BROKEN ({', '.join(bad)})")
        try:
            import broadcaster
            broadcaster.send_discord_alert(
                "🚨 **CRITICAL: NEWS PARITY BROKEN**", critical=True
            )
        except Exception as send_err:
            print(f"[news] parity alarm failed: {send_err}")
        return False
    print(f"[news] parity check passed ({len(names)}): {NEWS_PARITY_TEXT}")
    return True


# ==========================================
# 💼 QUANT MANAGER (context/color for the CoS — not used for scoring)
# ==========================================

def run_quant_manager(options_json, ticker_symbol):
    print(f"[{ticker_symbol}] 💼 Quant Manager (AI): Analyzing options chain for setups...")
    from llm_payloads import compact_options_for_llm
    compact = compact_options_for_llm(options_json)
    prompt = f"""
You are a Quantitative Analyst. Analyze this options data for {ticker_symbol}.
Look at the Strike prices, Implied Volatility, Volume, and Open Interest.
Identify ONE high-probability options trade (either a Call or a Put) with unusual volume or a compelling setup.
Provide the strike, expiration, and a 1-sentence quantitative rationale.

Data (ATM-compacted; full chain scored offline):
{compact}
"""
    try:
        # DeepSeek primary (trade path); Gemini backup; wall-clock bounded.
        return _llm_generate_text(
            prompt,
            step=f"llm_quant:{ticker_symbol}",
            timeout_s=LLM_CHAIN_TIMEOUT_S,
            primary="deepseek",
        )
    except Exception as e:
        # Both providers failed — soft fallback; strike_selector remains authoritative.
        print(
            f"[{ticker_symbol}] 💼 Quant Manager: LLM chain failed ({e}); "
            "using fallback note."
        )
        from llm_payloads import quant_local_note
        return quant_local_note(options_json, ticker_symbol)


# ==========================================
# 👔 CHIEF OF STAFF SYNTHESIS
# ==========================================

def run_cos_synthesis(ticker_symbol, technical_context, news_report, options_report, quant_report):
    """
    CoS brief for one ticker.

    technical_context should be lean (this ticker's specialist brief + a short
    portfolio tip) — never re-inject the full 10-ticker manager report.
    """
    print(f"[{ticker_symbol}] 👔 Chief of Staff (AI): Synthesizing Corporate Brief...")
    prompt = f"""
You are the Chief of Staff (CoS) of a quantitative hedge fund. Compile a synthesized Corporate Brief for ticker {ticker_symbol}.

--- 1. TECHNICAL CONTEXT (this ticker + short portfolio tip) ---
{technical_context}

--- 2. SENTIMENT/NEWS MANAGER REPORT ---
{news_report}

--- 3. RISK & LIQUIDITY REPORT ---
{options_report}

--- 4. QUANT MANAGER REPORT ---
{quant_report}

CRITICAL FIDELITY RULES:
- PRESERVE every specific number present in the manager reports (spreads, strikes, premiums, support/resistance, IV). Do NOT round them away or replace them with adjectives.
- Never write generic filler like "conditions look favorable" — every claim must carry its metric.
- Focus on {ticker_symbol} only; do not restate the whole book.

Structure the brief as:
- **Technical & Market Alignment**: exact levels and how they align with sentiment.
- **Execution Feasibility**: exact option pricing, spreads, risk rating, and the specific strategy (strike, expiration, premium, 20% stop, 50% target) if one exists.
- **CoS Direct Recommendation**: your advice with the deciding metrics named.
"""
    try:
        return _llm_generate_text(
            prompt,
            step=f"llm_cos:{ticker_symbol}",
            timeout_s=LLM_CHAIN_TIMEOUT_S,
            primary="deepseek",
        )
    except Exception as e:
        print(
            f"[{ticker_symbol}] 👔 CoS: LLM chain failed ({e}); "
            "using structural fallback."
        )
        from llm_payloads import structural_cos_brief
        return structural_cos_brief(
            ticker_symbol, technical_context, news_report, options_report, quant_report
        )


# ==========================================
# 👑 CEO AGENT — strict schema + deterministic numeric fallback (Task 1)
# ==========================================

def format_ceo_deterministic(card, contract=None, *, include_session_open_context=False):
    """Fills the exact required schema from real numbers. Used when trade-path
    LLMs fail AND as ground truth beneath LLM output when needed.

    include_session_open_context: only the first scan of the session may cite
    overnight futures %; later scans stay ticker-local (spot/pivot/ATR).
    """
    lm = card.metrics.get("liquidity", {})
    tm = card.metrics.get("technical", {})
    sm = card.metrics.get("sentiment", {})
    strat = ""
    if contract and "error" not in contract:
        strat = (f" Selected contract: {contract['direction']} {contract['strike']} exp "
                 f"{contract['expiration']} @ ${contract['entry_premium']} "
                 f"(SL ${contract['stop_loss']} / TP ${contract['take_profit']}, "
                 f"IV {contract['implied_volatility']}, spread {contract['bid_ask_spread_pct']}%).")
    elif contract and "error" in contract:
        strat = f" Strike selection aborted: {contract['error']}"
    if include_session_open_context:
        gap_tail = f"; overnight futures {sm.get('futures_pct')}%.\n"
    else:
        gap_tail = ".\n"
    return (
        f"### {card.ticker} - {card.action_flag}\n"
        f"* **Market Context & Gap**: Spot {tm.get('close')} vs pivot {tm.get('pivot')} "
        f"(R1 {tm.get('r1')} / S1 {tm.get('s1')}); day change {tm.get('pct_change')}%; "
        f"ATR% {tm.get('atr_pct')}{gap_tail}"
        f"* **Quantitative Liquidity Metric**: Median ATM spread {lm.get('median_atm_spread_pct')}%, "
        f"ATM volume {lm.get('total_atm_volume')}, open interest {lm.get('total_atm_open_interest')} "
        f"across {lm.get('atm_contracts')} contracts.\n"
        f"* **Sentiment Alignment**: {sm.get('headline_count')} headlines scanned — "
        f"{sm.get('bullish_hits')} bullish vs {sm.get('bearish_hits')} bearish signals; "
        f"macro read: {sm.get('macro_note')}.\n"
        f"* **Strategic Executive Decision**: Conviction engine scored "
        f"T={card.technical_score} + S={card.sentiment_score:+g} "
        f"(adversarial penalty -{card.adversarial_penalty:g}) for a total of "
        f"{card.total_score}/100, mandating {card.action_flag}.{strat}"
    )


def run_ceo_decision(
    corporate_brief,
    morning_macro_context,
    card,
    contract=None,
    *,
    include_session_open_context=False,
):
    """
    CEO Discord text for one ticker.

    Session-open macro (full pre-market brief + ES/NQ gap) is only injected on
    the first portfolio scan of the trading day so later messages stay lean
    and ticker-specific.
    """
    ticker = card.ticker
    print(
        f"[{ticker}] 👑 CEO Agent (AI): Formulating final decision "
        f"(session_open_context={'on' if include_session_open_context else 'off'})..."
    )
    snapshot = scoring_engine.metrics_snapshot_text(
        card, include_futures=include_session_open_context
    )
    contract_block = json.dumps(contract, indent=2) if contract else "No contract selected (PASS)."

    if include_session_open_context and (morning_macro_context or "").strip():
        morning_block = (
            "--- MORNING PRE-MARKET BRIEFING (session open — cite ES/NQ gap only if material) ---\n"
            f"{morning_macro_context}\n"
        )
        context_rule = (
            "5. **Market Context & Gap** = THIS ticker vs its pivot/R1/S1, spot, day change, ATR%. "
            "You MAY add one short clause on session-open ES/NQ gap from the morning briefing "
            "if it materially frames the trade. Do not paste the full pre-market futures block."
        )
    else:
        morning_block = (
            "--- SESSION OPEN MACRO ---\n"
            "Pre-market ES/NQ gap and futures status were already broadcast at the open "
            "(or on the first scan). Do NOT restate them.\n"
        )
        context_rule = (
            "5. **Market Context & Gap** means THIS TICKER only: spot vs pivot/R1/S1, "
            "day change, ATR%. FORBIDDEN in every bullet: ES=F, NQ=F, S&P 500 futures %, "
            "Nasdaq futures %, \"Gap Up\"/\"Gap Down\" as a market-wide pre-market label, "
            "or overnight futures percentages. Those are open-only context."
        )

    prompt = f"""
You are the CEO of a quantitative hedge fund making the final call on {ticker}.
The weighted scoring engine result is AUTHORITATIVE: {card.total_score}/100 -> {card.action_flag}. You may not change the flag.

{snapshot}

--- SELECTED CONTRACT (deterministic strike selector) ---
{contract_block}

{morning_block}
--- CHIEF OF STAFF CORPORATE BRIEF ---
{corporate_brief}

OUTPUT RULES (strict):
1. Output EXACTLY this Markdown structure, nothing before or after it:
### {ticker} - {card.action_flag}
* **Market Context & Gap**: ...
* **Quantitative Liquidity Metric**: ...
* **Sentiment Alignment**: ...
* **Strategic Executive Decision**: ...
2. Every bullet MUST quote the exact numbers from the RAW METRICS SNAPSHOT above (spreads, volumes, pivots, headline counts). Generic phrases without numbers are a formatting failure.
3. The Strategic Executive Decision bullet must be 2-3 sentences, cite the {card.total_score}/100 total with its pillar breakdown, and — if a contract was selected — name its strike, expiration, entry premium, stop-loss, and take-profit.
4. Do not truncate, summarize away, or omit any of the four bullets.
{context_rule}
"""
    try:
        text = _llm_generate_text(
            prompt,
            step=f"llm_ceo:{ticker}",
            timeout_s=LLM_CHAIN_TIMEOUT_S,
            primary="deepseek",
        )
        # Schema guard: if the model drifted, fall back to deterministic format
        required = ["### ", "* **Market Context & Gap**", "* **Quantitative Liquidity Metric**",
                    "* **Sentiment Alignment**", "* **Strategic Executive Decision**"]
        if not all(tag in text for tag in required):
            print(f"[{ticker}] 👑 CEO output failed schema check — using deterministic formatter.")
            return format_ceo_deterministic(
                card, contract, include_session_open_context=include_session_open_context
            )
        return text
    except Exception as e:
        # Both providers failed — never break the scan; deterministic CEO text.
        print(
            f"[{ticker}] 👑 CEO Agent: LLM chain failed ({e}); "
            "using deterministic formatter."
        )
        return format_ceo_deterministic(
            card, contract, include_session_open_context=include_session_open_context
        )


# ==========================================
# 🔁 SHARED PORTFOLIO SCAN  (was duplicated twice before)
# ==========================================

def run_night_harvest(*, include_futures: bool = True):
    """Evening harvest writes futures. A late-start catch-up does not.

    ``include_futures=False`` still refreshes the earnings calendar and the
    other scrapers. It does not call ``fetch_overnight_futures``, so no
    ES/NQ row is written. The scheduled night-mode call keeps the default.
    """
    print("[System State] Triggering background scrapers...")
    try:
        # Earnings first so the one crumb attempt lands on the blackout
        # calendar. A 429 suppresses the rest of this pass.
        scrape_earnings_calendar(TICKERS)
        if include_futures:
            fetch_overnight_futures()
        else:
            print(
                "[System State] Late harvest: earnings refresh only. "
                "Overnight futures are not written."
            )
        scrape_tech_sector()
        scrape_macro_finance()
        scrape_politics_government()
        scrape_gov_policy(TICKERS)
        scrape_china_macro(TICKERS)
        clear_expired_news()
        try:
            from news_memory import purge_synthetic_innovation_rows
            purge_synthetic_innovation_rows()
        except Exception as purge_err:
            print(f"[System] synthetic innovation purge warn: {purge_err}")
    except Exception as err:
        print(f"❌ Scraper error in night harvest: {err}")
    flush_news_fallback_errors("night harvest")
    try:
        import earnings_blackout
        earnings_blackout.log_config(alert=True)
    except Exception as earn_err:
        print(f"[Earnings] post-harvest calendar check failed: {earn_err}")


def is_us_equity_market_open(now=None):
    """
    True during regular NYSE cash session (Mon–Fri 09:30–16:00 ET),
    excluding configured full-day holidays. Early-close days still count open.
    """
    try:
        est_tz = pytz.timezone("America/New_York")
    except Exception:
        est_tz = None
    now = now or datetime.now(est_tz)
    if now.tzinfo is None and est_tz is not None:
        now = est_tz.localize(now)
    if now.weekday() > 4:
        return False
    if now.strftime("%Y-%m-%d") in NYSE_HOLIDAYS:
        return False
    t = now.time()
    trading_start = datetime.strptime("09:30:00", "%H:%M:%S").time()
    trading_end = datetime.strptime("15:59:59", "%H:%M:%S").time()
    return trading_start <= t <= trading_end


def run_portfolio_scan(
    morning_macro_context,
    breaker,
    inter_ticker_sleep=10,
    tickers=None,
    *,
    include_session_open_context=False,
):
    """
    One full pass across a ticker universe.

    Used by the live 30-min market-hours loop (and optional developer bypass).

    Pipeline per ticker:
      price/options retrieval -> technical/momentum scoring ->
      Adversarial Agent risk/veto -> strike select -> CEO decision ->
      Discord (+ virtual broker on EXECUTE).

    Args:
        morning_macro_context: Pre-market briefing text (used on first scan only).
        breaker: CircuitBreaker instance.
        inter_ticker_sleep: Seconds between tickers (rate-limit cushion).
        tickers: Universe override; defaults to config TICKERS.
        include_session_open_context: If True (first scan of the day), CEO may
            cite morning ES/NQ gap once. Later scans omit that block.

    Returns:
        dict with scan_id, tickers_scanned, results, vetoes, trades,
        discord_delivered, circuit_breaker_open.
    """
    universe = list(tickers) if tickers is not None else list(TICKERS)
    if include_session_open_context:
        print(
            "[System] Portfolio scan: session-open macro context ON "
            "(CEO may cite pre-market ES/NQ gap once)."
        )
    else:
        print(
            "[System] Portfolio scan: session-open macro context OFF "
            "(no repeated ES/NQ gap in ticker CEO messages)."
        )
    result = {
        "scan_id": None,
        "tickers_scanned": universe,
        "results": [],
        "vetoes": [],
        "trades": [],
        "discord_delivered": None,  # None = no Discord attempts this scan
        "discord_attempts": 0,
        "discord_successes": 0,
        "circuit_breaker_open": False,
        "aborted": False,
        "failed_at": None,
        "error": None,
        "is_timeout": False,
    }

    if breaker.is_open():
        print("🛑 [System] Circuit breaker OPEN — portfolio scan suspended this cycle.")
        result["circuit_breaker_open"] = True
        result["aborted"] = True
        return result

    import session_clock
    scan_id = f"{session_clock.chicago_stamp()}-{uuid.uuid4().hex[:6]}"
    result["scan_id"] = scan_id
    futures_pct = get_latest_futures_pct("ES=F")
    print(f"\n🚀 PORTFOLIO SCAN {scan_id} | tickers={universe} | "
          f"score=T+S thr={config.EXECUTE_THRESHOLD} | "
          f"ES=F overnight {futures_pct}%")

    # Stage 3: reconcile gate book with durable open positions (Tracker may be
    # another process — on_close alone is not enough across process boundaries).
    gate = signal_gate.get_gate()
    try:
        open_tickers = [
            t.get("ticker") for t in load_active_trades() if t.get("ticker")
        ]
        gate.sync_open_from_book(open_tickers)
    except Exception as sync_err:
        print(f"[System] gate sync_open_from_book warn: {sync_err}")

    # Portfolio-level technical color (LLM, for the CoS brief only).
    # Wall-clock bound: a hung yfinance desk + Gemini manager must not pin
    # the trading thread past API_CALL_TIMEOUT_S * stages.
    specialist_briefings = {}
    try:
        print("\n[System State] 👷 Running Ticker Specialist Desk...")
        specialist_briefings = _call_with_timeout(
            lambda: get_aggregated_briefings(universe),
            # Desk fans out one yfinance pull per ticker; budget scales lightly.
            timeout_s=max(API_CALL_TIMEOUT_S, API_CALL_TIMEOUT_S * max(1, len(universe))),
            step="specialist_desk_yfinance",
        ) or {}
        # Wall clock = 2x single-provider budget so Gemini→DeepSeek failover
        # can complete inside generate_ticker_manager_report without outer kill.
        ticker_manager_report = _call_with_timeout(
            lambda: generate_ticker_manager_report(
                specialist_briefings, api_key=GEMINI_API_KEY
            ),
            timeout_s=LLM_CHAIN_WALL_CLOCK_S,
            step="llm_ticker_manager",
        )
    except MasterBotScanError as desk_err:
        print(
            f"❌ Specialist Desk/Manager hard failure at {desk_err.step}: "
            f"{desk_err.message}"
        )
        result["failed_at"] = desk_err.step
        result["error"] = desk_err.message
        result["is_timeout"] = desk_err.is_timeout
        # Soft-degrade the brief — NEVER abort the whole scan for desk failure.
        # Per-ticker yfinance/LLM isolation still processes the universe.
        ticker_manager_report = (
            f"Portfolio technical report unavailable "
            f"(failed at {desk_err.step}: {desk_err.message})."
        )
        if not isinstance(specialist_briefings, dict):
            specialist_briefings = {}
    except Exception as desk_err:
        print(f"❌ Specialist Desk/Manager error: {desk_err}")
        ticker_manager_report = "Portfolio technical report unavailable this cycle."
        if not isinstance(specialist_briefings, dict):
            specialist_briefings = {}

    # Short shared tip once — never re-inject the full multi-ticker manager
    # report into every CoS prompt (was ~10× token duplication).
    portfolio_tip = (ticker_manager_report or "")[:500]

    def _send_discord(message):
        """Send Discord alert and track delivery success for this scan.

        Delivery is hardened in broadcaster.send_discord_alert (timeout +
        retries). Never raises — a webhook outage must not kill the scan.
        """
        text = str(message) if message is not None else ""
        result["discord_attempts"] += 1
        try:
            ok = broadcaster.send_discord_alert(text)
        except Exception as discord_err:
            # Absolute last line of defense if broadcaster itself throws.
            print(
                f"[master_bot] ERROR: Discord send raised unexpectedly: "
                f"{discord_err}"
            )
            ok = False
        if ok:
            result["discord_successes"] += 1
        return ok

    def _isolate_ticker(ticker, ticker_summary, err, *, sleep_after=True):
        """
        Record a single-ticker failure and keep scanning the rest of the book.

        Mission rule: one bad yfinance/LLM call must never abort the portfolio.
        """
        step = getattr(err, "step", None) or type(err).__name__
        msg = getattr(err, "message", None) or str(err)
        print(
            f"❌ [{ticker}] Isolated failure at {step}: {msg} "
            f"— continuing to next ticker"
        )
        ticker_summary["error"] = f"{step}: {msg}"
        result["results"].append(ticker_summary)
        # Surface last isolation for ops without marking the whole scan aborted.
        result["failed_at"] = step
        result["error"] = msg
        if getattr(err, "is_timeout", False):
            result["is_timeout"] = True
        if sleep_after and idx < len(universe) - 1:
            time.sleep(inter_ticker_sleep)

    for idx, ticker in enumerate(universe):
        print(f"\n------------------------------------------")
        print(f"🔄 PROCESSING TICKER: {ticker} ({idx + 1}/{len(universe)})")
        print(f"------------------------------------------")
        ticker_summary = {
            "ticker": ticker,
            "action_flag": None,
            "total_score": None,
            "vetoed": False,
            "veto_reason": None,
            "trade_executed": False,
            "error": None,
        }
        try:
            # ---- Employee tier: raw data (circuit-breaker instrumented) ----
            print(f"[{ticker}] 👷 Data Engineer: Fetching options chain...")
            options_json = _call_with_timeout(
                lambda t=ticker: fetch_options_data(t),
                timeout_s=API_CALL_TIMEOUT_S,
                step=f"yfinance_options:{ticker}",
            )
            options_dict = json.loads(options_json)
            if "error" in options_dict:
                print(f"❌ Skipping {ticker}: {options_dict['error']}")
                ticker_summary["error"] = options_dict["error"]
                result["results"].append(ticker_summary)
                breaker.record_failure(f"options_chain:{ticker}")
                if breaker.is_open():
                    print("🛑 Circuit breaker tripped mid-scan — aborting remaining tickers.")
                    result["circuit_breaker_open"] = True
                    result["aborted"] = True
                    break
                continue
            breaker.record_success(f"options_chain:{ticker}")

            pivot_data = _call_with_timeout(
                lambda t=ticker: fetch_pivot_data(t),
                timeout_s=API_CALL_TIMEOUT_S,
                step=f"yfinance_pivot:{ticker}",
            )
            atr_abs, atr_pct = fetch_atr(ticker, breaker)
            news_string = ensure_news_context(ticker, breaker)
            math_json = calculate_swing_targets(options_json)

            # ---- Score-critical path first (macro can move sentiment pillar) ----
            # Risk/Quant/CoS are narrative color only — not used by scoring_engine.
            try:
                macro_vector = _call_with_timeout(
                    lambda: generate_macro_catalyst_vector(
                        ticker, api_key=GEMINI_API_KEY
                    ),
                    timeout_s=LLM_CHAIN_WALL_CLOCK_S,
                    step=f"llm_macro:{ticker}",
                )
            except MasterBotScanError as llm_err:
                if llm_err.is_timeout:
                    _isolate_ticker(ticker, ticker_summary, llm_err)
                    continue
                macro_vector = "Neutral macroeconomic backdrop (LLM offline)."

            # ---- Deterministic conviction scoring (T+S; weights retired) ----
            drift_pct = fetch_intraday_drift(ticker, breaker)
            card = scoring_engine.score_ticker(
                ticker, options_dict, pivot_data, news_string,
                macro_vector=macro_vector, futures_pct=futures_pct,
                atr_pct=atr_pct, atr_abs=atr_abs,
                drift_pct=drift_pct,
            )
            print(
                f"[{ticker}] ⚙️ Scoring Engine: "
                f"T={card.technical_score} S={card.sentiment_score:+g} "
                f"= {card.total_score}/100 -> "
                f"{card.action_flag}"
                + (f" ({card.block_reason})" if getattr(card, "block_reason", None) else "")
            )

            is_execute = card.action_flag == "EXECUTE"
            # Reset gate streaks on PASS (same process_scan path as EXECUTE blocks).
            if not is_execute:
                try:
                    gate.process_scan(
                        [signal_gate.Observation(
                            ticker=ticker,
                            score=float(card.total_score),
                            direction=None,
                            action_flag="PASS",
                            block_reason=getattr(card, "block_reason", None),
                        )],
                        datetime.now(timezone.utc),
                    )
                except Exception as ge:
                    print(f"[{ticker}] gate PASS observe warn: {ge}")
            from llm_payloads import (
                quant_local_note,
                risk_local_note,
                structural_cos_brief,
            )

            # ---- Manager tier (LLM context for the brief) ----
            # PASS: skip Risk/Quant/CoS LLMs (score already final; saves ~3 calls).
            # EXECUTE: full narrative stack with ATM-compacted options payloads.
            # Soft LLM failures fall back inside manager modules; hard timeouts
            # isolate THIS ticker only — never the immortal macro loop.
            if is_execute:
                try:
                    risk_report = _call_with_timeout(
                        lambda: generate_risk_report(
                            math_json, ticker, api_key=GEMINI_API_KEY
                        ),
                        timeout_s=LLM_CHAIN_WALL_CLOCK_S,
                        step=f"llm_risk:{ticker}",
                    )
                except MasterBotScanError as llm_err:
                    if llm_err.is_timeout:
                        _isolate_ticker(ticker, ticker_summary, llm_err)
                        continue
                    risk_report = f"Risk report unavailable ({llm_err.message})."

                try:
                    sentiment_report = _call_with_timeout(
                        lambda: generate_sentiment_report(
                            news_string, ticker, api_key=GEMINI_API_KEY
                        ),
                        timeout_s=LLM_CHAIN_WALL_CLOCK_S,
                        step=f"llm_sentiment:{ticker}",
                    )
                except MasterBotScanError as llm_err:
                    if llm_err.is_timeout:
                        _isolate_ticker(ticker, ticker_summary, llm_err)
                        continue
                    sentiment_report = f"Sentiment report unavailable ({llm_err.message})."

                quant_report = run_quant_manager(math_json, ticker)
            else:
                print(
                    f"[{ticker}] 💸 Cost path PASS: skipping Risk/Quant/CoS LLMs "
                    f"(score already {card.total_score}/100)."
                )
                risk_report = risk_local_note(math_json, ticker)
                quant_report = quant_local_note(math_json, ticker)
                try:
                    sentiment_report = _call_with_timeout(
                        lambda: generate_sentiment_report(
                            news_string, ticker, api_key=GEMINI_API_KEY
                        ),
                        timeout_s=LLM_CHAIN_WALL_CLOCK_S,
                        step=f"llm_sentiment:{ticker}",
                    )
                except MasterBotScanError as llm_err:
                    if llm_err.is_timeout:
                        _isolate_ticker(ticker, ticker_summary, llm_err)
                        continue
                    sentiment_report = f"Sentiment report unavailable ({llm_err.message})."

            # ---- Devil's Advocate intercept ----
            adv_result = None
            vetoed = False
            veto_reason = None
            if is_execute:
                advocate = DevilsAdvocate(api_key=GEMINI_API_KEY)
                try:
                    adv_result = _call_with_timeout(
                        lambda: advocate.evaluate_trade({
                            "ticker": ticker,
                            "liquidity_score": card.liquidity_score,
                            "tech_score": card.technical_score,
                            "sentiment_score": card.sentiment_score,
                            "raw_metrics": card.metrics,
                        }),
                        timeout_s=LLM_CHAIN_WALL_CLOCK_S,
                        step=f"llm_adversarial:{ticker}",
                    )
                except MasterBotScanError as llm_err:
                    # Never kill the rest of the book for one adversarial timeout.
                    print(
                        f"[{ticker}] 👹 Devil's Advocate timeout/fail "
                        f"({llm_err.message}); using non-veto fallback."
                    )
                    adv_result = {
                        "veto_triggered": False,
                        "risk_confidence": 0.20,
                        "reason": f"Fallback after {llm_err.step}: {llm_err.message}",
                    }
                if adv_result.get("veto_triggered") and float(adv_result.get("risk_confidence", 0)) > 0.75:
                    veto_reason = adv_result.get("reason", "") or "Adversarial veto"
                    scoring_engine.apply_adversarial_penalty(
                        card, 15.0, veto_reason)
                    vetoed = True
                    is_execute = card.action_flag == "EXECUTE"
                    print(f"[{ticker}] 🛑 Devil's Advocate veto -15 -> "
                          f"{card.total_score}/100 ({card.action_flag}).")
                else:
                    print(f"[{ticker}] ✅ Devil's Advocate cleared the trade.")

            # ---- Stage 3 gate (FULL_LLM path). Production RTH uses
            # run_thirty_min_scan which rank-before-admits the full book.
            # Here we still apply persist/dirlock/concurrent/cooldown per ticker.
            if is_execute:
                direction = strike_selector.infer_direction(pivot_data)
                gdecs = gate.process_scan(
                    [signal_gate.Observation(
                        ticker=ticker,
                        score=float(card.total_score),
                        direction=direction,
                        action_flag="EXECUTE",
                        block_reason=getattr(card, "block_reason", None),
                    )],
                    datetime.now(timezone.utc),
                )
                gdec = gdecs[0] if gdecs else None
                if gdec is not None and not gdec.admit:
                    print(f"[{ticker}] 🚧 Gate blocked → PASS ({gdec.reason})")
                    card.action_flag = "PASS"
                    card.reasons.append(f"Gate: {gdec.reason}")
                    is_execute = False
                elif gdec is not None:
                    print(f"[{ticker}] ✅ Gate admitted ({gdec.reason})")

            # ---- Strike selection on EXECUTE (Task 3a) ----
            contract = None
            if is_execute:
                contract = strike_selector.select_optimal_contract(
                    options_dict, pivot_data, atr_abs=atr_abs, ticker=ticker)
                if "error" in contract:
                    tag = contract.get("reject_tag") or "strike_fail"
                    print(
                        f"[{ticker}] ⚠️ Contract filter REJECT {tag}: "
                        f"{contract['error']} — downgrading to PASS (admit rolled back)."
                    )
                    card.action_flag = "PASS"
                    card.reasons.append(f"Downgraded: {contract['error']}")
                    is_execute = False
                    try:
                        gate.rollback_admit(ticker)
                    except Exception:
                        pass
                else:
                    print(f"[{ticker}] 🎯 Contract: {contract['direction']} "
                          f"{contract['strike']} {contract['expiration']} @ "
                          f"${contract['entry_premium']}")

            # Lean technical context: this ticker's specialist brief + short tip
            tech_context = (
                f"Portfolio tip (shared, truncated): {portfolio_tip}\n\n"
                f"=== {ticker} Specialist ===\n"
                f"{(specialist_briefings or {}).get(ticker, 'No specialist briefing.')}"
            )

            # ---- Executive tier ----
            if is_execute:
                corporate_brief = run_cos_synthesis(
                    ticker, tech_context, sentiment_report, risk_report, quant_report
                )
            else:
                corporate_brief = structural_cos_brief(
                    ticker, tech_context, sentiment_report, risk_report, quant_report
                )
            trade_decision = run_ceo_decision(
                corporate_brief,
                morning_macro_context,
                card,
                contract,
                include_session_open_context=include_session_open_context,
            )
            print(f"\n--- CEO DECISION OUTPUT ---\n{trade_decision}\n---------------------------")

            # ---- Telemetry (Task 3c) + broadcast ----
            telemetry.log_scan_result(
                scan_id, card,
                adversarial_result=adv_result,
                selected_contract=contract,
                agent_params={"futures_pct": futures_pct,
                              "macro_vector": macro_vector[:300] if macro_vector else ""},
            )

            ticker_summary["action_flag"] = card.action_flag
            ticker_summary["total_score"] = getattr(card, "total_score", None)
            ticker_summary["vetoed"] = vetoed
            ticker_summary["veto_reason"] = veto_reason

            # Live path: always broadcast CEO decision; record vetoes.
            # Append production dashboard deep-link for ops follow-through.
            dashboard_url = getattr(
                config, "DASHBOARD_URL", "https://hedgefund-production-app.onrender.com"
            )
            discord_payload = (
                f"{trade_decision}\n\nDashboard: {dashboard_url}"
                if trade_decision
                else f"Dashboard: {dashboard_url}"
            )
            _send_discord(discord_payload)
            if vetoed:
                result["vetoes"].append({
                    "ticker": ticker,
                    "reason": veto_reason,
                    "total_score": card.total_score,
                    "action_flag": card.action_flag,
                })

            # ---- Persist confirmed EXECUTE for Tracker micro-loop ----
            # Scoring / strike selection already decided action_flag; this only
            # hands the open position to active_trades.json (atomic append).
            if card.action_flag == "EXECUTE" and contract and "error" not in contract:
                try:
                    # Virtual paper ledger: debit premium * 100 * qty from buying power.
                    # Does not alter scoring / AI / execution criteria.
                    entry_px = contract.get("entry_premium")
                    buy_payload = dict(contract)
                    buy_payload.setdefault("ticker", ticker)
                    qty = virtual_broker.apply_entry_quantity(buy_payload)
                    contract["quantity"] = qty
                    if buy_payload.get("bp_limited"):
                        contract["bp_limited"] = buy_payload["bp_limited"]
                    print(
                        f"[EXECUTE] {ticker} "
                        f"{virtual_broker.format_execute_qty_bit(buy_payload, qty)} "
                        f"entry={entry_px} "
                        f"SL={buy_payload.get('stop_loss')}"
                    )
                    buy_ok = False
                    if qty < 1:
                        if int(buy_payload.get("qty_desired") or 0) <= 0:
                            print(
                                f"REJECT {ticker}:"
                                f"{buy_payload.get('bp_limited') or 'risk_too_large at qty1'}"
                            )
                        else:
                            print(
                                f"[CEO] paper_buy blocked {ticker}: "
                                f"qty=0 (buying power) "
                                f"{buy_payload.get('bp_limited') or ''}".rstrip()
                            )
                    else:
                        try:
                            buy_res = virtual_broker.paper_buy(
                                buy_payload, entry_px, quantity=qty
                            )
                            buy_ok = bool(buy_res.get("ok"))
                            if not buy_ok:
                                print(
                                    f"[CEO] paper_buy blocked {ticker}: "
                                    f"{buy_res.get('error')}"
                                )
                        except Exception as broker_err:
                            print(
                                f"[CEO] WARNING: virtual paper_buy failed "
                                f"for {ticker}: {broker_err}"
                            )
                    if not buy_ok:
                        card.action_flag = "PASS"
                        card.reasons.append("Broker: insufficient buying_power")
                        ticker_summary["action_flag"] = "PASS"
                        try:
                            import signal_gate as _sg
                            _sg.get_gate().rollback_admit(ticker)
                        except Exception:
                            pass
                    else:
                        contract["quantity"] = qty
                        booked = commit_open_position(
                            ticker,
                            contract,
                            scan_id=scan_id,
                            card=card,
                            pivot_data=pivot_data,
                            entry_price=entry_px,
                            quantity=qty,
                        )
                        if not booked:
                            card.action_flag = "PASS"
                            card.reasons.append("Broker: position record failed")
                            ticker_summary["action_flag"] = "PASS"
                        else:
                            ticker_summary["trade_executed"] = True
                            result["trades"].append({
                                "ticker": ticker,
                                "direction": contract.get("direction"),
                                "strike": contract.get("strike"),
                                "expiration": contract.get("expiration"),
                                "entry_premium": contract.get("entry_premium"),
                                "quantity": qty,
                                "total_score": card.total_score,
                                "action_flag": card.action_flag,
                            })
                            try:
                                import shadow_context
                                components = None
                                quote = None
                                try:
                                    import shadow_tape
                                    components = shadow_tape.components_from_card(card)
                                    quote = shadow_tape.chain_row(options_dict, contract)
                                except Exception as tape_err:
                                    print(
                                        f"[Shadow] entry tape failed: "
                                        f"{type(tape_err).__name__}"
                                    )
                                spot = None
                                if isinstance(options_dict, dict):
                                    spot = options_dict.get("current_price")
                                shadow_context.note_open(
                                    ticker=ticker,
                                    direction=contract.get("direction"),
                                    score=card.total_score,
                                    entry_at=datetime.now(timezone.utc),
                                    components=components,
                                    quote=quote,
                                    contract=contract,
                                    spot=spot,
                                )
                            except Exception as tag_err:
                                print(
                                    f"[Shadow] context tag failed: "
                                    f"{type(tag_err).__name__}"
                                )
                except Exception as persist_err:
                    # Never let state I/O kill the portfolio scan
                    print(f"[CEO] WARNING: active_trades persistence failed "
                          f"for {ticker}: {persist_err}")
                    ticker_summary["error"] = f"persist: {persist_err}"

            result["results"].append(ticker_summary)

            if idx < len(universe) - 1:
                time.sleep(inter_ticker_sleep)
        except MasterBotScanError as step_err:
            # Hard timeout / network failure on yfinance or LLM for this ticker.
            # Isolate: log, continue — do NOT abort the remaining universe.
            _isolate_ticker(ticker, ticker_summary, step_err)
            continue
        except Exception as ticker_err:
            # Catch-all isolation: bad data shape, unexpected library errors, etc.
            print(f"❌ Error processing ticker {ticker}: {ticker_err}")
            ticker_summary["error"] = str(ticker_err)
            result["results"].append(ticker_summary)
            if idx < len(universe) - 1:
                time.sleep(inter_ticker_sleep)
            continue

    if result["discord_attempts"] > 0:
        result["discord_delivered"] = (
            result["discord_successes"] == result["discord_attempts"]
            and result["discord_successes"] > 0
        )
    else:
        # Empty universe or no alerts — not a delivery failure.
        result["discord_delivered"] = True

    if result.get("aborted") and result.get("failed_at"):
        print(
            f"\n⚠️ PORTFOLIO SCAN {scan_id} ABORTED at {result['failed_at']}: "
            f"{result.get('error')}"
        )
    else:
        print(f"\n✅ PORTFOLIO SCAN {scan_id} COMPLETED.")
    flush_news_fallback_errors("portfolio scan")
    return result


# ==========================================
# 🚀 MISSION CONTROL (24-HOUR TIME ENGINE)
# ==========================================

_LATE_PREP_START = datetime.strptime("08:30:00", "%H:%M:%S").time()
_LATE_PREP_END = datetime.strptime("14:45:00", "%H:%M:%S").time()


def _ct_clock(now_cdt):
    tt = now_cdt.time()
    if getattr(tt, "tzinfo", None) is not None:
        return tt.replace(tzinfo=None)
    return tt


def prep_already_done(day_iso: str, briefing_date) -> bool:
    """True when this process, or a restart's baseline, already briefed today."""
    if briefing_date is not None and getattr(briefing_date, "isoformat", None):
        if briefing_date.isoformat() == day_iso:
            return True
    try:
        from midday_delta import load_baseline
        base = load_baseline()
    except Exception:
        return False
    return (
        isinstance(base, dict)
        and base.get("date") == day_iso
        and base.get("prep_done") is True
    )


def record_prep(now_cdt, *, late: bool, day_iso: str, briefing: str | None = None) -> None:
    """Persist prep_time and prep_late for the SESSION line and a later restart."""
    import fill_accounting
    from midday_delta import load_baseline, save_baseline

    fill_accounting.note_prep(now_cdt, late=late)
    stamp = fill_accounting.session_snapshot().get("prep_time")
    base = load_baseline()
    if not isinstance(base, dict) or base.get("date") != day_iso:
        kept = base if isinstance(base, dict) else {}
        base = {
            "date": day_iso,
            "tickers": kept.get("tickers") or {},
            "morning_briefing": (briefing or kept.get("morning_briefing") or "")[:12000],
            "established_at": kept.get("established_at"),
        }
    base["date"] = day_iso
    base["prep_done"] = True
    base["prep_late"] = bool(late)
    base["prep_time"] = stamp
    if briefing and not base.get("morning_briefing"):
        base["morning_briefing"] = str(briefing)[:12000]
    save_baseline(base)


def restore_prep_memory(day_iso: str) -> None:
    """Copy the stored prep clock into this process. Does not brief again."""
    import fill_accounting
    from midday_delta import load_baseline

    base = load_baseline()
    if not isinstance(base, dict) or base.get("date") != day_iso or base.get("prep_done") is not True:
        return
    stamp = str(base.get("prep_time") or "").strip()
    if not stamp:
        return
    fill_accounting.note_prep(None, late=bool(base.get("prep_late")), stamp=stamp)


def catch_up_late_prep(now, now_cdt, state: dict) -> None:
    """Run today's prep once when this boot missed the 08:15 window.

    Called from trading mode only, so the clock is already at or after
    08:30 CT. The scheduled 09:15–09:29 ET branch still owns 08:15–08:29.
    Nothing runs at or after 14:45 CT. Night harvest runs first when the
    flag for today is missing. A completed prep, including one restored
    from the baseline after a restart, does not brief again.
    """
    ct = _ct_clock(now_cdt)
    if ct < _LATE_PREP_START or ct >= _LATE_PREP_END:
        return
    day_iso = now.date().isoformat()
    if prep_already_done(day_iso, state.get("last_briefing_date")):
        if not state.get("prep_skip_logged"):
            restore_prep_memory(day_iso)
            print("[System State] Prep already completed today; not running it again.")
            state["prep_skip_logged"] = True
        return
    key = night_mode.harvest_key_feeding(now, NYSE_HOLIDAYS)
    if night_mode.already_harvested(key):
        print(f"[System State] Night harvest already done for {key}.")
    else:
        print(f"[System State] Night harvest missing for {key}. Running it before prep.")
        run_night_harvest(include_futures=False)
        night_mode.mark_harvested(key)
    if state.get("heartbeat_prep_date") != now_cdt.date():
        try:
            import reliability
            reliability.ping_heartbeat("prep")
        except Exception as ping_err:
            print(f"[heartbeat] prep ping warn: {ping_err}")
        state["heartbeat_prep_date"] = now_cdt.date()
    stamp = now_cdt.strftime("%H:%M")
    banner = f"LATE PREP at {stamp} CT (missed 08:15)"
    print(f"[System State] {banner}")
    try:
        text = generate_morning_briefing(banner=banner)
    except Exception as brief_err:
        print(f"❌ Error generating late prep briefing: {brief_err}")
        return
    state["morning_macro_context"] = text or ""
    state["last_briefing_date"] = now.date()
    try:
        record_prep(
            now_cdt,
            late=True,
            day_iso=day_iso,
            briefing=state["morning_macro_context"],
        )
    except Exception as rec_err:
        print(f"[System State] late prep record failed: {rec_err}")


def run_macro_loop():
    """
    24-hour mission-control loop:

      * Night harvest (scrapers, no LLM)
      * Pre-market 09:15–09:29 ET — **Gemini primary** CoS briefing
        (DeepSeek backup)
      * Trading 09:30–16:00 ET — **30-min scans** (table Discord; DeepSeek
        KEY TELEMETRY only; no Midday Macro headers)
      * **11:00 AM CDT only (once/day)** — Midday Macro & News Update
        (DeepSeek primary, Gemini backup; Gemini reserved for pre-market)
      * FULL_LLM_INTRADAY=true — heavy portfolio scan escape hatch

    IMMORTAL daemon contract:
      * The outer ``while True`` must never exit on an unhandled exception.
      * Catastrophic cycle failures page Discord with ``[CRITICAL BOT ERROR]``,
        sleep 60s (anti-spam), then ``continue``.
      * Flask in main.py is health-only; this loop must not die silently.
    """
    from midday_delta import (
        run_thirty_min_scan,
        run_exit_only_pass,
        run_midday_macro_meeting,
        is_midday_macro_window,
        is_full_scan_window,
        load_baseline,
        cdt_clock_str,
    )

    # Optional escape hatch: FULL_LLM_INTRADAY=true restores the old heavy scan.
    full_llm_intraday = os.environ.get("FULL_LLM_INTRADAY", "false").lower() == "true"
    # Resolved before the banner so the headline cannot drift from [Cadence].
    exit_interval, full_scan_interval = night_mode.resolve_cadence(
        getattr(config, "EXIT_INTERVAL_SECONDS", 300),
        getattr(config, "FULL_SCAN_INTERVAL_SECONDS", 1800),
    )

    print(
        "\n--- INITIATING MASTER BOT "
        f"{night_mode.boot_headline(exit_interval, full_scan_interval)} ---"
    )
    print(f"Loaded Tickers: {TICKERS}")
    print(
        "[System] Intraday mode: "
        + night_mode.intraday_mode_line(
            full_llm_intraday, exit_interval, full_scan_interval
        )
    )
    config.assert_secrets(require_discord=False)
    # Wipe stale book BEFORE preflight / gate / first scan / carry review.
    # No-op if RESET_LEDGER_ON_BOOT is false or main.py already ran it.
    try:
        import virtual_broker
        virtual_broker.reset_ledger_if_requested()
    except Exception as reset_err:
        print(f"[System] WARNING: ledger reset failed: {reset_err}")
    # Resolved Part C knobs (env at process start — restart to retune without code change)
    try:
        import fill_accounting as _fa
        _boot_ver = _fa.code_version()
    except Exception:
        _boot_ver = "vn/a"
    print(
        f"[EntryFilters] {_boot_ver} MIN_DTE={config.MIN_DTE} "
        f"REQUIRED_MOVE_ATR_K={config.REQUIRED_MOVE_ATR_K} "
        f"EXIT_MAX_DECAY_DENSITY={config.EXIT_MAX_DECAY_DENSITY}%/hr "
        f"MAX_CONTRACT_SPREAD_PCT={config.MAX_CONTRACT_SPREAD_PCT}% "
        f"MIN_PREMIUM={getattr(config, 'MIN_PREMIUM', 1.0)} "
        f"MIN_EXTRINSIC_PCT={config.MIN_EXTRINSIC_PCT} "
        f"MAX_EXPIRY_CALENDAR_DTE={config.MAX_EXPIRY_CALENDAR_DTE} "
        f"MAX_RISK_BREACH_PCT={getattr(config, 'MAX_RISK_BREACH_PCT', 1.0)}"
    )
    if hasattr(config, "log_scoring_config"):
        config.log_scoring_config()
    if hasattr(config, "log_risk_config"):
        config.log_risk_config()
    try:
        import earnings_blackout
        earnings_blackout.log_config(
            alert=not night_mode.harvest_still_ahead(holidays=NYSE_HOLIDAYS)
        )
    except Exception as earn_err:
        print(f"[Earnings] config unavailable: {earn_err}")
    try:
        from news_memory import purge_synthetic_innovation_rows
        purge_synthetic_innovation_rows()
    except Exception as purge_err:
        print(f"[System] synthetic innovation purge warn: {purge_err}")
    print(
        f"[SessionCutoffs] EXIT_EOD_FLATTEN="
        f"{config.EXIT_EOD_FLATTEN_HOUR:02d}:{config.EXIT_EOD_FLATTEN_MINUTE:02d} "
        f"America/Chicago flatten=all (no overnight; early close 11:45 CT) "
        f"last_admit=13:45 "
        f"FIRST_FULL_SCAN="
        f"{config.FIRST_FULL_SCAN_HOUR:02d}:{config.FIRST_FULL_SCAN_MINUTE:02d} "
        f"(08:30 CT is exit-only; chains empty at the ET open)"
    )
    # Log-only path inventory (Stage 1). No writes, no restore.
    try:
        import state_preflight
        state_preflight.run_preflight()
    except Exception as pf_err:
        print(f"[System] WARNING: state preflight failed: {pf_err}")
    telemetry.init_telemetry_table()
    breaker = CircuitBreaker(failure_threshold=5, cooldown_seconds=900)
    # Eager gate init so [Gate] + [EntryFilters] lines appear at boot
    try:
        import signal_gate
        signal_gate.get_gate()
    except Exception as g_err:
        print(f"[System] WARNING: gate init failed: {g_err}")

    try:
        est_tz = pytz.timezone("America/New_York")
    except Exception as e:
        print(f"[System] Error setting EST timezone ({e}). Using local timezone.")
        est_tz = None

    try:
        cdt_tz = pytz.timezone("America/Chicago")
    except Exception:
        cdt_tz = est_tz

    morning_macro_context = ""
    last_briefing_date = None
    last_midday_macro_date = None  # once/day 11:00 CDT isolation
    # exit_interval / full_scan_interval were resolved from config before
    # the boot banner. Same numbers feed [Cadence] and the exit-only line.
    last_full_scan_mono = 0.0  # force full scan on first trading tick
    print(
        f"[Cadence] EXIT_INTERVAL={exit_interval}s "
        f"FULL_SCAN_INTERVAL={full_scan_interval}s"
    )
    try:
        hook = "set" if (config.DISCORD_WEBHOOK or broadcaster.WEBHOOK_URL) else "MISSING"
        boot_clock = cdt_clock_str(datetime.now(cdt_tz) if cdt_tz else datetime.now())
        try:
            import fill_accounting as _fa
            boot_ver = _fa.code_version()
        except Exception:
            boot_ver = "vn/a"
        boot_msg = (
            f"🟢 **BOT UP** {boot_ver} {boot_clock} CT | webhook={hook} | "
            f"score=T+S | spread_cap={getattr(config, 'MAX_CONTRACT_SPREAD_PCT', 8)}%"
        )
        print(f"[System] {boot_msg}")
        ok_boot = broadcaster.send_discord_alert(boot_msg)
        print(f"[System] boot Discord ping delivered={ok_boot}")
        if not ok_boot:
            print(
                "[System] CRITICAL: boot Discord ping failed — "
                "scans will be silent if the webhook is dark. "
                f"DISCORD_WEBHOOK={'set' if config.DISCORD_WEBHOOK else 'empty'}"
            )
    except Exception as boot_err:
        print(f"[System] boot Discord ping raised: {boot_err}")
    try:
        import position_exits
        position_exits.note_open_book_at_boot()
    except Exception as boot_book_err:
        print(f"[boot] open-book check failed: {boot_book_err}")
    CRITICAL_ERROR_BACKOFF_S = 60
    heartbeat_prep_date = None
    _prep_skip_logged = False

    if not BYPASS_MARKET_HOURS:
        try:
            import shadow_news
            shadow_news.start_shadow_thread(NYSE_HOLIDAYS)
        except Exception as shadow_err:
            print(f"[Shadow] thread not started: {type(shadow_err).__name__}")

    try:
        news_parity_ok = check_news_parity(TICKERS)
    except Exception as parity_err:
        news_parity_ok = False
        print(f"[news] CRITICAL: NEWS PARITY BROKEN ({parity_err})")
        try:
            broadcaster.send_discord_alert(
                "🚨 **CRITICAL: NEWS PARITY BROKEN**", critical=True
            )
        except Exception as send_err:
            print(f"[news] parity alarm failed: {send_err}")

    while True:
        try:
            note_macro_heartbeat()
            now = datetime.now(est_tz)
            current_time = now.time()
            now_cdt = datetime.now(cdt_tz) if cdt_tz else now

            # Developer test sequence
            if BYPASS_MARKET_HOURS:
                print("\n🔬 DEVELOPER BYPASS RUN: Simulating 24-Hour Cycle")
                print("\n[System State] 🌙 [Bypass Sim] NIGHT MODE...")
                run_night_harvest()
                time.sleep(2)
                print("\n[System State] 📊 [Bypass Sim] PREP MEETING (Gemini once)...")
                try:
                    morning_macro_context = generate_morning_briefing()
                except Exception as err:
                    print(f"❌ [Bypass Sim] Briefing error: {err}")
                time.sleep(2)
                print("\n[System State] 📈 [Bypass Sim] 30-MIN SCAN (table schema)...")
                if full_llm_intraday:
                    run_portfolio_scan(
                        morning_macro_context,
                        breaker,
                        inter_ticker_sleep=5,
                        include_session_open_context=True,
                    )
                else:
                    run_thirty_min_scan(
                        breaker,
                        inter_ticker_sleep=5,
                        morning_macro_context=morning_macro_context,
                    )
                print("\n[System State] 📊 [Bypass Sim] MIDDAY MACRO (isolated)...")
                try:
                    bl = load_baseline()
                    macro_msg = run_midday_macro_meeting(
                        morning_excerpt=morning_macro_context
                        or bl.get("morning_briefing")
                        or "",
                        rows=bl.get("last_scan_rows") or [],
                    )
                    broadcaster.send_discord_alert(macro_msg)
                except Exception as me:
                    print(f"[Bypass] Midday macro failed: {me}")
                print("\n🔬 DEVELOPER BYPASS RUN: Completed. Exiting loop.")
                break

            night_start_1 = datetime.strptime("16:00:00", "%H:%M:%S").time()
            night_end_1 = datetime.strptime("23:59:59", "%H:%M:%S").time()
            night_start_2 = datetime.strptime("00:00:00", "%H:%M:%S").time()
            night_end_2 = datetime.strptime("09:14:59", "%H:%M:%S").time()
            meeting_start = datetime.strptime("09:15:00", "%H:%M:%S").time()
            meeting_end = datetime.strptime("09:29:59", "%H:%M:%S").time()
            trading_start = datetime.strptime("09:30:00", "%H:%M:%S").time()
            trading_end = datetime.strptime("15:59:59", "%H:%M:%S").time()
            is_weekend = now.weekday() > 4
            is_holiday = now.strftime("%Y-%m-%d") in NYSE_HOLIDAYS
            is_market_closed = is_weekend or is_holiday
            if is_holiday:
                print("[System] Market closed today for NYSE holiday.")

            is_night_mode = (is_market_closed
                             or (night_start_1 <= current_time <= night_end_1)
                             or (night_start_2 <= current_time <= night_end_2))
            is_prep_meeting = (not is_market_closed and meeting_start <= current_time <= meeting_end)
            is_trading_mode = (not is_market_closed and trading_start <= current_time <= trading_end)

            if is_night_mode:
                print(f"\n[System State] 🌙 NIGHT MODE (EST {now.strftime('%Y-%m-%d %H:%M:%S')})")
                try:
                    import shadow_reconcile
                    shadow_reconcile.reconcile_session(
                        now_cdt, holidays=NYSE_HOLIDAYS
                    )
                except Exception as reconcile_err:
                    print(
                        f"[reconcile] {type(reconcile_err).__name__}: "
                        f"{reconcile_err}"
                    )
                harvest_key = night_mode.harvest_session_key(now, NYSE_HOLIDAYS)
                if night_mode.already_harvested(harvest_key):
                    print(
                        f"[System State] Night harvest already done for {harvest_key}. "
                        "Skipping Yahoo."
                    )
                else:
                    run_night_harvest()
                    night_mode.mark_harvested(harvest_key)
                    print(
                        f"[System State] Night harvest recorded for {harvest_key} "
                        "(once per pre-market date)."
                    )
                target = night_mode.next_premarket(now, NYSE_HOLIDAYS)
                remain_h = max(
                    0.0,
                    (target - night_mode.as_eastern(now)).total_seconds() / 3600.0,
                )
                print(
                    "[System State] Sleeping until pre-market "
                    f"{target.strftime('%Y-%m-%d %H:%M %Z')} "
                    f"({remain_h:.2f}h). "
                    "Each wait is at most 60s and checks the wall clock, "
                    "so a wake during the night is back on this target "
                    "within one minute. "
                    "Yahoo is not called again."
                )
                def _night_tick():
                    note_macro_heartbeat()
                    try:
                        import reliability
                        reliability.flush_discord_outbox()
                    except Exception as flush_err:
                        print(f"[discord] night flush warn: {flush_err}")

                night_mode.sleep_until_premarket(
                    now,
                    time.sleep,
                    holidays=NYSE_HOLIDAYS,
                    on_tick=_night_tick,
                )
                continue

            elif is_prep_meeting:
                print(f"\n[System State] 📊 PRE-MARKET PREP MEETING (EST {now.strftime('%H:%M:%S')})")
                if heartbeat_prep_date != now_cdt.date():
                    try:
                        import reliability
                        reliability.ping_heartbeat("prep")
                    except Exception as ping_err:
                        print(f"[heartbeat] prep ping warn: {ping_err}")
                    heartbeat_prep_date = now_cdt.date()
                print("[System State] Gemini allowed: morning CoS briefing only.")
                if last_briefing_date != now.date():
                    try:
                        morning_macro_context = generate_morning_briefing()
                        last_briefing_date = now.date()
                        print("[System State] Pre-market briefing generated and cached.")
                        try:
                            record_prep(
                                now_cdt,
                                late=False,
                                day_iso=now.date().isoformat(),
                                briefing=morning_macro_context,
                            )
                        except Exception as rec_err:
                            print(f"[System State] prep record failed: {rec_err}")
                    except Exception as brief_err:
                        print(f"❌ Error generating pre-market briefing: {brief_err}")
                else:
                    print("[System State] Briefing already broadcast today; waiting for the open...")
                time.sleep(60)
                continue

            elif is_trading_mode:
                _prep_state = {
                    "morning_macro_context": morning_macro_context,
                    "last_briefing_date": last_briefing_date,
                    "heartbeat_prep_date": heartbeat_prep_date,
                    "prep_skip_logged": _prep_skip_logged,
                }
                catch_up_late_prep(now, now_cdt, _prep_state)
                morning_macro_context = _prep_state["morning_macro_context"]
                last_briefing_date = _prep_state["last_briefing_date"]
                heartbeat_prep_date = _prep_state["heartbeat_prep_date"]
                _prep_skip_logged = bool(_prep_state.get("prep_skip_logged"))
                print(
                    f"\n[System State] 📈 ACTIVE TRADING MODE "
                    f"(EST {now.strftime('%H:%M:%S')} | CT {cdt_clock_str(now_cdt)})"
                )
                try:
                    import reliability
                    reliability.warn_if_on_battery(now_cdt.date())
                except Exception as power_err:
                    print(f"[power] check warn: {power_err}")
                if not morning_macro_context:
                    try:
                        bl = load_baseline()
                        if bl.get("date") == now.strftime("%Y-%m-%d") and bl.get("morning_briefing"):
                            morning_macro_context = bl["morning_briefing"]
                            last_briefing_date = now.date()
                            print("[System State] Loaded morning brief from session baseline.")
                    except Exception:
                        pass
                if not morning_macro_context and not full_llm_intraday:
                    morning_macro_context = "No morning briefing on file."
                    print("[System State] No morning brief on file — 30-min scan continues.")
                elif not morning_macro_context and full_llm_intraday:
                    print("[System State] FULL_LLM_INTRADAY: generating morning brief via Gemini...")
                    try:
                        morning_macro_context = generate_morning_briefing()
                        last_briefing_date = now.date()
                    except Exception as brief_err:
                        print(f"❌ Fallback briefing error: {brief_err}")
                        morning_macro_context = "No morning briefing context available."

                # ---- 1) Isolated Midday Macro @ 11:00 AM CDT (once/day) ----
                # 12:00 PM EDT during CDT. Never prepended onto 30-min scan messages.
                if (
                    last_midday_macro_date != now_cdt.date()
                    and is_midday_macro_window(now_cdt)
                ):
                    print(
                        f"[System State] 📊 MIDDAY MACRO WINDOW "
                        f"(CT {cdt_clock_str(now_cdt)}) — DeepSeek primary, isolated payload"
                    )
                    try:
                        bl = load_baseline()
                        macro_msg = run_midday_macro_meeting(
                            morning_excerpt=morning_macro_context
                            or bl.get("morning_briefing")
                            or "",
                            rows=bl.get("last_scan_rows") or [],
                        )
                        # Guarantee branding isolation
                        if "30-MIN SCAN" in (macro_msg or "").upper():
                            macro_msg = macro_msg.replace("30-MIN SCAN", "BOOK SNAPSHOT")
                        ok_m = broadcaster.send_discord_alert(macro_msg)
                        last_midday_macro_date = now_cdt.date()
                        print(f"[System State] Midday macro delivered={ok_m}")
                    except Exception as macro_err:
                        print(f"❌ Midday macro failed: {macro_err}")
                        # Still mark date to avoid retry spam every loop minute
                        last_midday_macro_date = now_cdt.date()

                # ---- 2) Split cadence: full score/admit OR exit-only ----
                now_mono = time.monotonic()
                need_full = (
                    last_full_scan_mono <= 0
                    or (now_mono - last_full_scan_mono) >= full_scan_interval
                )
                if need_full and not is_full_scan_window(now_cdt):
                    print(
                        "[System State] Pre-FIRST_FULL_SCAN_CDT — skip full "
                        "score/admit (Yahoo chains empty at the open); "
                        "exit/carry only."
                    )
                    need_full = False
                if not news_parity_ok and (need_full or full_llm_intraday):
                    print("[news] NEWS PARITY BROKEN — full scan skipped")
                    need_full = False
                if news_parity_ok and full_llm_intraday:
                    print("[System State] FULL_LLM_INTRADAY=true — heavy portfolio scan.")
                    run_portfolio_scan(
                        morning_macro_context,
                        breaker,
                        include_session_open_context=True,
                    )
                    last_full_scan_mono = time.monotonic()
                elif news_parity_ok and need_full:
                    print(
                        "[System State] FULL SCAN (score/admit) — single Discord table; "
                        "no Midday Macro header on this payload."
                    )
                    run_thirty_min_scan(
                        breaker,
                        morning_macro_context=morning_macro_context,
                    )
                    last_full_scan_mono = time.monotonic()
                else:
                    print(night_mode.exit_only_line(exit_interval))
                    try:
                        run_exit_only_pass(breaker)
                    except Exception as exit_pass_err:
                        print(f"[System] exit-only pass failed: {exit_pass_err}")

                sleep_secs = exit_interval
                print(
                    f"Sleeping up to {sleep_secs // 60} minutes "
                    f"(exit tick; full scan every {full_scan_interval // 60}m)..."
                )
                for _ in range(max(1, sleep_secs // 60)):
                    # Before 14:45 the chunk stays 60s inside the 5-minute
                    # exit interval. From the flatten bell, an unpriced quote
                    # is retried every 60s and the sleep lands on 14:55 CT.
                    chunk = 60.0
                    try:
                        import position_exits as _pex_sleep
                        woke0 = datetime.now(cdt_tz) if cdt_tz else datetime.now(est_tz)
                        retry = _pex_sleep.eod_quote_retry_sleep_s(
                            woke0,
                            latched=_pex_sleep.eod_already_done(
                                woke0.date() if hasattr(woke0, "date") else None
                            ),
                        )
                        if retry is not None:
                            chunk = float(retry)
                    except Exception:
                        chunk = 60.0
                    if chunk > 0:
                        time.sleep(chunk)
                    # Wake early into the 11:00 CDT window so macro isn't missed
                    woke = datetime.now(cdt_tz) if cdt_tz else datetime.now(est_tz)
                    if (
                        last_midday_macro_date != woke.date()
                        and is_midday_macro_window(woke)
                    ):
                        print(
                            f"[System State] Waking early for 11:00 CDT macro "
                            f"(CT {cdt_clock_str(woke)})"
                        )
                        break
                    # Wake early for Stage 4 EOD / 0DTE flatten windows
                    try:
                        import position_exits as _pex
                        if (
                            _pex.is_eod_flatten_window(woke)
                            and not _pex.eod_already_done(
                                woke.date() if hasattr(woke, "date") else None
                            )
                        ):
                            print(
                                f"[System State] Waking early for EOD flatten "
                                f"(CT {cdt_clock_str(woke)})"
                            )
                            break
                        if _pex.is_zero_dte_flatten_window(woke):
                            # Cheap check: only break if any open 0DTE might need it
                            try:
                                from tracker_agent import load_active_trades
                                from datetime import date as _date

                                sess = woke.date() if hasattr(woke, "date") else _date.today()
                                opens = load_active_trades()
                                for tr in opens:
                                    exp = tr.get("expiration") or (
                                        (tr.get("option_contract") or {}).get("expiration")
                                    )
                                    if exp and str(exp)[:10] == str(sess):
                                        print(
                                            f"[System State] Waking early for 0DTE flatten "
                                            f"(CT {cdt_clock_str(woke)})"
                                        )
                                        raise StopIteration
                            except StopIteration:
                                break
                    except Exception:
                        pass
                    if datetime.now(est_tz).time() >= trading_end:
                        break
                continue

            else:
                time.sleep(5)

        except Exception as cycle_err:
            # ============================================================
            # IMMORTAL GUARD: never let an unhandled exception kill the
            # macro loop. Page Discord, back off 60s, then continue.
            # ============================================================
            err_type = type(cycle_err).__name__
            err_msg = str(cycle_err) or repr(cycle_err)
            print(
                f"❌ [CRITICAL BOT ERROR] Macro loop caught {err_type}: {err_msg} "
                f"— will retry in {CRITICAL_ERROR_BACKOFF_S}s (loop stays alive)"
            )
            try:
                import traceback
                traceback.print_exc()
            except Exception:
                pass

            dashboard_url = getattr(
                config, "DASHBOARD_URL", "https://hedgefund-production-app.onrender.com"
            )
            critical_alert = (
                f"🚨 **[CRITICAL BOT ERROR]** 🚨\n"
                f"Master Bot macro loop hit an unhandled exception and is "
                f"self-recovering (not exiting).\n"
                f"**Type:** `{err_type}`\n"
                f"**Error:** {err_msg[:1500]}\n"
                f"**Action:** sleeping {CRITICAL_ERROR_BACKOFF_S}s then resume.\n"
                f"Dashboard: {dashboard_url}"
            )
            try:
                delivered = broadcaster.send_discord_alert(critical_alert, critical=True)
                if not delivered:
                    print(
                        "[CRITICAL BOT ERROR] Discord delivery failed after "
                        "retries — alert logged locally only:\n"
                        f"{critical_alert}"
                    )
            except Exception as alert_err:
                # Webhook path must never compound the failure.
                print(
                    f"[CRITICAL BOT ERROR] Discord alert raised: {alert_err} "
                    f"— local log only:\n{critical_alert}"
                )

            time.sleep(CRITICAL_ERROR_BACKOFF_S)
            continue


if __name__ == "__main__":
    # Trading-only entrypoint. Web/health server lives exclusively in main.py
    # (Render orchestrator). Do NOT start Flask / keep_alive here — that binds
    # PORT and collides with main.py ("Address already in use").
    run_macro_loop()
