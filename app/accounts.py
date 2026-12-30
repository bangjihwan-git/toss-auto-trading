"""모의 계좌 여러 개. 계좌마다 투자법 하나와 시장 하나를 정하고 돈과 기록을 따로 둔다.

시세·뉴스·설정은 본체 엔진과 함께 쓴다. 한 계좌의 문제는 다른 계좌로 번지지 않는다.
"""
import secrets
from datetime import date, timedelta
from decimal import Decimal as D
from pathlib import Path

from . import report
from . import strategies as S
from .engine import Engine, UserError, positive
from .store import Store
from .virtual import SourceError

MARKETS = {"KR": "국내", "US": "미국", "ALL": "국내+미국"}
GOAL = "goal"  # 투자법 카드가 아닌 목표 도전
MAX = 12


def whole(v, label):
    d = positive(v, label)
    if d != d.to_integral_value():
        raise UserError("금액은 원 단위로 입력하세요")
    return d


class Account(Engine):
    def __init__(self, main, info, path=":memory:"):
        super().__init__(Store(path), main.src)
        self.main, self.lock, self.info, self.given = main, main.lock, info, None
        self.broker.scenario = main.broker.scenario

    # ---- 본체와 함께 쓰는 것 ----
    def settings(self):
        conf, cards = self.main.settings()
        for k in cards:
            cards[k]["enabled"] = k == self.info["style"]
        return {**conf, "allocation": "auto"}, cards

    def notify(self, key, title, body):
        self.main.notify(f"{self.info['id']}-{key}", f"[{self.info['name']}] {title}", body)

    def companies(self):
        cs = self.given if self.given is not None else self.main.companies()
        self._apply_actions(cs)
        self._seen = cs
        return cs

    def mine(self, market):
        return self.info["market"] in ("ALL", market)

    def candidates(self, companies):
        return [x for x in super().candidates(companies) if x["strategy"] == self.info["style"] and self.mine(x["market"])]

    # ---- 시작과 점검 ----
    def open(self, b):
        self.deposit(str(self.check(b)))

    @staticmethod
    def check(b):
        a = whole(b.get("amount"), "시작 금액")
        if a < 10000:
            raise UserError("시작 금액은 10,000원 이상이어야 합니다")
        return a

    def cycle(self, companies, markets):
        self.given = companies
        try:
            return self._cycle(tuple(m for m in markets if self.mine(m)))
        finally:
            self.given = None

    # ---- 화면 ----
    def method(self):
        """이 계좌가 사고파는 방식을 사람이 읽을 문장으로."""
        conf, cards = self.settings()
        card, mine = S.CARDS[self.info["style"]], cards[self.info["style"]]
        buy = [f"{r[1]} {mine['limits'][S.rule_id(i)]:g}{r[5]} {'이상' if r[2] == '>=' else '이하'}" for i, r in enumerate(card["rules"])]
        sell = [f"점수가 {conf['sell_score']:g}점 아래로 내려가면 팝니다"]
        if mine["stop_loss"]:
            sell.insert(0, f"산 가격보다 {mine['stop_loss']:g}% 내리면 팝니다")
        return {"desc": card["desc"], "buy": buy, "need": conf["buy_score"], "sell": sell, "money": [
            f"한 종목에 자산의 {conf['max_symbol_pct']:g}%까지만 삽니다", f"현금을 {conf['cash_reserve_pct']:g}% 이상 남겨 둡니다",
            f"넣은 돈의 {conf['loss_limit']:g}%를 잃으면 새로 사지 않고 어떻게 할지 묻습니다"]}

    def scored(self, cs):
        """[(기업, 점수, 기준 통과, 항목)] 점수 높은 순."""
        return [(cs[x["symbol"]], x["score"], x["pass"], x["checks"]) for x in self.candidates(cs)]

    def cannot(self, c, conf):
        """기준은 통과했지만 지금 사지 못하는 이유. 살 수 있으면 None."""
        today = self.src.day()
        if conf["earnings_days"] and today <= (c.get("next_earnings") or "") <= (
                date.fromisoformat(today) + timedelta(days=conf["earnings_days"])).isoformat():
            return "실적 발표가 가까워 기다립니다"
        equity = self.equity(self._seen)
        reserve = equity * D(str(conf["cash_reserve_pct"])) / 100
        room = min(equity * D(str(conf["max_symbol_pct"])) / 100, (equity - reserve) / 2)
        if c["currency"] == "KRW" and c["price"] > room:
            return f"1주 가격({c['price']:,}원)이 한 종목 한도({room:,.0f}원)보다 비쌉니다"
        if self.free_cash() - reserve < max(D(2000), c["price"] if c["currency"] == "KRW" else D(0)):
            return "쓸 수 있는 현금이 부족합니다"
        return None

    def watch(self, cs):
        """지켜보는 기업마다 점수와 지금 상태."""
        conf, _ = self.settings()
        held = {sym for _, sym in self.s.positions()}
        blocked = {sym for _, sym in self._not_yet(cs, conf, self.src.day())}
        out = []
        for c, score, ok, checks in self.scored(cs):
            sym = c["symbol"]
            why = None if sym in held or not ok else "제외 종목입니다" if sym in conf["excluded"] else \
                "최근에 판 종목이라 기다립니다" if sym in blocked else self.cannot(c, conf)
            state = "held" if sym in held else "low" if not ok else "wait" if why else "ready"
            out.append({"symbol": sym, "name": c["name"], "score": score, "state": state, "why": why, "checks": checks})
        order = {"held": 0, "ready": 1, "wait": 2, "low": 3}
        out.sort(key=lambda x: (order[x["state"]], -(x["score"] or 0)))
        low = [x for x in out if x["state"] == "low"]
        return [x for x in out if x["state"] != "low"] + low[:10], max(0, len(low) - 10)  # 기준 미달은 점수 높은 10곳만 보여준다

    def view(self, cs):
        self._apply_actions(cs)
        self._seen = cs
        i, (watch, more) = self.info, self.watch(cs)
        gone = max(0, (date.fromisoformat(self.src.day()) - date.fromisoformat(i["from"])).days)
        due = next(((days - gone, label) for days, label in report.PERIODS if gone < days), None)
        return {**self.money(cs), **{k: i[k] for k in ("id", "name", "style", "market", "from")},
                "style_name": "목표 도전" if i["style"] == GOAL else S.CARDS[i["style"]]["name"],
                "method": self.method(), "watch": watch, "watch_more": more, "nth": gone + 1, "sessions": len(self.s.rows("SELECT 1 FROM equity WHERE day>?", i["from"])),
                "next_report": {"left": due[0], "label": due[1]} if due else None}


class Accounts:
    """계좌 목록. 목록은 본체 기록에, 계좌마다의 기록은 각자의 파일에 둔다."""

    def __init__(self, main, db=None):
        self.main, self.db = main, Path(db) if db else None
        main.book = self
        rows = main.s.get("accounts")
        if rows is None:
            rows = self._old_challenge()
            main.s.set("accounts", rows)
        for info in rows:
            if not info.get("removed"):
                main.accounts[info["id"]] = self._make(info)

    def _path(self, info):
        return str(self.db.with_name(info["file"])) if self.db else ":memory:"

    def _make(self, info):
        from .challenge import Challenge
        return (Challenge if info["style"] == GOAL else Account)(self.main, info, self._path(info))

    def _old_challenge(self):
        """이전 버전의 목표 도전 기록이 있으면 계좌로 옮긴다."""
        old = self.db and self.db.with_name(self.db.stem + "-challenge.db")
        if not old or not old.exists():
            return []
        s = Store(old)
        plan = s.get("plan")
        s.db.close()
        return [{"id": "old-goal", "name": "목표 도전", "style": GOAL, "market": "ALL", "from": plan["from"],
                 "file": old.name}] if plan else []

    def create(self, b):
        from .challenge import Challenge
        main = self.main
        with main.lock:
            style, market = b.get("style"), b.get("market")
            if style != GOAL and style not in S.CARDS:
                raise UserError("투자법을 고르세요")
            if market not in MARKETS:
                raise UserError("시장을 고르세요")
            if len(main.accounts) >= MAX:
                raise UserError(f"모의 계좌는 {MAX}개까지 만들 수 있습니다. 쓰지 않는 계좌를 목록에서 빼세요")
            (Challenge if style == GOAL else Account).check(b)  # 파일을 만들기 전에 확인한다
            label = "목표 도전" if style == GOAL else S.CARDS[style]["name"]
            name = " ".join(str(b.get("name") or "").split())[:30] or f"{label} {MARKETS[market]}"
            used, base, n = {a.info["name"] for a in main.accounts.values()}, name, 2
            while name in used:
                name, n = f"{base} {n}", n + 1
            key = secrets.token_hex(4)
            info = {"id": key, "name": name, "style": style, "market": market, "from": main.src.day(),
                    "file": f"{self.db.stem}-account-{key}.db" if self.db else ""}
            a = self._make(info)
            a.s.set("stopped", main.s.get("stopped", False))
            a.open(b)
            main.s.set("accounts", [*main.s.get("accounts"), info])  # 모두 준비된 뒤에 목록에 올린다
            main.accounts[key] = a
            main.s.event("info", f"모의 계좌 ‘{name}’을(를) 만들었습니다")
            return a

    def begin(self, b):
        """계좌를 만들고, 지금 살 수 있는 시장이 있으면 그 계좌만 바로 첫 점검을 한다."""
        with self.main.lock:
            a = self.create(b)
            markets = self.main.src.open_markets()
            if markets:
                try:
                    a.cycle(self.main.companies(), markets)
                except SourceError:
                    pass  # 시세가 돌아오면 다음 점검에서 시작한다
            return a

    def get(self, key):
        if key in (None, "main"):
            return self.main
        if key not in self.main.accounts:
            raise UserError("없는 모의 계좌입니다")
        return self.main.accounts[key]

    def deposit(self, key, amount):
        a = self.get(key)
        if a is not self.main and a.info["style"] == GOAL:
            raise UserError("목표 도전 계좌에는 돈을 더 넣을 수 없습니다")
        if a is self.main and a.src.live:
            raise UserError("모의 계좌를 먼저 만드세요")
        a.deposit(amount)

    def remove(self, key):
        """목록에서만 뺀다. 기록 파일은 지우지 않는다."""
        with self.main.lock:
            a = self.get(key)
            if a is self.main:
                raise UserError("이 계좌는 뺄 수 없습니다")
            self.main.s.set("accounts", [{**x, "removed": True} if x["id"] == key else x for x in self.main.s.get("accounts")])
            del self.main.accounts[key]
            a.s.db.close()
            self.main.s.event("info", f"모의 계좌 ‘{a.info['name']}’을(를) 목록에서 뺐습니다")
