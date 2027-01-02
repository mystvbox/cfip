"""质量门禁：不联网、纯逻辑单测。CI 里先跑这一关，过了才允许探测与提交。"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cfopt import china, probe, publish, sampler, score, sources  # noqa: E402


class TestSources(unittest.TestCase):
    def test_parse_plain_hosts_formats(self):
        text = "\n".join([
            "1.1.1.1",
            "104.16.0.1:8443",
            "[2606:4700::1]:2053",
            "104.17.0.1#备注",
            "8.8.8.8, 123, 456, 0.0, 12 ms, 3.2, HKG",
            "# this is a comment",
            "",
            "not-an-ip",
        ])
        got = sources.parse_plain_hosts(text)
        ips = [g["ip"] for g in got]
        self.assertIn("1.1.1.1", ips)
        self.assertIn("104.16.0.1", ips)
        self.assertIn("2606:4700::1", ips)
        self.assertIn("104.17.0.1", ips)
        self.assertIn("8.8.8.8", ips)
        self.assertEqual(len(got), 5, f"解析结果异常: {got}")
        v6 = [g for g in got if ":" in g["ip"]][0]
        self.assertEqual(v6["port"], 2053)
        remark = [g for g in got if g["ip"] == "104.17.0.1"][0]
        self.assertEqual(remark["remark"], "备注")

    def test_public_address_filter(self):
        self.assertTrue(sources.is_public_v4("104.16.0.1"))
        for bad in ("10.0.0.1", "127.0.0.1", "192.168.1.1", "169.254.1.1",
                    "100.64.0.1", "172.16.0.1", "198.19.0.1", "224.0.0.1", "0.0.0.0"):
            self.assertFalse(sources.is_public_v4(bad), f"{bad} 应被过滤")
        self.assertTrue(sources.is_public_v6("2606:4700::1"))
        self.assertFalse(sources.is_public_v6("2001:db8::1"))
        self.assertFalse(sources.is_public_v6("::1"))

    def test_load_history_missing(self):
        hist = sources.load_history("/tmp/definitely-not-exists-cfip.json")
        self.assertEqual(hist["ips"], {})


class TestSampler(unittest.TestCase):
    def setUp(self):
        self.raw = {
            "official_v4": ["104.16.0.0/13", "172.64.0.0/13"],
            "official_v6": ["2606:4700::/32"],
            "bgp_v4": ["104.16.0.0/13", "104.20.0.0/14"],
            "bgp_v6": [],
            "seeds": [
                {"ip": "104.16.5.5", "port": 443, "remark": "", "source": "ipdb_bestcf"},
                {"ip": "1.1.1.1", "port": 443, "remark": "", "source": "cmliu_pool"},
            ],
            "history": {"ips": {
                "104.16.9.9": {"score": 80, "family": 4, "seen_count": 3},
                "2606:4700::9": {"score": 70, "family": 6},
            }},
            "meta": {},
        }
        self.config = {
            "seed": 1,
            "sampling": {
                "max_candidates_v4": 40,
                "max_candidates_v6": 8,
                "per_official_range": 5,
                "per_bgp_prefix": 1,
                "history_neighborhood_size": 64,
                "history_neighborhood_ratio": 0.65,
                "community_seed_cap": 4,
            },
        }

    def test_build_respects_budget_and_history(self):
        out = sampler.build(self.config, self.raw, limit=40)
        self.assertLessEqual(len(out["v4"]), 40)
        self.assertGreater(len(out["v4"]), 0)
        srcs = {c["source"] for c in out["v4"]}
        self.assertIn("history_neighborhood", srcs, "历史邻域必须优先参与")
        self.assertIn(4, {6 if ":" in c["ip"] else 4 for c in out["v4"]})
        self.assertLessEqual(len(out["v6"]), 8)

    def test_neighborhood_same_subnet(self):
        import ipaddress
        import random
        near = sampler._neighborhood("104.16.9.9", random.Random(1), 4)
        for ip in near:
            self.assertEqual(ipaddress.ip_network(f"{ip}/24", strict=False),
                             ipaddress.ip_network("104.16.9.0/24"))

    def test_no_duplicate_candidates(self):
        out = sampler.build(self.config, self.raw, limit=40)
        ips = [c["ip"] for c in out["v4"]]
        self.assertEqual(len(ips), len(set(ips)), "候选去重失败")


class TestScore(unittest.TestCase):
    def test_norm_functions(self):
        self.assertAlmostEqual(score.latency_norm(0), 0.0)
        self.assertAlmostEqual(score.latency_norm(80), 0.5)
        self.assertEqual(score.speed_norm(0), 0.0)
        self.assertEqual(score.speed_norm(100), 1.0)

    def _config(self):
        return {
            "probe": {"min_success_rate": 0.6},
            "score": {
                "w_success": 0.42, "w_latency": 0.33, "w_speed": 0.15,
                "w_history": 0.10, "jitter_penalty": 0.6,
                "china_delta_per_norm": 15.0, "china_neutral": 0.35,
                "china_evidence_bonus": 2.0,
            },
        }

    def test_score_all_filters_and_neutral_china(self):
        cands = [
            {"ip": "1.1.1.1", "colo": "HKG", "success_rate": 0.9, "connect_ms": 30,
             "speed_mbps": 10, "jitter_ms": 2, "china_verified": True, "china_rtt_ms": 40},
            {"ip": "2.2.2.2", "colo": "NRT", "success_rate": 0.9, "connect_ms": 30,
             "speed_mbps": 10, "jitter_ms": 2, "china_verified": False},
            {"ip": "3.3.3.3", "colo": "LAX", "success_rate": 0.1, "connect_ms": 30},
            {"ip": "4.4.4.4", "success_rate": 0.9},  # 没 colo
        ]
        out = score.score_all(cands, self._config(), {"ips": {}})
        self.assertEqual(len(out), 2, "低成功率与无 colo 的应被淘汰")
        by_ip = {c["ip"]: c for c in out}
        self.assertIsNone(by_ip["2.2.2.2"]["china_norm"], "无三网证据时不写 china_norm")
        self.assertGreater(by_ip["1.1.1.1"]["score"], by_ip["2.2.2.2"]["score"],
                           "三网已验证且 RTT 低者应排更前")
        # 中性点的数学性质：无证据者分数 = 其自身其它项的加权平均
        self.assertAlmostEqual(
            by_ip["2.2.2.2"]["score"],
            100.0 * (0.42 * 0.9 + 0.33 * score.latency_norm(30) + 0.15 * score.speed_norm(10)) / (0.42 + 0.33 + 0.15 + 0.10),
            places=1,
        )
        # 已验证但三网很慢的，必须低于未验证的同等基础分（减分方向正确）
        slow = [{"ip": "5.5.5.5", "colo": "HKG", "success_rate": 0.9, "connect_ms": 30,
                 "speed_mbps": 10, "jitter_ms": 2, "china_verified": True, "china_rtt_ms": 900}]
        slow_scored = score.score_all(slow, self._config(), {"ips": {}})
        self.assertLess(slow_scored[0]["score"], by_ip["2.2.2.2"]["score"],
                        "三网慢的应被减分，而不是靠分母占便宜")
        self.assertEqual(out[0]["ip"], "1.1.1.1")

    def test_china_ranking_direction(self):
        """三网快→加分进榜；三网慢→减分掉榜；未验证→严格中性。"""
        base = {"colo": "HKG", "success_rate": 0.9, "connect_ms": 200,
                "speed_mbps": 3.0, "jitter_ms": 1.0}
        cands = [
            dict(base, ip="1.1.1.1", china_verified=True, china_rtt_ms=60),
            dict(base, ip="2.2.2.2"),
            dict(base, ip="3.3.3.3", china_verified=True, china_rtt_ms=400),
        ]
        out = score.score_all(cands, self._config(), {"ips": {}})
        order = [c["ip"] for c in out]
        self.assertEqual(order[0], "1.1.1.1", "三网 60ms 应排第一")
        self.assertEqual(order[-1], "3.3.3.3", "三网 400ms 应被减分排最后")
        neutral = [c for c in out if c["ip"] == "2.2.2.2"][0]
        fast = [c for c in out if c["ip"] == "1.1.1.1"][0]
        slow = [c for c in out if c["ip"] == "3.3.3.3"][0]
        self.assertGreater(fast["score"], neutral["score"])
        self.assertLess(slow["score"], neutral["score"])

    def test_rtt_and_speed_gates(self):
        """RTT 硬门槛与速度门槛必须真的挡住「高带宽远距离 POP」与「低带宽」。"""
        cfg = self._config()
        cfg["probe"]["max_rtt_ms"] = 150
        cfg["probe"]["speed_min_mbps"] = 3.0
        base = {"colo": "HKG", "success_rate": 0.9, "jitter_ms": 1.0}
        cands = [
            dict(base, ip="1.1.1.1", connect_ms=40, speed_mbps=20),    # 好
            dict(base, ip="2.2.2.2", connect_ms=300, speed_mbps=25),   # 高带宽但绕路 → 挡
            dict(base, ip="3.3.3.3", connect_ms=50, speed_mbps=0.5),   # 低带宽 → 挡
        ]
        out = score.score_all(cands, cfg, {"ips": {}})
        ips = [c["ip"] for c in out]
        self.assertEqual(ips, ["1.1.1.1"], f"只应保留合格项，实际 {ips}")

    def test_colo_drift_and_port_redundancy(self):
        """落点不稳定要扣分；多端口都能通的要加分。"""
        cfg = self._config()
        cfg["score"]["colo_drift_penalty"] = 5.0
        cfg["score"]["port_redundancy_bonus"] = 3.0
        cfg["probe"]["max_rtt_ms"] = 0
        cfg["probe"]["speed_min_mbps"] = 0
        base = {"colo": "HKG", "success_rate": 0.9, "connect_ms": 40,
                "speed_mbps": 10, "jitter_ms": 1.0, "ports_alive": [443]}
        cands = [
            dict(base, ip="1.1.1.1"),
            dict(base, ip="2.2.2.2", ports_alive=[443, 2053, 8443]),
        ]
        hist = {"ips": {
            "1.1.1.1": {"streak": 1, "colos": {"HKG": 3}},
            "2.2.2.2": {"streak": 1, "colos": {"HKG": 1, "SLC": 2, "LAX": 1}},
        }}
        out = score.score_all(cands, cfg, hist)
        by = {c["ip"]: c for c in out}
        self.assertEqual(by["2.2.2.2"]["colo_drift"], 3)
        self.assertGreater(by["1.1.1.1"]["score"], by["2.2.2.2"]["score"],
                           "漂移 3 个 POP 的地址必须被扣到后面")
        # 端口冗余单独的贡献：把漂移条件拉平后，多端口者更高
        hist2 = {"ips": {"1.1.1.1": {"streak": 1}, "2.2.2.2": {"streak": 1}}}
        out2 = score.score_all(cands, cfg, hist2)
        by2 = {c["ip"]: c for c in out2}
        self.assertGreater(by2["2.2.2.2"]["score"], by2["1.1.1.1"]["score"],
                           "多端口冗余应加分")
        self.assertEqual(by2["2.2.2.2"]["port_redundancy"], 3)

    def test_rtt_gate_adapts_on_slow_link(self):
        """链路整体绕远时，固定门槛应当自动放宽，而不是把候选全砍光。"""
        cfg = self._config()
        cfg["probe"]["max_rtt_ms"] = 150
        cfg["probe"]["speed_min_mbps"] = 0
        base = {"colo": "LAX", "success_rate": 0.9, "speed_mbps": 10, "jitter_ms": 1.0}
        cands = [dict(base, ip=f"10.0.0.{i}", connect_ms=200 + i * 10) for i in range(1, 6)]
        out = score.score_all(cands, cfg, {"ips": {}})
        self.assertTrue(out, "最快 200ms 高于门槛 150ms 时，应自动放宽而不是零合格")
        self.assertEqual(len(out), 5)

    def test_untested_speed_is_neutral_not_zero(self):
        """没进 L4 top_n 的候选（speed_mbps=None）不能被速度门槛误杀 ——
        这是实测一轮 300 候选、206 存活却 0 合格的根因。"""
        cfg = self._config()
        cfg["probe"]["speed_min_mbps"] = 3.0
        base = {"colo": "HKG", "success_rate": 0.9, "jitter_ms": 1.0, "connect_ms": 40}
        cands = [
            dict(base, ip="1.1.1.1", speed_mbps=None),   # 没测速 → 必须保留
            dict(base, ip="2.2.2.2", speed_mbps=0.5),    # 测过且慢 → 挡
            dict(base, ip="3.3.3.3", speed_mbps=10),     # 测过且快 → 留
        ]
        out = score.score_all(cands, cfg, {"ips": {}})
        ips = [c["ip"] for c in out]
        self.assertIn("1.1.1.1", ips, "未测速者按中性处理，不得被速度门槛误杀")
        self.assertNotIn("2.2.2.2", ips)
        self.assertIn("3.3.3.3", ips)
        by = {c["ip"]: c for c in out}
        self.assertIsNone(by["1.1.1.1"]["speed_norm"], "未测速者不写 speed_norm")

    def test_speed_gate_adapts_on_slow_link(self):
        """整轮测速都低于门槛（链路绕远）时，速度门槛应自适应放宽而不是零合格。"""
        cfg = self._config()
        cfg["probe"]["speed_min_mbps"] = 3.0
        base = {"colo": "LAX", "success_rate": 0.9, "jitter_ms": 1.0, "connect_ms": 400}
        cands = [dict(base, ip=f"10.0.0.{i}", speed_mbps=s)
                 for i, s in enumerate([2.5, 1.8, 0.9], 1)]
        out = score.score_all(cands, cfg, {"ips": {}})
        # 最快 2.5Mbps < 3.0 门槛 → 放宽到 1.5：2.5 与 1.8 留下，0.9 仍被挡
        self.assertEqual([c["ip"] for c in out], ["10.0.0.1", "10.0.0.2"])

    def test_carrier_buckets(self):
        scored = [
            {"ip": "1.1.1.1", "carrier_qualified": ["CM", "CU"], "speed_mbps": 10.0,
             "carriers": {"CM": {"rtt_ms": 50}, "CU": {"rtt_ms": 30}}},
            {"ip": "2.2.2.2", "carrier_qualified": ["CT"], "speed_mbps": 8.0,
             "carriers": {"CT": {"rtt_ms": 20}}},
            # 本地未测速：即使有三网证据也不进运营商档
            {"ip": "3.3.3.3", "carrier_qualified": ["CU"], "speed_mbps": None,
             "carriers": {"CU": {"rtt_ms": 10}}},
        ]
        buckets = score.carrier_buckets(scored)
        self.assertEqual(len(buckets["CM"]), 1)
        self.assertEqual(len(buckets["CU"]), 1)  # 未测速的 3.3.3.3 被挡
        self.assertEqual(len(buckets["CT"]), 1)


class TestSpeedMarking(unittest.IsolatedAsyncioTestCase):
    async def test_untested_marked_none_not_zero(self):
        """L4 只测 top_n：未测者必须记 None（没测），而不是 0.0（测了测速为零）。"""
        orig = probe.speed_probe

        async def fake_speed(ip, port, sni, timeout, ctx, ua, nbytes, streams=4, duration=5.0):
            return {"speed_mbps": 5.0, "bytes": 1, "streams": streams, "error": ""}

        probe.speed_probe = fake_speed
        try:
            cfg = {
                "identity": {"user_agent": "test"},
                "probe": {
                    "concurrency": 4,
                    "timeout_seconds": 3.0,
                    "speed_test": {"enabled": True, "top_n": 2, "rounds": 1,
                                   "bytes": 262144, "streams": 4},
                },
            }
            cands = [{"ip": f"10.0.0.{i}", "port": 443, "success_rate": 1.0,
                      "connect_ms": 10 * i} for i in range(1, 6)]
            out = await probe.run_speed(cands, cfg)
        finally:
            probe.speed_probe = orig
        tested = [c for c in out if c.get("speed_tested")]
        untested = [c for c in out if not c.get("speed_tested")]
        self.assertEqual(len(tested), 2, "top_n=2 只测 2 个")
        self.assertEqual(len(untested), 3)
        for c in untested:
            self.assertIsNone(c["speed_mbps"], f"{c['ip']} 未测速必须记 None 而非 0.0")
        for c in tested:
            self.assertEqual(c["speed_mbps"], 5.0)


class TestPublish(unittest.TestCase):
    def _config(self):
        return {"score": {"publish_top": [2, 5]}, "probe": {"ports": [443, 8443]}}

    def _scored(self):
        return [
            {"ip": "104.16.0.1", "port": 443, "colo": "HKG", "score": 90,
             "rounds": 3, "success_count": 3, "connect_ms": 30.0, "speed_mbps": 12.3,
             "carrier_qualified": ["CM"], "carriers": {"CM": {"rtt_ms": 40}}},
            {"ip": "104.16.0.2", "port": 8443, "colo": "NRT", "score": 80,
             "rounds": 3, "success_count": 3, "connect_ms": 40.0, "speed_mbps": 8.0,
             "carrier_qualified": [], "carriers": {}},
            {"ip": "2606:4700::1", "port": 443, "colo": "HKG", "score": 70,
             "rounds": 3, "success_count": 2, "connect_ms": 50.0, "speed_mbps": 5.0,
             "carrier_qualified": ["CT"], "carriers": {"CT": {"rtt_ms": 60}}},
        ]

    def test_fmt_host_ipv6_bracketed(self):
        self.assertEqual(publish._fmt_host({"ip": "2606:4700::1", "port": 443, "colo": "HKG"}),
                         "[2606:4700::1]:443#HKG")
        self.assertEqual(publish._fmt_host({"ip": "1.1.1.1", "port": 2053, "remark": "x"}),
                         "1.1.1.1:2053#x")

    def test_build_tree_family_split_and_base64(self):
        with tempfile.TemporaryDirectory() as tmp:
            files = publish.build_tree(self._scored(), {"HKG": self._scored()[:1],
                                                       "NRT": self._scored()[1:2]},
                                       {"CM": self._scored()[:1], "CU": [], "CT": self._scored()[2:]},
                                       self._config(), {}, tmp)
            ip_top = os.path.join(tmp, "ip", "top2.txt")
            v6_top = os.path.join(tmp, "ipv6", "top2.txt")
            self.assertTrue(os.path.exists(ip_top))
            self.assertTrue(os.path.exists(v6_top))
            v4_lines = open(ip_top, encoding="utf-8").read().strip().split("\n")
            self.assertEqual(len(v4_lines), 2)
            self.assertIn(":", v4_lines[0])
            v6_lines = open(v6_top, encoding="utf-8").read().strip().split("\n")
            self.assertTrue(v6_lines[0].startswith("[2606:"), "v6 必须带方括号")
            # base64 订阅体可解码回原文
            import base64
            raw = base64.b64decode(open(os.path.join(tmp, "base64.txt")).read()).decode()
            self.assertIn("104.16.0.1:443", raw)
            # CSV 表头对齐 CFST
            header = open(os.path.join(tmp, "speedtest.csv"), encoding="utf-8").readline().strip()
            self.assertIn("平均延迟", header)
            self.assertIn("下载速度", header)
            # 三网分档：档位文件必须恒存（空档位写空文件，订阅地址永远可访问）
            for name in ("cm", "cu", "ct", "cm-cu", "all"):
                p = os.path.join(tmp, "china", f"{name}.txt")
                self.assertTrue(os.path.exists(p), f"china/{name}.txt 必须存在")
            self.assertTrue(os.path.exists(os.path.join(tmp, "china", "cm-top10.txt")))
            cu = open(os.path.join(tmp, "china", "cu.txt"), encoding="utf-8").read()
            self.assertEqual(cu, "", "本轮无联通证据时空文件，而不是缺文件")
            cm = open(os.path.join(tmp, "china", "cm.txt"), encoding="utf-8").read().strip()
            self.assertIn("#CM-40ms-", cm, "运营商档位备注应带自己的 RTT 与 colo")
            main_line = open(os.path.join(tmp, "ip", "top2.txt"), encoding="utf-8").readline()
            self.assertIn("-CM", main_line, "主订阅也应标出已验证的运营商")
            self.assertGreater(len(files), 5)
            # 端口分档：配置里的每个端口都要有文件（即使该端口本轮没地址）
            for port in (443, 8443):
                self.assertTrue(os.path.exists(os.path.join(tmp, "port", f"{port}.txt")))
            # 段级分档
            self.assertTrue(os.path.exists(os.path.join(tmp, "segment", "top2.txt")))
            seg_line = open(os.path.join(tmp, "segment", "top2.txt"), encoding="utf-8").readline()
            self.assertIn("/24", seg_line, "段分档备注应写清 /24")

    def test_build_index_only_china_with_copy_buttons(self):
        """订阅页只出三网档位、每条链接带复制键、全量文件收录全部合格地址。"""
        scored = [
            {"ip": "104.16.0.1", "port": 443, "colo": "HKG", "score": 90,
             "carrier_qualified": ["CM", "CT"], "carriers": {"CM": {"rtt_ms": 40}, "CT": {"rtt_ms": 60}}},
            {"ip": "104.16.0.2", "port": 443, "colo": "HKG", "score": 80,
             "carrier_qualified": ["CU"], "carriers": {"CU": {"rtt_ms": 30}}},
            {"ip": "2606:4700:4700::1111", "port": 443, "colo": "HKG", "score": 85,
             "carrier_qualified": [], "carriers": {}},
            {"ip": "104.16.0.3", "port": 443, "colo": "HKG", "score": 70,
             "carrier_qualified": [], "carriers": {}},
        ]
        carriers = {"CM": scored[:1], "CU": scored[1:2], "CT": scored[:1]}
        cfg = {
            "identity": {"publish_base": "https://example.com/public"},
            "score": {"china_publish_top": [10, 20]},
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = publish.build_index(scored, carriers, cfg, tmp)
            self.assertEqual(path, os.path.join(tmp, "index.html"))
            html = open(path, encoding="utf-8").read()
            # 三网全量链接齐全，且带真实计数（CM/CT 各 1、CU 1、双通 0、任一 2）
            self.assertIn("https://example.com/public/china/cm.txt", html)
            self.assertIn("https://example.com/public/china/cu.txt", html)
            self.assertIn("https://example.com/public/china/ct.txt", html)
            self.assertIn("https://example.com/public/china/cm-cu.txt", html)
            self.assertIn("https://example.com/public/china/all.txt", html)
            self.assertIn("暂无合格地址", html, "双通本轮无人合格应明确标注")
            # 只出全量档：7 条链接（移动/联通/电信/双通/任一/合订/IPv6），每条带复制键
            self.assertEqual(html.count('class="copy"'), 7)
            self.assertNotIn("/ip/top", html)
            self.assertNotIn("top10", html)
            self.assertIn("https://example.com/public/dual/all.txt", html)
            self.assertIn("https://example.com/public/ipv6/all.txt", html)
            self.assertIn("copyLink", html)

    def test_csv_speed_is_mbs_not_mbps(self):
        """CFST 兼容 CSV 的「下载速度」列单位是 MB/s：测速层产出 Mbps，必须 ÷8 换算，
        未测速写空单元格而不是 0.00。"""
        with tempfile.TemporaryDirectory() as tmp:
            scored = [
                {"ip": "104.16.0.1", "port": 443, "colo": "HKG", "score": 90,
                 "rounds": 3, "success_count": 3, "connect_ms": 30.0, "speed_mbps": 12.3,
                 "carrier_qualified": [], "carriers": {}},
                {"ip": "104.16.0.2", "port": 443, "colo": "HKG", "score": 80,
                 "rounds": 3, "success_count": 3, "connect_ms": 40.0, "speed_mbps": None,
                 "carrier_qualified": [], "carriers": {}},
            ]
            publish.build_tree(scored, {"HKG": scored}, {"CM": [], "CU": [], "CT": []},
                               self._config(), {}, tmp)
            lines = open(os.path.join(tmp, "speedtest.csv"), encoding="utf-8").read().strip().split("\n")
            row1 = lines[1].split(",")
            row2 = lines[2].split(",")
            self.assertEqual(row1[5], "1.54", "12.3 Mbps 应换算成 1.54 MB/s")
            self.assertEqual(row2[5], "", "未测速应写空单元格")

    def test_publish_atomic_and_state(self):
        import json as _json
        with tempfile.TemporaryDirectory() as tmp:
            public_dir = os.path.join(tmp, "public")
            os.makedirs(public_dir)
            open(os.path.join(public_dir, "old.txt"), "w").close()  # 旧产物
            history = os.path.join(tmp, "state", "history.json")
            res = publish.publish(self._scored(), {"HKG": self._scored()[:1]},
                                  {"CM": self._scored()[:1], "CU": [], "CT": []},
                                  self._config(), {}, public_dir, history, {"candidates_ipv4": 3})
            self.assertFalse(os.path.exists(os.path.join(public_dir, "old.txt")),
                            "原子发布应清掉旧产物")
            self.assertFalse(os.path.exists(public_dir + ".tmp"), "临时目录应被移走而非残留")
            state = _json.load(open(os.path.join(public_dir, "scan-state.json"), encoding="utf-8"))
            self.assertEqual(state["published"], 3)
            self.assertEqual(state["ipv4"], 2)
            self.assertEqual(state["ipv6"], 1)
            self.assertIn("last_success_epoch", state)
            hist = _json.load(open(history, encoding="utf-8"))
            self.assertEqual(len(hist["ips"]), 3)


class TestChina(unittest.TestCase):
    def test_carrier_of(self):
        self.assertEqual(china.carrier_of(56040, ""), "CM")
        self.assertEqual(china.carrier_of(4837, ""), "CU")
        self.assertEqual(china.carrier_of(4134, ""), "CT")
        self.assertEqual(china.carrier_of(0, "China Mobile"), "CM")
        self.assertEqual(china.carrier_of(0, "China Unicom"), "CU")
        self.assertEqual(china.carrier_of(0, "China Telecom"), "CT")
        self.assertEqual(china.carrier_of(999999, "Hetzner"), "")

    def test_parse_results_counts_only_valid(self):
        payload = {"status": "finished", "results": [
            {"probe": {"asn": 56040, "network": "China Mobile"},
             "result": {"status": "finished", "statusCode": 200,
                        "rawBody": "fl=1f2\nh=1.1.1.1\ncolo=HKG\n", "timings": {"tcp": 42.5}}},
            {"probe": {"asn": 4837, "network": "China Unicom"},
             "result": {"status": "finished", "statusCode": 200,
                        "rawBody": "<html>blocked</html>", "timings": {"tcp": 30.0}}},
        ]}
        got = china.parse_results(payload)
        self.assertIn("CM", got)
        self.assertEqual(got["CM"]["ok"], 1)
        self.assertEqual(got["CM"]["rtt_ms"], 42.5)
        self.assertEqual(got["CM"]["colo"], "HKG")
        self.assertEqual(got["CU"]["ok"], 0, "没有 fl=/colo= 的响应该判为不合格")
        self.assertIsNone(got["CU"]["rtt_ms"])

    def test_pick_targets_diverse(self):
        cands = ([{"ip": f"10.0.0.{i}", "colo": "HKG", "success_rate": 0.9, "connect_ms": 10}
                  for i in range(1, 6)]
                 + [{"ip": f"10.1.0.{i}", "colo": "NRT", "success_rate": 0.9, "connect_ms": 20}
                    for i in range(1, 6)])
        picked = china.pick_targets(cands, 4, "diverse")
        self.assertEqual(len(picked), 4)
        self.assertEqual({c["colo"] for c in picked}, {"HKG", "NRT"}, "应按 colo 轮询覆盖")
        first = china.pick_targets(cands, 2, "sequential")
        self.assertEqual([c["colo"] for c in first], ["HKG", "HKG"])


if __name__ == "__main__":
    unittest.main()