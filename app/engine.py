"""모의 매매 엔진. 실제 주문을 보내는 코드는 없다."""
import json
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_DOWN, Decimal as D

from . import report, scheduler
from . import strategies as S
from .dart import DartError
from .openrouter import BATCH, AIError
from .evaluate import MIN_COVERAGE, evaluate
from .store import now
from .toss import TossError
from .virtual import BrokerTimeout, SourceError, VirtualAnalyzer, VirtualBroker, VirtualNotifier

DEFAULTS = {
    "mode": "auto",            # auto: 알아서 매매, approve: 승인 후 매매
    "allocation": "auto",      # auto: 후보 점수에 따라 배분, manual: 비중 직접 지정
    "loss_limit": 10,          # 원금 대비 손실 %
    "buy_score": 75, "sell_score": 40,
    "max_symbol_pct": 30,      # 한 종목이 전체 자산에서 차지할 최대 비중
    "cash_reserve_pct": 20,    # 자동 매수가 쓰지 않고 추가매수용으로 남겨 둘 현금
    "max_sector_pct": 60,      # 한 업종이 차지할 최대 비중
    "earnings_days": 3,        # 실적 발표 며칠 전부터 새로 사지 않을지
    "max_buys_day": 15, "max_buy_day_pct": 90,  # 하루 매수 횟수와 금액(원금 대비) 상한
    # 손절한 종목은 rebuy_days 동안 판 가격보다 rebuy_gain_pct% 넘게 올라야 같은 투자법으로 다시 산다 (검증 전 값)
    "rebuy_days": 30, "rebuy_gain_pct": 5,
    "ai_calls_day": 40,        # 하루 AI 요청 상한. 0이면 AI를 쓰지 않는다 (OpenRouter 무료 한도는 하루 50회)
    "excluded": [],
    # 아래 비용은 가정값이다. 실제 운용 전에 본인 계좌의 값으로 바꿔야 한다.
    "fee_pct_kr": 0.015, "fee_pct_us": 0.1, "sell_tax_pct_kr": 0.2, "fx_spread_pct": 0.1,
}
RANGES = {"loss_limit": (1, 90), "buy_score": (1, 100), "sell_score": (0, 99), "max_symbol_pct": (1, 100),
          "cash_reserve_pct": (0, 90), "max_sector_pct": (10, 100), "earnings_days": (0, 30),
          "max_buys_day": (1, 100), "max_buy_day_pct": (1, 100), "ai_calls_day": (0, 1000), "rebuy_days": (0, 365), "rebuy_gain_pct": (0, 100),
          "fee_pct_kr": (0, 5), "fee_pct_us": (0, 5), "sell_tax_pct_kr": (0, 5), "fx_spread_pct": (0, 5)}
WON = D(1)
WATCH_MAX, SHOWN = 30, 8  # 조회할 실제 기업 수, 기업마다 보여줄 공시 수
FRESH, RETRY = 12 * 3600, 3600  # DART 자료를 다시 받는 간격(초)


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
    def __init__(self, store, source, ai=None, dart=None, broker=None):
        self.s, self.src, self.lock = store, source, threading.RLock()
        self.broker = broker or VirtualBroker(store, source)
        self.rules, self.notifier = VirtualAnalyzer(), VirtualNotifier()
        self.ai, self.ai_wait = ai, 0  # ai가 없으면 낱말 규칙만 쓴다
        self.ai_lock = threading.Lock()
        self.dart, self.dart_lock = dart, threading.Lock()  # 실제 기업 조회. 모의 매매에는 쓰지 않는다
        self.accounts = {}  # 투자법마다 따로 도는 모의 계좌 (accounts.py)
        self.tick_at = None  # 자동 실행이 마지막으로 정상으로 돈 때
        self._seen = {}  # 연결이 끊겼을 때 보여줄 마지막 시세

    # ---- 자료와 알림 ----
    def notify(self, key, title, body):
        """같은 key의 알림은 한 번만 보낸다."""
        try:
            self.s.run("INSERT INTO notices(ts,key,title,body) VALUES(?,?,?,?)", now(), key, title, body)
        except sqlite3.IntegrityError:
            return
        self.notifier.send(title, body)

    def ai_calls(self):
        """오늘(OpenRouter 기준인 UTC) 보낸 요청 수."""
        today = datetime.now(timezone.utc).date().isoformat()
        x = self.s.get("ai_calls") or {}
        return today, x.get("n", 0) if x.get("day") == today else 0

    def _ask_ai(self, titles):
        """무료 모델을 차례로 시도한다. 답을 기다리는 동안 self.lock을 잡지 않아 화면이 멈추지 않는다."""
        error = None
        for model in self.ai.models:
            with self.lock:
                today, n = self.ai_calls()
                if n >= self.settings()[0]["ai_calls_day"]:
                    raise error or AIError("오늘 정한 AI 요청 횟수를 다 썼습니다")
                self.s.set("ai_calls", {"day": today, "n": n + 1})  # 실패해도 한도에 들어가므로 먼저 센다
            try:
                return self.ai.ask(model, titles)
            except AIError as x:
                error = x
                if not x.next_model:
                    break
        raise error

    def refresh_news(self):
        """AI가 아직 읽지 않은 제목만 묶어서 보낸다. 매매 점검과 따로 돌고, 늦거나 실패하면 낱말 규칙이 대신한다."""
        if not self.ai or time.monotonic() < self.ai_wait:
            return
        with self.ai_lock:
            while True:
                with self.lock:
                    if not self.settings()[0]["ai_calls_day"]:
                        return
                    try:
                        companies = self.src.companies()
                    except SourceError:
                        return
                    done = {r["title"] for r in self.s.rows("SELECT title FROM news_ai")}
                    found = [a["title"] for c in companies.values() for a in c["articles"] or []]
                    found += [a["title"] for w in self._watch() for a in w["data"].get("disclosures", [])[:SHOWN]]
                titles = list(dict.fromkeys(x for x in found if x not in done))[:BATCH]
                if not titles:
                    return
                try:
                    got, model = self._ask_ai(titles)
                except AIError as x:
                    self.ai_wait = time.monotonic() + 600
                    self._ai_result(str(x))
                    return
                with self.lock:
                    for n, result in got.items():
                        self.s.run("INSERT OR REPLACE INTO news_ai VALUES(?,?,?,?)", titles[n - 1], now(), model,
                                   json.dumps(result, ensure_ascii=False))
                    self._ai_result(None)
                if len(got) < len(titles):  # 빠뜨린 제목을 곧바로 되풀이해 묻지 않는다
                    self.ai_wait = time.monotonic() + 600
                    return

    def _ai_result(self, error):
        with self.lock:
            if error and error != self.s.get("ai_error"):
                self.s.event("warn", f"AI 뉴스 분석 실패: {error}. 낱말 규칙으로 대신합니다")
                self.notify("ai-" + now()[:10], "AI 뉴스 분석을 하지 못했습니다",
                            f"{error}. 매매 점검은 낱말 규칙으로 계속합니다.")
            self.s.set("ai_error", error)

    def test_ai(self):
        if not self.ai:
            raise UserError("OpenRouter 키가 없습니다. .env 파일에 키를 넣고 프로그램을 다시 실행하세요")
        if not self.ai_lock.acquire(blocking=False):
            raise UserError("지금 AI가 뉴스를 읽고 있습니다. 잠시 뒤 다시 눌러 주세요")
        try:
            _, model = self._ask_ai(["Sample company wins large AI chip order"])
        except AIError as x:
            self._ai_result(str(x))
            raise UserError(str(x))
        finally:
            self.ai_lock.release()
        self.ai_wait = 0
        self._ai_result(None)
        with self.lock:
            self.s.event("info", f"AI 연결을 확인했습니다 ({model})")

    # ---- 실제 기업 조회 (DART) ----
    def _watch(self):
        return [{**w, "data": json.loads(w["data"] or "{}")} for w in self.s.rows("SELECT * FROM dart_watch ORDER BY name")]

    def _find_corp(self, q):
        with self.lock:
            rows = self.s.rows("SELECT * FROM dart_corps WHERE stock=? OR replace(upper(name),' ','')=?", q, q)
            near = self.s.rows("SELECT * FROM dart_corps WHERE instr(replace(upper(name),' ',''),?) ORDER BY length(name) LIMIT 5", q)
        return rows, near

    def add_real(self, query):
        """종목코드나 회사 이름으로 실제 기업을 추가한다. 받는 동안 self.lock을 잡지 않는다."""
        if not self.dart:
            raise UserError("DART 인증키가 없습니다. .env 파일에 키를 넣고 프로그램을 다시 실행하세요")
        q = "".join(str(query or "").split()).upper()[:50]
        if not q:
            raise UserError("종목코드나 회사 이름을 입력하세요")
        rows, near = self._find_corp(q)
        with self.lock:
            old = time.time() - self.s.get("dart_corps_at", 0) > 86400
        if not rows and old:
            try:
                corps = self.dart.corps()
            except DartError as x:
                raise UserError(str(x))
            with self.lock:
                with self.s.tx():
                    self.s.db.execute("DELETE FROM dart_corps")
                    self.s.db.executemany("INSERT OR REPLACE INTO dart_corps VALUES(?,?,?)", corps)
                self.s.set("dart_corps_at", time.time())
            rows, near = self._find_corp(q)
        if len(rows) != 1:
            hint = ", ".join(f"{x['name']}({x['stock']})" for x in rows or near)
            raise UserError(f"종목코드로 다시 입력하세요: {hint}" if hint else "상장사 목록에서 찾지 못했습니다")
        c = rows[0]
        with self.lock:
            if self.s.rows("SELECT 1 FROM dart_watch WHERE stock=?", c["stock"]):
                raise UserError(f"{c['name']}은(는) 이미 있습니다")
            if len(self.s.rows("SELECT 1 FROM dart_watch")) >= WATCH_MAX:
                raise UserError(f"실제 기업은 {WATCH_MAX}개까지 볼 수 있습니다")
            self.s.run("INSERT INTO dart_watch(stock,corp,name) VALUES(?,?,?)", c["stock"], c["corp"], c["name"])
        self.refresh_dart(c["stock"])

    def delete_real(self, stock):
        with self.lock:
            self.s.run("DELETE FROM dart_watch WHERE stock=?", str(stock))

    def refresh_dart(self, stock=None):
        """stock을 주면 그 기업을, 없으면 오래된 기업 하나를 새로 받는다. 실패하면 이전 자료를 남긴다."""
        if not self.dart:
            return
        with self.dart_lock:
            with self.lock:
                at = time.time()
                rows = [w for w in self.s.rows("SELECT * FROM dart_watch ORDER BY tried")
                        if (w["stock"] == stock if stock else at - w["tried"] > (RETRY if w["error"] else FRESH))]
                if not rows:
                    return
                w = rows[0]
                self.s.run("UPDATE dart_watch SET tried=? WHERE stock=?", at, w["stock"])
            try:
                data = json.dumps(self.dart.report(w["corp"]), ensure_ascii=False)
            except DartError as x:
                with self.lock:
                    self.s.run("UPDATE dart_watch SET error=? WHERE stock=?", str(x), w["stock"])
                return
            with self.lock:
                self.s.run("UPDATE dart_watch SET ts=?,data=?,error=NULL WHERE stock=?", now(), data, w["stock"])

    def real_companies(self, cards):
        done = {r["title"]: json.loads(r["result"]) for r in self.s.rows("SELECT * FROM news_ai")} if self.ai else {}
        out = []
        for w in self._watch():
            d, views = w["data"], []
            for k, card in S.CARDS.items():
                checks = S.score(k, d.get("metrics", {}), cards[k])["checks"]
                known = [c for c in checks if c["ok"] is not None]
                if known:
                    views.append({"name": card["name"], "met": sum(c["ok"] for c in known), "known": len(known),
                                  "total": len(checks), "checks": known})
            out.append({"stock": w["stock"], "name": w["name"], "ts": w["ts"], "error": w["error"], "views": views,
                        **{k: d.get(k) for k in ("basis", "currency", "years", "metrics")},
                        "disclosures": [{**x, "tone": (done.get(x["title"]) or self.rules.analyze(x["title"]))["tone"]}
                                        for x in d.get("disclosures", [])[:SHOWN]]})
        return out

    def _read_news(self, companies):
        done = {r["title"]: r for r in self.s.rows("SELECT * FROM news_ai")} if self.ai else {}
        for c in companies.values():
            c["news"] = []
            found = c.pop("articles")
            if found is None:  # 뉴스를 받을 곳이 없으면 '뉴스 0건'이 아니라 모르는 것으로 둔다
                c["news"] = None
                continue
            for a in found:
                x = done.get(a["title"])
                result = json.loads(x["result"]) if x else self.rules.analyze(a["title"])
                c["news"].append({**a, **result, "by": x["model"] if x else self.rules.name})

    def companies(self):
        cs = self.src.companies()
        self._read_news(cs)
        self._apply_actions(cs)
        self._seen = cs
        return cs

    def _apply_actions(self, companies):
        """액면분할과 배당을 장부에 한 번만 반영한다."""
        rows = self.src.actions()
        seen = {(a["day"], a["kind"], a["symbol"], a["n"]) for a in self.s.rows("SELECT * FROM actions")}
        for a in rows:
            c = companies.get(a["symbol"])
            if (a["day"], a["kind"], a["symbol"], a["n"]) in seen or not c:
                continue
            with self.s.tx():  # 중간에 꺼지면 모두 되돌리고 다음에 다시 반영한다
                self._apply_action(a, c)

    def _apply_action(self, a, c):
        sym, v, whole = a["symbol"], D(a["value"]), c["currency"] == "KRW"
        pos = {k: p for k, p in self.s.positions().items() if k[1] == sym}
        last = self.s.rows("SELECT COALESCE(MAX(id),0) n FROM trades")[0]["n"]
        self.s.run("INSERT INTO actions(day,kind,symbol,n,value,whole,after_trade) VALUES(?,?,?,?,?,?,?)",
                   a["day"], a["kind"], sym, a["n"], a["value"], int(whole), last)
        if a["kind"] == "split":
            self.broker.split(sym, v, whole)
            for h in self.s.rows("SELECT * FROM manual_holdings WHERE symbol=?", sym):
                self.s.run("UPDATE manual_holdings SET qty=?,avg_price=? WHERE symbol=?",
                           str(D(h["qty"]) * v), str(D(h["avg_price"]) / v), sym)
            for d in self.s.rows("SELECT id,price FROM decisions WHERE symbol=?", sym):
                self.s.run("UPDATE decisions SET price=? WHERE id=?", str(D(d["price"]) / v), d["id"])
            for (k, _), p in pos.items():  # 1주 미만으로 남은 조각은 현금으로 받는다
                exact = p["qty"] * v
                rest = exact - exact.quantize(D(1), ROUND_DOWN) if whole else D(0)
                if rest:
                    self._income(k, c, rest * c["price"])
            self.s.event("info", f"{c['name']} 액면분할을 반영했습니다 (1주 → {v:g}주)")
        else:
            for (k, _), p in pos.items():
                self._income(k, c, p["qty"] * v * D("0.846"))  # 배당세 15.4% 가정
            self.s.event("info", f"{c['name']} 배당 (1주당 {v:g})을 반영했습니다")

    def _income(self, k, c, native):
        krw = native * (self.src.fx() if c["currency"] == "USD" else 1)
        self.s.run("INSERT INTO income(day,strategy,symbol,cash_krw) VALUES(?,?,?,?)", self.src.day(), k,
                   c["symbol"], str(krw.quantize(WON, ROUND_DOWN)))

    def failed(self, msg):
        if (self.s.get("last_error") or {}).get("msg") != msg:  # 같은 오류로 기록을 채우지 않는다
            self.s.event("alert", msg)
        self.s.set("last_error", {"ts": now(), "msg": msg})
        self.notify("error-" + now()[:13], "매매 점검을 하지 못했습니다", msg)

    def heartbeat(self, at):
        last = self.s.get("beat")
        if last and self.s.get("autorun", "off") != "off":
            gap = at - datetime.fromisoformat(last)
            if gap > timedelta(minutes=10):
                self.notify("gap-" + last, "프로그램이 멈췄다가 다시 시작했습니다",
                            f"약 {gap.total_seconds() / 3600:.1f}시간 동안 매매 점검이 없었습니다.")
        self.s.set("beat", at.isoformat())

    def set_autorun(self, mode):
        if mode not in ("off", "schedule") and (mode != "demo" or self.src.live):
            raise UserError("알 수 없는 자동 실행 방식입니다")
        with self.lock:
            self.s.set("autorun", mode)
            self.s.event("info", {"off": "자동 실행을 껐습니다", "demo": "빠른 체험을 켰습니다",
                                  "schedule": "장 시간 자동 실행을 켰습니다"}[mode])

    # ---- 설정 ----
    def settings(self):
        conf = {**DEFAULTS, **{k: v for k, v in self.s.get("settings", {}).items() if k in DEFAULTS}}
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

    # ---- 모의 주문 ----
    def _rates(self, c):
        conf, _ = self.settings()
        us = c["currency"] == "USD"
        fee = D(str(conf["fee_pct_us" if us else "fee_pct_kr"])) / 100
        spread = D(str(conf["fx_spread_pct"])) / 100 if us else D(0)
        tax = D(0) if us else D(str(conf["sell_tax_pct_kr"])) / 100
        return fee, spread, tax

    def label(self, strategy):
        return S.CARDS[strategy]["name"]

    def open_orders(self):
        return self.s.rows("SELECT * FROM orders WHERE status IN('NEW','PENDING','PARTIAL_FILLED','UNKNOWN') ORDER BY id")

    def unsure(self):
        """결과를 아직 모르는 주문이 있는지."""
        return any(o["status"] == "UNKNOWN" for o in self.open_orders())

    def free_cash(self):
        """아직 체결되지 않은 매수 주문에 묶인 돈을 뺀 현금."""
        locked = D(0)
        for o in self.open_orders():
            if o["side"] == "BUY":
                spent = -sum((D(t["cash_krw"]) for t in self.s.rows(
                    "SELECT cash_krw FROM trades WHERE client_id LIKE ? ESCAPE '!'",
                    o["client_id"].replace("_", "!_") + "#%")), D(0))
                locked += max(D(0), D(o["limit_krw"]) - spent)
        return max(D(0), self.s.cash() - locked)

    def _today_room(self):
        """오늘 더 살 수 있는 금액. 횟수를 다 썼으면 0."""
        conf, _ = self.settings()
        rows = self.s.rows("SELECT limit_krw FROM orders WHERE day=? AND side='BUY' AND status<>'REJECTED'", self.src.day())
        if len(rows) >= conf["max_buys_day"]:
            return D(0)
        base = max(self.s.principal(), D(0)) * D(str(conf["max_buy_day_pct"])) / 100
        return max(D(0), base - sum((D(r["limit_krw"]) for r in rows), D(0)))

    def plan_buy(self, c, amount):
        """amount원 이하로 살 수 있는 (수량, 실제 지출, 비용, 달러 주문액). 국내는 1주 단위, 미국은 달러 금액 주문이다."""
        none = D(0), D(0), D(0), None
        fee, spread, _ = self._rates(c)
        amount = min(amount, self.free_cash(), self._today_room())
        if amount <= 0:
            return none
        usd = None
        if c["currency"] == "USD":
            rate = self.src.fx() * (1 + spread)
            usd = (amount / (rate * (1 + fee))).quantize(D("0.01"), ROUND_DOWN)
            if usd < 1:  # 1달러 미만 주문은 하지 않는다 (보수적으로 둔 값)
                return none
            qty = (usd / c["price"]).quantize(D("0.000001"), ROUND_DOWN)
            spent = (usd * (1 + fee) * rate).quantize(WON, ROUND_DOWN)
        else:
            qty = (amount / (c["price"] * (1 + fee))).quantize(D(1), ROUND_DOWN)
            spent = (qty * c["price"] * (1 + fee)).quantize(WON, ROUND_DOWN)
        if qty <= 0:
            return none
        return qty, spent, max(D(0), spent - self.value(qty, c)), usd

    def buy(self, strategy, c, amount, reason, cid):
        qty, spent, _, usd = self.plan_buy(c, amount)
        return bool(qty) and self._order(cid, strategy, c, "BUY", qty, usd, spent, reason)

    def sell(self, strategy, c, reason, cid):
        p = self.s.positions().get((strategy, c["symbol"]))
        if not p or any(o["strategy"] == strategy and o["symbol"] == c["symbol"] for o in self.open_orders()):
            return False
        return self._order(cid, strategy, c, "SELL", p["qty"], None, D(0), reason)

    def _order(self, cid, strategy, c, side, qty, usd, limit, reason):
        if c.get("frozen"):  # 장이 닫혔거나 거래가 멈춘 종목은 어떤 경로로도 사고팔지 않는다
            return False
        # 보내기 전에 먼저 기록한다. 중간에 꺼져도 어떤 주문을 냈는지 알 수 있다
        try:
            self.s.run("INSERT INTO orders(ts,day,client_id,strategy,symbol,side,qty,amount,limit_krw,status,reason)"
                       " VALUES(?,?,?,?,?,?,?,?,?,'NEW',?)", now(), self.src.day(), cid, strategy, c["symbol"], side,
                       str(qty), str(usd) if usd else None, str(limit), json.dumps(reason, ensure_ascii=False))
        except sqlite3.IntegrityError:
            self.s.event("warn", f"중복 주문을 막았습니다: {cid}")
            return False
        o = self.s.rows("SELECT * FROM orders WHERE client_id=?", cid)[0]
        return self._place(o, c) != "REJECTED"

    def _place(self, o, c):
        for _ in range(2):  # 응답이 없으면 같은 번호로 한 번 더 물어본다. 같은 번호라 두 번 사지 않는다
            try:
                got = self.broker.place(o["client_id"], o["symbol"], o["side"],
                                        None if o["amount"] else D(o["qty"]), D(o["amount"]) if o["amount"] else None)
                return self._absorb(o, c, got)
            except BrokerTimeout:
                continue
        return self._unknown(o, c)

    def _unknown(self, o, c):
        if o["status"] == "UNKNOWN":
            return "UNKNOWN"
        self.s.run("UPDATE orders SET status='UNKNOWN' WHERE id=?", o["id"])
        self.s.event("alert", f"{c['name']} 주문 결과를 확인하지 못했습니다")
        self.notify(f"unknown-{o['client_id']}", "주문 결과를 확인하지 못했습니다",
                    f"{c['name']} 주문이 들어갔는지 확인될 때까지 새 매매를 멈춥니다.")
        return "UNKNOWN"

    def _absorb(self, o, c, got):
        """주문에서 새로 체결된 만큼만 장부에 옮긴다."""
        dq, dg = got["filled"] - D(o["filled"]), got["gross"] - D(o["gross"])
        if dq > 0:
            fee, spread, tax = self._rates(c)
            fx = self.src.fx() if c["currency"] == "USD" else D(1)
            if o["side"] == "BUY":
                cash = -(dg * (1 + fee) * fx * (1 + spread)).quantize(WON, ROUND_DOWN)
                cost = max(D(0), -cash - dq * dg / dq * fx)
            else:
                cash = (dg * fx * (1 - spread) * (1 - fee - tax)).quantize(WON, ROUND_DOWN)
                cost = dg * fx - cash
            reason = json.loads(o["reason"])
            with self.s.tx():  # 체결 기록과 주문 상태를 함께 저장한다
                self.s.db.execute(
                    "INSERT INTO trades(ts,day,client_id,strategy,symbol,side,qty,price,fx,cost_krw,cash_krw,reason)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (now(), self.src.day(), f"{o['client_id']}#{got['filled']}", o["strategy"], o["symbol"], o["side"],
                     str(dq), str(dg / dq), str(fx), str(cost), str(cash), o["reason"]))
                self.s.db.execute("UPDATE orders SET broker_id=?,filled=?,gross=?,status=? WHERE id=?",
                                  (got["id"], str(got["filled"]), str(got["gross"]), got["status"], o["id"]))
            self.s.event("trade", f"[모의] {c['name']} {'매수' if o['side'] == 'BUY' else '매도'} {dq.normalize():f}주 · "
                                  f"{self.label(o['strategy'])} · {reason['summary']}")
        else:
            self.s.run("UPDATE orders SET broker_id=?,status=? WHERE id=?", got["id"], got["status"], o["id"])
        if got["status"] == "REJECTED":
            self.s.event("alert", f"{c['name']} 주문이 거절됐습니다")
            self.notify(f"reject-{o['client_id']}", "주문이 거절됐습니다", f"{c['name']} 주문을 확인해 주세요.")
        elif got["status"] == "PARTIAL_FILLED":
            self.s.event("warn", f"{c['name']} 주문이 일부만 체결됐습니다. 남은 수량은 다음 점검에서 확인합니다")
        elif got["status"] == "CANCELED":
            self.s.event("info", f"{c['name']} 주문의 남은 수량이 취소됐습니다")
        return got["status"]

    def _sync_orders(self, companies):
        """기다리는 주문을 확인한다. 매매를 멈춘 동안에는 새로 보내지 않고 남은 수량을 취소한다."""
        stopped = self.s.get("stopped", False)
        for o in self.open_orders():
            c = companies.get(o["symbol"])
            if not c:
                continue
            try:
                if o["broker_id"]:
                    self._absorb(o, c, (self.broker.cancel if stopped else self.broker.poll)(o["broker_id"]))
                    continue
                got = self.broker.find(o["client_id"])  # 다시 보내기 전에 접수됐는지부터 묻는다
                if got:
                    self._absorb(o, c, got)
                    if stopped:
                        self._absorb(self.s.rows("SELECT * FROM orders WHERE id=?", o["id"])[0], c,
                                     self.broker.cancel(got["id"]))
                    continue
            except BrokerTimeout:
                self._unknown(o, c)
                continue
            fresh = datetime.now().astimezone() - datetime.fromisoformat(o["ts"]) < timedelta(minutes=9)
            if fresh and not stopped and o["day"] == self.src.day():
                self._place(o, c)  # 토스의 중복 방지 번호는 10분만 유효하다
            else:
                self.s.run("UPDATE orders SET status='CLOSED' WHERE id=?", o["id"])
                self.s.event("warn", f"{c['name']} 주문이 접수되지 않아 닫았습니다")

    def cancel_buys(self, companies):
        for o in self.open_orders():
            if o["side"] == "BUY" and o["broker_id"] and o["symbol"] in companies:
                self._absorb(o, companies[o["symbol"]], self.broker.cancel(o["broker_id"]))

    # ---- 잔고 대조 ----
    def _direct(self):
        """계좌 잔고에서 프로그램 몫을 뺀 수량. 음수면 기록과 실제가 다르다."""
        mine = {}
        for (_, sym), p in self.s.positions().items():
            mine[sym] = mine.get(sym, D(0)) + p["qty"]
        held = self.broker.holdings()
        if held is None:  # 실제 계좌를 아직 읽지 못했다. 빈 계좌로 보지 않는다
            return None, {}
        return held, {s: held.get(s, {"qty": D(0)})["qty"] - mine.get(s, D(0)) for s in {*held, *mine}}

    def reconcile(self, companies):
        held, diff = self._direct()
        short = sorted(s for s, q in diff.items() if q < 0)
        unknown = [o["symbol"] for o in self.open_orders() if o["status"] == "UNKNOWN"]
        bad = sorted({*short, *unknown})
        if bad and self.s.get("mismatch") != bad:
            names = ", ".join(companies[s]["name"] if s in companies else s for s in bad)
            self.s.event("alert", f"계좌 잔고와 기록이 다릅니다: {names}")
            self.notify(f"mismatch-{self.src.day()}-{','.join(bad)}", "계좌 잔고와 기록이 다릅니다",
                        f"{names}: 확인할 때까지 매매를 멈춥니다.")
        self.s.set("mismatch", bad)
        if held is not None and self.s.get("import_on", False):
            old = {h["symbol"]: h for h in self.s.rows("SELECT * FROM manual_holdings")}
            for sym, q in diff.items():
                h = old.get(sym)
                if q <= 0:
                    if h and h["source"] == "toss":
                        self.s.run("DELETE FROM manual_holdings WHERE symbol=?", sym)
                elif not h or h["source"] != "toss" or D(h["qty"]) != q or self.src.live:
                    avg = held[sym]["avg"] if self.src.live else self._direct_avg(sym, held[sym], q) if not h or h["source"] != "toss" else D(h["avg_price"])
                    self.s.run("INSERT OR REPLACE INTO manual_holdings(symbol,qty,avg_price,source) VALUES(?,?,?,'toss')",
                               sym, str(q), str(avg))
        return bad

    def _direct_avg(self, sym, h, q):
        """합쳐진 평균 단가에서 프로그램 몫을 빼서 구한 추정치."""
        cost = sum((p["cost_native"] for (_, s), p in self.s.positions().items() if s == sym), D(0))
        rest = h["avg"] * h["qty"] - cost
        return (rest / q if rest > 0 else h["avg"]).quantize(D("0.0001"))

    def import_holdings(self):
        if self.src.live:
            try:
                self.broker.refresh()  # 받는 동안 self.lock을 잡지 않는다
            except TossError as x:
                raise UserError(str(x))
        with self.lock:
            self.s.set("import_on", True)
            self.reconcile(self._seen if self.src.live else self._fresh())
            self.s.event("info", f"{self.broker.name.split(' (')[0]}의 보유 종목을 불러왔습니다")

    def wanted(self):
        """순위와 상관없이 시세가 꼭 필요한 종목."""
        with self.lock:
            out = {h["symbol"] for h in self.s.rows("SELECT symbol FROM manual_holdings")} | \
                  {w["stock"] for w in self.s.rows("SELECT stock FROM dart_watch")}
            for a in (self, *self.accounts.values()):
                out |= {sym for _, sym in a.s.positions()} | {o["symbol"] for o in a.open_orders()}
            return out

    def feed(self):
        """실제 자료를 조금씩 새로 받는다. 자동 실행과 다른 스레드에서 돈다."""
        self.src.refresh()
        if time.time() - self.broker.tried > 300:
            try:
                changed = self.broker.refresh()
            except TossError:
                return  # 이전 잔고를 그대로 두고 화면의 연결 상태에 오류를 보여준다
            if changed:
                with self.lock:
                    self.reconcile(self._seen)

    def accept_broker(self):
        """계좌 잔고를 맞는 것으로 보고 부족한 만큼 현재가로 판 것으로 기록한다."""
        with self.lock:
            cs = self._fresh()
            self._sync_orders(cs)
            if any(o["status"] == "UNKNOWN" for o in self.open_orders()):
                raise UserError("주문 결과를 아직 확인할 수 없어 기록을 맞추지 않았습니다. 잠시 뒤 다시 눌러 주세요")
            _, diff = self._direct()
            for sym, q in diff.items():
                lack, c = -q, cs.get(sym)
                if lack <= 0 or not c:
                    continue
                fee, spread, tax = self._rates(c)
                for (k, s), p in self.s.positions().items():
                    n = min(lack, p["qty"]) if s == sym else D(0)
                    if n <= 0:
                        continue
                    gross = self.value(n, c)
                    cash = (gross * (1 - spread) * (1 - fee - tax)).quantize(WON, ROUND_DOWN)
                    reason = {"strategy": k, "summary": "계좌 잔고에 맞춤 (밖에서 판 것으로 보고 현재가로 기록)"}
                    self.s.run("INSERT INTO trades(ts,day,client_id,strategy,symbol,side,qty,price,fx,cost_krw,cash_krw,reason)"
                               " VALUES(?,?,?,?,?,'SELL',?,?,?,?,?,?)", now(), self.src.day(), f"fix-{now()}-{k}-{sym}", k,
                               sym, str(n), str(c["price"]), str(self.src.fx()), str(gross - cash), str(cash),
                               json.dumps(reason, ensure_ascii=False))
                    lack -= n
            self.reconcile(cs)
            self.s.event("info", "기록을 계좌 잔고에 맞췄습니다")

    def _fresh(self):
        try:
            return self.companies()
        except SourceError as x:
            raise UserError(f"{x}. 연결된 뒤 다시 시도하세요")

    # ---- 자동 운용 ----
    def candidates(self, companies):
        conf, cards = self.settings()
        out = []
        for c in companies.values():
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

    def run_cycle(self, markets=("KR", "US")):
        """점검 한 번. 결과는 ok, error, stopped, mismatch 중 하나다."""
        with self.lock:
            result = self._cycle(markets)
            if result == "error":
                return result
            if result == "ok" and self.unsure():
                result = "mismatch"
            for a in list(self.accounts.values()):
                try:
                    if (a.cycle(self._seen, markets) == "mismatch" or a.unsure()) and result == "ok":
                        result = "mismatch"  # 자동 실행이 내일까지 기다리지 않고 곧 다시 확인하게 한다
                except Exception as x:  # 한 계좌의 문제로 다른 계좌까지 멈추지 않게 한다
                    self.s.event("alert", f"‘{a.info['name']}’ 점검 중 오류 ({type(x).__name__})")
                    a.notify(f"error-{self.src.day()}", "이 계좌를 점검하지 못했습니다", "다른 계좌는 정상으로 점검했습니다.")
            return result

    def _cycle(self, markets):
        with self.lock:
            try:
                companies = self.companies()
            except SourceError as x:
                self.failed(str(x))
                return "error"
            conf, cards = self.settings()
            day, auto = self.src.day(), conf["mode"] == "auto"
            self._sync_orders(companies)
            if self.s.get("stopped", False):
                self.s.event("warn", "매매를 멈춘 상태라 건너뛰었습니다")
                self.snapshot(companies)
                return "stopped"
            if self.reconcile(companies):
                self.snapshot(companies)
                return "mismatch"
            for p in self.s.rows("SELECT id,symbol FROM proposals WHERE status='pending' AND kind IN('buy','sell')"):
                if p["symbol"] not in companies or companies[p["symbol"]]["market"] in markets:  # 다른 시장의 제안은 둔다
                    self.s.run("UPDATE proposals SET status='expired' WHERE id=?", p["id"])

            for (k, sym), p in self.s.positions().items():
                c = companies.get(sym)
                if not c:
                    self.s.event("warn", f"{sym} 시세가 없어 점검하지 못했습니다")
                    continue
                if c["market"] not in markets:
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
                reason = {**self._reason(k, r, why), "exit": "stop" if stop and drop >= stop else "score"}
                if auto:
                    self.sell(k, c, reason, f"{day}-{k}-{sym}-S")
                else:
                    self._propose("sell", k, c, {"reason": reason})

            self._check_guard(companies)
            if not self.s.get("halted", False):
                self._buy_round(companies, conf, day, auto, markets)
            waiting = self.s.rows("SELECT COUNT(*) n FROM proposals WHERE status='pending' AND kind<>'review'")[0]["n"]
            if waiting:
                self.notify(f"ask-{day}-{'-'.join(markets)}", f"승인할 매매가 {waiting}건 있습니다", "앱에서 근거를 확인해 주세요.")
            self.snapshot(companies)
            self._milestones()
            self.s.set("last_ok", now())
            self.s.set("last_error", None)
            try:
                self.s.backup()
            except (OSError, sqlite3.Error) as x:
                self.s.event("alert", f"백업하지 못했습니다 ({type(x).__name__})")
            return "ok"

    def _not_yet(self, companies, conf, day):
        """아직 다시 사지 않을 (투자법, 종목). 점수 때문에 판 것은 당일만, 손절하거나 직접 판 것은 회복할 때까지 막는다."""
        since = (date.fromisoformat(day) - timedelta(days=conf["rebuy_days"])).isoformat()
        last = {(t["strategy"], t["symbol"]): t for t in self.s.rows(
            "SELECT * FROM trades WHERE side='SELL' AND day>=? ORDER BY id", since)}
        out = set()
        for key, t in last.items():
            c = companies.get(key[1])
            price = D(t["price"])
            for a in self.s.rows("SELECT value FROM actions WHERE kind='split' AND symbol=? AND after_trade>=?", key[1], t["id"]):
                price /= D(a["value"])  # 판 뒤에 분할됐으면 판 가격도 같은 기준으로 맞춘다
            back = price * (1 + D(str(conf["rebuy_gain_pct"])) / 100)
            if t["day"] == day or not c or (json.loads(t["reason"]).get("exit") != "score" and c["price"] < back):
                out.add(key)
        return out

    def _buy_round(self, companies, conf, day, auto, markets):
        cands = self.candidates(companies)
        weights, equity = self.weights(cands), self.equity(companies)
        blocked = self._not_yet(companies, conf, day)
        cap = equity * D(str(conf["max_symbol_pct"])) / 100
        reserve = equity * D(str(conf["cash_reserve_pct"])) / 100
        sector_cap = equity * D(str(conf["max_sector_pct"])) / 100
        soon = (date.fromisoformat(day) + timedelta(days=conf["earnings_days"])).isoformat()
        busy = {(o["strategy"], o["symbol"]) for o in self.open_orders()}
        planned, planned_sym, planned_sector = {}, {}, {}
        for x in cands:
            k, sym = x["strategy"], x["symbol"]
            pos = self.s.positions()
            if not x["pass"] or k not in weights or sym in conf["excluded"] or (k, sym) in pos or (k, sym) in blocked \
                    or (k, sym) in busy or x["market"] not in markets:
                continue
            c = companies[sym]
            if conf["earnings_days"] and day <= (c.get("next_earnings") or "") <= soon:
                continue  # 실적 발표 직전에는 새로 사지 않는다
            held = {key: self.value(p["qty"], companies[key[1]]) if key[1] in companies else p["cost_krw"]
                    for key, p in pos.items()}
            budget = (equity - reserve) * weights[k]
            room = budget - sum(v for key, v in held.items() if key[0] == k) - planned.get(k, 0)
            sym_room = cap - sum(v for key, v in held.items() if key[1] == sym) - planned_sym.get(sym, 0)
            sector_room = sector_cap - planned_sector.get(c["sector"], 0) - sum(
                v for key, v in held.items() if companies.get(key[1], {}).get("sector") == c["sector"])
            amount = min(room, sym_room, sector_room, budget / 2, self.free_cash() - reserve - sum(planned.values()))
            qty, spent, _, _ = self.plan_buy(c, amount)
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
                planned_sector[c["sector"]] = planned_sector.get(c["sector"], 0) + spent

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
        self.notify(f"loss-{self.src.day()}", f"손실이 {loss:.1f}%입니다", "새 매수를 멈췄습니다. 종목별로 어떻게 할지 정해 주세요.")
        self.cancel_buys(companies)
        self.s.run("UPDATE proposals SET status='expired' WHERE status='pending' AND kind<>'sell'")
        selling = {(p["strategy"], p["symbol"]) for p in self.s.rows("SELECT * FROM proposals WHERE status='pending'")}
        market = [(c["price"] / D(str(c["high52"])) - 1) * 100 for c in companies.values() if c.get("high52")]
        for (k, sym), p in self.s.positions().items():
            c = companies.get(sym)
            if not c or self.value(p["qty"], c) >= p["cost_krw"] or (k, sym) in selling:
                continue
            ev = evaluate(c, cards, conf["buy_score"], conf["sell_score"], p["reason"])
            val = self.value(p["qty"], c)
            qty, spent, _, _ = self.plan_buy(c, val / 2)
            after = None
            if qty:
                new = val + self.value(qty, c)
                after = {"qty": str(qty), "spend": str(spent), "limit": str(min(val / 2, self.free_cash())),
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
            loss = self.loss_pct(self.equity(self._fresh()))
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
                    raise UserError("매매를 모두 멈춘 상태입니다. 먼저 다시 시작하세요")
                if self.s.get("mismatch"):
                    raise UserError("계좌 잔고와 기록이 달라 매매할 수 없습니다. 먼저 잔고를 확인하세요")
                c = self._fresh().get(p["symbol"])
                if not c:
                    raise UserError("현재 시세가 없어 처리할 수 없습니다")
                if c.get("frozen"):
                    raise UserError("지금은 장이 닫혔거나 거래가 멈춘 종목입니다. 장이 열린 뒤 다시 누르세요")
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
                    raise UserError("처리하지 못했습니다. 현금·보유 수량, 하루 매수 한도, 체결 대기 중인 주문을 확인하세요")
            self.s.run("UPDATE proposals SET status=? WHERE id=?", choice, pid)
            c = self._seen.get(p["symbol"])
            if c:
                kept = choice if p["kind"] == "review" else f"{choice}-{p['kind']}"
                # 같은 날 같은 종목에 여러 투자법으로 내린 같은 결정은 한 번만 남긴다
                if not self.s.rows("SELECT 1 FROM decisions WHERE day=? AND symbol=? AND choice=?",
                                   self.src.day(), p["symbol"], kept):
                    self.s.run("INSERT INTO decisions(day,symbol,name,choice,price) VALUES(?,?,?,?,?)",
                               self.src.day(), p["symbol"], c["name"], kept, str(c["price"]))

    # ---- 화면용 ----
    def deposit(self, amount):
        with self.lock:
            a = positive(amount, "입금액")
            if a != a.to_integral_value():
                raise UserError("입금액은 원 단위로 입력하세요")
            self.s.run("INSERT INTO deposits(ts,amount) VALUES(?,?)", now(), str(a))
            self.s.event("info", f"[모의] {a:,}원 입금")

    def set_stop(self, on):
        with self.lock:
            self.s.set("stopped", bool(on))
            if on:
                try:
                    self._sync_orders(self._seen or self.companies())
                except SourceError:
                    pass  # 시세가 없어도 정지는 유지된다. 남은 주문은 연결된 뒤 취소한다
            for a in self.accounts.values():
                a.set_stop(on)
            self.s.event("alert" if on else "info", "모든 매매를 멈췄습니다" if on else "매매를 다시 시작했습니다")

    def save_holding(self, symbol, qty, avg_price):
        sym = str(symbol).strip().upper()
        if self.src.live:
            try:
                if not (sym.isascii() and sym.replace(".", "").replace("-", "").isalnum() and self.src.add(sym)):
                    raise UserError("토스에서 찾지 못한 종목입니다. 국내는 6자리 종목코드, 미국은 영문 코드로 입력하세요")
            except TossError as x:
                raise UserError(str(x))
        with self.lock:
            if not self.src.live and sym not in self._fresh():
                raise UserError(f"{sym or '빈 종목코드'}은(는) 지금 데이터에 없는 종목입니다")
            self.s.run("INSERT OR REPLACE INTO manual_holdings VALUES(?,?,?,'manual')", sym,
                       str(positive(qty, "수량")), str(positive(avg_price, "평균 매수가")))

    def delete_holding(self, symbol):
        with self.lock:
            self.s.run("DELETE FROM manual_holdings WHERE symbol=?", str(symbol))

    def strategy_pnl(self, companies):
        out = {}
        for table in ("trades", "income"):
            for t in self.s.rows(f"SELECT strategy,cash_krw FROM {table}"):
                out[t["strategy"]] = out.get(t["strategy"], D(0)) + D(t["cash_krw"])
        for (k, sym), p in self.s.positions().items():
            out[k] += self.value(p["qty"], companies[sym]) if sym in companies else p["cost_krw"]
        return {k: str(v) for k, v in out.items()}

    def snapshot(self, companies):
        self.s.run("INSERT OR REPLACE INTO equity VALUES(?,?,?)", self.src.day(),
                   str(self.equity(companies)), str(self.s.principal()))
        b = self.src.benchmark()
        self.s.run("INSERT OR REPLACE INTO daily VALUES(?,?,?,?)", self.src.day(), b["KR"], b["US"],
                   json.dumps(self.strategy_pnl(companies)))

    def _milestones(self):
        first = self.s.rows("SELECT MIN(day) d FROM equity WHERE principal<>'0'")[0]["d"]
        if first:
            gone = (date.fromisoformat(self.src.day()) - date.fromisoformat(first)).days
            for days, label in report.PERIODS:
                if gone >= days:
                    self.notify(f"report-{first}-{days}", f"{label} 보고서가 나왔습니다", "보고서 화면에서 결과를 확인하세요.")

    def exposure(self, companies):
        """프로그램이 산 종목과 직접 산 종목을 합친 업종 비중."""
        out = {}
        items = [(sym, p["qty"]) for (_, sym), p in self.s.positions().items()]
        items += [(h["symbol"], D(h["qty"])) for h in self.s.rows("SELECT * FROM manual_holdings")]
        for sym, q in items:
            if sym in companies:
                sec = companies[sym]["sector"]
                out[sec] = out.get(sec, D(0)) + self.value(q, companies[sym])
        total = sum(out.values())
        return [{"sector": k, "pct": round(float(v / total * 100))} for k, v in
                sorted(out.items(), key=lambda x: -x[1])] if total else []

    def themes(self, companies):
        out = {}
        for c in companies.values():
            for n in c.get("news") or []:
                for name in n["themes"]:
                    x = out.setdefault(name, {"name": name, "count": 0, "tone": 0, "companies": []})
                    x["count"] += 1
                    x["tone"] += n["tone"]
                    if c["name"] not in x["companies"]:
                        x["companies"].append(c["name"])
        return sorted(out.values(), key=lambda x: (-x["tone"], -x["count"]))

    def money(self, cs):
        """계좌 하나의 돈, 보유 종목, 기록."""
        conf, cards = self.settings()
        equity = self.equity(cs)
        program = []
        for (k, sym), p in self.s.positions().items():
            c = cs.get(sym)
            why = p["reason"] if k in S.CARDS else None
            program.append(self._holding(
                cs, sym, p["qty"], p["cost_krw"], self.value(p["qty"], c) if c else None, p["cost_native"] / p["qty"],
                evaluate(c, cards, conf["buy_score"], conf["sell_score"], why) if c else None,
                strategy=self.label(k), since=p["since"], reason=p["reason"]["summary"]))
        names = {k: v["name"] for k, v in S.CARDS.items()} | {"challenge": "목표 도전"}
        return {
            "equity": f"{equity:.0f}", "cash": f"{self.s.cash():.0f}", "principal": f"{self.s.principal():.0f}",
            "return_pct": f"{-self.loss_pct(equity):.2f}", "halted": self.s.get("halted", False),
            "mismatch": [cs[s]["name"] if s in cs else s for s in self.s.get("mismatch") or []],
            "open_orders": [{"name": cs[o["symbol"]]["name"] if o["symbol"] in cs else o["symbol"],
                             "side": o["side"], "status": o["status"]} for o in self.open_orders()],
            "reports": [{"label": label, **x} for days, label in report.PERIODS if (x := report.build(self.s, days, names))],
            "decisions": report.review(self.s, cs, self.src.day()), "program": program,
            "proposals": [{**p, "body": json.loads(p["body"]), "strategy": self.label(p["strategy"])}
                          for p in self.s.rows("SELECT * FROM proposals WHERE status='pending' ORDER BY id")],
            "trades": self.s.rows("SELECT ts,msg FROM events WHERE level='trade' ORDER BY id DESC LIMIT 60"),
            "events": self.s.rows("SELECT ts,msg FROM events WHERE level<>'trade' ORDER BY id DESC LIMIT 60"),
            "history": report.curve(self.s),
        }

    def _holding(self, cs, sym, qty, cost, val, avg, ev, **extra):
        c = cs.get(sym)
        return {"symbol": sym, "name": c["name"] if c else sym, "market": c["market"] if c else "", "qty": str(qty),
                "avg": f"{avg:.2f}", "price": str(c["price"]) if c else None, "currency": c["currency"] if c else "",
                "value": f"{val:.0f}" if val is not None else None,
                "pnl_pct": f"{(val / cost - 1) * 100:.2f}" if val is not None and cost else None, "evaluation": ev, **extra}

    def held_news(self, cs, manual, accounts):
        """갖고 있는 종목의 뉴스만 종목별로 모은다. 많은 계좌가 가진 종목부터 보여준다."""
        owners = {h["symbol"]: ["직접 산 종목"] for h in manual}
        for a in accounts:
            for h in a["program"]:
                owners.setdefault(h["symbol"], []).append(a["name"])
        out = []
        for sym, who in owners.items():
            if sym in cs:
                c = cs[sym]
                items = [{k: n[k] for k in ("title", "source", "url", "date", "tone", "themes")} for n in c.get("news") or []]
                out.append({"symbol": sym, "name": c["name"], "market": c["market"], "owners": list(dict.fromkeys(who)),
                            "items": sorted(items, key=lambda n: n["date"], reverse=True)[:SHOWN]})
        return sorted(out, key=lambda x: (-len(x["owners"]), x["name"]))

    def _sources(self):
        if not self.src.live:
            return [["시세·재무·공시", self.src.name], ["실제 기업 조회", "DART" if self.dart else "연결 안 함"]]
        bad = self.src.reports_error()
        return [["시세·환율·휴장일", self.src.error or "토스 (정상)"],
                ["국내 재무·공시", "DART" if self.src.dart else "연결 안 함 (DART_API_KEY 필요)"],
                ["미국 재무", "SEC" if self.src.sec else "연결 안 함 (SEC_CONTACT 필요)"],
                *([["재무를 받지 못한 기업", f"{bad[0]}곳: {bad[1]}"]] if bad else []),
                *([["토스 계좌 조회", self.broker.error]] if self.broker.error else [])]

    def state(self):
        with self.lock:
            conf, cards = self.settings()
            try:
                cs, offline = self.companies(), False
            except SourceError:
                cs, offline = self._seen, True
            cands, own = self.candidates(cs), self.money(cs)
            accounts = [a.view(cs) for a in self.accounts.values()]
            if self.s.principal():  # 계좌를 나누기 전 버전에서 쓰던 기록
                first = self.s.rows("SELECT MIN(day) d FROM equity WHERE principal<>'0'")[0]["d"] or self.src.day()
                accounts.insert(0, {**own, "id": "main", "name": "여러 투자법 섞기", "style": "mix", "style_name": "여러 투자법",
                                    "market": "ALL", "from": first, "next_report": None,
                                    "sessions": len(self.s.rows("SELECT 1 FROM equity WHERE day>?", first)),
                                    "nth": (date.fromisoformat(self.src.day()) - date.fromisoformat(first)).days + 1})
            manual = []
            for h in self.s.rows("SELECT * FROM manual_holdings ORDER BY symbol"):
                c, qty, avg = cs.get(h["symbol"]), D(h["qty"]), D(h["avg_price"])
                fx = self.src.fx() if c and c["currency"] == "USD" else 1
                manual.append(self._holding(cs, h["symbol"], qty, qty * avg * fx, self.value(qty, c) if c else None, avg,
                                            evaluate(c, cards, conf["buy_score"], conf["sell_score"]) if c else None,
                                            source=h["source"]))
            w = self.weights(cands)
            today, last = self.src.day(), self.s.get("last_runs", {})
            later = (date.fromisoformat(today) + timedelta(days=14)).isoformat()
            mine = {x["symbol"] for x in own["program"] + manual} | {x["symbol"] for a in accounts for x in a["program"]}
            at = datetime.now().astimezone()
            _, diff = self._direct()
            return {
                **own, "accounts": accounts, "news": self.held_news(cs, manual, accounts),
                "source": self.src.name, "day": today, "stopped": self.s.get("stopped", False), "settings": conf,
                "offline": offline, "autorun": self.s.get("autorun", "off"),
                "stalled": self.tick_at is not None and time.monotonic() - self.tick_at > 180,
                "last_ok": self.s.get("last_ok"), "last_error": self.s.get("last_error"),
                "next_runs": {scheduler.NAMES[m]: scheduler.next_run(m, at, last, self.src.closed) for m in ("KR", "US")},
                "unimported": 0 if self.s.get("import_on", False) else sum(q > 0 for q in diff.values()),
                "themes": self.themes(cs), "exposure": self.exposure(cs),
                "upcoming": sorted(({"symbol": c["symbol"], "name": c["name"], "day": c["next_earnings"], "held": c["symbol"] in mine}
                                    for c in cs.values() if today <= (c["next_earnings"] or "") <= later),
                                   key=lambda x: (not x["held"], x["day"])),
                "notices": self.s.rows("SELECT * FROM notices ORDER BY id DESC LIMIT 30"),
                "live": self.src.live, "src_error": getattr(self.src, "error", None), "loading": None if self.src.ready() else self.src.progress(),
                "connections": [*self._sources(),
                                ["뉴스 분석", "OpenRouter 무료 모델" if self.ai else self.rules.name],
                                ["계좌·주문", self.broker.name], ["알림", self.notifier.name]],
                "dart": {"on": bool(self.dart), "items": self.real_companies(cards)},
                "ai": {"on": bool(self.ai), "models": self.ai.models if self.ai else [], "calls": self.ai_calls()[1],
                       "error": self.s.get("ai_error") if self.ai else None,
                       "read": [sum(n["by"] != self.rules.name for c in cs.values() for n in c["news"] or []),
                                sum(len(c["news"] or []) for c in cs.values())]},
                "test": {"fill": self.broker.scenario(), "outage": self.s.get("v_outage", False)},
                "stocks": [{"symbol": x["symbol"], "name": x["name"], "currency": x["currency"], "market": x["market"],
                            "price": str(x["price"])} for x in cs.values()],
                "cards": [{"key": k, "name": v["name"], "desc": v["desc"], **cards[k],
                           "share": f"{w.get(k, D(0)) * 100:.0f}",
                           "rules": [{"id": S.rule_id(i), "label": r[1], "op": r[2], "unit": r[5]}
                                     for i, r in enumerate(v["rules"])]} for k, v in S.CARDS.items()],
                "candidates": [x for x in cands if x["pass"]], "manual": manual,
            }
