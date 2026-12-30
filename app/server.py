"""화면 서버. 항상 이 기기 안에서만 열리며, 외부 접속은 Tailscale 같은 사설망 통로를 거친다."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .engine import UserError

WEB = Path(__file__).resolve().parent.parent / "web" / "index.html"


def make(engine, port, allow_host=None):
    def locked(fn):
        def run(b):
            with engine.lock:
                return fn(b)
        return run

    def next_day(b):
        engine.src.advance()
        engine.run_cycle()

    def held():
        pos = engine.s.positions()
        if not pos:
            raise UserError("프로그램이 산 종목이 있어야 시험할 수 있습니다")
        return next(iter(pos))[1], next(iter(pos.values()))

    def test(b):
        """가상 상황 시험. 실제 연결을 붙이면 이 기능은 뺀다."""
        kind = b.get("kind")
        if kind == "shock":
            engine.src.shock(20)
            engine.run_cycle()
        elif kind == "split":
            engine.src.add_action("split", held()[0], 5)
        elif kind == "dividend":
            sym = held()[0]
            engine.src.add_action("dividend", sym, "0.5" if sym.startswith("US") else "100")
        elif kind == "outage":
            engine.src.outage(b.get("on") is True)
            engine.run_cycle()
        elif kind == "outside":
            sym, p = held()
            direct = engine.broker.holdings()[sym]["qty"] - sum(
                (x["qty"] for (_, s), x in engine.s.positions().items() if s == sym), 0)
            engine.broker.sell_outside(sym, direct + p["qty"])
            engine.run_cycle()
        elif kind == "fill" and b.get("value") in ("normal", "partial", "reject", "timeout", "lost"):
            engine.s.set("v_fill", b["value"])
        else:
            raise UserError("알 수 없는 시험입니다")

    actions = {
        "deposit": lambda b: engine.deposit(b.get("amount")),
        "run": lambda b: engine.run_cycle(),
        "next-day": locked(next_day), "test": locked(test),
        "autorun": lambda b: engine.set_autorun(b.get("mode")),
        "ai-test": lambda b: engine.test_ai(),
        "import": lambda b: engine.import_holdings(),
        "accept-broker": lambda b: engine.accept_broker(),
        "stop": lambda b: engine.set_stop(b.get("on") is not False),
        "resume": lambda b: engine.resume(),
        "decide": lambda b: engine.decide(b.get("id"), b.get("choice")),
        "settings": lambda b: engine.save_settings(b.get("settings", {}), b.get("cards", {})),
        "holding": lambda b: engine.save_holding(b.get("symbol", ""), b.get("qty"), b.get("avg_price")),
        "holding-delete": lambda b: engine.delete_holding(b.get("symbol")),
    }

    class Handler(BaseHTTPRequestHandler):
        def reply(self, code, body, kind="application/json"):
            data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", kind + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)

        def local(self):
            p = self.server.server_address[1]
            if self.headers.get("Host") in (f"127.0.0.1:{p}", f"localhost:{p}", *([allow_host] if allow_host else [])):
                return True
            self.reply(403, {"error": "허용되지 않은 주소입니다. --allow-host 설정을 확인하세요"})
            return False

        def do_GET(self):
            if not self.local():
                return
            if self.path == "/":
                self.reply(200, WEB.read_bytes(), "text/html")
            elif self.path == "/api/state":
                self.reply(200, engine.state())
            else:
                self.reply(404, {"error": "없는 주소입니다"})

        def do_POST(self):
            if not self.local():
                return
            # 다른 웹사이트가 몰래 보내는 요청을 막는다
            if self.headers.get("X-App") != "1":
                return self.reply(403, {"error": "허용되지 않은 요청입니다"})
            fn = actions.get(self.path.removeprefix("/api/"))
            if not fn:
                return self.reply(404, {"error": "없는 기능입니다"})
            try:
                n = int(self.headers.get("Content-Length", 0))
                if not 0 <= n <= 100_000:
                    raise ValueError
                body = json.loads(self.rfile.read(n) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                return self.reply(400, {"error": "요청 형식이 잘못됐습니다"})
            try:
                fn(body)
                self.reply(200, engine.state())
            except UserError as e:
                self.reply(400, {"error": str(e)})
            except Exception as e:
                with engine.lock:
                    engine.s.event("alert", f"내부 오류: {type(e).__name__}")
                self.log_error("%r", e)
                self.reply(500, {"error": "내부 오류가 발생했습니다. 기록을 확인하세요"})

        def log_request(self, *a):
            pass

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)
