"""가상 매매 엔진. 이 버전에는 실제 주문을 보내는 코드가 없다."""
import json
import sqlite3
import threading
from decimal import ROUND_DOWN, Decimal as D

from . import strategies as S
from .evaluate import MIN_COVERAGE, evaluate
from .store import now

DEFAULTS = {
    "mode": "auto",            # auto: 알아서 매매, approve: 승인 후 매매
    "allocation": "auto",      # auto: 후보 점수에 따라 배분, manual: 비중 직접 지정
    "loss_limit": 10,          # 원금 대비 손실 %
    "buy_score": 75, "sell_score": 40,
    "max_symbol_pct": 30,      # 한 종목이 전체 자산에서 차지할 최대 비중
    "cash_reserve_pct": 20,    # 자동 매수가 쓰지 않고 추가매수용으로 남겨 둘 현금
    "excluded": [],
    # 아래 비용은 가정값이다. 실제 운용 전에 본인 계좌의 값으로 바꿔야 한다.
    "fee_pct_kr": 0.015, "fee_pct_us": 0.1, "sell_tax_pct_kr": 0.2, "fx_spread_pct": 0.1,
}
RANGES = {"loss_limit": (1, 90), "buy_score": (1, 100), "sell_score": (0, 99), "max_symbol_pct": (1, 100),
          "cash_reserve_pct": (0, 90),
          "fee_pct_kr": (0, 5), "fee_pct_us": (0, 5), "sell_tax_pct_kr": (0, 5), "fx_spread_pct": (0, 5)}
WON = D(1)


class UserError(Exception):
    """화면에 그대로 보여줄 수 있는 오류."""


def number(v, lo, hi, label):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:
        raise UserError(f"{label}은(는) {lo}~{hi} 사이 숫자여야 합니다")
    return v


def positive(v, label):
    try:
        d = D(str(v))
    except ArithmeticError:
        raise UserError(f"{label}을(를) 숫자로 입력하세요")
    if not d.is_finite() or not 0 < d <= D("1e12"):
        raise UserError(f"{label}은(는) 0보다 커야 합니다")
    return d


class Engine:
    def __init__(self, store, source):
        self.s, self.src, self.lock = store, source, threading.RLock()

    # ---- 설정 ----
    def settings(self):
        conf = {**DEFAULTS, **self.s.get("settings", {})}
        cards = S.defaults()
        for k, v in self.s.get("cards", {}).items():
            cards[k].update({**v, "limits": {**cards[k]["limits"], **v.get("limits", {})}})
        return conf, cards

    def save_settings(self, patch, card_patch):
        with self.lock:
            conf, cards = self.settings()
            for k, v in patch.items():
                if k in RANGES:
                    conf[k] = number(v, *RANGES[k], k)
                elif k == "mode" and v in ("auto", "approve") or k == "allocation" and v in ("auto", "manual"):
                    conf[k] = v
                elif k == "excluded" and isinstance(v, list) and all(isinstance(x, str) for x in v):
                    conf[k] = sorted({x.strip().upper() for x in v if x.strip()})
                else:
                    raise UserError(f"알 수 없는 설정입니다: {k}")
            if conf["sell_score"] >= conf["buy_score"]:
                raise UserError("매도 기준 점수는 매수 기준 점수보다 낮아야 합니다")
            for k, p in card_patch.items():
                if k not in cards:
                    raise UserError(f"알 수 없는 투자법입니다: {k}")
                for f, v in p.items():
                    if f == "enabled" and isinstance(v, bool):
                        cards[k][f] = v
                    elif f in ("weight", "stop_loss"):
                        cards[k][f] = number(v, 0, 100, f)
                    elif f == "limits" and isinstance(v, dict) and set(v) <= set(cards[k]["limits"]):
                        cards[k][f].update({i: number(x, -1000, 1000, "기준값") for i, x in v.items()})
                    else:
                        raise UserError(f"알 수 없는 투자법 설정입니다: {f}")
            self.s.set("settings", conf)
            self.s.set("cards", cards)

    # ---- 계산 ----
    def value(self, qty, c):
        return qty * c["price"] * (self.src.fx() if c["currency"] == "USD" else 1)

    def equity(self, companies):
        total = self.s.cash()
        for p in self.s.positions().values():
            c = companies.get(p["symbol"])
            # 시세가 없으면 0원으로 보지 않고 매입 원가로 둔다
            total += self.value(p["qty"], c) if c else p["cost_krw"]
        return total

    def loss_pct(self, equity):
        base = self.s.principal()
        return (base - equity) / base * 100 if base else D(0)

    # ---- 가상 체결 ----
    def _record(self, cid, strategy, c, side, qty, cost, cash, reason):
        try:
            self.s.run("INSERT INTO trades(ts,day,client_id,strategy,symbol,side,qty,price,fx,cost_krw,cash_krw,reason)"
                       " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", now(), self.src.day(), cid, strategy, c["symbol"], side,
                       str(qty), str(c["price"]), str(self.src.fx()), str(cost), str(cash),
                       json.dumps(reason, ensure_ascii=False))
        except sqlite3.IntegrityError:
            self.s.event("warn", f"중복 주문을 막았습니다: {cid}")
            return False
        self.s.event("trade", f"[가상] {c['name']} {'매수' if side == 'BUY' else '매도'} {qty}주 · "
                              f"{S.CARDS[strategy]['name']} · {reason['summary']}")
        return True

    def _rates(self, c):
        conf, _ = self.settings()
        us = c["currency"] == "USD"
        fee = D(str(conf["fee_pct_us" if us else "fee_pct_kr"])) / 100
        spread = D(str(conf["fx_spread_pct"])) / 100 if us else D(0)
        tax = D(0) if us else D(str(conf["sell_tax_pct_kr"])) / 100
        return fee, spread, tax

    def plan_buy(self, c, amount):
        """amount원 이하로 살 수 있는 수량과 실제 지출. 국내는 1주 단위, 미국은 달러 금액 주문이다."""
        fee, spread, _ = self._rates(c)
        amount = min(amount, self.s.cash())
        if amount <= 0:
            return D(0), D(0), D(0)
        if c["currency"] == "USD":
            rate = self.src.fx() * (1 + spread)
            usd = (amount / (rate * (1 + fee))).quantize(D("0.01"), ROUND_DOWN)
            if usd < 1:  # 1달러 미만 주문은 하지 않는다 (보수적으로 둔 값)
                return D(0), D(0), D(0)
            qty = (usd / c["price"]).quantize(D("0.000001"), ROUND_DOWN)
            spent = (usd * (1 + fee) * rate).quantize(WON, ROUND_DOWN)
        else:
            qty = (amount / (c["price"] * (1 + fee))).quantize(D(1), ROUND_DOWN)
            spent = (qty * c["price"] * (1 + fee)).quantize(WON, ROUND_DOWN)
        if qty <= 0:
            return D(0), D(0), D(0)
        return qty, spent, max(D(0), spent - self.value(qty, c))

    def buy(self, strategy, c, amount, reason, cid):
        qty, spent, cost = self.plan_buy(c, amount)
        return bool(qty) and self._record(cid, strategy, c, "BUY", qty, cost, -spent, reason)

    def sell(self, strategy, c, reason, cid):
        p = self.s.positions().get((strategy, c["symbol"]))
        if not p:
            return False
        fee, spread, tax = self._rates(c)
        gross = self.value(p["qty"], c)
        got = (gross * (1 - spread) * (1 - fee - tax)).quantize(WON, ROUND_DOWN)
        return self._record(cid, strategy, c, "SELL", p["qty"], gross - got, got, reason)

    # ---- 자동 운용 ----
    def candidates(self, companies=None):
        conf, cards = self.settings()
        out = []
        for c in (companies or self.src.companies()).values():
            for k in S.CARDS:
                r = S.score(k, c, cards[k])
                out.append({"strategy": k, "strategy_name": S.CARDS[k]["name"], "symbol": c["symbol"],
                            "name": c["name"], "market": c["market"], **r,
                            "pass": r["coverage"] >= MIN_COVERAGE and r["score"] >= conf["buy_score"]})
        return sorted(out, key=lambda x: (-x["score"], x["symbol"], x["strategy"]))

    def weights(self, cands):
        conf, cards = self.settings()
        on = [k for k in S.CARDS if cards[k]["enabled"]]
        if conf["allocation"] == "manual":
            raw = {k: D(str(cards[k]["weight"])) for k in on}
        else:  # 통과한 상위 3개 후보 점수의 합이 큰 투자법에 더 배분한다
            raw = {k: D(sum([x["score"] for x in cands if x["strategy"] == k and x["pass"]][:3])) for k in on}
        total = sum(raw.values())
        return {k: v / total if total else D(0) for k, v in raw.items()}

    def _reason(self, strategy, r, summary):
        return {"strategy": strategy, "summary": summary, "score": r["score"], "checks": r["checks"]}

    def run_cycle(self):
        with self.lock:
            if self.s.get("stopped", False):
                self.s.event("warn", "긴급 정지 상태라 매매를 건너뛰었습니다")
                return
            conf, cards = self.settings()
            companies, day = self.src.companies(), self.src.day()
            auto = conf["mode"] == "auto"
            self.s.run("UPDATE proposals SET status='expired' WHERE status='pending' AND kind IN('buy','sell')")

            for (k, sym), p in self.s.positions().items():
                c = companies.get(sym)
                if not c:
                    self.s.event("warn", f"{sym} 시세가 없어 점검하지 못했습니다")
                    continue
                r, stop = S.score(k, c, cards[k]), D(str(cards[k]["stop_loss"]))
                avg = p["cost_native"] / p["qty"]
                drop = (avg - c["price"]) / avg * 100
                if stop and drop >= stop:
                    why = f"매수가보다 {drop:.1f}% 내려 손절 기준 {stop}%에 도달"
                elif r["coverage"] >= MIN_COVERAGE and r["score"] < conf["sell_score"]:
                    why = f"투자법 점수가 {r['score']}점으로 매도 기준 {conf['sell_score']}점 아래"
                else:
                    continue
                reason = self._reason(k, r, why)
                if auto:
                    self.sell(k, c, reason, f"{day}-{k}-{sym}-S")
                else:
                    self._propose("sell", k, c, {"reason": reason})

            self._check_guard(companies)
            if not self.s.get("halted", False):
                self._buy_round(companies, conf, day, auto)
            self.snapshot(companies)

    def _buy_round(self, companies, conf, day, auto):
        cands = self.candidates(companies)
        weights, equity = self.weights(cands), self.equity(companies)
        sold = {(t["strategy"], t["symbol"]) for t in
                self.s.rows("SELECT strategy,symbol FROM trades WHERE day=? AND side='SELL'", day)}
        cap = equity * D(str(conf["max_symbol_pct"])) / 100
        reserve = equity * D(str(conf["cash_reserve_pct"])) / 100
        planned, planned_sym = {}, {}
        for x in cands:
            k, sym = x["strategy"], x["symbol"]
            pos = self.s.positions()
            if not x["pass"] or k not in weights or sym in conf["excluded"] or (k, sym) in pos or (k, sym) in sold:
                continue
            held = {key: self.value(p["qty"], companies[key[1]]) if key[1] in companies else p["cost_krw"]
                    for key, p in pos.items()}
            budget = (equity - reserve) * weights[k]
            room = budget - sum(v for key, v in held.items() if key[0] == k) - planned.get(k, 0)
            sym_room = cap - sum(v for key, v in held.items() if key[1] == sym) - planned_sym.get(sym, 0)
            amount = min(room, sym_room, budget / 2, self.s.cash() - reserve - sum(planned.values()))
            c = companies[sym]
            qty, spent, _ = self.plan_buy(c, amount)
            if not qty:
                continue
            passed = ", ".join(ch["label"] for ch in x["checks"] if ch["ok"])
            reason = self._reason(k, x, f"{x['score']}점 ({passed} 충족)")
            if auto:
                self.buy(k, c, amount, reason, f"{day}-{k}-{sym}-B")
            else:
                self._propose("buy", k, c, {"reason": reason, "limit": str(amount), "amount": str(spent), "qty": str(qty)})
                planned[k] = planned.get(k, 0) + spent
                planned_sym[sym] = planned_sym.get(sym, 0) + spent

    def _propose(self, kind, k, c, body):
        self.s.run("INSERT INTO proposals(ts,kind,strategy,symbol,body) VALUES(?,?,?,?,?)", now(), kind, k,
                   c["symbol"], json.dumps({"name": c["name"], **body}, ensure_ascii=False))

    # ---- 손실 한도 ----
    def _check_guard(self, companies):
        conf, cards = self.settings()
        equity = self.equity(companies)
        loss, base = self.loss_pct(equity), D(str(conf["loss_limit"]))
        if loss < base:
            self.s.set("guard_next", None)  # 회복하면 처음 기준으로 되돌린다
        limit = max(base, D(self.s.get("guard_next") or 0))
        if self.s.get("halted", False) or loss < limit:
            return
        self.s.set("halted", True)
        self.s.event("alert", f"원금 대비 손실이 {loss:.1f}%입니다. 신규 매수를 멈췄습니다")
        self.s.run("UPDATE proposals SET status='expired' WHERE status='pending'")
        market = [(c["price"] / D(str(c["high52"])) - 1) * 100 for c in companies.values() if c.get("high52")]
        for (k, sym), p in self.s.positions().items():
            c = companies.get(sym)
            if not c or self.value(p["qty"], c) >= p["cost_krw"]:
                continue
            ev = evaluate(c, cards, conf["buy_score"], conf["sell_score"], p["reason"])
            val = self.value(p["qty"], c)
            qty, spent, _ = self.plan_buy(c, val / 2)
            after = None
            if qty:
                new = val + self.value(qty, c)
                after = {"qty": str(qty), "spend": str(spent), "limit": str(min(val / 2, self.s.cash())),
                         "avg_before": f"{p['cost_native'] / p['qty']:.2f}",
                         "avg_after": f"{(p['cost_native'] + qty * c['price']) / (p['qty'] + qty):.2f}",
                         "weight_after": f"{new / equity * 100:.1f}",
                         "loss_if_down20": f"{new * D('0.2'):.0f}"}
            own = (c["price"] / D(str(c["high52"])) - 1) * 100 if c.get("high52") else None
            avg = sum(market) / len(market) if market else None
            cause = None if own is None else (
                f"52주 최고가 대비 {own:.0f}%, 분석 대상 평균 {avg:.0f}%. " +
                ("이 기업이 평균보다 더 많이 내렸습니다" if own < avg - 5 else "분석 대상 전체와 비슷한 하락입니다"))
            self._propose("review", k, c, {"evaluation": ev, "after": after, "cause": cause,
                                           "loss_krw": f"{p['cost_krw'] - val:.0f}"})

    def resume(self):
        """신규 매수를 다시 허용한다. 손실이 남아 있으면 한도만큼 더 잃었을 때 다시 멈춘다."""
        with self.lock:
            conf, _ = self.settings()
            loss = self.loss_pct(self.equity(self.src.companies()))
            step = D(str(conf["loss_limit"]))
            self.s.set("guard_next", str(loss + step) if loss >= step else None)
            self.s.set("halted", False)
            self.s.event("info", "신규 매수를 다시 허용했습니다")

    def decide(self, pid, choice):
        with self.lock:
            rows = self.s.rows("SELECT * FROM proposals WHERE id=? AND status='pending'", pid)
            if not rows:
                raise UserError("이미 처리됐거나 만료된 제안입니다")
            p, body = rows[0], json.loads(rows[0]["body"])
            allowed = ("add", "hold", "sell") if p["kind"] == "review" else ("approve", "reject")
            if choice not in allowed:
                raise UserError("선택할 수 없는 항목입니다")
            if choice in ("add", "sell", "approve"):
                if self.s.get("stopped", False):
                    raise UserError("긴급 정지 상태에서는 매매할 수 없습니다")
                c = self.src.companies().get(p["symbol"])
                if not c:
                    raise UserError("현재 시세가 없어 처리할 수 없습니다")
                k, cid = p["strategy"], f"proposal-{pid}"
                if choice == "sell" or p["kind"] == "sell":
                    reason = body.get("reason") or {"strategy": k, "summary": "손실 점검 후 직접 매도 선택"}
                    ok = self.sell(k, c, reason, cid)
                elif choice == "add":
                    if not body["after"]:
                        raise UserError("남은 현금으로 살 수 있는 수량이 없습니다")
                    r = S.score(k, c, self.settings()[1][k])
                    ok = self.buy(k, c, D(body["after"]["limit"]),
                                  self._reason(k, r, "손실 점검 후 직접 추가매수 선택"), cid)
                else:
                    if self.s.get("halted", False):
                        raise UserError("손실 한도로 신규 매수가 멈춘 상태입니다")
                    ok = self.buy(k, c, D(body["limit"]), body["reason"], cid)
                if not ok:
                    raise UserError("현금·보유 수량이 부족하거나 가격이 바뀌어 처리하지 못했습니다")
            self.s.run("UPDATE proposals SET status=? WHERE id=?", choice, pid)

    # ---- 화면용 ----
    def deposit(self, amount):
        with self.lock:
            a = positive(amount, "입금액")
            if a != a.to_integral_value():
                raise UserError("입금액은 원 단위로 입력하세요")
            self.s.run("INSERT INTO deposits(ts,amount) VALUES(?,?)", now(), str(a))
            self.s.event("info", f"[가상] {a:,}원 입금")

    def set_stop(self, on):
        with self.lock:
            self.s.set("stopped", bool(on))
            self.s.event("alert" if on else "info", "긴급 정지했습니다" if on else "긴급 정지를 풀었습니다")

    def save_holding(self, symbol, qty, avg_price):
        with self.lock:
            sym = str(symbol).strip().upper()
            if sym not in self.src.companies():
                raise UserError(f"{sym or '빈 종목코드'}은(는) 지금 데이터에 없는 종목입니다")
            self.s.run("INSERT OR REPLACE INTO manual_holdings VALUES(?,?,?)", sym,
                       str(positive(qty, "수량")), str(positive(avg_price, "평균 매수가")))

    def delete_holding(self, symbol):
        with self.lock:
            self.s.run("DELETE FROM manual_holdings WHERE symbol=?", str(symbol))

    def snapshot(self, companies):
        self.s.run("INSERT OR REPLACE INTO equity VALUES(?,?,?)", self.src.day(),
                   str(self.equity(companies)), str(self.s.principal()))

    def state(self):
        with self.lock:
            conf, cards = self.settings()
            cs = self.src.companies()
            equity, cands = self.equity(cs), self.candidates(cs)

            def holding(sym, qty, cost, val, avg, ev, **extra):
                return {"symbol": sym, "name": cs[sym]["name"] if sym in cs else sym, "qty": str(qty),
                        "avg": f"{avg:.2f}", "price": str(cs[sym]["price"]) if sym in cs else None,
                        "currency": cs[sym]["currency"] if sym in cs else "",
                        "value": f"{val:.0f}" if val is not None else None,
                        "pnl_pct": f"{(val / cost - 1) * 100:.2f}" if val is not None and cost else None,
                        "evaluation": ev, **extra}

            program = []
            for (k, sym), p in self.s.positions().items():
                c = cs.get(sym)
                program.append(holding(
                    sym, p["qty"], p["cost_krw"], self.value(p["qty"], c) if c else None,
                    p["cost_native"] / p["qty"],
                    evaluate(c, cards, conf["buy_score"], conf["sell_score"], p["reason"]) if c else None,
                    strategy=S.CARDS[k]["name"], since=p["since"], reason=p["reason"]["summary"]))
            manual = []
            for h in self.s.rows("SELECT * FROM manual_holdings ORDER BY symbol"):
                c, qty, avg = cs.get(h["symbol"]), D(h["qty"]), D(h["avg_price"])
                fx = self.src.fx() if c and c["currency"] == "USD" else 1
                manual.append(holding(h["symbol"], qty, qty * avg * fx, self.value(qty, c) if c else None, avg,
                                      evaluate(c, cards, conf["buy_score"], conf["sell_score"]) if c else None))
            w = self.weights(cands)
            return {
                "source": self.src.name, "day": self.src.day(), "equity": f"{equity:.0f}",
                "cash": f"{self.s.cash():.0f}", "principal": f"{self.s.principal():.0f}",
                "return_pct": f"{-self.loss_pct(equity):.2f}",
                "stopped": self.s.get("stopped", False), "halted": self.s.get("halted", False),
                "settings": conf,
                "stocks": [{"symbol": x["symbol"], "name": x["name"], "currency": x["currency"],
                            "price": str(x["price"])} for x in cs.values()],
                "cards": [{"key": k, "name": v["name"], "desc": v["desc"], **cards[k],
                           "share": f"{w.get(k, D(0)) * 100:.0f}",
                           "rules": [{"id": S.rule_id(i), "label": r[1], "op": r[2], "unit": r[5]}
                                     for i, r in enumerate(v["rules"])]} for k, v in S.CARDS.items()],
                "candidates": [x for x in cands if x["pass"]], "program": program, "manual": manual,
                "proposals": [{**p, "body": json.loads(p["body"]), "strategy": S.CARDS[p["strategy"]]["name"]}
                              for p in self.s.rows("SELECT * FROM proposals WHERE status='pending' ORDER BY id")],
                "events": self.s.rows("SELECT * FROM events ORDER BY id DESC LIMIT 60"),
                "history": self.s.rows("SELECT * FROM equity ORDER BY day"),
            }
