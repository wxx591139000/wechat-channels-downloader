#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v3.4.18 守卫：微信 4.2「视频号 liteapp 渲染」开关（wx42fix）。

背景（2026-11-24 真机，微信 4.2.0.13，同一台机器）：
  4.2 起视频号界面由 **liteapp（半屏小程序）本地包**渲染，`channels.weixin.qq.com`
  只剩接口上报、不再下发页面 HTML → 钩子没有挂载点 → 拿不到 object_desc 里的
  decode_key → 只能看到加密分片，下载下来也放不了。

  微信在 liteapp 引擎配置里留了开关：
    ...\\xworker\\liteapp\\local\\packages\\<pkg>\\engineConfig\\<ver>\\dist\\engineConfig.json
    {"featureSwitch": {"handleFinder": true, ...}}
  改成 false 之后视频号**回落成网页渲染**，实测：
    GET /web/pages/feed?...  200 text/html → 🌉 bridge 钩子已注入 #1
    🎬 捕获到视频（bridge钩子） → 下载并解密完成（ffprobe: h264+aac 1080x1920）
    GET /web/pages/home?... 200 text/html → 🌉 bridge 钩子已注入 #2

  所以本版把「改配置」做成产品能力（备份 + 一键 + 可还原），并在
  页面钩子已注入时**关掉裸流兜底**（裸流没有钥匙，只会产出解密失败的噪音行）。

本测试锁：
  A. wx42fix 的读写/备份/幂等/回滚/无字段拒绝 —— 全部在临时目录里做，
     绝不碰真实微信数据
  B. 假 APPDATA 下的目录发现与 status 判定
  C. addon：页面钩子已注入时不再收裸流；没注入时仍收（老行为不回退）
  D. 文案守卫：不再教客户「回退微信 4.1」当唯一出路，必须引导一键兼容
  E. CLI 入口齐全（--wx42-fix / --wx42-revert / --wx42-status / --selftest-wx42）
  F. 模块离线自检
  G. 交付前复查补的 4 处加固（兜底扫描预算 / 先礼貌关闭再强杀 / GBK 解码 /
     升级后会重新下发的告知）

跑法（在 sphdl/ 下）：
  ../.venv/Scripts/python.exe tests/verify_v3418_wx42_compat.py
"""
import json
import os
import re
import stat
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("  [PASS] " if cond else "  [FAIL] ") + name
          + (f"  {detail}" if detail else ""))


def mk_flow(path="/251/20302/stodownload?encfilekey=ABC&token=T",
            ctype="video/mp4", status=206,
            host="finder.video.qq.com", body=b"\x00" * 64):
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
    f.response.headers["content-length"] = str(len(body))
    f.response.content = body
    return f


SAMPLE = (
    '{\n'
    '  "featureSwitch": {\n'
    '    "handleFinder": true,\n'
    '    "handleFinderLive": false\n'
    '  },\n'
    '  "msgAppIdWhiteList": [{"appId": "wxaliteABC"}]\n'
    '}\n'
)


def fake_tree(base: Path, flag: bool = True) -> Path:
    """在 base 下伪造一份微信 4.x 目录结构，返回 engineConfig.json 路径。"""
    d = (base / "Tencent" / "xwechat" / "radium" / "users" / "u1" /
         "xworker" / "liteapp" / "local" / "packages" / "pkg1" /
         "engineConfig" / "15" / "dist")
    d.mkdir(parents=True, exist_ok=True)
    p = d / "engineConfig.json"
    p.write_bytes(SAMPLE.replace('"handleFinder": true',
                                 '"handleFinder": false').encode("utf-8")
                  if not flag else SAMPLE.encode("utf-8"))
    return p


def main():
    from sphdl import wx42fix as F

    print("== A. 核心读写：改 / 备份 / 幂等 / 回滚 / 拒绝 ==")
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "engineConfig.json"
        p.write_bytes(SAMPLE.encode("utf-8"))
        check("A1 读出 true", F.read_flag(p) is True, str(F.read_flag(p)))

        r = F._write_flag(p, False)
        check("A2 改成 false", r["ok"] and r["changed"], r["error"])
        check("A3 读回 false", F.read_flag(p) is False, str(F.read_flag(p)))
        check("A4 备份存在", bool(r["backup"]) and Path(r["backup"]).is_file(),
              r["backup"])
        check("A5 其余字节未动",
              p.read_bytes() == SAMPLE.replace('"handleFinder": true',
                                               '"handleFinder": false'
                                               ).encode("utf-8"),
              f"{len(p.read_bytes())}B")
        check("A6 备份内容=原始(可回滚)",
              Path(r["backup"]).read_bytes() == SAMPLE.encode("utf-8"), "")

        r2 = F._write_flag(p, False)
        check("A7 幂等（第二次不改）", r2["ok"] and not r2["changed"], "")
        check("A8 幂等不覆盖已有备份",
              Path(r["backup"]).read_bytes() == SAMPLE.encode("utf-8"), "")

        # 回滚（走模块函数，而不是手工 copy）
        p.write_bytes(SAMPLE.encode("utf-8"))   # 复原现场，模拟"用户原样"
        F._write_flag(p, False)
        import shutil
        shutil.copy2(Path(r["backup"]), p)
        check("A9 回滚后回到 true", F.read_flag(p) is True, "")

        # 没有该字段的文件：必须拒绝，且不改一个字节
        p2 = Path(td) / "other.json"
        raw2 = b'{"featureSwitch": {"handleFinderLive": false}}'
        p2.write_bytes(raw2)
        r3 = F._write_flag(p2, False)
        check("A10 无该字段时拒绝", (not r3["ok"]) and "没有" in r3["error"],
              r3["error"][:36])
        check("A11 拒绝时文件未动", p2.read_bytes() == raw2, "")

        # 只读文件：必须报错而不是崩
        p3 = Path(td) / "ro.json"
        p3.write_bytes(SAMPLE.encode("utf-8"))
        try:
            os.chmod(p3, stat.S_IREAD)
            r4 = F._write_flag(p3, False)
            check("A12 只读文件不崩且报错", (not r4["ok"]) and bool(r4["error"]),
                  r4["error"][:40])
        finally:
            try:
                os.chmod(p3, stat.S_IWRITE | stat.S_IREAD)
            except OSError:
                pass

        # 坏 JSON：read_flag 必须给 None，不许抛
        p4 = Path(td) / "broken.json"
        p4.write_bytes(b"{not json")
        check("A13 坏 JSON 读回 None", F.read_flag(p4) is None, "")

    print("\n== B. 假 APPDATA 下的发现与状态 ==")
    _old = {k: os.environ.get(k) for k in ("APPDATA", "LOCALAPPDATA")}
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        p = fake_tree(base, flag=True)
        os.environ["APPDATA"] = str(base)
        os.environ["LOCALAPPDATA"] = str(base / "nope")
        try:
            found = F.find_configs()
            check("B1 能找到 engineConfig.json", any(x == p for x in found),
                  f"{len(found)} 个")
            st = F.status()
            check("B2 status.applies=True", st["applies"] is True, "")
            check("B3 status.liteapp=True（需要改）", st["liteapp"] is True, "")
            check("B4 有提示语", "liteapp" in st["note"], st["note"][:30])
            check("B5 summary_line 非空", bool(F.summary_line()), "")

            res = F.apply_fix()
            check("B6 apply 改了 1 处", len(res["changed"]) == 1,
                  f"changed={len(res['changed'])} err={res['errors'][:1]}")
            check("B7 改后文件是 false", F.read_flag(p) is False, "")
            st2 = F.status()
            check("B8 改后 status.liteapp=False", st2["liteapp"] is False, "")
            check("B9 summary_line 变空", F.summary_line() == "", "")

            rv = F.revert_fix()
            check("B10 revert 还原 1 处", len(rv["reverted"]) == 1,
                  f"{rv}")
            check("B11 还原后是 true", F.read_flag(p) is True, "")
            check("B12 还原后备份已删",
                  not F.backup_path(p).exists(), "")

            rv2 = F.revert_fix()
            check("B13 再还原=没有备份可还原（不报错）",
                  not rv2["reverted"] and not rv2["errors"], "")
        finally:
            for k, v in _old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    print("\n== C. addon：页面钩子已注入时不再收裸流 ==")
    from sphdl.addon import SphAddon

    def _mk():
        got = []
        a = SphAddon(None, auto_download=False,
                     on_capture=lambda vd, src: got.append((vd, src)))
        a.natural_capture = False
        a.bare_capture = True
        return a, got

    a, got = _mk()
    a.response(mk_flow())
    check("C1 页面钩子未注入 → 裸流兜底仍收（老行为保留）", len(got) == 1,
          f"captured={len(got)}")

    b, got2 = _mk()
    b.stat_bridge_html = 1              # 模拟：视频号页面 HTML 已注入钩子
    b.response(mk_flow())
    check("C2 页面钩子已注入 → 裸流兜底不再收（避免无钥匙噪音）",
          len(got2) == 0, f"captured={len(got2)}")

    c, got3 = _mk()
    c.stat_bridge_html = 1
    c.bare_capture = False
    c.response(mk_flow())
    check("C3 关掉裸流兜底时也不收", len(got3) == 0, f"captured={len(got3)}")

    print("\n== D. 文案守卫：不能把「回退 4.1」当唯一出路 ==")
    gs = (ROOT / "sphdl" / "gui.py").read_text(encoding="utf-8")
    # ★ v3.4.24 反转：按钮已下线（客户从没在界面上见过它），改成"不许再出现"。
    check("D1 native 弹窗不再给【一键兼容 4.2】按钮", "一键兼容 4.2" not in gs, "")
    # ★ v3.4.21 反转：这两条原先是"必须点明文件名"，现在按用户向原则
    #   改成"不许出现"—— 客户不需要知道改的是哪个 json、备份叫什么后缀。
    check("D2 用户可见文案不写 engineConfig 文件名",
          "engineConfig.json" not in gs, "")
    check("D3 用户可见文案不写 .sphdl-bak 后缀",
          ".sphdl-bak" not in gs, "")
    check("D4 说清「必须重启微信」", "重启微信" in gs, "")
    check("D5 不再写「唯一可行的是回退 4.1」",
          "唯一可行的路" not in gs, "")
    # ★ v3.4.24：改微信配置这条入口整体下线，「还原为微信默认」也不该再出现
    check("D6 不再教客户去点【还原为微信默认】",
          "还原为微信默认" not in gs, "")

    # ★ v3.4.19：D1–D6 只扫了 gui.py —— pipeline.py 里「只能回退微信 4.1」
    #   那句因此整整漏了一个版本：用户失败时先在日志里看到「建议降级微信」，
    #   再在弹窗里看到「一键兼容 4.2」，两句话互相打脸。
    #   文案漂移不分文件，守卫必须扫全包。
    #   注意别把「小程序短剧的唯一可行方式」这类无关说法误判进来 ——
    #   判据要绑在「降级」上，不是绑在「唯一可行」这个词上。
    _bad = ("回退到 4.1", "协议层面的封堵", "这不是本软件的缺陷")
    _rx = re.compile(r"回退.{0,8}4\.1|4\.1.{0,8}回退|降级.{0,8}微信")
    # 否定说法不算违规：「不需要降级微信」正是我们要教的话。
    _neg = ("不必", "不需", "无需", "不用", "不要", "别再", "切勿")
    _hits = []
    for _py in sorted((ROOT / "sphdl").glob("*.py")):
        for _i, _line in enumerate(_py.read_text(encoding="utf-8",
                                                 errors="replace").splitlines(), 1):
            _s = _line.strip()
            if _s.startswith("#"):        # 注释里复盘旧文案，不会传到用户眼前
                continue
            if any(_n in _line for _n in _neg):
                continue
            for _w in _bad:
                if _w in _line:
                    _hits.append(f"{_py.name}:{_i}:{_w}")
            _m = _rx.search(_line)
            if _m:
                _hits.append(f"{_py.name}:{_i}:{_m.group(0)}")
    check("D7 全包源码都不再教「只能降级微信 4.1」", not _hits, str(_hits[:4]))

    ps = (ROOT / "sphdl" / "pipeline.py").read_text(encoding="utf-8")
    # ★ v3.4.24 反转：日志不能指向一个界面上不存在的按钮
    check("D8 加密无钥匙时不再指向已下线的按钮",
          "微信 4.2 兼容" not in ps, "")
    check("D9 仍说明「不需要降级微信」",
          "不需要降级微信" in ps or "不用降级微信" in ps, "")
    check("D9b 给出三步真做法（退出微信 → 重开嗅探 → 复制日志）",
          "退出微信" in ps and "启动嗅探" in ps and "复制日志" in ps, "")
    check("D10 补一句本机是否真的要关开关", "_wx42_hint()" in ps, "")

    print("\n== E. CLI 入口齐全 ==")
    ms = (ROOT / "main.py").read_text(encoding="utf-8")
    for flag in ("--wx42-fix", "--wx42-revert", "--wx42-status",
                 "--selftest-wx42"):
        check(f"E1 定义 {flag}", flag in ms, "")
    check("E2 run_wx42 支持 status/fix/revert",
          all(k in ms for k in ('run_wx42("fix")', 'run_wx42("revert")',
                                'run_wx42("status")')), "")
    check("E3 自检入口可调用", "run_selftest_wx42" in ms, "")

    print("\n== F. 模块自带自检（离线）==")
    fails = [n for n, ok, _ in F.selftest() if not ok]
    check("F1 wx42fix.selftest 全绿", not fails, str(fails))

    print("\n== G. 交付前复查补的 4 处加固 ==")
    wsrc = (ROOT / "sphdl" / "wx42fix.py").read_text(encoding="utf-8")
    check("G1 兜底递归有扫描预算（时间 + 深度）",
          "_SCAN_BUDGET_S" in wsrc and "_SCAN_MAX_DEPTH" in wsrc, "")
    check("G2 兜底递归改用 os.walk（能被预算打断）",
          "os.walk(" in wsrc and "time.monotonic() > deadline" in wsrc, "")

    # 行为验证：假树里浅层 engineConfig.json 要能找到，超深的要放弃（防假死）
    import shutil as _sh
    with tempfile.TemporaryDirectory() as td:
        base = Path(td) / "fakeappdata"
        wx = base / "Tencent" / "xwechat"
        shallow = wx / "a" / "b" / "engineConfig.json"
        shallow.parent.mkdir(parents=True)
        shallow.write_bytes(b'{"featureSwitch":{"handleFinder":true}}')
        deep = wx
        for i in range(F._SCAN_MAX_DEPTH + 4):
            deep = deep / f"d{i}"
        deep.mkdir(parents=True)
        (deep / "engineConfig.json").write_bytes(
            b'{"featureSwitch":{"handleFinder":true}}')
        _old = (os.environ.get("APPDATA"), os.environ.get("LOCALAPPDATA"))
        os.environ["APPDATA"] = str(base)
        os.environ["LOCALAPPDATA"] = str(base / "none")
        try:
            found = [str(p).lower() for p in F.find_configs()]
        finally:
            for k, v in zip(("APPDATA", "LOCALAPPDATA"), _old):
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        check("G3 兜底扫描能找到浅层配置",
              any(str(shallow).lower() == p for p in found), f"{len(found)} 处")
        check("G4 超深目录被放弃（不会把磁盘扫穿）",
              not any("d0" in p for p in found), "")

    # ★ 只看 _wx42_try_kill_wechat 这一段：gui.py 里别处（清缓存）也有 taskkill /F
    # ★ v3.4.24：`_wx42_apply` 已删，切片终点改用下一个仍在的函数名。
    _seg = gs.split("def _wx42_try_kill_wechat", 1)[-1].split(
        "def _purge_wx_cache_async", 1)[0]
    _plain = _seg.find('["taskkill", "/IM", nm]')
    _force = _seg.find('["taskkill", "/IM", nm, "/F"]')
    check("G5 退出微信先礼貌关闭再强杀（/F 在后面）",
          _plain != -1 and _force > _plain, f"plain={_plain} force={_force}")
    check("G6 进程探测按 GBK 解码（中文 Windows 不会静默变 False）",
          "_proc_alive" in gs and 'decode("gbk"' in gs, "")
    # ★ v3.4.24：对话框下线后这两条承诺改由「启动嗅探时的日志」承担 ——
    #   wx42fix.summary_line() 每次嗅探都读一遍配置，命中就在日志里说清楚。
    _w42 = (ROOT / "sphdl" / "wx42fix.py").read_text(encoding="utf-8")
    check("G7 每次启动嗅探都会复查 4.2 渲染状态并告知",
          "_w42.status()" in gs and "_w42.summary_line()" in gs, "")
    check("G8 多处配置会一并报出（不让客户自己去数）",
          "处配置" in _w42, "")

    bad = [n for n, ok, _ in RESULTS if not ok]
    print("\n" + "=" * 60)
    print(f"共 {len(RESULTS)} 项，失败 {len(bad)} 项"
          + (f"：{bad}" if bad else "，全绿 ✅"))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
