"""Watchdog 判定：结果是否已经过期。

规则与 cf-IP 一致：超过 4 小时 15 分钟（主扫 4h + 15min 缓冲）就算过期。
退出码：0 = 新鲜，1 = 过期 / 无记录。
"""
from __future__ import annotations

import json
import os
import sys
import time

MAX_AGE = 4 * 3600 + 15 * 60


def main(path: str) -> int:
    if not os.path.exists(path):
        print(f"stale: {path} 不存在")
        return 1
    try:
        with open(path, "r", encoding="utf-8") as fh:
            state = json.load(fh)
        last = int(state.get("last_success_epoch") or 0)
    except Exception as exc:
        print(f"stale: 读取失败 {exc}")
        return 1
    age = int(time.time()) - last
    if age > MAX_AGE:
        print(f"stale: 距今 {age // 60} 分钟")
        return 1
    print(f"fresh: 距今 {age // 60} 分钟")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1] if len(sys.argv) > 1 else "public/scan-state.json"))