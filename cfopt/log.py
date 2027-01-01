import sys
import time

# Windows 控制台默认是 GBK(cp936)，而日志里带 → Δ — · 这类符号，
# 直接 print 会抛 UnicodeEncodeError 把整轮扫描打断（在 cmd 里跑就是这个死法）。
# 这里在任何输出发生之前强制 UTF-8 + 可替换，保证换任何代码页都能跑完。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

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
