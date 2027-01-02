"""多源采集层（Source Fabric）。

方法论出处：BGP 前缀发现思路借鉴 rsmfcs/cf-IP（本文件为独立实现，详见 NOTICE.md）。

设计原则（来自对 edgetunnel / cf-IP / cfnew-panel 的实测对比）：
1. 「权威源」和「社区源」必须分开记权重，绝不能一视同仁。
   cf-IP 自己的 output/summary.json 给出了硬证据：外部社区给的名单
   (WeTest 15->0、CFnew 15->1) 转化率近乎为零，而历史合格 IP 回收 102->99。
2. 任何来源都只是「种子」，先过合法性闸门，再进探测漏斗，绝不直接发布。
3. IPv4 / IPv6 分开采集、分开采样、分开评分（Anycast 行为差异极大）。
"""
from __future__ import annotations

import ipaddress
import json
import re
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Iterable

from . import log

CF_OFFICIAL_API = "https://api.cloudflare.com/client/v4/ips"
CF_OFFICIAL_V4 = "https://www.cloudflare.com/ips-v4"
CF_OFFICIAL_V6 = "https://www.cloudflare.com/ips-v6"
RIPE_RIS = "https://stat.ripe.net/data/announced-prefixes/data.json?resource=AS13335"
ROUTEVIEWS = "https://api.routeviews.org/asn/13335?af={af}"
IPDB = "https://ipdb.api.030101.xyz/?type={kind}"
WETEST_V4 = "https://www.wetest.vip/page/cloudflare/address_v4.html"
WETEST_V6 = "https://www.wetest.vip/page/cloudflare/address_v6.html"
CFNEW_CATALOG = (
    "https://raw.githubusercontent.com/byJoey/cfnew-panel/preferred-data/preferred-catalog.json"
)
CMLIU_POOL = "https://raw.githubusercontent.com/cmliu/WorkerVless2sub/main/addressesapi.txt"
BESTCFIP_V4 = "https://raw.githubusercontent.com/joname1/BestCFip/main/ipv4.txt"
BESTCFIP_V6 = "https://raw.githubusercontent.com/joname1/BestCFip/main/ipv6.txt"
IPDB_V6 = "https://ipdb.api.030101.xyz/?type=bestcfv6"
CMLIU_IPV6 = "https://addressesapi.090227.xyz/cmcc-ipv6"

# Anycast / CDN 之外不该出现的保留段
_RESERVED_V4 = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("198.18.0.0/15"),
    ipaddress.ip_network("224.0.0.0/4"),
)


def http_get(url: str, user_agent: str, timeout: float = 25.0) -> str:
    req = urllib.request.Request(
        url, headers={"User-Agent": user_agent, "Accept": "application/json,text/plain,*/*"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.read().decode(charset, errors="replace")


def is_public_v4(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if addr.version != 4:
        return False
    if any(addr in net for net in _RESERVED_V4):
        return False
    return int(addr) != 0


def is_public_v6(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if addr.version != 6:
        return False
    return addr.is_global and addr not in ipaddress.ip_network("2001:db8::/32")


def parse_plain_hosts(text: str, default_port: int = 443) -> list[dict]:
    """解析各家通用文本格式：host / host:port / [v6]:port / host#备注 / CSV 首列。"""
    out: list[dict] = []
    for raw_line in text.replace("\r", "").split("\n"):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "," in line:  # CSV（CFST 结果 / ipdb down=true 导出）
            first = line.split(",")[0].strip()
            if not first:
                continue
            line = first
        remark = ""
        if "#" in line:
            line, remark = line.split("#", 1)
            line = line.strip()
            remark = remark.strip()
        host, port = line, default_port
        if line.startswith("["):
            m = re.match(r"^\[([^\]]+)\](?::(\d+))?$", line)
            if not m:
                continue
            host = m.group(1)
            port = int(m.group(2) or default_port)
        elif line.count(":") == 1:
            h, p = line.rsplit(":", 1)
            if p.isdigit():
                host, port = h, int(p)
        elif ":" in line:  # 裸 IPv6
            host = line
        host = host.strip()
        if is_public_v4(host) or is_public_v6(host):
            out.append({"ip": host, "port": port, "remark": remark})
    return out


def fetch_cloudflare_official(ua: str) -> tuple[list[ipaddress.IPv4Network], list[ipaddress.IPv6Network], dict]:
    """Cloudflare 官方权威段（唯一「官方承认」的地址空间声明）。"""
    meta: dict[str, Any] = {"source": "official", "method": "cloudflare api/v4/ips"}
    v4: list[ipaddress.IPv4Network] = []
    v6: list[ipaddress.IPv6Network] = []
    try:
        payload = json.loads(http_get(CF_OFFICIAL_API, ua))
        result = payload.get("result") or {}
        v4 = [ipaddress.ip_network(c) for c in result.get("ipv4_cidrs", [])]
        v6 = [ipaddress.ip_network(c) for c in result.get("ipv6_cidrs", [])]
    except Exception as exc:  # 官方 API 挂了就用静态页兜底，逻辑不变
        log.warn(f"official api failed ({exc}), falling back to static pages")
        meta["degraded"] = str(exc)
        try:
            v4 = [ipaddress.ip_network(l.strip()) for l in http_get(CF_OFFICIAL_V4, ua).split("\n") if l.strip()]
            v6 = [ipaddress.ip_network(l.strip()) for l in http_get(CF_OFFICIAL_V6, ua).split("\n") if l.strip()]
        except Exception as exc2:
            log.warn(f"official static pages failed too: {exc2}")
    meta["v4_prefixes"] = len(v4)
    meta["v6_prefixes"] = len(v6)
    return v4, v6, meta


def fetch_bgp_prefixes(ua: str) -> tuple[list[ipaddress.IPv4Network], list[ipaddress.IPv6Network], dict]:
    """BGP 起源前缀（RouteViews + RIPE RIS 取并集）。

    实测教训：RouteViews 的 /asn/ 端点会混入不属于该 ASN 的前缀
    （例如返回 1.0.0.0/24 这类 APNIC 段），所以这里只作为「扩大覆盖」的
    低权重来源，并且必须在 sampler 阶段接受 CF 段校验，不能直接当权威。
    """
    meta: dict[str, Any] = {"source": "bgp", "collectors": {}}
    v4: set[ipaddress.IPv4Network] = set()
    v6: set[ipaddress.IPv6Network] = set()

    try:
        payload = json.loads(http_get(RIPE_RIS, ua, timeout=30))
        rows = ((payload.get("data") or {}).get("prefixes")) or []
        for row in rows:
            try:
                net = ipaddress.ip_network(row["prefix"], strict=False)
            except Exception:
                continue
            (v4 if net.version == 4 else v6).add(net)
        meta["collectors"]["ripe_ris"] = len(rows)
    except Exception as exc:
        meta["collectors"]["ripe_ris"] = f"error: {exc}"

    for af, bucket in ((4, v4), (6, v6)):
        try:
            payload = json.loads(http_get(ROUTEVIEWS.format(af=af), ua, timeout=30))
            count = 0
            for item in payload if isinstance(payload, list) else []:
                try:
                    net = ipaddress.ip_network(str(item), strict=False)
                except Exception:
                    continue
                if net.version == af:
                    bucket.add(net)
                    count += 1
            meta["collectors"][f"routeviews_v{af}"] = count
        except Exception as exc:
            meta["collectors"][f"routeviews_v{af}"] = f"error: {exc}"

    meta["v4_prefixes"] = len(v4)
    meta["v6_prefixes"] = len(v6)
    return sorted(v4, key=lambda n: int(n.network_address)), sorted(v6), meta


def fetch_community_seeds(ua: str) -> tuple[list[dict], dict]:
    """社区种子池：只当种子，权重最低。

    这些接口的共同问题是「你无法验证它怎么选出来的」——可能半年没更新，
    也可能是上一轮扫描的残渣。所以它们进候选池后必须完整走一遍漏斗。
    """
    seeds: list[dict] = []
    meta: dict[str, Any] = {"source": "community", "providers": {}}

    jobs = [
        ("ipdb_bestcf", IPDB.format(kind="bestcf")),
        ("ipdb_bestproxy", IPDB.format(kind="bestproxy")),
        ("cmliu_pool", CMLIU_POOL),
        ("bestcfip_v4", BESTCFIP_V4),
        ("bestcfip_v6", BESTCFIP_V6),
        ("ipdb_bestcfv6", IPDB_V6),
        ("cmliu_ipv6", CMLIU_IPV6),
    ]
    # 并发拉取：这 8 个源里只要有一个慢，串行就会把整轮拖到 4 分钟以上
    # （实测串行 235 秒，几乎全耗在超时等待上）。并发 + 10 秒超时是唯一合理的做法。
    def _fetch_plain(name: str, url: str) -> tuple[str, list[dict], str]:
        try:
            body = http_get(url, ua, timeout=10)
            if name.startswith("wetest"):
                # wetest 是 HTML 表格，用纯文本解析器读不出来，直接抓页面里的 IP
                # （v4 用点分正则，v6 用冒号正则——早先只写了 v4 导致 wetest_v6 恒为 0）
                if name == "wetest_v6":
                    items = [
                        {"ip": ip, "port": 443, "remark": "", "source": name}
                        for ip in re.findall(r"\b[0-9a-fA-F]{0,4}(?::[0-9a-fA-F]{0,4}){2,7}\b", body)
                        if ":" in ip and is_public_v6(ip)
                    ]
                else:
                    items = [
                        {"ip": ip, "port": 443, "remark": "", "source": name}
                        for ip in re.findall(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", body)
                        if is_public_v4(ip)
                    ]
                return name, items, ""
            items = parse_plain_hosts(body)
            for it in items:
                it["source"] = name
            return name, items, ""
        except Exception as exc:
            return name, [], str(exc)

    plain_jobs = list(jobs) + [("wetest_v4", WETEST_V4), ("wetest_v6", WETEST_V6)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        for name, items, err in pool.map(lambda job: _fetch_plain(*job), plain_jobs):
            if err:
                meta["providers"][name] = f"error: {err}"
            elif name.startswith("wetest"):
                seeds.extend(items)
                meta["providers"][name] = len(items)
            else:
                seeds.extend(items)
                meta["providers"][name] = len(items)

    # cfnew 的 catalog 自带 isp / colo 标注，是社区源里信息量最高的一个
    try:
        payload = json.loads(http_get(CFNEW_CATALOG, ua, timeout=20))
        added = 0
        for row in payload.get("defaultIpv4", []) + payload.get("defaultIpv6", []):
            ip, isp, colo = row.get("ip"), row.get("isp", ""), row.get("colo", "")
            if is_public_v4(ip) or is_public_v6(ip):
                seeds.append({"ip": ip, "port": 443, "remark": f"{isp}{colo}", "source": "cfnew_catalog"})
                added += 1
        for ip in payload.get("ips", []):
            if is_public_v4(ip) or is_public_v6(ip):
                seeds.append({"ip": ip, "port": 443, "remark": "", "source": "cfnew_catalog"})
                added += 1
        meta["providers"]["cfnew_catalog"] = added
    except Exception as exc:
        meta["providers"]["cfnew_catalog"] = f"error: {exc}"


    return seeds, meta


def load_history(path) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("ips"), dict):
            return data
    except FileNotFoundError:
        pass
    except Exception as exc:
        log.warn(f"history unreadable: {exc}")
    return {"ips": {}, "version": 1}


def collect(config: dict, history: dict) -> dict:
    """跑完所有来源，返回分族的原始素材。"""
    ua = config["identity"]["user_agent"]
    log.step("collecting sources")

    v4, v6, official_meta = fetch_cloudflare_official(ua)
    log.info(f"official: v4={len(v4)} v6={len(v6)}")
    bgp_v4, bgp_v6, bgp_meta = fetch_bgp_prefixes(ua)
    log.info(f"bgp: v4={len(bgp_v4)} v6={len(bgp_v6)}")
    seeds, seed_meta = fetch_community_seeds(ua)
    log.info(f"community seeds: {len(seeds)} from {len(seed_meta['providers'])} providers")


    return {
        "official_v4": [str(n) for n in v4],
        "official_v6": [str(n) for n in v6],
        "bgp_v4": [str(n) for n in bgp_v4],
        "bgp_v6": [str(n) for n in bgp_v6],
        "seeds": seeds,
        "history": history,
        "meta": {
            "official": official_meta,
            "bgp": bgp_meta,
            "community": seed_meta,
        },
    }