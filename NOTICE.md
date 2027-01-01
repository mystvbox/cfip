# 来源与原创性说明

这个文件把「哪些是别人想的、哪些是我写的」一条条列清楚，方便任何人核查。

## 一、代码独立性

本仓库的 `.py` 文件全部为独立编写，没有从任何第三方仓库复制源文件、也没有做「改名搬运」。

- `rsmfcs/cf-IP` 仓库在 GitHub 上**没有 LICENSE 文件**（`/LICENSE` 返回 404），其源码默认保留全部权利。
  正因为如此，本项目只借鉴它的**方法论**（思路、参数、判据），代码结构与实现方式是另写的。
- 判断方式很简单：两边的模块划分、文件数量、函数命名、并发模型都不一样（见下方对照）。

### 结构对照

| 项 | rsmfcs/cf-IP | 本项目 |
|---|---|---|
| 编排 | `src/main.py` 单文件 2230 行，承担采集+探测+评分+发布 | `main.py` 约 120 行，只做流程串联，逻辑全在 `cfopt/` 各模块 |
| 三网 | `src/china_probe.py` 1233 行（含探针预算管理、历史、目标筛选、地区逻辑） | `cfopt/china.py` 约 260 行 |
| 探测 | `urllib` + `ThreadPoolExecutor`，大陆部分整体委托 Globalping | `asyncio` + 手写 HTTP-over-TLS，L1~L4 是本机直连，只有 L5 用 Globalping |
| 多地区 | `src/multiregion.py` 1093 行 | 本项目无对应模块（用 `colo` 分桶 + `target_selection` 代替） |
| IPv6 来源 | `src/ipv6_sources.py` 486 行 | 合并在 `cfopt/sources.py` 约 250 行 |
| 评分 | 未见公开的多目标加权模型 | `cfopt/score.py`：S0 + 三网加减分 + 证据加成 + 抖动惩罚 |
| 测试 | `tests/` 9 个文件、约 100KB | `tests/test_core.py` 16 项，纯逻辑、可在 CI 直接跑 |

## 二、明确借鉴的方法论（并注明出处）

| 借鉴内容 | 出处 | 在本项目的位置 | 与出处的关系 |
|---|---|---|---|
| 从 BGP 宣告前缀自己造候选，不用人工整理名单 | `rsmfcs/cf-IP` → `bgp_discovery.py` | `cfopt/sources.py: fetch_bgp_prefixes` | 沿用「RouteViews ∪ RIPE RIS 双源并集」思路；本项目额外发现 RouteViews `/asn/` 端点会混入非该 ASN 前缀，因此在采样阶段做了二次校验 |
| 采样预算 65% 押在历史实测过的 /24、/64 邻域 | `rsmfcs/cf-IP` → `config.yaml: benchmark_sample_ratio` | `cfopt/sampler.py` | 参数取同量级；本项目把预算拆成「历史邻域 65% + 官方段 25% + BGP 扩面 + 社区种子」，并做了 A/B 量化（15% → 90%） |
| 4 小时主扫 + 15 分钟 watchdog 补跑 + 防重入 | `rsmfcs/cf-IP` → `summary.json: schedule` | `.github/workflows/scan.yml`、`watchdog.yml` | 调度规则照搬思路；补跑判定改成读 `public/scan-state.json`，并用 `gh run list` 查在跑状态 |
| 用 Globalping 大陆探针打 `/cdn-cgi/trace`，按 ASN 分运营商 | `rsmfcs/cf-IP` → `china_probe.py` | `cfopt/china.py` | 请求体与合格判据（`finished` + 2xx/3xx + 响应体同时含 `fl=` 与 `colo=`）沿用，因为这是识别「真正落在 CF 边缘」的事实标准 |
| 按运营商分档输出订阅（移动/联通/电信分文件） | `rsmfcs/cf-IP` → `china-cm.txt` / `china-cu.txt` / `china-ct.txt` / `china-cu-cm.txt` | `cfopt/publish.py` | 输出形态沿用；本项目额外做到「空档位也生成文件」，避免订阅地址因一轮数据波动而 404 |
| DNS-Pin 到候选 IP 访问自己的服务，用固定响应体校验 | `byJoey/cfnew-panel` → `preferred.mjs: probePreferred` | `cfopt/probe.py: run_endpoint_check` | 思路沿用（TLS SNI/Host 用目标域名、TCP 连候选 IP、响应体必须等于 `hello`），实现改为 asyncio |
| TCP → HTTPing → 下载测速的评估顺序，以及 CFST 兼容 CSV | `XIU2/CloudflareSpeedTest` | `cfopt/probe.py: speed_probe`、`publish.py: write_csv` | CSV 列名对齐其输出格式，方便 `WorkerVless2sub` 的 `ADDCSV` 直接读 |
| `host:port#备注` 文本、base64 订阅、多格式通吃 | `cmliu/edgetunnel`、`cmliu/WorkerVless2sub` | `cfopt/publish.py` | 格式规范沿用，便于被这两家直接消费 |

## 三、本项目自己解决的问题（出处里没有、或者是出处里的坑）

1. **RouteViews 数据污染**：实测其 `/asn/13335` 端点会返回 `1.0.0.0/24` 这类非 AS13335 前缀，直接当权威会污染候选池。本项目在采样阶段按「官方段 ∪ BGP 段」二次校验。
2. **三网计分的逆向激励**：把三网项塞进加权平均分母时，会出现「被抽中验证反而掉分、没被抽中反而白拿高分」。本项目改为固定基础分 + 三网独立加减分，未验证者严格中性。
3. **订阅地址稳定性**：早期版本「空档位跳过」，导致 `china/cu.txt` 在只拿到 CM 证据的那一轮直接 404。现在所有档位文件恒定生成（空就空文件），`topN` 文件名也固定。
4. **取样与排名口径统一**：三网探测名额先按「不含三网的预评分」排序再跨 POP 取样（`top_diverse`），避免把预算花在进不了榜的地址上。
5. **原子发布**：先整份写 `public.tmp/` 再整体替换，扫描中途挂掉时线上订阅保持上一轮内容。
6. **退出码守卫**：`2/3/4/5` 分别对应来源全挂、探测零存活、评分零合格、合格数不足；这些情况下 CI 不会提交。
7. **历史库滚动淘汰**：30 天未出现的记录自动清理，避免采样预算被死 IP 占住。
8. **本地真机探测**：L1~L4 是自己用 asyncio 直连完成的（出处把这块整体交给 Globalping），因此没有 token 也能跑通全链路。

## 四、公开数据源地址

以下都是公开可访问的数据接口/文本文件。其中一部分清单最早是从 `byJoey/cfnew-panel`、`ymyuuu/IPDB`、`cmliu/WorkerVless2sub` 的文档与 `rsmfcs/cf-IP` 的 `ipv6_sources.py` 里看到的，地址本身属于公开信息：

- `https://api.cloudflare.com/client/v4/ips`
- `https://www.cloudflare.com/ips-v4` / `ips-v6`
- `https://stat.ripe.net/data/announced-prefixes/data.json?resource=AS13335`
- `https://api.routeviews.org/asn/13335?af=4|6`
- `https://ipdb.api.030101.xyz/?type=bestcf|bestproxy`
- `https://raw.githubusercontent.com/byJoey/cfnew-panel/preferred-data/preferred-catalog.json`
- `https://raw.githubusercontent.com/cmliu/WorkerVless2sub/main/addressesapi.txt`
- `https://raw.githubusercontent.com/joname1/BestCFip/main/...`
- `https://www.wetest.vip/page/cloudflare/address_v4.html`
- `https://api.globalping.io/v1`

这些来源在本项目里**只作种子**，权重最低，必须走完整漏斗才会被发布。

## 五、许可证

本项目以 MIT 发布（见 `LICENSE`）。

由于 `rsmfcs/cf-IP` 仓库未见 LICENSE 文件，本项目**没有**引用它的任何源码片段；如果你要在自己的项目里也采用这些思路，建议同样以「方法论借鉴 + 独立实现」的方式处理，并保留对应的致谢。