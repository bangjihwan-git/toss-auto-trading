"""예시 데이터. 모든 회사·뉴스·숫자는 지어낸 것이며 실제 종목이 아니다."""
import random
from datetime import date, timedelta
from decimal import Decimal as D

FX = D("1400")
START = date(2026, 1, 5)
# 종목, 이름, 시장, 시작가, 52주고가, 하루 평균 변화율, 재무 지표
_F = ("rev_growth", "eps_growth", "q_eps_growth", "roe_avg", "roe_min", "debt_ratio", "per", "psr",
      "roic", "earnings_yield", "volume_ratio")
_C = [
    ("KR-A", "예시반도체", "KR", 18200, 19500, .003, (28, 34, 41, 19, 12, 45, 17, 3.1, 24, 7.5, 1.6)),
    ("KR-B", "예시식품", "KR", 9400, 11000, .001, (6, 8, 7, 17, 14, 38, 11, .8, 22, 11, .9)),
    ("KR-C", "예시로봇", "KR", 31500, 36000, .002, (44, None, None, -6, -14, 95, -30, 14, -4, -3, 2.1)),
    ("KR-D", "예시건설", "KR", 5200, 9800, -.003, (-9, -31, -40, 6, 1, 210, 9, .3, 5, 9, .7)),
    ("KR-E", "예시제약", "KR", 62000, 70000, .001, (12, 18, 22, 14, 9, 30, 24, 4, 15, 5, 1.1)),
    ("US-A", "Sample Cloud", "US", 212.4, 225, .003, (31, 38, 45, 26, 18, 40, 33, 9.2, 28, 4, 1.4)),
    ("US-B", "Sample Tools", "US", 88.1, 99, .001, (9, 16, 14, 24, 19, 55, 15, 1.9, 27, 9, 1.0)),
    ("US-C", "Sample Energy", "US", 41.7, 60, -.001, (-4, -12, -8, 11, 4, 120, 8, .7, 12, 13, .8)),
    ("US-D", "Sample AI Chips", "US", 540, 560, .004, (62, 71, 80, 35, 20, 25, 48, 21, 41, 2.5, 1.9)),
]
_N = {
    "KR-A": [("차세대 메모리 공급 계약 체결", 1), ("반도체 설비 투자 확대 발표", .5)],
    "KR-C": [("물류 로봇 신제품 공개", 1), ("대규모 유상증자 검토", -1)],
    "KR-D": [("공사 미수금 증가", -1)],
    "US-A": [("기업용 AI 서비스 고객 증가", 1), ("클라우드 요금 경쟁 심화", -.5), ("연간 매출 전망 상향", 1)],
    "US-D": [("AI 칩 수요 증가 전망", 1), ("신규 데이터센터 공급 계약", 1), ("수출 규제 우려", -.5)],
}


class SampleSource:
    name = "예시 데이터"

    def __init__(self, store):
        self.store = store

    def index(self):
        return self.store.get("sample_day", 0)

    def day(self):
        return (START + timedelta(days=self.index())).isoformat()

    def advance(self):
        self.store.set("sample_day", self.index() + 1)

    def shock(self, pct):
        """급락 시험용. 모든 가격을 pct%만큼 낮춘다."""
        self.store.set("sample_shock", self.store.get("sample_shock", 1.0) * (1 - pct / 100))

    def fx(self):
        return FX

    def companies(self):
        out = {}
        for sym, name, market, start, high, drift, vals in _C:
            rnd, mult, peak = random.Random(sym), 1.0, float(high)
            for _ in range(self.index()):
                mult *= 1 + rnd.gauss(drift, .018)
                peak = max(peak, start * mult)
            mult *= self.store.get("sample_shock", 1.0)
            price = D(str(start * mult)).quantize(D(1) if market == "KR" else D("0.01"))
            c = dict(zip(_F, vals))
            for k in ("per", "psr"):  # 가격이 바뀌면 가격 지표도 함께 바뀐다
                c[k] = round(c[k] * mult, 2)
            c["earnings_yield"] = round(c["earnings_yield"] / mult, 2)
            c.update(symbol=sym, name=name, market=market, currency="KRW" if market == "KR" else "USD",
                     price=price, high52=peak,
                     news=[{"title": t, "tone": tone, "date": self.day(), "source": "예시 뉴스",
                            "url": None} for t, tone in _N.get(sym, [])])
            out[sym] = c
        return out
