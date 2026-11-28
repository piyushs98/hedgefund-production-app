"""A late boot runs today's prep once, before the scan, and does not repeat it."""

import os
import tempfile
import unittest
from datetime import datetime
from unittest import mock

import pytz

import fill_accounting as fa
import master_bot
import midday_delta
import night_mode
import pre_market_meeting

CHICAGO = pytz.timezone("America/Chicago")
EASTERN = pytz.timezone("America/New_York")


def _pair(hour: int, minute: int):
    ct = CHICAGO.localize(datetime(2026, 11, 16, hour, minute))
    return ct.astimezone(EASTERN), ct


class TestHarvestKeyFeeding(unittest.TestCase):
    def test_trading_morning_uses_today_not_the_next_premarket(self):
        now = EASTERN.localize(datetime(2026, 11, 16, 10, 43))
        self.assertEqual(night_mode.harvest_key_feeding(now, set()), "2026-11-16")

    def test_before_the_open_still_uses_the_upcoming_premarket(self):
        now = EASTERN.localize(datetime(2026, 11, 16, 8, 0))
        self.assertEqual(night_mode.harvest_key_feeding(now, set()), "2026-11-16")

    def test_friday_night_still_feeds_monday(self):
        now = EASTERN.localize(datetime(2026, 11, 13, 20, 0))
        self.assertEqual(night_mode.harvest_key_feeding(now, set()), "2026-11-16")


class TestCatchUpPrep(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.baseline = os.path.join(self.tmp.name, "session_baseline.json")
        fa.reset_session_for_tests()
        night_mode.reset_for_tests()
        self.harvest = mock.patch.object(master_bot, "run_night_harvest")
        self.brief = mock.patch.object(
            master_bot, "generate_morning_briefing", return_value="BRIEF"
        )
        self.already = mock.patch.object(
            night_mode, "already_harvested", return_value=False
        )
        self.mark = mock.patch.object(night_mode, "mark_harvested")
        self.key = mock.patch.object(
            night_mode, "harvest_key_feeding", return_value="2026-11-16"
        )
        self.base_path = mock.patch.object(midday_delta, "BASELINE_PATH", self.baseline)
        self.harvest.start()
        self.brief.start()
        self.already.start()
        self.mark.start()
        self.key.start()
        self.base_path.start()

    def tearDown(self):
        self.base_path.stop()
        self.key.stop()
        self.mark.stop()
        self.already.stop()
        self.brief.stop()
        self.harvest.stop()
        fa.reset_session_for_tests()
        night_mode.reset_for_tests()
        self.tmp.cleanup()

    def _state(self):
        return {
            "morning_macro_context": "",
            "last_briefing_date": None,
            "heartbeat_prep_date": None,
            "prep_skip_logged": False,
        }

    def test_0943_runs_harvest_then_one_late_brief(self):
        et, ct = _pair(9, 43)
        state = self._state()
        master_bot.catch_up_late_prep(et, ct, state)
        master_bot.run_night_harvest.assert_called_once_with(include_futures=False)
        night_mode.mark_harvested.assert_called_once()
        master_bot.generate_morning_briefing.assert_called_once_with(
            banner="LATE PREP at 09:43 CT (missed 08:15)"
        )
        self.assertEqual(state["morning_macro_context"], "BRIEF")
        self.assertEqual(state["last_briefing_date"], et.date())
        line = fa.format_session_line(
            equity_fill=1, peak_deployed=0, open_value=0, bp=1, now=ct,
        )
        self.assertIn("prep_time 09:43", line)
        self.assertIn("prep_late=true", line)
        self.assertTrue(line.split("|")[21].startswith("earnings="))

    def test_second_call_does_not_brief_or_harvest_again(self):
        et, ct = _pair(9, 43)
        state = self._state()
        master_bot.catch_up_late_prep(et, ct, state)
        master_bot.catch_up_late_prep(et, ct, state)
        master_bot.run_night_harvest.assert_called_once()
        master_bot.generate_morning_briefing.assert_called_once()

    def test_restart_after_ontime_prep_does_not_run_again(self):
        midday_delta.save_baseline({
            "date": "2026-11-16",
            "tickers": {},
            "morning_briefing": "on-time brief",
            "prep_done": True,
            "prep_late": False,
            "prep_time": "08:15",
        })
        fa.reset_session_for_tests()
        et, ct = _pair(11, 0)
        state = self._state()
        master_bot.catch_up_late_prep(et, ct, state)
        master_bot.run_night_harvest.assert_not_called()
        master_bot.generate_morning_briefing.assert_not_called()
        self.assertEqual(state["morning_macro_context"], "")
        line = fa.format_session_line(
            equity_fill=1, peak_deployed=0, open_value=0, bp=1, now=ct,
        )
        self.assertIn("prep_time 08:15", line)
        self.assertIn("prep_late=false", line)

    def test_1445_and_the_scheduled_window_do_not_late_prep(self):
        for hour, minute in ((8, 20), (14, 45), (15, 0)):
            et, ct = _pair(hour, minute)
            master_bot.catch_up_late_prep(et, ct, self._state())
        master_bot.run_night_harvest.assert_not_called()
        master_bot.generate_morning_briefing.assert_not_called()

    def test_harvest_already_done_still_briefs_once(self):
        night_mode.already_harvested.return_value = True
        et, ct = _pair(9, 43)
        master_bot.catch_up_late_prep(et, ct, self._state())
        master_bot.run_night_harvest.assert_not_called()
        master_bot.generate_morning_briefing.assert_called_once()

    def test_session_line_without_prep_stays_22_fields(self):
        fa.reset_session_for_tests()
        line = fa.format_session_line(
            equity_fill=1,
            peak_deployed=0,
            open_value=0,
            bp=1,
            now=CHICAGO.localize(datetime(2026, 8, 25, 14, 45)),
        )
        self.assertEqual(len(line.split("|")), 22)

    def test_stored_prep_survives_a_fresh_process_memory(self):
        midday_delta.save_baseline({
            "date": "2026-11-16",
            "morning_briefing": "late",
            "prep_done": True,
            "prep_late": True,
            "prep_time": "09:43",
        })
        fa.reset_session_for_tests()
        line = fa.format_session_line(
            equity_fill=1,
            peak_deployed=0,
            open_value=0,
            bp=1,
            now=CHICAGO.localize(datetime(2026, 11, 16, 14, 45)),
        )
        self.assertIn("prep_time 09:43", line)
        self.assertTrue(line.endswith("prep_late=true"))


class TestLateBanner(unittest.TestCase):
    def test_banner_is_the_first_line_of_the_one_post(self):
        sent = []

        def _send(message, critical=False, **_kwargs):
            sent.append(message)
            return True

        with mock.patch.object(pre_market_meeting, "get_overnight_data", return_value="tape"), \
             mock.patch.object(pre_market_meeting.llm_chain, "generate_text", return_value="model text"), \
             mock.patch.object(pre_market_meeting.broadcaster, "send_discord_alert", side_effect=_send), \
             mock.patch("midday_delta.store_morning_briefing"), \
             mock.patch("shadow_news.brief_line", return_value=""), \
             mock.patch("shadow_regime.brief_prior_line", return_value=""):
            text = pre_market_meeting.generate_morning_briefing(
                banner="LATE PREP at 09:43 CT (missed 08:15)"
            )
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0].startswith("LATE PREP at 09:43 CT (missed 08:15)\n"))
        self.assertIn("model text", text)
        self.assertEqual(text, sent[0])


if __name__ == "__main__":
    unittest.main()
