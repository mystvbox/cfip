"""编排入口：collect -> sample -> L1~L4 -> L5(三网) -> score -> publish。

退出码约定（GitHub Actions 靠它决定要不要提交）：
    0  成功，产物已刷新，可以 commit
    2  采集失败（来源全挂）
    3  探测后零存活（CI 出口网络问题 / 阈值过严）
    4  评分后零合格
    5  结果量低于 min_publish，拒绝覆盖旧订阅

用法：
    python main.py                   # 按 config 全量
    python main.py --limit 48        # 小样本冒烟
    python main.py --dry-run         # 只跑采集+采样
    python main.py --no-china        # 跳过三网探测（省 Globalping 额度）
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from cfopt import china, log, probe, publish, sampler, score, sources  # noqa: E402


def load_config(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as fh:
        cfg = json.load(fh)
    cfg.setdefault("seed", 20260101)
    return cfg


def main(argv: list[str] | None = None) -> int:
    here = os.path.dirname(os.path.abspath(__file__))
    parser = argparse.ArgumentParser(description="CFIP-Forge: Cloudflare 优选 IP 采集/验证/发布")
    parser.add_argument("--config", default=os.path.join(here, "config.json"))
    parser.add_argument("--limit", type=int, default=0, help="IPv4 候选上限（调试用）")
    parser.add_argument("--dry-run", action="store_true", help="只采集+采样")
    parser.add_argument("--no-china", action="store_true", help="跳过三网探测")
    parser.add_argument("--no-v6", action="store_true", help="跳过 IPv6 探测（本地出口对 CF v6 不通时省时）")
    parser.add_argument("--state-dir", default=os.path.join(here, "state"))
    parser.add_argument("--public-dir", default=os.path.join(here, "public"))
    args = parser.parse_args(argv)

    started = time.time()
    config = load_config(args.config)
    history_path = os.path.join(args.state_dir, "history.json")
    log.step("CFIP-Forge start  (limit=%s, china=%s)" % (args.limit or "full", "off" if args.no_china else "on"))

    egress = probe.egress_check(config)
    if egress.get("ok"):
        log.info(f"出口自检: ip={egress['ip']} loc={egress['loc']} colo={egress['colo']}")
        if egress.get("overseas"):
            log.warn("出口不在中国大陆：本轮 L1~L4 只代表海外视角，"
                     "榜单会偏向高带宽的远距离 POP（印度/欧洲），建议用国内 self-hosted runner 或本地跑")
    else:
        log.warn(f"出口自检失败: {egress.get('error')}")

    history = sources.load_history(history_path)
    raw = sources.collect(config, history)

    cands = sampler.build(config, raw, limit=args.limit or None)
    ep_cfg = config.get("targets", {}).get("endpoint_probe") or {}
    stats = {
        "candidates_ipv4": len(cands["v4"]),
        "candidates_ipv6": len(cands["v6"]),
        "endpoint_probe": {"enabled": bool(ep_cfg.get("enabled") and ep_cfg.get("host"))},
        "egress": egress,
        "sources": raw["meta"],
    }
    log.info(f"candidates: v4={len(cands['v4'])} v6={len(cands['v6'])}")

    if args.dry_run:
        for c in cands["v4"][:5]:
            print("  ", c)
        return 0

    all_cands = cands["v4"] + cands["v6"]
    if not all_cands:
        log.error("没有候选：检查来源是否全部失败")
        return 2

    survived = probe.run_ladder_sync(all_cands, config)
    stats["survived_l1_l4"] = len(survived)
    if not survived:
        log.error("L1~L4 后零存活：CI 出口网络或阈值问题")
        return 3

    if not args.no_china:
        # 先做一次「不含三网」的预评分，让预算花在真正有希望进榜的地址上
        pre_scored = score.score_all(survived, config, history)
        survived = china.probe_china(pre_scored, config)
        stats["china_verified"] = sum(1 for c in survived if c.get("china_verified"))

    scored = score.score_all(survived, config, history)
    if not scored:
        log.error("评分后零合格")
        return 4

    min_publish = int(config.get("min_publish", 3))
    if len(scored) < min_publish:
        log.error(f"合格数 {len(scored)} 低于 min_publish={min_publish}，保留上一轮结果")
        return 5

    buckets = score.bucketize(scored)
    carriers = score.carrier_buckets(scored)
    stats["published"] = len(scored)
    stats["duration_seconds"] = round(time.time() - started, 1)

    result = publish.publish(
        scored, buckets, carriers, config, raw["meta"], args.public_dir, history_path, stats
    )
    log.step(f"done: {result['count']} published in {stats['duration_seconds']}s")

    print("\nTop 5:")
    for item in scored[:5]:
        car = ",".join(item.get("carrier_qualified") or []) or "-"
        spd = item.get("speed_mbps")
        spd_s = f"{float(spd) / 8.0:.2f}MB/s" if spd else "未测速"
        print(
            f"  {item['ip']}:{item.get('port', 443)}  score={item['score']}  "
            f"colo={item.get('colo')}  rtt={item.get('connect_ms')}ms  "
            f"speed={spd_s}  三网={car}  from={item.get('source')}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())