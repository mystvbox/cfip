"""探测层（Ladder Validator）。

方法论出处：L3 的 DNS-Pin + 固定响应体校验借鉴 byJoey/cfnew-panel；L4 吞吐测速思路借鉴 XIU2/CloudflareSpeedTest（均独立实现，详见 NOTICE.md）。

漏斗分层，每层只淘汰「已经确定不合格」的，尽量把贵的探测留到最后：

  L0 合法性   公网地址 / 地址族 / 端口白名单（cfnew 的端口白名单思想）
  L1 连通     TCP + TLS(SNI) + HTTP 200 + 响应体含 fl= / colo=   ← 证明「这是 CF 边缘」
              + colo 黑白名单：落到 BOM/MAA/DEL/AMS/FRA 这类远距离 POP 的直接淘汰
  L2 稳定     多轮重复，成功率 < min_success_rate 淘汰
  L3 业务     把连接 DNS-Pin 到该 IP 后访问「自己的 Worker」，响应体必须等于 hello
              （cfnew 的做法：能连 CF ≠ 能到你的 Worker，这一层专门拦这一问题）
  L4 吞吐     Range 下载 N 字节，算 MB/s（XIU2 CFST 的下载测速思想）
  L5 分网     大陆三网真实探针（cf-IP 的 Globalping 思路，可选）

关键取舍：L1 的响应体校验必须看 `fl=` 和 `colo=` 两个字段都出现才认，
只回 200 不够——有些中间设备会伪造 200。
"""
from __future__ import annotations

import asyncio
import math
import ssl
import statistics
from typing import Any

from . import log

TLS_PORTS = {443, 2053, 2083, 2087, 2096, 8443}
PLAIN_PORTS = {80, 8080, 8880, 2052, 2082, 2086, 2095}


def make_ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.set_ciphers("DEFAULT:@SECLEVEL=1")
    ctx.check_hostname = False  # 只做握手与 SNI 探测，证书校验交给上层业务
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


async def http_probe(
    ip: str,
    port: int,
    sni: str,
    host_header: str,
    path: str,
    timeout: float,
    ctx: ssl.SSLContext,
    ua: str,
    extra_headers: str = "",
    max_body: int = 8192,
    method: str = "GET",
) -> dict:
    """连到指定 IP、用指定 SNI/Host 发一次 HTTP 请求。返回耗时与响应。"""
    loop = asyncio.get_running_loop()
    result: dict[str, Any] = {
        "ok": False, "connect_ms": None, "first_byte_ms": None, "total_ms": None,
        "status": 0, "body": "", "colo": "", "fl": "", "error": "",
    }
    t0 = loop.time()
    writer = None
    try:
        use_tls = port in TLS_PORTS
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(ip, port, ssl=ctx if use_tls else None, server_hostname=sni if use_tls else None),
            timeout,
        )
        result["connect_ms"] = (loop.time() - t0) * 1000
        req = (
            f"{method} {path} HTTP/1.1\r\n"
            f"Host: {host_header}\r\n"
            f"User-Agent: {ua}\r\n"
            f"Accept: */*\r\n"
            f"Connection: close\r\n"
            f"{extra_headers}\r\n"
        )
        t1 = loop.time()
        writer.write(req.encode())
        await writer.drain()

        raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout)
        result["first_byte_ms"] = (loop.time() - t1) * 1000
        head, _, rest = raw.partition(b"\r\n\r\n")
        lines = head.decode("iso-8859-1", "replace").split("\r\n")
        parts = lines[0].split(" ")
        result["status"] = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
        body = rest
        while len(body) < max_body:
            chunk = await asyncio.wait_for(reader.read(4096), timeout)
            if not chunk:
                break
            body += chunk
        result["total_ms"] = (loop.time() - t0) * 1000
        text = body.decode("utf-8", "replace")
        result["body"] = text
        for line in text.splitlines():
            if line.startswith("colo="):
                result["colo"] = line.split("=", 1)[1].strip()[:3].upper()
            elif line.startswith("fl="):
                result["fl"] = line.split("=", 1)[1].strip()[:8]
        result["ok"] = result["status"] == 200
    except asyncio.TimeoutError:
        result["error"] = "timeout"
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        if writer is not None:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass
    return result


async def _one_stream(ip: str, port: int, timeout: float, ctx: ssl.SSLContext, ua: str,
                      nbytes: int, duration: float) -> tuple[int, float]:
    """单条流：固定时长窗口内尽量多下，返回 (字节数, 实际窗口时长)。

    按固定字节量测速在本项目链路（0.4Mbps 级）下必然超时截断——
    CFST 用的是 -dt 时长窗口：10 秒内下多少算多少，速率 = 字节/窗口。

    两个必须带的头：speed.cloudflare.com 对缺 Referer 的请求直接 403
    （v2rayN #9071 同款坑）；UA 不能带 CFIP-Forge 字样，会被边缘拦。
    """
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    deadline = t0 + max(1.0, duration)
    got = 0
    writer = None
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(ip, port, ssl=ctx if port in TLS_PORTS else None,
                                    server_hostname="speed.cloudflare.com"),
            timeout,
        )
        req = (
            f"GET /__down?bytes={int(nbytes)} HTTP/1.1\r\nHost: speed.cloudflare.com\r\n"
            f"User-Agent: {ua}\r\nAccept: */*\r\n"
            f"Referer: https://speed.cloudflare.com/\r\n"
            f"Connection: close\r\n\r\n"
        )
        writer.write(req.encode())
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout)
        if b" 200 " not in head.split(b"\r\n")[0]:
            return 0, loop.time() - t0
        while got < nbytes and loop.time() < deadline:
            remain = deadline - loop.time()
            if remain <= 0:
                break
            chunk = await asyncio.wait_for(reader.read(65536), min(timeout, remain + 0.5))
            if not chunk:
                break
            got += len(chunk)
        return got, loop.time() - t0
    except Exception:
        return got, loop.time() - t0
    finally:
        if writer is not None:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass


async def speed_probe(ip: str, port: int, sni: str, timeout: float, ctx: ssl.SSLContext,
                      ua: str, nbytes: int, streams: int = 4, duration: float = 5.0) -> dict:
    """L4：多流并发、固定时长窗口测「总吞吐」。

    单流测出来的数字不代表实际体验：CF 对单连接有窗口/拥塞限制，
    下载、看视频、多任务同时跑时，决定体验的是多流并发能力。
    所以这里并发开 N 条流，在同一时长窗口内统计总字节，才是能反映真实带宽的数。
    """
    streams = max(1, int(streams))
    per = max(65536, nbytes // streams)
    results = await asyncio.gather(*[
        _one_stream(ip, port, timeout, ctx, ua, per, duration) for _ in range(streams)
    ])
    total = sum(b for b, _ in results)
    # 窗口时长取最长的一条流（窗口边界对齐的近似），避免单流早断把速率算高
    span = max((t for _, t in results), default=0.0)
    if span <= 0 or total <= 0:
        return {"speed_mbps": 0.0, "bytes": total, "streams": streams, "error": "empty"}
    return {
        "speed_mbps": round(total / span / 1e6, 3),
        "bytes": total,
        "streams": streams,
        "error": "",
    }


async def tcp_connect_ms(ip: str, port: int, timeout: float) -> float | None:
    """纯 TCP 握手延迟（CFST 的 TCPing 口径，与客户端测速延迟一致）。

    open_connection 带 ssl 时返回时刻含一次 TLS 握手，在 200ms RTT 的链路上
    会虚增约一个 RTT（实测 359~453ms vs 客户端 200~306ms）。
    延迟主口径必须用纯 TCP 时间，否则排序被 TLS 噪声淹没。
    """
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    try:
        _reader, writer = await asyncio.wait_for(asyncio.open_connection(ip, port), timeout)
        ms = (loop.time() - t0) * 1000
        writer.close()
        await writer.wait_closed()
        return ms
    except Exception:
        return None


async def validate_batch(
    candidates: list[dict],
    config: dict,
    stage: str,
    ssl_ctx: ssl.SSLContext,
    rounds: int,
) -> list[dict]:
    """对一批候选跑「端口矩阵 → 最优端口长尾稳定性」。

    为什么先测端口矩阵：
    国内对 443 的 QoS/限速非常常见，同一个 IP 换到 2053/8443/2083 常常立刻通畅。
    edgetunnel 那类项目靠「优选域名 + 客户端换端口」绕开，我们既然只做 IP，
    就要把「IP×端口」当成一个组合去评，而不是只认 443。
    """
    probe_cfg = config["probe"]
    targets = config["targets"]
    timeout = float(probe_cfg["timeout_seconds"])
    matrix_timeout = float(probe_cfg.get("port_matrix_timeout", 2.0))
    concurrency = int(probe_cfg["concurrency"])
    ua = config["identity"]["user_agent"]
    ports = [int(p) for p in (probe_cfg.get("ports") or [443])]
    sem = asyncio.Semaphore(concurrency)
    sni = targets["trace_host"]

    async def one(cand: dict) -> dict:
        ip = cand["ip"]
        async with sem:
            # 1) 端口矩阵：所有端口并发测一次
            attempts = await asyncio.gather(*[
                http_probe(ip, port, sni, sni, targets["trace_path"], matrix_timeout, ssl_ctx, ua)
                for port in ports
            ])
            port_map = {}
            alive = []
            for port, r in zip(ports, attempts):
                port_map[str(port)] = round(r["connect_ms"], 2) if r.get("ok") and r.get("connect_ms") else None
                if r.get("ok") and r.get("colo"):
                    alive.append((port, r))
            if not alive:
                out = dict(cand)
                out.update({
                    "stage": stage, "rounds": 0, "success_count": 0, "success_rate": 0.0,
                    "colo": "", "connect_ms": None, "total_ms": None, "jitter_ms": 0.0,
                    "p95_ms": None, "loss_rate": 1.0, "port_map": port_map,
                    "error": "no port alive",
                })
                return out

            best_port, best_r = min(alive, key=lambda x: x[1]["connect_ms"] or 9999)

            # colo 黑白名单：Anycast 下「标注的 colo」毫无意义，必须用本次实测的 colo 判。
            # 印度(BOM/MAA/DEL)、欧洲(AMS/FRA/CPH/DUB...)对中国用户就是绕路，
            # 这类地址再高的带宽也只是「测速好看」，直接淘汰，省下 6 轮预算。
            blocked = set((targets.get("blocked_colos") or []))
            allowed = set((targets.get("allowed_colos") or []))
            colo_now = (best_r.get("colo") or "").upper()
            if (blocked and colo_now in blocked) or (allowed and colo_now not in allowed):
                out = dict(cand)
                out.update({
                    "stage": stage, "rounds": 0, "success_count": 0, "success_rate": 0.0,
                    "colo": colo_now, "connect_ms": round(best_r["connect_ms"], 2) if best_r.get("connect_ms") else None,
                    "total_ms": None, "jitter_ms": 0.0, "p95_ms": None, "loss_rate": 1.0,
                    "port_map": port_map, "port": best_port,
                    "error": f"colo {colo_now} blocked",
                })
                return out

            # 2) 最优端口上做长尾稳定性测试：延迟口径用纯 TCP 握手
            # （与客户端测速一致），colo/fl 证据仍用 HTTP 探测
            rounds_data = []
            tcp_data = []
            for _ in range(rounds):
                r = await http_probe(ip, best_port, sni, sni, targets["trace_path"], timeout, ssl_ctx, ua)
                rounds_data.append(r)
                tcp_data.append(await tcp_connect_ms(ip, best_port, timeout))

        successes = [r for r in rounds_data if r["ok"] and r.get("colo") and r.get("fl")]
        conns = sorted(t for t in tcp_data if t is not None)
        totals = [r["total_ms"] for r in successes if r.get("total_ms") is not None]
        colo = ""
        for r in successes:
            if r.get("colo"):
                colo = r["colo"]
                break

        def _pct(values: list[float], q: float) -> float | None:
            if not values:
                return None
            idx = min(len(values) - 1, max(0, int(round((len(values) - 1) * q))))
            return round(values[idx], 2)

        out = dict(cand)
        out.update({
            "stage": stage,
            "port": best_port,
            "ports_alive": [p for p, _ in alive],
            "port_map": port_map,
            "rounds": len(rounds_data),
            "success_count": len(successes),
            "success_rate": round(len(successes) / max(1, len(rounds_data)), 3),
            "loss_rate": round(1.0 - len(successes) / max(1, len(rounds_data)), 3),
            "colo": colo,
            "connect_ms": _pct(conns, 0.5),
            "p95_ms": _pct(conns, 0.95),
            "total_ms": round(statistics.median(totals), 2) if totals else None,
            "jitter_ms": round(statistics.pstdev(conns), 2) if len(conns) > 1 else 0.0,
            "error": "" if successes else (rounds_data[0].get("error") if rounds_data else "no-round"),
        })
        return out

    results = await asyncio.gather(*[one(c) for c in candidates])
    return [r for r in results if r]


async def run_ladder(candidates: list[dict], config: dict) -> list[dict]:
    """L1+L2：所有候选先过连通与稳定性；不合格的直接丢弃。"""
    probe_cfg = config["probe"]
    ssl_ctx = make_ssl_context()
    rounds = int(probe_cfg["rounds"])
    min_rate = float(probe_cfg["min_success_rate"])
    log.step(f"L1+L2 probing {len(candidates)} candidates (rounds={rounds}, timeout={probe_cfg['timeout_seconds']}s)")

    batch_size = int(probe_cfg["concurrency"]) * 2
    survived: list[dict] = []
    for i in range(0, len(candidates), batch_size):
        batch = candidates[i:i + batch_size]
        results = await validate_batch(batch, config, "L1+L2", ssl_ctx, rounds)
        for r in results:
            if r["success_rate"] >= min_rate and r.get("colo"):
                survived.append(r)
        log.info(f"  batch {i // batch_size + 1}: kept {sum(1 for r in results if r['success_rate'] >= min_rate)}/{len(results)}")

    log.info(f"L1+L2 survived: {len(survived)}/{len(candidates)}")
    return survived


async def run_endpoint_check(candidates: list[dict], config: dict) -> list[dict]:
    """L3：DNS-Pin 到候选 IP，访问你自己的 Worker，校验固定响应体。"""
    ep = config["targets"].get("endpoint_probe") or {}
    if not ep.get("enabled") or not ep.get("host"):
        log.info("L3 endpoint probe skipped (未配置 endpoint_probe.host)")
        return candidates
    host = ep["host"]
    expect = str(ep.get("expect_body") or "").strip()
    ssl_ctx = make_ssl_context()
    timeout = float(config["probe"]["timeout_seconds"])
    ua = config["identity"]["user_agent"]
    sem = asyncio.Semaphore(int(config["probe"]["concurrency"]))
    log.step(f"L3 endpoint probe via {host}")

    async def one(cand: dict) -> dict | None:
        async with sem:
            r = await http_probe(cand["ip"], int(cand.get("port") or 443), host, host, "/", timeout, ssl_ctx, ua)
        if not r["ok"]:
            return None
        if expect and r["body"].strip() != expect:
            return None
        out = dict(cand)
        out["endpoint_ok"] = True
        out["endpoint_colo"] = r.get("colo") or out.get("colo")
        return out

    results = await asyncio.gather(*[one(c) for c in candidates])
    kept = [r for r in results if r]
    log.info(f"L3 survived: {len(kept)}/{len(candidates)}")
    return kept


async def run_speed(candidates: list[dict], config: dict) -> list[dict]:
    """L4：只对分数靠前的若干地址测吞吐，避免把预算烧在全部候选上。"""
    speed_cfg = config["probe"].get("speed_test") or {}
    if not speed_cfg.get("enabled"):
        return candidates
    top_n = int(speed_cfg.get("top_n") or 24)
    rounds = int(speed_cfg.get("rounds") or 2)
    # nbytes 只作每流上限（窗口内下满即停），真正决定测速的是 duration
    nbytes = int(speed_cfg.get("bytes") or 52428800)
    duration = float(speed_cfg.get("duration_seconds") or 5.0)
    timeout = float(config["probe"]["timeout_seconds"]) * 4
    # 下载测速单独用浏览器 UA：speed.cloudflare.com 对非浏览器 UA/缺 Referer 直接 403
    ua = config["identity"].get("speed_user_agent") or config["identity"]["user_agent"]
    ssl_ctx = make_ssl_context()
    sem = asyncio.Semaphore(max(4, int(config["probe"]["concurrency"]) // 4))
    log.step(f"L4 speed test for top {min(top_n, len(candidates))}")

    targets = sorted(
        candidates, key=lambda c: (c.get("success_rate", 0), -(c.get("connect_ms") or 9999)), reverse=True
    )[:top_n]

    async def one(cand: dict) -> dict:
        speeds = []
        async with sem:
            for _ in range(rounds):
                r = await speed_probe(
                    cand["ip"], int(cand.get("port") or 443),
                    "speed.cloudflare.com", timeout, ssl_ctx, ua, nbytes,
                    streams=int((config["probe"].get("speed_test") or {}).get("streams", 4)),
                    duration=duration,
                )
                if r["speed_mbps"] > 0:
                    speeds.append(r["speed_mbps"])
        out = dict(cand)
        out["speed_tested"] = True
        # 两轮都拉不起来才是真的 0；只要有一轮量到速率就取中位数
        out["speed_mbps"] = round(statistics.median(speeds), 3) if speeds else 0.0
        return out

    done = {c["ip"]: c for c in await asyncio.gather(*[one(c) for c in targets])}
    out = []
    for cand in candidates:
        merged = done.get(cand["ip"])
        if merged:
            out.append(merged)
        else:
            c2 = dict(cand)
            # 没进 L4 top_n 的候选是「没测」，不是「速度为 0」。
            # 早先版本在这里记 0.0，评分层的速度门槛会把这批未测者全部误杀
            # （实测一轮 300 候选：182 个未测全被记 0 → 整轮零合格）。
            # 记 None 让评分层按「中性」处理：不奖不罚，也不挡。
            c2["speed_mbps"] = None
            c2["speed_tested"] = False
            out.append(c2)
    return out


def egress_check(config: dict) -> dict:
    """自检：本轮是在哪个出口跑的。

    这一步专门用来识别「本地优选走了代理」这种情况 —— 一旦出口在海外，
    L1~L4 测到的就是「代理机房 → CF」的性能，和用户家里的宽带毫无关系，
    榜单会系统性地偏向高带宽的远距离 POP（印度、欧洲）。
    """
    import urllib.request
    url = "https://www.cloudflare.com/cdn-cgi/trace"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": config["identity"]["user_agent"]})
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = resp.read().decode("utf-8", "replace")
        info = {}
        for line in body.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                info[k.strip()] = v.strip()
        return {
            "ok": True,
            "ip": info.get("ip", ""),
            "loc": info.get("loc", ""),
            "colo": info.get("colo", ""),
            "overseas": info.get("loc", "").upper() != "CN",
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc), "overseas": None}


def run_ladder_sync(candidates: list[dict], config: dict) -> list[dict]:
    """同步入口：L1/L2 → L3 → L4。"""
    loop = asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)
        survived = loop.run_until_complete(run_ladder(candidates, config))
        survived = loop.run_until_complete(run_endpoint_check(survived, config))
        survived = loop.run_until_complete(run_speed(survived, config))
        return survived
    finally:
        loop.close()