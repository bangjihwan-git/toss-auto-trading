"""시험용 가짜 토스 서버. 공식 명세 1.2.32의 응답 모양을 따르며 값은 모두 지어낸 것이다."""
import json
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qsl, urlsplit

KST = timezone(timedelta(hours=9))
KR = [f"{i:06d}" for i in range(100, 100 + 35)]
US = [f"U{chr(65 + i // 26)}{chr(65 + i % 26)}" for i in range(35)]


class FakeToss:
    """now를 바꾸면 그 시각의 시세와 휴장일을 돌려준다."""

    def __init__(self, now):
        self.now, self.log, self.fail, self.split, self.price, self.quiet = now, [], set(), {}, {}, set()
        self.holidays, self.holdings, self.accounts = set(), [], [{"accountNo": "000-SECRET-1", "accountSeq": 7, "accountType": "BROKERAGE"}]
        me = self

        class H(BaseHTTPRequestHandler):
            def out(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                me.log.append(("POST", self.path, {}))
                self.out(200, {"access_token": "t", "token_type": "Bearer", "expires_in": 86400})

            def do_GET(self):
                u = urlsplit(self.path)
                q = dict(parse_qsl(u.query))
                me.log.append(("GET", u.path, q))
                if any(u.path.startswith(f) for f in me.fail):
                    return self.out(500, {"error": {"requestId": "r", "code": "internal-error", "message": ""}})
                if u.path == "/api/v1/holdings" and self.headers["X-Tossinvest-Account"] != "7":
                    return self.out(400, {"error": {"requestId": "r", "code": "account-header-required", "message": ""}})
                got = me.answer(u.path, q)
                self.out(200 if got is not None else 404, {"result": got} if got is not None else
                         {"error": {"requestId": "r", "code": "stock-not-found", "message": ""}})

            def log_message(self, *a):
                pass

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()

    def trading(self, d):
        return d.weekday() < 5 and d not in self.holidays

    def base(self, s):
        if s == "SPY":
            return 600.0
        return 10000.0 + 100 * KR.index(s) if s in KR else 50.0 + US.index(s) if s in US else 30.0

    def last(self, s):
        return self.price.get(s, self.base(s) / self.split.get(s, 1))

    def info(self, s):
        if s not in KR and s not in US and s not in ("ETF1", "SPY"):
            return None
        kr = s in KR
        return {"symbol": s, "name": ("한국기업" if kr else "US Company ") + s, "englishName": s, "isinCode": s,
                "market": "KOSPI" if kr else "NASDAQ", "securityType": "ETF" if s in ("ETF1", "SPY") or s == KR[1] else "STOCK" if kr else "FOREIGN_STOCK",
                "isCommonShare": s != KR[2], "status": "ACTIVE", "currency": "KRW" if kr else "USD", "listDate": None, "delistDate": None,
                "sharesOutstanding": "1000000", "leverageFactor": None,
                "koreanMarketDetail": {"liquidationTrading": False, "nxtSupported": True, "krxTradingSuspended": s == KR[3],
                                       "nxtTradingSuspended": None} if kr else None}

    def calendar(self, kr):
        z = KST if kr else timezone(timedelta(hours=-5))
        d = self.now.astimezone(z).date()

        def one(x):
            if not self.trading(x):
                return {"date": str(x), "integrated": None} if kr else {"date": str(x), "dayMarket": None, "preMarket": None,
                                                                        "regularMarket": None, "afterMarket": None}
            a, b = ((9, 0), (15, 30)) if kr else ((9, 30), (16, 0))
            s = {"startTime": datetime(x.year, x.month, x.day, *a, tzinfo=z).astimezone(KST).isoformat(),
                 "endTime": datetime(x.year, x.month, x.day, *b, tzinfo=z).astimezone(KST).isoformat()}
            return {"date": str(x), "integrated": {"preMarket": None, "regularMarket": s, "afterMarket": None}} if kr else \
                {"date": str(x), "dayMarket": None, "preMarket": None, "regularMarket": s, "afterMarket": None}

        def near(step):
            x = d + timedelta(days=step)
            while not self.trading(x):
                x += timedelta(days=step)
            return x
        return {"today": one(d), "previousBusinessDay": one(near(-1)), "nextBusinessDay": one(near(1))}

    def answer(self, path, q):
        syms = q.get("symbols", "").split(",")
        if path == "/api/v1/accounts":
            return self.accounts
        if path == "/api/v1/holdings":
            return {"items": self.holdings}
        if path.startswith("/api/v1/market-calendar/"):
            return self.calendar(path.endswith("KR"))
        if path == "/api/v1/exchange-rate":
            return {"baseCurrency": "USD", "quoteCurrency": "KRW", "rate": "1405", "midRate": "1400", "basisPoint": "36"}
        if path == "/api/v1/rankings":
            return {"rankedAt": None, "rankings": [{"rank": i + 1, "symbol": s} for i, s in enumerate(KR if q["marketCountry"] == "KR" else US)]}
        if path == "/api/v1/stocks":
            return [x for s in syms if (x := self.info(s))]
        if path == "/api/v1/prices":
            ts = (self.now - timedelta(minutes=1)).isoformat()
            return [{"symbol": s, "timestamp": None if s in self.quiet else ts, "lastPrice": f"{self.last(s):.2f}" if s not in KR else str(round(self.last(s))),
                     "currency": "KRW" if s in KR else "USD"} for s in syms if self.info(s)]
        if path == "/api/v1/market-indicators/prices":
            return [{"symbol": s, "timestamp": None, "lastPrice": "2700.5"} for s in syms]
        if path == "/api/v1/sectors":
            return {"sectors": [{"sectorId": "1", "name": "기술", "depth": 0, "parentSectorId": None},
                                {"sectorId": "2", "name": "소비", "depth": 0, "parentSectorId": None},
                                {"sectorId": "10", "name": "세부", "depth": 1, "parentSectorId": "1"}]}
        if path.startswith("/api/v1/sectors/"):
            n = int(path.split("/")[4]) - 1
            fx = 1 if q["marketCountry"] == "KR" else 1400
            return {"stocks": [{"symbol": s, "name": s, "volume": None, "tradingAmount": None, "currency": "KRW",
                                "marketCapitalization": str(self.base(s) * 1_000_000 * fx)}
                               for i, s in enumerate(KR if fx == 1 else US) if i % 2 == n]}
        if path == "/api/v1/candles":
            s, z = q["symbol"], KST if q["symbol"] in KR else timezone(timedelta(hours=-5))
            if not self.info(s):
                return None
            d, out = self.now.astimezone(z).date(), []
            if "before" in q:
                d = datetime.fromisoformat(q["before"]).date()
            while len(out) < int(q["count"]):
                if self.trading(d):
                    p = self.base(s) / self.split.get(s, 1)
                    out.append({"timestamp": f"{d}T00:00:00+09:00", "openPrice": str(p), "highPrice": str(p * 1.05), "lowPrice": str(p),
                                "closePrice": str(p), "volume": "1000", "currency": "KRW" if s in KR else "USD"})
                d -= timedelta(days=1)
            return {"candles": out, "nextBefore": f"{d}T00:00:00+09:00"}
        return None


class FakeFinance:
    """재무가 좋은 기업과 나쁜 기업이 번갈아 나온다."""

    def corps(self):
        return [(s, "c" + s, s) for s in KR]

    def report(self, corp, today=None, full=False):
        good, cap = int(corp[1:]) % 2 == 0, 10_000_000_000
        return {"metrics": {"rev_growth": 30 if good else -5, "eps_growth": 30 if good else -20, "q_eps_growth": 40 if good else -9,
                            "roe_avg": 20 if good else 3, "roe_min": 15 if good else 1, "debt_ratio": 40 if good else 200},
                "base": {"revenue": cap, "net": cap // 10 if good else -cap // 50, "operating": cap // 8, "debt": cap // 5, "cash": cap // 10, "capital": cap // 4},
                "disclosures": [{"title": "단일판매ㆍ공급계약 체결", "date": f"{today or datetime.now():%Y%m%d}", "url": None}]}


class FakeFacts:
    def tickers(self):
        return {s: i + 2 for i, s in enumerate(US)}

    def report(self, cik):
        out = FakeFinance().report(f"c{cik}")
        out["base"] = {k: v / 1000 * 5 for k, v in out["base"].items()} | {"shares": 1_000_000}
        del out["disclosures"]
        return out
