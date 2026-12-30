"""실제 자료 연결. 토스 시세·계좌 조회, DART·SEC 재무를 모아 가상 자료와 같은 모양으로 내준다.

주문 기능은 없다. 화면과 매매 점검은 여기 모아 둔 자료만 읽고, 외부 요청은 뒤에서 refresh()가 따로 한다.
"""
import json
import sqlite3
import threading
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D

from .dart import DartError
from .sec import SecError
from .toss import TossError
from .virtual import SourceError

TOP = 30           # 시장마다 최근 한 달 거래대금이 큰 순서로 살펴볼 기업 수 (검증 전 값)
STALE = 600        # 장중에 시세가 이만큼(초) 오래되면 매매하지 않는다
QUIET = 1200       # 장중에 이만큼(초) 체결이 없는 종목은 거래가 멈춘 것으로 본다
JUMP = D("0.35")   # 전날 종가와 이보다 크게 다르면 액면분할 등을 의심해 다음 날 일봉으로 확인할 때까지 뺀다
INDEX = {"KR": "KOSPI", "US": "SPY"}  # 토스에 미국 지수가 없어 S&P500을 따르는 ETF로 대신한다
FIELDS = ("rev_growth", "eps_growth", "q_eps_growth", "roe_avg", "roe_min", "debt_ratio")
UTC = timezone.utc


class Cache:
    """받은 자료를 파일에 남겨 다시 켜도 처음부터 받지 않게 한다. 언제든 지워도 되는 파일이다."""

    def __init__(self, path):
        self.db, self.lock = sqlite3.connect(str(path), check_same_thread=False), threading.Lock()
        self.db.execute("CREATE TABLE IF NOT EXISTS cache(key TEXT PRIMARY KEY, at REAL, data TEXT)")
        self.mem = {k: (at, json.loads(v)) for k, at, v in self.db.execute("SELECT * FROM cache")}

    def at(self, key):
        return self.mem.get(key, (0, None))[0]

    def get(self, key, default=None):
        return self.mem[key][1] if key in self.mem else default

    def put(self, key, data, at):
        with self.lock, self.db:
            self.db.execute("INSERT OR REPLACE INTO cache VALUES(?,?,?)", (key, at, json.dumps(data, ensure_ascii=False)))
            self.mem[key] = (at, data)


def value(metrics, base, cap):
    """시가총액이 필요한 지표. 자료가 하나라도 없으면 만들지 않는다."""
    out = {k: metrics.get(k) for k in FIELDS} | {"per": None, "psr": None, "roic": None, "earnings_yield": None}
    b = base or {}
    if b.get("operating") is not None and (b.get("capital") or 0) > 0:
        out["roic"] = round(b["operating"] / b["capital"] * 100, 1)
    if cap:
        if b.get("net"):
            out["per"] = round(cap / b["net"], 2)
        if (b.get("revenue") or 0) > 0:
            out["psr"] = round(cap / b["revenue"], 2)
        if None not in (b.get("operating"), b.get("debt"), b.get("cash")) and cap + b["debt"] - b["cash"] > 0:
            # 이자가 붙는 빚만 가려낼 수 없어 부채 전체를 넣는다. 실제보다 비싸게 보는 쪽이다
            out["earnings_yield"] = round(b["operating"] / (cap + b["debt"] - b["cash"]) * 100, 2)
    return out


def split_ratio(old, new):
    """같은 날의 종가가 수정됐을 때의 분할 비율. 바뀌지 않았으면 None, 알 수 없는 비율이면 0."""
    r = old / new
    if abs(r - 1) < D("0.15"):
        return None
    n = round(r) if r > 1 else round(1 / r)
    guess = D(n) if r > 1 else 1 / D(n)
    return guess if n > 1 and abs(r / guess - 1) < D("0.03") else D(0)


class LiveSource:
    name, live = "실제 시세", True

    def __init__(self, toss, dart=None, sec=None, cache=":memory:", clock=lambda: datetime.now(UTC)):
        self.toss, self.dart, self.sec, self.c, self.clock = toss, dart, sec, Cache(cache), clock
        self.wanted = lambda: set()  # 순위에 없어도 꼭 봐야 하는 종목(보유 종목). 엔진이 넣는다
        self.prices, self.price_at, self.index_now = {}, 0, {}
        self.wait, self.errors, self.asked = {}, {}, set()
        self.warn = lambda msg: None

    @property
    def error(self):
        return next(iter(self.errors.values()), None)

    # ---- 시간 ----
    def _t(self):
        return self.clock().timestamp()

    def day(self):
        """UTC 날짜를 쓰면 한국 장과 그날 밤 미국 장이 같은 거래일로 묶인다."""
        return self.clock().astimezone(UTC).date().isoformat()

    def advance(self):
        pass  # 날짜는 실제로 흐른다

    def closed(self, market, d):
        days = self.c.get("days-" + market, {})
        k = d.isoformat()
        if k in days:
            return days[k] is None
        if days and min(days) < k < max(days):
            return True  # 토스가 알려준 영업일 사이에 없는 날은 휴장일이다
        return d.weekday() >= 5 or (d.month, d.day) in ((1, 1), (12, 25))

    def is_open(self, market):
        now = self.clock()
        return any(x and datetime.fromisoformat(x[0]) <= now < datetime.fromisoformat(x[1])
                   for x in self.c.get("days-" + market, {}).values())

    def open_markets(self):
        return tuple(m for m in ("KR", "US") if self.is_open(m)) if self.ready() else ()

    # ---- 엔진이 읽는 자료 ----
    def fx(self):
        return D(self.c.get("fx") or "0")

    def actions(self):
        return self.c.get("actions", [])

    def benchmark(self):
        return {m: self.index_now.get(s) for m, s in INDEX.items()}

    def symbols(self):
        return list(dict.fromkeys([*self.c.get("universe", []), *sorted(self.wanted())]))

    def progress(self):
        """(준비된 기업 수, 전체). 처음 켰을 때 화면에 보여준다."""
        info = self.c.get("info", {})
        todo = [s for s in self.symbols() if s in info]
        done = sum(self.c.at("candle-" + s) > 0 and (self.c.at("report-" + s) > 0 or not self._can_report(info[s])) for s in todo)
        return done, len(todo)

    def ready(self):
        done, total = self.progress()
        return bool(self.prices and total and done == total and self.fx() > 0)

    def companies(self):
        if not self.prices or self.fx() <= 0:
            raise SourceError(self.error or "실제 자료를 준비하는 중입니다")
        opened = {m: self.is_open(m) for m in ("KR", "US")}
        if any(opened.values()) and self._t() - self.price_at > STALE:
            raise SourceError(self.error or "시세를 받지 못하고 있습니다")
        info, sectors, blocked, out = self.c.get("info", {}), self.c.get("sectors", {}), self.c.get("blocked", {}), {}
        for sym in self.symbols():
            x, p, k = info.get(sym), self.prices.get(sym), self.c.get("candle-" + sym)
            if not x or not p or not k or sym in blocked:
                continue
            price, m = D(p["price"]), x["market"]
            if abs(price / D(k["close"]) - 1) > JUMP:
                continue  # 분할인지 급변인지 모르는 가격으로는 사고팔지도, 손익을 계산하지도 않는다
            quiet = not p["ts"] or self._t() - datetime.fromisoformat(p["ts"]).timestamp() > QUIET
            r = self.c.get("report-" + sym) or {}
            group = sectors.get(sym) or {}
            out[sym] = {
                **value(r.get("metrics") or {}, r.get("base"), self._cap(x, group, r, price)),
                "symbol": sym, "name": x["name"], "market": m, "currency": x["currency"], "price": price,
                "sector": group.get("sector") or f"업종 모름({x['name']})", "next_earnings": None,
                "high52": max(k["high"], float(price)), "volume_ratio": k["volume_ratio"],
                "frozen": not opened[m] or quiet or x["suspended"],
                "articles": self._articles(sym, r) if self.dart and m == "KR" and "disclosures" in r else None}
        return out

    def _cap(self, x, group, r, price):
        """기업이 보고한 통화로 나타낸 시가총액. 두 자료가 크게 어긋나면 쓰지 않는다."""
        cap = group.get("cap")
        if x["market"] == "KR":
            return cap
        shares = (r.get("base") or {}).get("shares")
        if not cap or not shares:
            return None
        cap, check = cap / float(self.fx()), float(price) * shares
        return cap if 1 / 1.5 < cap / check < 1.5 else None  # 주식 종류가 여럿이거나 분할 전 주식 수인 경우

    def _articles(self, sym, r):
        since = (self.clock().date() - timedelta(days=20)).isoformat()
        out = []
        for i, a in enumerate(r["disclosures"]):
            day = f"{a['date'][:4]}-{a['date'][4:6]}-{a['date'][6:]}"
            if day >= since:
                out.append({"id": f"{sym}:{day}:{i}", "title": a["title"], "source": "DART 공시", "url": a["url"], "date": day})
        return out

    # ---- 뒤에서 자료 받기 ----
    def refresh(self):
        """때가 된 자료만 조금씩 받는다. 하나가 실패해도 나머지는 계속하고, 실패한 것은 1분 뒤 다시 한다."""
        busy = any(self.is_open(m) for m in ("KR", "US"))
        self._task("days", 6 * 3600, self._get_days)
        self._task("fx", 300, self._get_fx)
        self._task("universe", 7 * 86400, self._get_universe)
        missing = set(self.symbols()) - set(self.c.get("info", {})) - self.asked
        self._task("info", 0 if missing else 86400, self._get_info)
        self._task("sectors", 86400, self._get_sectors)
        self._task("prices", 0 if set(self.c.get("info", {})) & set(self.symbols()) - set(self.prices) - self.asked
                   else 60 if busy else 1800, self._get_prices)
        info = self.c.get("info", {})
        late = [s for s in self.symbols() if s in info and (self.c.get("candle-" + s) or {}).get("for") != self._local(info[s]["market"])]
        for s in late[:10]:
            self._task("candle-" + s, 0, lambda s=s: self._get_candle(s, info[s]["market"]))
        for s in [s for s in self.symbols() if s in info and self._can_report(info[s])]:
            old = self.c.get("report-" + s) or {}
            age = 3600 if old.get("error") else 6 * 3600 if info[s]["market"] == "KR" else 86400
            if self._t() - self.c.at("report-" + s) > age:
                self._get_report(s, info[s])
                break  # 한 번에 한 기업씩

    def _task(self, key, every, fn):
        now = self._t()
        if now < self.wait.get(key, 0) or (every and now - self._done(key) < every):
            return
        try:
            fn()
            self.errors.pop(key, None)
        except (TossError, KeyError, TypeError, ValueError, ArithmeticError) as x:
            self.errors[key] = str(x) if isinstance(x, TossError) else "토스 자료의 형식이 예상과 다릅니다"
            self.wait[key] = now + 60

    def _done(self, key):
        return self.price_at if key == "prices" else self.c.at("days-US" if key == "days" else key)

    def _local(self, market):
        """지금의 시장 날짜. 미국은 서머타임과 무관하게 장이 끝난 뒤 넘어가는 UTC-5를 쓴다."""
        return self.clock().astimezone(timezone(timedelta(hours=9 if market == "KR" else -5))).date().isoformat()

    def _get_days(self):
        for m in ("KR", "US"):
            got, days = self.toss.get("/api/v1/market-calendar/" + m), dict(self.c.get("days-" + m, {}))
            for k in ("previousBusinessDay", "today", "nextBusinessDay"):
                x = got[k]
                s = ((x["integrated"] or {}) if m == "KR" else x).get("regularMarket")
                days[x["date"]] = [s["startTime"], s["endTime"]] if s else None
            self.c.put("days-" + m, dict(sorted(days.items())[-40:]), self._t())

    def _get_fx(self):
        rate = D(self.toss.get("/api/v1/exchange-rate", baseCurrency="USD", quoteCurrency="KRW")["midRate"])
        if not 100 < rate < 10000:
            raise ValueError
        self.c.put("fx", str(rate), self._t())

    def _stocks(self, symbols):
        out = {}
        for x in self.toss.get("/api/v1/stocks", symbols=",".join(symbols)):
            kr = x.get("koreanMarketDetail") or {}
            out[x["symbol"]] = {"name": x["name"], "currency": x["currency"], "market": "KR" if x["currency"] == "KRW" else "US",
                                "suspended": x["status"] != "ACTIVE" or bool(kr.get("krxTradingSuspended") or kr.get("liquidationTrading")),
                                "stock": x["securityType"] in ("STOCK", "FOREIGN_STOCK") and x["isCommonShare"]}
        return out

    def _get_universe(self):
        picked, info = [], dict(self.c.get("info", {}))
        for m in ("KR", "US"):
            rows = self.toss.get("/api/v1/rankings", type="MARKET_TRADING_AMOUNT", marketCountry=m, duration="1mo",
                                 excludeInvestmentCaution="true", count=100)["rankings"]
            syms = [r["symbol"] for r in rows]
            got = self._stocks(syms) if syms else {}
            good = [s for s in syms if s in got and got[s]["stock"] and not got[s]["suspended"]][:TOP]
            if not good:
                raise TossError("거래대금 순위를 받지 못했습니다")
            info.update({s: got[s] for s in good})
            picked += good
        kept = self.wanted()  # 갖고 있지 않은 종목은 다시 고를 때 새로 시작한다
        self.c.put("blocked", {s: d for s, d in self.c.get("blocked", {}).items() if s in kept}, self._t())
        self.c.put("info", info, self._t())
        self.c.put("universe", picked, self._t())

    def _get_info(self):
        syms = self.symbols()
        if syms:
            got = self._stocks(syms[:200])
            self.asked |= set(syms) - set(got)  # 토스가 모르는 종목을 되풀이해 묻지 않는다
            self.c.put("info", got, self._t())

    def _get_sectors(self):
        out = {}
        for x in self.toss.get("/api/v1/sectors")["sectors"]:
            if x["depth"] == 0:
                for m in ("KR", "US"):
                    for s in self.toss.get(f"/api/v1/sectors/{x['sectorId']}/stocks", marketCountry=m)["stocks"]:
                        cap = s["marketCapitalization"]
                        out.setdefault(s["symbol"], {"sector": x["name"], "cap": float(cap) if cap else None})
        self.c.put("sectors", out, self._t())

    def _get_prices(self):
        syms = [s for s in self.symbols() if s in self.c.get("info", {})]
        if not syms:
            return
        got = {x["symbol"]: {"price": x["lastPrice"], "ts": x["timestamp"]}
               for x in self.toss.get("/api/v1/prices", symbols=",".join([*syms[:199], INDEX["US"]])) if D(x["lastPrice"]) > 0}
        kr = self.toss.get("/api/v1/market-indicators/prices", symbols=INDEX["KR"])
        self.index_now = {x["symbol"]: float(x["lastPrice"]) for x in kr}
        if INDEX["US"] in got:
            self.index_now[INDEX["US"]] = float(got[INDEX["US"]]["price"])
        self.asked |= set(syms) - set(got)
        self.prices, self.price_at = got, self._t()

    def _get_candle(self, sym, market):
        today, rows, before = self._local(market), [], {}
        for _ in range(2):
            page = self.toss.get("/api/v1/candles", symbol=sym, interval="1d", count=200, adjusted="true", **before)
            rows += page["candles"]
            if not page["nextBefore"]:
                break
            before = {"before": page["nextBefore"]}
        since = (date.fromisoformat(today) - timedelta(days=365)).isoformat()
        past = {x["timestamp"][:10]: x for x in rows if since <= x["timestamp"][:10] < today}  # 오늘 봉은 아직 끝나지 않았다
        if not past:
            self.c.put("candle-" + sym, None, self._t())
            return
        days = sorted(past, reverse=True)
        last, usual = past[days[0]], [float(past[d]["volume"]) for d in days[1:51]]
        old = self.c.get("candle-" + sym)
        if old and old["day"] in past:
            ratio = split_ratio(D(old["close"]), D(past[old["day"]]["closePrice"]))
            if ratio:
                acts = self.actions()
                self.c.put("actions", [*acts, {"day": self.day(), "kind": "split", "symbol": sym, "value": str(ratio), "n": len(acts)}], self._t())
            elif ratio is not None:
                self.c.put("blocked", {**self.c.get("blocked", {}), sym: self.day()}, self._t())
                self.warn(f"{sym} 가격 기준이 바뀌었는데 이유를 알 수 없어 매매에서 뺐습니다. 토스 앱에서 확인하세요")
        self.c.put("candle-" + sym, {
            "for": today, "day": days[0], "close": last["closePrice"], "high": max(float(x["highPrice"]) for x in past.values()),
            "volume_ratio": round(float(last["volume"]) / (sum(usual) / len(usual)), 2) if len(usual) >= 20 and sum(usual) else None}, self._t())

    # ---- 재무 ----
    def _can_report(self, x):
        return bool(x["stock"] and (self.dart if x["market"] == "KR" else self.sec))

    def _get_report(self, sym, x):
        try:
            if x["market"] == "KR":
                code = self._codes("dart", lambda: {s: c for s, c, _ in self.dart.corps()}).get(sym)
                got = self.dart.report(code, full=True) if code else {}
            else:
                code = self._codes("sec", self.sec.tickers).get(sym)
                got = self.sec.report(code) if code else {}
            got = {k: got.get(k) for k in ("metrics", "base", "disclosures") if k in got}
        except (DartError, SecError) as e:
            got = {**(self.c.get("report-" + sym) or {}), "error": str(e)}  # 이전 자료는 남긴다
        self.c.put("report-" + sym, got, self._t())

    def _codes(self, kind, fetch):
        if self._t() - self.c.at("codes-" + kind) > 7 * 86400:
            self.c.put("codes-" + kind, fetch(), self._t())
        return self.c.get("codes-" + kind)

    def add(self, sym):
        """직접 산 종목을 적을 때 순위에 없는 종목의 자료를 바로 받는다. 없는 종목이면 False."""
        if sym in self.c.get("info", {}) and sym in self.prices:
            return True
        got = self._stocks([sym])
        price = [x for x in self.toss.get("/api/v1/prices", symbols=sym) if x["symbol"] == sym] if sym in got else []
        if not price:
            return False
        self.c.put("info", {**self.c.get("info", {}), sym: got[sym]}, self.c.at("info"))
        self._get_candle(sym, got[sym]["market"])
        self.prices = {**self.prices, sym: {"price": price[0]["lastPrice"], "ts": price[0]["timestamp"]}}
        return True

    def reports_error(self):
        """재무를 받지 못한 기업 수와 대표 오류."""
        bad = [r["error"] for s in self.symbols() if (r := self.c.get("report-" + s) or {}).get("error")]
        return (len(bad), bad[0]) if bad else None


class TossHoldings:
    """본인 토스 계좌의 보유 종목. 보기만 하며 주문은 할 수 없다."""
    name = "토스 계좌 (조회만)"

    def __init__(self, toss, cache, clock=lambda: datetime.now(UTC)):
        self.toss, self.c, self.clock, self.seq = toss, cache, clock, None
        self.error, self.tried = None, 0

    def refresh(self):
        """보유 종목을 새로 받는다. 바뀌었으면 True. 실패하면 이전 자료를 그대로 둔다."""
        self.tried = self.clock().timestamp()
        try:
            if self.seq is None:
                mine = [a["accountSeq"] for a in self.toss.accounts() if a["accountType"] == "BROKERAGE"]
                if len(mine) != 1:
                    raise TossError("종합매매 계좌가 없습니다" if not mine else "종합매매 계좌가 여러 개라 어느 계좌를 볼지 정할 수 없습니다")
                self.seq = mine[0]
            got = {h["symbol"]: [h["qty"], h["avg_price"]] for h in self.toss.holdings(self.seq) if D(h["qty"]) > 0}
            [D(v) for h in got.values() for v in h]
        except (KeyError, TypeError, ArithmeticError):
            self.error = "토스 계좌 자료의 형식이 예상과 다릅니다"
            raise TossError(self.error) from None
        except TossError as x:
            self.error = str(x)
            raise
        changed, self.error = got != self.c.get("holdings"), None
        self.c.put("holdings", got, self.tried)
        return changed

    def holdings(self):
        """한 번도 받지 못했으면 None. 빈 계좌({})와 구분한다."""
        got = self.c.get("holdings")
        return None if got is None else {s: {"qty": D(q), "avg": D(a)} for s, (q, a) in got.items()}

    def scenario(self):
        return "normal"

    def split(self, *a):
        pass  # 토스가 이미 반영한 수량을 준다

    def place(self, *a, **k):
        raise RuntimeError("실제 주문 기능은 없습니다")

    find = poll = cancel = place
