"""把本轮扫描结果写进 GitHub Actions 的 Step Summary（markdown）。"""
from __future__ import annotations

import json
import os

PATH = os.path.join("public", "scan-state.json")


def main() -> None:
    if not os.path.exists(PATH):
        print("本轮未成功发布（退出码非 0），线上订阅保持上一轮结果")
        return
    with open(PATH, "r", encoding="utf-8") as fh:
        s = json.load(fh)
    st = s.get("stats") or {}
    print("| 项目 | 数值 |")
    print("|---|---|")
    print(f"| 发布总数 | **{s['published']}**（IPv4 {s['ipv4']} / IPv6 {s['ipv6']}） |")
    print(f"| 三网已验证 | {s['china_verified']} |")
    cn = s.get("china_buckets") or {}
    if cn:
        detail = " / ".join(f"{k}:{v}" for k, v in cn.items())
        print(f"| 三网分档（移动/联通/电信） | {detail} |")
        empty = [k for k, v in cn.items() if not v]
        if empty:
            print(f"> ⚠️ 本轮 {', '.join(empty)} 档位为空，对应订阅文件会写出空内容（地址仍可访问）。"
                  f"提高 `china_probe.budget` / `probes_per_ip`，或配置 `GLOBALPING_TOKEN` 可改善。")
    print(f"| 发布时间 | {s['last_success_iso']} |")
    print(f"| 耗时 | {st.get('duration_seconds')}s |")
    print(f"| 候选 | v4={st.get('candidates_ipv4')} v6={st.get('candidates_ipv6')} |")
    print(f"| L1~L4 存活 | {st.get('survived_l1_l4')} |")
    ep = st.get("endpoint_probe") or {}
    if not ep.get("enabled"):
        print("> ⚠️ 本轮未启用 L3 端到端校验（`targets.endpoint_probe.enabled=false`）。"
              "此时榜单只保证「能连 Cloudflare 边缘」，这和 edgetunnel / cfnew 的实际体验差距主要就差在这一层。")


if __name__ == "__main__":
    main()
