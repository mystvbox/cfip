"""L5：中国大陆三网真实探针（Globalping）。

方法论出处：探针请求体与 fl=/colo= 合格判据沿用 rsmfcs/cf-IP 的做法（独立实现，详见 NOTICE.md）。

这一层直接吸收 cf-IP 的做法，原因是它无可替代：
L1~L4 全部在你自己的机器/CI 上跑，看到的只有「你这台机器到 CF 的边缘」，
而 Cloudflare 是 Anycast —— 同一个 IP 在移动、联通、电信会落到完全不同的 POP。
所以「对全国用户都好」的 IP 必须由三网真实探针分别度量。

实现要点（每条都对应一个踩过的坑）：
1. 一次测量只打一个 target IP，`locations` 请求多个大陆探针（多 ASN），
   事后按探针 ASN / network 名判运营商，而不是「指定运营商」—— 接口本身没这参数。
2. 合格判据不是 200 就算：必须响应体同时出现 `fl=` 与 `colo=`，
   否则可能只是一个中间设备伪造的 200。
3. 测量是异步的（创建返回 202），必须轮询到 `finished`；超时就当没有证据，
   绝不用「没结果」冒充「不合格」。
4. 额度是硬约束：调用方给 budget，用完就停，返回「未验证」，评分对此保持中性。
"""
from __future__ import annotations

import json
import os
import statistics
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

from . import log

API = "https://api.globalping.io/v1"

# 常见中国大陆运营商 ASN（命中不了就退回 network 名关键字）
CARRIER_ASN = {
    "CM": {56040, 56041, 56042, 56044, 56046, 56047, 56048, 24400, 132525, 9808, 17816},
    # 联通系 ASN 补全：4837 是联通骨干（169 网），4808/4809/4811/4815/4847 是各地联通，
    # 17621~17623 是联通宽带接入，9929 是 CNCN（联通集团）。早先只列了少数几个，
    # 导致探针明明返回了联通结果却被当成「非运营商」丢弃，cu.txt 恒空。
    "CU": {4808, 4809, 4811, 4812, 4815, 4816, 4837, 4847, 9929, 17621, 17622, 17623, 17816, 24547},
    "CT": {4134, 4809, 4812, 4816, 23724, 58466, 58541, 58542, 58543, 134238},
}
CARRIER_KEYWORDS = {
    "CM": ("china mobile", "cmcc", "chinamobile", "mobile"),
    "CU": ("china unicom", "unicom", "cucc", "chinaunicom", "china 169", "cnnic", "china169"),
    "CT": ("china telecom", "telecom", "chinanet", "ctcc"),
}


def carrier_of(asn: int, network: str) -> str:
    asn = int(asn or 0)
    for carrier, asns in CARRIER_ASN.items():
        if asn in asns:
            return carrier
    net = (network or "").lower()
    for carrier, words in CARRIER_KEYWORDS.items():
        for word in words:
            if word not in net:
                continue
            # "mobile" 关键字太宽，排除 "mobile teleSystems" 这类非中国运营商
            if word == "mobile" and "tele" in net and "china" not in net:
                break
            return carrier
    return ""


def _request(path: str, token: str = "", method: str = "GET", body: dict | None = None, timeout: float = 20.0) -> dict:
    headers = {"User-Agent": "CFIP-Forge/1.0", "Accept": "application/json"}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(API + path, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


# 按运营商定向的探针 ASN：随机大陆探针里联通占比太低（实测 20 个探针仅 4 个联通），
# 直接按 ASN 指定，每次测量锁定三网各若干探针，联通命中率从「碰运气」变成「必有」。
CARRIER_PROBE_ASNS = {
    "CU": [4837, 17621],   # 联通 169 骨干 + 联通宽带接入
    "CT": [4134],          # 电信 Chinanet
    "CM": [56048, 56041],  # 移动
}


def create_measurement(ip: str, probes: int, token: str, timeout: float = 15.0) -> str:
    per_carrier = max(2, probes // 4)
    locations = [
        {"country": "CN", "asn": asn, "limit": per_carrier}
        for asn_list in CARRIER_PROBE_ASNS.values()
        for asn in asn_list
    ]
    # 剩余名额用通用大陆探针兜底（覆盖没列入的联通/移动子 ASN）
    locations.append({"country": "CN", "limit": max(2, probes - per_carrier * 5)})
    body = {
        "type": "http",
        "target": ip,
        "locations": locations,
        "measurementOptions": {
            "protocol": "HTTPS",
            "port": 443,
            "request": {"host": "www.cloudflare.com", "path": "/cdn-cgi/trace", "method": "GET"},
        },
        "inProgressUpdates": False,
    }
    payload = _request("/measurements", token=token, method="POST", body=body, timeout=timeout)
    return str(payload.get("id") or "")


def wait_measurement(mid: str, token: str, timeout_s: float = 45.0) -> dict | None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        time.sleep(1.5)
        try:
            payload = _request(f"/measurements/{mid}", token=token, timeout=12)
        except Exception:
            continue
        status = str(payload.get("status") or "")
        if status and status != "in-progress":
            return payload
    return None


def parse_results(payload: dict) -> dict:
    """把一次测量的所有探针结果聚合成 {CM: {...}, CU: {...}, CT: {...}}。"""
    out: dict[str, dict] = {}
    for item in payload.get("results") or []:
        probe = item.get("probe") or {}
        carrier = carrier_of(probe.get("asn"), str(probe.get("network") or ""))
        if not carrier:
            continue
        result = item.get("result") or {}
        body = str(result.get("rawBody") or "")
        timings = result.get("timings") or {}
        tcp = timings.get("tcp")
        ok = (
            result.get("status") == "finished"
            and 200 <= int(result.get("statusCode") or 0) < 400
            and "fl=" in body
            and "colo=" in body
            and tcp is not None
        )
        colo = ""
        for line in body.splitlines():
            if line.startswith("colo="):
                colo = line.split("=", 1)[1].strip()[:3].upper()
        slot = out.setdefault(carrier, {"rtt": [], "ok": 0, "total": 0, "colo": "", "asn": probe.get("asn")})
        slot["total"] += 1
        if ok:
            slot["ok"] += 1
            slot["rtt"].append(float(tcp))
            if colo:
                slot["colo"] = colo
    summary = {}
    for carrier, slot in out.items():
        rtts = slot["rtt"]
        summary[carrier] = {
            "ok": slot["ok"],
            "total": slot["total"],
            "rtt_ms": round(statistics.median(rtts), 1) if rtts else None,
            "colo": slot["colo"],
            "asn": slot["asn"],
        }
    return summary


def measure_one(ip: str, config: dict) -> dict:
    cfg = config.get("china_probe") or {}
    token = os.environ.get(str(cfg.get("token_env") or "GLOBALPING_TOKEN"), "").strip()
    probes = int(cfg.get("probes_per_ip") or 4)
    wait_s = float(cfg.get("wait_seconds") or 45)
    retries = int(cfg.get("retries") or 2)
    for attempt in range(retries + 1):
        try:
            mid = create_measurement(ip, probes, token)
            if not mid:
                return {"ok": False, "reason": "create_failed"}
            payload = wait_measurement(mid, token, wait_s)
            if payload is None:
                return {"ok": False, "reason": "timeout"}
            carriers = parse_results(payload)
            if not carriers:
                return {"ok": False, "reason": "no_cn_probe"}
            return {"ok": True, "carriers": carriers}
        except urllib.error.HTTPError as exc:
            # 429 是匿名额度的常态：退避重试，别一轮全放弃
            if exc.code == 429 and attempt < retries:
                time.sleep(3.0 * (attempt + 1))
                continue
            return {"ok": False, "reason": f"http_{exc.code}"}
        except Exception as exc:
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            return {"ok": False, "reason": f"{type(exc).__name__}"}
    return {"ok": False, "reason": "retries_exhausted"}


def pick_targets(candidates: list[dict], budget: int, mode: str = "diverse") -> list[dict]:
    """挑选要送进三网探测的地址。

    这一步比想象中重要：如果直接在 GitHub Actions（美国机器）上按本地 RTT 排序取前 N，
    选出来的全是"美西最快"的节点，和中国用户的体验基本无关。
    `diverse` 模式按 colo 轮询取样，保证候选覆盖多个边缘 POP，
    让大陆探针去决定「哪个 POP 对国内真的快」，而不是让美国机器替你做决定。
    """
    if budget <= 0:
        return []
    if mode == "sequential":
        return candidates[:budget]

    # top_diverse（默认）：先按「预估质量」取一个大池子，再在池子内按 colo 轮询。
    # 只做 colo 轮询（diverse）会把预算分给同一 colo 里靠后的地址；
    # 只按分数取（sequential）又会全押在一个 POP。先筛池子再跨 POP 才两头兼顾。
    if mode == "top_diverse":
        # 有预评分就按预评分排（与最终排名同口径），否则退回成功率/延迟/速度
        ranked = sorted(
            candidates,
            key=lambda c: (
                # 本地已测速优先：三网验证只给「本地已证明能跑」的地址，
                # 避免预算花在本地没测过速度、用户端大概率零吞吐的地址上
                0 if c.get("speed_mbps") is not None else 1,
                -float(c.get("score") or 0),
                -float(c.get("success_rate") or 0),
                float(c.get("connect_ms") or 9999),
                -float(c.get("speed_mbps") or 0),
            ),
        )
        candidates = ranked[: max(budget * 3, budget)]

    groups: dict[str, list[dict]] = {}
    for c in candidates:
        groups.setdefault(c.get("colo") or "UNKNOWN", []).append(c)
    for key in groups:
        groups[key].sort(key=lambda x: (-x.get("success_rate", 0), x.get("connect_ms") or 9999))
    out: list[dict] = []
    depth = 0
    while len(out) < budget:
        added = False
        for key in sorted(groups):
            bucket = groups[key]
            if depth < len(bucket) and len(out) < budget:
                out.append(bucket[depth])
                added = True
        if not added:
            break
        depth += 1
    return out


def probe_china(candidates: list[dict], config: dict) -> list[dict]:
    """只对排名靠前的若干个地址做三网度量，额度用完即停。"""
    cfg = config.get("china_probe") or {}
    if not cfg.get("enabled"):
        log.info("L5 china probe disabled")
        return candidates
    budget = int(cfg.get("budget") or 12)
    token = os.environ.get(str(cfg.get("token_env") or "GLOBALPING_TOKEN"), "").strip()
    if not token:
        log.warn("L5 无 GLOBALPING_TOKEN，匿名额度很小，仅验证极少量地址")
        # 匿名额度约每小时 10 次测量：预算过大只会白白吃 429 重试，宁可少测几个测准
        budget = min(budget, 12)

    targets = pick_targets(candidates, budget, str(cfg.get("target_selection") or "diverse"))
    targeted = {c["ip"] for c in targets}
    log.step(f"L5 china probe: {len(targets)} ips (budget={budget}, token={'yes' if token else 'no'})")

    results: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=int(cfg.get("concurrency") or 4)) as pool:
        futures = {pool.submit(measure_one, c["ip"], config): c["ip"] for c in targets}
        for idx, fut in enumerate(as_completed(futures), 1):
            ip = futures[fut]
            try:
                results[ip] = fut.result()
            except Exception as exc:
                results[ip] = {"ok": False, "reason": str(exc)}
            r = results[ip]
            if r.get("ok"):
                brief = ", ".join(f"{k}:{v['rtt_ms']}ms" for k, v in r["carriers"].items())
                log.info(f"  [{idx}/{len(targets)}] {ip} -> {brief}")
            else:
                log.info(f"  [{idx}/{len(targets)}] {ip} -> {r.get('reason')}")

    # 第二轮：429/超时失败的地址再补测一次。预算 128 时失败是常态
    # （匿名额度尤其如此），一轮全放弃等于白白浪费候选。
    failed = [ip for ip, r in results.items() if not r.get("ok")]
    if failed:
        log.info(f"retry pass: {len(failed)} failed ips")
        with ThreadPoolExecutor(max_workers=int(cfg.get("concurrency") or 4)) as pool:
            futures2 = {pool.submit(measure_one, ip, config): ip for ip in failed}
            for fut in as_completed(futures2):
                ip = futures2[fut]
                try:
                    r2 = fut.result()
                except Exception as exc:
                    r2 = {"ok": False, "reason": str(exc)}
                if r2.get("ok"):
                    results[ip] = r2

    out: list[dict] = []
    for cand in candidates:
        item = dict(cand)
        if cand["ip"] not in targeted:
            item.update({"carriers": {}, "carrier_qualified": [], "china_rtt_ms": None,
                         "china_verified": False, "china_reason": "over_budget"})
            out.append(item)
            continue
        r = results.get(cand["ip"])
        if r and r.get("ok"):
            carriers = r["carriers"]
            item["carriers"] = carriers
            item["carrier_qualified"] = sorted(k for k, v in carriers.items() if v.get("ok"))
            rtts = [v["rtt_ms"] for v in carriers.values() if v.get("rtt_ms")]
            item["china_rtt_ms"] = round(statistics.median(rtts), 1) if rtts else None
            item["china_verified"] = True
        else:
            item["carriers"] = {}
            item["carrier_qualified"] = []
            item["china_rtt_ms"] = None
            item["china_verified"] = False
            item["china_reason"] = (r or {}).get("reason", "skipped")
        out.append(item)

    verified = sum(1 for c in out if c.get("china_verified"))
    log.info(f"L5 verified {verified}/{len(out)} ips have mainland evidence")
    return out