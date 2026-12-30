"""자동 실행. 윈도우에 시간대 자료가 없어도 되도록 미국 서머타임을 직접 계산한다."""
import threading
import time
from datetime import date, datetime, time as T, timedelta, timezone

KST = timezone(timedelta(hours=9))
NAMES = {"KR": "국내", "US": "미국"}


def us_zone(d):
    """3월 둘째 일요일부터 11월 첫째 일요일 전날까지 서머타임."""
    def sunday(month, nth):
        first = date(d.year, month, 1)
        return first + timedelta(days=(6 - first.weekday()) % 7 + 7 * (nth - 1))
    return timezone(timedelta(hours=-4 if sunday(3, 2) <= d < sunday(11, 1) else -5))


def window(market, d):
    """개장 30분 뒤부터 마감 1시간 전까지. 미국 소수점 주문은 마감 1시간 전까지만 받는다."""
    if market == "KR":
        return datetime.combine(d, T(9, 30), KST), datetime.combine(d, T(14, 30), KST)
    z = us_zone(d)
    return datetime.combine(d, T(10), z), datetime.combine(d, T(15), z)


def local_day(market, now):
    return now.astimezone(KST).date() if market == "KR" else (now + timedelta(hours=-5)).astimezone(timezone.utc).date()


def due(now, last, closed):
    out = []
    for m in ("KR", "US"):
        d = local_day(m, now)
        start, end = window(m, d)
        if start <= now <= end and not closed(m, d) and last.get(m) != d.isoformat():
            out.append((m, d))
    return out


def next_run(market, now, last, closed):
    d = local_day(market, now)
    for i in range(15):
        x = d + timedelta(days=i)
        start, end = window(market, x)
        if now <= end and not closed(market, x) and last.get(market) != x.isoformat():
            return max(start, now).astimezone(KST).strftime("%m-%d %H:%M")
    return None


class Scheduler(threading.Thread):
    """off: 꺼짐, demo: 10초마다 가상 하루, schedule: 실제 장 시간에 맞춰 하루 한 번씩."""
    DEMO_SECONDS = 10

    def __init__(self, engine):
        super().__init__(daemon=True)
        self.e, self.retry, self.demo_at, self.beat = engine, 0, 0, 0
        self.quit = threading.Event()

    def note(self, fn):
        """오류를 기록하다가 또 오류가 나도 자동 실행이 끝나지 않게 한다. 기록이 안 되면 화면이 멈춤을 알린다."""
        try:
            with self.e.lock:
                fn()
        except Exception:
            pass

    def read_news(self):
        while not self.quit.wait(5):
            try:
                self.e.refresh_dart()
            except Exception as x:
                name = type(x).__name__
                self.note(lambda: self.e.s.event("warn", f"DART 자료를 처리하지 못했습니다 ({name})"))
                self.quit.wait(300)
            try:
                self.e.refresh_news()
            except Exception as x:
                self.e.ai_wait, name = time.monotonic() + 600, type(x).__name__
                self.note(lambda: self.e._ai_result(f"내부 오류 ({name})"))

    def read_market(self):
        while not self.quit.wait(2):
            try:
                self.e.feed()
            except Exception as x:
                name = type(x).__name__
                self.note(lambda: self.e.s.event("warn", f"실제 자료를 처리하지 못했습니다 ({name})"))
                self.quit.wait(60)

    def run(self):
        self.e.tick_at = time.monotonic()
        if self.e.src.live:
            threading.Thread(target=self.read_market, daemon=True).start()
        threading.Thread(target=self.read_news, daemon=True).start()
        while not self.quit.wait(2):
            try:
                self.tick(datetime.now(timezone.utc), time.monotonic())
                self.e.tick_at = time.monotonic()
            except Exception as x:
                self.retry, name = time.monotonic() + 300, type(x).__name__
                self.note(lambda: self.e.failed(f"자동 실행 중 내부 오류 ({name})"))

    def tick(self, now, mono):
        e = self.e
        with e.lock:
            mode = e.s.get("autorun", "off")
            if mono - self.beat >= 60 or not self.beat:
                e.heartbeat(now)
                self.beat = mono
            if mode == "off" or e.s.get("stopped", False) or mono < self.retry:
                return
            if mode == "demo":
                if mono >= self.demo_at:
                    self.demo_at = mono + self.DEMO_SECONDS
                    e.src.advance()
                    e.run_cycle()
                return
            if not e.src.ready():
                return  # 처음 켠 뒤 자료를 모으는 중이다. 준비되면 바로 점검한다
            last = e.s.get("last_runs", {})
            for m, d in due(now, last, e.src.closed):
                if m == "KR" or last.get("KR") != d.isoformat():
                    if e.s.get("advanced_for") != d.isoformat():
                        e.src.advance()  # 가상 데이터의 날짜를 실제 하루에 맞춰 넘긴다
                        e.s.set("advanced_for", d.isoformat())
                if e.run_cycle((m,)) == "ok":
                    last[m] = d.isoformat()
                    e.s.set("last_runs", last)
                else:
                    self.retry = mono + 300
