"""화면 로그인. 비밀번호 원문은 저장하지 않고, 로그인 상태는 메모리에만 둔다(다시 실행하면 모두 로그아웃)."""
import hashlib
import hmac
import secrets
import threading
import time

COOKIE = "session"
KEEP = 7 * 86400   # 로그인 유지 시간(초)
FREE_TRIES = 5     # 이만큼 틀리면 기다리게 한다
MIN_LENGTH = 10


def _hash(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=2 ** 15, r=8, p=1, maxmem=64 * 1024 * 1024).hex()


def set_password(store, password):
    if len(password) < MIN_LENGTH:
        raise ValueError(f"비밀번호는 {MIN_LENGTH}자 이상이어야 합니다")
    salt = secrets.token_bytes(16)
    store.set("login", {"salt": salt.hex(), "hash": _hash(password, salt)})


class Auth:
    def __init__(self, saved):
        self._saved, self._sessions, self._lock = saved, {}, threading.Lock()
        self._fails, self._until = 0, 0

    @classmethod
    def load(cls, store):
        saved = store.get("login")
        return cls(saved) if saved else None

    def login(self, password):
        """(세션, 기다릴 초). 틀리면 세션이 None. 한 번에 하나씩 확인해 동시에 여러 번 찍어 보지 못하게 한다."""
        with self._lock:
            at = time.monotonic()
            if at < self._until:
                return None, int(self._until - at) + 1
            ok = isinstance(password, str) and len(password) <= 200 and hmac.compare_digest(
                _hash(password, bytes.fromhex(self._saved["salt"])), self._saved["hash"])
            if not ok:
                self._fails += 1
                wait = min(900, 30 * 2 ** (self._fails - FREE_TRIES)) if self._fails >= FREE_TRIES else 0
                self._until = time.monotonic() + wait
                return None, wait
            self._fails = 0
            self._sessions = {k: t for k, t in self._sessions.items() if t > at}
            token = secrets.token_urlsafe(32)
            self._sessions[self._key(token)] = at + KEEP
            return token, 0

    @staticmethod
    def _key(token):
        return hashlib.sha256(token.encode()).hexdigest()

    def valid(self, token):
        with self._lock:
            return bool(token) and self._sessions.get(self._key(token), 0) > time.monotonic()

    def logout(self, token):
        with self._lock:
            self._sessions.pop(self._key(token or ""), None)
