"""Executor paths with a fake broker. The Webull SDK is not imported."""

from __future__ import annotations

import ast
import contextlib
import io
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import session_clock
from webull_exec.broker import AccountSuffixError, BrokerError, _position, choose_account, parse_positions
from webull_exec.clock import entry_block
from webull_exec.envfile import read_mode, set_mode_off
from webull_exec.kill import flatten, shutdown
from webull_exec.limits import (
    configured_stop_type,
    cumulative_loss_cap,
    daily_loss_limit,
    entry_limit_price,
    equity_line,
    floor_level,
    min_score,
    min_score_text,
    review_level,
    start_equity,
    stop_limit_price,
)
from webull_exec.notify import Notifier
from webull_exec.orders import entry_with_stop
from webull_exec.paper import PaperOpen
from webull_exec.store import Store
from webull_exec.engine import Engine, reconcile

ROOT = Path(__file__).resolve().parents[1]
BANNED = {
    "config",
    "position_exits",
    "scoring_engine",
    "signal_gate",
    "strike_selector",
    "virtual_broker",
    "master_bot",
    "reliability",
    "webull",
}


def _imported(node) -> list[str]:
    if isinstance(node, ast.Import):
        return [alias.name.split(".")[0] for alias in node.names]
    if isinstance(node, ast.ImportFrom) and node.module:
        return [node.module.split(".")[0]]
    return []


def ct(day: date, hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=session_clock.CHICAGO)


def paper(**overrides) -> PaperOpen:
    fields = dict(
        trade_id="t1",
        ticker="SPY",
        option_type="CALL",
        strike=500.0,
        expiration="2026-12-18",
        entry_ask=2.0,
        stop_loss=1.60,
        entry_score=85.0,
        quantity=1,
        entry_mid=1.90,
    )
    fields.update(overrides)
    return PaperOpen(**fields)


class FakeBroker:
    def __init__(self):
        self.holdings = []
        self.orders = {}
        self.placed = []
        self.cancelled = []
        self.reject_combo = False
        self.reject_stops = False
        self.reject_types = set()
        self.reject_all = False
        self.bid = 1.25
        self.ask = 2.00
        self.quote_time = "2026-12-02T16:00:00Z"
        self.autofill = False
        self.replaced = []
        self.cancel_attempts = []
        self.pending_for = None
        self.clock = None
        self.reject_cancel_pending = False
        self.reject_replace = False

    def positions(self):
        return list(self.holdings)

    def open_orders(self):
        return [row for row in self.orders.values() if row["status"] == "WORKING"]

    def order_status(self, client_order_id):
        raw = self.orders.get(client_order_id)
        if raw is None:
            return {
                "client_order_id": client_order_id,
                "status": "UNKNOWN",
                "filled_qty": 0,
                "avg_price": None,
            }
        row = dict(raw)
        until = row.get("pending_until")
        if until is not None and self.clock is not None and self.clock() < until:
            row["status"] = "PENDING"
        elif until is not None and str(row.get("status") or "").upper() == "PENDING":
            row["status"] = "SUBMITTED"
            self.orders[client_order_id]["status"] = "SUBMITTED"
        row.pop("pending_until", None)
        return row

    def place(self, orders, combo_id=None):
        self.placed.append((orders, combo_id))
        if self.reject_all or (self.reject_combo and any(o.get("combo_type") == "MASTER" for o in orders)):
            return {"ok": False, "error": "rejected", "status": 400}
        if self.reject_stops and any(o.get("order_type") == "STOP_LOSS_LIMIT" for o in orders):
            return {"ok": False, "error": "stop rejected", "status": 400}
        if any(o.get("order_type") in self.reject_types for o in orders):
            return {"ok": False, "error": "stop rejected", "status": 400}
        for order in orders:
            pending_until = None
            status = "WORKING"
            if self.pending_for is not None and self.clock is not None and order.get("side") == "BUY":
                pending_until = self.clock() + self.pending_for
                status = "PENDING"
            leg = (order.get("legs") or [{}])[0]
            self.orders[order["client_order_id"]] = {
                "client_order_id": order["client_order_id"],
                "status": status,
                "filled_qty": 0,
                "avg_price": None,
                "side": order["side"],
                "order_type": order.get("order_type"),
                "pending_until": pending_until,
                "ticker": order.get("symbol"),
                "strike": float(leg["strike_price"]) if leg.get("strike_price") is not None else None,
                "expiration": leg.get("option_expire_date"),
                "option_type": leg.get("option_type"),
            }
            if self.autofill and order["side"] == "BUY" and order["order_type"] == "LIMIT":
                self._fill_buy(order)
        return {"ok": True, "status": 200}

    def _fill_buy(self, order):
        row = self.orders[order["client_order_id"]]
        row["status"] = "FILLED"
        row["filled_qty"] = 1
        row["avg_price"] = float(order["limit_price"])
        leg = order["legs"][0]
        self.holdings.append({
            "ticker": order["symbol"],
            "option_type": leg["option_type"],
            "strike": float(leg["strike_price"]),
            "expiration": leg["option_expire_date"],
            "qty": 1,
            "symbol": "",
        })

    def fill_exit(self, client_order_id, price):
        row = self.orders[client_order_id]
        row["status"] = "FILLED"
        row["filled_qty"] = 1
        row["avg_price"] = price
        self.holdings = []

    def cancel(self, client_order_id):
        self.cancel_attempts.append(client_order_id)
        current = self.order_status(client_order_id)
        if str(current.get("status") or "").upper() in ("PENDING", "PENDING_SUBMIT") and self.reject_cancel_pending:
            return {
                "ok": False,
                "error": "OPENAPI_ORDER_CAN_NOT_BE_CANCEL_FOR_PENDING_SUBMIT",
                "status": 417,
            }
        self.cancelled.append(client_order_id)
        if client_order_id in self.orders:
            self.orders[client_order_id]["status"] = "CANCELLED"
            self.orders[client_order_id]["pending_until"] = None
            for pos in self.holdings:
                if pos.get("free_qty") == 0:
                    pos["free_qty"] = pos.get("qty") or 1
        return {"ok": True}

    def replace(self, client_order_id, modify):
        self.replaced.append((client_order_id, dict(modify)))
        if self.reject_replace:
            return {"ok": False, "error": "replace rejected", "status": 400}
        current = self.order_status(client_order_id)
        if str(current.get("status") or "").upper() in ("PENDING", "PENDING_SUBMIT"):
            return {"ok": False, "error": "pending", "status": 417}
        row = self.orders.get(client_order_id)
        if row is None:
            return {"ok": False, "error": "missing", "status": 404}
        row["order_type"] = modify.get("order_type") or row.get("order_type")
        if modify.get("limit_price") is not None:
            row["limit_price"] = modify["limit_price"]
        row["status"] = "WORKING"
        row["pending_until"] = None
        return {"ok": True, "status": 200}

    def snapshot_option(self, *_args):
        return {
            "bid": self.bid,
            "ask": self.ask,
            "quote_time": self.quote_time,
            "symbol": "SPY261218C00500000",
        }

    def snapshot_bid(self, *_args):
        return self.snapshot_option()["bid"]


class EngineCase(unittest.TestCase):
    def setUp(self):
        self._old_mode = os.environ.get("EXECUTION_MODE")
        self._old_stop = os.environ.get("WEBULL_STOP_TYPE")
        self._old_equity = os.environ.get("EXECUTOR_START_EQUITY")
        self._old_min_score = os.environ.get("EXECUTOR_MIN_SCORE")
        os.environ["EXECUTION_MODE"] = "sandbox"
        os.environ.pop("WEBULL_STOP_TYPE", None)
        os.environ.pop("EXECUTOR_START_EQUITY", None)
        os.environ.pop("EXECUTOR_MIN_SCORE", None)
        self.addCleanup(self._restore_mode)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.store = Store(root / "exec.db")
        self.broker = FakeBroker()
        self.paper = []
        self.closes = {}
        self.env = root / ".env"
        self.env.write_text("EXECUTION_MODE=sandbox\nOTHER=keep\n", encoding="utf-8")
        self.halt = root / "halt"
        self.engine = Engine(
            self.broker,
            self.store,
            Notifier(self.store, opener=lambda *_a, **_k: None),
            lambda: list(self.paper),
            lambda trade_id: self.closes.get(trade_id),
            env_path=self.env,
            halt_path=self.halt,
        )
        self.day = date(2026, 12, 2)

    def _restore_mode(self):
        if self._old_mode is None:
            os.environ.pop("EXECUTION_MODE", None)
        else:
            os.environ["EXECUTION_MODE"] = self._old_mode
        if self._old_stop is None:
            os.environ.pop("WEBULL_STOP_TYPE", None)
        else:
            os.environ["WEBULL_STOP_TYPE"] = self._old_stop
        if self._old_equity is None:
            os.environ.pop("EXECUTOR_START_EQUITY", None)
        else:
            os.environ["EXECUTOR_START_EQUITY"] = self._old_equity
        if self._old_min_score is None:
            os.environ.pop("EXECUTOR_MIN_SCORE", None)
        else:
            os.environ["EXECUTOR_MIN_SCORE"] = self._old_min_score

    def alerts(self):
        return [row["message"] for row in self.store.conn.execute("SELECT message FROM alerts")]

    def test_limits_and_mode_defaults(self):
        self.assertEqual(stop_limit_price(1.60), 1.47)
        self.assertEqual(configured_stop_type(), "STOP_LOSS_LIMIT")
        os.environ["WEBULL_STOP_TYPE"] = "STOP_LOSS"
        self.assertEqual(configured_stop_type(), "STOP_LOSS")
        os.environ["WEBULL_STOP_TYPE"] = "MARKET"
        self.assertEqual(configured_stop_type(), "STOP_LOSS_LIMIT")
        self.assertIsNone(entry_block(ct(self.day, 10, 0)))
        self.assertEqual(entry_block(ct(self.day, 13, 45)), "after_1345")
        self.assertEqual(entry_block(ct(date(2026, 11, 27), 10, 0)), "early_close")

    def test_quote_compare_is_logged_and_the_limit_adds_five_cents(self):
        self.engine.boot(ct(self.day, 9, 0))
        self.broker.autofill = True
        self.broker.bid = 1.70
        self.broker.ask = 2.00
        self.paper.append(paper(entry_bid=1.80))
        self.engine.tick(ct(self.day, 10, 0))
        buy = self.broker.placed[0][0][0]
        self.assertEqual(buy["limit_price"], "2.05")
        self.paper.clear()
        self.closes["t1"] = type("C", (), {"exit_bid": 2.40, "reason": "TIME_STOP"})()
        self.engine.tick(ct(self.day, 10, 5))
        self.assertTrue(self.broker.replaced)
        replaced_id, modify = self.broker.replaced[-1]
        self.assertEqual(replaced_id, self.store.intent("t1")["stop_client_order_id"])
        self.assertEqual(modify["order_type"], "LIMIT")
        self.assertEqual(modify["limit_price"], "2.40")
        self.assertEqual(self.store.intent("t1")["exit_client_order_id"], replaced_id)
        rows = self.store.conn.execute(
            """
            SELECT side, yahoo_bid, yahoo_ask, webull_bid, webull_ask, quote_time
            FROM quote_compares
            ORDER BY id
            """
        ).fetchall()
        self.assertEqual(rows[0]["side"], "entry")
        self.assertEqual(rows[0]["yahoo_bid"], 1.80)
        self.assertEqual(rows[0]["yahoo_ask"], 2.0)
        self.assertEqual(rows[0]["webull_bid"], 1.70)
        self.assertEqual(rows[0]["webull_ask"], 2.00)
        self.assertEqual(rows[0]["quote_time"], "2026-12-02T16:00:00Z")
        self.assertEqual(rows[1]["side"], "exit")
        self.assertEqual(rows[1]["yahoo_bid"], 2.40)
        self.assertIsNone(rows[1]["yahoo_ask"])
        self.assertEqual(rows[1]["webull_bid"], 1.70)
        self.assertEqual(rows[1]["webull_ask"], 2.00)

    def test_entry_is_a_plain_limit_and_the_stop_follows_the_fill(self):
        self.engine.boot(ct(self.day, 9, 0))
        self.broker.autofill = True
        self.paper.append(paper())
        self.engine.tick(ct(self.day, 10, 0))
        buy = self.broker.placed[0][0]
        self.assertEqual(len(buy), 1)
        self.assertEqual(buy[0]["combo_type"], "NORMAL")
        self.assertEqual(buy[0]["order_type"], "LIMIT")
        self.assertEqual(buy[0]["limit_price"], "2.05")
        self.assertEqual(buy[0]["time_in_force"], "DAY")
        self.assertEqual(buy[0]["quantity"], "1")
        self.assertNotIn("MASTER", [order.get("combo_type") for call in self.broker.placed for order in call[0]])
        stop = self.broker.placed[1][0][0]
        self.assertEqual(stop["combo_type"], "NORMAL")
        self.assertEqual(stop["order_type"], "STOP_LOSS_LIMIT")
        self.assertEqual(stop["side"], "SELL")
        self.assertEqual(stop["stop_price"], "1.60")
        self.assertEqual(stop["limit_price"], "1.47")
        self.assertEqual(stop["time_in_force"], "DAY")
        self.assertEqual(self.store.intent("t1")["state"], "protected")
        self.assertEqual(self.store.intent("t1")["combo"], 0)
        placed = len(self.broker.placed)
        self.engine.tick(ct(self.day, 10, 1))
        self.assertEqual(len(self.broker.placed), placed)

    def test_rejected_stop_does_not_send_the_other_type(self):
        self.engine.boot(ct(self.day, 9, 0))
        self.broker.reject_stops = True
        self.broker.autofill = True
        self.paper.append(paper())
        self.engine.tick(ct(self.day, 10, 0))
        stops = [call[0][0] for call in self.broker.placed if call[0][0]["side"] == "SELL"]
        self.assertEqual([order["order_type"] for order in stops], ["STOP_LOSS_LIMIT"])
        self.assertEqual(stops[0]["time_in_force"], "DAY")
        self.assertEqual(self.store.intent("t1")["state"], "filled_unprotected")
        self.assertTrue(any("POSITION WITHOUT BROKER STOP" in msg for msg in self.alerts()))
        placed = len(self.broker.placed)
        self.engine.tick(ct(self.day, 10, 1))
        self.assertEqual(len(self.broker.placed), placed)

    def test_both_stop_types_page_and_the_paper_exit_still_sells(self):
        self.engine.boot(ct(self.day, 9, 0))
        self.broker.reject_types = {"STOP_LOSS_LIMIT", "STOP_LOSS"}
        self.broker.autofill = True
        self.paper.append(paper())
        self.engine.tick(ct(self.day, 10, 0))
        self.assertEqual(self.store.intent("t1")["state"], "filled_unprotected")
        self.assertEqual(self.store.intent("t1")["miss_reason"], "no_broker_stop")
        self.assertTrue(any("POSITION WITHOUT BROKER STOP" in msg for msg in self.alerts()))
        placed = len(self.broker.placed)
        self.engine.tick(ct(self.day, 10, 1))
        self.assertEqual(len(self.broker.placed), placed)
        self.paper.clear()
        self.closes["t1"] = type("C", (), {"exit_bid": 2.40, "reason": "TIME_STOP"})()
        self.engine.tick(ct(self.day, 10, 2))
        sells = [
            call[0][0]
            for call in self.broker.placed
            if call[0][0]["side"] == "SELL" and call[0][0]["order_type"] == "LIMIT"
        ]
        self.assertEqual(sells[-1]["limit_price"], "2.40")
        self.assertEqual(self.store.intent("t1")["state"], "exiting")

    def test_stop_type_setting_still_sends_stop_loss_limit(self):
        os.environ["WEBULL_STOP_TYPE"] = "STOP_LOSS"
        self.engine.boot(ct(self.day, 9, 0))
        self.broker.autofill = True
        self.paper.append(paper())
        self.engine.tick(ct(self.day, 10, 0))
        stop = self.broker.placed[1][0][0]
        self.assertEqual(stop["order_type"], "STOP_LOSS_LIMIT")
        self.assertEqual(stop["time_in_force"], "DAY")
        self.assertEqual(stop["limit_price"], "1.47")
        self.assertEqual(self.store.intent("t1")["state"], "protected")

    def test_expiry_day_is_a_miss_with_no_order(self):
        self.engine.boot(ct(self.day, 9, 0))
        self.broker.autofill = True
        self.paper.append(paper(expiration=self.day.isoformat()))
        self.engine.tick(ct(self.day, 10, 0))
        self.assertEqual(self.broker.placed, [])
        self.assertEqual(self.store.intent("t1")["state"], "miss")
        self.assertEqual(self.store.intent("t1")["miss_reason"], "expiry-day")

    def test_unfilled_entry_is_a_miss_at_90s(self):
        self.engine.boot(ct(self.day, 9, 0))
        self.paper.append(paper())
        self.engine.tick(ct(self.day, 10, 0))
        self.engine.tick(ct(self.day, 10, 1))
        self.assertEqual(self.store.intent("t1")["state"], "working")
        self.assertFalse(self.broker.cancelled)
        self.engine.tick(ct(self.day, 10, 1, 30))
        self.assertEqual(self.store.intent("t1")["state"], "miss")
        self.assertEqual(self.store.intent("t1")["miss_reason"], "unfilled_90s")
        self.assertTrue(self.broker.cancelled)
        stored = self.store.conn.execute(
            "SELECT status, response_json FROM live_orders WHERE intent = 'entry'"
        ).fetchone()
        self.assertEqual(stored["status"], "CANCELLED")
        self.assertIn("CANCELLED", stored["response_json"])

    def test_skips(self):
        self.engine.boot(ct(self.day, 9, 0))
        cases = [
            paper(trade_id="low", entry_score=79.9),
            paper(trade_id="rich", entry_ask=7.51),
            paper(trade_id="other", ticker="IBM"),
        ]
        for row in cases:
            self.paper = [row]
            self.engine.tick(ct(self.day, 10, 0))
            self.assertEqual(self.store.intent(row.trade_id)["state"], "miss")
        self.assertEqual(self.broker.placed, [])
        self.paper = [paper(trade_id="ok", entry_ask=7.50)]
        self.broker.autofill = True
        self.engine.tick(ct(self.day, 10, 2))
        self.assertEqual(self.store.intent("ok")["state"], "protected")

    def test_no_entry_after_1345_or_on_early_close(self):
        self.engine.boot(ct(self.day, 9, 0))
        self.paper.append(paper())
        self.engine.tick(ct(self.day, 13, 45))
        self.assertEqual(self.broker.placed, [])
        self.engine.tick(ct(date(2026, 11, 27), 10, 0))
        self.assertEqual(self.broker.placed, [])

    def test_max_three_open(self):
        self.engine.boot(ct(self.day, 9, 0))
        self.broker.autofill = True
        self.paper = [paper(trade_id=f"p{i}") for i in range(4)]
        self.engine.tick(ct(self.day, 10, 0))
        states = [self.store.intent(f"p{i}")["state"] for i in range(4)]
        self.assertEqual(states[:3], ["protected", "protected", "protected"])
        self.assertEqual(states[3], "miss")
        self.assertEqual(self.store.intent("p3")["miss_reason"], "max_open")

    def test_rejected_order_is_not_retried(self):
        self.engine.boot(ct(self.day, 9, 0))
        self.broker.reject_all = True
        self.paper.append(paper())
        self.engine.tick(ct(self.day, 10, 0))
        self.assertEqual(self.store.intent("t1")["state"], "rejected")
        placed = len(self.broker.placed)
        self.engine.tick(ct(self.day, 10, 1))
        self.assertEqual(len(self.broker.placed), placed)

    def test_partial_below_one_contract_is_a_miss(self):
        self.engine.boot(ct(self.day, 9, 0))
        self.paper.append(paper())
        self.engine.tick(ct(self.day, 10, 0))
        buy_id = self.store.intent("t1")["entry_client_order_id"]
        self.broker.orders[buy_id]["status"] = "PARTIAL"
        self.broker.orders[buy_id]["filled_qty"] = 0
        self.engine.tick(ct(self.day, 10, 0, ).replace(minute=0, second=10) if False else ct(self.day, 10, 0))
        # Same timestamp still sees the partial on the next call.
        self.engine.tick(ct(self.day, 10, 0))
        self.assertEqual(self.store.intent("t1")["miss_reason"], "partial")

    def test_exit_reprices_and_critical_at_two_minutes(self):
        self.engine.boot(ct(self.day, 9, 0))
        self.broker.autofill = True
        self.paper.append(paper())
        self.engine.tick(ct(self.day, 10, 0))
        self.paper.clear()
        self.closes["t1"] = type("C", (), {"exit_bid": 2.40, "reason": "TIME_STOP"})()
        self.engine.tick(ct(self.day, 10, 5))
        stop_id = self.store.intent("t1")["stop_client_order_id"]
        self.assertEqual(self.broker.replaced[-1][0], stop_id)
        self.assertEqual(self.broker.replaced[-1][1]["limit_price"], "2.40")
        self.assertNotIn(stop_id, self.broker.cancelled)
        self.broker.bid = 2.10
        self.engine.tick(ct(self.day, 10, 6))
        self.assertIn(stop_id, self.broker.cancelled)
        repriced = [call for call in self.broker.placed if call[0][0]["order_type"] == "LIMIT" and call[0][0]["side"] == "SELL"][-1][0][0]
        self.assertEqual(repriced["limit_price"], "2.10")
        self.engine.tick(ct(self.day, 10, 7))
        self.assertTrue(any("still open 2 min" in msg for msg in self.alerts()))

    def test_flatten_and_sweep(self):
        self.engine.boot(ct(self.day, 9, 0))
        self.broker.autofill = True
        self.paper.append(paper())
        self.engine.tick(ct(self.day, 10, 0))
        self.engine.tick(ct(self.day, 14, 45))
        self.assertEqual(self.store.intent("t1")["state"], "exiting")
        self.broker.holdings.clear()
        exit_id = self.store.intent("t1")["exit_client_order_id"]
        self.broker.fill_exit(exit_id, 1.80)
        self.engine.tick(ct(self.day, 14, 50))
        line = equity_line(-20)
        msgs = self.alerts()
        self.assertIn(f"FLAT CONFIRMED (0 positions) {line}", msgs)
        self.assertIn(f"DAILY {self.day.isoformat()} {line}", msgs)
        self.assertFalse(any(msg.startswith("WEEKLY ") for msg in msgs))
        self.assertEqual(line, "equity $10,000 → $9,980 (-0.2%)")

    def test_sweep_names_an_open_position(self):
        self.engine.boot(ct(self.day, 14, 40))
        self.broker.holdings.append({
            "ticker": "SPY", "option_type": "CALL", "strike": 500.0,
            "expiration": "2026-12-18", "qty": 1, "symbol": "",
        })
        self.engine.boot_clearing = False
        self.engine.tick(ct(self.day, 14, 50))
        self.assertTrue(any("sweep still open" in msg and "SPY" in msg for msg in self.alerts()))

    def test_boot_flattens_and_criticals(self):
        self.broker.holdings.append({
            "ticker": "QQQ", "option_type": "PUT", "strike": 480.0,
            "expiration": "2026-12-18", "qty": 1, "symbol": "",
        })
        self.broker.orders["old"] = {"client_order_id": "old", "status": "WORKING", "filled_qty": 0, "avg_price": None}
        self.engine.boot(ct(self.day, 9, 0))
        self.assertIn("old", self.broker.cancelled)
        self.assertTrue(any(order[0][0]["side"] == "SELL" for order in self.broker.placed))
        self.assertTrue(any("boot found" in msg and "QQQ" in msg for msg in self.alerts()))

    def test_reconcile_mismatch(self):
        self.engine.boot(ct(self.day, 9, 0))
        self.broker.autofill = True
        self.paper.append(paper())
        self.engine.tick(ct(self.day, 10, 0))
        self.broker.holdings.clear()
        self.engine.tick(ct(self.day, 10, 2))
        self.assertTrue(any("without a broker position" in msg for msg in self.alerts()))

    def test_daily_stop_and_loss_cap(self):
        self.engine.boot(ct(self.day, 9, 0))
        self.store.add_realized("old", self.day.isoformat(), -400.0, -3.1)
        self.paper.append(paper())
        self.engine.tick(ct(self.day, 10, 0))
        self.assertEqual(self.store.intent("t1")["miss_reason"], "daily_stop")
        self.assertTrue(any("blocks new entries" in msg for msg in self.alerts()))
        self.assertTrue(any(
            line.endswith(
                "MISSED: SPY 2026-12-18 CALL 500 daily stop min_score 80 "
                "yahoo n/a/2.00 age n/a webull 1.25/2.00 age 0s"
            )
            for line in self.engine.notify.sent
        ))
        self.assertFalse(any(line.startswith("[WEBULL SANDBOX] ORDER:") for line in self.engine.notify.sent))
        self.store.add_realized("older", "2026-12-01", -600.0, -1.0)
        self.engine.tick(ct(self.day, 10, 1))
        self.assertEqual(self.store.get_control("disabled"), "1")
        self.assertEqual(self.env.read_text(encoding="utf-8").splitlines()[0], "EXECUTION_MODE=off")
        self.assertIn("OTHER=keep", self.env.read_text(encoding="utf-8"))
        self.assertTrue(self.halt.exists())

    def test_tracked_equity_defaults_to_10000(self):
        self.assertEqual(start_equity(), 10000.0)
        self.assertEqual(daily_loss_limit(), -450.0)
        self.assertEqual(cumulative_loss_cap(), -1000.0)
        self.assertEqual(review_level(), 8500.0)
        self.assertEqual(floor_level(), 7500.0)
        self.assertEqual(equity_line(0), "equity $10,000 → $10,000 (+0.0%)")
        self.assertEqual(equity_line(-1500), "equity $10,000 → $8,500 (-15.0%)")
        self.assertEqual(equity_line(-2500), "equity $10,000 → $7,500 (-25.0%)")
        self.assertEqual(equity_line(150), "equity $10,000 → $10,150 (+1.5%)")
        for bad in ("", "nope", "0", "-5"):
            os.environ["EXECUTOR_START_EQUITY"] = bad
            self.assertEqual(start_equity(), 10000.0, bad)
        os.environ["EXECUTOR_START_EQUITY"] = "20000"
        self.assertEqual(equity_line(0), "equity $20,000 → $20,000 (+0.0%)")
        self.assertEqual(daily_loss_limit(), -900.0)
        self.assertEqual(cumulative_loss_cap(), -2000.0)
        self.assertEqual(review_level(), 17000.0)
        self.assertEqual(floor_level(), 15000.0)

    def test_dollar_daily_stop_blocks_without_disabling(self):
        self.engine.boot(ct(self.day, 9, 0))
        self.store.add_realized("old", self.day.isoformat(), -450.0, -1.0)
        self.paper.append(paper())
        self.engine.tick(ct(self.day, 10, 0))
        self.assertEqual(self.store.intent("t1")["miss_reason"], "daily_stop")
        self.assertTrue(any("daily loss -450.00 blocks new entries" in msg for msg in self.alerts()))
        self.assertTrue(any("daily stop" in line for line in self.engine.notify.sent))
        self.assertIsNone(self.store.get_control("disabled"))
        self.assertFalse(self.halt.exists())
        self.assertEqual(self.env.read_text(encoding="utf-8").splitlines()[0], "EXECUTION_MODE=sandbox")

    def test_buying_power_stops_at_tracked_equity(self):
        self.engine.boot(ct(self.day, 9, 0))
        stamp = ct(self.day, 10, 0).astimezone(timezone.utc).replace(microsecond=0).isoformat()
        self.store.upsert_intent({
            "trade_id": "open1",
            "ticker": "QQQ",
            "option_type": "CALL",
            "strike": 400.0,
            "expiration": "2026-12-18",
            "entry_ask": 98.0,
            "stop_price": 80.0,
            "entry_score": 90.0,
            "state": "working",
            "entry_client_order_id": "w-open1",
            "combo": 0,
            "repriced": 0,
            "submitted_at": stamp,
        })
        self.paper.append(paper(
            trade_id="open1",
            ticker="QQQ",
            strike=400.0,
            expiration="2026-12-18",
            entry_ask=98.0,
            stop_loss=80.0,
            entry_score=90.0,
        ))
        self.paper.append(paper(trade_id="t-over", entry_ask=2.01))
        self.engine.tick(ct(self.day, 10, 0))
        self.assertEqual(self.store.intent("t-over")["miss_reason"], "buying_power")
        self.assertEqual(self.store.intent("open1")["state"], "working")
        self.assertFalse(any(call[0][0]["side"] == "BUY" for call in self.broker.placed))
        self.paper.append(paper(trade_id="t-fit", entry_ask=2.00))
        self.engine.tick(ct(self.day, 10, 0))
        self.assertEqual(self.store.intent("t-fit")["state"], "working")
        buys = [call for call in self.broker.placed if call[0][0]["side"] == "BUY"]
        self.assertEqual(len(buys), 1)
        self.assertEqual(buys[0][0][0]["limit_price"], "2.05")

    def test_review_at_8500_pages_and_the_loss_cap_disables(self):
        self.engine.boot(ct(self.day, 9, 0))
        self.store.add_realized("old", "2026-12-01", -1500.0, -1.0)
        self.engine.tick(ct(self.day, 10, 0))
        msgs = self.alerts()
        self.assertEqual(self.store.get_control("disabled"), "1")
        self.assertTrue(any("cumulative loss -1500.00 disables the executor" in msg for msg in msgs))
        self.assertTrue(any("account review equity $10,000 → $8,500 (-15.0%)" in msg for msg in msgs))
        self.assertFalse(any("account floor" in msg for msg in msgs))
        self.assertTrue(self.halt.exists())
        self.assertEqual(self.env.read_text(encoding="utf-8").splitlines()[0], "EXECUTION_MODE=off")
        self.assertIn("OTHER=keep", self.env.read_text(encoding="utf-8"))

    def test_floor_at_7500_disables_and_pages(self):
        self.engine.boot(ct(self.day, 9, 0))
        self.store.add_realized("old", "2026-12-01", -2500.0, -1.0)
        self.engine.tick(ct(self.day, 10, 0))
        msgs = self.alerts()
        self.assertEqual(self.store.get_control("disabled"), "1")
        self.assertTrue(any("cumulative loss -2500.00 disables the executor" in msg for msg in msgs))
        self.assertTrue(any("account floor equity $10,000 → $7,500 (-25.0%)" in msg for msg in msgs))
        self.assertFalse(any("account review" in msg for msg in msgs))
        self.assertTrue(self.halt.exists())
        self.assertEqual(self.env.read_text(encoding="utf-8").splitlines()[0], "EXECUTION_MODE=off")
        self.assertIn("OTHER=keep", self.env.read_text(encoding="utf-8"))

    def test_friday_sweep_posts_the_weekly_equity_line(self):
        friday = date(2026, 12, 4)
        self.assertEqual(friday.weekday(), 4)
        self.engine.boot(ct(friday, 14, 40))
        self.engine.tick(ct(friday, 14, 50))
        line = equity_line(0)
        week = ct(friday, 14, 50).strftime("%G-W%V")
        msgs = self.alerts()
        self.assertEqual(line, "equity $10,000 → $10,000 (+0.0%)")
        self.assertIn(f"FLAT CONFIRMED (0 positions) {line}", msgs)
        self.assertIn(f"DAILY {friday.isoformat()} {line}", msgs)
        self.assertIn(f"WEEKLY {week} {line}", msgs)

    def test_kill_switch(self):
        self.broker.orders["resting"] = {
            "client_order_id": "resting", "status": "WORKING", "filled_qty": 0, "avg_price": None,
        }
        self.broker.holdings.append({
            "ticker": "SPY", "option_type": "CALL", "strike": 500.0,
            "expiration": "2026-12-18", "qty": 1, "symbol": "",
        })
        shutdown(self.store, self.env, self.halt)
        flatten(self.broker, self.store, ct(self.day, 10, 0))
        self.assertEqual(self.store.get_control("killed"), "1")
        self.assertIn("EXECUTION_MODE=off", self.env.read_text(encoding="utf-8"))
        self.assertIn("OTHER=keep", self.env.read_text(encoding="utf-8"))
        self.assertIn("resting", self.broker.cancelled)
        self.assertTrue(any(order[0][0]["side"] == "SELL" for order in self.broker.placed))

    def test_heartbeat_skips_when_unset(self):
        calls = []
        notifier = Notifier(self.store, opener=lambda *_a, **_k: calls.append(1))
        notifier.heartbeat()
        self.assertEqual(calls, [])

    def test_client_id_is_stored_before_the_broker_call(self):
        self.engine.boot(ct(self.day, 9, 0))

        def boom(*_args, **_kwargs):
            raise RuntimeError("transport")

        self.broker.place = boom
        self.paper.append(paper())
        with self.assertRaises(RuntimeError):
            self.engine.tick(ct(self.day, 10, 0))
        rows = self.store.conn.execute("SELECT status FROM live_orders").fetchall()
        self.assertTrue(rows)
        self.assertTrue(all(row["status"] == "pending" for row in rows))

    def test_restart_flattens_and_does_not_chase_the_open_paper_trade(self):
        self.engine.boot(ct(self.day, 9, 0))
        self.paper.append(paper())
        self.engine.tick(ct(self.day, 10, 0))
        buys = [call for call in self.broker.placed if call[0][0]["side"] == "BUY"]
        restarted = Engine(
            self.broker,
            self.store,
            Notifier(self.store, opener=lambda *_a, **_k: None),
            lambda: list(self.paper),
            lambda trade_id: self.closes.get(trade_id),
            env_path=self.env,
            halt_path=self.halt,
        )
        restarted.boot(ct(self.day, 10, 5))
        restarted.tick(ct(self.day, 10, 6))
        later = [call for call in self.broker.placed if call[0][0]["side"] == "BUY"]
        self.assertEqual(len(later), len(buys))
        self.assertTrue(self.broker.cancelled)

    def test_trade_lines_are_one_each_and_keep_criticals(self):
        self.engine.boot(ct(self.day, 9, 0))
        self.broker.autofill = True
        self.paper.append(paper())
        self.engine.tick(ct(self.day, 10, 0))
        sent = self.engine.notify.sent
        self.assertIn(
            "[WEBULL SANDBOX] ORDER: SPY 2026-12-18 CALL 500 limit 2.05 score 85 "
            "min_score 80 yahoo n/a/2.00 age n/a webull 1.25/2.00 age 0s",
            sent,
        )
        self.assertIn("[WEBULL SANDBOX] FILLED: SPY 2026-12-18 CALL 500 fill 2.05 in 0s", sent)
        self.assertIn(
            "[WEBULL SANDBOX] STOP SET: SPY 2026-12-18 CALL 500 STOP_LOSS_LIMIT stop 1.60 limit 1.47",
            sent,
        )
        self.assertFalse(any("CRITICAL" in line for line in sent))
        self.paper.clear()
        self.closes["t1"] = type("C", (), {"exit_bid": 2.40, "reason": "TIME_STOP"})()
        self.engine.tick(ct(self.day, 10, 5))
        exit_id = self.store.intent("t1")["exit_client_order_id"]
        self.broker.fill_exit(exit_id, 2.40)
        self.engine.tick(ct(self.day, 10, 6))
        closed = [line for line in self.engine.notify.sent if " CLOSED:" in line]
        self.assertEqual(len(closed), 1)
        self.assertIn("exit 2.40 paper close pnl +$40.00 R +1.00", closed[0])
        self.assertIn("equity $10,000 → $10,040 (+0.4%)", closed[0])
        self.assertTrue(all(line.startswith("[WEBULL SANDBOX] ") for line in self.engine.notify.sent))
        self.assertTrue(all("\n" not in line for line in self.engine.notify.sent))

    def test_stop_fallback_is_not_sent(self):
        self.engine.boot(ct(self.day, 9, 0))
        self.broker.reject_types = {"STOP_LOSS_LIMIT"}
        self.broker.autofill = True
        self.paper.append(paper())
        self.engine.tick(ct(self.day, 10, 0))
        stops = [line for line in self.engine.notify.sent if " STOP SET:" in line]
        self.assertEqual(stops, [])
        self.assertTrue(any("POSITION WITHOUT BROKER STOP" in msg for msg in self.alerts()))
        kinds = [call[0][0]["order_type"] for call in self.broker.placed if call[0][0]["side"] == "SELL"]
        self.assertEqual(kinds, ["STOP_LOSS_LIMIT"])

    def test_stop_hit_closes_without_another_sell(self):
        self.engine.boot(ct(self.day, 9, 0))
        self.broker.autofill = True
        self.paper.append(paper())
        self.engine.tick(ct(self.day, 10, 0))
        stop_id = self.store.intent("t1")["stop_client_order_id"]
        self.broker.orders[stop_id]["status"] = "FILLED"
        self.broker.orders[stop_id]["filled_qty"] = 1
        self.broker.orders[stop_id]["avg_price"] = 1.55
        self.broker.holdings.clear()
        placed = len(self.broker.placed)
        self.engine.tick(ct(self.day, 10, 2))
        self.assertEqual(len(self.broker.placed), placed)
        self.assertEqual(self.store.intent("t1")["state"], "flat")
        closed = [line for line in self.engine.notify.sent if " CLOSED:" in line]
        self.assertEqual(len(closed), 1)
        self.assertIn("exit 1.55 stop hit pnl -$45.00 R -1.12", closed[0])

    def test_named_miss_reasons(self):
        self.engine.boot(ct(self.day, 9, 0))
        self.paper.append(paper(trade_id="low", entry_score=70))
        self.paper.append(paper(trade_id="rich", entry_ask=8))
        self.paper.append(paper(trade_id="today", expiration=self.day.isoformat()))
        self.engine.tick(ct(self.day, 10, 0))
        text = "\n".join(self.engine.notify.sent)
        self.assertIn("MISSED: SPY 2026-12-18 CALL 500 score below 80", text)
        self.assertIn("MISSED: SPY 2026-12-18 CALL 500 premium", text)
        self.assertIn("MISSED: SPY 2026-12-02 CALL 500 expiry-day", text)
        self.paper = [paper()]
        self.engine.tick(ct(self.day, 13, 45))
        self.assertIn("MISSED: SPY 2026-12-18 CALL 500 after 13:45", "\n".join(self.engine.notify.sent))
        self.assertEqual(self.broker.placed, [])
        self.engine.tick(ct(self.day, 13, 46))
        self.assertEqual(
            [line for line in self.engine.notify.sent if "after 13:45" in line],
            ["[WEBULL SANDBOX] MISSED: SPY 2026-12-18 CALL 500 after 13:45 "
             "min_score 80 yahoo n/a/2.00 age n/a webull 1.25/2.00 age 13500s"],
        )

    def test_min_score_defaults_to_80_and_sandbox_70_follows(self):
        self.assertEqual(min_score(), 80)
        self.assertEqual(min_score_text(), "80")
        os.environ["EXECUTOR_MIN_SCORE"] = "nope"
        self.assertEqual(min_score(), 80)
        os.environ["EXECUTOR_MIN_SCORE"] = "0"
        self.assertEqual(min_score(), 80)
        os.environ["EXECUTOR_MIN_SCORE"] = "70"
        self.assertEqual(min_score(), 70.0)
        self.assertEqual(min_score_text(), "70")
        self.engine.boot(ct(self.day, 9, 0))
        self.broker.autofill = True
        self.paper.append(paper(trade_id="ok70", entry_score=70))
        self.paper.append(paper(trade_id="low69", entry_score=69))
        self.engine.tick(ct(self.day, 10, 0))
        sent = "\n".join(self.engine.notify.sent)
        self.assertIn(
            "ORDER: SPY 2026-12-18 CALL 500 limit 2.05 score 70 min_score 70 ",
            sent,
        )
        self.assertIn("MISSED: SPY 2026-12-18 CALL 500 score below 70 min_score 70 ", sent)
        self.assertEqual(self.store.intent("low69")["miss_reason"], "score")
        self.assertNotEqual(self.store.intent("ok70")["state"], "miss")

    def test_unfilled_90s_line(self):
        self.engine.boot(ct(self.day, 9, 0))
        self.paper.append(paper())
        self.engine.tick(ct(self.day, 10, 0))
        self.engine.tick(ct(self.day, 10, 1, 30))
        self.assertIn(
            "[WEBULL SANDBOX] MISSED: SPY 2026-12-18 CALL 500 unfilled 90 s "
            "min_score 80 yahoo n/a/2.00 age n/a webull 1.25/2.00 age 90s",
            self.engine.notify.sent,
        )

    def _instant_sleep(self):
        clock = {"t": 0.0}

        def sleeper(seconds):
            clock["t"] += seconds

        self.engine._monotonic = lambda: clock["t"]
        self.engine._sleep = sleeper
        return clock

    def test_pending_entry_is_not_cancelled_for_60s(self):
        self.engine.boot(ct(self.day, 9, 0))
        self.when = ct(self.day, 10, 0)
        self.broker.clock = lambda: self.when
        self.broker.pending_for = timedelta(seconds=60)
        self.broker.reject_cancel_pending = True
        self.paper.append(paper())
        self.engine.tick(self.when)
        self.when = ct(self.day, 10, 0, 30)
        self.engine.tick(self.when)
        self.assertEqual(self.store.intent("t1")["state"], "working")
        self.assertEqual(self.broker.cancel_attempts, [])
        self.when = ct(self.day, 10, 1)
        self.engine.tick(self.when)
        self.assertEqual(self.store.intent("t1")["state"], "working")
        self.assertEqual(self.broker.cancel_attempts, [])
        buy_id = self.store.intent("t1")["entry_client_order_id"]
        self.assertEqual(self.broker.order_status(buy_id)["status"], "SUBMITTED")
        self.when = ct(self.day, 10, 2, 30)
        self.engine.tick(self.when)
        self.assertEqual(self.store.intent("t1")["state"], "miss")
        self.assertEqual(self.store.intent("t1")["miss_reason"], "unfilled_90s")
        self.assertIn(buy_id, self.broker.cancelled)

    def test_pending_past_four_minutes_pages_and_is_not_cancelled(self):
        self.engine.boot(ct(self.day, 9, 0))
        self.when = ct(self.day, 10, 0)
        self.broker.clock = lambda: self.when
        self.broker.pending_for = timedelta(seconds=300)
        self.broker.reject_cancel_pending = True
        self.paper.append(paper())
        self.engine.tick(self.when)
        self.when = ct(self.day, 10, 4)
        self.engine.tick(self.when)
        self.assertEqual(self.store.intent("t1")["state"], "working")
        self.assertEqual(self.broker.cancel_attempts, [])
        self.assertTrue(any("still PENDING" in msg for msg in self.alerts()))
        buy_id = self.store.intent("t1")["entry_client_order_id"]
        self._instant_sleep()
        self.assertFalse(self.engine._cancel_confirmed(buy_id, alarm="cancel-pending-test"))
        self.assertEqual(self.broker.cancelled, [])
        self.assertEqual(self.broker.cancel_attempts, [])
        self.assertTrue(any("cancel not confirmed" in msg for msg in self.alerts()))
        stored = self.store.conn.execute(
            "SELECT status, cancelled_at FROM live_orders WHERE client_order_id = ?",
            (buy_id,),
        ).fetchone()
        self.assertEqual(stored["status"], "PENDING")
        self.assertIsNone(stored["cancelled_at"])

    def test_exit_does_not_sell_while_the_stop_is_pending(self):
        self.engine.boot(ct(self.day, 9, 0))
        self.broker.autofill = True
        self.paper.append(paper())
        self.engine.tick(ct(self.day, 10, 0))
        stop_id = self.store.intent("t1")["stop_client_order_id"]
        self.broker.orders[stop_id]["status"] = "PENDING"
        self.broker.reject_cancel_pending = True
        self.broker.holdings[0]["free_qty"] = 0
        self._instant_sleep()
        self.paper.clear()
        self.closes["t1"] = type("C", (), {"exit_bid": 2.40, "reason": "TIME_STOP"})()
        placed = len(self.broker.placed)
        self.engine.tick(ct(self.day, 10, 5))
        self.assertEqual(len(self.broker.placed), placed)
        self.assertEqual(self.broker.cancelled, [])
        self.assertEqual(self.store.intent("t1")["state"], "exiting")
        self.assertIsNone(self.store.intent("t1")["exit_client_order_id"])
        self.assertTrue(any("cancel not confirmed" in msg for msg in self.alerts()))

    def test_replace_failure_cancels_then_sells_the_freed_qty(self):
        self.engine.boot(ct(self.day, 9, 0))
        self.broker.autofill = True
        self.broker.reject_replace = True
        self.paper.append(paper())
        self.engine.tick(ct(self.day, 10, 0))
        self.broker.holdings[0]["free_qty"] = 0
        self.paper.clear()
        self.closes["t1"] = type("C", (), {"exit_bid": 2.40, "reason": "TIME_STOP"})()
        self.engine.tick(ct(self.day, 10, 5))
        stop_id = self.store.intent("t1")["stop_client_order_id"]
        self.assertIn(stop_id, self.broker.cancelled)
        sells = [
            call[0][0]
            for call in self.broker.placed
            if call[0][0]["side"] == "SELL" and call[0][0]["order_type"] == "LIMIT"
        ]
        self.assertEqual(sells[-1]["limit_price"], "2.40")
        self.assertEqual(sells[-1]["quantity"], "1")
        self.assertEqual(self.broker.holdings[0]["free_qty"], 1)

    def test_heartbeat_logs_the_reason_without_the_url(self):
        old = os.environ.get("WEBULL_HEARTBEAT_URL")

        def restore():
            if old is None:
                os.environ.pop("WEBULL_HEARTBEAT_URL", None)
            else:
                os.environ["WEBULL_HEARTBEAT_URL"] = old

        self.addCleanup(restore)
        os.environ["WEBULL_HEARTBEAT_URL"] = "https://hooks.example.test/secret-path?account_id=ABCDEFGHIJKLMNOP"

        calls = []

        def boom(url, timeout=3):
            calls.append(timeout)
            raise OSError(f"nodename nor servname {url} account_id=ABCDEFGHIJKLMNOP")

        notifier = Notifier(self.store, opener=boom)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            notifier.heartbeat()
        text = buf.getvalue()
        self.assertEqual(calls, [10, 10])
        self.assertEqual(text.count("[webull] heartbeat failed:"), 1)
        self.assertIn("[webull] heartbeat failed: OSError:", text)
        self.assertIn("nodename nor servname", text)
        self.assertNotIn("hooks.example.test", text)
        self.assertNotIn("ABCDEFGHIJKLMNOP", text)
        self.assertIn("…MNOP", text)

    def test_heartbeat_retries_once_and_stays_quiet_when_the_retry_works(self):
        old = os.environ.get("WEBULL_HEARTBEAT_URL")

        def restore():
            if old is None:
                os.environ.pop("WEBULL_HEARTBEAT_URL", None)
            else:
                os.environ["WEBULL_HEARTBEAT_URL"] = old

        self.addCleanup(restore)
        os.environ["WEBULL_HEARTBEAT_URL"] = "https://hooks.example.test/secret-path"
        calls = []

        def opener(url, timeout=3):
            calls.append((timeout, url))
            if len(calls) == 1:
                raise TimeoutError("The read operation timed out")
            return None

        notifier = Notifier(self.store, opener=opener)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            notifier.heartbeat()
        self.assertEqual([item[0] for item in calls], [10, 10])
        self.assertNotIn("heartbeat failed", buf.getvalue())
        self.assertNotIn("hooks.example.test", buf.getvalue())

    def test_a_rate_limit_does_not_cancel_or_miss_the_working_order(self):
        from webull_exec.status_poll import RateLimited

        self.engine.boot(ct(self.day, 9, 0))
        self.paper.append(paper())
        self.engine.tick(ct(self.day, 10, 0))
        buy_id = self.store.intent("t1")["entry_client_order_id"]

        def boom(client_order_id, fresh=False):
            raise RateLimited("HTTP Status: 429, Code: TOO_MANY_REQUESTS")

        self.broker.order_status = boom
        self.engine.tick(ct(self.day, 10, 2, 30))
        self.assertEqual(self.store.intent("t1")["state"], "working")
        self.assertNotIn(buy_id, self.broker.cancelled)
        self.assertFalse(any("unfilled" in msg for msg in self.engine.notify.sent))

    def test_cancel_does_not_treat_a_429_as_cancelled(self):
        from webull_exec.status_poll import RateLimited

        self.engine.boot(ct(self.day, 9, 0))
        self._instant_sleep()
        self.broker.orders["oid"] = {
            "client_order_id": "oid", "status": "WORKING", "filled_qty": 0, "avg_price": None,
        }

        def boom(client_order_id, fresh=False):
            raise RateLimited("HTTP Status: 429, Code: TOO_MANY_REQUESTS")

        self.broker.order_status = boom
        self.assertFalse(self.engine._cancel_confirmed("oid", alarm="cancel-oid"))
        self.assertEqual(self.broker.cancelled, [])
        self.assertTrue(any("status rate_limited" in msg for msg in self.alerts()))

    def test_position_reads_exercise_price_and_leg_quantity(self):
        parsed = _position({
            "instrument_type": "OPTION",
            "symbol": "SPY",
            "quantity": "1",
            "option_type": "CALL",
            "option_exercise_price": "742",
            "option_expire_date": "2026-12-04",
            "legs": [{"quantity": "0", "symbol": "SPY"}],
        })
        self.assertEqual(parsed["ticker"], "SPY")
        self.assertEqual(parsed["option_type"], "CALL")
        self.assertEqual(parsed["strike"], 742.0)
        self.assertEqual(parsed["expiration"], "2026-12-04")
        self.assertEqual(parsed["qty"], 1)
        self.assertEqual(parsed["free_qty"], 0.0)

    def test_leg_identity_matches_each_spy_contract(self):
        """Dec 1 cash-account shape: the call, strike, and expiry are on the leg."""
        held = {
            "cost": "287.00",
            "cost_price": "2.87",
            "currency": "USD",
            "instrument_type": "OPTION",
            "last_price": "3.16",
            "market_value": "316.00",
            "option_strategy": "SINGLE",
            "quantity": "1",
            "symbol": "SPY",
            "legs": [{
                "symbol": "SPY",
                "instrument_type": "OPTION",
                "option_type": "CALL",
                "option_exercise_price": "742",
                "option_expire_date": "2026-12-04",
                "option_contract_multiplier": "100",
                "expiration_type": "PM",
                "leg_id": "LEG-SPY-742C",
                "last_price": "3.16",
            }],
        }
        call = _position(held)
        self.assertEqual(call["ticker"], "SPY")
        self.assertEqual(call["option_type"], "CALL")
        self.assertEqual(call["strike"], 742.0)
        self.assertEqual(call["expiration"], "2026-12-04")
        self.assertEqual(call["qty"], 1)
        self.assertEqual(call["free_qty"], 1.0)
        self.assertEqual(call["symbol"], "SPY")
        self.assertEqual(call["contract_id"], "LEG-SPY-742C")

        locked = _position({
            "symbol": "SPY",
            "quantity": "1",
            "instrument_type": "OPTION",
            "legs": [{
                "symbol": "SPY",
                "option_type": "CALL",
                "option_exercise_price": "742",
                "option_expire_date": "2026-12-04",
                "quantity": "0",
                "leg_id": "LEG-LOCKED",
            }],
        })
        self.assertEqual(locked["qty"], 1)
        self.assertEqual(locked["free_qty"], 0.0)
        self.assertEqual(locked["strike"], 742.0)

        put_row = {
            "symbol": "SPY",
            "quantity": "2",
            "instrument_type": "OPTION",
            "option_strategy": "SINGLE",
            "legs": [{
                "symbol": "SPY",
                "instrument_type": "OPTION",
                "option_type": "PUT",
                "option_exercise_price": "500",
                "option_expire_date": "2026-12-04",
                "leg_id": "LEG-SPY-500P",
            }],
        }
        put = _position(put_row)
        self.assertEqual(
            (put["ticker"], put["option_type"], put["strike"], put["expiration"], put["qty"], put["free_qty"]),
            ("SPY", "PUT", 500.0, "2026-12-04", 2, 2.0),
        )
        rows = []
        for raw in (put_row, held):
            for parsed in parse_positions(raw):
                if parsed["qty"] != 0:
                    rows.append(parsed)
        self.assertEqual(
            [(row["option_type"], row["strike"], row["qty"]) for row in rows],
            [("PUT", 500.0, 2), ("CALL", 742.0, 1)],
        )

        combined = parse_positions({
            "symbol": "SPY",
            "quantity": "1",
            "instrument_type": "OPTION",
            "legs": [
                {
                    "symbol": "SPY",
                    "option_type": "CALL",
                    "option_exercise_price": "742",
                    "option_expire_date": "2026-12-04",
                    "quantity": "1",
                    "leg_id": "LEG-SPY-742C",
                },
                {
                    "symbol": "SPY",
                    "option_type": "PUT",
                    "option_exercise_price": "500",
                    "option_expire_date": "2026-12-04",
                    "quantity": "2",
                    "leg_id": "LEG-SPY-500P",
                },
            ],
        })
        self.assertEqual(
            [(row["option_type"], row["strike"], row["qty"], row["free_qty"]) for row in combined],
            [("CALL", 742.0, 1, 1.0), ("PUT", 500.0, 2, 2.0)],
        )

        occ = _position({"symbol": "SPY261204C00742000", "quantity": "1"})
        self.assertEqual(occ["ticker"], "SPY")
        self.assertEqual(occ["option_type"], "CALL")
        self.assertEqual(occ["strike"], 742.0)
        self.assertEqual(occ["expiration"], "2026-12-04")
        self.assertEqual(occ["qty"], 1)

        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "drill_stop_20261202",
            ROOT / "tools" / "drill_stop_20261202.py",
        )
        drill = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(drill)

        self.broker.holdings = [put, call]
        held_contract = drill.find_held(self.broker.positions())
        self.assertEqual(held_contract["option_type"], "CALL")
        self.assertEqual(held_contract["strike"], 742.0)
        self.assertEqual(held_contract["expiration"], "2026-12-04")
        self.assertEqual(held_contract["qty"], 1)

        call_row = {
            "ticker": "SPY",
            "option_type": "CALL",
            "strike": 742.0,
            "expiration": "2026-12-04",
        }
        put_intent = {
            "ticker": "SPY",
            "option_type": "PUT",
            "strike": 500.0,
            "expiration": "2026-12-04",
        }
        self.assertEqual(self.engine._free_qty(call_row), 1.0)
        self.assertEqual(self.engine._free_qty(put_intent), 2.0)

        stamp = ct(self.day, 8, 0).astimezone(timezone.utc).replace(microsecond=0).isoformat()
        self.store.upsert_intent({
            "trade_id": "t742",
            "ticker": "SPY",
            "option_type": "CALL",
            "strike": 742.0,
            "expiration": "2026-12-04",
            "state": "protected",
            "combo": 0,
            "repriced": 0,
            "submitted_at": stamp,
        })
        problems = reconcile(
            self.store.open_intents(),
            self.broker.positions(),
            [],
            ct(self.day, 10, 0),
        )
        self.assertTrue(any("PUT" in item and "500" in item and "without a book row" in item for item in problems))
        self.assertFalse(any("742" in item and "without a book row" in item for item in problems))
        self.assertFalse(any("t742" in item for item in problems))

        self.engine.boot(ct(self.day, 9, 0))
        boot_sells = [
            order[0][0]
            for order in self.broker.placed
            if order[0][0]["side"] == "SELL"
        ]
        boot_strikes = sorted(float(order["legs"][0]["strike_price"]) for order in boot_sells)
        self.assertEqual(boot_strikes, [500.0, 742.0])
        self.assertEqual(
            sorted(order["legs"][0]["option_type"] for order in boot_sells),
            ["CALL", "PUT"],
        )

        killer = FakeBroker()
        killer.holdings = [dict(put), dict(call)]
        killer.bid = 1.25
        flatten(killer, self.store, ct(self.day, 10, 0))
        kill_sells = [
            order[0][0]
            for order in killer.placed
            if order[0][0]["side"] == "SELL"
        ]
        self.assertEqual(
            sorted(float(order["legs"][0]["strike_price"]) for order in kill_sells),
            [500.0, 742.0],
        )

    def test_price_gap_does_not_send(self):
        self.assertEqual(entry_limit_price(2.65, 2.70), ("2.75", None))
        self.assertEqual(entry_limit_price(2.65, 2.78), ("2.78", None))
        self.assertEqual(entry_limit_price(2.65, 2.79), (None, "price_gap"))
        self.assertEqual(entry_limit_price(1.58, 1.57), ("1.63", None))
        self.assertEqual(entry_limit_price(2.00, None), (None, "price_gap"))
        self.engine.boot(ct(self.day, 9, 0))
        self.broker.ask = 2.20
        self.paper.append(paper())
        self.engine.tick(ct(self.day, 10, 0))
        self.assertEqual(self.broker.placed, [])
        self.assertEqual(self.store.intent("t1")["miss_reason"], "price_gap")
        self.assertIn("price_gap", "\n".join(self.engine.notify.sent))
        self.assertIn("yahoo", "\n".join(self.engine.notify.sent))

    def test_executor_does_not_import_the_paper_bot_or_sdk(self):
        paper_banned = BANNED - {"webull"}
        for path in (ROOT / "webull_exec").glob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in tree.body:
                self.assertTrue(BANNED.isdisjoint(_imported(node)), path.name)
            for node in ast.walk(tree):
                self.assertTrue(paper_banned.isdisjoint(_imported(node)), path.name)
        for path in ROOT.glob("*.py"):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("import webull", text)
            self.assertNotIn("from webull", text)


class AccountChoice(unittest.TestCase):
    def test_single_margin_account_is_used_when_options_is_absent(self):
        chosen = choose_account([
            {"account_id": "cash", "account_class": "INDIVIDUAL_CASH", "options": None},
            {"account_id": "margin", "account_class": "INDIVIDUAL_MARGIN", "options": None},
            {"account_id": "fut", "account_class": "FUTURES", "options": None},
        ])
        self.assertEqual(chosen, "margin")

    def test_two_margin_accounts_are_not_guessed(self):
        with self.assertRaises(BrokerError):
            choose_account([
                {"account_id": "a", "account_class": "INDIVIDUAL_MARGIN", "options": None},
                {"account_id": "b", "account_class": "INDIVIDUAL_MARGIN", "options": None},
            ])

    def _book(self):
        return [
            {"account_id": "paper-cash-5FNA", "account_class": "INDIVIDUAL_CASH", "options": None},
            {"account_id": "paper-margin-3I9A", "account_class": "INDIVIDUAL_MARGIN", "options": None},
            {"account_id": "paper-fut-9ZZZ", "account_class": "FUTURES", "options": None},
        ]

    def test_default_selects_the_margin_account(self):
        chosen = choose_account(self._book())
        self.assertTrue(chosen.endswith("3I9A"))
        self.assertFalse(chosen.endswith("5FNA"))

    def test_suffix_selects_the_cash_account(self):
        chosen = choose_account(self._book(), suffix="5FNA")
        self.assertTrue(chosen.endswith("5FNA"))
        self.assertEqual(
            next(row["account_class"] for row in self._book() if row["account_id"] == chosen),
            "INDIVIDUAL_CASH",
        )

    def test_bad_suffix_exits_with_no_order_call(self):
        import webull_exec.__main__ as entry

        placed: list = []
        with self.assertRaises(AccountSuffixError):
            choose_account(self._book(), suffix="NOPE")

        class FakeBroker:
            def __init__(self, app_key, app_secret, *, sandbox=True, account_suffix=None):
                self.account_suffix = account_suffix
                self.account_id = ""

            def connect(self):
                self.account_id = choose_account(AccountChoice()._book(), suffix=self.account_suffix)

            def place(self, *args, **kwargs):
                placed.append((args, kwargs))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_path = root / "drill.env"
            db_path = root / "drill.db"
            env_path.write_text(
                "EXECUTION_MODE=sandbox\nWEBULL_SANDBOX_APP_KEY=drill\nWEBULL_SANDBOX_APP_SECRET=drill\n",
                encoding="utf-8",
            )
            saved = dict(os.environ)
            os.environ["WEBULL_EXEC_DB"] = str(root / "sentinel.db")
            os.environ["DISCORD_WEBHOOK"] = ""
            os.environ["WEBULL_HEARTBEAT_URL"] = ""
            os.environ["WEBULL_SANDBOX_APP_KEY"] = "drill"
            os.environ["WEBULL_SANDBOX_APP_SECRET"] = "drill"
            os.environ["EXECUTION_MODE"] = "sandbox"
            os.environ.pop("LIVE_TRADING_ENABLED", None)
            real_broker = entry.SdkBroker
            real_sleep = entry.time.sleep
            entry.SdkBroker = FakeBroker

            def _no_sleep(*_args, **_kwargs):
                raise AssertionError("slept")

            entry.time.sleep = _no_sleep
            try:
                with self.assertRaises(SystemExit) as ctx:
                    entry.main([
                        "--account-suffix", "NOPE",
                        "--env-file", str(env_path),
                        "--db", str(db_path),
                    ])
                self.assertEqual(ctx.exception.code, 2)
                self.assertEqual(placed, [])
                self.assertFalse((root / "sentinel.db").exists())
            finally:
                entry.SdkBroker = real_broker
                entry.time.sleep = real_sleep
                os.environ.clear()
                os.environ.update(saved)

    def test_partial_drill_and_production_paths_exit_before_connect(self):
        import webull_exec.__main__ as entry

        def boom(*_args, **_kwargs):
            raise AssertionError("store")

        real_store = entry.Store
        real_broker = entry.SdkBroker
        entry.Store = boom
        entry.SdkBroker = boom
        prod_env = entry.PROD_ENV.read_bytes()
        try:
            with self.assertRaises(SystemExit) as ctx:
                entry.main(["--account-suffix", "5FNA"])
            self.assertEqual(ctx.exception.code, 2)
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                with self.assertRaises(SystemExit) as ctx:
                    entry.main([
                        "--account-suffix", "5FNA",
                        "--env-file", str(entry.PROD_ENV),
                        "--db", str(root / "drill.db"),
                    ])
                self.assertEqual(ctx.exception.code, 2)
                with self.assertRaises(SystemExit) as ctx:
                    entry.main([
                        "--account-suffix", "5FNA",
                        "--env-file", str(root / "drill.env"),
                        "--db", str(entry.PROD_DB),
                    ])
                self.assertEqual(ctx.exception.code, 2)
        finally:
            entry.Store = real_store
            entry.SdkBroker = real_broker
        self.assertEqual(entry.PROD_ENV.read_bytes(), prod_env)

    def test_drill_instance_uses_temp_files_and_prefixes_alerts(self):
        import webull_exec.__main__ as entry
        import webull_exec.notify as notify_mod

        captured = {}
        calls = []

        class FakeBroker:
            def __init__(self, app_key, app_secret, *, sandbox=True, account_suffix=None):
                self.account_suffix = account_suffix
                self.account_id = ""

            def connect(self):
                self.account_id = choose_account(AccountChoice()._book(), suffix=self.account_suffix)

        class Stop(Exception):
            pass

        class StopEngine:
            def __init__(self, broker, store, notify, *_args, **kwargs):
                captured["suffix"] = broker.account_suffix
                captured["account"] = broker.account_id
                captured["db"] = store.path
                captured["drill"] = notify.drill
                captured["log"] = notify.drill_log
                captured["env"] = kwargs.get("env_path")
                captured["halt"] = kwargs.get("halt_path")
                notify.critical("boot", "boot found broker positions or orders and is flattening them")
                notify.heartbeat()
                raise Stop()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_path = root / "drill.env"
            db_path = root / "drill.db"
            env_path.write_text(
                "EXECUTION_MODE=sandbox\nWEBULL_SANDBOX_APP_KEY=drill\nWEBULL_SANDBOX_APP_SECRET=drill\n",
                encoding="utf-8",
            )
            prod_env = entry.PROD_ENV.read_bytes()
            prod_db = entry.PROD_DB
            db_sig = (prod_db.stat().st_mtime_ns, prod_db.stat().st_size) if prod_db.exists() else None
            saved = dict(os.environ)
            os.environ["EXECUTION_MODE"] = "sandbox"
            os.environ["WEBULL_SANDBOX_APP_KEY"] = "drill"
            os.environ["WEBULL_SANDBOX_APP_SECRET"] = "drill"
            os.environ["DISCORD_WEBHOOK"] = "http://127.0.0.1:9/not-a-webhook"
            os.environ["WEBULL_HEARTBEAT_URL"] = "http://127.0.0.1:9/not-a-heartbeat"
            os.environ["WEBULL_EXEC_DB"] = str(root / "sentinel.db")
            os.environ.pop("LIVE_TRADING_ENABLED", None)
            real_broker = entry.SdkBroker
            real_engine = entry.Engine
            real_open = notify_mod.urllib.request.urlopen
            entry.SdkBroker = FakeBroker
            entry.Engine = StopEngine
            notify_mod.urllib.request.urlopen = lambda *_a, **_k: calls.append("open")
            try:
                with self.assertRaises(Stop):
                    entry.main([
                        "--account-suffix", "5FNA",
                        "--env-file", str(env_path),
                        "--db", str(db_path),
                    ])
            finally:
                entry.SdkBroker = real_broker
                entry.Engine = real_engine
                notify_mod.urllib.request.urlopen = real_open
                os.environ.clear()
                os.environ.update(saved)
            self.assertEqual(captured["suffix"], "5FNA")
            self.assertTrue(str(captured["account"]).endswith("5FNA"))
            self.assertEqual(Path(captured["db"]).resolve(), db_path.resolve())
            self.assertTrue(captured["drill"])
            self.assertEqual(Path(captured["log"]).resolve(), db_path.with_name("drill-notify.log").resolve())
            self.assertEqual(Path(captured["env"]).resolve(), env_path.resolve())
            self.assertEqual(Path(captured["halt"]).resolve(), db_path.with_name("webull_exec.halt").resolve())
            self.assertNotEqual(Path(captured["halt"]).resolve(), entry.PROD_HALT.resolve())
            text = Path(captured["log"]).read_text(encoding="utf-8")
            self.assertIn("[DRILL] CRITICAL webull: boot found broker positions", text)
            self.assertIn("[DRILL] heartbeat", text)
            self.assertNotIn("\nCRITICAL webull:", "\n" + text)
            self.assertEqual(calls, [])
            self.assertFalse((root / "sentinel.db").exists())
            self.assertEqual(entry.PROD_ENV.read_bytes(), prod_env)
            if db_sig is None:
                self.assertFalse(prod_db.exists())
            else:
                self.assertEqual((prod_db.stat().st_mtime_ns, prod_db.stat().st_size), db_sig)

    def _boot_once(self, *, mode: str, armed: str, score: str):
        import webull_exec.__main__ as entry

        connected = []

        class FakeBroker:
            def __init__(self, app_key, app_secret, *, sandbox=True, account_suffix=None):
                self.account_id = ""

            def connect(self):
                connected.append("connect")
                raise AssertionError("connected")

        class Slept(Exception):
            pass

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_path = root / "drill.env"
            db_path = root / "drill.db"
            lines = [
                f"EXECUTION_MODE={mode}",
                f"EXECUTOR_MIN_SCORE={score}",
                "WEBULL_SANDBOX_APP_KEY=drill",
                "WEBULL_SANDBOX_APP_SECRET=drill",
            ]
            if armed:
                lines.append("LIVE_TRADING_ENABLED=true")
            env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            saved = dict(os.environ)
            os.environ["EXECUTION_MODE"] = mode
            os.environ["EXECUTOR_MIN_SCORE"] = score
            os.environ["WEBULL_SANDBOX_APP_KEY"] = "drill"
            os.environ["WEBULL_SANDBOX_APP_SECRET"] = "drill"
            os.environ["DISCORD_WEBHOOK"] = ""
            os.environ["WEBULL_HEARTBEAT_URL"] = ""
            if armed:
                os.environ["LIVE_TRADING_ENABLED"] = "true"
            else:
                os.environ.pop("LIVE_TRADING_ENABLED", None)
            real_broker = entry.SdkBroker
            real_sleep = entry.time.sleep
            entry.SdkBroker = FakeBroker

            def _sleep(*_args, **_kwargs):
                raise Slept()

            entry.time.sleep = _sleep
            buf = io.StringIO()
            try:
                with contextlib.redirect_stdout(buf):
                    with self.assertRaises(Slept):
                        entry.main([
                            "--account-suffix", "3I9A",
                            "--env-file", str(env_path),
                            "--db", str(db_path),
                        ])
            finally:
                entry.SdkBroker = real_broker
                entry.time.sleep = real_sleep
                os.environ.clear()
                os.environ.update(saved)
            store = Store(db_path)
            try:
                alerts = [row[0] for row in store.conn.execute("SELECT message FROM alerts")]
            finally:
                store.conn.close()
        return connected, buf.getvalue(), alerts

    def test_live_mode_refuses_to_start_below_80(self):
        for mode, armed in (("live", ""), ("sandbox", "true"), ("live", "true")):
            connected, text, alerts = self._boot_once(mode=mode, armed=armed, score="70")
            self.assertEqual(connected, [], mode)
            self.assertIn("min_score 70", text)
            self.assertTrue(
                any("EXECUTOR_MIN_SCORE 70 is below 80; live mode refused" in msg for msg in alerts),
                alerts,
            )
            self.assertNotIn("connected account", text)
        connected, text, alerts = self._boot_once(mode="live", armed="true", score="80")
        self.assertEqual(connected, [])
        self.assertIn("min_score 80", text)
        self.assertTrue(any("live trading is not enabled for this build" in msg for msg in alerts))
        self.assertFalse(any("below 80" in msg for msg in alerts))

    def test_launchd_job_passes_no_suffix(self):
        script = (ROOT / "run_webull_exec.sh").read_text(encoding="utf-8")
        plist = (ROOT / "launchd" / "com.hedgefund.webullexec.plist").read_text(encoding="utf-8")
        self.assertIn("-m webull_exec", script)
        for flag in ("--account-suffix", "--env-file", "--db"):
            self.assertNotIn(flag, script)
            self.assertNotIn(flag, plist)


class KillSwitch(unittest.TestCase):
    def _prod_sig(self):
        import webull_exec.kill as kill

        env = kill.PROD_ENV.read_bytes()
        db = kill.ROOT / "data" / "webull_exec.db"
        halt = kill.ROOT / "data" / "webull_exec.halt"
        db_sig = (db.stat().st_mtime_ns, db.stat().st_size) if db.exists() else None
        halt_sig = halt.read_bytes() if halt.exists() else None
        return kill, env, db, db_sig, halt, halt_sig

    def _assert_prod_unchanged(self, kill, env, db, db_sig, halt, halt_sig):
        self.assertEqual(kill.PROD_ENV.read_bytes(), env)
        if db_sig is None:
            self.assertFalse(db.exists())
        else:
            self.assertEqual((db.stat().st_mtime_ns, db.stat().st_size), db_sig)
        if halt_sig is None:
            self.assertFalse(halt.exists())
        else:
            self.assertEqual(halt.read_bytes(), halt_sig)

    def test_default_kill_uses_production_paths_and_no_suffix(self):
        kill, env, db, db_sig, halt, halt_sig = self._prod_sig()
        seen = {}

        class FakeStore:
            def __init__(self, path=None):
                seen["store_path"] = path

        class FakeBroker:
            def __init__(self, app_key, app_secret, *, sandbox=True, account_suffix=None):
                seen["suffix"] = account_suffix
                seen["sandbox"] = sandbox
                self.account_id = ""

            def connect(self):
                seen["connected"] = True

            def open_orders(self):
                return []

            def positions(self):
                return []

        def fake_shutdown(store, env_path, halt_path):
            seen["shutdown_env"] = env_path
            seen["shutdown_halt"] = halt_path

        def fake_flatten(broker, store, now, *, drill=False, drill_log=None):
            seen["drill"] = drill
            seen["drill_log"] = drill_log
            return (0, 0)

        saved = dict(os.environ)
        cwd = os.getcwd()
        os.environ["WEBULL_SANDBOX_APP_KEY"] = "unit"
        os.environ["WEBULL_SANDBOX_APP_SECRET"] = "unit"
        os.environ["EXECUTION_MODE"] = "sandbox"
        os.environ.pop("LIVE_TRADING_ENABLED", None)
        real = (kill.Store, kill.SdkBroker, kill.shutdown, kill.flatten)
        kill.Store = FakeStore
        kill.SdkBroker = FakeBroker
        kill.shutdown = fake_shutdown
        kill.flatten = fake_flatten
        try:
            code = kill.main([])
        finally:
            kill.Store, kill.SdkBroker, kill.shutdown, kill.flatten = real
            os.chdir(cwd)
            os.environ.clear()
            os.environ.update(saved)
        self.assertEqual(code, 0)
        self.assertIsNone(seen["store_path"])
        self.assertIsNone(seen["suffix"])
        self.assertTrue(seen["sandbox"])
        self.assertFalse(seen["drill"])
        self.assertIsNone(seen["drill_log"])
        self.assertEqual(seen["shutdown_env"], kill.PROD_ENV)
        self.assertEqual(seen["shutdown_halt"], kill.ROOT / "data" / "webull_exec.halt")
        self._assert_prod_unchanged(kill, env, db, db_sig, halt, halt_sig)

    def test_suffix_and_temp_env_touch_only_those(self):
        kill, env, db, db_sig, halt, halt_sig = self._prod_sig()
        book = AccountChoice()._book()

        class ScopedBroker:
            def __init__(self, app_key, app_secret, *, sandbox=True, account_suffix=None):
                self.account_suffix = account_suffix
                self.account_id = ""
                self.orders = [{"client_order_id": "resting", "status": "WORKING"}]
                self.holdings = [{
                    "ticker": "SPY", "option_type": "CALL", "strike": 500.0,
                    "expiration": "2026-12-18", "qty": 1, "symbol": "",
                }]
                self.cancelled = []
                self.placed = []

            def connect(self):
                self.account_id = choose_account(book, suffix=self.account_suffix)

            def open_orders(self):
                return list(self.orders)

            def positions(self):
                return list(self.holdings)

            def cancel(self, client_order_id):
                self.cancelled.append(client_order_id)
                self.orders = []
                return {"ok": True}

            def order_status(self, client_order_id):
                for order in self.orders:
                    if order.get("client_order_id") == client_order_id:
                        return dict(order)
                return {
                    "client_order_id": client_order_id,
                    "status": "CANCELLED",
                    "filled_qty": 0,
                    "avg_price": None,
                }

            def place(self, orders, combo_id=None):
                self.placed.append(orders)
                self.holdings = []
                return {"ok": True, "status": 200}

            def snapshot_bid(self, *_args):
                return 1.25

        def refuse_shutdown(*_args, **_kwargs):
            raise AssertionError("production shutdown")

        real_set = kill.set_mode_off

        def guarded_set(path):
            if Path(path).resolve() == kill.PROD_ENV.resolve():
                raise AssertionError("production env")
            real_set(path)

        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / "drill.env"
            env_path.write_text(
                "EXECUTION_MODE=sandbox\nOTHER=keep\n"
                "WEBULL_SANDBOX_APP_KEY=unit\nWEBULL_SANDBOX_APP_SECRET=unit\n",
                encoding="utf-8",
            )
            saved = dict(os.environ)
            cwd = os.getcwd()
            os.environ["WEBULL_SANDBOX_APP_KEY"] = "unit"
            os.environ["WEBULL_SANDBOX_APP_SECRET"] = "unit"
            os.environ["EXECUTION_MODE"] = "sandbox"
            os.environ.pop("LIVE_TRADING_ENABLED", None)
            real_broker = kill.SdkBroker
            real_shutdown = kill.shutdown
            broker = {}

            class Remember(ScopedBroker):
                def __init__(self, *args, **kwargs):
                    super().__init__(*args, **kwargs)
                    broker["self"] = self

            kill.SdkBroker = Remember
            kill.shutdown = refuse_shutdown
            kill.set_mode_off = guarded_set
            try:
                code = kill.main(["--account-suffix", "5FNA", "--env-file", str(env_path)])
            finally:
                kill.SdkBroker = real_broker
                kill.shutdown = real_shutdown
                kill.set_mode_off = real_set
                os.chdir(cwd)
                os.environ.clear()
                os.environ.update(saved)
            self.assertEqual(code, 0)
            text = env_path.read_text(encoding="utf-8")
            self.assertIn("EXECUTION_MODE=off", text)
            self.assertIn("OTHER=keep", text)
            self.assertTrue(str(broker["self"].account_id).endswith("5FNA"))
            self.assertIn("resting", broker["self"].cancelled)
            self.assertEqual(broker["self"].placed[0][0]["side"], "SELL")
            side_db = env_path.with_name(env_path.name + ".kill.db")
            self.assertTrue(side_db.exists())
            self.assertNotEqual(side_db.resolve(), (kill.ROOT / "data" / "webull_exec.db").resolve())
            self._assert_prod_unchanged(kill, env, db, db_sig, halt, halt_sig)

    def test_bad_suffix_exits_before_any_api_call(self):
        kill, env, db, db_sig, halt, halt_sig = self._prod_sig()
        api = []

        class FakeBroker:
            def __init__(self, app_key, app_secret, *, sandbox=True, account_suffix=None):
                self.account_suffix = account_suffix

            def connect(self):
                choose_account(AccountChoice()._book(), suffix=self.account_suffix)

            def place(self, *_args, **_kwargs):
                api.append("place")

            def cancel(self, *_args, **_kwargs):
                api.append("cancel")

            def open_orders(self):
                api.append("open_orders")
                return []

            def positions(self):
                api.append("positions")
                return []

        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / "drill.env"
            env_path.write_text(
                "EXECUTION_MODE=sandbox\nOTHER=keep\n"
                "WEBULL_SANDBOX_APP_KEY=unit\nWEBULL_SANDBOX_APP_SECRET=unit\n",
                encoding="utf-8",
            )
            saved = dict(os.environ)
            cwd = os.getcwd()
            os.environ["WEBULL_SANDBOX_APP_KEY"] = "unit"
            os.environ["WEBULL_SANDBOX_APP_SECRET"] = "unit"
            os.environ["EXECUTION_MODE"] = "sandbox"
            os.environ.pop("LIVE_TRADING_ENABLED", None)
            real_broker = kill.SdkBroker
            kill.SdkBroker = FakeBroker
            try:
                with contextlib.redirect_stdout(io.StringIO()) as buf:
                    code = kill.main(["--account-suffix", "NOPE", "--env-file", str(env_path)])
            finally:
                kill.SdkBroker = real_broker
                os.chdir(cwd)
                os.environ.clear()
                os.environ.update(saved)
            self.assertEqual(code, 2)
            self.assertEqual(api, [])
            self.assertIn("account suffix matched 0 accounts", buf.getvalue())
            self.assertNotIn("paper-", buf.getvalue())
            self.assertEqual(read_mode(env_path), "sandbox")
            self.assertFalse(env_path.with_name(env_path.name + ".kill.db").exists())
            self._assert_prod_unchanged(kill, env, db, db_sig, halt, halt_sig)

    def test_drill_critical_is_prefixed_and_stays_off_discord(self):
        calls = []
        saved = dict(os.environ)
        os.environ["DISCORD_WEBHOOK"] = "http://127.0.0.1:9/not-a-webhook"
        os.environ["WEBULL_HEARTBEAT_URL"] = "http://127.0.0.1:9/not-a-heartbeat"
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                store = Store(root / "exec.db")
                log = root / "drill-notify.log"
                drill = Notifier(
                    store,
                    opener=lambda *_a, **_k: calls.append("drill"),
                    drill=True,
                    drill_log=log,
                )
                drill.critical("boot", "boot found broker positions")
                drill.heartbeat()
                plain_calls = []
                plain = Notifier(Store(root / "plain.db"), opener=lambda *_a, **_k: plain_calls.append("plain"))
                plain.critical("boot", "boot found broker positions")
                text = log.read_text(encoding="utf-8")
                row = store.conn.execute("SELECT message FROM alerts").fetchone()
                plain_row = plain.store.conn.execute("SELECT message FROM alerts").fetchone()
        finally:
            os.environ.clear()
            os.environ.update(saved)
        self.assertEqual(calls, [])
        self.assertIn("[DRILL] CRITICAL webull: boot found broker positions", text)
        self.assertIn("[DRILL] heartbeat", text)
        self.assertTrue(row["message"].startswith("[DRILL] CRITICAL webull:"))
        self.assertEqual(plain_calls, ["plain"])
        self.assertEqual(plain_row["message"], "CRITICAL webull: boot found broker positions")
        self.assertFalse(plain_row["message"].startswith("[DRILL]"))

    def test_drill_trade_line_stays_on_the_file(self):
        calls = []
        saved = dict(os.environ)
        os.environ["EXECUTION_MODE"] = "sandbox"
        os.environ["DISCORD_WEBHOOK"] = "http://127.0.0.1:9/not-a-webhook"
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                log = root / "drill-notify.log"
                drill = Notifier(
                    Store(root / "exec.db"),
                    opener=lambda *_a, **_k: calls.append("drill"),
                    drill=True,
                    drill_log=log,
                )
                drill.note("ORDER: SPY 2026-12-18 CALL 500 limit 2.00 score 85")
                drill.note("test message, ignore")
                os.environ["EXECUTION_MODE"] = "live"
                live = Notifier(Store(root / "live.db"), opener=lambda *_a, **_k: calls.append("live"))
                live.critical("live-blocked", "live trading is not enabled for this build")
                live.note("ORDER: SPY test")
                text = log.read_text(encoding="utf-8")
                live_alert = live.store.conn.execute("SELECT message FROM alerts").fetchone()["message"]
        finally:
            os.environ.clear()
            os.environ.update(saved)
        self.assertEqual(calls, ["live", "live"])
        self.assertEqual(
            text.splitlines(),
            [
                "[WEBULL SANDBOX] ORDER: SPY 2026-12-18 CALL 500 limit 2.00 score 85",
                "[WEBULL SANDBOX] test message, ignore",
            ],
        )
        self.assertEqual(live_alert, "CRITICAL webull: live trading is not enabled for this build")


class StatusPollTests(unittest.TestCase):
    def _poll(self):
        from webull_exec.status_poll import StatusPoll

        clock = {"t": 0.0}
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            clock["t"] += seconds

        return StatusPoll(sleep=sleep, monotonic=lambda: clock["t"]), clock, sleeps

    def test_a_second_read_inside_10s_does_not_hit_the_broker(self):
        poll, clock, _sleeps = self._poll()
        calls = {"n": 0}

        def fetch():
            calls["n"] += 1
            return {"status": "SUBMITTED", "filled_qty": 0}

        self.assertEqual(poll.read("a", fetch)["status"], "SUBMITTED")
        self.assertEqual(poll.read("a", fetch)["status"], "SUBMITTED")
        self.assertEqual(calls["n"], 1)
        clock["t"] = 10
        self.assertEqual(poll.read("a", fetch)["status"], "SUBMITTED")
        self.assertEqual(calls["n"], 2)

    def test_429_waits_15s_then_retries_and_is_not_cached_as_a_status(self):
        from webull_exec.broker import BrokerError
        from webull_exec.status_poll import RateLimited

        poll, clock, sleeps = self._poll()
        calls = {"n": 0}

        def fetch():
            calls["n"] += 1
            if calls["n"] == 1:
                raise BrokerError("HTTP Status: 429, Code: TOO_MANY_REQUESTS", 429)
            return {"status": "WORKING", "filled_qty": 0}

        got = poll.read("a", fetch)
        self.assertEqual(got["status"], "WORKING")
        self.assertEqual(sleeps, [15])
        self.assertEqual(calls["n"], 2)
        self.assertNotIn("rate_limited", got)

        def always():
            calls["n"] += 1
            raise BrokerError("HTTP Status: 429, Code: TOO_MANY_REQUESTS", None)

        clock["t"] = 100
        with self.assertRaises(RateLimited):
            poll.read("b", always)
        self.assertEqual(calls["n"], 4)
        blocked = calls["n"]
        with self.assertRaises(RateLimited) as caught:
            poll.read("b", always)
        self.assertEqual(calls["n"], blocked)
        self.assertEqual(str(caught.exception), "order status not due")

    def test_a_fresh_read_waits_out_the_10s_gap(self):
        poll, clock, sleeps = self._poll()
        seen = []

        def fetch():
            seen.append(clock["t"])
            return {"status": "SUBMITTED" if len(seen) == 1 else "CANCELLED"}

        poll.read("a", fetch)
        clock["t"] = 3
        self.assertEqual(poll.read("a", fetch, fresh=True)["status"], "CANCELLED")
        self.assertEqual(sleeps, [7])
        self.assertEqual(seen, [0, 10])

    def test_an_order_id_containing_429_is_not_a_rate_limit(self):
        from webull_exec.broker import BrokerError, _exception_status
        from webull_exec.status_poll import is_rate_limited

        text = "order_id=VQH8SO0DL4295MJ11UQQQ4KFU9"
        self.assertFalse(is_rate_limited(BrokerError(text, None)))
        self.assertIsNone(_exception_status(RuntimeError("x"), text))
        message = "HTTP Status: 429, Code: TOO_MANY_REQUESTS, Msg: Too many requests"
        self.assertEqual(_exception_status(RuntimeError("x"), message), 429)
        self.assertTrue(is_rate_limited(BrokerError(message, None)))


class ThursdayDrillTests(unittest.TestCase):
    def setUp(self):
        import importlib.util

        path = ROOT / "tools" / "drill_stop_20261203.py"
        spec = importlib.util.spec_from_file_location("drill_stop_20261203", path)
        self.drill = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.drill)

    def test_prices_floor_and_the_thursday_clock(self):
        drill = self.drill
        self.assertEqual(drill.sell_limit_price(2.92), 2.87)
        self.assertEqual(drill.sell_floor(2.92), 2.67)
        self.assertEqual(drill.next_sell_price(2.87, 2.92), 2.82)
        self.assertEqual(drill.next_sell_price(2.72, 2.92), 2.67)
        self.assertIsNone(drill.next_sell_price(2.67, 2.92))
        self.assertIsNone(drill.sell_limit_price(None))
        self.assertIsNone(drill.status_answer({"rate_limited": True, "status": "REJECTED"}))
        self.assertEqual(drill.status_answer({"status": "WORKING"}), "WORKING")
        self.assertEqual(drill.end_sentence(0, 0), "end state: 0 orders, 0 positions")
        self.assertEqual(drill.POLL_S, 10)
        self.assertEqual((drill.DEADLINE - drill.START).total_seconds(), 13 * 60)
        thursday = drill.job_spec("2026-12-03")
        friday = drill.job_spec("2026-12-04")
        self.assertEqual(thursday["StartCalendarInterval"], {"Month": 12, "Day": 3, "Hour": 8, "Minute": 31})
        self.assertEqual(friday["StartCalendarInterval"], {"Month": 12, "Day": 4, "Hour": 8, "Minute": 31})
        self.assertFalse(thursday["RunAtLoad"])
        self.assertNotIn("KeepAlive", thursday)
        self.assertEqual(thursday["ProgramArguments"][-1], "--scheduled")
        self.assertTrue(thursday["ProgramArguments"][0].endswith(".venv-webull/bin/python"))
        self.assertEqual(thursday["Label"], "com.hedgefund.drill-20261203")
        self.assertNotIn("paperbot", thursday["Label"])
        self.assertNotIn("webull", thursday["Label"])
        held = drill.find_held([
            {"ticker": "SPY", "expiration": "2026-12-04", "option_type": "CALL", "strike": 742, "qty": 1, "free_qty": 1.0},
        ])
        self.assertEqual(held["free_qty"], 1.0)
        self.assertIsNone(drill.find_held([
            {"ticker": "SPY", "expiration": "2026-12-04", "option_type": "CALL", "strike": 740, "qty": 1},
        ]))


class OrderShape(unittest.TestCase):
    def test_attached_stop_is_single_leg(self):
        orders = entry_with_stop(
            buy_id="wb", stop_id="ws", ticker="SPY", strike=500, expiration="2026-12-18",
            option_type="CALL", entry_ask=2, stop_price=1.6, stop_limit=1.47,
        )
        self.assertEqual(len(orders[0]["legs"]), 1)
        self.assertEqual(orders[1]["legs"][0]["option_type"], "CALL")
        self.assertLessEqual(len(orders[0]["client_order_id"]), 32)


class ModeFile(unittest.TestCase):
    def test_set_mode_off_keeps_other_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text("FOO=abc\n", encoding="utf-8")
            set_mode_off(path)
            text = path.read_text(encoding="utf-8")
            self.assertIn("FOO=abc", text)
            self.assertEqual(read_mode(path), "off")


if __name__ == "__main__":
    unittest.main()
