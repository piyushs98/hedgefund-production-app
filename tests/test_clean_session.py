"""CLEAN on SESSION_FINAL follows the 2026-11-25 extension rules."""

import os
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest import mock
from zoneinfo import ZoneInfo

import config
import fill_accounting as fa
import reliability
import shadow_reconcile
import virtual_broker as vb

CT = ZoneInfo("America/Chicago")
DAY = datetime(2026, 11, 16, 12, 0, tzinfo=CT).date()


def _at(hour: int, minute: int) -> datetime:
    return datetime(2026, 11, 16, hour, minute, tzinfo=CT)


def _on(day: date, hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=CT)


def _exits(day: date) -> None:
    minute = 8 * 60 + 30
    end = 14 * 60 + 55
    while minute <= end:
        reliability.note_exit_pass(_on(day, minute // 60, minute % 60))
        minute += 5


# Start clocks from the scan ids in the bot logs. Nov 19 has none.
_NOV30_STARTS = (
    (8, 45, 21), (9, 17, 23), (9, 49, 25), (10, 21, 29), (10, 53, 49),
    (11, 26, 9), (11, 58, 25), (12, 30, 34), (13, 2, 54), (13, 35, 8),
    (14, 7, 17), (14, 39, 29),
)
_DEC1_STARTS = (
    (8, 45, 16), (9, 17, 17), (9, 49, 34), (10, 22, 0), (10, 54, 24),
    (11, 30, 55), (12, 3, 53), (12, 38, 12), (13, 12, 4), (13, 45, 50),
    (14, 18, 26), (14, 55, 28),
)
_NOV18_STARTS = (
    (8, 45, 35), (9, 17, 35), (9, 49, 42), (10, 22, 10), (10, 54, 9),
)
# Completion clocks stored for Dec 1. The 12th is 14:57:21.
_DEC1_COMPLETIONS = (
    (8, 47, 7), (9, 19, 13), (9, 51, 29), (10, 23, 54), (10, 56, 19),
    (11, 32, 50), (12, 6, 41), (12, 40, 51), (13, 14, 22), (13, 47, 45),
    (14, 20, 36), (14, 57, 21),
)


def _mark_day(*, scans: int = 12, zero_fetch: int = 0, skip_exits=(), skip_slots=(), extra=()) -> None:
    zeros_left = zero_fetch
    skipped_slots = set(skip_slots)
    for index in range(scans):
        minute = 8 * 60 + 45 + 30 * index
        if minute in skipped_slots:
            continue
        fetched = 10
        if zeros_left:
            fetched = 0
            zeros_left -= 1
        reliability.note_completed_scan(_at(minute // 60, minute % 60), fetched, 10)
    for hour, minute in extra:
        reliability.note_completed_scan(_at(hour, minute), 10, 10)
    minute = 8 * 60 + 30
    end = 14 * 60 + 55
    skipped = set(skip_exits)
    while minute <= end:
        if minute not in skipped:
            reliability.note_exit_pass(_at(minute // 60, minute % 60))
        minute += 5
    reliability.seal_ledger()


class CleanSessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "news.db")
        self.patch = mock.patch.object(config, "NEWS_DB_PATH", self.db)
        self.patch.start()
        sqlite3.connect(self.db).close()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_twelve_scans_and_tight_exits_are_clean(self):
        _mark_day()
        self.assertEqual(reliability.clean_field(DAY), "CLEAN yes")

    def test_a_fifteen_minute_exit_gap_still_passes(self):
        _mark_day(skip_exits={8 * 60 + 35, 8 * 60 + 40})
        self.assertEqual(reliability.clean_field(DAY), "CLEAN yes")

    def test_a_short_scan_count_fails(self):
        _mark_day(scans=11)
        text = reliability.clean_field(DAY)
        self.assertEqual(text, "CLEAN no scans 11/12")
        self.assertNotIn("exit gap", text)

    def test_an_extra_scan_does_not_fail(self):
        _mark_day(extra=[(11, 30), (14, 45)])
        self.assertEqual(reliability.clean_field(DAY), "CLEAN yes")

    def test_a_forty_five_minute_scan_gap_passes(self):
        _mark_day(skip_slots={11 * 60 + 45}, extra=[(11, 30)])
        self.assertEqual(reliability.clean_field(DAY), "CLEAN yes")

    def test_a_gap_over_forty_five_minutes_fails(self):
        _mark_day(skip_slots={11 * 60 + 15}, extra=[(11, 31)])
        self.assertEqual(reliability.clean_field(DAY), "CLEAN no gap 46 min 10:45-11:31")

    def test_skipping_one_scan_reports_the_count_and_the_gap(self):
        _mark_day(skip_slots={11 * 60 + 15})
        self.assertEqual(
            reliability.clean_field(DAY),
            "CLEAN no scans 11/12; gap 60 min 10:45-11:45",
        )

    def test_a_sixty_minute_tail_gap_fails(self):
        _mark_day(skip_slots={14 * 60 + 15}, extra=[(14, 45)])
        self.assertEqual(reliability.clean_field(DAY), "CLEAN no gap 60 min 13:45-14:45")

    def test_a_first_scan_after_nine_fails(self):
        _mark_day(skip_slots={8 * 60 + 45}, extra=[(9, 1)])
        self.assertEqual(reliability.clean_field(DAY), "CLEAN no first scan 09:01")

    def test_a_first_scan_at_nine_passes(self):
        _mark_day(skip_slots={8 * 60 + 45}, extra=[(9, 0)])
        self.assertEqual(reliability.clean_field(DAY), "CLEAN yes")

    def test_scans_outside_the_window_do_not_count(self):
        _mark_day(scans=11, extra=[(8, 30), (15, 10)])
        text = reliability.clean_field(DAY)
        self.assertEqual(text, "CLEAN no scans 11/12")
        self.assertNotIn("15:10", text)
        self.assertNotIn("08:30", text)

    def test_fourteen_fifty_five_counts_inside_the_window(self):
        _mark_day(skip_slots={14 * 60 + 15}, extra=[(14, 55)])
        self.assertEqual(
            reliability.clean_field(DAY),
            "CLEAN no gap 70 min 13:45-14:55",
        )

    def test_fourteen_fifty_six_is_outside_the_window(self):
        _mark_day(scans=11, extra=[(14, 56)])
        text = reliability.clean_field(DAY)
        self.assertEqual(text, "CLEAN no scans 11/12")
        self.assertNotIn("14:56", text)

    def test_november_16_drift_passes(self):
        _mark_day(scans=0, extra=[
            (8, 45), (9, 17), (9, 50), (10, 22), (10, 54), (11, 31),
            (12, 3), (12, 36), (13, 9), (13, 42), (14, 14), (14, 50),
        ])
        self.assertEqual(reliability.clean_field(DAY), "CLEAN yes")

    def test_november_23_drift_passes(self):
        _mark_day(scans=0, extra=[
            (8, 45), (9, 17), (9, 50), (10, 23), (10, 55), (11, 31),
            (12, 3), (12, 35), (13, 8), (13, 40), (14, 13), (14, 45),
        ])
        self.assertEqual(reliability.clean_field(DAY), "CLEAN yes")

    def test_an_exit_gap_over_fifteen_minutes_fails(self):
        _mark_day(skip_exits={10 * 60, 10 * 60 + 5, 10 * 60 + 10})
        text = reliability.clean_field(DAY)
        self.assertIn("CLEAN no exit gap 20 min 09:55-10:15", text)
        self.assertNotIn("scans ", text)

    def test_a_zero_of_ten_scan_fails(self):
        _mark_day(zero_fetch=1)
        self.assertEqual(reliability.clean_field(DAY), "CLEAN no scan 0/10 x1")

    def test_a_ledger_edit_after_the_seal_fails(self):
        _mark_day()
        with sqlite3.connect(self.db) as conn:
            conn.execute(
                """CREATE TABLE trade_history (
                    id INTEGER PRIMARY KEY,
                    closed_at TEXT,
                    ticker TEXT,
                    notes TEXT,
                    pnl REAL
                )"""
            )
            conn.execute(
                """INSERT INTO trade_history
                       (closed_at, ticker, notes, pnl)
                   VALUES ('2026-11-16T15:00:00+00:00', 'GOOGL', 'EXIT:STOP_LOSS', -1)"""
            )
        text = reliability.clean_field(DAY)
        self.assertIn("ledger edited after the last bot mark", text)

    def test_a_missing_day_is_not_clean(self):
        text = reliability.clean_field(DAY)
        self.assertIn("scans 0/12", text)
        self.assertIn("exit gap 385 min 08:30-14:55", text)
        self.assertIn("no bot seal", text)

    def test_an_undelivered_critical_is_named(self):
        _mark_day()
        same = datetime(2026, 11, 16, 16, 0, tzinfo=timezone.utc).isoformat()
        later = datetime(2026, 11, 16, 17, 0, tzinfo=timezone.utc).isoformat()
        other = datetime(2026, 11, 15, 16, 0, tzinfo=timezone.utc).isoformat()
        with sqlite3.connect(self.db) as conn:
            conn.executemany(
                """INSERT INTO discord_outbox
                       (body, created_at, critical, delivered_at)
                   VALUES (?, ?, ?, ?)""",
                [
                    ("CRITICAL: MARK FAILED IWM 269C", same, 1, None),
                    ("CRITICAL: a|b\nsecond", later, 1, None),
                    ("CRITICAL: delivered one", later, 1, later),
                    ("scan note not critical", later, 0, None),
                    ("CRITICAL: yesterday", other, 1, None),
                ],
            )
        text = reliability.clean_field(DAY)
        self.assertIn("undelivered CRITICAL: CRITICAL: MARK FAILED IWM 269C", text)
        self.assertIn("undelivered CRITICAL: CRITICAL: a b second", text)
        self.assertNotIn("delivered one", text)
        self.assertNotIn("scan note", text)
        self.assertNotIn("yesterday", text)
        self.assertNotIn("|", text)

    def test_a_delivered_critical_stays_clean(self):
        _mark_day()
        now = datetime(2026, 11, 16, 18, 0, tzinfo=timezone.utc).isoformat()
        with sqlite3.connect(self.db) as conn:
            conn.execute(
                """INSERT INTO discord_outbox
                       (body, created_at, critical, delivered_at)
                   VALUES (?, ?, 1, ?)""",
                ("CRITICAL: EOD FORCED CLOSE IWM", now, now),
            )
        self.assertEqual(reliability.clean_field(DAY), "CLEAN yes")

    def test_rehearsal_against_the_live_database_is_named(self):
        _mark_day()
        with mock.patch.object(reliability, "_rehearsal_hitting_live_db", return_value=True):
            text = reliability.clean_field(DAY)
        self.assertIn("simulated edit of the production database", text)

    def test_session_final_carries_clean_and_the_session_line_does_not(self):
        patches = [
            mock.patch.object(vb, "DB_PATH", self.db),
            mock.patch("tracker_agent.load_active_trades", return_value=[]),
            mock.patch("broadcaster.send_discord_alert", return_value=True),
        ]
        for patch in patches:
            patch.start()
        try:
            vb.reset_book_for_tests()
            fa.reset_session_for_tests()
            vb.ensure_ledger()
            _mark_day()
            when = datetime(2026, 11, 16, 21, 0, tzinfo=CT)
            shadow_reconcile.reconcile_session(when, holidays=())
        finally:
            for patch in reversed(patches):
                patch.stop()
            vb.reset_book_for_tests()
            fa.reset_session_for_tests()
        with sqlite3.connect(self.db) as conn:
            rows = conn.execute(
                "SELECT kind, line FROM session_lines WHERE session_date=?",
                (DAY.isoformat(),),
            ).fetchall()
        self.assertEqual([row[0] for row in rows], ["final"])
        self.assertIn("|CLEAN yes", rows[0][1])
        self.assertTrue(rows[0][1].startswith("SESSION_FINAL|"))

    def test_recorded_nov_30_and_dec_1_starts_pass_the_new_clause(self):
        nov30 = date(2026, 11, 30)
        dec1 = date(2026, 12, 1)
        self.assertEqual(
            reliability.scan_clause_v2([_on(nov30, *item) for item in _NOV30_STARTS], nov30),
            [],
        )
        self.assertEqual(
            reliability.scan_clause_v2([_on(dec1, *item) for item in _DEC1_STARTS], dec1),
            [],
        )

    def test_november_18_and_19_fail_the_new_clause(self):
        nov18 = date(2026, 11, 18)
        reasons = reliability.scan_clause_v2(
            [_on(nov18, *item) for item in _NOV18_STARTS], nov18
        )
        self.assertIn("gap 200.8 min 10:54-14:15", reasons)
        self.assertIn("no scan after 14:00", reasons)
        self.assertEqual(
            reliability.scan_clause_v2([], date(2026, 11, 19)),
            ["first scan missing", "no scan after 14:00"],
        )

    def test_december_1_is_not_rescored(self):
        day = date(2026, 12, 1)
        for hour, minute, second in _DEC1_COMPLETIONS:
            reliability.note_completed_scan(_on(day, hour, minute, second), 10, 10)
        _exits(day)
        reliability.seal_ledger()
        self.assertEqual(reliability.clean_field(day), "CLEAN no scans 11/12")

    def test_december_2_accepts_the_december_1_start_clocks(self):
        day = date(2026, 12, 2)
        for hour, minute, second in _DEC1_STARTS:
            start = _on(day, hour, minute, second)
            reliability.note_scan_started(start)
            reliability.note_completed_scan(start + timedelta(minutes=2), 10, 10)
        _exits(day)
        reliability.seal_ledger()
        self.assertEqual(reliability.clean_field(day), "CLEAN yes")
