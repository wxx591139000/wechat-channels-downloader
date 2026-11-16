#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v3.4.9 回归：抓不到视频时的"诊断归因"必须说实话。

背景（2026-11-16）：客户用 v3.4.5 报「抓不到视频号」，日志里
  · `页面注入 0 次`、`钩子心跳×0`、`API直嗅` 里**一次 channels.weixin.qq.com 都没有**
  · 同期反复出现 `mp.weixin.qq.com /mp/jsmonitor`、`apis.map.qq.com`
  · 批量拉取时「找到的窗口标题不像视频号（微信）」
  · 但 `已退出微信：Weixin.exe, WeChatAppEx.exe` → 视频号容器进程确实在跑
也就是说：**根本没有视频号页面流量进代理**，但旧诊断把它算进
`stat_channels_hits`（只要 *.qq.com）→ 弹窗告诉他"视频号在活动，
页面开太早，重启微信"，客户按提示重开三次也修不好。

本测试锁三件事：
  A 统计口径 —— 视频号页面(channels.*) 与其它微信流量必须分开计数
  B 归因顺序 —— 没有视频号页面时必须先判 nopage，不能报"页面开太早"
  C 现场证据 —— 客户日志存为 fixture，其事实结论不许被未来改动推翻

跑法（在 sphdl/ 下）：python tests/verify_v349_diagnosis.py
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("  [PASS] " if cond else "  [FAIL] ") + name
          + (f"  {detail}" if detail else ""))


from sphdl.addon import SphAddon          # noqa: E402
from sphdl import config                  # noqa: E402


class _Req:
    def __init__(self, host):
        self.pretty_host = host
        self.host = host
        self.path = "/probe"
        self.headers = {}
        self.method = "GET"


class _Flow:
    def __init__(self, host):
        self.request = _Req(host)
        self.response = None


# ---------- A. 统计口径 ----------
print("=" * 74)
print("A 统计口径（视频号页面 vs 其它微信流量）")
print("=" * 74)
a = SphAddon(None)
for h in ("channels.weixin.qq.com", "channels.weixin.qq.com",
          "mp.weixin.qq.com", "apis.map.qq.com", "res.wx.qq.com"):
    a.request(_Flow(h))
d = a.sniff_diagnostics()
check("A1 视频号页面单独计数 = 2", d["channels_page_hits"] == 2,
      str(d["channels_page_hits"]))
check("A2 其它微信流量 = 3", d["wx_other_hits"] == 3, str(d["wx_other_hits"]))
check("A3 总数仍为 5（兼容旧字段）", d["channels_hits"] == 5,
      str(d["channels_hits"]))
check("A4 域名榜按次数排序", d["wx_hosts"][0][0] == "channels.weixin.qq.com"
      and d["wx_hosts"][0][1] == 2, str(d["wx_hosts"][:2]))
check("A5 注入目标域名来自 config（不写死）",
      config.BRIDGE_HOOK_HOSTS == ("channels.weixin.qq.com",),
      str(config.BRIDGE_HOOK_HOSTS))

# ---------- B. 计数重置 ----------
print("\n" + "=" * 74)
print("B 每轮嗅探必须清零（否则上一轮的命中会污染本轮归因）")
print("=" * 74)
a.reset_sniff_stats()
d2 = a.sniff_diagnostics()
check("B1 page/other 清零", d2["channels_page_hits"] == 0
      and d2["wx_other_hits"] == 0)
check("B2 域名榜清空", d2["wx_hosts"] == [])
check("B3 tls_fail 清零", d2["tls_fail"] == 0)
a.request(_Flow("mp.weixin.qq.com"))
check("B4 清零后只统计新的流量",
      a.sniff_diagnostics()["channels_page_hits"] == 0
      and a.sniff_diagnostics()["wx_other_hits"] == 1)

# ---------- C. 归因顺序（静态） ----------
print("\n" + "=" * 74)
print("C 归因顺序与文案")
print("=" * 74)
gui = (ROOT / "sphdl" / "gui.py").read_text(encoding="utf-8", errors="replace")
wd = gui[gui.index("def _start_capture_watchdog"):gui.index("def _warn_capture_failed")]
check("C1 看门狗取用了新字段",
      "channels_page_hits" in wd and "wx_other_hits" in wd)
_i_nopage = wd.find('"nopage"')
_i_nohook = wd.find('"nohook"')
check("C2 nopage 判定在 nohook 之前", 0 < _i_nopage < _i_nohook,
      f"nopage@{_i_nopage} nohook@{_i_nohook}")
check("C3 nopage 条件是「视频号页面 = 0 且其它流量 ≥ 3」",
      re.search(r'page == 0 and other >= 3', wd) is not None)
check("C4 kind=nopage 传入的是其它流量次数",
      'self._warn_capture_failed("nopage", other' in wd)
check("C5 nohook 传的是视频号页面次数（回退 hits）",
      'self._warn_capture_failed("nohook", page or hits' in wd)
check("C6 弹窗不再无条件写「检测到视频号在活动」",
      '"  检测到视频号在活动，但没抓到视频"' in gui   # 仅作 .get 兜底
      and '"  没看到视频号页面：可能没打开 PC 端「视频号」"' in gui)
check("C7 nopage 的处置步骤是「打开 PC 端视频号窗口」",
      "必须**弹出单独的窗口**" in gui)
check("C8 nopage 时按钮不再劝人重启微信",
      'text="重启微信（可选）" if kind == "nopage"' in gui)
check("C9 弹窗展示命中的微信域名", "本次命中的微信域名" in gui)
check("C10 日志里带命中域名（客服可据此定位）",
      "_hosts_txt" in gui and "命中：{_hosts_txt}" in gui)

# ---------- D. 客户现场日志（fixture） ----------
print("\n" + "=" * 74)
print("D 客户日志事实（2026-11-15 v3.4.5 抓不到）")
print("=" * 74)
fx = ROOT / "tests" / "fixtures" / "customer_20261115_v345.log"
log = fx.read_text(encoding="utf-8", errors="replace") if fx.exists() else ""
check("D0 fixture 存在", bool(log), fx.name if log else "缺失")
check("D1 日志里 0 次 channels 页面请求",
      "API直嗅: channels.weixin.qq.com" not in log)
check("D2 日志里有公众号埋点流量（说明代理对微信是通的）",
      log.count("API直嗅: mp.weixin.qq.com") >= 5,
      f"{log.count('API直嗅: mp.weixin.qq.com')} 次")
check("D3 从未注入过任何页面（页面注入 0 次）",
      "页面注入 0 次" in log and "JS 注入成功" not in log
      and "bridge 钩子已注入" not in log)
check("D4 批量拉取时找不到视频号窗口",
      "找到的窗口标题不像视频号" in log)
check("D5 视频号容器进程当时确实在跑（不是没装/没开微信）",
      "已退出微信：Weixin.exe, WeChatAppEx.exe" in log)
check("D6 结论：该日志属于「没有视频号页面流量」，不是「页面开太早」",
      ("API直嗅: channels.weixin.qq.com" not in log)      # 无页面
      and log.count("API直嗅: mp.weixin.qq.com") >= 5)    # 有其它微信流量

print()
ok = sum(1 for _, p, _ in RESULTS if p)
print(f"RESULT: {'ALL PASS' if ok == len(RESULTS) else 'FAIL'} ({ok}/{len(RESULTS)})")
for n, p, _ in RESULTS:
    if not p:
        print("  未通过: " + n)
sys.exit(0 if ok == len(RESULTS) else 1)
