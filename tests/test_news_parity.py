"""The scorer receives the measured placeholder. Nightly headlines stay shadow."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from unittest import mock

import master_bot
import news_memory
import scoring_engine
import shadow_reconcile

# Nov 17 08:46 CT SPY. These ten rows were already in the database.
# ES=F sentiment_score was -1.9418436. Direction was PUT.
_NOV17_SPY = [
    ("2026-11-16 21:01:08", "24/7 Wall St.",
     "Berkshire Hathaway Hits an All-Time High: Here’s What $10,000 Invested a Year Ago Is Worth Now"),
    ("2026-11-16 21:01:08", "GuruFocus.com",
     "ETFs Are Net Sellers of Analog Devices (ADI) on Thursday"),
    ("2026-11-16 21:01:08", "GuruFocus.com",
     "ETFs Are Net Sellers of Deere (DE) on Nov. 12"),
    ("2026-11-16 21:01:08", "GuruFocus.com",
     "ETFs Are Net Sellers of Qualcomm (QCOM) on Nov. 12"),
    ("2026-11-16 21:01:08", "MT Newswires",
     "Exchange-Traded Funds, Equity Futures Lower Pre-Bell Monday Amid Weakness in AI-Linked Stocks"),
    ("2026-11-16 21:01:08", "24/7 Wall St.",
     "Hedge Funds Are Dumping Leverage at a Pace Last Seen in March 2020. A 63-Year-Old Who Moved His 401(k) to Cash Then Would Have Missed a 51.5% Rally. Here’s the Math"),
    ("2026-11-16 21:01:08", "GuruFocus.com",
     "Monolithic Power (MPWR) Sees $56.7 Million in Net ETF Selling on Nov. 12"),
    ("2026-11-16 21:01:08", "Zacks",
     "Pre-Markets Lower as Puzzle Pieces Sorted"),
    ("2026-11-16 21:01:08", "GuruFocus.com",
     "SPDR S&P 500 ETF (SPY) Sells Apple and Nvidia on Thursday"),
    ("2026-11-16 21:01:08", "24/7 Wall St.",
     "Stock Market Today: Nasdaq-100 Sinks 1% as Nvidia Faces Its First Earnings Without Jensen Huang"),
]
_FUTURES = -1.9418436
_PLACEHOLDER = "No recent headlines or historical news found."


def _headlines(rows) -> str:
    return "\n".join(f"- [{ts}] {title} ({pub})" for ts, pub, title in rows)


class TestEnsureNewsContext(unittest.TestCase):
    def test_database_headlines_do_not_reach_the_scorer_and_yahoo_is_not_called(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "news.db")
        with mock.patch.object(news_memory, "DB_PATH", path), \
                mock.patch.object(master_bot.yf, "Ticker") as ticker:
            self.assertTrue(news_memory.save_headline(
                "SPY", "Macro", "Reuters", "SPY SURGES ON A RECORD BEAT", shadow=True
            ))
            text = master_bot.ensure_news_context("SPY")
        ticker.assert_not_called()
        self.assertEqual(text, _PLACEHOLDER)
        self.assertNotIn("SURGES", text)
        with sqlite3.connect(path) as conn:
            shadow = conn.execute(
                "SELECT shadow FROM headlines WHERE ticker='SPY'"
            ).fetchone()[0]
        self.assertEqual(shadow, 1)

    def test_futures_row_is_not_tagged_shadow(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "news.db")
        with mock.patch.object(news_memory, "DB_PATH", path):
            news_memory.save_headline(
                "ES=F", "Macro", "Yahoo Finance", "S&P futures", sentiment_score=-1.5
            )
            with sqlite3.connect(path) as conn:
                shadow = conn.execute(
                    "SELECT shadow FROM headlines WHERE ticker='ES=F'"
                ).fetchone()[0]
        self.assertEqual(shadow, 0)

    def test_boot_check_passes_on_the_placeholder(self):
        names = ["SPY", "QQQ", "IWM", "AAPL", "MSFT", "NVDA", "AMZN", "META", "GOOGL", "TSLA"]
        with mock.patch.object(master_bot, "get_historical_context", return_value=""):
            self.assertTrue(master_bot.check_news_parity(names))

    def test_boot_check_pages_and_fails_closed(self):
        with mock.patch.object(master_bot, "ensure_news_context", return_value="A headline"), \
                mock.patch("broadcaster.send_discord_alert") as send:
            ok = master_bot.check_news_parity(["SPY"])
        self.assertFalse(ok)
        self.assertTrue(send.called)
        self.assertIn("NEWS PARITY BROKEN", send.call_args.args[0])
        self.assertTrue(send.call_args.kwargs.get("critical"))


class TestSessionFinalAlarm(unittest.TestCase):
    def test_news_ok_pages_and_news_blocked_does_not(self):
        with mock.patch("broadcaster.send_discord_alert") as send:
            shadow_reconcile._alarm_if_news_on("SESSION|v|2026-11-17|news=ok|futures=ok")
        self.assertIn("NEWS PARITY BROKEN", send.call_args.args[0])
        send.reset_mock()
        with mock.patch("broadcaster.send_discord_alert") as send2:
            shadow_reconcile._alarm_if_news_on("SESSION|v|2026-11-16|news=blocked|futures=blocked")
        send2.assert_not_called()


class TestNov17SpyDryScore(unittest.TestCase):
    def test_after_matches_the_placeholder_and_the_lexicon_is_zero(self):
        before, before_m, _ = scoring_engine.score_sentiment(
            _headlines(_NOV17_SPY), "", _FUTURES, direction_sign=-1.0
        )
        after, after_m, _ = scoring_engine.score_sentiment(
            _PLACEHOLDER, "", _FUTURES, direction_sign=-1.0
        )
        off, off_m, _ = scoring_engine.score_sentiment(
            _PLACEHOLDER, "", _FUTURES, direction_sign=-1.0
        )
        # Logged subs line: T=51.86 S=8.12 final=60.0 dir=PUT.
        self.assertEqual(before_m["S"], 8.12)
        self.assertEqual(before_m["headline_count"], 10)
        self.assertEqual(after_m["S"], 4.69)
        self.assertEqual(after_m["S"], off_m["S"])
        self.assertEqual(after, off)
        self.assertEqual(after_m["bullish_hits"], 0)
        self.assertEqual(after_m["bearish_hits"], 0)
        self.assertEqual(after_m["news_aligned"], 0.0)
        self.assertEqual(after_m["futures_aligned"], 1.0)
        self.assertEqual(after_m["headline_count"], 1)
        logged_t = 51.86
        self.assertEqual(round(logged_t + before, 1), 60.0)
        self.assertEqual(round(logged_t + after, 1), 56.5)


class TestLateHarvestSkipsFutures(unittest.TestCase):
    def test_include_futures_false_skips_the_futures_write_and_keeps_earnings(self):
        names = [
            "scrape_earnings_calendar",
            "fetch_overnight_futures",
            "scrape_tech_sector",
            "scrape_macro_finance",
            "scrape_politics_government",
            "scrape_gov_policy",
            "scrape_china_macro",
            "clear_expired_news",
        ]
        patches = [mock.patch.object(master_bot, name) for name in names]
        mocks = [p.start() for p in patches]
        self.addCleanup(lambda: [p.stop() for p in patches])
        with mock.patch("earnings_blackout.log_config"), \
                mock.patch("news_memory.purge_synthetic_innovation_rows"):
            master_bot.run_night_harvest(include_futures=False)
        by_name = dict(zip(names, mocks))
        by_name["fetch_overnight_futures"].assert_not_called()
        by_name["scrape_earnings_calendar"].assert_called_once()
        by_name["scrape_tech_sector"].assert_called_once()

    def test_evening_harvest_still_writes_futures(self):
        names = [
            "scrape_earnings_calendar",
            "fetch_overnight_futures",
            "scrape_tech_sector",
            "scrape_macro_finance",
            "scrape_politics_government",
            "scrape_gov_policy",
            "scrape_china_macro",
            "clear_expired_news",
        ]
        patches = [mock.patch.object(master_bot, name) for name in names]
        mocks = [p.start() for p in patches]
        self.addCleanup(lambda: [p.stop() for p in patches])
        with mock.patch("earnings_blackout.log_config"), \
                mock.patch("news_memory.purge_synthetic_innovation_rows"):
            master_bot.run_night_harvest()
        by_name = dict(zip(names, mocks))
        by_name["fetch_overnight_futures"].assert_called_once()
        by_name["scrape_earnings_calendar"].assert_called_once()
