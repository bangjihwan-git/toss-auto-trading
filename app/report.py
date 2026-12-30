"""기간별 보고서. 추가 입금은 수익으로 세지 않는다(시간가중 수익률)."""
import json
from datetime import date, timedelta
from decimal import Decimal as D

PERIODS = ((7, "1주"), (30, "1개월"), (365, "1년"))


def build(store, days, names):
    rows = store.rows("SELECT e.*, d.kr, d.us, d.strategies FROM equity e LEFT JOIN daily d ON d.day=e.day ORDER BY e.day")
    rows = [r for r in rows if D(r["principal"]) > 0]
    if not rows:
        return None
    end = date.fromisoformat(rows[-1]["day"])
    since = (end - timedelta(days=days)).isoformat()
    before = [r for r in rows if r["day"] <= since]
    used = rows[len(before) - 1:] if before else rows
    level = peak = float(D(used[0]["equity"]) / D(used[0]["principal"])) if not before else 1.0
    peak = max(1.0, peak)
    drop = 1 - level / peak
    for a, b in zip(used, used[1:]):
        prev = D(a["equity"])
        level *= float((D(b["equity"]) - (D(b["principal"]) - D(a["principal"]))) / prev) if prev else 1
        peak = max(peak, level)
        drop = max(drop, 1 - level / peak)

    def index(k):
        a, b = used[0][k], used[-1][k]
        return round((b / a - 1) * 100, 2) if a and b else None

    first = {} if not before else json.loads(used[0]["strategies"] or "{}")
    last = json.loads(used[-1]["strategies"] or "{}")
    op = ">" if before else ">="
    trades = store.rows(f"SELECT side,cost_krw FROM trades WHERE day{op}?", used[0]["day"])
    covered = (end - date.fromisoformat(used[0]["day"])).days
    return {"days": days, "covered": covered, "complete": bool(before), "return_pct": round((level - 1) * 100, 2),
            "kr": index("kr"), "us": index("us"), "max_drop": round(drop * 100, 2),
            "buys": sum(t["side"] == "BUY" for t in trades), "sells": sum(t["side"] == "SELL" for t in trades),
            "cost": f"{sum((D(t['cost_krw']) for t in trades), D(0)):.0f}",
            "strategies": [{"name": names[k], "pnl": f"{D(v) - D(first.get(k, '0')):.0f}"} for k, v in last.items()]}


def review(store, companies, today):
    """추가매수·유지·매도 판단이 지금 가격으로 보면 어땠는지."""
    out = []
    for d in store.rows("SELECT * FROM decisions ORDER BY id DESC LIMIT 30"):
        c = companies.get(d["symbol"])
        if not c:
            continue
        change = float(c["price"] / D(d["price"]) - 1) * 100
        wait = (date.fromisoformat(today) - date.fromisoformat(d["day"])).days
        up_is_good = d["choice"] in ("add", "hold", "approve-buy", "reject-sell")
        result = ("아직 이릅니다" if wait < 7 else "뚜렷하지 않음" if abs(change) < 2 else
                  "지금까지는 좋은 판단" if (change > 0) == up_is_good else "지금까지는 아쉬운 판단")
        out.append({**d, "change": f"{change:.1f}", "wait": wait, "result": result})
    return out
