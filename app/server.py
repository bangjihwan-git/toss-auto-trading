"""화면 서버. 항상 이 기기 안에서만 열리며, 외부 접속은 Tailscale 같은 사설망 통로를 거친다."""
import gzip
import json
import os
import socket
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .accounts import Accounts
from .auth import COOKIE, KEEP
from .engine import UserError
from .store import now

WEB = Path(__file__).resolve().parent.parent / "web" / "index.html"


class Server(ThreadingHTTPServer):
    # 윈도우에서는 이 값이 켜져 있으면 이미 쓰는 포트에도 열려서 두 번 실행된다
    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def make(engine, port, allow_host=None, auth=None):
    book = getattr(engine, "book", None) or Accounts(engine)
    allow_host = (allow_host or "").lower().removeprefix("https://").rstrip("/")

    def practice():
        if engine.src.live:
            raise UserError("실제 시세를 쓰는 동안에는 체험 기능을 쓸 수 없습니다")
        if engine.s.get("autorun", "off") == "schedule":
            raise UserError("장 시간 자동 실행 중에는 기록이 섞이지 않도록 체험 기능을 막습니다. 설정에서 자동 실행을 끈 뒤 쓰세요")

    def locked(fn):
        def run(b):
            with engine.lock:
                return fn(b)
        return run

    def next_day(b):
        practice()
        engine.src.advance()
        engine.run_cycle()

    def held():
        """보유 종목이 있는 첫 계좌, 종목, 보유 정보."""
        for a in (*engine.accounts.values(), engine):
            for (_, sym), p in a.s.positions().items():
                return a, sym, p
        raise UserError("모의 계좌에 산 종목이 있어야 시험할 수 있습니다")

    def test(b):
        """가상 상황 시험. 실제 연결을 붙이면 이 기능은 뺀다."""
        practice()
        kind = b.get("kind")
        if kind == "shock":
            engine.src.shock(20)
            engine.run_cycle()
        elif kind == "split":
            engine.src.add_action("split", held()[1], 5)
        elif kind == "dividend":
            sym = held()[1]
            engine.src.add_action("dividend", sym, "0.5" if sym.startswith("US") else "100")
        elif kind == "outage":
            engine.src.outage(b.get("on") is True)
            engine.run_cycle()
        elif kind == "outside":
            a, sym, p = held()
            direct = a.broker.holdings()[sym]["qty"] - sum((x["qty"] for (_, s), x in a.s.positions().items() if s == sym), 0)
            a.broker.sell_outside(sym, direct + p["qty"])
            engine.run_cycle()
        elif kind == "fill" and b.get("value") in ("normal", "partial", "reject", "timeout", "lost"):
            engine.s.set("v_fill", b["value"])
        else:
            raise UserError("알 수 없는 시험입니다")

    def quit_goal(key):
        a = book.get(key)
        if not hasattr(a, "quit"):
            raise UserError("목표 도전 계좌가 아닙니다")
        a.quit()

    actions = {
        "deposit": lambda b: book.deposit(b.get("account"), b.get("amount")),
        "run": lambda b: engine.run_cycle(),
        "next-day": locked(next_day), "test": locked(test),
        "autorun": lambda b: engine.set_autorun(b.get("mode")),
        "ai-test": lambda b: engine.test_ai(),
        "real-add": lambda b: engine.add_real(b.get("query")),
        "real-refresh": lambda b: engine.refresh_dart(str(b.get("stock"))),
        "real-delete": lambda b: engine.delete_real(b.get("stock")),
        "account-new": lambda b: book.begin(b),
        "account-remove": lambda b: book.remove(b.get("account")),
        "account-quit": lambda b: quit_goal(b.get("account")),
        "import": lambda b: engine.import_holdings(),
        "accept-broker": lambda b: book.get(b.get("account")).accept_broker(),
        "stop": lambda b: engine.set_stop(b.get("on") is not False),
        "resume": lambda b: book.get(b.get("account")).resume(),
        "decide": lambda b: book.get(b.get("account")).decide(b.get("id"), b.get("choice")),
        "settings": lambda b: engine.save_settings(b.get("settings", {}), b.get("cards", {})),
        "holding": lambda b: engine.save_holding(b.get("symbol", ""), b.get("qty"), b.get("avg_price")),
        "holding-delete": lambda b: engine.delete_holding(b.get("symbol")),
    }

    def state():
        return {**engine.state(), "secured": bool(auth)}

    class Handler(BaseHTTPRequestHandler):
        timeout = 60  # 연결만 해 두고 아무것도 보내지 않는 접속을 끊는다

        def reply(self, code, body, kind="application/json", cookie=None):
            data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", kind + "; charset=utf-8")
            if len(data) > 2000 and "gzip" in self.headers.get("Accept-Encoding", ""):
                data = gzip.compress(data, 6)
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
            if cookie is not None:
                self.send_header("Set-Cookie", cookie)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline'; "
                             "style-src 'unsafe-inline'; img-src data:; connect-src 'self'; form-action 'self'; "
                             "base-uri 'none'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(data)

        def local(self):
            p = self.server.server_address[1]
            if self.headers.get("Host", "").lower() in (f"127.0.0.1:{p}", f"localhost:{p}", *([allow_host] if allow_host else [])):
                return True
            self.reply(403, {"error": "허용되지 않은 주소입니다. --allow-host 설정을 확인하세요"})
            return False

        def token(self):
            try:
                x = SimpleCookie(self.headers.get("Cookie", "")).get(COOKIE)
            except CookieError:
                x = None
            return x.value if x else None

        def member(self):
            if not auth or auth.valid(self.token()):
                return True
            self.reply(401, {"error": "로그인이 필요합니다"})
            return False

        def cookie(self, token, age):
            secure = "; Secure" if allow_host and self.headers.get("Host", "").lower() == allow_host else ""
            return f"{COOKIE}={token}; Path=/; Max-Age={age}; HttpOnly; SameSite=Strict{secure}"

        def login(self, password):
            token, wait = auth.login(password)
            if token:
                return self.reply(200, state(), cookie=self.cookie(token, KEEP))
            with engine.lock:
                engine.s.event("warn", "로그인에 실패한 시도가 있었습니다")
                if wait:
                    engine.notify(f"login-{now()[:13]}", "로그인 실패가 이어지고 있습니다",
                                  "본인이 아니라면 Tailscale에 연결된 기기를 확인하고 비밀번호를 바꾸세요.")
            self.reply(401, {"error": f"여러 번 틀려 잠갔습니다. {wait}초 뒤 다시 시도하세요" if wait else "비밀번호가 맞지 않습니다"})

        def do_GET(self):
            if not self.local():
                return
            if self.path == "/":
                self.reply(200, WEB.read_bytes(), "text/html")
            elif self.path == "/api/state":
                if not self.member():
                    return
                try:
                    out = state()
                except Exception as e:
                    self.log_error("%r", e)
                    return self.reply(500, {"error": f"화면 자료를 만들지 못했습니다 ({type(e).__name__})"})
                self.reply(200, out)
            else:
                self.reply(404, {"error": "없는 주소입니다"})

        def do_POST(self):
            if not self.local():
                return
            # 다른 웹사이트가 몰래 보내는 요청을 막는다
            if self.headers.get("X-App") != "1":
                return self.reply(403, {"error": "허용되지 않은 요청입니다"})
            name = self.path.removeprefix("/api/")
            entering = auth and name == "login"
            if not entering and not self.member():
                return
            if auth and name == "logout":
                auth.logout(self.token())
                return self.reply(200, {}, cookie=self.cookie("", 0))
            fn = self.login if entering else actions.get(name)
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
                if entering:
                    return fn(body.get("password"))
                fn(body)
                self.reply(200, state())
            except UserError as e:
                self.reply(400, {"error": str(e)})
            except Exception as e:
                self.log_error("%r", e)
                try:
                    with engine.lock:
                        engine.s.event("alert", f"내부 오류: {type(e).__name__}")
                except Exception:
                    pass  # 기록할 수 없는 상황이어도 답은 보낸다
                self.reply(500, {"error": "내부 오류가 발생했습니다. 기록을 확인하세요"})

        def log_request(self, *a):
            pass

    return Server(("127.0.0.1", port), Handler)
