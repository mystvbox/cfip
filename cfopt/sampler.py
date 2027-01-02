"""分层采样层（Candidate Sampler）。

方法论出处：历史邻域采样比例借鉴 rsmfcs/cf-IP 的 benchmark_sample_ratio（独立实现，详见 NOTICE.md）。

这一层是整个项目最值钱的地方，因为它决定"探测预算花在哪"。

依据（全部来自实测数据，不是感觉）：
- cf-IP 的 summary.json：官方段随机采样 2048 个 -> 三网合格 100（约 4.9%）
- 同一份数据：历史合格 IP 回收 102 个 -> 合格 99（约 97%）
- 社区名单：WeTest 15 -> 0，CFnew 15 -> 1（约 0~7%）

所以采样预算按「历史邻域 > 官方段 > BGP 扩面 > 社区种子」的顺序分配，
而不是把各来源的 IP 丢进一个大池子随机抽 —— 那样等于把 97% 的命中率
稀释成 5%。
"""
from __future__ import annotations

import ipaddress
import random
import time
from typing import Iterable

from . import log


def _in_any(ip: str, networks: Iterable[ipaddress._BaseNetwork]) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    for net in networks:
        if addr.version == net.version and addr in net:
            return True
    return False


def _sample_inside(net: ipaddress._BaseNetwork, count: int, rng: random.Random) -> list[str]:
    """在网段内等概率抽 count 个地址（跳过网络号/广播号）。"""
    size = net.num_addresses
    if size <= 2:
        return [str(net.network_address)]
    picks: set[int] = set()
    out: list[str] = []
    guard = 0
    while len(out) < min(count, size - 2) and guard < count * 20:
        guard += 1
        offset = rng.randrange(1, size - 1)
        if offset in picks:
            continue
        picks.add(offset)
        out.append(str(net.network_address + offset))
    return out


def _neighborhood(ip: str, rng: random.Random, per_net: int, v4_prefix: int = 24, v6_prefix: int = 64) -> list[str]:
    """历史合格 IP 的邻域：运营商路由通常按 /24（v4）与 /64（v6）聚簇，
    邻居地址落到同一个优质 POP 的概率远高于全随机。"""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return []
    prefix = v4_prefix if addr.version == 4 else v6_prefix
    net = ipaddress.ip_network(f"{ip}/{prefix}", strict=False)
    return _sample_inside(net, per_net, rng)


def _segment_of(ip: str) -> str:
    """IPv4 取 /24，IPv6 取 /64 —— 运营商路由通常按这个粒度聚簇。"""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ""
    prefix = 24 if addr.version == 4 else 64
    return str(ipaddress.ip_network(f"{ip}/{prefix}", strict=False))


def segment_scan_candidates(history_ips: dict, config: dict, rng: random.Random) -> list[dict]:
    """把历史高信噪比网段「扫穿」。

    随机抽样在 /24 里命中 1~2 个就已经算运气好；既然已知某个 /24 出过好 IP，
    正确的做法是把这 254 个地址整段过一遍，而不是继续在别处撒网。
    这就是「深挖 IP」和「广撒网」的分界：预算花在已证明的网段内部。
    """
    nets = int(config["sampling"].get("segment_scan_networks", 0) or 0)
    per_net = int(config["sampling"].get("segment_scan_per_net", 128) or 128)
    if nets <= 0 or not history_ips:
        return []

    # 统计每个 /24 里出现过的合格 IP 数量，密度越高的网段越值得扫穿
    density: dict[str, list[str]] = {}
    for ip in history_ips:
        seg = _segment_of(ip)
        if seg:
            density.setdefault(seg, []).append(ip)
    ranked = sorted(density.items(), key=lambda kv: -len(kv[1]))[:nets]

    out: list[dict] = []
    for seg, known in ranked:
        try:
            net = ipaddress.ip_network(seg)
        except ValueError:
            continue
        if net.version != 4:
            continue
        pool = [str(net.network_address + i) for i in range(1, net.num_addresses - 1)]
        rng.shuffle(pool)
        for ip in pool[:per_net]:
            out.append({"ip": ip, "port": 443, "source": "segment_scan", "reason": seg, "remark": ""})
    return out


def build(config: dict, raw: dict, limit: int | None = None) -> dict:
    """返回 {"v4": [cand...], "v6": [cand...]}，每个 cand 带来源证据。"""
    sampling = config["sampling"]
    # 采样种子必须随时间变：固定 seed 会让每一轮抽到几乎相同的候选集
    # （历史邻域、官方段、段扫穿的 shuffle 全确定），榜单永远不变。
    # CFIP_SEED 显式设置时才用固定值（复现调试用）。
    import os as _os
    seed_val = _os.environ.get("CFIP_SEED") or config.get("seed") or int(time.time())
    rng = random.Random(int(seed_val))
    official_v4 = [ipaddress.ip_network(n) for n in raw["official_v4"]]
    official_v6 = [ipaddress.ip_network(n) for n in raw["official_v6"]]
    bgp_v4 = [ipaddress.ip_network(n) for n in raw["bgp_v4"]]
    bgp_v6 = [ipaddress.ip_network(n) for n in raw["bgp_v6"]]
    history_ips = raw["history"].get("ips", {})

    budget_v4 = sampling["max_candidates_v4"]
    budget_v6 = sampling["max_candidates_v6"]
    if limit:
        budget_v4 = min(budget_v4, limit)
        budget_v6 = min(budget_v6, limit // 2 or 1)

    cands: dict[str, dict] = {}

    def add(ip: str, source: str, reason: str = "", port: int = 443, remark: str = "") -> None:
        if ip in cands:
            return
        cands[ip] = {"ip": ip, "port": port, "source": source, "reason": reason, "remark": remark}

    # ---------- 1. 历史邻域（最高优先，占 65% 预算） ----------
    history_ratio = sampling["history_neighborhood_ratio"]
    hist_budget = int(budget_v4 * history_ratio)
    hist_items = [
        ip for ip, meta in sorted(
            history_ips.items(), key=lambda kv: kv[1].get("score", 0), reverse=True
        )
        if meta.get("family", 4) == 4
    ]
    per_net = max(2, sampling["history_neighborhood_size"] // max(1, len(hist_items) or 1))
    per_net = min(per_net, 16)
    added_hist = 0
    for ip in hist_items:
        if added_hist >= hist_budget:
            break
        for neighbor in _neighborhood(ip, rng, per_net):
            if added_hist >= hist_budget:
                break
            add(neighbor, "history_neighborhood", f"near {ip}")
            added_hist += 1
    log.info(f"history neighborhood: {added_hist} candidates from {len(hist_items)} known-good ips")

    # ---------- 2. 官方段（覆盖面主力） ----------
    per_official = sampling["per_official_range"]
    added_off = 0
    for net in official_v4:
        for ip in _sample_inside(net, per_official, rng):
            if len(cands) >= budget_v4 * 2:  # 给后续来源留空间，但也防爆
                break
            if not _in_any(ip, official_v4):
                continue
            add(ip, "official_ranges", str(net))
            added_off += 1
    log.info(f"official ranges: {added_off} candidates")

    # ---------- 2.5 近端段定向（HKG/SJC 落地段加权） ----------
    # 本线路实测：162.159.128/17、104.16/13、172.64/13、172.67/16、104.24/14
    # 落 HKG/SJC 的比例远高于其他段（edgetunnel 随机优选靠大段命中率吃到这批）。
    # 统一抽样时这些段只占 1/15 配额，稳定子集根本抽不到——单独加权深挖。
    near_ranges = [
        ipaddress.ip_network(n) for n in (
            "162.159.128.0/17", "104.16.0.0/13", "172.64.0.0/13",
            "172.67.0.0/16", "104.24.0.0/14",
        )
    ]
    near_budget = int(budget_v4 * float(sampling.get("near_range_ratio", 0.25)))
    added_near = 0
    for net in near_ranges:
        per = max(8, near_budget // max(1, len(near_ranges)))
        for ip in _sample_inside(net, per, rng):
            if added_near >= near_budget:
                break
            if not _in_any(ip, official_v4):
                continue
            add(ip, "near_range", str(net))
            added_near += 1
    log.info(f"near-range (HKG/SJC): {added_near} candidates")

    # ---------- 3. BGP 扩面（每前缀 1 个，扩大 colo 覆盖） ----------
    added_bgp = 0
    for net in bgp_v4:
        if len(cands) >= budget_v4 * 2.2:
            break
        for ip in _sample_inside(net, sampling["per_bgp_prefix"], rng):
            if _in_any(ip, official_v4) or _in_any(ip, bgp_v4):
                add(ip, "bgp_ris", str(net))
                added_bgp += 1
    log.info(f"bgp prefixes: {added_bgp} candidates")

    # ---------- 1.5 段扫穿（深挖已证明的 /24） ----------
    seg_items = segment_scan_candidates(history_ips, config, rng)
    # 限制入池数量：整段扫穿一次能产出几百个，全塞进去会把官方段/BGP 的入池配额挤没
    seg_items = seg_items[: max(16, int(budget_v4 * 0.8))]
    added_seg = 0
    for item in seg_items:
        if item["ip"] in cands:
            continue
        cands[item["ip"]] = item
        added_seg += 1
    log.info(f"segment scan: {added_seg} candidates from {config['sampling'].get('segment_scan_networks')} /24s")

    # ---------- 4. 社区种子（只当种子，限流） ----------
    added_seed = 0
    for seed in raw["seeds"]:
        if added_seed >= sampling["community_seed_cap"]:
            break
        ip = seed["ip"]
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            continue
        if addr.version != 4:
            continue
        add(ip, f"community:{seed.get('source', 'unknown')}", "seed", seed.get("port", 443), seed.get("remark", ""))
        added_seed += 1
    log.info(f"community seeds: {added_seed} candidates")

    # 按来源配额取样 —— 早期是「先到先得再截断」，结果排在最后的域名种子与社区种子
    # 在预算小的时候被整组砍掉，通道等于白做。改成每组给保底配额，剩余额度再按序补。
    groups: dict[str, list[dict]] = {"history": [], "segment": [], "official": [], "near": [], "bgp": [], "other": []}
    for c in cands.values():
        src = str(c.get("source") or "")
        if src.startswith("history"):
            groups["history"].append(c)
        elif src == "segment_scan":
            groups["segment"].append(c)
        elif src == "official_ranges":
            groups["official"].append(c)
        elif src == "near_range":
            groups["near"].append(c)
        elif src == "bgp_ris":
            groups["bgp"].append(c)
        else:
            groups["other"].append(c)

    quota = {
        # 历史/段扫穿是复读机（每一轮抽到同一批），近端段是唯一能挖出
        # HKG/SJC 低延迟落点的通道（客户端 188~218ms vs LAX 266~296ms）。
        "history": int(budget_v4 * 0.15),
        "segment": int(budget_v4 * 0.10),
        "official": int(budget_v4 * 0.20),
        "near": int(budget_v4 * 0.25),
        "bgp": int(budget_v4 * 0.10),
        "other": max(4, int(budget_v4 * 0.20)),
    }
    picked: list[dict] = []
    taken: set[str] = set()
    for key in ("near", "history", "segment", "official", "bgp", "other"):
        for c in groups[key][: quota[key]]:
            if c["ip"] in taken:
                continue
            taken.add(c["ip"])
            picked.append(c)
    # 剩余额度按 near → history → segment → official → bgp 的顺序补齐
    for key in ("near", "history", "segment", "official", "bgp", "other"):
        if len(picked) >= budget_v4:
            break
        for c in groups[key]:
            if len(picked) >= budget_v4:
                break
            if c["ip"] in taken:
                continue
            taken.add(c["ip"])
            picked.append(c)

    log.info("quota picked: " + ", ".join(f"{k}={min(len(v), quota[k])}" for k, v in groups.items() if v))
    v4_list = picked[:budget_v4]
    rng.shuffle(v4_list)

    # ---------- IPv6 单独走一套（不混池） ----------
    v6_cands: dict[str, dict] = {}
    v6_budget = budget_v6
    if v6_budget <= 0:
        # 明确关掉 IPv6（例如联通 v6 绕 LAX 时）就直接返回，省掉这半程开销
        return {"v4": v4_list, "v6": []}

    def add6(ip: str, source: str, reason: str = "") -> None:
        if ip not in v6_cands and len(v6_cands) < v6_budget:
            v6_cands[ip] = {"ip": ip, "port": 443, "source": source, "reason": reason, "remark": ""}

    # 社区种子优先：v6 官方段内只有极少数低位地址有服务（::1 / ::1001 / ::1111），
    # 均匀随机抽 /32 几乎必然落空；种子是各家实测过的可用地址，必须先入池。
    seed_v6: list[str] = []
    for seed in raw["seeds"]:
        ip = seed["ip"]
        try:
            if ipaddress.ip_address(ip).version == 6:
                seed_v6.append(ip)
                add6(ip, f"community:{seed.get('source', 'unknown')}", "seed")
        except ValueError:
            continue

    # 种子 /48 扩样：每个种子所在的 /48 是 Cloudflare 某个 POP 的实际服务子网，
    # 在子网内再抽低位地址，命中率远高于官方 /32 随机抽。
    seed_nets: dict[ipaddress.IPv6Network, int] = {}
    for ip in seed_v6:
        net = ipaddress.ip_network(ip + "/48", strict=False)
        seed_nets[net] = seed_nets.get(net, 0) + 1
    remaining = v6_budget - len(v6_cands)
    if seed_nets and remaining > 0:
        per_net = max(8, remaining // max(1, len(seed_nets)))
        for net in seed_nets:
            base = int(net.network_address)
            added = 0
            for _ in range(per_net * 3):  # 3 倍超采，去重后入池
                if added >= per_net or len(v6_cands) >= v6_budget:
                    break
                off = rng.randrange(1, 1 << 48)
                cand = str(ipaddress.IPv6Address(base + off))
                if cand not in v6_cands:
                    add6(cand, "seed_subnet_expansion", f"/48 {net}")
                    added += 1

    hist_v6 = [ip for ip, meta in history_ips.items() if meta.get("family") == 6]
    for ip in hist_v6[:32]:
        for neighbor in _neighborhood(ip, rng, 4):
            add6(neighbor, "history_neighborhood", f"near {ip}")

    def _sample_v6_low(net, count: int) -> list[str]:
        """v6 只在低位地址应答：先取已知模式（::1 / ::1001 / ::1111…），再在前 65536 个地址内抽。"""
        offsets: list[int] = [1, 0x1001, 0x1111, 0x2222, 0x1000, 0x2000, 0x3000, 0x4000, 2, 3]
        seen = set(offsets)
        while len(offsets) < count:
            off = rng.randrange(1, 65536)
            if off not in seen:
                seen.add(off)
                offsets.append(off)
        return [str(net.network_address + off) for off in offsets[:count] if off < net.num_addresses - 1]

    # 官方 v6 前缀按可达性排序：2400:3200::/32 在国内出口实测可达，
    # 2606:4700::/32 经常被出口黑洞（连接超时）。先采可达段，不够再补。
    def _v6_pref(net) -> int:
        s = str(net)
        if s.startswith("2400:3200"): return 0
        if s.startswith("2606:4700"): return 2
        return 1
    for net in sorted(official_v6, key=_v6_pref):
        per = max(2, v6_budget // max(1, len(official_v6)))
        if _v6_pref(net) == 0:
            per = max(per, v6_budget // 2)  # 可达段吃掉一半以上预算
        for ip in _sample_v6_low(net, per):
            add6(ip, "official_ranges", str(net))

    v6_list = list(v6_cands.values())
    rng.shuffle(v6_list)
    return {"v4": v4_list, "v6": v6_list}