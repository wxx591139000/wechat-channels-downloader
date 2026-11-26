#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v3.4.17 守卫：`response()` 只认 200/206 把 201 挡在门外 —— 视频号分享页的
数据接口因此整整被丢掉，工具的「API 直嗅」一次都看不到它。

背景（2026-11-24 00:20 真机，微信 4.2.0.13）：
  桌面微信里点 `https://weixin.qq.com/sph/<id>` 分享链接，打开的是
  **真网页** `channels.weixin.qq.com/finder-preview/pages/sph`（200 text/html，
  钩子能注入），页面随后发
  `POST /finder-preview/api/feed/get_feed_info` —— 响应是 **201** + JSON。
  而 addon 的 response() 里写着 `if resp.status_code not in (200, 206): return`，
  于是这条响应被直接 return 掉：不嗅探、不记日志、也不解析。
  类型上它和「接口没数据」不可区分，排查时会一路往网络/证书方向跑偏。

本测试锁：
  ① 201 的 JSON（含 object_desc）必须被捕获 —— 这是本条修复的核心
  ② 200 / 202 同样要捕获（收口成 2xx 通吃，不能倒回白名单）
  ③ 304 / 500 仍然不捕获（缓存与非成功响应不该被当数据）
  ④ 分享页 get_feed_info 的真实结构（只有 feedInfo，没有 media）不许崩、
     也不许被误判成「抓到视频」
  ⑤ 文案守卫：不能再教客户去点桌面版根本不存在的「转发 → 复制链接」
  ⑥ 默认（未开 SPHDL_DEBUG）不允许把 finder-preview 响应写盘

跑法（在 sphdl/ 下）：
  ../.venv/Scripts/python.exe tests/verify_v3417_http201_sniff.py
"""
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

FIXTURE = ROOT / "tests" / "fixtures" / "replay_payload.json"

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("  [PASS] " if cond else "  [FAIL] ") + name
          + (f"  {detail}" if detail else ""))


def mk_flow(path="/finder-preview/api/feed/get_feed_info?shortUri=X",
            ctype="application/json; charset=utf-8", status=201,
            host="channels.weixin.qq.com", body=b"{}"):
    from mitmproxy import connection, http
    from mitmproxy.test import tutils
    c = connection.Client(peername=("127.0.0.1", 1), sockname=("127.0.0.1", 2))
    s = connection.Server(address=("1.2.3.4", 443))
    f = http.HTTPFlow(c, s)
    f.request = tutils.treq()
    f.response = tutils.tresp()
    f.request.host = host
    f.request.path = path
    f.request.scheme = "https"
    f.response.status_code = status
    f.response.headers["content-type"] = ctype
    f.response.content = body
    return f


def main():
    from sphdl.addon import SphAddon

    captured = []

    def _mk():
        a = SphAddon(None, auto_download=False,
                     on_capture=lambda vd, src: captured.append((vd, src)))
        a.natural_capture = False        # 单条/列表都走即时捕获分支
        return a

    payload = FIXTURE.read_bytes()
    obj = json.loads(payload)
    n_feed = len(obj["object"]) if isinstance(obj.get("object"), list) else 1

    print(f"== A. 201 必须被嗅探（核心回归；夹具 {len(payload)}B / {n_feed} 条）==")
    a = _mk()
    a.response(mk_flow(status=201, body=payload))
    check("A1 201 的 object_desc 被捕获", len(captured) >= 1,
          f"captured={len(captured)}")
    if captured:
        vd, src = captured[0]
        check("A2 来源标为 API直嗅", "API直嗅" in src, src)
        check("A3 标题已解析出来", bool(vd.description), vd.description[:24])

    print("\n== B. 2xx 全都要（不能倒回 200/206 白名单）==")
    for st in (200, 202):
        captured.clear()
        b = _mk()
        b.response(mk_flow(status=st, body=payload))
        check(f"B{st} {st} 仍能捕获", len(captured) >= 1,
              f"captured={len(captured)}")

    print("\n== C. 非 2xx 不许进 ==")
    for st in (304, 500):
        captured.clear()
        c = _mk()
        c.response(mk_flow(status=st, body=payload))
        check(f"C{st} {st} 不捕获", len(captured) == 0, f"captured={len(captured)}")

    print("\n== D. 分享页 get_feed_info 真实结构：不许崩、不许误判 ==")
    real = {
        "data": {
            "authorInfo": {"nickname": "中国西藏网"},
            "feedInfo": {"description": "65年换了人间丨次仁的苦难与新生（上）",
                         "likeCountFmt": "10", "forwardCountFmt": "12",
                         "coverUrl": "https://finder.video.qq.com/251/20304/x"},
            "sceneInfo": {"dynamicExportId": "export/UzFfAgtgekIE"},
            "errMsg": {"type": 0},
        },
        "errCode": 0,
        "errMsg": "",
    }
    captured.clear()
    d = _mk()
    ok = True
    try:
        d.response(mk_flow(status=201, body=json.dumps(real).encode()))
    except Exception as e:                        # noqa: BLE001
        ok = False
        check("D1 不抛异常", False, f"{type(e).__name__}: {e}")
    if ok:
        check("D1 不抛异常", True)
        check("D2 没有 media → 不误判成抓到视频", len(captured) == 0,
              f"captured={len(captured)}")

    print("\n== E. 文案守卫：桌面版没有「复制链接」==")
    pipe = (ROOT / "sphdl" / "pipeline.py").read_text(encoding="utf-8")
    gui = (ROOT / "sphdl" / "gui.py").read_text(encoding="utf-8")
    check("E1 pipeline 不再写「转发 → 复制链接」", "转发 → 复制链接" not in pipe)
    check("E2 pipeline 指明真因（liteapp 本地渲染，页面不走网络）",
          "liteapp" in pipe and "内部通道" not in pipe)
    # ★ v3.4.24 反转：界面上的「4.2 兼容」按钮已下线，日志不能再指向它。
    check("E3 pipeline 给出可执行的路（不劝降级、不改微信设置、能发给客服）",
          ("不需要降级微信" in pipe or "不用降级微信" in pipe)
          and "退出微信" in pipe and "复制日志" in pipe)
    check("E4 gui 明确写出桌面「没有复制链接」", "没有" in gui and "复制链接" in gui)
    # ★ v3.4.18：E5 换了判据，不是放宽。
    #   v3.4.17 时 native 文案只会说「走内部通道、桌面没复制链接」——因为当时
    #   确实没有解法。v3.4.18 找到了 handleFinder 开关，native 文案改成讲
    #   「liteapp 本地渲染 + 拿不到 decode_key」并给出【一键兼容 4.2】。
    #   v3.4.24 那个按钮下线（客户从没在界面上见过它），文案改为给用户真能
    #   自己做的三步。守卫的**目的没变**：GUI 必须把真因写给用户、不能只说"没抓到"。
    check("E5 gui native 文案点明真因（4.2 liteapp 本地渲染 / 拿不到 decode_key）",
          "liteapp" in gui and "decode_key" in gui)
    check("E6 gui native 文案给出用户自己能做到的步骤",
          "启动嗅探" in gui and "复制日志" in gui and "一键兼容 4.2" not in gui)

    print("\n== F. 默认不把 finder-preview 响应写盘 ==")
    from sphdl.logger import logger
    dump = Path(logger._log_path).parent / "finder_preview_dump.jsonl"
    before = dump.exists() and dump.stat().st_size or 0
    f = _mk()
    f.response(mk_flow(status=201, body=payload))
    after = dump.exists() and dump.stat().st_size or 0
    check("F1 未开 SPHDL_DEBUG 时不写 finder-preview 落盘",
          after == before, f"{before} -> {after}")

    print("\n== G. addon 源码不再用 200/206 白名单 ==")
    src = (ROOT / "sphdl" / "addon.py").read_text(encoding="utf-8")
    check("G1 已改成 2xx 区间判断", "200 <= resp.status_code < 300" in src)
    # 只剩小程序 mp4 落盘那一处用 200/206（那是 Range 直下，语义正确）；
    # sniff 这条路径上不许再有第二处。
    check("G2 sniff 路径上不再有 (200, 206) 白名单",
          src.count("not in (200, 206)") <= 1,
          f"命中 {src.count('not in (200, 206)')} 处")

    total = len(RESULTS)
    ok_n = sum(1 for _, c, _ in RESULTS if c)
    print(f"\n===== {ok_n}/{total} 通过 =====")
    if ok_n != total:
        for n, c, dd in RESULTS:
            if not c:
                print(f"  FAILED: {n} {dd}")
    return 0 if ok_n == total else 1


if __name__ == "__main__":
    sys.exit(main())
