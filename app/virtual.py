"""가상 연결. 토스·DART·SEC·뉴스·AI·알림 자리를 대신한다. 외부로 아무것도 보내지 않는다.

모든 회사·뉴스·숫자는 지어낸 것이다. 실제 연결을 만들 때는 같은 메서드를 가진 클래스로 바꾼다.
"""
import random
from datetime import date, timedelta
from decimal import ROUND_DOWN, Decimal as D

START = date(2026, 1, 5)  # 월요일
FX = D("1400")
_F = ("rev_growth", "eps_growth", "q_eps_growth", "roe_avg", "roe_min", "debt_ratio", "per", "psr",
      "roic", "earnings_yield", "volume_ratio")
_C = [  # 종목, 이름, 시장, 업종, 시작가, 52주고가, 하루 평균 변화율, 재무 지표
    ("KR-A", "예시반도체", "KR", "반도체", 18200, 19500, .003, (28, 34, 41, 19, 12, 45, 17, 3.1, 24, 7.5, 1.6)),
    ("KR-B", "예시식품", "KR", "식품", 9400, 11000, .001, (6, 8, 7, 17, 14, 38, 11, .8, 22, 11, .9)),
    ("KR-C", "예시로봇", "KR", "로봇", 31500, 36000, .002, (44, None, None, -6, -14, 95, -30, 14, -4, -3, 2.1)),
    ("KR-D", "예시건설", "KR", "건설", 5200, 9800, -.003, (-9, -31, -40, 6, 1, 210, 9, .3, 5, 9, .7)),
    ("KR-E", "예시제약", "KR", "제약", 62000, 70000, .001, (12, 18, 22, 14, 9, 30, 24, 4, 15, 5, 1.1)),
    ("US-A", "Sample Cloud", "US", "소프트웨어", 212.4, 225, .003, (31, 38, 45, 26, 18, 40, 33, 9.2, 28, 4, 1.4)),
    ("US-B", "Sample Tools", "US", "산업재", 88.1, 99, .001, (9, 16, 14, 24, 19, 55, 15, 1.9, 27, 9, 1.0)),
    ("US-C", "Sample Energy", "US", "에너지", 41.7, 60, -.001, (-4, -12, -8, 11, 4, 120, 8, .7, 12, 13, .8)),
    ("US-D", "Sample AI Chips", "US", "반도체", 540, 560, .004, (62, 71, 80, 35, 20, 25, 48, 21, 41, 2.5, 1.9)),
]
_NEWS = {  # 처음 두 건은 시작 전 기사, 나머지는 날짜가 지나며 나온다
    "KR-A": ["차세대 메모리 공급 계약 체결", "반도체 설비 투자 확대", "메모리 가격 하락 우려"],
    "KR-B": ["간편식 수출 증가", "원재료 가격 부담 지속"],
    "KR-C": ["물류 로봇 신제품 공개", "대규모 유상증자 검토", "로봇 공급 계약 체결"],
    "KR-D": ["공사 미수금 증가", "신규 수주 감소"],
    "KR-E": ["신약 임상 결과 긍정적", "연구개발 투자 확대"],
    "US-A": ["기업용 AI 서비스 고객 증가", "연간 매출 전망 상향", "클라우드 요금 경쟁 심화"],
    "US-B": ["공장 자동화 수주 증가", "북미 설비 투자 확대"],
    "US-C": ["원유 가격 하락 우려", "정제 마진 감소"],
    "US-D": ["AI 칩 수요 증가 전망", "데이터센터 공급 계약 체결", "수출 규제 우려"],
}


class SourceError(Exception):
    """시세나 재무 자료를 받지 못했다."""


class BrokerTimeout(Exception):
    """주문 응답을 받지 못했다. 주문이 들어갔는지 알 수 없다."""


def _walk(seed, drift, vol, n):
    rnd, x, peak = random.Random(seed), 1.0, 1.0
    for _ in range(n):
        x *= 1 + rnd.gauss(drift, vol)
        peak = max(peak, x)
    return x, peak


class VirtualSource:
    name = "가상 데이터"
    live = False

    def __init__(self, store):
        self.s = store

    def index(self):
        return self.s.get("sample_day", 0)

    def day_at(self, i):
        weeks, rest = divmod(i, 5)
        return (START + timedelta(days=weeks * 7 + rest)).isoformat()

    def day(self):
        return self.day_at(self.index())

    def ready(self):
        return True

    def open_markets(self):
        return "KR", "US"

    def advance(self):
        self.s.set("sample_day", self.index() + 1)

    def closed(self, market, d):
        """휴장일 여부. 실제 연결에서는 토스 장 운영 정보로 바꾼다."""
        return d.weekday() >= 5 or (d.month, d.day) in ((1, 1), (12, 25))

    def fx(self):
        return FX

    def shock(self, pct):
        self.s.set("sample_shock", self.s.get("sample_shock", 1.0) * (1 - pct / 100))

    def outage(self, on):
        self.s.set("v_outage", on)

    def add_action(self, kind, symbol, value):
        self.s.set("v_actions", self.s.get("v_actions", []) +
                   [{"day": self.day(), "kind": kind, "symbol": symbol, "value": str(value),
                     "n": len(self.s.get("v_actions", []))}])

    def actions(self):
        return self.s.get("v_actions", [])

    def benchmark(self):
        shock = self.s.get("sample_shock", 1.0)
        return {m: round(100 * _walk(m + "-index", .0004, .009, self.index())[0] * shock, 3) for m in ("KR", "US")}

    def _articles(self, sym):
        out, i = [], self.index()
        for t in range(max(-2, i - 20), i + 1):
            pool = _NEWS[sym]
            if t < 0:
                title = pool[t + 2]
            elif t and random.Random(f"{sym}{t}").random() < .1:
                title = random.Random(f"{t}{sym}").choice(pool)
            else:
                continue
            out.append({"id": f"{sym}:{t}", "title": title, "source": "예시 뉴스", "url": None,
                        "date": self.day_at(t) if t >= 0 else (START + timedelta(days=t)).isoformat()})
        return out

    def companies(self):
        if self.s.get("v_outage", False):
            raise SourceError("시세 서버에 연결하지 못했습니다 (가상 장애)")
        out, n = {}, self.index()
        for pos, (sym, name, market, sector, start, high, drift, vals) in enumerate(_C):
            mult, peak = _walk(sym, drift, .018, n)
            mult *= self.s.get("sample_shock", 1.0)
            ratio = 1.0
            for a in self.actions():
                if a["symbol"] == sym and a["kind"] == "split":
                    ratio *= float(a["value"])
            price = D(str(start * mult / ratio)).quantize(D(1) if market == "KR" else D("0.01"))
            c = dict(zip(_F, vals))
            for k in ("per", "psr"):
                c[k] = round(c[k] * mult, 2)
            c["earnings_yield"] = round(c["earnings_yield"] / mult, 2)
            next_e = n + (pos * 7 + 4 - n) % 63
            c.update(symbol=sym, name=name, market=market, sector=sector, price=price,
                     currency="KRW" if market == "KR" else "USD",
                     high52=max(float(high), start * peak) / ratio,
                     next_earnings=self.day_at(next_e), articles=self._articles(sym))
            out[sym] = c
        return out


class VirtualAnalyzer:
    """낱말로 분위기와 주제를 정한다. AI를 연결하지 않았거나 실패했을 때 쓴다."""
    name = "낱말 규칙"
    GOOD = ("증가", "체결", "상향", "긍정", "확대", "공개")
    BAD = ("우려", "감소", "유상증자", "미수금", "심화", "하락", "부담")
    THEMES = {"AI": ("AI", "데이터센터", "클라우드"), "반도체": ("메모리", "반도체", "칩"),
              "로봇·자동화": ("로봇", "자동화"), "바이오": ("신약", "임상"), "에너지": ("원유", "정제")}

    def analyze(self, title):
        bad = any(w in title for w in self.BAD)
        good = any(w in title for w in self.GOOD) and not any(w in title for w in ("미수금", "유상증자"))
        themes = [t for t, words in self.THEMES.items() if any(w in title for w in words)]
        return {"tone": -1 if bad else 1 if good else 0, "themes": themes}


class VirtualBroker:
    """토스 주문·잔고 자리. 같은 client_id는 한 번만 접수하고, 잔고는 종목별로 합쳐서 보여준다."""
    name = "가상 토스 계좌"
    DIRECT = [("US-B", D(3), D("95")), ("KR-D", D(10), D(7000))]  # 직접 산 것으로 꾸민 종목

    def __init__(self, store, source):
        self.s, self.src = store, source
        store.db.executescript("""
CREATE TABLE IF NOT EXISTS vb_orders(id INTEGER PRIMARY KEY, client_id TEXT UNIQUE, day TEXT, symbol TEXT,
  side TEXT, qty TEXT, amount TEXT, filled TEXT DEFAULT '0', gross TEXT DEFAULT '0', status TEXT, tries INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS vb_hold(symbol TEXT PRIMARY KEY, qty TEXT, cost TEXT);""")
        if not store.get("vb_seeded", False):
            held = {} if source.live else {s: [q, q * p] for s, q, p in self.DIRECT}
            for (_, sym), p in store.positions().items():  # 이전 버전 기록 이어받기
                h = held.setdefault(sym, [D(0), D(0)])
                h[0] += p["qty"]
                h[1] += p["cost_native"]
            for sym, (q, cost) in held.items():
                self._hold(sym, q, cost)
            store.set("vb_seeded", True)

    def _hold(self, sym, qty, cost):
        self.s.run("INSERT OR REPLACE INTO vb_hold VALUES(?,?,?)", sym, str(qty), str(cost))

    def scenario(self):
        return self.s.get("v_fill", "normal")

    def _row(self, oid):
        r = self.s.rows("SELECT * FROM vb_orders WHERE id=?", oid)[0]
        return {"id": r["id"], "status": r["status"], "filled": D(r["filled"]), "gross": D(r["gross"])}

    def place(self, client_id, symbol, side, qty=None, amount=None):
        old = self.s.rows("SELECT * FROM vb_orders WHERE client_id=?", client_id)
        if old:
            if self.scenario() == "lost":
                raise BrokerTimeout
            return self._row(old[0]["id"])
        mode = self.scenario()
        oid = self.s.run("INSERT INTO vb_orders(client_id,day,symbol,side,qty,amount,status) VALUES(?,?,?,?,?,?,?)",
                         client_id, self.src.day(), symbol, side, str(qty) if qty else None,
                         str(amount) if amount else None, "REJECTED" if mode == "reject" else "PENDING")
        if mode != "reject":
            self._fill(oid, D("0.5") if mode == "partial" else D(1))
        if mode in ("timeout", "lost"):
            raise BrokerTimeout  # 접수는 됐지만 응답이 사라진 상황
        return self._row(oid)

    def find(self, client_id):
        """이 번호로 접수된 주문. 없으면 None. 실제 연결에서는 주문 목록 조회로 바꾼다."""
        if self.scenario() == "lost":
            raise BrokerTimeout
        r = self.s.rows("SELECT id FROM vb_orders WHERE client_id=?", client_id)
        return self._row(r[0]["id"]) if r else None

    def _fill(self, oid, part):
        r = self.s.rows("SELECT * FROM vb_orders WHERE id=?", oid)[0]
        c = self.src.companies()[r["symbol"]]
        price, kr = c["price"], c["currency"] == "KRW"
        filled, gross = D(r["filled"]), D(r["gross"])
        if r["amount"]:
            left = D(r["amount"]) - gross
            g = (left * part).quantize(D("0.01"), ROUND_DOWN)
            q = (g / price).quantize(D("0.000001"), ROUND_DOWN)
        else:
            q = ((D(r["qty"]) - filled) * part).quantize(D(1) if kr else D("0.000001"), ROUND_DOWN)
            g = q * price
        if q > 0:
            h = self.s.rows("SELECT * FROM vb_hold WHERE symbol=?", r["symbol"])
            hq, hc = (D(h[0]["qty"]), D(h[0]["cost"])) if h else (D(0), D(0))
            if r["side"] == "BUY":
                hq, hc = hq + q, hc + g
            else:
                hc = hc * (hq - q) / hq if hq else D(0)
                hq -= q
            self._hold(r["symbol"], hq, hc)
        done = part == 1
        self.s.run("UPDATE vb_orders SET filled=?,gross=?,status=? WHERE id=?", str(filled + q), str(gross + g),
                   "FILLED" if done else "PARTIAL_FILLED", oid)

    def poll(self, oid):
        r = self.s.rows("SELECT * FROM vb_orders WHERE id=?", oid)[0]
        if r["status"] in ("PENDING", "PARTIAL_FILLED"):
            if r["day"] != self.src.day():  # 당일 주문은 장이 끝나면 남은 수량이 취소된다
                self.cancel(oid)
            else:
                self._fill(oid, D(1))
        return self._row(oid)

    def cancel(self, oid):
        self.s.run("UPDATE vb_orders SET status='CANCELED' WHERE id=? AND status IN('PENDING','PARTIAL_FILLED')", oid)
        return self._row(oid)

    def holdings(self):
        return {r["symbol"]: {"qty": D(r["qty"]), "avg": D(r["cost"]) / D(r["qty"])}
                for r in self.s.rows("SELECT * FROM vb_hold") if D(r["qty"]) > 0}

    def split(self, sym, ratio, whole):
        for r in self.s.rows("SELECT * FROM vb_hold WHERE symbol=?", sym):
            q = D(r["qty"]) * ratio
            self._hold(sym, q.quantize(D(1), ROUND_DOWN) if whole else q, r["cost"])

    def sell_outside(self, sym, qty):
        """사용자가 토스 앱에서 직접 판 상황."""
        h = self.holdings()[sym]
        left = max(D(0), h["qty"] - qty)
        self._hold(sym, left, left * h["avg"])


class VirtualNotifier:
    name = "가상 알림함"

    def send(self, title, body):
        """실제 연결에서는 여기서 텔레그램 등으로 보낸다. 지금은 아무 데도 보내지 않는다."""
