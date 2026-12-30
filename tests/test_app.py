import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

from app import strategies as S
from app.engine import Engine, UserError
from app.evaluate import evaluate
from app import scheduler
from app.openrouter import AIError, OpenRouter, parse
from app.server import make
from app.store import Store
from app.toss import TossError, TossReader
from app.virtual import VirtualSource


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
