"""투자법 카드. 공개된 원칙을 규칙으로 옮긴 것이며 실제 인물의 판단을 재현하지 않는다.

기준값은 모두 출발점이며 화면에서 바꿀 수 있다.
"""

# (지표, 이름, 비교, 기준값, 가중치, 단위)
CARDS = {
    "buffett": {"name": "워런 버핏식", "desc": "꾸준히 잘 버는 우량 기업을 비싸지 않은 가격에 오래 보유", "stop_loss": 0, "rules": [
        ("roe_avg", "5년 평균 ROE", ">=", 15, 3, "%"),
        ("roe_min", "5년 최저 ROE", ">=", 10, 2, "%"),
        ("debt_ratio", "부채비율", "<=", 80, 2, "%"),
        ("eps_growth", "연간 이익 성장률", ">=", 5, 1, "%"),
        ("per", "PER", "<=", 20, 2, "배")]},
    "lynch": {"name": "피터 린치식", "desc": "이익 성장 속도에 비해 주가가 싼 기업", "stop_loss": 0, "rules": [
        ("peg", "PEG", "<=", 1, 4, "배"),
        ("eps_growth", "연간 이익 성장률", ">=", 15, 2, "%"),
        ("eps_growth", "과열되지 않은 성장률", "<=", 50, 1, "%"),
        ("debt_ratio", "부채비율", "<=", 80, 2, "%")]},
    "greenblatt": {"name": "조엘 그린블라트식", "desc": "자본을 잘 굴리면서 이익 대비 싼 기업 (원래는 전체 순위 방식이며 여기서는 기준값으로 단순화)", "stop_loss": 0, "rules": [
        ("roic", "투하자본수익률", ">=", 20, 1, "%"),
        ("earnings_yield", "이익수익률", ">=", 8, 1, "%")]},
    "oneil": {"name": "윌리엄 오닐식", "desc": "이익이 급증하고 신고가에 가까우며 거래가 붙는 기업. 매수가보다 8% 내리면 손절", "stop_loss": 8, "rules": [
        ("q_eps_growth", "최근 분기 이익 성장률", ">=", 25, 3, "%"),
        ("eps_growth", "연간 이익 성장률", ">=", 25, 2, "%"),
        ("near_high", "52주 최고가 대비", ">=", 85, 2, "%"),
        ("volume_ratio", "평소 대비 거래량", ">=", 1.2, 1, "배")]},
    "trend": {"name": "뉴스·기술 트렌드", "desc": "긍정적인 기술 뉴스가 늘고 매출도 실제로 성장하는 기업", "stop_loss": 15, "rules": [
        ("news_count", "최근 관련 뉴스", ">=", 2, 1, "건"),
        ("news_tone", "뉴스 긍정도", ">=", 0.3, 2, ""),
        ("rev_growth", "매출 성장률", ">=", 15, 3, "%"),
        ("psr", "PSR", "<=", 10, 2, "배")]},
}


def rule_id(i):
    return f"r{i}"


def defaults():
    return {k: {"enabled": True, "weight": 20, "stop_loss": c["stop_loss"],
                "limits": {rule_id(i): r[3] for i, r in enumerate(c["rules"])}}
            for k, c in CARDS.items()}


def metrics(c):
    """원본 지표에 계산 지표를 더한다. 계산할 수 없으면 None이며 추정하지 않는다."""
    m = dict(c)
    price, high = c.get("price"), c.get("high52")
    m["near_high"] = round(float(price) / float(high) * 100, 1) if price and high else None
    per, g = c.get("per"), c.get("eps_growth")
    m["peg"] = round(per / g, 2) if per and per > 0 and g and g > 0 else None
    news = c.get("news")
    m["news_count"] = len(news) if news is not None else None
    m["news_tone"] = round(sum(n["tone"] for n in news) / len(news), 2) if news else None
    return m


def score(key, company, conf):
    """점수(0~100), 자료 확보율, 항목별 판정을 돌려준다. 자료가 없는 항목은 점수에서 제외한다."""
    m, checks, got, known, total = metrics(company), [], 0, 0, 0
    for i, (field, label, op, _, weight, unit) in enumerate(CARDS[key]["rules"]):
        limit, v = conf["limits"][rule_id(i)], m.get(field)
        ok = None if v is None else (v >= limit if op == ">=" else v <= limit)
        if field == "per" and ok and v <= 0:
            ok = False  # 적자라서 음수인 PER을 싼 것으로 보지 않는다
        total += weight
        if ok is not None:
            known += weight
            got += weight * ok
        checks.append({"id": rule_id(i), "label": label, "value": v, "limit": limit, "op": op,
                       "unit": unit, "ok": ok})
    return {"score": round(got / known * 100) if known else 0,
            "coverage": round(known / total * 100), "checks": checks}
