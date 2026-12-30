"""보유 종목 평가. 주문을 내지 않고 의견과 찬반 근거만 만든다."""
from . import strategies as S

MIN_COVERAGE = 70


def evaluate(c, conf, buy_score, sell_score, bought=None):
    m = S.metrics(c)
    views = []
    for k, card in S.CARDS.items():
        r = S.score(k, c, conf[k])
        if r["coverage"] < MIN_COVERAGE:
            view = "자료 부족"
        else:
            view = "긍정" if r["score"] >= buy_score else "부정" if r["score"] < sell_score else "중립"
        views.append({"key": k, "name": card["name"], "view": view, **r})

    pros, cons, missing = [], [], []

    def judge(field, label, good, bad, unit="%"):
        v = m.get(field)
        if v is None:
            missing.append(label)
        elif good(v):
            pros.append(f"{label} {v:g}{unit}")
        elif bad(v):
            cons.append(f"{label} {v:g}{unit}")

    judge("rev_growth", "매출 성장률", lambda v: v >= 10, lambda v: v < 0)
    judge("eps_growth", "이익 성장률", lambda v: v >= 10, lambda v: v < 0)
    judge("roe_avg", "5년 평균 ROE", lambda v: v >= 15, lambda v: v < 8)
    judge("debt_ratio", "부채비율", lambda v: v <= 80, lambda v: v > 150)
    if m.get("per") is not None and m["per"] <= 0:
        cons.append("적자 상태")
    else:
        judge("per", "PER", lambda v: v <= 15, lambda v: v > 40, "배")
    if c.get("next_earnings"):
        links_note = f"다음 실적 발표 {c['next_earnings']}"
    else:
        links_note = None
    judge("near_high", "52주 최고가 대비 가격", lambda v: False, lambda v: v < 70)
    links = []
    for n in c.get("news") or []:
        links.append({k: n[k] for k in ("title", "date", "source", "url")})
        if n["tone"]:
            (pros if n["tone"] > 0 else cons).append(f"뉴스: {n['title']} ({n['source']}, {n['date']})")
    if c.get("news") is None:
        missing.append("최근 뉴스")

    thesis = None
    if bought:
        before = {x["id"]: x for x in bought.get("checks", [])}
        after = {x["id"]: x for x in S.score(bought["strategy"], c, conf[bought["strategy"]])["checks"]}
        kept = [x["label"] for i, x in before.items() if x["ok"] and after[i]["ok"]]
        broken = [f"{x['label']}: {x['value']} → {after[i]['value']}" for i, x in before.items()
                  if x["ok"] and after[i]["ok"] is False]
        unknown = [x["label"] for i, x in before.items() if x["ok"] and after[i]["ok"] is None]
        thesis = {"valid": len(broken) < max(1, (len(kept) + len(broken) + len(unknown)) / 2),
                  "kept": kept, "broken": broken, "unknown": unknown}
        cons += [f"처음 산 이유가 깨짐 - {b}" for b in broken]

    usable = [v for v in views if v["view"] != "자료 부족"]
    good = sum(v["view"] == "긍정" for v in usable)
    bad = sum(v["view"] == "부정" for v in usable)
    shrinking = (m.get("rev_growth") or 0) < 0 and (m.get("eps_growth") or 0) < 0
    if len(usable) < 3:
        opinion, why = "판단 보류", "투자법 3개 이상을 적용할 자료가 부족합니다"
    elif shrinking or (thesis and not thesis["valid"]) or bad * 2 > len(usable):
        opinion = "매도 검토"
        why = ("매출과 이익이 함께 줄고 있습니다" if shrinking else
               "처음 산 이유의 절반 이상이 깨졌습니다" if thesis and not thesis["valid"] else
               f"투자법 {len(usable)}개 중 {bad}개가 부정적입니다")
    elif good >= 2 and not bad:
        opinion, why = "추가매수 검토", f"투자법 {len(usable)}개 중 {good}개가 긍정적이고 부정은 없습니다"
    else:
        opinion, why = "보유", f"긍정 {good}개, 부정 {bad}개로 의견이 갈리거나 뚜렷하지 않습니다"
    return {"symbol": c["symbol"], "name": c["name"], "opinion": opinion, "why": why, "views": views,
            "pros": pros or ["뚜렷한 긍정 근거를 찾지 못했습니다"],
            "cons": cons or ["수치에서 뚜렷한 부정 근거를 찾지 못했습니다. 위험이 없다는 뜻은 아닙니다"],
            "missing": missing, "note": links_note, "links": links, "thesis": thesis}
