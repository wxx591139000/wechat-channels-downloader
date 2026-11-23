#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v3.4.14 端到端验证：视频号页面 → 注入钩子 → bridge 回调 → 抓到候选。

为什么必须有这个测试：
  v3.4.11~v3.4.13 的修复（连接级统计 / 剥条件头 / no-store / 清磁盘缓存）
  全是**链路中间环节**的补丁。它们各自单测都过，但「用户点了视频，列表里
  到底出不出东西」这条最外层判据一直没人真机跑过 —— 每一环都对、串起来
  仍然抓不到，是这类问题最常见的失败模式（P77 同源）。

本测试真的：
  ① 起 mitmproxy（127.0.0.1，端口自动挑）挂真实 SphAddon（带 on_capture 回调）
  ② 经它 GET 视频号页面 —— 断言 HTML 里被塞进了 bridge 钩子，
     且钩子上报端口与实际监听端口一致（端口写错 = 钩子静默不回调）
  ③ 以 webview 的身份 POST /__sphdl/bridge，payload 用真实 fixture 的
     objectDesc（含 finder.video.qq.com 流地址 + decode_key）
     —— 断言 on_capture 真的被调用、url/decode_key/描述都对
  ④ 再 POST 一次同一条 —— 断言去重生效（不重复插行）

跑法（在 sphdl/ 下）：
  ../.venv/Scripts/python.exe tests/verify_v3414_e2e_capture.py
无网络 → ② 降级为 SKIP，③④ 仍跑（它们只走本机代理）。
"""
import asyncio
import json
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

FIXTURE = ROOT / "tests" / "fixtures" / "replay_payload.json"
PAGE_URL = "https://channels.weixin.qq.com/web/pages/home"
WX_UA = ("Mozilla/5.0 (Windows NT 10.0; WOW64) AppleWebKit/537.36 "
         "(KHTML, like Gecko) Chrome/81.0.4044.138 Safari/537.36 "
         "NetType/WIFI MicroMessenger/7.0.20.1781(0x6700143B) "
         "WindowsWechat(0x63090a13)")

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("  [PASS] " if cond else "  [FAIL] ") + name
          + (f"  {detail}" if detail else ""))


def skip(name, why):
    RESULTS.append((name, None, why))
    print(f"  [SKIP] {name}  {why}")


def _pick_port(start=18920, tries=15):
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


# ---------------------------------------------------------------- payload
def build_bridge_payload():
    """按注入脚本的真实格式造 bridge 回调：result 是**字符串**（safeStr）。"""
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    obj = data["object"][0]
    # fixture 里的流地址被脱敏成 encfilekey=TESTFIXTURE、且没有 decode_key
    # （真机 payload 才有）。这里补一个 decode_key，用来验证「解密钥匙
    # 会不会被解析链路带出来」——漏了它视频能抓到但下不下来。
    od = obj["object_desc"]
    od["media"][0]["decode_key"] = "TESTDECODEKEY0123456789"
    inner = {"errCode": 0, "errMsg": "ok", "objectDesc": od}
    return obj, {
        "url": "https://channels.weixin.qq.com/finder-preview/pages/sph?id=ARRALTExZ9",
        "cmdName": "H5ExtTransfer",
        "arguments": json.dumps({"oid": obj.get("id", "")}),
        "result": json.dumps(inner, ensure_ascii=False),
    }


def main():
    if not FIXTURE.exists():
        print(f"SKIP: 缺 fixture {FIXTURE}")
        return

    port = _pick_port()
    if port is None:
        print("SKIP: 18920~18934 端口全被占用")
        return

    from mitmproxy import addons
    from mitmproxy.master import Master
    from mitmproxy.options import Options

    from sphdl.addon import SphAddon
    from sphdl.proxy_manager import apply_stream_policy

    captured = []          # (vd, source)
    dups = []              # (vd, owner)

    addon = SphAddon(None, auto_download=False,
                     on_capture=lambda vd, src: captured.append((vd, src)))
    addon.on_duplicate = lambda vd, owner: dups.append((vd, owner))
    addon.natural_capture = False       # 单条 objectDesc，走即时捕获分支
    # 与 GUI 起代理时的动作一致：注入 JS 的回传端口必须跟随本次监听端口
    # （gui.py:953 同源）。少了这一步，钩子会回传 8899 → 非默认端口静默失效。
    addon.set_bridge_port(port)

    opts = Options(listen_host="127.0.0.1", listen_port=port, ssl_insecure=True)

    def _run_engine():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        async def _main():
            m = Master(opts)
            m.addons.add(*addons.default_addons())
            m.addons.add(addon)
            apply_stream_policy(m)
            await m.run()

        loop.run_until_complete(_main())

    threading.Thread(target=_run_engine, daemon=True).start()

    listening = False
    for _ in range(150):
        try:
            s = socket.create_connection(("127.0.0.1", port), 0.3)
            s.close()
            listening = True
            break
        except OSError:
            time.sleep(0.1)

    if not listening:
        print("SKIP: 代理端口未能监听（环境限制）")
        return

    print(f"== 真机：mitmproxy 起在 127.0.0.1:{port}，挂真实 SphAddon ==")
    check("E1 代理已监听", listening, f"port={port}")

    proxy = f"http://127.0.0.1:{port}"
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"https": proxy, "http": proxy}),
        urllib.request.HTTPSHandler(context=ssl._create_unverified_context()))

    # ---------------- ② 页面注入 ----------------
    print("\n== A. 视频号页面注入（真实网络；不通则 SKIP）==")
    html = ""
    ctype = ""
    cc = ""
    etag = None
    status = 0
    try:
        req = urllib.request.Request(PAGE_URL, headers={"User-Agent": WX_UA})
        with opener.open(req, timeout=15) as r:
            status = r.status
            ctype = r.headers.get("Content-Type", "") or ""
            cc = r.headers.get("Cache-Control", "") or ""
            etag = r.headers.get("ETag")
            html = r.read().decode("utf-8", "replace")
    except Exception as e:                                    # noqa: BLE001
        skip("A 页面注入", f"经代理取视频号页面失败（{type(e).__name__}）")

    if status:
        check("A1 页面请求成功", status == 200, f"HTTP {status} / {ctype[:40]}")
        check("A2 是 HTML（只有 HTML 才可注入）", "text/html" in ctype.lower(),
              ctype[:60])
        check("A3 页面里塞进了 bridge 钩子", "__sphdl_hooked" in html)
        check("A4 钩子上报端口 == 实际监听端口", f"127.0.0.1:{port}/__sphdl/bridge" in html)
        check("A5 注入的是「包装 WeixinJSBridge.invoke」而不是别的",
              "WeixinJSBridge" in html and "cmdName" in html)
        check("A6 引擎侧记到 bridge_html ≥1", addon.stat_bridge_html >= 1,
              f"bridge_html={addon.stat_bridge_html}")
        check("A7 页面响应被改成不缓存（防下次 304）", "no-store" in cc, cc[:60])
        check("A8 响应里的 ETag 被摘掉", not etag, f"etag={etag}")

    # ---------------- ③④ bridge 回调 ----------------
    print("\n== B. bridge 回调 → 候选（模拟 webview 上报）==")
    obj, payload = build_bridge_payload()
    expect_url = obj["object_desc"]["media"][0]["url"]
    expect_md5 = obj["object_desc"]["media"][0]["md5sum"]

    def post_bridge(data):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/__sphdl/bridge", data=body,
            headers={"Content-Type": "text/plain;charset=UTF-8",
                     "User-Agent": WX_UA})
        try:
            with opener.open(req, timeout=10) as r:
                return r.status
        except urllib.error.HTTPError as e:                    # 代理可能回 200 空
            return e.code
        except Exception:                                     # noqa: BLE001
            return 0

    # 握手（hb）
    hb_before = addon.hb_count
    post_bridge({"url": payload["url"], "hb": 1})
    time.sleep(0.4)
    check("B1 hb 心跳被记账", addon.hb_count > hb_before,
          f"hb_count={addon.hb_count}")

    post_bridge(payload)
    for _ in range(40):                     # 解析在独立线程，等它跑完
        if captured:
            break
        time.sleep(0.1)

    check("B2 bridge 回调真的产出候选", len(captured) >= 1,
          f"captured={len(captured)}")
    if captured:
        vd, src = captured[0]
        check("B3 候选 URL 就是 payload 里那条流", getattr(vd, "url", "") == expect_url,
              str(getattr(vd, "url", ""))[:70])
        check("B4 decode_key 被带出来", bool(getattr(vd, "decode_key", "")))
        check("B5 video_id(md5sum) 解析正确",
              getattr(vd, "video_id", "") == expect_md5, str(getattr(vd, "video_id", ""))[:36])
        check("B6 描述非空", bool((getattr(vd, "description", "") or "").strip()),
              (getattr(vd, "description", "") or "")[:30])
        check("B7 捕获来源标的是 bridge（用户能看出走哪条路）",
              "bridge" in src.lower(), src)
        check("B8 引擎侧 stat_captured ≥1", addon.stat_captured >= 1,
              f"stat_captured={addon.stat_captured}")

    # ④ 去重
    n_before = len(captured)
    post_bridge(payload)
    time.sleep(1.2)
    check("B9 同一条再报一次不重复插行", len(captured) == n_before,
          f"captured={len(captured)}（应为 {n_before}）")
    check("B10 重复命中有记录（用于刷新统计数）", len(dups) >= 1,
          f"dups={len(dups)}")

    # ---------------- 汇总 ----------------
    bad = [n for n, ok, _ in RESULTS if ok is False]
    skipped = [n for n, ok, _ in RESULTS if ok is None]
    print("\n" + "=" * 62)
    print(f"共 {len(RESULTS)} 项：通过 {len(RESULTS) - len(bad) - len(skipped)}，"
          f"失败 {len(bad)}，跳过 {len(skipped)}")
    print("全部通过 ✅" if not bad else "有失败 ❌")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
