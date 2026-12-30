"""목표 도전: 따로 떼어 둔 모의 돈으로 정한 기간 안에 큰 목표를 노린다. 크게 잃을 수 있다.

기존 투자법과 돈도 기록도 섞지 않는다. 목표보다 뒤처지면 적은 종목에 집중하지만, 돈을 잃고 있을 때는
반대로 투자 금액을 줄이고 멈춘다. 빚은 쓰지 않고 돈을 더 넣지도 않는다.
아래 숫자는 모두 검증 전 출발값이다.
"""
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

from . import report
from . import strategies as S
from .engine import Engine, UserError, number, positive
from .store import Store, now

KEY = "challenge"
TRAIL = 10        # 산 뒤 가장 높았던 가격보다 이만큼(%) 내리면 판다
BUY, SELL = 60, 40  # 상승세 점수
HOLD, GAIN = 5, 3  # 며칠짜리 단타: 이만큼(평일) 들고도 산 가격보다 이만큼(%) 오르지 않으면 판다
COST_CAP = 10     # 쓴 비용이 시작 금액의 이만큼(%)을 넘으면 갈아타기와 기간 매도를 멈춘다
SWITCH = 20       # 새 후보가 이만큼 더 높아야 갈아탄다. 잦은 매매로 비용이 쌓이는 것을 막는다
FLOOR = 5000      # 이보다 적게 남으면 더 살 수 있는 것이 거의 없어 끝낸다
STEPS = ((D("0.9"), 3), (D(0), 2))  # 목표 경로 대비 자산 비율 → 최대 종목 수. 한 종목에 모두 걸지 않는다
HALF, PAUSE = 15, 30  # 도전 계좌가 최고점보다 이만큼(%) 줄면 절반만 투자하고, 더 줄면 새로 사지 않고 묻는다
# (지표, 이름, 0점이 되는 값, 만점이 되는 값)
RULES = (("near_high", "52주 최고가 근접", 80, 100), ("q_eps_growth", "최근 분기 이익 성장", 0, 50),
         ("rev_growth", "매출 성장", 0, 50), ("volume_ratio", "거래량 증가", 1, 2), ("news_tone", "뉴스 분위기", 0, 1))
ENDS = {"goal": "목표 금액에 도달했습니다", "time": "정한 기간이 끝났습니다", "lost": "남은 돈이 너무 적어 더 이어갈 수 없습니다",
        "user": "직접 그만두었습니다"}


def strength(c):
    """상승세 점수 0~100과 높은 점수를 받은 이유. 자료가 3개 미만이면 None."""
    m, got = S.metrics(c), []
    for field, label, lo, hi in RULES:
        v = m.get(field)
        if v is not None:
            got.append((min(1, max(0, (v - lo) / (hi - lo))), label))
    if len(got) < 3:
        return None, []
    return round(sum(x for x, _ in got) / len(got) * 100), [label for x, label in sorted(got, reverse=True) if x >= .5][:3]


def weekdays(start, end):
    """start 다음 날부터 end까지의 평일 수. 휴장일은 빼지 않는다."""
    a, b = date.fromisoformat(start), date.fromisoformat(end)
    return sum((a + timedelta(days=i)).weekday() < 5 for i in range(1, (b - a).days + 1))


class Challenge(Engine):
    def __init__(self, main, path=":memory:"):
        super().__init__(Store(path), main.src)
        self.main, self.lock = main, main.lock
        main.extra = self

    # ---- 기존 엔진에서 바꿔 쓰는 부분 ----
    def settings(self):
        return self.main.settings()  # 수수료와 제외 종목은 같은 값을 쓴다

    def label(self, strategy):
        return "목표 도전"

    def notify(self, key, title, body):
        self.main.notify(f"{KEY}-{self.s.get('id')}-{key}", "[목표 도전] " + title, body)

    def _today_room(self):
        return self.s.cash()  # 하루 매수 한도 대신 도전 계좌의 돈 전체가 한도다

    def companies(self):
        return self.main.companies()

    # ---- 시작과 끝 ----
    def start(self, amount, goal, days):
        with self.lock:
            if self.status() in ("running", "closing"):
                raise UserError("이미 도전 중입니다")
            a, g = positive(amount, "시작 금액"), positive(goal, "목표 금액")
            if a != a.to_integral_value() or g != g.to_integral_value():
                raise UserError("금액은 원 단위로 입력하세요")
            if a < 10000:
                raise UserError("시작 금액은 10,000원 이상이어야 합니다")
            if g <= a:
                raise UserError("목표 금액은 시작 금액보다 커야 합니다")
            days = number(days, 30, 3650, "기간(일)")
            if self.status() == "ended":
                self._archive()
            with self.s.tx():
                self.s.set("id", now())
                self.s.set("plan", {"start": str(a), "goal": str(g), "days": int(days), "from": self.src.day()})
                self.s.set("stopped", self.main.s.get("stopped", False))
                self.deposit(str(a))
                self.s.set("high", str(a))
                self.s.set("status", "running")

    def _archive(self):
        """지난 도전 기록은 지우지 않고 이름을 바꿔 남긴다."""
        path = self.s.path
        self.s.db.close()
        if path != ":memory:":
            p = Path(path)
            p.rename(p.with_name(f"{p.stem}-{datetime.now():%Y%m%d-%H%M%S-%f}.db"))
        super().__init__(Store(path), self.main.src)
        self.lock = self.main.lock

    def quit(self):
        with self.lock:
            if self.status() != "running":
                raise UserError("진행 중인 도전이 없습니다")
            self._close("user")

    def resume(self):
        """손실로 멈춘 도전을 이어간다. 지금 자산을 새 기준으로 삼아 다시 같은 만큼 줄면 또 멈춘다."""
        with self.lock:
            if self.status() != "running" or not self.s.get("paused", False):
                raise UserError("멈춘 도전이 없습니다")
            self.s.set("high", str(self.equity(self.companies())))
            self.s.set("paused", False)
            self.s.event("info", "손실을 확인하고 도전을 이어갑니다")

    def guard(self, equity):
        """(최고점 대비 줄어든 비율 %, 단계). 단계는 0 평소, 1 절반만 투자, 2 새 매수 멈춤."""
        drop = float((1 - equity / max(equity, D(self.s.get("high")))) * 100)
        return drop, 2 if self.s.get("paused", False) or drop >= PAUSE else 1 if drop >= HALF else 0

    def status(self):
        return self.s.get("status", "none")

    def _close(self, why):
        self.s.set("why", why)
        self.s.set("status", "closing")

    # ---- 점검 ----
    def pace(self, equity):
        """목표까지 일정한 비율로 불어난다고 볼 때 오늘 있어야 할 금액과 최대 종목 수."""
        plan = self.s.get("plan")
        a, g = D(plan["start"]), D(plan["goal"])
        gone = (date.fromisoformat(self.src.day()) - date.fromisoformat(plan["from"])).days
        path = a * D(str(float(g / a) ** min(1, gone / plan["days"])))
        return gone, path, next(n for r, n in STEPS if equity >= path * r)

    def cycle(self, companies, markets):
        with self.lock:
            if self.status() not in ("running", "closing"):
                return
            self._apply_actions(companies)
            self._seen = companies
            self._sync_orders(companies)
            if self.s.get("stopped", False) or self.reconcile(companies):
                self.snapshot(companies)
                return
            plan, equity = self.s.get("plan"), self.equity(companies)
            gone, _, slots = self.pace(equity)
            drop, level = self.guard(equity)
            if self.status() == "running":
                self.s.set("high", str(max(equity, D(self.s.get("high")))))
                if level == 2 and not self.s.get("paused", False):
                    self.s.set("paused", True)
                    self.s.event("warn", f"최고점보다 {drop:.1f}% 줄어 새로 사지 않습니다")
                    self.notify(f"pause-{self.src.day()}", "손실이 커서 멈췄습니다",
                                f"최고점보다 {drop:.1f}% 줄어 {equity:,.0f}원이 남았습니다. 계속할지 정해 주세요.")
                why = ("goal" if equity >= D(plan["goal"]) else "lost" if equity < FLOOR else
                       "time" if gone >= plan["days"] else None)
                if why:
                    self._close(why)
            if self.status() == "closing":
                self._sell_all(companies, markets)
            else:
                self._trade(companies, markets, 3 if level else slots, level)
            self.snapshot(companies)
            self.s.backup()

    def _sell(self, c, why, exit):
        return self.sell(KEY, c, {"strategy": KEY, "summary": why, "exit": exit}, f"{self.src.day()}-{KEY}-{c['symbol']}-S")

    def _sell_all(self, companies, markets):
        for _, sym in list(self.s.positions()):
            c = companies.get(sym)
            if c and c["market"] in markets:
                self._sell(c, "도전을 끝내며 정리", "end")
        if not self.s.positions() and not self.open_orders():
            self.s.set("status", "ended")
            why = ENDS[self.s.get("why")]
            self.s.event("info", why)
            self.notify("end", why, f"{D(self.s.get('plan')['start']):,}원으로 시작해 {self.s.cash():,.0f}원으로 끝났습니다.")

    def _trade(self, companies, markets, slots, level):
        conf, day = self.settings()[0], self.src.day()
        scores = {sym: strength(c) for sym, c in companies.items()}
        peaks, held = self.s.get("peaks") or {}, {}
        since = {t["symbol"]: t["day"] for t in self.s.rows("SELECT symbol,MAX(day) AS day FROM trades WHERE side='BUY' GROUP BY symbol")}
        costly = self._cost() >= D(self.s.get("plan")["start"]) * COST_CAP / 100
        for (_, sym), p in self.s.positions().items():
            c = companies.get(sym)
            if not c:
                continue
            ratio = float(c["price"] / (p["cost_native"] / p["qty"]))  # 산 가격 대비라서 분할이 있어도 그대로 쓸 수 있다
            peaks[sym] = max(peaks.get(sym, 1.0), ratio)
            held[sym] = scores[sym][0]
            drop = (1 - ratio / peaks[sym]) * 100
            if c["market"] not in markets:
                continue
            if drop >= TRAIL and self._sell(c, f"가장 높았던 때보다 {drop:.1f}% 내려 정리", "stop"):
                held.pop(sym)
            elif held[sym] is not None and held[sym] < SELL and self._sell(c, f"상승세 점수가 {held[sym]}점으로 약해짐", "score"):
                held.pop(sym)
            elif not costly and ratio < 1 + GAIN / 100 and weekdays(since[sym], day) >= HOLD \
                    and self._sell(c, f"{HOLD}거래일 안에 {GAIN}% 오르지 않아 정리", "time"):
                held.pop(sym)

        blocked = {sym for _, sym in self._not_yet(companies, conf, day)}
        room = self.equity(companies) / (2 if level else 1)  # 투자할 수 있는 총액
        slot = room / slots

        def can(sym):
            c = companies[sym]
            return sym not in held and sym not in blocked and sym not in conf["excluded"] and (scores[sym][0] or 0) >= BUY \
                and (c["currency"] == "USD" or c["price"] * D("1.01") <= slot)  # 국내는 1주 값이 몫 안에 들어와야 한다

        picks = [] if level == 2 else sorted(filter(can, companies), key=lambda s: (-scores[s][0], s))
        weak = sorted(held, key=lambda s: (held[s] if held[s] is not None else -1, s))
        out = weak[:max(0, len(held) - slots)]
        if not out and not costly and weak and picks and len(held) == slots and scores[picks[0]][0] >= (held[weak[0]] or 0) + SWITCH:
            out = weak[:1]
        for sym in out:
            why = "목표보다 뒤처져 더 강한 종목에 집중" if len(held) > slots else "상승세가 더 강한 종목으로 교체"
            if companies[sym]["market"] in markets and self._sell(companies[sym], why, "score"):
                held.pop(sym)

        room -= sum((self.value(p["qty"], companies[sym]) for (_, sym), p in self.s.positions().items() if sym in companies), D(0))
        waiting = {o["symbol"] for o in self.open_orders()}
        for sym in picks[:max(0, slots - len(held))]:
            c = companies[sym]
            if c["market"] in markets and sym not in waiting:  # 다른 시장 종목이 더 강하면 그 몫은 남겨 둔다
                score, why = scores[sym]
                money = min(slot, room)
                if level and money < slot * D("0.5"):  # 이미 절반을 투자하고 있으면 더 사지 않는다
                    break
                room -= slot
                self.buy(KEY, c, money if level else slot, {"strategy": KEY, "summary": f"상승세 {score}점 ({', '.join(why)})"},
                         f"{day}-{KEY}-{sym}-B")
        mine = {sym for _, sym in self.s.positions()}
        self.s.set("peaks", {k: v for k, v in peaks.items() if k in mine})

    def _cost(self):
        return sum((D(t["cost_krw"]) for t in self.s.rows("SELECT cost_krw FROM trades")), D(0))

    # ---- 화면 ----
    def view(self, companies):
        status = self.status()
        if status == "none":
            return {"status": status}
        self._apply_actions(companies)
        plan, equity = self.s.get("plan"), self.equity(companies)
        gone, path, slots = self.pace(equity)
        drop, level = self.guard(equity)
        left = max(0, plan["days"] - gone)
        need = None
        if status == "running" and left and 0 < equity < D(plan["goal"]):
            need = round((float(D(plan["goal"]) / equity) ** (min(30, left) / left) - 1) * 100)
        cost = self._cost()
        items = []
        for (_, sym), p in self.s.positions().items():
            c = companies.get(sym)
            val = self.value(p["qty"], c) if c else p["cost_krw"]
            items.append({"name": c["name"] if c else sym, "value": f"{val:.0f}",
                          "pnl_pct": f"{(val / p['cost_krw'] - 1) * 100:.2f}"})
        return {"status": status, "why": ENDS.get(self.s.get("why")), **plan, "equity": f"{equity:.0f}",
                "return_pct": f"{(equity / D(plan['start']) - 1) * 100:.2f}", "left": left, "path": f"{path:.0f}",
                "slots": slots, "guard": level, "drop": round(drop, 1), "need": need, "span": min(30, left), "cost": f"{cost:.0f}", "costly": cost >= D(plan["start"]) * COST_CAP / 100, "cash": f"{self.s.cash():.0f}",
                "mismatch": bool(self.s.get("mismatch")), "positions": items, "history": report.curve(self.s),
                "trades": self.s.rows("SELECT ts,msg FROM events WHERE level='trade' ORDER BY id DESC LIMIT 20")}
