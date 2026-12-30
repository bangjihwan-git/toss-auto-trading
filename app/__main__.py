import argparse
from pathlib import Path

from .engine import Engine
from .openrouter import OpenRouter
from .scheduler import Scheduler
from .server import make
from .store import Store
from .virtual import VirtualSource


def main():
    a = argparse.ArgumentParser(prog="python3 -m app", description="성장주 가상 매매 프로그램")
    a.add_argument("--port", type=int, default=8765)
    a.add_argument("--db", default=str(Path(__file__).resolve().parent.parent / "data" / "paper.db"))
    a.add_argument("--allow-host", help="외부에서 볼 때 쓰는 Tailscale 주소 (예: my-pc.example.ts.net)")
    o = a.parse_args()
    Path(o.db).parent.mkdir(parents=True, exist_ok=True)
    store = Store(o.db)
    try:
        ai = OpenRouter.from_env(Path(__file__).resolve().parent.parent / ".env")
    except (ValueError, OSError) as x:
        a.error(f".env 설정을 확인하세요: {x}")
    engine = Engine(store, VirtualSource(store), ai)
    print("뉴스 분석:", f"OpenRouter 무료 모델 ({', '.join(ai.models)})" if ai else "낱말 규칙 (OpenRouter 키 없음)")
    srv = make(engine, o.port, o.allow_host)
    Scheduler(engine).start()
    print(f"http://127.0.0.1:{srv.server_address[1]} 에서 실행 중 (모의 매매·가상 데이터). 종료: Ctrl+C", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


main()
