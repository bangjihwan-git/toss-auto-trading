import json
import threading
import unittest
import urllib.error
import urllib.request
from decimal import Decimal as D
from http.server import BaseHTTPRequestHandler, HTTPServer

from app import strategies as S
from app.engine import Engine, UserError
from app.evaluate import evaluate
from app.sample import SampleSource
from app.server import make
from app.store import Store
from app.toss import TossError, TossReader


def new(deposit=100000):
    st = Store(":memory:")
    e = Engine(st, SampleSource(st))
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
        cs, pos = e.src.companies(), e.s.positions()
        self.assertTrue(pos)
        self.assertGreaterEqual(e.s.cash(), 20000)  # 추가매수용 예비 현금
        for sym in {k[1] for k in pos}:
            total = sum(e.value(p["qty"], cs[sym]) for k, p in pos.items() if k[1] == sym)
            self.assertLessEqual(total, 30000)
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
        c, r = e.src.companies()["KR-B"], {"strategy": "lynch", "summary": "t", "checks": []}
        self.assertTrue(e.buy("lynch", c, D(20000), r, "same"))
        cash = e.s.cash()
        self.assertFalse(e.buy("lynch", c, D(20000), r, "same"))
        self.assertEqual(e.s.cash(), cash)

    def test_round_trip_loses_only_costs(self):
        e = new()
        for sym in ("KR-B", "US-B"):
            c, r = e.src.companies()[sym], {"strategy": "lynch", "summary": "t", "checks": []}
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
        e._check_guard(e.src.companies())
        self.assertFalse(e.s.get("halted"))
        e.src.shock(40)
        e._check_guard(e.src.companies())
        self.assertTrue(e.s.get("halted"))


class Evaluation(unittest.TestCase):
    def ev(self, sym, bought=None, **change):
        c = {**new(0).src.companies()[sym], **change}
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
        c = new(0).src.companies()["KR-B"]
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
