"""Real Yahoo HTTP sends are counted. Synthetic responses are not."""

import os
import sqlite3
import tempfile
import unittest
from contextlib import contextmanager
from datetime import date, datetime
from unittest import mock
from zoneinfo import ZoneInfo

import requests

import yahoo_counter
import yf_client


CHICAGO = ZoneInfo("America/Chicago")
DAY = date(2026, 12, 3)
EMPTY = "yahoo live 0 / shadow 0 / tickers 0 / errors 0"
HEADER = (
    "   CT  live  shadow  tickers  errors | "
    "chain expiry chart quote spark news other"
)
ROW_08 = (
    "   08     2       1        2       1 | "
    "    1      1     2     0     1    0     0"
)
ROW_09 = (
    "   09     1       0        0       0 | "
    "    0      0     0     0     0    1     0"
)
ROW_ALL = (
    "  all     3       1        2       1 | "
    "    1      1     2     0     1    1     0"
)

CHART = "https://query1.finance.yahoo.com/v8/finance/chart/{}"
OPTIONS = "https://query1.finance.yahoo.com/v7/finance/options/{}"
QUOTE = "https://query1.finance.yahoo.com/v10/finance/quoteSummary/{}"
SPARK = "https://query1.finance.yahoo.com/v7/finance/spark"
CRUMB = "https://query1.finance.yahoo.com/v1/test/getcrumb"
TIMESERIES = (
    "https://query1.finance.yahoo.com/ws/fundamentals-timeseries/v1/"
    "finance/timeseries/SPY"
)
NEWS = "https://nexus-finance-prod.media.yahoo.com/"
V7_QUOTE = "https://query1.finance.yahoo.com/v7/finance/quote?symbols=SPY"


def _at(hour, minute):
    return datetime(2026, 12, 3, hour, minute, tzinfo=CHICAGO)


def _response(url, status):
    response = requests.Response()
    response.status_code = status
    response.url = str(url)
    response._content = b"ok"
    return response


class CounterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        yahoo_counter.reset_for_tests()
        yf_client.reset_crumb_backoff_for_tests()
        yf_client.reset_request_pace_for_tests()
        yf_client.reset_shadow_pause_for_tests()

    def tearDown(self):
        yahoo_counter.reset_for_tests()
        yf_client.reset_crumb_backoff_for_tests()
        yf_client.reset_request_pace_for_tests()
        yf_client.reset_shadow_pause_for_tests()
        self.tmp.cleanup()

    def _today(self):
        return datetime.now(CHICAGO).date()

    def _clause(self, day=None):
        return yahoo_counter.session_clause(day or self._today())

    def _send(self, url, status=200, params=None, body=None):
        yf_client.reset_request_pace_for_tests()
        kwargs = {}
        if params is not None:
            kwargs["params"] = params
        if body is not None:
            kwargs["json"] = body

        def _ok(method, called, *args, **kw):
            return _response(called, status)

        with mock.patch.object(yf_client, "_original_session_request", _ok):
            return yf_client.SESSION.get(url, **kwargs)

    def test_endpoint_names(self):
        self.assertEqual(yahoo_counter.endpoint_of(OPTIONS.format("SPY")), "chain")
        self.assertEqual(
            yahoo_counter.endpoint_of(OPTIONS.format("SPY") + "?date=1733184000"),
            "expiry",
        )
        self.assertEqual(
            yahoo_counter.endpoint_of(
                OPTIONS.format("AMD"), {"params": {"date": "1733184000"}}
            ),
            "expiry",
        )
        self.assertEqual(
            yahoo_counter.endpoint_of(
                OPTIONS.format("AMD"), {"params": {"date": ""}}
            ),
            "chain",
        )
        self.assertEqual(yahoo_counter.endpoint_of(CHART.format("SPY")), "chart")
        self.assertEqual(yahoo_counter.endpoint_of(QUOTE.format("AAPL")), "quote")
        self.assertEqual(yahoo_counter.endpoint_of(V7_QUOTE), "quote")
        self.assertEqual(yahoo_counter.endpoint_of(SPARK), "spark")
        self.assertEqual(yahoo_counter.endpoint_of(CRUMB), "other")
        self.assertEqual(yahoo_counter.endpoint_of(TIMESERIES), "other")
        self.assertEqual(yahoo_counter.endpoint_of(NEWS), "news")
        self.assertEqual(
            yahoo_counter.endpoint_of(
                "https://query2.finance.yahoo.com/graphql",
                {"json": {"operationName": "FinanceTickerListNews"}},
            ),
            "news",
        )

    def test_real_send_is_counted_and_synthetics_are_not(self):
        called = []

        def _boom(method, url, *args, **kwargs):
            called.append(url)
            raise AssertionError(url)

        yf_client.note_crumb_429()
        with mock.patch.object(yf_client, "_original_session_request", _boom):
            crumb = yf_client.SESSION.get(CRUMB)
            self.assertEqual(crumb.status_code, 429)
            self.assertEqual(called, [])
            yf_client.note_crumb_ok()
            with yf_client.shadow_scope():
                paused = yf_client.SESSION.get(CHART.format("SPY"))
            self.assertEqual(paused.status_code, 503)
            self.assertEqual(paused.content, b"paused")
            self.assertEqual(called, [])
        self.assertEqual(self._clause(), EMPTY)
        self._send(CHART.format("SPY"), 200)
        self.assertEqual(
            self._clause(), "yahoo live 1 / shadow 0 / tickers 0 / errors 0"
        )

    def test_roles_and_the_shadow_ticker_backstop(self):
        self._send(CHART.format("AMD"), 200)
        with yf_client.shadow_scope():
            self._send(CHART.format("SPY"), 200)
            self._send(CHART.format("AMD"), 200)
            self._send(CHART.format("XLF"), 200)
            self._send(CHART.format("TLT"), 200)
            self._send(CHART.format("SPCX"), 200)
            self._send(SPARK, 200, params={"symbols": "AMD,XLF"})
        with yf_client.ticker_scope():
            self._send(CHART.format("SPY"), 200)
            self._send(CRUMB, 200)
        self.assertEqual(
            self._clause(), "yahoo live 1 / shadow 1 / tickers 7 / errors 0"
        )

    def test_nested_ticker_scope_restores_shadow(self):
        with yf_client.shadow_scope():
            self._send(CHART.format("SPY"), 200)
            with yf_client.ticker_scope():
                self._send(CHART.format("SPY"), 200)
            self._send(CHART.format("SPY"), 200)
        self.assertEqual(
            self._clause(), "yahoo live 0 / shadow 2 / tickers 1 / errors 0"
        )

    def test_ticker_429_does_not_pause_and_a_live_429_does(self):
        self._send_scoped(yf_client.ticker_scope, CHART.format("AMD"), 429)
        self.assertFalse(yf_client.shadow_yahoo_paused())
        self.assertEqual(
            self._clause(), "yahoo live 0 / shadow 0 / tickers 1 / errors 1"
        )
        self._send(CHART.format("SPY"), 429)
        self.assertTrue(yf_client.shadow_yahoo_paused())
        yahoo_counter.reset_for_tests()
        called = []

        def _ok(method, url, *args, **kwargs):
            called.append(url)
            return _response(url, 200)

        with mock.patch.object(yf_client, "_original_session_request", _ok):
            with yf_client.ticker_scope():
                paused = yf_client.SESSION.get(CHART.format("AMD"))
        self.assertEqual(paused.status_code, 503)
        self.assertEqual(called, [])
        self.assertEqual(self._clause(), EMPTY)

    def test_a_raised_send_counts_as_status_zero_and_propagates(self):
        def _boom(method, url, *args, **kwargs):
            raise TimeoutError("slow")

        yf_client.reset_request_pace_for_tests()
        with mock.patch.object(yf_client, "_original_session_request", _boom):
            with self.assertRaises(TimeoutError):
                yf_client.SESSION.get(CHART.format("SPY"))
        self.assertEqual(
            self._clause(), "yahoo live 1 / shadow 0 / tickers 0 / errors 1"
        )

    def test_non_yahoo_and_a_missing_status_are_not_errors(self):
        self._send("https://example.com/v8/finance/chart/SPY", 500)
        self.assertEqual(self._clause(), EMPTY)

        def _sentinel(method, url, *args, **kwargs):
            return object()

        yf_client.reset_request_pace_for_tests()
        with mock.patch.object(yf_client, "_original_session_request", _sentinel):
            yf_client.SESSION.get(CHART.format("SPY"))
        self.assertEqual(
            self._clause(), "yahoo live 1 / shadow 0 / tickers 0 / errors 0"
        )
        path = os.path.join(self.tmp.name, "counter.db")
        yahoo_counter.flush(path)
        with sqlite3.connect(path) as conn:
            row = conn.execute(
                "SELECT http_status, calls FROM yahoo_request_minute"
            ).fetchone()
        self.assertEqual(row, (-1, 1))

    def test_each_endpoint_is_a_column(self):
        self._send(OPTIONS.format("SPY"), 200)
        self._send(OPTIONS.format("SPY") + "?date=1733184000", 200)
        self._send(CHART.format("SPY"), 200)
        self._send(QUOTE.format("AAPL"), 200)
        self._send(SPARK, 200, params={"symbols": "SPY"})
        self._send(
            NEWS, 200, body={"operationName": "FinanceTickerListNews"}
        )
        self._send(CRUMB, 200)
        self._send(TIMESERIES, 200)
        lines = yahoo_counter.hourly_lines(self._today(), persist=False)
        all_row = next(line for line in lines if line.startswith("  all"))
        self.assertEqual(
            all_row,
            "  all     8       0        0       0 | "
            "    1      1     1     1     1    1     2",
        )
        self.assertEqual(
            self._clause(), "yahoo live 8 / shadow 0 / tickers 0 / errors 0"
        )

    def test_per_minute_totals_flush_once_and_survive_reset(self):
        yahoo_counter.note_send(CHART.format("SPY"), None, 200, role="live", now=_at(8, 45))
        yahoo_counter.note_send(CHART.format("SPY"), None, 200, role="live", now=_at(8, 45))
        yahoo_counter.note_send(
            SPARK, {"params": {"symbols": "SPY"}}, 200, role="shadow", now=_at(8, 45)
        )
        yahoo_counter.note_send(
            OPTIONS.format("AMD"), None, 200, role="tickers", now=_at(8, 46)
        )
        yahoo_counter.note_send(
            OPTIONS.format("AMD") + "?date=1", None, 429, role="tickers", now=_at(8, 46)
        )
        yahoo_counter.note_send(
            NEWS,
            {"json": {"operationName": "FinanceTickerListNews"}},
            200,
            role="live",
            now=_at(9, 0),
        )
        yahoo_counter.note_send("https://example.com/nope", None, 500, role="live", now=_at(8, 45))
        self.assertEqual(
            yahoo_counter.session_clause(DAY),
            "yahoo live 3 / shadow 1 / tickers 2 / errors 1",
        )
        self.assertEqual(yahoo_counter.session_clause(date(2026, 12, 4)), EMPTY)
        missing = os.path.join(self.tmp.name, "absent.db")
        lines = yahoo_counter.hourly_lines(DAY, db_path=missing, persist=False)
        self.assertFalse(os.path.exists(missing))
        self.assertEqual(
            lines,
            [
                "YAHOO REQUESTS  (monitoring only; not a live rule)",
                "  2026-12-03",
                "  errors are included in live, shadow, and tickers",
                HEADER,
                ROW_08,
                ROW_09,
                ROW_ALL,
                "  08 tickers expiry 429 x1",
            ],
        )
        empty = yahoo_counter.hourly_lines(date(2026, 12, 4), db_path=missing, persist=False)
        self.assertEqual(
            empty,
            [
                "YAHOO REQUESTS  (monitoring only; not a live rule)",
                "  2026-12-04",
                "  no sends stored",
            ],
        )
        path = os.path.join(self.tmp.name, "counter.db")
        yahoo_counter.flush(path)
        yahoo_counter.flush(path)
        with sqlite3.connect(path) as conn:
            calls = conn.execute(
                """
                SELECT calls FROM yahoo_request_minute
                WHERE minute=? AND role='live' AND endpoint='chart' AND http_status=200
                """,
                ("2026-12-03T08:45",),
            ).fetchone()[0]
        self.assertEqual(calls, 2)
        yahoo_counter.reset_for_tests()
        kept = yahoo_counter.hourly_lines(DAY, db_path=path, persist=False)
        self.assertIn(ROW_08, kept)
        self.assertEqual(
            yahoo_counter.session_clause(DAY, db_path=path),
            "yahoo live 3 / shadow 1 / tickers 2 / errors 1",
        )

    def test_unittest_does_not_open_the_production_database(self):
        with mock.patch("yahoo_counter.sqlite3.connect") as connect:
            yahoo_counter.note_send(
                CHART.format("SPY"), None, 200, role="live", now=_at(8, 45)
            )
            yahoo_counter.session_clause(DAY)
            yahoo_counter.flush()
            yahoo_counter.hourly_lines(DAY, persist=False)
        connect.assert_not_called()

    def test_shadow_fetches_enter_ticker_scope(self):
        import shadow_tape
        import shadow_universe
        entered = []

        @contextmanager
        def ticker_scope():
            entered.append("tickers")
            yield

        @contextmanager
        def shadow_scope():
            entered.append("shadow")
            yield

        with mock.patch.object(yf_client, "ticker_scope", ticker_scope), \
                mock.patch.object(yf_client, "shadow_scope", shadow_scope), \
                mock.patch.object(yf_client, "ticker", return_value=mock.Mock()), \
                mock.patch("shadow_regime.bars_from_frame", return_value=[]):
            shadow_tape._fetch_bars("AMD")
            shadow_tape._fetch_bars("SPY")
        self.assertEqual(entered, ["tickers", "shadow"])

        entered.clear()
        stock = mock.Mock()
        with mock.patch.object(yf_client, "ticker_scope", ticker_scope), \
                mock.patch.object(yf_client, "ticker", return_value=stock), \
                mock.patch(
                    "earnings_calendar_scraper._dates_from_calendar",
                    return_value=("ok", ["2026-12-10"]),
                ):
            shadow_universe._fetch_earnings("AMD")
        self.assertEqual(entered, ["tickers"])

        entered.clear()
        with mock.patch.object(yf_client, "ticker_scope", ticker_scope), \
                mock.patch(
                    "data_engineer._fetch_options_data",
                    return_value='{"current_price": 100}',
                ) as fetch, \
                mock.patch("ticker_desk.fetch_pivot_data", return_value={}), \
                mock.patch("ticker_desk.session_drift_pct", return_value=None), \
                mock.patch.object(shadow_universe, "_atr", return_value=(1.0, 1.0)), \
                mock.patch.object(shadow_universe, "_bars_from_cache", return_value=[]):
            bundle = shadow_universe._default_fetch("XLF")
        self.assertEqual(entered, ["tickers"])
        self.assertFalse(fetch.call_args.kwargs["note_session"])
        self.assertEqual(bundle["spot"], 100.0)

        entered.clear()
        with mock.patch.object(yf_client, "ticker_scope", ticker_scope), \
                mock.patch(
                    "data_engineer._fetch_contract_quote",
                    return_value={"error": "missing"},
                ):
            shadow_universe._fetch_mark({
                "ticker": "TLT",
                "expiration": "2026-12-18",
                "strike": 90,
                "direction": "CALL",
            })
        self.assertEqual(entered, ["tickers"])

    def _send_scoped(self, scope, url, status):
        with scope():
            return self._send(url, status)


if __name__ == "__main__":
    unittest.main()
