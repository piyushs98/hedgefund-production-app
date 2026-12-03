"""Shadow tickers AMD, XLF, TLT, and SPCX. No Yahoo calls."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from datetime import date, datetime
from unittest import mock
from zoneinfo import ZoneInfo

import config
import earnings_blackout
import shadow_tape
import shadow_universe
import signal_gate

CT = ZoneInfo("America/Chicago")
WHEN = datetime(2026, 12, 3, 10, 0, tzinfo=CT)
LATER = datetime(2026, 12, 3, 10, 30, tzinfo=CT)
EOD = datetime(2026, 12, 3, 14, 46, tzinfo=CT)
EXP = "2026-12-18"
LIVE = ["SPY", "QQQ", "IWM", "AAPL", "MSFT", "NVDA", "AMZN", "META", "GOOGL", "TSLA"]


class Card:
    def __init__(self, score=80.0, flag="EXECUTE"):
        self.total_score = score
        self.action_flag = flag
        self.block_reason = None
        self.technical_score = 40
        self.sentiment_score = 30
        self.metrics = {"subscores": {"T": 40, "S": 30, "pivot_sub": 5, "mom_sub": 4}}


class Flag:
    action_flag = "EXECUTE"


def _rows(db, sql, args=()):
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        return list(conn.execute(sql, args))
    finally:
        conn.close()


def _calls(db):
    rows = _rows(db, "SELECT calls FROM shadow_yahoo_extra WHERE session_date='2026-12-03'")
    return int(rows[0]["calls"]) if rows else 0


def _chain(ticker, ask, bid=2.0):
    side = "puts" if ticker == "TLT" else "calls"
    quote = {
        "strike": 150.0,
        "bid": bid,
        "ask": ask,
        "impliedVolatility": 0.30,
        "volume": 10,
        "openInterest": 20,
        "quote_age_s": 4,
        "lastTradeDate": "2026-12-03 16:00:00+0000",
    }
    if ask is None:
        quote.pop("ask")
    sides = {"calls": [], "puts": []}
    sides[side] = [quote]
    return {
        "current_price": 160.0,
        "chains": {EXP: sides},
    }


def _bundle(ticker, ask=2.10, bid=2.0):
    below = ticker == "TLT"
    return {
        "options_dict": _chain(ticker, ask, bid),
        "pivot_data": {
            "close": 90.0 if below else 110.0,
            "pivot": 100.0,
            "pct_change": -1.0 if below else 1.0,
        },
        "atr_abs": 2.0,
        "atr_pct": 1.5,
        "drift_pct": 0.2,
        "spot": 160.0,
        "bars": [
            {"datetime": WHEN, "close": 159.0, "open": 158.0},
        ],
    }


def _contract(ticker, ask=2.10):
    put = ticker == "TLT"
    return {
        "direction": "PUT" if put else "CALL",
        "strike": 150.0,
        "expiration": EXP,
        "entry_premium": 7.40 if ask is not None and ask > 7.50 else 2.05,
        "stop_loss": 1.64,
        "take_profit": 3.07,
        "ask": ask,
    }


def _live_scored():
    return {
        "NVDA": {"card": Flag(), "direction": "CALL"},
        "TSLA": {"card": Flag(), "direction": "CALL"},
        "SPY": {"card": Flag(), "direction": "CALL"},
    }


class ShadowTickerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "news.db")
        self._cal = earnings_blackout._calendar
        self._sources = dict(earnings_blackout._sources)
        earnings_blackout.set_calendar_for_tests({})
        shadow_universe.reset_for_tests()
        self.gate = signal_gate.SignalGate(signal_gate.GateConfig(
            threshold=70.0,
            persist_cycles=1,
            max_concurrent=10,
            max_entries_per_ticker=6,
        ))
        self.fetched = []

    def tearDown(self):
        if self._cal is None:
            earnings_blackout.set_calendar_for_tests(None)
        else:
            earnings_blackout.set_calendar_for_tests(self._cal, self._sources)
        shadow_universe.reset_for_tests()
        self.tmp.cleanup()

    def _scan(self, when=WHEN, *, ask=2.10, score=None, select=None, size=None,
              fetch_earnings=False, fetch_name=None, scored=None, gate=None,
              live_select=False, live_size=False):
        def fetch(ticker):
            self.fetched.append(ticker)
            return _bundle(ticker, ask)

        def chosen(options, pivot, atr, ticker):
            return _contract(ticker, ask)

        shadow_universe.on_full_scan(
            when,
            scored=scored if scored is not None else _live_scored(),
            futures_pct=0.4,
            db_path=self.db,
            fetch_name=fetch if fetch_name is None else fetch_name,
            fetch_earnings=fetch_earnings,
            select=None if live_select else (chosen if select is None else select),
            score=score if score is not None else (lambda ticker, bundle: Card()),
            size=None if live_size else (size if size is not None else (lambda mid, stop: 1)),
            gate=self.gate if gate is None else gate,
        )

    def test_quiet_day_is_110_and_a_full_book_is_200(self):
        self.assertEqual(shadow_tape.QUIET_CALLS, 56)
        self.assertEqual(shadow_tape.FULL_CALLS, 186)
        self.assertEqual(shadow_tape.DAILY_CAP, 200)
        self.assertEqual(shadow_universe.forecast(144), 54)
        self.assertEqual(shadow_tape.QUIET_CALLS + shadow_universe.forecast(144), 110)
        self.assertEqual(shadow_universe.QUIET_TOTAL, 110)
        self.assertEqual(shadow_universe.forecast(14), 14)
        self.assertEqual(shadow_tape.FULL_CALLS + shadow_universe.forecast(14), 200)
        self.assertEqual(shadow_universe.FULL_TOTAL, 200)

        room = 144
        self.assertTrue(shadow_universe._take_earnings(0, room))
        room -= 2
        quiet = 2
        for index in range(13):
            names = shadow_universe.names_this_scan(index, room)
            self.assertEqual(names, ("AMD", "XLF", "TLT", "SPCX"))
            room -= len(names)
            quiet += len(names)
        self.assertEqual(quiet, 54)

        room = 14
        self.assertFalse(shadow_universe._take_earnings(0, room))
        full = 0
        for index in range(13):
            names = shadow_universe.names_this_scan(index, room)
            if index % 2 == 0:
                self.assertEqual(names, ("AMD", "XLF"))
            else:
                self.assertEqual(names, ())
            room -= len(names)
            full += len(names)
        self.assertEqual(full, 14)
        self.assertEqual(room, 0)
        self.assertEqual(shadow_universe.names_this_scan(0, 21), ("AMD", "XLF", "TLT"))
        self.assertNotIn("SPCX", shadow_universe.names_this_scan(0, 20))
        self.assertEqual(shadow_universe.names_this_scan(0, 20), ("AMD", "XLF"))
        self.assertEqual(shadow_universe.names_this_scan(13, 200), ())
        self.assertEqual(shadow_universe.names_this_scan(1, 144), shadow_universe.TICKERS)

    def test_a_short_room_fetches_amd_and_xlf_and_skips_earnings(self):
        shadow_tape.ensure_schema(self.db)
        with sqlite3.connect(self.db) as conn:
            conn.execute(
                "INSERT INTO shadow_yahoo_extra (session_date, calls) VALUES ('2026-12-03', 186)"
            )
        earnings = []
        self._scan(fetch_earnings=lambda ticker: earnings.append(ticker))
        self.assertEqual(earnings, [])
        self.assertEqual(self.fetched, ["AMD", "XLF"])
        self.assertEqual(_calls(self.db), 188)
        names = _rows(self.db, "SELECT names FROM shadow_ticker_pass")
        self.assertEqual(names[0]["names"], "AMD,XLF")

    def test_score_calls_the_live_scorer_and_records_pillars(self):
        card = Card()
        bundle = _bundle("AMD")
        with mock.patch("midday_delta.macro_vector_local", return_value="macro") as macro, \
                mock.patch("scoring_engine.score_ticker", return_value=card) as scored:
            got = shadow_universe._score_name("AMD", bundle, 0.2, None)
        self.assertIs(got, card)
        macro.assert_called_once_with("AMD")
        args, kwargs = scored.call_args
        self.assertEqual(args[0], "AMD")
        self.assertIs(args[1], bundle["options_dict"])
        self.assertIs(args[2], bundle["pivot_data"])
        from master_bot import NEWS_PARITY_TEXT
        self.assertEqual(args[3], NEWS_PARITY_TEXT)
        self.assertEqual(kwargs["futures_pct"], 0.2)
        self.assertEqual(kwargs["atr_abs"], 2.0)

        self._scan()
        rows = _rows(self.db, "SELECT * FROM shadow_ticker_score ORDER BY ticker")
        self.assertEqual([row["ticker"] for row in rows], ["AMD", "SPCX", "TLT", "XLF"])
        amd = [row for row in rows if row["ticker"] == "AMD"][0]
        pillars = json.loads(amd["pillars"])
        self.assertEqual(pillars["t_score"], 40.0)
        self.assertEqual(pillars["s_score"], 30.0)
        self.assertEqual(amd["action_flag"], "EXECUTE")
        self.assertEqual(amd["direction"], "CALL")
        self.assertEqual(amd["admitted"], 1)
        self.assertEqual(amd["score"], 80.0)

    def test_an_admitted_name_stores_the_hypothetical_and_the_shadow_fields(self):
        with mock.patch("strike_selector.select_optimal_contract", side_effect=lambda *a, **k: _contract(k.get("ticker") or "AMD")) as sel, \
                mock.patch("virtual_broker.size_position", return_value=1) as sized:
            self._scan(live_select=True, live_size=True)
        self.assertGreaterEqual(sel.call_count, 1)
        self.assertIsNone(sized.call_args.kwargs.get("buying_power"))
        trades = _rows(self.db, "SELECT * FROM shadow_hypothetical ORDER BY ticker")
        self.assertEqual([row["ticker"] for row in trades], ["AMD", "SPCX", "TLT", "XLF"])
        amd = trades[0]
        self.assertEqual(amd["status"], "open")
        self.assertEqual(amd["direction"], "CALL")
        self.assertEqual(amd["strike"], 150.0)
        self.assertEqual(amd["expiration"], EXP)
        self.assertEqual(amd["entry_ask"], 2.10)
        self.assertEqual(amd["entry_mid"], 2.05)
        self.assertEqual(amd["stop_loss"], 1.64)
        self.assertEqual(amd["take_profit"], 3.07)
        self.assertEqual(amd["qty"], 1)
        self.assertEqual(amd["premium_over_cap"], 0)
        self.assertEqual(amd["bid"], 2.0)
        self.assertEqual(amd["ask"], 2.10)
        self.assertEqual(amd["quote_age_s"], 4.0)
        self.assertEqual(amd["iv"], 0.30)
        self.assertEqual(amd["volume"], 10.0)
        self.assertEqual(amd["open_interest"], 20.0)
        self.assertEqual(amd["spot"], 160.0)
        self.assertEqual(amd["rate"], 0.045)
        self.assertEqual(amd["rate_source"], "fixed")
        self.assertIsNotNone(amd["delta"])
        self.assertIsNotNone(amd["gamma"])
        self.assertIsNotNone(amd["theta"])
        self.assertIsNotNone(amd["vega"])
        self.assertAlmostEqual(amd["est_real_price"], amd["ask"] + amd["delta"] * (160.0 - 159.0))
        tlt = [row for row in trades if row["ticker"] == "TLT"][0]
        self.assertEqual(tlt["direction"], "PUT")
        live = signal_gate.get_gate()
        self.assertNotIn("AMD", live.state)
        self.assertNotIn("XLF", live.state)
        self.assertEqual(list(config.TICKERS), LIVE)

    def test_premium_above_750_is_flagged_and_still_recorded(self):
        self._scan(ask=8.0)
        amd = _rows(self.db, "SELECT * FROM shadow_hypothetical WHERE ticker='AMD'")[0]
        self.assertEqual(amd["premium_over_cap"], 1)
        self.assertEqual(amd["status"], "open")
        self.assertEqual(amd["entry_ask"], 8.0)
        self.assertGreater(amd["entry_ask"], 7.50)

    def test_a_missing_ask_leaves_the_premium_flag_null(self):
        self._scan(ask=None)
        amd = _rows(self.db, "SELECT * FROM shadow_hypothetical WHERE ticker='AMD'")[0]
        self.assertIsNone(amd["premium_over_cap"])
        self.assertIsNone(amd["entry_ask"])
        self.assertEqual(amd["status"], "open")

    def test_shadow_earnings_blackout_blocks_the_hypothetical_only(self):
        shadow_tape.ensure_schema(self.db)
        conn = shadow_tape._connect(self.db)
        try:
            shadow_universe._ensure(conn)
            conn.execute(
                """
                INSERT INTO shadow_earnings_shadow (ticker, print_date, status, session_date)
                VALUES ('AMD', '2026-12-03', 'ok', '2026-12-02')
                """
            )
            conn.commit()
        finally:
            conn.close()
        self._scan(fetch_earnings=False)
        amd = _rows(self.db, "SELECT * FROM shadow_ticker_score WHERE ticker='AMD'")[0]
        spcx = _rows(self.db, "SELECT * FROM shadow_ticker_score WHERE ticker='SPCX'")[0]
        self.assertEqual(amd["admitted"], 0)
        self.assertEqual(amd["gate_reason"], "earnings_blackout")
        self.assertEqual(spcx["admitted"], 1)
        tickers = [row["ticker"] for row in _rows(self.db, "SELECT ticker FROM shadow_hypothetical")]
        self.assertNotIn("AMD", tickers)
        self.assertIn("SPCX", tickers)
        names = {row[0] for row in _rows(self.db, "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertNotIn("innovation_data", names)
        self.assertIsNone(earnings_blackout.print_date_for("AMD"))

    def test_a_failed_earnings_lookup_keeps_the_saved_date(self):
        shadow_tape.ensure_schema(self.db)
        conn = shadow_tape._connect(self.db)
        try:
            shadow_universe._ensure(conn)
            conn.execute(
                """
                INSERT INTO shadow_earnings_shadow (ticker, print_date, status, session_date)
                VALUES ('AMD', '2026-12-10', 'ok', '2026-12-02')
                """
            )

            def boom(ticker):
                raise RuntimeError("down")

            spent = shadow_universe._ensure_earnings(conn, "2026-12-03", WHEN, 100, 0, boom)
            self.assertEqual(spent, 2)
            amd = conn.execute(
                "SELECT print_date, status FROM shadow_earnings_shadow WHERE ticker='AMD'"
            ).fetchone()
            spcx = conn.execute(
                "SELECT print_date, status FROM shadow_earnings_shadow WHERE ticker='SPCX'"
            ).fetchone()
            self.assertEqual(amd["print_date"], "2026-12-10")
            self.assertEqual(amd["status"], "failed")
            self.assertIsNone(spcx["print_date"])
            self.assertEqual(spcx["status"], "failed")
        finally:
            conn.close()

    def test_earnings_run_once_and_a_missing_date_does_not_black_out(self):
        seen = []

        def fetch_e(ticker):
            seen.append(ticker)
            if ticker == "AMD":
                return date(2026, 12, 10)
            return None

        self._scan(fetch_earnings=fetch_e)
        self._scan(when=LATER, fetch_earnings=fetch_e)
        self.assertEqual(seen, ["AMD", "SPCX"])
        amd = _rows(self.db, "SELECT * FROM shadow_earnings_shadow WHERE ticker='AMD'")[0]
        spcx = _rows(self.db, "SELECT * FROM shadow_earnings_shadow WHERE ticker='SPCX'")[0]
        self.assertEqual(amd["print_date"], "2026-12-10")
        self.assertEqual(amd["status"], "ok")
        self.assertIsNone(spcx["print_date"])
        self.assertEqual(spcx["status"], "no_date")
        admitted = _rows(
            self.db,
            "SELECT admitted FROM shadow_ticker_score WHERE ticker='SPCX' ORDER BY scanned_at",
        )[0]["admitted"]
        self.assertEqual(admitted, 1)

    def test_same_scan_overlap_includes_tlt_against_spy(self):
        self._scan()
        rows = {row["pair"]: row for row in _rows(self.db, "SELECT * FROM shadow_overlap")}
        self.assertEqual(rows["AMD/NVDA"]["matched"], 1)
        self.assertEqual(rows["AMD/NVDA"]["kind"], "same")
        self.assertEqual(rows["SPCX/TSLA"]["matched"], 1)
        self.assertEqual(rows["XLF/SPY"]["matched"], 1)
        self.assertEqual(rows["TLT/SPY"]["kind"], "opposite")
        self.assertEqual(rows["TLT/SPY"]["left_dir"], "PUT")
        self.assertEqual(rows["TLT/SPY"]["right_dir"], "CALL")
        self.assertEqual(rows["TLT/SPY"]["matched"], 1)
        lines = shadow_universe.weekly_lines(self.db, WHEN)
        text = "\n".join(lines)
        self.assertIn("SHADOW TICKERS  (logged only; not a live rule)", text)
        self.assertIn("TLT/SPY opposite 1", text)
        self.assertIn("AMD, XLF, TLT, SPCX are not in the traded universe.", text)
        report = "\n".join(shadow_tape.weekly_lines(self.db, WHEN))
        self.assertIn("SHADOW TICKERS  (logged only; not a live rule)", report)

    def test_a_stop_closes_at_the_bid_and_a_missing_bid_stays_open(self):
        self._scan()
        before = _calls(self.db)

        def quote(row):
            return {"bid": 0.40, "ask": 0.60, "spot": 150.0}

        shadow_universe.on_exit_pass(LATER, db_path=self.db, fetch_quote=quote, gate=self.gate)
        amd = _rows(self.db, "SELECT * FROM shadow_hypothetical WHERE ticker='AMD'")[0]
        self.assertEqual(amd["status"], "closed")
        self.assertEqual(amd["exit_reason"], "STOP_LOSS")
        self.assertEqual(amd["exit_bid"], 0.40)
        self.assertEqual(_calls(self.db), before + 4)

        self.gate = signal_gate.SignalGate(signal_gate.GateConfig(
            threshold=70.0, persist_cycles=1, max_concurrent=10, max_entries_per_ticker=6,
        ))
        fresh = os.path.join(self.tmp.name, "open.db")
        self.db = fresh
        self._scan()
        def missing(row):
            return {"ask": 1.20, "mid": 1.00, "spot": 150.0}
        shadow_universe.on_exit_pass(LATER, db_path=self.db, fetch_quote=missing, gate=self.gate)
        still = _rows(self.db, "SELECT * FROM shadow_hypothetical WHERE ticker='AMD'")[0]
        self.assertEqual(still["status"], "open")
        self.assertIsNone(still["exit_bid"])
        self.assertIsNone(still["exit_reason"])

    def test_the_1445_flatten_closes_with_a_null_bid(self):
        self._scan()
        shadow_universe.on_exit_pass(
            EOD, db_path=self.db, fetch_quote=lambda row: {"spot": 160.0}, gate=self.gate,
        )
        amd = _rows(self.db, "SELECT * FROM shadow_hypothetical WHERE ticker='AMD'")[0]
        self.assertEqual(amd["status"], "closed")
        self.assertEqual(amd["exit_reason"], "EOD_FLATTEN")
        self.assertIsNone(amd["exit_bid"])
        self.assertIsNone(amd["exit_est_real"])

    def test_an_open_name_is_marked_from_the_scan_chain_without_a_second_call(self):
        self._scan()
        after_open = _calls(self.db)

        def fetch(ticker):
            self.fetched.append(ticker)
            bundle = _bundle(ticker, ask=0.60, bid=0.40)
            return bundle

        self._scan(when=LATER, fetch_name=fetch)
        self.assertEqual(_calls(self.db), after_open + 4)
        amd = _rows(
            self.db,
            "SELECT * FROM shadow_hypothetical WHERE ticker='AMD' ORDER BY entry_at",
        )[0]
        self.assertEqual(amd["status"], "closed")
        self.assertEqual(amd["exit_reason"], "STOP_LOSS")
        self.assertEqual(amd["exit_bid"], 0.40)

    def test_earnings_flatten_uses_the_shadow_print(self):
        self._scan()
        conn = shadow_tape._connect(self.db)
        try:
            conn.execute(
                """
                INSERT INTO shadow_earnings_shadow (ticker, print_date, status, session_date)
                VALUES ('AMD', '2026-12-03', 'ok', '2026-12-03')
                ON CONFLICT(ticker) DO UPDATE SET print_date='2026-12-03', status='ok'
                """
            )
            conn.commit()
        finally:
            conn.close()
        shadow_universe.on_exit_pass(
            LATER, db_path=self.db, fetch_quote=lambda row: {"spot": 160.0}, gate=self.gate,
        )
        amd = _rows(self.db, "SELECT * FROM shadow_hypothetical WHERE ticker='AMD'")[0]
        self.assertEqual(amd["exit_reason"], "EARNINGS_FLATTEN")
        self.assertIsNone(amd["exit_bid"])

    def test_a_paused_yahoo_and_a_full_cap_do_not_fetch(self):
        with mock.patch.object(shadow_universe, "_paused", return_value=True):
            self._scan()
        self.assertEqual(self.fetched, [])
        self.assertEqual(_calls(self.db), 0)
        reason = _rows(self.db, "SELECT gate_reason FROM shadow_ticker_score WHERE ticker='AMD'")
        self.assertEqual(reason[0]["gate_reason"], "not_fetched")

        capped = os.path.join(self.tmp.name, "cap.db")
        shadow_tape.ensure_schema(capped)
        with sqlite3.connect(capped) as conn:
            conn.execute(
                "INSERT INTO shadow_yahoo_extra (session_date, calls) VALUES ('2026-12-03', 200)"
            )
        seen = []
        self.db = capped
        self._scan(fetch_name=lambda ticker: seen.append(ticker))
        self.assertEqual(seen, [])
        self.assertEqual(_calls(capped), 200)
        passed = _rows(capped, "SELECT names FROM shadow_ticker_pass")
        self.assertEqual(passed[0]["names"], "")

    def test_a_fetch_failure_is_swallowed(self):
        def boom(ticker):
            raise RuntimeError("down")

        shadow_universe.on_full_scan(
            WHEN,
            db_path=self.db,
            fetch_name=boom,
            fetch_earnings=False,
            score=lambda ticker, bundle: Card(),
            gate=self.gate,
        )
        row = _rows(self.db, "SELECT gate_reason FROM shadow_ticker_score WHERE ticker='AMD'")[0]
        self.assertEqual(row["gate_reason"], "not_fetched")
        self.assertEqual(_rows(self.db, "SELECT * FROM shadow_hypothetical"), [])

    def test_a_blackout_check_failure_does_not_admit(self):
        with mock.patch.object(shadow_universe, "_blackout", side_effect=RuntimeError("x")):
            self._scan()
        amd = _rows(self.db, "SELECT * FROM shadow_ticker_score WHERE ticker='AMD'")[0]
        self.assertEqual(amd["admitted"], 0)
        self.assertEqual(amd["gate_reason"], "blackout_check_failed")
        self.assertEqual(_rows(self.db, "SELECT * FROM shadow_hypothetical"), [])

    def test_the_chain_fetch_does_not_use_the_live_wrapper(self):
        seen = []

        def chain(ticker, note_session=True):
            seen.append(note_session)
            return json.dumps({"current_price": 160.0, "chains": {}})

        with mock.patch("data_engineer._fetch_options_data", side_effect=chain), \
                mock.patch("data_engineer.fetch_options_data", side_effect=AssertionError("live")), \
                mock.patch("ticker_desk.fetch_pivot_data", return_value={"close": 110.0, "pivot": 100.0}), \
                mock.patch("ticker_desk.session_drift_pct", return_value=0.1), \
                mock.patch("strike_selector.compute_atr", return_value=(2.0, 1.5)), \
                mock.patch("yf_client.ticker") as ticker:
            ticker.return_value.history.return_value = object()
            bundle = shadow_universe._default_fetch("AMD")
        self.assertEqual(seen, [False])
        self.assertEqual(bundle["spot"], 160.0)
        self.assertIsInstance(bundle["options_dict"], dict)

    def test_hooks_leave_the_live_universe_and_do_nothing_without_a_database(self):
        with open("shadow_universe.py", encoding="utf-8") as handle:
            text = handle.read().lower()
        self.assertNotIn("webull", text)
        self.assertNotIn("paper_buy", text)
        self.assertNotIn("run_scan_exits", text)
        self.assertNotIn("scrape_earnings_calendar", text)
        self.assertNotIn("save_innovation_data", text)
        self.assertNotIn("get_gate", text)
        self.assertNotIn("config.tickers", text)
        with open("midday_delta.py", encoding="utf-8") as handle:
            midday = handle.read()
        self.assertIn("shadow_universe.on_full_scan", midday)
        self.assertIn("shadow_universe.on_exit_pass", midday)
        with open("FREEZE.md", encoding="utf-8") as handle:
            freeze = handle.read()
        self.assertIn(
            "AMD, XLF, TLT, SPCX are shadow-only from Dec 3 (or the first session after this ships); joining the traded universe requires the 30-session out-of-sample rule and a new version with its own test.",
            freeze,
        )
        self.assertEqual(list(config.TICKERS), LIVE)
        self.assertTrue(shadow_universe._under_test())
        news = config.NEWS_DB_PATH
        before = os.stat(news).st_mtime_ns if os.path.exists(news) else None
        shadow_universe.on_full_scan(WHEN)
        shadow_universe.on_exit_pass(WHEN)
        if before is not None:
            self.assertEqual(os.stat(news).st_mtime_ns, before)
        lines = shadow_universe.weekly_lines(os.path.join(self.tmp.name, "absent.db"), WHEN)
        self.assertIn("SHADOW TICKERS  (logged only; not a live rule)", lines[0])


if __name__ == "__main__":
    unittest.main()
