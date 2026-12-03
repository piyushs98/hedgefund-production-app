"""Shadow tape: backup, pillars, post-exit quotes, blocked names, quote quality.

Nothing here changes a score, the gate, a size, or an exit. A missing
number stays NULL. A failure is logged and swallowed.

Yahoo budget for one regular session:
  regime marks use 13 full scans x 4, plus one daily ATR read and one
  closing daily bar: 54 calls.
  One ^VIX1D daily open and one 13-week T-bill (^IRX): 2 calls.
  A quiet day with no paper fill is 56 calls.
  D, including scores 65–69, reads the chain already fetched: 0 calls.
  C asks for one single-contract quote at +15, +30, +60 minutes and at
  14:45 CT. +15 and +30 stay due from one minute before the target until
  the cash close (15:00 CT, 12:00 CT on an early close). A target at or
  after the close is left NULL. +60 and 14:45 keep their own windows.
  That is at most 4 calls per close.
  A delta-adjusted fill reads one 1-minute history per ticker that
  fills, at most 10 calls, and reuses that cache for the exit.
  Thirty closes are 120 calls. 56 + 10 + 120 = 186, under the 200 cap.
  The cap stops the next calls after that.
  AMD, XLF, TLT, and SPCX are one more call each on a full scan, plus
  one earnings lookup each for AMD and SPCX. A quiet day is
  56 + 2 + 13 x 4 = 110. The 14 calls left under a full book fetch
  AMD and XLF on every other scan (SPCX dropped first, then TLT).
  186 + 14 = 200. An open hypothetical is one more call on an exit
  pass, and the cap stops it. A live Yahoo 429 or crumb error pauses
  every shadow Yahoo call for the rest of the Chicago day. Live calls
  are not paused.
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from datetime import date, datetime, time as wall_time, timedelta, timezone
from zoneinfo import ZoneInfo

CT = ZoneInfo("America/Chicago")
DAILY_CAP = 200
REGIME_CALLS = 13 * 4 + 2
VIX1D_DAILY_CALLS = 1
RATE_CALLS = 1
BAR_CALLS = 10
POST_EXIT_PER_CLOSE = 4
BLOCKED_CALLS = 0
PER_SCAN_CAP = 5
PER_DAY_CAP = 15
SCORE_FLOOR = 70.0
NEAR_MISS_FLOOR = 65.0
QUIET_CALLS = REGIME_CALLS + VIX1D_DAILY_CALLS + RATE_CALLS
FULL_CALLS = QUIET_CALLS + BAR_CALLS + 30 * POST_EXIT_PER_CLOSE
FIXED_RATE = 0.045
BACKUP_KEEP_DAYS = 30
BACKUP_TIMEOUT_S = 8.0
TAPE_TIMEOUT_S = 8.0
YAHOO_SHADOW = "yahoo_shadow"

_guard = threading.Lock()
_running = False
_bar_lock = threading.Lock()
_bar_cache: dict[tuple[str, str], list] = {}


def _under_test() -> bool:
    for name in sys.modules:
        if name == "tests" or name.startswith("tests."):
            return True
        if "." not in name and name.startswith("test_"):
            return True
    return False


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


def _positive(value):
    number = _float(value)
    if number is None or number <= 0:
        return None
    return number


def _present(row: dict, key: str):
    if not isinstance(row, dict) or key not in row:
        return None
    return _float(row.get(key))


def _moment(now) -> datetime:
    if now is None:
        now = datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _as_ct(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(CT)


def _utc_iso(moment: datetime) -> str:
    return _moment(moment).strftime("%Y-%m-%dT%H:%M:%SZ")


def _session_date(moment: datetime) -> str:
    return _as_ct(_moment(moment)).date().isoformat()


def _db(db_path):
    if db_path:
        return db_path
    import config
    return config.NEWS_DB_PATH


def _connect(db_path, timeout=2.0):
    path = _db(db_path)
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=timeout)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout={int(timeout * 1000)}")
    return conn


def _connect_ro(db_path, timeout=1.0):
    path = _db(db_path)
    if not path or not os.path.exists(path):
        return None
    uri = "file:" + os.path.abspath(path) + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=timeout)
    except sqlite3.Error:
        return None
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout={int(timeout * 1000)}")
    return conn


def _has(conn, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    return row is not None


def ensure_schema(db_path=None) -> None:
    conn = _connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS shadow_entry_detail (
                id INTEGER PRIMARY KEY,
                session_date TEXT,
                trade_id TEXT,
                ticker TEXT,
                direction TEXT,
                strike REAL,
                expiration TEXT,
                entry_at TEXT,
                t_score REAL,
                s_score REAL,
                liq_mult REAL,
                pivot_sub REAL,
                mom_sub REAL,
                drift_sub REAL,
                vol_mult REAL,
                squawk_s REAL,
                bid REAL,
                ask REAL,
                spread_pct REAL,
                quote_age_s REAL,
                iv REAL,
                volume REAL,
                open_interest REAL
            );
            CREATE TABLE IF NOT EXISTS shadow_exit_detail (
                id INTEGER PRIMARY KEY,
                session_date TEXT,
                trade_id TEXT,
                ticker TEXT,
                direction TEXT,
                strike REAL,
                expiration TEXT,
                exit_at TEXT,
                bid REAL,
                ask REAL,
                spread_pct REAL,
                quote_age_s REAL,
                iv REAL,
                volume REAL,
                open_interest REAL
            );
            CREATE TABLE IF NOT EXISTS shadow_post_exit (
                id INTEGER PRIMARY KEY,
                session_date TEXT,
                trade_id TEXT,
                ticker TEXT,
                direction TEXT,
                strike REAL,
                expiration TEXT,
                exit_at TEXT,
                exit_mid REAL,
                bid_15 REAL,
                mid_15 REAL,
                bid_30 REAL,
                mid_30 REAL,
                bid_60 REAL,
                mid_60 REAL,
                bid_1445 REAL,
                mid_1445 REAL,
                max_mid REAL,
                min_mid REAL,
                UNIQUE (session_date, ticker, strike, expiration, exit_at)
            );
            CREATE TABLE IF NOT EXISTS shadow_blocked (
                id INTEGER PRIMARY KEY,
                session_date TEXT,
                scanned_at TEXT,
                ticker TEXT,
                score REAL,
                block_reason TEXT,
                direction TEXT,
                strike REAL,
                expiration TEXT,
                ask REAL,
                UNIQUE (session_date, scanned_at, ticker)
            );
            CREATE TABLE IF NOT EXISTS shadow_blocked_marks (
                id INTEGER PRIMARY KEY,
                blocked_id INTEGER,
                scanned_at TEXT,
                bid REAL,
                mid REAL,
                UNIQUE (blocked_id, scanned_at)
            );
            CREATE TABLE IF NOT EXISTS shadow_yahoo_extra (
                session_date TEXT PRIMARY KEY,
                calls INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS shadow_rate (
                session_date TEXT PRIMARY KEY,
                rate REAL,
                source TEXT
            );
            CREATE TABLE IF NOT EXISTS shadow_underlying_path (
                id INTEGER PRIMARY KEY,
                session_date TEXT,
                trade_id TEXT,
                ticker TEXT,
                marked_at TEXT,
                spot REAL,
                option_bid REAL,
                option_mid REAL,
                UNIQUE (trade_id, marked_at)
            );
            """
        )
        for column, decl in (
            ("spot", "REAL"),
            ("est_real_price", "REAL"),
            ("delta", "REAL"),
            ("gamma", "REAL"),
            ("theta", "REAL"),
            ("vega", "REAL"),
            ("rate", "REAL"),
            ("rate_source", "TEXT"),
            ("rs_pct", "REAL"),
            ("rs_matches", "INTEGER"),
        ):
            _ensure_column(conn, "shadow_entry_detail", column, decl)
        for column, decl in (
            ("spot", "REAL"),
            ("est_real_price", "REAL"),
            ("delta", "REAL"),
        ):
            _ensure_column(conn, "shadow_exit_detail", column, decl)
        for column in ("mins_15", "mins_30", "mins_60"):
            _ensure_column(conn, "shadow_post_exit", column, "REAL")
        conn.commit()
    finally:
        conn.close()


def _ensure_column(conn, table: str, column: str, decl: str) -> None:
    have = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in have:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def components_from_card(card) -> dict:
    """Pillars the scorer already returned. Unknown stays None."""
    metrics = {}
    if card is None:
        sub = {}
    elif isinstance(card, dict):
        metrics = card.get("metrics") or {}
        sub = metrics.get("subscores") or {}
    else:
        metrics = getattr(card, "metrics", None) or {}
        sub = metrics.get("subscores") or {} if isinstance(metrics, dict) else {}
    if not isinstance(sub, dict):
        sub = {}

    def from_sub(key, attr=None):
        if key in sub:
            return _float(sub.get(key))
        if attr and not isinstance(card, dict) and card is not None:
            return _float(getattr(card, attr, None))
        if attr and isinstance(card, dict):
            return _float(card.get(attr))
        return None

    return {
        "t_score": from_sub("T", "technical_score"),
        "s_score": from_sub("S", "sentiment_score"),
        "liq_mult": from_sub("liq_mult"),
        "pivot_sub": from_sub("pivot_sub"),
        "mom_sub": from_sub("mom_sub"),
        "drift_sub": from_sub("drift_sub"),
        "vol_mult": from_sub("vol_mult"),
        "squawk_s": from_sub("squawk_s"),
    }


def _quote_moment(row: dict):
    """Timestamp on the option quote. A missing field stays None."""
    if not isinstance(row, dict):
        return None
    for key in ("lastTradeDate", "quoteTime", "quote_time"):
        if key not in row:
            continue
        raw = row.get(key)
        if raw in (None, "", 0):
            continue
        parsed = None
        if isinstance(raw, datetime):
            parsed = raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
        else:
            text = str(raw).strip()
            for fmt in ("%Y-%m-%d %H:%M:%S%z", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%SZ"):
                try:
                    parsed = datetime.strptime(
                        text.replace("Z", "+0000") if fmt.endswith("%z") and text.endswith("Z") else text,
                        fmt,
                    )
                    break
                except ValueError:
                    parsed = None
            if parsed is not None and parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
        if parsed is not None:
            return parsed.astimezone(timezone.utc)
    return None


def _quote_age(row: dict, now) -> float | None:
    for key in ("quote_age_s", "quote_age", "quoteAge"):
        if key in row:
            number = _float(row.get(key))
            if number is not None and number >= 0:
                return number
    if now is None:
        return None
    parsed = _quote_moment(row)
    if parsed is None:
        return None
    age = (_moment(now) - parsed).total_seconds()
    if age >= 0:
        return age
    return None


def quote_from_row(row, now=None) -> dict:
    """Bid, ask, spread, age, IV, volume, open interest. Missing is None."""
    empty = {
        "bid": None,
        "ask": None,
        "spread_pct": None,
        "quote_age_s": None,
        "iv": None,
        "volume": None,
        "open_interest": None,
        "mid": None,
    }
    if not isinstance(row, dict):
        return empty
    bid = _positive(row.get("bid"))
    ask = _positive(row.get("ask"))
    mid = None
    spread = None
    if bid is not None and ask is not None and ask >= bid:
        mid = (bid + ask) / 2.0
        if mid > 0:
            spread = (ask - bid) / mid * 100.0
    iv = _present(row, "impliedVolatility")
    if iv is None:
        iv = _present(row, "iv")
    oi = _present(row, "openInterest")
    if oi is None:
        oi = _present(row, "open_interest")
    return {
        "bid": bid,
        "ask": ask,
        "spread_pct": spread,
        "quote_age_s": _quote_age(row, now),
        "iv": iv,
        "volume": _present(row, "volume"),
        "open_interest": oi,
        "mid": mid,
    }


def _side_key(direction) -> str:
    text = str(direction or "").upper()
    return "puts" if text.startswith("P") else "calls"


def _norm_direction(direction) -> str | None:
    text = str(direction or "").upper()
    if text.startswith("P"):
        return "PUT"
    if text.startswith("C"):
        return "CALL"
    return None


def chain_row(options_dict, contract) -> dict | None:
    """The chain row already fetched for this contract. No new call."""
    if not isinstance(options_dict, dict) or not isinstance(contract, dict):
        return None
    if options_dict.get("error") and not options_dict.get("chains"):
        return None
    expiration = contract.get("expiration")
    strike = _float(contract.get("strike"))
    if not expiration or strike is None:
        return None
    expiration = str(expiration)[:10]
    chains = options_dict.get("chains") or {}
    if not isinstance(chains, dict):
        return None
    sides = chains.get(expiration) or chains.get(str(contract.get("expiration")))
    if not isinstance(sides, dict):
        return None
    contracts = sides.get(_side_key(contract.get("direction"))) or []
    best = None
    best_dist = 1e18
    for item in contracts:
        if not isinstance(item, dict):
            continue
        got = _float(item.get("strike"))
        if got is None:
            continue
        dist = abs(got - strike)
        if dist < best_dist and dist <= 0.051:
            best_dist = dist
            best = item
    return best


def _identity(trade: dict) -> dict:
    opt = trade.get("option_contract") if isinstance(trade.get("option_contract"), dict) else {}
    strike = trade.get("strike")
    if strike is None:
        strike = opt.get("strike")
    expiration = trade.get("expiration") or opt.get("expiration")
    direction = _norm_direction(trade.get("direction") or opt.get("direction"))
    trade_id = trade.get("trade_id")
    return {
        "trade_id": None if trade_id is None else str(trade_id),
        "ticker": str(trade.get("ticker") or "").upper(),
        "direction": direction,
        "strike": _float(strike),
        "expiration": None if not expiration else str(expiration)[:10],
    }


def _shadow_paused() -> bool:
    try:
        import yf_client
        return bool(yf_client.shadow_yahoo_paused())
    except Exception:
        return False


def _store_rate(conn, session: str, rate: float, source: str) -> None:
    conn.execute(
        """
        INSERT INTO shadow_rate (session_date, rate, source) VALUES (?, ?, ?)
        ON CONFLICT(session_date) DO UPDATE SET rate=excluded.rate, source=excluded.source
        """,
        (session, rate, source),
    )


def _load_rate(conn, session: str):
    if not _has(conn, "shadow_rate"):
        return None
    row = conn.execute(
        "SELECT rate, source FROM shadow_rate WHERE session_date=?",
        (session,),
    ).fetchone()
    if row is None:
        return None
    rate = _float(row["rate"])
    if rate is None:
        return None
    return rate, row["source"] or "fixed"


def _count_shadow_call(conn, moment, slot: str, status: str = "ok", detail: str = "") -> None:
    try:
        import shadow_news
        if not _has(conn, "source_health"):
            _ensure_health(conn)
        shadow_news._record_health(
            conn,
            source=YAHOO_SHADOW,
            status=status,
            rows_new=1 if status == "ok" else 0,
            latency_ms=None,
            fetched_at=_utc_iso(moment),
            detail=(detail or slot)[:240],
            slot=slot,
        )
    except Exception as exc:
        print(f"[Shadow] yahoo count failed: {type(exc).__name__}")


def _fetch_irx():
    import yf_client
    with yf_client.shadow_scope():
        frame = yf_client.ticker("^IRX").history(
            period="10d",
            interval="1d",
            auto_adjust=False,
            prepost=False,
            timeout=2,
        )
    import shadow_regime
    bars = shadow_regime.daily_bars_from_frame(frame)
    if not bars:
        return None
    close = _float(bars[-1][4])
    if close is None or close <= 0:
        return None
    return close / 100.0


def _fetch_bars(ticker: str):
    import yf_client
    import shadow_regime
    import yahoo_counter
    scope = yf_client.shadow_scope
    if str(ticker).upper() in yahoo_counter.SHADOW_TICKERS:
        scope = yf_client.ticker_scope
    with scope():
        frame = yf_client.ticker(ticker).history(
            period="1d",
            interval="1m",
            auto_adjust=False,
            prepost=False,
            timeout=2,
        )
    return shadow_regime.bars_from_frame(frame)


def _bars_for(ticker: str, moment, conn):
    name = str(ticker or "").upper()
    if not name:
        return None
    key = (_session_date(moment), name)
    with _bar_lock:
        if key in _bar_cache:
            return _bar_cache[key]
    if _under_test() or _shadow_paused():
        return None
    session = _session_date(moment)
    if conn is not None and _room(conn, session) <= 0:
        print("[Shadow] bars skipped: daily Yahoo cap")
        return None
    bars = None
    error = None
    try:
        bars = _fetch_bars(name)
    except Exception as exc:
        error = type(exc).__name__
        print(f"[Shadow] bars failed: {error}")
        bars = None
    stored = bars or []
    if conn is not None:
        _count_shadow_call(
            conn,
            moment,
            "bars_1m",
            "ok" if stored else "fail",
            error or ("bars" if stored else "empty"),
        )
    with _bar_lock:
        _bar_cache[key] = stored
    return stored


def _spy_move(conn, session: str, passed):
    number = _float(passed)
    if number is not None:
        return number
    if conn is None or not _has(conn, "regime_marks"):
        return None
    try:
        row = conn.execute(
            """
            SELECT spy_move_pct FROM regime_marks
            WHERE session_date=? AND spy_move_pct IS NOT NULL
            ORDER BY scanned_at DESC LIMIT 1
            """,
            (session,),
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    return _float(row["spy_move_pct"])


def _dte_days(moment, expiration):
    if not expiration:
        return None
    try:
        expiry = date.fromisoformat(str(expiration)[:10])
    except ValueError:
        return None
    return (expiry - _as_ct(_moment(moment)).date()).days


def _resolve_rate(conn, moment, passed_rate, passed_source):
    session = _session_date(moment)
    given = _float(passed_rate)
    if given is not None and passed_source:
        source = str(passed_source)[:16]
        _store_rate(conn, session, given, source)
        return given, source
    loaded = _load_rate(conn, session)
    if loaded is not None:
        return loaded
    if _under_test() or _shadow_paused() or _room(conn, session) <= 0:
        if not _under_test() and not _shadow_paused() and _room(conn, session) <= 0:
            print("[Shadow] rate skipped: daily Yahoo cap")
        _store_rate(conn, session, FIXED_RATE, "fixed")
        return FIXED_RATE, "fixed"
    rate = None
    try:
        rate = _fetch_irx()
    except Exception as exc:
        print(f"[Shadow] rate failed: {type(exc).__name__}")
        rate = None
    _count_shadow_call(conn, moment, "irx", "ok" if rate is not None else "fail", "irx")
    if rate is None:
        _store_rate(conn, session, FIXED_RATE, "fixed")
        return FIXED_RATE, "fixed"
    _store_rate(conn, session, rate, "tbill")
    return rate, "tbill"


def _entry_marks(
    conn,
    moment,
    *,
    ticker,
    direction,
    quote,
    quality,
    contract,
    spot,
    bars,
    ticker_open,
    spy_move_pct,
    rate,
    rate_source,
):
    import shadow_fill
    marks = {
        "spot": _positive(spot),
        "est_real_price": None,
        "delta": None,
        "gamma": None,
        "theta": None,
        "vega": None,
        "rate": None,
        "rate_source": None,
        "rs_pct": None,
        "rs_matches": None,
    }
    try:
        got_rate, source = _resolve_rate(conn, moment, rate, rate_source)
        marks["rate"] = got_rate
        marks["rate_source"] = source
    except Exception as exc:
        print(f"[Shadow] rate failed: {type(exc).__name__}")
        got_rate, source = None, None
    ident = _identity({"ticker": ticker, "direction": direction, **(contract or {})})
    series = bars
    quote_at = _quote_moment(quote if isinstance(quote, dict) else {})
    if series is None and marks["spot"] is not None and quote_at is not None:
        series = _bars_for(ident["ticker"] or ticker, moment, conn)
    spot_then = shadow_fill.price_at(series, quote_at) if series is not None else None
    dte = _dte_days(moment, ident["expiration"])
    greeks = shadow_fill.black_scholes_greeks(
        marks["spot"],
        ident["strike"],
        quality.get("iv"),
        dte,
        got_rate,
        put=ident["direction"] == "PUT",
    )
    if greeks is not None:
        marks["delta"] = greeks["delta"]
        marks["gamma"] = greeks["gamma"]
        marks["theta"] = greeks["theta"]
        marks["vega"] = greeks["vega"]
    marks["est_real_price"] = shadow_fill.est_real_price(
        quality.get("ask"),
        marks["delta"],
        marks["spot"],
        spot_then,
    )
    opened = _positive(ticker_open)
    if opened is None and series:
        opened = shadow_fill.session_open(series)
    spy = _spy_move(conn, _session_date(moment), spy_move_pct)
    rs, match = shadow_fill.relative_strength(
        marks["spot"], opened, spy, ident["direction"]
    )
    marks["rs_pct"] = rs
    marks["rs_matches"] = match
    return marks


def _exit_marks(conn, trade, raw, quality, options, moment):
    import shadow_fill
    ident = _identity(trade)
    spot = None
    if isinstance(options, dict):
        spot = _positive(options.get("current_price"))
    marks = {"spot": spot, "est_real_price": None, "delta": None}
    try:
        got_rate, _source = _resolve_rate(conn, moment, None, None)
    except Exception as exc:
        print(f"[Shadow] rate failed: {type(exc).__name__}")
        got_rate = None
    quote_at = _quote_moment(raw if isinstance(raw, dict) else {})
    series = None
    if spot is not None and quote_at is not None:
        series = _bars_for(ident["ticker"], moment, conn)
    spot_then = shadow_fill.price_at(series, quote_at) if series is not None else None
    greeks = shadow_fill.black_scholes_greeks(
        spot,
        ident["strike"],
        quality.get("iv"),
        _dte_days(moment, ident["expiration"]),
        got_rate,
        put=ident["direction"] == "PUT",
    )
    delta = None if greeks is None else greeks["delta"]
    marks["delta"] = delta
    marks["est_real_price"] = shadow_fill.est_real_price(
        quality.get("bid"),
        delta,
        spot,
        spot_then,
    )
    return marks


def note_entry(
    *,
    ticker,
    direction,
    entry_at,
    components=None,
    quote=None,
    contract=None,
    db_path=None,
    trade_id=None,
    spot=None,
    bars=None,
    ticker_open=None,
    spy_move_pct=None,
    rate=None,
    rate_source=None,
) -> None:
    """One shadow row for a paper entry. Pillars and the chain quote."""
    try:
        if db_path is None and _under_test():
            return
        moment = _moment(entry_at)
        parts = components if isinstance(components, dict) else {}
        if not parts and contract is None and quote is None:
            parts = {}
        quality = quote_from_row(quote, moment)
        ident = _identity({
            "ticker": ticker,
            "direction": direction,
            "trade_id": trade_id,
            **(contract or {}),
        })
        ensure_schema(db_path)
        conn = _connect(db_path)
        try:
            try:
                marks = _entry_marks(
                    conn,
                    moment,
                    ticker=ticker,
                    direction=direction,
                    quote=quote,
                    quality=quality,
                    contract=contract,
                    spot=spot,
                    bars=bars,
                    ticker_open=ticker_open,
                    spy_move_pct=spy_move_pct,
                    rate=rate,
                    rate_source=rate_source,
                )
            except Exception as exc:
                print(f"[Shadow] entry marks failed: {type(exc).__name__}")
                marks = {
                    "spot": _positive(spot),
                    "est_real_price": None,
                    "delta": None,
                    "gamma": None,
                    "theta": None,
                    "vega": None,
                    "rate": None,
                    "rate_source": None,
                    "rs_pct": None,
                    "rs_matches": None,
                }
            conn.execute(
                """
                INSERT INTO shadow_entry_detail (
                    session_date, trade_id, ticker, direction, strike, expiration,
                    entry_at, t_score, s_score, liq_mult, pivot_sub, mom_sub,
                    drift_sub, vol_mult, squawk_s, bid, ask, spread_pct,
                    quote_age_s, iv, volume, open_interest,
                    spot, est_real_price, delta, gamma, theta, vega,
                    rate, rate_source, rs_pct, rs_matches
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                )
                """,
                (
                    _session_date(moment),
                    ident["trade_id"],
                    ident["ticker"] or str(ticker or "").upper(),
                    ident["direction"],
                    ident["strike"],
                    ident["expiration"],
                    _utc_iso(moment),
                    parts.get("t_score"),
                    parts.get("s_score"),
                    parts.get("liq_mult"),
                    parts.get("pivot_sub"),
                    parts.get("mom_sub"),
                    parts.get("drift_sub"),
                    parts.get("vol_mult"),
                    parts.get("squawk_s"),
                    quality["bid"],
                    quality["ask"],
                    quality["spread_pct"],
                    quality["quote_age_s"],
                    quality["iv"],
                    quality["volume"],
                    quality["open_interest"],
                    marks["spot"],
                    marks["est_real_price"],
                    marks["delta"],
                    marks["gamma"],
                    marks["theta"],
                    marks["vega"],
                    marks["rate"],
                    marks["rate_source"],
                    marks["rs_pct"],
                    marks["rs_matches"],
                ),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        print(f"[Shadow] entry tape failed: {type(exc).__name__}")


def _options_for(scored, ticker: str):
    if not isinstance(scored, dict):
        return None
    ctx = scored.get(ticker) or scored.get(str(ticker or "").upper())
    if not isinstance(ctx, dict):
        return None
    if "options_dict" in ctx:
        return ctx.get("options_dict")
    return ctx


def _merged_closes(closed, open_before) -> list[dict]:
    book = {}
    for trade in open_before or []:
        if isinstance(trade, dict) and trade.get("ticker"):
            book[str(trade["ticker"]).upper()] = trade
    rows = []
    for item in closed or []:
        if not isinstance(item, dict) or not item.get("ticker"):
            continue
        ticker = str(item["ticker"]).upper()
        base = dict(book.get(ticker) or {})
        for key, value in item.items():
            if value is not None:
                base[key] = value
        base["ticker"] = ticker
        rows.append(base)
    return rows


def _exit_mid_from_chain(trade, options_dict, now):
    row = chain_row(options_dict, _identity(trade))
    return quote_from_row(row, now)


def _record_exit_quote(conn, trade, quality, moment, marks=None) -> None:
    ident = _identity(trade)
    extra = marks or {}
    conn.execute(
        """
        INSERT INTO shadow_exit_detail (
            session_date, trade_id, ticker, direction, strike, expiration,
            exit_at, bid, ask, spread_pct, quote_age_s, iv, volume, open_interest,
            spot, est_real_price, delta
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            _session_date(moment),
            ident["trade_id"],
            ident["ticker"],
            ident["direction"],
            ident["strike"],
            ident["expiration"],
            _utc_iso(moment),
            quality.get("bid"),
            quality.get("ask"),
            quality.get("spread_pct"),
            quality.get("quote_age_s"),
            quality.get("iv"),
            quality.get("volume"),
            quality.get("open_interest"),
            extra.get("spot"),
            extra.get("est_real_price"),
            extra.get("delta"),
        ),
    )


def _ensure_post_row(conn, trade, quality, moment) -> None:
    ident = _identity(trade)
    exit_at = _utc_iso(moment)
    conn.execute(
        """
        INSERT OR IGNORE INTO shadow_post_exit (
            session_date, trade_id, ticker, direction, strike, expiration,
            exit_at, exit_mid, max_mid, min_mid
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            _session_date(moment),
            ident["trade_id"],
            ident["ticker"],
            ident["direction"],
            ident["strike"],
            ident["expiration"],
            exit_at,
            quality.get("mid"),
            quality.get("mid"),
            quality.get("mid"),
        ),
    )


def _recompute_range(conn, row_id: int) -> None:
    row = conn.execute("SELECT * FROM shadow_post_exit WHERE id=?", (row_id,)).fetchone()
    if row is None:
        return
    mids = [
        _float(row[name])
        for name in ("exit_mid", "mid_15", "mid_30", "mid_60", "mid_1445")
    ]
    mids = [item for item in mids if item is not None]
    if not mids:
        return
    conn.execute(
        "UPDATE shadow_post_exit SET max_mid=?, min_mid=? WHERE id=?",
        (max(mids), min(mids), row_id),
    )


def _due(exit_at: datetime, now: datetime, minutes: int) -> bool:
    target = exit_at + timedelta(minutes=minutes)
    return target - timedelta(seconds=60) <= now < target + timedelta(seconds=60)


def _cash_close(moment: datetime) -> datetime:
    """Regular cash close is 15:00 CT. An early close is 12:00 CT."""
    local = _as_ct(moment)
    early = False
    try:
        import session_clock
        early = bool(session_clock.is_early_close(local.date()))
    except Exception:
        early = False
    clock = wall_time(12, 0) if early else wall_time(15, 0)
    return datetime.combine(local.date(), clock, tzinfo=CT)


def _market_closed(moment: datetime) -> bool:
    local = _as_ct(moment)
    return local >= _cash_close(local)


def _slot_due(exit_at: datetime, now: datetime, minutes: int) -> bool:
    """Due from one minute before the target until the cash close.

    The exit pass is about five minutes apart, so a ±60 second window
    misses the quote and never retries. A target at or after the close
    is not fetched.
    """
    target = exit_at + timedelta(minutes=minutes)
    if _market_closed(target) or _market_closed(now):
        return False
    return now >= target - timedelta(seconds=60)


def _clock_due_1445(exit_at: datetime, now: datetime) -> bool:
    local = _as_ct(now)
    clock = local.time()
    start = datetime.combine(local.date(), datetime.min.time(), CT).replace(
        hour=14, minute=44, tzinfo=CT
    )
    end = start + timedelta(minutes=2)
    if not (start <= local < end):
        return False
    exit_local = _as_ct(exit_at)
    limit = datetime.combine(local.date(), datetime.min.time(), CT).replace(
        hour=14, minute=45, second=59, tzinfo=CT
    )
    return exit_local <= limit


def _stopped(now: datetime) -> bool:
    """No post-exit fetch after the cash close."""
    return _market_closed(now)


def _after_1445(now: datetime) -> bool:
    local = _as_ct(now)
    return (local.hour, local.minute) > (14, 45)


def _parse_iso(text: str) -> datetime | None:
    try:
        return datetime.strptime(str(text), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _room(conn, session: str) -> int:
    """Regime health rows plus C's own counter. A C health row is not counted twice."""
    try:
        used = 0
        if _has(conn, "source_health"):
            start = datetime.fromisoformat(session).replace(tzinfo=CT)
            end = start + timedelta(days=1)
            row = conn.execute(
                """
                SELECT COUNT(*) FROM source_health
                WHERE source=? AND fetched_at>=? AND fetched_at<?
                  AND IFNULL(slot, '') != 'post_exit'
                """,
                (YAHOO_SHADOW, _utc_iso(start), _utc_iso(end.astimezone(timezone.utc))),
            ).fetchone()
            used += int(row[0] or 0)
        if _has(conn, "shadow_yahoo_extra"):
            row = conn.execute(
                "SELECT calls FROM shadow_yahoo_extra WHERE session_date=?",
                (session,),
            ).fetchone()
            used += int(row[0] or 0) if row else 0
        return DAILY_CAP - used
    except sqlite3.Error:
        return 0


def _spend(conn, session: str) -> None:
    conn.execute(
        """
        INSERT INTO shadow_yahoo_extra (session_date, calls) VALUES (?, 1)
        ON CONFLICT(session_date) DO UPDATE SET calls=calls+1
        """,
        (session,),
    )


def _ensure_health(conn) -> None:
    """Same connection as the tape. Does not open the live news file."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS source_health (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT NOT NULL,
            status TEXT NOT NULL,
            http_status INTEGER,
            rows_new INTEGER NOT NULL DEFAULT 0,
            latency_ms INTEGER,
            posts_returned INTEGER,
            prompt_tokens INTEGER,
            completion_tokens INTEGER,
            cached_tokens INTEGER,
            posts_fetched INTEGER,
            users_fetched INTEGER,
            estimated_cost_usd REAL,
            fetched_at TEXT NOT NULL,
            detail TEXT,
            event_id TEXT,
            slot TEXT
        )
        """
    )


def _health(conn, moment, status: str, detail: str) -> None:
    try:
        import shadow_news
        if not _has(conn, "source_health"):
            _ensure_health(conn)
        shadow_news._record_health(
            conn,
            source=YAHOO_SHADOW,
            status=status,
            rows_new=1 if status == "ok" else 0,
            latency_ms=None,
            fetched_at=_utc_iso(moment),
            detail=(detail or "")[:240],
            slot="post_exit",
        )
    except Exception as exc:
        print(f"[Shadow] post-exit health failed: {type(exc).__name__}")


def _fetch_quote(fetch, trade, now):
    ident = _identity(trade)
    if fetch is None:
        if _under_test():
            return None
        from data_engineer import fetch_contract_quote
        import json
        raw = fetch_contract_quote(
            ident["ticker"],
            ident["expiration"],
            ident["strike"],
            ident["direction"] or "CALL",
        )
        body = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(body, dict) or body.get("error"):
            return None
        return quote_from_row(chain_row(body, ident), now)
    raw = fetch(ident["ticker"], ident["expiration"], ident["strike"], ident["direction"])
    if isinstance(raw, dict) and "bid" in raw and "mid" in raw:
        return raw
    return quote_from_row(raw, now)


def _elapsed_minutes(exit_at: datetime, now: datetime):
    seconds = (_moment(now) - _moment(exit_at)).total_seconds()
    if seconds < 0:
        return None
    return seconds / 60.0


def _apply_checkpoint(conn, row, slot: str, quality: dict, minutes=None) -> None:
    if slot not in ("15", "30", "60", "1445"):
        return
    if slot in ("15", "30", "60"):
        stored = minutes if quality.get("bid") is not None else None
        conn.execute(
            f"UPDATE shadow_post_exit SET bid_{slot}=?, mid_{slot}=?, mins_{slot}=? WHERE id=?",
            (quality.get("bid"), quality.get("mid"), stored, row["id"]),
        )
    else:
        conn.execute(
            f"UPDATE shadow_post_exit SET bid_{slot}=?, mid_{slot}=? WHERE id=?",
            (quality.get("bid"), quality.get("mid"), row["id"]),
        )
    _recompute_range(conn, row["id"])


def _checkpoints(conn, now, scored, fetch, session: str) -> None:
    if not _has(conn, "shadow_post_exit"):
        return
    if _stopped(now):
        return
    moment = _moment(now)
    rows = conn.execute(
        "SELECT * FROM shadow_post_exit WHERE session_date=?",
        (session,),
    ).fetchall()
    for row in rows:
        exit_at = _parse_iso(row["exit_at"])
        if exit_at is None:
            continue
        pending = []
        if row["mid_15"] is None and _slot_due(exit_at, moment, 15):
            pending.append("15")
        elif row["mid_30"] is None and _slot_due(exit_at, moment, 30):
            pending.append("30")
        if row["mid_60"] is None and _due(exit_at, moment, 60):
            pending.append("60")
        if row["mid_1445"] is None and _clock_due_1445(exit_at, moment):
            pending.append("1445")
        if not pending:
            continue
        # One minute-slot per pass. A late pass must not stamp +15 and
        # +30 with the same quote. +60 and 14:45 keep their windows.
        if pending[0] in ("15", "30"):
            pending = pending[:1]
        trade = {
            "ticker": row["ticker"],
            "direction": row["direction"],
            "strike": row["strike"],
            "expiration": row["expiration"],
            "trade_id": row["trade_id"],
        }
        options = _options_for(scored, row["ticker"])
        quality = _exit_mid_from_chain(trade, options, moment) if options else quote_from_row(None)
        spent = False
        if quality.get("mid") is None:
            if _room(conn, session) <= 0:
                print("[Shadow] post-exit skipped: daily Yahoo cap")
                continue
            if not trade["expiration"] or trade["strike"] is None:
                continue
            _spend(conn, session)
            spent = True
            try:
                fetched = _fetch_quote(fetch, trade, moment)
                quality = fetched or quote_from_row(None)
                _health(conn, moment, "ok" if quality.get("bid") is not None or quality.get("ask") is not None else "fail", "post_exit")
            except Exception as exc:
                print(f"[Shadow] post-exit quote failed: {type(exc).__name__}")
                _health(conn, moment, "fail", type(exc).__name__)
                quality = quote_from_row(None)
        for slot in pending:
            minutes = _elapsed_minutes(exit_at, moment) if slot in ("15", "30", "60") else None
            _apply_checkpoint(conn, row, slot, quality, minutes)
        if spent or quality.get("mid") is not None:
            print(
                f"[Shadow] post-exit {row['ticker']} "
                + " ".join(f"+{slot}={quality.get('mid')}" for slot in pending)
            )


def _note_closes(conn, closed, open_before, scored, moment) -> None:
    for trade in _merged_closes(closed, open_before):
        options = _options_for(scored, trade.get("ticker"))
        raw = chain_row(options, _identity(trade))
        quality = quote_from_row(raw, moment)
        try:
            marks = _exit_marks(conn, trade, raw, quality, options, moment)
        except Exception as exc:
            print(f"[Shadow] exit marks failed: {type(exc).__name__}")
            marks = {"spot": None, "est_real_price": None, "delta": None}
        _record_exit_quote(conn, trade, quality, moment, marks)
        _ensure_post_row(conn, trade, quality, moment)


def _decision_fields(item) -> dict | None:
    if isinstance(item, dict):
        ticker = item.get("ticker")
        score = _float(item.get("score"))
        admit = bool(item.get("admit"))
        reason = item.get("reason")
    else:
        ticker = getattr(item, "ticker", None)
        score = _float(getattr(item, "score", None))
        admit = bool(getattr(item, "admit", False))
        reason = getattr(item, "reason", None)
    if not ticker or score is None or score < NEAR_MISS_FLOOR or admit:
        return None
    text = None if reason in (None, "") else str(reason)[:120]
    if score < SCORE_FLOOR and not text:
        text = "near_miss"
    return {"ticker": str(ticker).upper(), "score": score, "reason": text}


def _select_contract(select, ctx, now):
    options = ctx.get("options_dict") if isinstance(ctx, dict) else None
    pivot = ctx.get("pivot_data") if isinstance(ctx, dict) else None
    atr = ctx.get("atr_abs") if isinstance(ctx, dict) else None
    ticker = ctx.get("ticker") if isinstance(ctx, dict) else None
    if select is None:
        import strike_selector
        return strike_selector.select_optimal_contract(
            options or {},
            pivot or {},
            atr_abs=atr,
            now=now,
            ticker=ticker,
        )
    return select(options or {}, pivot or {}, atr, ticker)


def _note_blocked(conn, now, scored, decisions, select) -> None:
    if _after_1445(now):
        return
    session = _session_date(now)
    scanned = _utc_iso(now)
    chosen = []
    for item in decisions or []:
        fields = _decision_fields(item)
        if fields is None:
            continue
        chosen.append(fields)
    chosen.sort(key=lambda row: (-row["score"], row["ticker"]))
    already = conn.execute(
        "SELECT COUNT(*) FROM shadow_blocked WHERE session_date=?",
        (session,),
    ).fetchone()
    room = PER_DAY_CAP - int(already[0] or 0)
    take = chosen[: max(0, min(PER_SCAN_CAP, room))]
    for fields in take:
        ctx = {}
        if isinstance(scored, dict):
            ctx = dict(scored.get(fields["ticker"]) or {})
        ctx["ticker"] = fields["ticker"]
        contract = None
        try:
            contract = _select_contract(select, ctx, now)
        except Exception as exc:
            print(f"[Shadow] blocked select failed: {type(exc).__name__}")
            contract = None
        direction = None
        strike = None
        expiration = None
        ask = None
        if isinstance(contract, dict) and "error" not in contract:
            direction = _norm_direction(contract.get("direction"))
            strike = _float(contract.get("strike"))
            expiration = contract.get("expiration")
            expiration = None if not expiration else str(expiration)[:10]
            ask = _positive(contract.get("ask"))
        conn.execute(
            """
            INSERT OR IGNORE INTO shadow_blocked (
                session_date, scanned_at, ticker, score, block_reason,
                direction, strike, expiration, ask
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session,
                scanned,
                fields["ticker"],
                fields["score"],
                fields["reason"],
                direction,
                strike,
                expiration,
                ask,
            ),
        )
    if not _after_1445(now):
        _mark_blocked(conn, now, scored, session, scanned)


def _mark_blocked(conn, now, scored, session: str, scanned: str) -> None:
    rows = conn.execute(
        """
        SELECT * FROM shadow_blocked
        WHERE session_date=? AND scanned_at<?
        """,
        (session, scanned),
    ).fetchall()
    for row in rows:
        if row["strike"] is None or not row["expiration"]:
            quality = quote_from_row(None)
        else:
            options = _options_for(scored, row["ticker"])
            found = chain_row(options, {
                "expiration": row["expiration"],
                "strike": row["strike"],
                "direction": row["direction"],
            })
            quality = quote_from_row(found, now)
        conn.execute(
            """
            INSERT OR REPLACE INTO shadow_blocked_marks (
                blocked_id, scanned_at, bid, mid
            ) VALUES (?, ?, ?, ?)
            """,
            (row["id"], scanned, quality.get("bid"), quality.get("mid")),
        )


def _note_underlying_path(conn, now, scored, closed, open_before) -> None:
    """Ticker spot beside each still-open option mark. No new Yahoo call."""
    closed_names = set()
    for item in closed or []:
        if isinstance(item, dict) and item.get("ticker"):
            closed_names.add(str(item["ticker"]).upper())
    session = _session_date(now)
    marked = _utc_iso(now)
    for trade in open_before or []:
        if not isinstance(trade, dict):
            continue
        ticker = str(trade.get("ticker") or "").upper()
        if not ticker or ticker in closed_names:
            continue
        try:
            options = _options_for(scored, ticker)
            spot = _positive(options.get("current_price")) if isinstance(options, dict) else None
            raw = chain_row(options, _identity(trade))
            quality = quote_from_row(raw, now)
            conn.execute(
                """
                INSERT OR REPLACE INTO shadow_underlying_path (
                    session_date, trade_id, ticker, marked_at, spot, option_bid, option_mid
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session,
                    _identity(trade)["trade_id"],
                    ticker,
                    marked,
                    spot,
                    quality.get("bid"),
                    quality.get("mid"),
                ),
            )
        except Exception as exc:
            print(f"[Shadow] underlying path failed: {type(exc).__name__}")


def _tape_work(now, scored, closed, open_before, decisions, db_path, fetch, select, blocked: bool) -> None:
    moment = _moment(now)
    session = _session_date(moment)
    ensure_schema(db_path)
    conn = _connect(db_path)
    try:
        _note_closes(conn, closed, open_before, scored, moment)
        _checkpoints(conn, moment, scored, fetch, session)
        if not blocked:
            _note_underlying_path(conn, moment, scored, closed, open_before)
        if blocked:
            _note_blocked(conn, moment, scored, decisions, select)
        conn.commit()
    finally:
        conn.close()


def _run(work, timeout_s: float) -> None:
    global _running
    with _guard:
        if _running:
            print("[Shadow] tape skipped: previous pass still running")
            return
        _running = True

    def _work():
        global _running
        try:
            work()
        finally:
            with _guard:
                _running = False

    pool = ThreadPoolExecutor(max_workers=1)
    future = pool.submit(_work)
    try:
        future.result(timeout=timeout_s)
    except FuturesTimeoutError:
        print("[Shadow] tape timed out")
    except Exception as exc:
        print(f"[Shadow] tape failed: {type(exc).__name__}")
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
        if future.cancelled():
            with _guard:
                _running = False


def on_exit_pass(now, *, scored=None, closed=None, open_before=None, db_path=None, fetch=None, timeout_s: float = TAPE_TIMEOUT_S) -> None:
    """Register closes and fill checkpoints that land on this exit pass."""
    if db_path is None and fetch is None and _under_test():
        return
    _run(
        lambda: _tape_work(now, scored, closed, open_before, None, db_path, fetch, None, False),
        timeout_s,
    )


def on_full_scan(
    now,
    *,
    scored=None,
    decisions=None,
    closed=None,
    open_before=None,
    db_path=None,
    fetch=None,
    select=None,
    timeout_s: float = TAPE_TIMEOUT_S,
) -> None:
    """Blocked names from this scan's chain, plus the same exit tape."""
    if db_path is None and fetch is None and select is None and _under_test():
        return
    _run(
        lambda: _tape_work(
            now, scored, closed, open_before, decisions, db_path, fetch, select, True
        ),
        timeout_s,
    )


def _backup_dir_value(news_path: str) -> str | None:
    if "rehearsal-" in str(news_path or ""):
        return None
    raw = os.environ.get("BACKUP_DIR", "").strip().strip('"').strip("'")
    if raw:
        return raw
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.isfile(env_path):
        return None
    try:
        lines = open(env_path, encoding="utf-8", errors="replace").read().splitlines()
    except OSError:
        return None
    for line in lines:
        text = line.strip()
        if not text or text.startswith("#") or "=" not in text:
            continue
        key, val = text.split("=", 1)
        if key.strip() != "BACKUP_DIR":
            continue
        got = val.strip().strip('"').strip("'")
        return got or None
    return None


def _refuse_path(path: str) -> None:
    name = os.path.basename(path).lower()
    if name in {".env", ".env.local"} or name.endswith((".pem", ".key")):
        raise RuntimeError("refused")
    if "secret" in name or "credential" in name:
        raise RuntimeError("refused")


def _sqlite_backup(src: str, dest: str) -> None:
    """Copy with the SQLite backup API and compare that snapshot's counts.

    The read transaction is the snapshot the backup copies. A row written
    after it is not a mismatch.
    """
    _refuse_path(src)
    _refuse_path(dest)
    if not os.path.isfile(src):
        raise FileNotFoundError(os.path.basename(src))
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    source = sqlite3.connect(src, timeout=2.0)
    try:
        source.execute("BEGIN")
        captured = _row_counts_conn(source)
        target = sqlite3.connect(dest)
        try:
            source.backup(target)
        finally:
            target.close()
        compare_db_counts(src, dest, os.path.basename(dest), captured=captured)
    finally:
        try:
            source.rollback()
        except sqlite3.Error:
            pass
        source.close()


def _row_counts_conn(conn) -> dict[str, int]:
    names = [
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]
    counts = {}
    for name in names:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            continue
        counts[name] = conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
    return counts


def _row_counts(path: str) -> dict[str, int]:
    conn = sqlite3.connect(path, timeout=2.0)
    try:
        return _row_counts_conn(conn)
    finally:
        conn.close()


def compare_db_counts(src: str, dest: str, name: str, captured=None) -> None:
    """Raise when the copy's row counts differ from the snapshot.

    ``captured`` is the count taken in the backup transaction. Without it,
    both files are counted as they stand now.
    """
    try:
        live = dict(captured) if captured is not None else _row_counts(src)
        copy = _row_counts(dest)
    except Exception:
        raise RuntimeError(f"{name} unreadable") from None
    parts = []
    for key in sorted(set(live) | set(copy)):
        if live.get(key) != copy.get(key):
            parts.append(f"{name} {key} live {live.get(key, 0)} copy {copy.get(key, 0)}")
    if parts:
        raise RuntimeError("; ".join(parts))


def _public_reason(exc: BaseException) -> str:
    if isinstance(exc, FuturesTimeoutError):
        return "timed out"
    text = str(exc).replace("|", " ")
    text = re.sub(r"/+\S+", lambda match: os.path.basename(match.group(0)) or "path", text)
    text = " ".join(text.split())
    if not text:
        text = type(exc).__name__
    return text[:180]


def restore_db(src: str, dest: str) -> None:
    """Copy a backup file into dest with the SQLite backup API."""
    _sqlite_backup(src, dest)


def _dated_bot_log(root: str, day: date) -> str:
    return os.path.join(root, "logs", f"bot-{day.isoformat()}.log")


def _log_mentions(path: str, needle: str) -> bool:
    """True when the session date appears in the tail of a long-lived bot log."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as handle:
            handle.seek(max(0, size - 2_000_000))
            chunk = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return False
    return needle in chunk


def _earlier_bot_log(root: str, day: date) -> str | None:
    """Latest bot-YYYY-MM-DD.log on or before the session that contains that date.

    launchd opens the log on the day the process starts and keeps that
    file across later sessions. The session-dated name is then missing.
    """
    folder = os.path.join(root, "logs")
    if not os.path.isdir(folder):
        return None
    found = []
    for name in os.listdir(folder):
        if not (name.startswith("bot-") and name.endswith(".log")):
            continue
        stamp = name[len("bot-"):-len(".log")]
        try:
            logged = date.fromisoformat(stamp)
        except ValueError:
            continue
        if logged > day:
            continue
        path = os.path.join(folder, name)
        if os.path.isfile(path):
            found.append((logged, path))
    found.sort()
    needle = day.isoformat()
    for _logged, path in reversed(found):
        if _log_mentions(path, needle):
            return path
    if found:
        return found[-1][1]
    return None


def resolve_bot_log(root: str, day: date) -> str:
    """Session-dated log when it exists, otherwise the file the process is writing."""
    dated = _dated_bot_log(root, day)
    if os.path.isfile(dated):
        return dated
    return _earlier_bot_log(root, day) or dated


def _bot_log(day: date) -> str:
    root = os.path.dirname(os.path.abspath(__file__))
    return resolve_bot_log(root, day)


def _sources(day: date) -> list[tuple[str, str]]:
    import config
    news = config.NEWS_DB_PATH
    hedge = getattr(config, "HEDGE_DB_PATH", None) or os.path.join("data", "hedge_fund.db")
    webull = os.environ.get("WEBULL_EXEC_DB", "").strip()
    if not webull:
        webull = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "webull_exec.db")
    log_path = _bot_log(day)
    return [
        ("hedge_fund.db", hedge),
        ("news_room.db", news),
        ("webull_exec.db", webull),
        (os.path.basename(log_path), log_path),
    ]


def _prune(folder: str, day: date) -> None:
    cutoff = day - timedelta(days=BACKUP_KEEP_DAYS - 1)
    if not os.path.isdir(folder):
        return
    for name in os.listdir(folder):
        if len(name) != 10 or name[4] != "-" or name[7] != "-":
            continue
        try:
            stamp = date.fromisoformat(name)
        except ValueError:
            continue
        if stamp < cutoff:
            target = os.path.join(folder, name)
            if os.path.isdir(target):
                shutil.rmtree(target)


def run_backup(day: date, *, backup_dir: str, sources=None, log_path: str | None = None) -> bool:
    """One dated folder. Databases use the SQLite backup API. The log is a file."""
    _refuse_path(backup_dir)
    dest_root = os.path.join(backup_dir, day.isoformat())
    os.makedirs(dest_root, exist_ok=True)
    _prune(backup_dir, day)
    items = sources
    if items is None:
        items = _sources(day)
        if log_path:
            items = [(name, path) if not name.startswith("bot-") else (name, log_path) for name, path in items]
    for name, src in items:
        _refuse_path(src)
        dest = os.path.join(dest_root, name)
        if name.endswith(".db"):
            _sqlite_backup(src, dest)
        else:
            if not os.path.isfile(src):
                raise FileNotFoundError(name)
            if os.path.basename(src) != name:
                raise RuntimeError("refused")
            shutil.copyfile(src, dest)
    leaked = [
        name for name in os.listdir(dest_root)
        if name.lower().startswith(".env") or name.lower().endswith((".pem", ".key"))
    ]
    if leaked:
        raise RuntimeError("refused")
    return True


def _notify_backup_failure(day: date) -> None:
    if _under_test():
        return
    try:
        import broadcaster
        broadcaster.send_discord_alert(
            f"SHADOW backup FAILED for {day.isoformat()}. "
            "The session line is stored. No .env or keys were copied.",
            critical=False,
        )
    except Exception as exc:
        print(f"[Shadow] backup note failed: {type(exc).__name__}")


def backup_clause(day, *, backup_dir: str | None = None, sources=None, log_path: str | None = None, notify=True) -> str:
    """SESSION_FINAL field. Verified counts, or a path-free failure reason."""
    try:
        session = day if isinstance(day, date) else date.fromisoformat(str(day))
    except ValueError:
        session = date.today()
    try:
        if backup_dir is None and sources is None and _under_test():
            return "backup FAILED: not run under test"
        import config
        news = config.NEWS_DB_PATH
        # Rehearsal copies live under a rehearsal- folder. Do not read .env
        # and do not post a failure note for that deliberate skip.
        rehearsal = "rehearsal-" in str(news or "")
        folder = backup_dir if backup_dir is not None else _backup_dir_value(news)
        if not folder:
            if rehearsal:
                return "backup FAILED: rehearsal"
            if notify:
                _notify_backup_failure(session)
            return "backup FAILED: no backup dir"
        pool = ThreadPoolExecutor(max_workers=1)
        try:
            pool.submit(
                run_backup,
                session,
                backup_dir=folder,
                sources=sources,
                log_path=log_path,
            ).result(timeout=BACKUP_TIMEOUT_S)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        return "backup ok (verified)"
    except Exception as exc:
        reason = _public_reason(exc)
        print(f"[Shadow] backup failed: {reason}")
        if notify:
            _notify_backup_failure(session)
        return "backup FAILED: " + reason


def _fmt(value) -> str:
    number = _float(value)
    if number is None:
        return "NULL"
    return f"{number:.2f}"


_QUOTE_HEADER = "SHADOW QUOTE DELAY  (logged only; not a live rule)"
_ASK_AFTER = timedelta(minutes=15)
_ASK_TOLERANCE_S = 5 * 60


def quote_delay_lines(day, *, db_path=None, logs_dir=None) -> list:
    """Recorded R beside the quote-delay estimate. Read only.

    Real-time entry is the contract ask nearest 15 minutes after entry,
    used when that mark is within 5 minutes. Real-time exit is the bid
    stored with the minutes after exit at which it was captured. A bid
    without those minutes is a lack of bid_15. R_rt uses planned_risk.
    est_real R uses the delta-adjusted entry and exit. Nothing here is
    a live rule.
    """
    try:
        session = day if isinstance(day, date) else date.fromisoformat(str(day))
    except ValueError:
        session = date.today()
    try:
        return _quote_delay_lines(session, db_path, logs_dir)
    except Exception as exc:
        return [
            _QUOTE_HEADER,
            f"  SHADOW quote delay: unavailable ({type(exc).__name__})",
        ]


def latest_quote_delay_lines(db_path=None, logs_dir=None) -> list:
    """The latest Chicago session that has a closed trade."""
    try:
        day = _latest_close_day(db_path)
    except Exception as exc:
        return [
            _QUOTE_HEADER,
            f"  SHADOW quote delay: unavailable ({type(exc).__name__})",
        ]
    if day is None:
        return [
            _QUOTE_HEADER,
            "  trades 0  both 0  lack 0",
            "  recorded R n/a  real-time R n/a",
        ]
    lines = quote_delay_lines(day, db_path=db_path, logs_dir=logs_dir)
    return [_QUOTE_HEADER + f"  {day.isoformat()}", *lines[1:]]


def _latest_close_day(db_path):
    conn = _connect_ro(db_path)
    if conn is None or not _has(conn, "trade_history"):
        if conn is not None:
            conn.close()
        return None
    try:
        rows = conn.execute(
            "SELECT closed_at, notes FROM trade_history"
        ).fetchall()
    finally:
        conn.close()
    latest = None
    for closed_at, notes in rows:
        if str(notes or "").strip() == "PAPER_BUY_OPEN":
            continue
        moment = _parse_any(closed_at)
        if moment is None:
            continue
        day = _as_ct(moment).date()
        if latest is None or day > latest:
            latest = day
    return latest


def _quote_delay_lines(day: date, db_path, logs_dir) -> list:
    header = _QUOTE_HEADER
    intro = (
        "  real-time entry is the ask nearest 15 min after entry, within 5 min; "
        "real-time exit is the bid stored with its capture minutes; "
        "R_rt = (exit bid - ask_15) x 100 x qty / planned_risk"
    )
    closes = _closed_rows(db_path, day)
    posted = _posted_trades(day, logs_dir) if closes else []
    used = set()
    both = []
    recorded = []
    lack = 0
    lines = [header, intro]
    for trade in closes:
        stamp = _take_stamp(posted, trade, used)
        ask = _ask_after_entry(db_path, trade)
        bid, minutes = _exit_bid(db_path, trade)
        planned = None if stamp is None else stamp.get("planned_risk")
        r_fill = None if stamp is None else stamp.get("r_fill")
        if r_fill is not None:
            recorded.append(r_fill)
        missing = _delay_lack(ask, bid, planned, stamp)
        r_rt = None
        if missing is None:
            r_rt = (bid - ask) * 100.0 * trade["qty"] / planned
            both.append((r_fill, r_rt))
        else:
            lack += 1
        est = _est_real_r(db_path, trade, planned)
        lines.append(_delay_line(trade, r_fill, r_rt, missing, minutes, est))
    lines.append(
        f"  trades {len(closes)}  both {len(both)}  lack {lack}"
    )
    lines.append(f"  recorded R {_signed(_sum_or_none(recorded))}")
    if both:
        lines.append(
            "  both-price recorded R "
            f"{_signed(sum(item[0] for item in both if item[0] is not None))}  "
            f"real-time R {_signed(sum(item[1] for item in both))}"
        )
    else:
        lines.append("  both-price recorded R n/a  real-time R n/a")
    return lines


def _delay_lack(ask, bid, planned, stamp):
    if stamp is None or planned is None or planned == 0:
        return "recorded R"
    if ask is None:
        return "ask_15"
    if bid is None:
        return "bid_15"
    return None


def _delay_line(trade, r_fill, r_rt, missing, minutes=None, est_real=None) -> str:
    side = "C" if trade["direction"] == "CALL" else "P" if trade["direction"] == "PUT" else "?"
    strike = trade["strike"]
    strike_text = f"{strike:g}" if isinstance(strike, float) else str(strike)
    clock = trade["entry"].astimezone(CT).strftime("%H:%M") if trade.get("entry") else "n/a"
    rt = "n/a" if r_rt is None else _signed(r_rt)
    rec = "n/a" if r_fill is None else _signed(r_fill)
    est = "n/a" if est_real is None else _signed(est_real)
    text = (
        f"  {trade['ticker']} {side} {strike_text} qty {trade['qty']}  "
        f"{clock}  recorded R {rec}  real-time R {rt}"
    )
    if minutes is not None:
        text += f"  exit {minutes:.1f} min"
    text += f"  est_real R {est}"
    if missing:
        text += f"  lack {missing}"
    return text


def _signed(value) -> str:
    if value is None:
        return "n/a"
    return f"{value:+.2f}"


def _sum_or_none(values):
    if not values:
        return None
    return sum(values)


def _closed_rows(db_path, day: date) -> list:
    conn = _connect_ro(db_path)
    if conn is None or not _has(conn, "trade_history"):
        if conn is not None:
            conn.close()
        return []
    try:
        rows = conn.execute(
            """SELECT closed_at, ticker, direction, strike, notes, contract_json
               FROM trade_history"""
        ).fetchall()
    finally:
        conn.close()
    import json
    found = []
    for closed_at, ticker, direction, strike, notes, blob in rows:
        if str(notes or "").strip() == "PAPER_BUY_OPEN":
            continue
        moment = _parse_any(closed_at)
        if moment is None or _as_ct(moment).date() != day:
            continue
        try:
            contract = json.loads(blob or "{}")
        except (TypeError, ValueError):
            contract = {}
        if not isinstance(contract, dict):
            contract = {}
        qty = contract.get("quantity")
        try:
            qty = int(qty)
        except (TypeError, ValueError):
            qty = 0
        entry = _parse_any(contract.get("entry_timestamp") or contract.get("entry_time"))
        side = str(direction or contract.get("direction") or "").upper()
        if side in ("C", "CALL"):
            side = "CALL"
        elif side in ("P", "PUT"):
            side = "PUT"
        found.append({
            "ticker": str(ticker or "").upper(),
            "direction": side,
            "strike": _float(strike if strike is not None else contract.get("strike")),
            "qty": qty,
            "entry": entry,
            "trade_id": contract.get("trade_id"),
            "reason": str(notes or ""),
        })
    found.sort(key=lambda item: item["entry"] or datetime.min.replace(tzinfo=timezone.utc))
    return found


def _posted_trades(day: date, logs_dir) -> list:
    paths = _log_paths(day, logs_dir)
    posted = []
    seen = set()
    for path in paths:
        try:
            handle = open(path, encoding="utf-8", errors="replace")
        except OSError:
            continue
        with handle:
            for line in handle:
                idx = line.find("TRADE|")
                if idx < 0:
                    continue
                parts = line[idx:].strip().split("|")
                if len(parts) < 15 or parts[0] != "TRADE" or parts[2] != day.isoformat():
                    continue
                qty_raw = parts[7][3:] if parts[7].startswith("qty") else parts[7]
                try:
                    qty = int(float(qty_raw))
                except (TypeError, ValueError):
                    continue
                planned = _named_float(parts, "planned_risk")
                r_fill = _named_float(parts, "R_fill")
                identity = (parts[1], parts[3], parts[4], parts[5], qty, parts[8], parts[11])
                if identity in seen:
                    continue
                seen.add(identity)
                posted.append({
                    "ticker": parts[3].upper(),
                    "side": parts[4].upper(),
                    "strike": _float(parts[5]),
                    "qty": qty,
                    "entry_hhmm": parts[8],
                    "planned_risk": planned,
                    "r_fill": r_fill,
                })
    return posted


def _log_paths(day: date, logs_dir) -> list:
    if logs_dir:
        folder = str(logs_dir)
        if not os.path.isdir(folder):
            return []
        names = [
            name for name in os.listdir(folder)
            if name.startswith("bot-") and name.endswith(".log")
        ]
        names.sort()
        return [os.path.join(folder, name) for name in names]
    path = resolve_bot_log(os.path.dirname(os.path.abspath(__file__)), day)
    if path and os.path.isfile(path):
        return [path]
    return []


def _named_float(parts, name: str):
    prefix = name + " "
    for part in parts:
        if part.startswith(prefix):
            return _float(part[len(prefix):])
    return None


def _take_stamp(posted, trade, used):
    entry = trade.get("entry")
    hhmm = entry.astimezone(CT).strftime("%H:%M") if entry is not None else ""
    side = "C" if trade["direction"] == "CALL" else "P" if trade["direction"] == "PUT" else ""
    for index, stamp in enumerate(posted):
        if index in used:
            continue
        if stamp["ticker"] != trade["ticker"] or stamp["side"] != side:
            continue
        if stamp["qty"] != trade["qty"] or stamp["entry_hhmm"] != hhmm:
            continue
        if stamp["strike"] is None or trade["strike"] is None:
            continue
        if abs(stamp["strike"] - trade["strike"]) > 0.001:
            continue
        used.add(index)
        return stamp
    return None


def _ask_after_entry(db_path, trade):
    entry = trade.get("entry")
    trade_id = trade.get("trade_id")
    if entry is None or not trade_id:
        return None
    conn = _connect_ro(db_path)
    if conn is None or not _has(conn, "position_marks"):
        if conn is not None:
            conn.close()
        return None
    try:
        rows = conn.execute(
            "SELECT ts, ask FROM position_marks WHERE trade_id=? AND ask IS NOT NULL",
            (trade_id,),
        ).fetchall()
    finally:
        conn.close()
    target = entry + _ASK_AFTER
    best = None
    for ts, ask in rows:
        moment = _parse_any(ts)
        if moment is None:
            continue
        delta = abs((moment - target).total_seconds())
        if best is None or delta < best[0]:
            best = (delta, _float(ask))
    if best is None or best[0] > _ASK_TOLERANCE_S or best[1] is None:
        return None
    return best[1]


def _exit_bid(db_path, trade):
    """The stored exit bid and the minutes after exit when it was captured.

    A bid without those minutes is not labeled as 15.
    """
    trade_id = trade.get("trade_id")
    if not trade_id:
        return None, None
    conn = _connect_ro(db_path)
    if conn is None or not _has(conn, "shadow_post_exit"):
        if conn is not None:
            conn.close()
        return None, None
    try:
        try:
            row = conn.execute(
                """
                SELECT bid_15, mins_15 FROM shadow_post_exit
                WHERE trade_id=? ORDER BY id
                """,
                (trade_id,),
            ).fetchone()
        except sqlite3.OperationalError:
            return None, None
    finally:
        conn.close()
    if row is None:
        return None, None
    bid = _float(row["bid_15"])
    minutes = _float(row["mins_15"])
    if bid is None or minutes is None:
        return None, None
    return bid, minutes


def _est_real_r(db_path, trade, planned):
    """(est_real exit - est_real entry) x 100 x qty / planned_risk."""
    trade_id = trade.get("trade_id")
    qty = trade.get("qty")
    if not trade_id or planned in (None, 0) or not qty:
        return None
    conn = _connect_ro(db_path)
    if conn is None:
        return None
    try:
        try:
            entry = None
            exit_px = None
            if _has(conn, "shadow_entry_detail"):
                row = conn.execute(
                    """
                    SELECT est_real_price FROM shadow_entry_detail
                    WHERE trade_id=? AND est_real_price IS NOT NULL
                    ORDER BY id DESC LIMIT 1
                    """,
                    (trade_id,),
                ).fetchone()
                if row is not None:
                    entry = _float(row["est_real_price"])
            if _has(conn, "shadow_exit_detail"):
                row = conn.execute(
                    """
                    SELECT est_real_price FROM shadow_exit_detail
                    WHERE trade_id=? AND est_real_price IS NOT NULL
                    ORDER BY id DESC LIMIT 1
                    """,
                    (trade_id,),
                ).fetchone()
                if row is not None:
                    exit_px = _float(row["est_real_price"])
        except sqlite3.OperationalError:
            return None
    finally:
        conn.close()
    if entry is None or exit_px is None:
        return None
    return (exit_px - entry) * 100.0 * qty / planned


def _parse_any(text):
    if not text:
        return None
    raw = str(text).strip().replace("Z", "+00:00")
    try:
        moment = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment


def weekly_lines(db_path=None, now=None) -> list:
    """C, D, and E for the Chicago week. Read only. Marked SHADOW."""
    try:
        lines = _weekly(db_path, now)
    except Exception as exc:
        print(f"[Shadow] tape week failed: {type(exc).__name__}")
        lines = [
            "SHADOW POST-EXIT  (logged only; not a live rule)",
            f"  SHADOW tape: unavailable ({type(exc).__name__})",
        ]
    try:
        import shadow_universe
        lines.extend(shadow_universe.weekly_lines(db_path, now))
    except Exception as exc:
        print(f"[ShadowTicker] week failed: {type(exc).__name__}")
        lines.extend([
            "SHADOW TICKERS  (logged only; not a live rule)",
            f"  SHADOW tickers: unavailable ({type(exc).__name__})",
        ])
    return lines


def _weekly(db_path, now) -> list:
    import shadow_news
    moment = _moment(now)
    conn = _connect_ro(db_path)
    header_c = "SHADOW POST-EXIT  (logged only; not a live rule)"
    header_d = "SHADOW BLOCKED  (logged only; not a live rule)"
    header_e = "SHADOW QUOTE QUALITY  (logged only; not a live rule)"
    if conn is None:
        missing = "  not on this disk yet."
        return [header_c, missing, header_d, missing, header_e, missing]
    try:
        if not (_has(conn, "shadow_post_exit") or _has(conn, "shadow_blocked") or _has(conn, "shadow_entry_detail")):
            missing = "  not on this disk yet."
            return [header_c, missing, header_d, missing, header_e, missing]
        start, end = shadow_news.chicago_week(moment)
        start_day = start.date().isoformat()
        end_day = end.date().isoformat()

        def _rows(table: str):
            if not _has(conn, table):
                return []
            return conn.execute(
                f"SELECT * FROM {table} WHERE session_date>=? AND session_date<?",
                (start_day, end_day),
            ).fetchall()

        post = _rows("shadow_post_exit")
        ranges = []
        filled = {"15": 0, "30": 0, "60": 0, "1445": 0}
        for row in post:
            for slot in filled:
                if _float(row[f"mid_{slot}"]) is not None:
                    filled[slot] += 1
            hi = _float(row["max_mid"])
            lo = _float(row["min_mid"])
            if hi is not None and lo is not None:
                ranges.append(hi - lo)
        blocked = _rows("shadow_blocked")
        later = 0
        asks = []
        if blocked and _has(conn, "shadow_blocked_marks"):
            ids = [row["id"] for row in blocked]
            marks = {
                row["blocked_id"]
                for row in conn.execute(
                    f"""
                    SELECT blocked_id, mid FROM shadow_blocked_marks
                    WHERE blocked_id IN ({",".join("?" for _ in ids)})
                      AND mid IS NOT NULL
                    """,
                    ids,
                )
            } if ids else set()
            later = sum(1 for row in blocked if row["id"] in marks)
        for row in blocked:
            ask = _float(row["ask"])
            if ask is not None:
                asks.append(ask)
        entries = _rows("shadow_entry_detail")
        exits = _rows("shadow_exit_detail")
        entry_spreads = [_float(row["spread_pct"]) for row in entries]
        exit_spreads = [_float(row["spread_pct"]) for row in exits]
        entry_spreads = [item for item in entry_spreads if item is not None]
        exit_spreads = [item for item in exit_spreads if item is not None]

        def _mean(values):
            if not values:
                return None
            return sum(values) / len(values)

        return [
            header_c,
            f"  closes tracked: {len(post)}",
            f"  +15 filled: {filled['15']}  +30 filled: {filled['30']}  "
            f"+60 filled: {filled['60']}  14:45 filled: {filled['1445']}",
            f"  mean mid range: {_fmt(_mean(ranges))}",
            header_d,
            f"  candidates: {len(blocked)}",
            f"  with a later quote: {later}",
            f"  mean ask at the block: {_fmt(_mean(asks))}",
            header_e,
            f"  entry quotes: {len(entries)}  exit quotes: {len(exits)}",
            f"  mean entry spread %: {_fmt(_mean(entry_spreads))}",
            f"  mean exit spread %: {_fmt(_mean(exit_spreads))}",
        ]
    finally:
        conn.close()
