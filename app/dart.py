"""DART(금융감독원 전자공시)에서 국내 기업의 재무와 공시 제목을 읽는다. 조회만 한다.

주가는 DART에 없으므로 PER처럼 주가가 필요한 지표는 만들지 않는다.
DART는 인증키를 주소에 넣어 받는다. 그래서 오류와 기록에 요청 주소를 남기지 않는다.
"""
import io
import json
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import date, timedelta
from xml.etree import ElementTree

from .openrouter import NoRedirect, load_env

URL = "https://opendart.fss.or.kr/api/"
VIEW = "https://dart.fss.or.kr/dsaf001/main.do?rcpNo="
EMPTY = "013"
MESSAGES = {"010": "등록되지 않은 DART 인증키입니다", "011": "사용이 중지된 DART 인증키입니다",
            "012": "이 PC의 IP로는 DART에 접근할 수 없습니다", "020": "DART 하루 요청 한도를 넘었습니다",
            "800": "DART가 점검 중입니다", "901": "DART 계정의 보유기간이 끝나 인증키를 쓸 수 없습니다"}
# 항목: (재무제표 구분, 표준 계정, 표준 계정이 없을 때 찾을 이름)
ACCOUNTS = {
    "revenue": (("IS", "CIS"), "ifrs-full_Revenue", ("매출액", "수익(매출액)", "영업수익")),
    "operating": (("IS", "CIS"), "dart_OperatingIncomeLoss", ("영업이익", "영업이익(손실)")),
    "net": (("IS", "CIS"), "ifrs-full_ProfitLoss", ("당기순이익", "당기순이익(손실)")),
    "equity": (("BS",), "ifrs-full_Equity", ("자본총계",)),
    "debt": (("BS",), "ifrs-full_Liabilities", ("부채총계",)),
}


# 실제 시세와 함께 쓸 때만 필요한 항목. 투하자본과 기업가치를 계산한다
EXTRA = {"current_assets": (("BS",), "ifrs-full_CurrentAssets", ("유동자산",)),
         "current_debt": (("BS",), "ifrs-full_CurrentLiabilities", ("유동부채",)),
         "plant": (("BS",), "ifrs-full_PropertyPlantAndEquipment", ("유형자산",)),
         "cash": (("BS",), "ifrs-full_CashAndCashEquivalents", ("현금및현금성자산",))}


class DartError(Exception):
    """화면에 보여줄 수 있는 오류. 인증키나 요청 주소를 담지 않는다."""


def amount(v):
    try:
        return int(str(v).replace(",", "").strip())
    except ValueError:
        return None


def read_accounts(rows, table=ACCOUNTS, keys=("thstrm_amount", "frmtrm_amount", "bfefrmtrm_amount")):
    """사업보고서 한 건에서 {항목: [당기, 전기, 전전기]}를 뽑는다. 없는 값은 None."""
    out = {}
    for field, (divs, account, names) in table.items():
        mine = [r for r in rows if r.get("sj_div") in divs]
        hits = [r for r in mine if str(r.get("account_id", "")).replace("ifrs_", "ifrs-full_") == account]
        hits = hits or [r for r in mine if str(r.get("account_nm", "")).replace(" ", "") in names]
        r = hits[0] if hits else {}
        out[field] = [amount(r.get(k)) for k in keys]
    return out


def growth(new, old):
    """작년이 적자이거나 자료가 없으면 성장률을 만들지 않는다."""
    return round((new / old - 1) * 100, 1) if new is not None and old and old > 0 else None


def measure(years):
    """최근 연도부터 나열한 실적으로 투자법이 쓰는 지표를 계산한다."""
    a, b = years[0], years[1]
    roe = [y["net"] / y["equity"] * 100 if y["net"] is not None and y["equity"] and y["equity"] > 0 else None
           for y in years[:5]]
    full = len(roe) == 5 and None not in roe
    return {"rev_growth": growth(a["revenue"], b["revenue"]), "eps_growth": growth(a["net"], b["net"]),
            "roe_avg": round(sum(roe) / 5, 1) if full else None, "roe_min": round(min(roe), 1) if full else None,
            "debt_ratio": round(a["debt"] / a["equity"] * 100, 1)
            if a["debt"] is not None and a["equity"] and a["equity"] > 0 else None}


class Dart:
    def __init__(self, key, url=URL, timeout=20):
        self._key, self.url, self.timeout = key, url, timeout
        self._open = urllib.request.build_opener(NoRedirect).open

    @classmethod
    def from_env(cls, path):
        key = load_env(path, "DART_").get("DART_API_KEY")
        if not key:
            return None
        if len(key) != 40 or not (key.isascii() and key.isalnum()):
            raise ValueError("DART_API_KEY는 영문과 숫자 40자리여야 합니다")
        return cls(key)

    def _get(self, path, limit=20_000_000, **params):
        start, out = time.monotonic(), b""
        try:
            with self._open(self.url + path + "?" + urllib.parse.urlencode({**params, "crtfc_key": self._key}),
                            timeout=self.timeout) as r:
                while part := r.read1(65536):
                    out += part
                    if len(out) > limit or time.monotonic() - start > self.timeout * 2:
                        raise OSError
        except urllib.error.HTTPError as e:
            code = e.code
            e.close()
            raise DartError(f"DART 오류 (코드 {code})") from None
        except (OSError, ValueError):
            raise DartError("DART에 연결하지 못했거나 답이 늦습니다") from None
        return out

    @staticmethod
    def _fail(status):
        status = str(status)[:10]
        return DartError(MESSAGES.get(status, f"DART가 요청을 처리하지 못했습니다 (코드 {status})"))

    def _list(self, path, **params):
        try:
            got = json.loads(self._get(path, **params))
            status, rows = got.get("status"), got.get("list", [])
        except (ValueError, AttributeError):
            raise DartError("DART 답의 형식이 맞지 않습니다") from None
        if status == EMPTY:
            return []
        if status != "000":
            raise self._fail(status)
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise DartError("DART 답의 형식이 맞지 않습니다")
        return rows

    def corps(self):
        """상장사의 [(종목코드, 고유번호, 이름)]."""
        raw = self._get("corpCode.xml")
        try:
            if not zipfile.is_zipfile(io.BytesIO(raw)):  # 오류일 때는 압축 파일 대신 XML이 온다
                raise self._fail(ElementTree.fromstring(raw).findtext("status"))
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                info = z.infolist()[0]
                if info.file_size > 200_000_000:
                    raise DartError("DART 회사 목록이 너무 큽니다")
                root = ElementTree.fromstring(z.read(info))
        except (ElementTree.ParseError, zipfile.BadZipFile, IndexError):
            raise DartError("DART 회사 목록의 형식이 맞지 않습니다") from None
        out = [tuple((x.findtext(k) or "").strip() for k in ("stock_code", "corp_code", "corp_name"))
               for x in root.iter("list")]
        out = [x for x in out if all(x)]
        if not out:
            raise DartError("DART 회사 목록이 비어 있습니다")
        return out

    def _annual(self, corp, year, basis, code="11011"):
        return self._list("fnlttSinglAcntAll.json", corp_code=corp, bsns_year=year, reprt_code=code, fs_div=basis)

    def _quarter(self, corp, today, basis):
        """가장 최근 분기보고서의 3개월 순이익이 1년 전 같은 분기보다 얼마나 늘었는지."""
        y, md = today.year, (today.month, today.day)
        for year, code, since in ((y, "11014", (11, 1)), (y, "11012", (8, 1)), (y, "11013", (5, 1)), (y - 1, "11014", (0, 0))):
            rows = self._annual(corp, year, basis, code) if md >= since else []
            if rows:
                return growth(*read_accounts(rows, {"net": ACCOUNTS["net"]}, ("thstrm_amount", "frmtrm_q_amount"))["net"])
        return None

    def report(self, corp, today=None, full=False):
        """최근 사업보고서 기준 재무와 90일 공시. 연결재무제표가 없으면 개별재무제표를 쓴다."""
        today = today or date.today()
        rows = []
        for year in (today.year - 1, today.year - 2):  # 3월까지는 지난해 보고서가 아직 없을 수 있다
            for basis in ("CFS", "OFS"):
                rows = self._annual(corp, year, basis)
                if rows:
                    break
            if rows:
                break
        years = []
        if rows:
            for first, part in ((year, rows), (year - 3, self._annual(corp, year - 3, basis))):
                got = read_accounts(part)
                years += [{"year": first - i, **{k: v[i] for k, v in got.items()}} for i in range(3)]
        found = self._list("list.json", corp_code=corp, bgn_de=f"{today - timedelta(days=90):%Y%m%d}",
                           end_de=f"{today:%Y%m%d}", last_reprt_at="Y", page_count=100)
        more = {}
        if full and rows and (rows[0].get("currency") or "KRW") == "KRW":
            x = {k: v[0] for k, v in read_accounts(rows, EXTRA).items()}
            parts = [x["current_assets"], x["current_debt"], x["plant"]]
            more = {"base": {**{k: years[0][k] for k in ("revenue", "operating", "net", "debt")}, "cash": x["cash"],
                             "capital": parts[0] - parts[1] + parts[2] if None not in parts else None}}
        quarter = {"q_eps_growth": self._quarter(corp, today, basis)} if full and rows else {}
        return {**more, "basis": {"CFS": "연결", "OFS": "개별"}[basis] if rows else None,
                "currency": rows[0].get("currency") or "KRW" if rows else None,
                "years": years[:5], "metrics": {**measure(years), **quarter} if rows else {},
                "disclosures": [{"title": " ".join(str(x.get("report_nm", "")).split())[:200],
                                 "date": str(x.get("rcept_dt", ""))[:8],
                                 "url": VIEW + str(x["rcept_no"]) if str(x.get("rcept_no", "")).isdigit() else None}
                                for x in found[:15] if x.get("report_nm")]}
