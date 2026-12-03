"""Shadow names AMD, XLF, TLT, and SPCX.

They are not in the traded universe and the executor never sees them.
Scoring, the gate, strike selection, and the exit decision are the live
functions, called on a separate gate. A missing number stays NULL. A
failure is logged and swallowed.

Yahoo budget, one call per name per full scan, inside the 200 cap:
  A quiet day fetches all four on every full scan, plus one earnings
  lookup for AMD and one for SPCX: 56 + 2 + 13 x 4 = 110.
  The 14 calls left beside a full book (186) fetch AMD and XLF on every
  other scan. SPCX is dropped first, then TLT. 186 + 14 = 200.
  Earnings lookups are skipped when taking them would drop a name.
  An open hypothetical is one more call on an exit pass. The cap stops it.
  A live 429 or crumb error pauses these calls with the rest of shadow Yahoo.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

import shadow_tape

TICKERS = ("AMD", "XLF", "TLT", "SPCX")
DROP_ORDER = ("SPCX", "TLT")
EARNINGS_NAMES = ("AMD", "SPCX")
PAIRS = (
    ("AMD", "NVDA", "same"),
    ("SPCX", "TSLA", "same"),
    ("XLF", "SPY", "same"),
    ("TLT", "SPY", "opposite"),
)
SCANS_PER_DAY = 13
CALLS_PER_NAME = 1
EARNINGS_CALLS = len(EARNINGS_NAMES)
PREMIUM_CAP = 7.50
QUIET_TOTAL = 110
FULL_TOTAL = 200

_gate = None


def _under_test() -> bool:
    return shadow_tape._under_test()


def _norm(direction) -> str | None:
    text = str(direction or "").upper()
    if text.startswith("C") or text == "LONG" or text == "BULL":
        return "CALL"
    if text.startswith("P") or text == "SHORT" or text == "BEAR":
        return "PUT"
    return None


def _even_left(scan_index: int, scans: int = SCANS_PER_DAY) -> int:
    first = scan_index if scan_index % 2 == 0 else scan_index + 1
    if first >= scans:
        return 0
    return ((scans - 1 - first) // 2) + 1


def names_this_scan(scan_index: int, room: int, scans: int = SCANS_PER_DAY) -> tuple:
    """Names to fetch on this 0-based full scan. Room is calls still free."""
    if scan_index < 0 or scan_index >= scans or room < CALLS_PER_NAME:
        return ()
    names = list(TICKERS)
    scans_left = scans - scan_index
    if scans_left * len(names) * CALLS_PER_NAME <= room:
        return tuple(names)
    if scan_index % 2 == 1:
        return ()
    left = _even_left(scan_index, scans)
    if left <= 0:
        return ()
    for drop in DROP_ORDER:
        if left * len(names) * CALLS_PER_NAME <= room:
            return tuple(names)
        names = [name for name in names if name != drop]
    while names and left * len(names) * CALLS_PER_NAME > room:
        names.pop()
    return tuple(names)


def _take_earnings(scan_index: int, room: int) -> bool:
    """True when the two lookups do not change which names this scan fetches."""
    if room < EARNINGS_CALLS:
        return False
    before = names_this_scan(scan_index, room)
    after = names_this_scan(scan_index, room - EARNINGS_CALLS)
    return before == after


def forecast(start_room: int) -> int:
    """Calls spent on earnings lookups and name fetches from a starting room."""
    room = int(start_room)
    spent = 0
    earnings = False
    for index in range(SCANS_PER_DAY):
        if not earnings and _take_earnings(index, room):
            room -= EARNINGS_CALLS
            spent += EARNINGS_CALLS
            earnings = True
        names = names_this_scan(index, room)
        cost = len(names) * CALLS_PER_NAME
        room -= cost
        spent += cost
    return spent


def reset_for_tests() -> None:
    global _gate
    _gate = None


def _gate_for(injected):
    global _gate
    if injected is not None:
        return injected
    if _gate is None:
        import signal_gate
        _gate = signal_gate.SignalGate(signal_gate.gate_config_from_env())
    return _gate


def _ensure(conn) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS shadow_ticker_pass (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_date TEXT NOT NULL,
            scanned_at TEXT NOT NULL,
            scan_index INTEGER NOT NULL,
            names TEXT
        );
        CREATE TABLE IF NOT EXISTS shadow_ticker_score (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_date TEXT NOT NULL,
            scanned_at TEXT NOT NULL,
            ticker TEXT NOT NULL,
            score REAL,
            direction TEXT,
            action_flag TEXT,
            t_score REAL,
            s_score REAL,
            pillars TEXT,
            gate_reason TEXT,
            admitted INTEGER,
            UNIQUE(session_date, scanned_at, ticker)
        );
        CREATE TABLE IF NOT EXISTS shadow_earnings_shadow (
            ticker TEXT PRIMARY KEY,
            print_date TEXT,
            status TEXT,
            session_date TEXT
        );
        CREATE TABLE IF NOT EXISTS shadow_hypothetical (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_date TEXT NOT NULL,
            trade_id TEXT NOT NULL UNIQUE,
            ticker TEXT NOT NULL,
            direction TEXT,
            strike REAL,
            expiration TEXT,
            qty INTEGER,
            entry_at TEXT,
            entry_ask REAL,
            entry_mid REAL,
            stop_loss REAL,
            take_profit REAL,
            premium_over_cap INTEGER,
            score REAL,
            gate_reason TEXT,
            bid REAL,
            ask REAL,
            spread_pct REAL,
            quote_age_s REAL,
            iv REAL,
            volume REAL,
            open_interest REAL,
            spot REAL,
            est_real_price REAL,
            delta REAL,
            gamma REAL,
            theta REAL,
            vega REAL,
            rate REAL,
            rate_source TEXT,
            rs_pct REAL,
            rs_matches INTEGER,
            exit_at TEXT,
            exit_bid REAL,
            exit_reason TEXT,
            exit_spot REAL,
            exit_est_real REAL,
            exit_delta REAL,
            exit_quote_age_s REAL,
            status TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS shadow_hyp_mark (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trade_id TEXT NOT NULL,
            marked_at TEXT NOT NULL,
            spot REAL,
            bid REAL,
            mid REAL,
            ask REAL,
            UNIQUE(trade_id, marked_at)
        );
        CREATE TABLE IF NOT EXISTS shadow_overlap (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_date TEXT NOT NULL,
            scanned_at TEXT NOT NULL,
            pair TEXT NOT NULL,
            left_dir TEXT,
            right_dir TEXT,
            kind TEXT NOT NULL,
            matched INTEGER,
            UNIQUE(session_date, scanned_at, pair)
        );
        """
    )


def _print_date(conn, ticker: str):
    row = conn.execute(
        "SELECT print_date FROM shadow_earnings_shadow WHERE ticker=?",
        (ticker,),
    ).fetchone()
    if row is None or not row["print_date"]:
        return None
    import earnings_blackout
    return earnings_blackout.parse_print_date(row["print_date"])


def _blackout(ticker: str, when, print_on) -> bool:
    if print_on is None:
        return False
    import earnings_blackout
    start, end = earnings_blackout.blackout_window(print_on)
    return start <= earnings_blackout.session_date_for(when) <= end


def _spans_print(trade: dict, print_on, sess) -> bool:
    if print_on is None:
        return False
    try:
        import config
        if not bool(getattr(config, "EARNINGS_FLATTEN_SPANNING", True)):
            return False
    except Exception:
        return False
    import earnings_blackout
    start, end = earnings_blackout.blackout_window(print_on)
    if not (start <= sess <= end):
        return False
    exp = earnings_blackout.parse_print_date(trade.get("expiration"))
    if exp is None:
        return False
    return exp >= print_on


def _ensure_earnings(conn, session: str, now, room: int, scan_index: int, fetch) -> int:
    """Fetch AMD and SPCX once a day. Returns calls spent."""
    pending = []
    for ticker in EARNINGS_NAMES:
        row = conn.execute(
            "SELECT session_date, print_date, status FROM shadow_earnings_shadow WHERE ticker=?",
            (ticker,),
        ).fetchone()
        if row is not None and row["session_date"] == session:
            continue
        pending.append(ticker)
    if not pending:
        return 0
    if not _take_earnings(scan_index, room):
        return 0
    spent = 0
    for ticker in pending:
        if _paused():
            print("[ShadowTicker] earnings skipped: yahoo paused")
            break
        if shadow_tape._room(conn, session) < 1:
            break
        shadow_tape._spend(conn, session)
        spent += 1
        status = "failed"
        print_on = None
        try:
            got = fetch(ticker) if fetch is not None else _fetch_earnings(ticker)
            if got is not None:
                print_on = got
                status = "ok"
            else:
                status = "no_date"
        except Exception as exc:
            print(f"[ShadowTicker] earnings {ticker} failed: {type(exc).__name__}")
            status = "failed"
        previous = conn.execute(
            "SELECT print_date FROM shadow_earnings_shadow WHERE ticker=?",
            (ticker,),
        ).fetchone()
        kept = previous["print_date"] if previous is not None else None
        if status == "ok" and print_on is not None:
            kept = print_on.isoformat() if hasattr(print_on, "isoformat") else str(print_on)
        elif status == "no_date" and kept is None:
            kept = None
        conn.execute(
            """
            INSERT INTO shadow_earnings_shadow (ticker, print_date, status, session_date)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(ticker) DO UPDATE SET
                print_date=excluded.print_date,
                status=excluded.status,
                session_date=excluded.session_date
            """,
            (ticker, kept, status, session),
        )
    return spent


def _fetch_earnings(ticker: str):
    import yf_client
    from earnings_blackout import parse_print_date
    from earnings_calendar_scraper import _dates_from_calendar
    with yf_client.ticker_scope():
        stock = yf_client.ticker(ticker)
        status, dates = _dates_from_calendar(stock.calendar)
    if status != "ok" or not dates:
        return None
    return parse_print_date(dates[0])


def _paused() -> bool:
    try:
        import yf_client
        return bool(yf_client.shadow_yahoo_paused())
    except Exception:
        return False


def _default_fetch(ticker: str):
    """Chain, pivot, ATR, and drift through the live loaders. One ledger call."""
    import json as _json
    import yf_client
    from data_engineer import _fetch_options_data
    with yf_client.ticker_scope():
        raw = _fetch_options_data(ticker, note_session=False)
        options = _json.loads(raw) if isinstance(raw, str) else raw
        import ticker_desk
        pivot = ticker_desk.fetch_pivot_data(ticker)
        atr_abs, atr_pct = _atr(ticker)
        drift = ticker_desk.session_drift_pct(ticker)
        bars = _bars_from_cache(ticker)
    if not isinstance(options, dict):
        return None
    spot = options.get("current_price")
    try:
        spot = float(spot)
    except (TypeError, ValueError):
        spot = None
    return {
        "options_dict": options,
        "pivot_data": pivot if isinstance(pivot, dict) else {},
        "atr_abs": atr_abs,
        "atr_pct": atr_pct,
        "drift_pct": drift,
        "spot": spot,
        "bars": bars,
    }


def _atr(ticker: str):
    import yf_client
    import strike_selector
    hist = yf_client.ticker(ticker).history(period="1mo")
    return strike_selector.compute_atr(hist)


def _bars_from_cache(ticker: str):
    """1-minute bars already pulled for drift. No second Yahoo call."""
    try:
        import ticker_desk
        hist = ticker_desk._INTRADAY_1M
    except Exception:
        return None
    frame = None
    name = str(ticker).upper()
    for key, value in list(hist.items()):
        if isinstance(key, tuple) and key and key[0] == name:
            frame = value
    if frame is None or getattr(frame, "empty", True):
        return None
    bars = []
    try:
        for stamp, row in frame.iterrows():
            close = row["Close"] if "Close" in row else None
            bars.append({"datetime": stamp.to_pydatetime(), "close": close})
    except Exception:
        return None
    return bars


def _score_name(ticker, bundle, futures_pct, score):
    if score is not None:
        return score(ticker, bundle)
    import scoring_engine
    from master_bot import NEWS_PARITY_TEXT
    macro = "Neutral macroeconomic backdrop. No critical tailwinds or bottlenecks detected."
    try:
        from midday_delta import macro_vector_local
        macro = macro_vector_local(ticker)
    except Exception as exc:
        print(f"[ShadowTicker] macro {ticker} failed: {type(exc).__name__}")
    return scoring_engine.score_ticker(
        ticker,
        bundle.get("options_dict") or {},
        bundle.get("pivot_data") or {},
        NEWS_PARITY_TEXT,
        macro_vector=macro,
        futures_pct=futures_pct,
        atr_pct=bundle.get("atr_pct"),
        atr_abs=bundle.get("atr_abs"),
        drift_pct=bundle.get("drift_pct"),
    )


def _live_direction(scored, ticker: str):
    ctx = (scored or {}).get(ticker)
    if not isinstance(ctx, dict):
        return None
    card = ctx.get("card")
    flag = None
    if card is not None:
        flag = getattr(card, "action_flag", None)
    if flag is None:
        flag = ctx.get("action_flag")
    if str(flag or "").upper() != "EXECUTE":
        return None
    return _norm(ctx.get("direction"))


def _overlap(conn, session: str, scanned_at: str, scored, shadow_dirs: dict) -> None:
    for left, right, kind in PAIRS:
        left_dir = shadow_dirs.get(left)
        right_dir = _live_direction(scored, right)
        if left_dir is None or right_dir is None:
            continue
        same = left_dir == right_dir
        matched = 1 if (same if kind == "same" else not same) else 0
        conn.execute(
            """
            INSERT INTO shadow_overlap (
                session_date, scanned_at, pair, left_dir, right_dir, kind, matched
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_date, scanned_at, pair) DO UPDATE SET
                left_dir=excluded.left_dir,
                right_dir=excluded.right_dir,
                matched=excluded.matched
            """,
            (session, scanned_at, f"{left}/{right}", left_dir, right_dir, kind, matched),
        )


def _premium_flag(ask):
    number = shadow_tape._positive(ask)
    if number is None:
        return None
    return 1 if number > PREMIUM_CAP else 0


def _record_open(conn, session, now, ticker, card, contract, bundle, reason, qty) -> None:
    moment = shadow_tape._moment(now)
    options = bundle.get("options_dict") or {}
    quote = shadow_tape.chain_row(options, contract)
    quality = shadow_tape.quote_from_row(quote, moment)
    parts = shadow_tape.components_from_card(card)
    ask = quality.get("ask")
    if ask is None:
        ask = shadow_tape._positive(contract.get("ask"))
    spot = bundle.get("spot")
    if spot is None and isinstance(options, dict):
        spot = options.get("current_price")
    try:
        marks = shadow_tape._entry_marks(
            conn,
            moment,
            ticker=ticker,
            direction=contract.get("direction"),
            quote=quote,
            quality=quality,
            contract=contract,
            spot=spot,
            bars=bundle.get("bars") if bundle.get("bars") is not None else [],
            ticker_open=None,
            spy_move_pct=None,
            rate=None,
            rate_source=None,
        )
    except Exception as exc:
        print(f"[ShadowTicker] entry marks failed: {type(exc).__name__}")
        marks = {}
    trade_id = f"shadow-{session}-{ticker}-{shadow_tape._utc_iso(moment)}"
    score = getattr(card, "total_score", None)
    conn.execute(
        """
        INSERT INTO shadow_hypothetical (
            session_date, trade_id, ticker, direction, strike, expiration, qty,
            entry_at, entry_ask, entry_mid, stop_loss, take_profit, premium_over_cap,
            score, gate_reason, bid, ask, spread_pct, quote_age_s, iv, volume,
            open_interest, spot, est_real_price, delta, gamma, theta, vega, rate,
            rate_source, rs_pct, rs_matches, status
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open')
        """,
        (
            session, trade_id, ticker, contract.get("direction"),
            contract.get("strike"), contract.get("expiration"), qty,
            shadow_tape._utc_iso(moment), ask, contract.get("entry_premium"),
            contract.get("stop_loss"), contract.get("take_profit"),
            _premium_flag(ask), score, reason,
            quality.get("bid"), ask, quality.get("spread_pct"), quality.get("quote_age_s"),
            quality.get("iv"), quality.get("volume"), quality.get("open_interest"),
            marks.get("spot"), marks.get("est_real_price"), marks.get("delta"),
            marks.get("gamma"), marks.get("theta"), marks.get("vega"),
            marks.get("rate"), marks.get("rate_source"), marks.get("rs_pct"),
            marks.get("rs_matches"),
        ),
    )


def _open_rows(conn, session: str):
    return conn.execute(
        """
        SELECT * FROM shadow_hypothetical
        WHERE session_date=? AND status='open'
        """,
        (session,),
    ).fetchall()


def _trade_dict(row) -> dict:
    return {
        "ticker": row["ticker"],
        "direction": row["direction"],
        "strike": row["strike"],
        "expiration": row["expiration"],
        "entry_premium": row["entry_mid"] if row["entry_mid"] is not None else row["entry_ask"],
        "entry_ask": row["entry_ask"],
        "stop_loss": row["stop_loss"],
        "take_profit": row["take_profit"],
        "option_contract": {
            "strike": row["strike"],
            "expiration": row["expiration"],
            "direction": row["direction"],
        },
    }


def _mark_from_bundle(conn, row, bundle, moment, gate) -> None:
    """Exit check using the chain this scan already fetched. No extra call."""
    options = bundle.get("options_dict") if isinstance(bundle, dict) else None
    quote = None
    if isinstance(options, dict):
        trade = {
            "ticker": row["ticker"],
            "direction": row["direction"],
            "strike": row["strike"],
            "expiration": row["expiration"],
        }
        looked = {}
        try:
            import position_exits
            looked = position_exits.lookup_option_mark(trade, options) or {}
        except Exception as exc:
            print(f"[ShadowTicker] mark {row['ticker']} failed: {type(exc).__name__}")
        raw = shadow_tape.chain_row(options, trade) or {}
        if isinstance(raw, dict):
            quote = dict(raw)
            if looked.get("spot") is not None:
                quote["spot"] = looked.get("spot")
            if looked.get("bid") is not None:
                quote["bid"] = looked.get("bid")
            if looked.get("ask") is not None:
                quote["ask"] = looked.get("ask")
    _apply_quote(conn, row, moment, options if isinstance(options, dict) else None, quote, gate)


def _apply_quote(conn, row, moment, options, quote, gate) -> None:
    import position_exits
    scanned_at = shadow_tape._utc_iso(moment)
    try:
        do_eod = bool(position_exits.is_eod_flatten_window(shadow_tape._as_ct(moment)))
    except Exception:
        do_eod = False
    try:
        import earnings_blackout
        sess = earnings_blackout.session_date_for(moment)
    except Exception:
        sess = shadow_tape._as_ct(moment).date()
    bid = ask = mid = spot = None
    if isinstance(quote, dict):
        bid = shadow_tape._positive(quote.get("bid"))
        ask = shadow_tape._positive(quote.get("ask"))
        mid = quote.get("mid")
        if mid is None and bid is not None and ask is not None:
            mid = (bid + ask) / 2.0
        spot = shadow_tape._positive(quote.get("spot"))
    if isinstance(options, dict) and spot is None:
        spot = shadow_tape._positive(options.get("current_price"))
    conn.execute(
        """
        INSERT INTO shadow_hyp_mark (trade_id, marked_at, spot, bid, mid, ask)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(trade_id, marked_at) DO NOTHING
        """,
        (row["trade_id"], scanned_at, spot, bid, mid, ask),
    )
    trade = _trade_dict(row)
    reason = None
    if do_eod:
        reason = "EOD_FLATTEN"
    elif _spans_print(trade, _print_date(conn, row["ticker"]), sess):
        reason = "EARNINGS_FLATTEN"
    else:
        try:
            reason, _price = position_exits.evaluate_exit_reason_for_mark(
                trade,
                mid,
                sess=sess,
                now=shadow_tape._as_ct(moment),
                do_eod=False,
            )
        except Exception as exc:
            print(f"[ShadowTicker] exit {row['ticker']} failed: {type(exc).__name__}")
            reason = None
    if reason is None:
        return
    if reason not in ("EOD_FLATTEN", "EARNINGS_FLATTEN") and bid is None:
        return
    _close_row(conn, row, moment, reason, bid, spot, quote if isinstance(quote, dict) else None, options)
    if gate is not None:
        try:
            gate.on_close(row["ticker"], moment)
        except Exception as exc:
            print(f"[ShadowTicker] gate close {row['ticker']} failed: {type(exc).__name__}")


def _mark_open(conn, session: str, now, fetch_quote, gate) -> None:
    rows = _open_rows(conn, session)
    if not rows:
        return
    import position_exits
    moment = shadow_tape._moment(now)
    scanned_at = shadow_tape._utc_iso(moment)
    try:
        do_eod = bool(position_exits.is_eod_flatten_window(shadow_tape._as_ct(moment)))
    except Exception:
        do_eod = False
    try:
        import earnings_blackout
        sess = earnings_blackout.session_date_for(moment)
    except Exception:
        sess = shadow_tape._as_ct(moment).date()
    closed = []
    for row in rows:
        quote = None
        options = None
        if fetch_quote is None and _under_test():
            got = None
        elif not _paused() and shadow_tape._room(conn, session) >= 1:
            shadow_tape._spend(conn, session)
            try:
                got = fetch_quote(row) if fetch_quote is not None else _fetch_mark(row)
                if isinstance(got, tuple):
                    options, quote = got
                else:
                    quote = got
            except Exception as exc:
                print(f"[ShadowTicker] mark {row['ticker']} failed: {type(exc).__name__}")
                quote = None
        elif _paused():
            print("[ShadowTicker] mark skipped: yahoo paused")
        _apply_quote(conn, row, moment, options if isinstance(options, dict) else None, quote, gate)


def _close_row(conn, row, moment, reason, bid, spot, quote, options) -> None:
    quality = shadow_tape.quote_from_row(quote, moment) if isinstance(quote, dict) else {}
    marks = {}
    try:
        trade = _trade_dict(row)
        marks = shadow_tape._exit_marks(
            conn,
            trade,
            quote or {},
            quality,
            options if isinstance(options, dict) else {"current_price": spot},
            moment,
        )
    except Exception as exc:
        print(f"[ShadowTicker] exit marks failed: {type(exc).__name__}")
        marks = {"spot": spot}
    conn.execute(
        """
        UPDATE shadow_hypothetical
        SET status='closed', exit_at=?, exit_bid=?, exit_reason=?,
            exit_spot=?, exit_est_real=?, exit_delta=?, exit_quote_age_s=?
        WHERE trade_id=?
        """,
        (
            shadow_tape._utc_iso(moment),
            bid,
            reason,
            marks.get("spot", spot),
            marks.get("est_real_price"),
            marks.get("delta"),
            quality.get("quote_age_s"),
            row["trade_id"],
        ),
    )


def _fetch_mark(row):
    import json as _json
    import yf_client
    from data_engineer import _fetch_contract_quote
    import position_exits
    with yf_client.ticker_scope():
        raw = _fetch_contract_quote(
            row["ticker"], row["expiration"], row["strike"], row["direction"] or "CALL",
        )
    body = _json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(body, dict) or body.get("error"):
        return body if isinstance(body, dict) else None, None
    trade = {
        "ticker": row["ticker"],
        "direction": row["direction"],
        "strike": row["strike"],
        "expiration": row["expiration"],
    }
    looked = position_exits.lookup_option_mark(trade, body)
    quote = shadow_tape.chain_row(body, trade) or {}
    if isinstance(quote, dict):
        quote = dict(quote)
        quote["spot"] = looked.get("spot")
        if looked.get("bid") is not None:
            quote["bid"] = looked.get("bid")
        if looked.get("ask") is not None:
            quote["ask"] = looked.get("ask")
    return body, quote


def on_exit_pass(now, *, db_path=None, fetch_quote=None, gate=None) -> None:
    """Mark open hypotheticals. Fail-open. Does not touch the live book."""
    if db_path is None and fetch_quote is None and _under_test():
        return
    try:
        _exit_work(now, db_path, fetch_quote, gate)
    except Exception as exc:
        print(f"[ShadowTicker] exit pass failed: {type(exc).__name__}")


def _exit_work(now, db_path, fetch_quote, gate) -> None:
    shadow_tape.ensure_schema(db_path)
    conn = shadow_tape._connect(db_path)
    try:
        _ensure(conn)
        moment = shadow_tape._moment(now)
        session = shadow_tape._session_date(moment)
        _mark_open(conn, session, moment, fetch_quote, _gate_for(gate) if gate is not False else None)
        conn.commit()
    finally:
        conn.close()


def on_full_scan(
    now,
    *,
    scored=None,
    decisions=None,
    futures_pct=None,
    db_path=None,
    fetch_name=None,
    fetch_earnings=None,
    select=None,
    score=None,
    size=None,
    gate=None,
) -> None:
    """Score the shadow names on one full scan. The live gate is not called."""
    _ = decisions
    if db_path is None and fetch_name is None and score is None and _under_test():
        return
    try:
        _scan_work(
            now, scored, futures_pct, db_path, fetch_name, fetch_earnings,
            select, score, size, gate,
        )
    except Exception as exc:
        print(f"[ShadowTicker] scan failed: {type(exc).__name__}")


def _scan_work(
    now, scored, futures_pct, db_path, fetch_name, fetch_earnings,
    select, score, size, gate,
) -> None:
    shadow_tape.ensure_schema(db_path)
    conn = shadow_tape._connect(db_path)
    try:
        _ensure(conn)
        moment = shadow_tape._moment(now)
        session = shadow_tape._session_date(moment)
        scanned_at = shadow_tape._utc_iso(moment)
        done = conn.execute(
            "SELECT COUNT(*) FROM shadow_ticker_pass WHERE session_date=?",
            (session,),
        ).fetchone()[0]
        scan_index = int(done or 0)
        room = shadow_tape._room(conn, session)
        if fetch_earnings is not False:
            _ensure_earnings(
                conn, session, moment, room, scan_index,
                None if fetch_earnings is None else fetch_earnings,
            )
            room = shadow_tape._room(conn, session)
        names = names_this_scan(scan_index, room)
        conn.execute(
            """
            INSERT INTO shadow_ticker_pass (session_date, scanned_at, scan_index, names)
            VALUES (?, ?, ?, ?)
            """,
            (session, scanned_at, scan_index, ",".join(names)),
        )
        book = _gate_for(gate)
        closed_now = {
            row["ticker"]
            for row in conn.execute(
                """
                SELECT ticker FROM shadow_hypothetical
                WHERE session_date=? AND status='closed' AND exit_at=?
                """,
                (session, scanned_at),
            )
        }
        shadow_dirs = {}
        observations = []
        bundles = {}
        cards = {}
        import signal_gate
        for ticker in names:
            bundle = None
            if _paused():
                print(f"[ShadowTicker] {ticker} skipped: yahoo paused")
            elif shadow_tape._room(conn, session) < 1:
                print(f"[ShadowTicker] {ticker} skipped: daily cap")
            else:
                shadow_tape._spend(conn, session)
                try:
                    bundle = fetch_name(ticker) if fetch_name is not None else _default_fetch(ticker)
                except Exception as exc:
                    print(f"[ShadowTicker] {ticker} fetch failed: {type(exc).__name__}")
                    bundle = None
            if not bundle:
                _store_score(conn, session, scanned_at, ticker, None, None, None, None, None, None, "not_fetched", 0)
                continue
            bundles[ticker] = bundle
            try:
                card = _score_name(ticker, bundle, futures_pct, score)
            except Exception as exc:
                print(f"[ShadowTicker] {ticker} score failed: {type(exc).__name__}")
                card = None
            if card is None:
                _store_score(conn, session, scanned_at, ticker, None, None, None, None, None, None, "score_failed", 0)
                continue
            cards[ticker] = card
            parts = shadow_tape.components_from_card(card)
            direction = None
            flag = str(getattr(card, "action_flag", "") or "").upper()
            if flag == "EXECUTE":
                try:
                    import strike_selector
                    direction = _norm(strike_selector.infer_direction(bundle.get("pivot_data") or {}))
                except Exception as exc:
                    print(f"[ShadowTicker] {ticker} direction failed: {type(exc).__name__}")
                    direction = None
            if direction:
                shadow_dirs[ticker] = direction
            block = getattr(card, "block_reason", None)
            try:
                if _blackout(ticker, moment, _print_date(conn, ticker)):
                    block = "earnings_blackout"
            except Exception as exc:
                print(f"[ShadowTicker] {ticker} blackout failed: {type(exc).__name__}")
                block = "blackout_check_failed"
            print(
                f"[ShadowTicker] {ticker} "
                f"T={parts.get('t_score')} S={parts.get('s_score')} "
                f"score={getattr(card, 'total_score', None)} "
                f"{flag or 'PASS'}"
                + (f" {direction}" if direction else "")
                + (f" ({block})" if block else "")
            )
            _store_score(
                conn, session, scanned_at, ticker,
                getattr(card, "total_score", None), direction, flag or None,
                parts.get("t_score"), parts.get("s_score"), parts, block, 0,
            )
            open_row = conn.execute(
                """
                SELECT * FROM shadow_hypothetical
                WHERE session_date=? AND status='open' AND ticker=?
                """,
                (session, ticker),
            ).fetchone()
            if open_row is not None:
                _mark_from_bundle(conn, open_row, bundle, moment, book)
            observations.append(signal_gate.Observation(
                ticker=ticker,
                score=float(getattr(card, "total_score", 0) or 0),
                direction=direction,
                action_flag=flag or "PASS",
                block_reason=block,
            ))
        try:
            open_names = [row["ticker"] for row in _open_rows(conn, session)]
            book.sync_open_from_book(open_names)
        except Exception as exc:
            print(f"[ShadowTicker] gate sync failed: {type(exc).__name__}")
        closed_now = {
            row["ticker"]
            for row in conn.execute(
                """
                SELECT ticker FROM shadow_hypothetical
                WHERE session_date=? AND status='closed' AND exit_at=?
                """,
                (session, scanned_at),
            )
        }
        if observations:
            try:
                decisions_out = book.process_scan(observations, moment, closed_this_scan=closed_now)
            except Exception as exc:
                print(f"[ShadowTicker] gate failed: {type(exc).__name__}")
                decisions_out = []
            for decision in decisions_out:
                ticker = decision.ticker
                conn.execute(
                    """
                    UPDATE shadow_ticker_score
                    SET gate_reason=?, admitted=?
                    WHERE session_date=? AND scanned_at=? AND ticker=?
                    """,
                    (
                        decision.reason,
                        1 if decision.admit else 0,
                        session, scanned_at, ticker,
                    ),
                )
                if not decision.admit:
                    print(f"[ShadowTicker] {ticker} gate {decision.reason}")
                    continue
                bundle = bundles.get(ticker) or {}
                card = cards.get(ticker)
                try:
                    contract = _select_contract(select, bundle, ticker)
                except Exception as exc:
                    print(f"[ShadowTicker] {ticker} strike failed: {type(exc).__name__}")
                    contract = {"error": type(exc).__name__}
                if not isinstance(contract, dict) or contract.get("error"):
                    try:
                        book.rollback_admit(ticker)
                    except Exception:
                        pass
                    print(f"[ShadowTicker] {ticker} strike rejected")
                    continue
                mid = contract.get("entry_premium")
                try:
                    qty = _qty(size, mid, contract.get("stop_loss"))
                except Exception as exc:
                    print(f"[ShadowTicker] {ticker} size failed: {type(exc).__name__}")
                    qty = 0
                if qty < 1:
                    try:
                        book.rollback_admit(ticker)
                    except Exception:
                        pass
                    print(f"[ShadowTicker] {ticker} size 0")
                    continue
                try:
                    _record_open(conn, session, moment, ticker, card, contract, bundle, decision.reason, qty)
                    flag = _premium_flag(contract.get("ask"))
                    print(
                        f"[ShadowTicker] {ticker} hypothetical "
                        f"{contract.get('direction')} {contract.get('strike')} "
                        f"{contract.get('expiration')} ask={contract.get('ask')} "
                        f"stop={contract.get('stop_loss')} target={contract.get('take_profit')} "
                        f"premium_over_cap={flag}"
                    )
                except Exception as exc:
                    print(f"[ShadowTicker] {ticker} record failed: {type(exc).__name__}")
                    try:
                        book.rollback_admit(ticker)
                    except Exception:
                        pass
        _overlap(conn, session, scanned_at, scored, shadow_dirs)
        conn.commit()
    finally:
        conn.close()


def _select_contract(select, bundle, ticker):
    if select is not None:
        return select(bundle.get("options_dict"), bundle.get("pivot_data"), bundle.get("atr_abs"), ticker)
    import strike_selector
    return strike_selector.select_optimal_contract(
        bundle.get("options_dict") or {},
        bundle.get("pivot_data") or {},
        atr_abs=bundle.get("atr_abs"),
        ticker=ticker,
    )


def _qty(size, mid, stop):
    if size is not None:
        return int(size(mid, stop))
    import virtual_broker
    return int(virtual_broker.size_position(mid, stop, buying_power=None))


def _store_score(conn, session, scanned_at, ticker, score, direction, flag, t_score, s_score, pillars, block, admitted) -> None:
    conn.execute(
        """
        INSERT INTO shadow_ticker_score (
            session_date, scanned_at, ticker, score, direction, action_flag,
            t_score, s_score, pillars, gate_reason, admitted
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(session_date, scanned_at, ticker) DO UPDATE SET
            score=excluded.score,
            direction=excluded.direction,
            action_flag=excluded.action_flag,
            t_score=excluded.t_score,
            s_score=excluded.s_score,
            pillars=excluded.pillars,
            gate_reason=excluded.gate_reason,
            admitted=excluded.admitted
        """,
        (
            session, scanned_at, ticker, score, direction, flag, t_score, s_score,
            json.dumps(pillars) if isinstance(pillars, dict) else None,
            block, admitted,
        ),
    )


def weekly_lines(db_path=None, now=None) -> list:
    """SHADOW TICKERS for the Chicago week. Read only."""
    header = "SHADOW TICKERS  (logged only; not a live rule)"
    try:
        return _weekly(db_path, now, header)
    except Exception as exc:
        print(f"[ShadowTicker] week failed: {type(exc).__name__}")
        return [header, f"  SHADOW tickers: unavailable ({type(exc).__name__})"]


def _weekly(db_path, now, header: str) -> list:
    import shadow_news
    moment = shadow_tape._moment(now)
    conn = shadow_tape._connect_ro(db_path)
    note = "  AMD, XLF, TLT, SPCX are not in the traded universe."
    if conn is None:
        return [header, note, "  not on this disk yet."]
    try:
        if not shadow_tape._has(conn, "shadow_ticker_score"):
            return [header, note, "  not on this disk yet."]
        start, end = shadow_news.chicago_week(moment)
        start_day = start.date().isoformat()
        end_day = end.date().isoformat()
        scores = conn.execute(
            """
            SELECT * FROM shadow_ticker_score
            WHERE session_date>=? AND session_date<?
            """,
            (start_day, end_day),
        ).fetchall()
        trades = conn.execute(
            """
            SELECT * FROM shadow_hypothetical
            WHERE session_date>=? AND session_date<?
            """,
            (start_day, end_day),
        ).fetchall()
        overlaps = conn.execute(
            """
            SELECT * FROM shadow_overlap
            WHERE session_date>=? AND session_date<? AND matched=1
            """,
            (start_day, end_day),
        ).fetchall()
        passes = conn.execute(
            """
            SELECT COUNT(*) FROM shadow_ticker_pass
            WHERE session_date>=? AND session_date<?
            """,
            (start_day, end_day),
        ).fetchone()[0]
        opened = len(trades)
        closed = sum(1 for row in trades if row["status"] == "closed")
        flagged = sum(1 for row in trades if row["premium_over_cap"] == 1)
        counts = {f"{left}/{right}": 0 for left, right, _kind in PAIRS}
        for row in overlaps:
            if row["pair"] in counts:
                counts[row["pair"]] += 1
        lines = [
            header,
            note,
            f"  scans: {int(passes or 0)}  names scored: {len(scores)}",
            f"  hypotheticals opened: {opened}  closed: {closed}  "
            f"premium over $7.50: {flagged}",
            "  overlaps: "
            + "  ".join(
                f"{left}/{right}"
                + (" opposite" if kind == "opposite" else "")
                + f" {counts[f'{left}/{right}']}"
                for left, right, kind in PAIRS
            ),
        ]
        return lines
    finally:
        conn.close()
