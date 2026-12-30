"""SQLite 저장소. 현금과 보유 수량은 따로 저장하지 않고 입금·체결·분할·배당 기록에서 계산한다."""
import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from decimal import ROUND_DOWN, Decimal as D
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS deposits(id INTEGER PRIMARY KEY, ts TEXT, amount TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS trades(
  id INTEGER PRIMARY KEY, ts TEXT, day TEXT, client_id TEXT NOT NULL UNIQUE,
  strategy TEXT, symbol TEXT, side TEXT CHECK(side IN('BUY','SELL')),
  qty TEXT, price TEXT, fx TEXT, cost_krw TEXT, cash_krw TEXT, reason TEXT);
CREATE TABLE IF NOT EXISTS orders(
  id INTEGER PRIMARY KEY, ts TEXT, day TEXT, client_id TEXT NOT NULL UNIQUE, broker_id INTEGER,
  strategy TEXT, symbol TEXT, side TEXT, qty TEXT, amount TEXT, limit_krw TEXT,
  filled TEXT DEFAULT '0', gross TEXT DEFAULT '0', status TEXT, reason TEXT);
CREATE TABLE IF NOT EXISTS actions(
  id INTEGER PRIMARY KEY, day TEXT, kind TEXT, symbol TEXT, n INTEGER, value TEXT, whole INTEGER,
  after_trade INTEGER, UNIQUE(day,kind,symbol,n));
CREATE TABLE IF NOT EXISTS income(id INTEGER PRIMARY KEY, day TEXT, strategy TEXT, symbol TEXT, cash_krw TEXT);
CREATE TABLE IF NOT EXISTS manual_holdings(symbol TEXT PRIMARY KEY, qty TEXT, avg_price TEXT);
CREATE TABLE IF NOT EXISTS proposals(
  id INTEGER PRIMARY KEY, ts TEXT, kind TEXT, strategy TEXT, symbol TEXT,
  body TEXT, status TEXT DEFAULT 'pending');
CREATE TABLE IF NOT EXISTS decisions(id INTEGER PRIMARY KEY, day TEXT, symbol TEXT, name TEXT, choice TEXT, price TEXT);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, ts TEXT, level TEXT, msg TEXT);
CREATE TABLE IF NOT EXISTS notices(id INTEGER PRIMARY KEY, ts TEXT, key TEXT UNIQUE, title TEXT, body TEXT);
CREATE TABLE IF NOT EXISTS news_ai(title TEXT PRIMARY KEY, ts TEXT, model TEXT, result TEXT);
CREATE TABLE IF NOT EXISTS dart_corps(stock TEXT PRIMARY KEY, corp TEXT, name TEXT);
CREATE TABLE IF NOT EXISTS dart_watch(stock TEXT PRIMARY KEY, corp TEXT, name TEXT, tried REAL DEFAULT 0, ts TEXT, data TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS equity(day TEXT PRIMARY KEY, equity TEXT, principal TEXT);
CREATE TABLE IF NOT EXISTS daily(day TEXT PRIMARY KEY, kr REAL, us REAL, strategies TEXT);
"""


def now():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class Store:
    def __init__(self, path):
        self.path, self._tx = str(path), False
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        cols = [r["name"] for r in self.rows("PRAGMA table_info(manual_holdings)")]
        if "source" not in cols:
            self.run("ALTER TABLE manual_holdings ADD COLUMN source TEXT DEFAULT 'manual'")

    def rows(self, sql, *args):
        return [dict(r) for r in self.db.execute(sql, args)]

    def run(self, sql, *args):
        if self._tx:
            return self.db.execute(sql, args).lastrowid
        with self.db:
            return self.db.execute(sql, args).lastrowid

    @contextmanager
    def tx(self):
        """안에서 한 기록을 모두 남기거나 모두 되돌린다. 엔진 잠금을 잡고 쓴다."""
        if self._tx:
            yield
            return
        self._tx = True
        try:
            with self.db:
                yield
        finally:
            self._tx = False

    def get(self, key, default=None):
        r = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(r[0]) if r else default

    def set(self, key, value):
        self.run("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 key, json.dumps(value, ensure_ascii=False))

    def event(self, level, msg):
        self.run("INSERT INTO events(ts,level,msg) VALUES(?,?,?)", now(), level, msg)

    def _sum(self, table, col):
        return sum((D(r["v"]) for r in self.rows(f"SELECT {col} v FROM {table}")), D(0))

    def principal(self):
        return self._sum("deposits", "amount")

    def cash(self):
        return self.principal() + self._sum("trades", "cash_krw") + self._sum("income", "cash_krw")

    def positions(self):
        """{(전략, 종목): 보유 정보}. 같은 종목도 전략별로 나눠 기록한다."""
        pos = {}
        items = [(t["id"], 0, t) for t in self.rows("SELECT * FROM trades")]
        items += [(a["after_trade"], a["id"], a) for a in self.rows("SELECT * FROM actions WHERE kind='split'")]
        for _, action, t in sorted(items, key=lambda x: x[:2]):
            if action:
                for p in pos.values():
                    if p["symbol"] == t["symbol"]:
                        q = p["qty"] * D(t["value"])
                        p["qty"] = q.quantize(D(1), ROUND_DOWN) if t["whole"] else q
                pos = {k: p for k, p in pos.items() if p["qty"] > 0}
                continue
            key, qty = (t["strategy"], t["symbol"]), D(t["qty"])
            if t["side"] == "BUY":
                p = pos.setdefault(key, {"strategy": key[0], "symbol": key[1], "qty": D(0),
                                         "cost_krw": D(0), "cost_native": D(0),
                                         "since": t["day"], "reason": json.loads(t["reason"])})
                p["qty"] += qty
                p["cost_krw"] -= D(t["cash_krw"])
                p["cost_native"] += qty * D(t["price"])
            else:
                p = pos[key]
                left = p["qty"] - qty
                if left < 0:
                    raise ValueError(f"보유보다 많이 매도한 기록: {key}")
                if left == 0:
                    del pos[key]
                else:
                    for k in ("cost_krw", "cost_native"):
                        p[k] = p[k] * left / p["qty"]
                    p["qty"] = left
        return pos

    def backup(self, keep=14):
        """하루에 한 번 사본을 만들고 최근 것만 남긴다."""
        if self.path == ":memory:":
            return None
        folder = Path(self.path).parent / "backups"
        folder.mkdir(exist_ok=True)
        stem = Path(self.path).stem
        target = folder / f"{stem}-{datetime.now():%Y%m%d}.db"
        if not target.exists():
            tmp = target.with_suffix(".tmp")
            tmp.unlink(missing_ok=True)  # 지난번에 쓰다 만 파일
            with closing(sqlite3.connect(tmp)) as out:
                self.db.backup(out)
            tmp.replace(target)
            for old in sorted(folder.glob(f"{stem}-????????.db"))[:-keep]:
                old.unlink()
        return target
