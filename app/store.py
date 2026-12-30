"""SQLite 저장소. 현금과 보유 수량은 따로 저장하지 않고 입금·체결 기록에서 계산한다."""
import json
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal as D

SCHEMA = """
CREATE TABLE IF NOT EXISTS deposits(id INTEGER PRIMARY KEY, ts TEXT, amount TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS trades(
  id INTEGER PRIMARY KEY, ts TEXT, day TEXT, client_id TEXT NOT NULL UNIQUE,
  strategy TEXT, symbol TEXT, side TEXT CHECK(side IN('BUY','SELL')),
  qty TEXT, price TEXT, fx TEXT, cost_krw TEXT, cash_krw TEXT, reason TEXT);
CREATE TABLE IF NOT EXISTS manual_holdings(symbol TEXT PRIMARY KEY, qty TEXT, avg_price TEXT);
CREATE TABLE IF NOT EXISTS proposals(
  id INTEGER PRIMARY KEY, ts TEXT, kind TEXT, strategy TEXT, symbol TEXT,
  body TEXT, status TEXT DEFAULT 'pending');
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, ts TEXT, level TEXT, msg TEXT);
CREATE TABLE IF NOT EXISTS equity(day TEXT PRIMARY KEY, equity TEXT, principal TEXT);
"""


def now():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def rows(self, sql, *args):
        return [dict(r) for r in self.db.execute(sql, args)]

    def run(self, sql, *args):
        with self.db:
            return self.db.execute(sql, args).lastrowid

    def get(self, key, default=None):
        r = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(r[0]) if r else default

    def set(self, key, value):
        self.run("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 key, json.dumps(value, ensure_ascii=False))

    def event(self, level, msg):
        self.run("INSERT INTO events(ts,level,msg) VALUES(?,?,?)", now(), level, msg)

    def principal(self):
        return sum((D(r["amount"]) for r in self.rows("SELECT amount FROM deposits")), D(0))

    def cash(self):
        return self.principal() + sum(
            (D(r["cash_krw"]) for r in self.rows("SELECT cash_krw FROM trades")), D(0))

    def positions(self):
        """{(전략, 종목): 보유 정보}. 같은 종목도 전략별로 나눠 기록한다."""
        pos = {}
        for t in self.rows("SELECT * FROM trades ORDER BY id"):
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
