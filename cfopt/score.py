"""评分与分桶层（Scorer）。

三网加减分、动态中性点、证据加成为本项目自行设计（详见 NOTICE.md）。

评分刻意做成「可解释 + 可调权重」，因为优选没有唯一正确答案：
有人要低延迟（打游戏），有人要吞吐（下载），有人只要能三网通。

分值构成（0~100）：
    score = 100 * Σ(w_i * norm_i) / Σ(w_i)
    norm_success = success_rate
    norm_latency = 1/(1+rtt/80)
    norm_speed   = min(1, MB/s / 20)
    norm_history = 历史因子（上轮分数、出现次数、72h 半衰的新鲜度）
    norm_china   = 1/(1+大陆三网 RTT/80)，无三网证据时取 0.5（中性，不奖不罚）
    再减去 jitter 惩罚

为什么三网无证据要取「中性 0.5」而不是 0：
CI 或海外机器跑的时候，三网探测经常因额度耗尽拿不到证据。
如果按 0 计分，所有 IP 会被无差别压低，排名失去意义；
按 0.5 计分，等价于「此人未参加考试，按平均分处理」，已验证者的优势依然体现。
三网项不用「加权平均」并入，而是单独做加减分（这是被实测教训改出来的）：
    早期版本把 china 项塞进加权平均的分母，结果出现过「被抽中验证反而掉分」的
    逆向激励 —— 只要 china_norm 低于自身其它项均值，分母一变大就直接掉。
    而且未验证者分母小，等于白拿高分。
    现在改成：
        S0   = 100 · Σ(其它四项 w·norm) / Σ(其它四项 w)   ← 不含三网的基础分
        Δ三网 = china_delta_per_norm · (china_norm − china_neutral)   ← 只有验证过才算
        score = S0 + Δ三网 + 证据加成 − 抖动惩罚
    未验证者 Δ = 0，严格中性：不因为「没测」而占便宜，也不因为「没测」而吃亏。
    验证过的，快就加分、慢就减分，方向一目了然。
"""
from __future__ import annotations

import ipaddress
import math
import time

from . import log


def latency_norm(rtt_ms: float | None) -> float:
    if rtt_ms is None or rtt_ms <= 0:
        return 0.0
    return 1.0 / (1.0 + rtt_ms / 80.0)


def speed_norm(mbps: float | None) -> float:
    if not mbps or mbps <= 0:
        return 0.0
    return min(1.0, mbps / 20.0)


def history_factor(ip: str, history: dict) -> float:
    rec = (history.get("ips") or {}).get(ip)
    if not rec:
        return 0.0
    seen = int(rec.get("seen_count", 1))
    last = float(rec.get("last_score", 0.0)) / 100.0
    freshness = 1.0
    ts = rec.get("last_seen")
    if ts:
        age_h = max(0.0, (time.time() - float(ts)) / 3600.0)
        freshness = math.exp(-age_h / 72.0)
    return min(1.0, 0.5 * last + 0.3 * min(1.0, seen / 5.0) + 0.2 * freshness)


def segment_of(ip: str) -> str:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ""
    prefix = 24 if addr.version == 4 else 64
    return str(ipaddress.ip_network(f"{ip}/{prefix}", strict=False))


def segment_density(items: list[dict]) -> dict[str, float]:
    """段信誉：同一个 /24（或 /64）里合格地址越多，说明这条路由整体越好。

    单点合格可能是运气（某个 IP 恰好被调度到好 POP），
    整段合格率高则说明运营商到 CF 的这段路由本身健康 —— 这是段级信号，
    比单 IP 的分数更能预测「下一轮它还会不会好」。
    """
    counts: dict[str, int] = {}
    for item in items:
        seg = segment_of(item["ip"])
        if seg:
            counts[seg] = counts.get(seg, 0) + 1
    if not counts:
        return {}
    top = max(counts.values())
    return {seg: (n / top if top else 0.0) for seg, n in counts.items()}


def score_all(candidates: list[dict], config: dict, history: dict) -> list[dict]:
    w = config["score"]
    min_rate = float(config["probe"]["min_success_rate"])
    w_success = float(w["w_success"])
    w_latency = float(w["w_latency"])
    w_speed = float(w["w_speed"])
    w_history = float(w["w_history"])
    # 三网走独立加减分，不再进入归一化分母
    max_rtt = float((config.get("probe") or {}).get("max_rtt_ms") or 0)
    # 门槛自适应：配置值是「以正常链路为前提」定的（大陆直连 HKG 30~60ms）。
    # 一旦这条链路整体绕远（例如联通 IPv6 落到 LAX，实测 200ms 起），
    # 固定门槛会把全部候选一刀砍光 —— 输出 0 个对谁都没意义。
    # 这里检测「本轮最快的地址都过不了门槛」，就按最快值的 1.5 倍放宽并告警。
    conns_all = sorted(
        float(c["connect_ms"]) for c in candidates
        if c.get("connect_ms") is not None and c.get("colo")
    )
    if max_rtt and conns_all and conns_all[0] > max_rtt:
        # 1.35 倍而不是 1.5：1.5 会把「客户端实测 900ms+」的尾部放进来，
        # 榜单前排质量被拖垮；1.35 仍能保住链路整体绕远时的存活率。
        auto = min(conns_all[0] * 1.35, 900.0)
        log.warn(
            f"RTT 门槛 {max_rtt:.0f}ms 比本轮最快地址还小（最快 {conns_all[0]:.0f}ms），"
            f"说明这条出口整体绕远，门槛自动放宽到 {auto:.0f}ms"
        )
        max_rtt = auto
    speed_min = float((config.get("probe") or {}).get("speed_min_mbps") or 0)
    # 速度门槛同样要自适应（与上面 RTT 门槛同一套逻辑）：门槛是按「正常链路」
    # 定的，一旦这条出口整体绕远（如联通 IPv6 落 LAX，整轮测速只有 1~3Mbps），
    # 瓶颈在链路而不是单个地址，固定门槛会把测过速的候选全部误杀。
    # 检测到「本轮最快的测速地址都够不到门槛」就按比例放宽并告警。
    # 注意：speed_mbps 为 None 表示「没进 L4 top_n、没测速」，不参与门槛也不参与比较。
    tested_speeds = [
        float(c["speed_mbps"]) for c in candidates
        if c.get("speed_mbps") is not None
    ]
    if speed_min and tested_speeds and max(tested_speeds) < speed_min:
        auto = max(tested_speeds) * 0.6
        log.warn(
            f"速度门槛 {speed_min:.1f}Mbps 比本轮最快测速还高（最快 {max(tested_speeds):.1f}Mbps），"
            f"说明瓶颈在链路而不是地址，门槛自动放宽到 {auto:.1f}Mbps"
        )
        speed_min = auto
    w_base = w_success + w_latency + w_speed + w_history
    delta_per_norm = float(w.get("china_delta_per_norm", 15.0))
    china_neutral = float(w.get("china_neutral", 0.35))

    seg_norm = segment_density(candidates)
    segment_bonus = float(w.get("segment_bonus", 0.0))
    loss_penalty = float(w.get("loss_penalty", 0.0))
    p95_penalty = float(w.get("p95_penalty", 0.0))
    streak_bonus = float(w.get("streak_bonus", 0.0))
    drift_penalty = float(w.get("colo_drift_penalty", 0.0))
    port_bonus_w = float(w.get("port_redundancy_bonus", 0.0))

    scored: list[dict] = []
    dropped_rtt = 0
    dropped_speed = 0
    dropped_stability = 0
    for c in candidates:
        if c.get("success_rate", 0) < min_rate or not c.get("colo"):
            continue
        # 稳定性硬门槛（对标 VPS789：丢包权重最高）：6 轮里挂 2 次以上、
        # 抖动 >200ms、p95 > 中位数 2.2 倍的地址，用户端必然「时快时慢」，
        # 只扣分不够，必须直接淘汰。
        if float(c.get("loss_rate") or 0.0) > float(w.get("max_loss_rate", 0.34)):
            dropped_stability += 1
            continue
        if float(c.get("jitter_ms") or 0.0) > float(w.get("max_jitter_ms", 200.0)):
            dropped_stability += 1
            continue
        _p50, _p95 = float(c.get("connect_ms") or 0), float(c.get("p95_ms") or 0)
        if _p50 and _p95 and _p95 > _p50 * float(w.get("max_p95_ratio", 2.2)):
            dropped_stability += 1
            continue
        # RTT 硬门槛：大陆直连 HKG 正常 30~60ms，超过 150ms 基本就是绕路，
        # 这类地址带宽再好，交互体验也是灾难（握手/首包全按这个延迟走）。
        if max_rtt and float(c.get("connect_ms") or 99999) > max_rtt:
            dropped_rtt += 1
            continue
        # 速度只做门槛：低于门槛的不要，但不拿它当排序主力 ——
        # 「高带宽远距离 POP」正是把榜单带偏的头号陷阱。
        # 注意：speed_mbps 为 None 表示「没进 L4 top_n、没测速」，不参与门槛。
        if speed_min and c.get("speed_mbps") is not None and float(c["speed_mbps"]) < speed_min:
            dropped_speed += 1
            continue
        # 延迟主口径永远是本地实测：本项目终极目标是「这台联通机器上能用」，
        # Globalping 探针不在用户线路上（实测 CU-185ms-SEA 在用户客户端是
        # 291~1627ms、零吞吐）。china_rtt 只在下面做小额加减分，不许覆盖本地。
        lat = latency_norm(c.get("connect_ms"))
        spd = speed_norm(c.get("speed_mbps")) if c.get("speed_mbps") is not None else None
        hist = history_factor(c["ip"], history)
        base_sum = (
            w_success * float(c.get("success_rate", 0))
            + w_latency * lat
            + w_history * hist
        )
        w_used = w_base
        if spd is not None:
            base_sum += w_speed * spd
        else:
            # 没测速的不奖不罚：从分母里拿掉速度项
            w_used -= w_speed
        raw = 100.0 * base_sum / w_used if w_used > 0 else 0.0

        # 目标边缘节点定向：想落 HKG/NRT 的用户，让这些 colo 的地址优先
        preferred_colos = set((config.get("targets") or {}).get("preferred_colos") or [])
        if preferred_colos and (c.get("colo") or "") in preferred_colos:
            raw += float(w.get("colo_bonus", 4.0))

        china = None
        if c.get("china_verified") and c.get("china_rtt_ms"):
            china = latency_norm(float(c["china_rtt_ms"]))
            raw += delta_per_norm * (china - china_neutral)
            # 联通专属信号（本项目终极目标 = 联通本地可用）：CU 延迟直接进主分，
            # 而不是只靠三网中位数的 china_rtt。CU < 200ms 给满分线性加成，
            # CU 落近 POP（HKG/NRT/SIN）再加分，落远 POP（LAX/SJC）扣分。
            cu = (c.get("carriers") or {}).get("CU") or {}
            if cu.get("rtt_ms"):
                cu_rtt = float(cu["rtt_ms"])
                cu_norm = max(0.0, 1.0 - cu_rtt / float(w.get("cu_neutral", 200.0)))
                raw += float(w.get("cu_delta_per_norm", 25.0)) * cu_norm
                raw += float(w.get("cu_bonus", 8.0)) if c.get("china_verified") else 0.0
                cu_colo = str(cu.get("colo") or "").upper()
                if cu_colo in set(w.get("cu_near_colos") or []):
                    raw += float(w.get("china_colo_bonus", 6.0))
                elif cu_colo in set(w.get("far_colos") or []):
                    raw -= float(w.get("cu_far_penalty", 6.0))
            # 大陆探针看到的落地 POP：近 POP（HKG/NRT/SIN）加分，远 POP（LAX/SJC）减分。
            # 本地出口看不到这个维度，Globalping 的 trace body 里有 colo=。
            near = set(w.get("near_colos") or [])
            far = set(w.get("far_colos") or [])
            hit_colos = {
                str(v.get("colo") or "").upper()
                for v in (c.get("carriers") or {}).values()
                if isinstance(v, dict) and v.get("colo")
            }
            if hit_colos & near:
                raw += float(w.get("china_colo_bonus", 6.0))
            elif hit_colos and hit_colos <= far:
                raw -= float(w.get("china_colo_far_penalty", 6.0))
        jitter_pen = float(w.get("jitter_penalty", 0.6)) * min(1.0, float(c.get("jitter_ms") or 0) / 120.0)
        # 长尾惩罚：p95 相对中位数的恶化程度，比单纯看中位数更接近真实卡顿感
        p50 = float(c.get("connect_ms") or 0)
        p95 = float(c.get("p95_ms") or 0)
        tail_pen = p95_penalty * min(1.0, max(0.0, p95 - p50) / max(50.0, p50)) if p95 and p50 else 0.0
        # 丢包惩罚：6 轮里挂 1~2 次，实际使用就会出现「时快时慢」
        loss_pen = loss_penalty * min(1.0, float(c.get("loss_rate") or 0.0))
        # 段信誉加成：整段都健康的地址，下一轮继续好的概率明显更高
        seg_score = seg_norm.get(segment_of(c["ip"]), 0.0)
        # 连续进榜加成：跨轮 streak，衡量的是「稳定性」而不是「这一轮跑分」
        rec = (history.get("ips") or {}).get(c["ip"]) or {}
        streak = int(rec.get("streak", 0) or 0)
        streak_score = min(1.0, streak / 5.0)
        # colo 漂移惩罚：历史落点换过 3 个以上 POP 的地址，体验不可预期
        hist_colos = rec.get("colos") or {}
        drift = len([k for k, v in hist_colos.items() if int(v or 0) >= 1])
        drift_pen = drift_penalty * min(1.0, max(0, drift - 1) / 2.0)
        # 端口冗余加成：多个端口都能通，说明这条路径没有针对单端口的强 QoS
        alive_ports = len(c.get("ports_alive") or [])
        port_score = min(1.0, max(0, alive_ports - 1) / 2.0)
        # 证据加成：有大陆真实探针背书的地址，可用性置信度高于"只在本机测过"的，
        # 给一个小额正分，避免"测出来中等"反而输给"从没测过"。
        bonus = float(w.get("china_evidence_bonus", 2.0)) if c.get("china_verified") else 0.0
        # 未测速罚分：没进 L4 top_n 的地址速度完全未知，不能和实测过的平起平坐，
        # 否则榜单前排被「只测过 RTT」的地址占据，用户端实际吞吐拉胯。
        untested_pen = float(w.get("untested_penalty", 3.0)) if c.get("speed_mbps") is None else 0.0
        score = max(0.0, raw - jitter_pen - tail_pen - loss_pen - drift_pen - untested_pen
                   + segment_bonus * seg_score + streak_bonus * streak_score
                   + port_bonus_w * port_score + bonus)
        out = dict(c)
        out["score"] = round(score, 2)
        out["latency_norm"] = round(lat, 3)
        out["speed_norm"] = round(spd, 3) if spd is not None else None
        out["history_factor"] = round(hist, 3)
        out["china_norm"] = round(china, 3) if china is not None else None
        out["segment"] = segment_of(c["ip"])
        out["segment_score"] = round(seg_score, 3)
        out["streak"] = streak
        out["tail_penalty"] = round(tail_pen, 2)
        out["loss_penalty_applied"] = round(loss_pen, 2)
        out["colo_drift"] = drift
        out["colo_drift_penalty"] = round(drift_pen, 2)
        out["port_redundancy"] = alive_ports
        scored.append(out)

    # 同分时三网已验证者优先，让订阅里靠前的地址都有大陆证据
    scored.sort(key=lambda x: (
        -x["score"], -int(bool(x.get("china_verified"))), x.get("connect_ms") or 9999
    ))
    untested = sum(1 for c in candidates if c.get("speed_mbps") is None)
    log.info(f"scored {len(scored)}/{len(candidates)}（RTT 超门槛 {dropped_rtt}、"
             f"速度不足 {dropped_speed}、稳定性淘汰 {dropped_stability}、未测速 {untested}）")
    return scored


def bucketize(scored: list[dict]) -> dict:
    """按 colo 分桶：Anycast 下「全国第一」是伪概念，按边缘节点分桶才有用。"""
    buckets: dict[str, list[dict]] = {}
    for item in scored:
        buckets.setdefault(item.get("colo") or "UNKNOWN", []).append(item)
    for key in buckets:
        buckets[key].sort(key=lambda x: -x["score"])
    log.info("colo buckets: " + ", ".join(f"{k}:{len(v)}" for k, v in sorted(buckets.items())))
    return buckets


def carrier_buckets(scored: list[dict]) -> dict:
    """按运营商分档：必须同时有大陆探针证据 **和** 本地实测速度。

    只凭 Globalping 证据进档的地址，用户客户端实测曾出现 1627ms / 零吞吐
    （探针不在用户线路上）。本地没测过速度的地址进不了运营商档。
    """
    out: dict[str, list[dict]] = {"CM": [], "CU": [], "CT": []}
    for item in scored:
        if item.get("speed_mbps") is None:
            continue
        for carrier in item.get("carrier_qualified") or []:
            if carrier in out:
                out[carrier].append(item)
    for carrier in out:
        def _key(x, c=carrier) -> float:
            v = (x.get("carriers") or {}).get(c) or {}
            return float(v.get("rtt_ms") or 9999)

        out[carrier].sort(key=_key)
        if out[carrier]:
            log.info(f"carrier {carrier}: {len(out[carrier])} qualified")
    return out