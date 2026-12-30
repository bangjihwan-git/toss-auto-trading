import gzip
import http.client
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

from app import report
from app import strategies as S
from app.accounts import Accounts
from app.auth import Auth, set_password
from app.challenge import strength, weekdays
from app.engine import Engine, UserError
from app.evaluate import evaluate
from app import scheduler
from app.dart import Dart, DartError, measure, read_accounts
from app.live import LiveSource, TossHoldings, split_ratio, value
from app.openrouter import AIError, OpenRouter, parse
from app.sec import Sec, SecError, read_facts
from app.server import make
from app.store import Store
from app.toss import TossError, TossReader
from app.virtual import SourceError, VirtualSource
from tests.fake import KR, US, FakeFacts, FakeFinance, FakeToss


def new(deposit=100000):
    st = Store(":memory:")
    e = Engine(st, VirtualSource(st))
    if deposit:
        e.deposit(deposit)
    return e


class Trading(unittest.TestCase):
    def test_no_money_no_trade(self):
        e = new(0)
        e.run_cycle()
        self.assertEqual(e.s.positions(), {})

    def test_buys_within_cash_and_symbol_cap(self):
        e = new()
        e.run_cycle()
        cs, pos = e.companies(), e.s.positions()
        self.assertTrue(pos)
        self.assertGreaterEqual(e.s.cash(), 20000)  # 추가매수용 예비 현금
        for sym in {k[1] for k in pos}:
            total = sum(e.value(p["qty"], cs[sym]) for k, p in pos.items() if k[1] == sym)
            self.assertLessEqual(total, 30000)
        for sec in {c["sector"] for c in cs.values()}:
            self.assertLessEqual(sum(e.value(p["qty"], cs[k[1]]) for k, p in pos.items() if cs[k[1]]["sector"] == sec), 60000)
        for (_, sym), p in pos.items():
            if sym.startswith("KR"):
                self.assertEqual(p["qty"], int(p["qty"]))  # 국내는 1주 단위

    def test_repeat_cycle_makes_no_duplicate(self):
        e = new()
        e.run_cycle()
        keys = [t["client_id"] for t in e.s.rows("SELECT client_id FROM trades")]
        for _ in range(3):
            e.run_cycle()
        rows = e.s.rows("SELECT strategy,symbol,side,COUNT(*) n FROM trades GROUP BY 1,2,3")
        self.assertTrue(keys and all(r["n"] == 1 for r in rows))

    def test_same_client_id_is_rejected(self):
        e = new()
        c, r = e.companies()["KR-B"], {"strategy": "lynch", "summary": "t", "checks": []}
        self.assertTrue(e.buy("lynch", c, D(20000), r, "same"))
        cash = e.s.cash()
        self.assertFalse(e.buy("lynch", c, D(20000), r, "same"))
        self.assertEqual(e.s.cash(), cash)

    def test_round_trip_loses_only_costs(self):
        e = new()
        for sym in ("KR-B", "US-B"):
            c, r = e.companies()[sym], {"strategy": "lynch", "summary": "t", "checks": []}
            e.buy("lynch", c, D(30000), r, sym + "b")
            e.sell("lynch", c, r, sym + "s")
        self.assertEqual(e.s.positions(), {})
        self.assertTrue(99000 < e.s.cash() < 100000, e.s.cash())

    def test_every_trade_has_reason_and_books_balance(self):
        e = new()
        for _ in range(60):
            e.src.advance()
            e.run_cycle()
            self.assertGreaterEqual(e.s.cash(), 0)
        for t in e.s.rows("SELECT * FROM trades"):
            self.assertTrue(json.loads(t["reason"])["summary"])

    def test_stop_blocks_trading(self):
        e = new()
        e.set_stop(True)
        e.run_cycle()
        self.assertEqual(e.s.positions(), {})

    def test_excluded_and_disabled(self):
        e = new()
        e.save_settings({"excluded": ["kr-a"]}, {"buffett": {"enabled": False}})
        e.run_cycle()
        for k, sym in e.s.positions():
            self.assertNotEqual(sym, "KR-A")
            self.assertNotEqual(k, "buffett")

    def test_manual_holdings_never_traded(self):
        e = new(0)
        e.save_holding("KR-D", 10, 9000)
        e.src.shock(50)
        e.run_cycle()
        self.assertEqual(e.s.rows("SELECT * FROM trades"), [])
        self.assertEqual(e.state()["return_pct"], "0.00")  # 손실 계산에서도 제외

    def test_approve_mode(self):
        e = new()
        e.save_settings({"mode": "approve"}, {})
        e.run_cycle()
        self.assertEqual(e.s.positions(), {})
        ps = e.state()["proposals"]
        self.assertLessEqual(sum(D(p["body"]["amount"]) for p in ps), 100000)
        e.decide(ps[0]["id"], "approve")
        self.assertEqual(len(e.s.positions()), 1)
        self.assertEqual(e.s.rows("SELECT qty FROM trades")[0]["qty"], ps[0]["body"]["qty"])
        with self.assertRaises(UserError):
            e.decide(ps[0]["id"], "approve")


class LossGuard(unittest.TestCase):
    def halted(self):
        e = new()
        # 손절 없는 투자법만 켜서 보유한 채로 한도에 도달하게 한다
        e.save_settings({}, {"oneil": {"enabled": False}, "trend": {"enabled": False}})
        e.run_cycle()
        self.before = len(e.s.rows("SELECT * FROM trades WHERE side='BUY'"))
        self.assertTrue(self.before)
        e.src.shock(30)
        e.src.advance()
        e.run_cycle()
        self.assertTrue(e.s.get("halted"))
        return e

    def buys(self, e):
        return len(e.s.rows("SELECT * FROM trades WHERE side='BUY'"))

    def test_no_answer_means_no_buy(self):
        e = self.halted()
        for _ in range(5):
            e.src.advance()
            e.run_cycle()
        self.assertEqual(self.buys(e), self.before)

    def test_review_has_both_sides_and_choices_work(self):
        e = self.halted()
        ps = [p for p in e.state()["proposals"] if p["kind"] == "review"]
        self.assertTrue(ps)
        for p in ps:
            self.assertTrue(p["body"]["evaluation"]["pros"] and p["body"]["evaluation"]["cons"])
        n = len(e.s.positions())
        e.decide(ps[0]["id"], "sell")
        self.assertEqual(len(e.s.positions()), n - 1)
        add = next(p for p in ps[1:] if p["body"]["after"])
        e.decide(add["id"], "add")
        self.assertEqual(self.buys(e), self.before + 1)

    def test_resume_then_halts_again_on_deeper_loss(self):
        e = self.halted()
        e.resume()
        e._check_guard(e.companies())
        self.assertFalse(e.s.get("halted"))
        e.src.shock(40)
        e._check_guard(e.companies())
        self.assertTrue(e.s.get("halted"))


class Orders(unittest.TestCase):
    def fill(self, mode):
        e = new()
        e.s.set("v_fill", mode)
        e.run_cycle()
        return e

    def test_lost_reply_does_not_buy_twice(self):
        e = self.fill("timeout")
        self.assertTrue(e.s.positions())
        self.assertEqual(e.reconcile(e.companies()), [])  # 계좌와 장부가 일치

    def test_unknown_order_blocks_then_recovers(self):
        e = self.fill("lost")
        self.assertEqual(e.s.positions(), {})
        self.assertGreaterEqual(e.free_cash(), 0)
        n = len(e.s.rows("SELECT * FROM orders"))
        self.assertEqual(e.run_cycle(), "mismatch")
        self.assertEqual(len(e.s.rows("SELECT * FROM orders")), n)  # 새 주문을 내지 않음
        e.s.set("v_fill", "normal")
        self.assertEqual(e.run_cycle(), "ok")
        self.assertTrue(e.s.positions())
        self.assertGreaterEqual(e.s.cash(), 0)

    def test_partial_fill_completes_same_day_or_cancels_next_day(self):
        e = self.fill("partial")
        self.assertTrue(e.open_orders())
        self.assertLess(e.free_cash(), e.s.cash())
        half = sum(p["qty"] for p in e.s.positions().values())
        e._sync_orders(e.companies())
        self.assertEqual(e.open_orders(), [])
        self.assertGreater(sum(p["qty"] for p in e.s.positions().values()), half)
        e = self.fill("partial")
        before = e.s.positions()
        e.src.advance()
        e._sync_orders(e.companies())
        self.assertEqual(e.open_orders(), [])
        self.assertEqual(before, e.s.positions())
        self.assertEqual(e.reconcile(e.companies()), [])

    def test_rejected_order_changes_nothing(self):
        e = self.fill("reject")
        self.assertEqual((e.s.positions(), e.s.cash()), ({}, 100000))
        self.assertTrue(e.s.rows("SELECT * FROM notices WHERE key LIKE 'reject%'"))

    def test_stop_cancels_waiting_buys(self):
        e = self.fill("partial")
        e.set_stop(True)
        self.assertEqual(e.open_orders(), [])

    def test_daily_buy_limits(self):
        e = new()
        e.save_settings({"max_buys_day": 2}, {})
        for _ in range(3):
            e.run_cycle()
        self.assertEqual(len(e.s.rows("SELECT * FROM orders WHERE side='BUY'")), 2)
        e = new()
        e.save_settings({"max_buy_day_pct": 10}, {})
        e.run_cycle()
        self.assertGreaterEqual(e.s.cash(), 90000)


class Account(unittest.TestCase):
    def test_import_separates_direct_shares(self):
        e = new()
        e.run_cycle()
        e.import_holdings()
        got = {h["symbol"]: h for h in e.s.rows("SELECT * FROM manual_holdings")}
        self.assertEqual(D(got["US-B"]["qty"]), 3)
        self.assertAlmostEqual(float(got["US-B"]["avg_price"]), 95, places=1)
        self.assertEqual(set(got), {"US-B", "KR-D"})
        for _ in range(30):
            e.src.advance()
            self.assertEqual(e.run_cycle(), "ok")
        self.assertEqual(D(e.s.rows("SELECT * FROM manual_holdings WHERE symbol='KR-D'")[0]["qty"]), 10)

    def test_outside_sale_blocks_until_accepted(self):
        e = new()
        e.run_cycle()
        sym = next(iter(e.s.positions()))[1]
        e.broker.sell_outside(sym, D(10**6))
        self.assertEqual(e.run_cycle(), "mismatch")
        e.accept_broker()
        self.assertNotIn(sym, {k[1] for k in e.s.positions()})
        self.assertEqual(e.run_cycle(), "ok")

    def test_split_keeps_value_and_does_not_trigger_stop_loss(self):
        e = new()
        e.run_cycle()
        e.import_holdings()
        k, sym = next(iter(e.s.positions()))
        qty, before = e.s.positions()[k, sym]["qty"], e.equity(e.companies())
        e.src.add_action("split", sym, 5)
        after = e.equity(e.companies())
        self.assertEqual(e.s.positions()[k, sym]["qty"], qty * 5)
        self.assertAlmostEqual(float(after / before), 1, places=3)
        e.companies()
        self.assertEqual(e.s.positions()[k, sym]["qty"], qty * 5)  # 두 번 반영하지 않음
        self.assertEqual(e.run_cycle(), "ok")
        self.assertEqual(e.s.rows("SELECT * FROM trades WHERE side='SELL'"), [])

    def test_reverse_split_pays_fraction_in_cash(self):
        e = new()
        c, r = e.companies()["KR-B"], {"strategy": "lynch", "summary": "t", "checks": []}
        e.buy("lynch", c, D(30000), r, "x")
        self.assertEqual(e.s.positions()["lynch", "KR-B"]["qty"], 3)
        before = e.equity(e.companies())
        e.src.add_action("split", "KR-B", "0.5")
        after = e.equity(e.companies())
        self.assertEqual(e.s.positions()["lynch", "KR-B"]["qty"], 1)
        self.assertAlmostEqual(float(after / before), 1, places=3)

    def test_dividend_paid_once(self):
        e = new()
        e.run_cycle()
        sym, cash = next(iter(e.s.positions()))[1], e.s.cash()
        e.src.add_action("dividend", sym, 100 if sym.startswith("KR") else 1)
        e.companies()
        paid = e.s.cash()
        self.assertGreater(paid, cash)
        e.companies()
        self.assertEqual(e.s.cash(), paid)


class Recovery(unittest.TestCase):
    """검토에서 찾은 문제가 다시 생기지 않는지 확인한다."""

    def waiting(self, e, status, sent, minutes=60):
        ts = (datetime.now().astimezone() - timedelta(minutes=minutes)).isoformat()
        e.s.run("INSERT INTO orders(ts,day,client_id,strategy,symbol,side,qty,limit_krw,status,reason) VALUES(?,?,?,?,?,?,?,?,?,?)",
                ts, e.src.day(), "x1", "lynch", "KR-A", "BUY", "10", "190000", status, json.dumps({"summary": "t"}))
        if sent:
            e.broker.place("x1", "KR-A", "BUY", D(10))

    def test_order_left_by_crash_is_settled(self):
        for status in ("NEW", "UNKNOWN"):
            e = new(1000000)
            self.waiting(e, status, sent=True)
            e._sync_orders(e.companies())
            self.assertEqual(e.s.positions()["lynch", "KR-A"]["qty"], 10)
            self.assertLess(e.s.cash(), 1000000)  # 산 만큼 현금이 줄어야 한다
            self.assertEqual(e.open_orders(), [])
            e = new(1000000)
            self.waiting(e, status, sent=False)
            e._sync_orders(e.companies())
            self.assertEqual((e.open_orders(), e.free_cash()), ([], 1000000))  # 묶인 돈이 풀린다

    def test_accept_refuses_while_result_is_unknown(self):
        e = new(1000000)
        e.s.set("v_fill", "lost")
        e.run_cycle()
        with self.assertRaisesRegex(UserError, "확인할 수 없어"):
            e.accept_broker()
        e.s.set("v_fill", "normal")
        e.accept_broker()
        self.assertLess(e.s.cash(), 1000000)
        self.assertEqual(e.run_cycle(), "ok")

    def test_interrupted_split_is_retried(self):
        e = new()
        e.run_cycle()
        sym = next(iter(e.s.positions()))[1]
        before, split = e.equity(e.companies()), e.broker.split
        e.src.add_action("split", sym, 5)
        e.broker.split = mock.Mock(side_effect=sqlite3.OperationalError("locked"))
        with self.assertRaises(sqlite3.OperationalError):
            e.companies()
        self.assertEqual(e.s.rows("SELECT * FROM actions"), [])
        e.broker.split = split
        self.assertAlmostEqual(float(e.equity(e.companies()) / before), 1, places=3)
        self.assertEqual(e.run_cycle(), "ok")

    def test_nothing_is_bought_or_sold_while_stopped(self):
        e = new(1000000)
        e.companies()
        self.waiting(e, "UNKNOWN", sent=False, minutes=0)
        e.set_stop(True)
        e.run_cycle()
        self.assertEqual((e.s.rows("SELECT * FROM trades"), e.open_orders()), ([], []))
        e = new(1000000)
        e.run_cycle()
        k, sym = next(iter(e.s.positions()))
        e.s.set("v_fill", "partial")
        e.sell(k, e.companies()[sym], {"summary": "t"}, "s1")
        e.s.set("v_fill", "normal")
        n = len(e.s.rows("SELECT * FROM trades"))
        e.set_stop(True)
        e.run_cycle()
        self.assertEqual((len(e.s.rows("SELECT * FROM trades")), e.open_orders()), (n, []))

    def test_proposals_survive_other_market_and_loss_guard(self):
        e = new(3000000)
        e.save_settings({"mode": "approve"}, {})
        e.run_cycle(("US",))
        waiting = "SELECT symbol FROM proposals WHERE status='pending' AND kind='buy' AND symbol LIKE 'US%'"
        n = len(e.s.rows(waiting))
        e.src.advance()
        e.run_cycle(("KR",))
        self.assertTrue(n and len(e.s.rows(waiting)) == n)
        e = new(1000000)
        e.run_cycle()
        e.save_settings({"mode": "approve"}, {})
        e.src.shock(20)
        e.src.advance()
        e.run_cycle()
        left = [(p["strategy"], p["symbol"], p["kind"]) for p in e.s.rows("SELECT * FROM proposals WHERE status='pending'")]
        self.assertTrue(any(k == "sell" for *_, k in left) and any(k == "review" for *_, k in left))
        self.assertEqual(len({x[:2] for x in left}), len(left))  # 한 보유분에 두 가지를 묻지 않는다

    def test_rebuy_after_sale(self):
        def blocked(exit, change=0, days=1, split=None):
            e = new(1000000)
            c = e.companies()["KR-B"]
            e.buy("lynch", c, D(100000), {"summary": "t"}, "b")
            e.sell("lynch", c, {"summary": "t", **({"exit": exit} if exit else {})}, "s")
            if split:
                e.src.add_action("split", "KR-B", split)
                e.companies()
            for _ in range(days):
                e.src.advance()
            cs = e.companies()
            cs["KR-B"]["price"] = c["price"] / (split or 1) * (1 + D(change) / 100)
            return ("lynch", "KR-B") in e._not_yet(cs, e.settings()[0], e.src.day())

        self.assertTrue(blocked("stop", 4))
        self.assertFalse(blocked("stop", 5))          # 기다리는 날 없이 다음 거래일부터 살 수 있다
        self.assertTrue(blocked("stop", 50, days=0))  # 판 당일은 안 된다
        self.assertFalse(blocked("stop", -20, days=25))  # 30일이 지나면 평소 기준
        self.assertTrue(blocked(None, 4))             # 직접 판 종목도 손절과 같다
        self.assertFalse(blocked("score", -20))
        self.assertTrue(blocked("score", days=0))
        self.assertTrue(blocked("stop", 4, split=5))
        self.assertFalse(blocked("stop", 5, split=5))

    def test_stop_loss_is_not_bought_back_while_falling(self):
        e = new(1000000)
        e.run_cycle()
        e.save_settings({"loss_limit": 90}, {})
        e.src.shock(10)
        e.src.advance()
        e.run_cycle()
        stops = [t for t in e.s.rows("SELECT * FROM trades WHERE side='SELL'") if json.loads(t["reason"])["exit"] == "stop"]
        self.assertTrue(stops)
        e.src.shock(3)
        e.src.advance()
        e.run_cycle()
        for t in stops:
            self.assertNotIn((t["strategy"], t["symbol"]), e.s.positions())

    def test_scheduler_survives_database_errors(self):
        e = new()
        s = scheduler.Scheduler(e)
        s.quit.wait = mock.Mock(side_effect=[False, False, True])
        s.tick = mock.Mock(side_effect=sqlite3.OperationalError("locked"))
        e.failed = mock.Mock(side_effect=sqlite3.OperationalError("locked"))
        s.read_news = lambda: None
        s.run()  # 예외가 새어 나오면 실패
        self.assertEqual(s.tick.call_count, 2)
        e.tick_at = time.monotonic() - 200
        self.assertTrue(e.state()["stalled"])

    def test_history_ignores_deposits_and_empty_days(self):
        e = new(0)
        e.run_cycle()
        self.assertEqual(e.state()["history"], [])
        e.deposit(100000)
        for i in range(6):
            e.src.advance()
            if i == 3:
                e.deposit(500000)
            e.run_cycle()
        st = e.state()
        self.assertAlmostEqual(st["history"][-1]["pct"], st["reports"][-1]["return_pct"], places=1)

    def test_errors_do_not_hide_trades(self):
        e = new()
        e.run_cycle()
        n = len(e.state()["trades"])
        e.src.outage(True)
        for _ in range(70):
            e.run_cycle()
        st = e.state()
        self.assertEqual(len(st["trades"]), n)
        self.assertEqual(sum("연결하지 못했습니다" in x["msg"] for x in st["events"]), 1)
        e = new(1000000)
        e.s.set("v_fill", "partial")
        e.run_cycle()
        e._sync_orders(e.companies())
        e.snapshot(e.companies())
        self.assertEqual(report.build(e.s, 7, {k: k for k in S.CARDS})["buys"], len(e.s.rows("SELECT * FROM orders")))

    def test_same_database_cannot_run_twice(self):
        root = Path(__file__).resolve().parent.parent
        env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"}
        with tempfile.TemporaryDirectory() as d:
            args = [sys.executable, "-m", "app", "--port", "0", "--db", str(Path(d) / "a.db")]
            first = subprocess.Popen(args, cwd=root, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            try:
                while b"127.0.0.1" not in first.stdout.readline():
                    self.assertIsNone(first.poll())
                again = subprocess.run(args, cwd=root, env=env, capture_output=True, timeout=30)
                self.assertEqual(again.returncode, 2)
                self.assertIn("이미 실행 중", again.stderr.decode("utf-8"))
            finally:
                first.terminate()
                first.wait(10)
                first.stdout.close()
            out = subprocess.run([*args, "--allow-host", "x.ts.net"], cwd=root, env=env, capture_output=True, timeout=30)
            self.assertIn("--set-password", out.stderr.decode("utf-8"))  # 비밀번호 없이는 밖에 열지 않는다


class ManyAccounts(unittest.TestCase):
    def begin(self, *made, db=None):
        e = new(0)
        book = Accounts(e, db)
        return e, book, [book.create({"style": s, "market": m, "amount": 1000000, "goal": 10**8, "days": 365}) for s, m in made]

    def test_each_account_keeps_its_style_and_market(self):
        e, _, made = self.begin(("buffett", "KR"), ("buffett", "US"), ("lynch", "ALL"), ("trend", "US"), ("goal", "KR"), ("goal", "US"))
        for _ in range(30):
            e.src.advance()
            e.run_cycle()
        for a in made:
            rows = a.s.rows("SELECT strategy,symbol,cash_krw FROM trades")
            self.assertTrue(rows, a.info["name"])
            self.assertEqual({r["strategy"] for r in rows}, {"challenge" if a.info["style"] == "goal" else a.info["style"]})
            if a.info["market"] != "ALL":
                self.assertEqual({r["symbol"][:2] for r in rows}, {a.info["market"]})
            self.assertGreaterEqual(a.s.cash(), 0)
        self.assertEqual((e.s.principal(), e.s.positions()), (0, {}))
        self.assertEqual([a["id"] for a in e.state()["accounts"]], [a.info["id"] for a in made])

    def test_day_count(self):
        e, book, _ = self.begin()
        for _ in range(3):
            e.src.advance()
        a = book.create({"style": "lynch", "market": "KR", "amount": 100000})
        e.run_cycle()
        x = e.state()["accounts"][0]
        self.assertEqual((x["nth"], x["sessions"], x["from"], x["next_report"]), (1, 0, e.src.day(), {"left": 7, "label": "1주"}))
        for _ in range(5):  # 주말을 지나 달력으로는 7일이 흐른다
            e.src.advance()
            e.run_cycle()
        x = e.state()["accounts"][0]
        self.assertEqual((x["nth"], x["sessions"], x["next_report"]), (8, 5, {"left": 23, "label": "1개월"}))
        self.assertTrue(any(a.info["name"] in n["title"] and "1주" in n["title"] for n in e.state()["notices"]))

    def test_new_account_starts_at_once(self):
        e, book, (old,) = self.begin(("buffett", "US"))
        a = book.begin({"style": "lynch", "market": "US", "amount": 1000000})
        self.assertTrue(a.s.positions())
        self.assertEqual(old.s.positions(), {})  # 새 계좌만 점검한다
        n = len(a.s.rows("SELECT * FROM trades"))
        e.run_cycle()
        self.assertEqual(len(a.s.rows("SELECT * FROM trades")), n)  # 같은 날 두 번 사지 않는다
        e.src.outage(True)
        b = book.begin({"style": "lynch", "market": "US", "amount": 1000000})
        self.assertEqual(b.s.positions(), {})
        e.src.outage(False)
        e.set_stop(True)
        self.assertEqual(book.begin({"style": "lynch", "market": "US", "amount": 1000000}).s.positions(), {})

    def test_watch_list_tells_the_truth(self):
        """살 수 있다고 한 기업은 다음 점검에서 사고, 아니라고 한 기업은 사지 않는다."""
        for amount in (100000, 1000000):
            for style in (*S.CARDS, "goal"):
                for market in ("KR", "US", "ALL"):
                    e = new(0)
                    a = Accounts(e).create({"style": style, "market": market, "amount": amount, "goal": 10**8, "days": 365})
                    before = {x["symbol"]: x for x in e.state()["accounts"][0]["watch"]}
                    e.run_cycle()
                    bought = {s for _, s in a.s.positions()}
                    ready = {s for s, x in before.items() if x["state"] == "ready"}
                    self.assertLessEqual(bought, ready, (style, market, amount))
                    self.assertEqual(bool(bought), bool(ready), (style, market, amount))
                    after = e.state()["accounts"][0]
                    self.assertEqual({x["symbol"] for x in after["watch"] if x["state"] == "held"}, bought)
                    self.assertTrue(all(x["why"] for x in after["watch"] if x["state"] == "wait"))
                    self.assertTrue(after["method"]["buy"] and after["method"]["sell"])

    def test_news_follows_holdings(self):
        e, _, made = self.begin(("buffett", "KR"), ("trend", "US"))
        self.assertEqual(e.state()["news"], [])
        e.run_cycle()
        e.save_holding("KR-D", 1, 5000)
        st = e.state()
        held = {s for a in made for _, s in a.s.positions()} | {"KR-D"}
        self.assertEqual({x["symbol"] for x in st["news"]}, held)
        d = next(x for x in st["news"] if x["symbol"] == "KR-D")
        self.assertEqual((d["owners"], d["market"]), (["직접 산 종목"], "KR"))
        self.assertTrue(d["items"] and all(set(n) >= {"title", "date", "tone", "source"} for n in d["items"]))

    def test_problem_in_one_account_stays_there(self):
        e, _, (a, b) = self.begin(("buffett", "US"), ("lynch", "US"))
        a.reconcile = mock.Mock(side_effect=ValueError("x"))
        self.assertEqual(e.run_cycle(), "ok")
        self.assertTrue(b.s.positions())
        e, _, (a, b) = self.begin(("buffett", "US"), ("lynch", "US"))
        e.s.set("v_fill", "lost")
        self.assertEqual(e.run_cycle(), "mismatch")  # 자동 실행이 다시 확인하도록 알린다
        e.s.set("v_fill", "normal")
        self.assertEqual(e.run_cycle(), "ok")

    def test_loss_and_approval_are_per_account(self):
        e, book, (a, b) = self.begin(("buffett", "US"), ("trend", "KR"))
        e.save_settings({"mode": "approve"}, {})
        e.run_cycle()
        p = next(x for x in e.state()["accounts"] if x["id"] == a.info["id"])["proposals"][0]
        book.get(a.info["id"]).decide(p["id"], "approve")
        self.assertTrue(a.s.positions())
        self.assertEqual(b.s.positions(), {})
        a.s.set("halted", True)
        book.get(a.info["id"]).resume()
        self.assertFalse(a.s.get("halted"))

    def test_stop_covers_every_account(self):
        e, book, (a,) = self.begin(("buffett", "US"))
        e.set_stop(True)
        later = book.create({"style": "lynch", "market": "US", "amount": 100000})
        e.run_cycle()
        self.assertEqual((a.s.positions(), later.s.positions()), ({}, {}))
        e.set_stop(False)
        e.run_cycle()
        self.assertTrue(a.s.positions() and later.s.positions())

    def test_saved_and_removed(self):
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / "p.db"
            def start():
                e = Engine(s := Store(db), VirtualSource(s))
                return e, Accounts(e, db)
            e, book = start()
            a = book.create({"style": "buffett", "market": "US", "amount": 1000000, "name": "  내   계좌 "})
            b = book.create({"style": "goal", "market": "US", "amount": 100000, "goal": 10**8, "days": 365, "name": "내 계좌"})
            self.assertEqual((a.info["name"], b.info["name"]), ("내 계좌", "내 계좌 2"))
            e.run_cycle()
            held = a.s.positions().keys()
            for x in (a, b, e):
                x.s.db.close()
            e, book = start()
            self.assertEqual(e.accounts[a.info["id"]].s.positions().keys(), held)
            self.assertEqual(e.accounts[b.info["id"]].status(), "running")
            book.remove(a.info["id"])
            self.assertEqual(len(e.state()["accounts"]), 1)
            self.assertTrue((Path(d) / a.info["file"]).exists())  # 기록은 남는다
            with self.assertRaises(UserError):
                book.get(a.info["id"])
            for x in (e.accounts[b.info["id"]], e):
                x.s.db.close()
            self.assertEqual(len(start()[0].accounts), 1)

    def test_old_challenge_is_kept(self):
        with tempfile.TemporaryDirectory() as d:
            db, old = Path(d) / "p.db", Store(Path(d) / "p-challenge.db")
            for k, v in {"plan": {"start": "100000", "goal": "100000000", "days": 365, "from": "2026-01-05"}, "high": "100000", "status": "running"}.items():
                old.set(k, v)
            old.run("INSERT INTO deposits(ts,amount) VALUES('','100000')")
            old.db.close()
            e = Engine(s := Store(db), VirtualSource(s))
            Accounts(e, db)
            self.assertEqual(e.state()["accounts"][0]["goal"]["status"], "running")
            for x in (*e.accounts.values(), e):
                x.s.db.close()

    def test_bad_input_leaves_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / "p.db"
            e = Engine(s := Store(db), VirtualSource(s))
            book = Accounts(e, db)
            good = {"style": "lynch", "market": "KR", "amount": 100000}
            for bad in ({"style": "x"}, {"market": "JP"}, {"amount": 9999}, {"amount": "x"}, {"style": "goal"}):
                with self.assertRaises(UserError):
                    book.create({**good, **bad})
            self.assertEqual((e.accounts, len(list(Path(d).glob("*account*")))), ({}, 0))
            s.db.close()
        e, book, _ = self.begin()
        for _ in range(12):
            book.create(good)
        with self.assertRaisesRegex(UserError, "12개"):
            book.create(good)


class GoalChallenge(unittest.TestCase):
    def begin(self, amount=100000, goal=100000000, days=365, main=0):
        e = new(main)
        c = Accounts(e).create({"style": "goal", "market": "ALL", "amount": amount, "goal": goal, "days": days})
        return e, c

    def test_money_is_kept_apart(self):
        e, c = self.begin(main=100000)
        plain = new()
        for x in (e, plain):
            for _ in range(20):
                x.src.advance()
                x.run_cycle()
        self.assertTrue(c.s.rows("SELECT * FROM trades"))
        self.assertEqual((e.s.cash(), e.s.positions().keys()), (plain.s.cash(), plain.s.positions().keys()))
        self.assertEqual((e.s.principal(), c.s.principal()), (100000, 100000))

    def test_year_never_spends_more_than_it_has(self):
        for shock in (0, 3):
            e, c = self.begin()
            for i in range(280):
                e.src.advance()
                if shock and i % 5 == 0:
                    e.src.shock(shock)
                e.run_cycle()
                self.assertGreaterEqual(c.s.cash(), 0)
                self.assertLessEqual(len(c.s.positions()), 3)
                if c.status() == "ended":
                    break
            self.assertEqual(c.s.principal(), 100000)  # 돈을 더 넣지 않는다
            self.assertEqual((c.status(), c.s.positions(), c.open_orders()), ("ended", {}, []))
            self.assertFalse(e.s.rows("SELECT * FROM events WHERE msg LIKE '%점검 중 오류%'"))
            self.assertIn("끝났습니다", e.state()["notices"][0]["body"])

    def test_concentrates_when_behind(self):
        e, c = self.begin()
        e.run_cycle()
        self.assertGreater(len(c.s.positions()), 1)
        for equity, slots in ((95000, 3), (80000, 2), (50000, 2)):
            self.assertEqual(c.pace(D(equity))[2], slots)
        e.src.shock(8)  # 손절선 안에서 뒤처지게 한다
        for _ in range(25):
            e.src.advance()
            e.run_cycle()
        self.assertEqual(c.pace(c.equity(c.companies()))[2], 2)
        self.assertLessEqual(len(c.s.positions()), 2)

    def test_protects_money_when_losing(self):
        e, c = self.begin()
        for high, level in ((100000, 0), (118000, 1), (143000, 2)):
            c.s.set("high", str(high))
            self.assertEqual(c.guard(D(100000))[1], level)
        # 15% 줄면 절반까지만 산다
        c.s.set("high", "120000")
        e.run_cycle()
        invested = 100000 - c.s.cash()
        self.assertTrue(0 < invested <= 51000, invested)
        # 30% 줄면 새로 사지 않고 묻는다. 다시 올라도 답하기 전에는 사지 않는다
        e, c = self.begin()
        c.s.set("high", "150000")
        for _ in range(5):
            e.run_cycle()
            e.src.advance()
            c.s.set("high", "100000")
        self.assertEqual(c.s.rows("SELECT * FROM trades"), [])
        self.assertEqual(e.state()["accounts"][0]["goal"]["guard"], 2)
        self.assertEqual(sum("멈췄습니다" in n["title"] for n in e.state()["notices"]), 1)
        c.resume()
        e.run_cycle()
        self.assertTrue(c.s.positions())
        with self.assertRaises(UserError):
            c.resume()

    def test_short_holding(self):
        self.assertEqual((weekdays("2026-01-02", "2026-01-09"), weekdays("2026-01-02", "2026-01-02")), (5, 0))

        def after(days, change, cost="0"):
            e, c = self.begin()
            e.run_cycle(("KR",))
            (_, sym), pos = next(iter(c.s.positions().items()))
            for _ in range(days):
                e.src.advance()
            cs = e.companies()
            cs[sym]["price"] = pos["cost_native"] / pos["qty"] * (1 + D(change) / 100)
            c.s.run("UPDATE trades SET cost_krw=?", cost)
            c._trade(cs, ("KR",), 3, 0)
            return [json.loads(t["reason"])["exit"] for t in c.s.rows("SELECT reason FROM trades WHERE side='SELL' AND symbol=?", sym)]

        self.assertEqual(after(4, 1), [])
        self.assertEqual(after(5, 1), ["time"])
        self.assertEqual(after(5, 4), [])               # 오르는 종목은 계속 가져간다
        self.assertEqual(after(5, 1, cost="10000"), [])  # 비용을 많이 썼으면 덜 판다

    def test_paused_account_still_sells(self):
        e, c = self.begin()
        e.run_cycle()
        self.assertTrue(c.s.positions())
        c.s.set("paused", True)
        e.src.shock(20)
        e.src.advance()
        e.run_cycle()
        self.assertEqual(c.s.positions(), {})

    def test_trailing_stop_and_split(self):
        e, c = self.begin()
        e.run_cycle()
        sym = next(iter(c.s.positions()))[1]
        e.src.add_action("split", sym, 5)
        e.src.advance()
        e.run_cycle()
        self.assertFalse([t for t in c.s.rows("SELECT * FROM trades WHERE side='SELL'") if json.loads(t["reason"])["exit"] == "stop"])
        e.src.shock(15)
        e.src.advance()
        e.run_cycle()
        stops = [t for t in c.s.rows("SELECT * FROM trades WHERE side='SELL'") if json.loads(t["reason"])["exit"] == "stop"]
        self.assertTrue(stops)

    def test_ends_by_goal_or_user(self):
        e, c = self.begin(goal=100001)
        for _ in range(60):
            e.src.advance()
            e.run_cycle()
            if c.status() == "ended":
                break
        self.assertEqual(e.state()["accounts"][0]["goal"]["why"], "목표 금액에 도달했습니다")
        e, c = self.begin()
        e.run_cycle(("US",))
        c.quit()
        e.src.advance()
        e.run_cycle()
        self.assertEqual((c.status(), c.s.positions()), ("ended", {}))
        with self.assertRaises(UserError):
            e.book.deposit(c.info["id"], 1000)  # 도전에는 돈을 더 넣지 않는다

    def test_stop_and_bad_input(self):
        e, c = self.begin()
        e.set_stop(True)
        e.run_cycle()
        self.assertEqual(c.s.rows("SELECT * FROM trades"), [])
        e.set_stop(False)
        e.run_cycle()
        self.assertTrue(c.s.rows("SELECT * FROM trades"))
        for args in ((9999, 10**8, 365), (100000, 100000, 365), (100000, 10**8, 5), ("x", 10**8, 365), (100000, 10**8, "365")):
            with self.assertRaises(UserError):
                self.begin(*args)
        self.assertEqual(strength({"price": D(1), "news": None})[0], None)

    def test_error_does_not_stop_main_account(self):
        e, c = self.begin(main=100000)
        c._trade = mock.Mock(side_effect=ValueError("x"))
        self.assertEqual(e.run_cycle(), "ok")
        self.assertTrue(e.s.positions())
        self.assertTrue(e.s.rows("SELECT * FROM notices WHERE title LIKE '[목표 도전%'"))


class Login(unittest.TestCase):
    PW = "test-only-password"

    def setUp(self):
        self.e = new()
        set_password(self.e.s, self.PW)
        self.srv = make(self.e, 0, "HTTPS://My-PC.example.ts.net/", Auth.load(self.e.s))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def call(self, path, body=None, **headers):
        port = self.srv.server_address[1]
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        c.request("GET" if body is None else "POST", path, None if body is None else json.dumps(body),
                  {"Host": f"127.0.0.1:{port}", "X-App": "1", **headers})
        r = c.getresponse()
        raw = r.read()
        c.close()
        return r, raw

    def test_only_logged_in_people_can_see_or_act(self):
        for path, body in (("/api/state", None), ("/api/deposit", {"amount": 1}), ("/api/stop", {}), ("/api/none", {})):
            r, raw = self.call(path, body)
            self.assertEqual(r.status, 401)
            self.assertNotIn(b"equity", raw)
        self.assertEqual(self.e.s.principal(), 100000)
        self.assertEqual(self.call("/api/login", {"password": self.PW}, **{"X-App": ""})[0].status, 403)
        r, _ = self.call("/api/login", {"password": self.PW}, Host="my-pc.example.ts.net")
        cookie = r.getheader("Set-Cookie")
        for flag in ("HttpOnly", "SameSite=Strict", "Secure"):
            self.assertIn(flag, cookie)
        cookie = cookie.split(";")[0]
        r, raw = self.call("/api/state", Cookie=cookie)
        self.assertEqual((r.status, json.loads(raw)["secured"]), (200, True))
        self.assertNotIn(self.e.s.get("login")["hash"].encode(), raw)
        self.assertEqual(self.call("/api/state", Cookie="session=wrong")[0].status, 401)
        self.assertEqual(self.call("/api/logout", {}, Cookie=cookie)[0].status, 200)
        self.assertEqual(self.call("/api/state", Cookie=cookie)[0].status, 401)

    def test_guessing_is_slowed_down(self):
        for _ in range(4):
            self.assertIn("맞지 않습니다", self.call("/api/login", {"password": "wrong"})[1].decode())
        self.assertIn("잠갔습니다", self.call("/api/login", {"password": None})[1].decode())
        self.assertEqual(self.call("/api/login", {"password": self.PW})[0].status, 401)  # 잠긴 동안은 맞아도 안 된다
        self.assertTrue(self.e.s.rows("SELECT * FROM notices WHERE key LIKE 'login-%'"))

    def test_password_rules_and_storage(self):
        with self.assertRaises(ValueError):
            set_password(self.e.s, "short")
        self.assertNotIn(self.PW, json.dumps(self.e.s.rows("SELECT * FROM settings")))


class Operations(unittest.TestCase):
    def test_outage_is_reported_and_recovers(self):
        e = new()
        e.run_cycle()
        before = e.state()["equity"]
        e.src.outage(True)
        self.assertEqual(e.run_cycle(), "error")
        st = e.state()
        self.assertTrue(st["offline"] and st["last_error"])
        self.assertEqual(st["equity"], before)
        e.src.outage(False)
        self.assertEqual(e.run_cycle(), "ok")
        self.assertIsNone(e.state()["last_error"])

    def test_no_buy_before_earnings(self):
        e = new()
        for _ in range(40):
            for x in e.s.rows("SELECT symbol FROM orders WHERE day=? AND side='BUY'", e.src.day()):
                gap = date.fromisoformat(e.companies()[x["symbol"]]["next_earnings"]) - date.fromisoformat(e.src.day())
                self.assertGreater(gap.days, 3)
            e.src.advance()
            e.run_cycle()

    def test_report_ignores_deposits(self):
        e = new()
        e.run_cycle()
        first = e.state()["reports"][-1]["return_pct"]
        e.deposit(1000000)
        e.snapshot(e.companies())
        e.src.advance()
        e.save_settings({"excluded": [c for c in e.companies()]}, {})
        e.run_cycle()
        self.assertLess(abs(e.state()["reports"][-1]["return_pct"] - first), 5)

    def test_report_matches_ledger_without_new_deposits(self):
        e = new()
        for _ in range(50):
            e.src.advance()
            e.run_cycle()
        st = e.state()
        self.assertAlmostEqual(st["reports"][-1]["return_pct"], float(st["return_pct"]), places=1)
        self.assertAlmostEqual(sum(int(s["pnl"]) for s in st["reports"][-1]["strategies"]), int(st["equity"]) - 100000, delta=5)
        self.assertIn("1개월 보고서가 나왔습니다", [n["title"] for n in st["notices"]])

    def test_backup_and_old_database(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "paper.db"
            st = Store(path)
            e = Engine(st, VirtualSource(st))
            e.deposit(100000)
            e.run_cycle()
            copy = Store(st.backup())
            self.assertEqual(copy.cash(), st.cash())
            copy.db.close()
            # 이전 버전처럼 가상 계좌가 없는 기록도 이어받는다
            st.db.executescript("DROP TABLE vb_hold; DROP TABLE vb_orders; DELETE FROM settings WHERE key='vb_seeded';")
            self.assertEqual(Engine(st, VirtualSource(st)).reconcile(e.companies()), [])
            st.db.close()


class FakeRouter:
    """OpenRouter를 흉내 내는 로컬 서버. replies에 넣은 순서대로 답한다."""

    def __init__(self, *replies):
        self.seen, outer, queue = [], self, list(replies)

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.seen.append((body, dict(self.headers)))
                x = queue.pop(0) if len(queue) > 1 else queue[0]
                if callable(x):
                    x = x(json.loads(body["messages"][1]["content"]))
                code, out = x if isinstance(x, tuple) else (200, {"model": body["model"], "choices": [{"message": {"content": x}}]})
                self.send_response(code)
                if code == 302:
                    self.send_header("Location", out)
                self.end_headers()
                self.wfile.write(json.dumps(out).encode())

            def log_message(self, *a):
                pass

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def __enter__(self):
        self.ai = OpenRouter("SECRET-KEY", ("a/one:free", "b/two:free"), f"http://127.0.0.1:{self.srv.server_address[1]}", 5)
        return self

    def __exit__(self, *a):
        self.srv.shutdown()
        self.srv.server_close()

    def engine(self):
        st = Store(":memory:")
        e = Engine(st, VirtualSource(st), self.ai)
        e.deposit(100000)
        return e


def good(items):
    return "```json\n" + json.dumps({"items": [{"n": x["n"], "tone": 1, "themes": ["AI", "없는 주제"]} for x in items]}) + "\n```"


class NewsAI(unittest.TestCase):
    def test_each_title_is_sent_once_and_only_titles(self):
        with FakeRouter(good) as f:
            e = f.engine()
            e.save_holding("KR-D", 77, 91234)
            e.state()
            e.run_cycle()
            self.assertEqual(f.seen, [])  # 화면과 매매 점검은 AI를 기다리지 않음
            e.refresh_news()
            n = len(f.seen)
            e.refresh_news()
            e.state()
            self.assertEqual((len(f.seen), e.ai_calls()[1]), (n, n))
            titles = {a["title"] for c in e.src.companies().values() for a in c["articles"]}
            sent = [x["title"] for body, _ in f.seen for x in json.loads(body["messages"][1]["content"])]
            self.assertEqual(sorted(sent), sorted(titles))
            raw = json.dumps([b for b, _ in f.seen], ensure_ascii=False)
            for private in ("KR-D", "91234", "100000", "SECRET-KEY"):
                self.assertNotIn(private, raw)
            news = e.companies()["KR-D"]["news"][0]
            self.assertEqual((news["tone"], news["themes"], news["by"]), (1, ["AI"], "a/one:free"))
            self.assertNotIn("SECRET-KEY", json.dumps(e.state(), default=str))

    def test_falls_back_to_second_model(self):
        for bad in ((429, {}), (404, {}), (200, {"error": {"code": 502}}), (200, {"choices": []}), (200, []), "죄송합니다", '{"items":[]}'):
            with FakeRouter(bad, good) as f:
                f.engine().refresh_news()
                self.assertEqual([b["model"] for b, _ in f.seen][:2], ["a/one:free", "b/two:free"])

    def test_failure_keeps_trading_with_rules_and_waits(self):
        with FakeRouter((401, {"error": "SECRET-KEY"})) as f:
            e = f.engine()
            e.refresh_news()
            self.assertEqual(e.run_cycle(), "ok")
            self.assertTrue(e.s.positions())
            self.assertEqual(len(f.seen), 1)  # 키 문제는 다른 모델로 반복하지 않음
            e.refresh_news()
            self.assertEqual(len(f.seen), 1)  # 10분 동안 다시 묻지 않음
            self.assertEqual({n["by"] for c in e.companies().values() for n in c["news"]}, {"낱말 규칙"})
            self.assertIn("키", e.state()["ai"]["error"])
            with self.assertRaises(UserError):
                e.test_ai()

    def test_daily_cap(self):
        with FakeRouter((500, {})) as f:
            e = f.engine()
            e.save_settings({"ai_calls_day": 3}, {})
            for _ in range(5):
                e.ai_wait = 0
                e.refresh_news()
            self.assertEqual(len(f.seen), 3)
            e.save_settings({"ai_calls_day": 0}, {})
            e.ai_wait = 0
            e.refresh_news()
            self.assertEqual(len(f.seen), 3)

    def test_slow_drip_is_cut_off_and_screen_stays_usable(self):
        class Drip(BaseHTTPRequestHandler):
            def do_POST(self):
                self.send_response(200)
                self.end_headers()
                try:
                    for _ in range(100):  # 답 없이 빈칸만 계속 보내는 서버
                        self.wfile.write(b" ")
                        self.wfile.flush()
                        time.sleep(0.05)
                except OSError:
                    pass

            def log_message(self, *a):
                pass

        srv = HTTPServer(("127.0.0.1", 0), Drip)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            st = Store(":memory:")
            e = Engine(st, VirtualSource(st), OpenRouter("k", ("a/one:free",), f"http://127.0.0.1:{srv.server_address[1]}", 0.6))
            job = threading.Thread(target=e.refresh_news)
            start = time.monotonic()
            job.start()
            time.sleep(0.2)
            e.state()
            self.assertTrue(job.is_alive())  # AI를 기다리는 동안에도 화면은 바로 나온다
            job.join(3)
            self.assertLess(time.monotonic() - start, 2)
            self.assertTrue(e.state()["ai"]["error"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_bad_items_are_dropped(self):
        got = parse(json.dumps({"items": [{"n": 1, "tone": 1, "themes": "AI"}, {"n": 2, "tone": 5}, {"n": 9, "tone": 1},
                                          {"n": True, "tone": 1}, {"n": 3, "tone": "1"}, 7]}), 3)
        self.assertEqual(got, {1: {"tone": 1, "themes": []}})

    def test_key_does_not_follow_redirect(self):
        with FakeRouter(good) as other, FakeRouter((302, other.ai.url)) as f:
            with self.assertRaises(AIError):
                f.ai.ask("a/one:free", ["x"])
            self.assertEqual(other.seen, [])

    def test_env_file_and_free_only(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict("os.environ"):
            for k in ("OPENROUTER_API_KEY", "OPENROUTER_MODELS"):
                os.environ.pop(k, None)
            p = Path(d) / ".env"
            self.assertIsNone(OpenRouter.from_env(p))
            p.write_text("OPENROUTER_API_KEY=\n", encoding="utf-8")
            self.assertIsNone(OpenRouter.from_env(p))
            p.write_text('# 메모\nOPENROUTER_API_KEY="k1"\nOPENROUTER_MODELS=\n', encoding="utf-8-sig")  # 메모장 저장 형식
            self.assertEqual(OpenRouter.from_env(p).models[0], "nvidia/nemotron-3-ultra-550b-a55b:free")
            p.write_text("OPENROUTER_API_KEY=k1\nOPENROUTER_MODELS=a/x:free, a/paid\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                OpenRouter.from_env(p)


class FakeDart:
    """DART를 흉내 내는 로컬 서버. fin은 {(연도, 구분): 재무 줄}."""
    KEY = "k" * 40

    def __init__(self, fin=None, status=None):
        self.fin, self.status, self.seen, outer = fin or {}, status, [], self

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                u = urllib.parse.urlparse(self.path)
                q = dict(urllib.parse.parse_qsl(u.query))
                outer.seen.append((u.path, q))
                out = outer.answer(u.path, q)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(out if isinstance(out, bytes) else json.dumps(out).encode())

            def log_message(self, *a):
                pass

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def answer(self, path, q):
        if path == "/corpCode.xml":
            if self.status:
                return f"<result><status>{self.status}</status></result>".encode()
            corps = [("00000001", "가짜전자", "000001"), ("00000002", "가짜전자우주", "000002"), ("00000003", "비상장", " ")]
            xml = "<result>" + "".join(f"<list><corp_code>{c}</corp_code><corp_name>{n}</corp_name><stock_code>{s}</stock_code></list>"
                                       for c, n, s in corps) + "</result>"
            b = io.BytesIO()
            with zipfile.ZipFile(b, "w") as z:
                z.writestr("CORPCODE.xml", xml)
            return b.getvalue()
        if self.status:
            return {"status": self.status, "message": self.KEY}
        rows = ([{"report_nm": "주요사항보고서(유상증자결정)  ", "rcept_dt": "20261201", "rcept_no": "20261201000001"}]
                if path == "/list.json" else self.fin.get((int(q["bsns_year"]), q["fs_div"])))
        return {"status": "000", "list": rows} if rows else {"status": "013"}

    def __enter__(self):
        self.dart = Dart(self.KEY, f"http://127.0.0.1:{self.srv.server_address[1]}/", 5)
        return self

    def __exit__(self, *a):
        self.srv.shutdown()
        self.srv.server_close()

    def engine(self):
        st = Store(":memory:")
        return Engine(st, VirtualSource(st), None, self.dart)


def fin(rev, net, equity, debt):
    def row(div, account, name, v):
        return {"sj_div": div, "account_id": account, "account_nm": name, "currency": "KRW",
                **dict(zip(("thstrm_amount", "frmtrm_amount", "bfefrmtrm_amount"), map(str, v)))}
    return [row("SCE", "ifrs-full_Equity", "자본", (1, 1, 1)), row("IS", "ifrs-full_Revenue", "매출액", rev),
            row("IS", "-표준계정코드 미사용-", "영업이익(손실)", net), row("CIS", "ifrs_ProfitLoss", "순이익", net),
            row("BS", "ifrs-full_Equity", "자본총계", equity), row("BS", "ifrs-full_Liabilities", "부채총계", debt)]


Y = date.today().year - 1


class RealCompanies(unittest.TestCase):
    FIN = {(Y, "CFS"): fin((1200, 1000, 900), (150, 100, 90), (1000, 1000, 900), (500, 1, 1)),
           (Y - 3, "CFS"): fin((800, 700, 600), (80, 70, 60), (800, 700, 600), (1, 1, 1))}

    def test_reads_financials_and_disclosures_without_trading(self):
        with FakeDart(self.FIN) as f:
            e = f.engine()
            e.add_real("000001")
            x = e.state()["dart"]["items"][0]
            self.assertEqual(x["metrics"], {"rev_growth": 20.0, "eps_growth": 50.0, "roe_avg": 11.0, "roe_min": 10.0,
                                            "debt_ratio": 50.0})
            self.assertEqual([y["year"] for y in x["years"]], [Y - i for i in range(5)])
            self.assertEqual((x["basis"], x["years"][0]["operating"]), ("연결", 150))
            self.assertEqual((x["disclosures"][0]["title"], x["disclosures"][0]["tone"]), ("주요사항보고서(유상증자결정)", -1))
            buffett = next(v for v in x["views"] if v["name"] == "워런 버핏식")
            self.assertEqual((buffett["known"], buffett["total"]), (4, 5))  # PER은 주가가 없어 확인하지 않음
            self.assertNotIn("000001", e.companies())
            n = len(f.seen)
            e.state()
            e.refresh_dart()
            self.assertEqual(len(f.seen), n)  # 화면을 보거나 자료가 새것이면 다시 요청하지 않음
            self.assertNotIn(f.KEY, json.dumps(e.state(), default=str))
            e.delete_real("000001")
            self.assertEqual(e.state()["dart"]["items"], [])

    def test_separate_statements_and_older_year(self):
        with FakeDart({(Y - 1, "OFS"): self.FIN[(Y, "CFS")]}) as f:
            got = f.dart.report("00000001")
            self.assertEqual((got["basis"], got["years"][0]["year"]), ("개별", Y - 1))
            self.assertIsNone(got["metrics"]["roe_avg"])  # 5년치가 없으면 평균을 만들지 않음

    def test_missing_values_are_not_invented(self):
        a = read_accounts([{"sj_div": "IS", "account_id": "ifrs-full_Revenue", "thstrm_amount": "1,000", "frmtrm_amount": ""}])
        self.assertEqual((a["revenue"], a["net"]), ([1000, None, None], [None] * 3))
        year = {"revenue": 10, "net": 5, "equity": -1, "debt": 3}
        self.assertEqual(set(measure([year, {**year, "net": -5, "revenue": 0}]).values()), {None})
        with FakeDart() as f:
            e = f.engine()
            e.add_real("가짜 전자")
            self.assertEqual(e.state()["dart"]["items"][0]["years"], [])

    def test_search(self):
        with FakeDart(self.FIN) as f:
            e = f.engine()
            for q, word in (("가짜", "000002"), ("비상장", "찾지 못했습니다"), ("", "입력")):
                with self.assertRaisesRegex(UserError, word):
                    e.add_real(q)
            e.add_real("가짜전자")  # 이름이 정확히 같으면 비슷한 회사가 있어도 고른다
            with self.assertRaisesRegex(UserError, "이미"):
                e.add_real("000001")
            self.assertEqual([p for p, _ in f.seen].count("/corpCode.xml"), 1)
        with self.assertRaisesRegex(UserError, "인증키"):
            new().add_real("000001")

    def test_failure_keeps_old_data_and_hides_key(self):
        with FakeDart(self.FIN) as f:
            e = f.engine()
            e.add_real("000001")
            f.status = "010"
            e.refresh_dart("000001")
            x = e.state()["dart"]["items"][0]
            self.assertIn("등록되지 않은", x["error"])
            self.assertEqual(x["metrics"]["rev_growth"], 20.0)
            n = len(f.seen)
            e.refresh_dart()
            self.assertEqual(len(f.seen), n)  # 실패 직후 되풀이하지 않음
            self.assertNotIn(f.KEY, json.dumps(e.state(), default=str))
            with self.assertRaisesRegex(DartError, "등록되지 않은"):
                f.dart.corps()
        with self.assertRaisesRegex(DartError, "연결하지 못했거나") as x:
            f.dart.report("00000001")
        self.assertNotIn(f.KEY, str(x.exception))

    def test_env_key(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict("os.environ"):
            os.environ.pop("DART_API_KEY", None)
            p = Path(d) / ".env"
            p.write_text("OPENROUTER_API_KEY=x\n", encoding="utf-8")
            self.assertIsNone(Dart.from_env(p))
            p.write_text("DART_API_KEY=short\n", encoding="utf-8")
            with self.assertRaises(ValueError) as x:
                Dart.from_env(p)
            self.assertNotIn("short", str(x.exception))
            p.write_text("DART_API_KEY=" + "a1" * 20 + "\n", encoding="utf-8")
            self.assertTrue(Dart.from_env(p))


class Schedule(unittest.TestCase):
    never = staticmethod(lambda m, d: d.weekday() >= 5)

    def at(self, *a):
        return datetime(*a, tzinfo=scheduler.KST)

    def due(self, now, last=None):
        return [m for m, _ in scheduler.due(now, last or {}, self.never)]

    def test_hours_and_daylight_saving(self):
        self.assertEqual(self.due(self.at(2026, 1, 7, 9, 0)), [])
        self.assertEqual(self.due(self.at(2026, 1, 7, 9, 30)), ["KR"])
        self.assertEqual(self.due(self.at(2026, 1, 7, 9, 30), {"KR": "2026-01-07"}), [])
        self.assertEqual(self.due(self.at(2026, 1, 7, 23, 59)), [])      # 겨울은 자정부터
        self.assertEqual(self.due(self.at(2026, 1, 8, 0, 0)), ["US"])
        self.assertEqual(self.due(self.at(2026, 7, 8, 23, 0)), ["US"])   # 서머타임은 한 시간 빠르다
        self.assertEqual(self.due(self.at(2026, 1, 10, 0, 30)), ["US"])  # 한국 토요일 새벽은 미국 금요일
        self.assertEqual(self.due(self.at(2026, 1, 12, 0, 30)), [])
        for d, h in ((date(2026, 3, 7), -5), (date(2026, 3, 8), -4), (date(2026, 10, 31), -4), (date(2026, 11, 1), -5)):
            self.assertEqual(scheduler.us_zone(d).utcoffset(None), timedelta(hours=h))

    def test_tick_runs_each_market_once_and_reports_gap(self):
        e = new()
        e.set_autorun("schedule")
        s, utc = scheduler.Scheduler(e), timezone.utc
        for i in range(5):
            s.tick(self.at(2026, 1, 7, 9, 31).astimezone(utc), 1000 + i * 100)
        self.assertEqual(e.src.index(), 1)
        self.assertTrue(all(sym.startswith("KR") for _, sym in e.s.positions()))
        s.tick(self.at(2026, 1, 8, 0, 5).astimezone(utc), 9000)
        self.assertEqual(e.src.index(), 1)  # 같은 거래일이라 날짜를 또 넘기지 않음
        self.assertEqual(e.s.get("last_runs"), {"KR": "2026-01-07", "US": "2026-01-07"})
        self.assertTrue(e.s.rows("SELECT * FROM notices WHERE key LIKE 'gap%'"))


class Evaluation(unittest.TestCase):
    def ev(self, sym, bought=None, **change):
        c = {**new(0).companies()[sym], **change}
        return evaluate(c, S.defaults(), 75, 40, bought)

    def test_opinions(self):
        self.assertEqual(self.ev("KR-D")["opinion"], "매도 검토")
        self.assertEqual(self.ev("KR-A")["opinion"], "추가매수 검토")

    def test_missing_data_is_not_guessed(self):
        blank = {k: None for k in ("rev_growth", "eps_growth", "q_eps_growth", "roe_avg", "roe_min", "debt_ratio",
                                   "per", "psr", "roic", "earnings_yield", "volume_ratio", "news")}
        r = self.ev("KR-A", **blank)
        self.assertEqual(r["opinion"], "판단 보류")
        self.assertIn("최근 뉴스", r["missing"])

    def test_broken_thesis(self):
        c = new(0).companies()["KR-B"]
        bought = {"strategy": "buffett", **S.score("buffett", c, S.defaults()["buffett"])}
        r = self.ev("KR-B", bought, roe_avg=5, roe_min=1, debt_ratio=300)
        self.assertFalse(r["thesis"]["valid"])
        self.assertEqual(r["opinion"], "매도 검토")


class Settings(unittest.TestCase):
    def test_bad_values_rejected_without_saving(self):
        e = new()
        for s, c in (({"loss_limit": 0}, {}), ({"loss_limit": float("nan")}, {}), ({"buy_score": 30}, {}),
                     ({"x": 1}, {}), ({}, {"zzz": {}}), ({"loss_limit": 5}, {"lynch": {"limits": {"r99": 1}}})):
            with self.assertRaises(UserError):
                e.save_settings(s, c)
        self.assertEqual(e.settings()[0]["loss_limit"], 10)
        for v in ("abc", -1, 0, "NaN", None, 10.5):
            with self.assertRaises(UserError):
                e.deposit(v)


class Web(unittest.TestCase):
    def test_http(self):
        srv = make(new(), 0, "my-pc.example.ts.net")
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"

        def call(path, body=None, **headers):
            req = urllib.request.Request(base + path, body, headers)
            try:
                with urllib.request.urlopen(req) as r:
                    return r.status, r.read()
            except urllib.error.HTTPError as x:
                return x.code, x.read()
        try:
            self.assertEqual(call("/")[0], 200)
            self.assertEqual(call("/api/run", b"{}")[0], 403)
            self.assertEqual(call("/api/state", Host="evil.example")[0], 403)
            self.assertEqual(call("/api/state", Host="my-pc.example.ts.net")[0], 200)
            code, out = call("/api/next-day", b"{}", **{"X-App": "1"})
            self.assertEqual(code, 200)
            self.assertTrue(json.loads(out)["program"])
            self.assertEqual(call("/api/run", b"[1]", **{"X-App": "1"})[0], 400)
        finally:
            srv.shutdown()
            srv.server_close()


class WebSafety(unittest.TestCase):
    def setUp(self):
        self.e = new()
        self.srv = make(self.e, 0)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def test_compressed_answer_is_the_same(self):
        r = urllib.request.urlopen(urllib.request.Request(self.url + "/api/state", headers={"Accept-Encoding": "gzip"}))
        packed, plain = r.read(), urllib.request.urlopen(self.url + "/api/state").read()
        self.assertEqual(r.headers["Content-Encoding"], "gzip")
        self.assertEqual(json.loads(gzip.decompress(packed)), json.loads(plain))
        self.assertLess(len(packed), len(plain) / 3)

    def test_state_error_is_answered(self):
        self.e.state = mock.Mock(side_effect=ValueError("x"))
        with mock.patch("sys.stderr"), self.assertRaises(urllib.error.HTTPError) as x:
            urllib.request.urlopen(self.url + "/api/state")
        self.assertEqual(x.exception.code, 500)
        x.exception.close()

    def test_practice_is_blocked_during_real_schedule(self):
        self.e.set_autorun("schedule")
        for path, body in (("next-day", b"{}"), ("test", b'{"kind":"shock"}')):
            with self.assertRaises(urllib.error.HTTPError) as x:
                urllib.request.urlopen(urllib.request.Request(self.url + "/api/" + path, body, {"X-App": "1"}))
            self.assertEqual(x.exception.code, 400)
            x.exception.close()
        self.assertEqual(self.e.src.index(), 0)


class Toss(unittest.TestCase):
    def test_reader_against_fake_server(self):
        log = []

        class Fake(BaseHTTPRequestHandler):
            def out(self, code, body, **h):
                self.send_response(code)
                for k, v in h.items():
                    self.send_header(k.replace("_", "-"), v)
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                log.append("token")
                self.out(200, {"access_token": f"t{log.count('token')}", "token_type": "Bearer", "expires_in": 86400})

            def do_GET(self):
                log.append((self.path, self.headers["Authorization"], self.headers["X-Tossinvest-Account"]))
                n = sum(isinstance(x, tuple) for x in log)
                if n == 1:
                    self.out(401, {})
                elif n == 2:
                    self.out(429, {}, Retry_After="2")
                elif n == 3:
                    self.out(200, {"result": {"items": [{"symbol": "X", "name": "n", "quantity": "1.5", "currency": "USD",
                                                         "averagePurchasePrice": "10", "lastPrice": "11"}]}})
                else:
                    self.out(403, {})

            def log_message(self, *a):
                pass

        srv, slept = HTTPServer(("127.0.0.1", 0), Fake), []
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            t = TossReader("id", "SECRET", f"http://127.0.0.1:{srv.server_address[1]}", slept.append)
            self.assertEqual(t.holdings(7)[0]["qty"], "1.5")
            self.assertEqual(slept, [2.0])
            self.assertEqual(log.count("token"), 2)
            self.assertEqual(log[-1][1:], ("Bearer t2", "7"))
            with self.assertRaises(TossError) as x:
                t.accounts()
            self.assertNotIn("SECRET", str(x.exception))
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()


class Live(unittest.TestCase):
    """실제 자료 연결. 외부로 나가지 않고 명세 모양의 가짜 서버로만 시험한다."""
    OPEN_KR = datetime(2027, 3, 3, 1, 0, tzinfo=timezone.utc)   # 수요일 10:00 KST
    OPEN_US = datetime(2027, 3, 3, 15, 30, tzinfo=timezone.utc)  # 같은 날 10:30 뉴욕

    def setUp(self):
        self.t = FakeToss(self.OPEN_KR)
        self.addCleanup(self.t.close)
        self.start()

    def start(self, dart=True, sec=True, store=None, cache=":memory:"):
        clock = lambda: self.t.now
        reader = TossReader("id", "SECRET", self.t.url)
        self.src = LiveSource(reader, FakeFinance() if dart else None, FakeFacts() if sec else None, cache, clock)
        self.e = Engine(store or Store(":memory:"), self.src, broker=TossHoldings(reader, self.src.c, clock))
        self.src.wanted, self.book = self.e.wanted, Accounts(self.e)

    def fill(self):
        for _ in range(120):
            self.src.refresh()
            if self.src.ready():
                return
        self.fail(f"자료가 준비되지 않았습니다: {self.src.progress()} {self.src.errors}")

    def account(self, style="buffett", market="ALL", amount=1000000):
        return self.book.begin({"style": style, "market": market, "amount": amount, "goal": 10**8, "days": 365})

    def go(self, at):
        self.t.now = at
        self.src.refresh()
        while any((self.src.c.get("candle-" + s) or {}).get("for") != self.src._local(self.src.c.get("info")[s]["market"]) for s in self.src.symbols()):
            self.src.refresh()

    def test_collects_and_values_companies(self):
        with self.assertRaises(SourceError):
            self.src.companies()
        self.assertTrue(self.e.state()["loading"])
        self.fill()
        cs = self.src.companies()
        self.assertEqual({c["market"] for c in cs.values()}, {"KR", "US"})
        self.assertEqual(len(cs), 60)
        for bad in KR[1:4]:  # ETF, 우선주, 거래정지는 후보에 넣지 않는다
            self.assertNotIn(bad, cs)
        c, u = cs[KR[0]], cs[US[0]]
        self.assertEqual((c["per"], c["psr"], c["sector"], c["news"] if "news" in c else None), (10.0, 1.0, "기술", None))
        self.assertAlmostEqual(c["high52"], 10500)
        self.assertEqual(c["volume_ratio"], 1.0)
        self.assertAlmostEqual(u["per"], 10.0)
        self.assertIsNone(u["articles"])  # 미국 뉴스는 연결 전이라 0건이 아니라 모름이다
        self.assertIsNone(self.e.state()["loading"])
        self.assertTrue(all(m == "GET" or p == "/oauth2/token" for m, p, _ in self.t.log))

    def test_trades_only_in_open_market(self):
        self.fill()
        a = self.account()
        self.assertTrue(a.s.positions())
        self.assertTrue(all(s in KR for _, s in a.s.positions()))  # 국내 장중에는 국내만 산다
        self.go(self.OPEN_US)
        self.assertEqual(self.src.day(), "2027-03-03")  # 그날 밤 미국 장도 같은 거래일
        self.e.run_cycle(("US",))
        self.assertTrue(any(s in US for _, s in a.s.positions()))
        n = len(a.s.rows("SELECT * FROM trades"))
        self.go(datetime(2027, 3, 3, 9, 0, tzinfo=timezone.utc))  # 둘 다 닫힌 시간
        b = self.account("lynch")
        self.e.run_cycle()
        self.assertEqual((b.s.positions(), len(a.s.rows("SELECT * FROM trades"))), ({}, n))

    def test_half_day_and_holiday(self):
        self.t.holidays.add(date(2027, 3, 3))
        self.fill()
        self.assertFalse(self.src.is_open("KR"))
        self.assertTrue(self.src.closed("KR", date(2027, 3, 3)))
        self.assertFalse(self.src.closed("KR", date(2027, 3, 4)))
        self.assertEqual(self.account().s.positions(), {})

    def test_stale_price_stops_trading(self):
        self.fill()
        self.t.fail.add("/api/v1/prices")
        self.t.now += timedelta(minutes=11)
        self.src.refresh()
        self.assertEqual(self.e.run_cycle(), "error")
        self.assertTrue(self.e.state()["offline"])
        self.assertNotIn("SECRET", json.dumps(self.e.state(), ensure_ascii=False, default=str))
        self.t.fail.clear()
        self.t.now += timedelta(minutes=2)
        self.src.refresh()
        self.assertEqual(self.e.run_cycle(), "ok")

    def test_quiet_stock_is_not_traded(self):
        self.t.quiet.update(KR)
        self.fill()
        self.assertEqual(self.account(market="KR").s.positions(), {})

    def test_split_keeps_value(self):
        self.fill()
        a = self.account("buffett", "KR")
        (_, sym), p = next(iter(a.s.positions().items()))
        before = a.equity(self.e.companies())
        self.t.split[sym] = 5
        self.t.now += timedelta(minutes=5)
        self.src.refresh()  # 분할된 가격이 일봉보다 먼저 온 때: 손실로 보지 않고 그 종목을 잠시 뺀다
        self.assertNotIn(sym, self.src.companies())
        self.e.run_cycle()
        self.assertFalse(a.s.get("halted", False))
        self.go(self.OPEN_KR + timedelta(days=1))
        self.e.run_cycle()
        self.assertEqual(a.s.positions()[p["strategy"], sym]["qty"], p["qty"] * 5)
        self.assertAlmostEqual(float(a.equity(self.src.companies())), float(before), delta=float(before) * .01)
        self.go(self.OPEN_KR + timedelta(days=2))
        self.assertEqual(len(self.src.actions()), 1)

    def test_split_ratio(self):
        self.assertIsNone(split_ratio(D(100), D(98)))
        self.assertEqual(split_ratio(D(100), D(20)), 5)
        self.assertEqual(split_ratio(D(10), D(100)), D(1) / 10)
        self.assertEqual(split_ratio(D(100), D(70)), 0)

    def test_missing_finance_is_not_guessed(self):
        self.start(dart=False, sec=False)
        self.fill()
        for style in S.CARDS:
            self.assertEqual(self.account(style).s.positions(), {}, style)
        self.assertEqual(value({}, None, 1e12)["per"], None)
        self.assertEqual(value({}, {"net": -5, "revenue": 10}, 100)["per"], -20)
        self.assertFalse(S.score("buffett", {"per": -20}, S.defaults()["buffett"])["checks"][4]["ok"])

    def test_share_mismatch_drops_valuation(self):
        self.fill()
        s = US[0]
        got = self.src.c.get("report-" + s)
        got["base"]["shares"] *= 10
        self.src.c.put("report-" + s, got, self.src._t())
        self.assertIsNone(self.src.companies()[s]["per"])

    def test_toss_holdings_are_read_only(self):
        self.t.holdings = [{"symbol": "ETF1", "name": "x", "currency": "USD", "quantity": "2.5", "averagePurchasePrice": "20", "lastPrice": "30"},
                           {"symbol": KR[4], "name": "x", "currency": "KRW", "quantity": "3", "averagePurchasePrice": "9000", "lastPrice": "1"}]
        self.fill()
        self.e.feed()
        self.assertEqual(self.e.state()["unimported"], 2)
        self.e.import_holdings()
        self.src.refresh()
        m = {x["symbol"]: x for x in self.e.state()["manual"]}
        self.assertEqual((m["ETF1"]["qty"], m["ETF1"]["avg"], m["ETF1"]["pnl_pct"]), ("2.5", "20.00", "50.00"))
        self.assertEqual(m["ETF1"]["evaluation"]["opinion"], "판단 보류")
        self.t.holdings[1]["quantity"], self.t.holdings[1]["averagePurchasePrice"] = "5", "9500"
        self.e.broker.tried = 0
        self.e.feed()
        self.assertEqual({x["symbol"]: (x["qty"], x["avg"]) for x in self.e.state()["manual"]}[KR[4]], ("5", "9500.00"))
        self.t.fail.add("/api/v1/holdings")  # 조회에 실패했다고 판 것으로 보지 않는다
        self.e.broker.tried = 0
        self.e.feed()
        self.e.run_cycle()
        self.assertEqual(len(self.e.state()["manual"]), 2)
        self.assertNotIn("000-SECRET-1", json.dumps(self.e.state(), ensure_ascii=False, default=str))
        for f in (self.e.broker.place, self.e.broker.cancel):
            with self.assertRaises(RuntimeError):
                f("x")
        self.assertFalse([x for x in self.t.log if "order" in x[1]])
        with self.assertRaises(UserError):
            self.book.deposit(None, "100000")

    def test_add_holding_by_code(self):
        self.fill()
        self.e.save_holding("etf1", "1", "20")
        self.src.refresh()
        self.assertEqual(self.e.state()["manual"][0]["name"], "US Company ETF1")
        for bad in ("NOPE", "", "A B", "../x"):
            with self.assertRaises(UserError):
                self.e.save_holding(bad, "1", "20")

    def test_restart_uses_saved_data(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "c.db"
            self.start(cache=path)
            self.fill()
            self.src.c.db.close()
            self.t.log.clear()
            self.start(cache=path)
            self.src.refresh()
            self.assertTrue(self.src.ready())
            self.assertLess(len(self.t.log), 6)
            self.src.c.db.close()

    def test_bad_answers_do_not_break(self):
        self.t.fail.update(["/api/v1/sectors", "/api/v1/rankings"])
        for _ in range(3):
            self.src.refresh()
        self.assertFalse(self.src.ready())
        self.assertIn("토스", self.src.error)
        with mock.patch.object(self.t, "answer", lambda *a: "이상한 답"):
            self.t.fail.clear()
            self.t.now += timedelta(minutes=2)
            self.src.refresh()
        self.t.now += timedelta(minutes=2)
        self.fill()
        self.assertIsNone(self.src.error)

    def test_schedule_waits_until_ready(self):
        self.e.s.set("autorun", "schedule")
        sch = scheduler.Scheduler(self.e)
        sch.tick(self.t.now, 100)
        self.assertIsNone(self.e.s.get("last_error"))
        self.fill()
        a = self.book.create({"style": "buffett", "market": "KR", "amount": 1000000})
        sch.tick(self.t.now, 200)
        self.assertTrue(a.s.positions())
        self.assertEqual(self.e.s.get("last_runs"), {"KR": "2027-03-03"})

    def test_practice_is_blocked(self):
        srv = make(self.e, 0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            for name, body in (("next-day", {}), ("test", {"kind": "shock"}), ("autorun", {"mode": "demo"})):
                req = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/api/{name}", json.dumps(body).encode(), {"X-App": "1"})
                with self.assertRaises(urllib.error.HTTPError) as x:
                    urllib.request.urlopen(req)
                self.assertEqual(x.exception.code, 400)
                x.exception.close()
        finally:
            srv.shutdown()
            srv.server_close()

    def test_keys_from_env(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, clear=True):
            f = Path(d) / ".env"
            f.write_text("TOSS_CLIENT_ID=\nTOSS_CLIENT_SECRET=\nSEC_CONTACT=\n", encoding="utf-8")
            self.assertEqual((TossReader.from_env(f), Sec.from_env(f)), (None, None))
            f.write_text("TOSS_CLIENT_ID=a\nSEC_CONTACT=x\n", encoding="utf-8")
            for c in (TossReader, Sec):
                with self.assertRaises(ValueError):
                    c.from_env(f)

    def test_sec_facts(self):
        def rows(vals, days=364):
            return {"units": {"USD": [{"start": str(date(y, 12, 31) - timedelta(days=days)), "end": f"{y}-12-31", "val": v, "filed": f"{y + 1}-02-01"}
                                      for y, v in vals.items()]}}

        def point(vals):
            return {"units": {"USD": [{"end": f"{y}-12-31", "val": v, "filed": f"{y + 1}-02-01"} for y, v in vals.items()]}}
        ys = range(2021, 2026)
        facts = {"Assets": point({y: 300 for y in ys}), "StockholdersEquity": point({y: 100 for y in ys}),
                 "NetIncomeLoss": rows({y: 20 for y in ys}), "OperatingIncomeLoss": rows({2025: 30}),
                 "Revenues": rows({2024: 100}), "RevenueFromContractWithCustomerExcludingAssessedTax": rows({2025: 130, 2024: 90}),
                 "EarningsPerShareDiluted": {"units": {"USD/shares": rows({2025: 3, 2024: 2})["units"]["USD"] + rows({2025: 9, 2024: 6}, 90)["units"]["USD"]}}}
        got = read_facts({"facts": {"us-gaap": facts}})
        self.assertEqual(got["metrics"], {"rev_growth": 30.0, "eps_growth": 50.0, "q_eps_growth": 50.0, "roe_avg": 20.0, "roe_min": 20.0, "debt_ratio": 200.0})
        self.assertEqual((got["base"]["debt"], got["base"]["capital"]), (200, None))
        with self.assertRaises(SecError):
            read_facts({"facts": {"ifrs-full": {}}})

    def test_program_starts_with_real_source(self):
        """실행 파일 전체 과정. 토스 주소만 가짜 서버로 바꾼다."""
        code = ("import sys, runpy; from unittest import mock; from app import toss;"
                f"r = toss.TossReader('id', 'SECRET', {self.t.url!r});"
                "mock.patch.object(toss.TossReader, 'from_env', lambda p: r).start(); runpy.run_module('app', run_name='__main__')")
        env = {**os.environ, "DART_API_KEY": "", "OPENROUTER_API_KEY": "", "SEC_CONTACT": "", "PYTHONUTF8": "1"}
        self.t.now = datetime.now(timezone.utc)
        with tempfile.TemporaryDirectory() as d:
            db = str(Path(d) / "x.db")
            p = subprocess.Popen([sys.executable, "-u", "-c", code, "--port", "0", "--db", db], env=env, text=True, encoding="utf-8",
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            try:
                url = next(line for line in p.stdout if line.startswith("http")).split()[0]
                for _ in range(60):
                    s = json.load(urllib.request.urlopen(url + "/api/state"))
                    if not s["loading"]:
                        break
                    time.sleep(.25)
                self.assertEqual((s["live"], s["loading"], s["source"]), (True, None, "실제 시세"))
                self.assertEqual(len(s["stocks"]), 60)
            finally:
                p.terminate()
                p.communicate()
            again = subprocess.run([sys.executable, "-m", "app", "--demo", "--port", "0", "--db", db], env=env, capture_output=True, text=True,
                                   encoding="utf-8", timeout=20)
            self.assertIn("다른 방식", again.stderr)  # 지어낸 자료와 실제 자료의 기록을 섞지 않는다
