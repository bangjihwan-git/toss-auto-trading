import argparse
import getpass
import os
import sys
from pathlib import Path

from .auth import Auth, set_password
from .challenge import Challenge
from .dart import Dart
from .engine import Engine
from .openrouter import OpenRouter
from .scheduler import Scheduler
from .server import make
from .store import Store
from .virtual import VirtualSource


def hold(path):
    """같은 기록 파일을 두 프로그램이 함께 쓰지 못하게 한다. 프로그램이 끝나면 저절로 풀린다."""
    f = open(path, "a+b")
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def main():
    for name in ("stdout", "stderr"):  # 창 없이 실행하거나 한글을 못 쓰는 콘솔에서도 멈추지 않게 한다
        out = getattr(sys, name)
        if out is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))
        else:
            out.reconfigure(errors="replace")
    a = argparse.ArgumentParser(prog="python3 -m app", description="성장주 가상 매매 프로그램")
    a.add_argument("--port", type=int, default=8765)
    a.add_argument("--db", default=str(Path(__file__).resolve().parent.parent / "data" / "paper.db"))
    a.add_argument("--allow-host", help="외부에서 볼 때 쓰는 Tailscale 주소 (예: my-pc.example.ts.net)")
    a.add_argument("--set-password", action="store_true", help="화면 비밀번호를 정하거나 바꾸고 끝낸다")
    o = a.parse_args()
    Path(o.db).parent.mkdir(parents=True, exist_ok=True)
    held = hold(o.db + ".lock")
    if not held:
        a.error("이미 실행 중입니다. 켜져 있는 창을 쓰거나 끈 뒤 다시 실행하세요")
    store = Store(o.db)
    if o.set_password:
        first = getpass.getpass("새 비밀번호 (화면에 보이지 않습니다): ")
        if first != getpass.getpass("한 번 더: "):
            a.error("두 비밀번호가 다릅니다")
        try:
            set_password(store, first)
        except ValueError as x:
            a.error(str(x))
        print("비밀번호를 저장했습니다. 이제 프로그램을 실행하세요")
        return
    auth = Auth.load(store)
    if o.allow_host and not auth:
        a.error("밖에서 접속하려면 먼저 --set-password로 비밀번호를 정하세요")
    try:
        env = Path(__file__).resolve().parent.parent / ".env"
        ai, dart = OpenRouter.from_env(env), Dart.from_env(env)
    except (ValueError, OSError) as x:
        a.error(f".env 설정을 확인하세요: {x}")
    engine = Engine(store, VirtualSource(store), ai, dart)
    Challenge(engine, str(Path(o.db).with_name(Path(o.db).stem + "-challenge.db")))
    print("뉴스 분석:", f"OpenRouter 무료 모델 ({', '.join(ai.models)})" if ai else "낱말 규칙 (OpenRouter 키 없음)")
    print("실제 기업 조회:", "DART" if dart else "꺼짐 (DART 인증키 없음)")
    try:
        srv = make(engine, o.port, o.allow_host, auth)
    except OSError:
        a.error(f"{o.port}번 포트를 열 수 없습니다. 이미 실행 중인지 확인하거나 --port로 다른 번호를 쓰세요")
    print("화면 로그인:", "켜짐" if auth else "꺼짐 (이 PC에서만 접속 가능. --set-password로 켭니다)")
    Scheduler(engine).start()
    print(f"http://127.0.0.1:{srv.server_address[1]} 에서 실행 중 (모의 매매·가상 데이터). 종료: Ctrl+C", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


main()
