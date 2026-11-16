#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v3.4.11 真机验证：连接级统计必须被 mitmproxy 真的触发（不是死代码）。

为什么单开一个测试：
  v3.4.11 新加的 client_connected / http_connect 是「靠方法名被 mitmproxy 找到」
  的钩子（mitmproxy 11 用 event.name == 方法名 动态匹配）。方法名写错、
  签名不对、或 mitmproxy 升级改了事件名 —— 直接调方法当然照样通过，
  但真机上永远不触发，计数永远是 0，于是「连上了但没走通」又被误报成
  「零流量」。这类静默死代码只有真起一个代理才抓得到（P74 同源教训）。

本测试真的：
  ① 起 mitmproxy（127.0.0.1，端口自动挑）挂上真实 SphAddon
  ② 经它访问一次 https://mp.weixin.qq.com/
  ③ 断言 连接数/隧道数/域名榜/耗时 都落了数

跑法（在 sphdl/ 下）：../.venv/Scripts/python.exe tests/verify_v3411_live_conn.py
无网络 / 端口全占 / 无交互会话 → SKIP（不算失败）。
"""
import asyncio
import os
import socket
import ssl
import sys
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("  [PASS] " if cond else "  [FAIL] ") + name
          + (f"  {detail}" if detail else ""))


def _pick_port(start=18899, tries=12):
    for p in range(start, start + tries):
        s = socket.socket()
        try:
            s.bind(("127.0.0.1", p))
            return p
        except OSError:
            continue
        finally:
            s.close()
    return None


PORT = _pick_port()
if PORT is None:
    print("SKIP: 18899~18910 端口全被占用，跳过真机连接测试")
    sys.exit(0)

from mitmproxy import addons                                   # noqa: E402
from mitmproxy.master import Master                            # noqa: E402
from mitmproxy.options import Options                          # noqa: E402

from sphdl.addon import SphAddon                               # noqa: E402
from sphdl.proxy_manager import (SELFTEST_SLOW_MS,             # noqa: E402
                                 apply_stream_policy)

print(f"== 真机：在 127.0.0.1:{PORT} 起 mitmproxy 并挂真实 SphAddon ==")

addon = SphAddon(None)
opts = Options(listen_host="127.0.0.1", listen_port=PORT, ssl_insecure=True)


def _run_engine():
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    async def main():
        m = Master(opts)
        m.addons.add(*addons.default_addons())
        m.addons.add(addon)
        apply_stream_policy(m)
        await m.run()

    loop.run_until_complete(main())


threading.Thread(target=_run_engine, daemon=True).start()

listening = False
for _ in range(150):
    try:
        s = socket.create_connection(("127.0.0.1", PORT), 0.3)
        s.close()
        listening = True
        break
    except OSError:
        time.sleep(0.1)

if not listening:
    print("SKIP: 代理端口未能监听（环境限制），跳过")
    sys.exit(0)

check("L1 代理已在监听", listening, f"port={PORT}")

proxy = f"http://127.0.0.1:{PORT}"
opener = urllib.request.build_opener(
    urllib.request.ProxyHandler({"https": proxy, "http": proxy}),
    urllib.request.HTTPSHandler(context=ssl._create_unverified_context()))

status, ms = 0, 0
t0 = time.time()
try:
    with opener.open("https://mp.weixin.qq.com/", timeout=10) as r:
        status = r.status
    ms = int((time.time() - t0) * 1000)
except Exception as e:                                        # noqa: BLE001
    print(f"SKIP: 经代理访问微信域名失败（{type(e).__name__}: {str(e)[:80]}），"
          "可能是本机无网络/被限流，跳过断言")
    sys.exit(0)

time.sleep(1.0)                       # 给事件循环把计数写完的时间

check("L2 经代理请求成功", status == 200, f"HTTP {status} / {ms}ms")
check("L3 http_connect 真的被触发（隧道数 ≥1）", addon.connect_count >= 1,
      f"connect_count={addon.connect_count}")
check("L4 client_connected 真的被触发", addon.conn_count >= 1,
      f"conn_count={addon.conn_count}")
check("L5 CONNECT 目标域名被记录",
      any("weixin.qq.com" in h for h in addon._conn_hosts),
      str(dict(addon._conn_hosts)))
check("L6 耗时被量到（最慢 >0）", addon.stat_slowest_ms > 0,
      f"slowest_ms={addon.stat_slowest_ms}")
check("L7 本机链路正常时不应有慢流",
      addon.stat_slowest_ms < SELFTEST_SLOW_MS,
      f"slowest_ms={addon.stat_slowest_ms} vs 阈值 {SELFTEST_SLOW_MS}")

print("\n" + "=" * 62)
fails = [n for n, ok, _ in RESULTS if not ok]
print(f"共 {len(RESULTS)} 项：通过 {len(RESULTS) - len(fails)}，失败 {len(fails)}")
if fails:
    for n in fails:
        print("  - " + n)
    sys.stdout.flush()
    os._exit(1)
print("全部通过 ✅")
sys.stdout.flush()
os._exit(0)
