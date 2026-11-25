#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v3.4.20 守卫：LiteApp（微信 4.2 小程序渲染）注入链路。

融合来源：ltaoo/wx_channels_download PR #611（commit faf36a3，2026-11-23）。
上游的关键观察 —— 也是本测试要锁死的东西：

  1. LiteApp 页面的 libpag SDK 从 `res.wx.qq.com` 加载，路径形如
     `/t/wx_fed/cdn_libs/res/libpag/<ver>/libpag.min.js`；
  2. 这个响应体是纯 JS，**末尾追加**运行时即可，不必改原代码；
  3. 追加后必须 no-store + 去掉 ETag，否则下次命中缓存、钩子又没了
     （与我们自己的页面 HTML 是同一个 P77 类问题）；
  4. 数据回传走 `res.wx.qq.com/__sphdl/liteapp/capture`（代理 mock），
     必须回 `Access-Control-Allow-Origin: https://liteapp.weixin.qq.com`，
     否则 fetch 静默 reject，表现是「注入了、但一条数据都没有」。

本测试**不联网**：直接构造 mitmproxy 的 flow 调 addon 的钩子，
断言字节/头部/回包，再用真实 fixture 的 objectDesc 走一遍捕获。

跑法（在 sphdl/ 下）：
  ../.venv/Scripts/python.exe tests/verify_v3420_liteapp_hook.py
"""
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from mitmproxy import connection, http                        # noqa: E402

from sphdl import liteapp as L                                # noqa: E402
from sphdl.addon import SphAddon                              # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "replay_payload.json"
SDK_URL = "https://res.wx.qq.com/t/wx_fed/cdn_libs/res/libpag/3.4.9/libpag.min.js"
SDK_BODY = b'console.log("libpag sdk v3.4.9");'
CAP_URL = "https://res.wx.qq.com" + L.CAPTURE_PATH

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("  [PASS] " if cond else "  [FAIL] ") + name
          + (f"  {detail}" if detail else ""))


def make_flow(method, url, body=b"", headers=None):
    flow = http.HTTPFlow(
        connection.Client(peername=("127.0.0.1", 50000),
                          sockname=("127.0.0.1", 8899)),
        connection.Server(address=("res.wx.qq.com", 443)))
    flow.request = http.Request.make(method, url, body, headers or {})
    return flow


def with_response(flow, status=200, body=SDK_BODY,
                  headers=None):
    flow.response = http.Response.make(
        status, body,
        headers or {"Content-Type": "application/javascript; charset=utf-8",
                    "ETag": '"abc"', "Last-Modified": "x",
                    "Content-Length": str(len(body))})
    return flow


def main():
    print("== A. 模块自检（纯函数，离线）==")
    fails = [n for n, ok, _ in L.selftest() if not ok]
    check("A1 liteapp.selftest 全绿", not fails, str(fails))

    addon = SphAddon(None, auto_download=False)
    addon.natural_capture = False

    print("\n== B. SDK 注入：追加而不是替换 ==")
    f = with_response(make_flow("GET", SDK_URL))
    addon.response(f)
    got = f.response.content or b""
    check("B1 原 SDK 字节一个不少", SDK_BODY in got)
    check("B2 末尾真的追加了运行时", L.MARKER.encode() in got)
    check("B3 长度按实际明文重算",
          f.response.headers.get("Content-Length") == str(len(got)),
          f'{f.response.headers.get("Content-Length")} vs {len(got)}')
    check("B4 已删 ETag / Last-Modified",
          "ETag" not in f.response.headers
          and "Last-Modified" not in f.response.headers)
    check("B5 标了 no-store（否则下次命中缓存，钩子消失）",
          f.response.headers.get("Cache-Control") == "no-store",
          str(f.response.headers.get("Cache-Control")))

    print("\n== C. 幂等 / 不误伤 ==")
    n1 = len(f.response.content or b"")
    f2 = with_response(make_flow("GET", SDK_URL))
    addon.response(f2)
    n2 = len(f2.response.content or b"")
    check("C1 两次注入结果等长（不叠加）", n1 == n2, f"{n1} vs {n2}")
    check("C2 运行时只追加一次（按整段源码计数）",
          (f2.response.content or b"").count(L.LOADER_JS.encode()) == 1,
          str((f2.response.content or b"").count(L.LOADER_JS.encode())))

    other = with_response(
        make_flow("GET", "https://res.wx.qq.com/t/wx_fed/cdn_libs/res/other.js"),
        body=b"console.log(1);")
    addon.response(other)
    check("C3 同域下的别的 JS 不注入",
          L.MARKER.encode() not in (other.response.content or b""))

    bad = make_flow("GET", SDK_URL)
    bad.response = http.Response.make(
        304, b"", {"Content-Type": "application/javascript"})
    addon.response(bad)              # 不应抛异常
    check("C4 SDK 回 304 时不炸、不注入（无 body 可追加）",
          L.MARKER.encode() not in (bad.response.content or b""))

    print("\n== D. 回传端点：CORS 与状态包 ==")
    opt = make_flow("OPTIONS", CAP_URL)
    addon.request(opt)
    check("D1 OPTIONS 回 204", opt.response is not None
          and opt.response.status_code == 204,
          str(opt.response.status_code if opt.response else None))
    check("D2 OPTIONS 放行 liteapp 域",
          opt.response is not None
          and opt.response.headers.get("Access-Control-Allow-Origin")
          == L.LITEAPP_ORIGIN,
          str(opt.response.headers.get("Access-Control-Allow-Origin")
              if opt.response else None))

    st = make_flow("POST", CAP_URL, b'{"kind":"status","stage":"ready"}',
                   {"Content-Type": "application/json"})
    addon.request(st)
    check("D3 状态包也回 200 + CORS", st.response is not None
          and st.response.status_code == 200
          and st.response.headers.get("Access-Control-Allow-Origin")
          == L.LITEAPP_ORIGIN)

    print("\n== E. 条件请求：必须强制回源才有 body ==")
    g = make_flow("GET", SDK_URL, b"", {"If-None-Match": '"abc"',
                                        "If-Modified-Since": "x"})
    addon.request(g)
    check("E1 If-None-Match 被剥掉", "If-None-Match" not in g.request.headers)
    check("E2 If-Modified-Since 被剥掉",
          "If-Modified-Since" not in g.request.headers)

    print("\n== F. 真实 objectDesc 走通捕获（与 loader 发的包同形）==")
    if not FIXTURE.exists():
        check("F1 fixture 存在", False, str(FIXTURE))
    else:
        data = json.loads(FIXTURE.read_text(encoding="utf-8"))
        od = data["object"][0]["object_desc"]
        od["media"][0]["decode_key"] = "TESTDECODEKEY0123456789"
        captured = []
        addon.on_capture = lambda vd, src: captured.append((vd, src))
        payload = json.dumps({"method": "finderGetCommentDetail",
                              "objectDesc": od}, ensure_ascii=False).encode()
        cap = make_flow("POST", CAP_URL, payload,
                        {"Content-Type": "application/json"})
        addon.request(cap)
        check("F1 回包 200（页面侧不受影响）", cap.response is not None
              and cap.response.status_code == 200)
        for _ in range(60):
            if captured:
                break
            time.sleep(0.05)
        check("F2 解析线程真的捕获到了", bool(captured),
              f"captured={len(captured)}")
        if captured:
            vd, src = captured[0]
            check("F3 来源标成 LiteApp钩子", src == "LiteApp钩子", src)
            check("F4 带出了流地址", bool(vd.url), str(vd.url)[:60])
            check("F5 带出了 decode_key",
                  vd.decode_key == "TESTDECODEKEY0123456789",
                  str(vd.decode_key))

    print("\n== G. 接线守卫：别让代码绕开这些口子 ==")
    ad = (ROOT / "sphdl" / "addon.py").read_text(encoding="utf-8")
    check("G1 addon 真的 import 了 liteapp", "from . import liteapp" in ad)
    check("G2 response() 里先判 SDK 再走旧注入点",
          ad.find("liteapp.is_sdk_request(host, flow.request.path)")
          < ad.find("config.INJECT_JS_MARKER in flow.request.path"))
    check("G3 回传端点用 is_capture_request 判定",
          "liteapp.is_capture_request(_lh, req.path)" in ad)
    check("G4 注入后强制 no-store", 'resp.headers["Cache-Control"] = "no-store"' in ad)
    mn = (ROOT / "main.py").read_text(encoding="utf-8")
    check("G5 冻结包能用 --selftest-liteapp 自检（售后排查）",
          "--selftest-liteapp" in mn and "run_selftest_liteapp" in mn)

    print("\n" + "=" * 60)
    bad = [n for n, ok, _ in RESULTS if not ok]
    print(f"共 {len(RESULTS)} 项，失败 {len(bad)} 项"
          + ("" if bad else "，全绿 ✅") + ("" if not bad else f"：{bad}"))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
