"""发布层（Publisher）。

格式规范参考 cmliu/edgetunnel 与 WorkerVless2sub 的通用约定（详见 NOTICE.md）。

刻意做成「一份数据、多种格式」，因为不同消费端要的东西完全不同：
- edgetunnel / cfnew：`host:port#备注` 纯文本（edgetunnel 还支持 sub:// 套娃）
- WorkerVless2sub：txt 池 或 CFST 的 CSV（ADDCSV + DLS 速度门槛）
- Clash / sing-box / 各类客户端：base64 订阅体
- 自建看板：结构化 JSON（带 colo / 分数 / 抖动，才能画趋势）

工程上的两个硬约束：
1. **原子发布**：先整份写到 `public.tmp/`，全部成功后再整体替换 `public/`。
   扫描中途失败/进程被 kill 时，线上订阅保持上一轮的结果，不会变成空文件。
2. **族与网分档**：IPv4 / IPv6 绝不混在同一个 topN 里，否则 v6 用户拿到一堆 v4；
   三网合格单独出 `china/cm|cu|ct.txt`，这是 cf-IP 最实用的输出形态。
"""
from __future__ import annotations

import base64
import csv
import ipaddress
import json
import os
import shutil
import time

from . import log


CARRIER_NAME = {"CM": "移动", "CU": "联通", "CT": "电信"}


def _fmt_host(item: dict, tag: str | None = None) -> str:
    """统一成 `host:port#备注`，edgetunnel / cfnew / W2S 都能直接吃。"""
    ip = item["ip"]
    if ":" in ip:
        ip = f"[{ip}]"
    port = int(item.get("port") or 443)
    if tag is None:
        tag = item.get("remark") or (item.get("colo") or "CFIP")
    return f"{ip}:{port}#{tag}"


def _carrier_tag(item: dict, carrier: str) -> str:
    """运营商档位的备注：`CM-55ms-HKG:8443`，网、延迟、端口一眼看全。"""
    rtt = ((item.get("carriers") or {}).get(carrier) or {}).get("rtt_ms")
    colo = item.get("colo") or "CF"
    port = int(item.get("port") or 443)
    tail = f"{colo}:{port}"
    return f"{carrier}-{rtt}ms-{tail}" if rtt is not None else f"{carrier}-{tail}"


def _main_tag(item: dict) -> str:
    """主订阅备注：cola:端口 + 已验证的运营商，例如 `HKG:8443-CM,CU`。"""
    colo = item.get("colo") or "CFIP"
    port = int(item.get("port") or 443)
    quals = item.get("carrier_qualified") or []
    base = f"{colo}:{port}"
    return f"{base}-{','.join(quals)}" if quals else base


def _seg_of(ip: str) -> str:
    """IPv4 /24、IPv6 /64；调用方没带 segment 字段时兜底计算。"""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ""
    prefix = 24 if addr.version == 4 else 64
    return str(ipaddress.ip_network(f"{ip}/{prefix}", strict=False))


def _split_family(items: list[dict]) -> tuple[list[dict], list[dict]]:
    v4 = [x for x in items if ":" not in x["ip"]]
    v6 = [x for x in items if ":" in x["ip"]]
    return v4, v6


def _cap_segments(items: list[dict], cap: int) -> list[dict]:
    """每个网段最多保留 cap 条（v4 /24、v6 /48），避免单一网段霸榜。

    v6 按 /64 太细（一个 /48 下 65536 个 /64 几乎等于不限），
    所以 v6 单独按 /48 数；v4 沿用 /24。
    """
    counts: dict[tuple[str, str], int] = {}
    out: list[dict] = []
    for x in items:
        addr = ipaddress.ip_address(x["ip"])
        if addr.version == 6:
            key = ("6", str(ipaddress.ip_network(f"{x['ip']}/48", strict=False)))
        else:
            key = ("4", x.get("segment") or _seg_of(x["ip"]))
        if counts.get(key, 0) >= cap:
            continue
        counts[key] = counts.get(key, 0) + 1
        out.append(x)
    return out


def _write_list(path: str, items: list[dict], tag_fn=None) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for item in items:
            fh.write(_fmt_host(item, tag_fn(item) if tag_fn else None) + "\n")


def build_index(
    scored: list[dict],
    carriers: dict,
    config: dict,
    root: str,
) -> str:
    """生成 public/index.html：只列三网档位，每条链接带复制键。

    订阅页只出三网档（移动 / 联通 / 电信 / 双通 / 任一），全量文件收录全部
    合格地址（不截断）；top10/top20 是子集，另列。计数取自本轮发布数据。
    """
    base = str((config.get("identity") or {}).get("publish_base") or "").rstrip("/")
    generated = time.strftime("%Y-%m-%d %H:%M:%S %z")

    def _carrier_rtt(item: dict, carrier: str) -> float:
        return float(((item.get("carriers") or {}).get(carrier) or {}).get("rtt_ms") or 9999)

    dual = sorted(
        (x for x in scored if {"CM", "CU"} <= set(x.get("carrier_qualified") or [])),
        key=lambda x: _carrier_rtt(x, "CM") + _carrier_rtt(x, "CU"),
    )
    china_all = sorted(
        (x for x in scored if x.get("carrier_qualified")), key=lambda x: -x["score"]
    )
    china_tops = [int(n) for n in (config["score"].get("china_publish_top") or [10, 20])]

    rows: list[tuple[str, str, int]] = []  # (label, url, count)
    # 只出全量档：all 文件本身已按排名排序，topN 只是截断，不再单列
    for carrier, cn in (("CU", "联通"), ("CM", "移动"), ("CT", "电信")):
        rows.append((f"{cn} · 全量", f"{base}/china/{carrier.lower()}.txt",
                     len(carriers.get(carrier) or [])))
    rows.append(("移动+联通双通 · 全量", f"{base}/china/cm-cu.txt", len(dual)))
    rows.append(("任一运营商合格 · 全量", f"{base}/china/all.txt", len(china_all)))
    v6_items = [x for x in scored if ":" in x["ip"]]
    rows.append(("IPv4+IPv6 合订 · 全量", f"{base}/dual/all.txt", len(scored)))
    rows.append(("IPv6 · 全量", f"{base}/ipv6/all.txt", len(v6_items)))

    def _row(label: str, url: str, count: int) -> str:
        badge = f'<span class="count">{count} 条</span>' if count else \
            '<span class="count empty">暂无合格地址</span>'
        return (
            f'<li><div class="item"><span class="label">{label}</span>'
            f'<code class="url" id="url-{abs(hash(url))}">{url}</code>{badge}'
            f'<button class="copy" data-url="{url}" onclick="copyLink(this)">复制</button>'
            f'</div></li>'
        )

    items_html = "\n".join(_row(*r) for r in rows)
    html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>CFIP-Forge · 三网优选订阅</title>
<style>
  body {{ font-family: system-ui, sans-serif; max-width: 860px; margin: 32px auto; padding: 0 16px; color: #1f2937; }}
  h1 {{ font-size: 22px; margin-bottom: 4px; }}
  .meta {{ color: #6b7280; font-size: 13px; margin-bottom: 20px; }}
  ul {{ list-style: none; padding: 0; margin: 0; }}
  .item {{ display: flex; align-items: center; gap: 10px; padding: 10px 12px;
           border: 1px solid #e5e7eb; border-radius: 8px; margin-bottom: 8px; background: #fff; }}
  .label {{ font-weight: 600; white-space: nowrap; min-width: 150px; }}
  .url {{ flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
         color: #2563eb; font-size: 13px; }}
  .count {{ font-size: 12px; color: #059669; white-space: nowrap; }}
  .count.empty {{ color: #9ca3af; }}
  .copy {{ padding: 6px 14px; border: 1px solid #2563eb; color: #2563eb; background: #fff;
          border-radius: 6px; cursor: pointer; white-space: nowrap; }}
  .copy:hover {{ background: #2563eb; color: #fff; }}
  .note {{ color: #6b7280; font-size: 13px; line-height: 1.7; margin-top: 24px; }}
</style>
</head>
<body>
<h1>CFIP-Forge · 三网优选订阅</h1>
<p class="meta">生成于 {generated} · 本轮合格 {len(scored)} 条 · 三网已验证 {len(china_all)} 条</p>
<ul>
{items_html}
</ul>
<p class="note">每条链接对应一个订阅文件，格式为 <code>IP:端口#备注</code>，可直接填入 edgetunnel / WorkerVless2sub 等客户端。
三网档位只收录拿到大陆真实探针（Globalping）证据的地址；某运营商本轮无合格地址时文件为空、计数显示「暂无合格地址」。
文件由 GitHub Actions 每 4 小时自动重扫更新。</p>
<script>
async function copyLink(btn) {{
  const url = btn.getAttribute('data-url');
  try {{
    await navigator.clipboard.writeText(url);
  }} catch (e) {{
    const ta = document.createElement('textarea');
    ta.value = url; document.body.appendChild(ta); ta.select();
    document.execCommand('copy'); ta.remove();
  }}
  const old = btn.textContent;
  btn.textContent = '已复制 ✓';
  setTimeout(() => {{ btn.textContent = old; }}, 1500);
}}
</script>
</body>
</html>
"""
    path = os.path.join(root, "index.html")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(html)
    log.info(f"subscription page: {len(rows)} links")
    return path


def build_tree(
    scored: list[dict],
    buckets: dict,
    carriers: dict,
    config: dict,
    meta: dict,
    root: str,
) -> list[str]:
    made: list[str] = []
    tops = [int(n) for n in (config["score"].get("publish_top") or [10, 20, 50, 100])]
    seg_cap = int((config.get("score") or {}).get("segment_cap") or 3)
    # 发布榜先做段去重：同一 /24（v6 为 /48）最多 3 条，防止单一网段霸榜；
    # 三网档/端口档/段档仍走原始 scored，不受影响。
    scored = _cap_segments(scored, seg_cap)
    v4, v6 = _split_family(scored)

    for family, items in (("ip", v4), ("ipv6", v6)):
        # 族档位恒定存在（同 china 的约束）：某族本轮无合格地址也写空文件，
        # 否则订阅地址会 404。文件名固定，内容不足就少几行。
        for n in tops:
            path = os.path.join(root, family, f"top{n}.txt")
            _write_list(path, items[:n], _main_tag)
            made.append(path)
        path = os.path.join(root, family, "all.txt")
        _write_list(path, items, _main_tag)
        made.append(path)

    # ---------- IPv4+IPv6 合订 ----------
    # 客户端多数是双栈（Happy Eyeballs），合订一份让客户端自己挑能通的。
    # 排序：v4 在前（命中率更高），v6 在后，整份仍按总分排。
    dual = sorted(scored, key=lambda x: (0 if ":" not in x["ip"] else 1, -x["score"]))
    dual_dir = os.path.join(root, "dual")
    os.makedirs(dual_dir, exist_ok=True)
    for n in tops:
        path = os.path.join(dual_dir, f"top{n}.txt")
        _write_list(path, dual[:n], _main_tag)
        made.append(path)
    path = os.path.join(dual_dir, "all.txt")
    _write_list(path, dual, _main_tag)
    made.append(path)

    for colo, items in buckets.items():
        path = os.path.join(root, "colo", f"{colo}.txt")
        _write_list(path, items[:3], _main_tag)
        made.append(path)

    # ---------- 端口分档 ----------
    # 同一批 IP 里，443 被 QoS 的很多，换 2053/8443 就通畅。
    # 单独按端口出档，客户端可以直接拿某一个端口整组去跑，省掉自己试的功夫。
    configured_ports = [int(p) for p in ((config.get("probe") or {}).get("ports") or [443])]
    port_dir = os.path.join(root, "port")
    os.makedirs(port_dir, exist_ok=True)
    for port in configured_ports:
        items = [x for x in scored if int(x.get("port") or 443) == port]
        path = os.path.join(port_dir, f"{port}.txt")
        _write_list(path, items, _main_tag)
        made.append(path)

    # ---------- 段级分档 ----------
    # 每个 /24 只取代表（最多 2 个），给「整段路由健康」的地址一个出口。
    seg_groups: dict[str, list[dict]] = {}
    for x in scored:
        seg = x.get("segment") or _seg_of(x["ip"])
        if seg:
            seg_groups.setdefault(seg, []).append(x)
    seg_rows = []
    for seg, items in seg_groups.items():
        items.sort(key=lambda x: -x["score"])
        for x in items[:2]:
            seg_rows.append((x["score"], f"{x['ip']}:{int(x.get('port') or 443)}#{seg}-{x.get('colo') or 'CF'}"))
    seg_rows.sort(key=lambda r: -r[0])
    seg_dir = os.path.join(root, "segment")
    os.makedirs(seg_dir, exist_ok=True)
    for n in tops:
        path = os.path.join(seg_dir, f"top{n}.txt")
        with open(path, "w", encoding="utf-8") as fh:
            for _, line in seg_rows[:n]:
                fh.write(line + "\n")
        made.append(path)

    # ---------- 三网分档 ----------
    # 关键约束：档位文件**恒定存在**。某个运营商这轮没拿到证据，就写空文件。
    # 早先版本是「空档位跳过」，结果 `china/cu.txt` 直接 404 —— 客户端配好的订阅地址
    # 会因为一轮数据波动而失效，这是订阅类项目的大忌。
    china_dir = os.path.join(root, "china")
    os.makedirs(china_dir, exist_ok=True)
    china_tops = [int(n) for n in (config["score"].get("china_publish_top") or [10, 20])]

    def _carrier_rtt(item: dict, carrier: str) -> float:
        return float(((item.get("carriers") or {}).get(carrier) or {}).get("rtt_ms") or 9999)

    for carrier in ("CM", "CU", "CT"):
        items = sorted(carriers.get(carrier) or [], key=lambda x, c=carrier: _carrier_rtt(x, c))
        tag_fn = lambda it, c=carrier: _carrier_tag(it, c)
        path = os.path.join(china_dir, f"{carrier.lower()}.txt")
        _write_list(path, items, tag_fn)
        made.append(path)
        for n in china_tops:
            path = os.path.join(china_dir, f"{carrier.lower()}-top{n}.txt")
            _write_list(path, items[:n], tag_fn)
            made.append(path)

    # 移动+联通双通：国内落地最稳的组合（cf-IP 的 china-cu-cm.txt 思路）
    def _dual_tag(item: dict) -> str:
        return "CM-%sms/CU-%sms" % (
            int(_carrier_rtt(item, "CM")), int(_carrier_rtt(item, "CU")),
        )

    dual = sorted(
        (x for x in scored if {"CM", "CU"} <= set(x.get("carrier_qualified") or [])),
        key=lambda x: _carrier_rtt(x, "CM") + _carrier_rtt(x, "CU"),
    )
    path = os.path.join(china_dir, "cm-cu.txt")
    _write_list(path, dual, _dual_tag)
    made.append(path)
    for n in china_tops:
        path = os.path.join(china_dir, f"cm-cu-top{n}.txt")
        _write_list(path, dual[:n], _dual_tag)
        made.append(path)

    # 任一运营商合格
    china_all = sorted(
        (x for x in scored if x.get("carrier_qualified")), key=lambda x: -x["score"]
    )
    path = os.path.join(china_dir, "all.txt")
    _write_list(
        path,
        china_all,
        lambda it: "%s-%s" % (it.get("colo") or "CF", ",".join(it.get("carrier_qualified") or [])),
    )
    made.append(path)

    # base64 订阅体：所有客户端都能一口吞下的通用格式
    body = "\n".join(_fmt_host(x, _main_tag(x)) for x in scored[:200])
    b64_path = os.path.join(root, "base64.txt")
    with open(b64_path, "w", encoding="utf-8") as fh:
        fh.write(base64.b64encode(body.encode()).decode())
    made.append(b64_path)

    # CFST 兼容 CSV：WorkerVless2sub 的 ADDCSV 直接可读
    csv_path = os.path.join(root, "speedtest.csv")
    with open(csv_path, "w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["IP 地址", "已发送", "已接收", "丢包率", "平均延迟", "下载速度 (MB/s)", "地区码"])
        for item in scored:
            sent = int(item.get("rounds") or 0)
            recv = int(item.get("success_count") or 0)
            loss = 0.0 if sent == 0 else round((sent - recv) / sent, 2)
            rtt = item.get("connect_ms")
            mbps = item.get("speed_mbps")
            writer.writerow([
                item["ip"], sent, recv, loss,
                f"{rtt:.2f} ms" if rtt else "",
                # CFST 该列单位是 MB/s，测速层产出的是 Mbps，必须换算（差 8 倍）；
                # 未测速（None）写空单元格而不是 0.00，避免被下游当成「速度为零」误判
                f"{float(mbps) / 8.0:.2f}" if mbps else "",
                item.get("colo") or "",
            ])
    made.append(csv_path)

    data_path = os.path.join(root, "data.json")
    payload = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "count": len(scored),
        "count_ipv4": len(v4),
        "count_ipv6": len(v6),
        "colo_buckets": {k: len(v) for k, v in buckets.items()},
        "china_buckets": {k: len(v) for k, v in carriers.items()},
        "sources": meta,
        "ips": [
            {
                "ip": it["ip"],
                "port": it.get("port", 443),
                "colo": it.get("colo"),
                "score": it.get("score"),
                "success_rate": it.get("success_rate"),
                "connect_ms": it.get("connect_ms"),
                "jitter_ms": it.get("jitter_ms"),
                "speed_mbps": it.get("speed_mbps"),
                "source": it.get("source"),
                "endpoint_ok": it.get("endpoint_ok", False),
                "carriers": it.get("carriers") or {},
                "china_rtt_ms": it.get("china_rtt_ms"),
                "ports_alive": it.get("ports_alive") or [],
                "p95_ms": it.get("p95_ms"),
                "loss_rate": it.get("loss_rate"),
                "streak": it.get("streak"),
                "segment": it.get("segment"),
                "segment_score": it.get("segment_score"),
                "colo_drift": it.get("colo_drift"),
                "port_redundancy": it.get("port_redundancy"),
            }
            for it in scored
        ],
    }
    with open(data_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    made.append(data_path)

    # 订阅页：只出三网档位，每条链接带复制键
    made.append(build_index(scored, carriers, config, root))
    return made


def publish(
    scored: list[dict],
    buckets: dict,
    carriers: dict,
    config: dict,
    meta: dict,
    public_dir: str,
    history_path: str,
    stats: dict | None = None,
) -> dict:
    """原子发布：整份写完再替换，失败时旧结果原样保留。"""
    log.step("publishing")
    public_dir = os.path.abspath(public_dir)
    tmp_dir = public_dir + ".tmp"
    if os.path.exists(tmp_dir):
        shutil.rmtree(tmp_dir)
    os.makedirs(tmp_dir, exist_ok=True)

    files = build_tree(scored, buckets, carriers, config, meta, tmp_dir)

    # 保留 .gitkeep，避免空目录在 git 里消失
    open(os.path.join(tmp_dir, ".gitkeep"), "w", encoding="utf-8").close()

    # 防清空保护：本轮没有 IPv6 存活时（海外 runner 无 v6 出口），
    # 保留上一轮的 ipv6/* 文件，不要把已验证的 v6 订阅写成空文件。
    if not any(":" in x["ip"] for x in scored):
        old_v6 = os.path.join(public_dir, "ipv6")
        if os.path.isdir(old_v6) and os.listdir(old_v6):
            log.warn("本轮 IPv6 存活为 0，保留上一轮 ipv6/* 文件")
            shutil.copytree(old_v6, os.path.join(tmp_dir, "ipv6"), dirs_exist_ok=True)

    if os.path.exists(public_dir):
        shutil.rmtree(public_dir)
    shutil.move(tmp_dir, public_dir)
    # 路径前缀换成最终目录再打印，日志里才是可以直接复制订阅的地址
    files = [f.replace(tmp_dir, public_dir) for f in files]

    update_history(scored, history_path)

    state_path = os.path.join(public_dir, "scan-state.json")
    state = {
        "last_success_epoch": int(time.time()),
        "last_success_iso": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "published": len(scored),
        "ipv4": sum(1 for x in scored if ":" not in x["ip"]),
        "ipv6": sum(1 for x in scored if ":" in x["ip"]),
        "china_verified": sum(1 for x in scored if x.get("china_verified")),
        "china_buckets": {k: len(v) for k, v in (carriers or {}).items()},
        "stats": stats or {},
    }
    with open(state_path, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=2)
    files.append(state_path)

    for f in files:
        log.info("  -> " + os.path.relpath(f, public_dir))
    return {"files": files, "count": len(scored), "state": state}


def update_history(scored: list[dict], history_path: str) -> dict:
    """把本轮结果写回历史库，供下一轮做「邻域扩张 + 优先复测」。"""
    now = time.time()
    history = {"version": 1, "ips": {}}
    if os.path.exists(history_path):
        try:
            with open(history_path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict) and isinstance(loaded.get("ips"), dict):
                history = loaded
        except Exception as exc:
            log.warn(f"history 读取失败，按空库继续: {exc}")

    ips = history.setdefault("ips", {})
    for item in sorted(scored, key=lambda x: -x["score"])[:400]:
        rec = ips.get(item["ip"]) or {"seen_count": 0}
        # streak：上一轮（8 小时内）也在榜，就 +1；否则从 1 重新计。
        # 这个数比"本轮跑分"更能说明稳定性，评分层直接吃它。
        gap = now - float(rec.get("last_seen", 0) or 0)
        rec["streak"] = int(rec.get("streak", 0)) + 1 if gap <= 8 * 3600 else 1
        # 记录这个 IP 历次落到的 colo：Anycast 下同一个 IP 换时间/换出口就可能换 POP，
        # 落点会变的地址，实际体验不可预期（你那份数据里「标注 HKG、实测 SLC」就是这个）
        colos = rec.get("colos") or {}
        cur_colo = item.get("colo") or ""
        if cur_colo:
            colos[cur_colo] = int(colos.get(cur_colo, 0)) + 1
        rec["colos"] = colos
        rec.update({
            "last_seen": now,
            "last_score": item["score"],
            "seen_count": int(rec.get("seen_count", 0)) + 1,
            "family": 6 if ":" in item["ip"] else 4,
            "colo": item.get("colo"),
            "connect_ms": item.get("connect_ms"),
            "speed_mbps": item.get("speed_mbps"),
            "port": item.get("port", 443),
            "segment": item.get("segment"),
            "p95_ms": item.get("p95_ms"),
            "loss_rate": item.get("loss_rate"),
        })
        ips[item["ip"]] = rec

    stale = [ip for ip, rec in ips.items() if now - float(rec.get("last_seen", 0)) > 30 * 86400]
    for ip in stale:
        ips.pop(ip, None)

    os.makedirs(os.path.dirname(os.path.abspath(history_path)), exist_ok=True)
    with open(history_path, "w", encoding="utf-8") as fh:
        json.dump(history, fh, ensure_ascii=False, indent=2)
    log.info(f"history updated: {len(ips)} records（清理 {len(stale)} 条过期）")
    return history