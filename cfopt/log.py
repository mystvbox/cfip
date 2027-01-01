import sys
import time

_T0 = time.time()


def _emit(tag: str, msg: str) -> None:
    print(f"[{time.time() - _T0:7.2f}s] {tag} {msg}", flush=True)


def info(msg: str) -> None:
    _emit("INFO", msg)


def step(msg: str) -> None:
    _emit("STEP", msg)


def warn(msg: str) -> None:
    _emit("WARN", msg)


def error(msg: str) -> None:
    _emit("FAIL", msg)


def die(msg: str, code: int = 1) -> None:
    error(msg)
    sys.exit(code)
