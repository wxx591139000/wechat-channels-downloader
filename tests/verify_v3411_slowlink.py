#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v3.4.11 回归：把「连上了但没走通」与「压根没连」分开，并且识别「自检通过但极慢」。

背景（2026-11-16 客户 v3.4.10 实报，日志见 fixtures/customer_20261116_v3410.log）：
    [OK] 代理自检通过（经 8899 访问微信域名：HTTP 200 / **11294ms**）
    [WARN] 已运行 60 秒，但**没有任何流量经过代理**（页面注入 0 / 流活动 无 / 捕获 0）
    客户那边：视频号打不开，提示「暂无法观看此视频，可尝试切换网络或检查是否配置代理」

三条同时成立只有一个解释：**微信确实连了代理（VIP 隧道建立），
但每条请求都卡在 mitmproxy 连上游（IPv6 劣化，11 秒）直到超时**。
旧统计只看「视频流 206 / 页面注入 / 捕获」，卡住的隧道三项都不计 →
日志写成「零流量」→ 客户被引导去反复重启微信（三次无效，微信一直是配合的）。

本测试锁四件事：
  A 连接级统计（client_connected / http_connect / 慢流 / 上游失败）必须真数
  B 「自检通过但 >3000ms」必须判 slow，不能再说「代理没问题」
  C IPv6 判据必须含「能用但慢」这一档（TCP 通 ≠ 能用）
  D 告警文案必须按「隧道数」分支：连上了就别再让客户重启微信

跑法（在 sphdl/ 下）：../.venv/Scripts/python.exe tests/verify_v3411_slowlink.py
"""
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("  [PASS] " if cond else "  [FAIL] ") + name
          + (f"  {detail}" if detail else ""))


# ─────────────────────── A. 连接级统计（真实 mitmproxy 对象）───────────────────────
print("\n== A. 连接级统计（真实 HTTPFlow，不用假宿主）==")

from mitmproxy.test import tflow                 # noqa: E402

from sphdl.addon import SLOW_MS, SphAddon        # noqa: E402

addon = SphAddon(None)
addon.out_dir = str(ROOT / "dist" / "_test_tmp")  # 不在测试里落盘到用户目录

f1 = tflow.tflow(resp=True)
f1.request.host = "channels.weixin.qq.com"
f1.request.path = "/web/pages/home"
addon.http_connect(f1)
check("A1 http_connect 计入隧道数", addon.connect_count == 1,
      f"connect_count={addon.connect_count}")
check("A2 CONNECT 目标进域名榜",
      addon._conn_hosts.get("channels.weixin.qq.com") == 1,
      str(addon._conn_hosts))

for _ in range(3):
    addon.client_connected(object())
check("A3 client_connected 计入连接数", addon.conn_count == 3,
      f"conn_count={addon.conn_count}")

# ★ A3.5 真实验证：经 mitmproxy 自己的 AddonManager 触发事件，而不是直接调方法。
#   为什么必须这样：mitmproxy 11 按「事件名 = 方法名」动态找钩子
#   （HttpConnectHook.name == "http_connect"）。方法名写错 / 签名不对时，
#   直接调方法照样通过，但真机上永远不触发 —— 这类"静默死代码"只有走
#   真实 invoke_addon 才抓得到（P74 教训的同类）。
import asyncio                                    # noqa: E402

from mitmproxy.proxy.layers.http._hooks import HttpConnectHook      # noqa: E402
from mitmproxy.proxy.server_hooks import ClientConnectedHook        # noqa: E402
from mitmproxy.test import taddons                                  # noqa: E402

check("A3a 事件名就是 http_connect（方法名与之对齐）",
      HttpConnectHook.name == "http_connect", HttpConnectHook.name)
check("A3b 事件名就是 client_connected",
      ClientConnectedHook.name == "client_connected", ClientConnectedHook.name)

addon.reset_sniff_stats()
with taddons.context(addon) as tctx:
    mgr = tctx.master.addons
    fc = tflow.tflow()
    fc.request.method = "CONNECT"
    fc.request.host = "finder.video.qq.com"
    fc.request.path = "finder.video.qq.com:443"
    asyncio.run(mgr.invoke_addon(addon, HttpConnectHook(fc)))
    asyncio.run(mgr.invoke_addon(addon, ClientConnectedHook(object())))
check("A3c 真实事件触发后隧道数 +1（钩子没写死）",
      addon.connect_count == 1, f"connect_count={addon.connect_count}")
check("A3d 真实事件触发后连接数 +1",
      addon.conn_count == 1, f"conn_count={addon.conn_count}")
check("A3e 真实事件把 CONNECT 目标记进榜",
      addon._conn_hosts.get("finder.video.qq.com") == 1, str(addon._conn_hosts))
addon.reset_sniff_stats()

# 慢请求：request() 打 t0，response() 用差值判慢
f2 = tflow.tflow(resp=True)
f2.request.host = "mp.weixin.qq.com"
_ = addon.request(f2)
check("A4 request() 写了起始时刻",
      bool((f2.metadata or {}).get(addon._t0_meta_key)),
      str(f2.metadata))
f2.metadata[addon._t0_meta_key] = time.time() - 11.29   # 客户实测 11294ms
addon.response(f2)
check("A5 11 秒的请求被记为慢流", addon.stat_slow_flows == 1,
      f"slow_flows={addon.stat_slow_flows}")
check("A6 最慢耗时被记下（≈11.29s）", 11000 <= addon.stat_slowest_ms <= 12000,
      f"slowest_ms={addon.stat_slowest_ms}")
check("A7 最慢域名被记下", addon.stat_slowest_host == "mp.weixin.qq.com",
      addon.stat_slowest_host)

f3 = tflow.tflow(resp=True)
f3.request.host = "channels.weixin.qq.com"
_ = addon.request(f3)
addon.response(f3)                                   # t0 刚写，毫秒级
check("A8 正常请求不算慢流", addon.stat_slow_flows == 1,
      f"slow_flows={addon.stat_slow_flows}")

f4 = tflow.tflow(resp=True)
f4.request.host = "finder.video.qq.com"
_ = addon.request(f4)
f4.error = "ConnectionResetError: upstream timeout"
addon.error(f4)
check("A9 error 计入上游失败", addon.stat_upstream_err == 1,
      f"upstream_err={addon.stat_upstream_err}")

d = addon.sniff_diagnostics()
for k in ("conn_count", "connect_count", "upstream_err", "slow_flows",
          "slowest_ms", "slowest_host", "conn_hosts"):
    check(f"A10 诊断快照含 {k}", k in d, "")

addon.reset_sniff_stats()
zero = (addon.conn_count, addon.connect_count, addon.stat_upstream_err,
        addon.stat_slow_flows, addon.stat_slowest_ms)
check("A11 新一轮嗅探清零连接级统计（不污染下一轮）", zero == (0, 0, 0, 0, 0), str(zero))
check("A12 reset 后域名榜清空", not addon._conn_hosts, str(addon._conn_hosts))
check("A13 SLOW_MS 为 3000ms", SLOW_MS == 3000, str(SLOW_MS))

# ─────────────────────── B. 自检：通过 ≠ 可用 ───────────────────────
print("\n== B. 代理自检三档 ==")

from sphdl.proxy_manager import (SELFTEST_SLOW_MS, proxy_selftest,   # noqa: E402
                                 selftest_verdict)

check("B1 正常耗时判 fast", selftest_verdict(True, 802) == "fast",
      selftest_verdict(True, 802))
check("B2 客户实测 11294ms 判 slow（关键）",
      selftest_verdict(True, 11294) == "slow",
      selftest_verdict(True, 11294))
check("B3 恰好 3000ms 仍算 fast（边界）",
      selftest_verdict(True, SELFTEST_SLOW_MS) == "fast", "")
check("B4 3001ms 判 slow", selftest_verdict(True, 3001) == "slow", "")
check("B5 不通判 fail", selftest_verdict(False, 0) == "fail", "")
_ok, _detail = proxy_selftest(1)                      # 不打桩，只验证返回形状
check("B6 proxy_selftest 仍返回二元组（旧调用不破）",
      isinstance((_ok, _detail), tuple) and len((_ok, _detail)) == 2,
      str((_ok, _detail))[:60])

# ─────────────────────── C. IPv6 判据含「能用但慢」───────────────────────
print("\n== C. IPv6 判据：TCP 通 ≠ 能用 ==")

from sphdl import netfix                         # noqa: E402

check("C1 v6/v4 都正常 → ok", netfix.judge_v6(True, 300, True, 300) == "ok", "")
check("C2 v6 不通、v4 通 → fail", netfix.judge_v6(False, 2500, True, 320) == "fail", "")
check("C3 v6 通但 11294ms → slow（TCP 探活会漏判的那一格）",
      netfix.judge_v6(True, 11294, True, 320) == "slow", "")
check("C4 v6 相对慢 3 倍以上且 >1.2s → slow",
      netfix.judge_v6(True, 1500, True, 300) == "slow", "")
check("C5 v6 略慢（900ms vs 300ms）→ 仍 ok", netfix.judge_v6(True, 900, True, 300) == "ok", "")
check("C6 v4 也不通 → unknown（没有参考系，不瞎改）",
      netfix.judge_v6(True, 100, False, 0) == "unknown", "")
check("C7 NET_SLOW_MS 为 2500", netfix.NET_SLOW_MS == 2500, str(netfix.NET_SLOW_MS))

# 打桩 _probe_family，验证 diagnose_weixin_v6 的口径与 detail 可读性
_orig_probe = netfix._probe_family


def _fake_probe_slow(host, family, timeout=0.8):
    if family == netfix.socket.AF_INET6:
        return True, 11294, ""
    return True, 320, ""


def _fake_probe_ok(host, family, timeout=0.8):
    return True, (300 if family == netfix.socket.AF_INET6 else 320), ""


def _fake_probe_fail(host, family, timeout=0.8):
    if family == netfix.socket.AF_INET6:
        return False, 2500, "TimeoutError"
    return True, 320, ""


try:
    netfix._probe_family = _fake_probe_slow
    v, detail = netfix.diagnose_weixin_v6()
    check("C8 探测到 v6 慢 → verdict=slow", v == "slow", v)
    check("C9 detail 带前后毫秒数（客户能看懂）",
          "11294" in detail and "320" in detail, detail)

    netfix._probe_family = _fake_probe_fail
    v, detail = netfix.diagnose_weixin_v6()
    check("C10 探测到 v6 不通 → verdict=fail", v == "fail", v)
    check("C11 detail 说明 IPv6 不通/IPv4 正常", "IPv6" in detail and "IPv4" in detail, detail)

    netfix._probe_family = _fake_probe_ok
    v, detail = netfix.diagnose_weixin_v6()
    check("C12 都正常 → verdict=ok", v == "ok", v)
finally:
    netfix._probe_family = _orig_probe

# 兜底补丁：force + 自定义 reason，且能还原
netfix.reset_for_tests()
check("C13 兜底前未装补丁", netfix.status()["patched"] is False, "")
netfix.install_prefer_ipv4(force=True, reason="代理到微信域名 11294ms 过慢")
check("C14 force 装上补丁", netfix.status()["patched"] is True, "")
check("C15 reason 写的是真实病因（不是「手动强制」）",
      "11294" in (netfix.status().get("reason") or ""),
      netfix.status().get("reason"))
netfix.reset_for_tests()
check("C16 reset 后补丁已还原", netfix.status()["patched"] is False, "")

# ─────────────────────── D. 告警按隧道数分支 ───────────────────────
print("\n== D. 零流量告警：连上了就别再让客户重启微信 ==")

import types                                     # noqa: E402

from sphdl.gui import App                        # noqa: E402


class _Addon:
    """只给告警逻辑需要的字段（gui 里是 duck typing）。"""
    last_stream_ts = 0.0
    last_bridge_ts = 0.0
    capture_count = 0
    conn_count = 0
    connect_count = 0
    stat_slow_flows = 0
    stat_slowest_ms = 0
    stat_slowest_host = ""
    stat_upstream_err = 0
    _conn_hosts = {}


def _mk_self(verdict="slow", logs=None):
    logs = logs if logs is not None else []
    fake = types.SimpleNamespace(
        push_log=lambda lvl, msg: logs.append((lvl, msg)),
        _no_traffic_warned=False,
        _proxy_selftest=("HTTP 200 / 11294ms", "HTTP 200 / 11294ms"),
        _proxy_selftest_verdict=verdict,
        port=8899,
    )
    fake._warn_connected_but_stuck = (
        lambda now, started, a, conn:
        App._warn_connected_but_stuck(fake, now, started, a, conn))
    fake._check_system_proxy = lambda: (True, "127.0.0.1:8899")
    return fake


# D1：隧道 > 0（微信连了，但没走通）→ 新分支
a1 = _Addon()
a1.connect_count = 4
a1._conn_hosts = {"channels.weixin.qq.com": 3, "mp.weixin.qq.com": 1}
a1.stat_slow_flows = 2
a1.stat_slowest_ms = 11294
a1.stat_slowest_host = "channels.weixin.qq.com"
logs1 = []
fake1 = _mk_self("slow", logs1)
now = time.time()
fake1._sniff_started_ts = now - 70
App._diagnose_no_traffic(fake1, now, a1)
text1 = "\n".join(m for _l, m in logs1)
check("D1 隧道>0 时走「连上了但没走通」分支",
      "收到了微信的连接" in text1, text1.splitlines()[0][:70] if text1 else "(无日志)")
check("D2 文案明确「不要再反复重启微信」（关键：旧文案害客户白折腾）",
      "不要再反复重启微信" in text1, "")
check("D3 不再出现旧的「完全退出微信」引导", "完全退出微信" not in text1, "")
check("D4 文案带隧道数", "隧道 4 个" in text1, "")
check("D5 文案带命中域名", "channels.weixin.qq.com×3" in text1, "")
check("D6 文案带最慢耗时", "11294ms" in text1, "")
check("D7 自检为 slow 时点明「通过但极慢」", "通过但极慢" in text1, "")

# D8：隧道 = 0 → 老分支（微信真没走代理）
a0 = _Addon()
logs0 = []
fake0 = _mk_self("fast", logs0)
fake0._sniff_started_ts = now - 70
App._diagnose_no_traffic(fake0, now, a0)
text0 = "\n".join(m for _l, m in logs0)
check("D8 隧道=0 仍是「没有任何流量经过代理」老分支",
      "没有任何流量经过代理" in text0, "")
check("D9 老分支保留「完全退出微信」引导", "完全退出微信" in text0, "")

# D10：不到 60 秒不告警
logs_early = []
fake_e = _mk_self("fast", logs_early)
fake_e._sniff_started_ts = now - 10
App._diagnose_no_traffic(fake_e, now, a0)
check("D10 未满 60 秒不告警", not logs_early, f"{len(logs_early)} 条")

# D11：已经抓到了就不告警
a_ok = _Addon()
a_ok.capture_count = 3
logs_ok = []
fake_ok = _mk_self("fast", logs_ok)
fake_ok._sniff_started_ts = now - 70
App._diagnose_no_traffic(fake_ok, now, a_ok)
check("D11 已抓到视频则不告警", not logs_ok, f"{len(logs_ok)} 条")

# ─────────────────────── E. 客户日志 fixture 的结论不许被推翻 ───────────────────────
print("\n== E. 客户现场证据（fixtures/customer_20261116_v3410.log）==")

log = (ROOT / "tests" / "fixtures" / "customer_20261116_v3410.log").read_text(
    encoding="utf-8", errors="replace")
m = re.search(r"代理自检通过.*?HTTP (\d+) / (\d+)ms", log)
check("E1 自检确实是通过的（所以旧逻辑说「代理没问题」）", bool(m), m.group(0) if m else "")
ms = int(m.group(2)) if m else 0
check("E2 自检耗时 > 3000ms（→ v3.4.11 必须判 slow）", ms > SELFTEST_SLOW_MS, f"ms={ms}")
check("E3 同一份日志里报了「没有任何流量经过代理」",
      "没有任何流量经过代理" in log, "")
check("E4 该结论在 v3.4.11 下会被改判（slow + 连上了）",
      selftest_verdict(True, ms) == "slow", selftest_verdict(True, ms))
check("E5 客户日志不含个人路径（可安全入库）",
      not re.search(r"C:\\Users\\[A-Za-z]", log), "")

# ─────────────────────── F. 自检兜底：慢 → 自动改 IPv4 → 用前后数字说话 ───────────────────────
print("\n== F. 自检兜底流程 ==")

import sphdl.proxy_manager as _pm                       # noqa: E402
from sphdl.gui import SniffEngine                       # noqa: E402

_orig_selftest_ms = _pm.proxy_selftest_ms
_orig_diag = netfix.diagnose_weixin_v6


class _EngineFake:
    def __init__(self, logs):
        self.app = types.SimpleNamespace(
            push_log=lambda lvl, msg: logs.append((lvl, msg)),
            _proxy_selftest=None,
            _proxy_selftest_verdict="",
        )


def _run_selftest(seq, diag=("slow", "channels.weixin.qq.com：IPv6 11294ms / IPv4 320ms")):
    """seq: [(ok, detail, ms), ...] 依次返回；模拟真机的多次测量。"""
    queue = list(seq)
    _pm.proxy_selftest_ms = lambda port, **kw: queue.pop(0)
    netfix.diagnose_weixin_v6 = lambda *a, **kw: diag
    logs = []
    netfix.reset_for_tests()
    try:
        SniffEngine._selftest(_EngineFake(logs), 8899)
    finally:
        _pm.proxy_selftest_ms = _orig_selftest_ms
        netfix.diagnose_weixin_v6 = _orig_diag
    text = "\n".join(m for _l, m in logs)
    return text, netfix.status().get("patched"), netfix.status().get("reason"), logs


# F1-F4：首测 11294ms → 兜底 → 重测 320ms
text, patched, reason, _logs = _run_selftest(
    [(True, "HTTP 200 / 11294ms", 11294), (True, "HTTP 200 / 320ms", 320)])
check("F1 首测慢时点明「通过但极慢」", "通过但极慢" in text, "")
check("F2 点出客户会看到的那句报错（便于对照）",
      "暂无法观看此视频" in text, "")
check("F3 打印了 v6/v4 实测对比", "IPv6 11294ms / IPv4 320ms" in text, "")
check("F4 自动装了 IPv4 补丁", patched is True, f"patched={patched}")
check("F5 补丁 reason 记录真实病因", "11294" in (reason or ""), reason or "")
check("F6 重测变快后报告前后对比（11294ms → 320ms）",
      "11294ms → 320ms" in text, "")
check("F7 结论给的是「可以重开视频号」而不是重启微信",
      "重开视频号" in text and "完全退出微信" not in text, "")
netfix.reset_for_tests()

# F8：首测就快 → 不兜底
text2, patched2, _r2, _l2 = _run_selftest([(True, "HTTP 200 / 415ms", 415)])
check("F8 首测正常时不触发兜底（不瞎装补丁）", patched2 is False, f"patched={patched2}")
check("F9 首测正常时仍是「微信没走代理」的老结论",
      "收不到流量就是微信没走代理" in text2, "")
netfix.reset_for_tests()

# F10：改完仍慢 → 明确说不是 IPv6 的问题，指向网络
text3, _p3, _r3, _l3 = _run_selftest(
    [(True, "HTTP 200 / 11294ms", 11294), (True, "HTTP 200 / 9800ms", 9800)])
check("F10 改后仍慢时明确「不是 IPv6 的问题」",
      "仍然慢" in text3 and "不是 IPv6 的问题" in text3, "")
check("F11 改后仍慢时给出可操作项（换网络/热点）",
      "热点" in text3 or "换网络" in text3, "")
netfix.reset_for_tests()

# F12：自检直接失败 → 走杀毒/防火墙方向，不跑 IPv6 兜底
text4, patched4, _r4, _l4 = _run_selftest([(False, "URLError: 拒绝连接", 0)])
check("F12 自检失败时指向杀毒/防火墙", "杀毒" in text4 or "防火墙" in text4, "")
check("F13 自检失败时不装 IPv4 补丁（不是这个病）", patched4 is False, f"patched={patched4}")
netfix.reset_for_tests()

# ─────────────────────── 汇总 ───────────────────────
print("\n" + "=" * 62)
fails = [n for n, ok, _ in RESULTS if not ok]
print(f"共 {len(RESULTS)} 项：通过 {len(RESULTS) - len(fails)}，失败 {len(fails)}")
if fails:
    print("失败项：")
    for n in fails:
        print("  - " + n)
    sys.exit(1)
print("全部通过 ✅")
