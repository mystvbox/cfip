# CFIP-Forge

Cloudflare 优选 IP 流水线：**多源采集 → 分层采样 → 五层漏斗验证 → 加权评分 → 多格式发布**。
每个地址都必须通过 L1~L4 探测 + L3 端到端校验（DNS-Pin 到候选 IP 访问本人 Worker，响应体必须等于 `hello`），
不只是「能连 Cloudflare 边缘」。GitHub Actions 每 4 小时自动重扫，Watchdog 每 15 分钟兜底补跑。

---

## 订阅链接

只出全量档：每个 `all` 文件都已按排名从高到低排序，直接整份订阅即可，不用再挑 topN。

| 链接 | 内容 |
|---|---|
| [IPv4+IPv6 合订 全量](https://raw.githubusercontent.com/mystvbox/cfip/main/public/dual/all.txt) | IPv4 在前、IPv6 在后，双栈客户端整份订阅即可 |
| [IPv4 全量](https://raw.githubusercontent.com/mystvbox/cfip/main/public/ip/all.txt) | 全部合格 IPv4，按总分排序 |
| [IPv6 全量](https://raw.githubusercontent.com/mystvbox/cfip/main/public/ipv6/all.txt) | 全部合格 IPv6（格式 `[v6]:端口#colo:端口`） |
| [移动 全量](https://raw.githubusercontent.com/mystvbox/cfip/main/public/china/cm.txt) | 拿到大陆移动探针证据的全部地址 |
| [联通 全量](https://raw.githubusercontent.com/mystvbox/cfip/main/public/china/cu.txt) | 拿到大陆联通探针证据的全部地址 |
| [电信 全量](https://raw.githubusercontent.com/mystvbox/cfip/main/public/china/ct.txt) | 拿到大陆电信探针证据的全部地址 |
| [移动+联通双通 全量](https://raw.githubusercontent.com/mystvbox/cfip/main/public/china/cm-cu.txt) | 移动与联通均有证据的全部地址 |
| [三网任一合格 全量](https://raw.githubusercontent.com/mystvbox/cfip/main/public/china/all.txt) | 三网任一有证据的全部地址 |
| [base64 订阅体](https://raw.githubusercontent.com/mystvbox/cfip/main/public/base64.txt) | 全部合格地址的 base64 编码 |
| [speedtest.csv](https://raw.githubusercontent.com/mystvbox/cfip/main/public/speedtest.csv) | CFST 兼容 CSV（WorkerVless2sub 的 ADDCSV 可直接读） |
| [data.json](https://raw.githubusercontent.com/mystvbox/cfip/main/public/data.json) | 结构化数据：分数 / RTT / P95 / 丢包 / 端口 / 三网证据 |

格式为 `IP:端口#边缘节点:端口`，可直接填入 edgetunnel / WorkerVless2sub / cfnew 等客户端。三网档只有拿到大陆真实探针（Globalping）证据的地址才会进档。

---

## 快速开始

```bash
git clone https://github.com/mystvbox/cfip.git
cd cfip
```

1. 仓库 → Settings → Actions → General → Workflow permissions → 选 **Read and write permissions**（自动提交结果必需）。
2. Actions → Scan → Run workflow，第一次建议 `limit=48`、`no_china=false` 先验证链路。
3. 跑完后 `public/` 里就是订阅；之后每 4 小时自动重扫。

### 本地跑

零第三方依赖，Python 3.10+ 标准库即可。

```bash
python main.py --dry-run            # 只采集 + 采样，不探测
python main.py --limit 32 --no-china # 小样本冒烟，跳过三网
python main.py                      # 全量（含三网，需 GLOBALPING_TOKEN 更稳）
python -m unittest discover -s tests -v   # 23 项单测
```

### 三网探测的额度

L5 用 [Globalping](https://api.globalping.io) 的大陆真实探针。匿名额度很小，长期稳定跑建议注册 token 并在仓库 Secrets 里存为 `GLOBALPING_TOKEN`；额度紧张时把 `config.json` 的 `china_probe.budget` 调小，或传 `no_china=true`。

---

## 工作原理

```
L0 合法性   公网地址 / 保留段 / 端口白名单
L1 连通     TCP + TLS(SNI) + HTTP 200 + 响应体同时含 fl= 与 colo=
L2 稳定     6 轮重复，成功率 < 0.6 淘汰，记录 P95 / 抖动 / 丢包
L3 业务     DNS-Pin 到候选 IP 访问自己的 Worker，响应体必须 == hello
L4 吞吐     top 24 多流并发下载取中位数 MB/s
L5 三网     Globalping 大陆探针按 ASN 分 CM/CU/CT 度量
```

候选来源按命中率排序采样：**历史邻域（97% 转化率）> 官方段 > BGP 扩面 > 社区种子**，社区名单只当种子，必须走完整漏斗。

评分要点：RTT / 速度门槛在链路整体绕远时自动放宽；未测速者按中性处理（不奖不罚也不挡）；三网证据单独加减分，未验证者严格中性。详见 `cfopt/score.py`。

---

## 配置（`config.json`）

| 位置 | 作用 |
|---|---|
| `targets.endpoint_probe` | L3 端到端校验：`enabled` + 你的 Worker 域名 + `expect_body` |
| `targets.blocked_colos` | 远距离 POP 黑名单（印度 / 欧洲等） |
| `sampling.max_candidates_v4` | 每轮 IPv4 候选预算（默认 512） |
| `probe.concurrency` / `rounds` | 并发数 / 稳定性轮数 |
| `probe.max_rtt_ms` / `speed_min_mbps` | 门槛（链路绕远时自动放宽） |
| `china_probe.budget` | 送进三网的地址数（额度消耗 ≈ budget × probes_per_ip） |
| `min_publish` | 合格数低于此就放弃本轮、保留旧订阅 |

退出码：`0` 成功发布 · `2` 来源全挂 · `3` 探测零存活 · `4` 评分零合格 · `5` 合格数 < `min_publish`。CI 靠它决定要不要提交。

---

## 目录结构

```
cfip/
├── .github/workflows/   # scan.yml（4h 定时 + 手动）/ watchdog.yml（15min 兜底）
├── cfopt/               # sources / sampler / probe / china / score / publish / log
├── scripts/             # watchdog.py / summary.py
├── tests/test_core.py   # 23 项单测（质量门禁）
├── config.json          # 全部策略外置
├── main.py              # 编排入口
├── state/history.json   # 跨轮记忆（streak / 段信誉）
└── public/              # 订阅产物（原子发布，失败保留上一轮）
```

MIT License。方法论出处与原创性说明见 [`NOTICE.md`](./NOTICE.md)。
