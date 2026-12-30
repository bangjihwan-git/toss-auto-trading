"""토스증권 Open API 조회 전용 클라이언트 (명세 1.2.32 기준).

주문 생성·정정·취소 기능은 일부러 넣지 않았다. 키는 환경변수로만 받고 저장하지 않는다.
"""
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://openapi.tossinvest.com"


class TossError(Exception):
    pass


class TossReader:
    def __init__(self, client_id, client_secret, base=BASE, sleep=time.sleep):
        self._id, self._secret, self.base, self.sleep = client_id, client_secret, base, sleep
        self._token, self._until, self._lock = None, 0, threading.Lock()

    @classmethod
    def from_env(cls):
        cid, sec = os.environ.get("TOSS_CLIENT_ID"), os.environ.get("TOSS_CLIENT_SECRET")
        if not cid or not sec:
            raise TossError("환경변수 TOSS_CLIENT_ID, TOSS_CLIENT_SECRET이 필요합니다")
        return cls(cid, sec)

    def _send(self, req):
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return json.load(r)
        except urllib.error.URLError as e:
            if isinstance(e, urllib.error.HTTPError):
                raise
            raise TossError(f"연결 실패: {e.reason}") from None

    def token(self):
        # 유효한 토큰은 하나뿐이라 재발급을 최소화한다
        with self._lock:
            if not self._token or time.monotonic() >= self._until:
                body = urllib.parse.urlencode({"grant_type": "client_credentials", "client_id": self._id,
                                               "client_secret": self._secret}).encode()
                try:
                    r = self._send(urllib.request.Request(self.base + "/oauth2/token", body))
                except urllib.error.HTTPError as e:
                    raise TossError(f"토큰 발급 실패 (HTTP {e.code}). 키와 허용 IP를 확인하세요") from None
                self._token = r["access_token"]
                self._until = time.monotonic() + max(0, r["expires_in"] - 300)
            return self._token

    def get(self, path, account=None, **query):
        url = self.base + path + ("?" + urllib.parse.urlencode(query) if query else "")
        renewed = False
        for attempt in range(4):
            headers = {"Authorization": "Bearer " + self.token()}
            if account is not None:
                headers["X-Tossinvest-Account"] = str(account)
            try:
                return self._send(urllib.request.Request(url, headers=headers))["result"]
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
                    raise TossError(f"조회 실패: {path} (HTTP {e.code})") from None
        raise TossError(f"조회 실패: {path} (재시도 초과)")

    def accounts(self):
        return self.get("/api/v1/accounts")

    def holdings(self, account):
        return [{"symbol": x["symbol"], "name": x["name"], "qty": x["quantity"], "currency": x["currency"],
                 "avg_price": x["averagePurchasePrice"], "price": x["lastPrice"]}
                for x in self.get("/api/v1/holdings", account)["items"]]
