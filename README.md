# CFIP-Forge

> 一个 fork 下来就会自己跑的 Cloudflare 优选 IP 项目：**多源采集 → 五层漏斗验证 → 加权评分 → 多格式订阅**，
> 每 4 小时自动扫一轮、自动把结果 commit 回你的仓库、附带 15 分钟 watchdog 补跑。
>
> 它不是又一个「把别人的 txt 转发一下」的池子，而是**自己生成候选、自己验证、自己淘汰**的流水线。

---

## ⭐ 开箱即用订阅链接（本仓库已启用自动更新）

下面链接直接可用，每 4 小时由 GitHub Actions 自动重扫并更新（Watchdog 每 15 分钟兜底补跑）：

```text
# 主订阅（IPv4 前 10 / 20 / 50 / 100 / 200 / 全量）
https://raw.githubusercontent.com/mystvbox/cfip/main/public/ip/top10.txt
https://raw.githubusercontent.com/mystvbox/cfip/main/public/ip/top20.txt
https://raw.githubusercontent.com/mystvbox/cfip/main/public/ip/top50.txt
https://raw.githubusercontent.com/mystvbox/cfip/main/public/ip/top100.txt
https://raw.githubusercontent.com/mystvbox/cfip/main/public/ip/top200.txt
https://raw.githubusercontent.com/mystvbox/cfip/main/public/ip/all.txt

# 通用 base64 订阅体 / CFST 兼容 CSV
https://raw.githubusercontent.com/mystvbox/cfip/main/public/base64.txt
https://raw.githubusercontent.com/mystvbox/cfip/main/public/speedtest.csv

# 大陆三网分档（移动 / 联通 / 电信 / 双通 / 任一）
https://raw.githubusercontent.com/mystvbox/cfip/main/public/china/cm.txt
https://raw.githubusercontent.com/mystvbox/cfip/main/public/china/cu.txt
https://raw.githubusercontent.com/mystvbox/cfip/main/public/china/ct.txt
https://raw.githubusercontent.com/mystvbox/cfip/main/public/china/cm-cu.txt
https://raw.githubusercontent.com/mystvbox/cfip/main/public/china/all.txt

# 结构化数据（看板 / 二次加工）
https://raw.githubusercontent.com/mystvbox/cfip/main/public/data.json
```

> 全部地址均已通过 L1~L4 漏斗 + L3 端到端验证（DNS-Pin 到候选 IP 访问本人的 Worker `m.mcfs.kdns.fr`，响应体必须等于 `hello`），不只是「能连 Cloudflare 边缘」。

---

## 一、它解决了什么

市面上的优选项目各自只做对了一半，这个项目把各家最强的部分拼在一起：

| 能力 | 借用自 | 具体做法 |
|---|---|---|
| 候选自己造，不吃二手名单 | `rsmfcs/cf-IP` 的 BGP 思路 | Cloudflare 官方段 + AS13335 BGP 前缀（RouteViews ∪ RIPE RIS）本地随机生成 |
| 记住好过的地址，往旁边找 | cf-IP 的 `benchmark_sample_ratio` | 历史合格 IP 的 `/24`、`/64` 邻域占 65% 采样预算（实测存活率 15% → 90%） |
| 能连 CF ≠ 能到你的服务 | `byJoey/cfnew` 的暗号验证 | L3 把连接 DNS-Pin 到候选 IP，访问你自己的 Worker，响应体必须等于 `hello` |
| 全国视角 | cf-IP 的 Globalping 三网 | 大陆真实探针打 `/cdn-cgi/trace`，按 `fl=` + `colo=` 双字段判定，按 ASN 分 CM/CU/CT |
| 吞吐不只看延迟 | `XIU2/CloudflareSpeedTest` | L4 Range 下载取中位数 MB/s |
| 订阅格式通吃 | `cmliu/edgetunnel` + `WorkerVless2sub` | 同时吐 `host:port#备注` txt、CFST 兼容 CSV、base64 订阅、结构化 JSON |
| 定时 + 补跑 + 防重入 | cf-IP | 4h cron + 15min watchdog + `concurrency` 排队 + 退出码守卫 |

---

## 二、三分钟部署

### 1. Fork 或克隆

```bash
git clone https://github.com/mystvbox/cfip.git
cd cfip
```

### 2. 打开 Actions 写权限（**必做，否则无法自动提交结果**）

仓库 → `Settings` → `Actions` → `General` → 最下面 `Workflow permissions`
→ 选 **Read and write permissions** → `Save`

### 3. 开跑

仓库 → `Actions` → 左侧 `Scan` → `Run workflow` → 第一次建议填：

| 输入 | 值 | 含义 |
|---|---|---|
| `limit` | `48` | 只探 48 个候选，2 分钟内出结果，先看链路通不通 |
| `no_china` | `false` | 保留三网探测（额度紧张时可设 `true`） |

跑完（约 1~3 分钟）后仓库会多一次提交，`public/` 里就是你的订阅。

之后它会自己按 `17 3,7,11,15,19,23 * * *`（UTC）每 4 小时跑一轮，`Watchdog` 每 15 分钟检查是否过期并补跑。

### 4. 拿到你的订阅地址

把 `mystvbox/cfip` 换成你自己的：

```text
# IPv4 前 10 / 20 / 50 / 100 / 200
https://raw.githubusercontent.com/mystvbox/cfip/main/public/ip/top10.txt
https://raw.githubusercontent.com/mystvbox/cfip/main/public/ip/top20.txt

# IPv6（自动加方括号，不会和 v4 混在一起）
https://raw.githubusercontent.com/mystvbox/cfip/main/public/ipv6/top10.txt

# 全量
https://raw.githubusercontent.com/mystvbox/cfip/main/public/ip/all.txt

# 大陆三网分档（只有拿到真实大陆探针证据的地址才会进，按该运营商自己的 RTT 排序）
https://raw.githubusercontent.com/mystvbox/cfip/main/public/china/cm.txt      # 移动 cm-top10 / cm-top20
https://raw.githubusercontent.com/mystvbox/cfip/main/public/china/cu.txt      # 联通 cu-top10 / cu-top20
https://raw.githubusercontent.com/mystvbox/cfip/main/public/china/ct.txt      # 电信 ct-top10 / ct-top20
https://raw.githubusercontent.com/mystvbox/cfip/main/public/china/cm-cu.txt   # 移动+联通双通
https://raw.githubusercontent.com/mystvbox/cfip/main/public/china/all.txt     # 任一运营商合格

# 按边缘节点取（每个 colo 前 3 个）
https://raw.githubusercontent.com/mystvbox/cfip/main/public/colo/HKG.txt

# 按端口分档（443 被 QoS 时换 2053/8443，见第七节）
https://raw.githubusercontent.com/mystvbox/cfip/main/public/port/443.txt
https://raw.githubusercontent.com/mystvbox/cfip/main/public/port/2053.txt
https://raw.githubusercontent.com/mystvbox/cfip/main/public/port/8443.txt

# 段级分档（每个 /24 只取代表，整段路由健康的地址）
https://raw.githubusercontent.com/mystvbox/cfip/main/public/segment/top20.txt

# 通用 base64 订阅体（任意客户端直接粘）
https://raw.githubusercontent.com/mystvbox/cfip/main/public/base64.txt

# CFST 兼容 CSV（WorkerVless2sub 的 ADDCSV 可直接读）
https://raw.githubusercontent.com/mystvbox/cfip/main/public/speedtest.csv

# 结构化数据（看板/二次加工）
https://raw.githubusercontent.com/mystvbox/cfip/main/public/data.json
```

直接填进 **edgetunnel**（`ADDAPI`）、**WorkerVless2sub**（`ADDAPI`/`ADDCSV`）、**cfnew-panel**（优选地址）都能吃。

---

## 三、可选：大陆三网探测的额度

L5 用 [Globalping](https://api.globalping.io) 的大陆真实探针。匿名额度很小，够你验证链路但撑不住每 4 小时全量。

想让它长期稳定跑：

1. 注册 Globalping 拿 token（`https://dash.globalping.io`）
2. 仓库 → `Settings` → `Secrets and variables` → `Actions` → `New repository secret`
3. 名称填 `GLOBALPING_TOKEN`，值粘贴 token

额度紧张时可以把 `config.json` 里 `china_probe.budget` 调小（比如 `6`），或者直接给 workflow 传 `no_china=true`。

---

## 四、配置（`config.json`）

改完直接 commit，下一轮生效。

```jsonc
{
  "sampling": {
    "max_candidates_v4": 512,          // 每轮 IPv4 候选预算
    "history_neighborhood_ratio": 0.5, // 历史邻域占比
    "segment_scan_networks": 3,        // 深挖几个历史高密度 /24
    "segment_scan_per_net": 128,       // 每个 /24 扫多少个地址（254 即整段扫穿）
    "per_official_range": 24,          // 每个官方段抽几个
    "community_seed_cap": 64           // 社区名单最多取几条当种子
  },
  "probe": {
    "concurrency": 40,                 // 探测并发
    "ports": [443, 2053, 2083, 2087, 2096, 8443],  // CF 全部 6 个 HTTPS 端口（绕 QoS 的核心）
    "port_matrix_timeout": 2.0,        // 端口矩阵单次超时（要短，只做筛选）
    "rounds": 6,                       // 每个 IP 测几轮（长尾统计基数）
    "min_success_rate": 0.6,           // 成功率低于此淘汰
    "timeout_seconds": 3.0,            // 单次超时
    "speed_test": { "streams": 4, "bytes": 524288, "top_n": 24 }  // 4 条流并发测总吞吐
  },
  "china_probe": {
    "enabled": true,
    "budget": 16,                      // 送进三网的地址数（额度消耗 ≈ budget × probes_per_ip）
    "probes_per_ip": 4,
    "target_selection": "diverse"      // 按 colo 轮询取样，避免全押在同一个 POP
  },
  "score": {
    "w_success": 0.42, "w_latency": 0.33, "w_speed": 0.15,
    "w_history": 0.10, "jitter_penalty": 0.6,
    "china_delta_per_norm": 15.0,      // 三网 RTT 换算成加减分的幅度
    "china_neutral": 0.35,             // 三网「及格线」，高于它加分、低于它减分
    "china_evidence_bonus": 2.0,       // 有大陆实测证据的额外加成
    "segment_bonus": 5.0,              // 段信誉（同 /24 合格密度）
    "streak_bonus": 4.0,               // 连续进榜（跨轮稳定性）
    "loss_penalty": 8.0,               // 丢包惩罚
    "p95_penalty": 6.0                 // 长尾（P95 相对中位数）惩罚
  },
  "min_publish": 3                     // 合格数低于此就直接放弃这一轮，保留旧订阅
}
```

### 想让它验证「你自己的服务」

把 `targets.endpoint_probe` 打开，L3 就会生效 —— 这是最能拉开差距的一层：

```json
"endpoint_probe": {
  "enabled": true,
  "host": "your-worker.workers.dev",
  "expect_body": "hello"
}
```

它的原理：TLS 的 SNI/Host 仍然是你的域名，但 TCP 实际连的是候选 IP（DNS-Pin）。
**能返回 `hello` 的才叫真可用**，回不了的一律淘汰 —— 能连 Cloudflare 但到不了你 Worker 的 IP 在这一层会被全部筛掉。

---

## 五、漏斗是怎么筛的

```
L0 合法性   公网地址 / 保留段 / 端口白名单
L1 连通     TCP + TLS(SNI) + HTTP 200 + 响应体同时含 fl= 与 colo=
L2 稳定     N 轮重复，成功率 < min_success_rate 淘汰，记录 jitter
L3 业务     DNS-Pin 到候选 IP 访问你的 Worker，响应体必须 == expect_body
L4 吞吐     Range 下载 top_n 个，取中位数 MB/s
L5 三网     Globalping 大陆探针分 CM/CU/CT 度量，合格者进 china/*.txt
```

评分（0~100）：

```
S0   = 100 · Σ(其它四项 w·norm) / Σ(其它四项 w)      ← 不含三网的基础分
Δ三网 = china_delta_per_norm · (china_norm − china_neutral)   ← 只有验证过才计入
score = S0 + Δ三网 + china_evidence_bonus − jitter_penalty

norm_success = 成功率
norm_latency = 1/(1+本机 rtt/80)
norm_speed   = min(1, MB/s / 20)
norm_history = 0.5·上轮分 + 0.3·出现次数 + 0.2·新鲜度(72h 半衰)
norm_china   = 1/(1+三网 rtt/80)
```

> 三网为什么单独做加减分、而不是塞进加权平均：
> 早期版本把它并进归一化分母，结果出现「被抽中验证反而掉分」的逆向激励 —— 只要三网 RTT 略慢于自身其它项均值，分母一变大就直接掉，
> 而没被抽中验证的反而白拿高分。现在未验证者 Δ = 0（严格中性），验证过的快就加分、慢就减分，方向清晰。

---

## 六、为什么候选要分来源（这项目最核心的一条）

`rsmfcs/cf-IP` 公开过一组转化率数据，我本地也复现了同方向的结果：

| 来源 | 候选 | 大陆运营商合格 | 转化率 |
|---|---:|---:|---:|
| Cloudflare 官方段随机 | 2048 | 100 | **4.9%** |
| 本地实测过的邻域 | 1204 | 43 | HTTP 通过率 99.9% |
| **历史合格 IP 回收** | 102 | 99 | **97%** |
| 社区 WeTest | 15 | 0 | **0%** |
| 社区 CFnew | 15 | 1 | **7%** |

我自己的 A/B（各 60 个候选、同一套漏斗）：纯官方段随机存活 **15.0%**，历史邻域为主存活 **90.0%**，**6 倍**。

所以本项目的采样顺序是「历史邻域 → 官方段 → BGP 扩面 → 社区种子」，并且**社区名单只当种子，必须走完整漏斗**。
把社区 txt 直接发布出去，等于把别人三年前的扫描残渣当成今天的答案。

---

## 七、IP 深挖的五个方向

只做 IP 就不碰「优选域名」那条路，那就必须把 IP 本身挖到别人没挖的深度。本项目做了五件事：

### ① 端口矩阵：把「IP × 端口」当成一个整体来评

国内对 443 的 QoS/限速非常常见，同一个 IP 换 2053 / 8443 / 2083 常常立刻通畅。
所以每个候选会**并发测所有配置端口**，取「能通且延迟最低」的那个端口做后续稳定性测试，再把最优端口写进订阅。

实测就出现了这个现象（同一轮，同一批 IP）：

```text
103.21.244.226:2053  score=63.89  rtt=131.9ms
103.21.244.77:8443   score=63.44  rtt=126.56ms
103.21.244.246:443   score=63.05  rtt=173.51ms     ← 443 明显更慢
```

端口分档结果：`port/443.txt` 21 个、`port/2053.txt` 5 个、`port/8443.txt` 4 个。
**这 9 个「443 之外」的地址，纯 443 榜单里一个都出不来。**

**Cloudflare 的端口是官方固定列表，不是随便填**：

| 组 | 端口 | 本项目 |
|---|---|---|
| HTTPS | `443, 2053, 2083, 2087, 2096, 8443` | **6 个全部参与矩阵**（`probe.ports`） |
| HTTP | `80, 8080, 8880, 2052, 2082, 2086, 2095` | 不参与：Worker 的 VLESS/Trojan/WS 都要 TLS；且 `/cdn-cgi/trace` 在 80 上会 301 到 https，测到的是重定向而非该端口 |

端口也**不是全局固定**，而是**逐个 IP 动态选**：6 个端口并发探一次，取「能通且握手最快」的那个做后续 6 轮稳定性测试，
备注写成 `SLC:2053`，并单独出 `port/<端口>.txt` 分档。实测一批 IP 是六端口全通的，最优端口出现频次里 2053 比 443 还多。

### ② /24 扫穿：在已证明的网段里纵向打穿

随机抽样在一个 /24 里命中 1~2 个就算运气好。既然已知某个 /24 出过好 IP，
正确做法是把这 254 个地址整段过一遍，而不是继续在别处撒网。
本项目按历史密度选前 N 个 /24（`segment_scan_networks`），每段扫 `segment_scan_per_net` 个，
并在配额里占 30% —— 这是「深挖」和「广撒网」的分界线。

### ③ 多流并发测总吞吐

单流数字不代表实际体验：CF 对单连接有拥塞窗口限制，看视频/多任务时决定体验的是多流并发能力。
所以 L4 并发开 `streams` 条流，取「总字节 / 墙钟时间」。

### ④ 长尾统计：P95 + 丢包率，而不是中位数

6 轮握手，记录中位数、P95、抖动、丢包率。一条 IP 的真实画像常常是这样：

```text
104.19.44.198  p50=17.2ms  p95=281.77ms  loss=0.0
```

中位数漂亮、P95 很差 —— 这种「时快时慢」的地址，只看中位数会把它排到第一，
实际用起来一卡一卡的。评分里 P95 与丢包各有独立惩罚项。

### ⑤ 段信誉 + 跨轮 streak：让稳定性产生复利

- **段信誉**：同一个 /24 里合格地址越多，说明这条路由整体健康，单点合格可能只是运气
- **streak**：上一轮（8 小时内）也在榜就 +1，否则从 1 重算；连续进榜的次数比「本轮跑分」更能预测下一轮

两者都进评分，所以榜单会自然收敛到「长期稳定的段」，而不是每轮换一批偶然跑得快的 IP。

### 这一节的总结

IP 路线的优势是**不过 DNS**（不受解析污染、解析抖动、CNAME 失效影响），代价是必须自己扛「选路」这件事。
上面五件事就是补这个代价：端口矩阵绕 QoS、扫穿挖深度、多流测真实带宽、长尾抓卡顿、段信誉求稳定。

## 八、本地跑

零第三方依赖，Python 3.10+ 标准库即可。

```bash
python main.py --dry-run            # 只采集 + 采样，不探测
python main.py --limit 32 --no-china # 一分钟冒烟
python main.py                      # 全量（含三网，需 GLOBALPING_TOKEN 更稳）
python -m unittest discover -s tests -v   # 15 项单测
```

退出码有含义（CI 靠它决定要不要提交）：

| 码 | 含义 | 行为 |
|---|---|---|
| 0 | 成功发布 | 提交并推送 |
| 2 | 来源全挂 | 保留旧结果 |
| 3 | 探测零存活 | 保留旧结果 |
| 4 | 评分零合格 | 保留旧结果 |
| 5 | 合格数 < `min_publish` | 保留旧结果 |

`publish/` 是**原子发布**：先整份写到 `public.tmp/`，全部成功才替换 `public/`。扫描中途挂掉时，线上订阅保持上一轮内容。

---

## 九、目录结构

```
cfip/
├── .github/workflows/
│   ├── scan.yml            # 4h 定时 + 手动，跑测试→扫描→提交
│   └── watchdog.yml        # 15min 检查过期，空闲则补跑
├── cfopt/
│   ├── sources.py          # 多源采集 + 合法性闸门 + 历史库
│   ├── sampler.py          # 分层采样（历史邻域 / 官方段 / BGP / 社区）
│   ├── probe.py            # L1~L4（asyncio，手写 HTTP-over-TLS，天然 DNS-Pin）
│   ├── china.py            # L5 Globalping 三网
│   ├── score.py            # 加权评分 + colo/运营商分桶
│   ├── publish.py          # 原子发布 + 多格式 + 历史回写
│   └── log.py
├── scripts/watchdog.py     # 新鲜度判定
├── tests/test_core.py      # 15 项单测（质量门禁）
├── config.json             # 全部策略外置
├── main.py                 # 编排入口
├── state/history.json      # 跨轮记忆（含 streak，自动生成并提交）
└── public/                 # 订阅产物（自动生成并提交）
    ├── ip/                 # 主订阅（按总分）
    ├── ipv6/
    ├── port/               # 按端口分档：443 / 2053 / 8443 / 2083 / 2096
    ├── segment/            # 段级分档（每个 /24 取代表）
    ├── colo/               # 按边缘节点
    ├── china/              # 三网分档（cm/cu/ct/cm-cu/all）
    ├── speedtest.csv       # CFST 兼容
    └── data.json           # 含 p95 / 丢包 / streak / 段 / 端口矩阵
```

---

## 十、一个必须知道的现实问题

GitHub Actions 的机器在**海外**，L1~L4 测到的是「海外 → Cloudflare 边缘」的性能，和你国内的实际体验不是一回事。

三种解法，按准确度排序：

1. **self-hosted runner（最准）**：找一台国内 VPS 注册成 runner，把 `runs-on` 改成 `self-hosted`。
   这样 L1~L4 全部是国内视角，配合 L5 三网几乎是完整版。
2. **靠 L5 兜底**：把 `china_probe.budget` 调大（如 40~60），让大陆探针决定排序。
   成本是额度，收益是准确度。
3. **本地定时跑**：自己的机器上 `crontab` 跑 `python main.py`，再把 `public/` 同步到仓库。

项目默认按 2 的思路设计：`target_selection: "diverse"` 会按 colo 轮询取样，
保证送进三网的不是「美国机器眼里最快的那个」，而是覆盖多个边缘 POP 的样本 —— 让大陆探针去做最终裁决。

---

## 十一、数据来源

| 来源 | 用途 | 权重 |
|---|---|---|
| `api.cloudflare.com/client/v4/ips` | 官方地址段（权威） | 高 |
| `stat.ripe.net` / `api.routeviews.org` | AS13335 宣告前缀（扩面） | 中高 |
| `ipdb.api.030101.xyz` | 社区种子 | 低（仅当种子） |
| `byJoey/cfnew-panel` catalog | 社区种子 + colo 标注 | 低（仅当种子） |
| `cmliu/WorkerVless2sub` addressesapi | 社区种子 | 低（仅当种子） |
| `joname1/BestCFip` / `wetest.vip` | 社区种子 | 低（仅当种子） |
| `api.globalping.io` | 大陆三网真实探针 | 度量层 |

所有社区来源只用于「发现」，一律走完整漏斗，绝不直接发布。

## 十二、来源与原创性

本项目代码为独立编写，**没有复制任何第三方仓库的源文件**。哪些方法论借鉴自哪里、哪些是自己解决的坑，
逐条列在 [`NOTICE.md`](./NOTICE.md) 里，方便任何人核查。

MIT License.