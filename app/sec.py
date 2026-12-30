"""미국 SEC 공시 자료(EDGAR)에서 미국 기업의 재무를 읽는다. 조회만 한다.

SEC는 자동 프로그램에 연락처를 밝히라고 요구한다. .env의 SEC_CONTACT에 적은 값만 SEC로 보낸다.
"""
import json
import time
import urllib.error
import urllib.request
from datetime import date

from .dart import growth
from .openrouter import NoRedirect, load_env

TICKERS = "https://www.sec.gov/files/company_tickers.json"
FACTS = "https://data.sec.gov/api/xbrl/companyfacts/CIK{:010d}.json"
TAGS = {  # 앞에 있는 이름부터 쓰고, 없는 기간만 뒤의 이름으로 채운다
    "revenue": ("Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet"),
    "operating": ("OperatingIncomeLoss",), "net": ("NetIncomeLoss", "ProfitLoss"),
    "eps": ("EarningsPerShareDiluted",), "shares": ("WeightedAverageNumberOfDilutedSharesOutstanding",),
    "equity": ("StockholdersEquity", "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"),
    "debt": ("Liabilities",), "assets": ("Assets",), "current_assets": ("AssetsCurrent",),
    "current_debt": ("LiabilitiesCurrent",), "plant": ("PropertyPlantAndEquipmentNet",),
    "cash": ("CashAndCashEquivalentsAtCarryingValue",)}
MOMENT = ("equity", "debt", "assets", "current_assets", "current_debt", "plant", "cash")  # 기간이 아니라 시점 값


class SecError(Exception):
    """화면에 보여줄 수 있는 오류."""


def _series(facts, key, lo, hi):
    """{기간 끝: 값}. 같은 기간을 고쳐서 다시 냈으면 나중에 낸 값을 쓴다."""
    out = {}
    for tag in TAGS[key]:
        got = {}
        for rows in (facts.get(tag) or {}).get("units", {}).values():
            for r in sorted(rows, key=lambda r: r.get("filed", "")):
                if key not in MOMENT:
                    if "start" not in r or not lo <= (date.fromisoformat(r["end"]) - date.fromisoformat(r["start"])).days <= hi:
                        continue
                got[r["end"]] = r["val"]
        out = {**got, **out}
    return out


def read_facts(raw):
    """회사 하나의 전체 자료에서 투자법이 쓰는 값만 뽑는다. 달러로 보고하는 기업만 다룬다."""
    facts = (raw.get("facts") or {}).get("us-gaap") or {}
    if "USD" not in (facts.get("Assets") or {}).get("units", {}):
        raise SecError("미국 회계 기준의 달러 자료가 없습니다")
    year = {k: _series(facts, k, 350, 380) for k in TAGS}
    ends = sorted(year["net"], reverse=True)[:5]
    if not ends:
        raise SecError("연간 실적이 없습니다")

    def at(key, i=0):
        return year[key].get(ends[i]) if i < len(ends) else None

    def debt(i=0):
        a, e = at("assets", i), at("equity", i)
        return at("debt", i) if at("debt", i) is not None else a - e if a is not None and e is not None else None

    roe = [at("net", i) / at("equity", i) * 100 if (at("equity", i) or 0) > 0 else None for i in range(len(ends))]
    full = len(roe) == 5 and None not in roe
    quarter = _series(facts, "eps", 80, 100)
    last = max(quarter, default=None)
    before = next((v for d, v in quarter.items() if last and 350 <= (date.fromisoformat(last) - date.fromisoformat(d)).days <= 380), None)
    owed, eq = debt(), at("equity")
    parts = [at(k) for k in ("current_assets", "current_debt", "plant")]
    return {"metrics": {
        "rev_growth": growth(at("revenue"), at("revenue", 1)), "eps_growth": growth(at("eps"), at("eps", 1)),
        "q_eps_growth": growth(quarter.get(last), before),
        "roe_avg": round(sum(roe) / 5, 1) if full else None, "roe_min": round(min(roe), 1) if full else None,
        "debt_ratio": round(owed / eq * 100, 1) if owed is not None and eq and eq > 0 else None},
        "base": {"end": ends[0], "revenue": at("revenue"), "net": at("net"), "operating": at("operating"), "debt": owed,
                 "cash": at("cash"), "shares": at("shares"),
                 "capital": parts[0] - parts[1] + parts[2] if None not in parts else None}}


class Sec:
    def __init__(self, contact, tickers=TICKERS, facts=FACTS, timeout=30):
        self.agent, self.tickers_url, self.facts_url, self.timeout = "personal-research " + contact, tickers, facts, timeout
        self._open = urllib.request.build_opener(NoRedirect).open

    @classmethod
    def from_env(cls, path):
        contact = load_env(path, "SEC_").get("SEC_CONTACT")
        if not contact:
            return None
        if "@" not in contact or not contact.isascii() or not contact.isprintable():
            raise ValueError("SEC_CONTACT에는 이메일 주소를 넣으세요")
        return cls(contact)

    def _get(self, url):
        start, out = time.monotonic(), b""
        try:
            with self._open(urllib.request.Request(url, headers={"User-Agent": self.agent}), timeout=self.timeout) as r:
                while part := r.read1(65536):
                    out += part
                    if len(out) > 60_000_000 or time.monotonic() - start > self.timeout * 2:
                        raise OSError
            got = json.loads(out)
        except urllib.error.HTTPError as e:
            code = e.code
            e.close()
            raise SecError(f"SEC 오류 (코드 {code})") from None
        except (OSError, ValueError):
            raise SecError("SEC에 연결하지 못했거나 답이 늦습니다") from None
        if not isinstance(got, dict):
            raise SecError("SEC 답의 형식이 맞지 않습니다")
        return got

    def tickers(self):
        try:
            return {str(x["ticker"]).upper().replace("-", "."): int(x["cik_str"]) for x in self._get(self.tickers_url).values()}
        except (KeyError, TypeError, ValueError):
            raise SecError("SEC 회사 목록의 형식이 맞지 않습니다") from None

    def report(self, cik):
        try:
            return read_facts(self._get(self.facts_url.format(cik)))
        except (KeyError, TypeError, ValueError, AttributeError):
            raise SecError("SEC 재무 자료의 형식이 맞지 않습니다") from None
