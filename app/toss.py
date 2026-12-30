"""토스증권 Open API 조회 전용 클라이언트 (명세 1.2.32 기준).

주문 생성·정정·취소 기능은 일부러 넣지 않았다. 키는 환경변수로만 받고 저장하지 않는다.
"""
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from .openrouter import NoRedirect, load_env

BASE = "https://openapi.tossinvest.com"


MESSAGES = {"ip-not-allowed": "이 PC의 IP가 토스 Open API에 등록되지 않았습니다", "maintenance": "토스가 점검 중입니다"}


class TossError(Exception):
    """화면에 보여줄 수 있는 오류. 키, 토큰, 계좌 정보를 담지 않는다."""


class TossReader:
    def __init__(self, client_id, client_secret, base=BASE, sleep=time.sleep, pace=0):
        self._id, self._secret, self.base, self.sleep = client_id, client_secret, base, sleep
        self._token, self._until, self._lock = None, 0, threading.Lock()
        self.pace, self._next, self._turn = pace, 0, threading.Lock()  # 요청 사이에 둘 최소 간격(초)
        self._open = urllib.request.build_opener(NoRedirect).open

    @classmethod
    def from_env(cls, path):
        """키가 없으면 None. 토스의 초당 요청 한도(가장 작은 묶음이 3회)를 넘지 않게 간격을 둔다."""
        env = load_env(path, "TOSS_")
        cid, sec = env.get("TOSS_CLIENT_ID"), env.get("TOSS_CLIENT_SECRET")
        if not cid and not sec:
            return None
        if not cid or not sec:
            raise ValueError("TOSS_CLIENT_ID와 TOSS_CLIENT_SECRET을 모두 넣으세요")
        return cls(cid, sec, pace=0.35)

    def _send(self, req):
        try:
            with self._open(req, timeout=15) as r:
                got = json.load(r)
        except urllib.error.HTTPError:
            raise
        except (OSError, ValueError):
            raise TossError("토스에 연결하지 못했거나 답이 늦습니다") from None
        if not isinstance(got, dict):
            raise TossError("토스 답의 형식이 맞지 않습니다")
        return got

    def token(self):
        # 유효한 토큰은 하나뿐이라 재발급을 최소화한다
        with self._lock:
            if not self._token or time.monotonic() >= self._until:
                body = urllib.parse.urlencode({"grant_type": "client_credentials", "client_id": self._id,
                                               "client_secret": self._secret}).encode()
                try:
                    r = self._send(urllib.request.Request(self.base + "/oauth2/token", body))
                except urllib.error.HTTPError as e:
                    e.close()
                    raise TossError(f"토스 로그인 실패 (코드 {e.code}). 키와 허용 IP를 확인하세요") from None
                try:
                    self._token, self._until = str(r["access_token"]), time.monotonic() + max(0, float(r["expires_in"]) - 300)
                except (KeyError, TypeError, ValueError):
                    raise TossError("토스 답의 형식이 맞지 않습니다") from None
            return self._token

    def get(self, path, account=None, **query):
        url = self.base + path + ("?" + urllib.parse.urlencode(query) if query else "")
        renewed = False
        for attempt in range(4):
            headers = {"Authorization": "Bearer " + self.token()}
            if account is not None:
                headers["X-Tossinvest-Account"] = str(account)
            with self._turn:
                wait = self._next - time.monotonic()
                if wait > 0:
                    self.sleep(wait)
                self._next = time.monotonic() + self.pace
            try:
                return self._send(urllib.request.Request(url, headers=headers))["result"]
            except KeyError:
                raise TossError("토스 답의 형식이 맞지 않습니다") from None
            except urllib.error.HTTPError as e:
                if e.code == 401 and not renewed:
                    renewed, self._token = True, None
                elif e.code == 429 and attempt < 3:
                    try:
                        wait = float(e.headers.get("Retry-After", 1))
                    except ValueError:
                        wait = 1
                    self.sleep(min(max(wait, 0), 30))
                else:
                    raise TossError(self._why(e)) from None
        raise TossError("토스가 요청을 계속 거절합니다. 잠시 뒤 다시 시도합니다")

    @staticmethod
    def _why(e):
        try:
            code = json.loads(e.read(10_000))["error"]["code"]
        except (OSError, ValueError, KeyError, TypeError):
            code = None
        finally:
            e.close()
        return MESSAGES.get(code if isinstance(code, str) else None, f"토스 조회 실패 (코드 {e.code})")

    def accounts(self):
        return self.get("/api/v1/accounts")

    def holdings(self, account):
        return [{"symbol": x["symbol"], "name": x["name"], "qty": x["quantity"], "currency": x["currency"],
                 "avg_price": x["averagePurchasePrice"], "price": x["lastPrice"]}
                for x in self.get("/api/v1/holdings", account)["items"]]
