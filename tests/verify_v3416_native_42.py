#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v3.4.16 守卫：微信 4.2「原生播放」这件事必须被正确识别与如实告知。

背景（2026-11-23 真机，微信 4.2.0.13）：
  视频号首页/播放页改成**原生渲染** —— 全程 0 次 channels.weixin.qq.com 的
  HTML 请求（注入 0 次、心跳 0），但播放时 `finder.video.qq.com/...stodownload`
  的 206 video/mp4 分片照走代理。于是：
    · 桥钩子这条路（靠 HTML 注入）在这一版**根本不会触发**
    · 光凭流 URL 能下到字节，但那是**加密分片**：整段无 ftyp/moov，
      没有 object_desc 里的 decode_key 就放不了

本测试锁三件事，防止「静默假装成功」再回来：
  ① 裸流兜底只收**真视频**（image/jpg 的封面不许进清单）
  ② 裸流兜底按 encfilekey 去重（同一条反复播只收一条）
  ③ 流活动判据认 200（只认 206 时，CDN 回 200 就会被误报「没在播」）
  ④ 看门狗能区分 native（流有、页面没有）与 nopage（都没），且文案提到 decode_key
  ⑤ 管道遇到「加密但没有钥匙」必须报错且**不落盘**，不许当成功
  ⑥ SPHDL_DEBUG=1 能让 debug 日志真的开起来（原来这个开关是死的）

跑法（在 sphdl/ 下）：../.venv/Scripts/python.exe tests/verify_v3416_native_42.py
"""
import os
import subprocess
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


def mk_flow(path="/251/20302/stodownload?encfilekey=EFK123&hy=SH&idx=1",
            ctype="video/mp4", status=206, host="finder.video.qq.com",
            clen="262144"):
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
    if status is None:
        f.response = None
        return f
    f.response.status_code = status
    f.response.headers["content-type"] = ctype
    if clen:
        f.response.headers["content-length"] = clen
    f.response.content = b"x" * 16
    return f


def main():
    from sphdl.addon import SphAddon

    captured = []

    def _mk():
        a = SphAddon(None, auto_download=False,
                     on_capture=lambda vd, src: captured.append((vd, src)))
        a.natural_capture = True
        return a

    print("== A. 裸流兜底只收真视频、按 encfilekey 去重 ==")
    a = _mk()
    a.response(mk_flow(ctype="image/jpg", clen="27365"))
    check("A1 封面（image/jpg）不进清单", len(captured) == 0,
          f"captured={len(captured)}")
    a.response(mk_flow())
    time.sleep(0.2)
    check("A2 视频分片（video/mp4）收进清单", len(captured) == 1,
          f"captured={len(captured)}")
    if captured:
        vd, src = captured[0]
        check("A3 来源标为裸流兜底", "裸流" in src, src)
        check("A4 URL 带 encfilekey 原样保留", "encfilekey=EFK123" in vd.url,
              vd.url[-60:])
        check("A5 没有标题时描述为空（界面显示未取到标题）", vd.description == "",
              repr(vd.description))
    a.response(mk_flow())
    time.sleep(0.2)
    check("A6 同一条再播一次不重复收", len(captured) == 1,
          f"captured={len(captured)}")
    a.bare_capture = False
    a.response(mk_flow(path="/251/20302/stodownload?encfilekey=EFK999"))
    time.sleep(0.2)
    check("A7 关掉 bare_capture 后不再兜底", len(captured) == 1,
          f"captured={len(captured)}")

    print("\n== B. 流活动判据认 200（原来只认 206）==")
    b = _mk()
    b.last_stream_ts = 0
    b.response(mk_flow(ctype="video/mp4", status=200, clen="1048576"))
    check("B1 200 + video/mp4 记为在播", b.last_stream_ts > 0,
          f"ts={b.last_stream_ts}")
    c = _mk()
    c.last_stream_ts = 0
    c.response(mk_flow(ctype="text/html", status=200, clen="100"))
    check("B2 200 但非视频不误记", c.last_stream_ts == 0, f"ts={c.last_stream_ts}")

    print("\n== C. 看门狗：native 与 nopage 必须分开 ==")
    src = (ROOT / "sphdl" / "gui.py").read_text(encoding="utf-8")
    check("C1 存在 kind=native 日志分支", 'kind=native' in src)
    check("C2 native 文案点明「原生播放」", "原生播放" in src)
    check("C3 native 文案给出 decode_key 这一真因", "decode_key" in src)
    check("C4 native 给出「转发链接」这条可操作路径", "复制链接" in src)
    check("C5 native 仍保留「回退微信版本」这条兜底", "回退" in src)
    check("C6 判据用 finder.video.qq.com 区分 native/nopage",
          '"finder.video.qq.com" in h' in src)

    print("\n== D. 加密但没有钥匙：必须报错且不落盘 ==")
    psrc = (ROOT / "sphdl" / "pipeline.py").read_text(encoding="utf-8")
    check("D1 无钥匙分支里做了 is_encrypted 判断",
          "if is_encrypted(head):" in psrc)
    # ★ v3.4.24：文案已改成用户向（「这条视频没下成…钥匙拿不到」），
    #   原断言绑旧字面 → 必红。按**要传达的信息**判，不绑具体措辞。
    check("D2 报错文案说清「缺解密钥匙，存下来也打不开」",
          ("钥匙拿不到" in psrc or "没有解密钥匙" in psrc)
          and "打不开" in psrc)
    check("D3 报错后删掉残缺文件（不当成功）",
          "raw.unlink(missing_ok=True)" in psrc)
    check("D4 发出 failed 事件而不是 done",
          'self._emit("failed", vd,\n' in psrc or 'self._emit("failed", vd' in psrc)

    # 真跑一次：随机字节必须被 is_encrypted 判为加密
    from sphdl.decryptor import is_encrypted
    check("D5 随机字节被判为加密", is_encrypted(bytes(range(64))) is True
          or is_encrypted(b"\xf0\xb4\x87\x84" * 8) is True)
    real = b"\x00\x00\x00\x20ftypisom\x00\x00\x02\x00"
    check("D6 正常 mp4 头不被误判", is_encrypted(real) is False, str(is_encrypted(real)))

    print("\n== E. SPHDL_DEBUG=1 真的能开 debug（原来死开关）==")
    code = ("import sys; sys.path.insert(0, r'%s');\n"
            "from sphdl.logger import logger;\n"
            "print('DEBUG=', logger.debug_enabled)\n" % str(ROOT))
    env = dict(os.environ, SPHDL_DEBUG="1")
    p = subprocess.run([sys.executable, "-c", code], env=env,
                       capture_output=True, text=True, timeout=120)
    check("E1 SPHDL_DEBUG=1 → 开", "DEBUG= True" in (p.stdout or ""),
          (p.stdout or p.stderr)[-80:].replace("\n", " "))
    env2 = dict(os.environ)
    env2.pop("SPHDL_DEBUG", None)
    p2 = subprocess.run([sys.executable, "-c", code], env=env2,
                        capture_output=True, text=True, timeout=120)
    check("E2 不设变量 → 关（生产默认保持安静）",
          "DEBUG= False" in (p2.stdout or ""),
          (p2.stdout or p2.stderr)[-80:].replace("\n", " "))

    bad = [n for n, ok, _ in RESULTS if not ok]
    print("\n" + "=" * 60)
    print(f"共 {len(RESULTS)} 项：通过 {len(RESULTS) - len(bad)}，失败 {len(bad)}")
    print("全部通过 ✅" if not bad else "有失败 ❌")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
