"""v3.4.12 回归：视频号页面「本地缓存 304 → 钩子无处可挂」。

背景（用户 2026-11-23 报）：v3.4.11 抓不到，而同一台机器 v3.4.10 能抓。
日志特征 —— 有播放、有流量（finder.video.qq.com 24 次），但
「页面注入 0 次 / 捕获 0 个」。实测证明注入代码没坏（同一路径不带条件头
请求 → 200 + 注入成功），真因是 webview 发 If-None-Match → 服务器回 304，
304 没有 body，注入没有落点。

本测试守三件事：
  A 单元：条件请求头被剥掉（且只对视频号页面剥，不误伤别的站点）
  B 真机：同一 URL「直连带 ETag」= 304、「经代理带 ETag」= 200 + 注入成功
  C 诊断：page>0 但 bridge_html==0 → kind=nocache（不是 nohook）
"""
import asyncio
import os
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mitmproxy import addons as maddons                       # noqa: E402
from mitmproxy.master import Master                          # noqa: E402
from mitmproxy.options import Options                       # noqa: E402
from mitmproxy.test import tflow                             # noqa: E402

from sphdl import config                                     # noqa: E402
from sphdl.addon import SphAddon                             # noqa: E402
from sphdl.proxy_manager import apply_stream_policy          # noqa: E402

PORT = 18878
PAGE = "https://channels.weixin.qq.com/web/pages/home"

_results = []


def check(name, cond, detail=""):
    _results.append((bool(cond), name, detail))
    print(("  ✓ " if cond else "  ✗ ") + name + (f"  [{detail}]" if detail else ""))


# ─────────────────── A. 单元：条件请求头剥离 ───────────────────
print("== A. 条件请求头剥离 ==")
addon = SphAddon(None)

f = tflow.tflow()
f.request.method = "GET"
f.request.host = "channels.weixin.qq.com"
f.request.path = "/web/pages/home"
f.request.headers["If-None-Match"] = 'W/"abc123"'
f.request.headers["If-Modified-Since"] = "Mon, 23 Nov 2026 10:00:00 GMT"
addon.request(f)
check("A1 视频号页面的 If-None-Match 被剥掉",
      "if-none-match" not in f.request.headers,
      repr(f.request.headers.get("if-none-match")))
check("A2 If-Modified-Since 被剥掉",
      "if-modified-since" not in f.request.headers)
check("A3 stat_bridge_refresh 计数 +1", addon.stat_bridge_refresh == 1,
      f"refresh={addon.stat_bridge_refresh}")

f2 = tflow.tflow()
f2.request.method = "GET"
f2.request.host = "example.com"
f2.request.path = "/x"
f2.request.headers["If-None-Match"] = 'W/"keep"'
addon.request(f2)
check("A4 非视频号站点的条件头**不动**（不误伤）",
      f2.request.headers.get("if-none-match") == 'W/"keep"')

f3 = tflow.tflow()
f3.request.method = "GET"
f3.request.host = "channels.weixin.qq.com"
f3.request.path = "/web/pages/home"
addon.request(f3)
check("A5 没有条件头时不误计数", addon.stat_bridge_refresh == 1,
      f"refresh={addon.stat_bridge_refresh}")

# 响应侧：304 HTML 要进 stat_bridge_html（诊断能看见）
f4 = tflow.tflow(resp=True)
f4.request.host = "channels.weixin.qq.com"
f4.request.path = "/web/pages/home"
f4.response.status_code = 304
f4.response.headers["content-type"] = "text/html; charset=utf-8"
f4.response.content = b""
addon.response(f4)
check("A6 304 页面计入 stat_bridge_html（留痕）",
      addon.stat_bridge_html == 1, f"html={addon.stat_bridge_html}")
check("A7 304 不算注入", addon.bridge_hooked_pages == 0)

diag = addon.sniff_diagnostics()
check("A8 诊断快照暴露 bridge_html / bridge_refresh",
      "bridge_html" in diag and "bridge_refresh" in diag,
      f"{diag.get('bridge_html')},{diag.get('bridge_refresh')}")

# 每轮清零
addon.stat_bridge_html = 5
addon.stat_bridge_refresh = 7
addon.reset_sniff_stats()
check("A9 reset_sniff_stats 清零新字段",
      addon.stat_bridge_html == 0 and addon.stat_bridge_refresh == 0)

# ─────────────── B. 真机：直连 304 / 经代理 200+注入 ───────────────
print("== B. 真机对比（直连 vs 经代理）==")
direct = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),                       # 显式不走代理
    urllib.request.HTTPSHandler(context=ssl._create_unverified_context()))

etag = None
try:
    with direct.open(PAGE, timeout=15) as r:
        etag = r.headers.get("etag")
        check("B1 直连首次请求 200", r.status == 200, f"etag={etag}")
except Exception as e:                                       # noqa: BLE001
    check("B1 直连首次请求 200", False, f"{type(e).__name__}: {e}")

if etag:
    req = urllib.request.Request(PAGE, headers={"If-None-Match": etag})
    try:
        with direct.open(req, timeout=15) as r:
            code_direct = r.status
    except urllib.error.HTTPError as e:
        code_direct = e.code
    except Exception as e:                                   # noqa: BLE001
        code_direct = f"{type(e).__name__}"
    print(f"     直连带 ETag → {code_direct}")

    # 起真引擎
    live = SphAddon(None)
    opts = Options(listen_host="127.0.0.1", listen_port=PORT, ssl_insecure=True)

    def _run():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        async def _main():
            m = Master(opts)
            m.addons.add(*maddons.default_addons())
            m.addons.add(live)
            apply_stream_policy(m)
            await m.run()

        loop.run_until_complete(_main())

    threading.Thread(target=_run, daemon=True).start()
    for _ in range(150):
        try:
            socket.create_connection(("127.0.0.1", PORT), 0.3).close()
            break
        except OSError:
            time.sleep(0.1)

    via = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": f"http://127.0.0.1:{PORT}",
                                     "https": f"http://127.0.0.1:{PORT}"}),
        urllib.request.HTTPSHandler(context=ssl._create_unverified_context()))
    try:
        _r = via.open(urllib.request.Request(
            PAGE, headers={"If-None-Match": etag}), timeout=20)
        body = _r.read()
        code_proxy = _r.status
        _cc = (_r.headers.get("cache-control") or "").lower()
        _etag_after = _r.headers.get("etag")
    except urllib.error.HTTPError as e:                       # noqa: BLE001
        body, code_proxy, _cc, _etag_after = b"", e.code, "", None
    except Exception as e:                                    # noqa: BLE001
        body, code_proxy, _cc, _etag_after = b"", f"{type(e).__name__}: {e}", "", None

    print(f"     经代理带同一 ETag → {code_proxy}, {len(body)}B, "
          f"注入={b'__sphdl_hooked' in body}")
    check("B2 直连带 ETag 得到 304（复现客户现场）", code_direct == 304,
          f"实际={code_direct}")
    check("B3 经代理同条件请求被改成 200（不再吃缓存）", code_proxy == 200,
          f"实际={code_proxy}")
    check("B4 经代理拿到的页面里有注入标记",
          b"__sphdl_hooked" in body)
    check("B5 引擎侧记录到强制刷新", live.stat_bridge_refresh >= 1,
          f"refresh={live.stat_bridge_refresh}")
    check("B6 引擎侧注入计数 +1", live.bridge_hooked_pages == 1,
          f"injected={live.bridge_hooked_pages}")
    check("B7 响应头改成不缓存（no-store）", "no-store" in _cc, f"cc={_cc[:40]}")
    check("B8 响应里的 ETag 被摘掉（下次不会再 304）",
          not _etag_after, f"etag={_etag_after}")
else:
    for n in ("B2 直连带 ETag 得到 304", "B3 经代理改成 200",
              "B4 页面含注入标记", "B5 记录强制刷新", "B6 注入计数 +1"):
        check(n, False, "B1 未拿到 ETag，无法继续")

# ─────────────────── C. 诊断分支 nocache ───────────────────
print("== C. 看门狗分支 ==")
try:
    import inspect
    from sphdl.gui import App

    src = inspect.getsource(App._warn_capture_failed)
    check("C1 存在 nocache 分支文案", '"nocache"' in src and "本地缓存" in src)
    wd = inspect.getsource(App._watch_capture_failed) \
        if hasattr(App, "_watch_capture_failed") else ""
    check("C2 nocache 判定用 bridge_html==0", "bridge_html" in wd or
          "bridge_html" in inspect.getsource(App), "（在看门狗 tick 里）")
except Exception as e:                                        # noqa: BLE001
    check("C1 存在 nocache 分支文案", False, f"{type(e).__name__}: {e}")

# ─────────────────── 汇总 ───────────────────
ok = sum(1 for p, _n, _d in _results if p)
total = len(_results)
print(f"\nRESULT: {ok}/{total} passed")
for p, n, d in _results:
    if not p:
        print(f"  FAIL: {n}  {d}")
sys.stdout.flush()
os._exit(0 if ok == total else 1)
